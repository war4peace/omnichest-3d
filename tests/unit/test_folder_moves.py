"""Moving folders out of a pack.

The guard that matters most is the same as a category change's: a
folder's ROWS move with it, in the same operation. Reconcile finds a pack
by its path and by nothing else, so a folder moved without its rows is
adopted as a brand-new pack - read, indexed and rendered again - while
the host's rows for it are dropped as vanished. Every test below that
checks an id or a thumbnail after a move is checking that.
"""

import errno
import io
import os
from pathlib import Path

import pytest
from PIL import Image

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import folder_moves, library_moves
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.library_db.pack_files import IndexedFile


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


def _png(colour=(200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), colour).save(buffer, format="PNG")
    return buffer.getvalue()


def _host(conn, config, files, *, name="Props", category="Cosplay"):
    """A pack holding `files` (relative path -> bytes), recorded the way
    a run records one."""
    dest = Path(config.stl_out_path) / category / name
    for relative, data in files.items():
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(data)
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


def _models(conn, pack_id):
    return {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}


def _move(conn, config, pack_id, folders, category, *, keep_tags=True, moved_by=None):
    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=pack_id, folders=folders, category=category, keep_tags=keep_tags
    )
    return plan, folder_moves.apply_folder_moves(conn, config, plan, moved_by=moved_by, who="owner")


def _pack_at(conn, path: Path):
    return library_db.find_pack_by_stl_out_path(conn, str(path))


def _said(plan):
    """The folders a plan keeps, each with why, as the pop-up says it."""
    return tuple((kept.folder, kept.why) for kept in plan.kept)


SOLID = b"solid x"
PROPS = {
    "Sword/sword.stl": SOLID,
    "Sword/parts/hilt.stl": SOLID + b" hilt",
    "Shield/shield.stl": SOLID + b" shield",
    "Blaster/blaster.stl": SOLID + b" blaster",
}


# --- the rule: a folder's rows move with it ---


def test_a_ticked_folder_becomes_a_pack_in_the_category_keeping_its_model_ids(conn, config):
    host_id, host_dir = _host(conn, config, PROPS)
    before = _models(conn, host_id)

    plan, result = _move(conn, config, host_id, ["Sword"], "Guns")

    landed = Path(config.stl_out_path) / "Guns" / "Sword"
    assert (landed / "parts" / "hilt.stl").is_file()
    assert not (host_dir / "Sword").exists()
    new = _pack_at(conn, landed)
    assert result.moved == (("Sword", new["id"]),)
    assert (new["display_name"], new["category"], new["kind"]) == ("Sword", "Guns", library_db.SPLIT_PACK_KIND)
    assert _models(conn, new["id"]) == {
        "sword.stl": before["Sword/sword.stl"],
        "parts/hilt.stl": before["Sword/parts/hilt.stl"],
    }
    assert set(_models(conn, host_id)) == {"Shield/shield.stl", "Blaster/blaster.stl"}
    # A category folder this call made gets the library's mode.
    assert landed.parent.stat().st_mode & 0o777 == 0o777


def test_everything_a_moved_model_carries_comes_with_it(conn, config):
    """Thumbnails cascade from models, which cascade from packs: an
    implementation that made the rows again would pass every count and
    throw these away."""
    host_id, _ = _host(conn, config, PROPS)
    model_id = _models(conn, host_id)["Sword/sword.stl"]
    library_db.record_thumbnail(conn, model_id, b"png-bytes")
    library_db.set_model_printed_status(conn, model_id, "successful")
    user = library_db.add_user(conn, "owner", role="admin")
    library_db.add_mark(conn, user, "favorite", model_id=model_id)
    host = library_db.get_pack(conn, host_id)
    library_db.set_pack_print_technology(conn, host_id, "resin")

    _move(conn, config, host_id, ["Sword"], "Guns")

    new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")
    assert library_db.get_thumbnail_data(conn, model_id) == b"png-bytes"
    assert library_db.get_model(conn, model_id)["printed_status"] == "successful"
    assert library_db.get_model(conn, model_id)["pack_id"] == new["id"]
    assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE model_id = ?", (model_id,)).fetchone()[0] == 1
    assert new["accepted_at"] == host["accepted_at"]
    assert new["print_technology"] == "resin"
    assert new["source_names"] == host["source_names"]
    assert new["source_hash"] is None
    assert library_db.count_orphaned_images(conn) == 0


def test_the_index_and_the_intake_records_move_with_their_folder(conn, config):
    host_id, _ = _host(conn, config, PROPS)
    files = [
        IndexedFile("Sword/sword.stl", 7, 1, 1, b"a" * 32),
        IndexedFile("Sword/box.jpg", 100, 1, 2, b"b" * 32),
        IndexedFile("Shield/shield.stl", 14, 1, 3, b"c" * 32),
    ]
    library_db.write_pack_files(conn, host_id, files)
    library_db.mark_pack_indexed(conn, host_id)
    library_db.record_pack_missing_files(conn, host_id, [("Sword/gone.stl", 5, "absent")])
    library_db.record_pack_original_images(conn, host_id, ["Sword/_img_/box.jpg"])

    _move(conn, config, host_id, ["Sword"], "Guns")

    new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")

    def paths(table, pack_id):
        return sorted(r[0] for r in conn.execute(f"SELECT relative_path FROM {table} WHERE pack_id = ?", (pack_id,)))

    assert paths("pack_files", new["id"]) == ["box.jpg", "sword.stl"]
    assert paths("pack_files", host_id) == ["Shield/shield.stl"]
    assert paths("pack_missing_files", new["id"]) == ["gone.stl"]
    assert paths("pack_original_images", new["id"]) == ["_img_/box.jpg"]
    assert new["files_indexed_at"] is not None
    assert (new["size_bytes"], library_db.get_pack(conn, host_id)["size_bytes"]) == (107, 14)


