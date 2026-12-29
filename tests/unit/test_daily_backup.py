"""The daily copy of the database (daily, at an hour the admin sets, 04:00
by default).

Once a day at or after the hour, whatever comes of it; a server down at
the hour makes it when it is next up; what came of it is kept, shown on
Admin -> Database, and a failure, or no copy for two days, is said on the
Import page.
"""

from __future__ import annotations

import dataclasses
import html
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_external_backups import _apart
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import database_copies, library_db, settings
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui.app import create_app
from omnichest3d.database_copies import EXTERNAL
from omnichest3d.webui.daily_backup import DailyBackup, external_status, status
from omnichest3d.webui.routes_admin_database import copy_job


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


def _daily(client, config, when: datetime, **more) -> DailyBackup:
    state = client.app.state
    return DailyBackup(
        config,
        state.database_jobs,
        lambda pictures, cancel, place, wait_until: copy_job(
            state, config, pictures, cancel, made_by="daily", place=place, wait_until=wait_until
        ),
        clock=lambda: when,
        **more,
    )


def _settled(client):
    jobs = client.app.state.database_jobs
    deadline = time.monotonic() + 30
    while jobs.current is not None and jobs.current.status == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return jobs.current


def _warned(client) -> str:
    """The top bar, its warnings looked at again now (webui/warning_watch.py)."""
    client.app.state.warning_watch.look()
    return html.unescape(client.get("/activity").text)


def _status(config):
    conn = library_db.connect(config.database_path)
    try:
        return status(conn)
    finally:
        conn.close()


def _save(config, setting, text):
    conn = library_db.connect(config.database_path)
    try:
        settings.save(conn, setting, text, user_id=None)
    finally:
        conn.close()


# --- the hour ----------------------------------------------------------------------


@pytest.mark.parametrize(("text", "hour"), [("4", 4), ("04", 4), ("04:00", 4), ("0", 0), ("23", 23), ("off", -1)])
def test_the_hour_is_0_to_23_or_off(text, hour):
    assert settings.parse_backup_hour(text) == hour


@pytest.mark.parametrize("text", ["24", "4:30", "four", "-1"])
def test_anything_else_is_refused(text):
    with pytest.raises(settings.SettingRefused, match="an hour from 0 to 23"):
        settings.parse_backup_hour(text)


# --- once a day -------------------------------------------------------------------


def test_nothing_before_the_hour_one_copy_at_it_and_none_again_that_day(client, config):
    day = datetime(2026, 11, 20, 3, 59)

    assert _daily(client, config, day).look() is False
    assert _daily(client, config, day.replace(hour=4, minute=0)).look() is True
    job = _settled(client)

    assert job.status == "succeeded", job.error
    (made,) = database_copies.kept_copies(config)
    assert (made.made_by_said, made.holds_said) == ("Daily", "Library only")
    said = _status(config)
    assert said.done_name == made.path.name and said.failed_at is None
    assert _daily(client, config, day.replace(hour=23)).look() is False
    assert _daily(client, config, day + timedelta(days=1, minutes=1)).look() is True


def test_the_log_gives_a_small_backup_its_size(client, config, caplog):
    """A backup of 1 MB is not "0.0 GB"."""
    with caplog.at_level("INFO", logger=database_copies.logger.name):
        assert _daily(client, config, datetime(2026, 11, 20, 4)).look() is True
        _settled(client)

    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("made a database backup")]
    assert len(said) == 1 and said[0].endswith("(daily, the library only), 1 MB")


def test_a_server_down_at_the_hour_makes_it_when_it_is_next_up(client, config):
    assert _daily(client, config, datetime(2026, 11, 20, 17, 30)).look() is True


def test_off_makes_none(client, config):
    _save(config, settings.DATABASE_BACKUP_HOUR, "off")

    assert _daily(client, config, datetime(2026, 11, 20, 12, 0)).look() is False
    assert database_copies.kept_copies(config) == []


