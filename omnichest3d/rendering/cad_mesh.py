"""STEP and IGES for the thumbnails and the 3D view: `.step`, `.stp`,
`.igs` and `.iges`, read by cascadio.

A CAD file holds exact surfaces and no triangles, so a CAD kernel has to
cut the surfaces into triangles first. cascadio is the smallest package
found that does: OpenCASCADE, the one open kernel, 22 MB installed, where
`cadquery-ocp` takes 407 MB for the same kernel and more code to write.

THE KERNEL RUNS IN A PROGRAM OF ITS OWN, which cascadio brings. It is given
the file's bytes, may open no file and no connection, and is stopped at the
time and the memory named in each call (Limits). So a file that makes the
kernel hang, crash or grow costs that one reading.

MEASURED on every STEP and IGES file of two libraries, 268 and 71:

  * All 268 STEP files are read, and all 71 IGES files.
  * 48 STEP files have an STL of their name beside them. Each has the STL's
    size and volume, and 46 stand the way the STL stands. So a model is
    drawn as its file has it, and nothing is turned.
  * PRECISION. At 0.01 mm the pictures are clean. At 0.1 mm one of eight
    shows nicks along an edge.
  * MEMORY follows the triangles and not the file: 2.2 MB of IGES took
    2.8 GB with every core, and 0.45 GB with one, for the same bytes of
    result. One core takes up to six times as long on such a file, and no
    longer on most. So a thumbnail is read with one core, beside the other
    models being drawn, and the 3D view, where somebody waits, with every
    core and then with one when the memory does not last.

A FILE THAT NEEDS TOO MUCH MEMORY OR TIME IS READ LESS FINELY, at 0.1 mm, and
says so (`CadMesh.coarse`): the 3D view tells its reader, and the Upright
download refuses, since people print that copy. No triangle is left out of
such a model; its curves are cut into fewer. One of the 339 files is such a
file: 48 MB of IGES with 18.8 million triangles, a mesh of 0.94 GB, which come
to 3 million at 0.1 mm.

COLORS. A STEP file may give each part, or each face, a color. The mesh keeps
them (`CadMesh.colours`), for the 3D view alone. An IGES file names colors
too, which cascadio does not pass on.
"""

from __future__ import annotations

import json
import struct
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from omnichest3d.config import RENDER_PEAK_RSS_RATIO
from omnichest3d.rendering.file_kind import sniff
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception, format_gb

_IGES_EXTS = frozenset({"igs", "iges"})
CAD_EXTS = frozenset({"step", "stp"}) | _IGES_EXTS

#: How far a triangle may lie from the surface it stands for, in
#: millimeters: as a rule, and in a file that needs too much memory.
FINE_MM = 0.01
COARSE_MM = 0.1
#: The largest angle between two neighboring triangles of a curve, in
#: radians: cascadio's own, and what Bambu Studio reads a STEP file with.
_ANGLE = 0.5

#: The most memory one file may take, whatever is free: the kernel for its
#: triangles, and then the drawing of them. 338 of the 339 files take 1.3 GB
#: at most.
MOST_MEMORY_BYTES = 4_000_000_000
#: The longest one reading may take: the hour that is cascadio's own limit.
_MOST_SECONDS = 3600.0

#: How long a second try at the full precision may take, with one core and so
#: less memory, while somebody waits for the 3D view.
_SECOND_TRY_SECONDS = 60.0

#: Millimeters in a unit of what cascadio returns: meters for STEP, as glTF
#: has it, but millimeters for IGES. 61 models that came in both formats
#: said so, each a thousand times larger as IGES. A new version of cascadio
#: may change it, which tests/unit/test_cad_mesh.py would say.
_MM_OF_STEP = 1000.0
_MM_OF_IGES = 1.0

#: A binary STL's bytes a triangle.
STL_TRIANGLE_BYTES = 50
#: How many colors one mesh can name: a byte of the mark each triangle
#: carries, 0 being none (webui/mesh_export.vectors_to_binary_stl).
_MOST_COLOURS = 255


