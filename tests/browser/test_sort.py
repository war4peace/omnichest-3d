"""The pack list's sort lasts the session, however the reader gets back
to the list.

Before the fix three routes put the old order back, measured on the live
server: pressing Enter in the search box after changing the sort, any
dock action, and Back past the sort change. Each is a thing only a
browser does: a native form submit, the dock's return address written
by the page, and a page put back from the browser's memory.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: Oldest first, so date order (newest first) and name order disagree.
_NAMES = ["aardvark", "badger", "zebra"]


@pytest.fixture
def sort_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    for n, name in enumerate(_NAMES):
        dest = Path(config.stl_out_path) / "Animals" / name
        dest.mkdir(parents=True)
        (dest / f"{name}.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{name}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{name}.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        library_db.record_accepted_unit(conn, f"run-{n}", record, scan_pack(dest))
        time.sleep(0.01)  # distinct accepted_at, so date order is well defined
    conn.close()
    base, stop = _serve(config)
    yield base
    stop()


def _cards(page) -> list[str]:
    return [t.strip() for t in page.locator(".pack-card .pack-card-link").all_inner_texts()]


def _in_name_order(page) -> None:
    expect(page.locator(".sort-chips a.chip.is-on")).to_contain_text("Name")
    names = [c for c in _cards(page) if c]
    assert [n for n in names if n in _NAMES] == sorted(n for n in names if n in _NAMES), names


def _choose_name(page, base) -> None:
    page.click('.sort-chips a.chip:has-text("Name")')
    expect(page.locator(".sort-chips a.chip.is-on")).to_contain_text("Name")


def test_enter_in_the_search_box_keeps_the_chosen_sort(browser, sort_server):
    base = sort_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    expect(page.locator(".sort-chips a.chip.is-on")).to_contain_text("Date added")
    _choose_name(page, base)

    box = page.locator('.search-bar input[name="q"]')
    box.press_sequentially("a", delay=10)
    box.press("Enter")
    page.wait_for_load_state()

    _in_name_order(page)
    page.goto(f"{base}/packs")
    _in_name_order(page)


def test_a_dock_action_keeps_the_filter_and_the_sort(browser, sort_server):
    base = sort_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    _choose_name(page, base)
    page.locator('.search-bar input[name="q"]').press_sequentially("a", delay=10)
    expect(page).to_have_url(re.compile(r"/packs\?q=a$"))

    page.locator("input.pack-select").first.check()
    page.click('.dock button:has-text("★ Favorite")')
    page.wait_for_load_state()

    expect(page).to_have_url(re.compile(r"/packs\?q=a$"))
    expect(page.locator('.search-bar input[name="q"]')).to_have_value("a")
    _in_name_order(page)


def test_a_sort_chip_adds_no_step_and_back_shows_the_chosen_order(browser, sort_server):
    """The unfiltered list's snapshot was taken in date order; Back to it
    after choosing Name must not show it as it was."""
    base = sort_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    page.locator('.search-bar input[name="q"]').press_sequentially("a", delay=10)
    expect(page).to_have_url(re.compile(r"/packs\?q=a$"))
    _choose_name(page, base)
    expect(page).to_have_url(re.compile(r"/packs\?q=a$"))  # replaced, not pushed, and no sort in it

    page.go_back()
    expect(page).to_have_url(f"{base}/packs")
    page.wait_for_load_state()
    _in_name_order(page)


def test_back_to_a_list_from_before_the_change_shows_the_chosen_order(browser, sort_server):
    """A list page left for a pack, and come back to by Back three pages
    later - from the back/forward cache or the HTTP cache, in the order it
    was drawn in - is drawn again in the session's."""
    base = sort_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")                                   # drawn in date order
    page.locator(".pack-card .pack-card-link").first.click()
    page.wait_for_load_state()
    page.click('a:text-is("« Back to packs")')                   # a second list page
    page.wait_for_load_state()
    _choose_name(page, base)
    page.locator(".pack-card .pack-card-link").first.click()
    page.wait_for_load_state()

    page.go_back()   # the second list page
    page.wait_for_load_state()
    _in_name_order(page)
    page.go_back()   # the pack
    page.wait_for_load_state()
    page.go_back()   # the first list page, drawn before the change
    page.wait_for_load_state()
    page.wait_for_timeout(300)
    _in_name_order(page)
