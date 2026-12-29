"""Move to category... on a pack page: the folder boxes, Select all
folders, and the pop-up's two views - the choice and what will happen -
before a plain post moves them. The routes' half is in
tests/unit/test_webui_folder_moves.py, the mover's in
tests/unit/test_folder_moves.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

FOLDERS = ("Ace of Arrows - Crossbow", "Bronze Sword", "Conor_s Atlantean Sword", "Titanrise 2 Car SMG")


@pytest.fixture
def props_server(tmp_path):
    """A pack shaped like `Cosplay/!Cosplay Props`: folders, each a prop,
    with real-length names, beside a `Guns` holding one of their names in
    other letter case."""
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Cosplay" / "!Cosplay Props"
    for folder in FOLDERS:
        (dest / folder / "STL").mkdir(parents=True)
        (dest / folder / "STL" / "part.stl").write_bytes(b"solid " + folder.encode())
    (Path(config.stl_out_path) / "Guns" / "titanrise 2 car smg").mkdir(parents=True)
    record = UnitRecord(
        unit_id="unit-props", display_name="!Cosplay Props", kind="single_archive", sources=["/stl_dl/p.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id, config
    stop()


def _count(page):
    return page.locator(".folder-selection [data-selection-count]")


def _box(page, name):
    return page.locator(f'input.folder-select[value="{name}"]')


def test_ticks_survive_a_folder_click_and_select_all_ticks_every_folder(browser, props_server):
    base, pack_id, _ = props_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    move = page.locator('.folder-selection button:has-text("Move to category")')

    expect(move).to_be_disabled()
    _box(page, "Bronze Sword").check()
    expect(_count(page)).to_have_text("1")
    expect(move).to_be_enabled()

    # Into a folder and back: the boxes go with the list and come back
    # ticked.
    page.locator('.folder-children a:text-is("Bronze Sword")').click()
    expect(page.locator(".crumb-current")).to_have_text("Bronze Sword")
    expect(page.locator("input.folder-select")).to_have_count(0)
    page.go_back()
    expect(_box(page, "Bronze Sword")).to_be_checked()

    page.locator('.folder-selection button:has-text("Select all folders")').click()
    expect(_count(page)).to_have_text(str(len(FOLDERS)))
    page.locator(".folder-selection [data-selection-clear]").click()
    expect(_count(page)).to_have_text("0")


def test_the_pop_up_chooses_then_says_what_will_happen_then_moves(browser, props_server):
    base, pack_id, config = props_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    _box(page, "Titanrise 2 Car SMG").check()
    _box(page, "Conor_s Atlantean Sword").check()

    page.locator('.folder-selection button:has-text("Move to category")').click()
    expect(page.locator(".modal-title")).to_have_text("Move 2 folders to a category")
    expect(page).to_have_url(re.compile(rf"/packs/{pack_id}$"))
    page.locator('.modal input[name="new_category"]').fill("Guns")
    page.locator('.modal button:has-text("Continue")').click()

    # The second view, in the same pop-up: one moves, one stays and why.
    expect(page.locator(".modal-title")).to_have_text("Move 1 folder to Guns?")
    expect(page.locator(".modal")).to_contain_text("a folder called “titanrise 2 car smg” is already in Guns")

    # Back keeps what was typed; Continue again comes back to the same.
    page.locator('.modal button:has-text("Back")').click()
    expect(page.locator('.modal input[name="new_category"]')).to_have_value("Guns")
    page.locator('.modal button:has-text("Continue")').click()
    page.locator('.modal button:has-text("Move 1 folder")').click()

    page.wait_for_selector("p.job-busy")
    assert "notice" not in page.url
    expect(page.locator("p.job-busy")).to_have_text("1 folder moved to Guns. 1 stayed in this pack.")
    # The move took its ticks: none left behind for the next one.
    expect(_count(page)).to_have_text("0")
    expect(page).not_to_have_url(re.compile("folders=clear"))
    assert (Path(config.stl_out_path) / "Guns" / "Conor_s Atlantean Sword" / "STL" / "part.stl").is_file()
    expect(page.locator('.folder-children a:text-is("Conor_s Atlantean Sword")')).to_have_count(0)


def test_moving_every_folder_removes_the_pack_and_shows_the_category(browser, props_server):
    base, pack_id, config = props_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    page.locator('.folder-selection button:has-text("Select all folders")').click()
    page.locator('.folder-selection button:has-text("Move to category")').click()
    page.locator('.modal input[name="new_category"]').fill("Props Wall")
    page.locator('.modal button:has-text("Continue")').click()
    expect(page.locator(".modal")).to_contain_text("Nothing is left in “!Cosplay Props”, so it is removed.")
    page.locator('.modal button:has-text("Move 4 folders")').click()

    page.wait_for_url(re.compile(r"/packs\?q="))
    expect(page.locator(".pack-card")).to_have_count(len(FOLDERS))
    assert not (Path(config.stl_out_path) / "Cosplay" / "!Cosplay Props").exists()


# --- A copy already in the category is deleted ---


@pytest.fixture
def copy_server(tmp_path):
    """The real case's shape: a host's `Titanrise 2 Car SMG`, and Guns'
    `titanrise 2 car smg` holding the same files one folder deeper and a
    photo more - both indexed, as the proof needs."""
    from omnichest3d.execution import content_index

    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    host = Path(config.stl_out_path) / "Cosplay" / "!Cosplay Props"
    holder = Path(config.stl_out_path) / "Guns" / "titanrise 2 car smg"
    for root, inner in ((host / "Titanrise 2 Car SMG", ""), (holder, "titanrise 2 car smg/")):
        (root / inner / "STL").mkdir(parents=True)
        (root / inner / "STL" / "barrel.stl").write_bytes(b"solid barrel")
    (host / "Bronze Sword").mkdir()
    (host / "Bronze Sword" / "sword.stl").write_bytes(b"solid sword")
    (holder / "photo.jpg").write_bytes(b"jpeg")
    for name, dest in (("host", host), ("holder", holder)):
        record = UnitRecord(
            unit_id=f"unit-{name}", display_name=dest.name, kind="single_archive", sources=["/stl_dl/p.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
        content_index.index_pack(conn, pack_id, dest)
        if name == "host":
            host_id = pack_id
    conn.close()
    base, stop = _serve(config)
    yield base, host_id, host
    stop()


def test_a_copy_is_shown_beside_its_pack_and_deleted(browser, copy_server):
    base, pack_id, host = copy_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    _box(page, "Titanrise 2 Car SMG").check()
    page.locator('.folder-selection button:has-text("Move to category")').click()
    page.locator(".modal select[name=category]").select_option("Guns")
    page.locator('.modal button:has-text("Continue")').click()

    expect(page.locator(".modal-title")).to_have_text("Delete 1 folder already in Guns?")
    expect(page.locator(".modal .folder-copy figcaption")).to_have_text(
        ["Titanrise 2 Car SMG (deleted)", "titanrise 2 car smg in Guns (stays)"]
    )
    page.locator('.modal button.danger:has-text("Delete 1 folder")').click()

    page.wait_for_selector("p.job-busy")
    assert "notice" not in page.url
    expect(page.locator("p.job-busy")).to_have_text("1 deleted, already in Guns.")
    assert not (host / "Titanrise 2 Car SMG").exists()
    assert (host / "Bronze Sword" / "sword.stl").is_file()
