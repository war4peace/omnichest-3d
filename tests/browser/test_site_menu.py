"""The top bar.

A white checkmark while nothing runs; a small menu button, the
"hamburger", with Favorites, Wishlist, Tags, Prints, Printers,
Computers, Admin, Account, Logout and Restart under it; and the theme
selector to its right. What lines up and what stays inside the window is
the browser's to work out.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d.webui.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: Filaments joined between Prints and Printers, an admin's while no
#: Spoolman address is set.
ENTRIES = [
    "Favorites", "Wishlist", "Tags", "Prints", "Filaments", "Printers", "Computers", "Admin", "Account", "Logout",
    "Restart",
]  # fmt: skip
WHITE = "rgb(255, 255, 255)"


@pytest.fixture
def served(tmp_path):
    app = create_app(_config(tmp_path, free_space_floor_gb=0.0))
    base, stop = _serve(app.state.config, app)
    yield base
    stop()


def _box(locator) -> dict:
    return locator.bounding_box()


def _entries(page) -> list[str]:
    return [text.strip() for text in page.locator(".site-menu-list").locator("a, button").all_inner_texts()]


@pytest.mark.parametrize("width", [1280, 1920])
def test_the_bar_is_a_white_tick_the_menu_the_theme_and_help_in_that_order(browser, served, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, served)
    page.goto(f"{served}/packs")

    tick = page.locator("#activity .activity-button")
    menu = page.locator(".site-menu-button")
    theme = page.locator(".theme-button")
    expect(tick).to_have_text("✓")
    expect(page.locator(".activity-idle")).to_have_css("color", WHITE)
    expect(menu).to_have_attribute("title", "Logged in as owner")
    # Nothing else is in the bar while the menu is shut.
    assert page.locator(".site-header a:visible").all_inner_texts() == ["OmniChest 3D", "?"]
    assert not page.locator(".site-menu-list").is_visible()

    boxes = [_box(tick), _box(menu), _box(theme), _box(page.locator(".site-help"))]
    for box in boxes[1:]:
        assert box["width"] == pytest.approx(boxes[0]["width"], abs=0.5)
        assert box["height"] == pytest.approx(boxes[0]["height"], abs=0.5)
        assert box["y"] == pytest.approx(boxes[0]["y"], abs=0.5)
    assert boxes[0]["x"] + boxes[0]["width"] < boxes[1]["x"]
    assert boxes[1]["x"] + boxes[1]["width"] < boxes[2]["x"]
    assert boxes[2]["x"] + boxes[2]["width"] < boxes[3]["x"]
    assert boxes[3]["x"] + boxes[3]["width"] <= width


@pytest.mark.parametrize("width", [1280, 1920])
def test_the_menu_holds_every_page_in_order_inside_the_window(browser, served, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, served)
    page.goto(f"{served}/packs")

    page.click(".site-menu-button")

    listing = page.locator(".site-menu-list")
    expect(listing).to_be_visible()
    assert _entries(page) == ENTRIES
    box = _box(listing)
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    # One entry a line, Restart set apart under Logout.
    rows = [_box(entry) for entry in listing.locator("a, button").all()]
    assert all(a["y"] + a["height"] <= b["y"] for a, b in zip(rows, rows[1:], strict=False))
    assert rows[-1]["y"] - (rows[-2]["y"] + rows[-2]["height"]) >= 6

    page.click(".site-menu-list a:text-is('Tags')")
    page.wait_for_url(f"{served}/tags")


def test_the_menu_closes_on_a_click_outside_on_escape_and_for_the_theme(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/packs")
    listing = page.locator(".site-menu-list")

    page.click(".site-menu-button")
    expect(listing).to_be_visible()
    page.click("main")
    expect(listing).to_be_hidden()

    page.click(".site-menu-button")
    page.keyboard.press("Escape")
    expect(listing).to_be_hidden()
    expect(page.locator(".site-menu-button")).to_be_focused()

    # One of the bar's menus at a time, either way round.
    page.click(".site-menu-button")
    page.click(".theme-button")
    expect(listing).to_be_hidden()
    expect(page.locator(".theme-menu")).to_be_visible()
    page.click(".site-menu-button")
    expect(page.locator(".theme-menu")).to_be_hidden()
    expect(listing).to_be_visible()


def test_the_menus_and_the_panel_open_inside_the_window(browser, served):
    """The theme menu and the progress control's panel opened rightwards
    from where they were, the middle of the bar; at its right edge they
    open leftwards."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/packs")

    page.click(".theme-button")
    theme = _box(page.locator(".theme-menu"))
    assert theme["x"] >= 0 and theme["x"] + theme["width"] <= 1280

    page.click("#activity .activity-button")
    page.wait_for_selector("#activity-panel:not([hidden])")
    panel = _box(page.locator("#activity-panel"))
    assert panel["x"] >= 0 and panel["x"] + panel["width"] <= 1280


def test_logout_is_in_the_menu(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/packs")

    page.click(".site-menu-button")
    page.click(".site-menu-list button:text-is('Logout')")

    page.wait_for_url(f"{served}/login*")
    assert page.locator(".site-menu").count() == 0


def test_without_javascript_the_menu_still_opens(browser, served):
    """A <details>: the pages are reached with scripts off too."""
    context = browser.new_context(java_script_enabled=False, viewport={"width": 1280, "height": 900})
    page = context.new_page()
    login(page, served)
    page.goto(f"{served}/packs")

    page.click(".site-menu-button")

    expect(page.locator(".site-menu-list")).to_be_visible()
    assert _entries(page) == ENTRIES
    context.close()
