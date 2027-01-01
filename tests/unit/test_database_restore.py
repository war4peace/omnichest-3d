"""Putting a copy of the database back, and the thumbnails it leaves missing
shrunk from the large pictures.

A copy is checked before anything changes; Restore stages it beside the
database, copies the database as it is now, and restarts; the next start
swaps the files before anything opens them, and puts the old ones back
when the copy does not open.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import after_restore, database_copies, database_restore, library_db
from omnichest3d.execution import picture_thumbnails
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.run_state import RunMeta, now_iso, write_current_run_pointer, write_run_meta
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.planning import pack_technologies
from omnichest3d.webui import restart
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import SESSION_COOKIE_NAME


@pytest.fixture
def config(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    return config


@pytest.fixture
def restarts(monkeypatch):
    """The restart a restore asks for, caught instead of done."""
    asked = []
    monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: asked.append(kwargs))
    return asked


def _client(config):
    client = TestClient(create_app(config))
    client.__enter__()
    _login_as_admin(client)
    return client


def _copy(config, *, with_pictures=False):
    return database_copies.make_copy(config, with_pictures=with_pictures, made_by="by-hand")


def _count(config, sql):
    conn = library_db.connect(config.database_path)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


# --- the checks ----------------------------------------------------------------------


def test_a_copy_that_is_not_a_whole_database_of_this_tool_is_refused(tmp_path, config):
    text = tmp_path / "notes.db"
    text.write_text("what each backup was for")
    theirs = tmp_path / "plex.db"
    sqlite3.connect(theirs).execute("CREATE TABLE library (x)").connection.close()
    newer = _copy(config).library_file
    conn = sqlite3.connect(newer)
    conn.execute("PRAGMA user_version = 999")
    conn.close()
    time.sleep(1.1)
    pair = _copy(config, with_pictures=True)
    conn = sqlite3.connect(pair.pictures_file)
    with conn:
        conn.execute("UPDATE meta SET value = 'someone else' WHERE key = 'store_id'")
    conn.close()

    assert database_restore.check_copy(text) == "notes.db is not a database."
    assert database_restore.check_copy(theirs) == "This is not a backup of an OmniChest 3D database."
    assert database_restore.check_copy(newer).startswith("This backup was made by a newer version")
    assert database_restore.check_copy(pair.library_file, pair.pictures_file).startswith("Its pictures were not")


# --- the whole of it ---------------------------------------------------------------------


def test_restoring_a_copy_of_the_library_brings_its_state_back_across_a_restart(config, restarts, tmp_path):
    made = _copy(config)
    time.sleep(1.1)
    generate_missing_thumbnails(config)  # drawn after the copy: the restore drops it
    _pack(tmp_path / "stl_lib", "Fantasy", "Wyvern")  # filed after the copy
    reconcile_library(config)
    pack_technologies.set_for(config.config_path, unit_id="u1", technology="fdm", found=None, source_name="x")
    write_current_run_pointer(config.config_path, "run-after-the-copy")
    client = _client(config)

    page = client.get(f"/admin/database/copies/{made.name}/restore").text
    assert "1 pack is in the library but not in this backup." in page
    assert 'value="shrink" checked' in page and 'value="draw"' in page
    assert "1 model needs a thumbnail" in page and "Draw them again, " in page
    r = client.post(
        f"/admin/database/copies/{made.name}/restore", data={"thumbnails": "draw", "csrf_token": _csrf(page)}
    )

    said = " ".join(r.text.split())
    assert f"starting again on the backup {made.name}: it puts the backup in place and opens it first." in said
    assert len(restarts) == 1
    assert (config.database_path / database_restore.PENDING).is_file()
    before = [copy for copy in database_copies.kept_copies(config) if copy.made_by == "before-restore"]
    assert len(before) == 1
    client.__exit__(None, None, None)

    # The next start.
    client = _client(config)

    assert _count(config, "SELECT COUNT(*) FROM packs") == 1
    assert not (config.database_path / database_restore.PENDING).exists()
    assert not (config.database_path / database_restore.STAGED).exists()
    assert pack_technologies.load(config.config_path) == {}
    assert not (config.config_path / "runs" / "current.json").exists()
    assert f"The database was restored from {made.name} on" in client.get("/admin/database").text
    # The thumbnails it left missing are drawn, as chosen.
    jobs = client.app.state.thumbnail_backfill_jobs
    deadline = time.monotonic() + 30
    while jobs.current is None or jobs.current.status == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert _count(config, "SELECT COUNT(*) FROM images.thumbnails") == 1
    client.__exit__(None, None, None)


def test_the_copy_restored_stays_a_copy_of_its_own(config, restarts):
    """Found on a scratch server: staged as a hard link, the kept copy
    became the live database when it opened, and was written in place."""
    made = _copy(config)
    before = made.library_file.read_bytes()

    database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="draw")
    database_restore.apply_pending(config)
    conn = library_db.connect(config.database_path)
    library_db.set_meta(conn, "written", "after the restore")
    conn.close()

    assert made.library_file.read_bytes() == before
    assert os.stat(made.library_file).st_ino != os.stat(config.database_path / "omnichest3d.db").st_ino


def _refusal(page: str) -> str:
    """What the page says in red, and not any words the page holds: its
    script's comments once said what this looked for."""
    return " ".join(re.findall(r'role="alert">([^<]*)<', page))


