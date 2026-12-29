"""The libraries one library is made of (omnichest3d/library_folders.py, schema 40):
the rows OMNICHEST_STL_OUT_PATH makes, the library each pack is in, whether a library
is there at all, and the ids that keep two libraries' packs apart."""

import dataclasses
import hashlib
import os
import re
import sqlite3
from pathlib import Path

import pytest

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution.merge import _merged_unit_id
from omnichest3d.execution.reconcile import _adopted_unit_id, reconcile_library


def _config(tmp_path, *libraries: str) -> Config:
    paths = [tmp_path / name for name in (libraries or ("stl_out",))]
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=paths[0],
        other_library_paths=tuple(paths[1:]),
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(tmp_path):
    connection = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _adopt(conn, path: Path, unit_id: str | None = None) -> int:
    return library_db.adopt_pack(
        conn,
        unit_id=unit_id or f"adopted-{path}",
        display_name=path.name,
        stl_out_path=str(path),
        run_id="reconcile-test",
        accepted_at="2026-10-04T00:00:00+00:00",
        print_technology=None,
        dest_manifest_hash=None,
        model_rows=[],
    )


def _library_of(conn, pack_id: int) -> str | None:
    pack = library_db.get_pack(conn, pack_id)
    found = library_folders.folder_of(conn, pack)
    return None if found is None else found.path.name


# --- the rows OMNICHEST_STL_OUT_PATH makes ---


def test_each_configured_library_gets_one_row_in_order(tmp_path, conn):
    config = _config(tmp_path, "stl_lib", "Models")

    library_folders.sync(conn, config)
    library_folders.sync(conn, config)

    rows = library_folders.folders(conn)
    assert [(f.id, f.path, f.label, f.origin, f.set_aside_at) for f in rows] == [
        (1, tmp_path / "stl_lib", "stl_lib", "environment", None),
        (2, tmp_path / "Models", "Models", "environment", None),
    ]
    assert library_folders.default_folder(conn, config).id == 1


def test_a_sync_with_nothing_to_do_writes_nothing(tmp_path, conn):
    """It runs at every command's start, beside a live server."""
    config = _config(tmp_path)
    library_folders.sync(conn, config)
    _adopt(conn, tmp_path / "stl_out" / "Cat" / "Pack")
    before = conn.total_changes

    library_folders.sync(conn, config)

    assert conn.total_changes == before


def test_there_is_no_default_library_before_the_first_sync(tmp_path, conn):
    assert library_folders.default_folder(conn, _config(tmp_path)) is None


def test_a_library_dropped_from_the_variable_is_set_aside_with_its_packs_and_comes_back(tmp_path, conn):
    both = _config(tmp_path, "stl_lib", "Models")
    library_folders.sync(conn, both)
    pack = _adopt(conn, tmp_path / "Models" / "Music" / "Slash")

    library_folders.sync(conn, _config(tmp_path, "stl_lib"))

    models = library_folders.folder(conn, 2)
    assert models.set_aside_at is not None
    assert library_db.get_pack(conn, pack) is not None and _library_of(conn, pack) == "Models"

    library_folders.sync(conn, both)

    assert library_folders.folder(conn, 2).set_aside_at is None
    assert [f.id for f in library_folders.folders(conn)] == [1, 2]


# --- the library each pack is in ---


def test_a_pack_written_before_its_library_is_given_it_by_the_next_sync(tmp_path, conn):
    pack = _adopt(conn, tmp_path / "stl_out" / "Cat" / "Pack")
    assert _library_of(conn, pack) is None

    library_folders.sync(conn, _config(tmp_path))

    assert _library_of(conn, pack) == "stl_out"


def test_a_pack_written_after_its_library_has_it_at_once(tmp_path, conn):
    library_folders.sync(conn, _config(tmp_path))

    pack = _adopt(conn, tmp_path / "stl_out" / "Cat" / "Pack")

    assert _library_of(conn, pack) == "stl_out"


