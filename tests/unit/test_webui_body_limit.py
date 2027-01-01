"""The bound on a request's body (webui/body_limit.py): read before any
route, so a caller with no key or session cannot have a large one parsed
or kept, and refused with 413 at once."""

import asyncio
import json

import pytest

from tests.unit.test_webui_relay import (  # noqa: F401 - fixtures
    API,
    _helper,
    _login_as,
    _pair,
    client,
    config,
    conn,
    short_waits,
)
from omnichest3d.webui import body_limit, routes_admin_database, routes_first_restore
from omnichest3d.webui.routes_helper_api import MAX_LIBRARIES, MAX_SLICERS

ROUTES = ("/pairings", "/wait", "/requests/x/result")


def _arrays(size: int) -> bytes:
    """Empty arrays, the most memory a byte of JSON asks Python for."""
    return b"[" + b"[]," * (size // 3) + b"[]]"


@pytest.mark.parametrize("route", ROUTES)
def test_a_body_over_the_bound_from_a_caller_with_no_key_is_refused_at_once(client, route):  # noqa: F811
    body = _arrays(body_limit.MAX_BODY + 1)

    resp = _helper(client).post(API + route, content=body, headers={"Content-Type": "application/json"})

    assert resp.status_code == 413
    assert resp.json() == {"detail": body_limit.TOO_LARGE}


def _asgi(path: str, chunks: list[bytes], declared: int | None = None, *, says_body: bool = True):
    """Run BodyLimit over a request sent as `chunks`, straight through ASGI
    (a TestClient reads the whole body before the app sees any): what it
    answered, how many chunks it asked for, and what reached the route."""
    asked = []
    reached = []
    sent = []

    async def receive():
        if len(asked) < len(chunks):
            asked.append(1)
            return {"type": "http.request", "body": chunks[len(asked) - 1], "more_body": len(asked) < len(chunks)}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def route(scope, receive, send):
        message = await receive()
        reached.append(message["body"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    chunked = [(b"transfer-encoding", b"chunked")] if says_body else []
    headers = chunked if declared is None else [(b"content-length", str(declared).encode())]
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers, "query_string": b""}
    asyncio.run(body_limit.BodyLimit(route)(scope, receive, send))
    return sent[0]["status"], len(asked), reached


def test_a_body_sent_in_chunks_is_refused_at_the_first_past_the_bound():
    status, asked, reached = _asgi(f"{API}/wait", [b"[]," * 10_000] * 64)

    assert status == 413
    # 30 KB a chunk: refused at the 35th, and the rest never asked for.
    assert asked == 35
    assert reached == []


def test_a_declared_length_over_the_bound_is_refused_before_a_byte_is_read():
    status, asked, reached = _asgi(f"{API}/pairings", [b"{}"], declared=body_limit.MAX_BODY + 1)

    assert (status, asked, reached) == (413, 0, [])


def test_a_body_within_the_bound_reaches_the_route_whole_in_one_piece():
    status, asked, reached = _asgi(f"{API}/wait", [b'{"a":', b' 1}'])

    assert (status, asked, reached) == (200, 2, [b'{"a": 1}'])


@pytest.mark.parametrize("path", ["/login", "/admin/packs/category", "/no/such/page"])
def test_every_other_route_s_body_is_bounded_too(path):
    assert _asgi(path, [b"a=b&" * 10_000] * 64) == (413, 27, [])
    assert _asgi(path, [b"a=b"], declared=body_limit.MAX_BODY + 1) == (413, 0, [])


def test_the_database_s_upload_is_passed_through_to_its_own_bound():
    chunk = b"\0" * 100_000
    for upload in body_limit.UPLOADS:
        assert _asgi(upload, [chunk] * 64, declared=6_400_000) == (200, 1, [chunk])


def test_the_upload_s_address_is_its_route_s():
    """It is written in two places: the bound's, and the route's own."""
    assert {
        routes_admin_database.router.url_path_for("import_copy"),
        routes_first_restore.router.url_path_for("import_copy"),
    } == body_limit.UPLOADS


def test_a_request_with_no_body_goes_on_unread():
    assert _asgi("/packs", [b""], says_body=False) == (200, 1, [b""])
    assert _asgi("/packs", [b""], declared=0) == (200, 1, [b""])


def test_a_wait_at_the_models_limits_is_still_answered(client, conn, config):  # noqa: F811
    """The largest wait the routes would take: 32 slicers and 64 library
    roots of 4,096 characters, every letter one UTF-8 writes in three
    bytes. Over 512 KB, which is why the bound is 1 MB."""
    _, key = _pair(client, conn, _login_as(client, conn))
    wide = "中"
    body = {
        "helper": {
            "version": wide * 256,
            "platform": wide * 256,
            "built_at": "2026-12-06T12:00:00Z",
            "kinds": ["open", "identify", "open_folder", "open_models", "show_file"],
        },
        "slicers": [
            {
                "id": f"{index:02d}" + "s" * 62,
                "name": wide * 256,
                "version": wide * 256,
                "technologies": ["fdm", "resin"],
                "formats": [f"{index:02d}fmt{n:05d}"[:10] for n in range(32)],
            }
            for index in range(MAX_SLICERS)
        ],
        "libraries": [{"root": f"{index:02d}" + wide * 4094} for index in range(MAX_LIBRARIES)],
        "activity": "x" * 64,
    }
    encoded = json.dumps(body, ensure_ascii=False).encode()
    assert 512 * 1024 < len(encoded) < body_limit.MAX_BODY

    resp = _helper(client).post(
        f"{API}/wait",
        content=encoded,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )

    assert resp.status_code == 200, resp.text[:300]


@pytest.mark.parametrize(
    "body",
    [
        {"data": {f"f{i}": "x" * 1024 * 1000 for i in range(3)}},
        {"data": {"csrf_token": "x"}, "files": {"f": ("a.bin", b"\0" * (2 * 1024 * 1024))}},
    ],
    ids=["fields each under Starlette's own bound", "a file part"],
)
def test_a_large_form_with_no_session_is_refused_before_it_is_kept(client, body):  # noqa: F811
    """The sign-in form's token is a field of it, so it was read whole,
    from anybody, before it was refused."""
    resp = _helper(client).post("/login", **body)

    assert (resp.status_code, resp.text) == (413, body_limit.TOO_LARGE)


def test_a_selection_of_packs_and_a_script_s_form_are_within_the_bound(client):  # noqa: F811
    """What the pages send: 11,723 packs, live's every one, and a 3D
    view's save, which a script sends as multipart."""
    ids = "&".join(f"ids={number}" for number in range(10_000, 21_723)).encode()
    assert len(ids) < body_limit.MAX_BODY // 8
    resp = _helper(client).post("/login", files={"csrf_token": (None, "x"), "display_name": (None, "y")})
    assert resp.status_code == 403
