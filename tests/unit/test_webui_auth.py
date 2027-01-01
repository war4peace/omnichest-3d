import re
import threading

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import deps, route_audit
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import SESSION_COOKIE_NAME


def _config(tmp_path) -> Config:
    cfg_dir = tmp_path / "config"
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=cfg_dir,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(_config(tmp_path))) as c:
        yield c


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no csrf_token hidden input found in the page"
    return match.group(1)


def _complete_setup(client, display_name="owner", password="testpass123"):
    r = client.get("/setup")
    csrf = _extract_csrf(r.text)
    return client.post(
        "/setup",
        data={
            "display_name": display_name,
            "password": password,
            "confirm_password": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def test_setup_form_served_when_no_users_exist(client):
    r = client.get("/setup")
    assert r.status_code == 200
    assert "csrf_token" in r.text


def test_setup_redirects_to_login_once_a_user_exists(client):
    _complete_setup(client)
    client.cookies.clear()

    r = client.get("/setup", follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_login_redirects_to_setup_when_no_users_exist(client):
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/setup"


def test_completing_setup_creates_a_session_and_grants_access(client):
    r = _complete_setup(client)

    assert r.status_code == 303
    assert r.headers["location"] == "/setup/theme"
    assert "omnichest_session" in client.cookies

    packs = client.get("/packs")
    assert packs.status_code == 200
    assert 'title="Logged in as owner"' in packs.text


def test_setup_refuses_a_display_name_with_a_control_character(client):
    """The first account's name goes where every other one does - the
    helper's tooltip and config.json."""
    r = _complete_setup(client, display_name="own\x00er")

    assert r.status_code == 400
    assert "printable characters" in r.text
    assert "omnichest_session" not in client.cookies


def test_second_setup_after_admin_exists_is_rejected(client):
    _complete_setup(client)
    client.cookies.clear()

    csrf = _extract_csrf(client.get("/setup", follow_redirects=True).text)
    r = client.post(
        "/setup",
        data={
            "display_name": "intruder",
            "password": "whatever123",
            "confirm_password": "whatever123",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_wrong_password_shows_error_and_sets_no_session(client):
    _complete_setup(client)
    client.cookies.delete("omnichest_session")

    csrf = _extract_csrf(client.get("/login").text)
    r = client.post(
        "/login",
        data={"display_name": "owner", "password": "wrong-password", "csrf_token": csrf},
    )

    assert r.status_code == 400
    assert "Invalid display name or password" in r.text
    assert "omnichest_session" not in client.cookies


def test_correct_password_logs_in(client):
    _complete_setup(client)
    client.cookies.delete("omnichest_session")

    csrf = _extract_csrf(client.get("/login").text)
    r = client.post(
        "/login",
        data={"display_name": "owner", "password": "testpass123", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert "omnichest_session" in client.cookies


def test_missing_csrf_token_on_login_is_rejected(client):
    _complete_setup(client)
    client.cookies.delete("omnichest_session")

    r = client.post(
        "/login",
        data={"display_name": "owner", "password": "testpass123", "csrf_token": "not-the-real-token"},
    )

    assert r.status_code == 403


def test_packs_without_session_redirects_to_login(client):
    r = client.get("/packs", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Fpacks"


# --- the page asked for, kept across the login ---


def _logged_out(client):
    _complete_setup(client)
    # The rest of the setup wizard, which a login would lead back to.
    client.post("/setup/cancel", data={"csrf_token": _extract_csrf(client.get("/setup/cancel").text)})
    client.cookies.delete("omnichest_session")


def _log_in(client, login_page: str, password: str = "testpass123", **fields):
    hidden = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', login_page))
    return client.post(
        "/login",
        data={**hidden, "display_name": "owner", "password": password, **fields},
        follow_redirects=False,
    )


def test_a_page_asked_for_while_logged_out_comes_back_after_the_login(client):
    """A user pairs the helper through a second address of the server,
    where they have no session. After the login, Computers must open, and
    not the pack list, while the helper waits with the code."""
    _logged_out(client)

    asked = client.get("/computers?paired=1", follow_redirects=False)
    assert asked.status_code == 303
    assert asked.headers["location"] == "/login?next=%2Fcomputers%3Fpaired%3D1"
    login_page = client.get(asked.headers["location"]).text
    assert '<input type="hidden" name="next" value="/computers?paired=1">' in login_page

    r = _log_in(client, login_page)

    assert r.status_code == 303
    assert r.headers["location"] == "/computers?paired=1"
    assert "omnichest_session" in client.cookies


def test_a_failed_login_keeps_the_page_asked_for(client):
    _logged_out(client)
    login_page = client.get("/login?next=%2Fcomputers").text

    refused = _log_in(client, login_page, password="wrong-password")

    assert refused.status_code == 400
    assert '<input type="hidden" name="next" value="/computers">' in refused.text
    assert _log_in(client, refused.text).headers["location"] == "/computers"


@pytest.mark.parametrize(
    "off_site", ["//evil.example", "/\\evil.example", "https://evil.example", "javascript:alert(1)"]
)
def test_a_page_off_the_site_is_never_returned_to(client, off_site):
    """The rule safe_back holds every return address to: a path on this
    site, or the default."""
    _logged_out(client)
    login_page = client.get("/login", params={"next": off_site}).text
    assert 'name="next"' not in login_page

    r = _log_in(client, login_page, next=off_site)

    assert r.headers["location"] == "/"


def test_a_reader_already_logged_in_goes_to_the_page_asked_for(client):
    _complete_setup(client)

    r = client.get("/login?next=%2Fcomputers", follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/computers"


def test_a_post_asked_while_logged_out_does_not_record_its_address(client):
    """A form's address is not a page to come back to."""
    _logged_out(client)

    r = client.post("/logout", data={"csrf_token": "x"}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_an_htmx_request_still_gets_plain_login(client):
    """A fragment is not a page either: the poll that found the session
    gone would otherwise send the reader back to a piece of one."""
    _logged_out(client)

    r = client.get("/admin/libraries/status", headers={"HX-Request": "true"}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_logout_clears_the_session(client):
    _complete_setup(client)
    packs_html = client.get("/packs").text
    csrf = _extract_csrf(packs_html)

    r = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/login"

    again = client.get("/packs", follow_redirects=False)
    assert again.status_code == 303


def test_db_dependency_connection_survives_the_thread_handoff(client, tmp_path):
    """Regression: get_db is a sync generator dependency, so FastAPI
    enters it on one anyio worker thread via contextmanager_in_threadpool,
    then dispatches require_user through a SEPARATE run_in_threadpool call
    that is free to land on a different worker. This reproduces that
    handoff deterministically - the suite's TestClient serializes
    requests, which is exactly why 28 real HTTP 500s reached the browser
    without a single test failing."""
    _complete_setup(client)
    token = client.cookies.get(SESSION_COOKIE_NAME)
    assert token

    gen = deps.get_db(_config(tmp_path))
    conn = next(gen)  # "worker A" - where the connection is created
    result: dict[str, object] = {}

    def worker_b() -> None:
        # The exact call in the real traceback (deps.py's require_user).
        try:
            result["session"] = library_db.get_session_with_user(conn, token)
        except Exception as e:  # noqa: BLE001 - the assertion below reports it
            result["error"] = e

    t = threading.Thread(target=worker_b)
    t.start()
    t.join()
    gen.close()

    assert "error" not in result, result.get("error")
    session = result["session"]
    assert session is not None and session["display_name"] == "owner"


def test_the_api_documentation_is_not_served(client):
    """FastAPI serves /docs, /redoc and /openapi.json to anyone by
    default, and an anonymous GET of the last one returned the whole
    97-path route map, every admin POST in it - against this project's
    own "no unauthenticated access to the WebUI at all". The two pages
    also load their JavaScript and CSS from a CDN, the only third-party
    origin this otherwise self-hosted UI would ask a browser to contact."""
    for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
        assert client.get(path).status_code == 404, path


def test_every_route_is_behind_a_guard_or_on_the_list(client):
    """The route audit, as a test (webui/route_audit.py).

    Structural on purpose: it asks what each route DEPENDS on, not what
    it answers, because a route that forgets its guard answers
    perfectly well. A new anonymous route is a decision, and this is
    where it gets written down.
    """
    app = client.app

    assert route_audit.unguarded(app) == []

    # And the list is not a place things quietly accumulate: every path
    # on it is a route that really exists, and the shape of the whole is
    # what the reviews found.
    audited = route_audit.audit(app)
    paths = {route.path for route in audited}
    assert set(route_audit.ANONYMOUS_PATHS) <= paths
    anonymous = {route.path for route in audited if route.guard == "none"}
    assert anonymous == set(route_audit.ANONYMOUS_PATHS)
    assert len(audited) > 90  # the map does not silently shrink either


def test_every_route_that_changes_something_checks_the_token(client):
    """The CSRF check, held the way the guards are: by what each route
    depends on. The session guards end with auth.csrf_checked and /login and
    /setup declare it, so a POST or DELETE route without it is one of the
    helper's five on route_audit.NO_TOKEN_PATHS, or a defect.
    test_webui_csrf.py holds the check to what it does on each of them."""
    app = client.app

    assert route_audit.unchecked(app) == []

    changing = [route for route in route_audit.audit(app) if set(route.methods) - {"GET", "HEAD"}]
    assert {route.path for route in changing if not route.token} == set(route_audit.NO_TOKEN_PATHS)
    assert {route.path for route in changing if route.token and route.guard == "none"} == {
        "/login",
        "/setup",
        "/restore/copies/{name}/restore",
        "/restore/external/{name}/restore",
        "/restore/import",
        "/restore/uploads/{token}/restore",
        "/restore/uploads/{token}/discard",
    }
    assert len(changing) > 130


def _routes(routes):
    """Every route under `routes`, through the routers FastAPI wraps."""
    for route in routes:
        inner = getattr(getattr(route, "original_router", None), "routes", None) or getattr(route, "routes", None)
        if inner:
            yield from _routes(inner)
        elif getattr(route, "methods", None):
            yield route


def _caught_across_routers(app):
    """Each pair of routes from different routers where one's pattern
    takes the other's path for a method both answer."""
    routes = list(_routes(app.routes))
    pairs = []
    for i, first in enumerate(routes):
        for later in routes[i + 1 :]:
            if first.endpoint.__module__ == later.endpoint.__module__ or not first.methods & later.methods:
                continue
            if first.path_regex.match(re.sub(r"\{[^}]+\}", "1", later.path)) or later.path_regex.match(
                re.sub(r"\{[^}]+\}", "1", first.path)
            ):
                pairs.append((first.path, later.path))
    return pairs


def test_no_route_catches_a_path_another_router_declares(client):
    """Starlette matches in registration order, so a route whose pattern
    took another router's path would answer it in place of that route,
    decided by nothing but the order `app.py` includes them in
    (architecture.md, "The routes"). Inside a router the order is chosen -
    `/packs/selection` before `/packs/{pack_id}` - and between routers it
    is kept from mattering at all."""
    assert _caught_across_routers(client.app) == []
    assert len(list(_routes(client.app.routes))) > 150


def test_the_check_finds_a_route_another_router_would_catch():
    def show(pack_id: int): ...

    def selection(): ...

    def rename(pack_id: int): ...

    # Routers are told apart by the module their routes are written in.
    selection.__module__ = rename.__module__ = "routes_admin"
    library, admin = APIRouter(), APIRouter()
    library.get("/packs/{pack_id}")(show)
    admin.get("/packs/selection")(selection)
    admin.post("/packs/{pack_id}/rename")(rename)
    app = FastAPI()
    app.include_router(library)
    app.include_router(admin)

    assert _caught_across_routers(app) == [("/packs/{pack_id}", "/packs/selection")]


def test_a_long_password_at_the_login_box_is_a_refusal_not_a_500(client):
    """POST /login is anonymous, so this was a 500
    - with a traceback in the log and the three-second floor skipped -
    for anything anyone chose to send. It is now what any wrong password
    is."""
    _complete_setup(client)
    client.post("/logout", data={"csrf_token": _extract_csrf(client.get("/packs").text)}, follow_redirects=False)

    r = client.get("/login")
    resp = client.post(
        "/login",
        data={"display_name": "owner", "password": "p" * 73, "csrf_token": _extract_csrf(r.text)},
        follow_redirects=False,
    )

    assert resp.status_code == 400
    assert "Invalid display name or password" in resp.text
    assert SESSION_COOKIE_NAME not in resp.cookies


def test_the_first_admins_password_has_the_same_limit(client):
    r = client.get("/setup")
    long_password = "p" * 73

    resp = client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": long_password,
            "confirm_password": long_password,
            "csrf_token": _extract_csrf(r.text),
        },
    )

    assert resp.status_code == 400
    assert "72 bytes" in resp.text
