"""Spoolman's heartbeat, the copy of what it last answered, and the tool's
warnings in the top bar (webui/spoolman_watch.py, webui/tool_warnings.py).

Against a real HTTP server (the `fake_spoolman` fixture), as
test_spoolman.py is: whether Spoolman answers is what crosses the socket.
"""

from __future__ import annotations

import logging
import re
import socket
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_activity import _viewer
from tests.unit.test_webui_search import _login
from omnichest3d import library_db, settings, spoolman
from omnichest3d.config import Config
from omnichest3d.webui import spoolman_watch
from omnichest3d.webui.app import create_app
from omnichest3d.webui.spoolman_watch import SpoolmanWatch
from omnichest3d.webui.tool_warnings import ToolWarning, Warnings

START = datetime(2026, 12, 3, 14, 2, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_variable(monkeypatch):
    monkeypatch.delenv(settings.SPOOLMAN_URL.env, raising=False)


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


class Clock:
    """Thirty seconds a check, as the heartbeat's."""

    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def tick(self, seconds=30):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


def _save_address(config, address: str) -> None:
    conn = library_db.connect(config.database_path)
    settings.save(conn, settings.SPOOLMAN_URL, address, user_id=None)
    conn.close()


def _closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _watch(clock, address: str = "") -> tuple[SpoolmanWatch, Warnings]:
    warnings = Warnings()
    watch = SpoolmanWatch(warnings, clock=clock)
    watch.follow(address)
    return watch, warnings


def _checks(watch, clock, n):
    for _ in range(n):
        watch.check()
        clock.tick()


# --- the heartbeat ----------------------------------------------------------


def test_without_an_address_nothing_is_asked(clock, fake_spoolman):
    server = fake_spoolman()
    watch, warnings = _watch(clock)

    _checks(watch, clock, 3)

    assert server.requests == [] and warnings.listed() == ()


def test_a_check_asks_health_and_nothing_else(clock, fake_spoolman):
    server = fake_spoolman()
    watch, warnings = _watch(clock, server.url)

    _checks(watch, clock, 2)

    assert [(method, path) for method, path, _, _ in server.requests] == [("GET", "/api/v1/health")] * 2
    assert watch.answering(server.url) and warnings.listed() == ()


def test_one_miss_says_nothing(clock, fake_spoolman, caplog):
    server = fake_spoolman()
    watch, warnings = _watch(clock, server.url)
    server.override["/api/v1/health"] = (500, b"{}")

    with caplog.at_level(logging.INFO, logger=spoolman_watch.__name__):
        _checks(watch, clock, 1)
        del server.override["/api/v1/health"]
        _checks(watch, clock, 1)
        server.override["/api/v1/health"] = (500, b"{}")
        _checks(watch, clock, 1)

    assert warnings.listed() == () and watch.answering(server.url)
    assert caplog.records == []


def test_two_misses_in_a_row_raise_the_warning_from_the_first(clock, caplog):
    """A minute. The log gets one line, however long it lasts."""
    address = _closed_port_url()
    watch, warnings = _watch(clock, address)

    with caplog.at_level(logging.INFO, logger=spoolman_watch.__name__):
        _checks(watch, clock, 4)

    assert warnings.listed() == (
        ToolWarning(
            "spoolman",
            "Spoolman has not answered since",
            "/filaments",
            since="2026-12-03T14:02:00+00:00",
        ),
    )
    assert not warnings.listed()[0].notify  # Spoolman's sends none
    assert watch.stopped_at(address) == START and not watch.answering(address)
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "WARNING",
            f"Spoolman at {address} has not answered since {START.astimezone():%H:%M:%S}: "
            f"{address} did not answer ([Errno 111] Connection refused)",
        )
    ]


def test_an_answer_takes_the_warning_away_with_one_line(clock, fake_spoolman, caplog):
    server = fake_spoolman()
    watch, warnings = _watch(clock, server.url)
    server.override["/api/v1/health"] = (503, b"{}")
    _checks(watch, clock, 3)
    assert warnings.listed()

    del server.override["/api/v1/health"]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=spoolman_watch.__name__):
        _checks(watch, clock, 2)

    assert warnings.listed() == () and watch.answering(server.url)
    assert [r.getMessage() for r in caplog.records] == [
        f"Spoolman at {server.url} answers again; it had not answered since {START.astimezone():%H:%M:%S}"
    ]


