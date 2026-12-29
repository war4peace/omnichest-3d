"""Scripts and the stylesheet are named by their content and say how long
to keep them, so a changed one reaches a browser at its next page
(webui/static_assets.py). That a browser really does so is a browser test
(tests/browser/test_static_assets.py)."""

from __future__ import annotations

import hashlib
import os
import re

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

from tests.unit.test_webui_viewer import _client, _config, _login, _seed
from omnichest3d import library_db
from omnichest3d.webui import static_assets
from omnichest3d.webui.static_assets import ASK_EVERY_TIME, KEEP, StaticAssets, static_url
from omnichest3d.webui.templating import TEMPLATES_DIR


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


# --- the address ---


def test_a_file_is_named_by_its_content_and_not_by_its_date(tmp_path, monkeypatch):
    monkeypatch.setattr(static_assets, "STATIC_DIR", tmp_path)
    script = tmp_path / "a.js"
    script.write_bytes(b"one")
    assert static_url("a.js") == f"/static/a.js?v={_version(b'one')}"

    # A checkout, a copy or a touch dates a file again without changing it:
    # the browser's copy is still the right one.
    a_year_ago = script.stat().st_mtime - 365 * 24 * 3600
    os.utime(script, (a_year_ago, a_year_ago))
    assert static_url("a.js") == f"/static/a.js?v={_version(b'one')}"

    # Changed, even to the same size, it is a new address at once - no
    # restart, as the folder is served as it is on disk.
    script.write_bytes(b"two")
    assert static_url("a.js") == f"/static/a.js?v={_version(b'two')}"


def test_a_file_that_is_not_there_keeps_its_plain_address(tmp_path, monkeypatch):
    monkeypatch.setattr(static_assets, "STATIC_DIR", tmp_path)
    assert static_url("gone.js") == "/static/gone.js"


# --- how long a browser keeps it ---


def _served(folder) -> TestClient:
    return TestClient(Starlette(routes=[Mount("/static", StaticAssets(directory=str(folder)))]))


def _both(client, url):
    """The 200 and the 304 that follows it."""
    first = client.get(url)
    again = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert (first.status_code, again.status_code) == (200, 304)
    return first, again


def test_a_file_asked_for_by_its_content_is_kept_and_never_asked_about(tmp_path):
    (tmp_path / "a.js").write_bytes(b"one")
    for response in _both(_served(tmp_path), f"/static/a.js?v={_version(b'one')}"):
        assert response.headers["cache-control"] == KEEP == "public, max-age=31536000, immutable"


def test_a_file_asked_for_any_other_way_is_asked_about_every_time(tmp_path):
    """By its plain path, as a script imports three.core.js, the addons and
    viewer-worker.js; or by content it no longer has, from a page drawn
    before it changed - that one gets the new file, and must not be kept
    for a year under the old address."""
    (tmp_path / "a.js").write_bytes(b"one")
    client = _served(tmp_path)
    old = f"/static/a.js?v={_version(b'one')}"
    assert client.get(old).headers["cache-control"] == KEEP
    (tmp_path / "a.js").write_bytes(b"two")

    for url in ("/static/a.js", old, "/static/a.js?v=", "/static/a.js?x=1"):
        for response in _both(client, url):
            assert response.headers["cache-control"] == ASK_EVERY_TIME == "no-cache", url
    assert client.get(old).content == b"two"
    assert client.get(f"/static/a.js?v={_version(b'two')}").headers["cache-control"] == KEEP


def test_the_app_serves_the_static_folder_this_way(config):
    client = _client(config)
    assert client.get(static_url("style.css")).headers["cache-control"] == KEEP
    assert client.get("/static/three/three.core.js").headers["cache-control"] == ASK_EVERY_TIME


# --- the pages ---


def test_no_template_names_a_static_file_by_its_plain_path():
    """A file named by its plain path is asked about at every page; one
    named through static_url is not. The import map's addons prefix is the
    one exception: it maps a folder, and a folder has no content to name."""
    allowed = {'"three/addons/": "/static/three/addons/"'}
    for template in TEMPLATES_DIR.rglob("*.html"):
        text = re.sub(r"\{#.*?#\}", "", template.read_text(), flags=re.DOTALL)
        for line in text.splitlines():
            if "/static/" in line:
                assert line.strip().rstrip(",") in allowed, f"{template.name}: {line.strip()}"
        for name in re.findall(r"static_url\(['\"]([^'\"]+)['\"]\)", text):
            assert (static_assets.STATIC_DIR / name).is_file(), f"{template.name} names {name}, which is not there"


def test_every_page_names_its_scripts_and_stylesheet_by_their_content(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    pack_page = client.get(f"/packs/{pack_id}").text
    view_page = client.get(f"/packs/{pack_id}/models/{model_id}/view").text

    for page in (pack_page, view_page):
        assert f'<link rel="stylesheet" href="{static_url("style.css")}">' in page
        assert f'<script src="{static_url("htmx.min.js")}"></script>' in page
        assert f'"three": "{static_url("three/three.module.js")}"' in page
    assert f"import('{static_url('viewer.js')}')" in pack_page
    assert f"import {{ mountViewer }} from '{static_url('viewer.js')}';" in view_page
    assert re.search(r"/static/viewer\.js\?v=[0-9a-f]{12}'", pack_page)


# --- the icon ---


def test_the_icon_is_served_without_an_account_and_named_on_every_page(config):
    """Unraid's Docker page fetches the template's icon with no account,
    and keeps what it gets; a browser's tab shows the same cube, the
    helpers' own."""
    client = _client(config)
    served = client.get("/static/icon.png")
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert served.content[:8] == b"\x89PNG\r\n\x1a\n"

    library_db.initialize_schema(library_db.connect(config.config_path))
    first_page = client.get("/setup")
    assert f'<link rel="icon" type="image/png" href="{static_url("icon.png")}">' in first_page.text
