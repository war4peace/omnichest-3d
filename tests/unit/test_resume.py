"""Pause, resume, and the state from before a restart (in progress is
resumed, paused stays paused) - the thumbnail backfill's half, and the
library lock's. The import's half is in test_library_import.py and
test_webui_import.py. A pause is each library's own: test_thumbnail_hold.py
holds the libraries' half."""

from __future__ import annotations

import re
import time

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import routes_admin_jobs
from omnichest3d.webui.app import create_app
from omnichest3d.webui.library_lock import LibraryLock

_TRIANGLE = (
    b"solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\n"
    b"endloop\nendfacet\nendsolid t\n"
)


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_as_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123",
              "confirm_password": "testpass123", "csrf_token": _csrf(r.text)},
    )


def _wait(runner, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def _library_with_a_model(config):
    pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon"
    pack.mkdir(parents=True)
    (pack / "Dragon.stl").write_bytes(_TRIANGLE)
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)


def _state(config):
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        return library_db.resumable_job_state(conn, routes_admin_jobs.THUMBNAIL_JOB)
    finally:
        conn.close()


def _until(condition, timeout=10.0):
    """Wait for a condition a worker thread brings about - failing, never
    hanging, when it does not come."""
    deadline = time.time() + timeout
    while not condition():
        if time.time() > deadline:
            raise AssertionError("the condition never came about")
        time.sleep(0.01)


def _set_state(config, state):
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        library_db.set_resumable_job_state(conn, routes_admin_jobs.THUMBNAIL_JOB, state)
    finally:
        conn.close()


# --- what the backfill records ---


def test_a_backfill_is_owed_while_it_runs_and_not_once_it_has_finished(config, monkeypatch):
    seen = []
    real = routes_admin_jobs.generate_missing_thumbnails

    def watching(cfg, **kwargs):
        seen.append(_state(config))
        return real(cfg, **kwargs)

    monkeypatch.setattr(routes_admin_jobs, "generate_missing_thumbnails", watching)
    _library_with_a_model(config)
    jobs = routes_admin_jobs.PipelineJobRunner()

    assert routes_admin_jobs.start_thumbnail_backfill(config, jobs) == "started"
    assert _wait(jobs).status == "succeeded"

    assert seen == ["running"]
    assert _state(config) is None


def test_a_backfill_that_raised_is_not_owed_and_never_resumes_by_itself(config, monkeypatch):
    """Failed work waits for a person: one that failed at startup would
    otherwise fail at every startup."""
    def broken(cfg, **kwargs):
        raise OSError("the share went away")

    monkeypatch.setattr(routes_admin_jobs, "generate_missing_thumbnails", broken)
    assert _state(config) is None  # the schema, as startup makes it
    jobs = routes_admin_jobs.PipelineJobRunner()
    routes_admin_jobs.start_thumbnail_backfill(config, jobs)

    job = _wait(jobs)
    assert (job.status, job.error) == ("failed", "the share went away")
    assert _state(config) is None


def test_a_backfill_cancelled_by_a_restart_stays_owed(config, monkeypatch):
    def held(cfg, *, on_progress, cancel, **scope):
        cancel.wait(5)
        return routes_admin_jobs.ThumbnailBackfillResult()

    monkeypatch.setattr(routes_admin_jobs, "generate_missing_thumbnails", held)
    # The schema first, as the server's startup does before any job can
    # run: the worker records its state on a connection that migrates
    # nothing, and racing it here once made this test spin for ever.
    assert _state(config) is None
    jobs = routes_admin_jobs.PipelineJobRunner()
    routes_admin_jobs.start_thumbnail_backfill(config, jobs)
    _until(lambda: _state(config) == "running")

    jobs.cancel()  # what Restart sends: no pause recorded

    assert _wait(jobs).status == "cancelled"
    assert _state(config) == "running"


def test_a_start_starts_nothing_while_every_library_is_paused(config, monkeypatch):
    """Whoever starts the backfill, it renders the libraries started and
    no other - with every one paused, there is nothing to start."""
    from omnichest3d import library_folders

    monkeypatch.setattr(routes_admin_jobs, "_run_thumbnail_backfill", lambda c, j, cancel: "done")
    _state(config)
    conn = library_db.connect(config.config_path)
    try:
        library_folders.sync(conn, config)
        library_folders.hold_every_library(conn, user_id=None)
    finally:
        conn.close()
    jobs = routes_admin_jobs.PipelineJobRunner()

    assert routes_admin_jobs.start_thumbnail_backfill(config, jobs) == "paused"
    assert jobs.current is None
    conn = library_db.connect(config.config_path)
    try:
        library_folders.release_every_library(conn)
    finally:
        conn.close()
    assert routes_admin_jobs.start_thumbnail_backfill(config, jobs) == "started"


# --- the WebUI ---


def _held(config) -> list[str | None]:
    conn = library_db.connect(config.config_path)
    try:
        return [row["thumbnails_held_at"] for row in library_db.library_folder_rows(conn)]
    finally:
        conn.close()


