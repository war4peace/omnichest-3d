"""The progress control: one snapshot of what is running, read by every page's
top bar, the admin's panel and the helper's `GET /api/helper/v1/activity`.

The snapshot tests set a slot's job by hand - a JobState is what a slot
holds, and setting it is how a reader sees a job without one running for
real. The route tests do the same on a real app."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_search import _extract_csrf, _login
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.library_import import IMPORT_ACTION, ImportTracker
from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult
from omnichest3d.webui import activity, admin_common, pairing
from omnichest3d.webui.activity import KINDS, Activity, Finished, LibraryGlance, Paused, snapshot
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.job_payloads import ForLibrary, LibraryThumbnails, ThumbnailPasses
from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner, ProgressSnapshot, finishes_at
from omnichest3d.webui.routes_admin_jobs import _backfill_summary

WEBUI = Path(__file__).resolve().parents[2] / "omnichest3d" / "webui"
API = "/api/helper/v1"
STARTED = "2026-11-02T10:00:00+00:00"


def _job(action, status="running", total=None, completed=0, **fields):
    progress = ProgressSnapshot(log_lines=(), total=total, completed=completed) if total is not None else None
    return JobState(
        action=action, status=status, started_at=fields.pop("started_at", STARTED), progress=progress, **fields
    )


def _state(**jobs):
    """An app state with a runner per slot; `jobs` by the state's attribute name."""
    state = SimpleNamespace(import_tracker=ImportTracker())
    for _slot, attribute in activity.SLOTS:
        runner = PipelineJobRunner()
        runner.current = jobs.get(attribute)
        setattr(state, attribute, runner)
    return state


# --- the snapshot ----------------------------------------------------------


def test_nothing_running_is_a_quiet_control():
    now = snapshot(_state())
    assert now == Activity()
    assert now.poll == 30 and now.dot is None and now.shown == () and now.more == 0


@pytest.mark.parametrize("action", sorted(KINDS))
def test_every_kind_of_job_is_named_in_words_with_its_library(action):
    payload = ForLibrary(7, "Models")
    slot = (
        "import"
        if action
        not in (
            "precheck",
            "run",
            "tidy",
            "thumbnail_backfill",
            "print_archive_scan",
            "print_archive_update",
        )
        else None
    )
    attribute = (
        "import_jobs"
        if slot
        else {
            "precheck": "pipeline_jobs",
            "run": "pipeline_jobs",
            "tidy": "pipeline_jobs",
            "thumbnail_backfill": "thumbnail_backfill_jobs",
            "print_archive_scan": "print_archive_jobs",
            "print_archive_update": "print_archive_jobs",
        }[action]
    )
    job = _job(action, total=200, completed=50, payload=payload)
    state = _state(**{attribute: job})
    if action == IMPORT_ACTION:
        state.import_tracker.expect(7)
    [task] = snapshot(state).tasks
    kind = KINDS[action]
    assert task.words.startswith(kind.words)
    if kind.where:
        assert "Models" in task.words and task.label == f"{kind.label} · Models"
    assert task.plain == kind.plain and "Models" not in task.plain
    # Each job's page is an admin's, but the print archive's two, which
    # are on the Prints page.
    pages = {"print_archive_scan": "/prints", "print_archive_update": "/prints"}
    assert "{" not in task.page and task.page.startswith(pages.get(action, "/admin/"))
    if action != IMPORT_ACTION:
        assert task.percent == "25%" and task.numbers.startswith("50 of 200")


def test_a_job_the_table_does_not_name_is_shown_by_its_slot():
    [task] = snapshot(_state(import_jobs=_job("something_new", total=10, completed=1))).tasks
    assert task.words == "A job in the import slot" and task.percent == "10%"


def test_each_pipeline_job_links_to_its_tab_of_the_import_page():
    """The Import page's two tabs: What is running opens the one that
    shows the job."""
    pages = {action: KINDS[action].page for action in ("precheck", "run", "tidy")}

    assert pages == {"precheck": "/admin/import/prepare", "run": "/admin/import/run", "tidy": "/admin/import/run"}


def test_every_action_a_route_starts_is_named_in_the_table():
    """A new job is one more row here, or the control would call it by its
    slot. A clean-up step's jobs are its declaration's, started by the
    frame (webui/cleanup_frame.py)."""
    source = "\n".join(path.read_text() for path in WEBUI.glob("*.py"))
    started = set(re.findall(r'\.start\(\s*"([a-z_]+)"', source))
    from omnichest3d.webui import print_archive_panel

    started |= {
        getattr(print_archive_panel, name)
        for name in re.findall(r"\.start\(\s*print_archive_panel\.([A-Z_]+)", source)
    }
    started |= set(re.findall(r'action="([a-z_]+)",\s*slot=', source))
    constants = set(re.findall(r"action=([A-Z_]+_ACTION)\b", source))
    for pair in re.findall(r"action=([A-Z_]+_ACTION) if looking else ([A-Z_]+_ACTION)", source):
        constants |= set(pair)
    import omnichest3d.webui.routes_admin_libraries as routes
    from omnichest3d.webui import cleanup

    started |= {getattr(routes, name) for name in constants}
    started |= {"precheck", "run"}  # routes_admin_jobs passes `action=action`
    started |= {action for step in cleanup.STEPS for action, _words in step.jobs()}
    assert started, "found no job starts"
    assert started <= set(KINDS), f"not in the table: {sorted(started - set(KINDS))}"


