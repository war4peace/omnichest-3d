"""A library's statistics page in a browser (webui/charts.py,
templates/_charts.html): the sections open in place, *Count / Space*
changes every chart with no new page, a slice, or a month of *Growth*,
under the pointer says what it is, a number opens the packs it counts, and
*Repeated files* comes once the page is drawn. The figures are
tests/unit/test_library_statistics.py's, test_library_growth.py's,
test_library_packs_statistics.py's and test_library_repeated_files.py's.
Drawn at a desktop width.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_db import statistics

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def statistics_server(tmp_path):
    """Three small pictures and one large model: a quarter of the files,
    and nearly all of the space. They came this month, into a library
    counted since the last one, when it was empty."""
    config = _config(tmp_path)
    pack = config.stl_out_path / "_UNSORTED" / "Pack"
    pack.mkdir(parents=True)
    (pack / "a.stl").write_bytes(b"solid a\n" + b" " * 9000 + b"endsolid a\n")
    for name in ("b.jpg", "c.jpg", "d.jpg"):
        (pack / name).write_bytes(name.encode() * 60)
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    statistics.save_totals(conn, 1, date.today().replace(day=1) - timedelta(days=1))
    conn.close()
    content_index.index_library(config)
    base, stop = _serve(config)
    yield base
    stop()


def test_the_switch_changes_every_chart_and_a_slice_says_what_it_is(browser, statistics_server):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, statistics_server)
    page.goto(f"{statistics_server}/admin/libraries/1/statistics")
    # Set on the page as drawn: a new page would not have it.
    page.evaluate("window.sameStatisticsPage = true")
    files = page.locator("#stats-files")
    sizes = page.locator("#stats-model-sizes")

    expect(page.locator(".chart-pair:visible")).to_have_count(0)
    files.locator("summary").first.click()
    sizes.locator("summary").first.click()
    expect(page.locator(".chart-pair:visible")).to_have_count(2)
    expect(page.locator(".by-count:visible")).to_have_count(2)
    expect(page.locator(".by-space:visible")).to_have_count(0)
    expect(files.locator(".by-count text")).to_have_text(["25.0%", "75.0%"])

    page.get_by_text("Space", exact=True).first.click()
    expect(page.locator(".by-space:visible")).to_have_count(2)
    expect(page.locator(".by-count:visible")).to_have_count(0)
    # The table keeps both, and the one the chart is drawn from stands out.
    weight = "cell => getComputedStyle(cell).fontWeight"
    assert files.locator("td.of-space").first.evaluate(weight) == "600"
    assert files.locator("td.of-count").first.evaluate(weight) == "400"

    # The model's slice, low on the right of the pie.
    pie = files.locator(".by-space")
    pie.hover(position={"x": 150, "y": 190})
    note = page.locator(".chart-note")
    expect(note).to_contain_text("Models")
    expect(note).to_contain_text("Files: 1 (25.0%)")
    expect(files.locator("tr.is-pointed")).to_contain_text("Models")
    page.mouse.move(1200, 20)
    expect(note).to_have_count(0)
    expect(files.locator("tr.is-pointed")).to_have_count(0)

    # The arrow keys move the choice, as in any pair of radio buttons.
    page.locator("#stats-by-space").focus()
    page.keyboard.press("ArrowLeft")
    expect(page.locator(".by-count:visible")).to_have_count(2)

    assert page.evaluate("window.sameStatisticsPage") is True
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_a_month_under_the_pointer_says_what_came_and_went(browser, statistics_server):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, statistics_server)
    page.goto(f"{statistics_server}/admin/libraries/1/statistics")
    growth = page.locator("#stats-growth")
    growth.locator("summary").first.click()
    expect(growth.locator(".chart-change:visible")).to_have_text(["0", "+4"])

    # The second of two months, well above its bar.
    chart = growth.locator(".chart-bars:visible")
    box = chart.bounding_box()
    chart.hover(position={"x": box["width"] * 0.7, "y": 12})
    note = page.locator(".chart-note")
    expect(note.locator("strong")).to_contain_text("so far")
    expect(note.locator("p")).to_have_text([
        re.compile("so far$"), "Models: +1", "Images: +3", "Print files: 0", "Other files: 0", "Change: +4", "Total: 4",
    ])
    expect(note.locator(".chart-swatch")).to_have_count(4)
    # Over the bar itself it is the same month.
    chart.hover(position={"x": box["width"] * 0.77, "y": box["height"] * 0.6})
    expect(note).to_contain_text("Total: 4")

    # The note reads the table of the chart on show, and the fold holds it.
    page.get_by_text("Space", exact=True).first.click()
    expect(growth.locator("table:visible")).to_have_count(0)
    growth.get_by_text("As a table").click()
    expect(growth.locator("table:visible")).to_have_count(1)
    chart.hover(position={"x": box["width"] * 0.7, "y": 12})
    expect(note).to_contain_text("Models: +9.02 KB")
    expect(growth.locator("tr.is-pointed:visible")).to_contain_text("so far")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_bars_are_in_their_rows_and_a_number_opens_its_packs(browser, statistics_server):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, statistics_server)
    page.goto(f"{statistics_server}/admin/libraries/1/statistics")
    for section in ("packs", "categories", "details"):
        page.locator(f"#stats-{section} > summary").click()

    # One table of each, by count; the bars of every one start at one place.
    tables = page.locator(".chart-rows:visible")
    expect(tables).to_have_count(3)
    bars = [tables.nth(n).locator("td > div").first.bounding_box() for n in range(3)]
    assert len({round(bar["x"]) for bar in bars}) == 1 and all(bar["width"] > 200 for bar in bars)
    assert all(bar["height"] == 14 for bar in bars)
    # No pack has a tag: the whole is drawn, with nothing in it.
    tags = page.locator("#stats-details tr:visible", has_text="Tags")
    expect(tags.locator(".chart-track")).to_be_visible()
    expect(tags.locator(".chart-track > div")).to_have_count(0)

    page.get_by_text("Space", exact=True).first.click()
    expect(tables).to_have_count(3)
    expect(page.locator("#stats-details th:visible")).to_contain_text(["Space of those without"])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.get_by_text("Count", exact=True).first.click()
    tags.get_by_role("link", name="1", exact=True).click()
    expect(page.locator("input[type=search][name=q]")).to_have_value(re.compile("^library:\\S+ tagged:no$"))
    expect(page.locator("#library")).to_contain_text("Pack")


def _held_back(page, server: str) -> list:
    """The page opened with its request for *Repeated files* kept waiting:
    the requests kept."""
    kept: list = []
    page.route("**/statistics/repeated-files", lambda route: kept.append(route))
    with page.expect_request("**/statistics/repeated-files"):
        page.goto(f"{server}/admin/libraries/1/statistics")
    expect(page.locator("#stats-repeated-files > summary")).to_contain_text("Counting…")
    return kept


def test_the_repeated_files_come_after_the_page_and_an_open_section_stays_open(browser, statistics_server):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, statistics_server)
    kept = _held_back(page, statistics_server)
    section = page.locator("#stats-repeated-files")
    section.locator("summary").click()
    page.get_by_text("Space", exact=True).first.click()

    kept[0].continue_()
    expect(section.locator("summary")).to_contain_text("No file is a copy of another")
    expect(section.get_by_text("The library holds no copies.")).to_be_visible()


def test_copies_are_drawn_by_the_switch_as_the_rest_of_the_page(browser, statistics_server, tmp_path):
    config = _config(tmp_path)
    for name in ("One", "Two"):
        folder = config.stl_out_path / "_UNSORTED" / name
        folder.mkdir(parents=True)
        (folder / f"{name}.txt").write_bytes(b"read me")
        (folder / f"{name}.stl").write_bytes(b"solid same\n" + b" " * 9000 + b"endsolid same\n")
    reconcile_library(config)
    content_index.index_library(config)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, statistics_server)
    page.goto(f"{statistics_server}/admin/libraries/1/statistics")
    section = page.locator("#stats-repeated-files")
    expect(section.locator("summary")).to_contain_text("2 files are copies of another file in the library")
    section.locator("summary").click()

    expect(section.locator(".chart-pie:visible")).to_have_count(2)
    tables = section.locator(".chart-rows:visible")
    expect(tables).to_have_count(2)
    expect(section.locator("h4:visible").last).to_have_text("Top 10: files with the most copies")
    # The bars start where those of the page's other lists do.
    page.locator("#stats-packs > summary").click()
    bars = [table.locator("td > div").first.bounding_box()
            for table in (page.locator("#stats-packs .chart-rows:visible"), tables.nth(0), tables.nth(1))]
    assert len({round(bar["x"]) for bar in bars}) == 1

    page.get_by_text("Space", exact=True).first.click()
    expect(tables).to_have_count(2)
    expect(section.locator("h4:visible").last).to_have_text("Top 10: files whose copies take the most space")
    expect(tables.nth(1).locator("tbody tr").first).to_contain_text("One.stl")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    tables.nth(1).get_by_role("link", name="One").first.click()
    expect(page.locator("h2, h1").filter(has_text="One").first).to_be_visible()


def test_a_count_that_fails_does_not_say_counting_for_good(browser, statistics_server):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, statistics_server)
    for answer in (lambda route: route.fulfill(status=500, body="no"), lambda route: route.abort()):
        kept = _held_back(page, statistics_server)
        answer(kept[0])
        line = page.locator("#stats-repeated-files > summary")
        expect(line).to_contain_text("Could not be counted. Reload the page to try again.")
        expect(line).not_to_contain_text("Counting")
        page.unroute("**/statistics/repeated-files")
