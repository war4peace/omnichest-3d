"""The Restart button: admin-only, confirmed, and refused while a job is
running.

Never restarts anything - `restart.schedule_restart` is replaced, so
what these assert is that the route reached it (or deliberately did
not).
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import restart as restart_module
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.pipeline_jobs import JobState
from tests.said import said_by, visit


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def app(config):
    return create_app(config)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def scheduled(monkeypatch):
    """Records restart requests instead of making them."""
    calls = []
    monkeypatch.setattr(restart_module, "schedule_restart", lambda **kw: calls.append(kw))
    return calls


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login_as_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": _csrf(r.text),
        },
        follow_redirects=False,
    )


def _login_as_viewer(client, config):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post(
        "/login",
        data={"display_name": "viewer", "password": "testpass123", "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _mark_running(app, slot="pipeline_jobs", action="run"):
    getattr(app.state, slot).current = JobState(
        action=action, status="running", started_at="2026-09-01T00:00:00+00:00"
    )


def test_the_header_offers_restart_to_an_admin(client):
    _login_as_admin(client)
    html = client.get("/packs").text
    assert 'class="nav-restart" href="/admin/restart/confirm"' in html


def test_the_header_offers_a_viewer_nothing(client, config):
    _login_as_admin(client)
    _login_as_viewer(client, config)
    html = client.get("/packs").text
    assert "nav-restart" not in html
    assert "/admin/restart" not in html


def test_the_confirm_page_explains_what_it_does(client):
    _login_as_admin(client)
    r = client.get("/admin/restart/confirm")
    assert r.status_code == 200
    assert "Restart the server?" in r.text
    assert 'action="/admin/restart"' in r.text


def test_restarting_needs_an_admin(client, config, scheduled):
    _login_as_admin(client)
    _login_as_viewer(client, config)
    assert client.get("/admin/restart/confirm").status_code == 403
    assert client.post("/admin/restart", data={"csrf_token": "x"}).status_code == 403
    assert scheduled == []


def test_restarting_needs_the_csrf_token(client, scheduled):
    _login_as_admin(client)
    r = client.post("/admin/restart", data={"csrf_token": "wrong"})
    assert r.status_code == 403
    assert scheduled == []


def test_the_button_schedules_a_restart_and_says_so(client, scheduled):
    _login_as_admin(client)
    csrf = _csrf(client.get("/admin/restart/confirm").text)

    r = client.post("/admin/restart", data={"csrf_token": csrf})

    assert r.status_code == 200
    assert len(scheduled) == 1
    # The page must come back on its own - the server is about to stop
    # answering, so nothing server-side can bring it back. It asks until
    # a new start of the server answers
    # (tests/browser/test_restarting.py watches it do so).
    assert "fetch('/login'" in r.text
    assert "/admin/import" in r.text


def test_the_restarting_page_waits_for_another_start_of_the_server(client, app, scheduled):
    """It knows this start, and leaves when /login names another: the
    old image answers until the exec, up to 26 s after the press. A
    browser without script gets the refresh, later; one with script
    never does, since the page may wait longer than any fixed time."""
    _login_as_admin(client)
    csrf = _csrf(client.get("/admin/restart/confirm").text)

    page = client.post("/admin/restart", data={"csrf_token": csrf}).text

    assert f'var before = "{app.state.start}";' in page
    assert f'var header = "{restart_module.START_HEADER}";' in page
    assert re.search(r'<noscript><meta http-equiv="refresh" content="30;url=/admin/import"></noscript>', page)
    assert page.count('http-equiv="refresh"') == 1
    # server.log is named only once a real time has passed.
    assert '<p id="restarting-late" hidden>' in page
    assert "in a few seconds" not in page


def test_every_answer_of_the_login_page_says_which_start_of_the_server_gave_it(config, client, app):
    """The question the restarting page asks, answered signed out,
    signed in (sent on, 303) and before the first account (sent to
    /setup), and another start answers with another."""
    header = restart_module.START_HEADER
    assert len(app.state.start) == 16

    before_setup = client.get("/login", follow_redirects=False)
    assert before_setup.status_code == 303 and before_setup.headers[header] == app.state.start
    _login_as_admin(client)
    signed_in = client.get("/login", follow_redirects=False)
    assert signed_in.status_code == 303 and signed_in.headers[header] == app.state.start
    client.cookies.delete("omnichest_session")
    signed_out = client.get("/login", follow_redirects=False)
    assert signed_out.status_code == 200 and signed_out.headers[header] == app.state.start

    with TestClient(create_app(config)) as again:
        assert again.get("/login").headers[header] not in ("", app.state.start)


@pytest.mark.parametrize(
    "slot,expected,page",
    [
        ("pipeline_jobs", "pipeline", "/admin/import"),
        ("print_archive_jobs", "print-archive", "/prints"),
    ],
)
def test_a_running_job_refuses_the_restart(client, app, scheduled, slot, expected, page):
    """A restart kills whatever is in flight, and a run's whole point is
    that it is deterministic."""
    _login_as_admin(client)
    csrf = _csrf(client.get("/packs").text)
    _mark_running(app, slot)

    confirm = client.get("/admin/restart/confirm", follow_redirects=False)
    posted = client.post("/admin/restart", data={"csrf_token": csrf}, follow_redirects=False)

    assert confirm.status_code == 303
    assert confirm.headers["location"] == page and said_by(confirm) == {"busy": f"{expected}"}
    assert posted.status_code == 303
    assert posted.headers["location"] == page and said_by(posted) == {"busy": f"{expected}"}
    assert scheduled == []


def test_the_thumbnail_backfill_does_not_refuse_a_restart_it_resumes_after(client, app, scheduled):
    """Stopped at the model in hand, WITHOUT a pause recorded, and started again
    when the server is back."""
    _login_as_admin(client)
    _mark_running(app, "thumbnail_backfill_jobs")

    confirm = client.get("/admin/restart/confirm")
    assert "Running now: drawing thumbnails." in confirm.text
    posted = client.post("/admin/restart", data={"csrf_token": _csrf(confirm.text)})

    assert posted.status_code == 200 and len(scheduled) == 1
    assert app.state.thumbnail_backfill_jobs.current.cancel.is_set()
    assert "before_exec" in scheduled[0]


def test_a_folder_mover_still_refuses_a_restart_and_the_import_does_not(client, app, scheduled):
    from omnichest3d.webui import library_lock as lib_lock

    _login_as_admin(client)
    csrf = _csrf(client.get("/packs").text)
    app.state.library_lock.take(lib_lock.MERGE)
    refused = client.post("/admin/restart", data={"csrf_token": csrf}, follow_redirects=False)
    assert refused.headers["location"] == "/admin/import" and said_by(refused) == {"busy": "library"}
    assert scheduled == []

    app.state.library_lock.release(lib_lock.MERGE)
    app.state.library_lock.take(lib_lock.IMPORT)
    allowed = client.post("/admin/restart", data={"csrf_token": csrf})
    assert allowed.status_code == 200 and len(scheduled) == 1
    assert app.state.library_lock.holder == lib_lock.RESTART


def test_the_wait_before_the_exec_ends_when_the_jobs_stop_or_the_time_runs_out():
    from omnichest3d.webui.routes_admin_system import _wait_for

    class Runner:
        def __init__(self, status):
            self.current = JobState(action="x", status=status, started_at="t")

    now = [0.0]
    assert _wait_for([Runner("cancelled")], clock=lambda: now[0], sleep=lambda s: None) is True

    def tick(seconds):
        now[0] += seconds

    assert _wait_for([Runner("running")], timeout=15, clock=lambda: now[0], sleep=tick) is False
    assert now[0] >= 15


def test_a_finished_job_does_not_block_a_restart(client, app, scheduled):
    _login_as_admin(client)
    app.state.pipeline_jobs.current = JobState(
        action="run", status="succeeded", started_at="2026-09-01T00:00:00+00:00"
    )
    csrf = _csrf(client.get("/admin/restart/confirm").text)

    r = client.post("/admin/restart", data={"csrf_token": csrf})

    assert r.status_code == 200
    assert len(scheduled) == 1


# --- the library lock, and the door closing ---


def test_a_folder_mover_refuses_the_restart(client, app, scheduled):
    """The five movers hold the library lock for one request and occupy
    no job slot, so the slot check could not see them - and an rmtree or
    a cross-share move of a big pack over NFS is minutes, which the exec
    would take mid-move."""
    _login_as_admin(client)
    csrf = _csrf(client.get("/packs").text)
    assert app.state.library_lock.take("a pack merge") is None

    confirm = client.get("/admin/restart/confirm", follow_redirects=False)
    posted = client.post("/admin/restart", data={"csrf_token": csrf}, follow_redirects=False)

    assert confirm.status_code == 303
    assert confirm.headers["location"] == "/admin/import" and said_by(confirm) == {"busy": "library"}
    assert posted.status_code == 303
    assert posted.headers["location"] == "/admin/import" and said_by(posted) == {"busy": "library"}
    assert scheduled == []
    # And the dashboard says what is in the way, by name.
    assert "a pack merge" in visit(client, "/admin/import", busy="library").text


def test_a_scheduled_restart_holds_the_library_and_refuses_new_work(client, app, scheduled):
    """The other half: schedule_restart sleeps 0.75 s and may then spend
    ten seconds ending the kept workers, and the server must not go on
    accepting Run - which the exec would then kill mid-unit."""
    _login_as_admin(client)
    csrf = _csrf(client.get("/admin/restart/confirm").text)

    assert client.post("/admin/restart", data={"csrf_token": csrf}).status_code == 200

    assert len(scheduled) == 1
    # Held, not released: the process is about to be replaced.
    assert app.state.library_lock.holder == "a restart"
    # So every mover is refused, with the sentence that names it.
    assert app.state.library_lock.take("a pack merge") == "a restart"
    # And every job slot is closed.
    for slot in (
        "pipeline_jobs",
        "thumbnail_backfill_jobs",
        "print_archive_jobs",
    ):
        runner = getattr(app.state, slot)
        assert runner.closed is True
        assert runner.start("precheck", lambda cancel: "never") is False

    # A refused click is not silent.
    page = visit(client, "/admin/import", busy="pipeline").text
    assert "The server is restarting" in page


def test_an_exec_that_fails_gives_the_library_back(client, app, monkeypatch):
    """The one path where this process carries on living: a server that
    is still up must not hold the lock for ever."""
    _login_as_admin(client)
    csrf = _csrf(client.get("/admin/restart/confirm").text)
    called = {}

    def fake_schedule(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(restart_module, "schedule_restart", fake_schedule)
    assert client.post("/admin/restart", data={"csrf_token": csrf}).status_code == 200
    assert app.state.library_lock.holder == "a restart"

    called["on_failure"]()  # what schedule_restart does when execv raises

    assert app.state.library_lock.holder is None
