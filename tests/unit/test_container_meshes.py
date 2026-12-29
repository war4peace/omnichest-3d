"""The formats unpacked from a container
(rendering/container_meshes.py): `.ags`, `.3dxml`, `.amf`, `.thing`,
`.chitubox` and `.factory`.

Every fixture is built by hand to the layout every real file was found
to have, the smallest that layout allows: one tall tetrahedron, ten
units along one axis and one along the others, so the axis it stands
along says whether it was turned or placed.
"""

import base64
import gzip
import io
import json
import struct
import zipfile
import zlib

import numpy as np
import pytest

from omnichest3d.config import RENDER_SIZE_WEIGHTS, VIEWER_SIZE_WEIGHTS
from omnichest3d.execution.thumbnailing import _RENDERERS
from omnichest3d.rendering import container_meshes
from omnichest3d.rendering.container_meshes import (
    CONTAINER_EXTS,
    Y_UP_EXTS,
    load_container_vectors,
    render_container_thumbnail,
)
from omnichest3d.rendering.result import SkipReason
from omnichest3d.webui import mesh_export, viewer

#: A tetrahedron ten units tall along Y.
_POINTS = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 10.0, 0.0), (0.0, 0.0, 1.0)]
_FACES = [(0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3)]


def _tallest_axis(vectors: np.ndarray) -> str:
    flat = vectors.reshape(-1, 3)
    return "XYZ"[int(np.argmax(flat.max(0) - flat.min(0)))]


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _write(tmp_path, name: str, blob: bytes):
    path = tmp_path / name
    path.write_bytes(blob)
    return path


def test_the_six_are_drawn_served_and_weighed():
    """One registration reaches the backfill, the 3D view, the saved turn
    and the Upright download, and each format has weights of its own:
    an unmeasured one would weigh 1.0."""
    assert CONTAINER_EXTS == {"ags", "3dxml", "amf", "thing", "chitubox", "factory"}
    for ext in CONTAINER_EXTS:
        assert _RENDERERS[ext] is render_container_thumbnail
        assert mesh_export.can_convert(ext)
        assert ext in viewer.MESH_ROUTE_EXTS
        assert ext in RENDER_SIZE_WEIGHTS
        assert ext in VIEWER_SIZE_WEIGHTS


# --- .ags ----------------------------------------------------------------------


def _ags_mesh(points=_POINTS, faces=_FACES, normals: int | None = None) -> bytes:
    flat = [i for face in faces for i in face]
    return (
        struct.pack("<I", len(points))
        + struct.pack(f"<{len(points) * 3}f", *[c for p in points for c in p])
        + struct.pack("<I", len(flat))
        + struct.pack(f"<{len(flat)}i", *flat)
        + struct.pack("<I", len(points) if normals is None else normals)
        + bytes(12 * (len(points) if normals is None else normals))
    )


def _ags(mesh: bytes | None) -> bytes:
    packed = None if mesh is None else base64.b64encode(gzip.compress(mesh)).decode()
    return json.dumps(
        {"Version": "1.7", "Supports": [], "ModifiedMeshDataBase64Gz": packed, "ModelBaseOffsetY": 5}
    ).encode()


def test_a_support_layout_gives_up_its_model_turned_to_stand_on_z(tmp_path):
    """The layout keeps the model Y-up; drawn both ways, the real
    figures stood only turned."""
    assert "ags" in Y_UP_EXTS

    vectors = load_container_vectors(_write(tmp_path, "part (Supported).ags", _ags(_ags_mesh())))

    assert vectors.shape == (4, 3, 3)
    assert _tallest_axis(vectors) == "Z"


def test_a_support_layout_with_no_mesh_has_no_geometry(tmp_path):
    result = render_container_thumbnail(_write(tmp_path, "empty.ags", _ags(None)), 128)

    assert result.reason is SkipReason.NO_GEOMETRY


@pytest.mark.parametrize(
    "mesh",
    [_ags_mesh()[:-5], _ags_mesh(normals=3), _ags_mesh(faces=[(0, 1, 9)])],
    ids=["cut-short", "normals-short", "index-past-the-vertices"],
)
def test_a_support_layout_mesh_out_of_its_layout_is_refused(tmp_path, mesh):
    result = render_container_thumbnail(_write(tmp_path, "bad.ags", _ags(mesh)), 128)

    assert result.reason is SkipReason.UNREADABLE


# --- .3dxml ----------------------------------------------------------------------

_NS = 'xmlns="http://www.3ds.com/xsd/3DXML" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'


def _3dxml(faces: str, instance: bool = False) -> bytes:
    positions = ",".join(f"{x} {z} {y}" for x, y, z in _POINTS)  # ten tall along Z
    structure = (
        f'<Model_3dxml {_NS}><ProductStructure root="1">'
        '<Reference3D xsi:type="Reference3DType" id="1" name="part"/>'
        '<ReferenceRep xsi:type="ReferenceRepType" id="2" format="TESSELLATED" '
        'associatedFile="urn:3DXML:TessPart_2.3DRep"/>'
        + ('<Instance3D xsi:type="Instance3DType" id="4"/>' if instance else "")
        + "</ProductStructure></Model_3dxml>"
    )
    part = (
        f'<XMLRepresentation {_NS}><Root xsi:type="BagRepType"><Rep xsi:type="BagRepType">'
        '<Rep xsi:type="PolygonalRepType"><Edges><Polyline vertices="0 0 0,1 1 1"/></Edges>'
        f"<Faces>{faces}</Faces><VertexBuffer><Positions>{positions}</Positions></VertexBuffer>"
        "</Rep></Rep></Root></XMLRepresentation>"
    )
    return _zip(
        {
            "Manifest.xml": b"<Manifest><Root>Tree.3dxml</Root></Manifest>",
            "Tree.3dxml": structure.encode(),
            "TessPart_2.3DRep": part.encode(),
        }
    )


