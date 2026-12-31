import contextlib
import dataclasses
import hashlib
import io
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image as PILImage

from omnichest3d import library_db
from omnichest3d.library_db import common as common_module
from omnichest3d.library_db import search as search_module
from omnichest3d.execution.pack_scan import PackScan, scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.search_query import glob_to_like
from omnichest3d.webui.app import create_app
from fastapi.testclient import TestClient
from tests.unit.test_library_walks import _config as _library_config


def _conn(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    return conn


def _unit_record(
    tmp_path, name="pack", unit_id="unit-1", source_hash=None, dest_manifest_hash=None
) -> UnitRecord:
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    return UnitRecord(
        unit_id=unit_id,
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/pack.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
        source_hash=source_hash,
        dest_manifest_hash=dest_manifest_hash,
    )


def test_initialize_schema_is_idempotent(tmp_path):
    conn = _conn(tmp_path)
    library_db.initialize_schema(conn)  # second call must not error
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION


def test_a_database_one_version_behind_gains_the_foreign_key_indexes(tmp_path):
    """Schema 27 is a pure addition: replaying the script onto a 26
    creates the four indexes, with nothing else to migrate."""
    conn = _conn(tmp_path)
    for index in ("idx_user_marks_model_id", "idx_models_printer_id", "idx_pack_tags_tag_id", "idx_sessions_user_id"):
        conn.execute(f"DROP INDEX {index}")
    conn.execute("PRAGMA user_version = 26")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 27
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_user_marks_model_id", "idx_models_printer_id", "idx_pack_tags_tag_id", "idx_sessions_user_id"} <= names


def test_schema_36_gives_every_open_session_a_sort_of_its_own(tmp_path):
    """The pack list's sort moved from memory to the session row. A
    session open across the upgrade keeps working, in the default order
    until it chooses one."""
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    conn.execute("ALTER TABLE sessions DROP COLUMN sort")
    conn.execute("ALTER TABLE sessions RENAME COLUMN token_hash TO token")  # as it was before schema 83
    conn.execute("PRAGMA user_version = 35")
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES ('t', ?, '2026-09-24', '2099-01-01')",
        (user_id,),
    )
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 36
    session = library_db.get_session_with_user(conn, "t")
    assert session is not None and session["sort"] is None
    library_db.set_session_sort(conn, session["token_hash"], "-name")
    assert library_db.get_session_with_user(conn, "t")["sort"] == "-name"


def test_schema_38_gives_every_account_the_grid_until_it_chooses(tmp_path):
    """The pack list's layout is the account's. An account from before it draws
    the grid, as it always has."""
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    conn.execute("ALTER TABLE users DROP COLUMN pack_view")
    conn.execute("PRAGMA user_version = 37")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 38
    assert conn.execute("SELECT pack_view FROM users WHERE id = ?", (user_id,)).fetchone()[0] is None
    library_db.set_pack_view(conn, user_id, "list")
    assert conn.execute("SELECT pack_view FROM users WHERE id = ?", (user_id,)).fetchone()[0] == "list"
    with pytest.raises(ValueError):
        library_db.set_pack_view(conn, user_id, "tiles")
    # And the column refuses it too, for a writer that is not set_pack_view.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE users SET pack_view = 'tiles' WHERE id = ?", (user_id,))


def test_initialize_schema_recovers_from_stuck_intermediate_version(tmp_path):
    """Regression test for a real bug: a db that already has password_hash
    (e.g. from an earlier partial run) but whose user_version got left
    below _SCHEMA_VERSION for any reason must not crash replaying the
    ALTER TABLE - it must just pick up whatever's still missing (here,
    the version-4 indexes) and reach _SCHEMA_VERSION."""
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    conn.execute(f"PRAGMA user_version = {library_db._SCHEMA_VERSION - 1}")

    library_db.initialize_schema(conn)  # must not raise "duplicate column name"

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    columns = [row[1] for row in conn.execute("PRAGMA table_info(users)")]
    assert columns.count("password_hash") == 1


