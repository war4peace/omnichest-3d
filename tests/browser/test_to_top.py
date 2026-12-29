"""The pack list's floating button back to the top.

The pack list's button back to the top. It shows and jumps as the page
scrolls, so these are browser tests.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login
from tests.browser.test_list_place import _packs, _scroll_until, place_server  # noqa: F401 - the fixture

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def test_the_button_shows_down_the_list_and_takes_the_reader_to_the_top(browser, place_server):  # noqa: F811
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    button = page.locator("button.to-top")
    expect(button).to_be_hidden()

    _scroll_until(page, 24 * 4)
    expect(button).to_be_visible()
    box = button.bounding_box()
    # In the bottom left corner of the window, under the dock and lined
    # up with it, beside the list: over no pack and over none of the
    # dock's buttons.
    dock = page.locator(".dock").bounding_box()
    assert box["x"] < 60 and box["y"] + box["height"] > 900 - 60
    assert abs(box["x"] - dock["x"]) <= 1 and box["y"] > dock["y"] + dock["height"]
    assert box["x"] + box["width"] < _packs(page).first.bounding_box()["x"]
    drawn = _packs(page).count()

    button.click()

    assert page.evaluate("window.scrollY") == 0
    expect(button).to_be_hidden()
    # A jump, not a fresh list: every page scrolled through is still there.
    assert _packs(page).count() == drawn


def test_the_list_view_has_it_too(browser, place_server):  # noqa: F811
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs?view=list")

    page.evaluate("window.scrollTo(0, 2000)")

    expect(page.locator("button.to-top")).to_be_visible()
    page.click("button.to-top")
    assert page.evaluate("window.scrollY") == 0
