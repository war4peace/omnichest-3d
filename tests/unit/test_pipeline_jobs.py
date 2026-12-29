import threading
import time
from types import SimpleNamespace

import pytest

from omnichest3d.pace import LEAST_ITEMS, RecentPace
from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner, ProgressSnapshot, ThroughputEstimator


def _settle(runner, timeout=2.0):
    """Waits for the slot's job to leave "running"."""
    deadline = time.time() + timeout
    while time.time() < deadline and runner.current.status == "running":
        time.sleep(0.01)
    return runner.current


def test_start_sets_running_immediately():
    runner = PipelineJobRunner()
    gate = threading.Event()

    started = runner.start("dryrun", lambda _cancel: (gate.wait(2), "done")[1])

    assert started is True
    assert runner.current.action == "dryrun"
    assert runner.current.status == "running"
    gate.set()


def test_second_start_while_running_returns_false():
    runner = PipelineJobRunner()
    gate = threading.Event()

    runner.start("run", lambda _cancel: (gate.wait(2), "first")[1])
    second_started = runner.start("run", lambda _cancel: "second")

    assert second_started is False
    assert runner.current.action == "run"
    gate.set()


def test_successful_target_records_summary():
    runner = PipelineJobRunner()
    runner.start("dryrun", lambda _cancel: "report text")

    for _ in range(50):
        if runner.current.status != "running":
            break
        time.sleep(0.02)

    assert runner.current.status == "succeeded"
    assert runner.current.summary == "report text"
    assert runner.current.finished_at is not None


def test_raising_target_records_error():
    def boom(_cancel):
        raise ValueError("no pending run")

    runner = PipelineJobRunner()
    runner.start("run", boom)

    for _ in range(50):
        if runner.current.status != "running":
            break
        time.sleep(0.02)

    assert runner.current.status == "failed"
    assert "no pending run" in runner.current.error


def test_failed_job_error_has_no_traceback():
    # Real user-reported problem: the WebUI used to dump a raw formatted
    # traceback (file paths, code lines) into job.error, rendered
    # verbatim on the Import page. Only a plain str(exc) should reach
    # here now - the full traceback still goes to the server log, not
    # the UI.
    def boom(_cancel):
        raise ValueError("boom")

    runner = PipelineJobRunner()
    runner.start("run", boom)

    for _ in range(50):
        if runner.current.status != "running":
            break
        time.sleep(0.02)

    assert runner.current.status == "failed"
    assert runner.current.error == "boom"
    assert "Traceback" not in runner.current.error


def test_update_progress_replaces_snapshot_while_running():
    runner = PipelineJobRunner()
    gate = threading.Event()
    runner.start("dryrun", lambda _cancel: (gate.wait(2), "done")[1])

    snapshot = ProgressSnapshot(log_lines=("Scanning stl_dl...",), total=None, completed=0, current=None)
    runner.update_progress(snapshot)
    assert runner.current.progress == snapshot

    snapshot2 = ProgressSnapshot(log_lines=("Scanning stl_dl...", "Discovered 3 intake units."), total=3, completed=0)
    runner.update_progress(snapshot2)
    assert runner.current.progress == snapshot2
    # Everything else about the JobState is untouched by a progress update.
    assert runner.current.status == "running"
    assert runner.current.action == "dryrun"

    gate.set()


def test_update_progress_is_a_noop_once_job_has_finished():
    runner = PipelineJobRunner()
    runner.start("dryrun", lambda _cancel: "done")

    for _ in range(50):
        if runner.current.status != "running":
            break
        time.sleep(0.02)
    assert runner.current.status == "succeeded"

    stale = ProgressSnapshot(log_lines=("late update",), total=1, completed=0)
    runner.update_progress(stale)

    assert runner.current.progress is None
    assert runner.current.status == "succeeded"


def test_update_progress_is_a_noop_before_any_job_started():
    runner = PipelineJobRunner()
    runner.update_progress(ProgressSnapshot(log_lines=("x",)))
    assert runner.current is None


# --- ThroughputEstimator ---