def test_record_accepted_unit_inserts_pack_and_model_rows(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    dest = tmp_path / "stl_out" / "pack"
    (dest / "model.stl").write_bytes(b"solid")
    (dest / "README.txt").write_bytes(b"hi")
    sub = dest / "sub"
    sub.mkdir()
    (sub / "part.3mf").write_bytes(b"3mf-bytes")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT * FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["unit_id"] == "unit-1"
    assert pack["display_name"] == "pack"
    assert pack["marketing_strings_db_version"] == 1
    assert pack["run_id"] == "run-1"
    assert pack["print_technology"] is None

    models = library_db.list_models(conn, pack_id)
    relative_paths = sorted(m["relative_path"] for m in models)
    assert relative_paths == ["model.stl", "sub/part.3mf"]


# packs.display_name is the pack FOLDER's name, for both writers.
#
# It used to be unit_record.display_name here - the IntakeUnit's raw,
# pre-sanitization source name - while the folder beside it came from
# planning/destination.py's whole strip chain. They never agreed: 26 of
# 246 real rows were wrong, the WebUI showed
# "ShelterSlide+Under-Desk+Laptop+Bracket" for a folder called
# "ShelterSlide Under Desk Laptop Bracket", searching "under desk"
# returned nothing, and the pack downloaded under the wrong name.


def test_record_accepted_unit_names_the_pack_after_its_folder(tmp_path):
    """The raw source name and the destination folder differ here on
    purpose - that is the whole bug. The row must carry the folder's."""
    conn = _conn(tmp_path)
    dest = tmp_path / "stl_out" / "Bendy USB"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid")
    record = UnitRecord(
        unit_id="unit-1",
        display_name="Bendy+USB_stls",  # what discovery saw in stl_dl
        kind="single_archive",
        sources=["/stl_dl/Bendy+USB_stls.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))

    pack = conn.execute("SELECT * FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["display_name"] == "Bendy USB"
    # The raw name is not lost - it is where it belongs, on the sources.
    assert "Bendy+USB_stls.zip" in pack["source_names"]


def test_both_writers_of_packs_name_a_pack_the_same_way(tmp_path):
    """record_accepted_unit and adopt_pack are the only two writers of
    packs.display_name (library_db's own module docstring says so), and
    a column with two writers that disagree is exactly the drift
    execution/pack_scan.py exists to prevent for model enumeration.

    Written as one test over both so a future third writer has an
    obvious place to be added."""
    conn = _conn(tmp_path)

    recorded = tmp_path / "stl_out" / "_UNSORTED" / "Recorded Pack"
    recorded.mkdir(parents=True)
    (recorded / "model.stl").write_bytes(b"solid")
    library_db.record_accepted_unit(
        conn,
        "run-1",
        UnitRecord(
            unit_id="unit-1",
            display_name="Recorded+Pack_stls",
            kind="single_archive",
            sources=["/stl_dl/Recorded+Pack_stls.zip"],
            destination_path=str(recorded),
            outcome="extracted",
            marketing_strings_db_version=1,
        ),
        scan_pack(recorded),
    )

    adopted = tmp_path / "stl_out" / "_UNSORTED" / "Adopted Pack"
    adopted.mkdir(parents=True)
    (adopted / "model.stl").write_bytes(b"solid")
    library_db.adopt_pack(
        conn,
        unit_id="adopted-1",
        display_name=adopted.name,
        stl_out_path=str(adopted),
        run_id="run-1",
        accepted_at="2026-08-29T00:00:00+00:00",
        print_technology=None,
        dest_manifest_hash=None,
        model_rows=(("model.stl", "stl", 5),),
    )

    rows = conn.execute("SELECT display_name, stl_out_path FROM packs").fetchall()
    assert len(rows) == 2
    for row in rows:
        assert row["display_name"] == Path(row["stl_out_path"]).name


def test_a_recorded_pack_is_searchable_by_the_name_on_disk(tmp_path):
    """The symptom a user would notice: "under desk" and "kitchen sink
    caddy" must not return zero hits for packs that are right there."""
    conn = _conn(tmp_path)
    dest = tmp_path / "stl_out" / "ShelterSlide Under Desk Laptop Bracket"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid")
    library_db.record_accepted_unit(
        conn,
        "run-1",
        UnitRecord(
            unit_id="unit-1",
            display_name="ShelterSlide+Under-Desk+Laptop+Bracket",
            kind="single_archive",
            sources=["/stl_dl/x.zip"],
            destination_path=str(dest),
            outcome="extracted",
            marketing_strings_db_version=1,
        ),
        scan_pack(dest),
    )

    rows, total = library_db.search_packs(conn, any_terms=["%under desk%"])

    assert total == 1
    assert rows[0]["display_name"] == "ShelterSlide Under Desk Laptop Bracket"


def test_initialize_schema_adds_source_and_dest_hash_columns(tmp_path):
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    conn.execute("PRAGMA user_version = 5")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    columns = {row[1] for row in conn.execute("PRAGMA table_info(packs)")}
    assert {"source_hash", "dest_manifest_hash"} <= columns


def test_initialize_schema_adds_source_hash_index(tmp_path):
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    conn.execute("PRAGMA user_version = 6")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(packs)")}
    assert "idx_packs_source_hash" in indexes


def test_record_accepted_unit_round_trips_source_and_dest_hash(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, source_hash="abc123", dest_manifest_hash="def456")
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT * FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["source_hash"] == "abc123"
    assert pack["dest_manifest_hash"] == "def456"


def test_record_accepted_unit_defaults_hash_columns_to_null(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)  # source_hash/dest_manifest_hash left as their None default
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT * FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["source_hash"] is None
    assert pack["dest_manifest_hash"] is None


def test_find_pack_by_source_hash(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, source_hash="abc123")
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    row = library_db.find_pack_by_source_hash(conn, "abc123")
    assert row["display_name"] == "pack"
    assert row["stl_out_path"] == record.destination_path

    assert library_db.find_pack_by_source_hash(conn, "does-not-exist") is None


def test_find_pack_by_unit_id(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    row = library_db.find_pack_by_unit_id(conn, "unit-1")
    assert row["id"] == pack_id

    assert library_db.find_pack_by_unit_id(conn, "does-not-exist") is None


# `packs` is UNIQUE on BOTH unit_id and stl_out_path.
# record_accepted_unit used to swallow a violation of either with INSERT
# OR IGNORE and then recover pack_id by re-SELECTing on unit_id - which
# hands back a DIFFERENT pack's id and files the new content's models
# under it. The caller cannot tell that from success, so
# execution/runner.py went on to delete the source archive. Both shapes
# raise now, exactly as adopt_pack's pair below already did.
def test_a_unit_id_an_earlier_runs_pack_holds_does_not_refuse_a_new_pack(tmp_path):
    """A unit_id is the sha1 of a download's file names, so two downloads
    of one name share it. Each becomes a pack of its own, and each run
    finds the one it made."""
    conn = _conn(tmp_path)
    made = {}
    for run_id, name in (("run-1", "first"), ("run-2", "second"), ("run-3", "third")):
        record = _unit_record(tmp_path, name=name, unit_id="same-unit")
        (tmp_path / "stl_out" / name / f"{name}.stl").write_bytes(b"x")
        made[run_id] = library_db.record_accepted_unit(
            conn, run_id, record, scan_pack(Path(record.destination_path))
        )

    assert len(set(made.values())) == 3
    for run_id, pack_id in made.items():
        assert library_db.find_pack_a_run_made(conn, run_id, "same-unit")["id"] == pack_id
    assert library_db.find_pack_a_run_made(conn, "run-4", "same-unit") is None
    assert library_db.find_pack_a_run_made(conn, "run-1", "another-unit") is None
    for name, pack_id in zip(("first", "second", "third"), made.values(), strict=True):
        assert [m["relative_path"] for m in library_db.list_models(conn, pack_id)] == [f"{name}.stl"]


def test_record_accepted_unit_rejects_a_unit_its_run_recorded_before(tmp_path):
    conn = _conn(tmp_path)
    first = _unit_record(tmp_path, name="first", unit_id="same-unit")
    (tmp_path / "stl_out" / "first" / "model.stl").write_bytes(b"x")
    first_id = library_db.record_accepted_unit(conn, "run-1", first, scan_pack(Path(first.destination_path)))

    second = _unit_record(tmp_path, name="second", unit_id="same-unit")
    (tmp_path / "stl_out" / "second" / "other.stl").write_bytes(b"y")

    with pytest.raises(library_db.PackConflictError) as excinfo:
        library_db.record_accepted_unit(conn, "run-1", second, scan_pack(Path(second.destination_path)))

    # Names the pack already holding the unit_id, and where it lives.
    assert "already recorded as 'first'" in str(excinfo.value)
    assert str(tmp_path / "stl_out" / "first") in str(excinfo.value)
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1
    # The rollback must take the models with it: an "other.stl" row on
    # the FIRST pack is the exact misfiling this raise exists to stop.
    assert [m["relative_path"] for m in library_db.list_models(conn, first_id)] == ["model.stl"]


def test_record_accepted_unit_rejects_a_duplicate_stl_out_path(tmp_path):
    conn = _conn(tmp_path)
    first = _unit_record(tmp_path, name="pack", unit_id="unit-one")
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    first_id = library_db.record_accepted_unit(conn, "run-1", first, scan_pack(Path(first.destination_path)))

    # Same destination folder, different identity - what a reconcile-
    # adopted pack looks like when a run later lands on the same path.
    second = dataclasses.replace(first, unit_id="unit-two", display_name="different name")

    with pytest.raises(library_db.PackConflictError) as excinfo:
        library_db.record_accepted_unit(conn, "run-1", second, scan_pack(Path(second.destination_path)))

    assert str(tmp_path / "stl_out" / "pack") in str(excinfo.value)
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1
    assert [m["relative_path"] for m in library_db.list_models(conn, first_id)] == ["model.stl"]


def test_connect_uses_wal_and_a_long_busy_timeout(tmp_path):
    """The default is rollback-journal + a 5 s timeout, and the victim
    measured on the real database was never a reader - it was a second
    WRITER (a login writing a session row, a favourite click writing a
    mark) taking `database is locked` while the pipeline held the write
    lock."""
    conn = _conn(tmp_path)

    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    # synchronous stays at the default FULL: NORMAL measured at the same
    # 0.01 ms/commit here, and the commits it can lose on power loss are
    # the ones that authorize deleting a source archive.
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2


def test_wal_mode_persists_to_the_next_connection(tmp_path):
    """journal_mode lives in the file header, so the switch happens once
    and every later connection inherits it - including the ones the
    WebUI opens per request. Asserted because the switch is also the one
    thing that can silently NOT take (a filesystem without working
    shared-memory locking returns the old mode instead of raising)."""
    first = _conn(tmp_path)
    first.close()

    second = library_db.connect(tmp_path)
    try:
        assert second.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        second.close()



def test_the_webui_keeps_a_connection_open_so_no_request_is_the_last(tmp_path):
    """Every request opens its own connection, and with no other open,
    each would be the last as it closes: it would fold the log back,
    flush, and delete both databases' -wal and -shm under an exclusive
    lock that every other opening waits for, and the next request would
    create them again. On a slow disk a server could then answer nothing
    for 10 seconds."""
    config = _library_config(tmp_path)
    side_files = [
        db.with_name(db.name + suffix)
        for db in (library_db.db_path(config.config_path), library_db.images_db_path(config.config_path))
        for suffix in ("-wal", "-shm")
    ]

    with TestClient(create_app(config)):
        request = library_db.connect(config.config_path)  # as get_db opens one
        request.execute("CREATE TABLE probe (x)")
        request.execute("CREATE TABLE images.probe (x)")
        request.executemany("INSERT INTO probe VALUES (?)", [(b"x" * 4096,)] * 50)
        request.executemany("INSERT INTO images.probe VALUES (?)", [(b"x" * 4096,)] * 50)
        request.commit()
        # The kept connection reads nothing, so it holds no snapshot that
        # would keep a fold from reaching the last frame.
        folds = [
            request.execute(f"PRAGMA {schema}.wal_checkpoint(PASSIVE)").fetchone() for schema in ("main", "images")
        ]
        request.close()

        assert [path.name for path in side_files if not path.exists()] == []
        assert [tuple(fold) for fold in folds if fold[0] or fold[1] != fold[2]] == []
    # The kept connection was the last, and took them with it.
    assert [path.name for path in side_files if path.exists()] == []

def _with_one_model(tmp_path, conn) -> tuple[int, int]:
    record = _unit_record(tmp_path)
    (Path(record.destination_path) / "model.stl").write_bytes(b"solid stub")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    (model,) = library_db.list_models(conn, pack_id)
    return pack_id, model["id"]


def _delete_the_pack(conn, pack_id, model_id):
    library_db.delete_pack(conn, pack_id)
    return conn.execute("SELECT COUNT(*) FROM packs WHERE id = ?", (pack_id,)).fetchone()[0] == 0


def _record_a_thumbnail(conn, pack_id, model_id):
    return library_db.record_thumbnail(conn, model_id, b"webp")


@pytest.mark.parametrize("write", [_delete_the_pack, _record_a_thumbnail])
def test_a_write_across_both_files_waits_for_another_writer_rather_than_failing(tmp_path, write):
    """Both of these write thumbnails.db with a statement that only READS
    the main file, then write the main file. Begun the default way, the
    transaction then has to turn its read of main into a write, and
    SQLite gives up at once rather than wait when another connection
    holds main's write lock: `database is locked`, with no busy timeout.
    Another library's import holds it all the time - a delete in library
    1 failed so, half done, during another library's discovery. Begun
    IMMEDIATE, every write lock is taken at the start, where waiting is
    allowed."""
    conn = _conn(tmp_path)
    pack_id, model_id = _with_one_model(tmp_path, conn)
    # The import's connection, writing the main file alone.
    importing = sqlite3.connect(library_db.db_path(tmp_path), isolation_level=None, check_same_thread=False)
    importing.execute("BEGIN IMMEDIATE")
    importing.execute("UPDATE packs SET hidden = hidden")
    commit = threading.Timer(0.3, importing.execute, ("COMMIT",))
    commit.start()
    started = time.monotonic()
    try:
        done = write(conn, pack_id, model_id)
    finally:
        commit.join()
        importing.close()

    assert done
    assert time.monotonic() - started >= 0.25


def test_record_accepted_unit_walks_nothing_at_all(tmp_path, monkeypatch):
    """One rule for both halves of this.

    #6 moved the tree walk out of the write transaction: it used to run
    INSIDE it, holding the write lock for one rglob plus an is_file() and
    a stat() per entry, over NFS. Measured across all 246 real packs -
    median 57 ms, worst 4,862 ms, against a 5,000 ms busy timeout - so
    the largest pack sat at 97% of the window and any concurrent write in
    it failed.

    The walk does not happen here at all. The caller
    makes exactly one execution/pack_scan.py walk and passes it in, which
    is a stronger guarantee than "outside the transaction" and is
    assertable directly - a walk that never happens cannot hold a lock,
    and cannot be a second or third walk of a tree either."""
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, name="pack")
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    scan = scan_pack(Path(record.destination_path))

    def refuse(*args, **kwargs):
        raise AssertionError("record_accepted_unit walked the filesystem")

    monkeypatch.setattr(Path, "rglob", refuse)
    monkeypatch.setattr(os, "walk", refuse)

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan)

    assert [m["relative_path"] for m in library_db.list_models(conn, pack_id)] == ["model.stl"]


def test_backup_to_captures_commits_still_sitting_in_the_wal(tmp_path):
    """Under WAL a plain copy of the .db file is no longer a backup:
    recent commits live in the -wal sidecar until a checkpoint. This is
    why `db backup` exists rather than a documentation note alone - the
    project's own appdata already holds a hand-made
    `omnichest3d.db.backup-before-reconcile-*` made with cp."""
    conn = _conn(tmp_path)
    library_db.add_user(conn, "workbench", role="admin")

    naive_copy = tmp_path / "naive.db"
    shutil.copy(library_db.db_path(tmp_path), naive_copy)

    proper = tmp_path / "backup.db"
    library_db.backup_to(conn, proper)

    def user_count(path):
        c = sqlite3.connect(path)
        try:
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        except sqlite3.OperationalError:
            return None  # the copy has no schema at all - see below
        finally:
            c.close()

    assert user_count(proper) == 1
    assert sqlite3.connect(proper).execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    # The naive copy is the point of comparison, taken with the same code
    # at the same moment. It comes back None, not 0: with nothing yet
    # checkpointed, even CREATE TABLE is still in the -wal, so copying
    # the .db alone yields a database with no schema in it whatsoever.
    # That is the failure mode this function exists to prevent, and it is
    # silent - the copy opens fine and looks like a real database.
    assert user_count(naive_copy) is None


def test_fk_cascade_removes_models_when_pack_deleted(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    assert conn.execute("SELECT COUNT(*) FROM models").fetchone()[0] == 1

    with conn:
        conn.execute("DELETE FROM packs WHERE id = ?", (pack_id,))

    assert conn.execute("SELECT COUNT(*) FROM models").fetchone()[0] == 0


def test_resin_signal_from_project_file_extension(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, name="resin-pack", unit_id="unit-resin-ext")
    dest = tmp_path / "stl_out" / "resin-pack"
    (dest / "model.stl").write_bytes(b"x")
    (dest / "project.chitubox").write_bytes(b"binary")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT print_technology FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["print_technology"] == "resin"


def test_resin_signal_from_presupported_model_filename(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, name="dragon", unit_id="unit-resin-name")
    dest = tmp_path / "stl_out" / "dragon"
    (dest / "Dragon_Presupported.stl").write_bytes(b"x")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT print_technology FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["print_technology"] == "resin"


def test_resin_signal_from_the_packs_own_name(tmp_path):
    # Real bug found running against real downloads:
    # "camp_cubs_pre_supported_stl@hehestl.zip" only has the resin
    # signal in the archive's own name/wrapper folder - individual file
    # basenames inside (dog_head.stl, owlbear_head.stl, ...) carry no
    # signal at all, and the wrapper folder itself is dissolved by
    # path-compaction before accept ever runs. Detection must also check
    # the pack's own (already-normalized) folder name.
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, name="camp cubs pre supported stl", unit_id="unit-camp-cubs")
    dest = tmp_path / "stl_out" / "camp cubs pre supported stl"
    (dest / "dog_head.stl").write_bytes(b"x")
    (dest / "owlbear_head.stl").write_bytes(b"y")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT print_technology FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["print_technology"] == "resin"


def test_no_resin_signal_leaves_print_technology_unset(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path, name="plain", unit_id="unit-plain")
    dest = tmp_path / "stl_out" / "plain"
    (dest / "model.stl").write_bytes(b"x")
    (dest / "readme.txt").write_bytes(b"nothing special")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    pack = conn.execute("SELECT print_technology FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["print_technology"] is None


def test_record_thumbnail_is_idempotent(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    library_db.record_thumbnail(conn, model_id, b"fake-png-bytes")
    library_db.record_thumbnail(conn, model_id, b"fake-png-bytes")  # INSERT OR IGNORE, not an error

    rows = conn.execute("SELECT * FROM thumbnails WHERE model_id = ?", (model_id,)).fetchall()
    assert len(rows) == 1


def test_add_user_enforces_unique_display_name(tmp_path):
    conn = _conn(tmp_path)
    library_db.add_user(conn, "Alice")
    with pytest.raises(sqlite3.IntegrityError):
        library_db.add_user(conn, "Alice")


def test_add_user_enforces_unique_display_name_ignoring_case(tmp_path):
    conn = _conn(tmp_path)
    library_db.add_user(conn, "Admin")
    with pytest.raises(sqlite3.IntegrityError):
        library_db.add_user(conn, "admin")


def test_get_user_by_display_name_ignores_case(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "Admin", role="admin")
    for lookup in ("Admin", "admin", "ADMIN", "aDmIn"):
        row = library_db.get_user_by_display_name(conn, lookup)
        assert row is not None
        assert row["id"] == user_id


def test_schema_migration_makes_existing_db_case_insensitive_and_preserves_sessions(tmp_path):
    """Regression test for a real deployed db: it was created under
    schema version 4 (case-sensitive users.display_name) and already
    has a real user + an active session. Upgrading to version 5 must
    make login case-insensitive WITHOUT losing that user or breaking
    the session's foreign key to it."""
    conn = library_db.connect(tmp_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            display_name TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('admin', 'viewer')),
            created_at TEXT NOT NULL,
            password_hash TEXT
        );
        CREATE TABLE sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        """
    )
    with conn:
        conn.execute(
            "INSERT INTO users (id, display_name, role, created_at, password_hash) "
            "VALUES (1, 'Ana', 'admin', 'x', 'hash')"
        )
        conn.execute("INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES ('tok', 1, 'x', 'y')")
        conn.execute("PRAGMA user_version = 4")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    # The pre-existing user survived the table rebuild with the same id.
    row = library_db.get_user_by_display_name(conn, "ana")
    assert row is not None
    assert row["id"] == 1
    assert row["password_hash"] == "hash"
    # The session's foreign key to that user still resolves correctly.
    session_row = library_db.get_session_with_user(conn, "tok")
    assert session_row is not None
    assert session_row["display_name"] == "Ana"
    # And the new UNIQUE COLLATE NOCASE constraint is actually in effect.
    with pytest.raises(sqlite3.IntegrityError):
        library_db.add_user(conn, "ana")


def test_invalid_role_rejected(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        library_db.add_user(conn, "Bob", role="superadmin")


def test_invalid_print_technology_rejected(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    with pytest.raises(sqlite3.IntegrityError):
        library_db.set_pack_print_technology(conn, pack_id, "steam")


def test_invalid_printed_status_rejected(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    with pytest.raises(sqlite3.IntegrityError):
        library_db.set_model_printed_status(conn, model_id, "maybe")


def test_add_mark_favorite_pack_and_model_without_conflict(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    user_id = library_db.add_user(conn, "Alice")

    library_db.add_mark(conn, user_id, "favorite", pack_id=pack_id)
    library_db.add_mark(conn, user_id, "favorite", model_id=model_id)

    marks = conn.execute("SELECT * FROM user_marks WHERE user_id = ?", (user_id,)).fetchall()
    assert len(marks) == 2


def test_add_mark_same_user_same_pack_twice_is_a_noop(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    user_id = library_db.add_user(conn, "Alice")

    library_db.add_mark(conn, user_id, "favorite", pack_id=pack_id)
    library_db.add_mark(conn, user_id, "favorite", pack_id=pack_id)  # INSERT OR IGNORE, not an error

    marks = conn.execute("SELECT * FROM user_marks WHERE user_id = ?", (user_id,)).fetchall()
    assert len(marks) == 1


def test_two_users_can_each_favorite_the_same_pack(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    alice_id = library_db.add_user(conn, "Alice")
    bob_id = library_db.add_user(conn, "Bob")

    library_db.add_mark(conn, alice_id, "wishlist", pack_id=pack_id)
    library_db.add_mark(conn, bob_id, "wishlist", pack_id=pack_id)

    marks = conn.execute("SELECT * FROM user_marks WHERE pack_id = ?", (pack_id,)).fetchall()
    assert len(marks) == 2


def test_add_mark_requires_exactly_one_target(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "Alice")

    with pytest.raises(ValueError):
        library_db.add_mark(conn, user_id, "favorite")
    with pytest.raises(ValueError):
        library_db.add_mark(conn, user_id, "favorite", pack_id=1, model_id=1)


def test_remove_mark_is_idempotent(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "Alice")
    library_db.remove_mark(conn, user_id, "favorite", pack_id=999)  # no-op, not an error


def test_add_printer_and_list(tmp_path):
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(
        conn, "Bambu A1", "fdm", volume_x_mm=256, volume_y_mm=256, volume_z_mm=256, area="Garage"
    )
    printers = library_db.list_printers(conn)
    assert len(printers) == 1
    assert printers[0]["id"] == printer_id
    assert (printers[0]["area"], printers[0]["rack"]) == ("Garage", "1")
    assert (printers[0]["brand"], printers[0]["model"], printers[0]["purpose"]) == (None, None, None)


def test_printer_type_rejects_both(tmp_path):
    conn = _conn(tmp_path)
    """A technology is the code's list, not a CHECK (schema 88), so the
    functions that write one refuse any other."""
    with pytest.raises(ValueError):
        library_db.add_printer(conn, "Weird Printer", "both")
    printer_id = library_db.add_printer(conn, "Printer", "fdm")
    with pytest.raises(ValueError):
        library_db.set_printer_type(conn, printer_id, "both")


# --- printers and their runs (schema 24) ------------------------------


def _run(conn, printer_id, job_id="000001"):
    library_db.write_print_runs(
        conn,
        printer_id,
        [
            library_db.PrintRun(
                moonraker_job_id=job_id,
                started_at="2026-09-10T12:15:18+00:00",
                remote_path="Vases/rose.gcode",
                status="completed",
                ended_at=None,
                print_seconds=None,
                filament_mm=None,
                metadata_json=None,
            )
        ],
    )


_SCHEMA_23_PRINTERS = """
    CREATE TABLE printers (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        printer_type TEXT NOT NULL CHECK (printer_type IN ('resin', 'fdm')),
        volume_x_mm REAL,
        volume_y_mm REAL,
        volume_z_mm REAL,
        location TEXT,
        created_at TEXT NOT NULL
    )
"""


def _printers_as_schema(conn, version):
    """The printers table as schema 23 or 87 had it, empty."""
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TABLE printers")
    conn.execute(_SCHEMA_23_PRINTERS)
    if version == 87:
        for column in (
            "moonraker_url TEXT",
            "moonraker_key TEXT",
            "last_seen_at TEXT",
            "monitoring_enabled INTEGER NOT NULL DEFAULT 1",
            "status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled', 'hidden'))",
        ):
            conn.execute(f"ALTER TABLE printers ADD COLUMN {column}")
    conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()


def test_a_schema_23_printers_table_gains_its_columns_and_keeps_its_rows(tmp_path):
    """The two real `printers` rows were typed in by hand, and are exactly
    the rows this migration must not disturb."""
    conn = _conn(tmp_path)
    conn.execute("DROP TABLE print_runs")
    _printers_as_schema(conn, 23)
    with conn:
        conn.execute(
            "INSERT INTO printers VALUES (4, 'VCore 3 500', 'fdm', 500, 500, 500, 'Workshop', '2026-09-02T00:00:00')"
        )

    library_db.initialize_schema(conn)

    printer = library_db.get_printer(conn, 4)
    assert (printer["name"], printer["volume_z_mm"], printer["area"]) == ("VCore 3 500", 500, "Workshop")
    assert (printer["status"], printer["monitoring_enabled"], printer["moonraker_url"]) == ("in_use", 1, None)
    assert library_db.count_print_runs(conn) == 0
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION


def test_schema_88_gives_a_printer_a_place_and_two_states_and_keeps_its_prints(tmp_path):
    """Its location is its area, in rack 1; disabled and hidden both
    become retired. What names the printer, its prints and the models
    marked as printed on it, names it still."""
    conn = _conn(tmp_path)
    _pack_id, model_id = _pack(conn, tmp_path, "printed pack", "unit-1")
    _printers_as_schema(conn, 87)
    rows = (
        (3, "VCore 3 500", "Workshop", "active", "http://large.home", "a key", 0),
        (5, "Sold", " ", "hidden", None, None, 1),
        (9, "Broken", None, "disabled", "http://broken.home", None, 1),
    )
    with conn:
        for printer_id, name, location, status, url, key, monitoring in rows:
            conn.execute(
                "INSERT INTO printers (id, name, printer_type, location, created_at, status, moonraker_url, "
                "moonraker_key, monitoring_enabled, last_seen_at) VALUES (?, ?, 'fdm', ?, 'then', ?, ?, ?, ?, 'seen')",
                (printer_id, name, location, status, url, key, monitoring),
            )
    _run(conn, 5)
    library_db.set_model_printed_status(conn, model_id, "successful", 3)

    library_db.initialize_schema(conn)
    library_db.initialize_schema(conn)  # and again changes nothing

    said = [
        (p["id"], p["name"], p["area"], p["rack"], p["status"], p["moonraker_url"], p["moonraker_key"],
         p["monitoring_enabled"], p["last_seen_at"], p["created_at"])
        for p in conn.execute("SELECT * FROM printers ORDER BY id")
    ]
    assert said == [
        (3, "VCore 3 500", "Workshop", "1", "in_use", "http://large.home", "a key", 0, "seen", "then"),
        (5, "Sold", None, "1", "retired", None, None, 1, "seen", "then"),
        (9, "Broken", None, "1", "retired", "http://broken.home", None, 1, "seen", "then"),
    ]
    assert library_db.count_print_runs(conn, 5) == 1
    assert library_db.get_model(conn, model_id)["printer_id"] == 3
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # An id is never given twice: a page open on a deleted printer does
    # not act on the next one added.
    library_db.remove_printer(conn, 9)
    assert library_db.add_printer(conn, "Next", "fdm") == 10


def test_removing_a_printer_that_never_printed_deletes_it(tmp_path):
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "Unused", "fdm")

    assert library_db.remove_printer(conn, printer_id) == 0
    assert library_db.get_printer(conn, printer_id) is None


@pytest.mark.parametrize("status", library_db.PRINTER_STATUSES)
def test_a_printer_with_prints_is_not_removed_and_stays_as_it_is(tmp_path, status):
    """Deleting it would delete the record of what it printed - and a sold
    printer is exactly the one whose history cannot be fetched again."""
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "Sold", "fdm")
    _run(conn, printer_id)
    library_db.set_printer_status(conn, printer_id, status)

    assert library_db.remove_printer(conn, printer_id) == 1
    assert library_db.get_printer(conn, printer_id)["status"] == status
    assert library_db.count_print_runs(conn, printer_id) == 1


def test_the_database_itself_refuses_to_delete_a_printer_with_runs(tmp_path):
    """RESTRICT, so a future caller that does not ask fails loudly instead
    of quietly taking a history with it."""
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "Sold", "fdm")
    _run(conn, printer_id)

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM printers WHERE id = ?", (printer_id,))


def test_printer_status_takes_only_its_two_values(tmp_path):
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "P", "fdm")

    with pytest.raises(ValueError):
        library_db.set_printer_status(conn, printer_id, "hidden")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE printers SET status = 'hidden' WHERE id = ?", (printer_id,))


def test_setting_an_address_touches_only_its_own_columns(tmp_path):
    """The edit form and this are different writers; neither may undo the
    other. Clearing the address forgets when it was last seen, which
    described a machine the row no longer names."""
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "P", "fdm", volume_z_mm=180, area="Workshop")
    library_db.set_printer_moonraker(conn, printer_id, url="http://printer.home", api_key="k", monitoring_enabled=False)
    library_db.mark_printer_seen(conn, printer_id)

    printer = library_db.get_printer(conn, printer_id)
    assert (printer["moonraker_url"], printer["moonraker_key"], printer["monitoring_enabled"]) == (
        "http://printer.home",
        "k",
        0,
    )
    assert (printer["volume_z_mm"], printer["area"]) == (180, "Workshop")

    library_db.set_printer_moonraker(conn, printer_id, url=None, api_key="ignored")

    printer = library_db.get_printer(conn, printer_id)
    assert (printer["moonraker_url"], printer["moonraker_key"], printer["last_seen_at"]) == (None, None, None)


def test_one_printer_field_s_writer_leaves_every_other_column_alone(tmp_path):
    """Ten writers, one column each, so no two concurrent edits can undo
    each other."""
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "Old", "fdm", volume_x_mm=200.0)
    library_db.set_printer_moonraker(conn, printer_id, url="http://core_3_wired.home")

    library_db.set_printer_name(conn, printer_id, "New")
    library_db.set_printer_text(conn, printer_id, "area", "Office")

    printer = library_db.get_printer(conn, printer_id)
    assert printer["moonraker_url"] == "http://core_3_wired.home"
    assert (printer["name"], printer["area"], printer["rack"]) == ("New", "Office", "1")
    assert (printer["printer_type"], printer["volume_x_mm"]) == ("fdm", 200.0)


def test_a_printers_texts_may_be_empty_but_for_its_rack(tmp_path):
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "P", "fdm", area="Hall A", rack="2", brand="Voron", purpose="Parts")

    for column in ("area", "brand", "model", "purpose"):
        library_db.set_printer_text(conn, printer_id, column, "")
        assert library_db.get_printer(conn, printer_id)[column] is None
    for column, text in (("rack", ""), ("name", "X"), ("moonraker_key", "X")):
        with pytest.raises(ValueError):
            library_db.set_printer_text(conn, printer_id, column, text)
    with pytest.raises(ValueError):
        library_db.add_printer(conn, "Q", "fdm", rack="")
    assert library_db.get_printer(conn, printer_id)["rack"] == "2"


def test_several_printers_are_changed_in_what_is_given_and_only_those_in_use(tmp_path):
    """All of it or none."""
    conn = _conn(tmp_path)
    ids = [library_db.add_printer(conn, name, "fdm", brand="Voron") for name in ("A", "B", "Sold", "Other")]
    library_db.set_printer_status(conn, ids[2], library_db.RETIRED)

    library_db.change_printers(conn, ids[:3], {"area": "Hall A", "rack": "2"}, monitoring=False)
    library_db.change_printers(conn, ids, {})

    said = [
        (p["name"], p["area"], p["rack"], p["brand"], p["monitoring_enabled"]) for p in library_db.list_printers(conn)
    ]
    assert said == [
        ("A", "Hall A", "2", "Voron", 0), ("B", "Hall A", "2", "Voron", 0),
        ("Other", None, "1", "Voron", 1), ("Sold", None, "1", "Voron", 1),
    ]
    for texts in ({"area": ""}, {"name": "X"}, {"moonraker_url": "X"}):
        with pytest.raises(ValueError):
            library_db.change_printers(conn, ids, texts)
    library_db.retire_printers(conn, ids[:2])
    assert [p["name"] for p in library_db.list_printers(conn) if p["status"] == "in_use"] == ["Other"]


def test_schema_89_keeps_how_an_account_draws_the_printers_page(tmp_path):
    """Cards, by location, with the time left for every account until it
    chooses."""
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    for column in ("printer_view", "printer_group", "printer_time"):
        conn.execute(f"ALTER TABLE users DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 88")
    conn.commit()

    library_db.initialize_schema(conn)

    library_db.create_session(conn, "t", user_id, "2999-01-01T00:00:00+00:00")
    session = library_db.get_session_with_user(conn, "t")
    assert [session[f"printer_{what}"] for what in ("view", "group", "time")] == [None, None, None]
    library_db.set_printer_view(conn, user_id, "list")
    library_db.set_printer_group(conn, user_id, "brand")
    library_db.set_printer_time(conn, user_id, "eta")
    session = library_db.get_session_with_user(conn, "t")
    assert [session[f"printer_{what}"] for what in ("view", "group", "time")] == ["list", "brand", "eta"]
    with pytest.raises(ValueError):
        library_db.set_printer_view(conn, user_id, "tiles")
    with pytest.raises(ValueError):
        library_db.set_printer_time(conn, user_id, "never")


def test_what_the_printers_already_say_is_suggested_once(tmp_path):
    conn = _conn(tmp_path)
    for name, area in (("A", "Hall B"), ("B", "hall a"), ("C", "Hall A"), ("D", None)):
        library_db.add_printer(conn, name, "fdm", area=area)

    used = library_db.printer_texts_used(conn)

    assert [area.casefold() for area in used["area"]] == ["hall a", "hall b"]
    assert (used["rack"], used["brand"]) == (["1"], [])


def test_the_models_a_deleted_printer_is_taken_off_are_listed_first(tmp_path):
    conn = _conn(tmp_path)
    _pack_id, model_id = _pack(conn, tmp_path, "printed pack", "unit-1")
    printer_id = library_db.add_printer(conn, "P", "fdm")
    assert library_db.models_printed_on(conn, printer_id, 10) == (0, [])
    library_db.set_model_printed_status(conn, model_id, "failed", printer_id)

    total, [model] = library_db.models_printed_on(conn, printer_id, 10)

    assert (total, model["pack_name"]) == (1, "printed pack")
    assert library_db.models_printed_on(conn, printer_id, 0) == (1, [])


def test_only_printers_in_use_with_an_address_are_importable(tmp_path):
    conn = _conn(tmp_path)
    ask = library_db.add_printer(conn, "Ask", "fdm")
    library_db.set_printer_moonraker(conn, ask, url="http://a")
    retired = library_db.add_printer(conn, "Retired", "fdm")
    library_db.set_printer_moonraker(conn, retired, url="http://b")
    library_db.set_printer_status(conn, retired, library_db.RETIRED)
    library_db.add_printer(conn, "No address", "fdm")

    assert [p["name"] for p in library_db.list_importable_printers(conn)] == ["Ask"]


def test_set_model_printed_status_links_printer(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    printer_id = library_db.add_printer(conn, "Saturn 3", "resin")

    library_db.set_model_printed_status(conn, model_id, "successful", printer_id=printer_id)

    model = conn.execute("SELECT * FROM models WHERE id = ?", (model_id,)).fetchone()
    assert model["printed_status"] == "successful"
    assert model["printer_id"] == printer_id


def test_deleting_printer_sets_model_printer_id_null(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    printer_id = library_db.add_printer(conn, "Saturn 3", "resin")
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id=printer_id)

    with conn:
        conn.execute("DELETE FROM printers WHERE id = ?", (printer_id,))

    model = conn.execute("SELECT * FROM models WHERE id = ?", (model_id,)).fetchone()
    assert model["printer_id"] is None
    assert model["printed_status"] == "successful"  # the model row itself survives


# --- Auth/session additions ---


def test_count_users(tmp_path):
    conn = _conn(tmp_path)
    assert library_db.count_users(conn) == 0
    library_db.add_user(conn, "owner", role="admin")
    assert library_db.count_users(conn) == 1


def test_get_user_by_display_name(tmp_path):
    conn = _conn(tmp_path)
    assert library_db.get_user_by_display_name(conn, "owner") is None
    library_db.add_user(conn, "owner", role="admin")
    user = library_db.get_user_by_display_name(conn, "owner")
    assert user["display_name"] == "owner"
    assert user["role"] == "admin"
    assert user["password_hash"] is None


def test_set_user_password_hash(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")

    library_db.set_user_password_hash(conn, user_id, "a-bcrypt-hash")

    user = library_db.get_user_by_display_name(conn, "owner")
    assert user["password_hash"] == "a-bcrypt-hash"


def test_session_create_get_delete(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    library_db.create_session(conn, "tok-1", user_id, expires)

    session = library_db.get_session_with_user(conn, "tok-1")
    assert session["user_id"] == user_id
    assert session["display_name"] == "owner"
    assert session["role"] == "admin"

    library_db.delete_session(conn, session["token_hash"])
    assert library_db.get_session_with_user(conn, "tok-1") is None


def test_a_session_is_kept_as_the_hash_of_its_cookie(tmp_path):
    """The database goes into copies and Exports, and the cookie signs its
    holder in for 30 days."""
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    library_db.create_session(conn, "the-cookie", user_id, expires)

    kept = [row[0] for row in conn.execute("SELECT token_hash FROM sessions")]
    assert kept == [hashlib.sha256(b"the-cookie").hexdigest()] == [library_db.session_key("the-cookie")]
    assert library_db.get_session_with_user(conn, "the-cookie")["token_hash"] == kept[0]
    assert library_db.get_session_with_user(conn, kept[0]) is None  # the hash read from a file signs nobody in


def test_schema_83_hashes_every_session_in_place_and_signs_nobody_out(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    conn.execute("ALTER TABLE sessions RENAME COLUMN token_hash TO token")
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        ("a-cookie-as-issued", user_id, "2026-12-06T00:00:00+00:00", "2099-01-01T00:00:00+00:00"),
    )
    conn.execute("PRAGMA user_version = 82")
    conn.commit()

    library_db.initialize_schema(conn)
    conn.execute("PRAGMA user_version = 82")  # the ladder replayed hashes nothing twice
    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 83
    assert [row[0] for row in conn.execute("SELECT token_hash FROM sessions")] == [
        library_db.session_key("a-cookie-as-issued")
    ]
    assert library_db.get_session_with_user(conn, "a-cookie-as-issued")["user_id"] == user_id
    conn.close()
    assert b"a-cookie-as-issued" not in (tmp_path / "omnichest3d.db").read_bytes()


def test_expired_session_is_not_returned(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "owner", role="admin")
    expired = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    library_db.create_session(conn, "tok-expired", user_id, expired)

    assert library_db.get_session_with_user(conn, "tok-expired") is None


def test_get_first_thumbnailed_model_id(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    dest = tmp_path / "stl_out" / "pack"
    (dest / "a.stl").write_bytes(b"x")
    (dest / "b.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}

    assert library_db.get_first_thumbnailed_model_id(conn, pack_id) is None

    library_db.record_thumbnail(conn, models["b.stl"], b"fake-png-bytes-b")

    assert library_db.get_first_thumbnailed_model_id(conn, pack_id) == models["b.stl"]


def test_get_thumbnail_data(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "a.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    assert library_db.get_thumbnail_data(conn, model_id) is None

    library_db.record_thumbnail(conn, model_id, b"fake-png-bytes")

    assert library_db.get_thumbnail_data(conn, model_id) == b"fake-png-bytes"


def test_list_models_missing_thumbnails(tmp_path):
    conn = _conn(tmp_path)
    record_a = _unit_record(tmp_path, name="pack_a", unit_id="unit-a")
    (tmp_path / "stl_out" / "pack_a" / "thumbnailed.stl").write_bytes(b"x")
    (tmp_path / "stl_out" / "pack_a" / "missing.stl").write_bytes(b"y")
    (tmp_path / "stl_out" / "pack_a" / "unsupported.step").write_bytes(b"z")
    pack_a_id = library_db.record_accepted_unit(conn, "run-1", record_a, scan_pack(Path(record_a.destination_path)))
    models_a = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_a_id)}
    library_db.record_thumbnail(conn, models_a["thumbnailed.stl"], b"already-there")

    missing = library_db.list_models_missing_thumbnails(conn, ("stl", "3mf"))

    relative_paths = {row["relative_path"] for row in missing}
    assert relative_paths == {"missing.stl"}  # thumbnailed one excluded, unsupported ext excluded
    assert missing[0]["stl_out_path"] == str(tmp_path / "stl_out" / "pack_a")


def test_initialize_schema_removes_thumbnail_cache_table(tmp_path):
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS thumbnail_cache (
                id INTEGER PRIMARY KEY,
                unit_id TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                data BLOB NOT NULL,
                generated_at TEXT NOT NULL,
                UNIQUE(unit_id, relative_path)
            )
            """
        )
        conn.execute(f"PRAGMA user_version = {library_db._SCHEMA_VERSION - 1}")

    library_db.initialize_schema(conn)  # must not raise

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "thumbnail_cache" not in tables


def test_initialize_schema_without_thumbnail_cache_table_is_a_noop(tmp_path):
    # A fresh install (or a db that was never on schema version 8) never
    # had thumbnail_cache at all - the removal must not error on that.
    conn = _conn(tmp_path)
    library_db.initialize_schema(conn)  # must not raise
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION


def test_source_hash_cache_round_trip(tmp_path):
    conn = _conn(tmp_path)

    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-a") is None

    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-a", "hash-a")
    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-a") == "hash-a"

    # A different fingerprint for the same unit_id (the file changed) is a
    # miss against the stale entry, not a stale hit.
    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-b") is None

    # Re-upserting with a new fingerprint replaces the old row entirely
    # (unit_id is the primary key) rather than accumulating rows.
    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-b", "hash-b")
    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-b") == "hash-b"
    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-a") is None
    count = conn.execute("SELECT COUNT(*) FROM source_hash_cache WHERE unit_id = ?", ("unit-1",)).fetchone()[0]
    assert count == 1


def test_pruning_the_hash_cache_keeps_only_the_units_still_in_stl_dl(tmp_path):
    """Nothing ever removed a row, so a year of processed-and-deleted
    archives left one each - 301 of them against 262 packs."""
    conn = _conn(tmp_path)
    for unit_id in ("unit-1", "unit-2", "unit-gone"):
        library_db.upsert_source_hash_cache(conn, unit_id, f"fp-{unit_id}", f"hash-{unit_id}")

    removed = library_db.prune_source_hash_cache(conn, ["unit-1", "unit-2"])

    assert removed == 1
    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-unit-1") == "hash-unit-1"
    assert library_db.get_cached_source_hash(conn, "unit-gone", "fp-unit-gone") is None


def test_pruning_with_nothing_live_empties_the_cache(tmp_path):
    """The function itself does exactly what it is told. Deciding that an
    empty scan must NOT reach it is the caller's job, and lives in
    planning/dryrun.py where the three conditions are checked together."""
    conn = _conn(tmp_path)
    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-a", "hash-a")

    assert library_db.prune_source_hash_cache(conn, []) == 1


def test_pruning_a_cache_with_nothing_stale_removes_nothing(tmp_path):
    conn = _conn(tmp_path)
    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-a", "hash-a")

    assert library_db.prune_source_hash_cache(conn, ["unit-1", "unit-never-hashed"]) == 0
    assert library_db.get_cached_source_hash(conn, "unit-1", "fp-a") == "hash-a"


def test_pruning_survives_more_units_than_sqlite_takes_parameters(tmp_path):
    """The reason it builds a temp table instead of a `NOT IN (?, ?, ...)`
    list: stl_dl holds thousands of units at target scale, and
    SQLITE_MAX_VARIABLE_NUMBER is a real ceiling."""
    conn = _conn(tmp_path)
    live = [f"unit-{i}" for i in range(50_000)]
    library_db.upsert_source_hash_cache(conn, "unit-7", "fp-a", "hash-a")
    library_db.upsert_source_hash_cache(conn, "unit-gone", "fp-b", "hash-b")

    assert library_db.prune_source_hash_cache(conn, live) == 1
    assert library_db.get_cached_source_hash(conn, "unit-7", "fp-a") == "hash-a"


def test_pruning_twice_leaves_no_temp_rows_behind(tmp_path):
    """The temp table is reused across calls on one connection, so it has
    to be empty at both ends of every prune."""
    conn = _conn(tmp_path)
    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-a", "hash-a")
    library_db.upsert_source_hash_cache(conn, "unit-2", "fp-b", "hash-b")

    library_db.prune_source_hash_cache(conn, ["unit-1", "unit-2"])
    assert library_db.prune_source_hash_cache(conn, ["unit-1"]) == 1
    assert conn.execute("SELECT COUNT(*) FROM live_units").fetchone()[0] == 0


def test_exact_extracted_bytes_cache_round_trip(tmp_path):
    conn = _conn(tmp_path)
    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-a", "hash-a")

    # Nothing cached yet - the hash-cache row exists, but no size has
    # been recorded against it.
    assert library_db.get_cached_exact_extracted_bytes(conn, "unit-1", "fp-a") is None

    library_db.upsert_cached_exact_extracted_bytes(conn, "unit-1", "fp-a", 12345)
    assert library_db.get_cached_exact_extracted_bytes(conn, "unit-1", "fp-a") == 12345

    # A different fingerprint is a miss, same as the hash cache's own
    # contract.
    assert library_db.get_cached_exact_extracted_bytes(conn, "unit-1", "fp-b") is None


def test_upsert_cached_exact_extracted_bytes_is_a_noop_without_a_matching_row(tmp_path):
    # UPDATE-only by design (library_db.py's own correction) - a size
    # can never be cached against a unit_id/fingerprint the hash cache
    # doesn't already know about.
    conn = _conn(tmp_path)
    library_db.upsert_cached_exact_extracted_bytes(conn, "unit-never-hashed", "fp-a", 999)
    assert library_db.get_cached_exact_extracted_bytes(conn, "unit-never-hashed", "fp-a") is None


def test_refreshing_the_hash_cache_clears_a_stale_cached_extracted_size(tmp_path):
    # A changed fingerprint invalidates BOTH cached values together -
    # they're both properties of the same content snapshot.
    conn = _conn(tmp_path)
    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-a", "hash-a")
    library_db.upsert_cached_exact_extracted_bytes(conn, "unit-1", "fp-a", 12345)
    assert library_db.get_cached_exact_extracted_bytes(conn, "unit-1", "fp-a") == 12345

    library_db.upsert_source_hash_cache(conn, "unit-1", "fp-b", "hash-b")  # content changed

    assert library_db.get_cached_exact_extracted_bytes(conn, "unit-1", "fp-b") is None


def test_initialize_schema_adds_exact_extracted_bytes_column(tmp_path):
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    conn.execute("PRAGMA user_version = 10")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    columns = {row[1] for row in conn.execute("PRAGMA table_info(source_hash_cache)")}
    assert "exact_extracted_bytes" in columns


def test_initialize_schema_migrates_thumbnails_from_files_to_blobs(tmp_path):
    # Regression coverage for a real production concern: existing
    # thumbnails (one file per model, path recorded in the DB) must
    # survive the switch to blob storage, not silently disappear.
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "a.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    # Recreate the pre-migration (path-based) shape directly, seed a real
    # file on disk, and pin the version back down to simulate a real
    # pre-existing db.
    thumb_dir = tmp_path / "thumbnails"
    thumb_dir.mkdir()
    thumb_path = thumb_dir / f"{model_id}.png"
    thumb_path.write_bytes(b"\x89PNG\r\n\x1a\nreal-thumbnail-bytes")
    with conn:
        conn.execute(
            """
            CREATE TABLE thumbnails_old_shape (
                id INTEGER PRIMARY KEY,
                model_id INTEGER NOT NULL UNIQUE REFERENCES models(id) ON DELETE CASCADE,
                thumbnail_path TEXT NOT NULL,
                generated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO thumbnails_old_shape (model_id, thumbnail_path, generated_at) VALUES (?, ?, ?)",
            (model_id, str(thumb_path), "2026-01-01T00:00:00+00:00"),
        )
        conn.execute("DROP TABLE thumbnails")
        conn.execute("ALTER TABLE thumbnails_old_shape RENAME TO thumbnails")
        conn.execute(f"PRAGMA user_version = {library_db._SCHEMA_VERSION - 1}")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    assert library_db.get_thumbnail_data(conn, model_id) == b"\x89PNG\r\n\x1a\nreal-thumbnail-bytes"
    columns = {row[1] for row in conn.execute("PRAGMA table_info(thumbnails)")}
    assert "thumbnail_data" in columns
    assert "thumbnail_path" not in columns


def test_initialize_schema_migration_skips_row_with_missing_file(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "a.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    with conn:
        conn.execute(
            """
            CREATE TABLE thumbnails_old_shape (
                id INTEGER PRIMARY KEY,
                model_id INTEGER NOT NULL UNIQUE REFERENCES models(id) ON DELETE CASCADE,
                thumbnail_path TEXT NOT NULL,
                generated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO thumbnails_old_shape (model_id, thumbnail_path, generated_at) VALUES (?, ?, ?)",
            (model_id, str(tmp_path / "thumbnails" / "does-not-exist.png"), "2026-01-01T00:00:00+00:00"),
        )
        conn.execute("DROP TABLE thumbnails")
        conn.execute("ALTER TABLE thumbnails_old_shape RENAME TO thumbnails")
        conn.execute(f"PRAGMA user_version = {library_db._SCHEMA_VERSION - 1}")

    library_db.initialize_schema(conn)  # must not raise

    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 0


# --- Search/detail additions ---


def _pack(conn, tmp_path, name, unit_id, model_filename="model.stl"):
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    (dest / model_filename).write_bytes(b"x")
    record = UnitRecord(
        unit_id=unit_id,
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    return pack_id, model_id


def test_get_pack_found_and_not_found(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "cool pack", "unit-1")

    assert library_db.get_pack(conn, pack_id)["display_name"] == "cool pack"
    assert library_db.get_pack(conn, 999999) is None


def test_get_model_found_and_not_found(tmp_path):
    conn = _conn(tmp_path)
    _, model_id = _pack(conn, tmp_path, "cool pack", "unit-1", "dragon.stl")

    assert library_db.get_model(conn, model_id)["relative_path"] == "dragon.stl"
    assert library_db.get_model(conn, 999999) is None


def test_list_models_with_marks_reflects_favorite_and_wishlist(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    owner_id = library_db.add_user(conn, "owner")
    other_id = library_db.add_user(conn, "other")

    rows = library_db.list_models_with_marks(conn, pack_id, owner_id)
    assert rows[0]["favorited"] == 0
    assert rows[0]["wishlisted"] == 0

    library_db.add_mark(conn, owner_id, "favorite", model_id=model_id)
    library_db.add_mark(conn, other_id, "wishlist", model_id=model_id)

    rows = library_db.list_models_with_marks(conn, pack_id, owner_id)
    assert rows[0]["favorited"] == 1
    assert rows[0]["wishlisted"] == 1  # wishlist is shared - other's mark still shows

    # A different (non-favoriting) user shouldn't see favorited=1.
    rows_other = library_db.list_models_with_marks(conn, pack_id, other_id)
    assert rows_other[0]["favorited"] == 0


def test_two_accounts_wishlisting_one_model_list_it_once(tmp_path):
    """The wishlist is shared, so the pack page looks it up with no
    user_id - and a JOIN there returned the model once per account that
    had wishlisted it. The chunk then disagreed with count_models and
    carried duplicate rows (and DOM ids). Marks are SET here, not
    toggled: every second run would print the healthy answer."""
    conn = _conn(tmp_path)
    pack_id = _categorised_pack(conn, tmp_path, "cool pack", "unit-1", "Fantasy", models=3)
    first = library_db.list_models(conn, pack_id)[0]["id"]
    owner_id = library_db.add_user(conn, "owner")
    other_id = library_db.add_user(conn, "other")
    library_db.add_mark(conn, owner_id, "wishlist", model_id=first)
    library_db.add_mark(conn, other_id, "wishlist", model_id=first)
    library_db.add_mark(conn, owner_id, "favorite", model_id=first)
    library_db.add_mark(conn, other_id, "favorite", model_id=first)

    rows = library_db.list_models_with_marks(conn, pack_id, owner_id)

    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids)) == library_db.count_models(conn, pack_id) == 3
    marked = next(row for row in rows if row["id"] == first)
    assert marked["wishlisted"] == 1
    assert marked["favorited"] == 1


def _plan(conn, sql, params) -> list[tuple[int, int, str]]:
    return [(row[0], row[1], row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


def _marks_scanned_per_row(plan) -> list[str]:
    """Every step that SCANS user_marks from inside a correlated subquery
    - that is, once per outer row. A scan of the marks evaluated ONCE is
    fine, and is what the wishlist filter does on purpose; a scan
    repeated for every pack or model is not."""
    detail = {node: text for node, _parent, text in plan}
    parent = {node: up for node, up, _text in plan}
    found = []
    for node, _up, text in plan:
        if not text.startswith(("SCAN um", "SCAN wish", "SCAN fav", "SCAN user_marks")):
            continue
        ancestor = parent[node]
        while ancestor in detail:
            if "CORRELATED" in detail[ancestor]:
                found.append(text)
                break
            ancestor = parent[ancestor]
    return found


@pytest.mark.parametrize(
    "filters",
    [{"wishlist": True}, {"wishlist": False}, {"favorite": True}, {"favorite": False}],
    ids=["wish:yes", "wish:no", "fav:yes", "fav:no"],
)
def test_the_mark_filters_never_scan_the_marks_once_per_pack(tmp_path, filters):
    """The only index on user_marks.model_id led with user_id, so the
    shared wishlist - which has no user_id - scanned the marks for every
    model of every pack: 36 s a page at 10,000 marks on the target
    library. The plan is the only place that shows it; with no marks the
    answers are identical either way."""
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "cool pack", "unit-1", "Fantasy")
    user_id = library_db.add_user(conn, "owner")

    where, params = library_db._filter_clauses(conn, user_id=user_id, **filters)
    plan = _plan(conn, f"SELECT p.* FROM packs p WHERE {where}", params)

    assert _marks_scanned_per_row(plan) == [], plan


def test_the_pack_page_seeks_each_models_marks(tmp_path):
    """The pack page's two mark columns, once per model row - including
    every row an OFFSET skips - must be index seeks."""
    conn = _conn(tmp_path)
    pack_id = _categorised_pack(conn, tmp_path, "cool pack", "unit-1", "Fantasy")
    user_id = library_db.add_user(conn, "owner")
    statements = []
    conn.set_trace_callback(statements.append)
    library_db.list_models_with_marks(conn, pack_id, user_id, limit=10, offset=0)
    conn.set_trace_callback(None)
    sql = next(statement for statement in statements if "FROM models m" in statement)

    plan = _plan(conn, sql, ())

    assert not [text for _node, _up, text in plan if text.startswith(("SCAN um", "SCAN wish", "SCAN fav"))], plan
    assert any("idx_user_marks_model_id" in text for _node, _up, text in plan), plan


def test_the_foreign_key_cascade_from_models_seeks_the_marks(tmp_path):
    """Deleting a model makes SQLite look up its marks for the ON DELETE
    CASCADE, inside the write transaction. Without an index LEADING with
    model_id that lookup is a scan per deleted model: deleting the
    largest pack held the write lock for 26 s at 10,000 marks."""
    conn = _conn(tmp_path)

    plan = _plan(conn, "SELECT 1 FROM user_marks WHERE model_id = ?", (1,))

    assert [text for _node, _up, text in plan] == [
        "SEARCH user_marks USING COVERING INDEX idx_user_marks_model_id (model_id=?)"
    ]


def test_every_foreign_key_child_column_leads_an_index(tmp_path):
    """architecture.md, "Schema and what writes to it": a deleted parent
    row makes SQLite look up its children, inside the write transaction,
    and without an index LEADING with the child column that lookup is a
    scan. Containing the column is not enough - user_marks.model_id sat
    third in a UNIQUE index for months. Walks every table in both files,
    so a new foreign key is held to it too."""
    conn = _conn(tmp_path)
    missing = []
    for schema in ("main", "images"):
        tables = [
            row[0]
            for row in conn.execute(
                f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            leading = {
                conn.execute(f"PRAGMA {schema}.index_info('{index[1]}')").fetchone()[2]
                for index in conn.execute(f"PRAGMA {schema}.index_list('{table}')")
            }
            leading |= {row[1] for row in conn.execute(f"PRAGMA {schema}.table_info('{table}')") if row[5] == 1}
            for foreign_key in conn.execute(f"PRAGMA {schema}.foreign_key_list('{table}')"):
                if foreign_key[3] not in leading:
                    missing.append(f"{schema}.{table}.{foreign_key[3]}")

    assert missing == []


def test_deleting_a_pack_leaves_the_marks_on_other_packs_models(tmp_path):
    conn = _conn(tmp_path)
    doomed = _categorised_pack(conn, tmp_path, "doomed", "unit-1", "Fantasy", models=2)
    kept = _categorised_pack(conn, tmp_path, "kept", "unit-2", "Fantasy", models=2)
    owner_id = library_db.add_user(conn, "owner")
    for pack_id in (doomed, kept):
        for model in library_db.list_models(conn, pack_id):
            library_db.add_mark(conn, owner_id, "wishlist", model_id=model["id"])
            library_db.add_mark(conn, owner_id, "favorite", model_id=model["id"])

    library_db.delete_pack(conn, doomed)

    kept_models = {model["id"] for model in library_db.list_models(conn, kept)}
    remaining = conn.execute("SELECT model_id, kind FROM user_marks").fetchall()
    assert {row["model_id"] for row in remaining} == kept_models
    assert len(remaining) == 4


def _synthetic_pack(conn, tmp_path, name, models) -> int:
    """A pack row with `models` model rows and no files behind them -
    record_accepted_unit only reads what the scan says."""
    rows = tuple((f"part{i:05d}.stl", "stl", 1) for i in range(models))
    scan = PackScan(
        entry_names=tuple(row[0] for row in rows),
        file_exts=("stl",) * models,
        model_rows=rows,
        manifest_entries=tuple((row[0], 1) for row in rows),
        unreadable_files=0,
    )
    record = UnitRecord(
        unit_id=name,
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(tmp_path / "stl_out" / "_UNSORTED" / name),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan)


def test_marks_by_the_thousand_stay_cheap(tmp_path):
    """A timing guard behind the plan tests above, with a generous bound.
    4,000 wishlisted models across 200 packs, beside one 4,000-model pack
    holding none. With a scan per row, the wishlist filter and the pack
    page at offset 3,500 took 0.72 s together, and deleting the pack 0.87
    s; without, about 2 ms and 14 ms. The bounds sit well clear of both, and count this
    thread's own processor time, not its wait for a busy machine."""
    conn = _conn(tmp_path)
    for i in range(200):
        _synthetic_pack(conn, tmp_path, f"pack{i:03d}", 20)
    big = _synthetic_pack(conn, tmp_path, "big", 4000)
    user_id = library_db.add_user(conn, "owner")
    with conn:
        conn.execute(
            "INSERT INTO user_marks (user_id, kind, model_id, created_at) "
            "SELECT ?, 'wishlist', id, 'x' FROM models WHERE pack_id <> ?",
            (user_id, big),
        )

    started = time.thread_time()
    _rows, total = library_db.search_packs(conn, wishlist=False, user_id=user_id, limit=25)
    page = library_db.list_models_with_marks(conn, big, user_id, limit=201, offset=3500)
    reading = time.thread_time() - started
    started = time.thread_time()
    library_db.delete_pack(conn, big)
    deleting = time.thread_time() - started

    assert total == 1
    assert len(page) == 201
    assert reading < 0.25, reading
    assert deleting < 0.25, deleting
    assert conn.execute("SELECT COUNT(*) FROM user_marks").fetchone()[0] == 4000


def test_search_packs_name_term_matches_pack_name(tmp_path):
    conn = _conn(tmp_path)
    _pack(conn, tmp_path, "dragon bundle", "unit-1")
    _pack(conn, tmp_path, "castle set", "unit-2")

    rows, total = library_db.search_packs(conn, any_terms=["%dragon%"])

    assert total == 1
    assert rows[0]["display_name"] == "dragon bundle"


def test_search_packs_name_term_matches_model_filename(tmp_path):
    conn = _conn(tmp_path)
    _pack(conn, tmp_path, "fantasy bundle vol 3", "unit-1", model_filename="dragon.stl")
    _pack(conn, tmp_path, "castle set", "unit-2", model_filename="tower.stl")

    rows, total = library_db.search_packs(conn, any_terms=["%dragon%"])

    assert total == 1
    assert rows[0]["display_name"] == "fantasy bundle vol 3"


def test_list_categories_skips_a_pack_that_has_none(tmp_path):
    """The backfill leaves `category` NULL for a row it cannot derive one
    for, rather than inventing one. An empty string in the dropdown is
    an option that narrows to nothing and names nothing."""
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")
    orphan = _categorised_pack(conn, tmp_path, "nowhere", "unit-2", "Limbo")
    with conn:
        conn.execute("UPDATE packs SET category = NULL WHERE id = ?", (orphan,))

    assert library_db.list_categories(conn) == ["Fantasy"]

    with conn:
        conn.execute("UPDATE packs SET category = '' WHERE id = ?", (orphan,))
    assert library_db.list_categories(conn) == ["Fantasy"]


# --- bulk marks (the action dock) ---


def test_set_pack_marks_applies_to_a_whole_selection(tmp_path):
    conn = _conn(tmp_path)
    user = library_db.add_user(conn, "owner", role="admin")
    a, _ = _pack(conn, tmp_path, "dragon", "unit-1")
    b, _ = _pack(conn, tmp_path, "castle", "unit-2")
    c, _ = _pack(conn, tmp_path, "gearbox", "unit-3")

    applied = library_db.set_pack_marks(conn, user, "favorite", [a, b], marked=True)

    assert applied == 2
    assert library_db.pack_marks_for_user(conn, a, user) == (True, False)
    assert library_db.pack_marks_for_user(conn, b, user) == (True, False)
    assert library_db.pack_marks_for_user(conn, c, user) == (False, False)


def test_set_pack_marks_removes_them_again(tmp_path):
    conn = _conn(tmp_path)
    user = library_db.add_user(conn, "owner", role="admin")
    a, _ = _pack(conn, tmp_path, "dragon", "unit-1")
    library_db.set_pack_marks(conn, user, "favorite", [a], marked=True)

    library_db.set_pack_marks(conn, user, "favorite", [a], marked=False)

    assert library_db.pack_marks_for_user(conn, a, user) == (False, False)


def test_set_pack_marks_drops_ids_that_name_no_pack(tmp_path):
    """A selection is held in the browser across filters and page loads,
    so it easily outlives one of its members - a merge consumes four ids
    and makes a fifth. The count returned is what actually happened."""
    conn = _conn(tmp_path)
    user = library_db.add_user(conn, "owner", role="admin")
    a, _ = _pack(conn, tmp_path, "dragon", "unit-1")

    assert library_db.set_pack_marks(conn, user, "favorite", [a, 9999], marked=True) == 1
    assert library_db.set_pack_marks(conn, user, "favorite", [9998, 9999], marked=True) == 0
    assert library_db.pack_marks_for_user(conn, a, user) == (True, False)


def test_set_pack_marks_is_idempotent(tmp_path):
    conn = _conn(tmp_path)
    user = library_db.add_user(conn, "owner", role="admin")
    a, _ = _pack(conn, tmp_path, "dragon", "unit-1")

    library_db.set_pack_marks(conn, user, "favorite", [a], marked=True)
    library_db.set_pack_marks(conn, user, "favorite", [a], marked=True)

    assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE pack_id = ?", (a,)).fetchone()[0] == 1


def test_a_duplicate_id_is_counted_once_even_across_two_statements(tmp_path, monkeypatch):
    """The dedup is only visible at a chunk boundary: within one
    statement `IN (?,?,?)` already returns each row once, so a repeated
    id costs nothing. Split across two, the same pack would be counted
    twice and the reader told a number that never happened.

    Driven by shrinking the chunk size rather than by building a
    thousand packs - the boundary is the behaviour, not the size."""
    conn = _conn(tmp_path)
    user = library_db.add_user(conn, "owner", role="admin")
    a, _ = _pack(conn, tmp_path, "dragon", "unit-1")
    b, _ = _pack(conn, tmp_path, "castle", "unit-2")
    c, _ = _pack(conn, tmp_path, "gearbox", "unit-3")
    # On the submodule, not on the package: the package re-exports the
    # name, and rebinding it there would leave `_chunked` reading the
    # real 500 - so this test would pass against code that was not
    # chunking at all, which is precisely how it once did.
    monkeypatch.setattr(common_module, "_MAX_PARAMETERS_PER_STATEMENT", 2)

    applied = library_db.set_pack_marks(conn, user, "favorite", [a, b, c, a], marked=True)

    assert applied == 3
    assert conn.execute("SELECT COUNT(*) FROM user_marks").fetchone()[0] == 3


def test_the_chunk_size_is_read_at_call_time(monkeypatch):
    """What the test above rests on, made visible. The boundary only
    exists while the limit can be moved: read at import, or patched on
    the package instead of on the module that reads it, the test above
    would pass against code doing one statement
    - which is exactly what "silently stop affecting the code" means.
    """
    monkeypatch.setattr(common_module, "_MAX_PARAMETERS_PER_STATEMENT", 2)

    assert [list(chunk) for chunk in common_module._chunked([1, 2, 3, 4, 5])] == [[1, 2], [3, 4], [5]]


def test_set_pack_marks_leaves_another_account_alone(tmp_path):
    """A favorite is per-user (architecture.md, "Print technology,
    printed status, marks"), and a bulk write is the easiest place to
    forget that."""
    conn = _conn(tmp_path)
    owner = library_db.add_user(conn, "owner", role="admin")
    other = library_db.add_user(conn, "other", role="viewer")
    a, _ = _pack(conn, tmp_path, "dragon", "unit-1")
    library_db.set_pack_marks(conn, other, "favorite", [a], marked=True)

    library_db.set_pack_marks(conn, owner, "favorite", [a], marked=False)

    assert library_db.pack_marks_for_user(conn, a, other) == (True, False)


def test_set_pack_marks_handles_more_ids_than_one_statement_carries(tmp_path):
    """A selection has no upper bound but the reader's patience, and it
    is marked in one transaction however many statements that takes."""
    conn = _conn(tmp_path)
    user = library_db.add_user(conn, "owner", role="admin")
    over_one_statement = library_db._MAX_PARAMETERS_PER_STATEMENT + 7
    ids = [_pack(conn, tmp_path, f"pack {i:04d}", f"unit-{i}")[0] for i in range(over_one_statement)]

    assert library_db.set_pack_marks(conn, user, "favorite", ids, marked=True) == len(ids)
    assert conn.execute("SELECT COUNT(*) FROM user_marks").fetchone()[0] == len(ids)

    assert library_db.set_pack_marks(conn, user, "favorite", ids, marked=False) == len(ids)
    assert conn.execute("SELECT COUNT(*) FROM user_marks").fetchone()[0] == 0


def test_search_packs_wildcard_finds_the_four_real_michael_jameson_packs(tmp_path):
    """A `*` in the search box, through real SQLite rather than by
    asserting on the pattern string.

    Both halves matter. A wildcard must not narrow what the bare term
    already matched, and an interior wildcard must span the words
    between - which is the case that returned nothing, because LIKE
    anchors an unwrapped pattern at both ends."""
    conn = _conn(tmp_path)
    for i, name in enumerate(
        (
            "Warden Michael Jameson Sculpture (One Piece)",
            "Warden Michael Jameson Sculpture (Images)",
            "Michael Jameson Sculpture Medium Cuts (Saturn Size)",
            "Michael Jameson Sculpture Full Piece (Big Printers)",
            "Michael Jameson Thriller by Creative Gate MB",
            "castle set",
        )
    ):
        _pack(conn, tmp_path, name, f"unit-{i}")

    def found(query: str) -> int:
        return library_db.search_packs(conn, any_terms=[glob_to_like(query)])[1]

    assert found("michael") == 5
    assert found("michael*") == 5  # was 2 of 5: "michael%" anchored at the start
    assert found("*michael*") == 5
    # The one that returned nothing: "warden%jameson" is "starts with
    # warden AND ends with jameson", and neither pack ends with it.
    assert found("warden*jameson") == 2
    assert found("*sculpture*") == 4


def _categorised_pack(conn, tmp_path, name, unit_id, category, models=1):
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    for i in range(models):
        (dest / f"model{i}.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id=unit_id,
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))


# --- schema 16: the main category ---


def test_a_pack_gets_its_category_from_the_folder_it_lands_in(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")

    assert library_db.get_pack(conn, pack_id)["category"] == "Fantasy"


def test_the_schema_script_replays_onto_a_database_without_the_column(tmp_path):
    """The whole schema script is replayed on every startup, and
    CREATE TABLE IF NOT EXISTS is a no-op against a table that already
    exists - so anything that references a column ALTER TABLE has not
    added yet fails with "no such column" on exactly the databases that
    matter, and on none of the fresh ones a test would normally build.

    Caught rehearsing schema 16 against a copy of the live database.
    This is that rehearsal, in a form that runs every time."""
    db = tmp_path / "config" / "omnichest3d.db"
    db.parent.mkdir(parents=True)
    old = sqlite3.connect(db)
    with old:
        old.execute(
            """
            CREATE TABLE packs (
                id INTEGER PRIMARY KEY,
                unit_id TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                stl_out_path TEXT NOT NULL UNIQUE,
                source_names TEXT NOT NULL,
                marketing_strings_db_version INTEGER,
                run_id TEXT NOT NULL,
                accepted_at TEXT NOT NULL,
                print_technology TEXT,
                source_hash TEXT,
                dest_manifest_hash TEXT
            )
            """
        )
        old.execute(
            "INSERT INTO packs (unit_id, display_name, kind, stl_out_path, source_names, run_id, accepted_at) "
            "VALUES ('u1', 'dragon', 'adopted', ?, '[]', 'run-1', '2026-01-01T00:00:00+00:00')",
            (str(tmp_path / "stl_out" / "Fantasy" / "dragon"),),
        )
        old.execute("PRAGMA user_version = 15")
    old.close()

    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)

    # Pinned to the constant, not to a number: this test is about the
    # script replaying safely, and every future version has to keep
    # passing it.
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    assert conn.execute("SELECT category FROM packs").fetchone()[0] == "Fantasy"
    # Schema 17 landed on the same old row: a column added by ALTER, and
    # a table added by the script.
    assert conn.execute("SELECT hidden FROM packs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM hidden_categories").fetchone()[0] == 0
    library_db.initialize_schema(conn)  # and replaying it again changes nothing
    assert conn.execute("SELECT category FROM packs").fetchone()[0] == "Fantasy"
    conn.close()


def test_the_backfill_fills_in_a_row_that_predates_the_column(tmp_path):
    """Schema 16 against a real database: the column is added to rows
    that already exist, from the folder they are already in."""
    conn = _conn(tmp_path)
    pack_id = _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")
    with conn:
        conn.execute("UPDATE packs SET category = NULL")

    library_db._ensure_packs_have_a_category(conn)

    assert library_db.get_pack(conn, pack_id)["category"] == "Fantasy"


def test_the_backfill_leaves_a_category_someone_set_alone(tmp_path):
    """Only NULLs are touched, so replaying the schema script does not
    undo a category a later feature legitimately changed."""
    conn = _conn(tmp_path)
    pack_id = _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")
    with conn:
        conn.execute("UPDATE packs SET category = 'Chosen by hand'")

    library_db._ensure_packs_have_a_category(conn)

    assert library_db.get_pack(conn, pack_id)["category"] == "Chosen by hand"


# --- sorting ---


def test_every_sort_ends_in_the_primary_key(tmp_path):
    """The guard behind endless scrolling. LIMIT/OFFSET over a
    non-unique key lets SQLite return tied rows in a different order per
    query, so a pack appears on two chunks while another is never shown.
    Nothing prevents that except a unique final term."""
    # Every key there is, not a list kept by hand: a key added without
    # its tiebreak is exactly the case this exists to catch.
    for key in search_module._SORTS:
        assert library_db.sort_terms(key).endswith("p.id ASC"), key
        assert library_db.sort_terms(f"-{key}").endswith("p.id DESC"), key
    assert library_db.sort_terms(None).endswith("p.id ASC")
    assert library_db.sort_terms("nonsense").endswith("p.id ASC")


def test_an_unknown_sort_key_falls_back_rather_than_raising(tmp_path):
    # Reached straight from a query string; a stale bookmark should show
    # the library, not a 500.
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")

    assert library_db.search_packs(conn, sort="'; DROP TABLE packs; --")[1] == 1


def test_sorting_by_name_category_and_model_count(tmp_path):
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "zebra", "unit-1", "Animals", models=3)
    _categorised_pack(conn, tmp_path, "apple", "unit-2", "Fruit", models=1)
    _categorised_pack(conn, tmp_path, "Mango", "unit-3", "Fruit", models=2)

    def names(sort):
        return [row["display_name"] for row in library_db.search_packs(conn, sort=sort)[0]]

    assert names("name") == ["apple", "Mango", "zebra"]  # COLLATE NOCASE, not ASCII order
    assert names("-name") == ["zebra", "Mango", "apple"]
    assert names("category") == ["zebra", "apple", "Mango"]  # Animals, then Fruit by name
    assert names("models") == ["zebra", "Mango", "apple"]
    assert names("-models") == ["apple", "Mango", "zebra"]


# --- the A-Z strip ---


def test_the_starts_filter_matches_one_initial_case_insensitively(tmp_path):
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")
    _categorised_pack(conn, tmp_path, "Dwarf", "unit-2", "Fantasy")
    _categorised_pack(conn, tmp_path, "castle", "unit-3", "Fantasy")

    assert library_db.search_packs(conn, starts=["D"])[1] == 2
    assert library_db.search_packs(conn, starts=["d"])[1] == 2
    assert library_db.search_packs(conn, starts=["C"])[1] == 1


def test_everything_that_is_not_an_ascii_letter_lands_in_the_other_bucket(tmp_path):
    """Measured on a library of 1.2 million files: 390 names of 11,768
    start with no letter at all, and five with a letter from another
    script - including a Cyrillic "С" that is not the C it looks like."""
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "3D dragon", "unit-1", "Fantasy")
    _categorised_pack(conn, tmp_path, "\u0421kull", "unit-2", "Fantasy")  # Cyrillic ES
    _categorised_pack(conn, tmp_path, "castle", "unit-3", "Fantasy")

    assert library_db.search_packs(conn, starts=library_db.OTHER_INITIALS)[1] == 2
    assert library_db.search_packs(conn, starts=["C"])[1] == 1  # not the Cyrillic one
    # An initial that is not a bucket IS the "#" bucket, by the same rule
    # the counts are folded with - so a filter can never name a set the
    # strip has no label for.
    assert library_db.search_packs(conn, starts=["3"])[1] == 2


def test_the_letter_buckets_partition_the_library_exactly(tmp_path):
    """Every pack lands in exactly one bucket, or the strip lies about
    what it holds - the case that makes this worth asserting is a name
    the ASCII rules have no letter for."""
    conn = _conn(tmp_path)
    for i, name in enumerate(("dragon", "3D print", "\u0421kull", "  spaced", "Zebra", "\u68ee")):
        _categorised_pack(conn, tmp_path, name, f"unit-{i}", "Fantasy")

    facets = library_db.pack_facet_counts(conn)
    total = library_db.search_packs(conn)[1]

    assert sum(facets.letters.values()) == total == 6
    assert facets.letters[library_db.OTHER_INITIALS] == 3  # digit, Cyrillic, CJK


# --- facets ---


def test_facets_count_under_the_other_filters_but_not_their_own(tmp_path):
    """A facet that counted its own filter would read 0 for every other
    option the moment one was picked, which makes the control a dead end
    after a single click."""
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")
    _categorised_pack(conn, tmp_path, "dwarf", "unit-2", "Miniatures")
    _categorised_pack(conn, tmp_path, "castle", "unit-3", "Fantasy")

    picked_d = library_db.pack_facet_counts(conn, starts=["D"])
    assert picked_d.letters == {"D": 2, "C": 1}  # C still visible while D is selected
    # The category counts DO honour the letter, because that is somebody
    # else's filter: with D picked, Fantasy holds one of the two D packs.
    assert picked_d.categories == [("Fantasy", 1), ("Miniatures", 1)]

    in_fantasy = library_db.pack_facet_counts(conn, categories=["Fantasy"])
    assert in_fantasy.categories == [("Fantasy", 2), ("Miniatures", 1)]  # its own filter ignored
    assert in_fantasy.letters == {"D": 1, "C": 1}  # but the letters are Fantasy-only


@pytest.mark.parametrize(
    "term, expensive_step, scan",
    [
        # The indexed path: the name filter is an uncorrelated LIST
        # SUBQUERY over models_fts. "VIRTUAL TABLE INDEX" and not "LIST
        # SUBQUERY": a bare term now unions four fields, and the tag arm
        # is two uncorrelated list subqueries of its own, so the generic
        # label no longer names the expensive step. The FTS scan does.
        ("%dragon%", "VIRTUAL TABLE INDEX", False),
        # And the fallback, for a term too common for the index to pay -
        # still the correlated LIKE scan it always was, and still the
        # thing that must not run twice. (A term too short for a trigram
        # used to take this path; it asks pack names only.)
        ("%dragon%", "CORRELATED SCALAR SUBQUERY", True),
    ],
)
def test_the_facet_query_evaluates_the_expensive_filter_once(tmp_path, term, expensive_step, scan):
    """MATERIALIZED in the facet CTE is load-bearing and invisible:
    dropping it returns identical counts and doubles the work, so no
    behavioural test can catch its removal. The query PLAN can - without
    it SQLite inlines the CTE into both arms of the UNION, and the
    subquery that finds every matching model path is evaluated twice
    instead of once.

    Both name-filter shapes are checked, because the query has two:
    which one appears depends on whether the trigram index is selective
    enough for the term, and the guarantee has to hold either way.
    """
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon egg", "unit-1", "Fantasy")

    # -1: a budget no term can meet, so the chooser always picks the scan.
    with _threshold(-1 if scan else library_db._FTS_MAX_CANDIDATES):
        sql, params = library_db._facet_query(
            {
                # A BARE term, which is the one that unions every field
                # and so carries the model-path subquery this is about.
                "any_terms": [term],
                "name_terms": None,
                "tag_terms": None,
                "model_terms": None,
                "technologies": None,
                "statuses": None,
                "favorite": None,
                "wishlist": None,
                "user_id": None,
                "categories": None,
                "starts": None,
            },
            conn if scan else None,
        )
    plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]

    assert any(step.startswith("MATERIALIZE") for step in plan), plan
    assert sum(expensive_step in step for step in plan) == 1, plan


def test_facets_narrow_with_a_name_search(tmp_path):
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon egg", "unit-1", "Fantasy")
    _categorised_pack(conn, tmp_path, "castle", "unit-2", "Fantasy")

    facets = library_db.pack_facet_counts(conn, any_terms=["%dragon%"])

    assert facets.letters == {"D": 1}
    assert facets.categories == [("Fantasy", 1)]


def test_include_total_false_skips_the_count(tmp_path):
    conn = _conn(tmp_path)
    _categorised_pack(conn, tmp_path, "dragon", "unit-1", "Fantasy")

    rows, total = library_db.search_packs(conn, include_total=False)

    assert total is None
    assert len(rows) == 1


def test_search_packs_print_technology_pack_level(tmp_path):
    conn = _conn(tmp_path)
    resin_id, _ = _pack(conn, tmp_path, "resin pack", "unit-1")
    _pack(conn, tmp_path, "other pack", "unit-2")
    library_db.set_pack_print_technology(conn, resin_id, "resin")

    rows, total = library_db.search_packs(conn, technologies=["resin"])

    assert total == 1
    assert rows[0]["id"] == resin_id


def test_search_packs_print_technology_model_level(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "mixed pack", "unit-1")
    library_db.set_model_print_technology(conn, model_id, "fdm")

    rows, total = library_db.search_packs(conn, technologies=["fdm"])

    assert total == 1
    assert rows[0]["id"] == pack_id


def test_search_packs_printed_status(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "printed pack", "unit-1")
    _pack(conn, tmp_path, "other pack", "unit-2")
    library_db.set_model_printed_status(conn, model_id, "successful")

    rows, total = library_db.search_packs(conn, statuses=["successful"])

    assert total == 1
    assert rows[0]["id"] == pack_id


def test_status_none_answers_exactly_what_the_scan_answered(tmp_path):
    """`status:none` moved from an uncorrelated `IN (SELECT pack_id FROM
    models WHERE printed_status = 'none')` - which scans models once per
    render - to a correlated EXISTS that stops at a pack's first
    unprinted model. The two shapes must pick the same packs, including
    the partly-printed one, which is the only case where a shape that
    looked at the pack's status instead would differ.
    """
    conn = _conn(tmp_path)
    untouched, _ = _pack(conn, tmp_path, "untouched", "unit-1")
    partly = _seeded_pack(conn, tmp_path, "partly printed", "unit-2", ["one.stl", "two.stl"])[0]
    library_db.set_model_printed_status(conn, library_db.list_models(conn, partly)[0]["id"], "successful")
    done, done_model = _pack(conn, tmp_path, "all printed", "unit-3")
    library_db.set_model_printed_status(conn, done_model, "failed")

    rows, total = library_db.search_packs(conn, statuses=["none"])

    assert total == 2
    assert {row["id"] for row in rows} == {untouched, partly}
    assert done not in {row["id"] for row in rows}
    # The shape it replaced, run directly: same answer, more reading.
    scanned = {
        row[0]
        for row in conn.execute(
            "SELECT id FROM packs p WHERE p.id IN (SELECT pack_id FROM models WHERE printed_status = 'none')"
        )
    }
    assert scanned == {row["id"] for row in rows}


def test_search_packs_favorite_is_scoped_to_user(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "faved pack", "unit-1")
    _pack(conn, tmp_path, "other pack", "unit-2")
    owner_id = library_db.add_user(conn, "owner")
    other_id = library_db.add_user(conn, "other")
    library_db.add_mark(conn, owner_id, "favorite", pack_id=pack_id)

    rows, total = library_db.search_packs(conn, favorite=True, user_id=owner_id)
    assert total == 1 and rows[0]["id"] == pack_id

    rows_other, total_other = library_db.search_packs(conn, favorite=True, user_id=other_id)
    assert total_other == 0


def test_search_packs_wishlist_matches_any_user(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "wished pack", "unit-1")
    _pack(conn, tmp_path, "other pack", "unit-2")
    someone_id = library_db.add_user(conn, "someone")
    library_db.add_mark(conn, someone_id, "wishlist", pack_id=pack_id)

    rows, total = library_db.search_packs(conn, wishlist=True)

    assert total == 1
    assert rows[0]["id"] == pack_id


def test_search_packs_combined_filters_and_together(tmp_path):
    conn = _conn(tmp_path)
    match_id, match_model_id = _pack(conn, tmp_path, "dragon resin pack", "unit-1")
    library_db.set_pack_print_technology(conn, match_id, "resin")
    other_id, _ = _pack(conn, tmp_path, "dragon fdm pack", "unit-2")
    library_db.set_pack_print_technology(conn, other_id, "fdm")

    rows, total = library_db.search_packs(conn, any_terms=["%dragon%"], technologies=["resin"])

    assert total == 1
    assert rows[0]["id"] == match_id


def test_search_packs_pagination(tmp_path):
    conn = _conn(tmp_path)
    for i in range(5):
        _pack(conn, tmp_path, f"pack {i}", f"unit-{i}")

    page1, total = library_db.search_packs(conn, limit=2, offset=0)
    page2, _ = library_db.search_packs(conn, limit=2, offset=2)

    assert total == 5
    assert len(page1) == 2
    assert len(page2) == 2
    assert {r["id"] for r in page1}.isdisjoint({r["id"] for r in page2})


def test_the_category_filter_names_a_category_exactly(tmp_path):
    """`in:` is the category alone, and it matches the whole name rather
    than part of it: it is the key the filter row's dropdown writes, and
    that control shows a count per category, so a substring `in:` would
    return packs the count above it does not include."""
    conn = _conn(tmp_path)
    _pack(conn, tmp_path, "some pack", "unit-1")

    assert library_db.search_packs(conn, categories=["Fantasy"])[1] == 0
    # _pack puts every pack in tmp_path/stl_out/<name>, so "stl_out" is
    # the category it lands in.
    assert library_db.search_packs(conn, categories=["stl_out"])[1] == 1
    assert library_db.search_packs(conn, categories=["STL_OUT"])[1] == 1  # case-insensitive
    assert library_db.search_packs(conn, categories=["stl_"])[1] == 0  # exact, not a substring


def test_the_category_filter_no_longer_matches_a_tag(tmp_path):
    """It used to match either, which made sense only while tags were
    called secondary categories. `tag:` is theirs now."""
    conn = _conn(tmp_path)
    tagged_id, _ = _pack(conn, tmp_path, "tagged pack", "unit-1")
    _pack(conn, tmp_path, "untagged pack", "unit-2")
    library_db.add_tag_to_packs(conn, [tagged_id], "Fantasy", user_id=None)

    assert library_db.search_packs(conn, categories=["Fantasy"])[1] == 0

    rows, total = library_db.search_packs(conn, tag_terms=["%Fantasy%"])
    assert total == 1
    assert rows[0]["id"] == tagged_id




def test_delete_pack_cascades_related_rows(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "doomed pack", "unit-1")
    user_id = library_db.add_user(conn, "someone")
    library_db.record_thumbnail(conn, model_id, b"fake-png-bytes")
    library_db.add_mark(conn, user_id, "favorite", pack_id=pack_id)
    with conn:
        cur = conn.execute("INSERT INTO tags (kind, name) VALUES ('tag', 'test')")
        conn.execute("INSERT INTO pack_tags (pack_id, tag_id) VALUES (?, ?)", (pack_id, cur.lastrowid))

    library_db.delete_pack(conn, pack_id)

    assert library_db.get_pack(conn, pack_id) is None
    assert library_db.get_model(conn, model_id) is None
    assert conn.execute("SELECT COUNT(*) FROM thumbnails WHERE model_id = ?", (model_id,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM pack_tags WHERE pack_id = ?", (pack_id,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE pack_id = ?", (pack_id,)).fetchone()[0] == 0


def test_set_user_role(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "someone", role="viewer")

    library_db.set_user_role(conn, user_id, "admin")

    row = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
    assert row["role"] == "admin"


def test_printer_get_update_delete(tmp_path):
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "Old Name", "resin", volume_x_mm=1.0)

    assert library_db.get_printer(conn, printer_id)["name"] == "Old Name"
    assert library_db.get_printer(conn, 999999) is None

    library_db.set_printer_name(conn, printer_id, "New Name")
    library_db.set_printer_type(conn, printer_id, "fdm")
    for axis in ("x", "y", "z"):
        library_db.set_printer_volume(conn, printer_id, axis, 200.0)
    library_db.set_printer_text(conn, printer_id, "area", "Shed")
    updated = library_db.get_printer(conn, printer_id)
    assert updated["name"] == "New Name"
    assert updated["printer_type"] == "fdm"
    assert updated["volume_x_mm"] == 200.0
    assert updated["volume_z_mm"] == 200.0
    assert updated["area"] == "Shed"

    # A name another printer already has is the database's refusal, not
    # a silent no-op - the route turns it into a sentence.
    other = library_db.add_printer(conn, "Taken", "fdm")
    with pytest.raises(sqlite3.IntegrityError):
        library_db.set_printer_name(conn, other, "New Name")

    assert library_db.remove_printer(conn, printer_id) == 0
    assert library_db.get_printer(conn, printer_id) is None


def test_delete_printer_nulls_model_reference(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "printed pack", "unit-1")
    printer_id = library_db.add_printer(conn, "My Printer", "fdm")
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id)

    assert library_db.remove_printer(conn, printer_id) == 0

    model = library_db.get_model(conn, model_id)
    assert model["printer_id"] is None
    assert model["printed_status"] == "successful"


def test_toggle_mark_pack_round_trips(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "some pack", "unit-1")
    user_id = library_db.add_user(conn, "someone")

    assert library_db.toggle_mark(conn, user_id, "favorite", pack_id=pack_id) is True
    assert library_db.toggle_mark(conn, user_id, "favorite", pack_id=pack_id) is False
    assert (
        conn.execute("SELECT COUNT(*) FROM user_marks WHERE pack_id = ?", (pack_id,)).fetchone()[0] == 0
    )


def test_toggle_mark_model_round_trips(tmp_path):
    conn = _conn(tmp_path)
    _, model_id = _pack(conn, tmp_path, "some pack", "unit-1")
    user_id = library_db.add_user(conn, "someone")

    assert library_db.toggle_mark(conn, user_id, "wishlist", model_id=model_id) is True
    assert library_db.toggle_mark(conn, user_id, "wishlist", model_id=model_id) is False


def test_toggle_mark_requires_exactly_one_target(tmp_path):
    conn = _conn(tmp_path)
    user_id = library_db.add_user(conn, "someone")

    with pytest.raises(ValueError):
        library_db.toggle_mark(conn, user_id, "favorite")
    with pytest.raises(ValueError):
        library_db.toggle_mark(conn, user_id, "favorite", pack_id=1, model_id=1)


def test_pack_marks_for_user(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "some pack", "unit-1")
    user_id = library_db.add_user(conn, "someone")

    assert library_db.pack_marks_for_user(conn, pack_id, user_id) == (False, False)

    library_db.add_mark(conn, user_id, "favorite", pack_id=pack_id)
    assert library_db.pack_marks_for_user(conn, pack_id, user_id) == (True, False)

    library_db.add_mark(conn, user_id, "wishlist", pack_id=pack_id)
    assert library_db.pack_marks_for_user(conn, pack_id, user_id) == (True, True)


def test_wishes_for_packs_says_who_wished_each_pack_and_its_models(tmp_path):
    """The shared wishlist's attribution, for the card's line:
    everyone's wishes, the pack's own apart from its models', and
    nothing for a pack no wish touches."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "pack one", "unit-1")
    other_pack_id, other_model_id = _pack(conn, tmp_path, "pack two", "unit-2")
    plain_id, _ = _pack(conn, tmp_path, "pack three", "unit-3")
    alice = library_db.add_user(conn, "alice")
    bob = library_db.add_user(conn, "Bob")
    library_db.add_mark(conn, bob, "wishlist", pack_id=pack_id)
    library_db.add_mark(conn, alice, "wishlist", pack_id=pack_id)
    library_db.add_mark(conn, alice, "wishlist", model_id=other_model_id)
    library_db.add_mark(conn, bob, "wishlist", model_id=other_model_id)
    # A favorite is no wish.
    library_db.add_mark(conn, alice, "favorite", pack_id=plain_id)

    wishes = library_db.wishes_for_packs(conn, [pack_id, other_pack_id, plain_id])

    assert wishes == {
        pack_id: library_db.PackWishes(pack_by=("alice", "Bob")),
        other_pack_id: library_db.PackWishes(models=(("model.stl", "alice"), ("model.stl", "Bob"))),
    }
    assert library_db.wishes_for_packs(conn, []) == {}


def test_wishes_for_packs_starts_from_the_marks(tmp_path):
    """From the page's packs to their models would walk every model of
    the biggest packs at the target library: the model wishes are found
    from the marks, each model by its id."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "pack one", "unit-1")
    asked: list[str] = []
    conn.set_trace_callback(asked.append)
    library_db.wishes_for_packs(conn, [pack_id])
    conn.set_trace_callback(None)
    (query,) = [sql for sql in asked if "um.model_id IS NOT NULL" in sql]

    steps = [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}")]

    assert steps[0].startswith(("SCAN um", "SEARCH um")), steps
    assert any(step.startswith("SEARCH m USING INTEGER PRIMARY KEY") for step in steps), steps


def test_search_packs_favorite_matches_model_level_mark(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "model favorited pack", "unit-1")
    user_id = library_db.add_user(conn, "someone")
    library_db.add_mark(conn, user_id, "favorite", model_id=model_id)

    rows, total = library_db.search_packs(conn, favorite=True, user_id=user_id)

    assert total == 1
    assert rows[0]["id"] == pack_id


def test_search_packs_wishlist_matches_model_level_mark(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "model wishlisted pack", "unit-1")
    user_id = library_db.add_user(conn, "someone")
    library_db.add_mark(conn, user_id, "wishlist", model_id=model_id)

    rows, total = library_db.search_packs(conn, wishlist=True)

    assert total == 1
    assert rows[0]["id"] == pack_id


# --- search_packs: the negative marks ---
#
# One test per row of the truth table in search_packs' docstring. The
# whole point of this block is that favorite and wishlist are NOT
# symmetric - a favorite is per-user, a wishlist is shared - so a single
# shared test would pass while one of the two meanings was wrong.


def test_fav_no_excludes_a_pack_i_favorited(tmp_path):
    conn = _conn(tmp_path)
    mine_id, _ = _pack(conn, tmp_path, "faved pack", "unit-1")
    plain_id, _ = _pack(conn, tmp_path, "plain pack", "unit-2")
    me = library_db.add_user(conn, "me")
    library_db.add_mark(conn, me, "favorite", pack_id=mine_id)

    rows, total = library_db.search_packs(conn, favorite=False, user_id=me)

    assert total == 1
    assert rows[0]["id"] == plain_id


def test_fav_no_still_includes_a_pack_only_someone_else_favorited(tmp_path):
    """The asymmetry that a single-user test cannot see.

    fav:no means "not favorited BY ME". Another account's favorite is
    none of my business - if this ever starts excluding it, the filter
    has silently become global and the household scenario the two-tier
    accounts exist for is broken (architecture.md, "Print technology,
    printed status, marks").
    """
    conn = _conn(tmp_path)
    theirs_id, _ = _pack(conn, tmp_path, "their faved pack", "unit-1")
    me = library_db.add_user(conn, "me")
    them = library_db.add_user(conn, "them")
    library_db.add_mark(conn, them, "favorite", pack_id=theirs_id)

    mine, _ = library_db.search_packs(conn, favorite=False, user_id=me)
    theirs, _ = library_db.search_packs(conn, favorite=False, user_id=them)

    assert [row["id"] for row in mine] == [theirs_id]
    assert theirs == []


def test_fav_no_respects_a_model_level_mark(tmp_path):
    """NOT (pack-level OR model-level), not NOT (pack-level).

    Dropping the model arm from the negation is invisible in the positive
    direction, which is why it gets its own test here.
    """
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "model favorited pack", "unit-1")
    plain_id, _ = _pack(conn, tmp_path, "plain pack", "unit-2")
    me = library_db.add_user(conn, "me")
    library_db.add_mark(conn, me, "favorite", model_id=model_id)

    rows, total = library_db.search_packs(conn, favorite=False, user_id=me)

    assert total == 1
    assert rows[0]["id"] == plain_id


def test_wish_no_excludes_a_pack_anyone_wishlisted(tmp_path):
    """The wishlist half of the asymmetry: shared, so ANY user's mark
    takes a pack out of wish:no - including one belonging to an account
    that is not the one searching."""
    conn = _conn(tmp_path)
    wished_id, _ = _pack(conn, tmp_path, "wished pack", "unit-1")
    plain_id, _ = _pack(conn, tmp_path, "plain pack", "unit-2")
    me = library_db.add_user(conn, "me")
    them = library_db.add_user(conn, "them")
    library_db.add_mark(conn, them, "wishlist", pack_id=wished_id)

    rows, total = library_db.search_packs(conn, wishlist=False, user_id=me)

    assert total == 1
    assert rows[0]["id"] == plain_id


def test_wish_no_respects_a_model_level_mark(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "model wishlisted pack", "unit-1")
    plain_id, _ = _pack(conn, tmp_path, "plain pack", "unit-2")
    someone = library_db.add_user(conn, "someone")
    library_db.add_mark(conn, someone, "wishlist", model_id=model_id)

    rows, total = library_db.search_packs(conn, wishlist=False, user_id=someone)

    assert total == 1
    assert rows[0]["id"] == plain_id


def test_none_means_no_filter_at_all(tmp_path):
    """The third state, which is what False used to collapse into."""
    conn = _conn(tmp_path)
    faved_id, _ = _pack(conn, tmp_path, "faved pack", "unit-1")
    _pack(conn, tmp_path, "plain pack", "unit-2")
    me = library_db.add_user(conn, "me")
    library_db.add_mark(conn, me, "favorite", pack_id=faved_id)

    _, total = library_db.search_packs(conn, favorite=None, wishlist=None, user_id=me)

    assert total == 2


def test_favorite_filtering_without_a_user_id_raises(tmp_path):
    """Rather than quietly searching every account's favorites - the
    same argument categorize_into_stl_out makes for requiring its roots."""
    conn = _conn(tmp_path)
    _pack(conn, tmp_path, "pack", "unit-1")

    for value in (True, False):
        with pytest.raises(ValueError, match="per-user"):
            library_db.search_packs(conn, favorite=value)


def test_fav_yes_and_fav_no_partition_the_library(tmp_path):
    """The property the bug broke, stated directly: every pack is in
    exactly one of the two results."""
    conn = _conn(tmp_path)
    faved_id, _ = _pack(conn, tmp_path, "faved pack", "unit-1")
    a_id, _ = _pack(conn, tmp_path, "plain a", "unit-2")
    b_id, _ = _pack(conn, tmp_path, "plain b", "unit-3")
    me = library_db.add_user(conn, "me")
    library_db.add_mark(conn, me, "favorite", pack_id=faved_id)

    yes, yes_total = library_db.search_packs(conn, favorite=True, user_id=me)
    no, no_total = library_db.search_packs(conn, favorite=False, user_id=me)

    assert yes_total + no_total == 3
    assert {row["id"] for row in yes} == {faved_id}
    assert {row["id"] for row in no} == {a_id, b_id}


# --- adopt_pack (execution/reconcile.py's insert path) ---


def _adopt(conn, tmp_path, *, name="adopted-pack", unit_id="adopted-abc", model_rows=()):
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True, exist_ok=True)
    return library_db.adopt_pack(
        conn,
        unit_id=unit_id,
        display_name=name,
        stl_out_path=str(dest),
        run_id="reconcile-20260827T000000Z",
        accepted_at="2026-08-25T10:00:00+00:00",
        print_technology=None,
        dest_manifest_hash="deadbeef",
        model_rows=model_rows,
    )


