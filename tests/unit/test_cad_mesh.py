"""STEP and IGES (rendering/cad_mesh.py): what is read of a file, what a
reading may take, and what comes of one that runs out of it."""

from __future__ import annotations

import json
import pickle
import struct

import cascadio
import numpy as np
import pytest
from stl import mesh as stl_mesh

from omnichest3d import orientation
from omnichest3d.config import RENDER_PEAK_RSS_RATIO, RENDER_SIZE_WEIGHTS, VIEWER_SIZE_WEIGHTS, Config
from omnichest3d.execution import thumbnailing
from omnichest3d.rendering import cad_mesh
from omnichest3d.rendering.cad_mesh import (
    CAD_EXTS,
    COARSE_MM,
    FINE_MM,
    MOST_MEMORY_BYTES,
    Colour,
    Limits,
    limits_within,
    load_cad_exact,
    read_cad,
    render_cad_thumbnail,
)
from omnichest3d.rendering.result import SkipReason
from omnichest3d.webui import mesh_export, viewer
from tests.unit.cad_files import Box, iges_file, step_file

_RED, _BLUE = (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)
_TALL = Box((1, 2, 10))


def _write(tmp_path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _extent(vectors: np.ndarray) -> list[float]:
    flat = vectors.reshape(-1, 3)
    return [round(float(n), 3) for n in flat.max(0) - flat.min(0)]


def test_the_four_are_drawn_served_and_weighed():
    assert CAD_EXTS == {"step", "stp", "igs", "iges"}
    for ext in CAD_EXTS:
        assert thumbnailing._RENDERERS[ext] is render_cad_thumbnail
        assert mesh_export.can_convert(ext)
        assert ext in viewer.MESH_ROUTE_EXTS
        assert ext in RENDER_SIZE_WEIGHTS
        assert ext in VIEWER_SIZE_WEIGHTS


# --- what is read --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "data", "extent"),
    [
        ("part.step", step_file(_TALL), [1, 2, 10]),
        ("PART.STP", step_file(_TALL), [1, 2, 10]),
        ("meters.step", step_file(_TALL, unit="m"), [1000, 2000, 10000]),
        ("panel.igs", iges_file(10), [1, 0, 10]),
        ("panel.IGES", iges_file(10), [1, 0, 10]),
        ("inches.igs", iges_file(10, unit="in"), [25.4, 0, 254]),
    ],
)
def test_a_model_is_read_in_millimeters_and_stands_as_its_file_has_it(tmp_path, name, data, extent):
    """Which unit cascadio answers in differs between the two formats, and is
    a new version's to change: this says so."""
    mesh = read_cad(_write(tmp_path, name, data))

    assert _extent(mesh.vectors) == extent
    assert mesh.vectors.dtype == np.float32
    assert (mesh.colours, mesh.coarse) == ((), False)


def test_two_solids_stand_where_the_file_puts_them(tmp_path):
    mesh = read_cad(_write(tmp_path, "two.step", step_file(_TALL, Box((3, 3, 1), at=(20, 0, 0)))))

    assert _extent(mesh.vectors) == [23, 3, 10]
    assert len(mesh.vectors) == 24


def test_each_solid_has_its_color_and_how_much_light_passes_through_it(tmp_path):
    glass = Box((3, 3, 1), at=(20, 0, 0), colour=(0.2, 0.4, 0.8), transparency=0.75)
    mesh = read_cad(_write(tmp_path, "two.step", step_file(_TALL._replace(colour=_RED), glass)))

    assert set(mesh.colours) == {Colour(0xFF0000, 1.0), Colour(0x3366CC, 0.25)}
    tall = mesh.vectors.max(axis=(1, 2)) <= 10
    [red] = {mesh.colours[mark - 1].rgb for mark in mesh.marks[tall]}
    [blue] = {mesh.colours[mark - 1].rgb for mark in mesh.marks[~tall]}
    assert (red, blue) == (0xFF0000, 0x3366CC)


@pytest.mark.parametrize("second", [Box((3, 3, 1), at=(20, 0, 0), colour=_RED), None])
def test_a_model_in_one_color_is_gray_as_every_other_is(tmp_path, second):
    boxes = [_TALL._replace(colour=_RED), *([second] if second else [])]
    mesh = read_cad(_write(tmp_path, "red.step", step_file(*boxes)))

    assert mesh.colours == () and not mesh.marks.any()