def test_with_the_pictures_the_daily_copy_is_a_pair(client, config):
    _save(config, settings.DAILY_COPY_PICTURES, "on")

    _daily(client, config, datetime(2026, 11, 20, 4, 0)).look()
    _settled(client)

    (made,) = database_copies.kept_copies(config)
    assert made.holds_said == "Library and pictures"


def test_a_failure_is_kept_said_on_both_pages_and_not_tried_again_that_day(client, config, monkeypatch):
    monkeypatch.setattr(database_copies, "free_in", lambda _path: 1000)
    day = datetime(2026, 11, 20, 4, 0)

    assert _daily(client, config, day).look() is True
    assert _settled(client).status == "failed"
    assert _daily(client, config, day.replace(hour=5)).look() is False

    said = _status(config)
    assert said.failed_why.startswith("Not enough room: this backup needs about")
    assert said.overdue()
    assert "The daily backup of <time" in client.get("/admin/database").text
    assert '<a href="/admin/database">The daily backup of the database was not made: Not enough room' in _warned(client)


def test_two_days_without_a_copy_is_a_warning(client, config):
    conn = library_db.connect(config.database_path)
    three_days_ago = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
    library_db.set_meta(conn, "daily_backup_done", f"{three_days_ago}|omnichest3d-20261117-040000.db")
    conn.close()

    assert _status(config).overdue()
    assert "No daily backup of the database has been made for more than two days." in _warned(client)


def test_a_copy_made_since_a_failure_clears_it(client, config, monkeypatch):
    monkeypatch.setattr(database_copies, "free_in", lambda _path: 1000)
    _daily(client, config, datetime(2026, 11, 20, 4, 0)).look()
    _settled(client)
    monkeypatch.undo()

    _daily(client, config, datetime(2026, 11, 21, 4, 0)).look()
    _settled(client)

    said = _status(config)
    assert said.failed_at is None and not said.overdue()
    assert "The daily backup of the database" not in _warned(client)


# --- on the page ------------------------------------------------------------------


def test_the_daily_rows_are_on_the_database_page_and_save_themselves(client):
    page = client.get("/admin/database").text
    assert "<h3>Daily backup</h3>" in page
    assert 'id="setting-daily-backup-hour-value" name="value" value="04:00"' in page
    assert "Daily backup at:" in page and "No daily backup yet." in page
    # What each does is behind its (i), which names the default.
    assert "No backup is made if nothing has changed since the last one. Default: 04:00.<span" in page
    assert (
        "Adds the thumbnails, the covers and the pictures of the prints to the daily backup, "
        "which makes it much larger." in page
    )
    # Back up now says what the pictures are in the same words.
    assert "The pictures are the thumbnails, the covers and the pictures of the prints." in page
    assert "This is the default." not in page and "setting-effect" not in page
    token = _csrf(page)

    saved = client.post("/admin/settings/daily-backup-hour", data={"value": "6", "csrf_token": token},
                        headers={"hx-request": "true"})
    refused = client.post("/admin/settings/daily-backup-hour", data={"value": "25", "csrf_token": token},
                          headers={"hx-request": "true"})

    assert 'name="value" value="06:00"' in saved.text
    assert "an hour from 0 to 23, such as 4 or 04:00." in refused.text


# --- none when nothing changed ---------------


def _two_days(client, config, between=None):
    """The daily copy on the 20th, `between` run, and the 21st's: the
    21st's job summary."""
    _daily(client, config, datetime(2026, 11, 20, 4, 0)).look()
    assert _settled(client).status == "succeeded"
    if between is not None:
        conn = library_db.connect(config.database_path)
        try:
            between(conn)
        finally:
            conn.close()
    _daily(client, config, datetime(2026, 11, 21, 4, 0)).look()
    job = _settled(client)
    assert job.status == "succeeded", job.error
    return job.summary


