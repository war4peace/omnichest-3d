"""The two lines of a library on Admin → Settings that say when it is
looked through and checked by itself: each saves itself, and draws what its
choice needs."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _seed, _serve, login
from omnichest3d import library_db, library_folders
from omnichest3d.webui import library_looks

pytest.importorskip("playwright.sync_api")


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    monkeypatch.setattr(library_looks, "start_after_a_start", lambda state, config: False)
    config = _config(tmp_path)
    _seed(config, tmp_path)
    base, stop = _serve(config)
    yield base, config
    stop()


def _schedule(config):
    conn = library_db.connect(config.database_path)
    try:
        return library_db.library_schedule(conn, library_folders.folders(conn)[0].id)
    finally:
        conn.close()


def test_a_choice_saves_itself_and_shows_what_it_needs(browser, served):
    base, config = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries")
    page.get_by_role("link", name="Library settings…").click()
    page.locator("form[id$='-look']").wait_for()
    look, checks = page.locator("form[id$='-look']"), page.locator("form[id$='-checks']")
    assert look.locator("select").count() == 3 and checks.locator("select").count() == 2

    def choose(form, label, value):
        """And wait for the line to be drawn anew."""
        form.evaluate("line => { line.dataset.before = '1'; }")
        form.get_by_label(label, exact=True).select_option(value)
        page.locator(f"#{form.get_attribute('id')}:not([data-before])").wait_for()

    look.get_by_label("Full look:", exact=True).focus()
    choose(look, "Full look:", "monthly")
    assert look.get_by_label("Day of the month").count() == 1
    assert look.get_by_label("Day of the week").count() == 0
    # Drawn anew under the keyboard, which keeps its place.
    assert page.evaluate("document.activeElement.id") == look.locator("select").first.get_attribute("id")
    choose(look, "Day of the month", "28")
    choose(look, "Hour of the full look", "23")
    choose(checks, "Clean-up checks:", "never")
    assert checks.get_by_label("Hour of the clean-up checks").count() == 0

    kept = _schedule(config)
    assert (kept.look_every, kept.look_monthday, kept.look_hour, kept.checks_every) == ("monthly", 28, 23, "never")
    page.reload()
    page.get_by_role("link", name="Library settings…").click()
    page.locator("form[id$='-look']").wait_for()
    assert page.get_by_label("Day of the month").input_value() == "28"
    assert look.locator("select").count() == 3 and checks.locator("select").count() == 1