def test_adopt_pack_inserts_a_pack_with_adopted_provenance(tmp_path):
    conn = _conn(tmp_path)

    pack_id = _adopt(conn, tmp_path, model_rows=[("model.stl", "stl", 5), ("sub/part.3mf", "3mf", 9)])

    pack = conn.execute("SELECT * FROM packs WHERE id = ?", (pack_id,)).fetchone()
    assert pack["kind"] == "adopted"
    assert pack["source_names"] == "[]"
    assert pack["accepted_at"] == "2026-08-25T10:00:00+00:00"
    assert pack["marketing_strings_db_version"] is None
    # Never fabricated from the destination manifest - see adopt_pack's docstring.
    assert pack["source_hash"] is None
    assert pack["dest_manifest_hash"] == "deadbeef"
    assert sorted(m["relative_path"] for m in library_db.list_models(conn, pack_id)) == [
        "model.stl",
        "sub/part.3mf",
    ]


def test_adopt_pack_rejects_a_duplicate_unit_id_without_leaving_partial_rows(tmp_path):
    conn = _conn(tmp_path)
    _adopt(conn, tmp_path, name="first", unit_id="adopted-same")

    with pytest.raises(library_db.PackConflictError):
        _adopt(
            conn,
            tmp_path,
            name="second",
            unit_id="adopted-same",
            model_rows=[("model.stl", "stl", 5)],
        )

    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1
    # The rollback must take the models with it - a stranded models row
    # attached to the wrong pack is the exact failure adopt_pack exists
    # to make unreachable.
    assert conn.execute("SELECT COUNT(*) FROM models").fetchone()[0] == 0


