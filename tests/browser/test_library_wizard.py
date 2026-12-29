"""*With the wizard…* in a real browser: a box turns off what it governs
without losing it, Back and Enter keep what was changed, and the library is
added as chosen. The routes' half is in
tests/unit/test_add_library_wizard.py."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from tests.unit.test_import_review import _packs
from omnichest3d import library_db, library_folders, new_libraries
from omnichest3d.webui import library_looks, routes_folders

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    config = _config(tmp_path)
    for folder in (config.stl_out_path, config.stl_dl_path, config.stl_tmp_path):
        folder.mkdir(parents=True, exist_ok=True)
    libraries = tmp_path / "libraries"
    _packs(libraries / "Models", {"Vases": ["Dragon_Vase", "TUG BOAT"]})
    _packs(libraries / "Other", {"Toys": ["Cube"]})
    started = {**routes_folders._PURPOSES["library"], "start": str(libraries)}
    monkeypatch.setitem(routes_folders._PURPOSES, "library", started)
    base, stop = _serve(config)
    yield base, config, libraries
    stop()


def _heading(page):
    return page.locator(".setup-card > h3").first


def test_the_wizard_is_gone_through_and_the_library_added_as_chosen(browser, served):
    base, config, libraries = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    login(page, base)
    page.goto(f"{base}/admin/libraries/add")
    page.fill("#library-path", str(libraries / "Models"))
    page.get_by_role("button", name="Check", exact=True).click()
    page.get_by_role("link", name="With the wizard…").click()

    expect(_heading(page)).to_have_text("Covers and thumbnails")
    page.get_by_label("Draw thumbnails when a library is added").uncheck()
    page.keyboard.press("Enter")

    # The rules follow the box above them, and keep what they hold.
    expect(_heading(page)).to_have_text("Naming rules")
    rename = page.get_by_label("Rename the packs of a library when it is added")
    capitals = page.get_by_role("checkbox", name="Write all-capitals names in ordinary capitals")
    expect(capitals).to_be_disabled()
    rename.check()
    capitals.uncheck()
    rename.uncheck()
    expect(capitals).to_be_disabled()
    page.get_by_role("button", name="Next", exact=True).click()

    expect(_heading(page)).to_have_text("Clean-up")
    page.get_by_role("button", name="Back").click()
    expect(rename).not_to_be_checked()
    expect(capitals).not_to_be_checked()
    expect(page.get_by_role("checkbox", name="Remove emoji")).to_be_checked()
    rename.check()
    page.get_by_role("button", name="Next", exact=True).click()

    packs = page.get_by_label("Packs with no model:")
    expect(packs).to_be_disabled()
    page.get_by_role("button", name="Select all").click()
    expect(page.locator('input[name="cleanup"]:checked')).to_have_count(8)
    page.get_by_role("button", name="Clear all").click()
    page.get_by_label("Junk", exact=True).check()
    packs.select_option("keep")
    page.get_by_role("button", name="Next", exact=True).click()

    expect(_heading(page)).to_have_text("Monitoring")
    expect(page.locator(".setup-folders")).to_contain_text("✓ Can be monitored")
    page.get_by_label("Monitor this library for changes").uncheck()
    # A step gone by leads back to itself, and takes this one's change along.
    page.get_by_role("button", name="Clean-up").click()
    expect(page.get_by_label("Junk", exact=True)).to_be_checked()
    expect(packs).to_have_value("keep")
    page.get_by_role("button", name="Next", exact=True).click()
    expect(page.get_by_label("Monitor this library for changes")).not_to_be_checked()
    page.get_by_role("button", name="Next", exact=True).click()

    # Another folder browsed to and back, with the choices kept.
    expect(_heading(page)).to_have_text("Library")
    for name in ("Other", "Models"):
        page.get_by_role("link", name="Browse…").click()
        page.locator(".modal-panel").get_by_role("button", name=name, exact=True).click()
        expect(page.locator(".modal-panel .folder-browser-at code")).to_have_text(str(libraries / name))
        page.locator(".modal-panel").get_by_role("button", name="Use this folder").click()
        expect(page.locator("#library-path")).to_have_value(str(libraries / name))
    will = page.locator(".library-add-will")
    for said in ("Clean-up: Junk.", "by 11 of the 12 rules", "Thumbnails: not drawn", "Monitoring: off."):
        expect(will).to_contain_text(said)

    page.get_by_role("button", name="Add library", exact=True).click()
    page.wait_for_url(f"{base}/admin/libraries?library=*")
    expect(page.locator(".library-ready")).to_contain_text("“Models” is ready", timeout=30_000)
    assert {pack.name for pack in (libraries / "Models" / "Vases").iterdir()} == {"Dragon Vase", "TUG BOAT"}
    conn = library_db.connect(config.database_path)
    try:
        library = library_folders.folder_at(conn, str(libraries / "Models"))
        assert library.modelless_packs == "keep" and not library_db.library_schedule(conn, library.id).watched
        assert new_libraries.choices(conn) == new_libraries.Choices()
    finally:
        conn.close()
    assert errors == []
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_each_step_fits_the_narrowest_window(browser, served, scheme):
    base, _config_, libraries = served
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=scheme)
    login(page, base)
    for step in ("covers", "names", "cleanup", "monitoring", "library"):
        page.goto(f"{base}/admin/libraries/add/wizard?path={libraries / 'Models'}&step={step}")
        assert page.evaluate("document.documentElement.scrollWidth") <= 1280, step
        card, foot = page.locator(".setup-card").bounding_box(), page.locator(".setup-foot").bounding_box()
        assert card["x"] < foot["x"] and foot["x"] + foot["width"] < card["x"] + card["width"], step
    page.close()
