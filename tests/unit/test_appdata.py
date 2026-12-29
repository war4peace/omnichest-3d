"""Appdata retention: run files, and one folder an earlier design left
behind."""

from __future__ import annotations

import json

import pytest

from omnichest3d.appdata import (
    RUN_FILES_KEPT,
    prune_run_files,
    remove_retired_thumbnail_folder,
    tidy_appdata,
)
from omnichest3d.config import Config
from omnichest3d.execution.run_state import pointer_path


def _run_pair(config_path, run_id: str, status: str = "completed") -> None:
    runs = config_path / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / f"{run_id}.meta.json").write_text(json.dumps({"run_id": run_id, "status": status}))
    (runs / f"{run_id}.journal.jsonl").write_text('{"event": "unit_started"}\n')


def _ids(n: int) -> list[str]:
    """Real-shaped ids, because the retention order is the name order."""
    return [f"run-202608{day:02d}T120000Z-{day:08x}" for day in range(1, n + 1)]


def _point_at(config_path, run_id: str) -> None:
    pointer_path(config_path).write_text(json.dumps({"run_id": run_id}))


def test_nothing_to_prune_when_there_are_few_runs(tmp_path):
    for run_id in _ids(3):
        _run_pair(tmp_path, run_id)

    assert prune_run_files(tmp_path) == 0
    assert len(list((tmp_path / "runs").glob("*"))) == 6


def test_a_missing_runs_directory_is_not_an_error(tmp_path):
    """A fresh install has never run anything."""
    assert prune_run_files(tmp_path) == 0


def test_only_the_newest_pairs_survive(tmp_path):
    run_ids = _ids(RUN_FILES_KEPT + 4)
    for run_id in run_ids:
        _run_pair(tmp_path, run_id)

    removed = prune_run_files(tmp_path)

    assert removed == 8  # four runs, two files each
    left = sorted(p.name for p in (tmp_path / "runs").glob("*.meta.json"))
    assert left == sorted(f"{r}.meta.json" for r in run_ids[4:])


def test_the_pointers_run_is_kept_however_old_it_is(tmp_path):
    """It is the run `undo` acts on and the one that decides whether the
    next Run is refused. Deleting it turns a resolvable pending run into
    a pointer at nothing."""
    run_ids = _ids(RUN_FILES_KEPT + 4)
    for run_id in run_ids:
        _run_pair(tmp_path, run_id)
    _point_at(tmp_path, run_ids[0])

    prune_run_files(tmp_path)

    assert (tmp_path / "runs" / f"{run_ids[0]}.meta.json").is_file()
    assert (tmp_path / "runs" / f"{run_ids[0]}.journal.jsonl").is_file()
    assert not (tmp_path / "runs" / f"{run_ids[1]}.meta.json").exists()


def test_the_pointer_file_itself_is_never_a_candidate(tmp_path):
    for run_id in _ids(RUN_FILES_KEPT + 2):
        _run_pair(tmp_path, run_id)
    _point_at(tmp_path, "run-20260801T120000Z-00000001")

    prune_run_files(tmp_path)

    assert pointer_path(tmp_path).is_file()


def test_retention_is_by_run_id_not_by_mtime(tmp_path):
    """A meta file is rewritten when its run finishes and again if it is
    undone, so mtime orders runs by when they were last touched - and an
    undo would promote a year-old run over yesterday's."""
    run_ids = _ids(RUN_FILES_KEPT + 1)
    for run_id in run_ids:
        _run_pair(tmp_path, run_id)
    # The oldest run is undone today: newest mtime, still the oldest run.
    (tmp_path / "runs" / f"{run_ids[0]}.meta.json").write_text(json.dumps({"status": "undone"}))

    prune_run_files(tmp_path)

    assert not (tmp_path / "runs" / f"{run_ids[0]}.meta.json").exists()


def test_a_journal_with_no_meta_file_is_left_alone(tmp_path):
    """Nothing writes that combination, and guessing at the intent of a
    file this did not create is how a cleanup becomes a bug report."""
    for run_id in _ids(RUN_FILES_KEPT + 2):
        _run_pair(tmp_path, run_id)
    stray = tmp_path / "runs" / "run-19700101T000000Z-deadbeef.journal.jsonl"
    stray.write_text("{}\n")

    prune_run_files(tmp_path)

    assert stray.is_file()


