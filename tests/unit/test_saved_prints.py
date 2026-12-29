"""Saved prints: the reader of Bambu's sliced `.gcode.3mf`
(rendering/gcode3mf_metadata.py), the project a sliced file is of, and the
template "From a print" it adds (execution/print_colours.py), never
ticking Printed, as the colours pop-up and the print's page show them."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.test_colour_matches import RED, _popup, _words, client, shelf  # noqa: F401
from tests.unit.test_filaments import _filament, _spool
from omnichest3d import library_db
from omnichest3d.execution import print_colours
from omnichest3d.execution.print_archive import describe_result, scan_print_archive
from omnichest3d.rendering.gcode3mf_metadata import Gcode3mfFormatError, read_gcode3mf_metadata

SETTINGS = {
    "printer_settings_id": "Bambu Lab X1 Carbon 0.4 nozzle",
    "printer_model": "Bambu Lab X1 Carbon",
    "print_settings_id": "0.20mm Standard @BBL X1C",
    "nozzle_diameter": ["0.4"],
    "printable_area": ["0x0", "256x0", "256x256", "0x256"],
    "printable_height": "250",
    "layer_height": "0.2",
    "initial_layer_print_height": "0.24",
    "sparse_infill_density": "15%",
    "sparse_infill_pattern": "gyroid",
    "wall_loops": "3",
    "enable_support": "1",
    "spiral_mode": "0",
    "curr_bed_type": "Textured PEI Plate",
    "textured_plate_temp": ["65", "70", "60"],
    "nozzle_temperature": ["255", "250", "220"],
    "filament_settings_id": ["Bambu PETG Basic @BBL X1C", "Bambu PETG Basic @BBL X1C", "Bambu Support W @BBL X1C"],
    "filament_type": ["PETG", "PETG", "PLA-S"],
    "filament_vendor": ["Bambu Lab", "Bambu Lab", "Bambu Lab"],
    "filament_colour": ["#000000", "#D6001C", "#FFFFFF"],
}


def _sliced(path: Path, plates, *, settings=SETTINGS, slicer="BambuStudio 02.04.00.03", picture=True) -> Path:
    """A sliced 3MF as Bambu Studio writes one: `plates` is a list of
    (seconds, grams, objects as (name, id), filaments as (id, colour,
    type, metres[, used for objects]))."""
    plate_xml = []
    for index, (seconds, grams, objects, filaments) in enumerate(plates, start=1):
        lines = [
            f'<metadata key="index" value="{index}"/>',
            f'<metadata key="prediction" value="{seconds}"/>',
            f'<metadata key="weight" value="{grams}"/>',
        ]
        lines += [f'<object identify_id="{ident}" name="{name}" skipped="false" />' for name, ident in objects]
        for number, colour, material, metres, *used in filaments:
            flag = f' used_for_object="{"true" if used[0] else "false"}"' if used else ""
            lines.append(
                f'<filament id="{number}" type="{material}" color="{colour}" used_m="{metres}" used_g="1"{flag}/>'
            )
        plate_xml.append("<plate>" + "".join(lines) + "</plate>")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0" encoding="UTF-8"?><config><header>'
            '<header_item key="X-BBL-Client-Type" value="slicer"/></header>' + "".join(plate_xml) + "</config>",
        )
        archive.writestr("Metadata/project_settings.config", json.dumps(settings))
        for index in range(1, len(plates) + 1):
            archive.writestr(
                f"Metadata/plate_{index}.gcode", f"; HEADER_BLOCK_START\n; {slicer}\n; total layer number: 9\n"
            )
            if picture:
                buffer = io.BytesIO()
                Image.new("RGB", (64, 48), "orange").save(buffer, "PNG")
                archive.writestr(f"Metadata/plate_{index}.png", buffer.getvalue())
    return path


# --- the reader --------------------------------------------------------------------------


def test_a_sliced_3mf_says_what_it_printed_all_its_plates_as_one(tmp_path):
    """A file of several plates is one print."""
    path = _sliced(
        tmp_path / "Cats.gcode.3mf",
        [
            (
                100,
                1.5,
                [("Cat.stl", 1), ("Cat.stl", 2)],
                [(1, "#000000", "PETG", 1.0), (3, "#FFFFFF", "PLA-S", 0.2, False)],
            ),
            (50, 0.5, [("Cat.stl", 1), ("Base.stl", 3)], [(2, "#D6001CFF", "PETG", 0.5, True)]),
        ],
    )

    found = read_gcode3mf_metadata(path)

    assert (found.slicer, found.print_seconds, found.material_g, found.filament_mm) == (
        "BambuStudio 02.04.00.03",
        150,
        2.0,
        1700.0,
    )
    assert [(o.name, o.copies) for o in found.objects] == [("Cat.stl", 3), ("Base.stl", 1)]
    # The support filament, used for no part, is not a colour of the print.
    assert [(f.slot, f.colour, f.material, f.name) for f in found.filaments] == [
        (1, "#000000", "PETG", "Bambu PETG Basic @BBL X1C"),
        (2, "#D6001C", "PETG", "Bambu PETG Basic @BBL X1C"),
    ]
    assert (found.printer_profile, found.printer_model, found.print_profile) == (
        "Bambu Lab X1 Carbon 0.4 nozzle",
        "Bambu Lab X1 Carbon",
        "0.20mm Standard @BBL X1C",
    )
    assert (found.nozzle_mm, found.layer_height_mm, found.first_layer_height_mm, found.max_print_height_mm) == (
        0.4,
        0.2,
        0.24,
        250.0,
    )
    assert (found.infill_percent, found.infill_pattern, found.perimeters, found.supports, found.vase_mode) == (
        15.0,
        "gyroid",
        3,
        True,
        False,
    )
    assert (found.filament_type, found.filament_vendor, found.filament_colour) == ("PETG", "Bambu Lab", "#000000")
    assert (found.nozzle_temp_c, found.bed_temp_c, found.bed_shape) == (255, 65, "0x0,256x0,256x256,0x256")
    assert found.settings["filament_type"] == "PETG;PETG;PLA-S"
    assert found.preview is not None and found.preview.size == (64, 48)


def test_an_older_sliced_3mf_counts_every_filament_and_reads_colours_from_its_settings(tmp_path):
    """Bambu Studio 1.3 writes no `used_for_object`, and a filament's
    colour may be missing from its plate."""
    path = _sliced(
        tmp_path / "Old.gcode.3mf",
        [
            (60, 1.0, [], [(2, "#d6001c", "PETG", 1.0), (1, "", "PETG", 1.0)]),
            (60, 1.0, [], [(2, "#AAAAAA", "PLA", 1.0)]),
        ],
        slicer="BambuStudio 01.03.00.25",
        picture=False,
    )

    found = read_gcode3mf_metadata(path)

    # By number, each as the first plate using it has it.
    assert [(f.slot, f.colour, f.material) for f in found.filaments] == [(1, "#000000", "PETG"), (2, "#D6001C", "PETG")]
    assert found.objects == () and found.preview is None and found.slicer == "BambuStudio 01.03.00.25"


def test_what_is_not_a_sliced_3mf_is_refused(tmp_path):
    text = tmp_path / "Notes.gcode.3mf"
    text.write_text("not a zip")
    project = tmp_path / "Project.gcode.3mf"
    with zipfile.ZipFile(project, "w") as archive:
        archive.writestr("3D/3dmodel.model", "<model/>")

    for path in (text, project):
        with pytest.raises(Gcode3mfFormatError):
            read_gcode3mf_metadata(path)


# --- the project, and the template from a print ------------------------------------------


def _pack_dir(conn, pack_id) -> Path:
    return Path(conn.execute("SELECT stl_out_path FROM packs WHERE id = ?", (pack_id,)).fetchone()[0])


def _cats_print(folder: Path, name="Cats_plate_1.gcode.3mf", colours=(("#000000", "PETG"), (RED, "PETG"))) -> Path:
    return _sliced(
        folder / name,
        [(3600, 20.0, [("Cat.stl", 1)], [(n, c, m, 2.0, True) for n, (c, m) in enumerate(colours, start=1)])],
    )


def _templates(conn, model_id):
    return library_db.colour_templates(conn, model_id)


def _scan(config):
    result = scan_print_archive(config)
    assert not result.unreadable, result.unreadable
    return result


def test_a_sliced_print_adds_its_project_a_template_from_a_print_and_ticks_nothing(shelf):  # noqa: F811 - the fixture imported above
    """Spoolman's filaments of its colours, Printed unticked, and the
    file's own mark left as a person set it."""
    config, conn, ids, pack_id, _server = shelf
    sliced = _cats_print(_pack_dir(conn, pack_id))

    result = _scan(config)

    ((template, picks),) = _templates(conn, ids["Cats.3mf"])
    job_id = conn.execute("SELECT id, modified_at FROM print_jobs").fetchone()
    assert (template["from_print_job_id"], template["from_print_saved"]) == (job_id[0], job_id[1])
    assert template["printed_at"] is None and template["made_by"] is None and template["name"] == ""
    assert [(p.slot, p.filament_id, p.name, p.material) for p in picks] == [
        (1, 1, "Basic Black", "PETG"),
        (2, 2, "Basic Red", "PETG"),
    ]
    assert library_db.get_model(conn, ids["Cats.3mf"])["printed_status"] == "none"
    assert result.colours.added == 1
    assert "1 saved print added a color template to its project." in describe_result(result)
    assert [(f["slot"], f["colour"]) for f in library_db.print_job_filaments(conn, job_id[0])] == [
        (1, "#000000"),
        (2, RED),
    ]

    # Once a print: scanned again, and with its template deleted.
    _scan(config)
    assert len(_templates(conn, ids["Cats.3mf"])) == 1
    library_db.delete_colour_template(conn, template["id"])
    _scan(config)
    assert _templates(conn, ids["Cats.3mf"]) == []

    # The file saved again is another print.
    os.utime(sliced, (1_900_000_000, 1_900_000_000))
    _scan(config)
    assert len(_templates(conn, ids["Cats.3mf"])) == 1