def test_a_damaged_copy_is_refused_when_restore_is_pressed_and_nothing_changes(config, restarts):
    """The confirmation opens without reading every page - from a share
    that took 299 s for a copy with its pictures - and Restore reads them
    once the files are beside the database, before anything changes."""
    made = _copy(config)
    conn = sqlite3.connect(made.library_file)
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    # A table the confirmation has no reason to read.
    (root,) = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'tested_slicers'").fetchone()
    conn.close()
    data = bytearray(made.library_file.read_bytes())
    data[(root - 1) * page_size : (root - 1) * page_size + 64] = b"\xff" * 64
    made.library_file.write_bytes(bytes(data))
    client = _client(config)
    try:
        page = client.get(f"/admin/database/copies/{made.name}/restore")
        r = client.post(
            f"/admin/database/copies/{made.name}/restore", data={"thumbnails": "draw", "csrf_token": _csrf(page.text)}
        )
    finally:
        client.__exit__(None, None, None)

    assert page.status_code == 200 and _refusal(page.text) == ""
    assert r.status_code == 409 and _refusal(r.text) == f"{database_copies.LIBRARY_FILE} is damaged."
    assert restarts == []
    assert not (config.database_path / database_restore.PENDING).exists()
    assert not (config.database_path / database_restore.STAGED).exists()


@pytest.mark.parametrize("thorough", [False, True], ids=["as the confirmation opens", "as Restore is pressed"])
@pytest.mark.parametrize("which", ["library_file", "pictures_file"])
def test_a_copy_too_damaged_to_say_whose_it_is_cannot_be_read(config, which, thorough):
    """It was called no copy of this tool's database, and its pictures
    no pair of its library's."""
    copy = _copy(config, with_pictures=True)
    damaged = getattr(copy, which)
    data = bytearray(damaged.read_bytes())
    page_size = int.from_bytes(data[16:18], "big")
    for page in range(1, len(data) // page_size):  # every page but the first, its header
        data[page * page_size : page * page_size + 64] = b"\xff" * 64
    damaged.write_bytes(bytes(data))

    said = database_restore.check_copy(copy.library_file, copy.pictures_file, thorough=thorough)
    assert said.startswith((f"{damaged.name} cannot be read: ", f"{damaged.name} is damaged."))


def test_every_page_is_read_only_once_the_files_are_beside_the_database(config, restarts, monkeypatch):
    made = _copy(config, with_pictures=True)
    checked = []
    real = database_restore.check_copy

    def spied(library, pictures=None, *, thorough=True):
        checked.append((library.parent.name, thorough))
        return real(library, pictures, thorough=thorough)

    monkeypatch.setattr(database_restore, "check_copy", spied)
    client = _client(config)
    try:
        page = client.get(f"/admin/database/copies/{made.name}/restore").text
        assert checked == [(made.name, False)]
        client.post(f"/admin/database/copies/{made.name}/restore", data={"csrf_token": _csrf(page)})
    finally:
        client.__exit__(None, None, None)

    assert checked[1:] == [(made.name, False), (database_restore.STAGED, True)]
    assert len(restarts) == 1


def test_a_copy_that_does_not_fit_beside_the_database_is_refused(config, monkeypatch):
    made = _copy(config)
    monkeypatch.setattr(database_copies, "free_in", lambda _path: 1000)

    with pytest.raises(database_restore.RestoreRefused, match="Not enough room beside the database"):
        database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="draw")
    assert not (config.database_path / database_restore.PENDING).exists()