def test_a_pack_is_in_the_deepest_library_its_folder_is_inside(tmp_path, conn):
    """A library inside another's folder is refused on the Settings
    page; the variable can still name one, and the rule must still pick
    the deeper."""
    library_folders.sync(conn, _config(tmp_path, "lib", "lib/inner"))

    outer = _adopt(conn, tmp_path / "lib" / "Cat" / "Pack")
    inner = _adopt(conn, tmp_path / "lib" / "inner" / "Cat" / "Pack")

    assert (_library_of(conn, outer), _library_of(conn, inner)) == ("lib", "inner")


def test_a_pack_outside_every_library_has_none(tmp_path, conn):
    library_folders.sync(conn, _config(tmp_path, "lib"))

    beside = _adopt(conn, tmp_path / "lib2" / "Cat" / "Pack")  # a prefix as text, not as a folder
    elsewhere = _adopt(conn, tmp_path / "elsewhere" / "Cat" / "Pack")

    assert (_library_of(conn, beside), _library_of(conn, elsewhere)) == (None, None)
    assert not library_db.packs_waiting_for_a_library(conn)


def test_a_library_path_s_underscore_is_a_character_not_a_wildcard(tmp_path, conn):
    library_folders.sync(conn, _config(tmp_path, "my_lib"))

    other = _adopt(conn, tmp_path / "myXlib" / "Cat" / "Pack")

    assert _library_of(conn, other) is None


def test_a_recorded_unit_and_a_merge_are_given_their_library_too(tmp_path, conn):
    """The three writers of a pack row - a run, reconcile, a merge - all
    give it its library as they write it."""
    library_folders.sync(conn, _config(tmp_path))
    library = tmp_path / "stl_out"
    first = _adopt(conn, library / "Cat" / "A")
    second = _adopt(conn, library / "Cat" / "B")

    counts = library_db.merge_packs(
        conn,
        unit_id=_merged_unit_id("Cat/AB", 1),
        display_name="AB",
        stl_out_path=str(library / "Cat" / "AB"),
        source_names="[]",
        run_id="merge-test",
        accepted_at="2026-10-04T00:00:00+00:00",
        print_technology=None,
        dest_manifest_hash=None,
        sources=[(first, "A"), (second, "B")],
        merged_by=None,
    )

    assert _library_of(conn, counts.pack_id) == "stl_out"


# --- the ids that keep two libraries' packs apart ---


def test_library_1_keeps_the_ids_it_always_had():
    """No existing row changes: these are the ids reconcile and a merge
    gave before there was more than one library. The first is the live
    database's own row for stl_lib's Slash, adopted at `_UNSORTED/Slash`
    and filed under Music since - an id is kept through a move."""
    assert _adopted_unit_id("_UNSORTED/Slash", 1) == "adopted-531385711a08d7e1087ea59349170bf928bcfb59"
    assert _adopted_unit_id("Music/Slash", 1) == "adopted-" + hashlib.sha1(b"Music/Slash").hexdigest()
    assert _merged_unit_id("Music/Slash", 1) == "merged-" + hashlib.sha1(b"Music/Slash").hexdigest()


def test_the_same_pack_path_in_two_libraries_is_two_packs(tmp_path, conn):
    """`Music/Slash` is a pack of stl_lib and a folder of Models. Keyed on
    the path alone, a pack adopted at the same path in two libraries derived
    one id, and the second was a conflict on every pass and never adopted."""
    library_folders.sync(conn, _config(tmp_path, "stl_lib", "Models"))

    first = _adopt(conn, tmp_path / "stl_lib" / "Music" / "Slash", _adopted_unit_id("Music/Slash", 1))
    second = _adopt(conn, tmp_path / "Models" / "Music" / "Slash", _adopted_unit_id("Music/Slash", 2))

    assert (_library_of(conn, first), _library_of(conn, second)) == ("stl_lib", "Models")
    assert _merged_unit_id("Music/Slash", 2) != _merged_unit_id("Music/Slash", 1)
    # Still disjoint from a real discovery id, a bare sha1: undo can never
    # reach either.
    assert all(
        not re.fullmatch(r"[0-9a-f]{40}", unit_id)
        for unit_id in (_adopted_unit_id("Music/Slash", 2), _merged_unit_id("Music/Slash", 2))
    )


