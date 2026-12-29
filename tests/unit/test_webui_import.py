"""The Libraries page and the intake gate in the WebUI."""

import html
import re
import threading
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import library_import as import_mod
from omnichest3d.webui import routes_admin_libraries
from omnichest3d.webui.app import create_app
from omnichest3d.webui.job_payloads import ForLibrary, Forgetting, Refreshing, Renaming, ThumbnailPass
from tests.said import said_by, visit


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


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_as_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123",
              "confirm_password": "testpass123", "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _library_with_a_pack_nothing_has_read(config):
    pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon"
    pack.mkdir(parents=True)
    (pack / "Dragon.stl").write_bytes(b"solid dragon" * 20)
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)


def _rendering(jobs, folder_id: int = 1, label: str = "stl_out") -> None:
    """What a backfill faked whole says first: the library it renders -
    one at a time, and its tab alone draws the backfill's progress."""
    jobs.attach_payload(ThumbnailPass(folder_id, label))


def _wait(runner, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def _start_import(client):
    page = client.get("/admin/libraries")
    return client.post("/admin/libraries", data={"csrf_token": _csrf(page.text)}, follow_redirects=False)


# --- the page ---


def test_the_page_offers_to_import_a_library_nothing_has_read(client, config):
    _library_with_a_pack_nothing_has_read(config)

    page = client.get("/admin/libraries").text

    assert "Add library</button>" in page  # each library its own button
    assert "The index covers <strong>0</strong> of 1" in page
    assert f"Prepare and Run are currently disabled: “{config.stl_out_path.name}” has not been added yet" in page
    assert "This library has not been added yet." in page


def test_an_import_from_the_page_runs_every_stage_and_opens_intake(client, config):
    _library_with_a_pack_nothing_has_read(config)

    response = _start_import(client)

    assert response.status_code == 303 and response.headers["location"] == "/admin/libraries?library=1"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    # Handed to the thumbnail backfill's own slot: this would time out if
    # nothing had been started there.
    _wait(client.app.state.thumbnail_backfill_jobs)
    page = client.get("/admin/libraries").text
    assert "Refresh library" in page
    # The gate is said only while it is closed.
    assert "Prepare and Run are" not in page
    # Every stage ran: today's counts say its pack is indexed. A finished
    # import's own lines are not drawn, its thumbnails are.
    assert "Today: <strong>1 pack</strong>, all indexed" in " ".join(page.split()) and "Thumbnails" in page
    for title in ("Discover and adopt packs", "Content index", "Covers"):
        assert title not in page


def test_a_viewer_cannot_see_or_start_an_import(client, config):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    from omnichest3d.webui.auth import hash_password

    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(r.text)})

    assert client.get("/admin/libraries").status_code == 403
    assert client.post("/admin/libraries", data={"csrf_token": _csrf(r.text)}).status_code == 403


# --- the gate on the pipeline ---


def test_precheck_and_run_are_refused_until_the_library_is_indexed(client, config):
    _library_with_a_pack_nothing_has_read(config)
    dashboard = client.get("/admin/import").text
    # Named: the gate is asked library by library.
    assert f"“{config.stl_out_path.name}” has not been added yet: 1 pack(s)" in dashboard
    assert '<a href="/admin/libraries">Open the Libraries page</a>' in dashboard
    # Pre-check also says in its tooltip that nothing has run.
    assert " disabled" in re.search(r'<button type="submit"([^>]*)>Prepare</button>', dashboard).group(1)

    refused = client.post(
        "/admin/import/precheck", data={"csrf_token": _csrf(dashboard)}, follow_redirects=False
    )
    confirm = client.get("/admin/import/run/confirm", follow_redirects=False)
    run = client.post(
        "/admin/import/run",
        data={"csrf_token": _csrf(dashboard), "downloads_finished": "yes"},
        follow_redirects=False,
    )

    # Each back to its own tab, which says why.
    assert refused.headers["location"] == "/admin/import/prepare"
    assert confirm.headers["location"] == "/admin/import/run"
    assert run.headers["location"] == "/admin/import/run"
    assert client.app.state.pipeline_jobs.current is None  # nothing was started

    _start_import(client)
    _wait(client.app.state.import_jobs)
    assert "has not been added yet" not in client.get("/admin/import").text
    # Run… waits for a Prepare that finished as well.
    client.post("/admin/import/precheck", data={"csrf_token": _csrf(dashboard)}, follow_redirects=False)
    assert _wait(client.app.state.pipeline_jobs).status == "succeeded"
    assert client.get("/admin/import/run/confirm", follow_redirects=False).status_code == 200


def test_an_empty_library_leaves_the_pipeline_open(client):
    dashboard = client.get("/admin/import").text

    assert "Open the Libraries page" not in dashboard
    assert " disabled" not in re.search(r'<button type="submit"([^>]*)>Prepare</button>', dashboard).group(1)


# --- stopping, refusing, restarting ---


@pytest.fixture
def import_that_waits(monkeypatch):
    """An import whose discovery stage blocks until released - long
    enough to be stopped, or to be in the way."""
    release = threading.Event()
    entered = threading.Event()

    def slow_discover(config, tracker, cancel, conn):
        entered.set()
        while not release.is_set() and not cancel.is_set():
            time.sleep(0.01)
        return []

    monkeypatch.setattr(import_mod, "_discover", slow_discover)
    yield entered, release
    release.set()


