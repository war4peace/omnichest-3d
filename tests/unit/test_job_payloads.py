"""What a job tells the pages about itself (webui/job_payloads.py)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from omnichest3d.webui import activity, pipeline_jobs
from omnichest3d.webui.job_payloads import ForLibrary, Forgetting, Renaming, ThumbnailPass
from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner


def _job(payload) -> JobState:
    return JobState(action="junk_looking", status="running", started_at="2026-11-09T10:00:00+00:00", payload=payload)


@pytest.mark.parametrize(
    "payload",
    [ForLibrary(2, "Models"), Forgetting(2, "Models", again=True), Renaming(2, "Models"), ThumbnailPass(2, "Models")],
    ids=["ForLibrary", "Forgetting", "Renaming", "ThumbnailPass"],
)
def test_a_job_for_a_library_says_which_by_its_payloads_class(payload):
    job = _job(payload)

    assert job.library is payload and job.folder_id == 2 and job.library.label == "Models"


@pytest.mark.parametrize(
    "payload", [None, SimpleNamespace(folder_id=2, label="Models"), object()], ids=["none", "the-names", "another"]
)
def test_a_payload_of_another_class_is_a_job_for_no_library(payload):
    """The names alone are not the interface: a payload that has a
    `folder_id` and a `label` but is no ForLibrary is a job for no
    library, as the pages draw it."""
    job = _job(payload)

    assert job.library is None and job.folder_id is None


def test_a_thumbnail_pass_is_pausing_once_its_librarys_pause_is_pressed():
    this = ThumbnailPass(2, "Models")
    assert not this.pausing

    this.stop.set()

    assert this.pausing


def test_a_payload_is_said_once_and_kept():
    """Frozen, as a job's state is replaced whole and never changed in
    place (PipelineJobRunner): a payload is read by a page while the job
    runs."""
    payload = ForLibrary(2, "Models")

    with pytest.raises(AttributeError):
        payload.folder_id = 3  # type: ignore[misc]


# --- the payload is the job's from the press ---


def held_before_their_first_line(monkeypatch) -> threading.Event:
    """Every job's thread waits, before its first line, until the returned
    event is set: what a page drawn in that moment draws."""
    let_go = threading.Event()

    class Held(threading.Thread):
        def run(self) -> None:
            let_go.wait(10)
            super().run()

    monkeypatch.setattr(pipeline_jobs, "threading", SimpleNamespace(**{**vars(threading), "Thread": Held}))
    return let_go


def _ends(runner: PipelineJobRunner) -> JobState:
    for _ in range(200):
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("the job did not end")


def test_a_job_is_started_with_its_payload_before_its_thread_runs_a_line(monkeypatch):
    let_go = held_before_their_first_line(monkeypatch)
    runner = PipelineJobRunner()

    assert runner.start("junk_looking", lambda cancel: "Looked.", payload=ForLibrary(2, "Models"))

    assert runner.current.status == "running" and runner.current.folder_id == 2
    let_go.set()
    assert _ends(runner).library == ForLibrary(2, "Models")


@pytest.mark.parametrize(
    "payload", [None, SimpleNamespace(folder_id=2, label="Models")], ids=["none", "the-names"]
)
def test_the_import_slot_starts_no_job_that_does_not_say_its_library(payload):
    """The next job of the import's slot that forgets its library fails
    its first test, where it would be drawn under no library."""
    runner = PipelineJobRunner(for_libraries=True)

    with pytest.raises(TypeError, match="every job of this slot is a library's"):
        runner.start("junk_looking", lambda cancel: "Looked.", payload=payload)

    assert runner.current is None


def test_a_job_of_the_import_slot_keeps_saying_its_library():
    release = threading.Event()
    runner = PipelineJobRunner(for_libraries=True)
    renaming = Renaming(2, "Models")
    assert runner.start("pack_renaming", lambda cancel: (release.wait(10), "Renamed.")[1], payload=renaming)
    try:
        with pytest.raises(TypeError):
            runner.attach_payload(SimpleNamespace(folder_id=2, label="Models"))
        runner.attach_payload(Renaming(2, "Models", result=None))
    finally:
        release.set()
    assert _ends(runner).folder_id == 2


def test_the_apps_import_slot_is_for_libraries(tmp_path):
    from tests.unit.test_library_walks import _config
    from omnichest3d.webui.app import create_app

    assert create_app(_config(tmp_path)).state.import_jobs.for_libraries


def test_the_progress_control_names_a_library_by_the_name_it_has_now():
    """Renamed while its job runs: the name the libraries were last read
    with (LibraryGlance, every thirty seconds), as an import's always was;
    the job's own label only for a library no longer listed, a forget
    that removed it."""
    job = JobState(action="junk_looking", status="running", started_at="", payload=ForLibrary(2, "Models"))

    assert activity._library(job, {2: "Models two"}) == (2, "Models two")
    assert activity._library(job, {}) == (2, "Models")
