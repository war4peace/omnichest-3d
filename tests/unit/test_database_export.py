"""Export: the database as it is now, straight to the browser.

Read page by page from one snapshot, sent as it is read, nothing
written on the server; a plain copy, restored alone or with its
pictures as any plain copy is.
"""

from __future__ import annotations

import dataclasses
import gc
import io
import sqlite3
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_database_import import _upload
from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import database_copies, database_export, database_restore, database_uploads, library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui import restart
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


@pytest.fixture
def config(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    generate_missing_thumbnails(config)
    return config


@pytest.fixture
def client(config, monkeypatch):
    monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: None)
    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        yield c


def _count(path, sql):
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _live(config, sql):
    conn = library_db.connect(config.database_path)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _files(folder):
    return sorted(p.name for p in folder.rglob("*")) if folder.exists() else []


def _wal_can_start_over(config) -> bool:
    """No reader holds an older snapshot: a write made now is checkpointed
    whole. A snapshot held keeps the checkpoint short of it, and the WAL
    grows by every write until the snapshot goes."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.set_meta(conn, "probe", str(time.time()))
        _busy, log, done = conn.execute("PRAGMA main.wal_checkpoint(PASSIVE)").fetchone()
        return log == done
    finally:
        conn.close()


def test_the_page_offers_both_with_their_sizes(client):
    page = " ".join(client.get("/admin/database").text.split())

    assert 'href="/admin/database/export?holds=library"' in page
    assert 'href="/admin/database/export?holds=pictures"' in page
    assert "(.db)" in page and "(.zip)" in page
    assert "An export is larger than a backup, because it includes the search index" in page


def test_where_sqlite_cannot_export_the_button_is_greyed_and_says_why(client, monkeypatch):
    monkeypatch.setattr(database_export, "supported", lambda: False)

    page = " ".join(client.get("/admin/database").text.split())

    assert "/admin/database/export" not in page
    assert page.count("disabled title=\"Export does not work with this server's version of SQLite.") == 2


def test_the_library_exported_is_the_database_as_it_is_now(client, config, tmp_path):
    before = _files(config.database_path)

    r = client.get("/admin/database/export?holds=library")

    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith('attachment; filename="omnichest3d-')
    assert r.headers["content-disposition"].endswith('.db"')
    assert int(r.headers["content-length"]) == len(r.content)
    saved = tmp_path / "saved.db"
    saved.write_bytes(r.content)
    # Out of WAL mode, as a copy VACUUM INTO writes is, so it opens alone.
    assert r.content[18:20] == b"\x01\x01"
    assert _count(saved, "PRAGMA integrity_check") == "ok"
    assert _count(saved, "SELECT COUNT(*) FROM packs") == _live(config, "SELECT COUNT(*) FROM packs") == 1
    assert database_restore.check_copy(saved) is None
    # Nothing written on the server: no copy, no file beside the database.
    assert _files(config.backup_path) == []
    assert _files(config.database_path) == before


def test_an_export_holds_no_cookie_that_signs_anyone_in(client, config):
    """An Export sends the live database's pages as they are, sessions
    and all, so the database keeps only a hash of each session's cookie."""
    token = client.cookies["omnichest_session"]
    assert _live(config, "SELECT COUNT(*) FROM sessions") == 1

    library = client.get("/admin/database/export?holds=library").content
    pair = client.get("/admin/database/export?holds=pictures").content

    assert token.encode() not in library and token.encode() not in pair


def test_an_export_holds_no_printers_key(client, config, tmp_path):
    """Nor what SQLite keeps of a key in the page of a row written anew,
    as each answer of the printer writes it."""
    key = "scratch-key-0123456789abcdef"
    conn = library_db.connect(config.database_path)
    printer_id = library_db.add_printer(conn, "Voron", "fdm")
    library_db.set_printer_moonraker(conn, printer_id, url="http://voron.home", api_key=key)
    for _ in range(3):
        library_db.mark_printer_seen(conn, printer_id)
    conn.close()

    library = client.get("/admin/database/export?holds=library").content
    pair = client.get("/admin/database/export?holds=pictures").content

    assert key.encode() not in library and key.encode() not in pair
    saved = tmp_path / "saved.db"
    saved.write_bytes(library)
    assert _count(saved, "PRAGMA integrity_check") == "ok"
    assert database_restore.check_copy(saved) is None
    assert _count(saved, "SELECT TRIM(moonraker_key) FROM printers") == ""
    assert _count(saved, "SELECT moonraker_url FROM printers") == "http://voron.home"
    assert _live(config, "SELECT moonraker_key FROM printers") == key