def test_a_reading_afterwards_adopts_nothing_and_misses_nothing(conn, config):
    """The rule stated as its outcome: a reading is never the thing that
    discovers the move."""
    from omnichest3d.execution.reconcile import reconcile_library

    host_id, _ = _host(conn, config, PROPS)
    _move(conn, config, host_id, ["Sword", "Shield"], "Guns")
    conn.commit()

    report = reconcile_library(config)

    assert report.adopted == []
    assert report.missing_on_disk == []


# --- what stays in the host ---


def test_the_hosts_own_files_never_move(conn, config):
    host_id, host_dir = _host(conn, config, {**PROPS, "readme.pdf": b"%PDF", "base.stl": SOLID})

    plan, _ = _move(conn, config, host_id, ["Sword", "Shield", "Blaster"], "Guns")

    assert (host_dir / "readme.pdf").is_file()
    assert set(_models(conn, host_id)) == {"base.stl"}
    assert not plan.host_removed


def test_a_name_taken_in_the_category_keeps_the_folder_whatever_its_case(conn, config):
    """Two folders on the share and one on a Windows computer."""
    host_id, host_dir = _host(conn, config, PROPS)
    (Path(config.stl_out_path) / "Guns" / "sword").mkdir(parents=True)

    plan, result = _move(conn, config, host_id, ["Sword", "Shield"], "Guns")

    assert _said(plan) == (("Sword", "a folder called “sword” is already in Guns"),)
    assert [folder for folder, _ in result.moved] == ["Shield"]
    assert (host_dir / "Sword" / "sword.stl").is_file()


def test_two_ticked_folders_a_case_apart_cannot_both_have_the_name(conn, config):
    host_id, host_dir = _host(conn, config, {"Sword/a.stl": SOLID, "sword/b.stl": SOLID})

    plan, result = _move(conn, config, host_id, ["Sword", "sword"], "Guns")

    assert len(result.moved) == 1 and len(plan.kept) == 1
    assert "is already in Guns" in plan.kept[0].why


def test_the_hosts_own_folder_name_is_taken_in_its_own_category(conn, config):
    host_id, _ = _host(conn, config, {"Props/a.stl": SOLID, "Other/b.stl": SOLID})

    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=host_id, folders=["Props"], category="Cosplay", keep_tags=True
    )

    assert plan.moves == ()
    assert _said(plan) == (("Props", "a folder called “Props” is already in Cosplay"),)


def test_a_ticked_name_the_pack_no_longer_holds_is_kept_and_said(conn, config):
    host_id, _ = _host(conn, config, PROPS)

    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=host_id, folders=["Nope", "Sword"], category="Guns", keep_tags=True
    )

    assert _said(plan) == (("Nope", folder_moves.NOT_A_FOLDER),)
    assert [move.folder for move in plan.moves] == ["Sword"]


def test_a_folder_a_reading_would_skip_is_kept(conn, config):
    host_id, _ = _host(conn, config, {"_orphaned_x/a.stl": SOLID, "Sword/b.stl": SOLID})

    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=host_id, folders=["_orphaned_x", "Sword"], category="Guns", keep_tags=True
    )

    assert [kept.folder for kept in plan.kept] == ["_orphaned_x"]


def test_a_bad_category_name_refuses_the_whole_request(conn, config):
    host_id, _ = _host(conn, config, PROPS)

    with pytest.raises(library_moves.MoveRefused):
        folder_moves.plan_folder_moves(
            conn, config, pack_id=host_id, folders=["Sword"], category=".hidden", keep_tags=True
        )


# --- the host, emptied ---


def test_a_host_left_with_nothing_is_removed_and_its_marks_go_to_every_moved_pack(conn, config):
    host_id, host_dir = _host(conn, config, {"Sword/a.stl": SOLID, "Shield/b.stl": SOLID})
    (host_dir / "_img_").mkdir()
    (host_dir / "_img_" / "old.jpg").write_bytes(b"jpeg")
    (host_dir / "Shield" / "_img_").mkdir()
    (host_dir / "empty").mkdir()
    user = library_db.add_user(conn, "viewer", role="viewer")
    library_db.add_mark(conn, user, "favorite", pack_id=host_id)

    plan, result = _move(conn, config, host_id, ["Sword", "Shield"], "Guns")

    assert plan.host_removed and plan.marks == 1
    assert result.host_removed and result.complete
    assert result.marks_given == 2
    assert library_db.get_pack(conn, host_id) is None
    assert not host_dir.exists()
    for name in ("Sword", "Shield"):
        new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / name)
        assert library_db.pack_marks_for_user(conn, new["id"], user) == (True, False)
    assert library_db.count_orphaned_images(conn) == 0


def test_a_host_still_holding_a_file_stays_and_says_how_many(conn, config):
    host_id, host_dir = _host(conn, config, {"Sword/a.stl": SOLID, "Shield/b.stl": SOLID, "readme.pdf": b"%PDF"})
    (host_dir / "Shield" / "notes.txt").write_bytes(b"x")

    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=host_id, folders=["Sword"], category="Guns", keep_tags=True
    )
    assert not plan.host_removed and plan.files_left == 0  # Shield still holds models

    plan, result = _move(conn, config, host_id, ["Sword", "Shield"], "Guns")

    assert not plan.host_removed and plan.files_left == 1
    assert library_db.get_pack(conn, host_id) is not None
    assert (host_dir / "readme.pdf").is_file()


