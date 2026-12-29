"""The Filaments page's search box, its two views and Export.

What only a browser shows: typing swaps the list and the controls under
the box while the box keeps its text, a control writes the box, and Back
puts the box back with the list it was drawn for. A View chip redraws
the list as cards and leaves the address as it was, and a page put back
from history in the other view is read again. Export downloads what a
search left, its days and its name in the browser's time zone. The page
reads a fake Spoolman over HTTP (tests/conftest.py, `fake_spoolman`),
stocked as the unit tests' is.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.browser.conftest import _config, _serve, login
from tests.unit.test_filaments import _spool, _stocked
from omnichest3d import library_db

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def _serving(tmp_path, spoolman):
    config = dataclasses.replace(_config(tmp_path), spoolman_url=spoolman.url)
    config.config_path.mkdir(parents=True)
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    conn.close()
    return _serve(config)


@pytest.fixture
def filament_server(tmp_path, fake_spoolman):
    spoolman = fake_spoolman()
    _stocked(spoolman)
    base, stop = _serving(tmp_path, spoolman)
    yield base
    stop()


@pytest.fixture
def long_line_server(tmp_path, fake_spoolman):
    """The same stock, the Opened spool marked Dry first and kept
    somewhere long enough for its card's line to wrap."""
    spoolman = fake_spoolman()
    _stocked(spoolman)
    eryone = spoolman.filaments[1]
    spoolman.spools[2] = _spool(
        30, eryone, state="Opened", used=900.0, location="Shelf above the second printer",
        extra={"omnichest_dry_first": True},
    )  # fmt: skip
    base, stop = _serving(tmp_path, spoolman)
    yield base
    stop()


def _box(page):
    return page.locator('.filament-search input[name="q"]')


def _matching(page):
    return page.locator(".filament-matching")


def _names(page) -> list[str]:
    return page.locator("tr.filament-row td.filament-one").all_inner_texts()


def test_typing_swaps_the_list_and_the_controls_and_keeps_the_box(browser, filament_server):
    page = browser.new_page()
    login(page, filament_server)
    page.goto(f"{filament_server}/filaments")
    expect(_box(page)).to_have_value("state:!empty")
    expect(_matching(page)).to_have_text("2 matching.")

    _box(page).press("End")
    _box(page).press_sequentially(" material:ABS", delay=10)

    expect(page).to_have_url(re.compile(r"material%3AABS$"))
    expect(_matching(page)).to_have_text("1 matching.")
    assert "Black" in _names(page) and "Dark Purple" not in _names(page)
    expect(_box(page)).to_have_value("state:!empty material:ABS")
    expect(_box(page)).to_be_focused()
    # The controls came with the answer: Material shows what the box holds.
    expect(page.locator("#filament-material-select option:checked")).to_have_text("ABS (1)")


def test_a_control_writes_the_box_and_back_puts_both_back(browser, filament_server):
    page = browser.new_page()
    login(page, filament_server)
    page.goto(f"{filament_server}/filaments")

    page.select_option("#filament-brand-select", "Eryone")

    expect(_box(page)).to_have_value("state:!empty brand:Eryone")
    expect(_matching(page)).to_have_text("1 matching.")
    assert "Dark Purple" in _names(page)

    page.select_option("#filament-state-select", "")
    expect(_box(page)).to_have_value("brand:Eryone")
    expect(page.locator(".filament-state.is-empty")).to_have_count(1)

    page.go_back()
    expect(_box(page)).to_have_value("state:!empty brand:Eryone")
    expect(page.locator(".filament-state.is-empty")).to_have_count(0)


def test_back_after_typing_shows_the_box_the_list_was_drawn_for(browser, filament_server):
    page = browser.new_page()
    login(page, filament_server)
    page.goto(f"{filament_server}/filaments")
    _box(page).press("End")
    _box(page).press_sequentially(" eryone", delay=10)
    expect(_matching(page)).to_have_text("1 matching.")
    _box(page).press("End")
    _box(page).press_sequentially(" dryer", delay=10)
    expect(page).to_have_url(re.compile(r"dryer$"))

    page.go_back()

    expect(page).to_have_url(re.compile(r"eryone$"))
    expect(_box(page)).to_have_value("state:!empty eryone")
    expect(_matching(page)).to_have_text("1 matching.")


def _view(page):
    return page.locator("#filaments").get_attribute("data-view")


