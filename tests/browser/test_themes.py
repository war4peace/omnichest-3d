"""The theme menu in the top bar: a choice changes the page at once, is
kept on the account, and the 3D view's grid follows it."""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")


def _background(page) -> str:
    return page.evaluate("() => getComputedStyle(document.body).backgroundColor")


def _choose(page, label):
    page.click(".theme-button")
    page.click(f'.theme-menu .theme-choice:has-text("{label}")')
    page.wait_for_function(
        "label => document.querySelector('.theme-menu').hidden"
        " && document.querySelector('.theme-choice[aria-checked=\"true\"]').textContent.trim() === label",
        arg=label,
    )


def test_a_theme_chosen_in_the_top_bar_changes_the_page_at_once_and_is_kept(browser, live_server):
    base, pack_id, _model_id = live_server
    context = browser.new_context(color_scheme="light")
    page = context.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    light = _background(page)
    assert light == "rgb(245, 243, 239)"

    page.click(".theme-button")
    menu = page.locator(".theme-menu")
    assert menu.is_visible()
    assert [c.strip() for c in menu.locator(".theme-choice").all_inner_texts()] == [
        "Light", "Dark", "Same as this computer",
    ]
    # A click outside closes it, and nothing is chosen.
    page.click("main")
    assert not menu.is_visible()

    _choose(page, "Dark")
    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
    assert _background(page) == "rgb(23, 24, 28)"
    assert page.get_attribute(".theme-button", "title") == "Theme: Dark"

    # Kept on the account: a reload, and another page, are dark too.
    page.reload()
    assert _background(page) == "rgb(23, 24, 28)"
    page.goto(f"{base}/packs")
    assert _background(page) == "rgb(23, 24, 28)"

    _choose(page, "Light")
    assert _background(page) == light
    context.close()


def test_same_as_this_computer_follows_the_computer(browser, live_server):
    base, _pack_id, _model_id = live_server
    context = browser.new_context(color_scheme="dark")
    page = context.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    assert page.evaluate("() => document.documentElement.dataset.theme") == "system"
    assert _background(page) == "rgb(23, 24, 28)"
    page.emulate_media(color_scheme="light")
    assert _background(page) == "rgb(245, 243, 239)"
    # The browser's own controls follow it too.
    page.emulate_media(color_scheme="dark")
    assert page.evaluate("() => getComputedStyle(document.documentElement).colorScheme") == "dark"
    _choose(page, "Light")
    assert _background(page) == "rgb(245, 243, 239)"
    context.close()


def _grid_colour(page, base, pack_id, model_id):
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)
    return page.evaluate(
        "() => Array.from(document.getElementById('viewer-root')"
        ".viewer.grid.geometry.attributes.color.array.slice(0, 3))"
    )


def test_the_3d_views_grid_is_drawn_in_the_themes_line_colour(browser, live_server):
    base, pack_id, model_id = live_server
    context = browser.new_context(color_scheme="light")
    page = context.new_page()
    login(page, base)
    light = _grid_colour(page, base, pack_id, model_id)
    _choose(page, "Dark")
    dark = _grid_colour(page, base, pack_id, model_id)
    context.close()
    assert sum(dark) < sum(light), f"light {light}, dark {dark}"