def test_a_total_not_known_yet_is_an_ellipsis_and_a_share_is_never_100_before_the_end():
    [counting] = snapshot(_state(print_archive_jobs=_job("print_archive_scan"))).tasks
    assert counting.percent == "…" and counting.share is None and counting.numbers is None
    [almost] = snapshot(_state(print_archive_jobs=_job("print_archive_scan", total=1000, completed=999))).tasks
    assert almost.percent == "99%"
    [done] = snapshot(_state(print_archive_jobs=_job("print_archive_scan", total=1000, completed=1000))).tasks
    assert done.percent == "100%"


def test_tasks_are_in_the_order_they_started_and_three_are_shown():
    state = _state(
        import_jobs=_job("junk_looking", total=10, started_at="2026-11-02T10:03:00+00:00"),
        thumbnail_backfill_jobs=_job("thumbnail_backfill", total=10, started_at="2026-11-02T10:01:00+00:00"),
        print_archive_jobs=_job("print_archive_scan", total=10, started_at="2026-11-02T10:02:00+00:00"),
        database_jobs=_job("database_copy", total=10, started_at="2026-11-02T10:04:00+00:00"),
    )
    now = snapshot(state)
    assert [one.kind for one in now.tasks] == [
        "thumbnail_backfill", "print_archive_scan", "junk_looking", "database_copy"
    ]
    assert len(now.shown) == 3 and now.more == 1 and now.poll == 3


def test_time_left_is_the_jobs_own_figure_where_it_gives_one():
    job = _job("thumbnail_backfill", total=100, completed=10)
    job = JobState(
        **{
            **job.__dict__,
            "progress": ProgressSnapshot(
                log_lines=(), total=100, completed=10, finishes_at=finishes_at(2 * 3600 + 630)
            ),
        }
    )
    [task] = snapshot(_state(thumbnail_backfill_jobs=job)).tasks
    assert task.time_left == "2 hours, 10 minutes"


def test_time_left_is_its_pace_once_it_has_counted_for_a_minute():
    runner = PipelineJobRunner()
    runner.start("print_archive_scan", lambda cancel: (cancel.wait(5), "done")[1])
    try:
        runner.update_progress(ProgressSnapshot(log_lines=(), total=1000, completed=100))
        began = runner.current.counting[0]
        runner.update_progress(ProgressSnapshot(log_lines=(), total=1000, completed=400))
        job = runner.current
        assert job.seconds_left(now=began + 30) is None  # under a minute: a guess
        assert job.seconds_left(now=began + 120) == pytest.approx(120 / 300 * 600)
        # A second phase, a new total: it counts again from there.
        runner.update_progress(ProgressSnapshot(log_lines=(), total=50, completed=0))
        assert runner.current.counting[1:] == (0, 50)
    finally:
        runner.cancel()


def test_an_import_reads_its_running_stage():
    tracker = ImportTracker()
    tracker.begin(1, [import_mod.StageState(key) for key, _ in import_mod.STAGES], folder_id=2)
    tracker.start_stage("index")
    tracker.count("index", 40, 160)
    state = _state(import_jobs=_job(IMPORT_ACTION))
    state.import_tracker = tracker
    [task] = snapshot(state).tasks
    assert task.words == "Adding: content index" or task.words.startswith("Adding")
    assert (task.done, task.total, task.percent) == (40, 160, "25%")
    assert task.unit == "packs"


@pytest.mark.parametrize(
    ("key", "unit"), [("prints", "print files"), ("checks", "checks"), ("corrupted", "models")]
)
def test_an_import_s_last_stages_count_what_they_read(key, unit):
    """Not packs: the print files, the clean-up checks and the models. It
    said *2 of 8 packs* in the Clean-up checks."""
    tracker = ImportTracker()
    tracker.begin(1, [import_mod.StageState(key) for key, _ in import_mod.STAGES], folder_id=2)
    tracker.start_stage(key)
    tracker.count(key, 2, 8)
    state = _state(import_jobs=_job(IMPORT_ACTION))
    state.import_tracker = tracker

    [task] = snapshot(state).tasks

    assert task.unit == unit


