"""What a press says on the page it lands on, kept out of that page's
address (omnichest3d/webui/notices.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from omnichest3d.webui import notices


def _app(*, secure: bool = False) -> FastAPI:
    app = FastAPI()
    app.state.config = SimpleNamespace(secure_cookies=secure)

    @app.post("/press")
    def press(request: Request, to: str = "/page", say: str = ""):
        return notices.redirect(request, to, notice=say, empty="")

    @app.get("/page")
    @app.get("/page/under")
    @app.get("/other")
    def page(request: Request):
        said = notices.taken(request)
        response = PlainTextResponse(said.get("notice", "-"))
        notices.clear_taken(request, response)
        return response

    @app.get("/fragment")
    def fragment(request: Request):
        said = notices.taken(request, fragment=True)
        response = PlainTextResponse(said.get("notice", "-"))
        notices.clear_taken(request, response)
        return response

    return app


@pytest.fixture
def client():
    with TestClient(_app()) as c:
        yield c


def test_the_page_says_it_once_and_its_address_does_not(client):
    """`/packs/1659?notice=Read+again...`."""
    pressed = client.post("/press", params={"say": "Read again. 1 model added."}, follow_redirects=False)

    assert pressed.status_code == 303 and pressed.headers["location"] == "/page"
    assert client.get("/page").text == "Read again. 1 model added."
    assert client.get("/page").text == "-"


def test_nothing_to_say_leaves_nothing(client):
    pressed = client.post("/press", follow_redirects=False)

    assert pressed.headers["location"] == "/page"
    assert notices.COOKIE not in pressed.cookies


def test_the_cookie_is_the_pages_own_and_short_lived(client):
    pressed = client.post("/press", params={"say": "Saved."}, follow_redirects=False)
    cookie = pressed.headers["set-cookie"]

    assert "Path=/page" in cookie and f"Max-Age={notices.KEEP_SECONDS}" in cookie
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" not in cookie
    taken = client.get("/page")
    assert f"{notices.COOKIE}=" in taken.headers["set-cookie"] and "Max-Age=0" in taken.headers["set-cookie"]


def test_a_secure_install_keeps_it_secure():
    """Every cookie through auth.py, which reads Config.secure_cookies."""
    with TestClient(_app(secure=True), base_url="https://testserver") as client:
        pressed = client.post("/press", params={"say": "Saved."}, follow_redirects=False)
    assert "Secure" in pressed.headers["set-cookie"]


def test_a_fetch_that_follows_the_redirect_leaves_it_for_the_page_load(client):
    """base.html's modal forms post by fetch, follow the redirect, then
    load the page it landed on: the message is for that load."""
    client.post("/press", params={"say": "1 folder moved to Guns."}, follow_redirects=False)

    assert client.get("/page", headers={"Sec-Fetch-Mode": "cors"}).text == "-"
    assert client.get("/page", headers={"Sec-Fetch-Mode": "navigate"}).text == "1 folder moved to Guns."


def test_a_fragment_only_htmx_asks_for_takes_it_from_the_fetch_that_follows(client):
    """The progress control's panel. Its forms post through htmx, whose
    XMLHttpRequest follows the redirect with `Sec-Fetch-Mode: cors`, and
    no page load comes after."""
    said = {"to": "/fragment", "say": "Preparing the downloads is already running."}
    client.post("/press", params=said, follow_redirects=False)

    taken = client.get("/fragment", headers={"Sec-Fetch-Mode": "cors"})

    assert taken.text == "Preparing the downloads is already running."
    assert "Max-Age=0" in taken.headers["set-cookie"] and "Path=/fragment" in taken.headers["set-cookie"]
    assert client.get("/fragment", headers={"Sec-Fetch-Mode": "cors"}).text == "-"


def test_a_message_for_a_page_and_one_for_a_page_under_it_each_reach_their_own(client):
    """A browser sends both cookies to the lower page, of one name, the
    longer path first (RFC 6265, 5.4), and a reader of one value per
    name keeps the upper page's."""
    upper = client.post("/press", params={"to": "/page", "say": "For the page."}, follow_redirects=False)
    lower = client.post("/press", params={"to": "/page/under", "say": "For the page under it."}, follow_redirects=False)
    upper_token, lower_token = upper.cookies[notices.COOKIE], lower.cookies[notices.COOKIE]
    client.cookies.clear()

    both = f"{notices.COOKIE}={lower_token}; {notices.COOKIE}={upper_token}"
    under = client.get("/page/under", headers={"Cookie": both})
    assert under.text == "For the page under it."
    assert "Path=/page/under" in under.headers["set-cookie"]
    page = client.get("/page", headers={"Cookie": f"{notices.COOKIE}={upper_token}"})
    assert page.text == "For the page."


def test_another_page_neither_takes_it_nor_loses_it(client):
    pressed = client.post("/press", params={"say": "Deleted 2 files."}, follow_redirects=False)
    token = pressed.cookies[notices.COOKIE]

    assert notices._WAITING.take(token, "/other") is None
    assert client.get("/page").text == "Deleted 2 files."


def test_it_waits_two_minutes_at_most(client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(notices.time, "monotonic", lambda: now[0])
    client.post("/press", params={"say": "Too late."}, follow_redirects=False)

    now[0] += notices.KEEP_SECONDS + 1

    assert client.get("/page").text == "-"


def test_what_waits_is_bounded(monkeypatch):
    monkeypatch.setattr(notices, "_MOST", 3)
    waiting = notices._Waiting()
    tokens = [waiting.leave("/page", {"notice": str(n)}) for n in range(5)]

    assert waiting.take(tokens[0], "/page") is None
    assert waiting.take(tokens[-1], "/page") == {"notice": "4"}


def test_no_page_reads_a_message_from_its_address():
    """The rule kept: a GET route of the WebUI takes no `notice`,
    `error`, `busy` or the like from its query string - what a press
    says comes through notices.taken."""
    import ast
    from pathlib import Path

    import omnichest3d.webui as webui

    words = ("notice", "error", "typed", "busy", "paired", "revoked", "changed", "unconfirmed", "kept")
    found = []
    for path in sorted(Path(webui.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.FunctionDef):
                continue
            if not any(isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "get" for d in node.decorator_list):
                continue
            for arg in node.args.args + node.args.kwonlyargs:
                if any(word in arg.arg for word in words):
                    found.append(f"{path.name}:{node.name}({arg.arg})")
    assert found == []