def test_a_file_put_in_the_host_after_the_plan_keeps_it(conn, config):
    host_id, host_dir = _host(conn, config, {"Sword/a.stl": SOLID})
    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=host_id, folders=["Sword"], category="Guns", keep_tags=True
    )
    assert plan.host_removed
    (host_dir / "late.txt").write_bytes(b"x")

    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert not result.host_removed
    assert result.host_stays == "it still holds 1 file"
    assert library_db.get_pack(conn, host_id) is not None


# --- tags ---


def test_kept_tags_are_attached_by_the_admin_who_moves_and_a_hidden_one_stays_hidden(conn, config):
    host_id, _ = _host(conn, config, PROPS)
    admin = library_db.add_user(conn, "owner", role="admin")
    viewer = library_db.add_user(conn, "viewer", role="viewer")
    tag_id, _ = library_db.add_tag_to_packs(conn, [host_id], "Star Wars", user_id=viewer)
    library_db.hide_tag_for_user(conn, viewer, [host_id], tag_id)

    plan, _ = _move(conn, config, host_id, ["Sword"], "Guns", keep_tags=True, moved_by=admin)

    new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")
    assert plan.tags == ("Star Wars",)
    rows = conn.execute("SELECT tag_id, created_by FROM pack_tags WHERE pack_id = ?", (new["id"],)).fetchall()
    assert [tuple(r) for r in rows] == [(tag_id, admin)]
    assert conn.execute(
        "SELECT COUNT(*) FROM pack_tag_hidden WHERE pack_id = ? AND user_id = ?", (new["id"], viewer)
    ).fetchone()[0] == 1
    # The host keeps its own.
    assert conn.execute("SELECT COUNT(*) FROM pack_tags WHERE pack_id = ?", (host_id,)).fetchone()[0] == 1