def test_a_finished_thumbnail_backfill_is_quoted_a_line_per_library():
    """The backfill reports library by library, and the first library's
    four lines - stl_lib's 24 models that give no picture - were all the
    panel quoted of a night on Models. Now its first line and a line per
    library, linking to the first library's tab, whose Thumbnails stage
    holds what it did there."""
    dev = ThumbnailBackfillResult(processed_models=24, skipped_by_reason={"no_preview": 23, "unreadable": 1})
    models = ThumbnailBackfillResult(processed_models=6842, rendered_count=527, skipped_by_reason={"no_preview": 5421})
    done = ThumbnailPasses(
        (
            LibraryThumbnails("stl_lib", dev, 3.0, False, folder_id=2),
            LibraryThumbnails("Models", models, 8100.0, False, folder_id=1),
        )
    )
    summary = _backfill_summary(done, threading.Event())
    job = _job(
        "thumbnail_backfill",
        status="succeeded",
        summary=summary,
        payload=done,
        finished_at="2026-11-12T22:59:49+00:00",
    )
    [finished] = snapshot(_state(thumbnail_backfill_jobs=job)).finished
    assert finished.lines == (
        "Finished drawing thumbnails.",
        "stl_lib: rendered 0 thumbnails across 24 models. Took 3s, 0.1s per model.",
        "Models: rendered 527 thumbnails across 6,842 models. Took 2h 15m, 1.2s per model.",
    )
    # The first library's tab, whose Thumbnails stage's (i) holds its pass.
    assert finished.page == "/admin/libraries?library=2"
    # The report itself is as it was: each library's lines, then its skips.
    assert summary.splitlines()[1:3] == ["stl_lib: rendered 0 thumbnails across 24 models.", "Took 3s, 0.1s per model."]
    assert "Models: rendered 527 thumbnails across 6,842 models.\nTook 2h 15m, 1.2s per model." in summary


def test_a_paused_backfill_that_drew_nothing_is_quoted_its_first_line():
    paused = threading.Event()
    paused.set()
    done = ThumbnailPasses()
    job = _job("thumbnail_backfill", status="cancelled", summary=_backfill_summary(done, paused), payload=done)
    [finished] = snapshot(_state(thumbnail_backfill_jobs=job)).finished
    assert finished.outcome == "stopped"
    assert finished.lines == (
        "Paused drawing thumbnails. To continue, press Start thumbnails on a library's tab.",
    )


def test_a_finished_job_says_how_it_ended_and_quotes_its_first_lines():
    state = _state(
        import_jobs=_job(
            "junk_removing",
            status="succeeded",
            summary="Nothing was removed.\n\nGone already: 356.\nC\nD\nE",
            finished_at="2026-11-02T06:19:00+00:00",
            payload=ForLibrary(2, "Models"),
        ),
        pipeline_jobs=_job(
            "precheck", status="succeeded", summary="<h2>Report</h2>", finished_at="2026-11-02T05:00:00+00:00"
        ),
        print_archive_jobs=_job(
            "print_archive_scan", status="failed", error="The share is gone.", finished_at="2026-11-02T07:00:00+00:00"
        ),
        database_jobs=_job(
            "database_copy", status="cancelled", summary="Stopped.", finished_at="2026-11-02T04:00:00+00:00"
        ),
    )
    now = snapshot(state)
    assert [(one.kind, one.outcome) for one in now.finished] == [
        ("print_archive_scan", "failed"),
        ("junk_removing", "finished"),
        ("precheck", "finished"),
        ("database_copy", "stopped"),
    ]
    junk = now.finished[1]
    assert junk.words == "Removing junk from “Models”" and junk.page == "/admin/libraries/2/cleanup?step=junk"
    assert junk.lines == ("Nothing was removed.", "Gone already: 356.", "C", "D")
    assert now.finished[2].lines == ()  # a report drawn as a page is on its page
    assert now.finished[0].lines == ("The share is gone.",)


def test_the_dot_is_red_for_a_failure_orange_for_a_pause_and_nothing_for_a_finish():
    failed = Finished("print-archive", "print_archive_scan", "x", "failed", None, (), "/")
    done = Finished("database", "database_copy", "x", "finished", None, (), "/")
    paused = Paused("thumbnail_backfill", "x", "Models", 2, None, "/")
    assert Activity(finished=(done,)).dot is None
    assert Activity(paused=(paused,), finished=(done,)).dot == "paused"
    assert Activity(paused=(paused,), finished=(failed,)).dot == "failed"


# --- the tray's words ------------------------------
#
# The server writes every word the helper's tray shows, as it writes the
# printers' lines, so a wording change needs no new helper build.


def test_a_tasks_tray_line_is_its_words_and_its_percentage():
    [task] = snapshot(
        _state(import_jobs=_job("junk_looking", total=200, completed=50, payload=ForLibrary(2, "Models")))
    ).tasks
    assert task.tray_line == "Checking for junk in “Models”: 25%"
    assert task.glance == "Junk · Models 25%"
    assert task.tray_details == ("50 of 200",)


def test_a_task_that_has_not_counted_yet_has_no_percentage_in_the_tray():
    [task] = snapshot(_state(print_archive_jobs=_job("print_archive_scan"))).tasks
    assert task.tray_line == "Reading the print archive"
    assert task.glance == "Print archive"
    assert task.tray_details == (activity.COUNTING,)
    assert task.plain_line == "The print archive being read"


