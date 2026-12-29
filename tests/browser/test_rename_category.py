"""*Rename…* on the Categories page in a browser: the pop-up answers as the name is
typed, the page shows how far the rename is and then what it did, and while it runs
what cannot run beside it is greyed out on every page with the reason, and given
back after. What the pop-up says is tests/unit/test_webui_rename_category.py's.
"""

from __future__ import annotations

import threading

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d.execution import content_index, rename_category
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

REASON = "Not while this runs: a category being renamed."


@pytest.fixture
def server(tmp_path):
    config = _config(tmp_path)
    for category, pack in (("Military", "Tank"), ("Military", "Jeep"), ("Toys", "Robot")):
        folder = config.stl_out_path / category / pack
        folder.mkdir(parents=True)
        (folder / "a.stl").write_bytes(b"\0" * 1000)
    reconcile_library(config)
    content_index.index_library(config)
    base, stop = _serve(config)
    yield base
    stop()


@pytest.fixture
def context(browser, server):
    context = browser.new_context(viewport={"width": 1280, "height": 800}, base_url=server)
    first = context.new_page()
    login(first, server)
    first.close()
    yield context
    context.close()


@pytest.fixture
def open_page(context):
    errors = []

    def opened(url):
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(url)
        return page

    yield opened
    assert errors == []


@pytest.fixture
def held_up(monkeypatch):
    """A rename that waits, once it has begun, until it is let go."""
    began, go = threading.Event(), threading.Event()
    really = rename_category.rename

    def waits(*args, **kwargs):
        began.set()
        assert go.wait(30)
        return really(*args, **kwargs)

    monkeypatch.setattr(rename_category, "rename", waits)
    yield began, go
    go.set()


def _popup(page):
    page.get_by_role("link", name="Rename Military").click()
    return page.get_by_role("dialog", name="Rename “Military”")


def test_the_popup_answers_as_the_name_is_typed(open_page):
    page = open_page("/admin/categories")
    popup = _popup(page)
    box, says = popup.get_by_label("New name"), popup.locator("#category-says")
    # The old name is there, marked, so typing replaces it.
    expect(box).to_be_focused()
    expect(box).to_have_value("Military")
    page.keyboard.type("_unsorted", delay=30)
    expect(says).to_contain_text("“_UNSORTED” is for packs without a category. Type another name.")
    expect(box).to_have_value("_unsorted")
    expect(box).to_be_focused()

    # Enter before it has answered is still refused, in the pop-up.
    with page.expect_response(lambda answer: answer.request.method == "POST"):
        page.keyboard.press("Enter")
    expect(box).to_have_attribute("aria-invalid", "true")
    expect(says).to_contain_text("“_UNSORTED” is for packs without a category. Type another name.")
    box.fill("War")
    expect(says).to_contain_text("2 packs move to “War”")
    popup.get_by_role("link", name="Cancel").click()
    expect(popup).to_have_count(0)
    expect(page.get_by_role("link", name="Military", exact=True)).to_be_visible()


def test_a_rename_shows_how_far_it_is_and_what_it_did(open_page, held_up):
    began, go = held_up
    page = open_page("/admin/categories")
    popup = _popup(page)
    popup.get_by_label("New name").fill("War")
    popup.get_by_role("button", name="Rename").click()
    assert began.wait(10)
    job = page.locator("#category-job")
    expect(job).to_contain_text("Renaming “Military” to “War”")
    for name in ("Rename Toys", "Hide Toys"):
        button = page.get_by_label(name, exact=True)
        expect(button).to_have_attribute("title", REASON)
        expect(button).to_be_disabled()
    # A greyed link opens nothing.
    page.get_by_label("Rename Toys").click(force=True)
    expect(page.get_by_role("dialog")).to_have_count(0)

    # A redraw of the table keeps them greyed.
    page.locator("label[for=show-files]").click()
    expect(page.locator("#show-files")).to_be_checked()
    expect(page.get_by_label("Rename Toys")).to_have_attribute("title", REASON)

    go.set()
    expect(job).to_contain_text("Renamed “Military” to “War”: 2 packs moved.")
    expect(page.get_by_role("link", name="War", exact=True)).to_be_visible()
    expect(page.get_by_label("Rename Toys")).not_to_have_attribute("aria-disabled", "true")
    expect(page.get_by_label("Hide Toys", exact=True)).to_be_enabled()


def test_other_pages_grey_out_what_waits_for_it(open_page, held_up):
    began, go = held_up
    categories = open_page("/admin/categories")
    imports, pack, packs = open_page("/admin/import"), open_page("/packs"), open_page("/packs")
    pack.get_by_role("link", name="Robot").first.click()
    prepare = imports.get_by_role("button", name="Prepare", exact=True)
    expect(prepare).to_be_enabled()
    tick = packs.locator("input[name=ids]").first
    tick.check()
    merge = packs.locator("button[formaction='/admin/packs/merge']")
    change = packs.locator("button[formaction='/admin/packs/category']")
    expect(change).to_be_enabled()

    popup = _popup(categories)
    popup.get_by_label("New name").fill("War")
    popup.get_by_role("button", name="Rename").click()
    assert began.wait(10)

    for page in (imports, pack, packs):
        page.evaluate("htmx.trigger(document.body, 'activity-changed')")
    expect(prepare).to_be_disabled()
    expect(prepare).to_have_attribute("title", REASON)
    rename = pack.locator("a.button[href$='/rename']")
    expect(rename).to_have_attribute("aria-disabled", "true")
    where = pack.url
    rename.click(force=True)
    assert pack.url == where
    expect(change).to_be_disabled()
    expect(change).to_have_attribute("title", REASON)

    go.set()
    expect(categories.locator("#category-job")).to_contain_text("2 packs moved")
    for page in (imports, pack, packs):
        page.evaluate("htmx.trigger(document.body, 'activity-changed')")
    expect(prepare).to_be_enabled()
    expect(prepare).not_to_have_attribute("title", REASON)
    expect(rename).not_to_have_attribute("aria-disabled", "true")
    expect(change).to_be_enabled()
    # Merge needs two: it was grey before, and is again.
    expect(merge).to_be_disabled()
