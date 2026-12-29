"""A model's thumbnail cell on the pack page shows the picture once the
thumbnails running now have drawn it, with no reload (a 3MF Read again
handed over was drawn, and its row went on showing no picture until the
page was loaded again)."""

from __future__ import annotations

import io
import threading

import pytest
from PIL import Image

from tests.browser.conftest import _config, _cube_stl_bytes, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app


@pytest.fixture
def waiting_pack(tmp_path):
    """A pack whose one model is not drawn yet, the thumbnail slot held
    by a job until the test lets it go - as a backfill drawing it is."""
    config = _config(tmp_path)
    folder = tmp_path / "stl_out" / "_UNSORTED" / "Stitch"
    folder.mkdir(parents=True)
    (folder / "walrus-flat-back_AMS.stl").write_bytes(_cube_stl_bytes())
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(folder))["id"]
    model_id = conn.execute("SELECT id FROM models WHERE pack_id = ?", (pack_id,)).fetchone()[0]
    conn.close()
    app = create_app(config)
    release = threading.Event()
    base, stop = _serve(config, app=app)
    assert app.state.thumbnail_backfill_jobs.start("thumbnail_backfill", lambda cancel: release.wait(60) and "done")
    yield base, config, pack_id, model_id
    release.set()
    stop()


def test_the_picture_appears_once_it_is_drawn_without_a_reload(browser, waiting_pack):
    base, config, pack_id, model_id = waiting_pack
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    cell = page.locator(f"#thumb-{model_id}")
    assert cell.locator(".no-thumb").count() == 1
    loaded = page.evaluate("() => performance.getEntriesByType('navigation').length")

    # The backfill stores it, as a worker's drawing is stored.
    picture = io.BytesIO()
    Image.new("RGB", (256, 256), (40, 120, 220)).save(picture, format="WEBP")
    conn = library_db.connect(config.config_path)
    library_db.record_thumbnail(conn, model_id, picture.getvalue())
    conn.close()

    cell.locator("img").wait_for(timeout=15_000)
    assert cell.locator("img").get_attribute("src").startswith(f"/thumbnails/{model_id}?v=")
    # The same page, not a new one, and the cell asks no more.
    assert page.evaluate("() => performance.getEntriesByType('navigation').length") == loaded
    assert page.locator(f"#thumb-{model_id}").get_attribute("hx-get") is None
