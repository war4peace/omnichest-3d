import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.execution.pack_scan import scan_pack
from pathlib import Path


def _config(tmp_path) -> Config:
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
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login(client, display_name="owner", password="testpass123"):
    r = client.get("/setup")
    csrf = _extract_csrf(r.text)
    client.post(
        "/setup",
        data={
            "display_name": display_name,
            "password": password,
            "confirm_password": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def _seed_pack(config, tmp_path, name="cool pack"):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()
    return pack_id, model_id


def test_toggle_pack_favorite_round_trips(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/marks/favorite/pack/{pack_id}", data={"csrf_token": csrf}, follow_redirects=False
    )
    assert resp.status_code == 303

    conn = library_db.connect(config.config_path)
    favorited, _ = library_db.pack_marks_for_user(conn, pack_id, 1)
    conn.close()
    assert favorited is True

    resp2 = client.post(f"/marks/favorite/pack/{pack_id}", data={"csrf_token": csrf}, follow_redirects=False)
    assert resp2.status_code == 303
    conn = library_db.connect(config.config_path)
    favorited, _ = library_db.pack_marks_for_user(conn, pack_id, 1)
    conn.close()
    assert favorited is False


def test_toggle_model_wishlist_round_trips(client, config, tmp_path):
    _login(client)
    _, model_id = _seed_pack(config, tmp_path)
    r = client.get("/packs")
    csrf = _extract_csrf(r.text)

    client.post(f"/marks/wishlist/model/{model_id}", data={"csrf_token": csrf}, follow_redirects=False)

    conn = library_db.connect(config.config_path)
    row = conn.execute(
        "SELECT 1 FROM user_marks WHERE model_id = ? AND kind = 'wishlist'", (model_id,)
    ).fetchone()
    conn.close()
    assert row is not None


def test_toggle_hx_request_returns_button_fragment(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/marks/favorite/pack/{pack_id}",
        data={"csrf_token": csrf},
        headers={"HX-Request": "true"},
    )

    assert resp.status_code == 200
    assert "<html" not in resp.text
    assert f"/marks/favorite/pack/{pack_id}" in resp.text
    assert "active" in resp.text  # now favorited


def test_toggle_non_hx_redirects_to_referer(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/marks/favorite/pack/{pack_id}",
        data={"csrf_token": csrf},
        headers={"Referer": "http://testserver/wishlist"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "http://testserver/wishlist"


def test_toggle_404_for_unknown_kind_or_entity(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    assert client.post(f"/marks/nonsense/pack/{pack_id}", data={"csrf_token": csrf}).status_code == 404
    assert client.post(f"/marks/favorite/folder/{pack_id}", data={"csrf_token": csrf}).status_code == 404
    assert client.post("/marks/favorite/pack/999999", data={"csrf_token": csrf}).status_code == 404
    assert client.post("/marks/favorite/model/999999", data={"csrf_token": csrf}).status_code == 404


def test_toggle_requires_csrf(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    resp = client.post(f"/marks/favorite/pack/{pack_id}", data={"csrf_token": "wrong"})
    assert resp.status_code == 403
