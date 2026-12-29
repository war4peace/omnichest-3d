"""webui/mesh_export.py: the one format the 3D viewer parses, and the worker
that converts the others into it."""

from __future__ import annotations

import io
import zipfile

import numpy as np
import pytest
from PIL import Image
from stl import mesh as stl_mesh

from omnichest3d import orientation
from omnichest3d.execution.thumbnailing import _RENDERERS
from omnichest3d.rendering.stl_thumbnail import CountNoStlHas
from omnichest3d.rendering.threemf_thumbnail import render_3mf_thumbnail
from omnichest3d.webui import mesh_export, viewer

_TURN_X = orientation.to_code(orientation.TURNS["x"])  # one +90 about X

# --- building a 3MF in-test (namespaces match threemf_mesh's matcher) ---

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
    '<Default Extension="png" ContentType="image/png"/>'
    "</Types>"
).encode()

_NS = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'

# A unit cube: 8 corners, 12 triangles.
_CUBE_VERTICES = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
_CUBE_TRIANGLES = [
    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
    (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
]


def _mesh_object(obj_id, vertices, triangles):
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices)
    tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles)
    return (
        f'<object id="{obj_id}" type="model"><mesh>'
        f"<vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>"
    )


def _model_doc(resources, build):
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><model {_NS} unit="millimeter">'
        f"<resources>{resources}</resources><build>{build}</build></model>"
    ).encode()


def _rels(*relationships):
    body = "".join(relationships)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{body}</Relationships>"
    ).encode()


_MODEL_REL = (
    '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
)
_THUMB_REL = (
    '<Relationship Target="/Metadata/thumbnail.png" Id="rel-2" '
    'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/>'
)


