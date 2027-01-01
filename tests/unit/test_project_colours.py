"""A slicer project's colours: read from a `.3mf` by
rendering/project_colours.py, kept by the thumbnails as they draw and by
Refresh library's Colours stage, and shown on the pack page and the model's
page."""

from __future__ import annotations

import json
import re
import sqlite3
import zipfile
from pathlib import Path

import pytest

from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db
from omnichest3d.execution import colour_reading
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.rendering import project_colours
from omnichest3d.rendering.project_colours import COLOURS, NONE, ONE, UNREADABLE, read_project_colours

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

#: Four vertices and four triangles: a tetrahedron, which every reader draws.
_VERTICES = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in ((0, 0, 0), (10, 0, 0), (0, 10, 0), (0, 0, 10)))
_FACES = ((0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3))


def _mesh(paint: tuple[str | None, ...] = (), attribute: str = "paint_color") -> str:
    """A tetrahedron, its triangles painted with the codes given, in order
    (None: not painted)."""
    triangles = []
    for index, (a, b, c) in enumerate(_FACES):
        code = paint[index] if index < len(paint) else None
        painted = f' {attribute}="{code}"' if code else ""
        triangles.append(f'<triangle v1="{a}" v2="{b}" v3="{c}"{painted}/>')
    return f"<mesh><vertices>{_VERTICES}</vertices><triangles>{''.join(triangles)}</triangles></mesh>"


def _bambu(
    path: Path,
    colours: list[str],
    *,
    types: list[str] | None = None,
    names: list[str] | None = None,
    multi: list[str] | None = None,
    objects: dict[int, dict] | None = None,
    plates: dict[int, list[int]] | None = None,
    extra: dict[str, str] | None = None,
) -> Path:
    """A Bambu Studio project: `objects` by build id, each {"filament": n,
    "parts": [{"filament": n, "paint": (...), "subtype": ..., "size": s,
    "x": mm}, ...]}, its parts' meshes in 3D/Objects/object_<id>.model as
    Bambu writes them. A part is `size` times the tetrahedron, moved by x."""
    objects = objects if objects is not None else {1: {"filament": 1, "parts": [{}]}}
    settings = {
        "filament_colour": colours,
        "filament_type": types or ["PLA"] * len(colours),
        "filament_settings_id": names or [f"Filament {n}" for n in range(1, len(colours) + 1)],
    }
    if multi is not None:
        settings["filament_multi_colour"] = multi
    root_objects, items, config_objects = [], [], []
    with zipfile.ZipFile(path, "w") as z:
        for object_id, thing in objects.items():
            meshes, components, parts = [], [], []
            for index, part in enumerate(thing["parts"], start=1):
                meshes.append(f'<object id="{index}" type="model">{_mesh(part.get("paint", ()))}</object>')
                size, x = part.get("size", 1), part.get("x", 0)
                components.append(
                    f'<component p:path="/3D/Objects/object_{object_id}.model" objectid="{index}"'
                    f' transform="{size} 0 0 0 {size} 0 0 0 {size} {x} 0 0"/>'
                )
                filament = part.get("filament")
                own = f'<metadata key="extruder" value="{filament}"/>' if filament is not None else ""
                parts.append(f'<part id="{index}" subtype="{part.get("subtype", "normal_part")}">{own}</part>')
            z.writestr(
                f"3D/Objects/object_{object_id}.model",
                f'<?xml version="1.0"?><model xmlns="{CORE}"><resources>{"".join(meshes)}</resources><build/></model>',
            )
            root_objects.append(
                f'<object id="{object_id}" type="model"><components>{"".join(components)}</components></object>'
            )
            items.append(f'<item objectid="{object_id}"/>')
            config_objects.append(
                f'<object id="{object_id}"><metadata key="extruder" value="{thing.get("filament", 1)}"/>'
                f"{''.join(parts)}</object>"
            )
        plate_xml = "".join(
            f'<plate><metadata key="plater_id" value="{number}"/>'
            + "".join(f'<model_instance><metadata key="object_id" value="{o}"/></model_instance>' for o in held)
            + "</plate>"
            for number, held in (plates or {1: list(objects)}).items()
        )
        z.writestr(
            "3D/3dmodel.model",
            f'<?xml version="1.0"?><model unit="millimeter" xmlns="{CORE}" xmlns:p="{PRODUCTION}" '
            f'requiredextensions="p"><metadata name="Application">BambuStudio-02.09.02.62</metadata>'
            f"<resources>{''.join(root_objects)}</resources><build>{''.join(items)}</build></model>",
        )
        z.writestr("Metadata/project_settings.config", json.dumps(settings))
        z.writestr("Metadata/model_settings.config", f"<config>{''.join(config_objects)}{plate_xml}</config>")
        for name, text in (extra or {}).items():
            z.writestr(name, text)
    return path