def test_a_print_whose_colours_a_template_has_adds_none(shelf):  # noqa: F811 - the fixture imported above
    """The same colours, each within Same colour within."""
    config, conn, ids, pack_id, _server = shelf
    library_db.add_colour_template(
        conn,
        ids["Cats.3mf"],
        "Mine",
        [library_db.TemplatePick(1, "#000000", 1, "010101:1"), library_db.TemplatePick(2, RED, 2, "D6001C:1")],
        user_id=None,
    )
    _cats_print(_pack_dir(conn, pack_id))

    result = _scan(config)

    assert [t["name"] for t, _ in _templates(conn, ids["Cats.3mf"])] == ["Mine"]
    assert (result.colours.added, result.colours.had) == (0, 1)
    assert describe_result(result)[-1] != "1 saved print added a color template to its project."


def test_a_template_of_a_colour_further_than_same_is_not_the_same(shelf):  # noqa: F811 - the fixture imported above
    config, conn, ids, pack_id, _server = shelf
    library_db.add_colour_template(
        conn,
        ids["Cats.3mf"],
        "Orange",
        [library_db.TemplatePick(1, "#000000", 1, "000000:1"), library_db.TemplatePick(2, RED, 9, "FF6A13:1")],
        user_id=None,
    )
    _cats_print(_pack_dir(conn, pack_id))

    result = _scan(config)

    assert len(_templates(conn, ids["Cats.3mf"])) == 2 and result.colours.added == 1