def test_adopt_pack_rejects_a_duplicate_stl_out_path(tmp_path):
    conn = _conn(tmp_path)
    _adopt(conn, tmp_path, name="same-place", unit_id="adopted-one")

    with pytest.raises(library_db.PackConflictError):
        _adopt(conn, tmp_path, name="same-place", unit_id="adopted-two")

    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1


def test_find_pack_by_stl_out_path(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _adopt(conn, tmp_path, name="findable")

    found = library_db.find_pack_by_stl_out_path(conn, str(tmp_path / "stl_out" / "findable"))
    assert found is not None and found["id"] == pack_id
    assert library_db.find_pack_by_stl_out_path(conn, "/nowhere") is None


# --- the resync helpers ---


def test_resync_helpers_add_delete_and_resize_model_rows(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _adopt(conn, tmp_path, model_rows=[("keep.stl", "stl", 5), ("gone.stl", "stl", 7)])

    library_db.add_model(conn, pack_id, "new.stl", "stl", 3)
    library_db.delete_model(conn, pack_id, "gone.stl")
    library_db.model_file_changed(conn, pack_id, "keep.stl", 99)
    library_db.set_pack_dest_manifest_hash(conn, pack_id, "newhash")

    models = {m["relative_path"]: m for m in library_db.list_models(conn, pack_id)}
    assert sorted(models) == ["keep.stl", "new.stl"]
    assert models["keep.stl"]["size_bytes"] == 99
    assert conn.execute("SELECT dest_manifest_hash FROM packs WHERE id = ?", (pack_id,)).fetchone()[0] == "newhash"


def test_a_changed_file_lets_go_of_its_pictures_until_a_render_writes_the_preview(tmp_path):
    """In the library: a changed file loses its thumbnail and any
    failure, and its preview stays marked stale until a render has
    written over it - not when a read-only library could only take the
    thumbnail."""
    conn = _conn(tmp_path)
    pack_id = _adopt(conn, tmp_path, model_rows=[("shape.stl", "stl", 5)])
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, b"cube", preview_owed=True)

    def state():
        row = library_db.get_model(conn, model_id)
        return library_db.get_thumbnail_data(conn, model_id), row["preview_owed"], row["preview_stale"]

    library_db.model_file_changed(conn, pack_id, "shape.stl", 9)
    assert library_db.get_model(conn, model_id)["size_bytes"] == 9
    assert state() == (None, 0, 1)

    library_db.record_thumbnail_failure(conn, model_id, "render_error", "a bad file")
    library_db.model_file_changed(conn, pack_id, "shape.stl", 11)
    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0

    library_db.record_thumbnail(conn, model_id, b"pyramid", preview_owed=True)
    assert state() == (b"pyramid", 1, 1)
    library_db.record_thumbnail(conn, model_id, b"pyramid", preview_written=True)
    assert state() == (b"pyramid", 0, 0)


def test_a_preview_the_archive_carried_in_is_never_marked_stale(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _adopt(conn, tmp_path, model_rows=[("parts/arm.stl", "stl", 5), ("parts/leg.stl", "stl", 5)])
    library_db.record_pack_original_images(conn, pack_id, ["parts/_img_/arm.png"])

    library_db.model_file_changed(conn, pack_id, "parts/arm.stl", 9)
    library_db.model_file_changed(conn, pack_id, "parts/leg.stl", 9)

    stale = {m["relative_path"]: m["preview_stale"] for m in library_db.list_models(conn, pack_id)}
    assert stale == {"parts/arm.stl": 0, "parts/leg.stl": 1}
    assert library_db.preview_is_authors(conn, pack_id, "parts/arm.stl")
    assert not library_db.preview_is_authors(conn, pack_id, "parts/leg.stl")


# --- detect_resin_signal_from_names, fed from a real pack_scan walk ---


@pytest.mark.parametrize(
    "tree, expected",
    [
        ({"body.stl": b"x"}, False),
        ({"dragon.lys": b"x"}, True),
        ({"model.chitubox": b"x"}, True),
        ({"Presupported/body.stl": b"x"}, True),
        ({"body_supported.stl": b"x"}, True),
        ({"deep/nested/thing.lys": b"x"}, True),
    ],
)
def test_detect_resin_signal_from_names_reads_a_real_tree_through_pack_scan(tmp_path, tree, expected):
    """The Presupported/ case is why entry_names carries DIRECTORY
    names as well as file names - a files-only scan would answer False
    for a folder full of plainly-named STLs, which is a very common
    real shape."""
    pack = tmp_path / "stl_out" / "plainname"
    pack.mkdir(parents=True)
    for relative_path, data in tree.items():
        target = pack / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    scan = scan_pack(pack)
    from_names = library_db.detect_resin_signal_from_names(pack.name, scan.entry_names, scan.file_exts)

    assert from_names is expected


def test_connection_survives_being_used_from_another_thread(tmp_path):
    """Regression: FastAPI hands a sync generator dependency's connection
    (webui/deps.py's get_db) to dependent sync callables through separate
    run_in_threadpool calls, which are free to land on a different anyio
    worker. sqlite3's default check_same_thread=True rejected that,
    producing 28 real HTTP 500s. connect() must return a connection that
    survives the handoff."""
    conn = _conn(tmp_path)
    result: dict[str, object] = {}

    def other_thread() -> None:
        try:
            result["rows"] = conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0]
        except Exception as e:  # noqa: BLE001 - the assertion below reports it
            result["error"] = e

    t = threading.Thread(target=other_thread)
    t.start()
    t.join()

    assert "error" not in result, result.get("error")
    assert result["rows"] == 0


# --- thumbnail_failures, schema 12 -------------------


def _model_with_no_thumbnail(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    return conn, pack_id, library_db.list_models(conn, pack_id)[0]["id"]


def test_record_thumbnail_failure_keeps_only_the_most_recent_attempt(tmp_path):
    """The row describes the LAST attempt, not the first: a reason that
    changes between runs is information, and two rows for one model
    would just double-count in the summary."""
    conn, _pack_id, model_id = _model_with_no_thumbnail(tmp_path)

    library_db.record_thumbnail_failure(conn, model_id, "no_geometry", "0 triangles")
    library_db.record_thumbnail_failure(conn, model_id, "unreadable", "ValueError: boom")

    rows = conn.execute("SELECT reason, detail FROM thumbnail_failures").fetchall()
    assert len(rows) == 1
    assert (rows[0]["reason"], rows[0]["detail"]) == ("unreadable", "ValueError: boom")


def test_recording_a_thumbnail_clears_the_recorded_failure(tmp_path):
    """A model that renders is not a model that failed. Without this the
    summary would keep counting a defect that has already been fixed."""
    conn, _pack_id, model_id = _model_with_no_thumbnail(tmp_path)
    library_db.record_thumbnail_failure(conn, model_id, "no_geometry", "0 triangles")

    library_db.record_thumbnail(conn, model_id, b"fake-png-bytes")

    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0


def test_a_recorded_failure_does_not_hide_the_model_from_the_next_backfill(tmp_path):
    """The deliberate non-feature. A file can fail for a reason that
    looks permanent and render fine after a change to the drawing; a
    query that joined against this table would keep it broken forever,
    silently."""
    conn, _pack_id, model_id = _model_with_no_thumbnail(tmp_path)
    library_db.record_thumbnail_failure(conn, model_id, "unreadable", "ValueError: boom")

    missing = library_db.list_models_missing_thumbnails(conn, ("stl",))

    assert [row["id"] for row in missing] == [model_id]


def test_deleting_a_model_cascades_to_its_recorded_failure(tmp_path):
    conn, pack_id, model_id = _model_with_no_thumbnail(tmp_path)
    library_db.record_thumbnail_failure(conn, model_id, "unreadable", "ValueError: boom")

    library_db.delete_model(conn, pack_id, "model.stl")

    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0


def test_the_log_says_when_a_database_is_being_updated_and_when_it_is(tmp_path, caplog):
    """The server answers nobody until it is done, so the container's log is
    where a person looks. A new database and one that needs nothing say
    nothing."""
    caplog.set_level("INFO")
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    library_db.initialize_schema(conn)
    assert "database" not in caplog.text
    conn.execute(f"PRAGMA user_version = {library_db._SCHEMA_VERSION - 1}")

    library_db.initialize_schema(conn)

    said = [record.getMessage() for record in caplog.records]
    assert said[0] == (
        "Updating the database for this version. This can take a few minutes with a large library."
    )
    assert said[-1] == "The database is updated."
    conn.close()


def test_a_database_at_schema_11_migrates_without_losing_thumbnails(tmp_path):
    """The real database in this installation was at 11 with 10,682
    renderable models in it. Every schema since has been a pure CREATE
    TABLE (12 added thumbnail_failures, 13 pack_covers), and the
    replay-safety guarantee at the top of library_db.py is what makes
    that enough - but a migration that quietly dropped thumbnails would
    cost hours of re-rendering, so it is proven rather than assumed.

    Asserted against _SCHEMA_VERSION rather than a literal: what this
    guards is "an old database reaches the current schema with its
    expensive data intact", which does not change meaning when the
    number does.
    """
    conn, _pack_id, model_id = _model_with_no_thumbnail(tmp_path)
    library_db.record_thumbnail(conn, model_id, b"expensive-to-regenerate")
    conn.execute("DROP TABLE thumbnail_failures")
    conn.execute("DROP TABLE pack_covers")
    conn.execute("PRAGMA user_version = 11")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    assert library_db.get_thumbnail_data(conn, model_id) == b"expensive-to-regenerate"
    library_db.record_thumbnail_failure(conn, model_id, "unreadable", "boom")
    assert [row["reason"] for row in conn.execute("SELECT reason FROM thumbnail_failures")] == ["unreadable"]


_SCHEMA_13_PACK_COVERS = """
CREATE TABLE pack_covers (
    pack_id INTEGER PRIMARY KEY REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('named', 'only_image', 'admin')),
    source_sha1 TEXT NOT NULL,
    thumbnail_data BLOB,
    generated_at TEXT
)
"""


def test_a_schema_13_database_gains_the_new_cover_rules_without_losing_a_thing(tmp_path):
    """Schema 14 widens `pack_covers.source`, and SQLite cannot ALTER a
    CHECK constraint - so the table is rebuilt, and a rebuild is exactly
    the operation that silently loses data.

    Two things must survive it and neither is re-derivable cheaply. An
    'admin' cover is a PERSON'S decision: no rule reproduces it, so
    dropping the row would quietly undo the one part of this table that
    was chosen rather than computed. And the rendered bytes are ~12 kB of
    JPEG per pack, which at the library's real scale is a backfill pass
    nobody asked for - they now land in the attached store rather than in
    the column, and this walks a database through BOTH migrations at
    once.
    """
    conn, pack_id, _model_id = _model_with_no_thumbnail(tmp_path)
    conn.execute("DROP TABLE pack_covers")
    conn.execute(_SCHEMA_13_PACK_COVERS)
    conn.execute(
        "INSERT INTO pack_covers (pack_id, relative_path, source, source_sha1, thumbnail_data, generated_at) "
        "VALUES (?, 'chosen.jpg', 'admin', 'deadbeef', ?, '2026-08-30T00:00:00Z')",
        (pack_id, b"expensive-to-rerender"),
    )
    conn.commit()
    conn.execute("PRAGMA user_version = 13")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    row = library_db.get_pack_cover(conn, pack_id)
    assert row["relative_path"] == "chosen.jpg"
    assert row["source"] == "admin"
    assert row["generated_at"] == "2026-08-30T00:00:00Z"
    # The bytes moved out of the column and into thumbnails.db, intact.
    assert "thumbnail_data" not in row.keys()
    assert library_db.get_pack_cover_data(conn, pack_id) == b"expensive-to-rerender"
    # The point of the rebuild: the two new rules are now storable, and
    # the index the sweep looks through came back with the table.
    assert library_db.set_pack_cover(conn, pack_id, "1.jpg", "first_image", "abc123") is False
    conn.execute("DELETE FROM pack_covers")
    assert library_db.set_pack_cover(conn, pack_id, "Renders/1.jpg", "deep_image", "abc123") is True
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_pack_covers_sha1" in indexes


_SCHEMA_17_PACK_COVERS = """
CREATE TABLE pack_covers (
    pack_id INTEGER PRIMARY KEY REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('named', 'only_image', 'first_image', 'deep_image', 'admin')),
    source_sha1 TEXT NOT NULL,
    thumbnail_data BLOB,
    generated_at TEXT
)
"""


def _a_database_at_schema_17(tmp_path):
    """A real pack with a cover, on the pack_covers shape schema 18
    rebuilds - the state the video migration starts from."""
    conn, pack_id, _model_id = _model_with_no_thumbnail(tmp_path)
    conn.execute("DROP TABLE pack_covers")
    conn.execute(_SCHEMA_17_PACK_COVERS)
    conn.execute(
        "INSERT INTO pack_covers (pack_id, relative_path, source, source_sha1, generated_at) "
        "VALUES (?, 'chosen.jpg', 'admin', 'deadbeef', '2026-08-30T00:00:00Z')",
        (pack_id,),
    )
    conn.commit()
    conn.execute("PRAGMA user_version = 17")
    return conn, pack_id


def _deny_dropping(conn, table):
    """Stop the ladder exactly where a killed process would stop it:
    after `CREATE TABLE <table>_recreate` and before `DROP TABLE
    <table>`."""

    def authorizer(action, arg1, _arg2, _dbname, _source):
        if action == sqlite3.SQLITE_DROP_TABLE and arg1 == table:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)


def test_a_table_rebuild_interrupted_once_still_opens_afterwards(tmp_path):
    """`with conn:` does NOT open a transaction for DDL under Python's
    legacy mode, so every statement of the migration ladder used to
    commit on its own - and a rebuild interrupted between its CREATE and
    its DROP committed `pack_covers_recreate`, left the sqlite_master
    guard still reading false, and failed with "table
    pack_covers_recreate already exists" on EVERY later start. Two things
    now prevent that: the ladder is a real transaction, so the
    half-rebuild is rolled back; and the rebuild drops a leftover before
    creating its own, so a database already stuck this way repairs
    itself."""
    conn, pack_id = _a_database_at_schema_17(tmp_path)
    _deny_dropping(conn, "pack_covers")

    with pytest.raises(sqlite3.DatabaseError):
        library_db.initialize_schema(conn)

    conn.set_authorizer(None)
    # Rolled back whole: no half-built table, and the version still says
    # what the file actually holds.
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "pack_covers_recreate" not in tables
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 17

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    assert "video_path" in {row[1] for row in conn.execute("PRAGMA table_info(pack_covers)")}
    assert library_db.get_pack_cover(conn, pack_id)["source"] == "admin"


def test_a_database_left_with_a_recreate_table_migrates_anyway(tmp_path):
    """The other half: a database stuck by an old version - the leftover
    committed, the guard false - must not need a hand-written DROP to
    ever open again."""
    conn, pack_id = _a_database_at_schema_17(tmp_path)
    conn.execute("CREATE TABLE pack_covers_recreate (pack_id INTEGER PRIMARY KEY)")
    conn.commit()

    library_db.initialize_schema(conn)  # used to raise "already exists", forever

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "pack_covers_recreate" not in tables
    assert library_db.get_pack_cover(conn, pack_id)["relative_path"] == "chosen.jpg"


def test_macos_metadata_is_never_recorded_as_a_model(tmp_path):
    # 1,188 of 11,064 real rows were these, and the two affected packs
    # reported exactly double their real model count because __MACOSX
    # mirrors the real tree file for file.
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    dest = tmp_path / "stl_out" / "pack"
    (dest / "model.stl").write_bytes(b"solid")
    (dest / "._model.stl").write_bytes(b"fork")
    (dest / ".DS_Store").write_bytes(b"finder state")
    shadow = dest / "__MACOSX"
    shadow.mkdir()
    (shadow / "._model.stl").write_bytes(b"fork")

    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))

    assert sorted(m["relative_path"] for m in library_db.list_models(conn, pack_id)) == ["model.stl"]


