"""A pack's print technology chosen in the pre-check: the choice file,
what a download's files are found to say, the Tech cell, and what a run
records.

The rule that these tests hold: the cell starts on what the files say -
Resin where one is a resin slicer's project or a name says "supported",
None everywhere else - and **the pack gets what the cell shows**, a None
chosen over a found Resin included."""

import io
import json
import logging
import re
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning import pack_sets, pack_technologies, spent_choices
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.render import render_dry_run_html, render_json, technology_cell_id

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        render_after_run=False,
    )


def _with_a_database(cfg) -> None:
    """The WebUI always has one; a first pre-check from a terminal may
    not, and is judged by names alone."""
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    conn.close()


def _zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _unextractable_zip(path: Path) -> None:
    """Lists as a complete archive, and fails to extract on its CRC (the
    fixture test_runner.py explains)."""
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("model.stl", b"solid x\n" + b"y" * 4000 + b"\nendsolid x\n")
    data = bytearray(raw.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
        info = zf.infolist()[0]
    start = info.header_offset + 30 + len(info.filename) + len(info.extra)
    for i in range(start + 100, start + 200):
        data[i] ^= 0xFF
    path.write_bytes(bytes(data))


def _choose(cfg, unit_id, technology, found):
    pack_technologies.set_for(cfg.config_path, unit_id=unit_id, technology=technology, found=found, source_name="x")


def _plan(cfg, display_name):
    return next(up for up in run_dry_run(cfg).unit_plans if up.unit.display_name == display_name)


def _technologies(cfg) -> dict[str, str | None]:
    conn = library_db.connect(cfg.config_path)
    try:
        return {row[0]: row[1] for row in conn.execute("SELECT display_name, print_technology FROM packs")}
    finally:
        conn.close()


# --- the choice file ---------------------------------------------------------


def test_a_choice_survives_a_round_trip(tmp_path):
    pack_technologies.set_for(tmp_path, unit_id="u1", technology="FDM", found=None, source_name="Dragon.zip")

    assert pack_technologies.load(tmp_path) == {"u1": "fdm"}


def test_choosing_what_was_found_takes_the_choice_back(tmp_path):
    """What was found is never stored: an entry saying "resin" for a
    download whose files say resin would outlive the reason for it."""
    pack_technologies.set_for(tmp_path, unit_id="u1", technology="fdm", found="resin", source_name="x")
    pack_technologies.set_for(tmp_path, unit_id="u1", technology="resin", found="resin", source_name="x")
    pack_technologies.set_for(tmp_path, unit_id="u2", technology="none", found=None, source_name="y")

    assert pack_technologies.load(tmp_path) == {}


def test_none_over_a_found_resin_is_kept(tmp_path):
    """None is a real answer: the pack gets no technology."""
    pack_technologies.set_for(tmp_path, unit_id="u1", technology="none", found="resin", source_name="x")

    assert pack_technologies.load(tmp_path) == {"u1": "none"}


def test_a_value_the_cell_does_not_offer_is_refused(tmp_path):
    for value in ("both", "", "sla", None):
        with pytest.raises(pack_technologies.TechnologyRefused):
            pack_technologies.set_for(tmp_path, unit_id="u1", technology=value, found=None, source_name="x")
    assert not pack_technologies.path_for(tmp_path).exists()


def test_a_hand_edited_value_is_dropped_on_the_way_out(tmp_path, caplog):
    pack_technologies.path_for(tmp_path).write_text(
        json.dumps(
            {
                "version": 1,
                "technologies": [
                    {"unit_id": "u1", "technology": "both"},
                    {"unit_id": "u2", "technology": "Resin"},
                    {"unit_id": 7, "technology": "fdm"},
                    "nonsense",
                ],
            }
        )
    )

    with caplog.at_level(logging.WARNING):
        assert pack_technologies.load(tmp_path) == {"u2": "resin"}
    assert "ignoring technology 'both'" in caplog.text


def test_an_unreadable_file_is_no_choices(tmp_path):
    pack_technologies.path_for(tmp_path).write_text("{not json")

    assert pack_technologies.load(tmp_path) == {}


def test_forget_drops_the_units_a_run_consumed(tmp_path):
    for unit_id in ("u1", "u2", "u3"):
        pack_technologies.set_for(tmp_path, unit_id=unit_id, technology="fdm", found=None, source_name=unit_id)

    assert pack_technologies.forget(tmp_path, ["u1", "u3"]) == 2
    assert pack_technologies.load(tmp_path) == {"u2": "fdm"}
    assert ("pre-check technology choice(s)", 1) in spent_choices.forget(tmp_path, ["u2"])


def test_a_set_s_technology_goes_with_its_name_and_its_last_member(tmp_path):
    pack_sets.set_for(tmp_path, unit_id="u1", name="Skelator", source_name="a")
    pack_sets.set_technology(tmp_path, name="Skelator", technology="fdm", found="resin")

    assert pack_sets.technologies(tmp_path) == {"Skelator": "fdm"}

    pack_sets.rename(tmp_path, "Skelator", "Skellion")
    assert pack_sets.technologies(tmp_path) == {"Skellion": "fdm"}

    pack_sets.set_technology(tmp_path, name="Skellion", technology="resin", found="resin")
    assert pack_sets.technologies(tmp_path) == {}

    pack_sets.set_technology(tmp_path, name="Skellion", technology="none", found="resin")
    pack_sets.forget(tmp_path, ["u1"])
    assert pack_sets.technologies(tmp_path) == {}


# --- what the pre-check finds -------------------------------------------------


@pytest.mark.parametrize("database", [True, False], ids=["with a database", "names alone"])
def test_a_supported_folder_inside_the_archive_is_found(tmp_path, database):
    """The folder a run's compaction dissolves before the pack is walked:
    the archive's listing still has it."""
    cfg = _config(tmp_path)
    if database:
        _with_a_database(cfg)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid", "Presupported/leg.stl": b"solid"})

    up = _plan(cfg, "Dragon")

    assert up.found_technology == "resin"
    assert up.technology == "resin"


def test_a_resin_slicer_s_project_is_found(tmp_path):
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": b"solid", "Dragon.lys": b"lychee"})

    assert _plan(cfg, "Dragon").technology == "resin"


def test_the_download_s_own_name_is_found(tmp_path):
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon Supported.zip", {"body.stl": b"solid"})

    assert _plan(cfg, "Dragon Supported").technology == "resin"


def test_a_download_whose_files_say_nothing_has_none(tmp_path):
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": b"solid", "readme.txt": b"hello"})

    up = _plan(cfg, "Dragon")

    assert up.found_technology is None
    assert up.technology is None


def test_a_loose_folder_is_found_by_its_names(tmp_path):
    cfg = _config(tmp_path)
    folder = cfg.stl_dl_path / "Dragon"
    (folder / "Pre-Supported").mkdir(parents=True)
    (folder / "Pre-Supported" / "body.stl").write_bytes(b"solid")

    assert _plan(cfg, "Dragon").technology == "resin"


def test_a_choice_wins_over_what_was_found(tmp_path):
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": b"solid"})
    dragon, wyvern = _plan(cfg, "Dragon"), _plan(cfg, "Wyvern")
    _choose(cfg, dragon.unit.unit_id, "none", "resin")
    _choose(cfg, wyvern.unit.unit_id, "fdm", None)

    dragon, wyvern = _plan(cfg, "Dragon"), _plan(cfg, "Wyvern")

    assert (dragon.found_technology, dragon.technology) == ("resin", None)
    assert (wyvern.found_technology, wyvern.technology) == (None, "fdm")


def _set_of_two(cfg, name="Doom Shaper"):
    _zip(cfg.stl_dl_path / "Doom Shaper - PRE supported.zip", {"body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Doom Shaper - Unsupported.zip", {"body.stl": b"solid x"})
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name=name, source_name=up.unit.display_name)


def test_a_set_starts_on_resin_when_one_archive_is(tmp_path):
    cfg = _config(tmp_path)
    _set_of_two(cfg)

    (plan,) = run_dry_run(cfg).pack_sets

    assert plan.merges
    assert (plan.found_technology, plan.technology) == ("resin", "resin")


def test_a_set_s_choice_wins_and_follows_a_rename(tmp_path):
    cfg = _config(tmp_path)
    _set_of_two(cfg, name="Doom Slayr")
    pack_sets.set_technology(cfg.config_path, name="Doom Slayr", technology="fdm", found="resin")
    pack_sets.rename(cfg.config_path, "Doom Slayr", "Doom Shaper")

    (plan,) = run_dry_run(cfg).pack_sets

    assert (plan.name, plan.technology) == ("Doom Shaper", "fdm")


# --- the Tech cell -------------------------------------------------------------


def _cell(html: str, unit_id: str) -> str:
    return re.search(rf'id="{technology_cell_id(unit_id)}".*?</form></div>', html).group(0)


def test_the_cell_starts_on_what_was_found_and_says_why(tmp_path):
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": b"solid"})
    report = run_dry_run(cfg)
    ids = {up.unit.display_name: up.unit.unit_id for up in report.unit_plans}

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    dragon = _cell(html, ids["Dragon"])
    assert '<option value="resin" selected>Resin</option>' in dragon
    assert "Resin because of its files" in dragon
    assert "is-chosen" not in dragon
    wyvern = _cell(html, ids["Wyvern"])
    assert '<option value="none" selected>None</option>' in wyvern
    assert "because of its files" not in wyvern
    assert f'hx-post="/admin/import/units/{ids["Wyvern"]}/technology"' in wyvern
    # The three choices, and nothing else: Both is not offered.
    assert re.findall(r'<option value="(\w+)"', wyvern) == ["none", "resin", "fdm"]


def test_a_choice_is_tinted_none_over_resin_included(tmp_path):
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid"})
    unit_id = _plan(cfg, "Dragon").unit.unit_id
    _choose(cfg, unit_id, "none", "resin")

    cell = _cell(render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t"), unit_id)

    assert '<option value="none" selected>None</option>' in cell
    assert "is-chosen" in cell
    assert "because of its files" not in cell


def test_the_set_s_row_has_the_cell_and_its_archives_point_to_it(tmp_path):
    cfg = _config(tmp_path)
    _set_of_two(cfg)

    html = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t")
    sets = html.split('id="pack-sets"', 1)[1].split("<h4>Packs (", 1)[0]

    assert 'action="/admin/import/pack-sets/technology"' in sets
    assert '<option value="resin" selected>Resin</option>' in sets
    assert re.search(
        r'id="technology-cell-[^"]+"><span class="denied set-cell-denied" role="img" aria-label="with its pack set"',
        html,
    )


def test_the_report_on_disk_has_no_tech_column(tmp_path):
    """A form in an HTML file on disk posts to a server that is not
    there - the reason Category and Tags are WebUI-only too. The JSON
    says what each pack gets."""
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report)

    assert "<th>Tech</th>" not in html
    assert "technology-cell" not in html
    (unit,) = json.loads(render_json(report))["unit_plans"]
    assert (unit["technology"], unit["found_technology"]) == ("resin", "resin")


# --- what a run records ------------------------------------------------------------


def test_the_pack_gets_what_the_cell_showed(tmp_path):
    """Resin found in a wrapper folder, an FDM choice, None over a found
    Resin, and nothing at all - each recorded as the cell showed it."""
    cfg = _config(tmp_path)
    _with_a_database(cfg)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Basilisk.zip", {"Presupported/body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Gorgon.zip", {"body.stl": b"solid"})
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    _choose(cfg, ids["Wyvern"], "fdm", None)
    _choose(cfg, ids["Basilisk"], "none", "resin")

    result = run_batch(cfg)

    assert result.summary.extracted_count == 4
    assert _technologies(cfg) == {"Dragon": "resin", "Wyvern": "fdm", "Basilisk": None, "Gorgon": None}
    # Spent with the archives they named.
    assert pack_technologies.load(cfg.config_path) == {}


def test_a_set_s_pack_gets_the_set_s_choice(tmp_path):
    cfg = _config(tmp_path)
    _with_a_database(cfg)
    _set_of_two(cfg)
    pack_sets.set_technology(cfg.config_path, name="Doom Shaper", technology="fdm", found="resin")

    result = run_batch(cfg)

    (formed,) = result.pack_sets
    assert formed.formed is True
    assert _technologies(cfg) == {"Doom Shaper": "fdm"}
    assert pack_sets.technologies(cfg.config_path) == {}


def test_a_set_that_does_not_build_leaves_each_pack_with_its_technology(tmp_path):
    """A member that does not land cancels the merge, and the packs that
    did land stay separate - each with the set's technology, as each
    keeps the set's tags."""
    cfg = _config(tmp_path)
    _with_a_database(cfg)
    _zip(cfg.stl_dl_path / "Doom Shaper - PRE supported.zip", {"body.stl": b"solid"})
    _zip(cfg.stl_dl_path / "Doom Shaper - Unsupported.zip", {"body.stl": b"solid x"})
    _unextractable_zip(cfg.stl_dl_path / "Doom Shaper - Broken.zip")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(
            cfg.config_path, unit_id=up.unit.unit_id, name="Doom Shaper", source_name=up.unit.display_name
        )
    pack_sets.set_technology(cfg.config_path, name="Doom Shaper", technology="fdm", found="resin")

    result = run_batch(cfg)

    (formed,) = result.pack_sets
    assert formed.formed is False
    technologies = _technologies(cfg)
    assert len(technologies) == 2
    assert set(technologies.values()) == {"fdm"}


@pytest.mark.parametrize(
    ("entries", "chosen", "recorded"),
    [({"Presupported/body.stl": b"solid"}, None, "resin"), ({"body.stl": b"solid"}, "fdm", "fdm")],
    ids=["found", "chosen"],
)
def test_an_archive_with_its_cover_in_a_set_keeps_its_own_technology(tmp_path, entries, chosen, recorded):
    """One archive and its cover make a set that does not merge: it has no
    row to choose a technology on, so the archive keeps its own Tech cell,
    and its pack gets what that cell showed. The set's technology, None,
    took it away."""
    from PIL import Image

    cfg = _config(tmp_path)
    _with_a_database(cfg)
    _zip(cfg.stl_dl_path / "Dragon.zip", entries)
    Image.new("RGB", (60, 40), (180, 40, 40)).save(cfg.stl_dl_path / "render of it.jpg", "JPEG")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Dragon Deluxe", source_name="x")
    if chosen:
        _choose(cfg, _plan(cfg, "Dragon").unit.unit_id, chosen, None)
    report = run_dry_run(cfg)
    (plan,) = report.pack_sets
    assert (plan.ready, plan.merges, plan.technology) == (True, False, None)
    assert _plan(cfg, "Dragon").technology == recorded

    result = run_batch(cfg)

    (formed,) = result.pack_sets
    assert formed.formed is True
    assert _technologies(cfg) == {"Dragon": recorded}
