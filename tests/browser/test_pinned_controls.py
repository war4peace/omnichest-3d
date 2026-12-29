"""The pack list's search box and filter row stay at the top of the window
as the list scrolls, and how to search is behind a (?) beside the box.

The search box and the filters stay on the screen while the pack list
scrolls. Pinning, and what is on top where, is the browser's to work out,
so these are browser tests.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login
from tests.browser.test_list_place import _packs, _scroll_until, place_server  # noqa: F401 - the fixture

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

_WIDTH, _HEIGHT = 1280, 900


def _on_top(page, selector: str) -> bool:
    """Whether the element is in the window and nothing covers its middle."""
    return page.evaluate(
        """(selector) => {
          const el = document.querySelector(selector);
          const box = el.getBoundingClientRect();
          if (box.top < 0 || box.bottom > window.innerHeight) return false;
          const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
          return el === hit || el.contains(hit);
        }""",
        selector,
    )


def _far_down(page, base, view="grid") -> None:
    page.goto(f"{base}/packs?view={view}")
    _scroll_until(page, 100)
    page.evaluate("window.scrollBy(0, 400)")
    page.wait_for_timeout(100)
    assert page.evaluate("window.scrollY") > 3 * _HEIGHT


@pytest.mark.parametrize("view", ["grid", "list"])
def test_the_search_box_and_the_filters_stay_on_screen_down_the_list(browser, place_server, view):  # noqa: F811
    page = browser.new_page(viewport={"width": _WIDTH, "height": _HEIGHT})
    login(page, place_server)

    _far_down(page, place_server, view)

    for control in (
        '.search-bar input[name="q"]',
        ".search-line .help-mark",
        "#category-select",
        ".filter-chips a.chip",
        ".view-chips a.chip",
        ".sort-chips a.chip",
        ".alpha-strip a.alpha",
    ):
        assert _on_top(page, control), control
    search = page.locator(".pack-search").bounding_box()
    filters = page.locator("#library > .filter-row").bounding_box()
    # The search box at the top of the window, the filters right under it.
    assert round(search["y"]) == 0
    assert abs(filters["y"] - (search["y"] + search["height"])) <= 1


def test_a_chip_chosen_far_down_shows_the_new_list_from_its_start(browser, place_server):  # noqa: F811
    page = browser.new_page(viewport={"width": _WIDTH, "height": _HEIGHT})
    login(page, place_server)
    _far_down(page, place_server)

    page.click('.alpha-strip a.alpha:text-is("P")')
    expect(page.locator(".alpha-strip a.alpha.is-on")).to_have_text("P")
    page.wait_for_timeout(200)

    filters = page.locator("#library > .filter-row").bounding_box()
    heading = page.locator("#library h2").bounding_box()
    first = _packs(page).first.bounding_box()
    # "Packs (N)" just under the pinned filters, the first pack in view.
    assert filters["y"] + filters["height"] <= heading["y"] <= filters["y"] + filters["height"] + 40
    assert first["y"] < _HEIGHT


def test_a_search_typed_far_down_shows_its_results_from_the_start(browser, place_server):  # noqa: F811
    page = browser.new_page(viewport={"width": _WIDTH, "height": _HEIGHT})
    login(page, place_server)
    _far_down(page, place_server)

    page.locator('.search-bar input[name="q"]').press_sequentially("pack 12", delay=10)
    expect(_packs(page)).to_have_count(12)  # pack 012, pack 112 and pack 120 to 129
    page.wait_for_timeout(200)

    assert _on_top(page, "#library h2")
    assert _on_top(page, '#library [data-pack]')


def test_how_to_search_shows_on_the_mark_and_inside_the_window(browser, place_server):  # noqa: F811
    page = browser.new_page(viewport={"width": _WIDTH, "height": _HEIGHT})
    login(page, place_server)
    page.goto(f"{place_server}/packs")
    help_text = page.locator("#search-help-text")
    expect(help_text).to_be_hidden()
    expect(page.locator(".search-hint")).to_have_count(0)

    page.hover(".search-line .help-mark")

    expect(help_text).to_be_visible()
    expect(help_text).to_contain_text("A word on its own searches everything")
    box = help_text.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= _WIDTH
    # The pointer can go down onto the text without it closing.
    mark = page.locator(".search-line .help-mark").bounding_box()
    page.mouse.move(mark["x"] + mark["width"] / 2, mark["y"] + mark["height"] + 4)
    page.mouse.move(mark["x"] + mark["width"] / 2, box["y"] + 10)
    expect(help_text).to_be_visible()

    page.mouse.move(_WIDTH / 2, _HEIGHT - 20)
    expect(help_text).to_be_hidden()


def test_how_to_search_shows_on_the_keyboard_too(browser, place_server):  # noqa: F811
    page = browser.new_page(viewport={"width": _WIDTH, "height": _HEIGHT})
    login(page, place_server)
    page.goto(f"{place_server}/packs")

    page.focus('.search-bar input[name="q"]')
    page.keyboard.press("Tab")

    expect(page.locator(".search-line .help-mark")).to_be_focused()
    expect(page.locator("#search-help-text")).to_be_visible()


def test_the_box_takes_a_click_under_the_open_help(browser, place_server):  # noqa: F811
    """The bridge from the mark to its text lies under the mark alone:
    the bottom of the box, beside it, still takes the click."""
    page = browser.new_page(viewport={"width": _WIDTH, "height": _HEIGHT})
    login(page, place_server)
    page.goto(f"{place_server}/packs")
    page.hover(".search-line .help-mark")
    box = page.locator('.search-bar input[name="q"]').bounding_box()

    hit = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y).getAttribute('name')",
        [box["x"] + box["width"] - 30, box["y"] + box["height"] - 3],
    )

    assert hit == "q"