def test_reconcile_adopts_into_its_library_with_library_1_s_ids(tmp_path):
    config = _config(tmp_path)
    (tmp_path / "stl_out" / "Music" / "Slash").mkdir(parents=True)
    (tmp_path / "stl_out" / "Music" / "Slash" / "slash.stl").write_bytes(b"solid x\nendsolid x\n")

    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        row = conn.execute("SELECT unit_id, folder_id FROM packs").fetchone()
        assert (row["unit_id"], row["folder_id"]) == (_adopted_unit_id("Music/Slash", 1), 1)
    finally:
        conn.close()


def test_a_dry_run_reconcile_writes_no_library(tmp_path):
    config = _config(tmp_path)
    (tmp_path / "stl_out" / "Cat" / "Pack").mkdir(parents=True)

    reconcile_library(config, dry_run=True)

    conn = library_db.connect(config.config_path)
    try:
        assert library_folders.folders(conn) == []
    finally:
        conn.close()


# --- whether a library is there at all ---


def _synced(tmp_path, conn, *libraries):
    library_folders.sync(conn, _config(tmp_path, *libraries))
    return library_folders.folders(conn)[0]


def test_a_library_with_packs_on_disk_is_available_and_writable(tmp_path, conn):
    (tmp_path / "stl_out" / "Cat").mkdir(parents=True)
    library = _synced(tmp_path, conn)

    assert library_folders.state(conn, library) == library_folders.FolderState(read_only=False, unavailable=False)


def test_a_read_only_mount_is_read_only(tmp_path, conn, monkeypatch):
    (tmp_path / "stl_out" / "Cat").mkdir(parents=True)
    library = _synced(tmp_path, conn)
    real = os.statvfs

    def read_only(path):
        found = real(path)
        return os.statvfs_result((*found[:8], found.f_flag | os.ST_RDONLY, found.f_namemax))

    monkeypatch.setattr(library_folders.os, "statvfs", read_only)

    assert library_folders.state(conn, library).read_only is True


def test_a_library_that_is_not_there_is_unavailable(tmp_path, conn):
    library = _synced(tmp_path, conn)  # never created

    found = library_folders.state(conn, library)

    assert found.unavailable and "is not a folder" in found.why


def test_an_empty_library_holding_packs_in_the_database_is_unavailable(tmp_path, conn):
    """An unmounted share is usually an empty folder. Read as a library
    emptied, every pack in it would be reported missing."""
    (tmp_path / "stl_out").mkdir()
    library = _synced(tmp_path, conn)
    _adopt(conn, tmp_path / "stl_out" / "Cat" / "Pack")

    found = library_folders.state(conn, library)

    assert found.unavailable and "the library holds 1 pack. " in found.why


def test_an_empty_library_with_no_packs_is_just_empty(tmp_path, conn):
    (tmp_path / "stl_out").mkdir()
    library = _synced(tmp_path, conn)

    assert not library_folders.state(conn, library).unavailable


def test_what_state_found_is_kept_with_since_when(tmp_path, conn):
    library = _synced(tmp_path, conn)
    missing = library_folders.FolderState(read_only=False, unavailable=True, why="gone")

    library_folders.remember(conn, library, missing)
    since = library_folders.folder(conn, library.id).unavailable_since
    library_folders.remember(conn, library, missing)

    assert since is not None and library_folders.folder(conn, library.id).unavailable_since == since
    library_folders.remember(conn, library, library_folders.FolderState(read_only=True, unavailable=False))
    back = library_folders.folder(conn, library.id)
    assert (back.unavailable_since, back.read_only) == (None, True)


# --- may it be written now: one door ---

READ_ONLY = library_folders.FolderState(read_only=True, unavailable=False)


def _answering(monkeypatch, found: library_folders.FolderState) -> list[str]:
    """state() answering `found`; the labels it is asked about, in order."""
    asked: list[str] = []

    def state(conn, library):
        asked.append(library.label)
        return found

    monkeypatch.setattr(library_folders, "state", state)
    return asked


