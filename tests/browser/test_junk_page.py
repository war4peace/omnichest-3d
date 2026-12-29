"""The Junk step in a browser, in Clean up this library, where its old
page's address leads: a library never looked at starts its look as the page
opens and draws what it found; an option switched draws the step again;
Remove them takes what the step shows, under it, and the step draws the
result. Nothing is folded.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_junk import library  # noqa: F401 - one library's cases in small
from omnichest3d.execution import junk

sync_api = pytest.importorskip("playwright.sync_api")

STL_LIB = 1


@pytest.fixture
def served(library):  # noqa: F811 - the fixture imported above
    config, _conn, _folder, root = library
    base, stop = _serve(config)
    yield base, root
    stop()


def test_the_step_looks_by_itself_then_removes_what_it_shows(browser, served):
    base, root = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries/{STL_LIB}/junk")
    page.wait_for_url(f"{base}/admin/libraries/{STL_LIB}/cleanup?step=junk")

    # Never looked at: the look starts as the page opens, and the step
    # draws what it found when it ends.
    page.wait_for_selector(".cleanup-action button.danger", timeout=15000)
    assert "8 junk files in 2 packs" in page.inner_text(".cleanup-action")
    assert page.locator("main details").count() == 0
    assert page.locator("#junk-file-list").is_visible()

    # An option switched draws the step again, its list with it.
    page.locator('input[name="choice"][value="delete"]').check()
    page.locator("#junk-going").wait_for()
    assert junk.Modelless(page.locator('input[name="choice"]:checked').get_attribute("value")) is junk.Modelless.DELETE
    assert "2 packs holding no model" in page.inner_text(".cleanup-action")
    # The button is above what it takes.
    button = page.locator(".cleanup-action button.danger").bounding_box()
    assert button["y"] < page.locator("#junk-going").bounding_box()["y"]

    page.locator(".cleanup-action button.danger").click()
    page.wait_for_selector(".cleanup-result", timeout=15000)
    assert "Removed 7 junk files" in page.inner_text(".cleanup-result")
    assert page.url == f"{base}/admin/libraries/{STL_LIB}/cleanup?step=junk"
    assert not (root / "Fantasy/Knight/Thumbs.db").exists()
    assert "Nothing here is junk by this library's choices." in page.inner_text("#junk")


def test_a_rows_kind_and_size_stay_on_one_line_beside_a_long_path(browser, served):
    """Beside long paths the table drew "Empty folder" and "161 KB" on two
    lines each, and each row named its pack only on its first. Now the
    path wraps, and every row names its pack."""
    base, root = served
    long_name = " ".join(["a folder named at great length"] * 8)
    (root / "Fantasy/Knight" / long_name / long_name / "and empty").mkdir(parents=True)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries/{STL_LIB}/cleanup?step=junk")
    page.wait_for_selector("#junk-file-list", timeout=15000)

    lines = page.evaluate(
        """() => [...document.querySelectorAll('#junk-file-list tbody tr')].map(row => {
            const lines = cell => {
                if (!cell.textContent.trim()) return 0;
                const range = document.createRange();
                range.selectNodeContents(cell);
                return new Set([...range.getClientRects()].map(r => Math.round(r.top))).size;
            };
            return {pack: row.cells[0].querySelector('a') !== null,
                    path: lines(row.cells[1]), kind: lines(row.cells[2]), size: lines(row.cells[3])};
        })"""
    )
    assert len(lines) == 9
    assert all(row["pack"] for row in lines)
    assert max(row["path"] for row in lines) > 1  # the long path wraps
    assert all(row["kind"] == 1 and row["size"] <= 1 for row in lines), lines
