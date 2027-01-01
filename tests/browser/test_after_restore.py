"""The page After the restore in a real browser: from the sign-in to a
library, a print folder and a printer put right, and the page closed. The
routes' half is tests/unit/test_after_restore.py."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve
from tests.unit.test_after_restore import OWNER, _library, _restored, old  # noqa: F401 - old is a fixture
from omnichest3d import library_db, share_address
from omnichest3d.webui import routes_folders

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path, old, monkeypatch):  # noqa: F811
    monkeypatch.setattr(share_address, "mapped_folders", lambda mountinfo=None: [])
    for purpose in ("after-restore-library", "after-restore-prints"):
        monkeypatch.setitem(routes_folders._PURPOSES[purpose], "start", str(tmp_path))
    (tmp_path / "Miniatures").rename(tmp_path / "3d")
    (tmp_path / "prints").rename(tmp_path / "gcode")
    (tmp_path / "downloads" / "New").mkdir(parents=True)
    new = _restored(tmp_path, old)
    base, stop = _serve(new)
    yield base, new
    stop()


def _sign_in(page, base):
    page.set_default_timeout(8000)
    page.goto(f"{base}/packs")
    page.get_by_label("Name").fill(OWNER["display_name"])
    page.get_by_label("Password").fill(OWNER["password"])
    page.click('main button[type="submit"]')


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_what_is_left_is_done_and_the_page_is_closed(browser, served, tmp_path, scheme):
    base, new = served
    errors = []
    page = browser.new_page(viewport={"width": 1280, "height": 1000}, color_scheme=scheme)
    page.on("pageerror", lambda error: errors.append(str(error)))
    _sign_in(page, base)
    expect(page).to_have_url(f"{base}/admin/after-restore")
    expect(page.locator("h2")).to_have_text("After the restore")
    page.screenshot(path=str(tmp_path / f"left-{scheme}.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # No card's table is wider than its card.
    assert page.evaluate(
        "[...document.querySelectorAll('.after-restore .setup-card')].every(c => c.scrollWidth <= c.clientWidth)"
    )

    # The path found is in the box; another folder, without the packs, is
    # refused under it and stays there to be corrected.
    library = page.locator("tr", has_text="Miniatures").first
    box = library.get_by_role("textbox", name="New path of Miniatures")
    expect(box).to_have_value(str(tmp_path / "3d"))
    box.fill(str(tmp_path / "downloads"))
    library.get_by_role("button", name="Use this path").click()
    expect(library.get_by_role("alert")).to_have_text(
        f"No pack of Miniatures is in {tmp_path / 'downloads'}. The path was not changed."
    )
    expect(box).to_have_value(str(tmp_path / "downloads"))
    page.screenshot(path=str(tmp_path / f"wrong-{scheme}.png"), full_page=True)

    box.fill(str(tmp_path / "3d"))
    library.get_by_role("button", name="Use this path").click()
    expect(page.locator("tr", has_text="Miniatures").first).to_contain_text(f"✓ {tmp_path / '3d'}")
    conn = library_db.connect(new.database_path)
    assert _library(conn, "Miniatures").set_aside_at is None

    prints = page.locator("tr", has_text=str(tmp_path / "prints"))
    prints.get_by_role("button", name="Use this path").click()
    expect(prints).to_contain_text(f"✓ {tmp_path / 'gcode'}")

    # The key is saved as it is entered, without a press.
    key = page.get_by_role("textbox", name="API key of Prusa MK4")
    expect(key).to_have_attribute("placeholder", "a key is needed")
    key.fill("0123abcd")
    key.press("Tab")
    expect(page.locator(".after-restore-key [role=status]")).to_be_visible()
    expect(key).to_have_attribute("placeholder", "a key is set")
    expect(key).to_have_value("")
    assert library_db.list_printers(conn)[0]["moonraker_key"] == "0123abcd"
    conn.close()

    page.reload()
    expect(page.get_by_text("Nothing is left to do.")).to_be_visible()
    page.screenshot(path=str(tmp_path / f"done-{scheme}.png"), full_page=True)
    page.get_by_role("button", name="Close").click()
    expect(page).not_to_have_url(f"{base}/admin/after-restore")
    assert errors == []
    page.close()


def test_a_folder_is_browsed_to(browser, served, tmp_path):
    base, new = served
    page = browser.new_page(viewport={"width": 1280, "height": 1000})
    _sign_in(page, base)
    page.locator("tr", has_text="Miniatures").first.get_by_role("link", name="Browse…").click()
    modal = page.locator(".modal-panel")
    expect(modal.locator(".modal-title")).to_have_text("Choose a folder")
    modal.get_by_role("button", name="3d", exact=True).click()
    expect(modal.locator(".folder-browser-at code")).to_have_text(str(tmp_path / "3d"))
    modal.get_by_role("button", name="Use this folder").click()
    expect(page).to_have_url(f"{base}/admin/after-restore")
    expect(page.locator("tr", has_text="Miniatures").first).to_contain_text(f"✓ {tmp_path / '3d'}")
    page.close()
