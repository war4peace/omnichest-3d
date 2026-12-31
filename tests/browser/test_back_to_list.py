"""A pack page's "« Back to packs" returns to the list the reader came
from.

Reported: choose Household in the category menu, open Tealights
Dispenser, follow "« Back to packs" - and land on the whole library, which
is what the header's title is for. The list the reader left is only known
to the browser: a search, a chip or a letter changes the address without
the server drawing a page, so every one of these is a browser test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

_PACKS = [
    ("Household", "Tealights Dispenser"),
    ("Household", "Soap Dish"),
    ("Fantasy", "Knight"),
]


@pytest.fixture
def library_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    for n, (category, name) in enumerate(_PACKS):
        dest = Path(config.stl_out_path) / category / name
        dest.mkdir(parents=True)
        (dest / "part.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{n}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{n}.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        library_db.record_accepted_unit(conn, f"run-{n}", record, scan_pack(dest))
    conn.close()
    base, stop = _serve(config)
    yield base
    stop()


def _cards(page) -> list[str]:
    return sorted(page.locator(".pack-card .pack-name").all_inner_texts())


def _household(page, base) -> str:
    """The list with Household chosen in the category menu; its address."""
    page.goto(f"{base}/packs")
    page.select_option("#category-select", "Household")
    page.wait_for_load_state()
    expect(page.locator(".pack-card")).to_have_count(2)
    return page.url


def _back_to_packs(page) -> None:
    page.click('a:text-is("« Back to packs")')
    page.wait_for_load_state()


def _middle_clicked(context, page, selector):
    """The tab a middle-click opens. Headless Chromium now and then opens
    none, though the page gets the whole click: 2 of 160 on a page of one
    bare link, 10 of 140 on the list, with several browsers running at
    once. Or it opens one that stays blank, though the server has answered
    its request with a 200: 7 of 40, ten browsers at once. So it is clicked
    again."""
    for _ in range(4):
        try:
            with context.expect_page(timeout=5000) as opened:
                page.click(selector, button="middle")
        except sync_api.TimeoutError:
            continue
        tab = opened.value
        try:
            tab.wait_for_url(lambda address: address != "about:blank", timeout=5000)
            return tab
        except sync_api.TimeoutError:
            tab.close()
    raise AssertionError("four middle-clicks opened no tab")


def test_back_to_packs_returns_to_the_chosen_category(browser, library_server):
    base = library_server
    page = browser.new_page()
    login(page, base)
    household = _household(page, base)
    page.click('.pack-card-link:has-text("Tealights Dispenser")')
    page.wait_for_load_state()

    _back_to_packs(page)

    expect(page).to_have_url(household)
    assert _cards(page) == ["Soap Dish", "Tealights Dispenser"]
    expect(page.locator("#category-select")).to_have_value("Household")


def test_back_to_packs_keeps_a_search_typed_after_the_page_loaded(browser, library_server):
    """The search swaps the list and pushes its address; nothing is drawn
    that the pack page could read it from."""
    base = library_server
    page = browser.new_page()
    login(page, base)
    _household(page, base)
    box = page.locator('.search-bar input[name="q"]')
    box.press("End")
    box.press_sequentially(" soap", delay=10)
    expect(page.locator(".pack-card")).to_have_count(1)
    searched = page.url
    page.click('.pack-card-link:has-text("Soap Dish")')
    page.wait_for_load_state()

    _back_to_packs(page)

    expect(page).to_have_url(searched)
    assert _cards(page) == ["Soap Dish"]


def test_back_to_packs_from_a_pack_not_opened_from_a_list(browser, library_server):
    """A pack reached from an admin page, another pack or a bookmark: the
    link goes to the list this tab last showed. Typed rather than clicked
    here, so the browser names no page it came from, and the list is left
    for another page first, so no pack was ever opened from it."""
    base = library_server
    page = browser.new_page()
    login(page, base)
    household = _household(page, base)
    page.goto(f"{base}/account")
    page.goto(f"{base}/packs/2")
    expect(page.locator("h2")).to_have_text("Soap Dish")

    _back_to_packs(page)

    expect(page).to_have_url(household)


def test_back_to_packs_in_a_new_tab_returns_to_the_list_that_opened_it(browser, library_server):
    base = library_server
    context = browser.new_context()
    page = context.new_page()
    login(page, base)
    household = _household(page, base)
    tab = _middle_clicked(context, page, '.pack-card-link:has-text("Tealights Dispenser")')
    tab.wait_for_load_state()

    _back_to_packs(tab)

    expect(tab).to_have_url(household)
    context.close()


def test_back_to_packs_with_no_list_behind_it_is_the_whole_library(browser, library_server):
    base = library_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/1")

    _back_to_packs(page)

    expect(page).to_have_url(f"{base}/packs")
    assert len(_cards(page)) == 3


def test_the_merge_page_returns_to_the_list_its_packs_were_ticked_on(browser, library_server):
    """The merge form is reached from the dock, on a list. Walked through
    its confirmation and back, so the page before it is not the list."""
    base = library_server
    page = browser.new_page()
    login(page, base)
    household = _household(page, base)
    for box in page.locator("input.pack-select").all():
        box.check()
    page.click('.dock button:has-text("Merge")')
    page.wait_for_load_state()
    page.fill('input[name="folder_name"]', "Bathroom")
    page.click('.merge-form button[type="submit"]')
    page.wait_for_load_state()
    expect(page.locator("h2")).to_contain_text("Bathroom")
    page.click('a:text-is("Back")')
    page.wait_for_load_state()
    expect(page.locator("h2")).to_have_text("Merge 2 packs into one")

    _back_to_packs(page)

    expect(page).to_have_url(household)


def test_the_merge_page_sends_a_short_selection_back_to_its_list(browser, library_server):
    base = library_server
    page = browser.new_page()
    login(page, base)
    household = _household(page, base)
    page.goto(f"{base}/admin/packs/merge?ids=1")

    page.click('a:text-is("packs page")')
    page.wait_for_load_state()

    expect(page).to_have_url(household)
