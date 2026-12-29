"""Dismiss and Dismiss all on the finished tasks in the top bar's panel,
in a real browser: the panel stays open where the admin is, and the red
dot goes with a failure's line.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d.webui.app import create_app
from omnichest3d.webui.pipeline_jobs import JobState

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

STARTED = "2026-12-22T06:23:05+00:00"
COPIES = (
    "Made omnichest3d-20261222-062305.db, library only, 467 MB. "
    "Made omnichest3d-20261222-062342 in the external folder, library and pictures, 7.4 GB."
)


def _over(status, action, **said):
    return JobState(action=action, status=status, started_at=STARTED, finished_at="2026-12-22T06:25:00+00:00", **said)


@pytest.fixture
def served(tmp_path):
    app = create_app(_config(tmp_path))
    base, stop = _serve(app.state.config, app)
    app.state.database_jobs.current = _over("succeeded", "database_copy", summary=COPIES)
    app.state.print_archive_jobs.current = _over("failed", "print_archive_scan", error="The share is gone.")
    app.state.thumbnail_backfill_jobs.current = _over("cancelled", "thumbnail_backfill", summary="Stopped.")
    yield base
    stop()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_dismiss_one_and_then_all_with_the_panel_open(browser, served, scheme, tmp_path):
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=scheme)
    login(page, served)
    page.goto(f"{served}/packs")
    expect(page.locator(".activity-dot.is-failed")).to_have_count(1)
    page.locator(".activity-button").click()
    panel = page.locator("#activity-panel")
    expect(panel.locator(".activity-row")).to_have_count(3)
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.screenshot(path=str(tmp_path / f"finished-{scheme}.png"), clip={"x": 660, "y": 0, "width": 620, "height": 420})

    panel.locator(".activity-row.activity-failed").get_by_role("button", name="Dismiss").click()
    expect(panel.locator(".activity-row")).to_have_count(2)
    expect(page.locator(".activity-dot.is-failed")).to_have_count(0)
    expect(panel).to_contain_text("omnichest3d-20261222-062305.db")

    panel.get_by_role("button", name="Dismiss all").click()
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("Nothing is running.")
    expect(panel.locator(".activity-row")).to_have_count(0)
    assert page.url == f"{served}/packs"
    page.reload()
    page.locator(".activity-button").click()
    expect(panel).to_contain_text("Nothing is running.")
