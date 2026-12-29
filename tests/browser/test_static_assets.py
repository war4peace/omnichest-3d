"""A changed script or stylesheet runs at the next page. Served with no
Cache-Control, a browser kept each for a tenth of the time since it last
changed - six days for an htmx untouched since August - and a hard reload
did not reach the 3D view's viewer.js, which the pack page imports on a
click, after the page has loaded."""

from __future__ import annotations

import os
import shutil
import time

import pytest

from tests.browser.conftest import _config, _seed, _serve, login
from omnichest3d.webui import static_assets
from omnichest3d.webui.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")

WHAT_RUNS = """() => ({
  css: getComputedStyle(document.documentElement).getPropertyValue('--probe').trim(),
  viewer: window.__viewerProbe || '',
})"""


@pytest.fixture
def scratch_static(tmp_path, monkeypatch):
    """A copy of webui/static the test may change, every file dated a
    month back: the browser's own rule would keep such a file three
    days."""
    folder = tmp_path / "static"
    shutil.copytree(static_assets.STATIC_DIR, folder)
    a_month_ago = time.time() - 30 * 24 * 3600
    for path in folder.rglob("*"):
        os.utime(path, (a_month_ago, a_month_ago))
    monkeypatch.setattr(static_assets, "STATIC_DIR", folder)
    return folder


@pytest.fixture
def counted_server(tmp_path, scratch_static):
    """A server over one pack, and the /static addresses it has been
    asked for, with their answers."""
    config = _config(tmp_path)
    pack_id, _ = _seed(config, tmp_path)
    app = create_app(config)
    asked: list[tuple[str, int]] = []

    async def counting(scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/static/"):
            return await app(scope, receive, send)
        query = scope["query_string"].decode()
        address = scope["path"] + (f"?{query}" if query else "")

        async def note(message):
            if message["type"] == "http.response.start":
                asked.append((address, message["status"]))
            await send(message)

        return await app(scope, receive, note)

    base, stop = _serve(config, app=counting)
    yield base, pack_id, asked
    stop()


def _open_and_close_the_3d_view(page):
    page.click("button.row-view")
    page.wait_for_selector('.modal .modal-body[data-viewer-state="ready"]', timeout=30000)
    page.keyboard.press("Escape")
    page.wait_for_selector(".modal", state="detached")


def test_a_changed_script_or_stylesheet_runs_at_the_next_page(browser, scratch_static, counted_server):
    base, pack_id, asked = counted_server
    context = browser.new_context()
    page = context.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    _open_and_close_the_3d_view(page)
    assert page.evaluate(WHAT_RUNS) == {"css": "", "viewer": ""}

    # As a commit to the checkout changes them, with no restart.
    with open(scratch_static / "style.css", "a") as css:
        css.write('\n:root { --probe: "new"; }\n')
    with open(scratch_static / "viewer.js", "a") as js:
        js.write('\nwindow.__viewerProbe = "new";\n')
    asked.clear()

    page.goto(f"{base}/packs")
    page.goto(f"{base}/packs/{pack_id}")
    _open_and_close_the_3d_view(page)
    runs = page.evaluate(WHAT_RUNS)
    context.close()

    assert runs == {"css": '"new"', "viewer": "new"}
    paths = [address.split("?")[0] for address, _ in asked]
    # Fetched again because they changed: once each, under a new address.
    assert paths.count("/static/style.css") == 1
    assert paths.count("/static/viewer.js") == 1
    # Unchanged and named by content: not asked about at all.
    assert "/static/htmx.min.js" not in paths
    assert "/static/three/three.module.js" not in paths
    # Imported by a plain path: asked about, and answered with a 304.
    assert ("/static/three/three.core.js", 304) in asked