class _Clock:
    """A clock the test drives, so these assert exact numbers rather than
    sleeping for them."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _estimator():
    clock = _Clock()
    estimator = ThroughputEstimator(clock=clock)
    estimator.start()
    return estimator, clock


def test_the_rate_is_wall_clock_completions():
    """The whole point, and the trap this exists to avoid: with four
    workers each model REPORTS ~16 s while one completes every ~4 s.
    An estimate built from the reported durations would be 4x too long -
    the same confusion that made the panel look broken, from the other
    side. This sees completions and nothing else."""
    estimator, clock = _estimator()
    clock.now = 42.5  # ten models done, one every 4.25s

    per_item, remaining = estimator.estimate(10, 10_653)

    assert per_item == 4.25
    assert remaining == 4.25 * (10_653 - 10)


def test_it_says_nothing_until_it_has_enough_samples():
    """One unlucky first model would otherwise set the estimate for a
    multi-hour run."""
    estimator, clock = _estimator()
    clock.now = 30.0
    assert estimator.estimate(1, 100) is None
    assert estimator.estimate(2, 100) is None
    assert estimator.estimate(3, 100) is not None


def test_it_says_nothing_once_the_work_is_done():
    estimator, clock = _estimator()
    clock.now = 30.0
    assert estimator.estimate(100, 100) is None
    assert estimator.estimate(101, 100) is None


def test_it_says_nothing_before_the_job_starts():
    assert ThroughputEstimator(clock=_Clock()).estimate(50, 100) is None


def test_the_clock_runs_from_the_start_not_the_first_completion():
    """Startup - the library scan, the pool spawn, the first wave - is
    real time the remaining models will also pay for. Excluding it makes
    the early estimate optimistic exactly when someone is deciding
    whether to leave it running overnight."""
    clock = _Clock()
    estimator = ThroughputEstimator(clock=clock)
    clock.now = 100.0  # a slow start
    estimator.start()
    clock.now = 140.0  # then 4 models in 40s

    per_item, _remaining = estimator.estimate(4, 100)

    assert per_item == 10.0


def test_a_zero_length_run_is_not_divided_by():
    estimator, clock = _estimator()
    assert estimator.estimate(5, 0) is None
    assert estimator.estimate(5, 10) is None  # elapsed still 0


def test_the_pace_is_the_last_half_hours():
    """The thumbnails' large models, drawn one at a time after the rest,
    are said at their own pace once they fill the half hour - not at the
    average since the start, which on Models said 16 minutes left with
    ten hours to go."""
    estimator, clock = _estimator()
    for second in range(1, 7201):  # two hours at one a second
        clock.now = float(second)
        estimator.estimate(second, 10_000)
    done = 7200
    for _ in range(120):  # then forty minutes at one every 20 s
        clock.now += 20.0
        done += 1
        per_item, remaining = estimator.estimate(done, done + 1000)

    assert per_item == pytest.approx(20.0)
    assert remaining == pytest.approx(20_000.0)


def test_a_job_s_own_time_left_is_its_last_half_hours_pace():
    """JobState.seconds_left, for a job that gives no estimate of its own:
    an hour at one a second, then an hour at one a minute."""
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    for second in range(1, 3601):
        pace.count(float(second), second)
    for minute in range(1, 61):
        pace.count(3600.0 + 60 * minute, 3600 + minute)
    job = JobState(
        action="reconcile",
        status="running",
        started_at="",
        progress=ProgressSnapshot(log_lines=(), total=5000, completed=3660),
        counting=(0.0, 0, 5000),
        pace=pace,
    )

    assert job.seconds_left(now=7200.0) == pytest.approx(60.0 * (5000 - 3660))


# --- the structured result behind a finished job's summary ---


def _finished(runner, summary="<p>done</p>", payload=None):
    runner.start("precheck", lambda _cancel: (runner.attach_payload(payload), summary)[1])
    deadline = time.time() + 2
    while time.time() < deadline and runner.current.status == "running":
        time.sleep(0.01)
    return runner.current


def test_a_payload_attached_while_running_survives_the_job_finishing():
    runner = PipelineJobRunner()
    job = _finished(runner, payload={"report": 1})
    assert job.status == "succeeded"
    assert job.summary == "<p>done</p>"
    assert job.payload == {"report": 1}


def test_a_payload_cannot_be_attached_when_no_job_is_running():
    runner = PipelineJobRunner()
    runner.attach_payload({"nobody": "asked"})
    assert runner.current is None

    _finished(runner, payload={"real": 1})
    runner.attach_payload({"too": "late"})
    assert runner.current.payload == {"real": 1}


def test_revising_a_finished_result_moves_summary_and_payload_together():
    runner = PipelineJobRunner()
    _finished(runner, payload={"v": 1})

    runner.revise_result(summary="<p>edited</p>", payload={"v": 2})

    assert runner.current.summary == "<p>edited</p>"
    assert runner.current.payload == {"v": 2}


def test_a_failed_job_cannot_be_revised():
    """A revision is an edit to a result. A failed job has none, and
    letting one land would put a report's HTML on a job whose error is
    what the panel is showing."""
    runner = PipelineJobRunner()

    def boom(_cancel):
        raise RuntimeError("nope")

    runner.start("precheck", boom)
    deadline = time.time() + 2
    while time.time() < deadline and runner.current.status == "running":
        time.sleep(0.01)
    assert runner.current.status == "failed"

    runner.revise_result(summary="<p>edited</p>", payload={"v": 2})

    assert runner.current.summary is None
    assert runner.current.payload is None


def test_a_revision_racing_the_next_job_is_dropped_rather_than_applied_to_it():
    runner = PipelineJobRunner()
    _finished(runner, payload={"v": 1})
    gate = threading.Event()
    runner.start("run", lambda _cancel: (gate.wait(2), "done")[1])
    assert runner.current.status == "running"

    runner.revise_result(summary="<p>stale</p>", payload={"v": 2})

    assert runner.current.summary is None
    assert runner.current.payload is None
    gate.set()


# --- cancelling a job ---


def test_the_target_is_handed_this_jobs_stop_signal():
    """An argument rather than a reach back into runner.current: a long
    job that looked itself up would find whatever state the slot holds by
    then, and a target that ignores cancellation says so in its own
    signature."""
    runner = PipelineJobRunner()
    seen = []

    runner.start("run", lambda cancel: (seen.append(cancel), "done")[1])
    _settle(runner)

    assert seen == [runner.current.cancel]


def test_a_cancelled_job_finishes_as_cancelled_and_keeps_its_summary():
    """It returned NORMALLY - every loop finishes its current item and
    falls out the bottom - so the summary is real and says how far it
    got. "succeeded" over a backfill that rendered a tenth of the library
    would be the wrong word for it."""
    runner = PipelineJobRunner()
    started = threading.Event()

    def target(cancel):
        started.set()
        assert cancel.wait(2)
        return "rendered 10 of 5000"

    runner.start("thumbnail_backfill", target)
    assert started.wait(2)
    assert runner.cancel() is True

    _settle(runner)
    assert runner.current.status == "cancelled"
    assert runner.current.summary == "rendered 10 of 5000"
    assert runner.current.finished_at is not None


def test_a_job_that_ignores_the_signal_still_finishes_as_cancelled():
    """The status reflects what was ASKED, not whether the loop noticed.
    A target that returns without checking - a job whose remaining work
    was one item - has still been stopped, and reporting that as a plain
    success would make the button look broken."""
    runner = PipelineJobRunner()
    gate = threading.Event()
    runner.start("reconcile", lambda _cancel: (gate.wait(2), "done")[1])
    runner.cancel()
    gate.set()

    _settle(runner)
    assert runner.current.status == "cancelled"


def test_cancelling_leaves_the_job_running_until_it_stops_itself():
    """The Event is a message TO the worker; the status change is the
    worker's own answer to it. Announcing the stop here would claim
    something the loop has not done yet - and it can be two minutes
    behind on the largest real archive."""
    runner = PipelineJobRunner()
    gate = threading.Event()
    runner.start("run", lambda _cancel: (gate.wait(2), "done")[1])

    runner.cancel()

    assert runner.current.status == "running"
    assert runner.current.cancel_requested is True
    gate.set()


def test_cancelling_when_nothing_is_running_says_so():
    """What makes a stale Stop click - the panel polls every three
    seconds, so there is always a window - reportable rather than
    silent."""
    runner = PipelineJobRunner()
    assert runner.cancel() is False

    runner.start("run", lambda _cancel: "done")
    _settle(runner)
    assert runner.cancel() is False
    assert runner.current.status == "succeeded"


def test_a_second_stop_is_not_an_error():
    """A job taking its time finishing the current item invites a second
    press, and there is nothing stronger to escalate to."""
    runner = PipelineJobRunner()
    gate = threading.Event()
    runner.start("run", lambda _cancel: (gate.wait(2), "done")[1])

    assert runner.cancel() is True
    assert runner.cancel() is True

    gate.set()


def test_a_cancel_does_not_leak_into_the_next_job_in_the_slot():
    """Each JobState gets its own Event. Sharing one would mean a
    backfill stopped at noon quietly refusing to run all afternoon -
    every later job would start already cancelled."""
    runner = PipelineJobRunner()
    gate = threading.Event()
    runner.start("run", lambda _cancel: (gate.wait(2), "first")[1])
    assert runner.cancel() is True
    gate.set()
    _settle(runner)
    assert runner.current.status == "cancelled"

    seen = []
    runner.start("run", lambda cancel: (seen.append(cancel.is_set()), "second")[1])
    _settle(runner)

    assert seen == [False]
    assert runner.current.status == "succeeded"
    assert runner.current.cancel_requested is False


def test_a_failed_job_is_failed_even_if_it_was_cancelled():
    """A job that raised has an error to show, and that is the more
    useful of the two things to say about it."""
    runner = PipelineJobRunner()
    started = threading.Event()

    def target(cancel):
        started.set()
        assert cancel.wait(2)
        raise ValueError("broke on the way out")

    runner.start("run", target)
    assert started.wait(2)
    runner.cancel()

    _settle(runner)
    assert runner.current.status == "failed"
    assert runner.current.error == "broke on the way out"


# --- what follows a job (the review's Read it again) ---


def test_what_follows_a_job_starts_once_its_slot_shows_it_finished():
    runner = PipelineJobRunner()
    seen = []
    followed = threading.Event()

    def then():
        seen.append(runner.current.status)
        seen.append(runner.start("next", lambda cancel: "next done"))
        followed.set()

    runner.start("first", lambda cancel: "done", then=then)

    assert followed.wait(5)
    assert seen == ["succeeded", True]
    assert _settle(runner).action == "next"


def test_nothing_follows_a_stopped_or_failed_job():
    for target in (lambda cancel: cancel.wait(5) and "stopped", lambda cancel: 1 / 0):
        runner = PipelineJobRunner()
        followed = threading.Event()
        runner.start("first", target, then=followed.set)
        runner.cancel()
        _settle(runner)

        assert not followed.wait(0.2)


def test_a_follow_up_that_fails_leaves_the_job_succeeded():
    runner = PipelineJobRunner()
    runner.start("first", lambda cancel: "done", then=lambda: 1 / 0)

    job = _settle(runner)
    time.sleep(0.05)

    assert (job.status, runner.current.status) == ("succeeded", "succeeded")


# --- room where the databases live ---


class _Room:
    """A slot's room question, answered as the test says."""

    def __init__(self):
        self.refusal = None

    def __call__(self):
        return self.refusal


