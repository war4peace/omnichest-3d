"""Run's question as a pop-up on the Import page.

Asked: it was a page of its own. Now Run... opens a pop-up saying "Make
sure every download has finished", with Continue, which starts the run,
and Cancel, which closes the pop-up. The unit tests pin the fragment and
the form; this pins what only a browser does with them.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")


def _open(page):
    page.click('a.button[href="/admin/import/run/confirm"]')
    page.locator(".modal .confirm-actions").wait_for(timeout=10000)
    return page.locator(".modal")


def _prepare(page, base):
    """Prepare, to its list, then the Run tab: Run… waits for a Prepare
    that finished."""
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_url(f"{base}/admin/import/prepare")
    page.locator(".report-table-planned").wait_for(timeout=60000)
    # Run… is on the Run tab.
    page.click('.pipeline-tab:has-text("Run")')
    page.wait_for_url(f"{base}/admin/import/run")


def test_cancel_closes_the_pop_up_and_starts_nothing(browser, precheck_live_server, tmp_path):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, precheck_live_server)
    _prepare(page, precheck_live_server)

    modal = _open(page)

    assert modal.locator(".modal-title").inner_text() == "Run the import?"
    assert modal.locator(".modal-body p").all_inner_texts() == ["Make sure every download has finished."]
    continue_button = modal.get_by_role("button", name="Continue")
    cancel = modal.get_by_role("link", name="Cancel")
    assert continue_button.is_visible() and cancel.is_visible()
    # Two buttons, one height, side by side.
    a, b = continue_button.bounding_box(), cancel.bounding_box()
    assert abs(a["height"] - b["height"]) < 1 and abs(a["y"] - b["y"]) < 1 and b["x"] > a["x"]

    cancel.click()

    assert page.locator(".modal").count() == 0
    assert page.url == f"{precheck_live_server}/admin/import/run"
    assert sorted(p.name for p in (tmp_path / "stl_dl").glob("*.zip")) == [
        "Dragon_f85c8126fe @Print3DHouse.zip",
        "Ostrand Tower.zip",
    ]
    page.close()


def test_continue_starts_the_run(browser, precheck_live_server, tmp_path):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, precheck_live_server)
    _prepare(page, precheck_live_server)

    _open(page).get_by_role("button", name="Continue").click()

    page.wait_for_url(f"{precheck_live_server}/admin/import/run")
    # The run takes the downloads: each archive is unpacked into the
    # library and deleted from stl_dl.
    page.locator(".pipeline-lines .pipeline-state", has_text="Done.").wait_for(timeout=120000)
    assert not list((tmp_path / "stl_dl").glob("*.zip"))
    page.close()
