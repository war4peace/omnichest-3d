"""Every cookie this app issues, and the one place they are issued from.

Two halves:

- the `Secure` flag itself - off by default, on with
  `OMNICHEST_SECURE_COOKIES`, applied to *both* cookies and to the empty one
  logout sends;
- an AST guard that keeps `set_cookie`/`delete_cookie` inside auth.py,
  written in tests/unit/test_copying.py's idiom. That guard is the point
  of the whole exercise: six call sites across three route modules used
  to spell out the attributes by hand, and a seventh written the same
  way would ship a non-Secure cookie into a proxied deployment with
  nothing to say so.

The `base_url` on the client is load-bearing, not decoration. httpx
applies the same rule a browser does - a `Secure` cookie is stored from
an http:// response and then never sent back - so the flag can only be
exercised end-to-end against https://testserver, and the http:// case
is what a misconfigured install actually looks like.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d.config import Config
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBUI_DIR = REPO_ROOT / "omnichest3d" / "webui"


def _config(tmp_path, *, secure_cookies: bool) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        secure_cookies=secure_cookies,
    )


def _client(tmp_path, *, secure_cookies: bool = False, scheme: str = "http") -> TestClient:
    app = create_app(_config(tmp_path, secure_cookies=secure_cookies))
    return TestClient(app, base_url=f"{scheme}://testserver")


def _set_cookie(response, name: str) -> str:
    """The raw Set-Cookie header for one cookie - attributes and all.

    Read off the header rather than the cookie jar on purpose: the jar
    keeps the name and value and discards exactly the flags under test.
    """
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return header
    raise AssertionError(f"no Set-Cookie for {name!r} in {response.headers.get_list('set-cookie')}")


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no csrf_token hidden input found in the page"
    return match.group(1)


def _complete_setup(client):
    """The first-run wizard, which is where both cookies get issued: the
    CSRF one on the GET, the session one on the successful POST."""
    page = client.get("/setup")
    return client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": _csrf(page.text),
        },
        follow_redirects=False,
    )


# --- the default: not Secure ---


def test_cookies_are_not_secure_by_default(tmp_path):
    """architecture.md's decision, pinned: this is a home-LAN tool served
    over plain HTTP, and a Secure cookie would break it."""
    with _client(tmp_path) as client:
        csrf_header = _set_cookie(client.get("/setup"), CSRF_COOKIE_NAME)
        session_header = _set_cookie(_complete_setup(client), SESSION_COOKIE_NAME)

    for header in (csrf_header, session_header):
        assert "Secure" not in header
        assert "HttpOnly" in header
        assert "SameSite=lax" in header


def test_the_default_install_still_logs_in(tmp_path):
    """The other half of the default: unchanged behaviour over http."""
    with _client(tmp_path) as client:
        assert _complete_setup(client).status_code == 303
        assert client.get("/packs").status_code == 200


# --- OMNICHEST_SECURE_COOKIES=true ---


def test_both_cookies_are_secure_when_the_flag_is_on(tmp_path):
    """Both, not just the session one. They are set on the same requests
    and travel together; a Secure session cookie beside a cleartext CSRF
    cookie would leak the latter for no benefit."""
    with _client(tmp_path, secure_cookies=True, scheme="https") as client:
        csrf_header = _set_cookie(client.get("/setup"), CSRF_COOKIE_NAME)
        session_header = _set_cookie(_complete_setup(client), SESSION_COOKIE_NAME)

    for header in (csrf_header, session_header):
        assert "Secure" in header
        assert "HttpOnly" in header
        assert "SameSite=lax" in header


def test_the_flag_works_end_to_end_over_tls(tmp_path):
    """The actual feature: behind a TLS-terminating proxy, everything
    works exactly as it does without the flag."""
    with _client(tmp_path, secure_cookies=True, scheme="https") as client:
        assert _complete_setup(client).status_code == 303
        assert client.get("/packs").status_code == 200


def test_logout_clears_the_session_cookie_with_the_same_attributes(tmp_path):
    """The empty cookie is a cookie too. A browser matches it on
    name/domain/path and ignores the rest, so this is consistency rather
    than a fix - but it is the assertion that fails if logout ever goes
    back to a bare delete_cookie()."""
    with _client(tmp_path, secure_cookies=True, scheme="https") as client:
        _complete_setup(client)
        page = client.get("/packs")
        response = client.post("/logout", data={"csrf_token": _csrf(page.text)}, follow_redirects=False)
        header = _set_cookie(response, SESSION_COOKIE_NAME)

    assert 'omnichest_session=""' in header or "omnichest_session=;" in header
    assert "Secure" in header
    assert "HttpOnly" in header


def test_secure_cookies_over_plain_http_break_every_form(tmp_path):
    """What a misconfigured install actually looks like, measured.

    Not an error page and not a message about cookies: the CSRF cookie
    is handed out, stored, and then never sent back, so the first form
    POST fails the double-submit check and returns a bare 403. This is
    why app.py logs a warning at startup - nothing in the HTTP exchange
    itself points at the cause.
    """
    with _client(tmp_path, secure_cookies=True, scheme="http") as client:
        page = client.get("/setup")
        assert page.status_code == 200
        # Stored - which is exactly the trap. Asserting the cookie is
        # absent from the jar would pass for the wrong reason.
        assert CSRF_COOKIE_NAME in client.cookies

        response = _complete_setup(client)
        assert response.status_code == 403
        assert SESSION_COOKIE_NAME not in client.cookies
        assert client.get("/packs", follow_redirects=False).headers["location"] == "/login?next=%2Fpacks"


# --- the guard ---


def _cookie_calls(path: Path) -> list[str]:
    """`x.set_cookie(...)` / `x.delete_cookie(...)`, by AST rather than
    by grep, so a mention in a comment or docstring is not a hit."""
    tree = ast.parse(path.read_text())
    return [
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("set_cookie", "delete_cookie")
    ]


def test_only_auth_py_issues_cookies():
    """The invariant the consolidation exists to create.

    Every route module used to write `httponly=True, samesite="lax",
    secure=False` by hand. One of those attributes is now configurable,
    so a call site outside auth.py is a cookie that ignores the
    configuration - which on a proxied install means a session token
    sent in cleartext.
    """
    offenders = {
        path.name: calls
        for path in sorted(WEBUI_DIR.rglob("*.py"))
        if path.name != "auth.py" and (calls := _cookie_calls(path))
    }
    assert not offenders, f"cookies must be issued through webui/auth.py, not: {offenders}"


@pytest.mark.parametrize("name", ["set_cookie", "delete_cookie"])
def test_auth_py_is_where_the_cookies_are(name):
    """The other direction: the guard above would also pass if nothing
    anywhere issued a cookie."""
    assert name in _cookie_calls(WEBUI_DIR / "auth.py")


# --- and the page that carries the token ---


def _drawing_calls(path: Path) -> list[tuple[str, str]]:
    """Each `TemplateResponse(...)` or `set_csrf_cookie(...)` call, with
    the function it is written in."""
    found = []

    def visit(node, inside):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call):
                name = getattr(child.func, "attr", getattr(child.func, "id", None))
                if name in ("TemplateResponse", "set_csrf_cookie"):
                    found.append((name, inside))
            visit(child, inside)

    visit(ast.parse(path.read_text()), "<module>")
    return found


def test_every_template_is_drawn_by_render():
    """A template is drawn with the request's token in its context and the
    cookie set beside it, in one function.

    Six routers each had that function as their own `_render`, and five
    routes did it by hand; a page drawn without the token has forms that
    are refused, and one that set no cookie for a token it minted had
    forms that never matched one."""
    offenders = {
        f"{path.relative_to(WEBUI_DIR)}": calls
        for path in sorted(WEBUI_DIR.rglob("*.py"))
        if path.name != "auth.py"
        and (calls := [call for call in _drawing_calls(path) if (path.name, call[1]) != ("templating.py", "render")])
    }
    assert not offenders, f"templates are drawn through webui/templating.render, not: {offenders}"
    assert ("TemplateResponse", "render") in _drawing_calls(WEBUI_DIR / "templating.py")
    assert ("set_csrf_cookie", "render") in _drawing_calls(WEBUI_DIR / "templating.py")
