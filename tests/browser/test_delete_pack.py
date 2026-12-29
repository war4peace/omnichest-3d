"""Delete pack's confirmation pop-up.

The pack page's Delete pack opens its confirmation over the page instead
of going to one: base.html fetches the confirmation route with
HX-Request and puts the fragment in the shared modal. Cancel, Escape and
the backdrop close it with nothing deleted; its Delete pack button is an
ordinary form post. The route's half is in
tests/unit/test_webui_admin_packs.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def pack_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME / "Dragon Pack"
    (dest / "sub").mkdir(parents=True)
    (dest / "body.stl").write_bytes(b"solid stub")
    (dest / "sub" / "wing.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-dragon", display_name="Dragon Pack", kind="single_archive", sources=["/stl_dl/d.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    library_db.add_tag_to_packs(conn, [pack_id], "dragons", user_id=None)
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id, dest
    stop()


def _open(page) -> None:
    page.click('a.button.danger:has-text("Delete pack")')
    expect(page.locator(".modal .delete-summary")).to_be_visible()


def test_the_pop_up_shows_what_goes_and_cancel_deletes_nothing(browser, pack_server):
    base, pack_id, dest = pack_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    _open(page)

    expect(page.locator(".modal-title")).to_have_text("Delete “Dragon Pack”?")
    summary = page.locator(".modal .delete-summary")
    expect(summary).to_contain_text(f"{UNSORTED_CATEGORY_NAME}/Dragon Pack")
    expect(summary).to_contain_text("dragons")
    expect(page).to_have_url(re.compile(rf"/packs/{pack_id}$"))  # opened over the page, not instead of it

    page.locator('.modal a:has-text("Cancel")').click()
    expect(page.locator(".modal")).to_have_count(0)
    expect(page).to_have_url(re.compile(rf"/packs/{pack_id}$"))

    _open(page)
    page.keyboard.press("Escape")
    expect(page.locator(".modal")).to_have_count(0)

    assert (dest / "body.stl").exists()


def test_the_pop_up_shows_the_packs_picture_large(browser, pack_server, tmp_path):
    """Every delete's pop-up shows what goes: Delete pack's shows the
    pack's cover as large as the pop-up allows, the pop-up widened for
    it as Delete now's is for a lone picture."""
    import io

    from PIL import Image

    base, pack_id, dest = pack_server
    picture = io.BytesIO()
    Image.new("RGB", (800, 600), (200, 40, 40)).save(picture, "JPEG")
    (dest / "hero.jpg").write_bytes(picture.getvalue())
    conn = library_db.connect(_config(tmp_path).config_path)
    library_db.set_pack_cover(conn, pack_id, "hero.jpg", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, picture.getvalue())
    conn.close()
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    _open(page)

    img = page.locator(".modal .delete-picture img")
    expect(img).to_be_visible()
    expect(img).to_have_attribute("alt", "Dragon Pack")
    box = img.bounding_box()
    assert box["width"] > 400, box  # large: not a thumbnail
    assert page.evaluate("document.querySelector('.modal .delete-picture img').naturalWidth") == 800


def test_delete_pack_in_the_pop_up_deletes_it(browser, pack_server):
    base, pack_id, dest = pack_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    _open(page)
    page.locator('.modal button:has-text("Delete pack")').click()
    page.wait_for_url(f"{base}/packs")

    expect(page.locator(".pack-card")).to_have_count(0)
    assert not dest.exists()


# --- several at once, from the action dock ---
#
# The dock's Delete... is a submit button, not a link: its confirmation is
# the form's GET, fetched with every tick - the ones scrolled or filtered
# out of sight too - and the list's address as it is now, which the pack
# list's own submit listener writes into `back` before base.html's runs.