def test_a_copy_with_its_pictures_replaces_both_files(config, restarts):
    conn = library_db.connect(config.database_path)
    library_db.record_thumbnail(conn, conn.execute("SELECT id FROM models").fetchone()[0], b"the backup's")
    conn.close()
    made = _copy(config, with_pictures=True)
    conn = library_db.connect(config.database_path)
    with conn:
        conn.execute("UPDATE images.thumbnails SET thumbnail_data = 'drawn since'")
    conn.close()

    database_restore.stage(config, made.library_file, made.pictures_file, name=made.name, thumbnails=None)
    outcome = database_restore.apply_pending(config)

    assert outcome.ok
    conn = library_db.connect(config.database_path)
    assert after_restore.thumbnails_owed(conn) == (None, set())
    conn.close()
    assert _count(config, "SELECT thumbnail_data FROM images.thumbnails") == b"the backup's"


def test_a_copy_that_does_not_open_leaves_the_database_as_it_was(config, restarts):
    made = _copy(config)
    database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="draw")
    staged = config.database_path / database_restore.STAGED / "omnichest3d.db"
    staged.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    _pack(config.stl_out_path, "Fantasy", "Wyvern")
    reconcile_library(config)

    outcome = database_restore.apply_pending(config)

    assert not outcome.ok and outcome.why.startswith("it did not open")
    assert _count(config, "SELECT COUNT(*) FROM packs") == 2
    assert not (config.database_path / database_restore.PENDING).exists()
    client = _client(config)
    assert f"The restore of {made.name} on" in client.get("/admin/database").text
    client.__exit__(None, None, None)


# --- who is signed in ------------------------------------------


@pytest.mark.parametrize("vacuumed", [True, False], ids=["vacuumed", "not-vacuumed"])
def test_a_copy_holds_no_session_nor_anything_of_its_token(config, monkeypatch, vacuumed):
    """A session's token is a cookie that signs its holder in, and a copy
    leaves the server. Nothing of it is left in the file's free pages
    either, when the search index's VACUUM, best-effort, did not run."""
    if not vacuumed:
        monkeypatch.setattr(library_db.connection, "_empty_the_search_index", lambda dest: None)
    client = _client(config)
    token = client.cookies[SESSION_COOKIE_NAME]
    client.__exit__(None, None, None)
    assert _count(config, "SELECT COUNT(*) FROM sessions") == 1

    made = _copy(config)
    copy = sqlite3.connect(f"{made.library_file.as_uri()}?mode=ro", uri=True)
    try:
        assert copy.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    finally:
        copy.close()
    held = made.library_file.read_bytes()
    assert token.encode() not in held and library_db.session_key(token).encode() not in held
    assert _count(config, "SELECT COUNT(*) FROM sessions") == 1  # the live one is the copy's business only


def _printers(config) -> dict:
    """Each printer's key, by its name."""
    conn = library_db.connect(config.database_path)
    try:
        return {p["name"]: p["moonraker_key"] for p in library_db.list_printers(conn)}
    finally:
        conn.close()


def _ids(config) -> dict[str, int]:
    conn = library_db.connect(config.database_path)
    try:
        return {p["name"]: p["id"] for p in library_db.list_printers(conn)}
    finally:
        conn.close()


def _add_printer(config, name, url, key) -> int:
    conn = library_db.connect(config.database_path)
    try:
        printer_id = library_db.add_printer(conn, name, "fdm")
        library_db.set_printer_moonraker(conn, printer_id, url=url, api_key=key)
        return printer_id
    finally:
        conn.close()


@pytest.mark.parametrize("vacuumed", [True, False], ids=["vacuumed", "not-vacuumed"])
def test_a_copy_holds_no_printers_key(config, monkeypatch, vacuumed):
    """Whoever holds a Moonraker key can stop the machine. Nothing of it is
    in the file's free pages."""
    if not vacuumed:
        monkeypatch.setattr(library_db.connection, "_empty_the_search_index", lambda dest: None)
    _add_printer(config, "Voron", "http://voron.home", "scratch-key-0123456789")
    _add_printer(config, "Mono", "http://mono.home", None)

    made = _copy(config)

    assert b"scratch-key-0123456789" not in made.library_file.read_bytes()
    copy = sqlite3.connect(f"{made.library_file.as_uri()}?mode=ro", uri=True)
    try:
        assert dict(copy.execute("SELECT name, moonraker_key FROM printers")) == {"Voron": "", "Mono": None}
    finally:
        copy.close()
    assert _printers(config) == {"Voron": "scratch-key-0123456789", "Mono": None}
    # So the daily copy still sees that nothing changed since.
    digest = database_copies.live_digests(config, with_pictures=False)[0]
    assert digest == database_copies.file_digest(made.library_file)