def test_a_view_chip_redraws_the_list_as_cards_and_leaves_the_address(browser, filament_server):
    page = browser.new_page()
    login(page, filament_server)
    page.goto(f"{filament_server}/filaments")
    _box(page).press("End")
    _box(page).press_sequentially(" eryone", delay=10)
    expect(page).to_have_url(re.compile(r"eryone$"))

    page.locator(".view-chips a", has_text="By color family").click()

    expect(page.locator(".filament-card")).to_have_count(1)
    expect(page.locator(".filament-family-heading")).to_have_text("Unknown 1")
    expect(page).to_have_url(re.compile(r"/filaments\?q=state%3A%21empty\+eryone$"))
    expect(_box(page)).to_have_value("state:!empty eryone")
    # The cards answer the box as the rows did.
    _box(page).press("End")
    _box(page).press_sequentially(" dryer", delay=10)
    expect(page).to_have_url(re.compile(r"dryer$"))
    expect(page.locator(".filament-card")).to_have_count(1)
    _box(page).fill("state:ordered")
    _box(page).press("Enter")
    expect(page.locator(".filament-card-name")).to_have_text(["Black"])


def test_back_to_a_page_drawn_in_the_other_view_reads_it_again(browser, filament_server):
    page = browser.new_page()
    login(page, filament_server)
    page.goto(f"{filament_server}/filaments")
    _box(page).press("End")
    _box(page).press_sequentially(" eryone", delay=10)
    expect(page).to_have_url(re.compile(r"eryone$"))
    page.locator(".view-chips a", has_text="By color family").click()
    expect(page.locator(".filament-card")).to_have_count(1)

    # Back to the page before the search, drawn as the List: the account
    # now says By color family, so it is drawn again in that view.
    page.go_back()

    expect(page).to_have_url(re.compile(r"/filaments$"))
    expect(page.locator(".filament-card")).to_have_count(2)
    assert _view(page) == "colour"
    expect(_box(page)).to_have_value("state:!empty")


#: Every width of the cards' grids from 320 px to 1,240 px: the labels and
#: the tool's short values on a card that break inside themselves at any,
#: and the most a card's text runs past its edge.
_SPLIT_AT_SOME_WIDTH = """() => {
  const split = new Set();
  let overflow = 0;
  const grids = document.querySelectorAll('.filament-cards');
  const labels = '.filament-card .filament-dry, .filament-card-line .filament-state, '
    + '.filament-card-line .filament-left, .filament-fact';
  for (let width = 320; width <= 1240; width += 4) {
    grids.forEach(grid => { grid.style.width = width + 'px'; });
    for (const el of document.querySelectorAll(labels)) {
      const line = parseFloat(getComputedStyle(el).lineHeight);
      if (el.getClientRects().length > 1 || el.getBoundingClientRect().height > 1.5 * line) {
        split.add(el.textContent.trim());
      }
    }
    for (const body of document.querySelectorAll('.filament-card-body')) {
      overflow = Math.max(overflow, body.scrollWidth - body.clientWidth);
    }
  }
  return {split: [...split], overflow: overflow};
}"""


def test_a_cards_labels_and_values_never_break_inside_themselves(browser, long_line_server):
    """A card's line wraps between its values, and at some widths it
    broke "Dry first" into "Dry" and "first". Where is free text, so a
    long one wraps rather than run past the card's edge."""
    page = browser.new_page()
    login(page, long_line_server)
    page.goto(f"{long_line_server}/filaments?view=colour")
    expect(page.locator(".filament-card .filament-dry")).to_have_count(1)

    assert page.evaluate(_SPLIT_AT_SOME_WIDTH) == {"split": [], "overflow": 0}


def test_export_downloads_what_the_search_left_named_for_the_browsers_day(browser, filament_server):
    """The link the search last drew, and the browser's time zone, which
    the click adds: Kiritimati is UTC+14, so most of the day its date is
    not the server's."""
    context = browser.new_context(timezone_id="Pacific/Kiritimati", accept_downloads=True)
    page = context.new_page()
    login(page, filament_server)
    page.goto(f"{filament_server}/filaments")
    _box(page).press("End")
    _box(page).press_sequentially(" eryone", delay=10)
    expect(_matching(page)).to_have_text("1 matching.")

    with page.expect_download() as info:
        page.locator("a.filament-export").click()

    download = info.value
    assert "q=state%3A%21empty+eryone" in download.url and "tz=Pacific%2FKiritimati" in download.url
    today = datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()
    assert download.suggested_filename == f"filaments-{today}.csv"
    with open(download.path(), encoding="utf-8", newline="") as handle:
        headings, *rows = list(csv.reader(io.StringIO(handle.read())))
    assert [dict(zip(headings, row, strict=True))["Name"] for row in rows] == ["Dark Purple"]
    expect(page).to_have_url(re.compile(r"eryone$"))
    context.close()
