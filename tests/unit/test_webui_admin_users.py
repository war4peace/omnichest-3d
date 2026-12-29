import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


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


def _add_viewer(config, display_name="viewer", password="testpass123") -> int:
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, display_name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    conn.close()
    return user_id


def _login_as_viewer(client, config, display_name="viewer", password="testpass123"):
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    csrf = _extract_csrf(r.text)
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


@pytest.mark.parametrize("name", ["eve\x00x", "tab\there", "zero\u200bwidth", "bidi\u202eflip"])
def test_a_display_name_with_an_unprintable_character_is_refused(client, config, name):
    """A display name reaches the Windows helper's tooltip and its
    config.json, where a NUL crashed it at every start. Refused, not cleaned:
    it is also what its owner types to log in."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/users").text)

    resp = client.post(
        "/admin/users",
        data={
            "display_name": name,
            "password": "supersecret1",
            "confirm_password": "supersecret1",
            "role": "viewer",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert resp.status_code == 400
    assert "printable characters" in resp.text
    conn = library_db.connect(config.config_path)
    assert library_db.count_users(conn) == 1
    conn.close()


def test_create_user_success(client, config):
    _login_as_admin(client)
    r = client.get("/admin/users")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        "/admin/users",
        data={
            "display_name": "newperson",
            "password": "supersecret1",
            "confirm_password": "supersecret1",
            "role": "viewer",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert resp.status_code == 303
    conn = library_db.connect(config.config_path)
    user = library_db.get_user_by_display_name(conn, "newperson")
    conn.close()
    assert user is not None
    assert user["role"] == "viewer"
    assert user["password_hash"] is not None


def test_create_user_duplicate_name_shows_error(client):
    _login_as_admin(client, display_name="owner")
    r = client.get("/admin/users")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        "/admin/users",
        data={
            "display_name": "owner",
            "password": "supersecret1",
            "confirm_password": "supersecret1",
            "role": "viewer",
            "csrf_token": csrf,
        },
    )

    assert resp.status_code == 400
    assert "already exists" in resp.text


def test_change_role_success(client, config):
    _login_as_admin(client)
    viewer_id = _add_viewer(config)
    r = client.get("/admin/users")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/admin/users/{viewer_id}/role",
        data={"role": "admin", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    conn = library_db.connect(config.config_path)
    row = conn.execute("SELECT role FROM users WHERE id = ?", (viewer_id,)).fetchone()
    conn.close()
    assert row["role"] == "admin"


def test_admin_cannot_change_own_role(client, config):
    _login_as_admin(client)
    r = client.get("/admin/users")
    csrf = _extract_csrf(r.text)
    conn = library_db.connect(config.config_path)
    own_id = library_db.get_user_id_by_name(conn, "owner")
    conn.close()

    resp = client.post(
        f"/admin/users/{own_id}/role",
        data={"role": "viewer", "csrf_token": csrf},
    )

    assert resp.status_code == 400


def test_reset_password_success(client, config):
    _login_as_admin(client)
    viewer_id = _add_viewer(config)
    r = client.get("/admin/users")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/admin/users/{viewer_id}/password",
        data={"new_password": "brandnewpass1", "confirm_password": "brandnewpass1", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    _login_as_viewer(client, config, display_name="viewer", password="brandnewpass1")
    profile = client.get("/packs")
    assert profile.status_code == 200


def test_reset_password_mismatch_shows_error(client, config):
    _login_as_admin(client)
    viewer_id = _add_viewer(config)
    r = client.get("/admin/users")
    csrf = _extract_csrf(r.text)

    resp = client.post(
        f"/admin/users/{viewer_id}/password",
        data={"new_password": "brandnewpass1", "confirm_password": "different", "csrf_token": csrf},
    )

    assert resp.status_code == 400
    assert "do not match" in resp.text


def test_user_routes_403_for_viewer(client, config):
    _add_viewer(config)
    _login_as_admin(client)  # ensure an admin exists so /login route works for the viewer
    _login_as_viewer(client, config)

    assert client.get("/admin/users").status_code == 403
    assert client.post("/admin/users", data={}).status_code == 403


def test_a_password_over_bcrypts_limit_is_refused_not_a_500(client, config):
    """`bcrypt` 5.0.0 RAISES over 72 bytes where 4.x silently truncated,
    so without a limit every route that takes a password would answer
    "Internal Server Error" to a passphrase user - or to 25 CJK
    characters, which is 75 bytes. Truncating is the one answer not
    available, since two different long passwords would then log in as
    each other."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/users").text)
    long_password = "p" * 73

    resp = client.post(
        "/admin/users",
        data={
            "display_name": "newperson",
            "password": long_password,
            "confirm_password": long_password,
            "role": "viewer",
            "csrf_token": csrf,
        },
    )

    assert resp.status_code == 400
    assert "72 bytes" in resp.text
    conn = library_db.connect(config.config_path)
    assert library_db.get_user_by_display_name(conn, "newperson") is None
    conn.close()


def test_the_limit_counts_bytes_not_characters(client, config):
    """25 CJK characters are 75 bytes, and bcrypt counts bytes."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/users").text)
    cjk = "四" * 25

    resp = client.post(
        "/admin/users",
        data={
            "display_name": "newperson",
            "password": cjk,
            "confirm_password": cjk,
            "role": "viewer",
            "csrf_token": csrf,
        },
    )

    assert resp.status_code == 400
    assert "72 bytes" in resp.text
    # And 24 of them, which is 72, is a password like any other.
    csrf = _extract_csrf(client.get("/admin/users").text)
    shorter = "四" * 24
    resp = client.post(
        "/admin/users",
        data={
            "display_name": "newperson",
            "password": shorter,
            "confirm_password": shorter,
            "role": "viewer",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_resetting_a_password_has_the_same_limit(client, config):
    _login_as_admin(client)
    viewer_id = _add_viewer(config)
    csrf = _extract_csrf(client.get("/admin/users").text)
    long_password = "p" * 73

    resp = client.post(
        f"/admin/users/{viewer_id}/password",
        data={"new_password": long_password, "confirm_password": long_password, "csrf_token": csrf},
    )

    assert resp.status_code == 400
    assert "72 bytes" in resp.text
