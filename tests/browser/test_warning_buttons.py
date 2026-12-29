"""Try again and Dismiss beside a warning in the top bar's triangle, and
Try again on Admin -> Database, in a real browser: each redraws the bar
where the admin is, and the page's failure goes when its copy is made.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.webui.app import create_app
from omnichest3d.webui.tool_warnings import ToolWarning

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

WHY = (
    "Only 3.7 GB is free where the database lives, and a job needs 7.7 GB there to start: "
    "free some space there first."
)


@pytest.fixture
def served(tmp_path):
    app = create_app(_config(tmp_path, free_space_floor_gb=0.0))
    base, stop = _serve(app.state.config, app)
    conn = library_db.connect(app.state.config.database_path)
    library_db.set_meta(conn, "daily_backup_failed", f"2026-12-22T04:00:10.000000+00:00|{WHY}")
    conn.close()
    app.state.warning_watch.look_at_the_copies()
    yield base, app
    stop()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_dismiss_takes_the_warning_away_where_the_admin_is(browser, served, scheme, tmp_path):
    base, app = served
    app.state.tool_warnings.put(ToolWarning(key="other", words="Something else is wrong", page="/packs"))
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=scheme)
    login(page, base)
    page.goto(f"{base}/packs")
    page.locator(".tool-warnings-button").hover()
    listing = page.locator(".tool-warnings-list")
    expect(listing.locator(".tool-warning")).to_have_count(2)
    expect(listing.get_by_role("button", name="Try again")).to_have_count(1)
    box = listing.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 1280
    page.screenshot(path=str(tmp_path / f"warnings-{scheme}.png"), clip={"x": 640, "y": 0, "width": 640, "height": 330})

    listing.get_by_role("button", name="Dismiss").first.click()
    expect(page.locator(".tool-warning")).to_have_count(1)
    assert page.url == f"{base}/packs"
    # The pointer is still on it, so the next can be pressed at once.
    page.locator(".tool-warnings-button").hover()
    page.locator(".tool-warnings-list").get_by_role("button", name="Dismiss").click()
    expect(page.locator(".tool-warnings")).to_have_count(0)
    page.reload()
    expect(page.locator(".tool-warnings")).to_have_count(0)


def test_try_again_in_the_triangle_ends_the_warning(browser, served):
    base, _app = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    page.locator(".tool-warnings-button").hover()
    page.locator(".tool-warnings-list").get_by_role("button", name="Try again").click()

    expect(page.locator(".tool-warnings")).to_have_count(0, timeout=20000)
    assert page.url == f"{base}/packs"


def test_try_again_on_the_page_ends_the_failure_without_a_reload(browser, served, tmp_path):
    base, _app = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    daily = page.locator("#database-daily")
    expect(daily).to_contain_text("was not made: Only 3.7 GB is free")
    daily.screenshot(path=str(tmp_path / "daily.png"))
    daily.get_by_role("button", name="Try again").click()

    said = page.locator("#daily-said-here")
    expect(said).to_contain_text("Last daily backup: ", timeout=20000)
    # The time as the reader's own, not as the table keeps it.
    expect(said).not_to_contain_text("+00:00")
    expect(daily.get_by_role("button", name="Try again")).to_have_count(0)
    expect(daily).not_to_contain_text("was not made")
    expect(page.locator("table.database-copies tbody tr")).to_have_count(1)