def test_a_tasks_time_left_says_what_pace_it_is():
    job = _job("thumbnail_backfill", total=100, completed=10, payload=ForLibrary(2, "Models"))
    job = JobState(
        **{
            **job.__dict__,
            "progress": ProgressSnapshot(
                log_lines=(), total=100, completed=10, finishes_at=finishes_at(2 * 3600 + 630)
            ),
        }
    )
    [task] = snapshot(_state(thumbnail_backfill_jobs=job)).tasks
    assert task.tray_details == (
        "10 of 100 models",
        "2 hours, 10 minutes left based on the last 30 minutes of work",
    )
    assert task.glance == "Thumbnails · Models 10%"


def test_a_task_younger_than_half_an_hour_says_its_time_left_alone():
    """*Based on the last 30 minutes of work* makes no sense of a job
    that began minutes ago."""
    from datetime import UTC, datetime, timedelta

    began = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    job = _job("thumbnail_backfill", total=100, completed=10, payload=ForLibrary(2, "Models"), started_at=began)
    job = JobState(
        **{
            **job.__dict__,
            "progress": ProgressSnapshot(
                log_lines=(), total=100, completed=10, finishes_at=finishes_at(2 * 3600 + 630)
            ),
        }
    )
    [task] = snapshot(_state(thumbnail_backfill_jobs=job)).tasks
    assert task.tray_details == ("10 of 100 models", "2 hours, 10 minutes left")


def _stopped(job: JobState) -> JobState:
    job.cancel.set()
    return job


def test_a_task_stopping_says_so_in_the_tray_and_gives_no_time_left():
    job = _stopped(_job("thumbnail_backfill", total=100, completed=10, payload=ForLibrary(2, "Models")))
    job = JobState(
        **{
            **job.__dict__,
            "progress": ProgressSnapshot(log_lines=(), total=100, completed=10, finishes_at=finishes_at(3600)),
        }
    )
    [pausing] = snapshot(_state(thumbnail_backfill_jobs=job)).tasks
    assert pausing.tray_details == ("10 of 100 models", "Pausing after the current one")
    stopping = _stopped(_job("print_archive_scan", total=10, completed=1))
    [task] = snapshot(_state(print_archive_jobs=stopping)).tasks
    assert task.tray_details == ("1 of 10", "Stopping after the current one")


def test_a_finished_jobs_tray_line_says_how_it_ended():
    state = _state(
        print_archive_jobs=_job(
            "print_archive_scan", status="failed", error="The share is gone.", finished_at="2026-11-02T07:00:00+00:00"
        ),
        import_jobs=_job(
            "junk_removing",
            status="cancelled",
            summary="Stopped.",
            finished_at="2026-11-02T06:00:00+00:00",
            payload=ForLibrary(2, "Models"),
        ),
    )
    failed, stopped = snapshot(state).finished
    assert failed.tray_line == "Reading the print archive failed"
    assert stopped.tray_line == "Removing junk from “Models” stopped"
    told = activity.as_json(snapshot(state), admin=True)["finished"]
    assert [(one["line"], one["page"], one["lines"]) for one in told] == [
        ("Reading the print archive failed", "/prints", ["The share is gone."]),
        ("Removing junk from “Models” stopped", "/admin/libraries/2/cleanup?step=junk", ["Stopped."]),
    ]


def test_a_viewers_key_reads_no_finished_job_and_no_page():
    state = _state(
        import_jobs=_job("junk_looking", total=10, completed=5, payload=ForLibrary(2, "Models")),
        print_archive_jobs=_job("print_archive_scan", status="failed", error="x"),
    )
    told = activity.as_json(snapshot(state), admin=False)
    assert told["finished"] == [] and told["paused"] == []
    assert told["tasks"] == [
        {
            "kind": "junk_looking",
            "words": "a library being checked",
            "share": 0.5,
            "line": "A library being checked: 50%",
            "glance": "A library being checked: 50%",
        }
    ]


# --- the libraries' glance ------------------------------------------------


@pytest.fixture
def config(tmp_path):
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


def _library_with_import(config, status="finished", held=False):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    (Path(config.stl_out_path)).mkdir(parents=True, exist_ok=True)
    library_folders.sync(conn, config)
    library = library_folders.folders(conn)[0]
    conn.execute(
        "INSERT INTO library_imports (started_at, status, stages, folder_id) VALUES (?, ?, '[]', ?)",
        ("2026-11-01T10:00:00+00:00", status, library.id),
    )
    conn.commit()
    if held:
        library_folders.hold_thumbnails(conn, library, user_id=None)
    conn.close()
    return library


def test_the_glance_finds_a_paused_import_and_paused_thumbnails(config):
    library = _library_with_import(config, status="paused", held=True)
    glance = LibraryGlance(config.config_path)
    paused = glance.read().paused
    assert [(one.kind, one.folder_id) for one in paused] == [
        (IMPORT_ACTION, library.id),
        ("thumbnail_backfill", library.id),
    ]
    assert paused[0].resume_url == "/admin/libraries"
    assert paused[1].resume_url == f"/admin/libraries/{library.id}/thumbnails/start"
    assert glance.read().labels == {library.id: library.label}