@pytest.mark.parametrize(
    ("faces", "count"),
    [
        ('<Face strips="0 1 2 3,1 2 3"/>', 3),
        ('<Face triangles="0 1 2 0 1 3 0 2 3 1 2 3"/>', 4),
        ('<Face fans="0 1 2 3"/>', 2),
    ],
    ids=["strips", "triangles", "fans"],
)
def test_a_3dxml_part_is_read_from_each_spelling_of_its_faces(tmp_path, faces, count):
    """The SolidWorks files are all strips; the format allows all three."""
    vectors = load_container_vectors(_write(tmp_path, "part.3dxml", _3dxml(faces)))

    assert vectors.shape == (count, 3, 3)


def test_every_other_triangle_of_a_strip_is_wound_the_other_way(tmp_path):
    vectors = load_container_vectors(_write(tmp_path, "part.3dxml", _3dxml('<Face strips="0 1 2 3"/>')))
    corners = [tuple(map(tuple, triangle)) for triangle in vectors.tolist()]
    by_index = {tuple(map(float, (x, z, y))): i for i, (x, y, z) in enumerate(_POINTS)}

    assert [tuple(by_index[c] for c in triangle) for triangle in corners] == [(0, 1, 2), (2, 1, 3)]


def test_a_3dxml_part_stands_as_stored(tmp_path):
    """Its washers lie flat and its screws stand on their heads only as
    stored."""
    assert "3dxml" not in Y_UP_EXTS

    vectors = load_container_vectors(_write(tmp_path, "part.3dxml", _3dxml('<Face strips="0 1 2 3"/>')))

    assert _tallest_axis(vectors) == "Z"