def _prusa(
    path: Path,
    *,
    filament_colour: str,
    extruder_colour: str = "",
    types: str = "PLA;PLA",
    volumes: list[dict],
) -> Path:
    """A PrusaSlicer project: one object of `volumes`, each a tetrahedron
    {"extruder": n, "type": "ModelPart", "paint": (...)}, one mesh."""
    triangles, config_volumes, vertices = [], [], []
    for index, volume in enumerate(volumes):
        base = index * 4
        vertices.append(_VERTICES)
        first = len(triangles)
        for face, (a, b, c) in enumerate(_FACES):
            codes = volume.get("paint", ())
            code = codes[face] if face < len(codes) else None
            painted = f' slic3rpe:mmu_segmentation="{code}"' if code else ""
            triangles.append(f'<triangle v1="{a + base}" v2="{b + base}" v3="{c + base}"{painted}/>')
        config_volumes.append(
            f'<volume firstid="{first}" lastid="{len(triangles) - 1}">'
            f'<metadata type="volume" key="volume_type" value="{volume.get("type", "ModelPart")}"/>'
            f'<metadata type="volume" key="extruder" value="{volume.get("extruder", 0)}"/></volume>'
        )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "3D/3dmodel.model",
            f'<?xml version="1.0"?><model unit="millimeter" xmlns="{CORE}" '
            'xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"><metadata name="Application">PrusaSlicer-2.9.4'
            f'</metadata><resources><object id="1" type="model"><mesh><vertices>{"".join(vertices)}</vertices>'
            f"<triangles>{''.join(triangles)}</triangles></mesh></object></resources>"
            '<build><item objectid="1"/></build></model>',
        )
        z.writestr(
            "Metadata/Slic3r_PE.config",
            f"; generated by PrusaSlicer 2.9.4\n; filament_colour = {filament_colour}\n"
            f"; extruder_colour = {extruder_colour}\n; filament_type = {types}\n"
            '; filament_settings_id = "Prusament PLA";"Prusament PLA";"Prusament PLA"\n',
        )
        z.writestr(
            "Metadata/Slic3r_PE_model.config",
            '<?xml version="1.0"?><config><object id="1" instances_count="1">'
            '<metadata type="object" key="extruder" value="1"/>' + "".join(config_volumes) + "</object></config>",
        )
    return path


def _seen(reading) -> list[tuple]:
    return [(c.slot, c.code, c.material, c.plates, c.together) for c in reading.colours]


# --- the slicers' paint code -------------------------------------------------------


def test_a_painted_triangle_s_code_names_its_filaments():
    """Read from the last digit back: a split into two pieces, filament 1
    and 2; a piece left as its part's own; a state past 2 in two digits."""
    assert project_colours._states("8") == (frozenset({2}), False)
    assert project_colours._states("841") == (frozenset({1, 2}), False)
    assert project_colours._states("401") == (frozenset({1}), True)
    assert project_colours._states("0C") == (frozenset({3}), False)
    assert project_colours._states("2C") == (frozenset({5}), False)
    assert project_colours._states("DC") == (frozenset({16}), False)


def test_a_filament_painted_above_18_is_read_as_itself():
    """A digit F is counted on by the next one. The codes are those of
    SpikeDog_BMultiparts.3mf, whose filaments 19 to 22 were all read as
    18."""
    seen = {code: project_colours._states(code) for code in ("0FC", "1FC", "2FC", "3FC", "4FC", "0FFC")}
    assert seen == {
        "0FC": (frozenset({18}), False),
        "1FC": (frozenset({19}), False),
        "2FC": (frozenset({20}), False),
        "3FC": (frozenset({21}), False),
        "4FC": (frozenset({22}), False),
        "0FFC": (frozenset({33}), False),
    }
    # A piece after such a one is read from where it ends: two pieces, 19 and 2.
    assert project_colours._states("81FC1") == (frozenset({19, 2}), False)


def test_a_file_painted_with_filaments_above_18_lists_each(tmp_path):
    codes = [f"#{n:02X}0000" for n in range(1, 23)]
    path = _bambu(
        tmp_path / "SpikeDog.3mf",
        codes,
        objects={1: {"filament": 3, "parts": [{"paint": ("0FC", "1FC", "4FC", None)}]}},
    )
    reading = project_colours.read_project_colours(path)
    assert [colour.slot for colour in reading.colours] == [3, 18, 19, 22]


def test_a_code_cut_short_is_an_unreadable_file(tmp_path):
    path = _bambu(
        tmp_path / "cut.3mf",
        ["#000000", "#D6001C"],
        objects={1: {"filament": 1, "parts": [{"paint": ("1",)}]}},
    )

    reading = read_project_colours(path)

    assert reading.outcome == UNREADABLE and "ends early" in reading.detail


