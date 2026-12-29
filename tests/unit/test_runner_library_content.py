"""What a run does with a download the library already holds some or all
of: the deletion of a CONTAINED download, proven file by file, and "Add
the new files to <pack>".

Every library is real folders adopted and indexed the way an import does
it, and every download a real archive the real tools extract.
"""

import json
import os
import zipfile
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution.journal import read_journal
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.execution.cut_off_run import tidy
from omnichest3d.planning import overlap_choices, pack_sets
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.render import render_json
from omnichest3d.report.models import (
    IntakeUnitPlan,
    NeedsAttentionReason,
    RealUnitOutcome,
    UnitOutcome,
    deleted_as_already_held,
)

from tests.unit.test_containment import forge_same_crc
from tests.unit.test_cut_off_run import _cut_off

BODY = b"solid body " * 300
ARM = b"solid arm " * 200
LEG = b"solid leg " * 250


@pytest.fixture
def cfg(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
        render_after_run=False,
    )


def _pack(cfg, files: dict[str, bytes], name="Dragon") -> Path:
    folder = cfg.stl_out_path / UNSORTED_CATEGORY_NAME / name
    for relative_path, data in files.items():
        (folder / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative_path).write_bytes(data)
    reconcile_library(cfg)
    content_index.index_library(cfg)
    return folder


def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def _files(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file() and "_img_" not in p.parts
    }


def _pack_id(cfg, name="Dragon") -> int:
    conn = library_db.connect(cfg.config_path)
    try:
        return conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _choose(cfg, unit_name, choice, pack="Dragon"):
    report = run_dry_run(cfg)
    up = next(up for up in report.unit_plans if up.unit.display_name == unit_name)
    overlap_choices.set_choice(
        cfg.config_path, unit_id=up.unit.unit_id, choice=choice, pack_id=_pack_id(cfg, pack),
        pack_name=pack, source_name=unit_name,
    )
    return up


def _result(report, name):
    return next(r for r in report.results if r.unit.display_name == name)


# --- a download the library already holds ---


def test_a_download_every_file_of_which_is_in_a_pack_is_deleted_once_proven(cfg):
    pack = _pack(cfg, {"body.stl": BODY, "arm.stl": ARM})
    before = _files(pack)
    download = _zip(cfg.stl_dl_path / "Dragon Remastered.zip", {"Dragon/body.stl": BODY, "Dragon/arm.stl": ARM})

    report = run_batch(cfg)

    result = _result(report, "Dragon Remastered")
    assert result.source_deleted and not download.exists()
    assert result.note == "Deleted: all 2 files are in the pack “Dragon”, confirmed by SHA-256."
    assert _files(pack) == before  # nothing written anywhere
    assert sorted(p.name for p in (cfg.stl_out_path / UNSORTED_CATEGORY_NAME).iterdir()) == ["Dragon"]
    # Journaled like every deletion, so a tidy-up keeps it.
    ops = [(e["op"], Path(e["source"]).name) for e in read_journal(cfg.config_path, report.run_id)]
    assert ops == [("to_delete", "Dragon Remastered.zip"), ("delete", "Dragon Remastered.zip")]
    _cut_off(cfg)
    assert tidy(cfg).taken_back == []


def test_the_picture_beside_it_goes_with_it_when_the_pack_holds_it_too(cfg):
    _pack(cfg, {"body.stl": BODY, "Dragon.jpg": b"\xff\xd8 the cover"})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    picture = cfg.stl_dl_path / "Dragon.jpg"
    picture.write_bytes(b"\xff\xd8 the cover")

    report = run_batch(cfg)

    assert _result(report, "Dragon").source_deleted
    assert not picture.exists()


def test_the_same_crc32_with_other_bytes_is_kept(cfg):
    """The pre-check calls it contained - a CRC32 match - and the run's
    SHA-256 says otherwise, so nothing is deleted."""
    _pack(cfg, {"body.stl": BODY})
    download = _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": forge_same_crc(BODY)})

    report = run_batch(cfg)

    result = _result(report, "Dragon")
    assert download.exists() and not result.source_deleted
    assert result.note == "Kept: body.stl is not in the pack byte for byte."
    assert result.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]


def test_a_pack_edited_between_the_pre_check_and_the_deletion_keeps_the_download(cfg, monkeypatch):
    """The library side of the proof: the pack is re-read, not trusted."""
    pack = _pack(cfg, {"body.stl": BODY})
    download = _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    real = runner_mod.run_dry_run

    def then_edit_the_pack(*args, **kwargs):
        report = real(*args, **kwargs)
        (pack / "body.stl").write_bytes(BODY.replace(b"body", b"BODY"))
        os.utime(pack / "body.stl", ns=(10**9, 10**9))
        return report

    monkeypatch.setattr(runner_mod, "run_dry_run", then_edit_the_pack)

    report = run_batch(cfg)

    assert download.exists()
    assert _result(report, "Dragon").note == "Kept: body.stl is not in the pack byte for byte."


