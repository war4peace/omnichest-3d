"""The pre-check's Library cell, in a real browser.

What only a browser can show: the Category box and the Library cell are
two forms in one row, and a category typed into the first says which
library the second starts on - so leaving the Category box swaps the
Library cell out of band, as it already swaps the name cell. The cell's
own select saves itself on change, any library can be picked whether or
not the category is in it, and the page drawn again shows what was
saved. The server's half is tests/unit/test_library_choice.py.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_library_choice import _libraries, _zip

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def two_libraries(tmp_path):
    config = _libraries(tmp_path)
    _zip(config.stl_dl_path / "Wyrm.zip", "Wyrm")
    base, stop = _serve(config)
    yield base
    stop()


def _precheck(page, base):
    login(page, base)
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".library-cell", timeout=60000)


def _leave_category(page, typed: str) -> None:
    """Type into Wyrm's Category box and leave it, and come back once
    htmx has settled its answer. The new box only listens for a change
    once it has settled, so a second edit typed sooner would never post -
    a person cannot type that fast, a test can."""
    page.evaluate(
        "() => { window.__settled = false;"
        " document.body.addEventListener('htmx:afterSettle', () => { window.__settled = true; }); }"
    )
    page.get_by_label("Category for Wyrm.zip").fill(typed)
    page.keyboard.press("Tab")
    page.wait_for_function("() => window.__settled === true")


def test_the_category_picks_the_library_until_another_is_chosen(browser, two_libraries):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    _precheck(page, two_libraries)
    row = page.locator("tr", has=page.get_by_label("Category for Wyrm.zip"))
    library = row.locator(".library-cell")
    expect(library.locator("select")).to_have_value("1")  # the default, stl_lib

    # Fantasy is in Models and nowhere else: Models is selected.
    _leave_category(page, "Fantasy")
    expect(library.locator("select")).to_have_value("2")
    expect(library.locator("select.is-chosen")).to_have_count(0)

    # stl_lib holds no Fantasy, and can be picked all the same.
    library.locator("select").select_option("1")
    expect(library.locator("select.is-chosen")).to_have_value("1")

    # A category typed afterwards leaves the pick alone, even one that
    # is only in Models too.
    _leave_category(page, "Miniatures")
    expect(library.locator("select.is-chosen")).to_have_value("1")

    page.reload()
    expect(page.get_by_label("Library for Wyrm.zip")).to_have_value("1")
    # The table scrolls inside its own box; the page never does.
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.close()
