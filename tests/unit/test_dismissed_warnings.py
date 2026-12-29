"""Try again and Dismiss on the top bar's warnings.

A daily copy that failed can be tried again at once, from Admin ->
Database and from the warning; a good Back up now ends its warning too.
Any warning can be dismissed, for every account and helper, and comes back
when what it warns of happens again: the next daily copy fails, or the
tool needs what is missing.
"""

from __future__ import annotations

import dataclasses
import html
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_activity import API, _paired_key, _viewer
from tests.unit.test_daily_backup import _daily, _settled, _status
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import database_copies, library_db, needed, settings, spoolman
from omnichest3d.execution import archive_tools
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import daily_backup
from omnichest3d.webui.app import create_app
from omnichest3d.webui.spoolman_watch import SpoolmanWatch
from omnichest3d.webui.tool_warnings import ToolWarning, Warnings

FULL = 1000
HX = {"hx-request": "true"}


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


@pytest.fixture
def full(monkeypatch):
    """A disk with no room for a copy, until `.undo()`."""
    with monkeypatch.context() as during:
        during.setattr(database_copies, "free_in", lambda _path: FULL)
        yield during


def _keys(client) -> list[str]:
    return [w.key for w in client.app.state.tool_warnings.listed()]


def _fail(client, config) -> None:
    assert _daily(client, config, datetime(2026, 12, 22, 4, 0)).look() is True
    _settled(client)
    client.app.state.warning_watch.look()


def _bar(client) -> str:
    return html.unescape(client.get("/activity").text)


def _token(client) -> str:
    return _csrf(client.get("/admin/database").text)


def _post(client, url, headers=HX, **data):
    return client.post(url, data={"csrf_token": _token(client), **data}, headers=headers)


def _dismiss(client, key: str) -> str:
    episode = next(w.episode for w in client.app.state.tool_warnings.listed() if w.key == key)
    answer = _post(client, "/warnings/dismiss", key=key, episode=episode)
    assert answer.status_code == 200
    return html.unescape(answer.text)


# --- the list ---------------------------------------------------------------------


def _one(episode="", key="a") -> ToolWarning:
    return ToolWarning(key, "Something is wrong", "/packs", episode=episode)


def test_a_dismissed_warning_stays_away_until_it_happens_again():
    kept = []
    warnings = Warnings()
    warnings.remember({}, kept.append)
    warnings.put(_one("1"))
    assert warnings.dismiss("a", "1")
    warnings.put(_one("1"))
    assert warnings.listed() == () and kept == [{"a": "1"}]

    warnings.put(_one("2"))
    assert warnings.listed() == (_one("2"),) and kept[-1] == {}


def test_a_warning_that_went_away_is_news_when_it_returns():
    warnings = Warnings()
    warnings.put(_one())
    warnings.dismiss("a", "")
    warnings.withdraw("a")
    warnings.put(_one())
    assert warnings.listed() == ()

    warnings.take("a")
    warnings.put(_one())
    assert warnings.listed() == (_one(),)


def test_what_was_needed_and_missing_brings_only_its_own_warning_back():
    warnings = Warnings()
    for key in ("a", "b"):
        warnings.put(_one(key=key))
        warnings.dismiss(key, "")
    warnings.needed("a")
    assert [w.key for w in warnings.listed()] == ["a"]


def test_a_page_drawn_before_the_next_failure_does_not_dismiss_it():
    warnings = Warnings()
    warnings.put(_one("2"))
    assert not warnings.dismiss("a", "1") and not warnings.dismiss("gone", "")
    assert warnings.listed() == (_one("2"),)


def test_a_dismissal_that_cannot_be_saved_still_holds(caplog):
    def broken(_dismissed):
        raise OSError("disk gone")

    warnings = Warnings()
    warnings.remember({}, broken)
    warnings.put(_one())
    assert warnings.dismiss("a", "") and warnings.listed() == ()
    assert "could not be saved" in caplog.text


def test_telling_what_was_needed_never_breaks_the_work(caplog):
    needed.listen(None)
    needed.tell("a")

    def broken(_key):
        raise RuntimeError("no")

    needed.listen(broken)
    try:
        needed.tell("a")
    finally:
        needed.listen(None)
    assert "the warning a could not be brought back" in caplog.text


# --- Try again -------------------------------------------------------------


def test_try_again_makes_the_copy_and_ends_the_warning(client, config, full):
    _fail(client, config)
    assert _keys(client) == ["daily_copy"]
    assert '/admin/database/daily/try-again' in _bar(client)
    assert ">Try again</button>" in client.get("/admin/database").text
    full.undo()

    answer = _post(client, "/admin/database/daily/try-again")

    assert answer.status_code == 200 and 'id="activity"' in answer.text
    assert _settled(client).status == "succeeded"
    # At once, without the look of every minute.
    assert _keys(client) == []
    (made,) = database_copies.kept_copies(config)
    assert made.made_by_said == "Daily"
    page = client.get("/admin/database").text
    assert "Try again" not in page and "was not made" not in page


