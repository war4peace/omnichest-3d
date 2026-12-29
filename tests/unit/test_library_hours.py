"""Each library's full look and clean-up checks, at their hours
(webui/library_hours.py, webui/library_checks.py and the two lines on
Admin → Settings)."""

import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_looks import _ended, _login, app, config, libraries  # noqa: F401, F811 - fixtures
from omnichest3d import library_db
from omnichest3d.execution import library_import as import_mod
from omnichest3d.webui import activity, cleanup, library_checks, library_hours, library_looks, routes_admin_system
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app
from omnichest3d.webui.library_hours import LibraryHours

NOW = datetime.now()
LONG_AGO = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()


@pytest.fixture
def conn(config, libraries):  # noqa: F811
    connection = library_db.connect(config.database_path)
    yield connection
    connection.close()


@pytest.fixture
def hours(app, config, conn, libraries):  # noqa: F811
    """Both libraries last read, and their hours last taken, 40 days ago;
    nothing is due until a test says so."""
    library_db.give_libraries_a_schedule(conn)
    with conn:
        conn.execute("UPDATE library_imports SET started_at = ?, finished_at = ?", (LONG_AGO, LONG_AGO))
        conn.execute(
            "UPDATE library_schedules SET look_every = 'never', checks_every = 'never', look_from = ?, checks_from = ?",
            (LONG_AGO, LONG_AGO),
        )
    return LibraryHours(app.state, config, clock=lambda: NOW)


def _due(conn, what, *folder_ids):
    """The hour of `what` came for these libraries, at NOW's."""
    every = {"look": "daily", "checks": "nightly"}[what]
    with conn:
        for folder_id in folder_ids:
            conn.execute(
                f"UPDATE library_schedules SET {what}_every = ?, {what}_hour = ?, {what}_from = ? WHERE folder_id = ?",
                (every, NOW.hour, LONG_AGO, folder_id),
            )


def _said(caplog):
    return [r.getMessage() for r in caplog.records if "Monitoring" in r.getMessage()]


class Check:
    """One clean-up step's look in the place of them all: what it answers,
    and where it waits."""

    def __init__(self, monkeypatch, *lines):
        self.lines, self.runs, self.holds = list(lines), [], []
        self.reached, self.go, self.stopped = threading.Event(), threading.Event(), []
        self.go.set()
        monkeypatch.setattr(cleanup, "refresh_checks", self._made)

    def _made(self, config, library, hold):  # noqa: F811
        self.holds.append(hold)
        return (cleanup.CleanupCheck("Checking for junk", lambda cancel, walked: self._run(library, cancel)),)

    def _run(self, library, cancel):
        self.runs.append(library.label)
        self.reached.set()
        deadline = time.monotonic() + 20
        while not self.go.is_set() and not cancel.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        self.stopped.append(cancel.is_set())
        return [] if cancel.is_set() else list(self.lines)


# --- the full look ---


def test_a_library_is_looked_through_once_at_its_hour(app, config, conn, libraries, hours, caplog):  # noqa: F811
    assert hours.look() is False
    _due(conn, "look", libraries[1].id)
    (config.other_library_paths[0] / "Cat" / "new" ).mkdir()
    (config.other_library_paths[0] / "Cat" / "new" / "a.stl").write_bytes(b"new")
    with caplog.at_level(logging.INFO):
        assert hours.look() is True
        assert _ended(app).summary == "“two”: 4 packs, 1 new."
    assert _said(caplog)[0] == "Monitoring: looking through “two” at the hour set for it"
    with conn:  # as if what it found were older than the hour
        conn.execute("UPDATE library_imports SET finished_at = ?", (LONG_AGO,))
    assert hours.look() is False


class _NotWatching:
    """The watching, as a look and the hours ask it: no library to place
    watches in."""

    def placing(self, conn, library):  # noqa: F811
        return None