def test_a_filament_s_opacity_is_the_last_two_of_eight_digits(tmp_path):
    bambu = _bambu(
        tmp_path / "Kopaka.3mf",
        ["#FFFFFF", "#B8CDE980", "#D6001CFF"],
        objects={1: {"parts": [{"filament": 1}, {"filament": 2}, {"filament": 3}]}},
    )
    prusa = _prusa(
        tmp_path / "prusa.3mf", filament_colour="#FF800040;#DB5182", volumes=[{"extruder": 1}, {"extruder": 2}]
    )
    assert [(c.code, c.opacity) for c in read_project_colours(bambu).colours] == [
        ("#FFFFFF", None), ("#B8CDE9", 0.5), ("#D6001C", 1.0),
    ]
    assert [(c.code, c.opacity) for c in read_project_colours(prusa).colours] == [("#FF8000", 0.25), ("#DB5182", None)]


# --- what a Bambu Studio project's print uses --------------------------------------------


def test_painted_colours_are_used_and_printed_together(tmp_path):
    """Five filaments listed, each cat one object of filament 1 painted
    with filament 2."""
    path = _bambu(
        tmp_path / "Flexi Goblin Cats_4x_X2D.3mf",
        ["#000000", "#D6001C", "#FFFFFF", "#A7A4E0", "#0ACC38"],
        types=["PETG"] * 5,
        names=["Bambu PETG Basic @BBL X2D 0.4 nozzle"] * 2 + ["Bambu PETG Matte @BBL X2D 0.4 nozzle"] * 3,
        objects={
            1: {"filament": 1, "parts": [{"paint": ("8", "8")}]},
            2: {"filament": 1, "parts": [{"paint": ("841",)}]},
        },
    )

    reading = read_project_colours(path)

    assert reading.outcome == COLOURS
    assert _seen(reading) == [(1, "#000000", "PETG", (1,), 1), (2, "#D6001C", "PETG", (1,), 1)]
    assert reading.colours[0].filament == "Bambu PETG Basic @BBL X2D 0.4 nozzle"


def test_a_part_painted_all_over_does_not_use_its_own(tmp_path):
    """Every triangle painted filament 2, none left as the part's own: the
    print uses one colour, so none is shown."""
    path = _bambu(
        tmp_path / "all.3mf",
        ["#000000", "#D6001C"],
        objects={1: {"filament": 1, "parts": [{"paint": ("8", "8", "8", "8")}]}},
    )

    assert read_project_colours(path).outcome == ONE


def test_objects_of_one_colour_each_are_printed_apart_on_their_plates(tmp_path):
    """Ozzy Orbourne: forty objects of one filament each, on nine plates;
    the filaments listed and used by nothing are left out."""
    path = _bambu(
        tmp_path / "Ozzy.3mf",
        ["#F5547C", "#D1D3D5", "#FFFFFF", "#F7C695"],
        objects={
            1: {"filament": 1, "parts": [{}]},
            2: {"filament": 4, "parts": [{}]},
            3: {"filament": 4, "parts": [{}]},
        },
        plates={1: [1], 2: [2], 3: [3]},
    )

    reading = read_project_colours(path)

    assert _seen(reading) == [(1, "#F5547C", "PLA", (1,), None), (4, "#F7C695", "PLA", (2, 3), None)]


def test_a_part_s_own_filament_and_a_modifier_s_are_used_together(tmp_path):
    """A negative part prints nothing, whatever filament it names."""
    path = _bambu(
        tmp_path / "parts.3mf",
        ["#000000", "#D6001C", "#FFFFFF", "#0ACC38"],
        objects={
            1: {
                "filament": 1,
                "parts": [
                    {},
                    {"filament": 2},
                    {"filament": 3, "subtype": "modifier_part"},
                    {"subtype": "negative_part", "filament": 4},
                ],
            }
        },
    )

    assert [(c.slot, c.together) for c in read_project_colours(path).colours] == [(1, 1), (2, 1), (3, 1)]


def test_a_modifier_that_sets_no_filament_uses_none(tmp_path):
    path = _bambu(
        tmp_path / "modifier.3mf",
        ["#000000", "#D6001C"],
        objects={1: {"filament": 1, "parts": [{}, {"subtype": "modifier_part"}]}},
    )

    assert read_project_colours(path).outcome == ONE


def test_a_filament_of_several_colours_is_kept_split(tmp_path):
    """Goldsmith BAMBU.3mf's dual silk: one filament, two colours."""
    path = _bambu(
        tmp_path / "Goldsmith BAMBU.3mf",
        ["#F78F77", "#000000"],
        multi=["#F78F77 #E4505A", "#000000"],
        objects={1: {"filament": 1, "parts": [{}, {"filament": 2}]}},
    )

    colour = read_project_colours(path).colours[0]

    assert (colour.code, colour.others) == ("#F78F77", ("#E4505A",))


def test_one_colour_on_two_filaments_is_one_colour(tmp_path):
    """Filaments of one grey, as 28 of the library's files list four:
    the white listed beside them is used by nothing."""
    path = _bambu(
        tmp_path / "grey.3mf",
        ["#9B9EA0", "#9B9EA0", "#FFFFFF"],
        objects={1: {"filament": 1, "parts": [{}, {"filament": 2}]}},
    )

    assert read_project_colours(path).outcome == ONE