def test_pause_returns_to_the_import_page_and_resume_is_offered(client, config, import_that_waits):
    entered, _release = import_that_waits
    _start_import(client)
    assert entered.wait(5)
    page = client.get("/admin/libraries").text
    assert ">Pause</button>" in page

    paused = client.post("/admin/jobs/import/cancel", data={"csrf_token": _csrf(page)}, follow_redirects=False)

    assert paused.headers["location"] == "/admin/libraries"
    _wait(client.app.state.import_jobs)
    page = client.get("/admin/libraries").text
    assert "Resume adding" in page
    assert "paused (paused by an admin)" in page
    conn = library_db.connect(config.config_path)
    assert library_db.latest_import(conn)["status"] == "paused"
    conn.close()


def test_restart_is_allowed_while_an_import_runs_and_leaves_it_to_resume(
    client, config, import_that_waits, monkeypatch
):
    """The import stops at the item in hand and carries on after the
    restart."""
    from omnichest3d.webui import library_lock as lib_lock
    from omnichest3d.webui import restart as restart_module

    scheduled = []
    monkeypatch.setattr(restart_module, "schedule_restart", lambda **kw: scheduled.append(kw))
    entered, _release = import_that_waits
    _start_import(client)
    assert entered.wait(5)

    confirm = client.get("/admin/restart/confirm")
    assert "Running now: adding a library." in confirm.text
    client.post("/admin/restart", data={"csrf_token": _csrf(confirm.text)})

    assert len(scheduled) == 1
    _wait(client.app.state.import_jobs)
    scheduled[0]["before_exec"]()  # returns at once: the import has stopped
    # Its own release did not hand the library back: Restart holds it.
    assert client.app.state.library_lock.holder == lib_lock.RESTART
    conn = library_db.connect(config.config_path)
    assert library_db.latest_import(conn)["status"] == "running"
    conn.close()


def test_a_second_import_click_is_told_one_is_running(client, import_that_waits):
    """And on which tab its Pause is: it said *"on its library's tab"*, on
    every tab, the import being the one job of the slot whose payload
    named no library."""
    entered, release = import_that_waits
    _start_import(client)
    assert entered.wait(5)

    second = _start_import(client)

    assert second.headers["location"] == "/admin/libraries?library=1" and said_by(second) == {"busy": "import"}
    assert (
        "A library is being added: wait for it to finish, or press Pause on its panel, on the “stl_out” tab."
        in visit(client, "/admin/libraries", busy="import").text
    )
    release.set()
    _wait(client.app.state.import_jobs)


def _held_in_the_import_slot(client, action, payload):
    """A job of `action` holding the import's slot, with the payload its
    route attaches, until the returned event is set."""
    jobs = client.app.state.import_jobs
    gate = threading.Event()
    assert jobs.start(action, lambda cancel: (gate.wait(10), "done")[1], payload=payload)
    return gate


def _import_slot_jobs():
    from omnichest3d.execution.duplicates import DUPLICATES_LOOK_ACTION, DUPLICATES_REMOVE_ACTION
    from omnichest3d.execution.folder_compaction import COMPACT_ACTION
    from omnichest3d.execution.forget_library import FORGET_ACTION
    from omnichest3d.execution.gone_packs import GONE_ACTION
    from omnichest3d.execution.junk import JUNK_LOOK_ACTION, JUNK_REMOVE_ACTION
    from omnichest3d.execution.lost_extensions import ADD_EXTENSIONS_ACTION
    from omnichest3d.execution.macos_leftovers import LEFTOVERS_ACTION
    from omnichest3d.execution.rename_packs import RENAME_ACTION
    from omnichest3d.execution.wrong_extensions import LOOK_ACTION

    stl_out = ForLibrary(1, "stl_out")  # the library the client has

    return [
        (
            DUPLICATES_REMOVE_ACTION,
            stl_out,
            "A library&#39;s duplicates are being removed",
        ),
        (DUPLICATES_LOOK_ACTION, stl_out, "A library is being checked for duplicates"),
        (JUNK_REMOVE_ACTION, stl_out, "A library&#39;s junk is being removed"),
        (JUNK_LOOK_ACTION, stl_out, "A library is being checked for junk"),
        (COMPACT_ACTION, stl_out, "A library&#39;s folders are being compacted"),
        (ADD_EXTENSIONS_ACTION, stl_out, "A library&#39;s extensions and dates are being corrected"),
        (
            LOOK_ACTION,
            stl_out,
            "A library&#39;s files are being checked for the wrong extension",
        ),
        (LEFTOVERS_ACTION, stl_out, "Mac leftovers are being removed from a library"),
        (RENAME_ACTION, Renaming(1, "stl_out"), "A library&#39;s packs are being renamed"),
        (GONE_ACTION, stl_out, "Packs missing from a library&#39;s share are being forgotten"),
        (FORGET_ACTION, Forgetting(1, "stl_out"), "A library is being forgotten"),
    ]