def test_a_look_is_skipped_while_its_library_has_been_watched_since_one(  # noqa: F811
    app, config, conn, libraries, hours, caplog  # noqa: F811
):
    """It would find nothing the watching did not."""

    class Watching(_NotWatching):
        def continuous(self, conn, library):  # noqa: F811
            return "2026-12-20T20:07:00+00:00" if library.id == libraries[1].id else None

    app.state.library_watching = Watching()
    _due(conn, "look", libraries[0].id, libraries[1].id)
    with caplog.at_level(logging.INFO):
        assert hours.look() is True
        assert _ended(app).summary == "“one”: 3 packs, nothing had changed."
    assert (
        "Monitoring: the full look of “two” is skipped: it has been monitored without a break since its look of "
        "2026-12-20 20:07 UTC, and would find nothing"
    ) in _said(caplog)
    assert hours.look() is False


def test_a_skipped_look_lets_the_checks_run(app, config, conn, libraries, hours, monkeypatch):  # noqa: F811
    class Watching(_NotWatching):
        def continuous(self, conn, library):  # noqa: F811
            return "2026-12-20T20:07:00+00:00"

    app.state.library_watching = Watching()
    started = []
    monkeypatch.setattr(library_checks, "start", lambda state, config, checks: started.append(checks) or True)
    monkeypatch.setattr(library_checks.night_checks, "changed", lambda conn, library: True)
    _due(conn, "look", libraries[0].id)
    _due(conn, "checks", libraries[0].id)

    assert hours.look() is True

    assert list(started[0]) == [libraries[0].id]


def test_the_hour_is_taken_though_the_library_is_not_there(app, config, conn, libraries, hours):  # noqa: F811
    _due(conn, "look", libraries[0].id)
    (config.stl_out_path / "Cat").rename(config.stl_tmp_path / "Cat")
    assert hours.look() is True
    assert "not there" in _ended(app).summary
    assert hours.look() is False


def test_a_look_or_a_refresh_since_the_hour_is_the_looks(app, conn, libraries, hours):  # noqa: F811
    """A server that was off at the hour looked as it started."""
    _due(conn, "look", libraries[0].id)
    with conn:
        conn.execute("UPDATE library_imports SET finished_at = ?", (datetime.now(timezone.utc).isoformat(),))
    assert hours.look() is False and app.state.look_jobs.current is None
    with conn:
        conn.execute("UPDATE library_imports SET finished_at = ?", (LONG_AGO,))
    assert hours.look() is False  # taken


def test_the_checks_wait_for_the_look(app, conn, libraries, hours, monkeypatch):  # noqa: F811
    check = Check(monkeypatch, "Junk: nothing to do.")
    _due(conn, "look", libraries[0].id)
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    held = threading.Event()
    real = import_mod._index
    monkeypatch.setattr(import_mod, "_index", lambda *a: (held.wait(20), real(*a))[1])
    assert hours.look() is True
    assert hours.look() is False and check.runs == []  # the slot is taken
    held.set()
    assert _ended(app).action == "library_look"
    assert hours.look() is True
    assert _ended(app).action == "library_checks" and check.runs == ["one", "two"]


# --- the clean-up checks ---


