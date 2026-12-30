"""3MF mesh-render fallback (architecture.md,
"Other formats" - decided). Used only when a 3MF has no embedded thumbnail
(see threemf_thumbnail.py) - parses the model's own geometry and
renders it through the same format-agnostic renderer STL uses
(mesh_render.render_mesh_thumbnail).

XML tag/attribute matching is namespace-agnostic (matches by local
name), consistent with threemf_thumbnail.py's relationship-type lookup
- robust to whatever namespace prefix/version a given slicer emits,
rather than hardcoding namespace URIs.

Transform composition (verified against the 3MF spec): a
transform="m00 m01 m02 m10 m11 m12 m20 m21 m22 m30 m31 m32" string is a
3x3 linear part M (rows 0-2) plus a translation t (row 3), applied to a
row-vector as v' = v @ M + t. A <components> chain nests inside-out: the
component's own transform applies first, then whatever's already
accumulated above it (ultimately the build item's own transform) - see
_compose.

The model part is read as a STREAM and never held whole - see
_parse_document for what that is worth in memory, and why the parse
keeps numpy arrays rather than XML. Its points and triangles are read by a
C library where the text is what it knows (threemf_text.py), and by the XML
parser where it is not.

Production Extension support (real-data finding, not from the spec
alone): a real multi-plate BambuStudio export in stl_dl splits each
object into its own zip part under 3D/Objects/*.model, referenced from
a <component> via a path attribute (Production Extension namespace)
instead of defining the object inline. A component with no path
attribute refers to an object in its own document, same as before.
Documents are parsed lazily and cached per part path as they're
referenced, since a real file can have one part per object (28, in the
sampled case) and most builds won't touch most of them... except real
builds here reference every one, so caching just avoids re-parsing a
part visited via multiple components.

Malformed real-world files (dangling objectid references, reference
cycles, a component pointing at a missing/unparseable part) are handled
defensively: the affected branch contributes nothing rather than failing
the whole render, same "skip gracefully" principle as everywhere else in
this rendering stack. Those branch-level losses are collected into a
`problems` list rather than vanishing - a 3MF that renders nothing because
every one of its parts was missing used to look identical to a 3MF with no
geometry in it, and the two need different answers from a human.

The 3D view asks for more than the triangles: which part of which build
item each one belongs to, and what is painted on it. `placements` answers
both, and rendering/threemf_view.py makes a color of it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import queue
import threading
import zipfile
from array import array
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

import numpy as np

from omnichest3d.rendering import integrity, threemf_text
from omnichest3d.rendering.file_kind import sniff
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception

_MODEL_PATH = "3D/3dmodel.model"

# A 3MF whose every component points at a missing part can produce one
# problem per component; the detail is a database column and a progress
# line, not a report.
_MAX_REPORTED_PROBLEMS = 3


def render_3mf_mesh_thumbnail(
    threemf_path: Path, size: int, orientation: str | None = None
) -> RenderResult:
    """The picture of the package's own meshes, and what the file was
    found to be (integrity.judge_3mf) - from the meshes read to draw it,
    or from the zip alone when they could not be read."""
    try:
        vectors, problems = _load_vectors(threemf_path)
    except Exception as e:  # noqa: BLE001 - any parse failure is a skip, but a described one
        kind = sniff(threemf_path)
        if kind is not None and kind != "ZIP archive":
            # A 3MF is a ZIP package; anything else never was one.
            failed = RenderResult.skipped(SkipReason.NOT_A_MODEL, f"{kind} with a .3mf extension")
        else:
            failed = RenderResult.skipped(SkipReason.UNREADABLE, describe_exception(e))
        return dataclasses.replace(failed, verdict=verdict_of(threemf_path))

    result = render_mesh_thumbnail(vectors, size, orientation)
    if problems and not result.ok:
        # A branch that was lost in the parse is very likely WHY
        # there is nothing to draw - say both, in that order.
        result = RenderResult.skipped(result.reason, "; ".join([result.detail, *problems]).strip("; "))
    return dataclasses.replace(result, verdict=verdict_of(threemf_path, vectors, len(problems)))


def verdict_of(threemf_path: Path, vectors: np.ndarray | None = None, problems: int = 0) -> integrity.Verdict | None:
    """None when the judgement fails: the picture is never lost over it."""
    try:
        return integrity.judge_3mf(threemf_path, vectors, problems)
    except Exception:  # noqa: BLE001 - a verdict is never worth a thumbnail
        return None


@dataclass(frozen=True)
class _Reference:
    """A build item or a component: which object, the transform that
    applies to it, and - Production Extension - which part it lives in.
    `part_path` None means "this document", which is what a component
    with no path attribute, and every build item, refers to. `instance`
    counts a build item among those of its object, 0 first, the ones not
    to be printed included: a Bambu project's plates name it."""

    object_id: str
    m: np.ndarray
    t: np.ndarray
    part_path: str | None = None
    instance: int = 0