def test_a_restore_keeps_the_key_of_each_printer_there_still_is(config, restarts):
    """By its address, or by its name when it has moved to another since.
    One the live database no longer has says that its key is needed."""
    voron = _add_printer(config, "Voron", "http://voron.home", "voron's")
    moved = _add_printer(config, "Moved", "http://192.0.2.50", "moved's")
    gone = _add_printer(config, "Gone", "http://gone.home", "gone's")
    cleared = _add_printer(config, "Cleared", "http://cleared.home", "cleared's")
    _add_printer(config, "Mono", "http://mono.home", None)
    made = _copy(config)
    conn = library_db.connect(config.database_path)
    library_db.set_printer_name(conn, voron, "Voron 2.4")
    library_db.set_printer_moonraker_key(conn, voron, "voron's new one")
    library_db.set_printer_moonraker_url(conn, moved, "http://192.0.2.60")
    library_db.set_printer_moonraker_key(conn, cleared, None)
    library_db.remove_printer(conn, gone)
    conn.close()

    database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="draw")
    assert database_restore.apply_pending(config).ok

    assert _printers(config) == {
        "Voron": "voron's new one", "Moved": "moved's", "Gone": "", "Cleared": None, "Mono": None
    }
    client = _client(config)
    try:
        pages = {name: client.get(f"/printers/{printer_id}").text for name, printer_id in _ids(config).items()}
        page = "".join(client.get(f"/printers/{printer_id}?edit=1").text for printer_id in _ids(config).values())
    finally:
        client.__exit__(None, None, None)
    said = "A backup of the database holds no key. Type this printer's key again"
    assert [name for name, page in pages.items() if said in page] == ["Gone"]
    assert page.count('placeholder="a key is needed"') == 1 and page.count('placeholder="a key is set"') == 2


def test_a_copy_from_before_the_keys_were_left_out_brings_back_none_of_the_live_ones(config, restarts):
    """Its own key stays only for a printer the live database has no more."""
    _add_printer(config, "Voron", "http://voron.home", "new")
    made = _copy(config)
    conn = sqlite3.connect(made.library_file)
    with conn:
        conn.execute("UPDATE printers SET moonraker_key = 'old'")
        conn.execute(
            "INSERT INTO printers (name, printer_type, created_at, moonraker_url, moonraker_key) "
            "VALUES ('Older', 'fdm', '2026-01-01T00:00:00+00:00', 'http://older.home', 'older')"
        )
    conn.close()

    database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="draw")
    assert database_restore.apply_pending(config).ok

    assert _printers(config) == {"Voron": "new", "Older": "older"}


