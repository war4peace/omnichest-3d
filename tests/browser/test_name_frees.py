"""A new name freeing the download held for it, in a real browser.

What only a browser can show: the 3MF's box and the zip's box are in two
tables, and leaving the first swaps the second out of band, so the row
held for the name says it is free in place, with nothing reloaded. The
page drawn again has the zip planned. The server's half is
tests/unit/test_set_member_names.py.
"""

from __future__ import annotations

import pytest

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.planning.dryrun import run_dry_run

from tests.browser.conftest import _serve, login
from tests.unit.test_set_member_names import _husk

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def husk(tmp_path):
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
        render_after_run=False,
    )
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
    finally:
        conn.close()
    _husk(config)
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(config).unit_plans}
    base, stop = _serve(config)
    yield base, ids
    stop()


def test_renaming_the_download_with_the_name_frees_the_other_in_place(browser, husk):
    base, ids = husk
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".name-cell", timeout=60000)

    held = page.locator(f"#name-cell-{ids['husk+Red+AMS_stls']}")
    # Held in Attention required, with a box of its own now.
    expect(page.get_by_label("Pack name for husk+Red+AMS_stls.zip")).to_have_value("husk Red AMS")

    page.evaluate(
        "() => { window.__settled = false;"
        " document.body.addEventListener('htmx:afterSettle', () => { window.__settled = true; }); }"
    )
    page.get_by_label("Pack name for husk+Red+AMS.3mf").fill("husk Red AMS 3MF")
    page.keyboard.press("Tab")
    page.wait_for_function("() => window.__settled === true")

    expect(page.locator(f"#name-cell-{ids['husk+Red+AMS']}")).to_contain_text(
        "husk+Red+AMS_stls can be “husk Red AMS” now."
    )
    expect(held).to_contain_text("No other download is going to this name now, so the run makes it a pack under it.")

    page.reload()
    expect(page.locator("text=Same name as another download")).to_have_count(0)
    expect(page.get_by_label("Pack name for husk+Red+AMS_stls.zip")).to_have_value("husk Red AMS")
    page.close()