def _cube_3mf(path, with_thumbnail=False):
    resources = _mesh_object("1", _CUBE_VERTICES, _CUBE_TRIANGLES)
    doc = _model_doc(resources, '<item objectid="1"/>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _rels(_MODEL_REL, _THUMB_REL) if with_thumbnail else _rels(_MODEL_REL))
        z.writestr("3D/3dmodel.model", doc)
        if with_thumbnail:
            buffer = io.BytesIO()
            Image.new("RGB", (64, 64), (200, 30, 30)).save(buffer, "PNG")
            z.writestr("Metadata/thumbnail.png", buffer.getvalue())
    return path


# --- the pure helpers ---


def test_the_record_layout_is_fifty_bytes():
    """vectors_to_binary_stl writes numpy-stl's dtype straight out, which
    is only binary STL while the record packs to exactly 50 bytes."""
    assert stl_mesh.Mesh.dtype.itemsize == 50


def test_a_binary_stl_is_recognised_by_its_size(tmp_path, cube_stl):
    path = cube_stl(tmp_path / "cube.stl")
    assert mesh_export.is_binary_stl(path, path.stat().st_size)


def test_a_binary_stl_whose_header_says_solid_is_still_binary(tmp_path, cube_stl):
    path = cube_stl(tmp_path / "cube.stl")
    data = bytearray(path.read_bytes())
    data[:10] = b"solid cube"
    path.write_bytes(bytes(data))

    assert mesh_export.is_binary_stl(path, path.stat().st_size)


def test_an_ascii_stl_is_not_binary(tmp_path, cube_stl):
    path = cube_stl(tmp_path / "cube.stl", ascii=True)
    assert not mesh_export.is_binary_stl(path, path.stat().st_size)


def test_a_file_shorter_than_a_header_is_not_binary(tmp_path):
    path = tmp_path / "stub.stl"
    path.write_bytes(b"solid stub")
    assert not mesh_export.is_binary_stl(path, path.stat().st_size)


def test_a_count_that_disagrees_with_the_size_is_not_binary(tmp_path, cube_stl):
    path = cube_stl(tmp_path / "cube.stl")
    path.write_bytes(path.read_bytes() + b"\0")
    assert not mesh_export.is_binary_stl(path, path.stat().st_size)


def test_non_finite_triangles_are_dropped_on_the_way_out():
    vectors = np.zeros((3, 3, 3), dtype=np.float32)
    vectors[1, 2, 0] = np.nan
    vectors[2, 0, 1] = np.inf

    data = mesh_export.vectors_to_binary_stl(vectors)

    assert int.from_bytes(data[80:84], "little") == 1
    assert len(data) == 84 + 50


def test_the_export_etag_changes_with_the_file_and_the_converter(monkeypatch):
    first = mesh_export.export_etag(1_000, 684)

    assert mesh_export.export_etag(1_001, 684) != first
    assert mesh_export.export_etag(1_000, 685) != first
    monkeypatch.setattr(mesh_export, "MESH_EXPORT_VERSION", mesh_export.MESH_EXPORT_VERSION + 1)
    assert mesh_export.export_etag(1_000, 684) != first


# --- the registry ---


def test_the_viewer_formats_are_the_mesh_renderers():
    """Every format the viewer converts is one the thumbnails render from
    geometry - the two must not drift. The mesh route's set is the
    renderer set minus the formats that lift an embedded picture instead
    of reading a mesh (skp, c4d, max, lys, lyt)."""
    from omnichest3d.rendering.embedded_preview import render_embedded_preview

    mesh_renderers = {ext for ext, fn in _RENDERERS.items() if fn is not render_embedded_preview}
    assert set(mesh_export._LOADERS) == mesh_renderers
    assert viewer.MESH_ROUTE_EXTS == mesh_renderers


def test_can_convert_matches_the_registry_case_insensitively(tmp_path):
    assert mesh_export.can_convert("STL")
    assert mesh_export.can_convert("3mf")
    assert mesh_export.can_convert("BLEND")
    assert not mesh_export.can_convert("lys")


# --- the conversion task, in-process (no worker) ---


def test_an_ascii_stl_converts_to_a_binary_stl_file(tmp_path, cube_stl):
    source = cube_stl(tmp_path / "cube.stl", ascii=True)
    dest = tmp_path / "out.stl"

    count = mesh_export._convert_task(str(source), "stl", str(dest))

    assert count == 12
    assert dest.stat().st_size == 84 + 50 * 12
    back = stl_mesh.Mesh.from_file(str(dest))
    np.testing.assert_array_equal(back.vectors, stl_mesh.Mesh.from_file(str(source)).vectors)


def test_the_extension_is_matched_whatever_its_case(tmp_path, cube_stl):
    source = cube_stl(tmp_path / "CUBE.STL", ascii=True)
    dest = tmp_path / "out.stl"
    assert mesh_export._convert_task(str(source), "STL", str(dest)) == 12


def test_a_3mf_converts_through_its_mesh_not_its_embedded_picture(tmp_path):
    """A 3MF carrying both a cube and an embedded thumbnail converts to
    the cube's 12 triangles. render_3mf_thumbnail would prefer the
    picture; the viewer's loader must read the geometry."""
    source = _cube_3mf(tmp_path / "cube.3mf", with_thumbnail=True)
    # The thumbnail path really does prefer the embedded PNG here...
    assert render_3mf_thumbnail(source, 64).ok
    # ...but the mesh route reads the cube.
    dest = tmp_path / "out.stl"
    assert mesh_export._convert_task(str(source), "3mf", str(dest)) == 12
    assert dest.stat().st_size == 84 + 50 * 12


def test_a_multipart_3mf_resolves_its_component_paths(tmp_path):
    """Two parts, each a document defining its own object id="1" - the
    Production Extension shape most of this library's 3MFs use. The
    loader must resolve both part paths and keep the two id="1" meshes
    apart, not collapse them to one."""
    main = _model_doc(
        '<object id="1" type="model"><components>'
        '<component objectid="1" path="/3D/Objects/a.model"/>'
        '<component objectid="1" path="/3D/Objects/b.model"/>'
        "</components></object>",
        '<item objectid="1"/>',
    )
    part_a = _model_doc(_mesh_object("1", _CUBE_VERTICES, _CUBE_TRIANGLES), "")
    shifted = [(x + 10, y, z) for x, y, z in _CUBE_VERTICES]
    part_b = _model_doc(_mesh_object("1", shifted, _CUBE_TRIANGLES), "")
    path = tmp_path / "multi.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _rels(_MODEL_REL))
        z.writestr("3D/3dmodel.model", main)
        z.writestr("3D/Objects/a.model", part_a)
        z.writestr("3D/Objects/b.model", part_b)

    dest = tmp_path / "out.stl"
    count = mesh_export._convert_task(str(path), "3mf", str(dest))

    assert count == 24  # two cubes, kept apart


# --- the upright bake ---


def test_the_upright_task_bakes_the_orientation_into_the_stl(tmp_path, cube_stl):
    """`_upright_task` writes a binary STL whose vertices are the source's
    turned by the code - exactly what orientation.apply produces, so the
    downloaded copy carries the correction every preview draws."""
    source = cube_stl(tmp_path / "cube.stl")
    dest = tmp_path / "up.stl"

    count = mesh_export._upright_task(str(source), "stl", _TURN_X, str(dest))

    assert count == 12
    baked = stl_mesh.Mesh.from_file(str(dest)).vectors
    original = stl_mesh.Mesh.from_file(str(source)).vectors
    expected = orientation.apply(original.astype(np.float32), _TURN_X)
    np.testing.assert_array_equal(baked, expected)
    # The turn actually moved the geometry - not a no-op.
    assert not np.array_equal(baked, original)



def test_an_obj_downloaded_upright_is_turned_after_its_quarter_turn(tmp_path):
    """The download carries the turn as the picture draws it: an OBJ's
    quarter turn to Z-up first, then the saved turn, so it matches the
    same model in an STL, already Z-up, under the same turn."""
    obj = tmp_path / "lopsided.obj"
    obj.write_text("v 0 0 0\nv 1 0 0\nv 0 2 0\nv 0 0 3\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n")
    stl = tmp_path / "lopsided.stl"
    # The same points turned (x, y, z) -> (x, -z, y), as an OBJ is read.
    z_up = [(0, 0, 0), (1, 0, 0), (0, 0, 2), (0, -3, 0)]
    faces = [(0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3)]
    stl.write_bytes(mesh_export.vectors_to_binary_stl(np.array([[z_up[i] for i in face] for face in faces])))
    code = orientation.turn(orientation.turn(None, "z"), "y")

    mesh_export._upright_task(str(obj), "obj", code, str(tmp_path / "obj-up.stl"))
    mesh_export._upright_task(str(stl), "stl", code, str(tmp_path / "stl-up.stl"))

    from_obj = stl_mesh.Mesh.from_file(str(tmp_path / "obj-up.stl")).vectors
    np.testing.assert_array_equal(from_obj, stl_mesh.Mesh.from_file(str(tmp_path / "stl-up.stl")).vectors)
    assert not np.array_equal(from_obj, stl_mesh.Mesh.from_file(str(stl)).vectors)

def test_the_upright_kind_and_etag_are_filesystem_safe_and_unique():
    """The kind (a cache-file segment) and ETag token carry the code with
    no comma or minus - a "-1" becomes "n1" - so they never break the
    cache name's field separator, and a different turn is a different
    token."""
    kind = mesh_export.upright_kind(_TURN_X)
    assert "," not in kind and "-" not in kind
    assert kind == "up" + _TURN_X.replace(",", "").replace("-", "n")
    other = orientation.to_code(orientation.TURNS["y"])
    assert mesh_export.upright_kind(other) != kind


def test_the_upright_etag_changes_with_the_file_the_turn_and_the_converter(monkeypatch):
    first = mesh_export.upright_etag(1_000, 684, _TURN_X)

    assert mesh_export.upright_etag(1_001, 684, _TURN_X) != first
    assert mesh_export.upright_etag(1_000, 685, _TURN_X) != first
    assert mesh_export.upright_etag(1_000, 684, orientation.to_code(orientation.TURNS["y"])) != first
    monkeypatch.setattr(mesh_export, "MESH_EXPORT_VERSION", mesh_export.MESH_EXPORT_VERSION + 1)
    assert mesh_export.upright_etag(1_000, 684, _TURN_X) != first


def test_convert_upright_runs_in_the_worker(tmp_path, cube_stl):
    """The kept worker bakes the turn off-process, like `convert` does the
    plain conversion."""
    source = cube_stl(tmp_path / "cube.stl")
    dest = tmp_path / "up.stl"
    converter = mesh_export.MeshConverter()
    try:
        assert converter.convert_upright(source, "stl", _TURN_X, dest) == 12
    finally:
        converter.shutdown()
    baked = stl_mesh.Mesh.from_file(str(dest)).vectors
    expected = orientation.apply(
        stl_mesh.Mesh.from_file(str(source)).vectors.astype(np.float32), _TURN_X
    )
    np.testing.assert_array_equal(baked, expected)


def test_a_count_no_stl_holds_reaches_the_server_as_the_readers_words(tmp_path):
    """The loader's own error comes back from the worker: one whose header
    counts more triangles than any STL holds is rebuilt from its arguments
    on the way, as every exception is."""
    source = tmp_path / "hornboy.stl"
    source.write_bytes(b"B3dwarf Hornboy".ljust(80, b"\x00") + b"0000")
    converter = mesh_export.MeshConverter()
    try:
        with pytest.raises(CountNoStlHas) as refused:
            converter.convert(source, "stl", tmp_path / "out.stl")
    finally:
        converter.shutdown()
    assert str(refused.value) == "its header counts 808,464,432 triangles, more than any STL holds"


# --- the worker ---


def test_the_converter_keeps_one_worker():
    assert mesh_export.WORKER_COUNT == 1


def test_a_killed_worker_is_reported_and_the_next_conversion_works(tmp_path, cube_stl):
    """A worker taken mid-job - the OOM killer's signature - breaks the
    pool. The converter must report it and rebuild, so the next request
    is served rather than inheriting a dead pool."""
    converter = mesh_export.MeshConverter()
    try:
        with pytest.raises(mesh_export.MeshConversionKilled):
            converter._run(mesh_export._die_task)

        source = cube_stl(tmp_path / "cube.stl", ascii=True)
        dest = tmp_path / "after.stl"
        assert converter.convert(source, "stl", dest) == 12
        assert dest.stat().st_size == 84 + 50 * 12
    finally:
        converter.shutdown()


# --- a bounded queue, and a time limit ---------------


def test_a_conversion_past_its_time_is_stopped_and_the_next_works(tmp_path, cube_stl):
    """Every request waiting on a conversion holds one of the server's 40
    request threads, and nothing bounded the wait. A worker that runs past
    its limit is killed - shutting the pool down alone would leave it
    running, holding its memory - and the pool is rebuilt."""
    import time

    converter = mesh_export.MeshConverter()
    try:
        started = time.monotonic()
        with pytest.raises(mesh_export.MeshConversionKilled, match="longer than"):
            converter._run(mesh_export._sleep_task, 60, timeout=0.5)
        assert time.monotonic() - started < 30  # the spawn, then half a second - not the minute

        source = cube_stl(tmp_path / "cube.stl", ascii=True)
        dest = tmp_path / "after.stl"
        assert converter.convert(source, "stl", dest) == 12
    finally:
        converter.shutdown()


def test_a_busy_slot_says_so_within_its_wait():
    import threading
    import time

    slot = mesh_export.ConversionSlot(wait_seconds=0.2, max_waiting=4)
    holding, release = threading.Event(), threading.Event()

    def hold():
        with slot.hold():
            holding.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert holding.wait(5)
        started = time.monotonic()
        with pytest.raises(mesh_export.ConverterBusy, match="another model is being converted"):
            with slot.hold():
                pass
        assert time.monotonic() - started < 2
    finally:
        release.set()
        thread.join()
    with slot.hold():
        pass  # free again once the holder is done


def test_past_the_waiting_limit_the_answer_is_immediate():
    slot = mesh_export.ConversionSlot(wait_seconds=30, max_waiting=0)
    import threading

    holding, release = threading.Event(), threading.Event()

    def hold():
        with slot.hold():
            holding.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert holding.wait(5)
        with pytest.raises(mesh_export.ConverterBusy, match="waiting"):
            with slot.hold():
                pass
    finally:
        release.set()
        thread.join()


def test_the_slot_is_re_entrant_for_its_holder():
    """get_or_build holds it for the cache re-check and then calls the
    converter, which takes it again on the same thread."""
    slot = mesh_export.ConversionSlot(wait_seconds=0.1)
    with slot.hold():
        with slot.hold():
            pass
