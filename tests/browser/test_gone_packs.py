"""The packs gone from the share, and their forget's pop-up.

The list's Forget… opens its confirmation over the list instead of going
to one (base.html, data-fetch-modal): Cancel closes it with nothing
forgotten; its button is an ordinary form post, and the Libraries page
draws the job. Drawn at a desktop width, where a pack's long folder
wraps inside its cell rather than widening the page. The routes' half is
in tests/unit/test_gone_packs.py.
"""

from __future__ import annotations

import re

import pytest

from tests.browser.conftest import _config, _cube_stl_bytes, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

LONG = "Very Long Pack Name That Goes On " * 4


@pytest.fixture
def gone_server(tmp_path):
    config = _config(tmp_path)
    for category, name in (("Cat", "Dragon"), ("Cat", LONG.strip()), ("Dog", "Hound"), ("Dog", "Kept")):
        pack = tmp_path / "stl_out" / category / name
        pack.mkdir(parents=True)
        (pack / "cube.stl").write_bytes(_cube_stl_bytes())
    reconcile_library(config)
    aside = tmp_path / "aside"
    aside.mkdir()
    for category, name in (("Cat", "Dragon"), ("Cat", LONG.strip()), ("Dog", "Hound")):
        (tmp_path / "stl_out" / category / name).rename(aside / name)
    reconcile_library(config)
    base, stop = _serve(config)
    yield base, config
    stop()


def _names(config) -> set[str]:
    conn = library_db.connect(config.config_path)
    try:
        return {row[0] for row in conn.execute("SELECT display_name FROM packs")}
    finally:
        conn.close()


def test_the_list_fits_and_its_pop_up_forgets_only_when_confirmed(browser, gone_server):
    base, config = gone_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)

    page.goto(f"{base}/admin/libraries?library=1")
    page.click('a:has-text("See which, and forget them")')
    expect(page.locator("h2")).to_have_text("Missing from “stl_out”")
    expect(page.locator(".gone-category h3")).to_have_text(["Cat", "Dog"])
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")

    page.click('a.gone-forget:has-text("Forget these 2 packs…")')
    expect(page.locator(".modal .delete-summary")).to_be_visible()
    expect(page.locator(".modal-title")).to_have_text("Forget 2 packs missing from Cat in “stl_out”?")
    expect(page).to_have_url(re.compile(r"/admin/libraries/1/gone$"))  # over the list, not instead of it
    page.locator('.modal a:has-text("Cancel")').click()
    expect(page.locator(".modal")).to_have_count(0)
    assert _names(config) == {"Dragon", LONG.strip(), "Hound", "Kept"}

    page.click('a.button.danger:has-text("Forget all 3 packs…")')
    expect(page.locator(".modal-title")).to_have_text("Forget 3 packs missing from “stl_out”?")
    page.locator('.modal button.danger:has-text("Forget 3 packs")').click()

    expect(page).to_have_url(re.compile(r"/admin/libraries\?library=1$"))
    # How it ended is the progress control's: the tab draws no job panel.
    page.click("button.activity-button")
    expect(page.locator("#activity-panel")).to_contain_text("Forgot 3 packs missing from “stl_out”", timeout=15_000)
    assert _names(config) == {"Kept"}