@pytest.mark.parametrize("index", range(11))
def test_a_second_press_while_the_slot_removes_says_so_in_words(client, index):
    """The notice a refused press lands on built its sentence from the
    job's id - "A duplicates removing job is already running", "A
    extensions adding job". It says what is being done, as the Forget
    pop-up's refusal does, and on which tab its Stop is: the page draws
    one library, and the job may be another's."""
    action, payload, what = _import_slot_jobs()[index]
    _login_as_admin(client)
    gate = _held_in_the_import_slot(client, action, payload)
    try:
        page = " ".join(visit(client, "/admin/libraries", busy="import").text.split())
    finally:
        gate.set()
        _wait(client.app.state.import_jobs)

    assert f"{what}: wait for it to finish, or press Stop on its panel, on the “stl_out” tab." in page
    assert "is already running" not in page


def test_an_import_is_refused_while_a_precheck_runs(client, monkeypatch):
    gate = threading.Event()
    client.app.state.pipeline_jobs.start("precheck", lambda cancel: gate.wait(5) and "")
    try:
        response = _start_import(client)
    finally:
        gate.set()
        _wait(client.app.state.pipeline_jobs)

    assert response.headers["location"] == "/admin/libraries" and said_by(response) == {"busy": "pipeline"}
    assert client.app.state.import_jobs.current is None


def test_an_import_cut_off_by_a_restart_resumes_at_startup(config):
    """In progress, so resumed - by the server itself, the way the
    button starts it."""
    _library_with_a_pack_nothing_has_read(config)
    conn = library_db.connect(config.config_path)
    fresh = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    import_id = library_db.start_import(conn, import_mod.stages_to_json(fresh), None)
    conn.close()

    with TestClient(create_app(config)) as c:
        job = _wait(c.app.state.import_jobs)
        _wait(c.app.state.thumbnail_backfill_jobs)

    assert job.status == "succeeded", job.error
    conn = library_db.connect(config.config_path)
    row = library_db.latest_import(conn)
    conn.close()
    assert (row["id"], row["status"]) == (import_id, "finished")


def test_a_paused_import_stays_paused_at_startup(config):
    _library_with_a_pack_nothing_has_read(config)
    conn = library_db.connect(config.config_path)
    fresh = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    library_db.pause_import(conn, library_db.start_import(conn, import_mod.stages_to_json(fresh), None))
    conn.close()

    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        page = c.get("/admin/libraries").text
        assert c.app.state.import_jobs.current is None

    assert "Resume adding" in page and "paused (paused by an admin)" in page


def test_the_button_says_importing_while_an_import_runs(client, import_that_waits):
    """Not "Refresh library" - which a first import has never been, and which
    reads as an offer the disabled button is not making."""
    entered, release = import_that_waits
    _start_import(client)
    assert entered.wait(5)

    page = client.get("/admin/libraries").text

    assert "Adding…" in page and "Refresh library" not in page
    release.set()
    _wait(client.app.state.import_jobs)


# --- what the page draws (reported, after the first real import) ---


def _stage_line(page: str, title: str) -> str:
    """The <li> of one stage, from its class to the end of its line (the
    Prepare tab's line: its state, then its items or what waits),
    whitespace folded."""
    start = page.rindex('<li class="import-stage', 0, page.index(f"<strong>{title}</strong>"))
    head = page[start : page.index('class="pipeline-line"', start)]
    line = page[page.index('class="pipeline-line"', start) : page.index("</li>", start)]
    return " ".join((head + line.split("</summary>")[0].split("</div>")[0]).split())


def _state(line: str) -> str:
    """The line's state word: *Done.*, *Waiting.*..."""
    return line.split('<span class="pipeline-state">', 1)[1].split("</span>", 1)[0]


def _items(line: str) -> str:
    """What the line counts, or what waits, as text."""
    after = line.split('<span class="pipeline-items">', 1)[1]
    return " ".join(re.sub(r"<[^>]+>", " ", after).split())


def test_the_thumbnail_stage_turns_done_when_the_backfill_finishes(client, config):
    """Its word said "done" beside the orange line of a stage still going:
    the colour came from what the stage recorded - handed to the backfill -
    and the word from the backfill's own job."""
    _library_with_a_pack_nothing_has_read(config)
    _start_import(client)
    _wait(client.app.state.import_jobs)
    assert _wait(client.app.state.thumbnail_backfill_jobs).status == "succeeded"

    line = _stage_line(client.get("/admin/libraries").text, "Thumbnails")

    assert 'class="import-stage import-stage-done"' in line
    assert _state(line) == "Done."


def test_after_a_restart_the_thumbnail_stage_asks_the_library(config):
    """The backfill's job is gone from memory, so what is left to render
    says what the stage is."""
    _library_with_a_pack_nothing_has_read(config)
    import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED
    )

    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        waiting = _stage_line(c.get("/admin/libraries").text, "Thumbnails")
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "Dragon.stl").unlink()
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)
    with TestClient(create_app(config)) as c:
        r = c.get("/login")  # the admin exists now; /setup is spent
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(r.text)})
        nothing_left = _stage_line(c.get("/admin/libraries").text, "Thumbnails")

    assert 'import-stage-background"' in waiting and _state(waiting) == "Waiting."
    assert _items(waiting) == "1 model pending."
    assert 'import-stage-done"' in nothing_left and _state(nothing_left) == "Done."


