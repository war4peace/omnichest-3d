"""The pack page's Maximize cover, in a real browser.

What only a browser can show: the picture opens over the page rather
than instead of it, and as large as the window holds - a small cover
scaled UP, since "Maximize" must never show less than the page's own
380 px column already did. The page's half is
tests/unit/test_webui_pack_cover.py.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from PIL import Image

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

WINDOW = {"width": 1400, "height": 900}

#: base.html has sized the maximized picture (it sets a width once loaded).
_SIZED = "() => { const i = document.querySelector('.modal img'); return i && i.style.width !== ''; }"


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (200, 80, 40)).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
def cover_server(tmp_path):
    """A pack whose cover is a small 400x300 picture - smaller than the
    window, so maximizing it has to scale it up."""
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Fantasy" / "Daughter of Hatred"
    dest.mkdir(parents=True)
    (dest / "23S3_daugther_autumn_b_ps.stl").write_bytes(b"solid stub")
    (dest / "hero.png").write_bytes(_png(400, 300))
    record = UnitRecord(
        unit_id="unit-daughter", display_name="Daughter of Hatred", kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    library_db.set_pack_cover(conn, pack_id, "hero.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, _png(200, 150))
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id
    stop()


def _box(locator) -> dict:
    return locator.bounding_box()


def test_maximize_cover_opens_the_cover_as_large_as_the_window_holds(browser, cover_server):
    base, pack_id = cover_server
    page = browser.new_page(viewport=WINDOW)
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    on_page = _box(page.locator("#detail-preview img"))

    page.locator('a.button:has-text("Maximize cover")').click()

    image = page.locator(".modal img.modal-image")
    expect(image).to_be_visible()
    expect(page.locator(".modal-title")).to_have_text("Daughter of Hatred")
    page.wait_for_function(_SIZED)
    big = _box(image)
    assert big["width"] > on_page["width"] * 2, (big, on_page)  # 400 px scaled up, past the page's column
    assert abs(big["width"] / big["height"] - 4 / 3) < 0.02  # the shape kept
    panel = _box(page.locator(".modal-panel"))
    assert panel["y"] >= 0 and panel["y"] + panel["height"] <= WINDOW["height"]  # whole, on screen
    assert panel["x"] >= 0 and panel["x"] + panel["width"] <= WINDOW["width"]
    expect(page).to_have_url(re.compile(rf"/packs/{pack_id}$"))  # over the page, not instead of it

    page.keyboard.press("Escape")
    expect(page.locator(".modal")).to_have_count(0)


def test_a_cover_larger_than_the_window_fits_inside_it(browser, tmp_path):
    """The live 2000 px cover of pack 32 was first sized to 1472 px in a
    1000 px window: the room was measured from the panel, whose height
    already included the loaded picture."""
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Fantasy" / "Big Cover"
    dest.mkdir(parents=True)
    (dest / "part.stl").write_bytes(b"solid stub")
    (dest / "hero.png").write_bytes(_png(2000, 2000))
    record = UnitRecord(
        unit_id="unit-big", display_name="Big Cover", kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    library_db.set_pack_cover(conn, pack_id, "hero.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, _png(200, 200))
    conn.close()
    base, stop = _serve(config)
    try:
        page = browser.new_page(viewport=WINDOW)
        login(page, base)
        page.goto(f"{base}/packs/{pack_id}")
        page.locator('a.button:has-text("Maximize cover")').click()
        page.wait_for_function(_SIZED)

        image = _box(page.locator(".modal img.modal-image"))
        panel = _box(page.locator(".modal-panel"))
        assert image["y"] + image["height"] <= panel["y"] + panel["height"], (image, panel)  # inside the panel
        assert panel["y"] + panel["height"] <= WINDOW["height"]
        assert image["height"] > WINDOW["height"] * 0.8  # and still as large as the window holds
    finally:
        stop()


def test_the_picture_itself_opens_it_too_and_every_way_out_closes_it(browser, cover_server):
    base, pack_id = cover_server
    page = browser.new_page(viewport=WINDOW)
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    page.locator("#detail-preview img").click()
    expect(page.locator(".modal img.modal-image")).to_be_visible()
    page.locator(".modal-close").click()
    expect(page.locator(".modal")).to_have_count(0)

    page.locator("#detail-preview img").click()
    expect(page.locator(".modal img.modal-image")).to_be_visible()
    page.mouse.click(5, 5)  # the backdrop
    expect(page.locator(".modal")).to_have_count(0)
    expect(page).to_have_url(re.compile(rf"/packs/{pack_id}$"))