def test_one_ask_gives_the_state_and_the_sentence_and_another_word_asks_nothing(tmp_path, conn, monkeypatch):
    library = _synced(tmp_path, conn)
    asked = _answering(monkeypatch, READ_ONLY)

    refused = library_folders.refusal(conn, library, "renamed")
    of_removing = dataclasses.replace(refused, doing="removed")

    assert asked == ["stl_out"]
    assert refused and refused.found == READ_ONLY
    assert refused.sentence == (
        "“stl_out” is read-only (the share is mounted read-only), so nothing in it can be renamed."
    )
    assert of_removing.sentence == refused.sentence.replace("renamed", "removed")
    assert library_folders.folder(conn, library.id).read_only  # kept, for the pages


def test_a_library_that_may_be_written_is_false_and_says_nothing(tmp_path, conn, monkeypatch):
    library = _synced(tmp_path, conn)
    _answering(monkeypatch, library_folders.FolderState(read_only=False, unavailable=False))

    refused = library_folders.refusal(conn, library, "renamed")

    assert not refused and refused.sentence is None


def test_a_page_asks_again_only_about_a_library_last_found_refused(tmp_path, conn, monkeypatch):
    """A page trusts a library last found writable; one last found
    refused is asked again, or a share that came back would keep its
    buttons hidden with nothing left to press that would notice."""
    library = _synced(tmp_path, conn)
    asked = _answering(monkeypatch, READ_ONLY)

    trusted = library_folders.refusal(conn, library, "moved", ask="if refused")
    library_folders.remember(conn, library, READ_ONLY)
    again = library_folders.refusal(conn, library_folders.folder(conn, library.id), "moved", ask="if refused")

    assert not trusted and again
    assert asked == ["stl_out"]


def test_never_asks_and_says_what_was_last_found_without_its_reason(tmp_path, conn, monkeypatch):
    library = _synced(tmp_path, conn)
    library_folders.remember(conn, library, library_folders.FolderState(read_only=False, unavailable=True, why="gone"))
    asked = _answering(monkeypatch, READ_ONLY)

    refused = library_folders.refusal(conn, library_folders.folder(conn, library.id), "shown to viewers", ask="never")

    assert asked == []
    assert refused.found.unavailable
    assert refused.sentence == "“stl_out” is not there, so nothing in it can be shown to viewers."


def test_a_set_aside_library_is_refused_without_asking_its_share(tmp_path, conn, monkeypatch):
    library_folders.sync(conn, _config(tmp_path, "stl_out", "Models"))
    library_folders.sync(conn, _config(tmp_path, "stl_out"))
    models = next(library for library in library_folders.folders(conn) if library.label == "Models")
    asked = _answering(monkeypatch, READ_ONLY)

    refused = library_folders.refusal(conn, models, consequence=library_folders.NO_NEW_PACKS)

    assert models.set_aside_at is not None and asked == []
    assert refused.sentence == "“Models” is set aside, so no new pack can be filed into it."



def test_a_library_whose_packs_are_not_read_is_said_in_one_shape(tmp_path, conn, monkeypatch):
    """Set aside, waiting for its review, or not there: each sentence
    ends "so nothing in it is read"; the one that was missing said "can
    be read"."""
    library_folders.sync(conn, _config(tmp_path, "stl_out", "Models"))
    library_folders.sync(conn, _config(tmp_path, "stl_out"))
    stl_out, models = (
        next(library for library in library_folders.folders(conn) if library.label == label)
        for label in ("stl_out", "Models")
    )
    _answering(monkeypatch, library_folders.FolderState(read_only=False, unavailable=True, why="gone"))

    assert library_folders.read_refusal(conn, models) == "“Models” is set aside, so nothing in it is read."
    assert library_folders.read_refusal(conn, dataclasses.replace(stl_out, in_review=True)) == (
        "“stl_out” waits for its review on the Libraries page, so nothing in it is read until then."
    )
    assert library_folders.read_refusal(conn, stl_out) == "“stl_out” is not there (gone), so nothing in it is read."