def test_the_button_changes_with_the_import_without_a_reload(client, import_that_waits):
    """It sat above the polled part, and said "Adding…" until the page
    was loaded again."""
    entered, release = import_that_waits
    _start_import(client)
    assert entered.wait(5)
    while_running = client.get("/admin/libraries/status").text
    release.set()
    _wait(client.app.state.import_jobs)

    finished = client.get("/admin/libraries/status").text

    assert "Adding…" in while_running
    # A first reading ends in its review, whose answer is the button now.
    assert "Adding…" not in finished and ">Start Indexing</button>" in finished
    assert "Prepare and Run are" in finished


# --- the thumbnail stage, derived from what the library is owed ---

_TRIANGLE = (
    b"solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\n"
    b"endloop\nendfacet\nendsolid t\n"
)


def _pack(config, name, files):
    pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / name
    pack.mkdir(parents=True)
    for file_name, data in files.items():
        (pack / file_name).write_bytes(data)
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)


def _imported(config):
    """An import run to its end, with thumbnails handed to a slot that
    renders nothing - the state a restart leaves the stage in."""
    import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED
    )


def _thumbnails_line(client) -> str:
    return _stage_line(client.get("/admin/libraries").text, "Thumbnails")


def _stage_item(page: str, title: str) -> str:
    """The whole <li> of one stage: its bar, its lines and its button."""
    start = page.rindex('<li class="import-stage', 0, page.index(f"<strong>{title}</strong>"))
    return page[start : page.index("</li>", start)]


class _Counted:
    """The two counts over a whole library, each call recorded."""

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        debt, coverage = routes_admin_libraries.thumbnail_debt, library_db.content_index_coverage
        monkeypatch.setattr(routes_admin_libraries, "thumbnail_debt", self._recording("debt", debt))
        monkeypatch.setattr(library_db, "content_index_coverage", self._recording("coverage", coverage))

    def _recording(self, name, real):
        def recorded(*args, **kwargs):
            self.calls.append(name)
            return real(*args, **kwargs)

        return recorded


def _hold_the_import_slot(client):
    """A job in the import's slot that runs until released - a renaming,
    a forget, another library's import - so the page keeps polling."""
    release = threading.Event()
    client.app.state.import_jobs.start(
        "holding the slot", lambda cancel: release.wait(10) and "released", payload=ForLibrary(1, "stl_out")
    )
    return release


def test_the_status_poll_counts_a_library_once_while_it_keeps_polling(client, config, monkeypatch):
    """While anything ran in the import's slot, every 3-second poll
    counted the shown library's every model and every indexed file again
    - 365 ms at a library of 1.2 million files, a tenth of a core per
    open tab, for numbers that job does not change."""
    _pack(config, "Dragon", {"dragon.stl": _TRIANGLE})
    _imported(config)
    counted = _Counted(monkeypatch)
    release = _hold_the_import_slot(client)

    polls = [client.get("/admin/libraries/status", headers={"HX-Request": "true"}) for _ in range(5)]

    assert all('hx-trigger="every 3s"' in poll.text for poll in polls)
    assert counted.calls == ["debt", "coverage"]

    release.set()
    _wait(client.app.state.import_jobs)
    settled = client.get("/admin/libraries/status", headers={"HX-Request": "true"})

    # The render that stops the polling counts afresh, so what stays on
    # the page is exact.
    assert 'hx-trigger="every 3s"' not in settled.text
    assert counted.calls == ["debt", "coverage", "debt", "coverage"]