def test_a_slot_without_room_starts_nothing_and_its_notice_says_why():
    from omnichest3d.webui.admin_common import _busy_notice
    from omnichest3d.webui.library_lock import LibraryLock

    room = _Room()
    runner = PipelineJobRunner(room)
    room.refusal = "Only 1.0 GB is free where the database lives."

    assert runner.start("thumbnail_backfill", lambda _cancel: "done") is False
    assert runner.current is None
    assert _busy_notice(SimpleNamespace(), "thumbnails", {"thumbnails": runner}, LibraryLock()) == room.refusal
    room.refusal = None
    assert _busy_notice(SimpleNamespace(), "thumbnails", {"thumbnails": runner}, LibraryLock()) is None
    assert runner.start("thumbnail_backfill", lambda _cancel: "done") is True


def test_a_running_job_is_never_stopped_for_want_of_room():
    from omnichest3d.webui.admin_common import _busy_notice
    from omnichest3d.webui.library_lock import LibraryLock

    room = _Room()
    runner = PipelineJobRunner(room)
    gate = threading.Event()
    runner.start("thumbnail_backfill", lambda _cancel: (gate.wait(2), "rendered")[1])
    room.refusal = "Only 1.0 GB is free where the database lives."

    assert runner.start("thumbnail_backfill", lambda _cancel: "second") is False
    # Its notice is the running job's, which it is.
    notice = _busy_notice(SimpleNamespace(), "thumbnails", {"thumbnails": runner}, LibraryLock())
    assert notice.startswith("Drawing thumbnails")
    gate.set()
    assert _settle(runner).status == "succeeded" and runner.current.summary == "rendered"


