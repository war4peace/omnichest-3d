"""The Pack sets table on the Packs table's grid, as a browser lays it out.

The unit tests pin the colgroup and the cells; this pins what they are
for, which only exists on screen: the set's row lines up with a planned
row column for column, its name box is the same box at the same x, and
the section is the last one on the page.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")


def _precheck(page, base):
    login(page, base)
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.locator("#pack-sets table").wait_for(timeout=60000)


def test_a_set_s_row_lines_up_with_the_planned_rows(browser, precheck_set_live_server):
    page = browser.new_page(viewport={"width": 1600, "height": 950})
    _precheck(page, precheck_set_live_server)

    # The heading's own words, not the text of its (?).
    headings = page.evaluate(
        "() => [...document.querySelectorAll('.report h4')].map(h => h.firstChild.textContent)"
    )
    assert headings[-1] == "Pack sets (1)"

    lefts = page.evaluate(
        """() => [...document.querySelectorAll('table.report-grid')].map(t => {
            const row = t.querySelector('tr:nth-child(2)');
            return [...row.children].map(td => Math.round(td.getBoundingClientRect().left));
        })"""
    )
    assert len(lefts) >= 2
    assert all(row == lefts[0] for row in lefts), lefts

    boxes = page.evaluate(
        """() => [...document.querySelectorAll('td.renamed-col input[type=text]')].map(i => {
            const r = i.getBoundingClientRect();
            return [Math.round(r.left), Math.round(r.width)];
        })"""
    )
    assert len(set(map(tuple, boxes))) == 1, boxes

    # What each archive becomes, behind the file icon, a line each.
    listed = page.locator("#pack-sets .file-icon").get_attribute("title").split("\n")
    assert "Ostrand Tower.zip → Ostrand/" in listed
    assert any(line.startswith("Dragon_f85c8126fe @Print3DHouse.zip →") for line in listed)
    # Nothing in the row runs past its cell.
    overflowing = page.evaluate(
        """() => [...document.querySelectorAll('#pack-sets td')]
            .filter(td => td.scrollWidth > td.clientWidth + 1).length"""
    )
    assert overflowing == 0
    page.close()


@pytest.mark.parametrize("at", ["high", "low"])
@pytest.mark.parametrize(
    ("help_id", "opening"),
    [
        ("packs-help", "Type a name to change the name of the pack."),
        ("pack-sets-help", "Give two or more downloads the same name"),
    ],
)
def test_a_heading_s_mark_shows_its_whole_text(browser, precheck_set_live_server, help_id, opening, at):
    """Asked: the two paragraphs are the tooltips of a (?) in the Packs
    and Pack sets headings. Both headings are in the scroll box the
    tables share, which clips what is placed absolutely in it, and the
    Pack sets one sits on a table of one row at the foot of the page: the
    text has to be shown whole, beside its mark, inside the window -
    under the mark, or over it when the mark is low in the window."""
    page = browser.new_page(viewport={"width": 1280, "height": 700})
    _precheck(page, precheck_set_live_server)
    text = page.locator(f"#{help_id}")
    mark = page.locator(f'[aria-describedby="{help_id}"]')
    assert not text.is_visible()
    assert text.inner_text().startswith(opening)

    if at == "low":  # 40 px above the window's bottom edge
        bottom = page.evaluate(
            """(id) => {
                const m = document.querySelector(`[aria-describedby="${id}"]`).getBoundingClientRect();
                window.scrollBy(0, m.bottom - (innerHeight - 40));
                return document.querySelector(`[aria-describedby="${id}"]`).getBoundingClientRect().bottom;
            }""",
            help_id,
        )
        # Too high on the page for a scroll to bring it down there: the
        # Packs heading, since the Summary went to the Prepare tab's
        # line. The window ends 40 px under it.
        if bottom < 700 - 41:
            page.set_viewport_size({"width": 1280, "height": int(bottom) + 40})
    else:
        page.evaluate("(id) => document.getElementById(id).closest('h4').scrollIntoView()", help_id)
    mark.hover()
    text.wait_for(state="visible")
    seen = page.evaluate(
        """(id) => {
            const text = document.getElementById(id);
            const mark = document.querySelector(`[aria-describedby="${id}"]`);
            const t = text.getBoundingClientRect();
            const m = mark.getBoundingClientRect();
            const above = text.closest('.help').classList.contains('is-above');
            // What is drawn at each corner of the text, a little inside it.
            const corners = [[t.left + 4, t.top + 4], [t.right - 4, t.top + 4],
                             [t.left + 4, t.bottom - 4], [t.right - 4, t.bottom - 4]];
            return {
                beside: above ? (m.top - t.bottom >= 0 && m.top - t.bottom < 12)
                              : (t.top - m.bottom >= 0 && t.top - m.bottom < 12),
                lined: Math.abs(t.left - m.left) < 2,
                inWindow: t.top >= 0 && t.right <= innerWidth && t.bottom <= innerHeight,
                onTop: corners.every(([x, y]) => text.contains(document.elementFromPoint(x, y))),
                above,
            };
        }""",
        help_id,
    )
    assert {k: v for k, v in seen.items() if k != "above"} == {
        "beside": True,
        "lined": True,
        "inWindow": True,
        "onTop": True,
    }, seen
    assert seen["above"] == (at == "low")

    # From the mark onto the text, across the gap, and it stays open.
    box = text.bounding_box()
    page.mouse.move(box["x"] + 16, box["y"] + box["height"] / 2, steps=12)
    assert text.is_visible()
    page.close()