def test_a_count_is_made_again_once_it_is_thirty_seconds_old(client, config, monkeypatch):
    _pack(config, "Dragon", {"dragon.stl": _TRIANGLE})
    _imported(config)
    counted = _Counted(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(client.app.state.library_counts, "_clock", lambda: now[0])
    release = _hold_the_import_slot(client)

    client.get("/admin/libraries/status", headers={"HX-Request": "true"})
    now[0] += 29.9
    client.get("/admin/libraries/status", headers={"HX-Request": "true"})
    assert counted.calls == ["debt", "coverage"]
    now[0] += 0.2
    client.get("/admin/libraries/status", headers={"HX-Request": "true"})
    assert counted.calls == ["debt", "coverage"] * 2
    release.set()


def test_with_nothing_running_every_load_counts_afresh(client, config, monkeypatch):
    _pack(config, "Dragon", {"dragon.stl": _TRIANGLE})
    _imported(config)
    counted = _Counted(monkeypatch)

    client.get("/admin/libraries")
    client.get("/admin/libraries")

    assert counted.calls == ["debt", "coverage"] * 2


def test_a_model_whose_failure_is_recorded_is_not_owed(client, config):
    """One library carries thousands of files no renderer will ever
    draw. Counted as still to render, they kept the stage from ever
    reading done."""
    from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

    _pack(config, "Good", {"good.stl": _TRIANGLE})
    _pack(config, "Broken", {"broken.stl": b"this is not an STL at all"})
    _imported(config)
    generate_missing_thumbnails(config)

    page = client.get("/admin/libraries").text
    line = _stage_line(page, "Thumbnails")

    assert 'import-stage-done"' in line and _state(line) == "Done."
    assert "Start thumbnails" not in _stage_item(page, "Thumbnails")
    # Without the reason's mechanics.
    assert "1 model has no thumbnail: <a" in " ".join(page.split()) and "for a reason recorded" not in page
    # Its own library's failures, which it counted.
    assert 'href="/admin/thumbnails/skipped?library=1"' in page
    # A model is tried again once its file or the drawing changes, not on
    # every backfill, so the line no longer says so.
    assert "1 model has no thumbnail: <a" in " ".join(page.split()) and "see which, and why</a>.</p>" in page
    assert "Every backfill tries them again" not in page
    # The line stored at the hand-off was true while the backfill ran,
    # and said so beside "done" on one library.
    assert "Rendering in the background" not in _stage_item(page, "Thumbnails")


def test_a_model_with_no_renderer_is_never_owed(client, config):
    _pack(config, "Parametric", {"box.scad": b"cube(10);"})
    _imported(config)

    assert 'import-stage-done"' in _thumbnails_line(client)


def test_a_backfill_that_finished_before_more_packs_came_is_not_done_with_them(client, config):
    """The job in memory says succeeded; the library says what is owed."""
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _start_import(client)
    _wait(client.app.state.import_jobs)
    assert _wait(client.app.state.thumbnail_backfill_jobs).status == "succeeded"
    assert 'import-stage-done"' in _thumbnails_line(client)

    _pack(config, "Second", {"second.stl": _TRIANGLE})

    page = client.get("/admin/libraries").text
    line = _stage_line(page, "Thumbnails")
    assert 'import-stage-background"' in line and _items(line) == "1 model pending."
    assert "Start thumbnails" in _stage_item(page, "Thumbnails")


def test_start_thumbnails_starts_the_backfill_and_comes_back_to_the_import_page(client, config):
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    page = client.get("/admin/libraries").text
    assert "1 model pending" in page

    response = client.post(
        "/admin/libraries/1/thumbnails/start", data={"csrf_token": _csrf(page)}, follow_redirects=False
    )

    assert response.status_code == 303 and response.headers["location"] == "/admin/libraries?library=1"
    assert _wait(client.app.state.thumbnail_backfill_jobs).status == "succeeded"
    assert 'import-stage-done"' in _thumbnails_line(client)


def test_start_thumbnails_is_not_offered_while_the_backfill_renders_another_library(client, config, monkeypatch):
    """A library started waits its turn, and says so; a press arriving
    anyway is not refused - the backfill reaches the library in its turn."""
    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()

    def another_library(c, jobs, cancel):
        _rendering(jobs, 99, "Elsewhere")
        gate.wait(5)
        return "x"

    monkeypatch.setattr(routes_admin_jobs, "_run_thumbnail_backfill", another_library)
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    csrf = _csrf(client.get("/admin/libraries").text)
    client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": csrf}, follow_redirects=False)
    try:
        page = client.get("/admin/libraries").text
        second = client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": csrf}, follow_redirects=False)
    finally:
        gate.set()
        _wait(client.app.state.thumbnail_backfill_jobs)

    line = _stage_line(page, "Thumbnails")
    assert _state(line) == "Waiting."
    assert _items(line) == "1 model pending until the thumbnails of “Elsewhere” are done."
    assert "Start thumbnails" not in _stage_item(page, "Thumbnails")
    assert second.headers["location"] == "/admin/libraries?library=1"


def test_a_stopped_backfill_with_models_left_reads_stopped(client, config, monkeypatch):
    """Cancelled with no pause recorded - which only a Restart does now."""
    from omnichest3d.webui import routes_admin_jobs

    monkeypatch.setattr(
        routes_admin_jobs, "_run_thumbnail_backfill", lambda c, j, cancel: (cancel.wait(5), "stopped")[1]
    )
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": _csrf(client.get("/admin/libraries").text)})
    client.app.state.thumbnail_backfill_jobs.cancel()
    assert _wait(client.app.state.thumbnail_backfill_jobs).status == "cancelled"

    line = _thumbnails_line(client)

    assert 'import-stage-stopped"' in line and _state(line) == "Stopped." and _items(line) == "1 model pending."


def test_paused_thumbnails_read_paused_and_offer_start(client, config):
    """A library's thumbnails are paused on its own tab: its stage says
    so, and its Start thumbnails carries on."""
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    conn = library_db.connect(config.config_path)
    library_folders.hold_thumbnails(conn, library_folders.default_folder(conn, config), user_id=None)
    conn.close()

    page = client.get("/admin/libraries").text

    line = _stage_line(page, "Thumbnails")
    assert _state(line) == "Paused." and _items(line) == "1 model pending."
    assert "Start thumbnails" not in _stage_item(page, "Thumbnails")
    assert ">Start thumbnails</button>" in page and "Pause thumbnails" not in page


@pytest.mark.parametrize("libraries", [1, 2])
def test_the_thumbnails_count_is_its_own_librarys(config, tmp_path, monkeypatch, libraries):
    """The count was every library's together, and said so; the backfill
    renders one library at a time, so it is the library's own, with one
    library or several. Its numbers carry thousands separators."""
    from dataclasses import replace

    from omnichest3d.webui import routes_admin_jobs

    if libraries == 2:
        (tmp_path / "Models").mkdir()
        config = replace(config, other_library_paths=(tmp_path / "Models",))
    gate = threading.Event()

    def a_backfill_part_way(config, jobs, cancel):
        _rendering(jobs)
        progress = routes_admin_jobs._LiveThumbnailProgress(jobs)
        progress.scan_finished(711_071, 1)
        progress.unit_finished(31_638, 711_071, "elf.stl", 100, 0.1, True, "")
        gate.wait(5)
        return "x"

    monkeypatch.setattr(routes_admin_jobs, "_run_thumbnail_backfill", a_backfill_part_way)
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        csrf = _csrf(client.get("/admin/libraries").text)
        client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": csrf})
        try:
            # The library imported: with two, the first tab is the one
            # that needs the admin, Models, which has no import yet.
            item = _stage_item(client.get("/admin/libraries/status?library=1").text, "Thumbnails")
        finally:
            gate.set()
            _wait(client.app.state.thumbnail_backfill_jobs)

    assert "Items: 31,639/711,071" in " ".join(item.split())
    assert "every library" not in item


def test_the_thumbnails_line_says_the_time_left_and_when_it_will_finish(client, config, monkeypatch):
    """The time left, what it is based on, and the estimated completion. The instant goes out
    in UTC, and the browser writes it in its own time zone
    (tests/browser/test_import_page.py)."""
    from datetime import UTC, datetime

    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()

    def a_backfill_part_way(config, jobs, cancel):
        _rendering(jobs)
        progress = routes_admin_jobs._LiveThumbnailProgress(jobs, now=lambda: datetime(2026, 10, 12, 18, 0, tzinfo=UTC))
        ticks = iter([0.0])  # its start, then a model every 4 s since, read as often as asked
        progress._rate._clock = lambda: next(ticks, 31_639 * 4.0)
        progress.scan_finished(711_071, 4)
        progress.unit_finished(31_638, 711_071, "elf.stl", 100, 16.0, True, "")
        progress.unit_started(31_639, 711_071, "dwarf.stl", 100)
        gate.wait(5)
        return "x"

    monkeypatch.setattr(routes_admin_jobs, "_run_thumbnail_backfill", a_backfill_part_way)
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": _csrf(client.get("/admin/libraries").text)})
    try:
        item = " ".join(_stage_item(client.get("/admin/libraries/status").text, "Thumbnails").split())
    finally:
        gate.set()
        _wait(client.app.state.thumbnail_backfill_jobs)

    # 679,432 models at 4 s each is 31 days, 10 hours and 55 minutes:
    # after the bar.
    assert "Items: 31,639/711,071 " in item
    assert (
        '<span class="pipeline-after">31 days, 10 hours left based on the last 30 minutes of work. '
        "Estimated completion: "
        '<time datetime="2026-11-13T04:55:28+00:00" data-moment>2026-11-13 04:55 UTC</time></span>'
    ) in item
    assert '<span class="pipeline-state">Processing…</span>' in item


def test_the_count_is_not_asked_while_the_backfill_renders(client, config, monkeypatch):
    """The 3-second polls read the job's own progress; one count over the
    models per poll is exactly what the stage must not cost."""
    from omnichest3d.webui import routes_admin_libraries, routes_admin_jobs

    gate = threading.Event()
    monkeypatch.setattr(
        routes_admin_jobs, "_run_thumbnail_backfill", lambda c, j, cancel: (_rendering(j), gate.wait(5), "x")[2]
    )
    _pack(config, "First", {"first.stl": _TRIANGLE})
    _imported(config)
    client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": _csrf(client.get("/admin/libraries").text)})
    asked = []
    real = routes_admin_libraries.thumbnail_debt
    monkeypatch.setattr(routes_admin_libraries, "thumbnail_debt", lambda *a: asked.append(1) or real(*a))

    status = client.get("/admin/libraries/status").text

    assert asked == []
    assert _state(_stage_line(status, "Thumbnails")) == "Processing…"
    gate.set()
    _wait(client.app.state.thumbnail_backfill_jobs)


def test_a_stage_cut_off_under_a_paused_import_reads_paused_with_its_last_saved_counts(client, config):
    """The Pause route records paused at once; a server killed before the
    worker reached its boundary leaves the stage itself saying running.
    It used to read "running", in orange, beside an import that was not."""
    stages = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    stages[0] = import_mod.StageState("discover", status="done", total=9, completed=9)
    stages[1] = import_mod.StageState("index", status="running", total=9, completed=5, bytes_done=123)
    conn = library_db.connect(config.config_path)
    library = library_folders.default_folder(conn, config).id
    library_db.pause_import(conn, library_db.start_import(conn, import_mod.stages_to_json(stages), None, library))
    conn.close()

    page = client.get("/admin/libraries").text
    line = _stage_line(page, "Content index")

    assert 'import-stage-paused"' in line and _state(line) == "Paused."
    assert _items(line).startswith("Items: 5/9")
    assert "Resume adding" in page


# --- each stage draws the Prepare tab's line ---


def _log(page: str, title: str) -> list[str]:
    """The lines a stage's log holds, as its click opens them."""
    stage = _stage_item(page, title)
    found = re.search(r'<pre class="pipeline-log">(.*?)</pre>', stage, re.S)
    assert found, f"{title} has no log"
    return [line for line in found.group(1).splitlines() if line]


def test_a_stage_draws_processing_its_items_and_the_items_it_went_through(client, config, monkeypatch):
    """Every stage of a library's reading draws the Prepare tab's line,
    and a click opens the stage's lines; once it is done, an (i) holds
    what it said."""
    release, entered = threading.Event(), threading.Event()
    indexed, indexing_now = threading.Event(), threading.Event()
    real_discover, real_index = import_mod._discover, import_mod._index

    def discover(config, tracker, cancel, conn):
        tracker.count("discover", 0, 3)
        for n, name in enumerate(("Fantasy/Dragon", "Fantasy/Wyrm"), start=1):
            tracker.update("discover", current=f"Checking {name}")
            tracker.count("discover", n, 3)
        tracker.update("discover", current="Checking Robots/Mech")
        entered.set()
        release.wait(5)
        return real_discover(config, tracker, cancel, conn)

    def index(config, tracker, cancel, conn):
        indexing_now.set()
        indexed.wait(5)
        return real_index(config, tracker, cancel, conn)

    monkeypatch.setattr(import_mod, "_discover", discover)
    monkeypatch.setattr(import_mod, "_index", index)
    _library_with_a_pack_nothing_has_read(config)
    _start_import(client)
    try:
        assert entered.wait(5)
        discovering = client.get("/admin/libraries").text
        release.set()
        assert indexing_now.wait(5)
        indexing = client.get("/admin/libraries").text
    finally:
        release.set()
        indexed.set()
        _wait(client.app.state.import_jobs)

    line = _stage_line(discovering, "Discover and adopt packs")
    assert _state(line) == "Processing…" and _items(line).startswith("Items: 2/3 66%")
    stage = _stage_item(discovering, "Discover and adopt packs")
    assert '<details class="pipeline-lines" id="pipeline-log-stage-discover">' in stage
    # The items it went through, then the one in hand.
    assert _log(discovering, "Discover and adopt packs") == [
        "Checking Fantasy/Dragon",
        "Checking Fantasy/Wyrm",
        "Checking Robots/Mech",
    ]
    assert _state(_stage_line(discovering, "Content index")) == "Waiting."

    # Done: what it said behind its (i), and its log still there.
    done = _stage_item(indexing, "Discover and adopt packs")
    assert _state(_stage_line(indexing, "Discover and adopt packs")) == "Done."
    assert 'aria-describedby="pipeline-summary-stage-discover"' in done
    assert '<span class="help-text pipeline-summary" id="pipeline-summary-stage-discover" role="tooltip">' in done
    assert '<span class="help-para">Found ' in done
    assert _log(indexing, "Discover and adopt packs")[:2] == ["Checking Fantasy/Dragon", "Checking Fantasy/Wyrm"]


def test_after_a_restart_a_stage_has_its_summary_and_no_log(config, import_that_waits):
    """The log is held in memory, as a job's is; what the stage said is
    stored, and its (i) still holds it."""
    entered, _release = import_that_waits
    _library_with_a_pack_nothing_has_read(config)
    stages = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    stages[0] = import_mod.StageState("discover", status="done", total=1, completed=1, lines=("Found 1 pack.",))
    conn = library_db.connect(config.config_path)
    library = library_folders.default_folder(conn, config).id
    library_db.pause_import(conn, library_db.start_import(conn, import_mod.stages_to_json(stages), None, library))
    conn.close()

    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        page = c.get("/admin/libraries").text

    stage = _stage_item(page, "Discover and adopt packs")
    assert _state(_stage_line(page, "Discover and adopt packs")) == "Done."
    assert '<span class="help-para">Found 1 pack.</span>' in stage and "<details" not in stage


def test_a_failed_stage_says_failed_with_its_error_under_it(client, config):
    stages = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    stages[0] = import_mod.StageState("discover", status="done", total=9, completed=9)
    stages[1] = import_mod.StageState(
        "index", status="failed", total=9, completed=4, lines=("OSError: the share went away",)
    )
    conn = library_db.connect(config.config_path)
    library = library_folders.default_folder(conn, config).id
    started = library_db.start_import(conn, import_mod.stages_to_json(stages), None, library)
    library_db.save_import(conn, started, import_mod.stages_to_json(stages), status="failed")
    conn.close()

    page = client.get("/admin/libraries").text
    stage = " ".join(_stage_item(page, "Content index").split())

    assert _state(_stage_line(page, "Content index")) == "Failed."
    assert '<pre class="job-output job-error">OSError: the share went away</pre>' in stage
    assert "pipeline-summary" not in stage


def test_the_thumbnail_stage_s_summary_says_what_the_backfill_did_here(client, config):
    """Once the backfill has ended, the (i) gives the models it drew and
    those that got no thumbnail, linked to which and why; a click opens
    its log, with the time each model took."""
    _pack(config, "First", {"first.stl": _TRIANGLE, "broken.stl": b"this is not an STL at all"})
    _start_import(client)
    _wait(client.app.state.import_jobs)
    job = _wait(client.app.state.thumbnail_backfill_jobs)
    assert job.status == "succeeded"

    page = client.get("/admin/libraries").text
    stage = " ".join(_stage_item(page, "Thumbnails").split())

    assert _state(_stage_line(page, "Thumbnails")) == "Done."
    link = html.escape(
        "/admin/thumbnails/skipped?" + urlencode({"since": job.started_at, "until": job.finished_at, "library": 1})
    )
    assert (
        "<tr><th>Models read</th><td>2</td></tr><tr><th>Thumbnails drawn</th><td>1</td></tr>"
        f'<tr><th>No thumbnail</th><td><a href="{link}">1</a></td></tr><tr><th>Took</th>'
    ) in stage
    # Each model with the time it took.
    log = "\n".join(_log(page, "Thumbnails"))
    assert re.search(r"first\.stl \([^)]*\)\.\.\. rendered in \d\d:\d\d\.\d{3}", log), log
    # And under it, as before, every model of the library with none.
    assert 'href="/admin/thumbnails/skipped?library=1">see which, and why</a>' in stage


def test_a_stage_s_log_keeps_the_last_500_items_and_only_a_new_import_starts_it_afresh():
    tracker = import_mod.ImportTracker()
    stages = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    tracker.begin(1, stages, folder_id=1)
    tracker.start_stage("index")
    for n in range(502):
        tracker.update("index", current=f"Reading {n}")
        tracker.count("index", n + 1, 502)

    lines, written = tracker.log("index")

    assert written == 502 and len(lines) == 500
    assert (lines[0], lines[-1]) == ("Reading 2", "Reading 501")
    # The same import begun again - a review answered, or Resume - keeps it.
    tracker.expect(1)
    tracker.begin(1, stages, folder_id=1)
    assert tracker.log("index")[1] == 502
    tracker.expect(1)
    tracker.begin(2, stages, folder_id=1)
    assert tracker.log("index") == ((), 0)


# --- a library added before is refreshed ---


def _added(config, monkeypatch):
    """stl_out read once, straight through."""
    _library_with_a_pack_nothing_has_read(config)
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
    summary = import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=1
    )
    assert summary.startswith("Library added: 1 pack with 1 model.")


