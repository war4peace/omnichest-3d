"""Renaming a pack, which renames its folder.

The smallest of the three folder-movers, and it obeys the same rule the
other two do: the rename and the row update are one operation, because
reconcile finds a pack by stl_out_path and by nothing else. Every test
below that checks a row after a rename is checking that.
"""

from pathlib import Path

import pytest

from tests.unit.test_folder_moves import a_print_at, record_a_print
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import library_moves, renaming
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(config):
    connection = library_db.connect(config.config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _seed(conn, config, name, *, category=UNSORTED_CATEGORY_NAME):
    dest = Path(config.stl_out_path) / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid x")
    record = UnitRecord(
        unit_id=f"unit-{category}-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest)), dest


def _rename(conn, config, pack_id, new_name):
    plan = renaming.plan_rename(conn, config, pack_id=pack_id, new_name=new_name)
    renaming.apply_rename(conn, config, plan)
    return plan


# --- the rule: the folder and the row move together ---


def test_the_folder_is_renamed_and_the_row_follows(conn, config):
    pack_id, folder = _seed(conn, config, "warden dr stronge")

    _rename(conn, config, pack_id, "WARDEN Dr Stronge Sculpture")

    assert not folder.exists()
    landed = folder.parent / "WARDEN Dr Stronge Sculpture"
    assert (landed / "model.stl").is_file()
    row = library_db.get_pack(conn, pack_id)
    assert row["display_name"] == "WARDEN Dr Stronge Sculpture"
    assert row["stl_out_path"] == str(landed)


def test_the_name_and_the_folder_are_the_same_string(conn, config):
    """record_accepted_unit reads display_name back off the folder rather
    than taking discovery's raw string, precisely so the two cannot
    drift. A rename that set one without the other would reopen that."""
    pack_id, _ = _seed(conn, config, "before")

    _rename(conn, config, pack_id, "after")

    row = library_db.get_pack(conn, pack_id)
    assert Path(row["stl_out_path"]).name == row["display_name"] == "after"


def test_everything_the_pack_carries_survives(conn, config):
    pack_id, _ = _seed(conn, config, "before")
    user = library_db.add_user(conn, "owner", role="admin")
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, b"png-bytes")
    library_db.add_mark(conn, user, "favorite", pack_id=pack_id)

    _rename(conn, config, pack_id, "after")

    assert library_db.list_models(conn, pack_id)[0]["id"] == model_id
    assert library_db.get_thumbnail_data(conn, model_id) == b"png-bytes"
    assert library_db.pack_marks_for_user(conn, pack_id, user) == (True, False)


def test_a_print_recorded_in_the_pack_follows_its_folder(conn, config):
    """The print archive reads the libraries unless told otherwise, so a
    `.gcode` in a pack is a print job; left at the old path, the next scan
    drops it with its links as a job whose file is gone."""
    pack_id, folder = _seed(conn, config, "before")
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    job = record_a_print(conn, folder / "Prints" / "before.gcode", model_id, pack_id)

    _rename(conn, config, pack_id, "after")

    landed = folder.parent / "after" / "Prints" / "before.gcode"
    assert landed.is_file()
    assert a_print_at(conn, job) == (str(landed), model_id, pack_id)


def test_a_rename_changes_nothing_about_where_the_pack_came_from(conn, config):
    """The first question anyone asks. unit_id and source_hash describe
    the source, not the name, so re-processing the same archive still
    recognises it as a duplicate."""
    pack_id, _ = _seed(conn, config, "before")
    before = library_db.get_pack(conn, pack_id)
    was = (before["unit_id"], before["source_hash"], before["dest_manifest_hash"], before["accepted_at"])

    _rename(conn, config, pack_id, "after")

    row = library_db.get_pack(conn, pack_id)
    assert (row["unit_id"], row["source_hash"], row["dest_manifest_hash"], row["accepted_at"]) == was


def test_a_rename_does_not_move_the_pack_out_of_its_category(conn, config):
    pack_id, _ = _seed(conn, config, "before", category="Fantasy")

    _rename(conn, config, pack_id, "after")

    row = library_db.get_pack(conn, pack_id)
    assert row["category"] == "Fantasy"
    assert Path(row["stl_out_path"]).parent.name == "Fantasy"


def test_a_failed_row_update_puts_the_folder_back(conn, config, monkeypatch):
    pack_id, folder = _seed(conn, config, "before")
    plan = renaming.plan_rename(conn, config, pack_id=pack_id, new_name="after")
    monkeypatch.setattr(
        library_db, "set_pack_name", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db went away"))
    )

    with pytest.raises(renaming.RenameRefused, match="could not be recorded"):
        renaming.apply_rename(conn, config, plan)

    assert (folder / "model.stl").is_file()
    assert library_db.get_pack(conn, pack_id)["stl_out_path"] == str(folder)
    assert not (folder.parent / "after").exists()


# --- refusals ---


@pytest.mark.parametrize("name", ["", "   ", "a/b", "..", ".hidden", "_img_", "_orphaned_20260101", "x" * 300])
def test_an_unusable_name_is_refused(conn, config, name):
    pack_id, folder = _seed(conn, config, "before")

    with pytest.raises(renaming.RenameRefused):
        renaming.plan_rename(conn, config, pack_id=pack_id, new_name=name)

    assert (folder / "model.stl").is_file()


def test_a_reserved_name_is_refused_because_reconcile_would_skip_it(conn, config):
    pack_id, _ = _seed(conn, config, "before")
    with pytest.raises(renaming.RenameRefused, match="reserves"):
        renaming.plan_rename(conn, config, pack_id=pack_id, new_name="_img_")


def test_a_name_already_taken_in_the_same_category_is_refused(conn, config):
    """packs.stl_out_path is UNIQUE, and two folders cannot share a name.
    Refusing beats silently picking a different one."""
    pack_id, folder = _seed(conn, config, "before")
    _seed(conn, config, "taken")

    with pytest.raises(renaming.RenameRefused, match="already exists"):
        renaming.plan_rename(conn, config, pack_id=pack_id, new_name="taken")

    assert (folder / "model.stl").is_file()


def test_the_same_name_in_another_category_is_fine(conn, config):
    pack_id, _ = _seed(conn, config, "before", category="Fantasy")
    _seed(conn, config, "taken", category="Games")

    _rename(conn, config, pack_id, "taken")

    assert library_db.get_pack(conn, pack_id)["display_name"] == "taken"


def test_renaming_to_the_name_it_already_has_does_nothing_at_all(conn, config, monkeypatch):
    """Nothing at all, not "nothing visible": os.rename(x, x) succeeds
    and the row update would write the values it already holds, so the
    outcome is identical either way and only the absence of the work
    distinguishes them."""
    pack_id, folder = _seed(conn, config, "before")
    monkeypatch.setattr(library_moves, "move", lambda *a: pytest.fail("renamed a pack to its own name"))
    monkeypatch.setattr(library_db, "set_pack_name", lambda *a: pytest.fail("rewrote an unchanged row"))

    plan = _rename(conn, config, pack_id, "before")

    assert plan.unchanged
    assert (folder / "model.stl").is_file()


def test_same_folder_recognises_one_directory_under_two_names(tmp_path):
    """The guard that lets a case-only rename through on a
    case-INSENSITIVE filesystem, where the destination "exists" because
    it is the source. Tested here directly, because the branch it guards
    cannot be reached on a case-sensitive one: there, the destination
    simply does not exist and the check never runs. What IS tested end
    to end on this filesystem is the outcome -
    test_a_case_only_change_is_allowed."""
    folder = tmp_path / "pack"
    folder.mkdir()
    other = tmp_path / "other"
    other.mkdir()

    assert renaming._same_folder(folder, folder) is True
    assert renaming._same_folder(folder, other) is False
    assert renaming._same_folder(folder, tmp_path / "nothing here") is False


def test_surrounding_whitespace_is_trimmed_rather_than_kept(conn, config):
    pack_id, _ = _seed(conn, config, "before")

    _rename(conn, config, pack_id, "  after  ")

    assert library_db.get_pack(conn, pack_id)["display_name"] == "after"


def test_a_case_only_change_is_allowed(conn, config):
    """This library is full of names like “WARDEN Dr Stronge Sculpture”,
    so correcting the case of one is exactly the edit this is for. On a
    case-insensitive filesystem the destination "exists" - it is the same
    folder - and a naive check would refuse it."""
    pack_id, folder = _seed(conn, config, "warden dr stronge")

    _rename(conn, config, pack_id, "WARDEN Dr Stronge")

    row = library_db.get_pack(conn, pack_id)
    assert row["display_name"] == "WARDEN Dr Stronge"
    assert Path(row["stl_out_path"]).name == "WARDEN Dr Stronge"


def test_a_pack_that_is_gone_is_refused(conn, config):
    with pytest.raises(renaming.RenameRefused, match="no longer in the library"):
        renaming.plan_rename(conn, config, pack_id=999999, new_name="after")


def test_a_pack_whose_folder_is_gone_is_refused(conn, config):
    import shutil

    pack_id, folder = _seed(conn, config, "before")
    shutil.rmtree(folder)

    with pytest.raises(renaming.RenameRefused, match="not on disk"):
        renaming.plan_rename(conn, config, pack_id=pack_id, new_name="after")


def test_a_row_at_the_wrong_depth_is_refused(conn, config):
    """The depth guard is what stops this renaming a whole CATEGORY -
    paths.pack_folder_within_library, the same check every other
    folder-mover makes."""
    pack_id, _ = _seed(conn, config, "before")
    conn.execute(
        "UPDATE packs SET stl_out_path = ? WHERE id = ?",
        (str(Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME), pack_id),
    )
    conn.commit()

    with pytest.raises(RuntimeError, match="levels below its library's root"):
        renaming.plan_rename(conn, config, pack_id=pack_id, new_name="after")


# --- what the rest of the library sees ---


def test_the_renamed_pack_is_findable_by_its_new_name(conn, config):
    from omnichest3d.webui.search_query import glob_to_like

    pack_id, _ = _seed(conn, config, "before")

    _rename(conn, config, pack_id, "Dragon Egg")

    assert library_db.search_packs(conn, name_terms=[glob_to_like("dragon")])[1] == 1
    assert library_db.search_packs(conn, name_terms=[glob_to_like("before")])[1] == 0


def test_reconcile_sees_no_change_at_all_after_a_rename(conn, config):
    """The point of the rule, stated as the outcome: reconcile is never
    the thing that discovers a rename."""
    from omnichest3d.execution.reconcile import reconcile_library

    pack_id, _ = _seed(conn, config, "before")
    _rename(conn, config, pack_id, "after")
    conn.commit()

    report = reconcile_library(config)

    assert report.missing_on_disk == []
    assert report.adopted == []


def test_the_shared_move_is_what_does_the_work(conn, config, monkeypatch):
    """All three folder-movers go through execution/library_moves.py, so
    the EXDEV fallback and the copy_file_range ban apply to every one of
    them rather than to whichever remembered."""
    pack_id, _ = _seed(conn, config, "before")
    seen = []
    real = library_moves.move
    monkeypatch.setattr(library_moves, "move", lambda s, t, c: (seen.append((s, t)), real(s, t, c))[1])

    _rename(conn, config, pack_id, "after")

    assert [t.name for _s, t in seen] == ["after"]
