"""The action dock's Show, in a real browser.

What only a browser can show: the list is the WHOLE selection - ticks
made in other categories, no longer on screen - and its x takes one pack
out of the one selection the dock, the cards and the list all read, so
the dock's count and the card's box change with it. The route's half is
tests/unit/test_webui_selection_view.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

PACKS = {
    "Warden Dragon": "Fantasy",
    "Castle Wall": "Fantasy",
    "bearing holder": UNSORTED_CATEGORY_NAME,
    "couch clamp": UNSORTED_CATEGORY_NAME,
}


@pytest.fixture
def packs_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    ids = {}
    for name, category in PACKS.items():
        dest = Path(config.stl_out_path) / category / name
        dest.mkdir(parents=True)
        (dest / "part.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{name}", display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        ids[name] = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    base, stop = _serve(config)
    yield base, ids
    stop()


def _count(page):
    return page.locator(".dock [data-selection-count]")


def _box(page, pack_id):
    return page.locator(f'input.pack-select[value="{pack_id}"]')


def _row(page, name):
    return page.locator(".modal .selection-list tbody tr", has_text=name)


def test_show_lists_the_whole_selection_and_takes_packs_out_of_it(browser, packs_server):
    base, ids = packs_server
    page = browser.new_page()
    login(page, base)
    # Two ticked in one category, one in another: the first two are no
    # longer on screen when Show is pressed.
    page.goto(f'{base}/packs?q=in:"Fantasy"')
    _box(page, ids["Warden Dragon"]).check()
    _box(page, ids["Castle Wall"]).check()
    page.goto(f'{base}/packs?q=in:"{UNSORTED_CATEGORY_NAME}"')
    _box(page, ids["bearing holder"]).check()
    expect(_count(page)).to_have_text("3")

    page.locator(".dock button.dock-show").click()

    expect(page.locator(".modal-title")).to_have_text("Selected packs")
    rows = page.locator(".modal .selection-list tbody tr")
    expect(rows).to_have_count(3)
    expect(rows.nth(0)).to_contain_text(f"bearing holder {UNSORTED_CATEGORY_NAME}")
    expect(rows.nth(1)).to_contain_text("Castle Wall Fantasy")
    expect(rows.nth(2)).to_contain_text("Warden Dragon Fantasy")
    expect(page.locator(".modal [data-selection-count]")).to_have_text("3")

    # One that is not on screen: the list and the dock both drop it.
    _row(page, "Warden Dragon").locator("button.selection-remove").click()
    expect(rows).to_have_count(2)
    expect(_count(page)).to_have_text("2")
    expect(page.locator(".modal [data-selection-count]")).to_have_text("2")
    # Focus moved on to a remaining row's x, not back to the page.
    expect(page.locator(".modal button.selection-remove:focus")).to_have_count(1)

    # One that is: its card's box is unticked under the pop-up.
    _row(page, "bearing holder").locator("button.selection-remove").click()
    expect(_count(page)).to_have_text("1")
    expect(_box(page, ids["bearing holder"])).not_to_be_checked()

    page.keyboard.press("Escape")
    expect(page.locator(".modal")).to_have_count(0)
    expect(_count(page)).to_have_text("1")

    # The last one out: the list says so, and Show has nothing to show.
    page.locator(".dock button.dock-show").click()
    expect(rows).to_have_count(1)
    _row(page, "Castle Wall").locator("button.selection-remove").click()
    expect(page.locator(".modal [data-selection-empty]")).to_be_visible()
    expect(page.locator(".modal [data-selection-any]")).to_be_hidden()
    page.locator('.modal a:has-text("Close")').click()
    expect(page.locator(".modal")).to_have_count(0)
    expect(_count(page)).to_have_text("0")
    expect(page.locator(".dock button.dock-show")).to_be_disabled()


def test_show_takes_a_pack_that_has_gone_out_of_the_count(browser, packs_server):
    base, ids = packs_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    _box(page, ids["couch clamp"]).check()
    # A pack deleted or merged away since it was ticked: its id is still
    # in the selection, and the dock still counts it.
    page.evaluate(
        "() => { var ids = JSON.parse(sessionStorage.getItem('omnichest.selection'));"
        " ids.push('999999'); sessionStorage.setItem('omnichest.selection', JSON.stringify(ids)); }"
    )
    page.reload()
    expect(_count(page)).to_have_text("2")

    page.locator(".dock button.dock-show").click()

    expect(page.locator(".modal .selection-list tbody tr")).to_have_count(1)
    expect(page.locator(".modal")).to_contain_text("1 of the packs you had selected is no longer in the library")
    expect(_count(page)).to_have_text("1")
    expect(page.locator(".modal [data-selection-count]")).to_have_text("1")