def test_a_filament_changed_to_at_a_layer_is_used_with_its_plate(tmp_path):
    gcode = (
        '<custom_gcodes_per_layer><plate><plate_info id="1"/>'
        '<layer top_z="2" type="2" extruder="2" color="" extra="" gcode="tool_change"/>'
        '<layer top_z="4" type="1" extruder="3" color="" extra="" gcode="M400"/></plate></custom_gcodes_per_layer>'
    )
    path = _bambu(
        tmp_path / "layers.3mf",
        ["#000000", "#D6001C", "#FFFFFF"],
        extra={"Metadata/custom_gcode_per_layer.xml": gcode},
    )

    assert [(c.slot, c.together) for c in read_project_colours(path).colours] == [(1, 1), (2, 1)]


def test_a_layer_range_s_filament_is_used(tmp_path):
    ranges = (
        '<objects><object id="1"><range min="0" max="5"><option opt_key="extruder">2</option></range>'
        "</object></objects>"
    )
    path = _bambu(
        tmp_path / "ranges.3mf",
        ["#000000", "#D6001C"],
        extra={"Metadata/layer_config_ranges.xml": ranges},
    )

    assert [c.slot for c in read_project_colours(path).colours] == [1, 2]


def test_a_mesh_read_a_little_at_a_time_reads_the_same(tmp_path, monkeypatch):
    """Whatever falls across the end of a chunk: a 1 GB model is read a
    few megabytes at a time."""
    path = _bambu(
        tmp_path / "cats.3mf",
        ["#000000", "#D6001C", "#FFFFFF"],
        objects={1: {"filament": 1, "parts": [{"paint": ("8",)}, {"filament": 3, "paint": ("4", "4", "4", "4")}]}},
    )
    whole = read_project_colours(path)

    for size in (7, 31, 64):
        monkeypatch.setattr(project_colours, "_CHUNK", size)
        assert read_project_colours(path) == whole
    assert [c.slot for c in whole.colours] == [1, 2]


# --- PrusaSlicer's --------------------------------------------------------------------------


def test_a_prusaslicer_project_shows_its_extruders_colours(tmp_path):
    """PrusaSlicer's MMU project leaves every filament_colour at its default
    orange and shows extruder_colour; a volume of extruder 0 is its
    object's."""
    path = _prusa(
        tmp_path / "Print 58 MMU - Doors.3mf",
        filament_colour="#FF8000;#FF8000;#FF8000",
        extruder_colour="#FF8000;#DB5182;#3EC0FF",
        types="PLA;PLA;PLA",
        volumes=[
            {"extruder": 0},
            {"extruder": 2, "type": "ParameterModifier"},
            {"extruder": 0, "type": "NegativeVolume"},
        ],
    )

    reading = read_project_colours(path)

    assert _seen(reading) == [(1, "#FF8000", "PLA", (), 1), (2, "#DB5182", "PLA", (), 1)]
    assert reading.colours[0].filament == "Prusament PLA"


def test_prusaslicer_painting_counts_in_its_own_volume(tmp_path):
    path = _prusa(
        tmp_path / "painted.3mf",
        filament_colour="#FFFFFF;#000000;#FF0000",
        types="PLA;PLA;PLA",
        volumes=[{"extruder": 1}, {"extruder": 2, "paint": ("0C",)}],
    )

    assert [c.slot for c in read_project_colours(path).colours] == [1, 2, 3]


def test_a_prusaslicer_default_orange_alone_is_one_colour(tmp_path):
    path = _prusa(tmp_path / "orange.3mf", filament_colour="#FF8000", types="PLA", volumes=[{"extruder": 0}])

    assert read_project_colours(path).outcome == ONE


# --- what is not a slicer project, and what cannot be read --------------------------


def test_a_3mf_with_no_slicer_settings_is_no_project(tmp_path):
    """A design program's colours name no material."""
    path = tmp_path / "designed.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "3D/3dmodel.model",
            f'<model xmlns="{CORE}"><resources><basematerials id="9"><base name="Red" displaycolor="#FF0000"/>'
            f'</basematerials><object id="1">{_mesh()}</object></resources><build><item objectid="1"/></build></model>',
        )

    assert read_project_colours(path) == project_colours.ProjectReading(NONE)


