"""Wavefront OBJ loader for the thumbnail renderer (architecture.md,
"Other formats").

Same shape as stl_thumbnail.py, and for the same reason: this module
only turns a file into an (N, 3, 3) triangle-vertex array and hands it
to mesh_render.render_mesh_thumbnail, which owns every decision about
how a mesh is drawn.

WHY THIS PARSES THE TEXT ITSELF, when vtkOBJReader is already installed and is
C++. Measured over 80 random real `.obj` files from one library (0.03 MB to 150
MB), VTK read 78 and returned an EMPTY mesh for two:

    __base_crystals.obj   Unexpected point index value: -1
    head 7.obj            Invalid token after // in OBJ file at L.25696

Neither file is broken. The first is a netfabb export using negative
(relative) vertex indices; the second is a CHITUBOX export writing
`f 12806// 12818// 12875//` - vertex indices with the texture and normal
fields present but empty. Both are legal Wavefront, and VTK abandons the
whole file at the first line it dislikes rather than skipping that line,
so a perfectly good model would be recorded as NO_GEOMETRY and nobody
would ever learn why. This parser read 80 of the 80, agreeing with VTK
on the triangle count of every file they both read, and cost 2.40 s
against VTK's 2.28 s on the largest of them.

That is the split architecture.md already records for STL - "the loaders
deliberately stay numpy-stl ... VTK's own STL reader returns zero cells
for real files numpy-stl parses correctly. Only rendering moved" -
reached independently in a second reader.

WHAT IT ACCEPTS, all of it seen in the real library:

  * `f` with any number of corners, fan-triangulated from the first;
  * `v/vt/vn`, `v//vn`, `v//` and bare `v` corner tokens;
  * negative (relative) indices, resolved against the vertex count AT
    THAT POINT IN THE FILE, which is what makes them relative;
  * CRLF, and `v` lines carrying a fourth `w` or three colour channels
    after the coordinates.

Deliberately ignored: `vt`, `vn`, `mtllib`/`usemtl`, `g`/`o`/`s`. Normals
are recomputed by the renderer at a feature angle and materials do not
survive a grey-resin thumbnail, so reading either would cost memory for
nothing.

EVERY OBJ IS TURNED A QUARTER TURN ABOUT X on the way out, because OBJ
is Y-up and the renderer's camera is not - the one thing this module
does that is not simply a fact about the file format. The rotation and
the argument for applying it to every OBJ rather than guessing per file
are in mesh_render.y_up_to_z_up.

A LINE THAT CANNOT BE READ IS SKIPPED AND COUNTED, not raised - the same
choice mesh_render makes for non-finite triangles and threemf_mesh makes
for a missing part, because a five-million-triangle model should not be
lost over one bad line. The count comes back and becomes the render's
`note`. A malformed *vertex* line is the exception that proves it: it
still has to occupy its index or every absolute face index after it
points at the wrong vertex, so it is kept as NaN, which mesh_render
already knows how to drop.

MEMORY, which is the one place this format is genuinely more expensive
than STL. Accumulation is `array.array` rather than Python lists - 12
bytes per vertex and per triangle against roughly 150 for a list of
tuples - but the real cost is not the parser: a byte of ASCII OBJ simply
carries far more triangles than a byte of binary STL's fixed 50 bytes
per triangle, so everything downstream is bigger too. Measured over 55
real renders, peak RSS above the interpreter's own ~400 MB ran from 3.0x
to 9.6x the file size. That is what config.RENDER_SIZE_WEIGHTS exists
for; it holds OBJ at 1.3, a byte of OBJ costing 1.3 times what a byte of
binary STL does.
"""

from __future__ import annotations

import dataclasses
from array import array
from itertools import chain
from pathlib import Path

import numpy as np

from omnichest3d import content_kinds
from omnichest3d.rendering import integrity
from omnichest3d.rendering.file_kind import sniff
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail, y_up_to_z_up
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception

# Tab-separated OBJ is rare but legal, and costs one tuple to accept.
_VERTEX_PREFIXES = (b"v ", b"v\t")
_FACE_PREFIXES = (b"f ", b"f\t")

_NAN3 = (float("nan"),) * 3


