"""The Computers page's helper tabs in a browser: a click opens a platform's download with no reload
and hides the others, and Left, Right, Home and End move between the tabs; the
box stays as tall as its tallest panel, so the page below it never moves. Which
tab is open first, and what each panel holds, is
tests/unit/test_webui_helper_download.py's.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

LINUX = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:157.0) Gecko/20100101 Firefox/157.0"


@pytest.fixture
def served(tmp_path, built_helpers):
    """A server that has built all three helpers."""
    base, stop = _serve(_config(tmp_path))
    yield base
    stop()


def _open(page) -> list[str]:
    """Which tab says it is open, and which panels show."""
    selected = [t.inner_text() for t in page.locator('.helper-tab[aria-selected="true"]').all()]
    shown = [p.get_attribute("id") for p in page.locator(".helper-panel:visible").all()]
    return [*selected, *shown]


def test_a_click_on_a_tab_shows_that_platform_s_download(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900}, user_agent=LINUX)
    login(page, served)
    page.goto(f"{served}/computers")
    assert [t.inner_text() for t in page.locator(".helper-tab").all()] == ["Windows", "Linux", "Mac"]
    assert _open(page) == ["Linux", "helper-panel-linux"]
    expect(page.locator("text=Download the helper for Linux")).to_be_visible()
    expect(page.locator("text=Download the helper for Mac")).to_be_hidden()

    page.evaluate("window.notReloaded = true")
    page.click(".helper-tab >> text=Mac")
    assert _open(page) == ["Mac", "helper-panel-darwin"]
    expect(page.locator("text=Download the helper for Mac")).to_be_visible()
    expect(page.locator("#helper-terminal-command")).to_be_visible()
    expect(page.locator("text=Download the helper for Linux")).to_be_hidden()

    page.click(".helper-tab >> text=Windows")
    assert _open(page) == ["Windows", "helper-panel-windows"]
    expect(page.locator("#helper-sha256-windows")).to_have_text("a1" * 32)
    assert page.evaluate("window.notReloaded") is True


def test_the_arrow_keys_move_between_the_tabs(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900}, user_agent=LINUX)
    login(page, served)
    page.goto(f"{served}/computers")
    page.focus("#helper-tab-linux")

    page.keyboard.press("ArrowRight")
    assert _open(page) == ["Mac", "helper-panel-darwin"]
    expect(page.locator("#helper-tab-darwin")).to_be_focused()
    page.keyboard.press("ArrowRight")
    assert _open(page) == ["Windows", "helper-panel-windows"]
    page.keyboard.press("ArrowLeft")
    assert _open(page) == ["Mac", "helper-panel-darwin"]
    page.keyboard.press("Home")
    assert _open(page) == ["Windows", "helper-panel-windows"]
    page.keyboard.press("End")
    assert _open(page) == ["Mac", "helper-panel-darwin"]
    # Only the open tab is in the Tab order: Tab leaves the row.
    assert page.locator('.helper-tab:not([tabindex="-1"])').all_inner_texts() == ["Mac"]


def test_the_box_is_as_tall_as_its_tallest_panel_whichever_is_open(browser, served):
    """The sections below were pushed down and up as the tabs changed.
    The Mac's, with its Terminal command and six steps, is the tallest."""
    page = browser.new_page(viewport={"width": 1280, "height": 900}, user_agent=LINUX)
    login(page, served)
    page.goto(f"{served}/computers")
    below = page.locator("h3", has_text="Pair a computer")
    seen = {}
    for tab in ("Linux", "Windows", "Mac", "Linux"):
        page.click(f".helper-tab >> text={tab}")
        panel = page.locator(".helper-panel:visible")
        assert panel.count() == 1
        seen[tab] = (round(page.locator(".helper-download").bounding_box()["height"]),
                     round(below.bounding_box()["y"]), round(panel.bounding_box()["height"]))
    assert len({(box, y) for box, y, _ in seen.values()}) == 1, seen
    # Every panel takes the tallest's height, so none is cut off.
    assert len({height for _, _, height in seen.values()}) == 1, seen
    # The Windows panel's own content is shorter: the space is below it.
    page.click(".helper-tab >> text=Windows")
    steps = page.locator("#helper-panel-windows .helper-steps").bounding_box()
    panel = page.locator("#helper-panel-windows").bounding_box()
    assert steps["y"] + steps["height"] < panel["y"] + panel["height"] - 50
    # A panel not open is neither reached with Tab nor clicked through to.
    assert page.locator("#helper-panel-darwin").evaluate("p => getComputedStyle(p).visibility") == "hidden"
    # The Mac's panel lies over the Windows one, unseen; a click on the
    # Windows hash's Copy reaches that button, not the Mac's under it.
    hit = page.locator("#helper-panel-windows .helper-hash .button").evaluate(
        "b => { const r = b.getBoundingClientRect();"
        " return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === b; }"
    )
    assert hit
