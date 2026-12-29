"""The setup wizard in a real browser: the theme shown as it is chosen, an
account added with Enter, the backup's hour, *Cancel configuration*'s
pop-up, and the first library browsed to and added. The routes' half is in
tests/unit/test_setup_wizard.py."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from tests.unit.test_import_review import _packs
from omnichest3d.webui import routes_folders

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path, monkeypatch):
    config = _config(tmp_path, free_space_floor_gb=0.0)  # the Folders step asks for that much
    for folder in (config.stl_out_path, config.stl_dl_path, config.stl_tmp_path):
        folder.mkdir(parents=True, exist_ok=True)
    models = tmp_path / "libraries" / "Models"
    _packs(models, {"Vases": ["Dragon Vase"]})
    started = {**routes_folders._PURPOSES["first-library"], "start": str(models)}
    monkeypatch.setitem(routes_folders._PURPOSES, "first-library", started)
    base, stop = _serve(config)
    yield base
    stop()


def test_a_tool_is_set_up_from_the_first_account_to_the_first_library(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    login(page, served)
    heading = page.locator(".setup-card > h3").first

    def following():
        page.get_by_role("button", name="Next", exact=True).click()

    expect(heading).to_have_text("Theme")
    page.get_by_label("Dark", exact=True).check()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    following()

    expect(heading).to_have_text("Other user accounts")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.fill("#account-name", "Kid")
    page.fill("#account-password", "testpass123")
    page.keyboard.press("Enter")
    expect(page.locator(".setup-table")).to_contain_text("Kid")
    page.get_by_role("button", name="Remove Kid").click()
    expect(page.locator(".setup-table")).to_have_count(0)
    following()

    expect(heading).to_have_text("Folders")
    expect(page.locator(".setup-ok")).to_have_count(3)
    page.get_by_role("link", name="Cancel configuration").click()
    expect(page.get_by_text("Finished steps are saved.")).to_be_visible()
    page.get_by_role("link", name="Continue configuration").click()
    expect(page.get_by_text("Finished steps are saved.")).not_to_be_visible()
    for title in ("Covers and thumbnails", "Naming rules", "Clean-up", "Backups"):
        following()
        expect(heading).to_have_text(title)

    # The hour follows the box, and is kept for when it is checked again.
    page.get_by_label("Hour of the daily backup").select_option("06:00")
    page.get_by_label("Back up the database every day at:").uncheck()
    expect(page.get_by_label("Hour of the daily backup")).to_be_disabled()
    following()
    expect(heading).to_have_text("First library")
    page.get_by_role("button", name="Back", exact=True).click()
    expect(page.get_by_label("Back up the database every day at:")).not_to_be_checked()
    expect(page.get_by_label("Hour of the daily backup")).to_have_value("06:00")
    following()

    expect(page.get_by_role("button", name="Add library")).to_be_disabled()
    page.get_by_role("link", name="Browse…").click()
    page.get_by_role("button", name="Use this folder").click()
    expect(page.locator(".library-found")).to_contain_text("1 category, 1 pack.")
    page.get_by_role("button", name="Add library").click()
    page.wait_for_url("**/admin/libraries?library=*")
    expect(page.locator(".site-menu")).to_have_count(1)
    page.goto(served)
    assert page.url.endswith("/packs")
    assert errors == []


@pytest.mark.parametrize(
    "theme, computer", [("light", "dark"), ("dark", "light"), ("system", "light"), ("system", "dark")]
)
def test_a_steps_picture_is_the_themes_at_its_own_size(browser, served, theme, computer):
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=computer)
    login(page, served)
    page.locator(f'input[name="theme"][value="{theme}"]').check()
    page.get_by_role("button", name="Next", exact=True).click()
    page.get_by_role("button", name="Cancel configuration").or_(
        page.get_by_role("link", name="Cancel configuration")).click()
    page.get_by_role("button", name="Cancel configuration").click()
    page.wait_for_url("**/admin/libraries/add")
    page.goto(f"{served}/setup/cleanup")
    shown = page.locator(".setup-picture:visible")
    expect(shown).to_have_count(1)
    drawn = computer if theme == "system" else theme
    expect(shown).to_have_class(f"setup-picture setup-picture-{drawn}")
    # Loaded, and at half its pixels: a picture taken for a fine screen.
    page.wait_for_function("() => [...document.querySelectorAll('.setup-picture')].some(i => i.naturalWidth > 0)")
    assert 300 < shown.bounding_box()["width"] < 600
