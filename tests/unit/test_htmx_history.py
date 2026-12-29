"""The back button on pages whose URL htmx changes
(webui/htmx_history.py): a history restore is answered with the whole
page, and every HTML answer says it depends on HX-Request.

What the browser then does with that is tests/browser/test_history.py.
"""

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.htmx_history import HtmxHistory

HTMX = {"HX-Request": "true"}
# Exactly what htmx 2.0.10 sends when it has no snapshot for the page the
# reader went back to (`historyRestoreAsHxRequest` is on by default).
RESTORE = {"HX-Request": "true", "HX-History-Restore-Request": "true"}
PAGE = '<header class="site-header">'


@pytest.fixture
def config(tmp_path):
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/setup").text).group(1)
        c.post(
            "/setup",
            data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
                  "csrf_token": csrf},
            follow_redirects=False,
        )
        yield c


@pytest.fixture
def pack_id(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Anime" / "Kit"
    dest.mkdir(parents=True)
    (dest / "Arm.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-kit", display_name="Kit", kind="single_archive", sources=["/stl_dl/kit.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack


@pytest.mark.parametrize("path", ["/packs/{pack}?q=Arm", "/packs?q=Kit"])
def test_a_history_restore_is_answered_with_the_whole_page(client, pack_id, path):
    """Each must be the whole page: the list alone would be put in place
    of the whole <body> by htmx: no header, no search box, no selection."""
    url = path.format(pack=pack_id)
    swapped = client.get(url, headers=HTMX).text
    assert PAGE not in swapped  # a swap still gets only what it swaps

    restored = client.get(url, headers=RESTORE)
    assert restored.status_code == 200
    # The very page a plain navigation to the URL gets.
    assert restored.text == client.get(url).text
    assert PAGE in restored.text


def test_only_a_true_restore_header_counts(client, pack_id):
    assert PAGE not in client.get(f"/packs/{pack_id}", headers={**HTMX, "HX-History-Restore-Request": "false"}).text
    assert PAGE in client.get(f"/packs/{pack_id}", headers={**HTMX, "HX-History-Restore-Request": "TRUE"}).text


@pytest.mark.parametrize("headers", [{}, HTMX, RESTORE])
def test_every_html_answer_says_it_depends_on_hx_request(client, pack_id, headers):
    """Without it the browser kept one answer per URL: a search fetched
    the list for /packs/7?q=arm, and Back to that URL from another page
    showed the list as the page."""
    for url in (f"/packs/{pack_id}?q=Arm", "/packs"):
        assert client.get(url, headers=headers).headers["vary"] == "HX-Request"


def test_what_is_not_html_is_left_alone(client, pack_id):
    assert "vary" not in client.get("/api/helper/v1/hello").headers
    assert "hx-request" not in client.get("/static/style.css").headers.get("vary", "").lower()
    zipped = client.get(f"/packs/{pack_id}/download")
    assert zipped.headers["content-type"] == "application/zip"
    assert "vary" not in zipped.headers


def test_a_vary_the_response_already_has_is_kept():
    app = FastAPI()

    @app.get("/page")
    def page():
        return HTMLResponse("<p>hi</p>", headers={"Vary": "Accept-Encoding"})

    @app.get("/data")
    def data():
        return JSONResponse({"hi": 1})

    app.add_middleware(HtmxHistory)
    with TestClient(app) as c:
        assert c.get("/page").headers["vary"] == "Accept-Encoding, HX-Request"
        assert "vary" not in c.get("/data").headers
