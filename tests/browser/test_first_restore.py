"""The first page's restore in a real browser: from the first page to the
restart, with a backup of the backup folder, and with a file from the user's
computer. The routes' half is tests/unit/test_first_restore.py."""

from __future__ import annotations

import dataclasses
import re

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from omnichest3d import database_copies, database_restore
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import restart

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path, monkeypatch):
    """An empty installation beside the backup folder of another one, and
    the restarts asked of it, caught instead of done."""
    asked = []
    monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: asked.append(kwargs))
    old = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(old)
    made = database_copies.make_copy(old, with_pictures=False, made_by="by-hand")
    (tmp_path / "new").mkdir()
    new = dataclasses.replace(old, config_path=tmp_path / "new", backup_folder=old.backup_path)
    base, stop = _serve(new)
    yield base, new, made, asked
    stop()


def _page(browser, errors, width=1280):
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.on("pageerror", lambda error: errors.append(str(error)))
    return page


def test_from_the_first_page_to_the_restart(browser, served, tmp_path):
    base, new, _made, asked = served
    errors = []
    page = _page(browser, errors)
    page.goto(base)

    # The first way is open, and the other a click away and back.
    ways = page.locator(".setup-way")
    expect(ways.nth(0)).to_have_attribute("aria-current", "page")
    ways.nth(1).click()
    expect(page).to_have_url(f"{base}/restore")
    expect(page.locator(".setup-way").nth(1)).to_have_attribute("aria-current", "page")
    page.locator(".setup-way").nth(0).click()
    expect(page.get_by_label("Name:")).to_be_visible()
    page.go_back()

    row = page.locator(".first-restore-copies tbody tr")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("Library only")
    page.screenshot(path=str(tmp_path / "first-restore.png"), full_page=True)
    row.get_by_role("link", name="Restore…").click()

    expect(page.locator(".setup-card h3")).to_have_text("Restore this backup?")
    expect(page.get_by_text("Much faster than drawing, with no visible loss of quality.")).to_be_visible()
    expect(page.locator('input[name="thumbnails"][value="shrink"]')).to_be_checked()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("link", name="Choose another backup").click()
    page.get_by_role("link", name="Restore…").click()
    page.get_by_role("button", name="Restore this backup").click()

    expect(page.locator("h2")).to_have_text("Restarting…")
    expect(page.locator("main")).to_contain_text("Sign in with an account and a password from the backup.")
    assert len(asked) == 1 and (new.database_path / database_restore.PENDING).exists()
    assert errors == []
    page.close()


def test_a_file_from_the_computer_and_an_account_made_in_another_tab(browser, served, tmp_path):
    base, new, made, asked = served
    saved = tmp_path / "kept on my computer.db"
    saved.write_bytes(made.library_file.read_bytes())
    errors = []
    page = _page(browser, errors)
    page.goto(f"{base}/restore")
    page.set_input_files("#database-import-file", str(saved))
    page.get_by_role("button", name="Import a backup…").click()
    expect(page).to_have_url(re.compile(r"/restore/uploads/[0-9-]+/restore$"), timeout=20000)
    expect(page.locator(".setup-card")).to_contain_text("kept on my computer.db, made")
    page.get_by_role("button", name="Discard the upload").click()
    expect(page).to_have_url(f"{base}/restore")
    assert not [p for p in new.backup_path.iterdir() if "upload" in p.name]

    # An account made elsewhere closes this way, and the upload's script
    # says so where a page would go to the login.
    other = browser.new_page()
    login(other, base)
    page.set_input_files("#database-import-file", str(saved))
    page.get_by_role("button", name="Import a backup…").click()
    expect(page.locator("#database-import-said")).to_have_text(
        "An admin account exists now. Reload the page to sign in."
    )
    page.get_by_role("link", name="Restore…").click()
    expect(page).to_have_url(re.compile(r"/login$"))
    assert asked == [] and errors == []
    other.close()
    page.close()
