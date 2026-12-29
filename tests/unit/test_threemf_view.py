"""A .3mf's triangles with their filaments, for the 3D view
(rendering/threemf_view.py)."""

from __future__ import annotations

import random
import zipfile

import numpy as np
import pytest

from tests.unit.test_project_colours import _bambu, _prusa
from omnichest3d.rendering import project_colours, threemf_view
from omnichest3d.rendering.threemf_mesh import load_3mf_vectors
from omnichest3d.rendering.threemf_view import load_3mf_view
from omnichest3d.webui import mesh_export

TWO = ["#000000", "#D6001C"]


def _filaments(marks) -> list[int]:
    return (marks & 0xFF).tolist()


def _plates(marks) -> list[int]:
    return (marks >> 8).tolist()


def _area(vectors) -> np.ndarray:
    return np.linalg.norm(np.cross(vectors[:, 1] - vectors[:, 0], vectors[:, 2] - vectors[:, 0]), axis=1) / 2


# --- a painted triangle's pieces ------------------------------------------------


def _shares(code: str) -> list[float]:
    """Each piece's share of the triangle's area, in the order read."""
    corners, _states = threemf_view._pieces(code)
    return [round(float(abs(np.linalg.det(piece))), 4) for piece in corners]


def test_a_triangle_painted_whole_is_one_piece():
    corners, states = threemf_view._pieces("8")
    assert corners.tolist() == [[[1, 0, 0], [0, 1, 0], [0, 0, 1]]]
    assert states.tolist() == [2]


def test_one_side_halved_makes_two_pieces_the_last_read_first():
    """Side 0 special: the side across from the first corner is halved."""
    corners, states = threemf_view._pieces("481")
    assert states.tolist() == [2, 1]
    # (b+c)/2, c, a and then a, b, (b+c)/2.
    assert corners[0].tolist() == [[0, 0.5, 0.5], [0, 0, 1], [1, 0, 0]]
    assert corners[1].tolist() == [[1, 0, 0], [0, 1, 0], [0, 0.5, 0.5]]


def test_the_special_side_turns_the_split():
    corners, _states = threemf_view._pieces("485")
    # Special side 1: the corners are taken from the second on.
    assert corners[1].tolist() == [[0, 1, 0], [0, 0, 1], [0.5, 0, 0.5]]


def test_two_and_three_sides_halved():
    assert _shares("4482") == [0.5, 0.25, 0.25]
    assert _shares("44483") == [0.25, 0.25, 0.25, 0.25]


def test_a_piece_split_again_keeps_the_whole_area():
    corners, states = threemf_view._pieces("4" + "48" + "1" + "1")
    assert len(states) == 3 and sum(_shares("4" + "48" + "1" + "1")) == pytest.approx(1)
    assert corners.sum(axis=2) == pytest.approx(np.ones((3, 3)))


def test_the_pieces_name_the_filaments_the_colour_list_reads():
    """One code, two readers: project_colours' list and the view's pieces."""
    pick = random.Random(7)

    def written(depth: int) -> str:
        sides = pick.choice((0, 0, 1, 2, 3)) if depth else pick.choice((1, 2, 3))
        if sides == 0 or depth > 4:
            state = pick.randint(0, 34)
            if state < 3:
                return f"{state << 2:X}"
            digits, rest = "C", state - 3
            while rest >= 15:
                digits, rest = digits + "F", rest - 15
            return digits + f"{rest:X}"
        return f"{(pick.randint(0, 2) if sides < 3 else 0) << 2 | sides:X}" + "".join(
            written(depth + 1) for _ in range(sides + 1)
        )

    for _ in range(200):
        code = written(0)[::-1]
        corners, states = threemf_view._pieces(code)
        named, keeps_own = project_colours._states(code)
        assert set(states.tolist()) - {0} == named, code
        assert (0 in states) == keeps_own, code
        assert sum(_shares(code)) == pytest.approx(1, abs=1e-2), code


@pytest.mark.parametrize("code", ["1", "C", "FC", "xyz"])
def test_a_code_that_cannot_be_read_leaves_the_triangle_whole_in_its_own(code):
    corners, states = threemf_view._pieces(code)
    assert len(corners) == 1 and states.tolist() == [0]


# --- a project's triangles --------------------------------------------------------


def test_a_painted_part_is_split_and_the_rest_is_its_own(tmp_path):
    path = _bambu(
        tmp_path / "cats.3mf", TWO, objects={1: {"filament": 1, "parts": [{"paint": ("8", "481", None, "401")}]}}
    )
    vectors, marks, _layers = load_3mf_view(path)
    # Two whole, the second and fourth in two pieces each.
    assert len(vectors) == 6
    assert sorted(_filaments(marks)) == [1, 1, 1, 1, 2, 2]
    assert _area(vectors).sum() == pytest.approx(_area(load_3mf_vectors(path)).sum(), rel=1e-5)
    assert vectors.dtype == np.float32 and marks.dtype == np.uint16