def test_try_again_that_fails_says_the_new_reason(client, config, full):
    _fail(client, config)
    _dismiss(client, "daily_copy")
    assert _keys(client) == []
    full.setattr(client.app.state.database_jobs, "start", lambda *_a, **_k: False)
    full.setattr(client.app.state.database_jobs, "short_of_room", lambda: "Only 3.7 GB is free.")

    landed = _post(client, "/admin/database/daily/try-again", headers={})

    assert "was not made: Only 3.7 GB is free." in landed.text
    # Another failure, so the dismissal is over.
    assert _keys(client) == ["daily_copy"]
    assert "Only 3.7 GB is free" in _bar(client)


def test_try_again_makes_the_external_copy_too(client, config, tmp_path, full):
    folder = tmp_path / "backups"
    folder.mkdir()
    config = dataclasses.replace(config, external_backup_folder=folder)
    daily = _daily(client, config, datetime(2026, 12, 22, 4, 0))
    held = []
    full.setattr(client.app.state.database_jobs, "start", lambda _action, work: held.append(work) or True)
    asked = []
    full.setattr(daily, "_made", lambda pictures, cancel, external: asked.append((pictures, external)))

    assert daily.try_again() is None
    held[0](threading.Event())
    assert asked == [(False, True)]  # each as its own setting says


def test_try_again_before_the_hour_leaves_the_days_own_copy_to_its_hour(client, config, full):
    _fail(client, config)
    full.undo()
    early = _daily(client, config, datetime(2026, 12, 23, 1, 0))
    assert early.try_again() is None
    _settled(client)
    assert _daily(client, config, datetime(2026, 12, 23, 4, 0)).look() is True
    _settled(client)


def test_try_again_is_refused_while_a_copy_is_made_or_with_the_daily_copy_off(client, config):
    go = threading.Event()
    jobs = client.app.state.database_jobs
    jobs.start(database_copies.DATABASE_COPY_ACTION, lambda _cancel: go.wait(10) and "Done.")
    try:
        landed = _post(client, "/admin/database/daily/try-again", headers={})
        assert "A backup is already being made." in landed.text
        # Not a failure of the daily copy.
        assert _status(config).failed_at is None
    finally:
        go.set()
    _settled(client)

    conn = library_db.connect(config.database_path)
    settings.save(conn, settings.DATABASE_BACKUP_HOUR, "off", user_id=None)
    conn.close()
    landed = _post(client, "/admin/database/daily/try-again", headers={})
    assert "The daily backup is switched off." in landed.text


def test_the_buttons_are_an_admins(client, config, full):
    _fail(client, config)
    episode = client.app.state.tool_warnings.listed()[0].episode
    _viewer(client, config)
    token = _csrf(client.get("/packs").text)

    bar = _bar(client)
    assert "was not made" in bar and "Try again" not in bar and "Dismiss" not in bar
    for url in ("/warnings/dismiss", "/admin/database/daily/try-again"):
        data = {"csrf_token": token, "key": "daily_copy", "episode": episode}
        answer = client.post(url, data=data, follow_redirects=False)
        assert answer.status_code == 403 and "Admin access required" in answer.text
    assert _keys(client) == ["daily_copy"]


# --- Back up now -----------------------------------------------------------


def test_back_up_now_ends_the_warning(client, config, full):
    _fail(client, config)
    full.undo()

    _post(client, "/admin/database/backup", headers={}, holds="library", where="here")
    assert _settled(client).status == "succeeded"

    assert _keys(client) == []
    assert _status(config).failed_at is None


def test_a_copy_by_hand_with_less_in_it_or_elsewhere_does_not(client, config, full):
    _fail(client, config)
    conn = library_db.connect(config.database_path)
    settings.save(conn, settings.DAILY_COPY_PICTURES, "on", user_id=None)
    conn.close()

    daily_backup.made_by_hand(config, database_copies.HERE, with_pictures=False)
    daily_backup.made_by_hand(config, database_copies.EXTERNAL, with_pictures=True)
    assert _status(config).overdue()

    daily_backup.made_by_hand(config, database_copies.HERE, with_pictures=True)
    assert not _status(config).overdue()


def test_a_copy_by_hand_counts_for_two_days(config):
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    conn = library_db.connect(config.database_path)
    library_db.set_meta(conn, "daily_backup_done", f"{old}|a.db")
    conn.close()
    assert _status(config).overdue()
    daily_backup.made_by_hand(config, database_copies.HERE, with_pictures=False)
    assert not _status(config).overdue()