def test_the_checks_run_only_over_what_has_changed(app, config, conn, libraries, hours, caplog):  # noqa: F811
    """The steps' own looks, all eight, on two libraries: each says what it
    found, and the next night nothing has changed."""
    (config.stl_out_path / "Cat" / "one 0" / "Thumbs.db").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(600))
    library_looks.start(app.state, config)
    _ended(app)
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    with caplog.at_level(logging.INFO):
        assert hours.look() is True
        job = _ended(app)
    assert job.status == "succeeded"
    first, *found, last = job.summary.splitlines()
    assert re.fullmatch("“one”: (1 step has|\\d steps have) something to do under Clean-up.", first)
    assert any(line.startswith("Junk: 1 junk file in 1 pack") for line in found)
    assert last == "“two”: the clean-up checks found nothing to do."
    said = _said(caplog)
    assert said[0] == "Monitoring: running the clean-up checks of “one”"
    assert "Junk: 1 junk file in 1 pack" in said[1] and said[1].endswith("They took less than a minute.")

    caplog.clear()
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    with caplog.at_level(logging.INFO):
        assert hours.look() is False
        assert hours.look() is False
    assert _said(caplog) == [
        f"Monitoring: nothing has changed in “{name}” since its clean-up checks last ran, so they do not run"
        for name in ("one", "two")
    ]

    (config.other_library_paths[0] / "Cat" / "two 1" / "arm.stl").write_bytes(b"an arm")
    library_looks.start(app.state, config)
    _ended(app)
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    assert hours.look() is True
    assert _ended(app).summary.splitlines() == ["“two”: the clean-up checks found nothing to do."]


def test_a_refreshs_checks_count_as_the_nights(app, conn, libraries, hours, monkeypatch):  # noqa: F811
    check = Check(monkeypatch, "Junk: nothing to do.")
    with TestClient(app) as client:
        token = _login(client)
        client.post("/admin/libraries", data={"folder_id": libraries[0].id, "csrf_token": token})
        deadline = time.monotonic() + 20
        while app.state.import_jobs.current.status == "running":
            assert time.monotonic() < deadline
            time.sleep(0.01)
    assert check.runs == ["one"]
    _due(conn, "checks", libraries[0].id)
    assert hours.look() is False and check.runs == ["one"]


def test_checks_stopped_or_failed_are_not_taken_for_run(app, conn, libraries, hours, monkeypatch):  # noqa: F811
    check = Check(monkeypatch)
    check.go.clear()
    _due(conn, "checks", libraries[0].id)
    assert hours.look() is True
    assert check.reached.wait(10)
    app.state.look_jobs.cancel()
    job = _ended(app)
    assert job.status == "cancelled"
    assert job.summary.splitlines() == [
        "“one”: stopped before the last of its clean-up checks.", "Stopped. They run again on the next night."
    ]
    assert library_db.library_schedule(conn, libraries[0].id).checked_state is None
    assert hours.look() is False  # an admin's Stop is for the night

    monkeypatch.setattr(check, "_run", lambda library, cancel: 1 / 0)
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    assert hours.look() is True
    assert _ended(app).summary.splitlines() == [
        f"“{name}”: the clean-up checks failed (division by zero). The log has more." for name in ("one", "two")
    ]
    assert library_db.library_schedule(conn, libraries[0].id).checked_state is None


def test_checks_cut_off_by_a_stop_of_the_server_are_owed(app, conn, libraries, hours, monkeypatch):  # noqa: F811
    """Containers are stopped at night, for a backup or an update. The
    library that was done is not owed."""
    check = Check(monkeypatch, "Junk: nothing to do.")
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    real = check._run

    def held_at_two(library, cancel):
        if library.label == "two":
            check.go.clear()
        return real(library, cancel)

    monkeypatch.setattr(check, "_run", held_at_two)
    assert hours.look() is True
    deadline = time.monotonic() + 10
    while check.runs != ["one", "two"]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    slots = {slot: getattr(app.state, attribute) for slot, attribute in activity.SLOTS}
    routes_admin_system.stop_like_a_restart(slots, end_children=lambda: [])
    assert _ended(app).summary.splitlines()[-1] == "Stopped with the server. The next start runs them again."
    one, two = (library_db.library_schedule(conn, library.id) for library in libraries)
    assert two.checks_from == LONG_AGO and one.checks_from != LONG_AGO
    assert hours.look() is False  # nothing more from this server, which leaves the hour to the next
    assert library_db.library_schedule(conn, libraries[1].id).checks_from == LONG_AGO