def _seeded_pack(conn, tmp_path, name, unit_id, models):
    """A recorded pack with `models` files on disk, returning its id and
    its models keyed by relative_path."""
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    for relative_path in models:
        (dest / relative_path).write_bytes(b"x")
    record = UnitRecord(
        unit_id=unit_id,
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    return pack_id, {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}


def test_pack_list_stats_answers_a_whole_page_in_one_call(tmp_path):
    conn = _conn(tmp_path)
    big, big_models = _seeded_pack(conn, tmp_path, "big", "unit-1", ["a.stl", "b.stl", "c.stl"])
    small, small_models = _seeded_pack(conn, tmp_path, "small", "unit-2", ["only.stl"])
    library_db.record_thumbnail(conn, big_models["a.stl"], b"png")
    library_db.record_thumbnail(conn, big_models["c.stl"], b"png")
    user_id = library_db.add_user(conn, "Alice")
    library_db.add_mark(conn, user_id, "favorite", pack_id=small)

    stats = library_db.pack_list_stats(conn, [big, small], user_id)

    assert stats[big]["model_count"] == 3
    assert stats[big]["thumb_model_id"] == big_models["a.stl"]
    assert not stats[big]["favorited"]
    assert stats[small]["model_count"] == 1
    assert stats[small]["thumb_model_id"] is None
    assert stats[small]["favorited"]


def test_pack_list_stats_reads_thumbnails_only_to_pick_the_cover_model(tmp_path):
    """A join from every model on the page into `thumbnails` counted them
    for a line the card no longer shows, and at the target library it was
    209,943 probes into pages full of image bytes. The one read left is
    the LIMIT 1 that picks the card's model, inside its own correlated
    subquery - so no plan step touching `thumbnails` may sit at the top
    level of the query."""
    conn = _conn(tmp_path)
    big, _ = _seeded_pack(conn, tmp_path, "big", "unit-1", ["a.stl", "b.stl"])
    statements = []
    conn.set_trace_callback(statements.append)
    library_db.pack_list_stats(conn, [big], None)
    conn.set_trace_callback(None)
    sql = next(statement for statement in statements if "FROM packs p" in statement)

    plan = [(row[0], row[1], row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]

    top_level = {node for node, parent, _ in plan if parent == 0}
    assert not [text for node, _, text in plan if node in top_level and " t" in text.split(" USING")[0]], plan
    assert not [text for _, _, text in plan if text.startswith(("SEARCH t ", "SCAN t "))], plan
    # The moment the card's thumbnail was drawn, for its address: out of
    # the index that holds it, and for the model already picked - which is
    # picked once.
    assert [text for _, _, text in plan if text.startswith("SEARCH ts ")] == [
        "SEARCH ts USING COVERING INDEX idx_thumbnails_present (model_id=?)"
    ], plan
    assert sum(text.startswith("SEARCH m2 ") for _, _, text in plan) == 1, plan


def test_thumbnail_counts_by_pack_counts_the_whole_library_in_one_query(tmp_path):
    """What the CLI's `library` listing prints now that the pack card no
    longer carries the number."""
    conn = _conn(tmp_path)
    big, big_models = _seeded_pack(conn, tmp_path, "big", "unit-1", ["a.stl", "b.stl", "c.stl"])
    small, _ = _seeded_pack(conn, tmp_path, "small", "unit-2", ["only.stl"])
    library_db.record_thumbnail(conn, big_models["a.stl"], b"png")
    library_db.record_thumbnail(conn, big_models["c.stl"], b"png")

    assert library_db.thumbnail_counts_by_pack(conn) == {big: 2}


def test_asking_which_models_have_thumbnails_never_touches_a_thumbnail_page(tmp_path):
    """images.idx_thumbnails_present answers "is there one" out of the
    index alone, where SQLite's own choice is a rowid probe onto a leaf
    that holds image bytes - so the three queries that ask it of many
    models name the index."""
    conn = _conn(tmp_path)
    _seeded_pack(conn, tmp_path, "big", "unit-1", ["a.stl"])
    statements = []
    conn.set_trace_callback(statements.append)
    library_db.count_models_missing_thumbnails(conn, ("stl",))
    library_db.list_models_missing_thumbnails(conn, ("stl",))
    library_db.thumbnail_counts_by_pack(conn)
    conn.set_trace_callback(None)

    asked = [sql for sql in statements if "thumbnails" in sql]
    assert len(asked) == 3
    for sql in asked:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("COVERING INDEX idx_thumbnails_present" in step for step in plan), (sql, plan)


def test_a_rebuilt_thumbnails_file_gets_its_index_back(tmp_path):
    """INDEXED BY fails outright if the index is missing, so the index
    must come back wherever the table does - including a thumbnails.db
    deleted to reclaim space, which the next start recreates."""
    conn = _conn(tmp_path)
    conn.close()
    library_db.images_db_path(tmp_path).unlink()

    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    assert library_db.count_models_missing_thumbnails(conn, ("stl",)) == 0
    names = {row[0] for row in conn.execute("SELECT name FROM images.sqlite_master WHERE type = 'index'")}
    assert "idx_thumbnails_present" in names


def test_pack_list_stats_keeps_a_pack_with_no_models(tmp_path):
    """A LEFT JOIN, not a JOIN: an empty pack has to stay on the page
    rather than silently vanishing from the listing."""
    conn = _conn(tmp_path)
    empty, _ = _seeded_pack(conn, tmp_path, "empty", "unit-1", [])

    stats = library_db.pack_list_stats(conn, [empty])

    assert stats[empty]["model_count"] == 0
    assert stats[empty]["thumb_model_id"] is None


def test_pack_list_stats_counts_only_pack_level_favorites_of_this_user(tmp_path):
    """pack_marks_for_user's contract, preserved: a favorite on one of the
    pack's MODELS is not the pack itself being favorited - and another
    user's mark is not this user's."""
    conn = _conn(tmp_path)
    pack_id, models = _seeded_pack(conn, tmp_path, "pack", "unit-1", ["a.stl"])
    alice = library_db.add_user(conn, "Alice")
    bob = library_db.add_user(conn, "Bob")
    library_db.add_mark(conn, alice, "favorite", model_id=models["a.stl"])
    library_db.add_mark(conn, bob, "favorite", pack_id=pack_id)

    assert not library_db.pack_list_stats(conn, [pack_id], alice)[pack_id]["favorited"]
    assert library_db.pack_list_stats(conn, [pack_id], bob)[pack_id]["favorited"]
    # user_id=None is "no user at all" - what the CLI's listing passes.
    assert not library_db.pack_list_stats(conn, [pack_id])[pack_id]["favorited"]


def test_pack_list_stats_picks_the_same_thumbnail_as_the_detail_page(tmp_path):
    """The invariant that keeps a pack's card and its detail page showing
    one image. They are computed by different queries - an aggregate here,
    a single-pack lookup there - so nothing but a test stops them
    drifting. Seeded so the answer is not simply 'the first model': the
    alphabetically-first model has no thumbnail."""
    conn = _conn(tmp_path)
    pack_id, models = _seeded_pack(conn, tmp_path, "pack", "unit-1", ["a.stl", "b.stl", "c.stl"])
    library_db.record_thumbnail(conn, models["b.stl"], b"png")
    library_db.record_thumbnail(conn, models["c.stl"], b"png")

    from_page = library_db.pack_list_stats(conn, [pack_id])[pack_id]["thumb_model_id"]

    assert from_page == library_db.get_first_thumbnailed_model_id(conn, pack_id)
    # The rule itself: the alphabetically first THUMBNAILED model, never
    # the un-thumbnailed one that happens to sort ahead of it.
    assert from_page == models["b.stl"]
    assert from_page != models["a.stl"]


def test_the_representative_model_is_alphabetical_not_whatever_id_it_got(tmp_path):
    """The real defect, in the shape it was reported in.

    `models.id` follows the order pack_scan's os.walk produced, which is
    filesystem order. The live `martillo` pack holds `01-…GrayParts`,
    `02-…WhiteParts` and `03-…BlackParts` and its card showed `03-` - the
    LAST of the three - because that file happened to be walked first.

    Ids are assigned explicitly here rather than through
    record_accepted_unit, because the whole point is a fixture where id
    order and name order disagree, and a walk's order cannot be relied on
    to disagree. Both queries are checked: the card and the detail page
    must not drift apart.
    """
    conn = _conn(tmp_path)
    pack_id, _models = _seeded_pack(conn, tmp_path, "martillo", "unit-1", ["ignored.stl"])
    conn.execute("DELETE FROM models WHERE pack_id = ?", (pack_id,))
    for model_id, name in (
        (901, "03-SilverbackOtterCupLid-BlackParts.stl"),
        (902, "01-SilverbackOtterCupLid-GrayParts.stl"),
        (903, "02-SilverbackOtterCupLid-WhiteParts.stl"),
    ):
        conn.execute(
            "INSERT INTO models (id, pack_id, relative_path, ext, size_bytes) VALUES (?, ?, ?, 'stl', 1)",
            (model_id, pack_id, name),
        )
        library_db.record_thumbnail(conn, model_id, b"png")
    conn.commit()

    from_page = library_db.pack_list_stats(conn, [pack_id])[pack_id]["thumb_model_id"]

    assert from_page == 902  # 01-…GrayParts, not 901 which is 03-…BlackParts
    assert library_db.get_first_thumbnailed_model_id(conn, pack_id) == 902


def test_pack_list_stats_of_nothing_is_empty(tmp_path):
    # An empty page must not build `IN ()`, which is a syntax error.
    assert library_db.pack_list_stats(_conn(tmp_path), []) == {}


def test_migrating_to_schema_18_keeps_every_cover_and_its_rendered_bytes(tmp_path):
    """Rehearsed against a copy of the live 241-pack database before
    shipping: 120 covers, 119 of them rendered, 11 of them a person's
    explicit `admin` choice - the one thing in this database no rule can
    reproduce. SQLite cannot ALTER a CHECK in place, so adding 'video'
    to it means rebuilding the table, and a rebuild that dropped the
    blobs would be a silent re-render of the whole library.
    """
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    try:
        conn.execute(
            "INSERT INTO packs (id, unit_id, display_name, kind, stl_out_path, source_names, run_id, accepted_at) "
            "VALUES (1, 'u1', 'Pack', 'single_archive', '/stl_out/Pack', '[]', 'r1', '2026-08-30T00:00:00Z')"
        )
        # A schema-17 pack_covers, and a row in it.
        conn.executescript(
            """
            DROP TABLE pack_covers;
            CREATE TABLE pack_covers (
                pack_id INTEGER PRIMARY KEY REFERENCES packs(id) ON DELETE CASCADE,
                relative_path TEXT NOT NULL,
                source TEXT NOT NULL CHECK (
                    source IN ('named', 'only_image', 'first_image', 'deep_image', 'admin')
                ),
                source_sha1 TEXT NOT NULL,
                thumbnail_data BLOB,
                generated_at TEXT
            );
            INSERT INTO pack_covers VALUES (1, 'chosen.jpg', 'admin', 'sha', X'FFD8FF', '2026-08-30T00:00:00Z');
            """
        )
        conn.execute("PRAGMA user_version = 17")
        conn.commit()

        library_db.initialize_schema(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
        row = conn.execute("SELECT * FROM pack_covers WHERE pack_id = 1").fetchone()
        assert row["source"] == "admin"
        assert row["relative_path"] == "chosen.jpg"
        assert row["generated_at"] == "2026-08-30T00:00:00Z"
        # Schema 19 moved the bytes to thumbnails.db in the same pass.
        assert library_db.get_pack_cover_data(conn, 1) == b"\xff\xd8\xff"
        # The new column exists and is NULL for everything that predates it.
        assert row["video_path"] is None
        # The index went with the old table and has to come back, or the
        # vendor-logo sweep's lookup is a scan on a migrated database.
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_pack_covers_sha1'"
        ).fetchone()
    finally:
        conn.close()


def test_schema_18_accepts_a_video_cover(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    try:
        conn.execute(
            "INSERT INTO packs (id, unit_id, display_name, kind, stl_out_path, source_names, run_id, accepted_at) "
            "VALUES (1, 'u1', 'Pack', 'single_archive', '/stl_out/Pack', '[]', 'r1', '2026-08-30T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO pack_covers (pack_id, relative_path, source, source_sha1, video_path) "
            "VALUES (1, '_img_/p.poster.jpg', 'video', 'sha', 'p.mp4')"
        )
        conn.commit()
        assert conn.execute("SELECT video_path FROM pack_covers").fetchone()[0] == "p.mp4"
    finally:
        conn.close()


# --- Paging, folder scoping and the folder tree ---


def _tree_pack(conn, tmp_path, relatives, name="tree pack"):
    dest = tmp_path / "stl_out" / name
    for relative in relatives:
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(b"x")
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(
        conn, "run-1", record, scan_pack(Path(record.destination_path))
    )


_TREE = (
    "loose.stl",
    "Chaos/a.stl",
    "Chaos/Deep/b.stl",
    "Chaos/Deep/c.stl",
    "Chaos/Deep/Deeper/d.stl",
    "Tau/e.stl",
)


def test_folder_children_is_one_level_with_subtree_counts(tmp_path):
    """The biggest pack in the reference library holds 39,937 models in
    3,679 folders, so the block draws one level - and each entry counts
    everything BENEATH it, or a folder whose models are all one step
    further down would read as empty."""
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, _TREE)

    children, files_here = library_db.folder_children(conn, pack_id)

    assert [(c.name, c.path, c.file_count) for c in children] == [
        ("Chaos", "Chaos", 4),
        ("Tau", "Tau", 1),
    ]
    assert files_here == 1  # loose.stl


def test_folder_children_descends(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, _TREE)

    children, files_here = library_db.folder_children(conn, pack_id, "Chaos")

    assert [(c.path, c.file_count) for c in children] == [("Chaos/Deep", 3)]
    assert files_here == 1  # Chaos/a.stl


def test_a_folder_scopes_to_its_whole_subtree(tmp_path):
    """What makes it navigation rather than a filter: opening a folder
    shows what is under it, not the handful of files directly in it."""
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, _TREE)
    owner = library_db.add_user(conn, "owner")

    rows = library_db.list_models_with_marks(conn, pack_id, owner, folder="Chaos")

    assert [r["relative_path"] for r in rows] == [
        "Chaos/Deep/Deeper/d.stl",
        "Chaos/Deep/b.stl",
        "Chaos/Deep/c.stl",
        "Chaos/a.stl",
    ]
    assert library_db.count_models(conn, pack_id, folder="Chaos") == 4
    assert library_db.count_models(conn, pack_id) == 6


def test_a_folder_prefix_is_matched_case_sensitively(tmp_path):
    """LIKE would have been shorter and wrong: it is case-insensitive by
    default, so two folders differing only in case would merge."""
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, ("Tau/a.stl", "TAU/b.stl"))
    owner = library_db.add_user(conn, "owner")

    rows = library_db.list_models_with_marks(conn, pack_id, owner, folder="Tau")

    assert [r["relative_path"] for r in rows] == ["Tau/a.stl"]