def test_a_solid_without_a_color_stays_gray_beside_one_that_has_one(tmp_path):
    boxes = [_TALL._replace(colour=_RED), Box((3, 3, 1), at=(20, 0, 0))]
    mesh = read_cad(_write(tmp_path, "half.step", step_file(*boxes)))

    assert mesh.colours == (Colour(0xFF0000, 1.0),)
    assert sorted(mesh.marks.tolist()) == [0] * 12 + [1] * 12


def test_the_colors_an_iges_file_names_do_not_reach_the_tool(tmp_path):
    """cascadio leaves them out. A version that does not makes a line of the
    manual wrong."""
    mesh = read_cad(_write(tmp_path, "red.igs", iges_file(10, 4, colours=(2, 4))))

    assert mesh.colours == ()


def test_more_colors_than_a_mark_can_name_take_the_nearest():
    """The one on the most triangles is kept first."""
    paints = [Colour(n, 1.0) for n in range(1, 256)] + [Colour(0xF0F000, 1.0), Colour(0x000003, 0.5)]
    marks, colours = cad_mesh._numbered(paints, [2] * 255 + [9, 1])

    assert len(colours) == 255 and colours[0] == Colour(0xF0F000, 1.0)
    assert colours[marks[-1] - 1] == Colour(0x000003, 1.0)
    assert all(1 <= mark <= 255 for mark in marks)


def _document(nodes: list[dict]) -> tuple[dict, memoryview]:
    """glTF with one triangle, placed by `nodes`."""
    points = np.array([(0, 0, 0), (1, 0, 0), (0, 1, 0)], dtype="<f4").tobytes()
    body = points + np.array([0, 1, 2], dtype="<u2").tobytes()
    document = {
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": nodes,
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
        "bufferViews": [{"byteLength": 36}, {"byteOffset": 36, "byteLength": 6}],
    }
    return document, memoryview(body)