@pytest.mark.parametrize(
    "broken, words",
    [
        (lambda z: z.writestr("Metadata/project_settings.config", "{not json"), "not readable JSON"),
        (
            lambda z: (
                z.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#000000", "#FFFFFF"]})),
                z.writestr("Metadata/model_settings.config", "<config><object"),
                z.writestr("3D/3dmodel.model", f'<model xmlns="{CORE}"/>'),
            ),
            "not readable XML",
        ),
        (
            lambda z: z.writestr(
                "Metadata/project_settings.config", json.dumps({"filament_colour": ["#000000", "#FFFFFF"]})
            ),
            "no 3D/3dmodel.model",
        ),
    ],
)
def test_a_project_that_cannot_be_made_sense_of_says_why(tmp_path, broken, words):
    path = tmp_path / "broken.3mf"
    with zipfile.ZipFile(path, "w") as z:
        broken(z)

    reading = read_project_colours(path)

    assert reading.outcome == UNREADABLE and words in reading.detail


def test_a_file_that_is_no_zip_is_unreadable_and_one_gone_raises(tmp_path):
    page = tmp_path / "page.3mf"
    page.write_bytes(b"<html>404</html>")

    assert read_project_colours(page).outcome == UNREADABLE
    with pytest.raises(FileNotFoundError):
        read_project_colours(tmp_path / "gone.3mf")
    assert isinstance(project_colours.read_in_worker(str(tmp_path / "gone.3mf")), FileNotFoundError)


# --- kept in the database --------------------------------------------------------------


CATS_COLOURS = ["#000000", "#D6001C", "#FFFFFF"]


@pytest.fixture
def library(tmp_path):
    """stl_lib with one pack: the cats project, a project of one colour, a
    folder holding another coloured project, and an STL."""
    config = _config(tmp_path, "stl_lib")
    pack = tmp_path / "stl_lib" / "Animals" / "Flexi Goblin Cats"
    (pack / "Plates").mkdir(parents=True)
    _bambu(
        pack / "Flexi Goblin Cats_4x_X2D.3mf",
        CATS_COLOURS,
        types=["PETG"] * 3,
        objects={1: {"filament": 1, "parts": [{"paint": ("8",)}]}},
    )
    _bambu(pack / "Owl_Earrings_X2D.3mf", ["#482960", "#0ACC38"])
    _bambu(
        pack / "Plates" / "Many.3mf",
        ["#E53935", "#FDD835", "#43A047", "#1E88E5", "#8E24AA"],
        objects={n: {"filament": n, "parts": [{}]} for n in range(1, 6)},
    )
    (pack / "OneCat.stl").write_bytes(b"solid x\nendsolid x\n")
    reconcile_library(config, folder_id=None)
    conn = _conn(config)
    conn.row_factory = sqlite3.Row
    ids = {row["relative_path"]: row["id"] for row in conn.execute("SELECT id, relative_path FROM models")}
    pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
    yield config, conn, ids, pack, pack_id
    conn.close()


def _readings(conn) -> dict[int, str]:
    return {row[0]: row[1] for row in conn.execute("SELECT model_id, outcome FROM model_colour_readings")}


def test_the_thumbnails_read_a_3mf_s_colours_as_they_draw_it(library):
    config, conn, ids, _pack, _pack_id = library

    generate_missing_thumbnails(config)

    readings = _readings(conn)
    assert readings == {
        ids["Flexi Goblin Cats_4x_X2D.3mf"]: COLOURS,
        ids["Owl_Earrings_X2D.3mf"]: ONE,
        ids["Plates/Many.3mf"]: COLOURS,
    }
    colours = library_db.colours_of_models(conn, [ids["Flexi Goblin Cats_4x_X2D.3mf"]])
    assert [
        (row["slot"], row["code"], row["material"], row["plates"], row["together"])
        for row in colours[ids["Flexi Goblin Cats_4x_X2D.3mf"]]
    ] == [(1, "#000000", "PETG", "1", 1), (2, "#D6001C", "PETG", "1", 1)]


def test_a_reading_is_kept_only_while_the_model_is_the_file_read(library):
    config, conn, ids, _pack, _pack_id = library
    model = ids["Flexi Goblin Cats_4x_X2D.3mf"]
    size = conn.execute("SELECT size_bytes FROM models WHERE id = ?", (model,)).fetchone()[0]
    reading = project_colours.ProjectReading(ONE)

    with conn:
        assert not library_db.record_project_colours(conn, model, size + 1, reading)
        assert library_db.record_project_colours(conn, model, size, reading)

    assert _readings(conn) == {model: ONE}


def test_a_changed_file_and_one_given_another_format_are_read_again(library):
    config, conn, ids, pack, pack_id = library
    generate_missing_thumbnails(config)
    cats, earrings = ids["Flexi Goblin Cats_4x_X2D.3mf"], ids["Owl_Earrings_X2D.3mf"]

    library_db.model_file_changed(conn, pack_id, "Flexi Goblin Cats_4x_X2D.3mf", 5)
    (pack / "Owl_Earrings_X2D.3mf").rename(pack / "Owl_Earrings_X2D.stl")
    library_db.rename_in_pack(conn, pack_id, "Owl_Earrings_X2D.3mf", "Owl_Earrings_X2D.stl")

    assert cats not in _readings(conn) and earrings not in _readings(conn)
    assert not library_db.colours_of_models(conn, [cats])