def test_a_library_mid_refresh_or_not_there_has_no_checks(app, config, conn, libraries, hours, caplog):  # noqa: F811
    paused = library_db.start_import(conn, "[]", None, libraries[0].id)
    library_db.save_import(conn, paused, "[]", status="paused")
    (config.other_library_paths[0] / "Cat").rename(config.stl_tmp_path / "Cat")
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    with caplog.at_level(logging.INFO):
        assert hours.look() is True
        assert _ended(app).summary == "“two”: not there, so its clean-up checks did not run."
        assert hours.look() is False
    said = _said(caplog)
    assert said[0] == "Monitoring: “one” has its refresh not finished yet, so its clean-up checks do not run"
    assert said[-1].startswith("Monitoring: the clean-up checks of “two” did not run: ")


def test_a_library_set_aside_has_no_hours(app, conn, libraries, hours, caplog):  # noqa: F811
    """Nor a line in the log every night."""
    library_db.set_library_folders_aside(conn, [libraries[0].id])
    _due(conn, "checks", libraries[0].id)
    _due(conn, "look", libraries[0].id)
    with caplog.at_level(logging.INFO):
        assert hours.look() is False  # the look's minute, and then the checks'
        assert hours.look() is False
    assert _said(caplog) == []


def test_what_changes_while_the_checks_run_is_the_next_nights(app, config, conn, libraries, hours, monkeypatch):  # noqa: F811
    check = Check(monkeypatch, "Junk: nothing to do.")
    real = check._run

    def changed_meanwhile(library, cancel):
        if len(check.runs) == 0:
            other = library_db.connect(config.database_path)
            with other:
                other.execute("UPDATE pack_files SET size_bytes = size_bytes + 1")
            other.close()
        return real(library, cancel)

    monkeypatch.setattr(check, "_run", changed_meanwhile)
    for night in (1, 2):
        _due(conn, "checks", libraries[0].id)
        assert hours.look() is True
        assert _ended(app).status == "succeeded"
        assert len(check.runs) == night
    _due(conn, "checks", libraries[0].id)
    assert hours.look() is False


def test_a_clean_up_step_pressed_goes_first(app, config, conn, libraries, hours, monkeypatch):  # noqa: F811
    """The check in hand stops, waits for the step's job, which writes the
    same record, and begins again."""
    check = Check(monkeypatch, "Junk: nothing to do.")
    check.go.clear()
    _due(conn, "checks", libraries[0].id)
    assert hours.look() is True
    assert check.reached.wait(10)
    task = activity.snapshot(app.state, glance=False).tasks[0]
    assert (task.words, task.label, task.plain) == (
        "Running the clean-up checks in “one”", "Clean-up checks · one", "a library being checked"
    )
    assert (task.done, task.total, task.unit) == (0, 1, "checks")
    assert activity.anything_running(app.state) is None

    done = threading.Event()
    other = library_looks.Looking(libraries[1].id, "two")
    app.state.import_jobs.start("junk_looking", lambda cancel: done.wait(20) and "done", payload=other)
    time.sleep(0.2)
    assert check.stopped == []  # another library's step is nothing to it
    done.set()
    while app.state.import_jobs.current.status == "running":
        time.sleep(0.01)
    done.clear()
    mine = library_looks.Looking(libraries[0].id, "one")
    app.state.import_jobs.start("junk_looking", lambda cancel: done.wait(20) and "done", payload=mine)
    deadline = time.monotonic() + 10
    while "waits" not in activity.snapshot(app.state, glance=False).tasks[0].words:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert check.stopped == [True] and check.runs == ["one"]
    check.go.set()
    done.set()
    assert _ended(app).status == "succeeded"
    assert check.runs == ["one", "one"] and check.stopped == [True, False]
    assert library_db.library_schedule(conn, libraries[0].id).checked_state is not None