def test_a_part_named_in_two_places_is_drawn_in_both():
    """Each place is its own node's, under the one above it."""
    half = 0.5**0.5
    nodes = [
        {"children": [1, 2], "translation": [10, 0, 0]},
        {"mesh": 0, "rotation": [0, 0, half, half], "scale": [2, 2, 2]},  # a quarter turn about Z
        {"mesh": 0, "matrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 5, 1]},
    ]
    mesh = cad_mesh._mesh(*_document(nodes), 1.0)

    np.testing.assert_allclose(mesh.vectors[0], [(10, 0, 0), (10, 2, 0), (8, 0, 0)], atol=1e-6)
    np.testing.assert_allclose(mesh.vectors[1], [(10, 0, 5), (11, 0, 5), (10, 1, 5)], atol=1e-6)


def test_a_mirrored_part_keeps_its_outside_out():
    mesh = cad_mesh._mesh(*_document([{"mesh": 0, "scale": [-1, 1, 1]}]), 1.0)

    a, b, c = mesh.vectors[0]
    assert np.cross(b - a, c - a)[2] > 0


# --- what a reading may take ---------------------------------------------------


@pytest.fixture
def asked(monkeypatch):
    """Every call of the reader, by precision and cores. `asked.fails` is
    what a call of each raises instead of reading."""

    class Asked(list):
        fails: dict[tuple[float, bool], Exception] = {}

    calls = Asked()
    calls.fails = {}
    real = cascadio.load

    def load(data, **how):
        one = (how["tol_linear"], how["use_parallel"])
        calls.append(one)
        calls.how = how
        if one in calls.fails:
            raise calls.fails[one]
        return real(data, **how)

    monkeypatch.setattr(cascadio, "load", load)
    return calls


def test_a_thumbnail_is_read_with_one_core_and_the_view_with_all(tmp_path, asked):
    path = _write(tmp_path, "part.step", step_file(_TALL))

    read_cad(path, Limits(memory_bytes=700_000_000))
    assert asked == [(FINE_MM, False)]
    assert asked.how["memory_limit"] == 700_000_000
    read_cad(path, Limits(all_cores=True))
    assert asked[1:] == [(FINE_MM, True)]


def test_every_core_out_of_memory_leaves_one_to_read_it_as_finely(tmp_path, asked):
    asked.fails = {(FINE_MM, True): MemoryError()}
    mesh = read_cad(_write(tmp_path, "part.step", step_file(_TALL)), Limits(all_cores=True))

    assert asked == [(FINE_MM, True), (FINE_MM, False)]
    assert not mesh.coarse


@pytest.mark.parametrize("all_cores", [False, True])
@pytest.mark.parametrize("failure", [MemoryError(), TimeoutError()])
def test_a_file_that_takes_too_much_is_read_less_finely(tmp_path, asked, failure, all_cores):
    asked.fails = {(FINE_MM, True): failure, (FINE_MM, False): failure}
    mesh = read_cad(_write(tmp_path, "part.step", step_file(_TALL)), Limits(all_cores=all_cores))

    assert mesh.coarse and _extent(mesh.vectors) == [1, 2, 10]
    # Fewer cores would not make it faster.
    twice = all_cores and isinstance(failure, MemoryError)
    assert asked == [(FINE_MM, all_cores), *([(FINE_MM, False)] if twice else []), (COARSE_MM, all_cores)]


def test_more_triangles_than_can_be_drawn_are_read_less_finely_or_not_at_all(tmp_path, asked, monkeypatch):
    path = _write(tmp_path, "part.step", step_file(_TALL))
    for memory, failure in ((MOST_MEMORY_BYTES, cad_mesh.OverTheMost), (2_000_000_000, cad_mesh.NotEnoughMemory)):
        for allowed in (12, 11):
            monkeypatch.setattr(cad_mesh, "RENDER_PEAK_RSS_RATIO", memory / 50 / (allowed + 0.5))
            assert Limits(memory).triangles == allowed
            asked.clear()
            if allowed == 12:
                assert len(read_cad(path, Limits(memory)).vectors) == 12
                continue
            with pytest.raises(cad_mesh.NotEnoughMemory) as failed:
                read_cad(path, Limits(memory, all_cores=True))
            assert type(failed.value) is failure
            assert asked == [(FINE_MM, True), (COARSE_MM, True)]  # one core gives as many


def test_a_copy_people_print_is_never_read_less_finely(tmp_path, asked):
    asked.fails = {(FINE_MM, False): MemoryError()}
    path = _write(tmp_path, "part.step", step_file(_TALL))

    with pytest.raises(cad_mesh.NotEnoughMemory):
        load_cad_exact(path, Limits(memory_bytes=1_000_000_000))
    assert asked == [(FINE_MM, False)]


@pytest.mark.parametrize(
    ("limits", "failure", "reason", "said"),
    [
        (Limits(memory_bytes=1_000_000_000), MemoryError(), SkipReason.TOO_LARGE, "more memory than it may take now"),
        (Limits(), MemoryError(), SkipReason.UNREADABLE, "more than 4.00 GB of memory"),
        (Limits(), TimeoutError(), SkipReason.UNREADABLE, "too long"),
        (Limits(), RuntimeError("worker died"), SkipReason.UNREADABLE, "the CAD reader failed: worker died"),
    ],
)
def test_why_a_file_has_no_thumbnail_is_said(tmp_path, asked, limits, failure, reason, said):
    """Free memory comes back, so a file short of it is tried again in the
    next pass. What needs more than any file may take is not."""
    asked.fails = {(precision, False): failure for precision in (FINE_MM, COARSE_MM)}
    result = render_cad_thumbnail(_write(tmp_path, "part.step", step_file(_TALL)), 64, limits=limits)

    assert result.reason is reason and said in result.detail


def test_a_failure_survives_the_way_back_from_a_worker():
    for kind in (cad_mesh.NotEnoughMemory, cad_mesh.OverTheMost, cad_mesh.TooSlow):
        back = pickle.loads(pickle.dumps(kind("why")))
        assert type(back) is kind and str(back) == "why"


def test_a_reading_is_held_to_what_one_render_may_use():
    assert limits_within(0, 60) == Limits(seconds=60)
    small = limits_within(1_200_000_000, 60, all_cores=True)
    assert small.memory_bytes == 1_200_000_000 and small.all_cores
    assert small.triangles == 4_000_000  # 0.2 GB of mesh, which takes six times that to draw
    assert limits_within(64_000_000_000, 60).memory_bytes == MOST_MEMORY_BYTES


def test_the_thumbnails_read_within_maximum_rendering_ram_usage(tmp_path, asked):
    config = Config(
        stl_dl_path=tmp_path / "dl", stl_tmp_path=tmp_path / "tmp", stl_out_path=tmp_path, config_path=tmp_path / "c",
        log_level="INFO", free_space_floor_gb=1.0, free_space_safety_margin=1.15,
        max_model_bytes=200_000_000, save_full_size_previews=False,
    )  # fmt: skip
    path = _write(tmp_path, "part.step", step_file(_TALL))
    render = thumbnailing._render_small_and_save_preview(config, path, preview_size_px=128)

    assert render.image is not None
    assert asked.how["memory_limit"] == 200_000_000 * RENDER_PEAK_RSS_RATIO


# --- what is drawn, and what is not --------------------------------------------


@pytest.mark.parametrize(("name", "data"), [("part.stp", step_file(_TALL)), ("panel.igs", iges_file(10, 4))])
def test_a_thumbnail_is_drawn(tmp_path, name, data):
    result = render_cad_thumbnail(_write(tmp_path, name, data), 128)

    assert result.ok, result.detail
    assert result.image.size == (128, 128)


@pytest.mark.parametrize(
    ("name", "data", "reason"),
    [
        ("part.step", b"\x89PNG\r\n\x1a\n" + bytes(200), SkipReason.NOT_A_MODEL),
        ("part.step", b"", SkipReason.UNREADABLE),
        ("part.igs", b"nothing of the kind\n" * 20, SkipReason.UNREADABLE),
        ("part.step", step_file(_TALL)[:2500], SkipReason.UNREADABLE),
    ],
)
def test_a_file_that_is_not_one_is_said(tmp_path, name, data, reason):
    assert render_cad_thumbnail(_write(tmp_path, name, data), 64).reason is reason


# --- the 3D view's copy --------------------------------------------------------


def _records(path) -> np.ndarray:
    return np.frombuffer(path.read_bytes()[84:], dtype=stl_mesh.Mesh.dtype)


def test_the_view_is_sent_each_color_with_the_triangles_that_have_it(tmp_path):
    glass = Box((3, 3, 1), at=(20, 0, 0), colour=(0.2, 0.4, 0.8), transparency=0.75)
    source = _write(tmp_path, "two.step", step_file(_TALL._replace(colour=_RED), glass, Box((1, 1, 1), at=(30, 0, 0))))
    sent = tmp_path / "sent.stl"

    assert mesh_export._convert_task(str(source), "STEP", str(sent)) == 36
    records = _records(sent)
    told = {(int(r["attr"][0]), *(round(float(n), 2) for n in r["normals"])) for r in records}
    assert told == {(0, 0, 0, 0), (1, 0, 0xFF0000 + 1, 1.0), (2, 0, 0x3366CC + 1, 0.25)}
    assert b"lower precision" not in sent.read_bytes()[:80]


def test_the_view_is_told_of_a_lower_precision(tmp_path, asked):
    asked.fails = {(FINE_MM, False): MemoryError()}
    source, sent = _write(tmp_path, "part.step", step_file(_TALL)), tmp_path / "sent.stl"

    mesh_export._convert_task(str(source), "step", str(sent), Limits())
    head = sent.read_bytes()[:80]
    assert head.startswith(b"OmniChest 3D mesh export, lower precision ")
    assert not _records(sent)["attr"].any()


def test_an_upright_copy_is_turned_and_holds_no_colors(tmp_path, asked):
    source = _write(
        tmp_path, "two.step", step_file(_TALL._replace(colour=_RED), Box((3, 3, 1), at=(20, 0, 0), colour=_BLUE))
    )
    sent = tmp_path / "up.stl"

    mesh_export._upright_task(str(source), "step", orientation.turn(None, "x"), str(sent), Limits())
    records = _records(sent)
    assert _extent(records["vectors"]) == [23, 10, 3]
    assert not records["attr"].any() and not records["normals"].any()
    asked.fails = {(FINE_MM, False): MemoryError()}
    with pytest.raises(cad_mesh.NotEnoughMemory):
        mesh_export._upright_task(str(source), "step", orientation.turn(None, "x"), str(sent), Limits())


def test_the_reader_is_given_no_more_than_its_format_holds():
    """The parts of glTF this reads are the ones cascadio writes."""
    glb = cascadio.load(step_file(_TALL), file_type="step")
    (length,) = struct.unpack_from("<I", glb, 12)
    document = json.loads(glb[20 : 20 + length])
    assert len(document["buffers"]) == 1
    assert {a["componentType"] for a in document["accessors"]} <= set(cad_mesh._NUMBER)
    assert all("sparse" not in a for a in document["accessors"])
