"""The warnings that were the Import page's red lines
(webui/warning_watch.py).

A daily copy not made, here or in the external folder, and each archive
program not installed are warnings in the top bar's triangle, for every
account, linking to their pages for an admin. Only a daily copy's is told
in a helper's notification.
"""

from __future__ import annotations

import dataclasses
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_activity import _viewer
from tests.unit.test_webui_search import _login
from omnichest3d import library_db, settings
from omnichest3d.config import Config
from omnichest3d.execution import archive_tools
from omnichest3d.webui import daily_backup
from omnichest3d.webui.app import create_app
from omnichest3d.webui.daily_backup import DailyStatus
from omnichest3d.webui.tool_warnings import ToolWarning, Warnings, as_json
from omnichest3d.webui.warning_watch import WarningWatch, copy_words

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ROOM = "Not enough room: this backup needs about 2.1 GB, and 1.0 KB is free."


@pytest.fixture
def config(tmp_path):
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        render_after_run=False,
    )
    config.config_path.mkdir(parents=True)
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    conn.close()
    return config


@pytest.fixture
def gone(monkeypatch):
    """The archive programs taken off this server, by name."""
    missing: set[str] = set()
    monkeypatch.setattr(archive_tools, "tool_is_installed", lambda tool: tool not in missing)
    return missing


def _meta(config, key: str, ago: timedelta, what: str) -> None:
    conn = library_db.connect(config.database_path)
    try:
        library_db.set_meta(conn, key, f"{(datetime.now(timezone.utc) - ago).isoformat()}|{what}")
    finally:
        conn.close()


def _control(page: str) -> str:
    match = re.search(r'<div id="activity".*?</div>', page, re.S)
    assert match, "no progress control on the page"
    return html.unescape(match.group(0))


# --- the words -------------------------------------------------------------


def test_a_daily_copy_with_nothing_wrong_says_nothing():
    assert copy_words(None) is None  # no external folder set
    assert copy_words(DailyStatus(hour=4, pictures=False), now=NOW) is None  # before the first copy's day
    made = DailyStatus(hour=4, pictures=False, done_at=(NOW - timedelta(days=1)).isoformat(), done_name="a.db")
    assert copy_words(made, now=NOW) is None


def test_a_copy_not_made_says_why_with_one_full_stop():
    failed = DailyStatus(hour=4, pictures=False, failed_at=NOW.isoformat(), failed_why=ROOM)

    assert copy_words(failed, now=NOW) == f"The daily backup of the database was not made: {ROOM[:-1]}"
    assert copy_words(failed, " in the external folder", now=NOW) == (
        f"The daily backup of the database in the external folder was not made: {ROOM[:-1]}"
    )
    unsaid = dataclasses.replace(failed, failed_why="")
    assert copy_words(unsaid, now=NOW) == "The daily backup of the database was not made"


def test_two_days_without_a_copy():
    old = DailyStatus(hour=4, pictures=False, done_at=(NOW - timedelta(days=3)).isoformat(), done_name="a.db")

    assert copy_words(old, now=NOW) == "No daily backup of the database has been made for more than two days"
    assert copy_words(old, " in the external folder", now=NOW) == (
        "No daily backup of the database has been made in the external folder for more than two days"
    )


def test_a_copy_switched_off_says_nothing():
    failed = DailyStatus(hour=4, pictures=False, failed_at=NOW.isoformat(), failed_why=ROOM)

    assert copy_words(dataclasses.replace(failed, hour=settings.BACKUP_OFF), now=NOW) is None
    assert copy_words(dataclasses.replace(failed, switched_on=False), now=NOW) is None


# --- one look ---------------------------------------------------------------------


def test_a_copy_not_made_is_a_warning_told_once_and_a_copy_made_since_takes_it(config):
    """A daily copy not made is told on every computer with a helper; a
    plain user's helper gets the words without the admin's page."""
    warnings = Warnings()
    watch = WarningWatch(config, warnings)
    watch.look()
    assert warnings.listed() == ()

    _meta(config, "daily_backup_failed", timedelta(hours=1), ROOM)
    watch.look()

    words = f"The daily backup of the database was not made: {ROOM[:-1]}"
    assert warnings.listed() == (
        ToolWarning(
            "daily_copy", words, "/admin/database", notify=True, retry="/admin/database/daily/try-again",
            episode=warnings.listed()[0].episode,
        ),
    )
    assert as_json(warnings.listed(), "viewer") == [
        {"key": "daily_copy", "line": f"{words}.", "since": "", "page": "", "notify": True}
    ]

    _meta(config, "daily_backup_done", timedelta(0), "omnichest3d-20261210-040000.db")
    watch.look()
    assert warnings.listed() == ()