def test_a_folder_name_that_is_a_prefix_of_another_does_not_pull_it_in(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, ("Tau/a.stl", "Tau Empire/b.stl"))
    owner = library_db.add_user(conn, "owner")

    rows = library_db.list_models_with_marks(conn, pack_id, owner, folder="Tau")

    assert [r["relative_path"] for r in rows] == ["Tau/a.stl"]


def test_a_search_and_a_folder_narrow_together(tmp_path):
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, _TREE)
    owner = library_db.add_user(conn, "owner")

    rows = library_db.list_models_with_marks(
        conn, pack_id, owner, name_terms=["%deep%"], folder="Chaos"
    )

    assert len(rows) == 3
    assert library_db.count_models(conn, pack_id, name_terms=["%deep%"], folder="Chaos") == 3


def test_paging_a_pack_covers_it_exactly_once(tmp_path):
    """A paged order that is not total silently repeats and drops rows
    across chunk boundaries."""
    conn = _conn(tmp_path)
    pack_id = _tree_pack(conn, tmp_path, tuple(f"m{i:03}.stl" for i in range(25)))
    owner = library_db.add_user(conn, "owner")

    seen = []
    for offset in range(0, 30, 10):
        seen += [
            r["relative_path"]
            for r in library_db.list_models_with_marks(
                conn, pack_id, owner, limit=10, offset=offset
            )
        ]

    assert seen == sorted(f"m{i:03}.stl" for i in range(25))


