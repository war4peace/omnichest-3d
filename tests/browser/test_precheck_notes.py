"""The pre-check's Notes really show, and really close.

The pre-check's notes, shown on hover. The unit tests pin the markup; this pins the behaviour, which
is the half that only exists in a browser.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login, refresh_the_top_bar

sync_api = pytest.importorskip("playwright.sync_api")


#: The planned rows' markers, which this file is about.
_PLANNED_MARKERS = "#planned-units .note-link"


def _precheck_page(page, base):
    """Log in, run a pre-check, and come back when the report is on
    screen with its Notes markers in it."""
    login(page, base)
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".note-link", timeout=60000)


def _open_panels(page):
    return page.locator(".note-body:visible").count()


def test_a_marker_opens_its_own_note_and_closes_again(browser, precheck_live_server):
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)

    marker = page.locator(_PLANNED_MARKERS).first
    assert _open_panels(page) == 0, "a note must not be open before anybody asks"

    marker.click()
    assert _open_panels(page) == 1
    assert marker.get_attribute("aria-expanded") == "true"
    assert "Removed from the name: “" in page.locator(".note-body:visible").first.inner_text()

    # The same marker again closes it - the disclosure's other half, and
    # the thing a reader tries first to get rid of it.
    marker.click()
    assert _open_panels(page) == 0
    assert marker.get_attribute("aria-expanded") == "false"
    page.close()


def _wait_for_panels(page, count):
    page.wait_for_function(
        "count => [...document.querySelectorAll('.note-body')].filter(b => !b.hidden).length === count",
        arg=count,
        timeout=10000,
    )


def _rest_on(page, marker):
    """The pointer on the marker's cell, in its corner and not on the
    marker. The cell's right end can be outside the table's scroll box."""
    marker.scroll_into_view_if_needed()
    cell = marker.locator("xpath=ancestor::td").bounding_box()
    x, y = cell["x"] + 3, cell["y"] + 3
    under = page.evaluate("([x, y]) => document.elementFromPoint(x, y)?.className", [x, y])
    assert under == "notes-col", f"the pointer would be on {under!r} at {x}, {y}, not on the cell beside its marker"
    page.mouse.move(x, y)


def test_a_note_shows_while_the_pointer_rests_on_its_cell(browser, precheck_live_server):
    """As the Cover column's picture does, after the same rest, anywhere
    on the cell; a pointer passing over shows nothing."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    first, second = page.locator(_PLANNED_MARKERS).nth(0), page.locator(_PLANNED_MARKERS).nth(1)

    _rest_on(page, first)
    assert _open_panels(page) == 0, "a pointer passing over must not flash a note"
    page.mouse.move(5, 5)
    page.wait_for_timeout(1500)
    assert _open_panels(page) == 0

    _rest_on(page, first)
    _wait_for_panels(page, 1)
    assert first.get_attribute("aria-expanded") == "true"
    assert "Removed from the name: “" in page.locator(".note-body:visible").first.inner_text()

    _rest_on(page, second)
    page.wait_for_function("el => el.getAttribute('aria-expanded') === 'true'", arg=second.element_handle())
    assert _open_panels(page) == 1 and first.get_attribute("aria-expanded") == "false"

    page.mouse.move(5, 5)
    _wait_for_panels(page, 0)
    assert second.get_attribute("aria-expanded") == "false"
    page.close()


