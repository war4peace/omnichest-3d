"""Read again in a browser (architecture.md, "Reconcile", *One pack is
read again on its own*): it is done in the request, a minute on the
largest pack in one library, so the button says *Reading…* and cannot be
pressed twice while the page waits - and the page it comes back to says
what was found."""

from __future__ import annotations

import time

import pytest
from PIL import Image

from tests.browser.conftest import _config, _cube_stl_bytes, _serve, login
from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def pack_with_a_new_picture(tmp_path):
    config = _config(tmp_path)
    folder = tmp_path / "stl_out" / "_UNSORTED" / "Skull Bust"
    folder.mkdir(parents=True)
    (folder / "skull.stl").write_bytes(_cube_stl_bytes())
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(folder))["id"]
    # Indexed, as every pack of a library an import has read is.
    content_index.index_pack(conn, pack_id, folder)
    conn.close()
    # Put in by hand after the reading, as with Windows Explorer.
    Image.new("RGB", (600, 400), (200, 60, 60)).save(folder / "hero.jpg", format="JPEG")
    base, stop = _serve(config)
    yield base, pack_id
    stop()


def test_the_button_says_reading_while_it_waits_then_the_page_says_what_was_found(browser, pack_with_a_new_picture):
    base, pack_id = pack_with_a_new_picture
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    button = page.locator('form[action$="/read-again"] button')

    # The page waiting: a listener after the page's own keeps the form
    # from leaving, so what the button shows meanwhile can be read.
    page.evaluate("() => window.addEventListener('submit', function (evt) { evt.preventDefault(); })")
    button.click()
    page.wait_for_function("() => document.querySelector('form[action$=\"/read-again\"] button').disabled")
    assert button.inner_text() == "Reading…"

    page.goto(f"{base}/packs/{pack_id}")
    button.click()
    page.wait_for_selector("p.job-busy")
    # What it found is said on the page, not in its address, and a
    # reload does not say it again.
    assert page.url == f"{base}/packs/{pack_id}"
    notice = page.locator("p.job-busy").inner_text()
    assert notice == (
        "Read again. New since the last reading: “hero.jpg”. Its cover is now “hero.jpg”. Drawing 1 thumbnail."
    )
    assert button.inner_text() == "Read again" and button.is_enabled()
    page.reload()
    assert page.locator("p.job-busy").count() == 0


def test_the_model_it_hands_the_thumbnails_is_drawn(browser, pack_with_a_new_picture, tmp_path):
    """The skull was read and never drawn - the thumbnails are not
    started by a reading - and Read again hands it to them, as a run
    hands its new models. The whole way: a worker draws it and its
    thumbnail is stored."""
    base, pack_id = pack_with_a_new_picture
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    page.locator('form[action$="/read-again"] button').click()
    page.wait_for_selector("p.job-busy")
    assert page.locator("p.job-busy").inner_text().endswith("Drawing 1 thumbnail.")
    # And its row shows the picture once drawn, with no reload.
    page.locator("td.thumb-cell img").first.wait_for(timeout=90_000)

    conn = library_db.connect(tmp_path / "config")
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            drawn = conn.execute(
                "SELECT COUNT(*) FROM images.thumbnails t JOIN models m ON m.id = t.model_id WHERE m.pack_id = ?",
                (pack_id,),
            ).fetchone()[0]
            if drawn:
                break
            time.sleep(0.5)
    finally:
        conn.close()
    assert drawn == 1
    # The backfill's end, before the server stops under it: the progress
    # control says nothing runs.
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and "activity-idle" not in page.request.get(f"{base}/activity").text():
        time.sleep(0.5)
    assert "activity-idle" in page.request.get(f"{base}/activity").text()
