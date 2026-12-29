"""Deleting files and a folder from a pack's page, in a real browser.

What only a browser shows: the bar's Delete... is a submit button whose
pop-up base.html fetches with the form's ticks - off-screen ones too -
and the folder the list shows, which a folder click swaps in; the
pop-up's Delete is a plain post that comes back to the folder; and the
ticks spent on it are cleared from the browser's storage, so the bar
stops counting files that are gone. The routes' half is in
tests/unit/test_webui_pack_file_deletion.py.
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

FILES = ("Roof/Top_supported.stl", "Roof/Top_supported.lys", "Roof/Left_supported.stl",
         "Walls/Deep/Brick.stl", "Walls/Deep/Mortar.stl", "Walls/keep.stl", "Base.stl")


@pytest.fixture
def pack_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Fantasy" / "Cask N Play"
    for relative in FILES:
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(b"solid " + relative.encode())
    record = UnitRecord(
        unit_id="unit-cast", display_name="Cask N Play", kind="single_archive", sources=["/stl_dl/c.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id, dest, models
    stop()


def _walk(page, *folders):
    for name in folders:
        page.locator(".folder-children").get_by_role("link", name=name, exact=True).click()
        expect(page.locator(".crumb-current")).to_have_text(name)


def test_the_ticked_files_are_shown_then_deleted_and_the_ticks_cleared(browser, pack_server):
    base, pack_id, dest, models = pack_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    bar = page.locator(".selection-bar")
    delete = bar.locator("button.selection-delete")
    expect(delete).to_be_disabled()

    _walk(page, "Roof")
    page.locator(f'input.model-select[value="{models["Roof/Top_supported.stl"]}"]').check()
    expect(delete).to_be_enabled()
    delete.click()

    modal = page.locator(".modal")
    expect(page.locator(".modal-title")).to_have_text("Delete 1 file?")
    expect(modal.locator(".delete-file-list li")).to_have_count(1)
    expect(modal.locator(".delete-file-list")).to_contain_text("Top_supported.stl")
    expect(modal.locator(".delete-summary")).to_contain_text("Marks")
    expect(page).to_have_url(re.compile(rf"/packs/{pack_id}\?folder=Roof$"))  # over the page

    # Cancel deletes nothing and keeps the tick.
    modal.locator('a:has-text("Cancel")').click()
    expect(page.locator(".modal")).to_have_count(0)
    assert (dest / "Roof/Top_supported.stl").exists()
    expect(bar.locator("[data-selection-count]")).to_have_text("1")

    delete.click()
    page.locator('.modal button.danger:has-text("Delete 1 file")').click()
    expect(page.locator(".job-busy")).to_have_text("Deleted Top_supported.stl.")
    # Back in the folder it was pressed in, the spent ticks gone with the files.
    expect(page.locator(".crumb-current")).to_have_text("Roof")
    expect(page).to_have_url(re.compile(r"[?&]folder=Roof(&|$)"))
    assert "models=clear" not in page.url
    expect(bar.locator("[data-selection-count]")).to_have_text("0")
    expect(page.locator(f"#model-{models['Roof/Top_supported.stl']}")).to_have_count(0)
    assert not (dest / "Roof/Top_supported.stl").exists()
    assert (dest / "Roof/Top_supported.lys").exists()


def test_a_folder_is_shown_then_deleted_and_the_page_goes_up_one(browser, pack_server):
    base, pack_id, dest, models = pack_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    expect(page.locator("a.folder-delete")).to_have_count(0)  # the top is the pack

    _walk(page, "Walls", "Deep")
    page.locator("a.folder-delete").click()
    modal = page.locator(".modal")
    expect(page.locator(".modal-title")).to_have_text("Delete the folder “Deep”?")
    expect(modal.locator(".delete-summary")).to_contain_text("Walls/Deep")
    expect(modal.locator(".delete-summary")).to_contain_text("Models")
    page.keyboard.press("Escape")
    expect(page.locator(".modal")).to_have_count(0)
    assert (dest / "Walls/Deep").is_dir()

    page.locator("a.folder-delete").click()
    page.locator('.modal button.danger:has-text("Delete folder")').click()
    expect(page.locator(".job-busy")).to_have_text("Deleted the folder “Deep”: 2 models.")
    expect(page.locator(".crumb-current")).to_have_text("Walls")
    assert not (dest / "Walls/Deep").exists()
    assert (dest / "Walls/keep.stl").exists()