def test_a_restore_signs_everyone_out_even_from_a_copy_that_holds_sessions(config, restarts):
    """A copy made by an old version holds the sessions of its day: one ended
    since, by signing out, must not be open again on the restored database."""
    client = _client(config)
    token = client.cookies[SESSION_COOKIE_NAME]
    made = _copy(config)
    conn = sqlite3.connect(made.library_file)
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, 1, ?, ?)",
            (library_db.session_key(token), "2026-12-06T00:00:00+00:00", "2099-01-01T00:00:00+00:00"),
        )
    conn.close()
    page = client.get("/admin/database").text
    client.post("/logout", data={"csrf_token": _csrf(page)}, follow_redirects=False)
    client.__exit__(None, None, None)
    assert _count(config, "SELECT COUNT(*) FROM sessions") == 0

    database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="draw")
    assert database_restore.apply_pending(config).ok

    assert _count(config, "SELECT COUNT(*) FROM sessions") == 0
    with TestClient(create_app(config)) as holder:
        holder.cookies.set(SESSION_COOKIE_NAME, token)
        r = holder.get("/admin/database", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?")


def test_the_restore_pop_up_says_who_signs_in_and_what_comes_back(config, restarts):
    made = _copy(config)
    client = _client(config)
    try:
        page = client.get(f"/admin/database/copies/{made.name}/restore").text
        r = client.post(
            f"/admin/database/copies/{made.name}/restore", data={"thumbnails": "draw", "csrf_token": _csrf(page)}
        )
    finally:
        client.__exit__(None, None, None)

    said = " ".join(page.split())
    assert "Everyone must sign in again, with the accounts and passwords in this backup." in said
    assert "removed since this backup was made come back. Those added since are lost." in said
    assert "through the sign-in page: everyone signs in again" in " ".join(r.text.split())


# --- refused ---------------------------------------------------------------------------


def test_a_restore_is_refused_while_anything_runs_or_a_run_is_unfinished(config, restarts):
    made = _copy(config)
    client = _client(config)
    token = _csrf(client.get("/admin/database").text)
    data = {"thumbnails": "draw", "csrf_token": token}

    release = __import__("threading").Event()
    client.app.state.print_archive_jobs.start("print_archive_scan", lambda cancel: release.wait(10) and "done")
    busy = client.post(f"/admin/database/copies/{made.name}/restore", data=data)
    release.set()
    while client.app.state.print_archive_jobs.current.status == "running":
        time.sleep(0.02)
    write_run_meta(config.config_path, RunMeta(run_id="run-crashed", status="in_progress", started_at=now_iso()))
    write_current_run_pointer(config.config_path, "run-crashed")
    unfinished = client.post(f"/admin/database/copies/{made.name}/restore", data=data)
    unchosen = client.post(f"/admin/database/copies/{made.name}/restore", data={"csrf_token": token})

    assert busy.status_code == 409 and "Print archive is running" in busy.text
    assert unfinished.status_code == 409
    assert "A run a restart cut off is not tidied up yet: the Import page" in unfinished.text
    assert "Run tab says what is left." in unfinished.text
    assert unchosen.status_code == 409 and "Choose how the thumbnails come back." in unchosen.text
    assert restarts == []
    assert not (config.database_path / database_restore.PENDING).exists()
    client.__exit__(None, None, None)


# --- going back after a copy with its pictures ---------------------


def _thumbnail(config, model_id):
    conn = library_db.connect(config.database_path)
    try:
        return library_db.get_thumbnail_data(conn, model_id)
    finally:
        conn.close()


def _id_reused_after(config, tmp_path, make_pair):
    """Tower's model has the newest id when the pair is made; Tower is
    deleted and Plank filed, which takes that id. The fixture's Dragon is
    drawn too, and stays as it was."""
    _pack(tmp_path / "stl_lib", "Fantasy", "Tower", {"tower.stl": _tetrahedron()})
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    library_db.record_thumbnail(
        conn, conn.execute("SELECT id FROM models WHERE relative_path = 'dragon.stl'").fetchone()[0], b"Dragon"
    )
    tower = conn.execute("SELECT id FROM models WHERE relative_path = 'tower.stl'").fetchone()[0]
    library_db.record_thumbnail(conn, tower, b"Tower")
    conn.close()
    pair = make_pair()
    conn = library_db.connect(config.database_path)
    library_db.delete_pack(conn, conn.execute("SELECT pack_id FROM models WHERE id = ?", (tower,)).fetchone()[0])
    conn.close()
    shutil.rmtree(tmp_path / "stl_lib" / "Fantasy" / "Tower")
    _pack(tmp_path / "stl_lib", "Fantasy", "Plank", {"plank.stl": _tetrahedron()})
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    plank = conn.execute("SELECT id FROM models WHERE relative_path = 'plank.stl'").fetchone()[0]
    library_db.record_thumbnail(conn, plank, b"Plank")
    conn.close()
    assert plank == tower  # the id really is reused
    return pair, plank


def _restore_now(config, copy):
    database_restore.stage(
        config, copy.library_file, copy.pictures_file, name=copy.name, thumbnails=None if copy.with_pictures else "draw"
    )
    return database_restore.apply_pending(config)


def _before_a_restore(config):
    (before,) = [copy for copy in database_copies.kept_copies(config) if copy.made_by == "before-restore"]
    return before


def test_going_back_after_a_copy_with_its_pictures_puts_the_pictures_back(config, restarts, tmp_path):
    """*Before a restore* was the library alone, so going back kept the
    pair's pictures beside it, and model 2, now Plank, showed Tower's."""
    pair, plank = _id_reused_after(config, tmp_path, lambda: _copy(config, with_pictures=True))
    page = _client(config).get(f"/admin/database/copies/{pair.name}/restore").text
    assert "The current database is backed up first, with its pictures. To undo this, restore that backup." in page
    assert "There is no room" not in page

    assert _restore_now(config, pair).ok
    assert _thumbnail(config, plank) == b"Tower"  # right: the pair's library
    before = _before_a_restore(config)
    assert before.with_pictures
    assert _restore_now(config, before).ok

    assert _thumbnail(config, plank) == b"Plank"
    assert _count(config, "SELECT GROUP_CONCAT(thumbnail_data, ' ') FROM images.thumbnails") == "Dragon Plank"


def test_without_room_for_the_pictures_going_back_makes_every_thumbnail_again(config, restarts, tmp_path, monkeypatch):
    pair, plank = _id_reused_after(config, tmp_path, lambda: _copy(config, with_pictures=True))
    monkeypatch.setattr(database_restore, "_room_for_pictures", lambda _config, _staged: False)
    page = " ".join(_client(config).get(f"/admin/database/copies/{pair.name}/restore").text.split())
    assert (
        "The current database is backed up first. To undo this, restore that backup. There is no room to copy its "
        "pictures, so every thumbnail would then be made again." in page
    )

    assert _restore_now(config, pair).ok
    before = _before_a_restore(config)
    assert not before.with_pictures
    # Dragon's too, which was right: nothing vouches for any of them.
    assert database_restore.summary(config, before.library_file, None).need_thumbnails == 2
    assert _restore_now(config, before).ok

    assert _thumbnail(config, plank) is None
    assert _count(config, "SELECT COUNT(*) FROM images.thumbnails") == 0


def _plain_copy(config, folder, *, with_pictures):
    """An Export: the files as they are, sharing their store_id, with no
    backup_taken_at (database_export)."""
    folder.mkdir()
    conn = library_db.connect(config.database_path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA images.wal_checkpoint(TRUNCATE)")
    conn.close()
    names = ("omnichest3d.db", "thumbnails.db") if with_pictures else ("omnichest3d.db",)
    for name in names:
        shutil.copyfile(config.database_path / name, folder / name)
    library = folder / "omnichest3d.db"
    pictures = folder / "thumbnails.db" if with_pictures else None
    return SimpleNamespace(name=folder.name, library_file=library, pictures_file=pictures, with_pictures=with_pictures)


def test_an_export_s_pair_restored_does_not_pair_with_a_copy_exported_before_it(config, restarts, tmp_path):
    """An Export keeps the store_id it shares with the pictures, so one of
    the library alone, exported after the id was reused, paired with the
    Export pair's pictures once those were restored: step (f) kept Tower's
    picture for Plank. The pictures put in place get a fresh id."""
    pair, plank = _id_reused_after(config, tmp_path, lambda: _plain_copy(config, tmp_path / "pair", with_pictures=True))
    later = _plain_copy(config, tmp_path / "later", with_pictures=False)

    assert _restore_now(config, pair).ok
    assert _thumbnail(config, plank) == b"Tower"
    assert _restore_now(config, later).ok

    assert _thumbnail(config, plank) is None


def test_a_restore_of_a_copy_with_its_pictures_holds_every_job_back_while_it_copies(config, restarts, monkeypatch):
    """The copy made first holds both files, copied one after the other,
    as Back up now's does."""
    made = _copy(config, with_pictures=True)
    client = _client(config)
    held = []
    monkeypatch.setattr(
        database_restore, "stage", lambda *args, **kwargs: held.append(client.app.state.pictures_copy.is_set())
    )
    page = client.get(f"/admin/database/copies/{made.name}/restore").text

    client.post(f"/admin/database/copies/{made.name}/restore", data={"csrf_token": _csrf(page)})

    assert held == [True]
    assert not client.app.state.pictures_copy.is_set()
    client.__exit__(None, None, None)


# --- shrinking the large pictures --------------------------------------------------------


def _drawn_then_lost(config, *names) -> None:
    """Drawn, so each model has its large picture; then its thumbnail
    lost, as a restore loses those made after its copy."""
    generate_missing_thumbnails(config)
    conn = library_db.connect(config.database_path)
    with conn:
        conn.execute("DELETE FROM images.thumbnails")
    conn.close()


def test_a_usable_large_picture_becomes_the_thumbnail_and_is_marked(config):
    _drawn_then_lost(config)

    result = picture_thumbnails.shrink_large_pictures(config)

    assert (result.considered, result.shrunk, result.left) == (1, 1, 0)
    conn = library_db.connect(config.database_path)
    try:
        assert conn.execute("SELECT from_picture FROM images.thumbnails").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("why", ["the author's", "stale", "older than the file", "a link"])
def test_a_picture_that_is_not_this_model_s_drawing_now_is_left_to_be_drawn(config, why):
    _drawn_then_lost(config)
    pack = config.stl_out_path / "Fantasy" / "Dragon"
    picture = pack / "_img_" / "dragon.jpg"
    conn = library_db.connect(config.database_path)
    with conn:
        if why == "the author's":
            conn.execute(
                "INSERT INTO pack_original_images (pack_id, relative_path) SELECT id, '_img_/dragon.jpg' FROM packs"
            )
        elif why == "stale":
            conn.execute("UPDATE models SET preview_stale = 1")
    conn.close()
    if why == "older than the file":
        os.utime(picture, (time.time() - 3600, time.time() - 3600))
    elif why == "a link":
        moved = pack / "elsewhere.jpg"
        picture.rename(moved)
        picture.symlink_to(moved)

    result = picture_thumbnails.shrink_large_pictures(config)

    assert (result.shrunk, result.left) == (0, 1)


def test_after_a_restore_that_chose_to_shrink_the_thumbnails_come_from_the_pictures(config, restarts):
    """The copy is older than the drawing: its thumbnail is dropped, and
    the large picture the drawing left gives it back, shrunk."""
    made = _copy(config)
    time.sleep(1.1)  # drawn after the copy, to the second
    generate_missing_thumbnails(config)
    database_restore.stage(config, made.library_file, None, name=made.name, thumbnails="shrink")

    client = _client(config)
    jobs = client.app.state.thumbnail_backfill_jobs
    deadline = time.monotonic() + 30
    while jobs.current is None or jobs.current.status == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)

    assert jobs.current.summary.startswith("1 thumbnail shrunk from the large pictures.")
    assert _count(config, "SELECT from_picture FROM images.thumbnails") == 1
    client.__exit__(None, None, None)


def test_only_the_thumbnails_a_restore_takes_away_are_counted(config):
    """A model without a thumbnail now is owed one whatever is restored;
    the count is of those the restore drops."""
    made = _copy(config)

    assert database_restore.summary(config, made.library_file, None).need_thumbnails == 0

    time.sleep(1.1)
    generate_missing_thumbnails(config)  # drawn after the copy

    assert database_restore.summary(config, made.library_file, None).need_thumbnails == 1


# --- a start stopped during the swap ---------------------------


class _Stopped(BaseException):
    """A kill or a power cut: no handler catches it."""


class _OsStoppedAt:
    """`os` as database_restore sees it, stopping before its k-th rename."""

    def __init__(self, k: int) -> None:
        self.k, self.renames = k, 0

    def __getattr__(self, name):
        return getattr(os, name)

    def replace(self, source, target):
        self.renames += 1
        if self.renames == self.k:
            raise _Stopped
        os.replace(source, target)


def _meta(config, schema, key="marker"):
    return _count(config, f"SELECT value FROM {schema}.meta WHERE key = '{key}'")


def _as_a_restart_leaves_it(config, marker):
    """The files as a Restart leaves them: an exec never closes the
    database, so both files' `-wal` and `-shm` stay, holding what was
    written last, here `marker` in each file's meta, not yet folded back."""
    folder = config.database_path
    conn = library_db.connect(folder)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    before = {name: (folder / name).read_bytes() for name in ("omnichest3d.db", "thumbnails.db")}
    with conn:
        for schema in ("main", "images"):
            conn.execute(f"INSERT OR REPLACE INTO {schema}.meta (key, value) VALUES ('marker', ?)", (marker,))
    logs = {path.name: path.read_bytes() for path in folder.iterdir() if path.name.endswith(("-wal", "-shm"))}
    conn.close()
    for name, data in {**before, **logs}.items():
        (folder / name).write_bytes(data)
    assert len(logs) == 4


def _staged(root, *, with_pictures, does_not_open=False):
    """A restore staged and its restart begun: the copy's library and
    pictures say "copy", the database's "old", in its logs."""
    config = _config(root, "stl_lib")
    _pack(root / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    library_db.record_thumbnail(conn, conn.execute("SELECT id FROM models").fetchone()[0], b"the backup's")
    with conn:
        for schema in ("main", "images"):
            conn.execute(f"INSERT INTO {schema}.meta (key, value) VALUES ('marker', 'copy')")
    conn.close()
    made = _copy(config, with_pictures=with_pictures)
    database_restore.stage(
        config, made.library_file, made.pictures_file, name=made.name, thumbnails=None if with_pictures else "draw"
    )
    if does_not_open:
        (config.database_path / database_restore.STAGED / "omnichest3d.db").write_bytes(
            b"SQLite format 3\x00" + b"\xff" * 4000
        )
    _as_a_restart_leaves_it(config, "old")
    return config


def _stopped(config, monkeypatch, k) -> bool:
    """apply_pending stopped before its k-th rename: False when it has
    fewer."""
    monkeypatch.setattr(database_restore, "os", _OsStoppedAt(k))
    try:
        database_restore.apply_pending(config)
    except _Stopped:
        return True
    finally:
        monkeypatch.setattr(database_restore, "os", os)
    return False


def _beside(config):
    return sorted(path.name for path in config.database_path.iterdir() if path.name.startswith("restore"))


@pytest.mark.parametrize("with_pictures", [False, True], ids=["library", "pair"])
def test_a_start_stopped_before_any_rename_of_the_swap_is_finished_by_the_next(
    tmp_path, restarts, monkeypatch, with_pictures
):
    """A pair stopped once the library is in and the pictures are not
    said the restore failed, with the library the copy's, and every stop
    left the old files beside the database."""
    for k in range(1, 20):
        config = _staged(tmp_path / str(k), with_pictures=with_pictures)
        if not _stopped(config, monkeypatch, k):
            break

        outcome = database_restore.apply_pending(config)

        assert outcome.ok, (k, outcome)
        assert _meta(config, "main") == "copy", k
        if with_pictures:
            assert _meta(config, "images") == "copy", k
            assert _count(config, "SELECT thumbnail_data FROM images.thumbnails") == b"the backup's", k
        else:
            assert _meta(config, "images") == "old", k  # the pictures and their log untouched
        assert _beside(config) == [], k
    assert k == (10 if with_pictures else 6)  # the note, then four renames a file


def test_a_start_stopped_while_the_old_files_come_back_is_finished_by_the_next(tmp_path, restarts, monkeypatch):
    """A copy that does not open, stopped at any rename, going in or
    coming back: the next start says it failed, with the old files back
    whole, their logs included."""
    for k in range(1, 30):
        config = _staged(tmp_path / str(k), with_pictures=True, does_not_open=True)
        if not _stopped(config, monkeypatch, k):
            break

        outcome = database_restore.apply_pending(config)

        assert not outcome.ok and outcome.why.startswith("it did not open"), (k, outcome)
        assert (_meta(config, "main"), _meta(config, "images")) == ("old", "old"), k
        assert _meta(config, "main", "restore_failed").endswith(outcome.why), k
        assert _beside(config) == [], k
    assert k > 15


def test_two_starts_in_one_second_and_an_earlier_restore_s_folder_share_none(tmp_path, restarts, monkeypatch):
    """The stamp is to the second: the second start failed with
    FileExistsError, and a folder an earlier restore left under the same
    name would have taken this one's files."""

    class Frozen(database_restore.datetime):
        @classmethod
        def now(cls, tz=None):
            return database_restore.datetime(2026, 12, 7, 19, 35, tzinfo=database_restore.timezone.utc)

    monkeypatch.setattr(database_restore, "datetime", Frozen)
    config = _staged(tmp_path, with_pictures=False)
    earlier = config.database_path / "restore-replaced-20261207-193500"
    earlier.mkdir()
    (earlier / "omnichest3d.db").write_bytes(b"an earlier restore's")
    assert _stopped(config, monkeypatch, 3)

    outcome = database_restore.apply_pending(config)

    assert outcome.ok and _meta(config, "main") == "copy"
    assert (earlier / "omnichest3d.db").read_bytes() == b"an earlier restore's"
    assert _beside(config) == ["restore-replaced-20261207-193500"]


def test_a_database_made_in_the_folder_while_the_swap_was_stopped_does_not_take_the_old_one_s_place(
    tmp_path, restarts, monkeypatch
):
    """Something that opened the folder in between made a database where
    the old one was: moved aside, it would replace the old one there."""
    config = _staged(tmp_path, with_pictures=False, does_not_open=True)
    assert _stopped(config, monkeypatch, 5)  # the old files aside, the copy's not in
    made = sqlite3.connect(config.database_path / "omnichest3d.db")
    made.execute("CREATE TABLE made_since (x)")
    made.close()

    outcome = database_restore.apply_pending(config)

    assert not outcome.ok
    assert _meta(config, "main") == "old"
    assert _count(config, "SELECT COUNT(*) FROM sqlite_master WHERE name = 'made_since'") == 0


def test_what_a_stopped_start_left_goes_at_the_next_start_through_the_deletions_log(tmp_path, caplog):
    config = _config(tmp_path, "stl_lib")
    folder = config.database_path
    aside = folder / "restore-replaced-20261207-193500"
    staged = folder / database_restore.STAGED
    for each in (aside, staged):
        each.mkdir(parents=True)
        (each / "omnichest3d.db").write_bytes(b"x" * 2048)

    (folder / database_restore.PENDING).write_text("{}", encoding="utf-8")
    database_restore.remove_leftovers(config)
    assert aside.is_dir() and staged.is_dir()  # a restore pending needs them
    (folder / database_restore.PENDING).unlink()

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with TestClient(create_app(config)):
            pass

    assert not aside.exists() and not staged.exists()
    said = [record.getMessage() for record in caplog.records if record.name == "omnichest3d.deletions"]
    assert f"the server's start is deleting the database a restore replaced, {aside} (omnichest3d.db; " in said[0]
    assert said[0].endswith(": a start stopped before deleting it, and the database in place opens")
    staged_said = f"the server's start is deleting a backup staged to be restored, {staged}"
    assert any(line.startswith(staged_said) for line in said)
    assert any(line.startswith("the server's start deleted the database a restore replaced") for line in said)