def test_the_glance_reads_the_database_at_most_every_thirty_seconds_or_when_told(config, monkeypatch):
    _library_with_import(config)
    clock = [100.0]
    glance = LibraryGlance(config.config_path, clock=lambda: clock[0])
    reads = []
    real = activity._glance
    monkeypatch.setattr(activity, "_glance", lambda conn: reads.append(1) or real(conn))
    glance.read()
    clock[0] += 29
    glance.read()
    assert len(reads) == 1
    glance.forget()
    glance.read()
    clock[0] += 31
    glance.read()
    assert len(reads) == 3


def test_a_librarys_thumbnails_being_drawn_are_not_listed_paused(config):
    library = _library_with_import(config, held=True)
    state = _state(
        thumbnail_backfill_jobs=_job(
            "thumbnail_backfill", total=10, payload=ForLibrary(library.id, library.label)
        )
    )
    state.library_glance = LibraryGlance(config.config_path)
    assert snapshot(state).paused == ()


# --- the routes -------------------------------------------------------------


@pytest.fixture
def app(config):
    return create_app(config)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _viewer(client, config, name="kid"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.clear()
    page = client.get("/login").text
    client.post(
        "/login",
        data={"display_name": name, "password": "viewerpass123", "csrf_token": _extract_csrf(page)},
        follow_redirects=False,
    )
    return user_id


def _control(html: str) -> str:
    match = re.search(r'<div id="activity".*?</div>', html, re.S)
    assert match, "no progress control on the page"
    return match.group(0)


def _running_junk(app):
    app.state.import_jobs.current = _job(
        "junk_looking", total=11231, completed=6812, payload=ForLibrary(2, "Models")
    )


def test_every_page_draws_the_control_and_it_asks_again_by_itself(client, app):
    _login(client)
    idle = _control(client.get("/packs").text)
    assert 'hx-get="/activity"' in idle and "every 30s" in idle
    # A white tick at rest, where it said "0 running".
    assert '<span class="activity-idle" title="Nothing is running">&#10003;</span>' in idle
    _running_junk(app)
    bar = _control(client.get("/account").text)
    assert "every 3s" in bar and ">60%" in bar.replace("\n", "").replace(" ", "")
    assert "Checking for junk in “Models”" in bar and "6,812 of 11,231" in bar
    assert _control(client.get("/activity").text) == bar


def test_a_viewers_bar_says_only_what_is_happening(client, app, config):
    _login(client)
    _viewer(client, config)
    idle = _control(client.get("/packs").text)
    assert "activity-idle" not in idle and "activity-gauge" not in idle
    _running_junk(app)
    app.state.print_archive_jobs.current = _job("print_archive_scan", status="failed", error="x")
    bar = _control(client.get("/activity").text)
    assert "A library being checked" in bar and "60%" in bar
    for admin_word in ("Models", "6,812", "11,231", "/admin", "Junk", "junk", "left", "activity-dot", "<button"):
        assert admin_word not in bar, admin_word
    assert client.get("/activity/panel").status_code == 403


def test_the_panel_lists_running_paused_and_finished_with_their_buttons(client, app, config):
    library = _library_with_import(config, status="paused", held=True)
    _login(client)
    _running_junk(app)
    app.state.print_archive_jobs.current = _job(
        "print_archive_scan", status="failed", error="The share is gone.", finished_at="2026-11-02T07:00:00+00:00"
    )
    panel = client.get("/activity/panel").text
    assert "Checking for junk in “Models”" in panel and 'action="/admin/jobs/import/cancel"' in panel
    assert f"Adding “{library.label}” is paused" in panel and f"Thumbnails in “{library.label}” are paused" in panel
    assert f'action="/admin/libraries/{library.id}/thumbnails/start"' in panel
    assert re.search(r'name="folder_id" value="%d"' % library.id, panel)
    assert "Reading the print archive" in panel and "The share is gone." in panel
    assert panel.count('name="back" value="/activity/panel"') == 3
    assert "activity-dot is-failed" in _control(client.get("/activity").text)


def test_stop_from_the_panel_leaves_the_admin_where_they_were(client, app):
    _login(client)
    _running_junk(app)
    token = _extract_csrf(client.get("/activity/panel").text)
    response = client.post(
        "/admin/jobs/import/cancel", data={"csrf_token": token, "back": "/activity/panel"}, follow_redirects=False
    )
    assert response.status_code == 303 and response.headers["location"] == "/activity/panel"
    assert app.state.import_jobs.current.cancel_requested
    assert "Stopping…" in client.get("/activity/panel").text


#: What htmx's XMLHttpRequest sends as it follows a press's redirect.
_FOLLOWED = {"HX-Request": "true", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "empty"}


def _busy_line(panel: str) -> str | None:
    match = re.search(r'<p class="activity-busy">(.*?)</p>', panel, re.S)
    return " ".join(match.group(1).split()) if match else None


def test_a_press_refused_in_the_panel_says_why_in_the_panel(client, app, config):
    """The panel's forms post through htmx, whose XMLHttpRequest follows
    the 303 itself with `Sec-Fetch-Mode: cors`, and no page load
    follows: the panel takes the sentence from that request, once,
    worded for the panel, where the job's Stop is on its own row."""
    library = _library_with_import(config, status="paused")
    _login(client)
    app.state.pipeline_jobs.current = _job("precheck")
    token = _extract_csrf(client.get("/activity/panel").text)

    pressed = client.post(
        "/admin/libraries",
        data={"csrf_token": token, "folder_id": str(library.id), "back": "/activity/panel"},
        headers=_FOLLOWED,
        follow_redirects=False,
    )
    assert pressed.status_code == 303 and pressed.headers["location"] == "/activity/panel"
    followed = client.get("/activity/panel", headers=_FOLLOWED)

    assert _busy_line(followed.text) == (
        "Preparing the downloads is already running. Wait for it to finish, or press Stop on its row below."
    )
    assert "Max-Age=0" in followed.headers["set-cookie"]
    # Once: the redraw 3 seconds on does not say it again (base.html keeps
    # the one shown).
    assert _busy_line(client.get("/activity/panel", headers=_FOLLOWED).text) is None


def test_a_press_refused_in_the_panel_by_the_imports_slot_names_its_row(client, app, config):
    library = _library_with_import(config, status="paused")
    _login(client)
    _running_junk(app)
    token = _extract_csrf(client.get("/activity/panel").text)

    client.post(
        "/admin/libraries",
        data={"csrf_token": token, "folder_id": str(library.id), "back": "/activity/panel"},
        headers=_FOLLOWED,
        follow_redirects=False,
    )
    said = _busy_line(client.get("/activity/panel", headers=_FOLLOWED).text)

    what = admin_common.IMPORT_SLOT_BUSY["junk_looking"]
    assert said == f"{what}: wait for it to finish, or press Stop on its row below."


def test_a_page_still_takes_a_press_refused_on_it_only_when_it_loads(client, app, config):
    """The rule the panel is the exception to: the Libraries page's own form
    lands on a page load, and a fetch of that page takes nothing."""
    library = _library_with_import(config, status="paused")
    _login(client)
    app.state.pipeline_jobs.current = _job("precheck")
    token = _extract_csrf(client.get("/activity/panel").text)
    pressed = client.post(
        "/admin/libraries", data={"csrf_token": token, "folder_id": str(library.id)}, follow_redirects=False
    )

    said = "Preparing the downloads is already running. Wait for it to finish, or press Stop on its panel below."
    assert said not in client.get(pressed.headers["location"], headers=_FOLLOWED).text
    assert said in client.get(pressed.headers["location"], headers={"Sec-Fetch-Mode": "navigate"}).text


def test_pause_and_resume_of_a_librarys_thumbnails_from_the_panel(client, app, config):
    library = _library_with_import(config)
    _login(client)
    token = _extract_csrf(client.get("/packs").text)
    held = client.post(
        f"/admin/libraries/{library.id}/thumbnails/hold",
        data={"csrf_token": token, "back": "/activity/panel"},
        follow_redirects=False,
    )
    assert held.headers["location"] == "/activity/panel"
    assert f"Thumbnails in “{library.label}” are paused" in client.get("/activity/panel").text
    assert "activity-dot is-paused" in _control(client.get("/activity").text)
    resumed = client.post(
        f"/admin/libraries/{library.id}/thumbnails/start",
        data={"csrf_token": token, "back": "/activity/panel"},
        follow_redirects=False,
    )
    assert resumed.headers["location"] == "/activity/panel"
    assert "are paused" not in client.get("/activity/panel").text


def test_a_librarys_pause_shows_on_its_card_while_the_models_in_hand_finish(client, app, config):
    """Pause pressed on the card, the count stood still, and the card
    still said Running, with its Pause and *2 days, 21 hours left at
    this pace*. A library's Pause stops its pass, not the job, and the
    card read only the job's."""
    from omnichest3d.webui.job_payloads import ThumbnailPass

    library = _library_with_import(config)
    job = _job("thumbnail_backfill", total=422_862, completed=55_299, payload=ThumbnailPass(library.id, library.label))
    app.state.thumbnail_backfill_jobs.current = JobState(
        **{
            **job.__dict__,
            "progress": ProgressSnapshot(
                log_lines=(), total=422_862, completed=55_299, finishes_at=finishes_at(2 * 86400 + 21 * 3600)
            ),
        }
    )
    _login(client)
    hold = f'action="/admin/libraries/{library.id}/thumbnails/hold"'
    before = client.get("/activity/panel").text
    assert hold in before and "left based on the last 30 minutes of work" in before and "Pausing" not in before

    token = _extract_csrf(client.get("/packs").text)
    client.post(
        f"/admin/libraries/{library.id}/thumbnails/hold",
        data={"csrf_token": token, "back": "/activity/panel"},
        follow_redirects=False,
    )

    panel = client.get("/activity/panel").text
    assert "Pausing…" in panel and hold not in panel
    # Its numbers and bar are every job's line's.
    assert "Models: 55,299/422,862 " in panel and '<span class="items-bar-fill" style="width: 13%">' in panel
    assert "left based on the last 30 minutes of work" not in panel
    bar = _control(client.get("/activity").text)
    assert "Pausing after the current one" in bar and "left based on the last 30 minutes of work" not in bar


def test_a_task_that_has_counted_nothing_yet_says_so_and_a_database_copy_counts_nothing(client):
    """The panel says *Items: counting…* as a job's page does, and of a
    copy of the database, which counts nothing, its words alone, where it
    said *Counting what there is to do*."""
    _login(client)
    state = client.app.state
    state.print_archive_jobs.current = _job("print_archive_scan", total=None, completed=0)
    panel = " ".join(client.get("/activity/panel").text.split())
    assert "Reading the print archive" in panel and "Items: counting…" in panel
    state.print_archive_jobs.current = None
    state.database_jobs.current = _job("database_copy", total=None, completed=0)
    panel = " ".join(client.get("/activity/panel").text.split())
    assert "Backing up the database" in panel and "ounting" not in panel and "pipeline-items" not in panel


def _paired_key(client, config, user_id):
    helper = TestClient(client.app)
    started = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"}).json()
    conn = library_db.connect(config.config_path)
    library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), user_id)
    conn.close()
    return helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]}).json()["api_key"]


