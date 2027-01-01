"""A bound on the body of every request, read before any route sees it.

**A body is read before the route asks who is calling.** FastAPI reads
and parses it before it solves a route's dependencies. On the helper API
that is JSON, which takes about 22 times the body in memory, on the
event loop: 50 MB of empty arrays from any device on the LAN, with no
account, took a gigabyte and held every other request for over a second.
Everywhere else it is a form, and a form's own token is a field of it, so
`POST /login` reads one from anybody. Starlette refuses a field over 1 MB
and a form of over 1,000 fields, and keeps what lies between: 200 fields
of 1 MB held 400 MB of memory, and a file part, which it bounds not at
all, went to the temporary folder whole, which on an installation can be
memory too.

So the body is read here first, up to `MAX_BODY`, and a larger one is
answered 413 at once: by its `Content-Length` before a byte is read, or,
sent in chunks, at the first chunk past the bound. One within it is
handed on whole, and the route reads it as it would have. A file part
within it stays in memory, and no route takes one.

**1 MB.** An honest body is a few kilobytes. The largest a helper sends
is a wait at the models' own limits, 32 slicers and 64 library roots of
4,096 characters: about 270 KB in ASCII and about 790 KB in a script of
three bytes a letter. The largest form is a selection of packs: every
pack of an 11,723-pack library is 120 KB.

**But the database's upload**, at its two addresses (`UPLOADS`), which is
gigabytes by design. It takes no form: it reads its stream itself, after
it knows that an admin is calling, or that no account exists yet, and
bounds it by the room free (routes_admin_database.received_upload).
"""

from __future__ import annotations

from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: routes_helper_api's prefix, whose refusals are JSON.
HELPER_API = "/api/helper/v1"

#: The routes whose body is not bounded here: Import on Admin -> Database,
#: and on the first page while no account exists.
UPLOADS = frozenset({"/admin/database/import", "/restore/import"})

#: The largest body a request may carry.
MAX_BODY = 1024 * 1024

TOO_LARGE = "The request's body is larger than 1 MB."


class BodyLimit:
    """Pure ASGI, as HtmxHistory is: the helper's long poll goes on
    reading its connection after the body, for the disconnect, and does
    so through here untouched."""

    def __init__(self, app: ASGIApp, *, limit: int = MAX_BODY) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in UPLOADS or not _has_body(scope):
            await self.app(scope, receive, send)
            return
        length = _content_length(scope)
        if length is not None and length > self.limit:
            await _too_large(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # Gone before its body arrived: nobody to answer.
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.limit:
                await _too_large(scope, receive, send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        handed = False

        async def replay() -> Message:
            nonlocal handed
            if not handed:
                handed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _has_body(scope: Scope) -> bool:
    """Whether the request says it carries one: by its length, or by being
    sent in chunks. A page asked for says neither, and goes on unread."""
    names = {name for name, _value in scope["headers"]}
    return b"transfer-encoding" in names or (b"content-length" in names and _content_length(scope) != 0)


def _content_length(scope: Scope) -> int | None:
    """The length the request declares, or None when it declares none, or
    one that is no number: its chunks are counted instead."""
    for name, value in scope["headers"]:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    """413, to a helper in the shape every other refusal of its API has.
    The rest of the body is never read: the server closes the connection
    after the answer."""
    answer = (
        JSONResponse({"detail": TOO_LARGE}, status_code=413)
        if _under(scope["path"], HELPER_API)
        else PlainTextResponse(TOO_LARGE, status_code=413)
    )
    await answer(scope, receive, send)
