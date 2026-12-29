import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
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


def _login_as_admin(client, display_name="owner", password="testpass123"):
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


def _login_as_viewer(client, config, display_name="viewer", password="testpass123"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, display_name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    csrf = _extract_csrf(r.text)
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": csrf},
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


def test_set_status_only_persists(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/packs/{pack_id}/models/{model_id}/printed-status",
        data={"status": "successful", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/packs/{pack_id}"
    conn = library_db.connect(config.config_path)
    model = library_db.get_model(conn, model_id)
    conn.close()
    assert model["printed_status"] == "successful"
    assert model["printer_id"] is None


def test_status_and_printer_are_two_saves_and_neither_undoes_the_other(client, config, tmp_path):
    """Two self-saving controls, so this is the assertion that they do
    not interfere: setting the printer must leave the status alone, and
    setting the status must leave the printer alone."""
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    printer_id = library_db.add_printer(conn, "Saturn 3", "resin")
    conn.close()

    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)
    client.post(
        f"/packs/{pack_id}/models/{model_id}/printed-status",
        data={"status": "successful", "csrf_token": csrf},
        follow_redirects=False,
    )
    client.post(
        f"/packs/{pack_id}/models/{model_id}/printer",
        data={"printer_id": str(printer_id), "csrf_token": csrf},
        follow_redirects=False,
    )

    conn = library_db.connect(config.config_path)
    model = library_db.get_model(conn, model_id)
    conn.close()
    assert model["printed_status"] == "successful"
    assert model["printer_id"] == printer_id
    # And the row says so once its controls are open.
    row = client.get(f"/packs/{pack_id}/models/{model_id}/edit")
    assert "Saturn 3" in row.text
    assert "selected" in row.text


def test_the_printer_shows_on_the_row_without_opening_it(client, config, tmp_path):
    """The display row carries no <select> at all - that is the whole
    saving - so what it has already been set to has to be readable
    without clicking Edit."""
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    printer_id = library_db.add_printer(conn, "Saturn 3", "resin")
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id=printer_id)
    conn.close()

    r = client.get(f"/packs/{pack_id}")

    assert "Saturn 3" in r.text
    assert "successful" in r.text
    assert "<select" not in r.text


def test_clearing_printer_link_actually_unlinks(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    printer_id = library_db.add_printer(conn, "Saturn 3", "resin")
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id=printer_id)
    conn.close()

    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)
    client.post(
        f"/packs/{pack_id}/models/{model_id}/printer",
        data={"printer_id": "", "csrf_token": csrf},
        follow_redirects=False,
    )

    conn = library_db.connect(config.config_path)
    model = library_db.get_model(conn, model_id)
    conn.close()
    assert model["printer_id"] is None
    assert model["printed_status"] == "successful"  # untouched by the printer's own save


def test_404_for_model_not_in_pack(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path, "pack one")
    other_pack_id, _ = _seed_pack(config, tmp_path, "pack two")
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/packs/{other_pack_id}/models/{model_id}/printed-status",
        data={"status": "successful", "csrf_token": csrf},
    )
    assert resp.status_code == 404

    resp2 = client.post(
        f"/packs/{pack_id}/models/999999/printed-status",
        data={"status": "successful", "csrf_token": csrf},
    )
    assert resp2.status_code == 404


def test_400_for_invalid_status(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/packs/{pack_id}/models/{model_id}/printed-status",
        data={"status": "maybe", "csrf_token": csrf},
    )
    assert resp.status_code == 400


def test_400_for_nonexistent_printer(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/packs/{pack_id}/models/{model_id}/printer",
        data={"printer_id": "999999", "csrf_token": csrf},
    )
    assert resp.status_code == 400


def test_400_for_malformed_printer_id(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/packs/{pack_id}/models/{model_id}/printer",
        data={"printer_id": "not-a-number", "csrf_token": csrf},
    )
    assert resp.status_code == 400


def test_viewer_can_set_printed_status(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    _login_as_viewer(client, config)

    r = client.get(f"/packs/{pack_id}")
    csrf = _extract_csrf(r.text)
    resp = client.post(
        f"/packs/{pack_id}/models/{model_id}/printed-status",
        data={"status": "failed", "printer_id": "", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    conn = library_db.connect(config.config_path)
    model = library_db.get_model(conn, model_id)
    conn.close()
    assert model["printed_status"] == "failed"


def test_a_retired_printer_leaves_the_picker_unless_the_model_already_names_it(client, config, tmp_path):
    """A retired printer is offered no more (architecture.md, "A retired printer's prints"). But a
    model that already points at one must still show it selected - otherwise the picker says "(no
    printer)" for a value that is set, and the next no-JS Save would make that true."""
    _login_as_admin(client)
    pack_id, model_id = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.add_printer(conn, "Bambu A1", "fdm")
    sold = library_db.add_printer(conn, "CR-10 MAX", "fdm")
    library_db.set_printer_status(conn, sold, library_db.RETIRED)
    conn.close()

    picker = client.get(f"/packs/{pack_id}?edit={model_id}").text
    assert ">Bambu A1</option>" in picker
    assert "CR-10 MAX" not in picker

    conn = library_db.connect(config.config_path)
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id=sold)
    conn.close()

    picker = client.get(f"/packs/{pack_id}?edit={model_id}").text
    assert f'<option value="{sold}" selected>CR-10 MAX</option>' in picker