def test_the_helper_reads_what_an_admins_bar_shows(client, app, config):
    _login(client)
    key = _paired_key(client, config, 1)
    _running_junk(app)
    app.state.print_archive_jobs.current = _job(
        "print_archive_scan", status="succeeded", summary="Read 12 jobs.", finished_at="2026-11-02T07:00:00+00:00"
    )
    answer = client.get(f"{API}/activity", headers={"Authorization": f"Bearer {key}"}).json()
    assert answer["poll"] == 3
    assert answer["tasks"] == [
        {
            "kind": "junk_looking",
            "label": "Junk · Models",
            "words": "Checking for junk in “Models”",
            "library": "Models",
            "done": 6812,
            "total": 11231,
            "unit": None,
            "share": 0.607,
            "time_left": None,
            "line": "Checking for junk in “Models”: 60%",
            "details": ["6,812 of 11,231"],
            "glance": "Junk · Models 60%",
            "page": "/admin/libraries/2/cleanup?step=junk",
        }
    ]
    assert answer["finished"] == [
        {
            "kind": "print_archive_scan",
            "words": "Reading the print archive",
            "outcome": "finished",
            "at": "2026-11-02T07:00:00+00:00",
            "lines": ["Read 12 jobs."],
            "line": "Reading the print archive finished",
            "page": "/prints",
        }
    ]
    assert client.get(f"{API}/activity").status_code == 401