def test_a_refresh_pressed_takes_the_checks_library(app, conn, libraries, hours, monkeypatch):  # noqa: F811
    check = Check(monkeypatch, "Junk: nothing to do.")
    check.go.clear()
    _due(conn, "checks", libraries[0].id, libraries[1].id)
    with TestClient(app) as client:
        token = _login(client)
        assert hours.look() is True
        assert check.reached.wait(10)
        client.post("/admin/libraries", data={"folder_id": libraries[0].id, "csrf_token": token})
        check.go.set()
        assert _ended(app).summary.splitlines() == [
            "“one”: left to its refresh.", "“two”: the clean-up checks found nothing to do."
        ]
        while app.state.import_jobs.current.status == "running":
            time.sleep(0.01)
    assert app.state.import_jobs.current.status == "succeeded"


def test_the_extensions_check_takes_the_library_as_its_turn(app, conn, libraries, hours, monkeypatch):  # noqa: F811
    """Held so, a press waits a moment for it and is not refused; and no
    page names it."""
    check = Check(monkeypatch, "Junk: nothing to do.")
    held = []

    def with_it(library, cancel):
        with check.holds[-1]() as blocked_by:
            held.append((blocked_by, app.state.library_lock.holders()))
            press = threading.Thread(
                target=lambda: held.append(app.state.library_lock.take(lib_lock.RENAME, library.id))
            )
            press.start()
            time.sleep(0.05)
        press.join(5)
        with_press = check.holds[-1]
        app.state.library_lock.release(lib_lock.RENAME, library.id)
        with with_press() as blocked_by:
            held.append(blocked_by)
        return ["Junk: nothing to do."]

    monkeypatch.setattr(check, "_run", with_it)
    _due(conn, "checks", libraries[0].id)
    assert hours.look() is True
    assert _ended(app).status == "succeeded"
    assert held == [(None, []), None, None]


# --- the server, and Admin → Settings ---


def test_the_hours_are_kept_only_where_the_tool_looks_by_itself(config, libraries, monkeypatch):  # noqa: F811
    looked = []
    shipped = LibraryHours.__init__.__kwdefaults__
    assert shipped["every"] == library_hours.EVERY == 60
    monkeypatch.setattr(LibraryHours.__init__, "__kwdefaults__", {**shipped, "every": 0.01})
    monkeypatch.setattr(LibraryHours, "look", lambda self: looked.append(1))
    with TestClient(create_app(config)):
        time.sleep(0.1)
    assert looked == []
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    with TestClient(create_app(config)):
        deadline = time.monotonic() + 10
        while len(looked) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    at_the_end = len(looked)
    time.sleep(0.1)
    assert len(looked) == at_the_end


@pytest.fixture
def client(app, monkeypatch):  # noqa: F811
    with TestClient(app) as client:
        client.token = _login(client)
        monkeypatch.setattr(library_looks, "looks_here", lambda: True)
        yield client


def _line(html, folder_id, line):
    """(what is chosen in each of its lists, by name)"""
    begins = rf'<form class="library-line library-hours" id="library-{folder_id}-{line}"'
    form = re.search(rf"{begins}.*?</form>", html, re.S).group(0)
    return {
        name: re.search(r'<option(?: value="([^"]*)")? selected>([^<]*)', options).group(2)
        for name, options in re.findall(r'<select[^>]* name="(\w+)"[^>]*>(.*?)</select>', form, re.S)
    }


def test_each_library_has_its_two_lines_where_the_tool_looks_by_itself(client, libraries, monkeypatch):  # noqa: F811
    for library in libraries:
        page = client.get(f"/admin/libraries/{library.id}/settings").text
        assert _line(page, library.id, "look") == {"every": "Weekly", "weekday": "Sunday", "hour": "02:00"}
        assert _line(page, library.id, "checks") == {"every": "Every night", "hour": "03:00"}
    monkeypatch.setattr(library_looks, "looks_here", lambda: False)
    assert "library-hours" not in client.get(f"/admin/libraries/{library.id}/settings").text


