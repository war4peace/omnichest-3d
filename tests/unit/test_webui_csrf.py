"""The CSRF check, held by construction.

`auth.csrf_checked` checks the form's token on any request that is not a
GET or a HEAD; the session guards end with it, and /login and /setup
declare it. test_webui_auth.py's
test_every_route_that_changes_something_checks_the_token holds every
route to it by what the route depends on; these hold the check to what
it does, on its own and on every route the app serves.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI, Form
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import auth, route_audit
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import CSRF_COOKIE_NAME, csrf_checked, hash_password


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


def _token(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no csrf_token in the page"
    return match.group(1)


# --- the dependency on its own ---


@pytest.fixture
def small():
    """An app of three routes and nothing else, the check declared on
    each as /login declares it."""
    app = FastAPI()
    checked = [Depends(csrf_checked)]

    @app.get("/page", dependencies=checked)
    def page():
        return {"read": True}

    @app.post("/press", dependencies=checked)
    def press():
        return {"pressed": True}

    @app.post("/name", dependencies=checked)
    def name(name: str = Form(...)):
        return {"name": name}

    with TestClient(app) as client:
        client.cookies.set(CSRF_COOKIE_NAME, "the-token")
        yield client


def test_a_get_is_not_asked_for_a_token(small):
    small.cookies.clear()

    assert small.get("/page").json() == {"read": True}


def test_a_post_with_the_cookie_s_token_passes(small):
    assert small.post("/press", data={"csrf_token": "the-token"}).json() == {"pressed": True}


def test_a_post_without_a_token_or_with_another_is_refused(small):
    for data in ({}, {"csrf_token": ""}, {"csrf_token": "another"}, {"csrf_token": "tökén"}):
        r = small.post("/press", data=data)
        assert (r.status_code, r.json()["detail"]) == (403, "CSRF check failed"), data


def test_a_post_without_the_cookie_is_refused(small):
    small.cookies.clear()

    assert small.post("/press", data={"csrf_token": "the-token"}).status_code == 403


def test_a_body_that_is_not_a_form_is_refused(small):
    assert small.post("/press", json={"csrf_token": "the-token"}).status_code == 403


def test_the_route_s_own_fields_come_from_the_same_form(small):
    """FastAPI reads the form before the check, Starlette keeps it, and
    the check reads what was kept: the route's field is still bound."""
    assert small.post("/name", data={"csrf_token": "the-token", "name": "Wyvern"}).json() == {"name": "Wyvern"}


def test_the_token_is_checked_before_the_route_s_fields(small):
    """A post without its token is refused for that, not answered 422 for
    a field it also lacks."""
    assert small.post("/name", data={}).status_code == 403


def test_a_request_without_the_cookie_mints_one_token():
    """The Import page draws the pre-check report in Python and the page
    around it from a template, each asking for the token; a second mint
    would give the two halves two."""
    from starlette.requests import Request

    request = Request({"type": "http", "method": "GET", "headers": [], "path": "/", "state": {}})
    first = auth.csrf_token_for(request)

    assert first and auth.csrf_token_for(request) == first


def test_a_request_with_the_cookie_carries_the_cookie_s():
    from starlette.requests import Request

    request = Request(
        {
            "type": "http", "method": "GET", "path": "/", "state": {},
            "headers": [(b"cookie", b"omnichest_csrf=the-token")],
        }
    )

    assert auth.csrf_token_for(request) == "the-token"


# --- every route the app serves ---


@pytest.fixture
def app_clients(tmp_path):
    """An admin, a viewer and an anonymous caller of one app."""
    config = _config(tmp_path)
    with TestClient(create_app(config)) as admin:
        token = _token(admin.get("/setup").text)
        admin.post(
            "/setup",
            data={
                "display_name": "owner",
                "password": "testpass123",
                "confirm_password": "testpass123",
                "csrf_token": token,
            },
        )
        conn = library_db.connect(config.config_path)
        user_id = library_db.add_user(conn, "viewer", role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
        conn.close()
        viewer = TestClient(admin.app)
        token = _token(viewer.get("/login").text)
        viewer.post("/login", data={"display_name": "viewer", "password": "testpass123", "csrf_token": token})
        viewer_token = _token(viewer.get("/account").text)
        yield admin, viewer, viewer_token, TestClient(admin.app)


def _detail(response) -> str | None:
    if not response.headers.get("content-type", "").startswith("application/json"):
        return None
    return response.json().get("detail")


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def test_every_route_that_checks_the_token_refuses_a_post_without_it(app_clients):
    """The CSRF leg of the reviews' route sweep, run on every push.

    Asked of every POST or DELETE route the app serves that checks the
    token, in the order the guards keep: an anonymous caller is sent to
    log in, a viewer at an admin route is refused for the role even with
    the viewer's own token, and an admin's post with no token or a wrong
    one is refused for the token, whatever else it lacks. No request
    here reaches a route's body."""
    admin, viewer, viewer_token, anon = app_clients
    checked = [
        (method, route)
        for route in route_audit.audit(admin.app)
        if route.token
        for method in route.methods
        if method not in ("GET", "HEAD")
    ]
    assert len(checked) > 120

    wrong = []
    for method, route in checked:
        path = _fill(route.path)
        anon.cookies.clear()
        r = anon.request(method, path, data={"csrf_token": "x"}, follow_redirects=False)
        if route.guard == "none":
            if r.status_code != 403:
                wrong.append(("anonymous", method, route.path, r.status_code))
        elif r.status_code != 303 or not r.headers["location"].startswith("/login"):
            wrong.append(("anonymous", method, route.path, r.status_code))
        if route.guard == "admin":
            r = viewer.request(method, path, data={"csrf_token": viewer_token}, follow_redirects=False)
            if (r.status_code, _detail(r)) != (403, "Admin access required"):
                wrong.append(("viewer", method, route.path, r.status_code))
        for data in ({}, {"csrf_token": "wrong"}):
            r = admin.request(method, path, data=data, follow_redirects=False)
            if (r.status_code, _detail(r)) != (403, "CSRF check failed"):
                wrong.append(("admin", method, route.path, data, r.status_code))

    assert wrong == []
    # Nothing ran: the admin is still logged in, the viewer too.
    assert admin.get("/admin/users", follow_redirects=False).status_code == 200
    assert viewer.get("/account", follow_redirects=False).status_code == 200


# --- and nothing else ---


def _endpoints(routes):
    for route in routes:
        inner = getattr(getattr(route, "original_router", None), "routes", None) or getattr(route, "routes", None)
        if inner:
            yield from _endpoints(inner)
        elif getattr(route, "endpoint", None) is not None:
            yield route.endpoint


def test_no_route_takes_the_token_and_only_the_check_compares_it(tmp_path):
    """The check is the guards', /login's and /setup's, and nothing else's. A
    route that took the token as a field and compared it by hand would be the
    convention the guards replaced, coming back by habit."""
    app = create_app(_config(tmp_path))
    takes = sorted(
        endpoint.__qualname__
        for endpoint in _endpoints(app.routes)
        if "csrf_token" in inspect.signature(endpoint).parameters
    )
    assert takes == []

    webui = Path(auth.__file__).parent
    compares = [
        (path.name, node.lineno)
        for path in sorted(webui.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "check_csrf"
    ]
    source, start = inspect.getsourcelines(auth.csrf_checked)
    in_the_check = [("auth.py", line) for line in range(start, start + len(source))]
    assert [found for found in compares if found not in in_the_check] == []
    assert len(compares) == 1