def test_a_write_made_while_it_is_sent_is_not_in_it(config, tmp_path):
    export = database_export.Export(config, with_pictures=False)
    chunks = export.chunks()
    first = next(chunks)
    conn = library_db.connect(config.database_path)
    library_db.add_user(conn, "late", role="viewer")
    conn.close()

    saved = tmp_path / "saved.db"
    saved.write_bytes(first + b"".join(chunks))

    assert _count(saved, "PRAGMA integrity_check") == "ok"
    assert _count(saved, "SELECT COUNT(*) FROM users WHERE display_name = 'late'") == 0
    assert _live(config, "SELECT COUNT(*) FROM users WHERE display_name = 'late'") == 1
    assert _wal_can_start_over(config)


def test_the_library_and_its_pictures_are_a_zip_of_a_pair(client, config, tmp_path):
    r = client.get("/admin/database/export?holds=pictures")

    assert r.status_code == 200 and r.headers["content-disposition"].endswith('.zip"')
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["omnichest3d.db", "thumbnails.db"]
        assert zf.testzip() is None
        zf.extractall(tmp_path / "out")
    library, pictures = tmp_path / "out" / "omnichest3d.db", tmp_path / "out" / "thumbnails.db"
    assert database_restore.check_copy(library, pictures) is None
    assert _count(pictures, "SELECT COUNT(*) FROM thumbnails") == 1
    assert _files(config.backup_path) == []


def test_an_export_imported_and_restored_keeps_the_thumbnails_it_knew(client, config, tmp_path):
    """A plain copy: it shares the pictures' id, so the restore keeps the
    thumbnails it knew and drops those drawn since, and the confirmation
    counts as the restore does. Counted by backup_taken_at alone, which
    it has none of, it said every model needed one."""
    body = client.get("/admin/database/export?holds=library").content
    time.sleep(1.1)
    _pack(config.stl_out_path, "Fantasy", "Elf", {"elf.stl": _tetrahedron()})
    reconcile_library(config)
    generate_missing_thumbnails(config)
    assert _live(config, "SELECT COUNT(*) FROM images.thumbnails") == 2

    url = _upload(client, body, name="exported.db").json()["restore"]
    page = client.get(url).text
    assert "No thumbnails are lost." in page
    client.post(url, data={"thumbnails": "draw", "csrf_token": _csrf(page)})
    database_restore.apply_pending(config)

    assert _live(config, "SELECT COUNT(*) FROM packs") == 1
    assert _live(config, "SELECT COUNT(*) FROM images.thumbnails") == 1
    assert [copy.made_by for copy in database_copies.kept_copies(config)].count("imported") == 1


def test_one_imported_into_a_backup_folder_of_the_admin_s_is_kept_as_ours(config, tmp_path):
    """There only copies this tool wrote are listed and pruned, and an
    export has no backup_to stamp: its note of how it was made says so."""
    named = dataclasses.replace(config, backup_folder=tmp_path / "shared")
    export = database_export.Export(config, with_pictures=False)
    body = b"".join(export.chunks())
    token, folder = database_uploads.new_folder(named, "exported.db")
    database_uploads.landing(folder).write_bytes(body)
    database_uploads.finish(folder, "admin", named.config_path)

    kept = database_uploads.keep(named, token)

    assert kept.made_by == "imported"
    assert [copy.name for copy in database_copies.kept_copies(named)] == [kept.name]


def test_a_download_left_open_is_ended_and_lets_the_wal_start_over(config, monkeypatch):
    monkeypatch.setattr(database_export, "EXPORT_SECONDS", 0.2)
    export = database_export.Export(config, with_pictures=True)
    chunks = export.chunks()
    assert not _wal_can_start_over(config)

    time.sleep(0.5)

    assert _wal_can_start_over(config)
    with pytest.raises(database_export.ExportEnded):
        list(chunks)


@pytest.mark.parametrize("started", [False, True])
def test_a_download_given_up_lets_its_snapshot_go(config, started):
    export = database_export.Export(config, with_pictures=True)
    chunks = export.chunks()
    if started:
        next(chunks)
    assert not _wal_can_start_over(config)

    del export, chunks
    gc.collect()

    assert _wal_can_start_over(config)


def test_a_viewer_cannot_export(client, config):
    conn = library_db.connect(config.database_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(login.text)})

    r = client.get("/admin/database/export?holds=library", follow_redirects=False)

    assert r.status_code in (303, 403)
    assert b"SQLite format 3" not in r.content


def test_anything_else_asked_for_is_refused(client):
    assert client.get("/admin/database/export?holds=everything").status_code == 400
