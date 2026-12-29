"""Admin -> Database: Back up now, the copies kept, and each one's Download,
which is the Export.

A copy holds the library alone, or the library and its pictures as one
pair; it is written under a `.partial` name and renamed when whole; the
older copies are pruned to *Daily copies kept*, which moved here from
Settings. A copy with its pictures waits until nothing else runs, then
holds every other job back while it copies.
"""

from __future__ import annotations

import io
import logging
import os
import re
import sqlite3
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import database_copies, library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


@pytest.fixture
def config(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon")
    reconcile_library(config)
    return config


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        yield c


def _token(client) -> str:
    return _csrf(client.get("/admin/database").text)


def _settled(client, timeout: float = 30.0):
    jobs = client.app.state.database_jobs
    deadline = time.monotonic() + timeout
    while jobs.current is not None and jobs.current.status == "running":
        assert time.monotonic() < deadline, "the backup never finished"
        time.sleep(0.05)
    return jobs.current


def _back_up(client, holds: str):
    data = {"holds": holds, "csrf_token": _token(client)}
    r = client.post("/admin/database/backup", data=data, follow_redirects=False)
    assert r.status_code == 303
    return _settled(client)


def _meta(path, key):
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# --- the page -----------------------------------------------------------------


def test_the_page_says_where_both_are_and_holds_the_copies_setting(client, config):
    page = client.get("/admin/database").text

    assert '<a href="/admin/database" class="is-here">Database</a>' in page
    assert f"<code>{config.database_path}</code>" in page
    assert f"<code>{config.backup_path}</code>" in page
    assert "Daily backups kept" in page
    assert "No backups yet." in page
    assert "Library only" in page and "Library and pictures" in page
    # Moved, not copied: Settings no longer has it.
    assert "Daily backups kept" not in client.get("/admin/settings").text


def test_the_copies_setting_saved_without_javascript_lands_back_here(client):
    r = client.post(
        "/admin/settings/database-copies", data={"value": "2", "csrf_token": _token(client)}, follow_redirects=False
    )

    assert (r.status_code, r.headers["location"]) == (303, "/admin/database")


# --- Back up now ----------------------------------------------------------------


def test_back_up_now_makes_a_copy_of_the_library_and_lists_it(client, config):
    job = _back_up(client, "library")

    assert job.status == "succeeded", job.error
    (made,) = config.backup_path.iterdir()
    assert re.fullmatch(r"omnichest3d-\d{8}-\d{6}\.db", made.name)
    assert _meta(made, "copy_made_by") == "by-hand"
    assert _meta(made, "backup_taken_at") is not None
    page = client.get("/admin/database").text
    assert "Library only" in page and "By hand" in page
    assert f"/admin/database/copies/{made.name}/download" in page
    assert job.summary.startswith(f"Made {made.name}, library only, ")


def test_a_copy_with_pictures_is_a_pair_that_a_restore_recognises(client, config):
    conn = library_db.connect(config.database_path)
    model_id = conn.execute("SELECT id FROM models").fetchone()[0]
    library_db.record_thumbnail(conn, model_id, b"webp")
    conn.close()

    job = _back_up(client, "pictures")

    assert job.status == "succeeded", job.error
    (made,) = config.backup_path.iterdir()
    assert made.is_dir() and sorted(p.name for p in made.iterdir()) == ["omnichest3d.db", "thumbnails.db"]
    assert _meta(made / "omnichest3d.db", "store_id") == _meta(made / "thumbnails.db", "store_id")
    pictures = sqlite3.connect(made / "thumbnails.db")
    assert pictures.execute("SELECT thumbnail_data FROM thumbnails").fetchall() == [(b"webp",)]
    pictures.close()
    assert "Library and pictures" in client.get("/admin/database").text
    # Holding nothing back once it is done.
    assert not client.app.state.pictures_copy.is_set()


def test_the_older_daily_copies_go_as_the_setting_says_and_one_made_by_hand_stays(client, config):
    """Only the daily copies count against *Daily copies kept*. A copy made
    by hand stays, listed, until an admin deletes it."""
    client.post("/admin/settings/database-copies", data={"value": "1", "csrf_token": _token(client)})
    _back_up(client, "library")
    (by_hand,) = (p.name for p in config.backup_path.iterdir())
    database_copies.make_copy(config, with_pictures=False, made_by="daily")
    time.sleep(1.1)  # a new name: they are named to the second

    second = database_copies.make_copy(config, with_pictures=False, made_by="daily")

    assert sorted(p.name for p in config.backup_path.iterdir()) == sorted([by_hand, second.name])
    page = client.get("/admin/database").text
    assert by_hand in page and second.name in page


def test_a_copy_that_does_not_fit_is_refused_and_the_button_says_why(client, config, monkeypatch):
    monkeypatch.setattr(database_copies, "free_in", lambda _path: 1000)

    r = client.post("/admin/database/backup", data={"holds": "library", "csrf_token": _token(client)})

    assert "Not enough room: this backup needs about" in r.text
    # Internal greyed for both choices, each saying why: two attributes, not one word.
    assert r.text.count('<button type="submit" disabled title="Not enough room: this backup needs about') == 2
    assert client.app.state.database_jobs.current is None
    assert not config.backup_path.exists() or list(config.backup_path.iterdir()) == []


def test_a_copy_stopped_half_way_is_not_listed_and_the_next_one_removes_it(client, config):
    config.backup_path.mkdir(parents=True)
    left = config.backup_path / "omnichest3d-20261101-040000.db.partial"
    left.write_bytes(b"SQLite format 3\x00" + b"\0" * 100)
    # Left an hour ago: one written to in the last minutes may be arriving.
    os.utime(left, (time.time() - 3600, time.time() - 3600))
    assert "No backups yet." in client.get("/admin/database").text

    _back_up(client, "library")

    assert not left.exists()
    assert len(list(config.backup_path.iterdir())) == 1


def test_a_copy_s_progress_is_the_prepare_tab_s_line(client):
    """A copy counts nothing, so its line says what it does and no
    *Items*; once it has ended, what it made, or why it was not."""
    from omnichest3d.webui.pipeline_jobs import JobState

    def drawn(status, waiting=None, **more):
        client.app.state.database_copy_waiting = waiting
        client.app.state.database_jobs.current = JobState(
            action=database_copies.DATABASE_COPY_ACTION, status=status, started_at="2026-12-13T18:00:00+00:00", **more
        )
        page = " ".join(client.get("/admin/database").text.split())
        return page.split('<div class="database-job" role="status">', 1)[1].split("<h4>", 1)[0]

    line = '<div class="pipeline-lines"><span class="pipeline-line"><span class="pipeline-state">{}</span></span>'
    making = drawn("running")
    assert line.format("Making a backup…") in making and "pipeline-items" not in making
    waiting = drawn("running", waiting="Waiting for Prepare to finish before copying the pictures.")
    assert line.format("Waiting for Prepare to finish before copying the pictures.") in waiting
    made = drawn("succeeded", summary="Made omnichest3d-20261213-180000.db, library only, 468 MB.")
    assert line.format("Done.") in made
    assert '<span class="pipeline-items">Made omnichest3d-20261213-180000.db, library only, 468 MB.</span>' in made
    stopped = drawn("cancelled", summary="Stopped before anything was copied: no backup was made.")
    assert line.format("Stopped.") in stopped and "no backup was made.</span>" in stopped
    failed = drawn("failed", error="Not enough room.")
    assert line.format("Failed.") in failed
    assert '<pre class="job-output job-error">The backup was not made: Not enough room.</pre>' in failed


# --- with its pictures, nothing else runs ---------------------------------------


def test_a_copy_with_pictures_waits_for_a_job_and_then_holds_the_others_back(client, config):
    state = client.app.state
    release = threading.Event()
    state.print_archive_jobs.start("print_archive_scan", lambda cancel: release.wait(10) and "done")
    r = client.post("/admin/database/backup", data={"holds": "pictures", "csrf_token": _token(client)})
    assert r.status_code == 200

    deadline = time.monotonic() + 5
    while getattr(state, "database_copy_waiting", None) is None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert "Waiting for Print archive to finish before copying the pictures." in client.get("/admin/database").text
    assert not list(config.backup_path.glob("omnichest3d-*")) if config.backup_path.exists() else True

    release.set()
    job = _settled(client)

    assert job.status == "succeeded", job.error
    assert [p.is_dir() for p in config.backup_path.iterdir()] == [True]


def test_while_the_pictures_are_copied_no_other_job_starts(client):
    state = client.app.state
    state.pictures_copy.set()
    try:
        assert state.print_archive_jobs.start("print_archive_scan", lambda cancel: "done") is False
        assert state.print_archive_jobs.short_of_room() == database_copies.PICTURES_COPY_HOLD
    finally:
        state.pictures_copy.clear()
    assert state.print_archive_jobs.start("print_archive_scan", lambda cancel: "done") is True


# --- Download --------------------------------------------------------------------


def test_a_copy_of_the_library_downloads_as_its_file_and_one_with_pictures_as_a_zip(client, config):
    _back_up(client, "library")
    (library,) = config.backup_path.iterdir()
    time.sleep(1.1)
    _back_up(client, "pictures")
    (pair,) = [p for p in config.backup_path.iterdir() if p.is_dir()]

    r = client.get(f"/admin/database/copies/{library.name}/download")
    assert r.status_code == 200
    assert r.content == library.read_bytes()
    assert f'filename="{library.name}"' in r.headers["content-disposition"]

    r = client.get(f"/admin/database/copies/{pair.name}/download")
    assert r.status_code == 200
    assert f'filename="{pair.name}.zip"' in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert sorted(zf.namelist()) == ["omnichest3d.db", "thumbnails.db"]
        assert zf.read("omnichest3d.db") == (pair / "omnichest3d.db").read_bytes()


@pytest.mark.parametrize("name", ["nothing.db", "..%2Fomnichest3d.db", "omnichest3d.db"])
def test_only_a_kept_copy_is_ever_served(client, name):
    assert client.get(f"/admin/database/copies/{name}/download").status_code == 404


# --- Delete -------------------------


def test_a_copy_kept_beside_the_daily_ones_is_deleted_from_the_page_after_its_pop_up(client, config, caplog):
    """Only the daily copies count against the number kept, so a copy made
    by hand, before a restore or imported stays until an admin deletes it
    here. The pop-up says what goes before anything does, and the delete is
    in the deletions log, with who pressed it."""
    before = database_copies.make_copy(config, with_pictures=False, made_by="before-restore")
    time.sleep(1.1)  # a new name: they are named to the second
    daily = database_copies.make_copy(config, with_pictures=False, made_by="daily")
    page = client.get("/admin/database").text
    assert f'href="/admin/database/copies/{before.name}/delete"' in page

    asked = client.get(f"/admin/database/copies/{before.name}/delete", headers={"HX-Request": "true"}).text

    assert f"{before.name}: library only, made before a restore, " in asked
    assert "It was made before a restore. Without it, you cannot undo that restore." in asked
    assert "This is the only backup" not in asked
    assert '<button type="submit" class="dock-danger">Delete this backup</button>' in asked
    assert sorted(p.name for p in config.backup_path.iterdir()) == sorted([before.name, daily.name])

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        r = client.post(
            f"/admin/database/copies/{before.name}/delete", data={"csrf_token": _csrf(asked)}, follow_redirects=False
        )

    assert r.status_code == 303 and r.headers["location"] == "/admin/database"
    assert [p.name for p in config.backup_path.iterdir()] == [daily.name]
    said = [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"]
    assert said[0].startswith(f"owner is deleting the database backup {before.path} (before a restore, ")
    assert said[0].endswith(": Delete this backup")
    assert said[-1].startswith(f"owner deleted the database backup {before.path} (")
    asked = client.get(f"/admin/database/copies/{daily.name}/delete").text
    assert "This is the only backup of the database." in asked


def test_no_copy_is_deleted_while_one_is_being_made(client, config):
    made = database_copies.make_copy(config, with_pictures=False, made_by="by-hand")
    jobs = client.app.state.database_jobs
    release = threading.Event()
    jobs.start(database_copies.DATABASE_COPY_ACTION, lambda cancel: release.wait(10) and "done")
    try:
        asked = client.get(f"/admin/database/copies/{made.name}/delete").text
        assert "A backup is being made: delete this one when it is done." in asked
        assert "Delete this backup</button>" not in asked
        r = client.post(f"/admin/database/copies/{made.name}/delete", data={"csrf_token": _token(client)})
        assert "A backup is being made: delete this one when it is done." in r.text
        assert made.path.exists()
    finally:
        release.set()
        _settled(client)


@pytest.mark.parametrize("name", ["nothing.db", "..%2Fomnichest3d.db", "omnichest3d.db"])
def test_only_a_kept_copy_is_ever_deleted(client, config, name):
    assert client.get(f"/admin/database/copies/{name}/delete").status_code == 404
    assert client.post(f"/admin/database/copies/{name}/delete", data={"csrf_token": _token(client)}).status_code == 404
    assert library_db.db_path(config.database_path).exists()


def test_a_viewer_can_neither_open_the_page_nor_make_or_fetch_a_copy(client, config):
    _back_up(client, "library")
    (made,) = config.backup_path.iterdir()
    conn = library_db.connect(config.database_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(login.text)})
    token = _csrf(client.get("/packs").text)

    assert client.get("/admin/database", follow_redirects=False).status_code in (303, 403)
    assert client.get(f"/admin/database/copies/{made.name}/download", follow_redirects=False).status_code in (303, 403)
    r = client.post("/admin/database/backup", data={"holds": "library", "csrf_token": token}, follow_redirects=False)
    assert r.status_code in (303, 403)
    r = client.post(f"/admin/database/copies/{made.name}/delete", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code in (303, 403)
    assert list(config.backup_path.iterdir()) == [made]
