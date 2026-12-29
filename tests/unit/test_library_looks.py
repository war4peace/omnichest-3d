"""The look through the libraries after a start of the server, as the
pages see it (webui/library_looks.py)."""

import logging
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution import library_look
from omnichest3d.webui import activity, library_looks, restart, routes_admin_jobs, routes_admin_system
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "one", "two", "config"):
        (tmp_path / sub).mkdir()
    for library in ("one", "two"):
        for n in range(3):
            pack = tmp_path / library / "Cat" / f"{library} {n}"
            pack.mkdir(parents=True)
            (pack / "body.stl").write_bytes(f"{library} {n}".encode())
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "one",
        other_library_paths=(tmp_path / "two",),
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def libraries(config, monkeypatch):
    """Both added, by their own first readings."""
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
    monkeypatch.setattr(
        routes_admin_jobs, "start_thumbnail_backfill", lambda *a, **k: import_mod.THUMBNAILS_STARTED
    )
    monkeypatch.setattr(library_looks, "start_thumbnail_backfill", lambda *a, **k: import_mod.THUMBNAILS_STARTED)
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
        found = library_folders.folders(conn)
        for library in found:
            import_mod.run_library_import(
                config, import_mod.ImportTracker(), folder_id=library.id,
                start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED,
            )
        return found
    finally:
        conn.close()


@pytest.fixture
def app(config, libraries):
    return create_app(config)


def _ended(app, timeout=20.0):
    deadline = time.monotonic() + timeout
    while app.state.look_jobs.current is None or app.state.look_jobs.current.status == "running":
        assert time.monotonic() < deadline, "the look never ended"
        time.sleep(0.01)
    return app.state.look_jobs.current


class Held:
    """A look held in its first library's discovery until `go`, with the
    stage's own work done after."""

    def __init__(self, monkeypatch, stage="_index"):
        self.reached, self.go = threading.Event(), threading.Event()
        real = getattr(import_mod, stage)

        def held(*args, **kwargs):
            self.reached.set()
            assert self.go.wait(20)
            return real(*args, **kwargs)

        monkeypatch.setattr(import_mod, stage, held)


def _login(client):
    page = client.get("/setup").text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
              "csrf_token": token},
    )
    page = client.get("/admin/libraries").text
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def test_only_a_docker_install_looks_after_a_start(config, libraries, monkeypatch):
    with TestClient(create_app(config)) as client:
        assert client.app.state.look_jobs.current is None
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    with TestClient(create_app(config)) as client:
        job = _ended(client.app)
    assert (job.action, job.status) == ("library_look", "succeeded")
    assert job.summary == (
        "“one”: 3 packs, nothing had changed.\n“two”: 3 packs, nothing had changed."
    )


def test_a_container_is_what_tells(monkeypatch):
    from omnichest3d import share_address

    monkeypatch.undo()  # the suite's own answer
    monkeypatch.setattr(library_looks, "looks_here", _SHIPPED)
    for inside in (True, False):
        monkeypatch.setattr(share_address, "in_a_container", lambda inside=inside: inside)
        assert library_looks.looks_here() is inside


#: The shipped answer: conftest replaces it once the session has begun,
#: after this module's import.
_SHIPPED = library_looks.looks_here


def test_each_library_is_looked_through_and_its_refreshed_moves(app, config, libraries, caplog):
    (config.stl_out_path / "Cat" / "new one").mkdir()
    (config.stl_out_path / "Cat" / "new one" / "a.stl").write_bytes(b"new")
    with caplog.at_level(logging.INFO):
        assert library_looks.start(app.state, config)
        job = _ended(app)

    assert job.summary.splitlines() == [
        "“one”: 4 packs, 1 new.", "“two”: 3 packs, nothing had changed."
    ]
    said = [r.getMessage() for r in caplog.records if "Monitoring" in r.getMessage()]
    assert said == [
        "Monitoring: looking through “one” for what changed while the tool was off",
        "Monitoring: “one”: 4 packs, 1 new. Looked through in less than a minute.",
        "Monitoring: looking through “two” for what changed while the tool was off",
        "Monitoring: “two”: 3 packs, nothing had changed. Looked through in less than a minute.",
    ]
    with TestClient(app) as client:
        _login(client)
        for library in libraries:
            page = client.get(f"/admin/libraries?library={library.id}").text
            assert re.search(r"Refreshed\s+<time", page)


def test_the_top_bar_says_what_is_looked_for_how_far_and_what_it_waits_for(app, config, libraries, monkeypatch):
    held = Held(monkeypatch)
    library_looks.start(app.state, config)
    assert held.reached.wait(10)

    task = activity.snapshot(app.state, glance=False).tasks[0]
    assert (task.words, task.label, task.unit) == (
        "Looking for changes in “one”: content index", "Full look · one", "packs"
    )
    assert task.plain == "a library being checked"
    assert (task.stop_url, task.pauses) == ("/admin/jobs/looks/cancel", False)
    app.state.look_tracker.start_stage("discover")
    app.state.look_tracker.count("discover", 1, 3)
    task = activity.snapshot(app.state, glance=False).tasks[0]
    assert (task.words, task.percent) == ("Looking for changes in “one”", "33%")

    app.state.library_lock.take(lib_lock.RENAME, libraries[0].id)
    held.go.set()
    deadline = time.monotonic() + 10
    while "waits" not in (words := activity.snapshot(app.state, glance=False).tasks[0].words):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert words.endswith(" waits: a pack rename")
    app.state.library_lock.release(lib_lock.RENAME, libraries[0].id)
    assert _ended(app).status == "succeeded"