@dataclass(frozen=True)
class Limits:
    """What one reading may take. Picklable: a worker process is given it."""

    #: Memory for the kernel's program, and then for drawing its triangles.
    memory_bytes: int = MOST_MEMORY_BYTES
    #: For all tries together.
    seconds: float = 540.0
    #: Whether the first try uses every core.
    all_cores: bool = False

    @property
    def triangles(self) -> int:
        """How many can be drawn in that memory."""
        return int(self.memory_bytes / RENDER_PEAK_RSS_RATIO / STL_TRIANGLE_BYTES)


class NotEnoughMemory(ValueError):
    """The file needs more memory than a reading may take now, even at the
    lower precision where that was allowed. Its text is for the log; each
    caller says it in its own words. A ValueError with one argument, so that
    it survives the way back from a worker process."""


class OverTheMost(NotEnoughMemory):
    """The same with MOST_MEMORY_BYTES allowed: more free memory would not
    help."""


class TooSlow(ValueError):
    """Reading the file took longer than it may."""


class HoldsNoMesh(ValueError):
    """The file was read, and holds no surface."""


class Colour(NamedTuple):
    rgb: int
    #: How opaque it is, 0 to 1.
    opacity: float


@dataclass(frozen=True)
class CadMesh:
    #: (N, 3, 3) in millimeters, in 32 bits.
    vectors: np.ndarray
    #: The color of each triangle, its number in `colours` and 1 more; 0
    #: for none.
    marks: np.ndarray
    #: The file's colors. Empty for a model in one color, which is drawn in
    #: gray as every other is.
    colours: tuple[Colour, ...] = field(default=())
    #: Read at the lower precision, for want of memory or time.
    coarse: bool = False


def limits_within(memory_bytes: int, seconds: float, *, all_cores: bool = False) -> Limits:
    """The limits of a file that may take `memory_bytes`, 0 for no limit but
    the most any may."""
    memory = min(MOST_MEMORY_BYTES, memory_bytes or MOST_MEMORY_BYTES)
    return Limits(memory_bytes=memory, seconds=seconds, all_cores=all_cores)


def render_cad_thumbnail(
    model_path: Path, size: int, orientation: str | None = None, *, limits: Limits | None = None
) -> RenderResult:
    kind = sniff(model_path, conclusive_only=True)
    if kind is not None:
        return RenderResult.skipped(SkipReason.NOT_A_MODEL, f"{kind} with a {model_path.suffix.lower()} extension")
    try:
        mesh = read_cad(model_path, limits)
    except OverTheMost as e:  # before the next one, which it is too
        return RenderResult.skipped(SkipReason.UNREADABLE, str(e))
    except NotEnoughMemory as e:
        # Tried again in each pass, as any other model over the render limit.
        return RenderResult.skipped(SkipReason.TOO_LARGE, str(e))
    except HoldsNoMesh as e:
        return RenderResult.skipped(SkipReason.NO_GEOMETRY, str(e))
    except Exception as e:  # noqa: BLE001 - one bad file must not stop a library-wide pass
        return RenderResult.skipped(SkipReason.UNREADABLE, describe_exception(e))
    return render_mesh_thumbnail(mesh.vectors, size, orientation)


def load_cad_vectors(model_path: Path) -> np.ndarray:
    """(N, 3, 3) triangles in millimeters, or an exception: a ValueError for
    every file that cannot be read."""
    return read_cad(model_path).vectors


def load_cad_exact(model_path: Path, limits: Limits | None = None) -> np.ndarray:
    """load_cad_vectors for a copy that people print: never at the lower
    precision, which is refused as NotEnoughMemory."""
    return read_cad(model_path, limits, coarse=False).vectors