def test_a_dismissal_is_no_change_of_the_library(client, config):
    _daily(client, config, datetime(2026, 12, 22, 4, 0)).look()
    _settled(client)
    client.app.state.tool_warnings.put(_one())
    _dismiss(client, "a")

    assert database_copies.unchanged_copy(config, with_pictures=False) is not None


# --- Dismiss ---------------------------------------------------------------


def test_dismiss_hides_it_from_every_account_and_helper_and_from_the_next_start(client, config, full):
    _fail(client, config)
    key = _paired_key(client, config, _viewer(TestClient(client.app), config))

    assert "tool-warnings-button" not in _dismiss(client, "daily_copy")

    told = client.get(f"{API}/activity", headers={"Authorization": f"Bearer {key}"}).json()
    assert told["warnings"] == []
    # The failure stays written on its page.
    assert "was not made" in client.get("/admin/database").text
    with TestClient(create_app(config)) as again:
        assert "daily_copy" not in _keys(again)
        assert "daily_copy" in again.app.state.tool_warnings._listed

        _daily(again, config, datetime(2026, 12, 23, 4, 0)).look()
        _settled(again)
        again.app.state.warning_watch.look()
        assert "daily_copy" in _keys(again)


# --- what brings one back --------------------------------------------------


def test_a_missing_program_comes_back_when_an_archive_needs_it(client, monkeypatch, tmp_path):
    monkeypatch.setattr(archive_tools, "tool_is_installed", lambda tool: tool != "unrar")
    watch = client.app.state.warning_watch
    watch.look()
    _dismiss(client, "archive_program:unrar")
    watch.look()
    assert "archive_program:unrar" not in _keys(client)

    archive = tmp_path / "a.rar"
    archive.write_bytes(b"Rar!")
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    for work in (
        lambda: archive_tools._run(["unrar", "l", str(archive)]),
        lambda: archive_tools._run(["unrar", "x", str(archive)], 10, threading.Event()),
    ):
        assert work().tool_missing
        assert "archive_program:unrar" in _keys(client)
        _dismiss(client, "archive_program:unrar")


def test_a_program_installed_since_ends_its_dismissal(client, monkeypatch):
    gone = {"unrar"}
    monkeypatch.setattr(archive_tools, "tool_is_installed", lambda tool: tool not in gone)
    watch = client.app.state.warning_watch
    watch.look()
    _dismiss(client, "archive_program:unrar")
    gone.clear()
    watch.look()
    gone.add("unrar")
    watch.look()
    assert "archive_program:unrar" in _keys(client)


def _down(monkeypatch) -> tuple[SpoolmanWatch, Warnings]:
    def silent(*_args, **_kwargs):
        raise spoolman.SpoolmanError("no answer")

    monkeypatch.setattr(spoolman, "get", silent)
    warnings = Warnings()
    watch = SpoolmanWatch(warnings)
    watch.follow("http://192.0.2.1:7912")
    watch.check()
    watch.check()
    assert warnings.dismiss("spoolman", "")
    return watch, warnings


def test_spoolmans_comes_back_when_a_page_reads_it_and_not_at_each_check(monkeypatch):
    watch, warnings = _down(monkeypatch)
    watch.check()
    assert warnings.listed() == ()

    watch.read("http://192.0.2.1:7912", lambda _address: None)
    assert [w.key for w in warnings.listed()] == ["spoolman"]


def test_spoolmans_comes_back_when_it_answered_and_stopped_again(monkeypatch):
    watch, warnings = _down(monkeypatch)
    with monkeypatch.context() as answering:
        answering.setattr(spoolman, "get", lambda *_a, **_k: {})
        watch.check()
    watch.check()
    watch.check()
    assert [w.key for w in warnings.listed()] == ["spoolman"]


def test_spoolmans_dismissal_outlives_a_restart(monkeypatch):
    def silent(*_args, **_kwargs):
        raise spoolman.SpoolmanError("no answer")

    monkeypatch.setattr(spoolman, "get", silent)
    warnings = Warnings()
    warnings.remember({"spoolman": ""}, lambda _d: None)
    watch = SpoolmanWatch(warnings)
    watch.follow("http://192.0.2.1:7912")
    watch.check()
    watch.check()
    assert warnings.listed() == ()


def test_a_saved_prints_colours_need_spoolman(client, monkeypatch, config):
    from omnichest3d.execution import print_colours

    source = re.sub(r"\s+", " ", open(print_colours.__file__).read())
    assert "except spoolman.SpoolmanError as e: needed.tell(needed.SPOOLMAN)" in source
    client.app.state.tool_warnings.put(ToolWarning("spoolman", "Spoolman has not answered since", "/filaments"))
    _dismiss(client, "spoolman")
    needed.tell(needed.SPOOLMAN)
    assert _keys(client) == ["spoolman"]