def test_the_external_folders_copy_has_a_warning_of_its_own(config, tmp_path):
    config = dataclasses.replace(config, external_backup_folder=tmp_path / "backups")
    warnings = Warnings()
    watch = WarningWatch(config, warnings)
    _meta(config, "daily_backup_done", timedelta(days=3), "omnichest3d-20261207-040000.db")
    _meta(config, "external_backup_failed", timedelta(hours=1), "The external folder is not working: It is gone.")

    watch.look()

    assert [(w.key, w.words, w.page, w.notify) for w in warnings.listed()] == [
        ("daily_copy", "No daily backup of the database has been made for more than two days", "/admin/database", True),
        (
            "external_daily_copy",
            "The daily backup of the database in the external folder was not made: "
            "The external folder is not working: It is gone",
            "/admin/database",
            True,
        ),
    ]

    conn = library_db.connect(config.database_path)
    settings.save(conn, settings.EXTERNAL_DAILY, "off", user_id=None)
    conn.close()
    watch.look()
    assert [w.key for w in warnings.listed()] == ["daily_copy"]


def test_each_archive_program_missing_is_a_warning_with_no_notification(config, gone):
    """One for each program, linking to the Prepare tab, and none told by a
    helper: Prepare's row says so when such an archive arrives."""
    warnings = Warnings()
    watch = WarningWatch(config, warnings)
    gone.update({"unrar", "7z"})

    watch.look()

    assert [(w.key, w.words, w.page, w.notify) for w in warnings.listed()] == [
        (
            "archive_program:unrar",
            "unrar is not installed on the server: Prepare holds the archives that need it",
            "/admin/import/prepare",
            False,
        ),
        (
            "archive_program:7z",
            "7z is not installed on the server: Prepare holds the archives that need it",
            "/admin/import/prepare",
            False,
        ),
    ]

    gone.discard("unrar")  # installed by hand
    watch.look()
    assert [w.key for w in warnings.listed()] == ["archive_program:7z"]


def test_a_half_that_fails_is_logged_and_the_other_still_looked_at(config, gone, monkeypatch, caplog):
    def broken(_conn):
        raise OSError("disk gone")

    monkeypatch.setattr(daily_backup, "status", broken)
    gone.add("unrar")
    warnings = Warnings()
    watch = WarningWatch(config, warnings, every=3600)

    with caplog.at_level(logging.ERROR, logger="omnichest3d.webui.warning_watch"):
        watch.start()
    watch.stop()

    assert [w.key for w in warnings.listed()] == ["archive_program:unrar"]
    assert "the daily backups could not be looked at for the warnings" in caplog.text


def test_the_thread_looks_again_every_minute(config, gone):
    warnings = Warnings()
    watch = WarningWatch(config, warnings, every=0.05)
    watch.start()
    try:
        assert warnings.listed() == ()
        gone.add("unrar")
        deadline = time.monotonic() + 10
        while not warnings.listed():
            assert time.monotonic() < deadline, "the thread never looked again"
            time.sleep(0.02)
    finally:
        watch.stop()


# --- on the pages -----------------------------------------------------------------


def test_the_server_looks_before_its_first_page(config, gone):
    """A restart shows the warnings on its first page, and a helper is not
    told again a warning that only seemed to go."""
    _meta(config, "daily_backup_failed", timedelta(hours=1), ROOM)
    gone.add("unrar")

    with TestClient(create_app(config)) as client:
        _login(client)
        bar = _control(client.get("/packs").text)

    assert 'class="tool-warnings-button"' in bar
    assert f'<a href="/admin/database">The daily backup of the database was not made: {ROOM}</a>' in bar
    assert (
        '<a href="/admin/import/prepare">unrar is not installed on the server: '
        "Prepare holds the archives that need it.</a>"
    ) in bar


def test_a_plain_user_sees_the_warnings_as_words(config, gone):
    """Everyone sees them; only an admin gets the links."""
    _meta(config, "daily_backup_failed", timedelta(hours=1), ROOM)
    gone.add("unrar")

    with TestClient(create_app(config)) as client:
        _login(client)
        _viewer(client, config)
        bar = _control(client.get("/packs").text)

    assert f'<span class="tool-warning">The daily backup of the database was not made: {ROOM}</span>' in bar
    assert (
        '<span class="tool-warning">unrar is not installed on the server: '
        "Prepare holds the archives that need it.</span>"
    ) in bar
    assert "/admin/" not in bar


def test_the_import_page_has_no_red_lines_left(config, gone):
    """They left the Import page for the triangle, and the install
    advice stays in a held archive's Issue."""
    _meta(config, "daily_backup_failed", timedelta(hours=1), ROOM)
    gone.add("unrar")

    with TestClient(create_app(config)) as client:
        _login(client)
        page = html.unescape(client.get("/admin/import").text)

    assert page.count("was not made") == 1  # the triangle's
    assert page.count("unrar is not installed on the server") == 1
    assert "apt install" not in page
    assert "has its backups" not in page