def test_each_part_has_its_filament_else_its_object_s_else_the_first(tmp_path):
    path = _bambu(
        tmp_path / "parts.3mf",
        ["#000000", "#D6001C", "#FFFFFF"],
        objects={1: {"filament": 2, "parts": [{"filament": 3}, {}]}, 2: {"filament": 0, "parts": [{}]}},
        plates={1: [1], 2: [2]},
    )
    _vectors, marks, _layers = load_3mf_view(path)
    assert _filaments(marks) == [3] * 4 + [2] * 4 + [1] * 4
    assert _plates(marks) == [1] * 8 + [2] * 4


def test_helper_shapes_are_left_out(tmp_path):
    kinds = ("negative_part", "modifier_part", "support_blocker", "support_enforcer")
    path = _bambu(
        tmp_path / "helpers.3mf",
        TWO,
        objects={1: {"filament": 1, "parts": [{}, *({"subtype": kind, "filament": 2} for kind in kinds)]}},
    )
    vectors, marks, _layers = load_3mf_view(path)
    assert len(vectors) == 4 and set(_filaments(marks)) == {1}
    # The thumbnails read the file as before.
    assert len(load_3mf_vectors(path)) == 20


def test_a_file_of_helper_shapes_alone_is_drawn(tmp_path):
    path = _bambu(tmp_path / "x.3mf", TWO, objects={1: {"parts": [{"subtype": "negative_part"}]}})
    assert len(load_3mf_view(path)[0]) == 4


def test_a_prusaslicer_volume_s_filament_paint_and_helpers(tmp_path):
    path = _prusa(
        tmp_path / "prusa.3mf",
        filament_colour="#FF8000;#DB5182;#3EC0FF",
        volumes=[
            {"extruder": 2},
            {"paint": ("0C", None)},
            {"type": "NegativeVolume", "paint": ("8",)},
            {"extruder": 3, "type": "ParameterModifier"},
        ],
    )
    vectors, marks, _layers = load_3mf_view(path)
    assert len(vectors) == 8
    assert _filaments(marks) == [2, 2, 2, 2, 3, 1, 1, 1]


def test_an_item_s_plate_is_told_by_its_place_among_its_object_s(tmp_path):
    """Three copies of one object, the first not to be printed: it still
    counts, or the plates of the others would move up by one."""
    source = _bambu(tmp_path / "one.3mf", TWO)
    path = tmp_path / "three.3mf"
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(path, "w") as new:
        for name in old.namelist():
            text = old.read(name).decode()
            if name == "3D/3dmodel.model":
                text = text.replace(
                    '<item objectid="1"/>',
                    '<item objectid="1" printable="0"/><item objectid="1"/><item objectid="1"/>',
                )
            if name == "Metadata/model_settings.config":
                text = text[: text.index("<plate>")] + "".join(
                    f'<plate><metadata key="plater_id" value="{plate}"/><model_instance>'
                    f'<metadata key="object_id" value="1"/><metadata key="instance_id" value="{plate - 1}"/>'
                    "</model_instance></plate>"
                    for plate in (1, 2, 3)
                ) + "</config>"
            new.writestr(name, text)
    _vectors, marks, _layers = load_3mf_view(path)
    assert _plates(marks) == [2] * 4 + [3] * 4


def test_a_file_that_is_no_project_or_has_broken_settings_is_drawn_unmarked(tmp_path):
    path = _bambu(tmp_path / "a.3mf", TWO, objects={1: {"parts": [{"paint": ("481",)}]}})
    for changed in ("Metadata/project_settings.config", "Metadata/model_settings.config"):
        other = tmp_path / "b.3mf"
        with zipfile.ZipFile(path) as old, zipfile.ZipFile(other, "w") as new:
            for name in old.namelist():
                if name != changed:
                    new.writestr(name, old.read(name))
                elif name.endswith("model_settings.config"):
                    new.writestr(name, "<config><object")
        vectors, marks, _layers = load_3mf_view(other)
        assert len(vectors) == 4 and not marks.any()


def test_a_3mf_with_nothing_to_draw_says_why(tmp_path):
    path = tmp_path / "empty.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", "<model><resources/></model>")
    with pytest.raises(ValueError, match="no <build>"):
        load_3mf_view(path)


# --- parts in one place ---------------------------------------------------------------


def _layers(path) -> list[int]:
    """Each four triangles' layer, a part each, which are all of one."""
    layers = load_3mf_view(path)[2]
    assert layers.dtype == np.uint8 and (layers.reshape(-1, 4) == layers.reshape(-1, 4)[:, :1]).all()
    return layers.reshape(-1, 4)[:, 0].tolist()


def test_a_later_part_in_the_same_place_lies_a_layer_up(tmp_path):
    """A sheet with pieces of other filaments let into it."""
    path = _bambu(
        tmp_path / "panel.3mf",
        TWO,
        objects={
            1: {
                "filament": 1,
                "parts": [
                    {},
                    {"filament": 2, "size": 0.5},
                    {"filament": 1, "size": 0.25},
                    {"filament": 1, "x": 20},  # beside them
                ],
            },
            # Another object: the slicer prints both, whichever is later.
            2: {"filament": 2, "parts": [{}]},
        },
    )
    assert _layers(path) == [0, 1, 2, 0, 0]