def test_the_colours_stage_reads_what_was_drawn_before_and_leaves_the_rest(library):
    """Drawn, or tried, before there were colours to read: read by the
    stage. Not drawn yet: left to the thumbnails."""
    config, conn, ids, pack, _pack_id = library
    with conn:
        conn.execute(
            "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, x'00', '2026-12-01')",
            (ids["Flexi Goblin Cats_4x_X2D.3mf"],),
        )
        conn.execute(
            "INSERT INTO thumbnail_failures (model_id, reason, detail, attempted_at) "
            "VALUES (?, 'too_large', '', '2026-12-01')",
            (ids["Owl_Earrings_X2D.3mf"],),
        )
    assert library_db.count_colours_to_read(conn, 1) == 2

    result = colour_reading.read_library_colours(config, 1, in_process=True)

    assert result.finished and (result.total, result.visited, result.coloured, result.one) == (2, 2, 1, 1)
    assert _readings(conn) == {ids["Flexi Goblin Cats_4x_X2D.3mf"]: COLOURS, ids["Owl_Earrings_X2D.3mf"]: ONE}
    assert library_db.count_colours_to_read(conn, 1) == 0
    assert result.summary().splitlines() == [
        "Read the colors of 2 .3mf files.",
        "1 print uses two colors or more; 1 uses one; 0 are no slicer project.",
    ]


def test_a_reading_that_names_filament_18_is_let_go_once_and_read_again(library):
    """Schema 101: only those can have been read wrong."""
    config, conn, ids, pack, _pack_id = library
    spike, cats = ids["Plates/Many.3mf"], ids["Flexi Goblin Cats_4x_X2D.3mf"]
    with conn:
        for model_id, slots in ((spike, (3, 18)), (cats, (1, 2))):
            conn.execute(
                "INSERT INTO model_colour_readings (model_id, outcome, detail, read_at) "
                "VALUES (?, 'colours', '', '2026-12-16')",
                (model_id,),
            )
            conn.executemany(
                "INSERT INTO model_colours (model_id, slot, code) VALUES (?, ?, '#000000')",
                [(model_id, slot) for slot in slots],
            )
            conn.execute(
                "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) "
                "VALUES (?, x'00', '2026-12-16')",
                (model_id,),
            )
        conn.execute("PRAGMA user_version = 100")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 101
    assert _readings(conn) == {cats: COLOURS}
    assert [row["model_id"] for row in conn.execute("SELECT DISTINCT model_id FROM model_colours")] == [cats]
    # The cats' too, for their opacity (schema 102).
    assert [row["id"] for row in library_db.colours_to_read(conn, 1)] == [cats, spike]

    # Read again, a filament that is 18 stays: the step runs once.
    with conn:
        conn.execute(
            "INSERT INTO model_colour_readings (model_id, outcome, detail, read_at) "
            "VALUES (?, 'colours', '', '2026-12-25')",
            (spike,),
        )
        conn.execute("INSERT INTO model_colours (model_id, slot, code) VALUES (?, 18, '#F7F7F7')", (spike,))
    library_db.initialize_schema(conn)
    assert set(_readings(conn)) == {spike, cats}


def test_a_file_with_colours_is_read_again_for_its_opacity_and_shows_them_until_then(library):
    """Schema 102."""
    config, conn, ids, pack, _pack_id = library
    cats, earrings = ids["Flexi Goblin Cats_4x_X2D.3mf"], ids["Owl_Earrings_X2D.3mf"]
    with conn:
        for model_id, outcome in ((cats, "colours"), (earrings, "one")):
            conn.execute(
                "INSERT INTO model_colour_readings (model_id, outcome, detail, read_at) "
                "VALUES (?, ?, '', '2026-12-16')",
                (model_id, outcome),
            )
            conn.execute(
                "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) "
                "VALUES (?, x'00', '2026-12-16')",
                (model_id,),
            )
        conn.execute("INSERT INTO model_colours (model_id, slot, code) VALUES (?, 1, '#123456')", (cats,))
        for table, column in (
            ("model_colours", "opacity"), ("colour_template_picks", "opacity"), ("model_colour_readings", "read_again"),
        ):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 101")

    library_db.initialize_schema(conn)

    assert [row["id"] for row in library_db.colours_to_read(conn, 1)] == [cats]
    assert [row["code"] for row in library_db.colours_of_models(conn, [cats])[cats]] == ["#123456"]
    colour_reading.read_library_colours(config, 1, in_process=True)
    assert library_db.count_colours_to_read(conn, 1) == 0
    assert [row["code"] for row in library_db.colours_of_models(conn, [cats])[cats]] == ["#000000", "#D6001C"]
    library_db.initialize_schema(conn)  # once
    assert library_db.count_colours_to_read(conn, 1) == 0