def test_a_viewers_key_reads_what_a_viewers_bar_shows(client, app, config):
    _login(client)
    user_id = _viewer(client, config)
    key = _paired_key(client, config, user_id)
    _running_junk(app)
    answer = client.get(f"{API}/activity", headers={"Authorization": f"Bearer {key}"}).json()
    assert answer == {
        "tasks": [
            {
                "kind": "junk_looking",
                "words": "a library being checked",
                "share": 0.607,
                "line": "A library being checked: 60%",
                "glance": "A library being checked: 60%",
            }
        ],
        "paused": [],
        "finished": [],
        "warnings": [],
        "notices": [],
        "poll": 3,
    }
    # Nothing a viewer's bar leaves out reaches the tray either: no library,
    # no count, no page, no time.
    told = repr([(one["words"], one["line"], one["glance"]) for one in answer["tasks"]])
    for admin_word in ("Models", "6,812", "11,231", "/admin", "Junk", "junk", "left"):
        assert admin_word not in told, admin_word


def _warn(app):
    from omnichest3d.webui.tool_warnings import ToolWarning

    app.state.tool_warnings.put(
        ToolWarning("spoolman", "Spoolman has not answered since", "/filaments", since="2026-12-04T12:02:00+00:00")
    )
    app.state.tool_warnings.put(ToolWarning("share", "The backups share is gone", "/admin/settings", notify=True))


def test_every_key_reads_the_tools_warnings(client, app, config):
    """The warnings ride on the activity answer, for an admin's key and
    a plain user's; a page the account cannot open is sent as none, and
    the moment is left for the helper to write in its own clock."""
    _login(client)
    admin_key = _paired_key(client, config, 1)
    viewer_key = _paired_key(client, config, _viewer(client, config))
    _warn(app)

    def warnings(key):
        return client.get(f"{API}/activity", headers={"Authorization": f"Bearer {key}"}).json()["warnings"]

    spoolman = {
        "key": "spoolman",
        "line": "Spoolman has not answered since {since}.",
        "since": "2026-12-04T12:02:00+00:00",
        "page": "/filaments",
        "notify": False,
    }
    share = {
        "key": "share",
        "line": "The backups share is gone.",
        "since": "",
        "page": "/admin/settings",
        "notify": True,
    }
    assert warnings(admin_key) == [spoolman, share]
    assert warnings(viewer_key) == [spoolman, {**share, "page": ""}]
    app.state.tool_warnings.take("spoolman")
    app.state.tool_warnings.take("share")
    assert warnings(admin_key) == []


