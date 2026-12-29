"""The date format in the top bar's ◐ menu: a choice rewrites the page's
dates at once, is kept on the account, and a time goes with a pattern in
24-hour form."""

from __future__ import annotations

import re

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")

#: A moment drawn as a date and time (no `data-date`), as the Libraries tab's
#: "Thumbnails are paused ... since" is: put on the page and handed to the
#: script as an htmx swap would.
_ADD_A_TIME = """() => {
    const box = document.createElement('div');
    box.innerHTML = '<time id="t" datetime="2026-10-30T13:39:32+00:00">2026-10-30T13:39:32+00:00</time>';
    document.querySelector('main').appendChild(box);
    box.dispatchEvent(new CustomEvent('htmx:afterSettle', {bubbles: true}));
    const d = new Date('2026-10-30T13:39:32+00:00');
    const two = n => String(n).padStart(2, '0');
    return two(d.getHours()) + ':' + two(d.getMinutes());
}"""


#: The moment's local day, month and year as dd.mm.yyyy.
_LOCAL_DAY = """m => {
    const d = new Date(m), two = n => String(n).padStart(2, '0');
    return [two(d.getDate()), two(d.getMonth() + 1), d.getFullYear()].join('.');
}"""


def _choose(page, label):
    page.click(".theme-button")
    page.click(f'.theme-menu .date-choice:has-text("{label}")')
    page.wait_for_function(
        "label => document.querySelector('.theme-menu').hidden"
        " && document.querySelector('.date-choice[aria-checked=\"true\"]').textContent.trim().startsWith(label)",
        arg=label,
    )


def _accepted(page) -> tuple[str, str]:
    """The pack page's accepted date: its text, and its moment."""
    time = page.locator("time[data-date]").first
    return time.inner_text(), time.get_attribute("datetime")


def test_a_date_format_chosen_in_the_top_bar_rewrites_the_dates_and_is_kept(browser, live_server):
    base, pack_id, _model_id = live_server
    context = browser.new_context(locale="en-US")
    page = context.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    # The browser's own until one is chosen: an English (US) browser
    # writes 9/24/2026.
    text, moment = _accepted(page)
    assert text == page.evaluate("m => new Date(m).toLocaleDateString()", moment)
    page.click(".theme-button")
    menu = page.locator(".theme-menu")
    assert [c.strip() for c in menu.locator(".date-choice").all_inner_texts()] == [
        "This browser's (9/24/2026)", "24.09.2026", "24/09/2026", "2026-09-24",
    ]
    assert [h.strip() for h in menu.locator(".theme-menu-heading").all_inner_texts()] == ["THEME", "DATES"]
    page.click("main")

    _choose(page, "24.09.2026")
    text, _ = _accepted(page)
    assert text == page.evaluate(_LOCAL_DAY, moment)
    hours = page.evaluate(_ADD_A_TIME)
    assert page.inner_text("#t") == f"30.10.2026 {hours}"
    # The theme is untouched, and the choice is kept: a reload, another page.
    assert page.evaluate("() => document.documentElement.dataset.theme") == "system"
    page.reload()
    assert re.fullmatch(r"\d\d\.\d\d\.\d{4}", _accepted(page)[0])
    page.goto(f"{base}/account")
    assert re.fullmatch(r"\d\d\.\d\d\.\d{4}", page.locator("time[data-date]").first.inner_text())

    page.goto(f"{base}/packs/{pack_id}")
    _choose(page, "2026-09-24")
    text, moment = _accepted(page)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", text)
    hours = page.evaluate(_ADD_A_TIME)
    assert page.inner_text("#t") == f"2026-10-30 {hours}"

    _choose(page, "This browser's")
    assert _accepted(page)[0] == page.evaluate("m => new Date(m).toLocaleDateString()", moment)
    context.close()