def test_a_colour_spoolman_has_not_is_the_print_s_own_and_its_material_is_preferred(shelf):  # noqa: F811 - the fixture imported above
    """A filament of the same colour, of the print's material where there
    is one; else the print's colour and filament name."""
    config, conn, ids, pack_id, server = shelf
    pla_black = _filament(4, "PLA Black", colour="000000", material="PLA")
    server.filaments = [*server.filaments, pla_black]
    server.spools = [*server.spools, _spool(13, pla_black)]
    _cats_print(_pack_dir(conn, pack_id), colours=(("#000000", "PLA"), ("#00AE42", "PLA")))

    _scan(config)

    ((_template, picks),) = _templates(conn, ids["Cats.3mf"])
    assert [(p.filament_id, p.colours, p.name, p.material) for p in picks] == [
        (4, "000000:1", "PLA Black", "PLA"),
        (None, "00AE42:1", "Bambu PETG Basic", "PLA"),
    ]


def test_without_a_spoolman_every_colour_is_the_print_s_own(shelf):  # noqa: F811 - the fixture imported above
    config, conn, ids, pack_id, _server = shelf
    _cats_print(_pack_dir(conn, pack_id))

    _scan(dataclasses.replace(config, spoolman_url=""))

    ((_template, picks),) = _templates(conn, ids["Cats.3mf"])
    assert [(p.filament_id, p.colours) for p in picks] == [(None, "000000:1"), (None, "D6001C:1")]