def test_the_thumbnails_say_no_room_only_when_none_is_running(tmp_path):
    from omnichest3d.execution.library_import import THUMBNAILS_NO_ROOM, THUMBNAILS_RUNNING
    from omnichest3d.webui.routes_admin_jobs import restart_thumbnail_backfill, start_thumbnail_backfill

    from tests.unit.test_library_walks import _config
    from omnichest3d import library_db

    room = _Room()
    runner = PipelineJobRunner(room)
    room.refusal = "Only 1.0 GB is free where the database lives."
    # A library started, so there is something to start; nothing starts,
    # so nothing else of it is read.
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
    finally:
        conn.close()

    assert start_thumbnail_backfill(config, runner) == THUMBNAILS_NO_ROOM

    room.refusal = None
    gate = threading.Event()
    runner.start("thumbnail_backfill", lambda cancel: (gate.wait(2), "cancelled" if cancel.is_set() else "done")[1])
    room.refusal = "Only 1.0 GB is free where the database lives."
    assert start_thumbnail_backfill(config, runner) == THUMBNAILS_RUNNING
    # A hold that would start the pass again does not stop it: it could
    # not start again.
    assert restart_thumbnail_backfill(config, runner) is True
    assert not runner.current.cancel.is_set()
    gate.set()
    assert _settle(runner).summary == "done"