def test_nothing_waits_for_a_look(app, config, monkeypatch):
    """Not a copy of the database with its pictures, not a restore, and
    not a Restart, which stops it."""
    held = Held(monkeypatch)
    library_looks.start(app.state, config)
    assert held.reached.wait(10)
    assert activity.anything_running(app.state) is None

    restarted = []
    monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: restarted.append(1))
    slots = {slot: getattr(app.state, attribute) for slot, attribute in activity.SLOTS}
    assert routes_admin_system.restart_safely(slots, app.state.library_lock) is None
    assert restarted == [1]
    held.go.set()
    job = _ended(app)
    assert job.status == "cancelled"
    assert job.summary.splitlines() == [
        "“one”: stopped before the end.", "Stopped. The next start of the server looks again."
    ]


def test_a_look_stopped_from_the_panel(app, config, monkeypatch):
    held = Held(monkeypatch)
    with TestClient(app) as client:
        token = _login(client)
        library_looks.start(app.state, config)
        assert held.reached.wait(10)
        panel = client.get("/activity/panel", headers={"hx-request": "true"}).text
        assert "Looking for changes in “one”" in panel and 'action="/admin/jobs/looks/cancel"' in panel
        client.post(
            "/admin/jobs/looks/cancel", data={"csrf_token": token, "back": "/activity/panel"},
            headers={"hx-request": "true"},
        )
        held.go.set()
        assert _ended(app).status == "cancelled"


def test_refresh_library_pressed_during_a_look_has_the_library(app, config, libraries, monkeypatch):
    """The press is not refused; the look leaves the library to it, and
    goes on to the next."""
    held = Held(monkeypatch, "_covers")
    with TestClient(app) as client:
        token = _login(client)
        library_looks.start(app.state, config)
        assert held.reached.wait(10)
        answer = client.post(
            "/admin/libraries", data={"folder_id": libraries[0].id, "csrf_token": token}, follow_redirects=False
        )
        assert answer.headers["location"] == f"/admin/libraries?library={libraries[0].id}"
        assert app.state.import_jobs.current.status == "running"
        held.go.set()
        job = _ended(app)
        deadline = time.monotonic() + 20
        while app.state.import_jobs.current.status == "running":
            assert time.monotonic() < deadline
            time.sleep(0.01)
    assert app.state.import_jobs.current.status == "succeeded"
    assert job.summary.splitlines() == [
        "“one”: left to its refresh.", "“two”: 3 packs, nothing had changed."
    ]
    conn = library_db.connect(config.database_path)
    try:
        assert library_db.latest_import(conn, libraries[0].id)["started_by"] is not None  # the admin's, not the look's
    finally:
        conn.close()


def test_the_open_tab_redraws_itself_while_its_library_is_looked_through(app, config, libraries, monkeypatch):
    held = Held(monkeypatch)
    with TestClient(app) as client:
        _login(client)
        polls = 'hx-get="/admin/libraries/status?library={}" hx-trigger="every 3s"'
        assert polls.format(libraries[0].id) not in client.get(f"/admin/libraries?library={libraries[0].id}").text
        library_looks.start(app.state, config)
        assert held.reached.wait(10)
        assert polls.format(libraries[0].id) in client.get(f"/admin/libraries?library={libraries[0].id}").text
        assert polls.format(libraries[1].id) not in client.get(f"/admin/libraries?library={libraries[1].id}").text
        held.go.set()
        _ended(app)


def test_a_library_that_is_not_there_or_fails_costs_itself_alone(app, config, libraries, caplog, monkeypatch):
    (config.stl_out_path / "Cat").rename(config.stl_tmp_path / "Cat")  # its share not mounted
    with caplog.at_level(logging.INFO):
        library_looks.start(app.state, config)
        job = _ended(app)
    assert job.status == "succeeded"
    assert job.summary.splitlines() == [
        "“one”: not there, so it was not looked through.", "“two”: 3 packs, nothing had changed."
    ]
    assert any(
        r.levelno == logging.WARNING and r.getMessage().startswith("Monitoring: “one” could not be looked through")
        for r in caplog.records
    )

    real = library_look.look_through

    def fails(config, library, *args, **kwargs):
        if library.label == "one":
            raise RuntimeError("no such luck")
        return real(config, library, *args, **kwargs)

    monkeypatch.setattr(library_look, "look_through", fails)
    library_looks.start(app.state, config)
    assert _ended(app).summary.splitlines()[0] == "“one”: failed (no such luck). The log has more."


def test_a_library_not_added_or_mid_refresh_is_passed_over_and_the_log_says_why(app, config, libraries, caplog):
    conn = library_db.connect(config.database_path)
    try:
        paused = library_db.start_import(conn, "[]", None, libraries[0].id)
        library_db.save_import(conn, paused, "[]", status="paused")
        conn.execute("DELETE FROM library_imports WHERE folder_id = ?", (libraries[1].id,))
        conn.commit()
    finally:
        conn.close()
    with caplog.at_level(logging.INFO):
        assert library_looks.start(app.state, config) is False
    assert app.state.look_jobs.current is None
    assert [r.getMessage() for r in caplog.records if "Monitoring" in r.getMessage()] == [
        "Monitoring: “one” has its refresh not finished yet, so it is not looked through",
        "Monitoring: “two” has not been added yet, so it is not looked through",
    ]


def test_a_look_lets_a_prepare_and_a_copy_of_the_pictures_go_first(app):
    state = app.state
    assert library_looks.what_else_it_waits_for(state) is None
    go = threading.Event()
    state.pipeline_jobs.start("precheck", lambda cancel: go.wait(10) and "done" or "done")
    assert library_looks.what_else_it_waits_for(state) == "downloads being prepared"
    state.pictures_copy.set()
    assert library_looks.what_else_it_waits_for(state) == "the database being backed up"
    state.pictures_copy.clear()
    go.set()