def test_only_the_project_s_colours_count_and_two_are_needed(shelf):  # noqa: F811 - the fixture imported above
    """A filament its project's colours do not have, such as one for
    supports, is left out; one colour of them is not a colour template."""
    config, conn, ids, pack_id, _server = shelf
    folder = _pack_dir(conn, pack_id)
    _sliced(
        folder / "Ozzy.gcode.3mf",
        [(60, 1.0, [], [(1, "#F5547C", "PLA", 1.0), (4, "#FFFFFF", "PLA-S", 1.0)])],
    )

    _scan(config)

    assert _templates(conn, ids["Ozzy.3mf"]) == []
    assert conn.execute("SELECT COUNT(*) FROM print_job_projects").fetchone()[0] == 1


def test_a_sliced_file_finds_its_project_by_folder_and_name(shelf):  # noqa: F811 - the fixture imported above
    """The same name without "_plate_N", else the folder's only project,
    else a name found once in all libraries; else none."""
    _config, conn, ids, pack_id, _server = shelf
    folder = _pack_dir(conn, pack_id)
    with conn:
        for path in (
            "Sub/Only.3mf",
            "Sub/Only_plate_1.gcode.3mf",
            "Far/Ozzy.3mf",
            "Far/Again.3mf",
            "Near/Again.3mf",
            "Twice/Double.3mf",
            "Twice/DOUBLE.3mf",
        ):
            conn.execute(
                "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, '3mf', 1)", (pack_id, path)
            )
    model = {r[1]: r[0] for r in conn.execute("SELECT id, relative_path FROM models")}
    find = print_colours._Projects(conn).of

    assert find(str(folder / "Cats_plate_2.gcode.3mf")) == ids["Cats.3mf"]
    assert find(str(folder / "CATS.gcode.3mf")) == ids["Cats.3mf"]
    assert find(str(folder / "Sub" / "Anything.gcode.3mf")) == model["Sub/Only.3mf"]
    # Three projects there, none of its name, and none in the libraries.
    assert find(str(folder / "Other.gcode.3mf")) is None
    # Two of its name there: neither.
    assert find(str(folder / "Twice" / "Double.gcode.3mf")) is None
    # Away from its project, a name found once; Ozzy is found twice.
    assert find("/prints/Plain.gcode.3mf") == ids["Plain.3mf"]
    assert find("/prints/Ozzy.gcode.3mf") is None
    assert find("/prints/Again.gcode.3mf") is None


def test_the_pop_up_says_a_template_came_from_a_print(client):  # noqa: F811 - the fixture imported above
    """Its own colours marked, its link to the print, and Use leaving their
    boxes on their first recommendation."""
    test_client, conn, ids, pack_id, _server = client
    config = test_client.app.state.config
    _cats_print(_pack_dir(conn, pack_id), colours=(("#000000", "PETG"), ("#00AE42", "PETG")))
    _scan(config)
    job_id = conn.execute("SELECT id FROM print_jobs").fetchone()[0]
    template_id = _templates(conn, ids["Cats.3mf"])[0][0]["id"]

    popup = _popup(test_client, pack_id, ids["Cats.3mf"])
    words = _words(popup)

    assert "Basic Black + Bambu PETG Basic From a print saved" in words
    assert f'<a href="/prints/{job_id}">saved <time' in popup
    assert 'title="Not in your Filament Manager"' in popup
    assert "Bambu PETG Basic: Not in your Filament Manager." in words
    used = _popup(test_client, pack_id, ids["Cats.3mf"], use=str(template_id))
    assert re.search(r'<option value="1" selected', used[used.index('name="pick_1"') :])
    assert re.search(r'<option value="2" selected', used[used.index('name="pick_2"') :])
    # Not ticked, by anything.
    assert not re.search(r'name="printed" value="on" checked', popup)

    page = test_client.get(f"/prints/{job_id}").text
    assert "Bambu PETG Basic @BBL X1C" in _words(page) and page.count('class="swatch"') >= 2
    assert f'href="/packs/{pack_id}/models/{ids["Cats.3mf"]}/view#colours">Cats.3mf</a>' in page