def test_with_nothing_changed_the_next_day_makes_none_and_says_so(client, config):
    summary = _two_days(client, config)

    (made,) = database_copies.kept_copies(config)
    assert summary == f"Nothing changed since {made.name}: no backup was made."
    said = _status(config)
    assert said.unchanged_name == made.name and said.failed_at is None and not said.overdue()
    page = client.get("/admin/database").text
    assert "</time>: nothing had changed." in page
    # Behind the hour's (i), and not on the page itself.
    row = page[page.index('id="setting-daily-backup-hour"'):page.index('id="setting-daily-backup-pictures"')]
    assert "Last daily backup: <time" in row and page.count("Last daily backup") == 1


def test_an_edit_makes_the_next_one(client, config):
    _two_days(client, config, between=lambda conn: library_db.add_user(conn, "Maria", role="viewer"))

    assert len(database_copies.kept_copies(config)) == 2
    assert _status(config).unchanged_at is None


def test_a_sign_in_or_a_helper_checking_in_is_no_change(client, config):
    conn = library_db.connect(config.database_path)
    user = library_db.add_user(conn, "workbench", role="admin")
    with conn:
        computer = conn.execute(
            "INSERT INTO client_computers (user_id, name, key_hash, created_at, paired_at) "
            "VALUES (?, 'DESKTOP', 'k', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00')",
            (user,),
        ).lastrowid
    conn.close()

    def signed_in_and_seen(conn):
        library_db.create_session(conn, "a-token", user, "2026-12-21T00:00:00+00:00")
        assert library_db.mark_client_computer_seen(conn, computer, "192.0.2.7", unless_seen_since="2026-11-20")

    assert _two_days(client, config, between=signed_in_and_seen).startswith("Nothing changed since")


def test_pairing_a_computer_is_a_change(client, config):
    def paired(conn):
        user = library_db.add_user(conn, "workbench", role="admin")
        with conn:
            conn.execute(
                "INSERT INTO client_computers (user_id, name, key_hash, created_at, paired_at) "
                "VALUES (?, 'DESKTOP', 'k', '2026-11-20T09:00:00+00:00', '2026-11-20T09:00:00+00:00')",
                (user,),
            )

    _two_days(client, config, between=paired)

    assert len(database_copies.kept_copies(config)) == 2


def test_with_the_pictures_a_new_thumbnail_is_a_change_and_the_library_copy_does_not_count(client, config):
    """A pair is the same only when both its files are; and a copy of the
    library alone says nothing of the pictures."""
    database_copies.make_copy(config, with_pictures=False, made_by="by-hand")
    _save(config, settings.DAILY_COPY_PICTURES, "on")

    def drawn(conn):
        generate_missing_thumbnails(config)

    _two_days(client, config, between=drawn)
    _daily(client, config, datetime(2026, 11, 22, 4, 0)).look()

    assert _settled(client).summary.startswith("Nothing changed since")
    assert [copy.holds_said for copy in database_copies.kept_copies(config)] == [
        "Library and pictures",
        "Library and pictures",
        "Library only",
    ]


def test_a_copy_with_no_digest_never_matches(client, config):
    """Every copy made before the digests were written, or made elsewhere."""

    def forgotten(_conn):
        (made,) = database_copies.kept_copies(config)
        import sqlite3

        copy = sqlite3.connect(made.library_file)
        with copy:
            copy.execute("DELETE FROM meta WHERE key = 'content_digest'")
        copy.close()

    _two_days(client, config, between=forgotten)

    assert len(database_copies.kept_copies(config)) == 2


def test_back_up_now_is_made_whatever_changed(client, config):
    page = client.get("/admin/database").text
    for _ in range(2):
        client.post("/admin/database/backup", data={"holds": "library", "csrf_token": _csrf(page)})
        _settled(client)
        time.sleep(1.1)  # copies are named to the second

    assert len(database_copies.kept_copies(config)) == 2


