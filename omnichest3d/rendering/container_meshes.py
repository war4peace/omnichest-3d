"""Six model formats that carry their mesh inside a container: each is
unpacked into triangles and drawn as an STL is, and opens in the 3D view
through the same loader.

Every reader was written against the real files in two libraries, all of
them opened first:

  * `.ags`, each beside the `(Supported).stl` it was exported to: a
    support layout, JSON. The model's mesh is
    `ModifiedMeshDataBase64Gz`, gzip in base64: a vertex count, the
    vertices as float32, an index count, the indices, and a normal per
    vertex. It is the model alone, tilted and lifted as it will print;
    the supports are kept as control points and radii, not triangles, so
    they are not drawn.
  * `.3dxml`, 58 files in one pack, all from SolidWorks 2014: a zip
    whose manifest names the product structure, which names the
    tessellated parts. Each part is XML: polygonal reps, each a vertex
    buffer and faces given as triangles, strips or fans. Every real file
    is one part with no placements; a file placing parts
    (`Instance3D`) is refused rather than drawn with its parts heaped at
    the origin.
  * `.amf`, 12 files, every one zipped, which is why assimp refused
    them. Objects hold vertices and triangles; a constellation places
    instances of them on the plate. Six were written by Slic3r or
    PrusaSlicer, which write rotations in radians and apply them about
    x, then y, then z; the standard says degrees, and no other real
    file rotates anything.
  * MakerBot's `.thing`, 7 files: a zip of STLs and a `manifest.json`
    placing each instance with a 4x4 matrix, inches and scale included.
  * `.chitubox`, 16,242 files: CHITUBOX's project. Every object's mesh,
    and every support's, is plain float32 triangles, found by its
    offset. It is drawn as CHITUBOX shows it, each object in its place
    and with its supports.
  * Simplify3D's `.factory`, 1,586 files: a run of zlib-compressed
    entries, each model a binary STL already turned, scaled and set in
    its place. It is drawn without its supports: it holds two kinds, and
    nothing found says which Simplify3D shows.

WHICH WAY IS UP was decided by drawing real files both ways: see
Y_UP_EXTS.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from array import array
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

import numpy as np

from omnichest3d import content_kinds
from omnichest3d.config import render_cost_bytes
from omnichest3d.rendering.file_kind import sniff
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail, y_up_to_z_up
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception
from omnichest3d.rendering.stl_thumbnail import load_stl_vectors

CONTAINER_EXTS = frozenset({"ags", "3dxml", "amf", "thing", "chitubox", "factory"})

#: The formats whose real files stand only when turned a quarter, as an
#: OBJ does: `.ags` alone. It lays its model out with Y up, the supports
#: running down Y to the plate at 0 and the model lifted
#: `ModelBaseOffsetY`; drawn both ways, its figures stood only turned.
#: The other five stand as stored: a `.3dxml`'s washers lie flat and its
#: screws stand on their heads, and AMF, `.thing`, `.chitubox` and
#: `.factory` are slicer plates.
#: Every placed AMF instance rests on the plate at exactly z = 0 with
#: the rotations taken x first; taken z first, one sinks 0.05 mm below.
Y_UP_EXTS = frozenset({"ags"})

#: What a container may unpack and place, counted once for the whole file
#: as it is read, before anything is built of it (_Allowance). Every size
#: guard holds a model's file size at its format's weight against the
#: render limit, and a container's size says little of what it holds:
#: gzip packs zeros a thousand to one, and one part may be placed
#: thousands of times. A file of one megabyte took its worker four
#: gigabytes. So a container may hold what its size was counted as, with
#: room that no real one comes near.
#:
#: Unpacked, in all: 32 times the file, at least 32 MB and at most 1 GB.
#: The 198 real files in two libraries unpack to at most 10.6 times their
#: size, a 3DXML of 0.85 MB whose part is 9 MB; a zipped AMF to ten
#: times, an `.ags`'s mesh to 1.2. The largest is an AMF's document of
#: 120 MB.
_UNPACKED_PER_BYTE = 32
_UNPACKED_AT_LEAST = 32 << 20
_MAX_UNPACKED = 1 << 30
#: Placed, in all: four times the triangles the size guards counted the
#: file as (config.render_cost_bytes, in binary-STL bytes of 50 a
#: triangle), and at least two million, which draw in about 0.6 GB. The
#: real files place at most 1.46 times what they were counted as, a
#: zipped AMF of 110 KB, and those of 1 MB or more at most 1.005; the
#: most any places is 800,532 triangles, an `.ags` of 21 MB.
_PLACED_TIMES_COUNTED = 4
_PLACED_AT_LEAST = 2_000_000
#: A binary STL's bytes a triangle, which render_cost_bytes counts in.
_STL_TRIANGLE_BYTES = 50
#: How much is unpacked at a time.
_PIECE = 1 << 20


class NotDrawable(ValueError):
    """The file opened, but holds its mesh in a shape this does not
    read."""


class HoldsNoMesh(NotDrawable):
    """The file opened, and holds no mesh to draw."""


class _Allowance:
    """What one file may unpack and place (_UNPACKED_PER_BYTE,
    _PLACED_TIMES_COUNTED), drawn on as it is read. Past either, the
    file is refused, a failure that stands as an unreadable file's
    does: the same bytes always hold the same."""

    def __init__(self, model_path: Path, ceiling: int | None = None) -> None:
        size = os.stat(model_path).st_size
        ext = model_path.suffix.lower().lstrip(".")
        most = _MAX_UNPACKED if ceiling is None else ceiling
        self.most_unpacked = min(most, max(_UNPACKED_AT_LEAST, size * _UNPACKED_PER_BYTE))
        counted = _PLACED_TIMES_COUNTED * render_cost_bytes(ext, size) // _STL_TRIANGLE_BYTES
        self.most_placed = max(_PLACED_AT_LEAST, counted)
        self.unpacked = 0
        self.placed = 0

    def unpack(self, count: int) -> None:
        self.unpacked += count
        if self.unpacked > self.most_unpacked:
            raise NotDrawable(
                f"the file unpacks to more than {self.most_unpacked / 1e6:,.0f} MB, "
                "far more than any real one of its size"
            )

    def place(self, triangles: int) -> None:
        self.placed += triangles
        if self.placed > self.most_placed:
            raise NotDrawable(
                f"the file places more than {self.most_placed:,} triangles, far more than any real one of its size"
            )

    def left(self) -> int:
        return self.most_unpacked - self.unpacked

    def read(self, stream: BinaryIO, into: BinaryIO | None = None) -> bytearray:
        """All of `stream`, a piece at a time, each drawn on before the
        next is read; written to `into` when given, and then not kept."""
        data = bytearray()
        while piece := stream.read(min(_PIECE, self.left() + 1)):
            self.unpack(len(piece))
            if into is None:
                data += piece
            else:
                into.write(piece)
        return data


class _Counted:
    """A zip entry read as a stream, its bytes drawn on as they come:
    for an AMF's document, which is parsed as it is read."""

    def __init__(self, stream: BinaryIO, allowance: _Allowance) -> None:
        self._stream = stream
        self._allowance = allowance

    def read(self, size: int = -1) -> bytes:
        piece = self._stream.read(min(_PIECE, self._allowance.left() + 1) if size < 0 else size)
        self._allowance.unpack(len(piece))
        return piece


