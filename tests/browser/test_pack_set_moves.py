"""A pack set typed on the Import page moves its downloads between
Attention required and Packs at once, as a browser draws it.

The unit tests pin the answer: the whole report, aimed at its own element
by HX-Retarget. This pins what only a browser does with it: htmx swaps
the report in place of the cell the form aimed at, and the page then
shows each download where the run would put it.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")


def _attention_rows(page):
    """The text of each Attention required row, or [] when the page has
    none."""
    return page.evaluate(
        """() => {
          const heading = [...document.querySelectorAll('#precheck-report h4')]
            .find((h) => h.textContent.startsWith('Attention required'));
          if (!heading) return [];
          const table = heading.parentElement.querySelector('table');
          return [...table.querySelectorAll('tr')].slice(1).map((tr) => tr.textContent);
        }"""
    )


def _type_set(page, index, name, *, then_attention: bool):
    """Type a set name into the `index`th Pack set box and wait until
    the report drawn again does, or does not, have Attention required:
    the answer comes before htmx swaps it in."""
    box = page.locator('input[name="pack_set"]').nth(index)
    box.fill(name)
    box.press("Enter")
    heading = page.locator('#precheck-report h4:has-text("Attention required")')
    heading.wait_for(state="visible" if then_attention else "detached", timeout=10000)


def test_a_set_of_one_moves_to_attention_required_and_back(browser, precheck_live_server):
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, precheck_live_server)
    page.goto(f"{precheck_live_server}/admin/import")
    page.click('button:has-text("Prepare")')
    # The sets section is there but hidden while no set exists.
    page.locator('input[name="pack_set"]').first.wait_for(timeout=60000)
    assert _attention_rows(page) == []

    _type_set(page, 0, "Middle-earth", then_attention=True)

    rows = _attention_rows(page)
    assert len(rows) == 1
    assert "Incomplete pack set" in rows[0]
    assert "A pack set must contain at least two packs." in rows[0]

    # The second box is the other download's, still in Packs.
    _type_set(page, 1, "Middle-earth", then_attention=False)

    assert _attention_rows(page) == []
    assert page.locator("text=Ready: the run will build this pack").count() == 1
    # Exactly one report on the page: swapped, not added beside the old.
    assert page.locator("#precheck-report").count() == 1
    page.close()