def read_cad(model_path: Path, limits: Limits | None = None, *, coarse: bool = True) -> CadMesh:
    """The file's triangles and colors, at the full precision where the
    memory and the time last, and else at the lower one while `coarse`
    allows it."""
    limits = limits or Limits()
    is_iges = model_path.suffix.lower().lstrip(".") in _IGES_EXTS
    data = model_path.read_bytes()
    ends = time.monotonic() + limits.seconds
    # A third of the time is kept for the lower precision.
    fine_ends = ends - limits.seconds / 3 if coarse else ends
    given_up: float | None = None  # a precision that no other try would change
    failure: ValueError | None = None
    for precision in (FINE_MM, COARSE_MM) if coarse else (FINE_MM,):
        for all_cores in (True, False) if limits.all_cores else (False,):
            if precision == given_up:
                continue
            until = fine_ends if precision == FINE_MM else ends
            seconds = until - time.monotonic()
            if precision == FINE_MM and coarse and limits.all_cores and not all_cores:
                seconds = min(seconds, _SECOND_TRY_SECONDS)
            try:
                glb = _converted(data, is_iges, precision, all_cores, limits.memory_bytes, seconds)
                document, body = _glb_parts(glb)
                if _triangle_count(document) > limits.triangles:
                    given_up = precision
                    raise _out_of_memory(limits.memory_bytes)
            except NotEnoughMemory as e:
                failure = e
                continue
            except TooSlow as e:
                failure, given_up = e, precision
                continue
            mesh = _mesh(document, body, _MM_OF_IGES if is_iges else _MM_OF_STEP)
            return CadMesh(mesh.vectors, mesh.marks, mesh.colours, coarse=precision != FINE_MM)
    assert failure is not None
    raise failure


def _converted(
    data: bytes, is_iges: bool, precision: float, all_cores: bool, memory_bytes: int, seconds: float
) -> bytes:
    """The file as binary glTF. Every failure is a ValueError in plain
    words."""
    # Imported here, as assimp's binding is (rendering/assimp_thumbnail.py):
    # an installation without it loses four formats and still starts.
    import cascadio

    if seconds <= 0:
        raise TooSlow(_TOO_SLOW)
    try:
        return cascadio.load(
            data,
            file_type="iges" if is_iges else "step",
            tol_linear=precision,
            tol_angular=_ANGLE,
            use_parallel=all_cores,
            timeout=min(seconds, _MOST_SECONDS),
            memory_limit=memory_bytes,
        )
    except MemoryError:
        raise _out_of_memory(memory_bytes) from None
    except TimeoutError:
        raise TooSlow(_TOO_SLOW) from None
    except RuntimeError as e:
        raise ValueError(f"the CAD reader failed: {e}") from None


def _out_of_memory(memory_bytes: int) -> NotEnoughMemory:
    if memory_bytes >= MOST_MEMORY_BYTES:
        return OverTheMost(f"it needs more than {format_gb(MOST_MEMORY_BYTES)} of memory")
    return NotEnoughMemory("it needs more memory than it may take now")


_TOO_SLOW = "reading it took too long"


# --- binary glTF ---------------------------------------------------------------
#
# Only what cascadio writes: one buffer, triangles with an index, a matrix or
# a translation, rotation and scale on a node. assimp reads glTF too, but only
# from a file, and without the materials.

