"""A pre-check the server no longer holds says so, on the page drawn from it.

A server can restart under an open pre-check. Every picture the browser had
not already cached then comes back 404 on hover, and the panel must not open
and close in a blink. The panel says the picture is not available, and the
page shows a line above the tables once the server no longer has its
pre-check.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")


def _precheck(page, base):
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".cover-cell [data-preview]", timeout=60000)


def test_a_picture_that_will_not_load_says_so_instead_of_blinking(browser, precheck_live_server, tmp_path):
    page = browser.new_page(viewport={"width": 1600, "height": 1000})
    login(page, precheck_live_server)
    _precheck(page, precheck_live_server)
    # Gone from stl_dl after the pre-check listed it: the hover asks for it
    # and gets a 404, which is what every unhovered picture got after the
    # restart.
    (tmp_path / "stl_dl" / "Ostrand Tower.jpg").unlink()
    thumb = page.locator(".report-table-planned tr", has_text="Ostrand").locator(".cover-cell [data-preview]")
    # Scrolled to first and left to settle: scrolling closes the panel and
    # cancels a pending one (base.html), which is what a hover that has to
    # scroll the row into view would otherwise do to itself.
    thumb.scroll_into_view_if_needed()
    page.wait_for_timeout(300)

    thumb.hover()
    # The server's own reason replaces the placeholder once it arrives.
    page.wait_for_function(
        "() => (document.querySelector('.hover-preview-note') || {}).textContent"
        "?.includes('no longer in the download folder')",
        timeout=10000,
    )

    assert page.locator(".hover-preview").is_visible()
    assert "Press Prepare to refresh the list" in page.locator(".hover-preview-note").inner_text()
    # The pre-check itself is still held, so nothing claims otherwise.
    assert page.locator(".precheck-gone").is_hidden()
    page.close()


def test_a_picture_that_cannot_be_drawn_is_marked_and_says_why(browser, precheck_live_server, tmp_path):
    """A picture that cannot be shown: a new pre-check would not help.
    This one starts like a JPEG and is nothing after that - no reading of
    its bytes can make a picture of it - so the row is marked and the
    panel says it cannot be shown, and that a new pre-check will not
    help."""
    (tmp_path / "stl_dl" / "Ostrand Tower.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"not a picture" * 50)
    page = browser.new_page(viewport={"width": 1600, "height": 1000})
    login(page, precheck_live_server)
    _precheck(page, precheck_live_server)
    thumb = page.locator(".report-table-planned tr", has_text="Ostrand").locator(".cover-cell [data-preview]")
    thumb.scroll_into_view_if_needed()
    page.wait_for_selector(".cover-cell .thumb-failed", timeout=10000)
    page.wait_for_timeout(300)

    thumb.hover()
    page.wait_for_function(
        "() => (document.querySelector('.hover-preview-note') || {}).textContent"
        "?.startsWith('This picture cannot be shown')",
        timeout=10000,
    )

    note = page.locator(".hover-preview-note").inner_text()
    assert note.endswith("Pressing Prepare again will not change that.")
    assert page.locator(".precheck-gone").is_hidden()
    # The other row's picture is fine and is not marked.
    assert page.locator(".cover-cell .thumb-failed").count() == 1
    page.close()


def test_a_page_whose_pre_check_is_gone_says_so_when_it_is_looked_at_again(browser, precheck_live_server):
    """Another pre-check replaces the one this page was drawn from - the
    same thing the restart did, without a restart. Coming back to the tab
    asks, and the line appears."""
    page = browser.new_page(viewport={"width": 1600, "height": 1000})
    login(page, precheck_live_server)
    _precheck(page, precheck_live_server)
    assert page.locator(".precheck-gone").is_hidden()
    other = browser.new_page()
    other.context.add_cookies(page.context.cookies())
    _precheck(other, precheck_live_server)
    other.close()

    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_selector(".precheck-gone:not([hidden])", timeout=10000)

    assert "press Prepare to continue" in page.locator(".precheck-gone").inner_text()
    page.close()
