"""One library's models with no thumbnail, in a browser
(webui/skipped_list.py).

A heading's link draws that heading alone again, so a heading the admin
opened stays open while another opens, and a list opens in place under
what opened it, with no new page. Drawn at a desktop width. The routes'
half is in tests/unit/test_webui_admin_pipeline.py.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: Each model's reason and detail: Unreadable holds three, as two rows,
#: and No geometry one.
_RECORDED = {
    "a.stl": ("unreadable", "the reader returned a bare box"),
    "b.stl": ("unreadable", "the reader returned a bare box"),
    "c.stl": ("unreadable", "AssimpError: no faces"),
    "d.stl": ("no_geometry", "the reader found no triangles in it"),
}


@pytest.fixture
def skipped_server(tmp_path):
    config = _config(tmp_path)
    pack = config.stl_out_path / "_UNSORTED" / "Pack"
    pack.mkdir(parents=True)
    for name in _RECORDED:
        (pack / name).write_bytes(b"solid nothing\nendsolid nothing\n")
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    try:
        for name, (reason, detail) in _RECORDED.items():
            (model_id,) = conn.execute("SELECT id FROM models WHERE relative_path = ?", (name,)).fetchone()
            library_db.record_thumbnail_failure(conn, model_id, reason, detail)
        conn.commit()
    finally:
        conn.close()
    base, stop = _serve(config)
    yield base
    stop()


def test_a_heading_opens_in_place_and_leaves_the_others_as_they_were(browser, skipped_server):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, skipped_server)
    address = f"{skipped_server}/admin/thumbnails/skipped?library=1"
    page.goto(address)
    # Set on the page as drawn: a new page would not have it.
    page.evaluate("window.sameSkippedPage = true")
    unreadable = page.locator("#skip-unreadable")
    geometry = page.locator("#skip-no_geometry")

    expect(page.locator(".skipped-row")).to_have_count(0)
    unreadable.get_by_role("link", name="Unreadable").click()
    expect(unreadable.locator(".skipped-row")).to_have_count(2)
    geometry.get_by_role("link", name="No geometry").click()
    expect(geometry.locator(".skipped-row")).to_have_count(1)
    expect(unreadable.locator(".skipped-row")).to_have_count(2)
    expect(unreadable.get_by_role("link", name="Unreadable")).to_have_attribute("aria-expanded", "true")

    # List them under its own row; Detailed list above the rows.
    unreadable.get_by_role("link", name="List them").first.click()
    expect(unreadable.locator(".skipped-list")).to_contain_text("a.stl")
    expect(unreadable.get_by_role("link", name="Hide", exact=True)).to_have_count(1)
    geometry.get_by_role("link", name="Detailed list").click()
    expect(geometry.locator(".skipped-list")).to_contain_text("The reader found no triangles in it")
    expect(unreadable.locator(".skipped-list")).to_contain_text("b.stl")
    expect(geometry.locator(".skipped-row")).to_have_count(1)

    # Closing a heading closes its rows and keeps its Detailed list.
    geometry.get_by_role("link", name="No geometry").click()
    expect(geometry.locator(".skipped-row")).to_have_count(0)
    expect(geometry.locator(".skipped-list")).to_contain_text("d.stl")
    expect(unreadable.locator(".skipped-row")).to_have_count(2)

    assert page.url == address
    assert page.evaluate("window.sameSkippedPage") is True