def test_the_very_archive_a_pack_was_made_from_is_not_deleted_once_the_pack_changed(cfg):
    """The archive-bytes match proves nothing file by file: still a repeat,
    still skipped, never deleted - here a user had deleted a file from the
    pack, and the download is the only copy of it."""
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "arm.stl": ARM})
    download_bytes = (cfg.stl_dl_path / "Dragon.zip").read_bytes()
    run_batch(cfg)
    (cfg.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "arm.stl").unlink()
    reconcile_library(cfg)
    (cfg.stl_dl_path / "Dragon.zip").write_bytes(download_bytes)

    report = run_batch(cfg)

    result = _result(report, "Dragon")
    assert result.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    assert not result.source_deleted and (cfg.stl_dl_path / "Dragon.zip").exists()


def test_a_pack_set_member_is_never_deleted_as_a_duplicate(cfg):
    """Its set is held for as long as it is here."""
    _pack(cfg, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    up = run_dry_run(cfg).unit_plans[0]
    assert deleted_as_already_held(up)

    held = IntakeUnitPlan(
        unit=up.unit, outcome=up.outcome, needs_attention_reasons=list(up.needs_attention_reasons),
        content_verdict=up.content_verdict, pack_set="Dragons",
    )

    assert not deleted_as_already_held(held)


def test_the_live_log_says_a_download_was_deleted(cfg):
    _pack(cfg, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    said = []

    class Progress:
        def scan_started(self): ...
        def scan_finished(self, total_units): ...
        def verify_unit_started(self, index, total, name): ...
        def verify_unit_finished(self, index, total, name, elapsed_seconds): ...
        def unit_started(self, index, total, name, original_size_bytes): ...
        def unit_finished(self, index, total, name, original_size, extracted, elapsed, reasons):
            said.append(("finished", name))

        def unit_deleted(self, index, total, name, why):
            said.append(("deleted", name, why))

    run_batch(cfg, on_progress=Progress())

    assert said == [("deleted", "Dragon", "every file of it is already in the pack “Dragon”"), ("finished", "Dragon")]


# --- adding a download's new files to a pack ---


def test_adding_copies_in_only_the_files_the_pack_lacks(cfg):
    pack = _pack(cfg, {"body.stl": BODY, "arm.stl": ARM})
    download = _zip(cfg.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "arm.stl": ARM, "leg.stl": LEG})
    up = _choose(cfg, "Dragon v2", overlap_choices.ADD)

    report = run_batch(cfg)

    result = _result(report, "Dragon v2")
    assert result.outcome is RealUnitOutcome.EXTRACTED and result.added_to == "Dragon"
    assert result.note == "Added 1 new file. The pack already had 2 of the files."
    assert _files(pack) == {"body.stl": BODY, "arm.stl": ARM, "leg.stl": LEG}
    assert not download.exists()
    # No pack of its own, and nothing left in stl_tmp.
    assert sorted(p.name for p in (cfg.stl_out_path / UNSORTED_CATEGORY_NAME).iterdir()) == ["Dragon"]
    assert not any(cfg.stl_tmp_path.rglob("*.stl"))
    # The pack's rows caught up: a model row and an index row for the leg.
    conn = library_db.connect(cfg.config_path)
    pack_id = _pack_id(cfg)
    models = {row["relative_path"] for row in library_db.list_models(conn, pack_id)}
    indexed = {f.relative_path for f in library_db.pack_files(conn, pack_id)}
    conn.close()
    assert "leg.stl" in models and "leg.stl" in indexed
    # Only the new file was copied, journaled under its hidden name before
    # the copy and under its own after it, and the choice has done its job.
    copies = [Path(e["destination"]).name for e in read_journal(cfg.config_path, report.run_id) if e["op"] == "copy"]
    assert len(copies) == 2 and copies[0].startswith(".omnichest-moving-") and copies[1] == "leg.stl"
    assert up.unit.unit_id not in overlap_choices.load(cfg.config_path)


def test_a_changed_file_is_kept_beside_the_packs_own(cfg):
    """The same path, different bytes - nothing is overwritten."""
    pack = _pack(cfg, {"STL/body.stl": BODY, "STL/arm.stl": ARM})
    other_arm = b"solid another arm " * 90
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Wrapper/STL/body.stl": BODY, "Wrapper/STL/arm.stl": other_arm})
    _choose(cfg, "Dragon", overlap_choices.ADD)

    report = run_batch(cfg)

    assert _files(pack) == {"STL/body.stl": BODY, "STL/arm.stl": ARM, "STL/arm (2).stl": other_arm}
    assert _result(report, "Dragon").note == (
        "Added 1 new file, under a name with (2), because the pack has another file of the same name. "
        "The pack already had 1 of the files."
    )


def test_new_files_land_in_the_packs_own_layout(cfg):
    pack = _pack(cfg, {"Hornboy/STL/body.stl": BODY}, name="Hornboy")
    _zip(cfg.stl_dl_path / "Hornboy.zip", {"STL/body.stl": BODY, "STL/leg.stl": LEG})
    _choose(cfg, "Hornboy", overlap_choices.ADD, pack="Hornboy")

    run_batch(cfg)

    assert _files(pack) == {"Hornboy/STL/body.stl": BODY, "Hornboy/STL/leg.stl": LEG}


def test_a_new_picture_beside_the_archive_is_added_under_the_packs_name(cfg):
    """Every model already there, the picture new."""
    pack = _pack(cfg, {"body.stl": BODY, "Dragon.jpg": b"\xff\xd8 first"})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    (cfg.stl_dl_path / "Dragon.jpg").write_bytes(b"\xff\xd8 compressed again")
    _choose(cfg, "Dragon", overlap_choices.ADD)

    run_batch(cfg)

    assert _files(pack) == {
        "body.stl": BODY,
        "Dragon.jpg": b"\xff\xd8 first",
        "Dragon (2).jpg": b"\xff\xd8 compressed again",
    }
    assert not (cfg.stl_dl_path / "Dragon.jpg").exists()


def test_a_failure_after_the_copies_leaves_them_for_a_tidy_up_and_the_download_in_place(cfg, monkeypatch):
    """Every copy is journaled before anything is deleted, and a copy is a
    file, which a tidy-up removes."""
    pack = _pack(cfg, {"body.stl": BODY})
    download = _zip(cfg.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG})
    _choose(cfg, "Dragon v2", overlap_choices.ADD)

    def refuse(*args, **kwargs):
        raise OSError("the share went away")

    monkeypatch.setattr(runner_mod, "_delete_source", refuse)
    report = run_batch(cfg)
    monkeypatch.undo()

    assert _result(report, "Dragon v2").outcome is RealUnitOutcome.FAILED
    assert download.exists() and (pack / "leg.stl").exists()

    _cut_off(cfg)
    tidy(cfg)

    assert _files(pack) == {"body.stl": BODY}


