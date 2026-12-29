"""A library's checks on the Libraries page in a browser: a row's Look starts
the look from the row, the tab staying where it is; the row draws its look
running and then what it found, with Review them, which opens the step in
Clean up this library. A check's name is plain, its
(i) saying what the check is. Its dates, and every other on the tab, are
times ago, the date and time under the pointer.
"""

from __future__ import annotations

import re

import pytest

from tests.browser.conftest import _serve, login
from tests.browser.test_date_formats import _choose
from tests.unit.test_junk import library  # noqa: F401 - one library's cases in small

sync_api = pytest.importorskip("playwright.sync_api")

STL_LIB = 1


@pytest.fixture
def served(library):  # noqa: F811 - the fixture imported above
    config, _conn, _folder, _root = library
    base, stop = _serve(config)
    yield base
    stop()


def test_a_row_s_look_runs_in_place_and_the_row_draws_what_it_found(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/admin/libraries?library={STL_LIB}")

    junk = page.locator(".import-check", has=page.locator("th", has_text="Junk"))
    assert "Not yet checked" in junk.inner_text()
    junk.locator("button", has_text="Check").click()

    # Back on the tab, which polls while the look runs and then draws what
    # it found.
    page.wait_for_url(f"{served}/admin/libraries?library={STL_LIB}")
    # The Junk row's own button, not any row's: another row may say
    # Review them already, and the Junk row still be at "Checking… 100%".
    page.wait_for_function(
        "() => [...document.querySelectorAll('.import-check')].some(r => r.querySelector('th')"
        " && r.querySelector('th').firstChild.textContent.trim() === 'Junk' && r.innerText.includes('Review them'))",
        timeout=15000,
    )
    assert "It found 8 junk files in 2 packs" in junk.inner_text()
    assert "Checked: just now" in junk.inner_text()
    assert page.locator("main details").count() == 0

    junk.locator("a", has_text="Review them").click()
    page.wait_for_url(f"{served}/admin/libraries/{STL_LIB}/cleanup?step=junk")
    assert page.locator("#junk .cleanup-action button.danger").is_visible()
    page.close()


def test_a_checks_i_says_what_it_is_whole_inside_the_window(browser, served):
    """The name is no link, and the (i) beside it shows the check's
    description while the pointer rests on it, whole and inside a
    1280-pixel window, on the tab and in Clean up this library."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/admin/libraries?library={STL_LIB}")
    page.wait_for_selector("#import-status .import-check")
    assert page.locator(".import-checks-table th a").count() == 0
    # Every row's (i) in one place, the Corrupted files row's too, and
    # every line after it.
    for column in (".import-check-about .help-mark", ".import-check-line"):
        lefts = page.evaluate(
            "c => [...document.querySelectorAll(c)].map(e => Math.round(e.getBoundingClientRect().left))", column
        )
        assert len(lefts) == 9 and len(set(lefts)) == 1, (column, lefts)

    for key, words in (
        ("windows_names", "whose names a Windows computer cannot hold"),
        ("corrupted", "Nothing is removed: each is marked Corrupted, and so is its pack."),
    ):
        text = page.locator(f"#check-about-{STL_LIB}-{key}")
        assert not text.is_visible()
        page.locator(f'button[aria-describedby="check-about-{STL_LIB}-{key}"]').hover()
        text.wait_for(state="visible")
        assert words in text.inner_text()
        box = text.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 1280 and box["y"] + box["height"] <= 900, box

    page.goto(f"{served}/admin/libraries/{STL_LIB}/cleanup?step=junk")
    page.locator('button[aria-describedby="wizard-step-about-2"]').hover()
    text = page.locator("#wizard-step-about-2")
    text.wait_for(state="visible")
    assert "Files whose name has lost its extension" in text.inner_text()
    # The step open has its (i) too, and every other step's title opens it.
    assert page.locator('#wizard-step-3 button[aria-describedby="wizard-step-about-3"]').count() == 1
    assert page.locator("#wizard-step-2 h3 a").get_attribute("href") == (
        f"/admin/libraries/{STL_LIB}/cleanup?step=extensions"
    )
    page.close()


_SELECT_IN_TAB = """(text) => {
  const walker = document.createTreeWalker(document.getElementById('import-status'), NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const at = node.data.indexOf(text);
    if (at >= 0) {
      const range = document.createRange();
      range.setStart(node, at);
      range.setEnd(node, at + text.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      return selection.toString();
    }
  }
  return null;
}"""

_REDRAW_TAB = """async ([url, times]) => {
  // The tab drawn again `times` times, as its 3-second poll does while a check runs.
  for (let i = 0; i < times; i++) {
    await htmx.ajax('GET', url, { target: '#import-status', swap: 'outerHTML' });
    await new Promise((done) => setTimeout(done, 100));
  }
  return window.getSelection().toString();
}"""


def test_text_selected_in_the_tab_stays_selected_when_it_is_drawn_again(browser, served):
    """The Libraries tab, polled whole every 3 seconds while a check
    runs, must replace only what changed, or it throws a selection away
    at every poll."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/admin/libraries?library={STL_LIB}")
    page.wait_for_selector("#import-status .import-check")
    rows = page.locator("#import-status .import-check").count()

    assert page.evaluate(_SELECT_IN_TAB, "Extensions") == "Extensions"
    kept = page.evaluate(_REDRAW_TAB, [f"/admin/libraries/status?library={STL_LIB}", 3])

    assert kept == "Extensions"
    assert page.locator("#import-status .import-check").count() == rows
    page.close()


#: A moment as the account's dd.mm.yyyy pattern writes it, in the
#: browser's time zone, with its time.
_IN_THE_PATTERN = """el => {
    const d = new Date(el.getAttribute('datetime')), two = n => String(n).padStart(2, '0');
    return [two(d.getDate()), two(d.getMonth() + 1), d.getFullYear()].join('.') + ' ' +
        two(d.getHours()) + ':' + two(d.getMinutes());
}"""


def test_a_time_ago_keeps_its_words_and_shows_the_date_in_the_account_s_format(browser, served):
    """The tab says when the library was added as a time ago, the
    server's words, shown at once. Pointing at them shows the date and
    time in the account's date format, and still does once the poll has
    drawn the tab again."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/admin/libraries?library={STL_LIB}")
    page.wait_for_selector("#import-status .import-check")
    _choose(page, "24.09.2026")

    moment = page.locator(".import-tab.is-selected time[data-ago]")
    assert moment.is_visible()
    assert re.fullmatch(r"just now|\d+ (minute|hour|day)s? ago", moment.inner_text()), moment.inner_text()
    assert moment.get_attribute("title") == moment.evaluate(_IN_THE_PATTERN)

    page.evaluate(_REDRAW_TAB, [f"/admin/libraries/status?library={STL_LIB}", 1])
    moment = page.locator(".import-tab.is-selected time[data-ago]")
    assert re.fullmatch(r"\d\d\.\d\d\.\d{4} \d\d:\d\d", moment.get_attribute("title"))
    page.close()