def test_the_retired_thumbnail_folder_goes(tmp_path):
    folder = tmp_path / "thumbnails"
    folder.mkdir()
    for model_id in (1, 2, 30):
        (folder / f"{model_id}.png").write_bytes(b"\x89PNG")

    assert remove_retired_thumbnail_folder(tmp_path) is True
    assert not folder.exists()


def test_no_thumbnail_folder_is_not_an_error(tmp_path):
    assert remove_retired_thumbnail_folder(tmp_path) is False


@pytest.mark.parametrize(
    "name,write",
    [
        ("notes.txt", lambda p: p.write_text("mine")),
        ("cover.png", lambda p: p.write_bytes(b"\x89PNG")),
        ("12.jpg", lambda p: p.write_bytes(b"\xff\xd8")),
    ],
)
def test_an_unrecognised_thumbnail_folder_is_left_exactly_where_it_is(tmp_path, name, write):
    """"Delete a directory under appdata" is not a power this should have
    in general - only the one artifact it can positively identify."""
    folder = tmp_path / "thumbnails"
    folder.mkdir()
    (folder / "1.png").write_bytes(b"\x89PNG")
    write(folder / name)

    assert remove_retired_thumbnail_folder(tmp_path) is False
    assert (folder / name).exists()
    assert (folder / "1.png").exists()


def test_a_subdirectory_makes_it_refuse_too(tmp_path):
    folder = tmp_path / "thumbnails"
    (folder / "someone-elses").mkdir(parents=True)

    assert remove_retired_thumbnail_folder(tmp_path) is False
    assert folder.is_dir()


def test_the_tidy_does_both_and_survives_anything(tmp_path, monkeypatch):
    for run_id in _ids(RUN_FILES_KEPT + 1):
        _run_pair(tmp_path, run_id)
    (tmp_path / "thumbnails").mkdir()
    (tmp_path / "thumbnails" / "7.png").write_bytes(b"\x89PNG")
    config = Config(
        stl_dl_path=tmp_path / "dl",
        stl_tmp_path=tmp_path / "tmp",
        stl_out_path=tmp_path / "out",
        config_path=tmp_path,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )

    tidy_appdata(config)

    assert not (tmp_path / "thumbnails").exists()
    assert len(list((tmp_path / "runs").glob("*.meta.json"))) == RUN_FILES_KEPT

    # And a startup tidy must never be able to stop the server starting.
    from omnichest3d import appdata

    monkeypatch.setattr(appdata, "prune_run_files", lambda *_a, **_k: (_ for _ in ()).throw(OSError("boom")))
    tidy_appdata(config)


# --- the database copies ---

import logging  # noqa: E402
import os  # noqa: E402
import sqlite3  # noqa: E402
from collections import namedtuple  # noqa: E402

from omnichest3d import appdata, library_db, settings  # noqa: E402
from omnichest3d.appdata import (  # noqa: E402
    BACKUPS_FOLDER,
    data_disk,
    database_copies,
    prune_database_copies,
    room_for_a_job,
)

DAY = 86_400
#: Now, to the day: a copy taken today is newer than these, as it is in
#: life.
NOW = int(__import__("time").time()) // DAY * DAY