_NUMBER = {5121: "u1", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
_WIDTH = {"SCALAR": 1, "VEC3": 3}
_TRIANGLES = 4


def _glb_parts(glb: bytes) -> tuple[dict[str, Any], memoryview]:
    (length,) = struct.unpack_from("<I", glb, 12)
    document = json.loads(glb[20 : 20 + length])
    return document, memoryview(glb)[20 + length + 8 :]


def _primitives(document: dict[str, Any]) -> Iterator[tuple[dict[str, Any], np.ndarray]]:
    """Each run of triangles with its place in the model. An assembly names
    one part in several places."""
    nodes = document.get("nodes", [])
    scenes = document.get("scenes") or [{}]
    waiting = [(root, np.eye(4)) for root in reversed(scenes[document.get("scene", 0)].get("nodes", []))]
    while waiting:
        index, above = waiting.pop()
        node = nodes[index]
        placed = above @ _placing(node)
        if "mesh" in node:
            for primitive in document["meshes"][node["mesh"]]["primitives"]:
                if primitive.get("mode", _TRIANGLES) == _TRIANGLES and "indices" in primitive:
                    yield primitive, placed
        waiting.extend((child, placed) for child in reversed(node.get("children", [])))


def _triangle_count(document: dict[str, Any]) -> int:
    return sum(document["accessors"][primitive["indices"]]["count"] // 3 for primitive, _ in _primitives(document))


def _placing(node: dict[str, Any]) -> np.ndarray:
    if "matrix" in node:
        return np.array(node["matrix"], dtype=np.float64).reshape(4, 4).T
    placing = np.eye(4)
    if "rotation" in node:
        x, y, z, w = node["rotation"]
        placing[:3, :3] = [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    if "scale" in node:
        placing[:3, :3] *= np.array(node["scale"], dtype=np.float64)
    if "translation" in node:
        placing[:3, 3] = node["translation"]
    return placing


def _numbers(document: dict[str, Any], body: memoryview, index: int) -> np.ndarray:
    accessor = document["accessors"][index]
    view = document["bufferViews"][accessor["bufferView"]]
    dtype, width = np.dtype(_NUMBER[accessor["componentType"]]), _WIDTH[accessor["type"]]
    start = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    stride = view.get("byteStride") or dtype.itemsize * width
    rows = np.ndarray((accessor["count"], width), dtype, body, start, (stride, dtype.itemsize))
    return rows if width > 1 else rows[:, 0]


def _mesh(document: dict[str, Any], body: memoryview, millimeters: float) -> CadMesh:
    found = list(_primitives(document))
    count = _triangle_count(document)
    if not count:
        raise HoldsNoMesh("the file holds no surface to draw")
    vectors = np.empty((count, 3, 3), dtype=np.float32)
    paints: list[Colour | None] = []
    counts: list[int] = []
    at = 0
    for primitive, placed in found:
        corners = _numbers(document, body, primitive["indices"]).astype(np.int64)
        corners = corners[: len(corners) // 3 * 3].reshape(-1, 3)
        points = _numbers(document, body, primitive["attributes"]["POSITION"]).astype(np.float64)
        points = (points @ placed[:3, :3].T + placed[:3, 3]) * millimeters
        if np.linalg.det(placed[:3, :3]) < 0:  # mirrored, which turns it inside out
            corners = corners[:, ::-1]
        vectors[at : at + len(corners)] = points[corners]
        at += len(corners)
        paints.append(_paint(document, primitive))
        counts.append(len(corners))
    numbers, colours = _numbered(paints, counts)
    return CadMesh(vectors, np.repeat(np.array(numbers, dtype=np.uint16), counts), colours)


def _paint(document: dict[str, Any], primitive: dict[str, Any]) -> Colour | None:
    if "material" not in primitive:
        return None
    look = document["materials"][primitive["material"]].get("pbrMetallicRoughness", {})
    red, green, blue, opacity = look.get("baseColorFactor", (1.0, 1.0, 1.0, 1.0))
    return Colour(_channel(red) << 16 | _channel(green) << 8 | _channel(blue), round(min(1.0, max(0.0, opacity)), 3))


def _channel(linear: float) -> int:
    """glTF states a color in linear light, and a web page in sRGB."""
    linear = min(1.0, max(0.0, linear))
    return round(255 * (12.92 * linear if linear <= 0.0031308 else 1.055 * linear ** (1 / 2.4) - 0.055))


def _numbered(paints: list[Colour | None], counts: list[int]) -> tuple[list[int], tuple[Colour, ...]]:
    """A number for each run of triangles, and the colors the numbers stand
    for: the one on the most triangles first, and none for a model that has
    fewer than two looks. Of more colors than a mark can name, each of the
    rest takes the nearest one kept."""
    held: dict[Colour | None, int] = {}
    for paint, count in zip(paints, counts, strict=True):
        held[paint] = held.get(paint, 0) + count
    colours = sorted((paint for paint in held if paint is not None), key=lambda paint: -held[paint])
    if len(held) < 2 or not colours:
        return [0] * len(paints), ()
    kept = colours[:_MOST_COLOURS]
    number: dict[Colour | None, int] = {None: 0} | {paint: at for at, paint in enumerate(kept, 1)}
    for paint in colours[_MOST_COLOURS:]:
        number[paint] = 1 + min(range(len(kept)), key=lambda at: _apart(paint, kept[at]))
    return [number[paint] for paint in paints], tuple(kept)


def _apart(one: Colour, other: Colour) -> int:
    return sum(((one.rgb >> shift & 255) - (other.rgb >> shift & 255)) ** 2 for shift in (0, 8, 16))