def test_a_changed_address_starts_afresh(clock, fake_spoolman):
    gone = _closed_port_url()
    watch, warnings = _watch(clock, gone)
    watch.keep(gone, ["a spool"])
    _checks(watch, clock, 2)
    assert warnings.listed()

    server = fake_spoolman()
    server.override["/api/v1/health"] = (500, b"{}")
    watch.follow(server.url)
    assert warnings.listed() == ()
    _checks(watch, clock, 1)

    # One miss against the new address: no warning, and the old one's gone.
    assert warnings.listed() == ()
    assert watch.kept(gone) is None and watch.answering(server.url)


def test_emptying_the_address_takes_the_warning_away(clock):
    watch, warnings = _watch(clock, _closed_port_url())
    _checks(watch, clock, 2)

    watch.follow("")
    assert warnings.listed() == ()
    _checks(watch, clock, 2)

    assert warnings.listed() == ()


def test_the_thread_checks_at_once_and_stops_with_the_server(fake_spoolman):
    server = fake_spoolman()
    watch = SpoolmanWatch(Warnings(), every=0.05)
    watch.follow(server.url)

    watch.start()
    deadline = time.monotonic() + 5
    while len(server.requests) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    watch.stop()
    asked = len(server.requests)
    time.sleep(0.2)

    assert asked >= 3 and len(server.requests) == asked


# --- the copy ----------------------------------------------------------------


def test_a_read_keeps_its_answer_with_its_time(clock, fake_spoolman):
    server = fake_spoolman()
    watch, _ = _watch(clock, server.url)

    reading = watch.read(server.url, spoolman.fetch_info)

    assert reading.fresh and reading.problem is None
    assert reading.kept.value["version"] == "0.27.1" and reading.kept.read_at == START
    assert watch.kept(server.url) == reading.kept


def test_a_failed_read_gives_the_copy_and_why(clock, fake_spoolman):
    server = fake_spoolman()
    watch, _ = _watch(clock, server.url)
    watch.read(server.url, spoolman.fetch_info)
    clock.tick(300)
    server.override["/api/v1/info"] = (500, b"{}")

    reading = watch.read(server.url, spoolman.fetch_info)

    assert not reading.fresh and reading.problem.status == 500
    assert reading.kept.read_at == START


def test_while_spoolman_is_not_answering_the_copy_comes_without_asking(clock, fake_spoolman):
    server = fake_spoolman()
    watch, _ = _watch(clock, server.url)
    watch.read(server.url, spoolman.fetch_info)
    server.override["/api/v1/health"] = (500, b"{}")
    _checks(watch, clock, 2)
    server.requests.clear()

    reading = watch.read(server.url, spoolman.fetch_info)

    assert server.requests == []
    assert not reading.fresh and reading.kept.read_at == START and reading.problem.status == 500


def test_with_no_copy_a_failed_read_has_nothing(clock):
    address = _closed_port_url()
    watch, _ = _watch(clock, address)

    reading = watch.read(address, spoolman.fetch_info)

    assert reading.kept is None and isinstance(reading.problem, spoolman.SpoolmanUnreachable)


def test_a_copy_from_another_address_is_never_given(clock, fake_spoolman):
    server = fake_spoolman()
    watch, _ = _watch(clock, server.url)
    watch.read(server.url, spoolman.fetch_info)

    assert watch.kept("http://192.0.2.10:7912") is None


# --- the warnings list -------------------------------------------------------


def test_the_list_keeps_the_order_each_was_first_put():
    warnings = Warnings()
    warnings.put(ToolWarning("spoolman", "Spoolman has not answered since", "/x", since="2026-12-03T14:02:00+00:00"))
    warnings.put(ToolWarning("disk", "The disk is nearly full", "/y"))
    warnings.put(ToolWarning("spoolman", "Spoolman has not answered since", "/x", since="2026-12-03T15:00:00+00:00"))

    assert [(w.key, w.since) for w in warnings.listed()] == [
        ("spoolman", "2026-12-03T15:00:00+00:00"),
        ("disk", None),
    ]
    warnings.take("spoolman")
    warnings.take("nothing")
    assert [w.key for w in warnings.listed()] == ["disk"]


# --- the top bar -------------------------------------------------------------