def test_the_stage_keeps_no_reading_of_a_file_gone_or_changed(library):
    config, conn, ids, pack, _pack_id = library
    with conn:
        for name in ("Flexi Goblin Cats_4x_X2D.3mf", "Owl_Earrings_X2D.3mf", "Plates/Many.3mf"):
            conn.execute(
                "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) "
                "VALUES (?, x'00', '2026-12-01')",
                (ids[name],),
            )
    (pack / "Owl_Earrings_X2D.3mf").unlink()
    (pack / "Plates" / "Many.3mf").write_bytes(b"PK\x05\x06" + b"\0" * 18)
    (pack / "Flexi Goblin Cats_4x_X2D.3mf").write_bytes(b"not a zip at all")
    with conn:
        conn.execute("UPDATE models SET size_bytes = 16 WHERE id = ?", (ids["Flexi Goblin Cats_4x_X2D.3mf"],))

    result = colour_reading.read_library_colours(config, 1, in_process=True)

    assert (result.gone, result.changed, result.unreadable) == (1, 1, 1)
    assert _readings(conn) == {ids["Flexi Goblin Cats_4x_X2D.3mf"]: UNREADABLE}
    assert "1 file was no longer there." in result.summary()


def test_a_refresh_reads_the_colours_in_its_own_stage(library):
    config, conn, ids, _pack, _pack_id = library
    with conn:
        conn.execute(
            "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, x'00', '2026-12-01')",
            (ids["Plates/Many.3mf"],),
        )

    _import(config, 1)

    stages = {stage["key"]: stage for stage in json.loads(library_db.latest_import(conn, 1)["stages"])}
    assert (stages["colours"]["status"], stages["colours"]["completed"], stages["colours"]["total"]) == ("done", 1, 1)
    assert stages["colours"]["lines"][0] == "Read the colors of 1 .3mf file."
    assert _readings(conn) == {ids["Plates/Many.3mf"]: COLOURS}


# --- the pages ---------------------------------------------------------------------------


@pytest.fixture
def admin(library):
    from tests.unit.test_corrupted_marks import _client

    config, conn, ids, pack, pack_id = library
    generate_missing_thumbnails(config)
    client = _client(config, conn)
    yield client, conn, ids, pack_id
    client.__exit__(None, None, None)


def _swatches(html: str) -> list[str]:
    return re.findall(r'class="colour-swatch" style="background: (#[0-9A-F]{6})"', html)


def test_the_pack_page_shows_each_file_s_colours_between_its_thumbnail_and_3d(admin):
    client, _conn, ids, pack_id = admin

    html = client.get(f"/packs/{pack_id}").text

    heading = html[html.index('<table class="model-list">') : html.index("</thead>")]
    assert re.search(
        r"<th></th>\s*<th class=\"colour-col\">.*?aria-label=\"Colors\".*?</th>\s*<th class=\"view-col\">3D",
        heading,
        re.S,
    )
    cats = html[html.index(f'id="model-{ids["Flexi Goblin Cats_4x_X2D.3mf"]}"') :]
    cats = cats[: cats.index("</tr>")]
    cell = cats[cats.index('class="colour-cell"') : cats.index('class="view-cell"')]
    assert _swatches(cell[: cell.index("help-text")]) == ["#000000", "#D6001C"]
    assert "PETG" in cell and "Filament 1" in cell and "#D6001C" in cell
    # A click opens the colours pop-up.
    assert f'href="/packs/{pack_id}/models/{ids["Flexi Goblin Cats_4x_X2D.3mf"]}/colours" data-fetch-modal' in cell
    earrings = html[html.index(f'id="model-{ids["Owl_Earrings_X2D.3mf"]}"') :]
    assert '<td class="colour-cell"></td>' in earrings[: earrings.index("</tr>")]


def test_the_3d_view_is_given_the_colours_of_a_file_that_has_them(admin):
    """A file of one color gives none, so its view stays gray and has no
    Colors box."""
    client, _conn, ids, pack_id = admin

    def button(html: str, name: str) -> str:
        row = html[html.index(f'id="model-{ids[name]}"') :]
        return re.search(r'<button type="button" class="row-view".*?</button>', row, re.S)[0]

    html = client.get(f"/packs/{pack_id}").text
    cats = button(html, "Flexi Goblin Cats_4x_X2D.3mf")
    assert 'data-viewer-colours="1:#000000:1 2:#D6001C:1"' in cats
    templates = f"/packs/{pack_id}/models/{ids['Flexi Goblin Cats_4x_X2D.3mf']}/colour-templates"
    assert f'data-viewer-templates="{templates}"' in cats
    earrings = button(html, "Owl_Earrings_X2D.3mf")
    assert "data-viewer-colours" not in earrings and "data-viewer-templates" not in earrings
    # Its mesh still says which plate each triangle is on.
    assert " data-viewer-marks" in cats and " data-viewer-marks" in earrings

    view = f"/packs/{pack_id}/models/{{}}/view"
    cats = client.get(view.format(ids["Flexi Goblin Cats_4x_X2D.3mf"])).text
    assert 'data-viewer-colours="1:#000000:1 2:#D6001C:1"' in cats
    assert "data-viewer-colours" not in client.get(view.format(ids["Owl_Earrings_X2D.3mf"])).text