def render_obj_thumbnail(obj_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """The picture, and what the file was found to be (integrity.py),
    from the lines read to draw it - also when it holds nothing to draw.
    A file another kind's signature names is not marked: the extensions
    check renames it."""
    foreign = _not_a_model(obj_path, conclusive_only=True)
    if foreign is not None:
        return dataclasses.replace(foreign, verdict=integrity.SOUND)

    try:
        vectors, unusable, vertices = _read(obj_path)
    except Exception as e:  # noqa: BLE001 - any load failure is a skip, but a described one
        return _not_a_model(obj_path) or RenderResult.skipped(
            SkipReason.UNREADABLE, describe_exception(e)
        )
    return dataclasses.replace(
        _drawn(obj_path, size, orientation, vectors, unusable), verdict=_judged(obj_path, vectors, vertices)
    )


def read_obj_for_its_verdict(obj_path: Path) -> integrity.Verdict | None:
    """The verdict render_obj_thumbnail makes, without drawing - for the check
    job. None when the file cannot be read, as there."""
    try:
        if _not_a_model(obj_path, conclusive_only=True) is not None:
            return integrity.SOUND
        vectors, _unusable, vertices = _read(obj_path)
    except Exception:  # noqa: BLE001 - a file that cannot be read is not judged
        return None
    return _judged(obj_path, vectors, vertices)


def _drawn(obj_path: Path, size: int, orientation: str | None, vectors: np.ndarray, unusable: int) -> RenderResult:
    """The picture of what was read, or why there is none."""
    if vectors.shape[0] == 0:
        # An OBJ is text, so a foreign file does not raise here the way a
        # foreign STL does - it simply yields no faces. The weaker sniff
        # is the only thing that can tell "this is a PNG" from "this OBJ
        # holds a point cloud", and both are worth different words.
        return _not_a_model(obj_path) or RenderResult.skipped(
            SkipReason.NO_GEOMETRY, _no_faces_detail(unusable)
        )

    # The admin's correction stacks ON TOP of the format's own Y-up ->
    # Z-up turn (_triangles applied y_up_to_z_up already), on the final
    # geometry, exactly as the browser does.
    result = render_mesh_thumbnail(vectors, size, orientation)
    if unusable and result.ok:
        return RenderResult.rendered(result.image, _joined(result.note, _skipped_note(unusable)))
    if unusable and result.reason is not None:
        return RenderResult.skipped(result.reason, _joined(result.detail, _skipped_note(unusable)))
    return result


def _judged(obj_path: Path, vectors: np.ndarray, vertices: int) -> integrity.Verdict | None:
    """An OBJ's verdict, from what reading it found and its last line.
    None when the judgement fails: the picture is never lost over it."""
    try:
        size = obj_path.stat().st_size
        read = integrity.TextObj(vertices=vertices, faces=len(vectors), ends_inside=_ends_inside_a_line(obj_path, size))
        return integrity.judge_obj(obj_path, size, read, vectors)
    except Exception:  # noqa: BLE001 - a verdict is never worth a thumbnail
        return None


#: How much of an OBJ's end is read for its last line.
_TAIL_BYTES = 4096


def _ends_inside_a_line(obj_path: Path, size: int) -> bool:
    """Whether the file stops partway through a line: its last line has
    no line end after it, and is a vertex or a face that cannot be read
    (`v  1532.1733 1127.`, the 3ds Max export that stops at 8 MB)."""
    with obj_path.open("rb") as handle:
        handle.seek(max(0, size - _TAIL_BYTES))
        tail = handle.read()
    if not tail or tail.endswith((b"\n", b"\r")) or b"\n" not in tail:
        return False
    last = tail.rsplit(b"\n", 1)[1]
    prefix = last[:2]
    if prefix in _VERTEX_PREFIXES:
        fields = last.split()
        try:
            float(fields[1]), float(fields[2]), float(fields[3])
        except (IndexError, ValueError, OverflowError):
            return True
        return False
    if prefix in _FACE_PREFIXES:
        return _corner_indices(last, 1 << 62) is None
    return False


def _triangles(obj_path: Path) -> tuple[np.ndarray, int]:
    """(N, 3, 3) triangle-vertex array as the renderer wants it - Z-up,
    see mesh_render.y_up_to_z_up - and how many lines were unusable."""
    vectors, unusable, _vertices = _read(obj_path)
    return vectors, unusable


def _read(obj_path: Path) -> tuple[np.ndarray, int, int]:
    """_triangles, and how many vertices the file holds. A UTF-8 byte-order
    mark before the first line is passed over, as junk.mtllib_names passes
    it: a first `v` line behind one was dropped, and every face named the
    vertex after the one it meant."""
    coordinates = array("f")
    corners = array("i")
    unusable = 0

    with obj_path.open("rb") as handle:
        first = next(handle, b"").removeprefix(content_kinds.BYTE_ORDER_MARK)
        for line in chain((first,), handle):
            prefix = line[:2]
            if prefix in _VERTEX_PREFIXES:
                fields = line.split()
                try:
                    coordinates.extend(
                        (float(fields[1]), float(fields[2]), float(fields[3]))
                    )
                except (IndexError, ValueError, OverflowError):
                    coordinates.extend(_NAN3)
                    unusable += 1
            elif prefix in _FACE_PREFIXES:
                fan = _corner_indices(line, len(coordinates) // 3)
                if fan is None:
                    unusable += 1
                    continue
                for offset in range(1, len(fan) - 1):
                    corners.extend((fan[0], fan[offset], fan[offset + 1]))

    points = np.asarray(memoryview(coordinates)).reshape(-1, 3)
    faces = np.asarray(memoryview(corners)).reshape(-1, 3)
    if points.size == 0 or faces.size == 0:
        return np.empty((0, 3, 3), np.float32), unusable, len(points)

    # An index past the end of the vertex list is the one error that
    # cannot be caught while reading, because a face may legally precede
    # the vertices it names in a file with several groups.
    inside = ((faces >= 0) & (faces < len(points))).all(axis=1)
    # Rotated BEFORE the faces expand it: a shared-vertex mesh has
    # several times fewer vertices than the soup has corners, and on the
    # library's larger OBJs that difference is hundreds of megabytes.
    return y_up_to_z_up(points)[faces[inside]], unusable + int((~inside).sum()), len(points)


def load_obj_vectors(obj_path: Path) -> np.ndarray:
    """(N, 3, 3) triangle-vertex array for the 3D viewer's mesh route
    (webui/mesh_export.py), already turned Z-up like the thumbnail's -
    see mesh_render.y_up_to_z_up, so the 3D view and the thumbnail stand
    the same way up. Raises ValueError, with _no_faces_detail, when the
    file holds no usable face."""
    vectors, unusable = _triangles(obj_path)
    if vectors.shape[0] == 0:
        raise ValueError(_no_faces_detail(unusable))
    return vectors


def _corner_indices(line: bytes, vertex_count: int) -> list[int] | None:
    """Zero-based vertex indices for one `f` line, or None if the line
    cannot be read as a face at all."""
    fan: list[int] = []
    for token in line.split()[1:]:
        slash = token.find(b"/")
        raw = token if slash < 0 else token[:slash]
        try:
            index = int(raw)
        except ValueError:
            return None
        if index == 0:  # OBJ indices are 1-based; 0 names nothing
            return None
        fan.append(index - 1 if index > 0 else vertex_count + index)
    return fan if len(fan) >= 3 else None


def _not_a_model(obj_path: Path, conclusive_only: bool = False) -> RenderResult | None:
    """A RenderResult naming what the file really is, or None when the
    leading bytes give no evidence it is anything but an OBJ."""
    kind = sniff(obj_path, conclusive_only)
    if kind is None:
        return None
    return RenderResult.skipped(SkipReason.NOT_A_MODEL, f"{kind} with a .obj extension")


def _skipped_note(unusable: int) -> str:
    word = "line" if unusable == 1 else "lines"
    return f"skipped {unusable} unreadable {word}"


def _no_faces_detail(unusable: int) -> str:
    return f"no usable faces, {_skipped_note(unusable)}" if unusable else "no faces"


def _joined(first: str, second: str) -> str:
    return "; ".join(part for part in (first, second) if part)