#: A part's triangles, and how it is placed: None as it is stored.
_Placement = tuple[np.ndarray, Callable[[np.ndarray], np.ndarray] | None]


def _joined(placements: list[_Placement], allowance: _Allowance) -> np.ndarray:
    """Every placement of a part, as one array of float32: counted
    against the allowance before it is made, each placement written
    into it in turn. A part placed many times is read once and held once;
    each placement used to be a copy of its own, all joined as float64
    and then turned, which held them three times."""
    allowance.place(sum(len(part) for part, _ in placements))
    vectors = np.empty((sum(len(part) for part, _ in placements), 3, 3), dtype=np.float32)
    at = 0
    for part, place in placements:
        vectors[at : at + len(part)] = part if place is None else place(part)
        at += len(part)
    return vectors


def render_container_thumbnail(model_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    foreign = _not_a_model(model_path)
    if foreign is not None:
        return foreign
    try:
        vectors = load_container_vectors(model_path)
    except HoldsNoMesh as e:
        return RenderResult.skipped(SkipReason.NO_GEOMETRY, str(e))
    except NotDrawable as e:
        return RenderResult.skipped(SkipReason.UNREADABLE, str(e))
    except Exception as e:  # noqa: BLE001 - one bad file must not stop a library-wide pass
        return RenderResult.skipped(SkipReason.UNREADABLE, describe_exception(e))
    if vectors.shape[0] == 0:
        return RenderResult.skipped(SkipReason.NO_GEOMETRY, "the file holds no triangles")
    return render_mesh_thumbnail(vectors, size, orientation)


def load_container_vectors(model_path: Path) -> np.ndarray:
    """(N, 3, 3) triangles, Z up - or an exception. Shared with the 3D
    view's mesh route (webui/mesh_export.py)."""
    ext = model_path.suffix.lower().lstrip(".")
    vectors = _READERS[ext](model_path).astype(np.float32, copy=False)
    return y_up_to_z_up(vectors) if ext in Y_UP_EXTS else vectors


# --- .ags ----------------------------------------------------------------------


def _ags(model_path: Path) -> np.ndarray:
    allowance = _Allowance(model_path)
    with open(model_path, "rb") as layout:
        packed = json.load(layout).get("ModifiedMeshDataBase64Gz")
    if not packed:
        raise HoldsNoMesh("the support layout holds no mesh of its own")
    try:
        raw = _gunzipped(base64.b64decode(packed, validate=True), allowance)
    except (binascii.Error, zlib.error) as e:
        raise NotDrawable(f"the support layout's mesh does not unpack ({e})") from e
    vertices, at = _counted(raw, 0, "<f4", 3)
    indices, at = _counted(raw, at, "<i4", 1)
    normals, at = _counted(raw, at, "<f4", 3)
    if at != len(raw) or len(normals) != len(vertices) or len(indices) % 3:
        raise NotDrawable("the support layout's mesh is not laid out as a vertex list, indices and normals")
    if len(indices) and (indices.min() < 0 or indices.max() >= len(vertices)):
        raise NotDrawable("the support layout's mesh indexes past its vertices")
    allowance.place(len(indices) // 3)
    return vertices[indices.reshape(-1, 3)]


def _gunzipped(packed: bytes, allowance: _Allowance) -> bytearray:
    """A gzip stream unpacked a piece at a time, each drawn on before the
    next: gzip.decompress unpacked it whole, and only then was its size
    asked. Every member, as gzip.decompress reads them."""
    raw = bytearray()
    rest = packed
    while rest:
        unpacking = zlib.decompressobj(zlib.MAX_WBITS | 16)
        while True:
            piece = unpacking.decompress(rest, min(_PIECE, allowance.left() + 1))
            allowance.unpack(len(piece))
            raw += piece
            rest = unpacking.unconsumed_tail
            if unpacking.eof or not (rest or piece):
                break
        if not unpacking.eof:
            raise zlib.error("the gzip stream ends early")
        rest = unpacking.unused_data
    return raw


def _counted(raw: bytes, at: int, dtype: str, width: int) -> tuple[np.ndarray, int]:
    """A u32 count, then that many items of `width` values each."""
    if at + 4 > len(raw):
        raise NotDrawable("the support layout's mesh ends early")
    count = int.from_bytes(raw[at : at + 4], "little")
    values = count * width
    end = at + 4 + values * 4
    if end > len(raw):
        raise NotDrawable("the support layout's mesh ends early")
    array = np.frombuffer(raw, dtype, values, at + 4)
    return (array.reshape(-1, 3) if width == 3 else array), end


# --- .3dxml ----------------------------------------------------------------------

_3DXML = "{http://www.3ds.com/xsd/3DXML}"
_XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


def _3dxml(model_path: Path) -> np.ndarray:
    allowance = _Allowance(model_path)
    with zipfile.ZipFile(model_path) as archive:
        manifest = ET.fromstring(_entry(archive, "Manifest.xml", allowance))
        root_name = manifest.findtext("Root")
        if not root_name:
            raise NotDrawable("the 3DXML manifest names no product structure")
        structure = ET.fromstring(_entry(archive, root_name, allowance)).find(f"{_3DXML}ProductStructure")
        if structure is None:
            raise HoldsNoMesh("the 3DXML file holds no product structure")
        if structure.find(f"{_3DXML}Instance3D") is not None:
            raise NotDrawable("a 3DXML assembly, whose parts' places this does not read")
        # A part named again is read once: one named 3,000 times was
        # read 3,000 times.
        reps: dict[str, list[np.ndarray]] = {}
        parts: list[_Placement] = []
        for rep in structure.iter(f"{_3DXML}ReferenceRep"):
            if rep.get("format") != "TESSELLATED":
                continue
            name = rep.get("associatedFile", "").removeprefix("urn:3DXML:")
            if name not in reps:
                reps[name] = _3dxml_reps(ET.fromstring(_entry(archive, name, allowance)))
            parts.extend((part, None) for part in reps[name])
    if not parts:
        raise HoldsNoMesh("the 3DXML file holds no tessellated part")
    return _joined(parts, allowance)


def _3dxml_reps(document: ET.Element) -> list[np.ndarray]:
    found = []
    for rep in document.iter(f"{_3DXML}Rep"):
        if rep.get(_XSI_TYPE) != "PolygonalRepType":
            continue
        positions = rep.findtext(f"{_3DXML}VertexBuffer/{_3DXML}Positions")
        if not positions:
            continue
        vertices = np.array(positions.replace(",", " ").split(), dtype=np.float64).reshape(-1, 3)
        triangles = []
        for face in rep.iter(f"{_3DXML}Face"):
            triangles.extend(_3dxml_face(face))
        if triangles:
            indices = np.array(triangles, dtype=np.int64)
            if indices.max() >= len(vertices):
                raise NotDrawable("a 3DXML face indexes past its vertices")
            found.append(vertices[indices])
    return found


def _3dxml_face(face: ET.Element) -> list[tuple[int, int, int]]:
    """A face's triangles from its three spellings: a flat list of
    triangles, strips, and fans, the last two comma-separated runs."""
    triangles = []
    flat = [int(i) for i in face.get("triangles", "").split()]
    triangles.extend(zip(flat[0::3], flat[1::3], flat[2::3], strict=False))
    for strip in face.get("strips", "").split(","):
        run = [int(i) for i in strip.split()]
        for k in range(len(run) - 2):
            # Every other triangle of a strip is wound the other way.
            triangles.append((run[k], run[k + 1], run[k + 2]) if k % 2 == 0 else (run[k + 1], run[k], run[k + 2]))
    for fan in face.get("fans", "").split(","):
        run = [int(i) for i in fan.split()]
        triangles.extend((run[0], run[k], run[k + 1]) for k in range(1, len(run) - 1))
    return triangles


# --- .amf ----------------------------------------------------------------------

#: What one unit of each of AMF's units is in millimetres.
_AMF_UNITS = {"millimeter": 1.0, "inch": 25.4, "feet": 304.8, "meter": 1000.0, "micron": 0.001}


def _amf(model_path: Path) -> np.ndarray:
    allowance = _Allowance(model_path)
    with open(model_path, "rb") as head:
        zipped = head.read(4) == b"PK\x03\x04"
    if zipped:
        with zipfile.ZipFile(model_path) as archive:
            names = [info for info in archive.infolist() if not info.is_dir()]
            if not names:
                raise HoldsNoMesh("the AMF zip is empty")
            with archive.open(names[0]) as document:
                return _amf_document(_Counted(document, allowance), allowance)
    with open(model_path, "rb") as document:
        return _amf_document(document, allowance)


def _amf_document(document, allowance: _Allowance) -> np.ndarray:
    """Streamed, element by element: the largest real AMF holds 288,000
    vertices and 594,000 triangles, which as a tree would cost gigabytes.
    Each object's numbers are kept as flat arrays of them, 24 bytes a
    vertex and as many a triangle, where tuples of Python numbers took
    about 600 bytes a triangle."""
    scale, radians = 1.0, False
    objects: dict[str, np.ndarray] = {}
    instances: list[tuple[str, dict[str, float]]] = []
    vertices = array("d")
    triangles = array("q")
    for event, element in ET.iterparse(document, events=("start", "end")):
        tag = element.tag.rpartition("}")[2]
        if event == "start":
            if tag == "amf":
                scale = _AMF_UNITS.get(element.get("unit", "millimeter").lower(), 1.0)
            elif tag == "object":
                vertices, triangles = array("d"), array("q")
            continue
        if tag == "coordinates":
            values = _children(element)
            vertices.extend((float(values["x"]), float(values["y"]), float(values["z"])))
            element.clear()
        elif tag == "triangle":
            values = _children(element)
            triangles.extend((int(values["v1"]), int(values["v2"]), int(values["v3"])))
            element.clear()
        elif tag in ("vertices", "volume"):
            element.clear()
        elif tag == "object":
            objects[element.get("id", "")] = _amf_object(vertices, triangles)
            element.clear()
        elif tag == "metadata" and element.get("type") in ("slic3rpe_amf_version", "cad"):
            named = element.get("type") == "slic3rpe_amf_version" or "slic3r" in (element.text or "").lower()
            radians = radians or named
        elif tag == "instance":
            fields = {name: float(text or 0) for name, text in _children(element).items()}
            instances.append((element.get("objectid", ""), fields))
            element.clear()
    placements: list[_Placement] = [
        (objects[name], _amf_placing(fields, radians, scale)) for name, fields in instances if name in objects
    ]
    if not placements:
        placements = [(vectors, _amf_placing(None, radians, scale)) for vectors in objects.values()]
    if not placements:
        raise HoldsNoMesh("the AMF document holds no object")
    return _joined(placements, allowance)


def _children(element: ET.Element) -> dict[str, str | None]:
    """An element's children by their names, any namespace dropped."""
    return {child.tag.rpartition("}")[2]: child.text for child in element}


def _amf_object(vertices: array, triangles: array) -> np.ndarray:
    if not triangles:
        return np.empty((0, 3, 3))
    points = np.frombuffer(vertices, dtype=np.float64).reshape(-1, 3)
    indices = np.frombuffer(triangles, dtype=np.int64).reshape(-1, 3)
    if indices.min() < 0 or indices.max() >= len(points):
        raise NotDrawable("an AMF triangle indexes past its object's vertices")
    return points[indices]


def _amf_placing(
    fields: dict[str, float] | None, radians: bool, scale: float
) -> Callable[[np.ndarray], np.ndarray]:
    """How an object is placed: by an instance's fields, or as it is
    stored when there are none; in the document's unit either way."""
    if fields is None:
        return lambda vectors: vectors * scale
    return lambda vectors: _amf_placed(vectors, fields, radians) * scale


def _amf_placed(vectors: np.ndarray, fields: dict[str, float], radians: bool) -> np.ndarray:
    """One instance: mirrored, scaled, turned about x, then y, then z,
    and moved, as PrusaSlicer places it."""
    turn = (lambda angle: angle) if radians else math.radians
    rx, ry, rz = (turn(fields.get(axis, 0.0)) for axis in ("rx", "ry", "rz"))
    uniform = fields.get("scale", 1.0)
    stretch = np.diag([fields.get(f"scale{axis}", uniform) * fields.get(f"mirror{axis}", 1.0) for axis in "xyz"])
    matrix = _rotation_z(rz) @ _rotation_y(ry) @ _rotation_x(rx) @ stretch
    offset = np.array([fields.get("deltax", 0.0), fields.get("deltay", 0.0), fields.get("deltaz", 0.0)])
    return vectors @ matrix.T + offset


def _rotation_x(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def _rotation_y(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _rotation_z(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


# --- .thing ----------------------------------------------------------------------


def _thing(model_path: Path) -> np.ndarray:
    allowance = _Allowance(model_path)
    with zipfile.ZipFile(model_path) as archive:
        members = {info.filename: info for info in archive.infolist()}
        manifest = json.loads(_entry(archive, "manifest.json", allowance)) if "manifest.json" in members else {}
        matrices = {
            name: np.array(entry.get("matrix"), dtype=np.float64)
            for name, entry in (manifest.get("transformations") or {}).items()
        }
        placements = [
            (instance.get("object"), matrices.get(instance.get("xform")))
            for instance in (manifest.get("instances") or {}).values()
        ]
        if not placements:
            placements = [(name, None) for name in members if name.lower().endswith(".stl")]
        meshes: dict[str, np.ndarray] = {}
        placed: list[_Placement] = []
        for name, matrix in placements:
            if name not in members:
                continue
            if name not in meshes:
                meshes[name] = _thing_stl(archive, members[name], allowance)
            moved = matrix is not None and matrix.shape == (4, 4)
            placed.append((meshes[name], _thing_placing(matrix) if moved else None))
    if not placed:
        raise HoldsNoMesh("the .thing holds no STL its manifest places")
    return _joined(placed, allowance)


def _thing_placing(matrix: np.ndarray) -> Callable[[np.ndarray], np.ndarray]:
    return lambda vectors: vectors.astype(np.float64) @ matrix[:3, :3].T + matrix[:3, 3]


def _thing_stl(archive: zipfile.ZipFile, member: zipfile.ZipInfo, allowance: _Allowance) -> np.ndarray:
    """One STL from the zip, read by the tool's own STL reader, which
    reads text, binary and damaged files as it does on the share.

    Unpacked into a temporary file that has no name: the system removes
    it as it is closed, or as the worker ends however it ends. Each STL
    was written into a temporary folder that stayed while the others
    were read, and a worker killed meanwhile left them there; the
    temporary folder is memory on the server's machine and the
    container's own layer under Docker. Read again through the worker's
    own handle on it."""
    with archive.open(member) as packed, tempfile.TemporaryFile(prefix="omnichest-thing-") as unpacked:
        allowance.read(packed, into=unpacked)
        unpacked.flush()
        return load_stl_vectors(Path(f"/proc/self/fd/{unpacked.fileno()}"))


# --- .chitubox -------------------------------------------------------------------

_CHITUBOX_MAGIC = b"\x43\x12\x23\xab"
_CHITUBOX_SUPPORT_MAGIC = 0xEA342389
#: The header, of which the first 24 bytes are used.
_CHITUBOX_HEADER_BYTES = 412
#: Where an object's support block starts, when it has none.
_CHITUBOX_NO_SUPPORTS = (0, 0xFFFFFFFF)
#: Three corners of three float32, and no normal.
_CHITUBOX_TRIANGLE_BYTES = 36

#: The fields a drawing needs, of records the same in all three layouts
#: found. `x` and `y` are the object's place on the plate, `lift` the
#: height its model's lowest point stands at.
_CHITUBOX_OBJECT = np.dtype(
    {
        "names": ["x", "y", "lift", "supports", "start", "length"],
        "formats": ["<f4", "<f4", "<f4", "<u4", "<u4", "<u4"],
        "offsets": [256, 260, 264, 268, 272, 276],
        "itemsize": 680,
    }
)
_CHITUBOX_SUPPORT = np.dtype(
    {
        "names": ["magic", "start", "length"],
        "formats": ["<u4", "<u4", "<u4"],
        "offsets": [0, 40, 44],
        "itemsize": 72,
    }
)


def _chitubox(model_path: Path) -> np.ndarray:
    """Every object's mesh and its supports', in the file's order, which
    is the order CHITUBOX exports them to an STL in, moved to its place.

    Read into one array of the size they come to: the largest real file
    is 1.38 GB, and joining its parts afterwards would hold it twice."""
    with open(model_path, "rb") as project:
        size = os.fstat(project.fileno()).st_size
        objects = _chitubox_objects(project, size)
        total = sum(length for _, blocks in objects for _, length in blocks)
        if not total:
            raise HoldsNoMesh("the CHITUBOX project holds no model")
        if total > size:
            # No real file names a byte twice; a damaged table that did
            # could ask for any amount of memory.
            raise NotDrawable("the CHITUBOX project's meshes overlap")
        vectors = np.empty((total // _CHITUBOX_TRIANGLE_BYTES, 3, 3), dtype="<f4")
        raw = vectors.reshape(-1).view(np.uint8)
        at = 0
        for place, blocks in objects:
            first = at
            for start, length in blocks:
                project.seek(start)
                if project.readinto(raw[at : at + length]) != length:
                    raise NotDrawable("the CHITUBOX project ended while it was read")
                at += length
            model_end = first + blocks[0][1]
            placed = vectors[first // _CHITUBOX_TRIANGLE_BYTES : at // _CHITUBOX_TRIANGLE_BYTES]
            model = vectors[first // _CHITUBOX_TRIANGLE_BYTES : model_end // _CHITUBOX_TRIANGLE_BYTES]
            x, y, lift = place
            # The model's lowest point, not its supports', stands at the
            # lift: that rests the supports' feet on the plate at z = 0.
            placed += np.array([x, y, lift - _lowest(model)], dtype=np.float32)
    return vectors


def _chitubox_objects(
    project: BinaryIO, size: int
) -> list[tuple[tuple[float, float, float], list[tuple[int, int]]]]:
    """Each object's place, and the (start, length) of its blocks of
    triangles: its model's, then its supports', every one checked
    against the file's size."""
    header = project.read(24)
    if len(header) < 24 or not header.startswith(_CHITUBOX_MAGIC):
        raise NotDrawable("the file does not start as a CHITUBOX project does")
    count = int.from_bytes(header[4:8], "little")
    table = int.from_bytes(header[8:12], "little")
    if not count or not table:
        raise HoldsNoMesh("the CHITUBOX project holds no model")
    if table < _CHITUBOX_HEADER_BYTES:
        raise NotDrawable("the CHITUBOX project's object table sits inside its header")
    objects = []
    for entry in _chitubox_table(project, size, table, count, _CHITUBOX_OBJECT, "the object table"):
        if not entry["length"]:
            continue  # nothing for its supports to hold up
        blocks = _chitubox_blocks(entry["start"], entry["length"], size, "a model")
        supports = int(entry["supports"])
        if supports not in _CHITUBOX_NO_SUPPORTS:
            blocks += _chitubox_supports(project, size, supports)
        objects.append(((float(entry["x"]), float(entry["y"]), float(entry["lift"])), blocks))
    return objects


def _chitubox_supports(project: BinaryIO, size: int, block: int) -> list[tuple[int, int]]:
    """Where an object's supports keep their triangles. Each support's
    record says, whatever the layout; what else the block holds differs
    between them."""
    count, table = (
        int(n) for n in _chitubox_table(project, size, block, 2, np.dtype("<u4"), "a support block")
    )
    if not count:
        return []
    records = _chitubox_table(project, size, table, count, _CHITUBOX_SUPPORT, "a support table")
    # Three real files end their table with six to eight blank records.
    records = records[records.view(np.uint8).reshape(count, -1).any(axis=1)]
    if (records["magic"] != _CHITUBOX_SUPPORT_MAGIC).any():
        raise NotDrawable("a support in the CHITUBOX project is not laid out as any known one")
    records = records[records["length"] > 0]
    return _chitubox_blocks(records["start"], records["length"], size, "a support")


def _chitubox_table(
    project: BinaryIO, size: int, start: int, count: int, record: np.dtype, what: str
) -> np.ndarray:
    length = count * record.itemsize
    if start + length > size:
        raise NotDrawable(_chitubox_ends_early(what, start + length, size))
    project.seek(start)
    return np.frombuffer(project.read(length), record)


def _chitubox_blocks(starts, lengths, size: int, what: str) -> list[tuple[int, int]]:
    """Blocks of triangles, checked, those that follow one another in the
    file joined into one read: a project holds thousands of supports, and
    each is a few kilobytes."""
    starts = np.atleast_1d(starts).astype(np.int64)
    lengths = np.atleast_1d(lengths).astype(np.int64)
    if not len(starts):
        return []
    if (lengths % _CHITUBOX_TRIANGLE_BYTES).any():
        raise NotDrawable(f"{what} in the CHITUBOX project is not whole triangles")
    ends = starts + lengths
    if ends.max() > size:
        raise NotDrawable(_chitubox_ends_early(what, int(ends.max()), size))
    first = np.flatnonzero(np.concatenate(([True], starts[1:] != ends[:-1])))
    last = np.concatenate((first[1:], [len(starts)])) - 1
    return list(zip(starts[first].tolist(), (ends[last] - starts[first]).tolist(), strict=True))


def _chitubox_ends_early(what: str, end: int, size: int) -> str:
    return (
        f"the CHITUBOX project is cut short or damaged: {what} would end at byte {end:,}, the file at {size:,}"
    )


def _lowest(model: np.ndarray) -> float:
    """The lowest Z, of the corners that are numbers: one that is not
    would take the whole object with it, where the renderer drops only
    its own triangle."""
    heights = model[:, :, 2]
    lowest = heights.min()
    if not np.isfinite(lowest):
        heights = heights[np.isfinite(heights)]
        lowest = heights.min() if heights.size else 0.0
    return float(lowest)


# --- shared ----------------------------------------------------------------------


# --- .factory --------------------------------------------------------------------

#: The most bytes zlib makes out of one. A stated size beyond it is false.
_ZLIB_MOST = 1032
#: The longest name an entry may have, in bytes. The real ones are short:
#: `/Models/Model12.info` is 40.
_FACTORY_NAME_BYTES = 1024
#: The most a project's STLs may come to. The largest real one's come to
#: 1.26 GB, and the next largest one's to under 100 MB.
_FACTORY_MOST_UNPACKED = 2 << 30
#: How many damaged models a refusal names before it only counts them.
_FACTORY_NAMED = 10

_STL_HEADER_BYTES = 84
#: A binary STL's record, of which a drawing needs the three corners.
_STL_CORNERS = np.dtype({"names": ["corners"], "formats": [("<f4", (3, 3))], "offsets": [12], "itemsize": 50})


def _factory(model_path: Path) -> np.ndarray:
    """Every model on the plate, as it is stored. **The move, scale and
    turn its `.info` names are in its STL already**: applied again, they
    would turn it twice.

    One damaged model refuses the project, and is named: the sound ones
    alone look like a whole plate."""
    with open(model_path, "rb") as project:
        models = _factory_models(project, os.fstat(project.fileno()).st_size)
        if not models:
            raise HoldsNoMesh("the Simplify3D project holds no model")
        unpacked = sum(size for _, _, _, size in models)
        if unpacked > _FACTORY_MOST_UNPACKED:
            raise NotDrawable("the Simplify3D project's models are larger than any real ones")
        room = sum(max(0, size - _STL_HEADER_BYTES) // _STL_CORNERS.itemsize for _, _, _, size in models)
        # The sizes its models state, held to what the file's own size
        # allows before any is unpacked: zlib packs zeros a thousand to
        # one, and a project of 1 MB stating a model of 1 GB took 2.2
        # GB. The largest real one, 845 MB, comes to 1.26 GB, so the
        # ceiling is this format's own.
        allowance = _Allowance(model_path, ceiling=_FACTORY_MOST_UNPACKED)
        allowance.unpack(unpacked)
        allowance.place(room)
        vectors = np.empty((room, 3, 3), dtype="<f4")
        at = 0
        damaged = []
        for name, start, length, size in models:
            project.seek(start)
            corners = _factory_stl(project.read(length), length, size)
            if corners is None:
                damaged.append(name)
                continue
            vectors[at : at + len(corners)] = corners
            at += len(corners)
    if damaged:
        named = ", ".join(damaged[:_FACTORY_NAMED])
        more = f" and {len(damaged) - _FACTORY_NAMED} more" if len(damaged) > _FACTORY_NAMED else ""
        raise NotDrawable(
            f"{len(damaged)} of the {len(models)} models in the Simplify3D project cannot be read: {named}{more}"
        )
    if not at:
        raise HoldsNoMesh("the models in the Simplify3D project hold no triangles")
    return vectors


def _factory_models(project: BinaryIO, size: int) -> list[tuple[str, int, int, int]]:
    """Each model's name, where its compressed STL starts, how long that
    is, and the size it says it unpacks to. Every length is checked
    against the file's size before it is followed. The other entries,
    supports among them, are passed over."""
    models = []
    at = 0
    while at < size:
        length = _factory_number(project, at, size, "an entry")
        if not length or length % 2 or length > _FACTORY_NAME_BYTES:
            raise NotDrawable("the file is not laid out as a Simplify3D project is")
        at += 4
        if at + length > size:
            raise NotDrawable(_factory_ends_early("a name", at + length, size))
        name = project.read(length).decode("utf-16-be", errors="replace")
        if not name.startswith("/"):
            raise NotDrawable("the file is not laid out as a Simplify3D project is")
        at += length
        length = _factory_number(project, at, size, name)
        at += 4
        if at + length > size:
            raise NotDrawable(_factory_ends_early(name, at + length, size))
        if name.startswith("/Models/") and name.lower().endswith(".stl"):
            # An entry too short to state a size, or stating one zlib could
            # not reach, is a damaged model and not a huge one: it is kept
            # with no size, to be named.
            stated = _factory_number(project, at, size, name) if length >= 4 else 0
            packed = max(0, length - 4)
            if stated > packed * _ZLIB_MOST:
                stated = 0
            models.append((name[len("/Models/") : -len(".stl")], at + 4, packed, stated))
        at += length
        project.seek(at)
    return models


def _factory_number(project: BinaryIO, at: int, size: int, what: str) -> int:
    """The four bytes at `at`, where the project is read next, as a number."""
    raw = project.read(4)
    if len(raw) < 4:
        raise NotDrawable(_factory_ends_early(what, at + 4, size))
    return int.from_bytes(raw, "big")


def _factory_ends_early(what: str, end: int, size: int) -> str:
    return (
        f"the Simplify3D project is cut short or damaged: {what} would end at byte {end:,}, the file at {size:,}"
    )


def _factory_stl(packed: bytes, length: int, size: int) -> np.ndarray | None:
    """The corners of one model's triangles, or None for a model that is
    damaged: one that does not unpack to exactly the size stated, or is
    not a whole binary STL. Never unpacked past that size."""
    if len(packed) != length or size < _STL_HEADER_BYTES:
        return None
    unpacking = zlib.decompressobj()
    try:
        stl = unpacking.decompress(packed, size + 1)
    except zlib.error:
        return None
    if len(stl) != size or not unpacking.eof or unpacking.unused_data:
        return None
    count = int.from_bytes(stl[80:84], "little")
    if size != _STL_HEADER_BYTES + count * _STL_CORNERS.itemsize:
        return None
    return np.frombuffer(stl, _STL_CORNERS, count, _STL_HEADER_BYTES)["corners"]


def _entry(archive: zipfile.ZipFile, name: str, allowance: _Allowance) -> bytearray:
    """One entry of a zip, drawn on as it is unpacked: the size its zip
    states is not asked, as it may be false."""
    with archive.open(name) as packed:
        return allowance.read(packed)


def _not_a_model(model_path: Path) -> RenderResult | None:
    """A RenderResult naming what the file really is, when its leading
    bytes say it is something else. A zip under `.3dxml`, `.amf` or
    `.thing` is what those formats are."""
    kind = sniff(model_path, conclusive_only=True)
    ext = model_path.suffix.lower().lstrip(".")
    if kind is None or (kind == "ZIP archive" and content_kinds.may_be_a_zip(ext)):
        return None
    return RenderResult.skipped(SkipReason.NOT_A_MODEL, f"{kind} with a .{ext} extension")


_READERS = {
    "ags": _ags,
    "3dxml": _3dxml,
    "amf": _amf,
    "thing": _thing,
    "chitubox": _chitubox,
    "factory": _factory,
}