def test_importing_it_as_its_own_pack_makes_a_new_pack(cfg):
    pack = _pack(cfg, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon Deluxe.zip", {"body.stl": BODY, "leg.stl": LEG})
    _choose(cfg, "Dragon Deluxe", overlap_choices.IMPORT)

    run_batch(cfg)

    assert _files(pack) == {"body.stl": BODY}
    deluxe = cfg.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon Deluxe"
    assert _files(deluxe) == {"body.stl": BODY, "leg.stl": LEG}


def test_a_choice_made_against_another_pack_asks_again(cfg):
    _pack(cfg, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG})
    up = _choose(cfg, "Dragon v2", overlap_choices.ADD)
    overlap_choices.set_choice(
        cfg.config_path, unit_id=up.unit.unit_id, choice=overlap_choices.ADD, pack_id=999,
        pack_name="Gone", source_name="Dragon v2",
    )

    up = run_dry_run(cfg).unit_plans[0]

    assert up.needs_attention_reasons == [NeedsAttentionReason.OVERLAPS_A_PACK]
    assert up.adds_to is None


def test_adding_is_not_offered_to_a_download_in_a_pack_set(cfg):
    """The set makes a new pack, so there is nothing to add it to."""
    _pack(cfg, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG})
    up = _choose(cfg, "Dragon v2", overlap_choices.ADD)
    pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Dragons", source_name="Dragon v2")

    up = run_dry_run(cfg).unit_plans[0]

    assert NeedsAttentionReason.OVERLAPS_A_PACK in up.needs_attention_reasons
    assert any("This download is in a pack set" in note for note in up.notes)


def test_an_added_download_takes_no_name_from_the_batch(cfg):
    """It makes no folder of its own, so a new pack of the same name in the
    same batch is not a clash with it."""
    _pack(cfg, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "leg.stl": LEG})
    _choose(cfg, "Dragon", overlap_choices.ADD)

    report = run_dry_run(cfg)
    up = report.unit_plans[0]

    assert up.outcome is UnitOutcome.PLANNED and up.adds_to is not None
    assert up.space_estimate is not None
    assert json.loads(render_json(report))["unit_plans"][0]["adds_to"]["name"] == "Dragon"
