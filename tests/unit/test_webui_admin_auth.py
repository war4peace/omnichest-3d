import asyncio
import re
import time

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import routes_auth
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


def _login_as_viewer(client, config, display_name="viewer", password="testpass123"):
    _login_as_admin(client)  # ensures an admin exists so /login is used, not /setup, for the viewer too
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


def test_admin_route_redirects_unauthenticated_to_login(client):
    r = client.get("/admin/import", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Fadmin%2Fimport"


def test_admin_route_403_for_viewer(client, config):
    _login_as_viewer(client, config)
    r = client.get("/admin/import")
    assert r.status_code == 403


def test_admin_route_200_for_admin(client):
    _login_as_admin(client)
    r = client.get("/admin/import")
    assert r.status_code == 200


def test_nav_shows_admin_link_for_admin_only(client, config):
    _login_as_admin(client)
    r = client.get("/packs")
    assert 'href="/admin/import"' in r.text

    _login_as_viewer(client, config)
    r2 = client.get("/packs")
    assert 'href="/admin/import"' not in r2.text


# Auth hygiene: expired sessions are pruned at startup, CSRF is compared
# in constant time, and a failed login is held to a floor. Never a
# lockout, which is why the throttle carries no per-IP state and so has
# no reverse-proxy problem to solve.


def _post_login(client, display_name, password):
    csrf = _extract_csrf(client.get("/login").text)
    return client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


@pytest.fixture
def fast_floor(monkeypatch):
    """A floor of its own for the tests that measure one: the suite runs
    with none (tests/conftest.py), and the shipped 3 s is more than it can
    afford per test. test_the_shipped_failed_login_floor_is_three_seconds
    pins the real value so this patch cannot quietly become the only thing
    under test."""
    monkeypatch.setattr(routes_auth, "FAILED_LOGIN_FLOOR_SECONDS", 0.3)
    return 0.3


def test_the_shipped_bcrypt_cost_is_twelve(cheap_bcrypt):
    """The suite runs bcrypt at 4 rounds (tests/conftest.py); this is what
    stops that from quietly becoming the only cost anything checks."""
    assert cheap_bcrypt == 12


def test_a_stored_password_uses_the_configured_cost():
    """The knob is really wired: the hash carries the cost it was made
    with, and it is the one hash_password was told to use."""
    from omnichest3d.webui import auth

    assert auth.hash_password("correct horse").startswith(f"$2b${auth.BCRYPT_ROUNDS:02d}$")


def test_the_shipped_failed_login_floor_is_three_seconds(no_login_floor):
    """The suite runs with no floor (tests/conftest.py); this is what
    stops that from quietly becoming the only floor anything checks."""
    assert no_login_floor == 3.0


def test_every_module_that_binds_the_login_floor_is_patched():
    """Each `from omnichest3d.webui.auth import FAILED_LOGIN_FLOOR_SECONDS`
    is its own binding, and one the fixture misses makes every refusal
    through it wait the full 3 s - correct, just slow, which is the
    failure nobody would notice. The app is imported first so every route
    module is in sys.modules to be asked."""
    import sys

    import omnichest3d.webui.app  # noqa: F401

    unpatched = sorted(
        name
        for name, module in list(sys.modules.items())
        if name.startswith("omnichest3d") and getattr(module, "FAILED_LOGIN_FLOOR_SECONDS", 0.0) != 0.0
    )
    assert unpatched == [], f"bind FAILED_LOGIN_FLOOR_SECONDS but the fixture does not patch them: {unpatched}"


def test_a_failed_login_is_not_answered_before_the_floor(client, fast_floor):
    _login_as_admin(client)
    client.cookies.delete("omnichest_session")

    start = time.monotonic()
    r = _post_login(client, "owner", "wrongpassword")
    elapsed = time.monotonic() - start

    assert r.status_code == 400
    assert elapsed >= fast_floor


def test_a_successful_login_is_not_delayed(client, fast_floor):
    _login_as_admin(client)
    client.cookies.delete("omnichest_session")

    start = time.monotonic()
    r = _post_login(client, "owner", "testpass123")
    elapsed = time.monotonic() - start

    assert r.status_code == 303
    assert elapsed < fast_floor


def test_an_unknown_user_takes_as_long_as_a_wrong_password(client, fast_floor):
    """A floor rather than an added delay, so the two paths cannot be
    told apart by timing. Without it an unknown user returns without
    touching bcrypt at all, and a known one pays 187 ms - which is an
    account-enumeration oracle."""
    _login_as_admin(client)
    client.cookies.delete("omnichest_session")

    start = time.monotonic()
    _post_login(client, "owner", "wrongpassword")
    known = time.monotonic() - start

    start = time.monotonic()
    _post_login(client, "nobody-at-all", "wrongpassword")
    unknown = time.monotonic() - start

    assert known >= fast_floor and unknown >= fast_floor


def test_repeated_failures_never_lock_the_account_out(client, fast_floor):
    """Never lock out. Five wrong passwords must not stand between the
    real user and the sixth, correct one."""
    _login_as_admin(client)
    client.cookies.delete("omnichest_session")
    for _ in range(5):
        assert _post_login(client, "owner", "wrongpassword").status_code == 400

    start = time.monotonic()
    r = _post_login(client, "owner", "testpass123")
    elapsed = time.monotonic() - start

    assert r.status_code == 303
    assert elapsed < fast_floor, "a correct password after failures must not be delayed either"


def test_the_floor_holds_no_worker_thread(client, monkeypatch):
    """`time.sleep` here would hold one of anyio's threadpool workers for
    the whole floor - and every OTHER route in this app is a sync def, so
    failing logins would starve them. Awaited, the wait holds nothing.

    Pinned by what actually goes wrong: a bystander request served while
    three failed logins are in flight. The threadpool is squeezed to one
    worker so the difference is unambiguous rather than a race - with the
    wait awaited the bystander only queues behind bcrypt (~187 ms each),
    with it slept it queues behind the floors too.
    """
    monkeypatch.setattr(routes_auth, "FAILED_LOGIN_FLOOR_SECONDS", 1.0)
    _login_as_admin(client)
    client.cookies.delete("omnichest_session")
    csrf = _extract_csrf(client.get("/login").text)
    cookies = dict(client.cookies)
    app = client.app

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as c:
            logins = [
                c.post("/login", data={"display_name": "owner", "password": "wrong", "csrf_token": csrf})
                for _ in range(3)
            ]

            async def bystander():
                await anyio.sleep(0.05)  # let the logins get in first
                start = time.monotonic()
                r = await c.get("/login")
                return r.status_code, time.monotonic() - start

            *login_results, (code, waited) = await asyncio.gather(*logins, bystander())
            return [r.status_code for r in login_results], code, waited

    login_codes, bystander_code, waited = asyncio.run(scenario())

    assert login_codes == [400, 400, 400]
    assert bystander_code == 200
    assert waited < 1.0, f"a bystander request waited {waited:.2f}s behind failing logins"


def test_csrf_rejects_a_token_that_does_not_match(client):
    _login_as_admin(client)

    r = client.post(
        "/logout", data={"csrf_token": "not-the-right-token"}, follow_redirects=False
    )

    assert r.status_code == 403


def test_csrf_rejects_a_non_ascii_token_without_crashing(client):
    """secrets.compare_digest raises TypeError on a non-ASCII str, and
    this value comes straight off a form - so comparing str would turn a
    failed CSRF check into a 500. The comparison is on bytes."""
    _login_as_admin(client)

    r = client.post("/logout", data={"csrf_token": "tökén-ünicode"}, follow_redirects=False)

    assert r.status_code == 403


def test_expired_sessions_are_pruned_at_startup(config):
    with TestClient(create_app(config)) as c:
        _login_as_admin(c)

    conn = library_db.connect(config.config_path)
    live = conn.execute("SELECT token_hash FROM sessions").fetchone()[0]
    with conn:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) "
            "SELECT 'stale-token', user_id, created_at, '2020-01-01T00:00:00+00:00' FROM sessions"
        )
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2
    conn.close()

    with TestClient(create_app(config)):
        pass

    conn = library_db.connect(config.config_path)
    remaining = [row["token_hash"] for row in conn.execute("SELECT token_hash FROM sessions")]
    conn.close()
    assert remaining == [live], "the expired row must go and the live one must stay"


def test_delete_expired_sessions_reports_how_many_it_removed(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    user_id = library_db.add_user(conn, "owner", role="admin")
    with conn:
        conn.executemany(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            [
                ("dead-1", user_id, "2020-01-01T00:00:00+00:00", "2020-01-02T00:00:00+00:00"),
                ("dead-2", user_id, "2020-01-01T00:00:00+00:00", "2020-01-02T00:00:00+00:00"),
                ("alive", user_id, "2020-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"),
            ],
        )

    assert library_db.delete_expired_sessions(conn) == 2
    assert library_db.delete_expired_sessions(conn) == 0
    assert [r["token_hash"] for r in conn.execute("SELECT token_hash FROM sessions")] == ["alive"]
    conn.close()