def test_stopping_the_slot_pauses_every_library_and_a_restart_keeps_them_paused(config, monkeypatch):
    """The thumbnails' slot stopped whole - What is running's Stop while
    the backfill is between libraries - pauses every library: nothing is
    owed for a restart to resume, and each library's own Start thumbnails
    carries on. The Import page's Pause went with its panel."""
    def held(cfg, *, on_progress, cancel, **scope):
        cancel.wait(5)
        return routes_admin_jobs.ThumbnailBackfillResult()

    monkeypatch.setattr(routes_admin_jobs, "generate_missing_thumbnails", held)
    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        page = c.get("/admin/libraries").text
        c.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": _csrf(page)})
        _until(lambda: _state(config) == "running")

        c.post("/admin/jobs/thumbnails/cancel", data={"csrf_token": _csrf(page)})
        job = _wait(c.app.state.thumbnail_backfill_jobs)
        assert _state(config) is None
        assert all(_held(config))
        # Found on the scratch server: the summary still said "stopped -
        # press it again", under a panel that said paused.
        assert job.summary.startswith(
            "Paused drawing thumbnails. To continue, press Start thumbnails on a library's tab."
        )
        assert "They were paused <time" in c.get("/admin/libraries").text

    # The restart: a new app on the same config directory.
    with TestClient(create_app(config)) as c:
        assert c.app.state.thumbnail_backfill_jobs.current is None
        _login = c.get("/login")  # an account exists; the panel is admin-only
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(_login.text)})
        tab = c.get("/admin/libraries").text
    assert "They were paused <time" in tab
    assert all(_held(config))


def test_a_backfill_paused_before_schema_60_leaves_every_library_paused(config):
    """A database in which an old version had paused the whole backfill has
    every library's thumbnails held instead, by the admin and at the moment
    it was paused, and nothing owed."""
    from omnichest3d import library_folders

    _state(config)
    conn = library_db.connect(config.config_path)
    try:
        library_folders.sync(conn, config)
        conn.execute("ALTER TABLE library_folders DROP COLUMN thumbnails_started_at")
        conn.execute(
            "INSERT INTO resumable_jobs (name, state, updated_at, updated_by) "
            "VALUES ('thumbnails', 'paused', '2026-10-30T13:39:32+00:00', NULL)"
        )
        conn.execute("PRAGMA user_version = 59")
        conn.commit()
        library_db.initialize_schema(conn)
    finally:
        conn.close()

    assert _state(config) is None
    assert _held(config) == ["2026-10-30T13:39:32+00:00"]


def test_a_backfill_cut_off_by_a_restart_resumes_at_startup(config):
    _library_with_a_model(config)
    _set_state(config, library_db.RUNNING_JOB)

    with TestClient(create_app(config)) as c:
        job = _wait(c.app.state.thumbnail_backfill_jobs)

    assert job.status == "succeeded" and job.action == "thumbnail_backfill"
    assert _state(config) is None


def test_a_backfill_cut_off_while_the_disk_is_short_waits_and_says_why(config, monkeypatch, caplog):
    """No room where the databases live, so it is not started and stays
    owed for the next start - and the log says so, not that it resumed."""
    from tests.unit.test_appdata import _disk
    from omnichest3d import appdata

    _library_with_a_model(config)
    _set_state(config, library_db.RUNNING_JOB)
    monkeypatch.setattr(appdata, "DATA_FLOOR_MIN_BYTES", 2 * 10**9)
    _disk(monkeypatch, 1.0)

    with caplog.at_level("INFO", logger="omnichest3d.webui.resume"):
        with TestClient(create_app(config)) as c:
            assert c.app.state.thumbnail_backfill_jobs.current is None

    said = [r.getMessage() for r in caplog.records if r.name == "omnichest3d.webui.resume"]
    assert said == [
        "the thumbnail backfill could not be resumed: Only 1.0 GB is free where the database lives, "
        "and a job needs 2.0 GB there to start: free some space there first."
    ]
    assert _state(config) == library_db.RUNNING_JOB


def test_nothing_owed_starts_nothing_at_startup(config):
    with TestClient(create_app(config)) as c:
        assert c.app.state.thumbnail_backfill_jobs.current is None
        assert c.app.state.import_jobs.current is None


# --- the library lock ---


def test_a_release_gives_back_only_its_own_hold():
    lock = LibraryLock()
    lock.take(lib_lock.IMPORT)
    lock.release(lib_lock.RUN)
    assert lock.holder == lib_lock.IMPORT
    lock.release(lib_lock.IMPORT)
    assert lock.holder is None


def test_take_over_takes_it_from_the_import_and_from_nothing_else():
    lock = LibraryLock()
    lock.take(lib_lock.MERGE)
    assert lock.take_over(lib_lock.RESTART, from_holders=(lib_lock.IMPORT,)) == lib_lock.MERGE
    assert lock.holder == lib_lock.MERGE

    lock.release(lib_lock.MERGE)
    lock.take(lib_lock.IMPORT)
    assert lock.take_over(lib_lock.RESTART, from_holders=(lib_lock.IMPORT,)) is None
    assert lock.holder == lib_lock.RESTART
    # The import's worker ending afterwards does not hand it back.
    lock.release(lib_lock.IMPORT)
    assert lock.holder == lib_lock.RESTART


def test_take_over_of_a_free_lock_takes_it():
    lock = LibraryLock()
    assert lock.take_over(lib_lock.RESTART, from_holders=(lib_lock.IMPORT,)) is None
    assert lock.holder == lib_lock.RESTART