def test_the_pointer_can_move_into_a_note_and_a_press_there_keeps_it(browser, precheck_live_server):
    """A filename in a note is a thing people copy: the pointer crosses
    the gap to the panel, and text dragged over past the panel's edge
    stays on screen, selected."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    _rest_on(page, page.locator(_PLANNED_MARKERS).first)
    _wait_for_panels(page, 1)

    text = page.locator(".note-body:visible li").first.bounding_box()
    first_line = text["y"] + 9
    page.mouse.move(text["x"] + 2, first_line, steps=4)
    page.wait_for_timeout(1000)
    assert _open_panels(page) == 1, "a note must not close under the pointer reading it"

    page.mouse.down()
    page.mouse.move(text["x"] + 150, first_line, steps=5)
    page.mouse.move(5, 5, steps=5)
    page.mouse.up()
    page.wait_for_timeout(1000)
    assert _open_panels(page) == 1
    assert page.evaluate("getSelection().toString()").strip()

    page.locator("h1, h2, h3").first.click()
    assert _open_panels(page) == 0
    page.close()


def test_a_click_keeps_a_note_the_pointer_has_shown(browser, precheck_live_server):
    """Not closes it, which a click on an open note did until a hover
    could open one."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    marker = page.locator(_PLANNED_MARKERS).first
    marker.hover()
    _wait_for_panels(page, 1)

    marker.click()
    page.mouse.move(5, 5)
    page.wait_for_timeout(1000)
    assert _open_panels(page) == 1

    marker.click()
    assert _open_panels(page) == 0
    page.close()


def test_escape_closes_a_hovered_note_and_leaves_the_focus_where_it_is(browser, precheck_live_server):
    """The pointer may rest on a note while a name is typed."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    box = page.locator('#planned-units input[type="text"]').first
    box.focus()
    _rest_on(page, page.locator(_PLANNED_MARKERS).first)
    _wait_for_panels(page, 1)

    page.keyboard.press("Escape")

    assert _open_panels(page) == 0
    assert box.evaluate("el => document.activeElement === el")
    page.close()


def test_only_one_note_is_open_at_a_time(browser, precheck_live_server):
    """Two panels floating over one table is two panels to dismiss, and
    the second one covers the row the first belongs to."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    markers = page.locator(_PLANNED_MARKERS)
    assert markers.count() >= 2, "this test needs two rows with notes"

    markers.nth(0).click()
    markers.nth(1).click()

    assert _open_panels(page) == 1
    assert markers.nth(0).get_attribute("aria-expanded") == "false"
    assert markers.nth(1).get_attribute("aria-expanded") == "true"
    page.close()


def test_escape_closes_it_and_gives_the_marker_its_focus_back(browser, precheck_live_server):
    """It is a button in the tab order, so a reader who opened it from
    the keyboard has to be able to leave without losing their place."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    marker = page.locator(_PLANNED_MARKERS).first

    marker.focus()
    page.keyboard.press("Enter")
    assert _open_panels(page) == 1, "a keyboard user must be able to open it at all"

    page.keyboard.press("Escape")

    assert _open_panels(page) == 0
    assert page.evaluate("document.activeElement.classList.contains('note-link')")
    page.close()


def test_a_click_elsewhere_closes_it_but_a_click_inside_does_not(browser, precheck_live_server):
    """Selecting a filename out of the panel is most of why a click keeps
    it open - a panel that closed on its own text would make that
    impossible."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    page.locator(_PLANNED_MARKERS).first.click()
    panel = page.locator(".note-body:visible").first

    panel.click()
    assert _open_panels(page) == 1, "clicking the text must not dismiss it"

    page.locator("h1, h2, h3").first.click()
    assert _open_panels(page) == 0
    page.close()