def test_a_week_with_nothing_changed_is_not_overdue(config):
    conn = library_db.connect(config.database_path)
    now = datetime.now(timezone.utc)
    library_db.set_meta(conn, "daily_backup_done", f"{(now - timedelta(days=6)).isoformat()}|omnichest3d-a.db")
    library_db.set_meta(conn, "daily_backup_unchanged", f"{(now - timedelta(hours=3)).isoformat()}|omnichest3d-a.db")
    conn.close()

    assert not _status(config).overdue()


@pytest.mark.parametrize("with_pictures", [False, True])
def test_a_copy_holds_what_the_database_held(config, with_pictures):
    """The digest a copy carries is the one the live database has: laid
    out anew, its search index emptied and stamped, it holds the same."""
    generate_missing_thumbnails(config)
    made = database_copies.make_copy(config, with_pictures=with_pictures, made_by="by-hand")

    library, pictures = database_copies.live_digests(config, with_pictures=with_pictures)

    assert database_copies._read_meta(made.library_file, "content_digest") == library
    assert database_copies.file_digest(made.library_file) == library
    if with_pictures:
        assert database_copies._read_meta(made.library_file, "pictures_digest") == pictures
        assert database_copies.file_digest(made.pictures_file) == pictures
    assert database_copies.unchanged_copy(config, with_pictures=with_pictures) == made


# --- while a job runs for days -------------------------------


@pytest.fixture
def with_external(tmp_path, config, monkeypatch):
    share = tmp_path / "Backups" / "omnichest3d"
    share.mkdir(parents=True)
    _apart(monkeypatch, share)
    return dataclasses.replace(config, external_backup_folder=share)


def _held(state):
    """A job that runs until released, as a backfill of days does."""
    release = threading.Event()
    assert state.print_archive_jobs.start("print_archive_scan", lambda cancel: release.wait(60) and "done")
    return release


def test_while_a_job_runs_for_days_each_day_makes_its_library_copy(with_external):
    """The external copy holds the pictures by default, and one with the
    pictures waits until nothing else runs. It waited without end, inside
    the job, so the next days found the job running and made no copy at
    all. Each day now makes the library's, and the external one is said to
    have waited, with what was running."""
    config = with_external
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        release = _held(client.app.state)
        try:
            for n in range(3):
                _edit(config, f"Day {n}")
                assert _daily(client, config, datetime(2026, 11, 20 + n, 4, 0), wait=0.2).look() is True
                job = _settled(client)
                assert job.status == "failed"
                assert "Print archive was still running" in job.error
        finally:
            release.set()

        assert [c.with_pictures for c in database_copies.kept_copies(config)] == [False, False, False]
        assert database_copies.kept_copies(config, EXTERNAL) == []
        said = _status(config)
        assert said.done_at is not None and said.failed_at is None
        conn = library_db.connect(config.database_path)
        try:
            there = external_status(conn, config)
        finally:
            conn.close()
        assert there.failed_why == (
            "Print archive was still running, and a backup with the pictures is made only while nothing else runs, "
            "so none went into the external folder."
        )
        page = client.get("/admin/database").text
        assert "Print archive was still running, and a backup with the pictures" in page
        warned = _warned(client)
        assert "The daily backup of the database in the external folder was not made: Print archive was still" in warned


def test_the_hour_is_the_jobs_in_all_and_a_pair_made_once_nothing_runs(client, config):
    """A pair here waits within the job's hour, and is made as soon as
    nothing else runs."""
    _save(config, settings.DAILY_COPY_PICTURES, "on")
    state = client.app.state
    release = _held(state)

    assert _daily(client, config, datetime(2026, 11, 20, 4, 0), wait=30.0).look() is True
    deadline = time.monotonic() + 5
    while getattr(state, "database_copy_waiting", None) is None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    release.set()
    job = _settled(client)

    assert job.status == "succeeded", job.error
    (made,) = database_copies.kept_copies(config)
    assert made.with_pictures


def _edit(config, name):
    conn = library_db.connect(config.database_path)
    try:
        library_db.add_user(conn, name, role="viewer")
    finally:
        conn.close()