# --- The rendered bytes live in a second file ---


def _png_bytes(colour=(10, 20, 30), size=(4, 4)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGBA", size, (*colour, 255)).save(buf, format="PNG")
    return buf.getvalue()


def test_a_schema_18_database_moves_its_thumbnails_and_converts_them(tmp_path):
    """The migration this item turns on. Converting the stored BLOBs
    needs no re-render at all - decode PNG, encode WebP - which is why
    doing it before a large library is ingested costs minutes and doing
    it after would cost a pass over 635,230 rows."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    pack_id, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    original = _png_bytes()
    conn.executescript(
        """
        CREATE TABLE thumbnails (
            id INTEGER PRIMARY KEY,
            model_id INTEGER NOT NULL UNIQUE REFERENCES models(id) ON DELETE CASCADE,
            thumbnail_data BLOB NOT NULL,
            generated_at TEXT NOT NULL
        );
        """
    )
    conn.execute("DELETE FROM images.thumbnails")
    conn.execute(
        "INSERT INTO thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, ?)",
        (model_id, original, "2026-08-30T00:00:00Z"),
    )
    conn.execute("PRAGMA user_version = 18")
    conn.commit()

    library_db.initialize_schema(conn)

    moved = library_db.get_thumbnail_data(conn, model_id)
    assert moved.startswith(b"RIFF") and moved[8:12] == b"WEBP"
    assert len(moved) != len(original)
    with PILImage.open(io.BytesIO(moved)) as image:
        assert image.size == (4, 4)  # the same picture, differently encoded
    assert library_db.get_thumbnail_generated_at(conn, model_id) == "2026-08-30T00:00:00Z"
    # And the old table is gone, which is what makes the move resumable:
    # its presence IS the "not finished" marker.
    assert not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thumbnails'"
    ).fetchone()
    assert pack_id


def test_the_move_finishes_what_an_interrupted_one_started(tmp_path):
    """It commits in chunks so an interrupt costs one chunk, which means
    a half-moved table is a real state - and rows already across must not
    be re-encoded or duplicated."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    _, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    conn.executescript(
        """
        CREATE TABLE thumbnails (
            id INTEGER PRIMARY KEY,
            model_id INTEGER NOT NULL UNIQUE,
            thumbnail_data BLOB NOT NULL,
            generated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, 'old')",
        (model_id, _png_bytes()),
    )
    # As an interrupted pass leaves it: already moved, not yet dropped.
    conn.execute(
        "INSERT OR REPLACE INTO images.thumbnails (model_id, thumbnail_data, generated_at) "
        "VALUES (?, ?, 'already-moved')",
        (model_id, b"RIFF0000WEBPalready"),
    )
    conn.execute("PRAGMA user_version = 18")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 1
    assert library_db.get_thumbnail_generated_at(conn, model_id) == "already-moved"


def test_a_thumbnail_that_cannot_be_decoded_is_moved_rather_than_lost(tmp_path):
    """Losing a thumbnail to a conversion is a worse outcome than storing
    one that never shrank - and the routes sniff the format from the
    bytes, so whatever it is carries on being served as it was."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    _, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    conn.executescript(
        """
        CREATE TABLE thumbnails (
            id INTEGER PRIMARY KEY,
            model_id INTEGER NOT NULL UNIQUE,
            thumbnail_data BLOB NOT NULL,
            generated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, 'x')",
        (model_id, b"this is not an image at all"),
    )
    conn.execute("PRAGMA user_version = 18")
    conn.commit()

    library_db.initialize_schema(conn)

    assert library_db.get_thumbnail_data(conn, model_id) == b"this is not an image at all"


def test_a_backup_carries_the_library_and_not_the_thumbnails(tmp_path):
    """The point of the second file: `VACUUM INTO` takes `main` alone, so
    a nightly backup copies what cannot be regenerated and leaves ~6 GB
    of rebuildable bytes where they are."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    _, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    library_db.record_thumbnail(conn, model_id, b"RIFF0000WEBPxx")

    library_db.backup_to(conn, tmp_path / "backup.db")

    copy = sqlite3.connect(tmp_path / "backup.db")
    tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "packs" in tables and "models" in tables
    assert "thumbnails" not in tables
    copy.close()


def test_deleting_a_model_frees_its_thumbnail(tmp_path):
    """ON DELETE CASCADE does not cross an ATTACH, so every delete site
    does it itself - and count_orphaned_images is how that is stated once
    rather than re-derived per test."""
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    library_db.record_thumbnail(conn, model_id, b"RIFF0000WEBPxx")

    library_db.delete_model(conn, pack_id, "model.stl")

    assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 0
    assert library_db.count_orphaned_images(conn) == 0


def test_deleting_a_pack_frees_its_thumbnails_and_its_cover(tmp_path):
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    library_db.record_thumbnail(conn, model_id, b"RIFF0000WEBPxx")
    library_db.set_pack_cover(conn, pack_id, "cover.jpg", "named", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xffcover")

    library_db.delete_pack(conn, pack_id)

    assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM images.pack_cover_images").fetchone()[0] == 0
    assert library_db.count_orphaned_images(conn) == 0


def test_clearing_a_cover_frees_its_bytes(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "cool pack", "unit-1")
    library_db.set_pack_cover(conn, pack_id, "cover.jpg", "named", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xffcover")

    library_db.clear_pack_cover(conn, pack_id)

    assert library_db.get_pack_cover_data(conn, pack_id) is None
    assert library_db.count_orphaned_images(conn) == 0


def test_choosing_a_different_cover_frees_the_old_ones_bytes(tmp_path):
    """The blob describes the file that just stopped being the cover, so
    it goes with the generated_at that used to vouch for it."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "cool pack", "unit-1")
    library_db.set_pack_cover(conn, pack_id, "cover.jpg", "named", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xffcover")

    library_db.set_pack_cover(conn, pack_id, "other.jpg", "admin", "sha2")

    assert library_db.get_pack_cover_data(conn, pack_id) is None
    assert library_db.get_pack_cover_generated_at(conn, pack_id) is None
    assert library_db.count_orphaned_images(conn) == 0


def test_a_render_for_a_cover_row_that_vanished_writes_nothing(tmp_path):
    """The guard that survived the split: the row is written by detection
    and only filled in here, so a render already in flight must not
    resurrect a cover the sweep removed - and must not leave its bytes
    behind either."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "cool pack", "unit-1")

    library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xffcover")

    assert library_db.get_pack_cover_data(conn, pack_id) is None
    assert library_db.count_orphaned_images(conn) == 0


def test_changing_a_cover_leaves_the_packs_model_thumbnails_alone(tmp_path):
    """A real bug, for the length of one test run: the cover sites were
    given the whole-pack helper, so choosing a different cover wiped
    every model thumbnail in the pack. Caught by an existing test that
    only cared whether a card had an image at all - which is the case
    for the two helpers being separate."""
    conn = _conn(tmp_path)
    pack_id, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    library_db.record_thumbnail(conn, model_id, b"RIFF0000WEBPmodel")
    library_db.set_pack_cover(conn, pack_id, "cover.jpg", "named", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xffcover")

    library_db.set_pack_cover(conn, pack_id, "other.jpg", "admin", "sha2")
    library_db.clear_pack_cover(conn, pack_id)

    assert library_db.get_thumbnail_data(conn, model_id) == b"RIFF0000WEBPmodel"


def test_the_vendor_logo_sweep_frees_the_bytes_it_removes(tmp_path):
    """46 packs of one library's 246 share one byte-identical
    `logo.jpeg`. The sweep drops 45 rows; without the explicit delete
    their rendered bytes would sit in thumbnails.db with nothing
    pointing at them."""
    conn = _conn(tmp_path)
    ids = []
    for i in range(3):
        # Each its own model: packs holding the same models are one pack
        # kept in two libraries, and keep a picture they share.
        pack_id, _ = _pack(conn, tmp_path, f"pack {i}", f"unit-{i}", model_filename=f"model {i}.stl")
        library_db.set_pack_cover(conn, pack_id, "logo.jpeg", "only_image", "shared-sha")
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xfflogo")
        ids.append(pack_id)

    removed = library_db.delete_duplicate_automatic_covers(conn, {"admin"})

    assert removed == 3
    assert all(library_db.get_pack_cover_data(conn, pack_id) is None for pack_id in ids)
    assert library_db.count_orphaned_images(conn) == 0


def test_merging_frees_the_source_packs_cover_images(tmp_path):
    """A merge re-POINTS models so their thumbnails survive, and deletes
    the source packs - whose cover rows cascade away in `main` while
    their bytes sit across the ATTACH."""
    conn = _conn(tmp_path)
    first, first_model = _pack(conn, tmp_path, "pack one", "unit-1")
    second, second_model = _pack(conn, tmp_path, "pack two", "unit-2")
    for pack_id in (first, second):
        library_db.set_pack_cover(conn, pack_id, "logo.jpg", "named", f"sha{pack_id}")
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xffcover")
    library_db.record_thumbnail(conn, first_model, b"RIFF0000WEBPone")
    library_db.record_thumbnail(conn, second_model, b"RIFF0000WEBPtwo")

    library_db.merge_packs(
        conn,
        unit_id="merged",
        display_name="merged",
        stl_out_path=str(tmp_path / "stl_out" / "merged"),
        source_names="[]",
        run_id="run-1",
        accepted_at="2026-09-04T00:00:00Z",
        print_technology=None,
        dest_manifest_hash=None,
        sources=[(first, "pack one"), (second, "pack two")],
        merged_by=None,
    )

    # The models moved with their thumbnails; the covers went with the
    # packs, bytes and all.
    assert library_db.get_thumbnail_data(conn, first_model) == b"RIFF0000WEBPone"
    assert library_db.get_thumbnail_data(conn, second_model) == b"RIFF0000WEBPtwo"
    assert conn.execute("SELECT COUNT(*) FROM images.pack_cover_images").fetchone()[0] == 0
    assert library_db.count_orphaned_images(conn) == 0


def test_the_move_reclaims_the_space_it_freed(tmp_path):
    """Dropping a table frees its pages inside the file without shrinking
    it, so the split would otherwise be true of what the database holds
    and false of what `ls` says. Measured on the production database:
    463.6 MB becomes 3.1 MB in 0.1 s."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    _, model_id = _pack(conn, tmp_path, "cool pack", "unit-1")
    conn.executescript(
        """
        CREATE TABLE thumbnails (
            id INTEGER PRIMARY KEY,
            model_id INTEGER NOT NULL UNIQUE,
            thumbnail_data BLOB NOT NULL,
            generated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, 'x')",
        (model_id, _png_bytes(size=(400, 400))),
    )
    conn.execute("PRAGMA user_version = 18")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    blob_pages = conn.execute("PRAGMA page_count").fetchone()[0]

    library_db.initialize_schema(conn)

    # A VACUUM leaves no free pages at all, which is the precise form of
    # "reclaimed" - and the file is now smaller than it was when it held
    # the blob, rather than the same size with a hole in it.
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert conn.execute("PRAGMA page_count").fetchone()[0] < blob_pages


# --- the model-path search index ---


def _pack_with_paths(conn, tmp_path, name, paths, unit_id=None):
    """A pack whose model paths are exactly `paths` - the shape the
    search index is built over."""
    dest = tmp_path / "stl_out" / "_UNSORTED" / name
    for relative in paths:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
    record = UnitRecord(
        unit_id=unit_id or f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))


def _found(conn, raw):
    """Pack names a search box entry finds, through the real grammar."""
    rows, _ = library_db.search_packs(conn, any_terms=[glob_to_like(raw)], limit=100)
    return sorted(r["display_name"] for r in rows)


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("dragon", ["egg pack"]),                     # inside a model path
        ("DRAGON", ["egg pack"]),                     # LIKE folds ASCII case
        ("Wyrm", ["wyrm pack"]),                      # the pack's own name
        ("dragon*egg", ["egg pack"]),                 # a wildcard between fragments
        ("egg*dragon", []),                           # ...and it is still ordered
        ("d?agon", ["egg pack"]),                     # single-character wildcard
        ("ag", []),                                   # too short: pack names only
        ("eg", ["egg pack"]),                         # ...which this one is in
        ("nothinghere", []),
        ("50%", ["percent pack"]),                    # an escaped literal wildcard
    ],
)
def test_the_search_index_does_not_change_what_matches(tmp_path, typed, expected):
    """The whole contract of the trigram index: it changes what the
    search COSTS and nothing about what it finds.

    Every one of these goes through the real grammar (glob_to_like) into
    the real query, and each picks a different route through it - the
    trigram index, and the trigram index with a LIKE putting the
    fragments back in order. The one exception is deliberate: a term with
    no fragment three characters long matches pack names only, so `ag`,
    which is only in a model path, no longer finds the pack.
    """
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "egg pack", ["Dragon/Egg_v2.stl"])
    _pack_with_paths(conn, tmp_path, "wyrm pack", ["body.stl"])
    _pack_with_paths(conn, tmp_path, "percent pack", ["scaled 50% down.stl"])

    assert _found(conn, typed) == expected


def test_a_term_too_short_to_index_matches_pack_names_only(tmp_path):
    """A term with no three-character fragment cannot use the index, and
    against the models it could only be the full scan - 135 ms a pass at
    the target library - for something that matches a large share of it
    anyway. So it asks the pack names and nothing else."""
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "v2 Dragon", ["body.stl"])
    _pack_with_paths(conn, tmp_path, "other pack", ["v2/head.stl"])

    indexed, _ = library_db._filter_clauses(any_terms=[glob_to_like("dragon")])
    short, params = library_db._filter_clauses(any_terms=[glob_to_like("v2")])

    assert "models_fts" in indexed
    assert "m.relative_path LIKE ?" in indexed  # the narrowed set is still filtered
    assert "models" not in short
    assert _found(conn, "v2") == ["v2 Dragon"]


def test_the_pack_page_still_searches_its_model_paths_with_a_short_term(tmp_path):
    """Only the pack LIST drops the model paths for a short term; inside
    one pack the search is bounded and stays as it was."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(conn, tmp_path, "other pack", ["v2/head.stl", "v1/head.stl"])

    rows = library_db.list_models_with_marks(conn, pack_id, 1, name_terms=[glob_to_like("v2")])

    assert [row["relative_path"] for row in rows] == ["v2/head.stl"]


def test_a_rare_term_whose_first_trigram_is_common_uses_the_index(tmp_path):
    """`superhen` was judged by `sup` alone - 230,921 paths at the target,
    over the budget - and sent to the 289 ms scan. The middle and last
    trigrams are asked as well now, and one rare one is enough. Forced
    with a small budget rather than 100,000 models, as the test above
    does."""
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "supports", ["supported/a.stl", "support/b.stl", "supports/c.stl"])
    _pack_with_paths(conn, tmp_path, "hero pack", ["Superhen/cape.stl"])

    with _threshold(2):
        assert library_db._index_is_selective_enough(conn, glob_to_like("superhen")) is True
        clause, _ = library_db._filter_clauses(conn, any_terms=[glob_to_like("superhen")])
        assert "models_fts" in clause
        assert _found(conn, "superhen") == ["hero pack"]
        # And a term all of whose sampled trigrams are common still scans.
        assert library_db._index_is_selective_enough(conn, glob_to_like("support")) is False


@pytest.mark.parametrize(
    "pattern, expected",
    [
        ("%michael%", '"michael"'),
        ("%dragon%egg%", '"dragon" AND "egg"'),
        ("%ab%", None),                       # no fragment reaches a trigram
        ("%a%b%", None),
        (r"%50\%%", '"50%"'),                 # an escaped literal, not a wildcard
        ('%say "hi"%', '"say ""hi"""'),       # quotes doubled for FTS5
        ("%ab%dragon%", '"dragon"'),          # the short fragment is simply dropped
    ],
)
def test_the_match_expression_is_a_superset_of_the_like(pattern, expected):
    """Matching too much costs microseconds of filtering; matching too
    little loses search results silently. So short fragments are dropped
    rather than approximated, wildcards are never expressed, and a term
    with nothing usable returns None instead of a guess."""
    assert library_db.fts_match_for_like(pattern) == expected


def test_the_index_follows_a_model_that_is_added_removed_or_moved(tmp_path):
    """`models` is written by accept, by reconcile's adopt and re-sync,
    by merge, and - with no code path at all - by packs' ON DELETE
    CASCADE. Triggers are what make that exhaustive; this checks all
    three of them, including the cascade nothing calls."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(conn, tmp_path, "egg pack", ["Dragon/Egg_v2.stl"])
    assert _found(conn, "dragon") == ["egg pack"]

    # UPDATE OF relative_path - what merge does when it re-prefixes paths.
    with conn:
        conn.execute(
            "UPDATE models SET relative_path = 'Wyvern/Egg_v2.stl' WHERE pack_id = ?", (pack_id,)
        )
    assert _found(conn, "dragon") == []
    assert _found(conn, "wyvern") == ["egg pack"]

    # DELETE, reached only through the pack's cascade.
    library_db.delete_pack(conn, pack_id)
    assert _found(conn, "wyvern") == []
    assert conn.execute("SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH ?",
                        ('"wyvern"',)).fetchone()[0] == 0


def test_an_unrelated_model_update_does_not_touch_the_index(tmp_path):
    """The update trigger fires on the path column specifically. Marking
    a model printed is a one-row write from the WebUI and has nothing to
    do with this index; a bare AFTER UPDATE would rewrite an index entry
    on every click."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(conn, tmp_path, "egg pack", ["Dragon/Egg_v2.stl"])
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    library_db.set_model_printed_status(conn, model_id, "successful")

    assert _found(conn, "dragon") == ["egg pack"]


def test_a_missing_index_is_rebuilt_on_the_next_open(tmp_path):
    """The three ways this happens are indistinguishable and all want the
    same thing: the migration that first creates the table, a database
    restored from a backup (which arrives emptied on purpose), and an
    index somebody dropped."""
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "egg pack", ["Dragon/Egg_v2.stl"])
    with conn:
        conn.execute("INSERT INTO models_fts(models_fts) VALUES ('delete-all')")
    assert _found(conn, "dragon") == []  # gone, and the search silently misses it

    assert library_db._ensure_search_index_is_built(conn) is True
    assert _found(conn, "dragon") == ["egg pack"]
    # And it does not rebuild what is already there.
    assert library_db._ensure_search_index_is_built(conn) is False


def test_an_empty_library_has_nothing_to_rebuild(tmp_path):
    conn = _conn(tmp_path)
    assert library_db._ensure_search_index_is_built(conn) is False


def test_a_backup_leaves_the_search_index_out(tmp_path):
    """It is derived entirely from models.relative_path and is 155 MB
    against the 164 MB of real library it indexes - it would double every
    backup with nothing the rebuild cannot reproduce. It cannot live in
    thumbnails.db where it belongs (SQLite resolves external content in
    the FTS table's own database, and a trigger may not name a qualified
    one), so it comes out of the copy instead."""
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "egg pack", ["Dragon/Egg_v2.stl"])
    dest = tmp_path / "backup.db"

    library_db.backup_to(conn, dest)

    # The live database is untouched.
    assert _found(conn, "dragon") == ["egg pack"]

    copy = sqlite3.connect(dest)
    try:
        assert copy.execute("SELECT COUNT(*) FROM models").fetchone()[0] == 1
        assert copy.execute(
            "SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH ?", ('"dragon"',)
        ).fetchone()[0] == 0
    finally:
        copy.close()

    # And a restored copy rebuilds it on its first open.
    restored = library_db.connect(tmp_path / "restored")
    (tmp_path / "restored").mkdir(exist_ok=True)
    restored.close()
    shutil.copy(dest, tmp_path / "restored" / "omnichest3d.db")
    restored = library_db.connect(tmp_path / "restored")
    try:
        library_db.initialize_schema(restored)
        rows, _ = library_db.search_packs(restored, any_terms=[glob_to_like("dragon")])
        assert [r["display_name"] for r in rows] == ["egg pack"]
    finally:
        restored.close()