def test_five_colours_or_more_are_the_rainbow_wheel(admin):
    client, _conn, ids, pack_id = admin

    html = client.get(f"/packs/{pack_id}", params={"folder": "Plates"}).text

    row = html[html.index(f'id="model-{ids["Plates/Many.3mf"]}"') :]
    mark = row[row.index('class="colours-mark"') : row.index("help-text")]
    assert 'class="colour-wheel"' in mark and not _swatches(mark)
    assert len(_swatches(row[: row.index("</tr>")])) == 5


def test_a_folder_with_no_colours_has_no_column_and_typing_keeps_it(admin):
    """The column is the folder shown's, the whole pack's at its top,
    whatever the search box holds."""
    client, conn, ids, pack_id = admin
    with conn:
        conn.execute("DELETE FROM model_colour_readings WHERE model_id = ?", (ids["Plates/Many.3mf"],))
        conn.execute("DELETE FROM model_colours WHERE model_id = ?", (ids["Plates/Many.3mf"],))

    plates = client.get(f"/packs/{pack_id}", params={"folder": "Plates"}).text
    searched = client.get(f"/packs/{pack_id}", params={"q": "OneCat"}).text

    assert "colour-col" not in plates and "colour-cell" not in plates
    assert "colour-col" in searched and '<td class="colour-cell"></td>' in searched


def test_a_row_drawn_again_keeps_its_colour_cell(admin):
    client, _conn, ids, pack_id = admin
    model = ids["Flexi Goblin Cats_4x_X2D.3mf"]

    row = client.get(f"/packs/{pack_id}/models/{model}/edit", headers={"HX-Request": "true"}).text

    assert row.count("<td") == client.get(f"/packs/{pack_id}").text.split(f'id="model-{model}"')[1].split("</tr>")[
        0
    ].count("<td")
    assert _swatches(row)[:2] == ["#000000", "#D6001C"]


def test_the_model_page_lists_its_colours(admin):
    client, _conn, ids, pack_id = admin

    html = client.get(f"/packs/{pack_id}/models/{ids['Flexi Goblin Cats_4x_X2D.3mf']}/view").text
    plain = client.get(f"/packs/{pack_id}/models/{ids['Owl_Earrings_X2D.3mf']}/view").text

    listed = html[html.index('class="model-colours"') :]
    listed = listed[listed.index("<tbody>") :]
    assert _swatches(listed) == ["#000000", "#D6001C"] and "PETG" in listed
    assert "model-colours" not in plain


def test_a_sliced_plate_is_no_model_after_the_update(library):
    """Schema 107: a `.gcode.3mf` had a models row. It goes with everything
    recorded about it, and every model, the file and its place in the content
    index stay."""
    config, conn, ids, pack, pack_id = library
    plates = ("Owl_plate_1.gcode.3mf", "Plates/Many.GCODE.3MF")
    with conn:
        for name in plates:
            (pack / name).write_bytes(b"PK")
            conn.execute(
                "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, '3mf', 2)", (pack_id, name)
            )
            conn.execute(
                "INSERT INTO pack_files (pack_id, relative_path, size_bytes, mtime_ns, crc32, sha256) "
                "VALUES (?, ?, 2, 1, 0, '')",
                (pack_id, name),
            )
        rows = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
        user = library_db.add_user(conn, "maker", role="viewer")
        for model_id in rows.values():
            conn.execute(
                "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, x'00', '2026')",
                (model_id,),
            )
            conn.execute(
                "INSERT INTO model_colour_readings (model_id, outcome, detail, read_at) VALUES (?, 'one', '', '2026')",
                (model_id,),
            )
            conn.execute(
                "INSERT INTO user_marks (user_id, kind, model_id, created_at) VALUES (?, 'favorite', ?, '2026')",
                (user, model_id),
            )
        conn.execute("PRAGMA user_version = 106")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 107
    kept = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
    assert kept == {name: model_id for name, model_id in rows.items() if name not in plates}
    assert kept and set(ids.values()) <= set(kept.values())
    for table in ("images.thumbnails", "model_colour_readings", "user_marks"):
        assert {row[0] for row in conn.execute(f"SELECT model_id FROM {table}")} == set(kept.values()), table
    assert conn.execute("SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH 'gcode'").fetchone()[0] == 0
    listed = library_db.list_files_of_kind(conn, pack_id, library_db.SLICED_FILES)
    assert sorted(row["relative_path"] for row in listed) == sorted(plates)
    assert all((pack / name).is_file() for name in plates)
    # The pack's next reading agrees.
    assert {row[0] for row in scan_pack(pack).model_rows} == set(kept)
