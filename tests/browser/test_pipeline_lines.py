"""The Import page's job lines in a browser: the log folded under
Processing…, opened by a click, stays open while the panel redraws its
count, and through the last redraw, when the job ends and the line says
Done."""

from __future__ import annotations

import threading

import pytest

from tests.browser.conftest import login
from tests.browser.test_activity import served  # noqa: F401 - the fixture

from omnichest3d.webui.pipeline_jobs import ProgressSnapshot

sync_api = pytest.importorskip("playwright.sync_api")


def _prepare_running(app) -> threading.Event:
    """A job in the pipeline slot, on the Prepare tab, one item in of
    ten, running until the returned event is set."""
    finish = threading.Event()

    def target(cancel):
        app.state.pipeline_jobs.update_progress(
            ProgressSnapshot(log_lines=("Checking 1.zip",), log_lines_total=1, total=10, completed=1)
        )
        while not cancel.is_set() and not finish.is_set():
            cancel.wait(0.1)
        return '<p class="report-note">Checked.</p>'

    assert app.state.pipeline_jobs.start("precheck", target)
    for _ in range(100):
        progress = app.state.pipeline_jobs.current.progress
        if progress and progress.total:
            return finish
        threading.Event().wait(0.05)
    raise AssertionError("the job never said how far it was")


def test_an_opened_log_stays_open_while_the_count_moves_and_when_the_job_ends(browser, served):  # noqa: F811
    base, app = served
    finish = _prepare_running(app)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/import/prepare")
    lines = page.locator("details.pipeline-lines")
    assert lines.locator(".pipeline-state").inner_text() == "Processing…"
    assert lines.get_attribute("open") is None
    assert not page.locator(".pipeline-log").is_visible()

    lines.locator(".pipeline-items").click()
    assert lines.get_attribute("open") is not None
    app.state.pipeline_jobs.update_progress(
        ProgressSnapshot(
            log_lines=("Checking 1.zip", "Checking 2.zip"), log_lines_total=2, total=10, completed=5
        )
    )
    page.locator(".pipeline-items", has_text="Items: 5/10").wait_for(timeout=15000)
    assert page.locator(".items-bar-fill").get_attribute("style") == "width: 50%"
    assert lines.get_attribute("open") is not None
    assert "Checking 2.zip" in page.locator(".pipeline-log").inner_text()

    finish.set()
    page.locator(".pipeline-state", has_text="Done.").wait_for(timeout=15000)
    assert page.locator("details.pipeline-lines").get_attribute("open") is not None
    assert page.locator(".job-stop").count() == 0
    page.close()