def test_cleared_tags_leave_the_moved_pack_without_any(conn, config):
    host_id, _ = _host(conn, config, PROPS)
    library_db.add_tag_to_packs(conn, [host_id], "Star Wars", user_id=None)

    _move(conn, config, host_id, ["Sword"], "Guns", keep_tags=False)

    new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")
    assert conn.execute("SELECT COUNT(*) FROM pack_tags WHERE pack_id = ?", (new["id"],)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM pack_tags WHERE pack_id = ?", (host_id,)).fetchone()[0] == 1


# --- covers ---


def test_an_admin_chosen_cover_goes_with_its_folder_and_stays_chosen(conn, config):
    host_id, _ = _host(conn, config, {**PROPS, "Sword/box.png": _png(), "Shield/front.png": _png((0, 90, 200))})
    library_db.set_pack_cover(conn, host_id, "Sword/box.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, host_id, b"cover-bytes")

    _move(conn, config, host_id, ["Sword"], "Guns")

    new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")
    cover = library_db.get_pack_cover(conn, new["id"])
    assert (cover["relative_path"], cover["source"]) == ("box.png", "admin")
    assert library_db.get_pack_cover_data(conn, new["id"]) == b"cover-bytes"
    # The host picks its own again, from what it still holds.
    host_cover = library_db.get_pack_cover(conn, host_id)
    assert host_cover is not None and host_cover["relative_path"] == "Shield/front.png"
    assert library_db.count_orphaned_images(conn) == 0


def test_an_automatic_cover_inside_the_folder_is_found_again_on_both(conn, config):
    host_id, _ = _host(conn, config, {**PROPS, "Sword/box.png": _png()})
    library_db.set_pack_cover(conn, host_id, "Sword/box.png", "deep_image", "sha")
    library_db.record_pack_cover_thumbnail(conn, host_id, b"old-bytes")

    _move(conn, config, host_id, ["Sword"], "Guns")

    new = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")
    assert library_db.get_pack_cover(conn, new["id"])["relative_path"] == "box.png"
    assert library_db.get_pack_cover_data(conn, new["id"]) not in (None, b"old-bytes")
    assert library_db.get_pack_cover(conn, host_id) is None
    assert library_db.get_pack_cover_data(conn, host_id) is None


def test_a_cover_outside_the_folder_stays_with_the_host(conn, config):
    host_id, _ = _host(conn, config, {**PROPS, "Shield/front.png": _png()})
    library_db.set_pack_cover(conn, host_id, "Shield/front.png", "admin", "sha")

    _move(conn, config, host_id, ["Sword"], "Guns")

    assert library_db.get_pack_cover(conn, host_id)["relative_path"] == "Shield/front.png"


# --- prints ---


def record_a_print(conn, path: Path, model_id: int, pack_id: int) -> int:
    """A print job at `path`, its file written there, with one object a
    person linked to the model: what a pack's mover must carry. Returns
    the job's id."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("; generated by PrusaSlicer 2.8.1\n")
    job = conn.execute(
        "INSERT INTO print_jobs (path, size_bytes, modified_at, read_at) VALUES (?, 1, 'x', 'x')", (str(path),)
    ).lastrowid
    conn.execute(
        "INSERT INTO print_job_objects (print_job_id, name, model_id, pack_id, link_state, confirmed_at) "
        "VALUES (?, 'sword', ?, ?, 'confirmed', 'x')",
        (job, model_id, pack_id),
    )
    conn.commit()
    return job


def a_print_at(conn, job: int) -> tuple[str, int | None, int | None]:
    """Where a job is recorded, and the model and pack its object links."""
    path = conn.execute("SELECT path FROM print_jobs WHERE id = ?", (job,)).fetchone()[0]
    link = conn.execute("SELECT model_id, pack_id FROM print_job_objects WHERE print_job_id = ?", (job,)).fetchone()
    return path, link[0], link[1]


def test_a_print_recorded_inside_the_folder_and_its_link_follow_it(conn, config):
    host_id, host_dir = _host(conn, config, PROPS)
    model_id = _models(conn, host_id)["Sword/sword.stl"]
    job = record_a_print(conn, host_dir / "Sword" / "print.gcode", model_id, host_id)

    _move(conn, config, host_id, ["Sword"], "Guns")

    landed = Path(config.stl_out_path) / "Guns" / "Sword"
    new = _pack_at(conn, landed)
    assert conn.execute("SELECT path FROM print_jobs WHERE id = ?", (job,)).fetchone()[0] == str(landed / "print.gcode")
    linked = conn.execute("SELECT pack_id FROM print_job_objects WHERE print_job_id = ?", (job,)).fetchone()[0]
    assert linked == new["id"]


# --- failures ---


def test_a_failed_row_puts_the_folder_back_and_the_category_made_for_it_goes(conn, config, monkeypatch):
    host_id, host_dir = _host(conn, config, PROPS)
    before = _models(conn, host_id)

    def boom(*_args, **_kwargs):
        raise library_db.PackConflictError("boom")

    monkeypatch.setattr(library_db, "move_folder_out", boom)

    _, result = _move(conn, config, host_id, ["Sword"], "Guns")

    assert result.moved == () and result.failed[0][0] == "Sword"
    assert (host_dir / "Sword" / "sword.stl").is_file()
    assert not (Path(config.stl_out_path) / "Guns").exists()
    assert _models(conn, host_id) == before


def _strand(monkeypatch, config, folder="Sword"):
    """`folder`'s rows refused, and the share refusing to move it back out
    of Guns; every other folder moves as usual."""
    real_record, real_move = library_db.move_folder_out, library_moves.move
    guns = Path(config.stl_out_path) / "Guns"

    def refuse_rows(conn, **kwargs):
        if kwargs["folder"] == folder:
            raise library_db.PackConflictError("the rows refused")
        return real_record(conn, **kwargs)

    def refuse_back(source, target, config_path):
        if Path(source) == guns / folder:
            raise OSError(errno.EIO, "Input/output error", str(source))
        return real_move(source, target, config_path)

    monkeypatch.setattr(library_db, "move_folder_out", refuse_rows)
    monkeypatch.setattr(library_moves, "move", refuse_back)


def test_a_folder_that_could_not_be_put_back_is_named_with_where_it_is(conn, config, monkeypatch, caplog):
    """The rows refused and the put-back failed: the folder is in the
    category with no row, the host's rows still list its models - so it
    is named apart from the folders that did not move, with where it is
    and where it goes back to."""
    host_id, host_dir = _host(conn, config, PROPS)
    before = _models(conn, host_id)
    _strand(monkeypatch, config)

    with caplog.at_level("INFO", logger="omnichest3d.execution.folder_moves"):
        _, result = _move(conn, config, host_id, ["Sword", "Shield"], "Guns")

    assert result.failed == () and not result.complete
    assert [folder for folder, _ in result.moved] == ["Shield"]
    [stranded] = result.stranded
    assert (stranded.folder, stranded.now_at, stranded.was_at) == ("Sword", "Guns/Sword", "Cosplay/Props/Sword")
    assert stranded.not_recorded == "the rows refused"
    assert stranded.not_back.startswith("input/output error (folder, mode ")
    guns = Path(config.stl_out_path) / "Guns"
    assert (guns / "Sword" / "parts" / "hilt.stl").is_file() and not (host_dir / "Sword").exists()
    assert _pack_at(conn, guns / "Sword") is None
    assert {path: mid for path, mid in _models(conn, host_id).items() if path.startswith("Sword/")} == {
        path: mid for path, mid in before.items() if path.startswith("Sword/")
    }
    assert any(
        r.getMessage() == f"could not put {guns / 'Sword'} back at {host_dir / 'Sword'} - it needs moving back by hand"
        for r in caplog.records
    )


def test_a_host_whose_folder_could_not_be_put_back_stays_and_moving_it_back_loses_nothing(
    conn, config, monkeypatch
):
    """Every folder ticked, so the plan removes the host - but a stranded
    folder's models are still the host's rows, and removing it would leave
    them nowhere to go back to. Moved back by hand as the page says, the
    next reading finds every model where its row says, thumbnail, mark,
    printed status and orientation kept."""
    host_id, host_dir = _host(conn, config, PROPS)
    sword = _models(conn, host_id)["Sword/sword.stl"]
    library_db.record_thumbnail(conn, sword, _png())
    user = library_db.add_user(conn, "viewer", role="viewer")
    library_db.add_mark(conn, user, "favorite", model_id=sword)
    library_db.set_model_printed_status(conn, sword, "successful")
    library_db.set_model_orientation(conn, sword, "1,0,0,0,0,-1,0,1,0")
    _strand(monkeypatch, config)

    plan, result = _move(conn, config, host_id, ["Sword", "Shield", "Blaster"], "Guns")

    assert plan.host_removed
    assert not result.host_removed and [s.folder for s in result.stranded] == ["Sword"]
    assert library_db.get_pack(conn, host_id) is not None and host_dir.is_dir()

    monkeypatch.undo()
    os.rename(Path(config.stl_out_path) / "Guns" / "Sword", host_dir / "Sword")
    from omnichest3d.execution.reconcile import reconcile_library

    report = reconcile_library(config)

    assert report.adopted == [] and report.missing_on_disk == []
    assert set(_models(conn, host_id)) == {"Sword/sword.stl", "Sword/parts/hilt.stl"}
    assert _models(conn, host_id)["Sword/sword.stl"] == sword
    assert library_db.get_thumbnail_data(conn, sword) is not None
    marks = conn.execute("SELECT kind FROM user_marks WHERE model_id = ? AND user_id = ?", (sword, user))
    assert [row[0] for row in marks] == ["favorite"]
    row = conn.execute("SELECT printed_status, orientation FROM models WHERE id = ?", (sword,)).fetchone()
    assert tuple(row) == ("successful", "1,0,0,0,0,-1,0,1,0")


def test_a_folder_that_could_not_be_put_back_read_before_it_is_moved_back_keeps_its_models(
    conn, config, monkeypatch
):
    """After a double failure, the next reading finds the folder gone
    from the pack and the same models in the category, and carries them
    there - each with its id, thumbnail, mark, printed status and
    orientation."""
    from omnichest3d.execution.reconcile import reconcile_library

    host_id, host_dir = _host(conn, config, PROPS)
    _host(conn, config, {"a.stl": b"other a", "b.stl": b"other b", "c.stl": b"other c"}, name="Other", category="Misc")
    sword = _models(conn, host_id)["Sword/sword.stl"]
    library_db.record_thumbnail(conn, sword, _png())
    user = library_db.add_user(conn, "viewer", role="viewer")
    library_db.add_mark(conn, user, "favorite", model_id=sword)
    library_db.set_model_printed_status(conn, sword, "successful")
    library_db.set_model_orientation(conn, sword, "1,0,0,0,0,-1,0,1,0")
    _strand(monkeypatch, config)
    _, result = _move(conn, config, host_id, ["Sword"], "Guns")
    assert [s.folder for s in result.stranded] == ["Sword"]
    monkeypatch.undo()
    conn.commit()

    report = reconcile_library(config)

    assert report.folders_carried == ["Cosplay/Props/Sword -> Guns/Sword"] and report.adopted == []
    carried = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Sword")
    assert _models(conn, carried["id"])["sword.stl"] == sword
    assert library_db.get_thumbnail_data(conn, sword) is not None
    row = conn.execute("SELECT printed_status, orientation FROM models WHERE id = ?", (sword,)).fetchone()
    assert tuple(row) == ("successful", "1,0,0,0,0,-1,0,1,0")
    assert [r[0] for r in conn.execute("SELECT kind FROM user_marks WHERE model_id = ?", (sword,))] == ["favorite"]
    assert set(_models(conn, host_id)) == {"Shield/shield.stl", "Blaster/blaster.stl"}


def test_a_folder_that_cannot_move_is_named_and_the_others_still_move(conn, config, monkeypatch):
    host_id, host_dir = _host(conn, config, PROPS)
    real = library_moves.move
    calls = []

    def flaky(source, target, config_path):
        calls.append(source)
        if len(calls) == 1:
            raise OSError(errno.EACCES, "Permission denied", str(source))
        return real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", flaky)

    _, result = _move(conn, config, host_id, ["Sword", "Shield"], "Guns")

    assert [folder for folder, _ in result.failed] == ["Shield"]
    assert [folder for folder, _ in result.moved] == ["Sword"]
    assert (host_dir / "Shield").is_dir()


_STATVFS = os.statvfs


def test_a_read_only_library_refuses_the_whole_request(conn, config, monkeypatch):
    host_id, _ = _host(conn, config, PROPS)
    root = str(config.stl_out_path)

    def statvfs(path):
        found = _STATVFS(path)
        if str(path) == root:
            return os.statvfs_result((*found[:8], found.f_flag | os.ST_RDONLY, found.f_namemax))
        return found

    monkeypatch.setattr(library_folders.os, "statvfs", statvfs)

    with pytest.raises(library_moves.MoveRefused, match="read-only"):
        folder_moves.plan_folder_moves(
            conn, config, pack_id=host_id, folders=["Sword"], category="Guns", keep_tags=True
        )


# --- A copy already in the category is deleted ---
#
# A ticked folder whose name is taken in the category is deleted when
# nothing would be lost - the bytes of every file of it in the pack
# holding the name at least once, wherever they sit there
# (execution/copies.py). The real case: the host's `Titanrise 2 Car SMG`
# and Guns' `titanrise 2 car smg`, the same 53 files one wrapper folder
# deeper, and a photo more.

import logging  # noqa: E402

from omnichest3d.execution import content_index  # noqa: E402

COPY = {
    "Sword/STL/sword.stl": SOLID + b" sword",
    "Sword/Pictures/1.png": _png(),
    "Shield/shield.stl": SOLID + b" shield",
}
HOLDER = {
    "sword/STL/sword.stl": SOLID + b" sword",
    "sword/Pictures/1.png": _png(),
    "photo.jpg": b"jpeg bytes",
}


def _indexed(conn, config, files, *, name, category):
    pack_id, pack_dir = _host(conn, config, files, name=name, category=category)
    content_index.index_pack(conn, pack_id, pack_dir)
    return pack_id, pack_dir


def _copy_case(conn, config, host=COPY, holder=HOLDER):
    host_id, host_dir = _indexed(conn, config, host, name="Props", category="Cosplay")
    holder_id, holder_dir = _indexed(conn, config, holder, name="sword", category="Guns")
    return host_id, host_dir, holder_id, holder_dir


def _plan(conn, config, host_id, folders, category="Guns"):
    return folder_moves.plan_folder_moves(
        conn, config, pack_id=host_id, folders=folders, category=category, keep_tags=True
    )


def test_a_copy_one_folder_deeper_with_a_photo_more_is_deleted_and_logged(conn, config, caplog):
    host_id, host_dir, holder_id, holder_dir = _copy_case(conn, config)
    copy_models = [mid for path, mid in _models(conn, host_id).items() if path.startswith("Sword/")]
    library_db.record_thumbnail(conn, copy_models[0], b"png")

    plan = _plan(conn, config, host_id, ["Sword"])
    assert [(c.folder, c.holder_name, c.files) for c in plan.copies] == [("Sword", "sword", 2)]
    assert plan.moves == () and plan.kept == ()

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.deleted == (("Sword", "sword"),) and result.complete
    assert not (host_dir / "Sword").exists()
    assert set(_models(conn, host_id)) == {"Shield/shield.stl"}
    assert not conn.execute(
        "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path LIKE 'Sword/%'", (host_id,)
    ).fetchone()
    assert library_db.get_thumbnail_data(conn, copy_models[0]) is None
    assert library_db.count_orphaned_images(conn) == 0
    # The pack that holds its files is untouched.
    assert (holder_dir / "sword" / "STL" / "sword.stl").is_file()
    assert len(_models(conn, holder_id)) == 1
    lines = [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"]
    assert lines[0].startswith("owner is deleting the folder “Sword” of the pack “Props”")
    assert "every one of its 2 files is already in “sword” in Guns" in lines[0]
    # Each file by its path inside the pack.
    assert lines[1:3] == [
        "owner is deleting Sword/Pictures/1.png from Props",
        "owner is deleting Sword/STL/sword.stl from Props",
    ]
    assert lines[3].startswith("owner deleted the folder “Sword”")


@pytest.mark.parametrize(
    "refused,why",
    [
        ("lstat", "a file in it could not be looked at"),
        ("scandir", "part of it could not be read"),
    ],
)
def test_a_copy_part_of_which_cannot_be_read_is_kept(conn, config, monkeypatch, refused, why):
    """Proved again on disk before it goes, a copy holding a file the
    share will not show, or a folder it will not list, is not proved -
    kept, with why, and nothing of it deleted."""
    host_id, host_dir, _holder_id, holder_dir = _copy_case(conn, config)
    before = _models(conn, host_id)
    plan = _plan(conn, config, host_id, ["Sword"])
    assert [c.folder for c in plan.copies] == ["Sword"]
    hidden = host_dir / ("Sword/STL/sword.stl" if refused == "lstat" else "Sword/Pictures")
    real = getattr(os, refused)

    def refuse(path, *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) == str(hidden):
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, refused, refuse)

    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.unproved == (("Sword", why),) and result.deleted == () and not result.complete
    monkeypatch.undo()
    assert _files_in(host_dir / "Sword") == ["Pictures/1.png", "STL/sword.stl"]
    assert _models(conn, host_id) == before
    assert (holder_dir / "sword/STL/sword.stl").is_file()


def test_one_file_different_keeps_the_folder_and_names_it(conn, config):
    host_id, _, _, _ = _copy_case(conn, config, holder={**HOLDER, "sword/Pictures/1.png": _png((1, 2, 3))})

    plan = _plan(conn, config, host_id, ["Sword"])

    assert plan.copies == ()
    assert _said(plan) == (
        (
            "Sword",
            "a folder called “sword” is already in Guns, and 1 of this folder's 2 files is not in it, not a model",
        ),
    )
    assert [(each.path, each.size_bytes, each.is_model) for each in plan.kept[0].lacking] == [
        ("Pictures/1.png", len(_png()), False)
    ]


def test_a_folder_holding_its_content_twice_is_a_copy_of_a_pack_holding_it_once(conn, config):
    """Pack 8697's shape: `Glider152/Glider 152 1/...` beside
    `Glider152/Glider152/Glider 152 1/...`, and Vehicles' `Glider152`
    holding each file once. Deleting it loses nothing."""
    twice = {**COPY, "Sword/Sword/STL/sword.stl": SOLID + b" sword", "Sword/Sword/Pictures/1.png": _png()}
    host_id, host_dir, _, _ = _copy_case(conn, config, host=twice)

    plan = _plan(conn, config, host_id, ["Sword"])

    assert [(c.folder, c.files) for c in plan.copies] == [("Sword", 4)] and plan.kept == ()
    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")
    assert result.deleted == (("Sword", "sword"),) and not (host_dir / "Sword").exists()


def test_the_files_the_other_pack_lacks_are_named_models_first_and_counted(conn, config):
    """The reason names the files, so that a reader can tell leftovers
    such as `Thumbs.db` from STL files."""
    host = {**COPY, "Sword/notes.txt": b"mine", "Sword/b.stl": SOLID + b" b", "Sword/a.stl": SOLID + b" a"}
    host_id, _, _, _ = _copy_case(conn, config, host=host)

    plan = _plan(conn, config, host_id, ["Sword"])

    kept = plan.kept[0]
    assert kept.why == (
        "a folder called “sword” is already in Guns, and 3 of this folder's 5 files are not in it, 2 of them models"
    )
    assert [(each.path, each.is_model) for each in kept.lacking] == [
        ("a.stl", True), ("b.stl", True), ("notes.txt", False)
    ]
    assert kept.lacking[2].size == "4 B"
    assert kept.held_by == ()


def test_a_pack_in_the_category_holding_every_file_is_named(conn, config):
    """Pack 8697's `Aeromodelos`: 361 files not in Vehicles'
    `Aeromodelos`, all 695 in `Pack aviones 3dairprint` beside it."""
    host_id, _, _, _ = _copy_case(conn, config, holder={**HOLDER, "sword/Pictures/1.png": _png((1, 2, 3))})
    elsewhere = {"Swords/sword.stl": SOLID + b" sword", "Swords/1.png": _png(), "Swords/more.stl": SOLID + b" more"}
    bundle_id, _ = _indexed(conn, config, elsewhere, name="Bladed Bundle", category="Guns")
    _indexed(conn, config, elsewhere, name="Elsewhere", category="Weapons")

    plan = _plan(conn, config, host_id, ["Sword"])

    assert plan.copies == ()
    assert plan.kept[0].held_by == ((bundle_id, "Bladed Bundle"),)


def test_the_lacking_files_and_the_holders_never_count_the_pack_itself(conn, config):
    from omnichest3d.execution import copies

    host_id, host_dir, holder_id, holder_dir = _copy_case(conn, config)
    files = copies.folder_files(conn, host_id, "Sword")

    assert copies.lacking(conn, host_id, "Sword", files, holder_id) == ()
    assert copies.lacking(conn, host_id, "Sword", files, host_id) == ()
    assert [row["id"] for row in copies.holders(conn, host_id, "Sword", among=holder_dir.parent)] == [holder_id]
    assert copies.holders(conn, host_id, "Sword", among=host_dir.parent) == []


def test_a_pack_not_indexed_cannot_be_told_a_copy(conn, config):
    host_id, _ = _indexed(conn, config, COPY, name="Props", category="Cosplay")
    _host(conn, config, HOLDER, name="sword", category="Guns")

    plan = _plan(conn, config, host_id, ["Sword"])

    assert plan.copies == ()
    assert plan.kept[0].why.endswith("and it is not indexed yet, so it is not known whether this is a copy")


def test_a_file_changed_since_the_index_keeps_the_folder_at_the_moment_of_the_delete(conn, config):
    host_id, host_dir, _, _ = _copy_case(conn, config)
    plan = _plan(conn, config, host_id, ["Sword"])
    assert plan.copies
    os.utime(host_dir / "Sword" / "STL" / "sword.stl", ns=(1, 1))

    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.deleted == () and not result.complete
    assert result.unproved == (("Sword", "a file in it changed since it was indexed"),)
    assert (host_dir / "Sword" / "STL" / "sword.stl").is_file()


def test_a_file_put_in_since_the_index_keeps_the_folder(conn, config):
    host_id, host_dir, _, _ = _copy_case(conn, config)
    plan = _plan(conn, config, host_id, ["Sword"])
    (host_dir / "Sword" / "notes.txt").write_bytes(b"mine")

    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.unproved == (("Sword", "it holds a file put in since it was indexed"),)
    assert (host_dir / "Sword" / "notes.txt").is_file()


def test_the_other_pack_changed_since_its_index_keeps_the_folder(conn, config):
    host_id, host_dir, _, holder_dir = _copy_case(conn, config)
    plan = _plan(conn, config, host_id, ["Sword"])
    (holder_dir / "sword" / "STL" / "sword.stl").unlink()

    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.unproved == (("Sword", "“sword” changed since it was indexed"),)
    assert (host_dir / "Sword").is_dir()


def test_a_copys_printed_status_passes_to_the_pack_holding_it(conn, config):
    host_id, _, holder_id, _ = _copy_case(conn, config)
    library_db.set_model_printed_status(conn, _models(conn, host_id)["Sword/STL/sword.stl"], "successful")

    plan = _plan(conn, config, host_id, ["Sword"])
    assert [c.folder for c in plan.copies] == ["Sword"]
    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.deleted == (("Sword", "sword"),)
    (twin,) = _models(conn, holder_id).values()
    assert library_db.get_model(conn, twin)["printed_status"] == "successful"


def test_a_copy_whose_model_holds_another_printed_status_than_its_twin_is_kept(conn, config):
    host_id, _, holder_id, _ = _copy_case(conn, config)
    library_db.set_model_printed_status(conn, _models(conn, host_id)["Sword/STL/sword.stl"], "successful")
    (twin,) = _models(conn, holder_id).values()
    library_db.set_model_printed_status(conn, twin, "failed")

    plan = _plan(conn, config, host_id, ["Sword"])

    assert plan.copies == ()
    assert _said(plan) == (
        (
            "Sword",
            "every file is already in “sword” in Guns, "
            "but the same model holds a different printed status on each side",
        ),
    )


def test_a_copy_holding_the_cover_an_admin_chose_is_kept(conn, config):
    host_id, _, _, _ = _copy_case(conn, config)
    library_db.set_pack_cover(conn, host_id, "Sword/Pictures/1.png", "admin", "sha")

    plan = _plan(conn, config, host_id, ["Sword"])

    assert plan.kept[0].why.endswith("would lose this pack's chosen cover")


def test_an_original_image_the_other_pack_lacks_is_counted(conn, config):
    """`_img_` files an archive brought are content nothing can draw
    again, so the index counts them and so does the proof."""
    host = {**COPY, "Sword/_img_/box art.jpg": b"vendor jpeg"}
    host_id, host_dir = _host(conn, config, host, name="Props", category="Cosplay")
    library_db.record_pack_original_images(conn, host_id, ["Sword/_img_/box art.jpg"])
    content_index.index_pack(conn, host_id, host_dir)
    _indexed(conn, config, HOLDER, name="sword", category="Guns")

    plan = _plan(conn, config, host_id, ["Sword"])

    assert plan.copies == ()
    assert "1 of this folder's 3 files is not in it, not a model" in plan.kept[0].why
    assert [each.path for each in plan.kept[0].lacking] == ["_img_/box art.jpg"]


def test_the_tools_own_previews_are_left_out_of_the_proof(conn, config):
    host_id, host_dir, _, _ = _copy_case(conn, config)
    (host_dir / "Sword" / "STL" / "_img_").mkdir()
    (host_dir / "Sword" / "STL" / "_img_" / "sword.jpg").write_bytes(b"our preview")

    plan = _plan(conn, config, host_id, ["Sword"])
    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.deleted == (("Sword", "sword"),)


def test_a_copy_holding_the_hosts_cover_and_the_host_finds_another(conn, config):
    host = {**COPY, "Shield/front.png": _png((0, 90, 200))}
    host_id, _, _, _ = _copy_case(conn, config, host=host)
    library_db.set_pack_cover(conn, host_id, "Sword/Pictures/1.png", "deep_image", "sha")

    _, result = _move(conn, config, host_id, ["Sword"], "Guns")

    assert result.deleted
    assert library_db.get_pack_cover(conn, host_id)["relative_path"] == "Shield/front.png"


def test_moves_and_copies_that_empty_the_host_remove_it_with_its_marks_given_to_both(conn, config):
    host_id, host_dir, holder_id, _ = _copy_case(conn, config)
    user = library_db.add_user(conn, "viewer", role="viewer")
    library_db.add_mark(conn, user, "wishlist", pack_id=host_id)

    plan, result = _move(conn, config, host_id, ["Sword", "Shield"], "Guns")

    assert plan.host_removed and result.host_removed
    assert [c.folder for c in plan.copies] == ["Sword"] and [m.folder for m in plan.moves] == ["Shield"]
    shield = _pack_at(conn, Path(config.stl_out_path) / "Guns" / "Shield")
    for pack_id in (shield["id"], holder_id):
        assert library_db.pack_marks_for_user(conn, pack_id, user) == (False, True)
    assert not host_dir.exists()


# --- a copy the share will not let go of whole ---
#
# copies.remove_folder's ("failed", ...) branch, which the Duplicates
# page's copies and pairs reach as well (tests/unit/test_duplicates.py,
# tests/unit/test_duplicate_pairs.py): the proof passed, the log said the
# folder was going, and one file of it would not.


def refuse_unlink_of(monkeypatch, basename: str) -> None:
    """The share refusing to delete one file, as it refuses a user it will
    not let delete it. shutil.rmtree unlinks by name beside a dir_fd on
    Linux, so the file is known by its name alone."""
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(os.fsdecode(path)) == basename:
            raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)


def _files_in(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())


def _indexed_paths(conn, pack_id) -> list[str]:
    return sorted(
        row[0] for row in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))
    )


HALF = {**COPY, "Sword/STL/hilt.stl": SOLID + b" hilt"}
HALF_HOLDER = {**HOLDER, "sword/STL/hilt.stl": SOLID + b" hilt"}


def test_a_copy_whose_one_file_cannot_go_is_half_deleted_and_the_rows_say_what_is_left(
    conn, config, monkeypatch, caplog
):
    """What went is gone from the rows and what stayed is still known,
    the same model with its thumbnail, since the pack is read again; the
    log says before and after; the pack holding the files is untouched."""
    host_id, host_dir, holder_id, holder_dir = _copy_case(conn, config, host=HALF, holder=HALF_HOLDER)
    models = _models(conn, host_id)
    for model_id in models.values():
        library_db.record_thumbnail(conn, model_id, b"png")
    holder_files = _files_in(holder_dir)
    plan = _plan(conn, config, host_id, ["Sword"])
    assert [(c.folder, c.files) for c in plan.copies] == [("Sword", 3)]
    refuse_unlink_of(monkeypatch, "sword.stl")

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert result.deleted == () and not result.complete
    ((folder, why),) = result.failed
    assert folder == "Sword" and why.startswith("could not be deleted: STL/sword.stl: permission denied")
    assert _files_in(host_dir) == ["Shield/shield.stl", "Sword/STL/sword.stl"]
    assert _models(conn, host_id) == {key: models[key] for key in ("Shield/shield.stl", "Sword/STL/sword.stl")}
    assert _indexed_paths(conn, host_id) == ["Shield/shield.stl", "Sword/STL/sword.stl"]
    assert library_db.get_thumbnail_data(conn, models["Sword/STL/sword.stl"]) == b"png"
    assert library_db.get_thumbnail_data(conn, models["Sword/STL/hilt.stl"]) is None
    assert library_db.count_orphaned_images(conn) == 0
    assert _files_in(holder_dir) == holder_files
    assert set(_models(conn, holder_id)) == {"sword/STL/sword.stl", "sword/STL/hilt.stl"}
    lines = [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"]
    assert len(lines) == 5
    assert lines[0].startswith("owner is deleting the folder “Sword” of the pack “Props”")
    assert "owner is deleting Sword/STL/sword.stl from Props" in lines[1:4]
    assert lines[4].startswith("owner could not delete the folder “Sword” of the pack “Props”")
    assert lines[4].endswith(why.removeprefix("could not be deleted: "))


def test_a_host_whose_copy_could_not_all_go_is_not_removed(conn, config, monkeypatch):
    """Its other folder moved, the plan said the host would be left with
    nothing; it holds what the share kept, so it stays."""
    host_id, host_dir, _, _ = _copy_case(conn, config, host=HALF, holder=HALF_HOLDER)
    plan = _plan(conn, config, host_id, ["Sword", "Shield"])
    assert plan.host_removed
    refuse_unlink_of(monkeypatch, "sword.stl")

    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")

    assert [folder for folder, _ in result.moved] == ["Shield"]
    assert [folder for folder, _ in result.failed] == ["Sword"] and not result.host_removed
    assert library_db.get_pack(conn, host_id) is not None
    assert _files_in(host_dir) == ["Sword/STL/sword.stl"]
    assert set(_models(conn, host_id)) == {"Sword/STL/sword.stl"}