def test_a_line_saves_itself_and_answers_with_itself(client, conn, libraries, caplog):  # noqa: F811
    one, two = (library.id for library in libraries)

    def choose(line, **data):
        return client.post(
            f"/admin/libraries/{one}/settings/{line}", data={"csrf_token": client.token, **data},
            headers={"hx-request": "true"},
        )

    with caplog.at_level(logging.INFO):
        answer = choose("look", every="monthly", hour=2, weekday=3)
    assert answer.text.count("<form") == 1
    assert _line(answer.text, one, "look") == {"every": "Monthly", "monthday": "1", "hour": "02:00"}
    assert _said(caplog) == ["Monitoring: the full look of “one” is set to monthly, on day 1 at 02:00"]
    choose("look", every="monthly", hour=23, monthday=28)
    assert _line(choose("look", every="never", hour=23, monthday=28).text, one, "look") == {"every": "Never"}
    # What it did not show, it kept.
    assert _line(choose("look", every="weekly").text, one, "look") == {
        "every": "Weekly", "weekday": "Thursday", "hour": "23:00"
    }
    assert _line(choose("checks", every="nightly", hour=0).text, one, "checks") == {
        "every": "Every night", "hour": "00:00"
    }
    assert _line(choose("checks", every="never", hour=0).text, one, "checks") == {"every": "Never"}
    assert library_db.library_schedule(conn, two).look_every == "weekly"
    for library_id, day in ((one, "Thursday"), (two, "Sunday")):
        page = client.get(f"/admin/libraries/{library_id}/settings").text
        assert _line(page, library_id, "look")["weekday"] == day


def test_a_line_saved_without_script_comes_back_to_itself(client, libraries):  # noqa: F811
    one = libraries[0].id
    answer = client.post(
        f"/admin/libraries/{one}/settings/checks", data={"csrf_token": client.token, "every": "never"},
        follow_redirects=False,
    )
    assert answer.status_code == 303
    assert answer.headers["location"] == f"/admin/libraries/{one}/settings#library-{one}-checks"


@pytest.mark.parametrize(
    ("line", "data"),
    [
        ("look", {"every": "hourly"}), ("look", {"every": "daily", "hour": 24}),
        ("look", {"every": "weekly", "weekday": 7}), ("look", {"every": "monthly", "monthday": 29}),
        ("look", {"every": "monthly", "monthday": 0}), ("look", {}),
        ("checks", {"every": "weekly"}), ("checks", {"every": "nightly", "hour": -1}),
    ],
)
def test_no_other_time_is_taken(client, conn, libraries, line, data):  # noqa: F811
    before = library_db.library_schedule(conn, libraries[0].id)
    answer = client.post(
        f"/admin/libraries/{libraries[0].id}/settings/{line}", data={"csrf_token": client.token, **data}
    )
    assert answer.status_code == 400
    assert library_db.library_schedule(conn, libraries[0].id) == before


def test_there_is_no_line_to_save_elsewhere(client, conn, libraries, monkeypatch):  # noqa: F811
    one = libraries[0].id

    def saved(line):
        data = {"csrf_token": client.token, "every": "never"}
        return client.post(f"/admin/libraries/{one}/settings/{line}", data=data, follow_redirects=False).status_code

    library_db.set_library_folders_aside(conn, [one])
    assert (saved("look"), saved("checks")) == (404, 404)
    library_db.bring_library_folders_back(conn, [one])
    assert (saved("look"), saved("checks")) == (303, 303)
    monkeypatch.setattr(library_looks, "looks_here", lambda: False)
    assert (saved("look"), saved("checks")) == (404, 404)


def test_the_checks_job_is_handed_no_library_it_does_not_know(app, config, conn, libraries):  # noqa: F811
    assert library_checks.start(app.state, config, {99: LONG_AGO}) is True
    assert _ended(app).summary == "Nothing was left to check."