def test_a_3dxml_assembly_is_refused_rather_than_heaped(tmp_path):
    """No real file places parts; one that did would be drawn with every
    part at the origin."""
    blob = _3dxml('<Face strips="0 1 2 3"/>', instance=True)

    result = render_container_thumbnail(_write(tmp_path, "assembly.3dxml", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert "assembly" in result.detail


# --- .amf ----------------------------------------------------------------------


def _amf(instances: str = "", metadata: str = "", unit: str = "millimeter") -> bytes:
    vertices = "".join(
        f"<vertex><coordinates><x>{x}</x><y>{z}</y><z>{y}</z></coordinates></vertex>" for x, y, z in _POINTS
    )
    triangles = "".join(f"<triangle><v1>{a}</v1><v2>{b}</v2><v3>{c}</v3></triangle>" for a, b, c in _FACES)
    constellation = f'<constellation id="1">{instances}</constellation>' if instances else ""
    return (
        f'<?xml version="1.0"?><amf unit="{unit}">{metadata}<object id="0"><mesh>'
        f"<vertices>{vertices}</vertices><volume>{triangles}</volume></mesh></object>{constellation}</amf>"
    ).encode()


def _instance(**fields: float) -> str:
    return '<instance objectid="0">' + "".join(f"<{k}>{v}</{k}>" for k, v in fields.items()) + "</instance>"


def test_a_zipped_amf_is_read_as_assimp_would_not(tmp_path):
    """Every real `.amf` is zipped, which is why assimp refused them."""
    path = _write(tmp_path, "plate.amf", _zip({"plate.amf": _amf()}))

    vectors = load_container_vectors(path)

    assert vectors.shape == (4, 3, 3)
    assert _tallest_axis(vectors) == "Z"


def test_an_amf_constellation_places_each_instance(tmp_path):
    blob = _amf(_instance(deltax=0, deltay=0, deltaz=0) + _instance(deltax=100, deltay=0, deltaz=0))

    vectors = load_container_vectors(_write(tmp_path, "plate.amf", _zip({"plate.amf": blob})))

    assert vectors.shape == (8, 3, 3)
    assert vectors[4:, :, 0].min() == pytest.approx(100.0)


def test_slic3rs_rotations_are_radians_taken_x_first(tmp_path):
    """Turned a quarter about x and then about z, the tetrahedron's
    length ends along x; taken z first, it would end along y. Every
    real instance rests on the plate only in this order."""
    quarter = 1.5707963267948966
    blob = _amf(
        _instance(deltax=0, deltay=0, deltaz=0, rx=quarter, rz=quarter),
        metadata='<metadata type="slic3rpe_amf_version">2</metadata>',
    )

    vectors = load_container_vectors(_write(tmp_path, "plate.amf", _zip({"plate.amf": blob})))

    assert _tallest_axis(vectors) == "X"


def test_another_writers_rotations_are_the_standards_degrees(tmp_path):
    """A quarter turn about y lays the length along x and leaves the one
    unit of x standing along z; read as 90 radians, it would not."""
    blob = _amf(_instance(deltax=0, deltay=0, deltaz=0, ry=90))

    vectors = load_container_vectors(_write(tmp_path, "plate.amf", blob))

    assert _tallest_axis(vectors) == "X"
    assert np.ptp(vectors[:, :, 2]) == pytest.approx(1.0)


def test_an_amf_in_inches_is_drawn_in_millimetres(tmp_path):
    vectors = load_container_vectors(_write(tmp_path, "part.amf", _amf(unit="inch")))

    assert vectors[:, :, 2].max() == pytest.approx(254.0)


# --- .thing ----------------------------------------------------------------------


def _stl() -> bytes:
    records = b"".join(
        struct.pack("<3f", 0, 0, 0)
        + b"".join(struct.pack("<3f", x, z, y) for x, y, z in (_POINTS[a], _POINTS[b], _POINTS[c]))
        + b"\x00\x00"
        for a, b, c in _FACES
    )
    return bytes(80) + struct.pack("<I", len(_FACES)) + records


def _thing(instances: dict | None) -> bytes:
    entries = {"part.stl": _stl()}
    if instances is not None:
        manifest = {
            "namespace": "http://spec.makerbot.com/ns/thing.0.1.1.1",
            "objects": {"part.stl": {}},
            "instances": {
                name: {"object": "part.stl", "scale": "mm", "xform": f"t{name}"} for name in instances
            },
            "transformations": {f"t{name}": {"matrix": matrix} for name, matrix in instances.items()},
        }
        entries["manifest.json"] = json.dumps(manifest).encode()
    return _zip(entries)


def test_a_thing_places_each_instance_by_its_matrix(tmp_path):
    """Scale and inches are in the matrix: the real bulldozer's is 25.4."""
    identity = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
    moved = [[25.4, 0, 0, 50], [0, 25.4, 0, 0], [0, 0, 25.4, 0], [0, 0, 0, 1]]

    vectors = load_container_vectors(_write(tmp_path, "plate.thing", _thing({"a": identity, "b": moved})))

    assert vectors.shape == (8, 3, 3)
    assert vectors[4:, :, 2].max() == pytest.approx(254.0)
    assert vectors[4:, :, 0].min() == pytest.approx(50.0)
    assert _tallest_axis(vectors[:4]) == "Z"


def test_a_thing_without_a_manifest_draws_its_stls_as_stored(tmp_path):
    vectors = load_container_vectors(_write(tmp_path, "plate.thing", _thing(None)))

    assert vectors.shape == (4, 3, 3)


# --- .chitubox -------------------------------------------------------------------

#: The model: the tetrahedron, ten tall along Z and centred on its
#: origin as CHITUBOX stores one, so its lowest point is at -5.
_MODEL = [tuple((x, z, y - 5.0) for x, y, z in (_POINTS[a], _POINTS[b], _POINTS[c])) for a, b, c in _FACES]
#: A support: one triangle, which reaches two below the model.
_SUPPORT = [((0.0, 0.0, -5.0), (1.0, 0.0, -5.0), (0.0, 0.0, -7.0))]
_NO_SUPPORTS = 0xFFFFFFFF


def _triangles(triangles) -> bytes:
    return b"".join(struct.pack("<3f", *corner) for triangle in triangles for corner in triangle)


def _chitubox(objects: list[dict], layout: str = "A", blank_records: int = 0) -> bytes:
    """A project as CHITUBOX lays one out. Each object is a dict of its
    `at` (x, y, lift), its `model` and its list of `supports`, each a
    list of triangles.

    Layout A has no format number and B and C have one; C has a further
    section as well. The last two of a support block's four numbers point
    to 20 other bytes in A, and to the supports' triangles joined in the
    others: neither is where a reader should look."""
    newer = layout != "A"
    head = 420 if newer else 412
    table = head + 32 + 4  # the picture's record and one pixel's code
    body = bytearray()
    start = table + 680 * len(objects) + (16 if layout == "C" else 0)
    records = b""
    for thing in objects:
        model = _triangles(thing["model"])
        supports = [_triangles(support) for support in thing.get("supports", [])]
        block = _NO_SUPPORTS
        if supports:
            block = start + len(body)
            count = len(supports) + blank_records
            support_table = block + 416
            other = support_table + 72 * count
            meshes = other + (0 if newer else 20)
            joined = (meshes, sum(map(len, supports))) if newer else (other, 20)
            body += struct.pack("<4I", count, support_table, *joined) + bytes(400)
            at = meshes
            for support in supports:
                body += struct.pack("<2I8f2I6I", 0xEA342389, 3, *[0.0] * 8, at, len(support), *[0] * 6)
                at += len(support)
            body += bytes(72 * blank_records) + (b"" if newer else bytes(20)) + b"".join(supports)
        mesh_at = start + len(body)
        body += model
        records += struct.pack("<256s3f3I400x", b"part.stl", *thing["at"], block, mesh_at, len(model))
    header = struct.pack(
        "<4s5I",
        b"\x43\x12\x23\xab",
        len(objects),
        table,
        head,
        412 if newer else 0,
        table + 680 * len(objects) if layout == "C" else 0,
    )
    number = bytes.fromhex("1000000000000002") if newer else b""
    picture = struct.pack("<4I16x", 1, 1, head + 32, 4) + b"\xeb\x5a\x00\x30"
    section = bytes(16) if layout == "C" else b""
    return header.ljust(412, b"\0") + number + picture + records + section + bytes(body)


def _one_object(**changes) -> list[dict]:
    return [{"at": (30.0, 40.0, 2.0), "model": _MODEL, "supports": [_SUPPORT]} | changes]


@pytest.mark.parametrize("layout", ["A", "B", "C"])
def test_a_chitubox_is_read_with_its_supports_in_each_layout(tmp_path, layout):
    """As it shows in the slicer, so its supports are drawn. Every layout
    found keeps them where each support's own record says."""
    blob = _chitubox(_one_object(supports=[_SUPPORT, _SUPPORT]), layout)

    vectors = load_container_vectors(_write(tmp_path, "plate.chitubox", blob))

    assert vectors.shape == (6, 3, 3)
    assert vectors.dtype == np.float32
    assert "chitubox" not in Y_UP_EXTS
    assert _tallest_axis(vectors) == "Z"


def test_a_chitubox_stands_its_models_lowest_point_at_the_lift(tmp_path):
    """The model's, not its supports': they reach two lower, and stand on
    the plate at z = 0. Taken from the supports, the model would hang
    two too high."""
    vectors = load_container_vectors(_write(tmp_path, "plate.chitubox", _chitubox(_one_object())))
    model, support = vectors[:4], vectors[4:]

    assert model[:, :, 2].min() == pytest.approx(2.0)
    assert support[:, :, 2].min() == pytest.approx(0.0)
    assert model[:, :, 0].min() == pytest.approx(30.0)
    assert model[:, :, 1].min() == pytest.approx(40.0)


def test_a_chitubox_puts_each_object_in_its_own_place(tmp_path):
    """The second has no supports, which its record says with 0xFFFFFFFF,
    and stands flat on the plate."""
    plate = _one_object() + [{"at": (-50.0, 0.0, 0.0), "model": _MODEL}]

    vectors = load_container_vectors(_write(tmp_path, "plate.chitubox", _chitubox(plate)))
    second = vectors[5:]

    assert vectors.shape == (9, 3, 3)
    assert second[:, :, 0].min() == pytest.approx(-50.0)
    assert second[:, :, 2].min() == pytest.approx(0.0)


def test_a_chitubox_skips_the_blank_records_that_end_a_support_table(tmp_path):
    blob = _chitubox(_one_object(), blank_records=6)

    vectors = load_container_vectors(_write(tmp_path, "plate.chitubox", blob))

    assert vectors.shape == (5, 3, 3)


def test_a_corner_that_is_not_a_number_does_not_take_its_object_with_it(tmp_path):
    """The renderer drops that one triangle; the lowest point must not
    come out of it as not a number and drop them all."""
    bad = ((float("nan"),) * 3, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0))
    blob = _chitubox(_one_object(model=[*_MODEL, bad]))

    vectors = load_container_vectors(_write(tmp_path, "plate.chitubox", blob))

    assert np.isfinite(vectors[:4]).all()
    assert vectors[:4, :, 2].min() == pytest.approx(2.0)


def test_supports_that_follow_one_another_are_read_together(tmp_path):
    """A project holds thousands, a few kilobytes each, and each read of
    its own would be a seek on the share."""
    path = _write(tmp_path, "plate.chitubox", _chitubox(_one_object(supports=[_SUPPORT] * 50)))

    with open(path, "rb") as project:
        ((_, blocks),) = container_meshes._chitubox_objects(project, path.stat().st_size)

    assert [length for _, length in blocks] == [4 * 36, 50 * 36]


def test_supports_kept_apart_are_each_read_from_their_own_place(tmp_path):
    starts, lengths = np.array([100, 136, 500], "<u4"), np.array([36, 72, 36], "<u4")

    assert container_meshes._chitubox_blocks(starts, lengths, 1000, "a support") == [(100, 108), (500, 36)]


@pytest.mark.parametrize(
    "blob",
    [
        _chitubox([]),
        b"\x43\x12\x23\xab\x01".ljust(444, b"\0"),
        _chitubox(_one_object(model=[], supports=[])),
    ],
    ids=["no-object", "no-object-table", "an-object-with-no-mesh"],
)
def test_an_empty_chitubox_project_has_no_geometry(tmp_path, blob):
    """Two real files are: 444 and 1,560 bytes, one object counted and no
    table of them."""
    result = render_container_thumbnail(_write(tmp_path, "empty.chitubox", blob), 128)

    assert result.reason is SkipReason.NO_GEOMETRY


def _with(blob: bytes, at: int, value: int) -> bytes:
    return blob[:at] + struct.pack("<I", value) + blob[at + 4 :]


_PLATE = _chitubox(_one_object())
_TABLE = struct.unpack_from("<I", _PLATE, 8)[0]
_SUPPORTS = struct.unpack_from("<I", _PLATE, _TABLE + 268)[0]


@pytest.mark.parametrize(
    ("blob", "said"),
    [
        (_PLATE[:-5], "cut short"),
        (_PLATE[: _TABLE + 600], "cut short"),
        (_with(_PLATE, 4, 0x7FFFFFFF), "cut short"),
        (_with(_PLATE, 8, 100), "header"),
        (_with(_PLATE, _TABLE + 276, 4 * 36 + 6), "whole triangles"),
        (_with(_PLATE, _SUPPORTS, 0x7FFFFFFF), "cut short"),
        (_with(_PLATE, _SUPPORTS + 416, 0xEA342388), "any known one"),
        (_with(_PLATE, _SUPPORTS + 416 + 44, 40), "whole triangles"),
        (_with(_PLATE, _SUPPORTS + 416 + 40, 0xFFFFFF00), "cut short"),
        (b"not a project at all".ljust(500, b"\0"), "does not start"),
        (_PLATE[:20], "does not start"),
    ],
    ids=[
        "mesh-cut-short",
        "table-cut-short",
        "too-many-objects",
        "table-in-the-header",
        "half-a-triangle",
        "too-many-supports",
        "another-support-record",
        "half-a-support-triangle",
        "support-past-the-end",
        "another-file",
        "only-a-header-start",
    ],
)
def test_a_chitubox_out_of_its_layout_is_refused(tmp_path, blob, said):
    """Every offset and length is checked before it is followed: two real
    files are cut short and one is damaged."""
    result = render_container_thumbnail(_write(tmp_path, "bad.chitubox", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert said in result.detail


def test_a_chitubox_naming_the_same_bytes_again_and_again_is_refused(tmp_path):
    """Each object's mesh is in the file, and all four are the first's:
    together they come to more than the file holds, so a damaged table
    could ask for any amount of memory."""
    mesh = _MODEL * 20
    blob = bytearray(_chitubox([{"at": (0.0, 0.0, 0.0), "model": mesh}] * 4))
    table = struct.unpack_from("<I", blob, 8)[0]
    for n in range(1, 4):
        blob[table + 680 * n + 272 : table + 680 * n + 276] = blob[table + 272 : table + 276]
    blob = bytes(blob[: -3 * len(_triangles(mesh))])

    result = render_container_thumbnail(_write(tmp_path, "bad.chitubox", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert "overlap" in result.detail


# --- .factory --------------------------------------------------------------------

_INFO = b"filename,Model\r\ntranslate,50.0,60.0,7.0\r\nscale,2.0,2.0,2.0\r\nrotate,90.0,0.0,0.0\r\n"


def _moved_stl(x: float = 0.0, triangles: int | None = None) -> bytes:
    """_stl's tetrahedron, standing on Z, moved along X; or its header
    counting another number of triangles than it holds."""
    stl = bytearray(_stl())
    for triangle in range(len(_FACES)):
        for corner in range(3):
            at = 84 + 50 * triangle + 12 + 12 * corner
            struct.pack_into("<f", stl, at, struct.unpack_from("<f", stl, at)[0] + x)
    if triangles is not None:
        struct.pack_into("<I", stl, 80, triangles)
    return bytes(stl)


def _packed(data: bytes, stated: int | None = None) -> bytes:
    """Data as an entry holds it: its size unpacked, then zlib."""
    return struct.pack(">I", len(data) if stated is None else stated) + zlib.compress(data)


def _named(name: str, length: int | None = None) -> bytes:
    raw = name.encode("utf-16-be")
    return struct.pack(">I", len(raw) if length is None else length) + raw


def _factory(*entries: tuple[str, bytes]) -> bytes:
    """(name, the packed data) entries, one after another."""
    return b"".join(_named(name) + struct.pack(">I", len(data)) + data for name, data in entries)


def _model(number: int, stl: bytes) -> list[tuple[str, bytes]]:
    return [(f"/Models/Model{number}.info", _packed(_INFO)), (f"/Models/Model{number}.stl", _packed(stl))]


_SETTINGS = ("/Processes/Process1.fff", _packed(b'<?xml version="1.0"?>'))


def test_a_factory_is_drawn_as_its_models_are_stored(tmp_path):
    """The move, scale and quarter turn its `.info` names are in the STL
    already: applied again, they would lay the model on its side."""
    blob = _factory(*_model(1, _stl()), _SETTINGS)

    vectors = load_container_vectors(_write(tmp_path, "plate.factory", blob))

    assert vectors.dtype == np.float32
    assert vectors.shape == (4, 3, 3)
    assert _tallest_axis(vectors) == "Z"
    assert vectors.min(axis=(0, 1)) == pytest.approx([0.0, 0.0, 0.0])
    assert vectors.max(axis=(0, 1)) == pytest.approx([1.0, 1.0, 10.0])


def test_a_factory_puts_every_model_on_the_plate(tmp_path):
    models = [*_model(2, _moved_stl(0.0)), *_model(11, _moved_stl(40.0)), *_model(3, _moved_stl(-25.0))]
    blob = _factory(*models, _SETTINGS)

    vectors = load_container_vectors(_write(tmp_path, "plate.factory", blob))

    assert vectors.shape == (12, 3, 3)
    assert [vectors[n : n + 4, :, 0].min() for n in (0, 4, 8)] == pytest.approx([0.0, 40.0, -25.0])


def test_a_factorys_supports_are_left_out(tmp_path):
    """Both kinds: `.spt`, an STL, and `.spx`, a grid of columns."""
    entries = _model(1, _stl())
    entries[1:1] = [
        ("/Models/Model1.spt", _packed(_moved_stl(500.0))),
        ("/Models/Model1.spx", _packed(struct.pack(">9d2i", *[4.0] * 9, 1, 1) + struct.pack(">i2d", 2, 0.0, 9.0))),
    ]

    vectors = load_container_vectors(_write(tmp_path, "plate.factory", _factory(*entries, _SETTINGS)))

    assert vectors.shape == (4, 3, 3)
    assert vectors[:, :, 0].max() == pytest.approx(1.0)


@pytest.mark.parametrize(
    "blob",
    [b"", _factory(_SETTINGS), _factory(*_model(1, bytes(84)), _SETTINGS)],
    ids=["empty-file", "settings-alone", "a-model-of-no-triangles"],
)
def test_a_factory_with_nothing_to_draw_has_no_geometry(tmp_path, blob):
    result = render_container_thumbnail(_write(tmp_path, "plate.factory", blob), 128)

    assert result.reason is SkipReason.NO_GEOMETRY


_WHOLE = _factory(*_model(1, _stl()), _SETTINGS)
_LAST = len(_WHOLE) - len(_SETTINGS[1])


@pytest.mark.parametrize(
    ("blob", "said"),
    [
        (_WHOLE[:-1], f"/Processes/Process1.fff would end at byte {len(_WHOLE):,}, the file at {len(_WHOLE) - 1:,}"),
        (_WHOLE[: _LAST - 2], "cut short or damaged"),
        (_WHOLE + b"\x00\x00", "cut short or damaged: an entry would end"),
        (_named("/Models/Model1.stl", length=600) + bytes(8), "cut short or damaged: a name would end"),
        (_WHOLE + struct.pack(">I", 0), "not laid out as a Simplify3D project"),
        (_WHOLE + struct.pack(">I", 7) + bytes(20), "not laid out as a Simplify3D project"),
        (_WHOLE + struct.pack(">I", 1 << 20) + bytes(1 << 20), "not laid out as a Simplify3D project"),
        (_factory(("Models/Model1.stl", _packed(_stl()))), "not laid out as a Simplify3D project"),
    ],
    ids=[
        "data-cut-short",
        "a-length-cut-short",
        "bytes-left-over",
        "a-name-past-the-end",
        "an-empty-name",
        "a-name-of-odd-length",
        "a-name-too-long",
        "a-name-of-another-kind",
    ],
)
def test_a_factory_out_of_its_layout_is_refused(tmp_path, blob, said):
    result = render_container_thumbnail(_write(tmp_path, "bad.factory", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert said in result.detail


def _corrupt(data: bytes) -> bytes:
    """An entry's data with its checksum wrong."""
    return data[:-1] + bytes([data[-1] ^ 0xFF])


@pytest.mark.parametrize(
    "data",
    [
        _packed(_stl(), stated=len(_stl()) - 50),
        _packed(_stl(), stated=len(_stl()) + 50),
        _packed(_stl(), stated=0xFFFFFFFF),
        _corrupt(_packed(_stl())),
        _packed(_stl())[:-2],
        _packed(_stl()) + b"more",
        struct.pack(">I", len(_stl())) + b"not zlib at all",
        _packed(_moved_stl(triangles=3)),
        _packed(_moved_stl(triangles=5)),
        _packed(b"solid text\nendsolid text\n" * 4),
        _packed(b"short"),
        b"\x00\x00",
        b"",
    ],
    ids=[
        "unpacks-past-its-size",
        "unpacks-short-of-its-size",
        "a-size-zlib-cannot-reach",
        "a-wrong-checksum",
        "a-checksum-cut-short",
        "bytes-after-the-data",
        "not-zlib",
        "fewer-triangles-than-it-holds",
        "more-triangles-than-it-holds",
        "a-text-stl",
        "shorter-than-a-header",
        "no-size",
        "no-data",
    ],
)
def test_a_factorys_damaged_model_refuses_the_plate_and_is_named(tmp_path, data):
    """The other models alone would look like a whole plate, as a
    corrupted model's sound part would look sound."""
    entries = [*_model(1, _stl()), ("/Models/Model7.stl", data), *_model(8, _stl()), _SETTINGS]

    result = render_container_thumbnail(_write(tmp_path, "bad.factory", _factory(*entries)), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail == "1 of the 3 models in the Simplify3D project cannot be read: Model7"


def test_a_factory_names_ten_damaged_models_and_counts_the_rest(tmp_path):
    entries = [(f"/Models/Model{n}.stl", b"") for n in range(1, 14)]

    result = render_container_thumbnail(_write(tmp_path, "bad.factory", _factory(*entries)), 128)

    assert result.detail.startswith("13 of the 13 models")
    assert result.detail.endswith("Model9, Model10 and 3 more")


def test_a_factorys_model_is_never_unpacked_past_its_stated_size():
    """Real data of 10 MB that says it is one triangle: reading stops one
    byte past what it said."""
    packed = zlib.compress(bytes(10_000_000))
    asked = []

    class Watched:
        def __init__(self):
            self._unpacking = zlib_decompressobj()

        def decompress(self, data, most):
            asked.append(most)
            return self._unpacking.decompress(data, most)

        def __getattr__(self, name):
            return getattr(self._unpacking, name)

    zlib_decompressobj = zlib.decompressobj
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(container_meshes.zlib, "decompressobj", Watched)
        assert container_meshes._factory_stl(packed, len(packed), 134) is None
    assert asked == [135]


def test_a_factory_larger_than_any_real_one_is_refused_before_it_is_unpacked(tmp_path, monkeypatch):
    monkeypatch.setattr(container_meshes, "_FACTORY_MOST_UNPACKED", 2 * len(_stl()) - 1)
    monkeypatch.setattr(container_meshes, "_factory_stl", lambda *_: pytest.fail("a model was unpacked"))

    blob = _factory(*_model(1, _stl()), *_model(2, _stl()))
    result = render_container_thumbnail(_write(tmp_path, "big.factory", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert "larger than any real ones" in result.detail


@pytest.mark.parametrize(
    ("name", "blob"),
    [
        ("part.ags", _ags(_ags_mesh())),
        ("part.3dxml", _3dxml('<Face strips="0 1 2 3,1 2 3"/>')),
        ("part.amf", _zip({"part.amf": _amf()})),
        ("part.thing", _thing(None)),
        ("part.chitubox", _chitubox(_one_object())),
        ("part.factory", _factory(*_model(1, _stl()))),
    ],
    ids=["ags", "3dxml", "amf", "thing", "chitubox", "factory"],
)
def test_each_container_draws(tmp_path, name, blob):
    result = render_container_thumbnail(_write(tmp_path, name, blob), 128)

    assert result.ok, result.detail
    assert result.image.size == (128, 128)


# --- what a container may unpack and place -------------------


@pytest.fixture
def small_allowance(monkeypatch):
    """The allowance at a scale a test can reach: a megabyte unpacked,
    whatever the file's size, and ten triangles placed."""
    monkeypatch.setattr(container_meshes, "_UNPACKED_AT_LEAST", 1 << 20)
    monkeypatch.setattr(container_meshes, "_UNPACKED_PER_BYTE", 1)
    monkeypatch.setattr(container_meshes, "_PLACED_AT_LEAST", 10)
    monkeypatch.setattr(container_meshes, "_PLACED_TIMES_COUNTED", 0)
    monkeypatch.setattr(container_meshes, "_PIECE", 64 << 10)


def _unpacked_by_zlib(monkeypatch) -> list[int]:
    """How much each of the reader's zlib unpackers gave, in all."""
    given: list[int] = []
    real = container_meshes.zlib.decompressobj

    class Watched:
        def __init__(self, *args):
            self._real = real(*args)
            given.append(0)

        def decompress(self, data, max_length=0):
            piece = self._real.decompress(data, max_length)
            given[-1] += len(piece)
            return piece

        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(container_meshes.zlib, "decompressobj", Watched)
    return given


def test_a_support_layout_whose_mesh_unpacks_past_the_allowance_stops_there(tmp_path, monkeypatch, small_allowance):
    """A real `.ags` at a hundredth of its scale: 6 MB of zeros gzipped
    to a few kilobytes. gzip.decompress unpacked all of it and only then
    asked its size: 600 MB took 1.3 GB. Now the unpacking stops a piece
    past the allowance."""
    given = _unpacked_by_zlib(monkeypatch)
    path = _write(tmp_path, "zeros.ags", _ags(bytes(6 << 20)))
    assert path.stat().st_size < 20_000

    result = render_container_thumbnail(path, 128)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail == "the file unpacks to more than 1 MB, far more than any real one of its size"
    assert sum(given) <= (1 << 20) + 1


def test_a_support_layout_reads_every_gzip_member_as_gzip_does(tmp_path):
    mesh = _ags_mesh()
    packed = gzip.compress(mesh[:10]) + gzip.compress(mesh[10:])
    blob = json.dumps({"ModifiedMeshDataBase64Gz": base64.b64encode(packed).decode()}).encode()

    assert load_container_vectors(_write(tmp_path, "two.ags", blob)).shape == (4, 3, 3)


@pytest.mark.parametrize(
    "packed",
    [gzip.compress(_ags_mesh())[:-12], b"not gzip at all"],
    ids=["cut-short", "not-gzip"],
)
def test_a_support_layout_whose_mesh_does_not_unpack_is_refused(tmp_path, packed):
    blob = json.dumps({"ModifiedMeshDataBase64Gz": base64.b64encode(packed).decode()}).encode()

    result = render_container_thumbnail(_write(tmp_path, "bad.ags", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail.startswith("the support layout's mesh does not unpack")


def _3dxml_naming_its_part(times: int) -> bytes:
    blob = io.BytesIO(_3dxml('<Face triangles="0 1 2 0 1 3 0 2 3 1 2 3"/>'))
    with zipfile.ZipFile(blob) as archive:
        entries = {info.filename: archive.read(info) for info in archive.infolist()}
    rep = (
        '<ReferenceRep xsi:type="ReferenceRepType" id="2" format="TESSELLATED" '
        'associatedFile="urn:3DXML:TessPart_2.3DRep"/>'
    )
    entries["Tree.3dxml"] = entries["Tree.3dxml"].replace(rep.encode(), rep.encode() * times)
    return _zip(entries)


def _amf_placing_its_part(times: int) -> bytes:
    return _zip({"plate.amf": _amf("".join(_instance(deltax=10 * n) for n in range(times)))})


def _thing_placing_its_part(times: int) -> bytes:
    return _thing({f"i{n}": [[1, 0, 0, 10 * n], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]] for n in range(times)})


@pytest.mark.parametrize(
    ("name", "blob_of"),
    [
        ("plate.3dxml", _3dxml_naming_its_part),
        ("plate.amf", _amf_placing_its_part),
        ("plate.thing", _thing_placing_its_part),
    ],
    ids=["3dxml", "amf", "thing"],
)
def test_a_part_placed_past_the_allowance_is_refused_before_it_is_placed(tmp_path, small_allowance, name, blob_of):
    """A part of four triangles placed twice is drawn; placed three times,
    its twelve are past the ten allowed, and the file is refused before
    any placement is made. Unchecked, a 3DXML of 0.2 MB naming its part
    3,000 times holds 4.1 GB."""
    assert load_container_vectors(_write(tmp_path, name, blob_of(2))).shape == (8, 3, 3)

    result = render_container_thumbnail(_write(tmp_path, name, blob_of(3)), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail == "the file places more than 10 triangles, far more than any real one of its size"


def test_a_part_named_again_is_read_once(tmp_path, monkeypatch):
    read = []
    real = container_meshes._3dxml_reps
    monkeypatch.setattr(container_meshes, "_3dxml_reps", lambda document: read.append(1) or real(document))

    vectors = load_container_vectors(_write(tmp_path, "plate.3dxml", _3dxml_naming_its_part(5)))

    assert vectors.shape == (20, 3, 3)
    assert len(read) == 1


def test_the_allowance_is_the_whole_files_not_each_entrys(tmp_path, small_allowance):
    """Four STLs each under the allowance, in all past it: a `.thing` of
    four 250 MB STLs in 1 MB would take 4 GB."""
    stl = bytes(80) + struct.pack("<I", 0) + bytes(400 << 10)
    blob = _zip({f"{n}.stl": stl for n in range(4)})

    result = render_container_thumbnail(_write(tmp_path, "four.thing", blob), 128)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail == "the file unpacks to more than 1 MB, far more than any real one of its size"


def test_a_zip_entry_is_counted_as_it_is_unpacked_whatever_size_it_states(tmp_path, small_allowance):
    """An AMF's document is parsed as it is unpacked: its size is drawn on
    piece by piece, and the parse stops a piece past the allowance."""
    blob = _amf().replace(b"<mesh>", b"<mesh>" + b" " * (3 << 20))

    result = render_container_thumbnail(_write(tmp_path, "spaces.amf", _zip({"spaces.amf": blob})), 128)

    assert result.detail == "the file unpacks to more than 1 MB, far more than any real one of its size"


@pytest.mark.parametrize("ext", ["ags", "3dxml", "amf", "thing"])
def test_the_allowance_is_what_the_size_was_counted_as_with_room(tmp_path, ext):
    """Real files place at most 1.46 times what their size was counted
    as (config.render_cost_bytes, 50 bytes a triangle), and unpack to at
    most 10.6 times their size. A small file has a floor, and nothing
    unpacks past a gigabyte."""

    def allowance(size: int):
        path = tmp_path / f"{size}.{ext}"
        with open(path, "wb") as file:
            file.truncate(size)
        return container_meshes._Allowance(path)

    middling = allowance(20 << 20)
    assert middling.most_placed == 4 * container_meshes.render_cost_bytes(ext, 20 << 20) // 50
    assert middling.most_unpacked == 32 * (20 << 20)
    assert allowance(100 << 20).most_unpacked == 1 << 30
    assert (allowance(1).most_placed, allowance(1).most_unpacked) == (2_000_000, 32 << 20)


def test_a_thing_leaves_nothing_in_the_temporary_folder_at_any_point(tmp_path, monkeypatch):
    """Each STL is unpacked into a file with no name, which the system
    removes however the worker ends: a worker killed 2.5 s into a
    `.thing` could leave 524 MB in /tmp."""
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(container_meshes.tempfile, "tempdir", str(temporary))
    seen = []
    real_load = container_meshes.load_stl_vectors

    def loading(path):
        seen.append(sorted(temporary.iterdir()))
        return real_load(path)

    monkeypatch.setattr(container_meshes, "load_stl_vectors", loading)
    real_unpack = container_meshes._Allowance.unpack

    def unpacking(self, count):
        seen.append(sorted(temporary.iterdir()))
        return real_unpack(self, count)

    monkeypatch.setattr(container_meshes._Allowance, "unpack", unpacking)
    identity = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]

    vectors = load_container_vectors(_write(tmp_path, "plate.thing", _thing({"a": identity})))

    assert vectors.shape == (4, 3, 3)
    assert len(seen) >= 2
    assert seen == [[]] * len(seen)
    assert list(temporary.iterdir()) == []


def test_a_factory_stating_more_than_its_size_allows_is_refused_before_it_is_unpacked(
    tmp_path, monkeypatch, small_allowance
):
    """A `.factory` of 1 MB stating a model of 1 GB of zeros, at a
    thousandth of its scale: within the format's own ceiling, and it took
    2.2 GB. The sizes its models state are held to the allowance before
    any is unpacked."""
    monkeypatch.setattr(container_meshes, "_factory_stl", lambda *_: pytest.fail("a model was unpacked"))
    zeros = bytes(80) + struct.pack("<I", 21_000) + bytes(50 * 21_000)
    path = _write(tmp_path, "zeros.factory", _factory(*_model(1, zeros)))
    assert path.stat().st_size < 10_000

    result = render_container_thumbnail(path, 128)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail == "the file unpacks to more than 1 MB, far more than any real one of its size"
