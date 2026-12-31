"""Help: the ? of the top bar opens the manual at the page that fits, in a new
tab; a link leads to its section; the search answers while it is typed."""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def base(live_server):
    return live_server[0]


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    yield context.new_page()
    context.close()


def test_the_button_stands_last_and_opens_the_fitting_page_in_a_new_tab(page, base):
    login(page, base)
    page.goto(f"{base}/tags")
    lefts = page.eval_on_selector_all(
        ".nav > *", "all => all.filter(e => e.offsetWidth).map(e => [e.className, e.getBoundingClientRect().left])"
    )
    assert max(lefts, key=lambda each: each[1])[0] == "site-help"
    box, theme = (page.locator(name).bounding_box() for name in (".site-help", ".theme-button"))
    assert (box["width"], box["height"], box["y"]) == (theme["width"], theme["height"], theme["y"])

    with page.context.expect_page() as opened:
        page.click(".site-help")
    manual = opened.value
    manual.wait_for_load_state()
    assert manual.url.endswith("/help/organizing#rename-merge-and-delete-tags")
    assert page.url.endswith("/tags")
    expect(manual.locator(".manual-list [aria-current]")).to_have_text("Organizing packs")


def test_a_section_opens_at_its_heading_and_nothing_is_wider_than_the_page(page, base):
    page.goto(f"{base}/help/pack-page#colors")
    page.wait_for_function("Math.abs(document.getElementById('colors').getBoundingClientRect().top) < 60")
    for key in ("", "/organizing", "/settings", "/model-formats", "/installing"):
        page.goto(f"{base}/help{key}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), key


def test_the_search_answers_while_it_is_typed(page, base):
    page.goto(f"{base}/help/printers")
    box = page.locator(".manual-list input")
    box.press_sequentially("forgot password", delay=20)
    first = page.locator(".manual-found a").first
    expect(first).to_have_text("Accounts › The only admin forgot the password")
    expect(page.locator(".manual-list [aria-current]")).to_have_count(0)
    expect(box).to_be_focused()
    expect(box).to_have_value("forgot password")
    first.click()
    expect(page.locator("#the-only-admin-forgot-the-password")).to_be_in_viewport()
    page.go_back()
    expect(page.locator(".manual-found a").first).to_be_visible()
    page.locator(".manual-list input").fill("")
    expect(page.locator(".manual-page h1")).to_have_text("The OmniChest 3D manual")
