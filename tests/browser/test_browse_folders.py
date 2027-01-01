"""Browse… and the print folders: in a real browser, a folder's name and
Up move through the pop-up without leaving the page, its last button
adds the folder shown, and the print folders' Remove… asks in a pop-up
before it removes. The routes' half is in
tests/unit/test_print_folders.py.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d.webui import routes_folders

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def shares(tmp_path, monkeypatch):
    """A folder standing for the container's /libraries and one for its
    /prints, Browse…'s starts."""
    config = _config(tmp_path)
    for folder in (config.stl_out_path, config.stl_dl_path, config.stl_tmp_path):
        folder.mkdir(parents=True, exist_ok=True)
    libraries = tmp_path / "libraries"
    (libraries / "Models" / "Fantasy" / "Dragon").mkdir(parents=True)
    (libraries / "Models" / "Fantasy" / "Dragon" / "dragon.stl").write_bytes(b"solid dragon")
    (tmp_path / "prints" / "2026").mkdir(parents=True)
    for purpose, start in (("library", libraries), ("print-folder", tmp_path / "prints")):
        started = {**routes_folders._PURPOSES[purpose], "start": str(start)}
        monkeypatch.setitem(routes_folders._PURPOSES, purpose, started)
    base, stop = _serve(config)
    yield base, tmp_path
    stop()


def _modal(page):
    return page.locator(".modal-panel")


def test_a_library_is_found_with_browse_and_added_from_the_pop_up(browser, shares):
    base, tmp_path = shares
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries/add")
    address = page.url

    page.get_by_role("link", name="Browse…").click()
    modal = _modal(page)
    expect(modal.locator(".modal-title")).to_have_text("Choose a folder")
    expect(modal.locator(".folder-browser-at code")).to_have_text(str(tmp_path / "libraries"))

    modal.get_by_role("button", name="Models", exact=True).click()
    expect(modal.locator(".folder-browser-at code")).to_have_text(str(tmp_path / "libraries" / "Models"))
    expect(modal.get_by_role("button", name="Fantasy", exact=True)).to_be_visible()
    modal.get_by_role("button", name="Up", exact=True).click()
    expect(modal.locator(".folder-browser-at code")).to_have_text(str(tmp_path / "libraries"))
    assert page.url == address, "moving through folders stays in the pop-up"

    modal.get_by_role("button", name="Models", exact=True).click()
    expect(modal.locator(".folder-browser-at code")).to_have_text(str(tmp_path / "libraries" / "Models"))
    modal.get_by_role("button", name="Use this folder").click()
    # Checked, not added: what the folder holds, and the ways to add it.
    page.wait_for_url(f"{base}/admin/libraries/add?path=*")
    expect(page.locator("#library-path")).to_have_value(str(tmp_path / "libraries" / "Models"))
    expect(page.locator(".library-found")).to_contain_text("1 category, 1 pack.")

    page.get_by_role("button", name="Add library", exact=True).click()
    page.wait_for_url(f"{base}/admin/libraries?library=*")
    ready = page.locator(".library-ready")
    expect(ready).to_contain_text("“Models” is ready", timeout=30_000)
    ready.get_by_role("button", name="Dismiss").click()
    page.wait_for_load_state("networkidle")
    expect(page.locator(".library-ready")).to_have_count(0)


def test_cancel_closes_browse_and_leaves_the_box_as_typed(browser, shares):
    base, _ = shares
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries/add")
    page.fill("#library-path", "/libraries/typed")

    page.get_by_role("link", name="Browse…").click()
    _modal(page).get_by_role("link", name="Cancel").click()
    expect(_modal(page)).to_have_count(0)
    expect(page.locator("#library-path")).to_have_value("/libraries/typed")


def test_a_print_folder_is_added_with_browse_and_removed_after_its_question(browser, shares):
    base, tmp_path = shares
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/settings")
    row = page.locator("#setting-print-folders")
    expect(row).to_contain_text("No folders added.")

    row.get_by_role("link", name="Browse…").click()
    modal = _modal(page)
    modal.get_by_role("button", name="2026", exact=True).click()
    expect(modal.locator(".folder-browser-at code")).to_have_text(str(tmp_path / "prints" / "2026"))
    modal.get_by_role("button", name="Add this folder").click()
    page.wait_for_load_state("networkidle")
    expect(row.locator(".print-folders code")).to_have_text(str(tmp_path / "prints" / "2026"))

    row.get_by_role("link", name="Remove…").click()
    expect(modal.locator(".modal-title")).to_have_text("Remove print folder?")
    expect(modal).to_contain_text("No print leaves the Prints page.")
    modal.get_by_role("button", name="Remove", exact=True).click()
    page.wait_for_load_state("networkidle")
    expect(row).to_contain_text("No folders added.")


def test_a_folder_typed_is_added_in_place(browser, shares):
    base, tmp_path = shares
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/settings")
    row = page.locator("#setting-print-folders")
    row.locator("#print-folder-path").fill(str(tmp_path / "prints"))
    row.get_by_role("button", name="Add", exact=True).click()
    expect(page.locator("#setting-print-folders .print-folders code")).to_have_text(str(tmp_path / "prints"))
    expect(page.locator("#print-folder-path")).to_have_value("")


def test_a_print_folder_that_moved_gets_its_new_path_in_place(browser, shares):
    base, tmp_path = shares
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/settings")
    row = page.locator("#setting-print-folders")
    row.locator("#print-folder-path").fill(str(tmp_path / "prints"))
    row.get_by_role("button", name="Add", exact=True).click()
    expect(row.locator(".print-folders code")).to_have_text(str(tmp_path / "prints"))
    (tmp_path / "prints").rename(tmp_path / "gcode")
    page.reload()

    box = row.get_by_label("New path:")
    box.fill(str(tmp_path / "nowhere"))
    row.get_by_role("button", name="Use this path").click()
    expect(row.get_by_role("alert")).to_contain_text(f"There is no folder at {tmp_path / 'nowhere'}")
    expect(box).to_have_value(str(tmp_path / "nowhere"))
    row.scroll_into_view_if_needed()
    page.screenshot(path=str(tmp_path / "print-folder-path.png"))

    box.fill(str(tmp_path / "gcode"))
    row.get_by_role("button", name="Use this path").click()
    expect(row.locator(".print-folders code")).to_have_text(str(tmp_path / "gcode"))
    expect(row.get_by_label("New path:")).to_have_count(0)
    page.close()