def test_a_term_in_most_of_the_library_goes_back_to_the_scan(tmp_path):
    """The index is not always a win, and the losing case is one somebody
    types. `EXISTS ... LIKE` stops at a pack's first matching model, so it
    gets faster the commoner the term is; the index gets slower, because
    it enumerates every match. On the reference library `stl` is in 87%
    of paths and cost 417 ms end to end indexed against 43 ms scanned.

    Forced here with a threshold of one rather than by building 100,000
    models: what is being checked is that the decision is made and acted
    on, and the real crossover is a measurement, not something a unit
    test can hold.
    """
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "common", ["Dragon/a.stl", "Dragon/b.stl"])

    assert library_db._index_is_selective_enough(conn, glob_to_like("dragon")) is True

    with _threshold(0):
        assert library_db._index_is_selective_enough(conn, glob_to_like("dragon")) is False
        scanned, _ = library_db._filter_clauses(conn, any_terms=[glob_to_like("dragon")])
        assert "models_fts" not in scanned
        # And the answer is the same either way - that is the point.
        assert _found(conn, "dragon") == ["common"]


def test_a_render_asks_about_a_term_once_not_once_per_query(tmp_path):
    """The list and the facet counts above it both ask whether the index
    pays for a term, and with three probes each that would double the
    cost. The answer is remembered for a few seconds, per database: it
    only picks which of two paths computes the same rows."""
    conn = _conn(tmp_path)
    _pack_with_paths(conn, tmp_path, "hero pack", ["Superhen/cape.stl"])
    other = _conn(tmp_path / "elsewhere")
    _pack_with_paths(other, tmp_path / "elsewhere", "hero pack", ["Superhen/cape.stl"])
    library_db._selectivity_seen.clear()
    probes = []

    def count(sql):
        if sql.startswith("SELECT COUNT(*) FROM (SELECT 1 FROM models_fts"):
            probes.append(sql)

    conn.set_trace_callback(count)
    other.set_trace_callback(count)
    library_db.search_packs(conn, any_terms=[glob_to_like("superhen")])
    library_db.pack_facet_counts(conn, any_terms=[glob_to_like("superhen")])
    asked_once = len(probes)
    library_db.search_packs(other, any_terms=[glob_to_like("superhen")])

    assert asked_once == 1
    assert len(probes) == 2  # another database is asked for itself


@contextlib.contextmanager
def _threshold(value):
    """The selectivity budget, moved for the length of a test.

    Patched on the SUBMODULE and not on the package: `library_db`
    re-exports every public name, and a function resolved through it at
    call time picks the patch up - but rebinding a CONSTANT on the
    package would leave the module that reads it holding the old value,
    silently. The `_chunked` comment records that this class of no-op
    has bitten this project before.
    """
    original = search_module._FTS_MAX_CANDIDATES
    search_module._FTS_MAX_CANDIDATES = value
    try:
        yield
    finally:
        search_module._FTS_MAX_CANDIDATES = original


@pytest.mark.parametrize(
    "pattern, expected",
    [
        ("%michael%", ["mic", "cha", "ael"]),
        ("%ab%dragon%", ["dra", "rag", "gon"]),   # the longest fragment, not the first
        ("%dragon%ab%", ["dra", "rag", "gon"]),
        ("%superhen%", ["sup", "per", "hen"]),
        ("%egg%", ["egg"]),                        # one trigram is all a 3-letter word has
        ("%ab%", []),
    ],
)
def test_the_probes_sample_the_longest_fragment(pattern, expected):
    """Longest because it is the most distinctive part of what was typed;
    its first, middle and last trigrams because a phrase can never match
    more documents than one of its trigrams does, so each is an upper
    bound on the whole term and the rarest is the tightest."""
    assert library_db._trigram_probes(pattern) == expected


def test_thumbnail_failures_group_by_what_the_file_is(tmp_path):
    """The detail column has held the subject and nothing ever read it
    back above a per-reason tally."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(
        conn, tmp_path, "Henry Porter Wand Collection",
        ["images/card_preview_a.stl", "images/card_preview_b.stl", "art.stl"],
    )
    by_path = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
    for name in ("images/card_preview_a.stl", "images/card_preview_b.stl"):
        library_db.record_thumbnail_failure(
            conn, by_path[name], "not_a_model", "PNG image with a .stl extension"
        )
    library_db.record_thumbnail_failure(
        conn, by_path["art.stl"], "not_a_model", "Photoshop document with a .stl extension"
    )

    rows = library_db.count_thumbnail_failures_by_detail(conn)

    assert [(r["reason"], r["detail"], r["n"]) for r in rows] == [
        ("not_a_model", "PNG image with a .stl extension", 2),
        ("not_a_model", "Photoshop document with a .stl extension", 1),
    ]
    listed = library_db.list_thumbnail_failures(
        conn, reason="not_a_model", detail="PNG image with a .stl extension", limit=10
    )
    assert [r["relative_path"] for r in listed] == [
        "images/card_preview_a.stl",
        "images/card_preview_b.stl",
    ]
    assert listed[0]["display_name"] == "Henry Porter Wand Collection"
    assert listed[0]["pack_id"] == pack_id


def test_thumbnail_failures_narrow_to_one_backfills_window(tmp_path):
    """A backfill's summary links the failures it recorded, which are
    the ones stamped between its job's start and its finish - both ends
    counted. A row stamped before is an earlier backfill's, and one
    after was tried again since."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(conn, tmp_path, "pack", ["before.stl", "start.stl", "end.stl", "after.stl"])
    stamps = {
        "before.stl": "2026-10-30T23:48:54.237547+00:00",
        "start.stl": "2026-10-30T23:48:54.237548+00:00",
        "end.stl": "2026-10-31T00:01:40+00:00",
        "after.stl": "2026-10-31T00:01:40.000001+00:00",
    }
    for row in library_db.list_models(conn, pack_id):
        library_db.record_thumbnail_failure(conn, row["id"], "not_a_model", "PNG image with a .stl extension")
        conn.execute(
            "UPDATE thumbnail_failures SET attempted_at = ? WHERE model_id = ?",
            (stamps[row["relative_path"]], row["id"]),
        )
    window = {"since": "2026-10-30T23:48:54.237548+00:00", "until": "2026-10-31T00:01:40+00:00"}
    group = {"reason": "not_a_model", "detail": "PNG image with a .stl extension"}

    counted = library_db.count_thumbnail_failures_by_detail(conn, **window)
    listed = library_db.list_thumbnail_failures(conn, limit=10, **group, **window)

    assert [r["n"] for r in counted] == [2]
    assert [r["relative_path"] for r in listed] == ["end.stl", "start.stl"]
    assert [r["n"] for r in library_db.count_thumbnail_failures_by_detail(conn)] == [4]


def test_listing_one_group_pages_rather_than_returning_everything(tmp_path):
    """325 of one library's 339 are in one group, and target scale makes
    that number much larger."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(conn, tmp_path, "pack", [f"m{n}.stl" for n in range(5)])
    for row in library_db.list_models(conn, pack_id):
        library_db.record_thumbnail_failure(
            conn, row["id"], "not_a_model", "PNG image with a .stl extension"
        )

    group = {"reason": "not_a_model", "detail": "PNG image with a .stl extension"}
    first = library_db.list_thumbnail_failures(conn, limit=2, **group)
    second = library_db.list_thumbnail_failures(conn, limit=2, offset=2, **group)

    assert [r["relative_path"] for r in first] == ["m0.stl", "m1.stl"]
    assert [r["relative_path"] for r in second] == ["m2.stl", "m3.stl"]


def test_a_reasons_every_model_comes_in_the_order_of_what_it_is_then_its_pack(tmp_path):
    """A heading's Detailed list: every model recorded for the reason,
    each with its own detail, ordered by what the file is, its case
    aside as the page writes it with a capital, and then by its pack."""
    conn = _conn(tmp_path)
    zeta = _pack_with_paths(conn, tmp_path, "Zeta", ["z.stl", "flat.stl"])
    alpha = _pack_with_paths(conn, tmp_path, "Alpha", ["a.stl", "other.stl"])
    ids = {
        (row["pack_id"], row["relative_path"]): row["id"]
        for pack in (zeta, alpha)
        for row in library_db.list_models(conn, pack)
    }
    recorded = {
        (zeta, "z.stl"): ("unreadable", "the reader returned a bare box"),
        (alpha, "a.stl"): ("unreadable", "the reader returned a bare box"),
        (zeta, "flat.stl"): ("unreadable", "AssimpError: no faces"),
        (alpha, "other.stl"): ("no_geometry", "0 triangles"),
    }
    for key, (reason, detail) in recorded.items():
        library_db.record_thumbnail_failure(conn, ids[key], reason, detail)

    listed = library_db.list_thumbnail_failures(conn, reason="unreadable", detail=None, limit=10)

    assert [(r["display_name"], r["relative_path"], r["detail"]) for r in listed] == [
        ("Zeta", "flat.stl", "AssimpError: no faces"),
        ("Alpha", "a.stl", "the reader returned a bare box"),
        ("Zeta", "z.stl", "the reader returned a bare box"),
    ]


def test_schema_86_gives_a_model_with_no_embedded_preview_the_new_words(tmp_path):
    """A model with no embedded preview is recorded as the kind of file
    it is, and the ones recorded before take the new words once, so the
    list never holds one kind of file in two rows. Any other detail
    stays as it was."""
    conn = _conn(tmp_path)
    pack_id = _pack_with_paths(conn, tmp_path, "pack", ["a.lys", "b.lys", "c.duf", "d.max", "e.lys", "f.stl"])
    ids = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
    old = {
        "a.lys": ("no_preview", "no preview image in the file, and a .lys cannot be read any other way"),
        "b.lys": ("no_preview", "no preview image in the file, and a .lys cannot be read any other way"),
        "c.duf": (
            "no_preview",
            "no preview image beside the file named after it, and a .duf cannot be read any other way",
        ),
        "d.max": ("no_preview", "no preview image in the file, and a .max cannot be read any other way"),
        "e.lys": (
            "no_preview",
            "the preview in the file is a single flat color, which is what an empty viewport saves as",
        ),
        "f.stl": ("unreadable", "no preview image in the file, and a .stl cannot be read any other way"),
    }
    for name, (reason, detail) in old.items():
        library_db.record_thumbnail_failure(conn, ids[name], reason, detail)
    conn.execute("PRAGMA user_version = 85")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 86
    details = {
        name: conn.execute("SELECT detail FROM thumbnail_failures WHERE model_id = ?", (model_id,)).fetchone()[0]
        for name, model_id in ids.items()
    }
    assert details == {
        "a.lys": "a .lys file",
        "b.lys": "a .lys file",
        "c.duf": "a .duf file, with no picture named after it beside it",
        "d.max": "a .max file",
        "e.lys": old["e.lys"][1],
        "f.stl": old["f.stl"][1],
    }


def test_initialize_schema_adds_orientation_column(tmp_path):
    conn = _conn(tmp_path)  # brings a fresh db to _SCHEMA_VERSION
    conn.execute("ALTER TABLE models DROP COLUMN orientation")
    conn.execute(f"PRAGMA user_version = {library_db._SCHEMA_VERSION - 1}")
    conn.commit()

    library_db.initialize_schema(conn)

    cols = [row[1] for row in conn.execute("PRAGMA table_info(models)")]
    assert "orientation" in cols
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION


def test_set_model_orientation_round_trips_and_stores_null_for_identity(tmp_path):
    conn = _conn(tmp_path)
    record = _unit_record(tmp_path)
    (tmp_path / "stl_out" / "pack" / "model.stl").write_bytes(b"x")
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    # A fresh model has no correction.
    assert library_db.get_model(conn, model_id)["orientation"] is None

    library_db.set_model_orientation(conn, model_id, "1,0,0,0,0,-1,0,1,0")
    assert library_db.get_model(conn, model_id)["orientation"] == "1,0,0,0,0,-1,0,1,0"

    # Identity is stored as NULL (the caller passes None for it).
    library_db.set_model_orientation(conn, model_id, None)
    assert library_db.get_model(conn, model_id)["orientation"] is None


def test_the_tag_arm_scans_the_vocabulary_once_not_once_per_pack(tmp_path):
    """The marks' rule, applied to this filter: drive a many-to-many
    from the SMALL side.

    `tag_id IN (SELECT id FROM tags WHERE name LIKE ?)` reads the few
    hundred tag names once and the outer IN then seeks pack_tags by an
    indexed column. Written as a correlated EXISTS over the join it
    would re-run per pack, which is the shape that cost 36 s a page at
    the target library. The plan is the only thing that can tell the two
    apart - both return the same rows.
    """
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "dragon", "unit-1")
    library_db.add_tag_to_packs(conn, [pack_id], "Canon", user_id=None)

    sql, params = library_db._filter_clauses(conn, tag_terms=["%canon%"])
    plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN SELECT p.id FROM packs p WHERE {sql}", params)]

    assert not any("CORRELATED" in step for step in plan), plan
    assert any(step.startswith("LIST SUBQUERY") for step in plan), plan
    assert any("idx_pack_tags_tag_id" in step for step in plan), plan


def test_a_hidden_tag_is_excluded_from_the_bare_arm_as_well(tmp_path):
    """The view and the search have to agree, so the suppression cannot
    live only in `tag:` - a bare term searches tags too."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "some pack", "unit-1")
    reader = library_db.add_user(conn, "kid", role="viewer")
    tag_id, _ = library_db.add_tag_to_packs(conn, [pack_id], "Canon", user_id=reader)

    assert library_db.search_packs(conn, any_terms=["%canon%"], user_id=reader)[1] == 1

    library_db.hide_tag_for_user(conn, reader, [pack_id], tag_id)

    assert library_db.search_packs(conn, any_terms=["%canon%"], user_id=reader)[1] == 0
    assert library_db.search_packs(conn, tag_terms=["%canon%"], user_id=reader)[1] == 0
    # And it is that reader's decision alone: another account still
    # finds the pack by the same word.
    other = library_db.add_user(conn, "sibling", role="viewer")
    assert library_db.search_packs(conn, any_terms=["%canon%"], user_id=other)[1] == 1


def test_a_short_bare_term_still_searches_tags_and_categories(tmp_path):
    """The three-character floor is a models_fts limit, so since the
    grammar change it applies to model NAMES only: pack, category and
    tag names are a plain LIKE over small tables."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "some pack", "unit-1")
    library_db.add_tag_to_packs(conn, [pack_id], "v2", user_id=None)

    assert library_db.search_packs(conn, any_terms=["%v2%"])[1] == 1
    # `model:` under the floor takes the scan rather than matching
    # nothing: the reader asked for file names in as many words.
    sql, _ = library_db._filter_clauses(model_terms=["%v2%"])
    assert "relative_path LIKE" in sql


def test_a_tag_carries_who_minted_it_and_who_attached_it(tmp_path):
    """Attribution, not permission: a viewer's remove is personal
    whoever attached the tag, so `pack_tags.created_by` decides nothing.
    `tags.created_by` is the one that does - it is who may rename."""
    conn = _conn(tmp_path)
    first, _ = _pack(conn, tmp_path, "one", "unit-1")
    second, _ = _pack(conn, tmp_path, "two", "unit-2")
    minter = library_db.add_user(conn, "kid1", role="viewer")
    other = library_db.add_user(conn, "kid2", role="viewer")

    tag_id, _ = library_db.add_tag_to_packs(conn, [first], "Canon", user_id=minter)
    assert library_db.viewer_may_rename(conn, tag_id, minter)
    assert not library_db.viewer_may_rename(conn, tag_id, other)

    # The moment somebody else uses the word, it is the household's.
    library_db.add_tag_to_packs(conn, [second], "Canon", user_id=other)
    assert not library_db.viewer_may_rename(conn, tag_id, minter)


def test_deleting_a_pack_or_a_user_leaves_the_vocabulary_alone(tmp_path):
    """`ON DELETE SET NULL` on both `created_by` columns: deleting an
    account must never delete the library's tags, and deleting a pack
    takes its attachments and nothing else."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "doomed", "unit-1")
    user_id = library_db.add_user(conn, "kid", role="viewer")
    tag_id, _ = library_db.add_tag_to_packs(conn, [pack_id], "Canon", user_id=user_id)

    library_db.delete_pack(conn, pack_id)
    assert library_db.get_tag(conn, tag_id) is not None
    assert conn.execute("SELECT COUNT(*) FROM pack_tags").fetchone()[0] == 0

    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    assert library_db.get_tag(conn, tag_id)["created_by"] is None


# --- a pack borrows only a sound model's picture ---


def _drawn_pack(conn, tmp_path, verdicts):
    """A pack whose models, in path order, are each drawn and judged as
    `verdicts` says: a kind, None for a file found sound, or "unjudged"."""
    pack_id, models = _seeded_pack(conn, tmp_path, "pack", "unit-1", list(verdicts))
    for name, kind in verdicts.items():
        library_db.record_thumbnail(conn, models[name], b"png")
        if kind != "unjudged":
            library_db.record_check(conn, models[name], (kind, ""))
    conn.commit()
    return pack_id, models


def test_a_pack_borrows_its_first_sound_model_s_picture_everywhere(tmp_path):
    """A corrupted model's picture is its sound part, which shows it as
    sound, so its pack's card, list row and page, the admin pages and
    Choose cover all pass over it - and agree."""
    from omnichest3d.execution import covers
    from omnichest3d.webui.routes_admin_packs import picture_in

    conn = _conn(tmp_path)
    conn.row_factory = sqlite3.Row
    pack_id, models = _drawn_pack(
        conn, tmp_path, {"a.stl": "damaged", "b.stl": "unjudged", "c.stl": None, "d.stl": "empty"}
    )

    assert library_db.get_first_thumbnailed_model_id(conn, pack_id) == models["b.stl"]
    assert library_db.pack_list_stats(conn, [pack_id])[pack_id]["thumb_model_id"] == models["b.stl"]
    assert picture_in(conn, pack_id).startswith(f"/thumbnails/{models['b.stl']}?")
    assert [p.model_id for p in covers.model_previews(conn, pack_id)] == [models["b.stl"], models["c.stl"]]


def test_schema_79_lets_go_of_each_verdict_the_new_rules_could_change(tmp_path):
    """A header counting up to ten over, and every verdict a far-out
    coordinate told but a Blender file's, are let go with the model's
    pictures, for the backfill to draw and judge again; the others stay."""
    conn = _conn(tmp_path)
    verdicts = {
        "bumblebee.stl": ("cut_short", "holds 1,274,902 of the 1,274,903 triangles its header counts"),
        "ten.stl": (
            "cut_short",
            "holds 221,427 of the 221,437 triangles its header counts, and 221,000 of those are sound",
        ),
        "eleven.stl": ("cut_short", "holds 221,426 of the 221,437 triangles its header counts"),
        "dragonslayer.stl": ("cut_short", "holds 9,173 of the 432,610 triangles its header counts"),
        "GolemRightArm.stl": ("cut_short", "holds 60,167 triangles, and its header counts none"),
        "Boat.stl": ("damaged", "309,103 of its 312,010 triangles are sound"),
        "FlamingImp.stl": ("no_model", "under 0.1% of its 262,994 records could be triangles"),
        "First Floor.obj": ("damaged", "474,606 of its 474,624 triangles are sound"),
        "Tabbies 3.blend": ("cut_short", "stops partway through a block, after 973 whole blocks"),
        "Scrambled.blend": ("damaged", "a block's header is scrambled"),
        "Ropes.stl": ("empty", "holds a header and no triangles"),
        "sound.stl": (None, ""),
    }
    pack_id, models = _seeded_pack(conn, tmp_path, "pack", "unit-1", list(verdicts))
    for name, verdict in verdicts.items():
        library_db.record_thumbnail(conn, models[name], b"png")
        library_db.record_check(conn, models[name], verdict)
    with conn:
        conn.execute("PRAGMA user_version = 78")

    library_db.initialize_schema(conn)

    let_go = {"bumblebee.stl", "ten.stl", "Boat.stl", "FlamingImp.stl", "First Floor.obj"}
    judged = {row[0] for row in conn.execute("SELECT model_id FROM model_checks")}
    drawn = {row[0] for row in conn.execute("SELECT model_id FROM images.thumbnails")}
    stale = {row[0] for row in conn.execute("SELECT id FROM models WHERE preview_stale = 1")}
    for name, model_id in models.items():
        assert (model_id in judged) == (name not in let_go), name
        assert (model_id in drawn) == (name not in let_go), name
        assert (model_id in stale) == (name in let_go), name


def test_a_pack_whose_drawn_models_are_all_corrupted_borrows_no_picture(tmp_path):
    from omnichest3d.execution import covers
    from omnichest3d.webui.routes_admin_packs import picture_in

    conn = _conn(tmp_path)
    conn.row_factory = sqlite3.Row
    pack_id, _ = _drawn_pack(conn, tmp_path, {"a.stl": "damaged", "b.stl": "cut_short"})

    stats = library_db.pack_list_stats(conn, [pack_id])[pack_id]
    assert library_db.get_first_thumbnailed_model_id(conn, pack_id) is None
    assert stats["thumb_model_id"] is None and stats["thumb_generated_at"] is None
    assert stats["corrupted_count"] == 2  # its badge is unchanged
    assert picture_in(conn, pack_id) is None
    assert covers.model_previews(conn, pack_id) == []


def test_passing_over_a_corrupted_model_seeks_its_verdict_once_it_is_found_drawn(tmp_path):
    """One seek of model_checks, never a scan of it, and only after the
    thumbnail's: on the model's own id, every model walked was sought,
    and the 24 largest packs' cards took twice as long (a copy of live)."""
    conn = _conn(tmp_path)
    plan = [
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT m.id FROM models m JOIN thumbnails t ON t.model_id = m.id "
            f"WHERE m.pack_id = 1 AND {library_db.not_corrupted_sql('t.model_id')} ORDER BY m.relative_path LIMIT 1"
        )
    ]

    seek = next(i for i, step in enumerate(plan) if step.startswith("SEARCH sc USING"))
    assert seek > next(i for i, step in enumerate(plan) if step.startswith("SEARCH t USING")), plan
    assert not any(step.startswith("SCAN sc") for step in plan), plan