@pytest.fixture
def app(config):
    return create_app(config)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _control(html: str) -> str:
    match = re.search(r'<div id="activity".*?</div>', html, re.S)
    assert match, "no progress control on the page"
    return match.group(0)


def _spoolmans(app):
    app.state.tool_warnings.put(
        ToolWarning(
            "spoolman",
            "Spoolman has not answered since",
            "/admin/settings#setting-spoolman",
            since="2026-12-03T14:02:00+00:00",
        )
    )


def test_without_a_warning_there_is_no_icon(client):
    """Only while there is a warning."""
    _login(client)

    assert "tool-warnings" not in client.get("/packs").text


def test_a_warning_shows_the_icon_before_the_progress_control(client, app):
    _login(client)
    _spoolmans(app)

    bar = _control(client.get("/packs").text)

    assert bar.index('class="tool-warnings-button"') < bar.index('class="activity-button"')
    assert 'aria-label="Warnings"' in bar
    assert (
        '<a href="/admin/settings#setting-spoolman">Spoolman has not answered since '
        '<time datetime="2026-12-03T14:02:00+00:00" data-clock>2026-12-03T14:02:00+00:00</time>.</a>'
    ) in bar
    # It rides on the control's own poll: a warning comes and goes unreloaded.
    assert _control(client.get("/activity").text) == bar
    app.state.tool_warnings.take("spoolman")
    assert "tool-warnings" not in client.get("/activity").text


def test_a_plain_user_sees_the_warning_and_an_admins_page_as_words(client, app, config):
    """Everyone sees it; a plain user cannot open Admin -> Settings."""
    _login(client)
    _viewer(client, config)
    _spoolmans(app)
    app.state.tool_warnings.put(ToolWarning("other", "Something else is wrong", "/prints"))

    bar = _control(client.get("/packs").text)

    assert 'class="tool-warnings-button"' in bar
    assert '<span class="tool-warning">Spoolman has not answered since <time' in bar
    assert "/admin/settings" not in bar
    assert '<a href="/prints">Something else is wrong.</a>' in bar


def test_a_warnings_words_are_shown_as_text(client, app):
    _login(client)
    app.state.tool_warnings.put(ToolWarning("odd", "<script>alert(1)</script>", "/packs"))

    bar = _control(client.get("/activity").text)

    assert "<script>" not in bar and "&lt;script&gt;alert(1)&lt;/script&gt;." in bar


def test_the_app_starts_the_heartbeat_and_holds_one_list(app):
    with TestClient(app):
        assert app.state.spoolman_watch._thread.is_alive()
        assert app.state.spoolman_watch._warnings is app.state.tool_warnings
    assert not app.state.spoolman_watch._thread.is_alive()


def _asked_health(server, at_least=1, wait=5.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if sum(path == "/api/v1/health" for _, path, _, _ in server.requests) >= at_least:
            return True
        time.sleep(0.02)
    return False


def test_the_server_starts_checking_the_address_in_force(config, fake_spoolman):
    """The variable's, until a saved one wins, an empty one included:
    read once as the server starts, never by the thread."""
    import dataclasses

    server = fake_spoolman()
    started = dataclasses.replace(config, spoolman_url=server.url)
    with TestClient(create_app(started)):
        assert _asked_health(server)

    server.requests.clear()
    _save_address(config, "")
    with TestClient(create_app(started)) as client:
        assert client.app.state.spoolman_watch._address == ""
    assert server.requests == []


def test_an_address_saved_on_the_page_is_checked_from_the_next_check(client, app, fake_spoolman):
    server = fake_spoolman()
    _login(client)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin/settings").text).group(1)
    watch = app.state.spoolman_watch

    client.post(
        "/admin/settings/spoolman", data={"csrf_token": token, "value": server.url}, headers={"HX-Request": "true"}
    )
    server.requests.clear()
    watch.check()
    assert [path for _, path, _, _ in server.requests] == ["/api/v1/health"]

    app.state.tool_warnings.put(ToolWarning("spoolman", "Spoolman has not answered since", "/x"))
    client.post(
        "/admin/settings/spoolman", data={"csrf_token": token, "value": ""}, headers={"HX-Request": "true"}
    )
    # Emptied: no Spoolman to check, and its warning gone at once.
    assert watch._address == "" and app.state.tool_warnings.listed() == ()
