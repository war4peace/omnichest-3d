"""The Categories page in a browser (webui/categories.py): the switch, a
heading and Hide redraw the list in place, with no new page and the
scroll kept, and the switch and the headings stay in view. What is
counted, and the order, are tests/unit/test_webui_categories.py's. Drawn
at a desktop width.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def categories_server(tmp_path):
    """Forty categories, more than the window holds. The first by name has
    one large file, and the last three small ones."""
    config = _config(tmp_path)
    for number in range(40):
        pack = config.stl_out_path / f"Category {number:02}" / f"Pack {number:02}"
        pack.mkdir(parents=True)
        (pack / "a.stl").write_bytes(b"\0" * (9_000_000 if number == 0 else 1000))
        if number == 39:
            for name in ("b.stl", "c.stl"):
                (pack / name).write_bytes(b"\0" * 1000)
    reconcile_library(config)
    content_index.index_library(config)
    app = create_app(config)
    base, stop = _serve(config, app)
    yield base, app
    stop()


@pytest.fixture
def page(browser, categories_server):
    categories_server, app = categories_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.script_errors = []
    page.library_lock = app.state.library_lock
    page.on("pageerror", lambda error: page.script_errors.append(str(error)))
    login(page, categories_server)
    page.goto(f"{categories_server}/admin/categories")
    # Set on the page as drawn: a new page would not have it.
    page.evaluate("window.sameCategoriesPage = true")
    yield page
    assert page.evaluate("window.sameCategoriesPage") is True
    assert page.script_errors == []
    page.close()


def _names(page):
    return page.locator(".cat-table tbody td:nth-child(2) a").all_inner_texts()


def test_the_switch_and_a_heading_redraw_the_list_in_place(page):
    first = page.locator(".cat-table tbody tr").first
    total = first.locator(".cat-total")
    expect(total).to_have_text("1")

    page.locator("label[for=show-space]").click()
    expect(total).to_have_text("9.00 MB")
    expect(page.locator("#show-space")).to_be_checked()
    assert page.url.endswith("/admin/categories?show=space")

    # The arrow keys go on from the choice just made, which a redraw that
    # lost the focus would stop.
    page.keyboard.press("ArrowLeft")
    expect(total).to_have_text("1")
    expect(page.locator("#show-files")).to_be_checked()
    expect(page.locator("#show-files")).to_be_focused()

    page.get_by_role("link", name="Total").click()
    expect(first).to_contain_text("Category 39")
    expect(page.get_by_role("columnheader", name="Total")).to_have_attribute("aria-sort", "descending")
    assert page.url.endswith("show=files&sort=total")
    assert _names(page)[-1] == "_UNSORTED"

    # The address says both, so a reload is the same list.
    before = _names(page)
    page.reload()
    page.evaluate("window.sameCategoriesPage = true")
    assert _names(page) == before
    expect(page.locator("#show-files")).to_be_checked()


def test_hide_changes_its_row_and_leaves_the_list_where_it_is(page):
    page.get_by_role("link", name="Category ↑").click()  # the other way round
    expect(page.locator(".cat-table tbody tr").first).to_contain_text("Category 39")
    row = page.locator(".cat-table tbody tr", has_text="Category 05")
    row.scroll_into_view_if_needed()
    scrolled = page.evaluate("scrollY")
    assert scrolled > 0

    row.get_by_role("button", name="Hide Category 05").click()
    expect(row.locator(".cat-hidden")).to_have_text("Yes")
    expect(row.get_by_role("button", name="Unhide Category 05")).to_be_focused()
    assert page.evaluate("scrollY") == scrolled
    assert page.url.endswith("sort=-name")
    expect(page.locator(".cat-hidden", has_text="Yes")).to_have_count(1)

    row.get_by_role("button", name="Unhide Category 05").click()
    expect(row.locator(".cat-hidden")).to_have_text("No")


def test_a_hide_refused_far_down_the_list_says_why_in_view(page):
    """The button is greyed once the top bar knows of the rename, which
    takes it up to 30 seconds: pressed before that."""
    assert page.library_lock.take_alone(lib_lock.CATEGORY_RENAME) is None
    row = page.locator(".cat-table tbody tr", has_text="Category 38")
    row.scroll_into_view_if_needed()
    scrolled = page.evaluate("scrollY")
    assert scrolled > 0

    row.get_by_role("button", name="Hide Category 38").click()

    said = page.locator(".cat-tools .job-busy")
    expect(said).to_contain_text("(a category being renamed). Nothing was changed.")
    expect(said).to_be_in_viewport(ratio=1)
    tools, box = page.locator(".cat-tools").bounding_box(), said.bounding_box()
    assert tools["y"] <= box["y"] and box["y"] + box["height"] <= tools["y"] + tools["height"]
    assert page.evaluate("scrollY") == scrolled
    expect(row.locator(".cat-hidden")).to_have_text("No")
    page.library_lock.release(lib_lock.CATEGORY_RENAME)


def test_the_switch_and_the_headings_stay_in_view(page):
    page.evaluate("window.scrollTo(0, 900)")
    tools = page.locator(".cat-tools").bounding_box()
    heading = page.get_by_role("columnheader", name="Total").bounding_box()
    assert round(tools["y"]) == 0
    assert round(heading["y"]) == round(tools["y"] + tools["height"])
    assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
    # And they are what the pointer meets there, not a row passing under.
    page.get_by_role("link", name="Total").click()
    expect(page.get_by_role("columnheader", name="Total")).to_have_attribute("aria-sort", "descending")