def test_parts_of_one_filament_or_only_touching_need_no_layer(tmp_path):
    path = _bambu(
        tmp_path / "bricks.3mf",
        TWO,
        objects={1: {"parts": [{"filament": 1}, {"filament": 1, "size": 0.5}, {"filament": 2, "x": 10}]}},
    )
    assert _layers(path) == [0, 0, 0]


def test_a_painted_part_s_pieces_keep_its_layer(tmp_path):
    path = _bambu(
        tmp_path / "painted.3mf",
        TWO,
        objects={1: {"parts": [{"paint": ("481",)}, {"filament": 1, "size": 0.5, "paint": (None, "481")}]}},
    )
    _vectors, _marks, layers = load_3mf_view(path)
    # Five triangles of each: painted in two filaments, both are in the way.
    assert sorted(layers.tolist()) == [0] * 5 + [1] * 5


def test_a_prusaslicer_volume_lies_over_the_ones_before(tmp_path):
    path = _prusa(
        tmp_path / "prusa.3mf",
        filament_colour="#FF8000;#DB5182",
        volumes=[{"extruder": 1}, {"type": "NegativeVolume"}, {"extruder": 2}, {"extruder": 1}],
    )
    assert _layers(path) == [0, 1, 2]


# --- the bytes the browser is sent --------------------------------------------------


def _attributes(data: bytes) -> list[int]:
    return np.frombuffer(data, dtype=mesh_export.stl_mesh.Mesh.dtype, offset=84)["attr"][:, 0].tolist()


def _sent_layers(data: bytes) -> list[int]:
    return np.frombuffer(data, dtype=mesh_export.stl_mesh.Mesh.dtype, offset=84)["normals"][:, 0].tolist()


def test_the_mesh_sent_carries_the_layers_and_the_upright_copy_does_not(tmp_path):
    path = _bambu(tmp_path / "x.3mf", TWO, objects={1: {"parts": [{}, {"filament": 2, "size": 0.5}]}})
    view, upright = tmp_path / "view.stl", tmp_path / "upright.stl"
    mesh_export._convert_task(str(path), "3mf", str(view))
    assert _sent_layers(view.read_bytes()) == [0] * 4 + [1] * 4
    mesh_export._upright_task(str(path), "3mf", "0,-1,0,1,0,0,0,0,1", str(upright))
    assert _sent_layers(upright.read_bytes()) == [0] * 8


def test_the_mesh_sent_carries_the_marks_and_the_upright_copy_does_not(tmp_path):
    path = _bambu(tmp_path / "cats.3mf", TWO, objects={1: {"filament": 1, "parts": [{"paint": ("8",)}]}})
    view, upright = tmp_path / "view.stl", tmp_path / "upright.stl"
    assert mesh_export._convert_task(str(path), "3MF", str(view)) == 4
    assert _attributes(view.read_bytes()) == [0x0102, 0x0101, 0x0101, 0x0101]
    assert _sent_layers(view.read_bytes()) == [0, 0, 0, 0]
    mesh_export._upright_task(str(path), "3mf", "0,-1,0,1,0,0,0,0,1", str(upright))
    assert _attributes(upright.read_bytes()) == [0, 0, 0, 0]


def test_the_upright_copy_leaves_out_helper_shapes_and_keeps_painted_triangles_whole(tmp_path):
    """In an STL a cut-out is a solid part, which a slicer prints."""
    path = _bambu(
        tmp_path / "cats.3mf",
        TWO,
        objects={1: {"filament": 1, "parts": [{"paint": ("481",)}, {"subtype": "negative_part"}]}},
    )
    upright = tmp_path / "upright.stl"
    assert mesh_export._upright_task(str(path), "3MF", "0,-1,0,1,0,0,0,0,1", str(upright)) == 4
    turned = np.frombuffer(upright.read_bytes(), dtype=mesh_export.stl_mesh.Mesh.dtype, offset=84)["vectors"]
    before = load_3mf_vectors(path)[:4]
    assert turned == pytest.approx(np.stack([-before[..., 1], before[..., 0], before[..., 2]], axis=-1))

    prusa = _prusa(
        tmp_path / "prusa.3mf", filament_colour="#FF8000;#DB5182", volumes=[{}, {"type": "SupportBlocker"}, {}]
    )
    assert mesh_export._upright_task(str(prusa), "3mf", "0,-1,0,1,0,0,0,0,1", str(upright)) == 8

    alone = _bambu(tmp_path / "x.3mf", TWO, objects={1: {"parts": [{"subtype": "negative_part"}]}})
    assert mesh_export._upright_task(str(alone), "3mf", "0,-1,0,1,0,0,0,0,1", str(upright)) == 4


def test_a_dropped_triangle_takes_its_mark_and_layer_with_it():
    vectors = np.zeros((3, 3, 3), dtype=np.float32)
    vectors[1, 0, 0] = np.nan
    marks, layers = np.array([1, 2, 3], dtype=np.uint16), np.array([0, 1, 2], dtype=np.uint8)
    data = mesh_export.vectors_to_binary_stl(vectors, marks, layers)
    assert _attributes(data) == [1, 3] and _sent_layers(data) == [0, 2]