def _database(
    path,
    *,
    mtime_days: int,
    stamped_days: int | None = None,
    size: int = 0,
    made_by: str | None = "daily",
    database_id: str | None = None,
) -> None:
    """A copy as the tool or a person leaves one: an SQLite file, aged
    `mtime_days` days, stamped as `backup_to` stamps one when told when,
    and saying how it was made as `database_copies.make_copy` writes it -
    daily unless told otherwise, the one kind the prune counts; None for
    one that does not say, as `db backup`'s. `database_id` is the
    database it is a copy of (library_db.DATABASE_ID); None for one made
    before copies said."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        if made_by is not None:
            conn.execute("INSERT INTO meta VALUES ('copy_made_by', ?)", (made_by,))
        if database_id is not None:
            conn.execute("INSERT INTO meta VALUES (?, ?)", (library_db.DATABASE_ID, database_id))
        if stamped_days is not None:
            from datetime import datetime, timezone

            taken = datetime.fromtimestamp(NOW - stamped_days * DAY, timezone.utc).isoformat()
            conn.execute("INSERT INTO meta VALUES ('backup_taken_at', ?)", (taken,))
        if size:
            conn.execute("CREATE TABLE filler (b BLOB)")
            conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (size,))
    conn.close()
    when = NOW - mtime_days * DAY
    os.utime(path, (when, when))


def _names(config_path) -> list[str]:
    return sorted(p.name for p in (config_path / BACKUPS_FOLDER).iterdir())


def test_only_the_newest_database_copies_are_kept(tmp_path, caplog):
    """Newest by the moment `backup_to` stamped in a copy, else by its
    file's time: a copy touched since keeps its age. A folder holding a
    pair, as the earliest copies were taken, is one copy and goes whole;
    a copy's `-wal` and `-shm` go with it."""
    backups = tmp_path / BACKUPS_FOLDER
    _database(backups / "pre-today.db", mtime_days=0)
    _database(backups / "pre-touched.db", mtime_days=0, stamped_days=9)  # copied a week ago
    _database(backups / "pre-yesterday.db", mtime_days=1, stamped_days=1)
    _database(backups / "pre-two-days", mtime_days=2)
    _database(backups / "pre-schema25/omnichest3d.db", mtime_days=5)
    _database(backups / "pre-schema25/thumbnails.db", mtime_days=5)
    _database(backups / "pre-old.db", mtime_days=7)
    (backups / "pre-old.db-wal").write_bytes(b"")
    (backups / "pre-old.db-shm").write_bytes(b"\0" * 32768)

    copies, others = database_copies(backups)

    assert [copy.path.name for copy in copies] == [
        "pre-today.db", "pre-yesterday.db", "pre-two-days", "pre-schema25", "pre-old.db", "pre-touched.db"
    ]
    assert others == []
    assert {p.name for p in copies[4].files} == {"pre-old.db", "pre-old.db-wal", "pre-old.db-shm"}

    with caplog.at_level(logging.INFO, logger="omnichest3d"):
        pruned = prune_database_copies(backups, 3)

    assert _names(tmp_path) == ["pre-today.db", "pre-two-days", "pre-yesterday.db"]
    assert [copy.path.name for copy in pruned.removed] == ["pre-schema25", "pre-old.db", "pre-touched.db"]
    assert pruned.kept == 3 and pruned.removed_bytes > 0
    said = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("removed 3 database backup(s)") and m.endswith("kept the newest 3 daily") for m in said)
    # Each through the deletions log: the pair's folder and the copy's
    # sidecars named file by file.
    deleted = [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"]
    assert any(
        m.startswith(f"Daily backups kept is deleting the database backup {backups / 'pre-schema25'} (daily, ")
        and m.endswith(": only the newest 3 daily backups are kept")
        for m in deleted
    )
    for named in ("pre-schema25/omnichest3d.db", "pre-schema25/thumbnails.db", "pre-old.db-wal", "pre-old.db-shm"):
        assert f"Daily backups kept is deleting {named} from {BACKUPS_FOLDER}" in deleted
    after = f"Daily backups kept deleted the database backup {backups / 'pre-old.db'} ("
    assert any(m.startswith(after) for m in deleted)
    assert f"Daily backups kept deleted the folder pre-schema25 from {backups}, left empty" in deleted


def test_only_the_daily_copies_count_and_only_they_go(tmp_path, caplog):
    """The copy *Before a restore*, the only way back from a restore
    gone wrong, went with the third daily copy after it, and two copies
    made by hand before a migration went two and three days on. A copy
    made by hand, before a restore or imported, and one that does not
    say how it was made, stays until an admin deletes it."""
    backups = tmp_path / BACKUPS_FOLDER
    _database(backups / "before-restore.db", mtime_days=9, made_by="before-restore")
    _database(backups / "by-hand.db", mtime_days=8, made_by="by-hand")
    _database(backups / "imported/omnichest3d.db", mtime_days=7, made_by="imported")
    _database(backups / "pre-schema79-20261128.db", mtime_days=6, made_by=None)
    for days in (4, 3, 2, 1):
        _database(backups / f"daily-{days}.db", mtime_days=days)

    with caplog.at_level(logging.INFO, logger="omnichest3d"):
        pruned = prune_database_copies(backups, 3)

    assert [copy.path.name for copy in pruned.removed] == ["daily-4.db"]
    assert pruned.kept == 3
    assert _names(tmp_path) == [
        "before-restore.db", "by-hand.db", "daily-1.db", "daily-2.db", "daily-3.db", "imported",
        "pre-schema79-20261128.db",
    ]
    said = [r.getMessage() for r in caplog.records]
    assert any(m.endswith(": only the newest 3 daily backups are kept") for m in said)

    # Lowered to one, only daily copies go still.
    prune_database_copies(backups, 1)
    assert _names(tmp_path) == ["before-restore.db", "by-hand.db", "daily-1.db", "imported", "pre-schema79-20261128.db"]


def test_only_this_databases_copies_count_and_only_they_go(tmp_path, caplog):
    """A server set up again, or a second server, pointed at a folder
    holding another's copies counted them against its own number, and
    removed one of the other's on each day it made one. A copy made
    before copies said which database they are of counts, as every copy
    did."""
    backups = tmp_path / BACKUPS_FOLDER
    for days in (9, 8, 7, 6, 5):
        _database(backups / f"theirs-{days}.db", mtime_days=days, database_id="b" * 32)
    _database(backups / "unsaid-4.db", mtime_days=4)
    for days in (3, 2, 1):
        _database(backups / f"ours-{days}.db", mtime_days=days, database_id="a" * 32)

    with caplog.at_level(logging.INFO, logger="omnichest3d"):
        pruned = prune_database_copies(backups, 2, database_id="a" * 32)

    assert [copy.path.name for copy in pruned.removed] == ["ours-3.db", "unsaid-4.db"]
    assert pruned.kept == 2
    assert _names(tmp_path) == ["ours-1.db", "ours-2.db"] + [f"theirs-{days}.db" for days in (5, 6, 7, 8, 9)]
    said = [r.getMessage() for r in caplog.records]
    left = f"{backups} holds 5 backup(s) of another database, left as they are: theirs-5.db, "
    assert any(m.startswith(left) for m in said)

    # The other database's server, in its turn, prunes its own alone.
    pruned = prune_database_copies(backups, 2, database_id="b" * 32)
    assert [copy.path.name for copy in pruned.removed] == ["theirs-7.db", "theirs-8.db", "theirs-9.db"]
    assert _names(tmp_path) == ["ours-1.db", "ours-2.db", "theirs-5.db", "theirs-6.db"]


def test_the_startup_tidy_prunes_only_this_databases_copies(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    ours = library_db.get_meta(conn, library_db.DATABASE_ID)
    conn.close()
    assert ours is not None and len(ours) == 32
    for days in range(5):
        _database(tmp_path / BACKUPS_FOLDER / f"ours-{days}.db", mtime_days=days, database_id=ours)
        _database(tmp_path / BACKUPS_FOLDER / f"theirs-{days}.db", mtime_days=days, database_id="b" * 32)

    tidy_appdata(_config(tmp_path))  # the default, 3

    assert _names(tmp_path) == ["ours-0.db", "ours-1.db", "ours-2.db"] + [f"theirs-{days}.db" for days in range(5)]


def test_what_is_not_a_database_copy_is_left_in_backups(tmp_path, caplog):
    backups = tmp_path / BACKUPS_FOLDER
    for days in range(3):
        _database(backups / f"copy-{days}.db", mtime_days=days)
    (backups / "notes.txt").write_text("what each backup was for")
    _database(backups / "with-notes/omnichest3d.db", mtime_days=9)
    (backups / "with-notes/why.txt").write_text("before the big migration")
    (backups / "empty").mkdir()
    (backups / "nested/inner").mkdir(parents=True)
    _database(backups / "nested/inner/omnichest3d.db", mtime_days=9)
    (backups / "stray.db-wal").write_bytes(b"")
    _database(tmp_path / "elsewhere.db", mtime_days=9)
    (backups / "link.db").symlink_to(tmp_path / "elsewhere.db")

    with caplog.at_level(logging.INFO, logger="omnichest3d.appdata"):
        pruned = prune_database_copies(backups, 1)

    assert [copy.path.name for copy in pruned.removed] == ["copy-1.db", "copy-2.db"]
    left = ["empty", "link.db", "nested", "notes.txt", "stray.db-wal", "with-notes"]
    assert pruned.not_copies == left
    assert _names(tmp_path) == sorted(["copy-0.db", *left])
    assert (tmp_path / "elsewhere.db").exists() and (backups / "with-notes/omnichest3d.db").exists()
    assert any("6 item(s) that are not database backups" in r.getMessage() for r in caplog.records)


def test_never_fewer_than_one_copy_is_kept_and_none_is_no_error(tmp_path):
    assert prune_database_copies(tmp_path / BACKUPS_FOLDER, 3).removed == []
    _database(tmp_path / BACKUPS_FOLDER / "a.db", mtime_days=1)
    _database(tmp_path / BACKUPS_FOLDER / "b.db", mtime_days=0)

    assert [c.path.name for c in prune_database_copies(tmp_path / BACKUPS_FOLDER, 0).removed] == ["a.db"]
    assert _names(tmp_path) == ["b.db"]


def test_the_copy_just_written_is_never_the_one_removed(tmp_path):
    """A clock set wrong - when the older copies were taken, or now - must
    not make the backup just taken look the oldest."""
    backups = tmp_path / BACKUPS_FOLDER
    _database(backups / "from-the-future-a.db", mtime_days=-10)
    _database(backups / "from-the-future-b.db", mtime_days=-11)
    _database(backups / "just-taken.db", mtime_days=30)

    pruned = prune_database_copies(backups, 2, written=backups / "just-taken.db")

    assert [copy.path.name for copy in pruned.removed] == ["from-the-future-a.db"]
    assert _names(tmp_path) == ["from-the-future-b.db", "just-taken.db"]


@pytest.mark.parametrize("text", ["0", "101", "2.5", "three", ""])
def test_the_number_kept_is_a_whole_number_from_1_to_100(text):
    with pytest.raises(settings.SettingRefused, match="Type a whole number from 1 to 100."):
        settings.parse_copies(text)


def _config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "dl",
        stl_tmp_path=tmp_path / "tmp",
        stl_out_path=tmp_path / "out",
        config_path=tmp_path,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def test_the_startup_tidy_keeps_as_many_as_settings_says(tmp_path):
    for days in range(5):
        _database(tmp_path / BACKUPS_FOLDER / f"copy-{days}.db", mtime_days=days)
    tidy_appdata(_config(tmp_path))  # no database yet: the default, 3
    assert _names(tmp_path) == ["copy-0.db", "copy-1.db", "copy-2.db"]

    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    settings.save(conn, settings.DATABASE_COPIES_KEPT, "2", user_id=None)
    conn.close()
    tidy_appdata(_config(tmp_path))

    assert _names(tmp_path) == ["copy-0.db", "copy-1.db"]


# --- the disk the databases live on ---

Usage = namedtuple("Usage", "total used free")


def _disk(monkeypatch, free_gb: float) -> None:
    monkeypatch.setattr(appdata.shutil, "disk_usage", lambda _path: Usage(100 * 10**9, 0, int(free_gb * 1e9)))


def test_the_floor_is_the_databases_size_and_never_under_two_gb(tmp_path, monkeypatch, roomy_data_disk):
    """Room for the two databases once more, so a migration or a backup
    fits, and at least 2 GB."""
    monkeypatch.setattr(appdata, "DATA_FLOOR_MIN_BYTES", roomy_data_disk)
    assert roomy_data_disk == 2 * 10**9
    _disk(monkeypatch, 1.5)
    assert data_disk(tmp_path).floor == 2 * 10**9
    assert room_for_a_job(tmp_path) == (
        "Only 1.5 GB is free where the database lives, and a job needs 2.0 GB there to start: "
        "free some space there first."
    )
    with open(tmp_path / "omnichest3d.db", "wb") as fh:
        fh.truncate(2_500_000_000)  # sparse: the size, not the bytes
    with open(tmp_path / "thumbnails.db-wal", "wb") as fh:
        fh.truncate(500_000_000)
    _disk(monkeypatch, 2.9)

    assert data_disk(tmp_path).floor == 3_000_000_000
    assert "a job needs 3.0 GB there" in room_for_a_job(tmp_path)
    _disk(monkeypatch, 3.0)
    assert room_for_a_job(tmp_path) is None


def test_a_disk_that_cannot_be_read_refuses_nothing(tmp_path, monkeypatch):
    def unreadable(_path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(appdata.shutil, "disk_usage", unreadable)

    assert room_for_a_job(tmp_path) is None


def test_startup_says_when_the_disk_is_under_its_floor(tmp_path, monkeypatch, roomy_data_disk, caplog):
    monkeypatch.setattr(appdata, "DATA_FLOOR_MIN_BYTES", roomy_data_disk)
    _disk(monkeypatch, 1.2)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.appdata"):
        tidy_appdata(_config(tmp_path))

    assert [r.getMessage() for r in caplog.records] == [
        f"only 1.2 GB is free where the database lives ({tmp_path}): no job starts until 2.0 GB is"
    ]