@dataclass(frozen=True)
class Mesh:
    """One `<mesh>`: its vertices, its triangles as indexes into them, and
    what is painted on it: `painted` are the triangles that carry a slicer's
    paint code, `codes` the code of each, as an index into `code_texts`."""

    vertices: np.ndarray
    triangles: np.ndarray
    painted: np.ndarray
    codes: np.ndarray
    code_texts: list[str]


@dataclass(frozen=True)
class Placement:
    """One mesh at one place: the build item it comes from, and the
    component of that item's object it is or lies in, None when the object
    holds the mesh itself. Slicer projects name an object's parts by it."""

    mesh: Mesh
    m: np.ndarray
    t: np.ndarray
    item_id: str
    instance: int
    part_id: str | None


@dataclass
class _Object:
    """One `<object>`: either geometry or a list of components, resolved
    out of the XML at parse time so the XML can be thrown away."""

    mesh: Mesh | None = None
    components: list[_Reference] = field(default_factory=list)


@dataclass
class _Document:
    """One `.model` part, as everything this module needs from it."""

    objects: dict[str, _Object] = field(default_factory=dict)
    build_items: list[_Reference] = field(default_factory=list)
    has_build: bool = False


def placements(archive: zipfile.ZipFile, *, cores: int = 1) -> tuple[list[Placement], list[str]]:
    """Every mesh the build prints, once for each place it is printed at,
    and the branches that were lost on the way. With more `cores`, for
    somebody who waits, the parts are read side by side."""
    problems: list[str] = []
    cache: dict[str, _Document] = {}
    document = _get_document(archive, _MODEL_PATH, cache, ahead=cores > 1)
    if not document.has_build:
        return [], ["the package declares no <build>"]
    if cores > 1:
        _read_side_by_side(archive, document, cache, cores)
    found: list[Placement] = []
    for item in document.build_items:
        _resolve_object(
            item.object_id, item.m, item.t, archive, _MODEL_PATH, cache, frozenset(), problems, found, item, None
        )
    return found, problems


def _load_vectors(threemf_path: Path) -> tuple[np.ndarray, list[str]]:
    with zipfile.ZipFile(threemf_path) as archive:
        found, problems = placements(archive)
    parts = [placed(placement) for placement in found]
    if not parts:
        return np.empty((0, 3, 3)), problems
    return np.concatenate(parts, axis=0), problems


def load_3mf_vectors(threemf_path: Path) -> np.ndarray:
    """(N, 3, 3) triangle-vertex array of the whole file, for the copy
    downloaded upright (webui/mesh_export.py). The 3D view reads the same
    meshes through threemf_view.load_3mf_view, for their colors.

    The package's own geometry, resolved through the Production Extension
    exactly as render_3mf_mesh_thumbnail resolves it - never
    threemf_thumbnail.render_3mf_thumbnail, which prefers the embedded
    slicer PNG and would hand the viewer a picture where it asked for a
    mesh. Raises ValueError, naming the branch-level problems the parse
    collected, when the package yields no drawable triangle."""
    vectors, problems = _load_vectors(threemf_path)
    if vectors.shape[0] == 0:
        raise ValueError("; ".join(problems) if problems else "no geometry in the 3MF")
    return vectors


def _get_document(
    archive: zipfile.ZipFile, part_path: str, cache: dict[str, _Document], *, ahead: bool = False
) -> _Document:
    if part_path not in cache:
        cache[part_path] = _parse_document(archive, part_path, ahead=ahead)
    return cache[part_path]


def _read_side_by_side(
    archive: zipfile.ZipFile, document: _Document, cache: dict[str, _Document], cores: int
) -> None:
    """Puts the parts that the build's objects name into `cache`, several at
    once. They would all be held in it anyway, so this takes no more memory.
    One that cannot be read stays out, and is met again, with its error, where
    the build asks for it."""
    wanted = {
        component.part_path: None
        for item in document.build_items
        if (thing := document.objects.get(item.object_id)) is not None
        for component in thing.components
        if component.part_path is not None and component.part_path not in cache
    }

    def read(part_path: str) -> None:
        try:
            cache[part_path] = _parse_document(archive, part_path, ahead=True)
        except Exception:  # noqa: BLE001 - _resolve_object reads it again and says why
            pass

    if len(wanted) > 1:
        with ThreadPoolExecutor(min(cores, len(wanted))) as threads:
            list(threads.map(read, wanted))