def test_the_panel_stays_inside_the_window_at_the_right_hand_edge(browser, precheck_live_server):
    """Notes is the LAST column, so every panel on this page opens near
    the right edge and every one of them has to flip. A panel anchored
    naively looks correct only while the two edges coincide."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)

    for index in range(page.locator(_PLANNED_MARKERS).count()):
        marker = page.locator(_PLANNED_MARKERS).nth(index)
        marker.click()
        box = page.locator(".note-body:visible").first.bounding_box()
        assert box["x"] >= 0, (index, box)
        assert box["x"] + box["width"] <= 1600, (index, box)
        assert box["y"] >= 0 and box["y"] + box["height"] <= 950, (index, box)
        marker.click()
    page.close()


def test_an_open_note_stays_open_while_the_top_bar_refreshes(browser, precheck_live_server):
    """Every swap anywhere closed it, so with a job running a note shut
    within 3 seconds, while it was read. A swap of what holds its marker
    still closes it."""
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck_page(page, precheck_live_server)
    marker = page.locator(_PLANNED_MARKERS).first
    marker.click()
    assert _open_panels(page) == 1

    refresh_the_top_bar(page, 2)
    assert _open_panels(page) == 1
    assert marker.get_attribute("aria-expanded") == "true"

    page.evaluate(
        """async () => {
          const cell = document.querySelector('#planned-units .note-link').parentElement;
          await htmx.ajax('GET', '/activity', {target: cell, swap: 'beforeend'});
        }"""
    )
    assert _open_panels(page) == 0
    assert marker.get_attribute("aria-expanded") == "false"
    page.close()


def test_the_line_s_i_and_notes_show_the_summary_and_the_kinds_on_hover(browser, precheck_live_server):
    """Done. (i) Notes. A hover shows each one's text inside the window,
    and a click on either never folds the log open; a click on the line
    does."""
    page = browser.new_page(viewport={"width": 1280, "height": 950})
    _precheck_page(page, precheck_live_server)
    lines = page.locator("details.pipeline-lines")
    info = lines.locator('.help-mark[aria-label="Summary"]')
    notes = lines.locator(".pipeline-notes-word")
    summary = page.locator("#pipeline-summary-prepare")
    kinds = page.locator("#pipeline-notes-prepare")
    assert lines.locator(".pipeline-state").inner_text() == "Done."
    assert not summary.is_visible() and not kinds.is_visible()

    def inside_the_window(shown):
        box = shown.evaluate("el => { const b = el.getBoundingClientRect(); return [b.left, b.right]; }")
        return box[0] >= 0 and box[1] <= 1280

    info.hover()
    assert summary.is_visible() and inside_the_window(summary)
    assert "Items" in summary.inner_text() and "Dataset items" not in summary.inner_text()
    notes.hover()
    assert kinds.is_visible() and not summary.is_visible() and inside_the_window(kinds)
    assert "Single archive: 2" in kinds.inner_text()
    assert "One pack contained inside a single archive" in kinds.inner_text()

    notes.click()
    info.click()
    summary.click()
    assert lines.get_attribute("open") is None

    lines.locator(".pipeline-state").click()
    assert lines.get_attribute("open") is not None
    assert lines.locator(".pipeline-log").is_visible()
    page.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_bar_s_percentage_reads_over_the_filled_part_and_the_empty_one(browser, precheck_live_server, theme):
    """Written across the middle of the bar, readable over either part,
    in both themes - each copy of the text at 4.5:1 or more against what
    is behind it."""
    page = browser.new_page(viewport={"width": 1280, "height": 950})
    _precheck_page(page, precheck_live_server)
    page.evaluate(f"document.documentElement.dataset.theme = '{theme}'")
    bar = page.locator(".items-bar")
    assert bar.evaluate("el => el.getBoundingClientRect().width") == 200
    # Half filled, so both copies show.
    page.evaluate("document.querySelector('.items-bar-fill').style.width = '50%'")
    measured = page.evaluate(
        """() => {
            const rgb = c => c.match(/[0-9.]+/g).slice(0, 3).map(Number);
            const lum = c => rgb(c).map(v => v / 255)
                .map(v => v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4))
                .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
            const ratio = (a, b) => {
                const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
                return (hi + 0.05) / (lo + 0.05);
            };
            const bar = document.querySelector('.items-bar');
            const fill = bar.querySelector('.items-bar-fill');
            const over = bar.querySelector(':scope > .items-bar-text');
            const inside = fill.querySelector('.items-bar-text');
            const style = el => getComputedStyle(el);
            const centre = el => { const b = el.getBoundingClientRect(); return b.left + b.width / 2; };
            return {
                track: ratio(style(over).color, style(bar).backgroundColor),
                filled: ratio(style(inside).color, style(fill).backgroundColor),
                centred: Math.abs(centre(over) - centre(bar)) <= 1 && Math.abs(centre(inside) - centre(bar)) <= 1,
            };
        }"""
    )
    assert measured["track"] >= 4.5 and measured["filled"] >= 4.5, measured
    assert measured["centred"], measured
    page.close()