def _seed(config, name: str) -> tuple[int, Path]:
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME / name
    dest.mkdir(parents=True)
    (dest / "part.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id, dest


@pytest.fixture
def packs_server(tmp_path):
    config = _config(tmp_path)
    seeded = {name: _seed(config, name) for name in ("Warden Dragon", "Warden Goblin", "Castle Wall")}
    base, stop = _serve(config)
    yield base, seeded
    stop()


def _tick_the_warden_ones(page, base, seeded) -> None:
    login(page, base)
    page.goto(f"{base}/packs")
    for name in ("Warden Dragon", "Warden Goblin"):
        page.locator(f'input.pack-select[value="{seeded[name][0]}"]').check()
    expect(page.locator(".dock [data-selection-count]")).to_have_text("2")
    # Filtered AFTER ticking: one of the two is no longer on screen, and
    # the list's address has changed since the page loaded.
    page.locator('.search-bar input[name="q"]').press_sequentially("dragon", delay=10)
    expect(page.locator(".pack-card")).to_have_count(1)
    expect(page).to_have_url(re.compile(r"q=dragon"))


def test_the_dock_opens_one_pop_up_for_the_whole_selection(browser, packs_server):
    base, seeded = packs_server
    page = browser.new_page()
    _tick_the_warden_ones(page, base, seeded)

    page.locator('.dock button:has-text("Delete")').click()

    expect(page.locator(".modal .delete-summary")).to_be_visible()
    expect(page.locator(".modal-title")).to_have_text("Delete 2 packs?")
    rows = page.locator(".modal .delete-pack-list tbody tr")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("Warden Dragon")
    expect(rows.nth(1)).to_contain_text("Warden Goblin")  # off screen, and still in it
    # Returns to the list as it is now, not as it was loaded.
    expect(page.locator('.modal input[name="back"]')).to_have_value(re.compile(r"^/packs\?q=dragon"))
    expect(page).to_have_url(re.compile(r"/packs\?q=dragon"))  # over the list, not instead of it

    page.locator('.modal a:has-text("Cancel")').click()
    expect(page.locator(".modal")).to_have_count(0)
    page.locator('.dock button:has-text("Delete")').click()
    expect(page.locator(".modal .delete-summary")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator(".modal")).to_have_count(0)

    expect(page.locator(".dock [data-selection-count]")).to_have_text("2")
    assert all(dest.exists() for _, dest in seeded.values())


def test_deleting_from_the_pop_up_deletes_them_all_and_spends_the_selection(browser, packs_server):
    base, seeded = packs_server
    page = browser.new_page()
    _tick_the_warden_ones(page, base, seeded)

    page.locator('.dock button:has-text("Delete")').click()
    page.locator('.modal button:has-text("Delete 2 packs")').click()
    page.wait_for_url(re.compile(r"/packs\?q=dragon$"))

    expect(page.locator(".dock [data-selection-count]")).to_have_text("0")
    expect(page.locator(".pack-card")).to_have_count(0)
    assert not seeded["Warden Dragon"][1].exists()
    assert not seeded["Warden Goblin"][1].exists()
    assert seeded["Castle Wall"][1].exists()


def test_deleting_a_pack_from_its_page_lands_on_the_list_it_was_opened_from(browser, packs_server):
    """The packs with a Corrupted file, one opened, deleted - and back
    on the whole library, the filter to set again before the next. The
    list is the one "« Back to packs" goes to: searched after the page
    loaded here, so only the browser knows it."""
    base, seeded = packs_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    page.locator('.search-bar input[name="q"]').press_sequentially("warden", delay=10)
    expect(page.locator(".pack-card")).to_have_count(2)
    expect(page).to_have_url(re.compile(r"q=warden"))
    searched = page.url
    page.click('.pack-card-link:has-text("Warden Dragon")')
    page.wait_for_load_state()

    _open(page)
    expect(page.locator('.modal input[name="back"]')).to_have_value(re.compile(r"^/packs\?q=warden"))
    page.locator('.modal button:has-text("Delete pack")').click()
    page.wait_for_url(searched)

    expect(page.locator(".pack-card .pack-name")).to_have_text(["Warden Goblin"])
    assert not seeded["Warden Dragon"][1].exists()
    assert seeded["Warden Goblin"][1].exists()


def test_a_pack_that_would_not_go_is_all_the_selection_keeps(browser, tmp_path):
    """The result page drops the packs that did go from the selection
    (base.html's dropStale, on a scope holding nothing else), so Delete...
    again is a retry of exactly the one that stayed."""
    config = _config(tmp_path)
    fine, fine_dest = _seed(config, "fine")
    stuck, _ = _seed(config, "stuck")
    conn = library_db.connect(config.config_path)
    # The library root: refused before anything is touched.
    conn.execute("UPDATE packs SET stl_out_path = ? WHERE id = ?", (str(config.stl_out_path), stuck))
    conn.commit()
    conn.close()
    base, stop = _serve(config)
    try:
        page = browser.new_page()
        login(page, base)
        page.goto(f"{base}/packs")
        for pack_id in (fine, stuck):
            page.locator(f'input.pack-select[value="{pack_id}"]').check()

        page.locator('.dock button:has-text("Delete")').click()
        # A pack at the library root is in no library, and is refused on
        # the pop-up already.
        expect(page.locator(".modal .error")).to_contain_text("which is in no library")
        page.locator('.modal button:has-text("Delete 1 pack")').click()

        expect(page.locator("h2")).to_have_text("Deleted 1 of 2 packs")
        expect(page.locator(".merge-notes")).to_contain_text("which is in no library")
        page.locator('a:has-text("Back to packs")').click()
        expect(page.locator(".dock [data-selection-count]")).to_have_text("1")
        expect(page.locator(f'input.pack-select[value="{stuck}"]')).to_be_checked()
        assert not fine_dest.exists()
    finally:
        stop()