#: How much of a part's text is unpacked at a time.
_PIECE_BYTES = 1 << 20
#: How many pieces are unpacked before the first of them is read.
_PIECES_AHEAD = 4


def _pieces(stream) -> Iterator[bytes]:
    while piece := stream.read(_PIECE_BYTES):
        yield piece


def _pieces_ahead(stream) -> Iterator[bytes]:
    """The same pieces, unpacked by a thread of their own while the ones
    before are read. Unpacking takes longer than reading."""
    waiting: queue.Queue = queue.Queue(_PIECES_AHEAD)
    left = threading.Event()

    def put(what) -> bool:
        while not left.is_set():
            try:
                waiting.put(what, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def unpack() -> None:
        try:
            for piece in _pieces(stream):
                if not put(piece):
                    return
            put(None)
        except BaseException as e:  # noqa: BLE001 - raised again by the reader
            put(e)

    thread = threading.Thread(target=unpack, name="unpack-3mf", daemon=True)
    thread.start()
    try:
        while (what := waiting.get()) is not None:
            if isinstance(what, BaseException):
                raise what
            yield what
    finally:
        left.set()
        thread.join()


def _parse_document(archive: zipfile.ZipFile, part_path: str, *, ahead: bool = False) -> _Document:
    """One part, its points and triangles read by the C library, or the whole
    of it by the XML parser where the library is not built, knows not all of
    the text, or anything else goes wrong: the parser then says what."""
    library = threemf_text.library()
    if library is not None:
        try:
            with archive.open(part_path) as stream, threemf_text.Scanner(library) as scanner:
                with contextlib.closing(_pieces_ahead(stream) if ahead else _pieces(stream)) as pieces:
                    return _read_document(_skeleton_events(pieces, scanner), scanner)
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - read again below, which raises what it finds
            pass
    with archive.open(part_path) as stream:
        return _read_document(ElementTree.iterparse(stream, events=("start", "end")))


def _skeleton_events(
    pieces: Iterable[bytes], scanner: threemf_text.Scanner
) -> Iterator[tuple[str, ElementTree.Element]]:
    """What ElementTree.iterparse gives for the part, its points and
    triangles left out."""
    parser = ElementTree.XMLPullParser(events=("start", "end"))
    for piece in pieces:
        parser.feed(scanner.feed(piece))
        yield from parser.read_events()
    parser.feed(scanner.feed(b"", last=True))
    parser.close()
    yield from parser.read_events()


@dataclass
class _Buffers:
    """What a `<mesh>` has held so far: the XML parser's numbers, or the C
    library's runs."""

    coords: array = field(default_factory=lambda: array("d"))
    indices: array = field(default_factory=lambda: array("q"))
    painted: array = field(default_factory=lambda: array("q"))
    codes: array = field(default_factory=lambda: array("q"))
    vertices: list[threemf_text.Run] = field(default_factory=list)
    triangles: list[threemf_text.Run] = field(default_factory=list)


def _read_document(
    events: Iterable[tuple[str, ElementTree.Element]], scanner: threemf_text.Scanner | None = None
) -> _Document:
    """One part, read as a stream and never held whole.

    **Streamed, because of the memory.** `archive.read(part)` followed by
    `ElementTree.fromstring` holds the whole inflated XML as one bytes
    object, plus an Element per vertex and per triangle, all alive at
    once. Measured that way on two real files: a 56.3 MB package with
    3.86 million triangles peaked at **4.8 GB**, 89.6x its own size, and
    a 51.4 MB one at 3.1 GB. A thumbnail-less 3MF of that size is
    rendered in the ordinary parallel band, so several of them are
    OOM-killed together, and the backfill retries them on every pass.

    `iterparse` over `archive.open(part)` inflates as it goes, and the
    numbers are converted into `array` buffers the moment each element
    ends, so the memory in hand is the mesh itself rather than an object
    graph describing it. The parent element is cleared as each vertex
    and triangle is consumed - clearing the child alone leaves it in its
    parent's list, which is most of what was being held.

    What comes out is not XML at all: `_Object`s holding numpy arrays,
    so a part visited through several components costs one parse and the
    transforms are applied to arrays that already exist.
    """
    document = _Document()
    open_objects: list[tuple[str | None, _Object]] = []
    meshes: list[_Buffers] = []
    runs_read = 0
    stack: list[ElementTree.Element] = []
    # Each distinct paint code once, by its index: a painted model holds
    # millions of painted triangles and a few thousand codes.
    code_texts: list[str] = []
    code_index: dict[str, int] = {}
    placed_items: dict[str, int] = {}

    for event, element in events:
        name = _local(element.tag)
        if event == "start":
            stack.append(element)
            if name == "object":
                open_objects.append((element.get("id"), _Object()))
            elif name == "mesh":
                meshes.append(_Buffers())
            elif name == "build":
                document.has_build = True
            continue

        stack.pop()
        parent = stack[-1] if stack else None
        if scanner is not None and name in ("vertices", "triangles"):
            # The scanner has read what stood in it: its runs come in the
            # order the skeleton names them.
            points = name == "vertices"
            run = scanner.run(runs_read, threemf_text.VERTICES if points else threemf_text.TRIANGLES)
            runs_read += 1
            if meshes:
                (meshes[-1].vertices if points else meshes[-1].triangles).append(run)
        elif scanner is not None and name in ("vertex", "triangle"):
            raise threemf_text.UnknownText(f"a <{name}> of its own")
        elif name == "vertex":
            if meshes:
                meshes[-1].coords.extend(
                    (
                        float(element.get("x", 0)),
                        float(element.get("y", 0)),
                        float(element.get("z", 0)),
                    )
                )
            # The parent, not the child: a cleared `<vertex>` is still
            # an entry in `<vertices>` until its parent lets go of it,
            # and at a few million of them that IS the memory.
            if parent is not None:
                parent.clear()
        elif name == "triangle":
            if meshes:
                buffers = meshes[-1]
                code = _paint_code(element)
                if code:
                    if code not in code_index:
                        code_index[code] = len(code_texts)
                        code_texts.append(code)
                    buffers.painted.append(len(buffers.indices) // 3)
                    buffers.codes.append(code_index[code])
                buffers.indices.extend((int(element.get("v1")), int(element.get("v2")), int(element.get("v3"))))
            if parent is not None:
                parent.clear()
        elif name == "mesh":
            buffers = meshes.pop()
            if open_objects and open_objects[-1][1].mesh is None:
                open_objects[-1][1].mesh = _as_mesh(buffers, code_texts)
            element.clear()
        elif name == "component":
            if open_objects:
                child_id = element.get("objectid")
                if child_id is not None:
                    child_m, child_t = _parse_transform(element.get("transform"))
                    child_path = _local_attr(element, "path")
                    open_objects[-1][1].components.append(
                        _Reference(child_id, child_m, child_t, child_path.lstrip("/") if child_path else None)
                    )
            element.clear()
        elif name == "object":
            object_id, parsed = open_objects.pop()
            if object_id is not None:
                document.objects[object_id] = parsed
            element.clear()
        elif name == "item":
            object_id = element.get("objectid")
            if object_id is not None:
                instance = placed_items.get(object_id, 0)
                placed_items[object_id] = instance + 1
                if element.get("printable") != "0":
                    item_m, item_t = _parse_transform(element.get("transform"))
                    document.build_items.append(_Reference(object_id, item_m, item_t, instance=instance))
            element.clear()

    if scanner is not None:
        # The list every mesh of the part holds already.
        code_texts.extend(scanner.codes())
    return document


def _paint_code(triangle: ElementTree.Element) -> str | None:
    """The slicers' own code for what is painted on a triangle:
    `paint_color` from Bambu Studio and the programs made from it,
    `slic3rpe:mmu_segmentation` from PrusaSlicer."""
    if len(triangle.attrib) <= 3:
        return None
    return triangle.get("paint_color") or _local_attr(triangle, "mmu_segmentation")


def _as_mesh(buffers: _Buffers, code_texts: list[str]) -> Mesh:
    """The buffers a `<mesh>` filled, as the arrays the transform and
    the indexing want. Kept separate rather than expanded into triangles
    here, because one object can be placed several times and each
    placement has its own transform."""
    if buffers.vertices or buffers.triangles:
        firsts = np.cumsum([0, *(len(run.numbers) for run in buffers.triangles)])
        return Mesh(
            vertices=_joined([run.numbers for run in buffers.vertices], np.empty((0, 3))),
            triangles=_joined([run.numbers for run in buffers.triangles], np.empty((0, 3), dtype=np.int64)),
            painted=_joined(
                [run.painted + first for run, first in zip(buffers.triangles, firsts[:-1], strict=True)],
                np.empty(0, dtype=np.int64),
            ),
            codes=_joined([run.codes for run in buffers.triangles], np.empty(0, dtype=np.int64)),
            code_texts=code_texts,
        )
    return Mesh(
        vertices=np.array(buffers.coords, dtype=np.float64).reshape(-1, 3),
        triangles=np.array(buffers.indices, dtype=np.int64).reshape(-1, 3),
        painted=np.array(buffers.painted, dtype=np.int64),
        codes=np.array(buffers.codes, dtype=np.int64),
        code_texts=code_texts,
    )


def _joined(arrays: list[np.ndarray], none: np.ndarray) -> np.ndarray:
    """A mesh has one `<vertices>` and one `<triangles>`, which is then
    handed on as it is."""
    return arrays[0] if len(arrays) == 1 else np.concatenate(arrays) if arrays else none


def _resolve_object(
    obj_id: str,
    accumulated_m: np.ndarray,
    accumulated_t: np.ndarray,
    archive: zipfile.ZipFile,
    part_path: str,
    cache: dict[str, _Document],
    visited: frozenset,
    problems: list[str],
    found: list[Placement],
    item: _Reference,
    part_id: str | None,
) -> None:
    """Adds to `found` each mesh the object is made of, placed."""
    key = (part_path, obj_id)
    if key in visited:
        _note(problems, f"reference cycle at object {obj_id}")
        return

    try:
        document = _get_document(archive, part_path, cache)
    except Exception as e:  # noqa: BLE001 - skip this branch only, but say so
        _note(problems, f"part {part_path} unreadable ({describe_exception(e)})")
        return

    if obj_id not in document.objects:
        _note(problems, f"object {obj_id} referenced but not defined in {part_path}")
        return
    visited = visited | {key}
    obj = document.objects[obj_id]

    if obj.mesh is not None:
        found.append(Placement(obj.mesh, accumulated_m, accumulated_t, item.object_id, item.instance, part_id))
        return

    for component in obj.components:
        combined_m, combined_t = _compose(component.m, component.t, accumulated_m, accumulated_t)
        _resolve_object(
            component.object_id,
            combined_m,
            combined_t,
            archive,
            component.part_path or part_path,
            cache,
            visited,
            problems,
            found,
            item,
            part_id if part_id is not None else component.object_id,
        )


def _note(problems: list[str], message: str) -> None:
    """Records a branch-level loss once, up to a cap - a malformed package
    can hit the same problem on every one of its components."""
    if message not in problems and len(problems) < _MAX_REPORTED_PROBLEMS:
        problems.append(message)


def placed(placement: Placement, dtype: type = np.float64) -> np.ndarray:
    """One parsed mesh, placed by its transform: (N, 3, 3) triangles, all of
    the mesh's or, when it is malformed, none. A point is worked out in 64
    bits and rounded to `dtype` once, for all of its triangles."""
    vertices, triangles = placement.mesh.vertices, placement.mesh.triangles
    if vertices.shape[0] == 0 or triangles.shape[0] == 0:
        return np.empty((0, 3, 3), dtype=dtype)
    if triangles.max() >= vertices.shape[0]:
        return np.empty((0, 3, 3), dtype=dtype)  # malformed reference - skip rather than crash
    return np.take((vertices @ placement.m + placement.t).astype(dtype, copy=False), triangles, axis=0)


def _parse_transform(raw: str | None) -> tuple[np.ndarray, np.ndarray]:
    if raw is None:
        return np.eye(3), np.zeros(3)
    values = [float(x) for x in raw.split()]
    if len(values) != 12:
        return np.eye(3), np.zeros(3)  # malformed - treat as identity rather than crash
    m = np.array(values[0:9]).reshape(3, 3)
    t = np.array(values[9:12])
    return m, t


def _compose(
    inner_m: np.ndarray, inner_t: np.ndarray, outer_m: np.ndarray, outer_t: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Apply inner first, then outer: v' = (v @ inner_m + inner_t) @ outer_m + outer_t."""
    return inner_m @ outer_m, inner_t @ outer_m + outer_t


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _local_attr(element: ElementTree.Element, name: str) -> str | None:
    for key, value in element.attrib.items():
        if _local(key) == name:
            return value
    return None