def test_the_waits_stamp_moves_when_a_warning_comes_changes_or_goes(app):
    from omnichest3d.webui.tool_warnings import ToolWarning

    state = app.state
    idle = activity.running_stamp(state)
    _warn(app)
    warned = activity.running_stamp(state)
    assert warned != idle and len(warned) == 16
    assert activity.running_stamp(state) == warned
    state.tool_warnings.put(
        ToolWarning("spoolman", "Spoolman has not answered since", "/filaments", since="2026-12-04T13:30:00+00:00")
    )
    assert activity.running_stamp(state) not in (idle, warned)
    state.tool_warnings.take("spoolman")
    state.tool_warnings.take("share")
    # Gone: the stamp a server with no warning has always had.
    assert activity.running_stamp(state) == idle


# --- Dismiss on a finished task's line ---


LATER = "2026-11-02T11:00:00+00:00"
HX = {"hx-request": "true"}


def _ended(app, attribute="database_jobs", action="database_copy", status="succeeded", **fields):
    said = {"error": "The share is gone."} if status == "failed" else {"summary": f"{action} is done."}
    getattr(app.state, attribute).current = _job(
        action, status=status, finished_at="2026-11-02T10:30:00+00:00", **said, **fields
    )


def _dismiss(client, *jobs):
    token = _extract_csrf(client.get("/admin/database").text)
    return client.post("/activity/dismiss", data={"csrf_token": token, "job": list(jobs)}, headers=HX)


def _press(client, label, index=0):
    """The panel's button as it is drawn: what its form sends."""
    panel = client.get("/activity/panel").text
    forms = [f for f in re.findall(r'<form[^>]*action="/activity/dismiss".*?</form>', panel, re.S) if f">{label}<" in f]
    return _dismiss(client, *re.findall(r'name="job" value="([^"]+)"', forms[index]))


def test_dismiss_takes_the_line_away_and_the_next_job_is_listed_again(client, app):
    _login(client)
    _ended(app)
    assert "database_copy is done." in client.get("/activity/panel").text
    answer = _press(client, "Dismiss")
    assert answer.status_code == 200 and answer.headers["HX-Trigger"] == "activity-changed"
    assert "database_copy is done." not in answer.text and "Nothing is running." in answer.text
    assert app.state.database_jobs.current.summary == "database_copy is done."  # its page keeps it
    _ended(app, started_at=LATER)
    assert "database_copy is done." in client.get("/activity/panel").text


def test_dismissing_a_failure_takes_the_dot_and_the_helpers_line_unless_another_failed(client, app, config):
    _login(client)
    key = _paired_key(client, config, 1)
    _ended(app, status="failed")
    _ended(app, "print_archive_jobs", "print_archive_scan", status="failed")

    def helpers():
        answer = client.get(f"{API}/activity", headers={"Authorization": f"Bearer {key}"})
        return [one["kind"] for one in answer.json()["finished"]]

    stamp = activity.running_stamp(app.state)
    _dismiss(client, f"database {STARTED}")
    assert helpers() == ["print_archive_scan"]
    assert activity.running_stamp(app.state) != stamp  # the tray is told at once
    assert "is-failed" in client.get("/activity").text
    _dismiss(client, f"print-archive {STARTED}")
    assert helpers() == [] and "is-failed" not in client.get("/activity").text
    _ended(app, status="failed", started_at=LATER)
    assert helpers() == ["database_copy"] and "is-failed" in client.get("/activity").text


def test_dismiss_all_is_there_from_two_lines_and_clears_them(client, app):
    _login(client)
    _ended(app)
    assert "Dismiss all" not in client.get("/activity/panel").text
    _ended(app, "print_archive_jobs", "print_archive_scan", status="failed")
    answer = _press(client, "Dismiss all")
    assert "Finished" not in answer.text and "Nothing is running." in answer.text


def test_a_press_on_an_old_line_or_a_running_job_hides_nothing(client, app):
    _login(client)
    _ended(app, started_at=LATER)
    _dismiss(client, f"database {STARTED}", "nothing", "no-slot x")
    assert "database_copy is done." in client.get("/activity/panel").text
    app.state.database_jobs.current = _job("database_copy")
    _dismiss(client, f"database {STARTED}")
    _ended(app)
    assert "database_copy is done." in client.get("/activity/panel").text


def test_only_an_admin_dismisses_a_finished_task(client, app, config):
    _login(client)
    _ended(app)
    _viewer(client, config)
    token = _extract_csrf(client.get("/packs").text)
    answer = client.post("/activity/dismiss", data={"csrf_token": token, "job": f"database {STARTED}"}, headers=HX)
    assert answer.status_code == 403
    assert app.state.dismissed_jobs == {}