def test_a_refresh_says_refreshing_wherever_an_adding_says_adding(client, config, monkeypatch):
    """Refresh library, Refreshing…, Resume refreshing; What is running says
    "Refreshing “stl_out”", and the tab "Refreshed"."""
    _added(config, monkeypatch)
    page = client.get("/admin/libraries").text
    assert 'class="secondary">Refresh library</button>' in page and "Add library" not in page
    assert re.search(r"Added <time", page)
    release, entered = threading.Event(), threading.Event()

    def slow_discover(config, tracker, cancel, conn):
        entered.set()
        while not release.is_set() and not cancel.is_set():
            time.sleep(0.01)
        return []

    monkeypatch.setattr(import_mod, "_discover", slow_discover)
    _start_import(client)
    assert entered.wait(5)
    try:
        assert isinstance(client.app.state.import_jobs.current.payload, Refreshing)
        running = client.get("/admin/libraries").text
        assert "Refreshing…" in running and "Adding…" not in running
        assert "Refreshing: discover and adopt packs" in running
        assert "Refreshing “stl_out”" in client.get("/activity/panel").text
        second = _start_import(client)
        assert said_by(second) == {"busy": "import"}
        assert (
            "A library is being refreshed: wait for it to finish, or press Pause on its panel, on the “stl_out” tab."
            in html.unescape(visit(client, "/admin/libraries", busy="import").text)
        )
        client.post("/admin/jobs/import/cancel", data={"csrf_token": _csrf(running)})
    finally:
        release.set()
    _wait(client.app.state.import_jobs)

    paused = client.get("/admin/libraries").text
    assert "Resume refreshing" in paused and "Resume adding" not in paused
    panel = " ".join(client.get("/activity/panel").text.split())
    assert "<span>Refreshing “stl_out” is paused <span" in panel
    assert "Refreshing paused. Resume carries on from where it stopped." in panel


def test_a_refreshed_library_s_tab_says_when(client, config, monkeypatch):
    _added(config, monkeypatch)
    import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=1
    )

    page = client.get("/admin/libraries").text

    assert "Refreshed <time" in page and "Added <time" not in page


def test_the_print_files_stage_is_drawn_only_for_a_library_in_the_print_archive(config, monkeypatch, tmp_path):
    """Every library is while OMNICHEST_PRINT_ARCHIVE_PATHS is unset; one the
    paths set leave out reads no print file, and its tab draws no such stage."""
    import dataclasses

    _library_with_a_pack_nothing_has_read(config)
    conn = library_db.connect(config.config_path)
    fresh = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    library_db.pause_import(conn, library_db.start_import(conn, import_mod.stages_to_json(fresh), None))
    conn.close()

    for paths, drawn in (((), True), ((tmp_path / "Prints",), False)):
        with TestClient(create_app(dataclasses.replace(config, print_archive_paths=paths))) as c:
            _login_as_admin(c)
            login = c.get("/login").text
            c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(login)})
            page = c.get("/admin/libraries").text
        assert ("Print files" in page) is drawn, paths
        assert "Clean-up checks" in page and "Corrupted files" in page