def test_a_pre_check_asks_and_keeps_nothing(tmp_path, conn, monkeypatch):
    library = _synced(tmp_path, conn)
    _answering(monkeypatch, READ_ONLY)

    refused = library_folders.refusal(conn, library, consequence=library_folders.NO_NEW_PACKS, keep=False)

    assert refused.found.read_only
    assert not library_folders.folder(conn, library.id).read_only


# --- schema 40 ---


def _back_to_schema_39(conn: sqlite3.Connection) -> None:
    """The two tables as schema 39 made them, rows kept, and no
    library_folders. SQLite will not DROP a column that references
    another table, so each is rebuilt without it."""
    conn.execute("PRAGMA foreign_keys = OFF")
    for table in ("packs", "library_imports"):
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
        old = re.sub(r",(\s*--[^\n]*)*\s*folder_id INTEGER REFERENCES library_folders\(id\)", "", sql)
        assert old != sql
        columns = ", ".join(row[1] for row in conn.execute(f"PRAGMA table_info({table})") if row[1] != "folder_id")
        conn.execute(old.replace(f"CREATE TABLE {table}", f"CREATE TABLE {table}_39", 1))
        conn.execute(f"INSERT INTO {table}_39 SELECT {columns} FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_39 RENAME TO {table}")
    conn.execute("DROP TABLE library_folders")
    conn.execute("PRAGMA user_version = 39")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def test_a_database_at_schema_39_gains_the_libraries_and_keeps_every_row(tmp_path, conn):
    pack = _adopt(conn, tmp_path / "stl_out" / "Cat" / "Pack", "adopted-kept")
    library_db.start_import(conn, "[]", None)
    _back_to_schema_39(conn)

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 40
    assert {"idx_packs_folder_id", "idx_library_imports_folder_id"} <= {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert [tuple(row) for row in conn.execute("SELECT unit_id, folder_id FROM packs")] == [("adopted-kept", None)]
    assert [tuple(row) for row in conn.execute("SELECT folder_id FROM library_imports")] == [(None,)]
    assert library_folders.folders(conn) == []

    library_folders.sync(conn, _config(tmp_path))

    assert _library_of(conn, pack) == "stl_out"



def _before_schema_82(conn) -> None:
    """The library table as it was before schema 82: ids without
    AUTOINCREMENT, which SQLite gives again once the highest is gone."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='library_folders'").fetchone()[0]
    indexes = [
        row[0]
        for row in conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='library_folders'")
        if row[0]
    ]
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(sql.replace("library_folders", "library_folders_old").replace(" AUTOINCREMENT", ""))
    conn.execute("INSERT INTO library_folders_old SELECT * FROM library_folders")
    conn.execute("DROP TABLE library_folders")
    conn.execute("ALTER TABLE library_folders_old RENAME TO library_folders")
    for index in indexes:
        conn.execute(index)
    conn.execute("PRAGMA user_version = 81")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def _table_sql(conn) -> str:
    return conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='library_folders'").fetchone()[0]


def test_schema_82_keeps_every_library_and_what_names_it_and_gives_no_id_twice(tmp_path, conn):
    """The table is rebuilt with AUTOINCREMENT. Its rows keep their ids,
    and the rows that cascade from a library - its Clean-up steps, its
    duplicate choices - are not taken by the rebuild's DROP."""
    library_folders.sync(conn, _config(tmp_path, "stl_out", "Models"))
    pack_a = _adopt(conn, tmp_path / "Models" / "Cat" / "A")
    pack_b = _adopt(conn, tmp_path / "Models" / "Cat" / "B")
    models = next(library for library in library_folders.folders(conn) if library.label == "Models")
    with conn:
        conn.execute("UPDATE packs SET folder_id = ?", (models.id,))
        conn.execute("INSERT INTO library_cleanup (folder_id, step, ran_at) VALUES (?, 'junk', 'then')", (models.id,))
        conn.execute(
            "INSERT INTO duplicate_choices (pair, folder_id, pack_a, pack_b, goes, chosen_at) "
            "VALUES ('a|b', ?, ?, ?, 'a', 'then')",
            (models.id, pack_a, pack_b),
        )
    before = [dict(row) for row in conn.execute("SELECT * FROM library_folders ORDER BY id")]
    _before_schema_82(conn)
    assert "AUTOINCREMENT" not in _table_sql(conn)

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 82
    assert "AUTOINCREMENT" in _table_sql(conn)
    # By name: a database that gained its columns one by one has them in
    # another order than the rebuilt table, as live's had.
    assert [dict(row) for row in conn.execute("SELECT * FROM library_folders ORDER BY id")] == before
    assert [tuple(row) for row in conn.execute("SELECT folder_id, step FROM library_cleanup")] == [(models.id, "junk")]
    assert [tuple(row) for row in conn.execute("SELECT folder_id FROM duplicate_choices")] == [(models.id,)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert {f"idx_library_folders_{column}" for column in ("added_by", "thumbnails_held_by", "forgotten_by")} <= {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    with conn:
        conn.execute("DELETE FROM library_cleanup")
        conn.execute("DELETE FROM duplicate_choices")
        conn.execute("UPDATE packs SET folder_id = NULL")
    library_db.delete_library_folder(conn, models.id)
    library_folders.sync(conn, _config(tmp_path, "stl_out", "Other"))
    other = next(library for library in library_folders.folders(conn) if library.label == "Other")
    assert other.id == models.id + 1
    library_db.initialize_schema(conn)  # replayed: nothing to do
    assert library_folders.folder(conn, other.id).label == "Other"

def test_a_config_built_by_hand_is_one_library(tmp_path):
    config = _config(tmp_path)

    assert config.library_paths == (tmp_path / "stl_out",)
    assert dataclasses.replace(config, other_library_paths=(tmp_path / "stl_out",)).library_paths == (
        tmp_path / "stl_out",
    )


def test_the_server_s_startup_records_the_libraries(tmp_path):
    from fastapi.testclient import TestClient

    from omnichest3d.webui.app import create_app

    config = _config(tmp_path, "stl_lib", "Models")
    pack_path = tmp_path / "stl_lib" / "Cat" / "Pack"
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        pack = _adopt(conn, pack_path)  # recorded before its library was
    finally:
        conn.close()

    with TestClient(create_app(config)):
        pass

    conn = library_db.connect(config.config_path)
    try:
        assert [f.label for f in library_folders.folders(conn)] == ["stl_lib", "Models"]
        assert _library_of(conn, pack) == "stl_lib"
    finally:
        conn.close()


# --- No library named ---


def _no_library(tmp_path) -> Config:
    return dataclasses.replace(_config(tmp_path), stl_out_path=None)


def test_with_no_library_named_the_first_one_added_is_the_default(tmp_path, conn):
    """A container's image names none: its libraries are added on the
    Libraries page, and the oldest one in use is the default until
    another is chosen."""
    config = _no_library(tmp_path)
    library_folders.sync(conn, config)
    assert library_folders.folders(conn) == []
    assert library_folders.default_folder(conn, config) is None

    for name in ("Models", "Prints"):
        (tmp_path / name).mkdir()
    models = library_folders.add(conn, config, str(tmp_path / "Models"), user_id=None)
    library_folders.add(conn, config, str(tmp_path / "Prints"), user_id=None)
    library_folders.sync(conn, config)

    assert library_folders.default_folder(conn, config).id == models.id


def test_a_library_the_variable_stops_naming_is_set_aside_with_its_packs(tmp_path, conn):
    named = _config(tmp_path)
    named.stl_out_path.mkdir()
    library_folders.sync(conn, named)
    _adopt(conn, named.stl_out_path / "Dragons" / "Red Dragon")

    library_folders.sync(conn, _no_library(tmp_path))

    (library,) = library_folders.folders(conn)
    assert library.set_aside_at is not None
    assert library_db.pack_count_in_library_folder(conn, library.id) == 1
    assert library_folders.default_folder(conn, _no_library(tmp_path)) is None
