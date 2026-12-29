"""The back button, on pages whose URL htmx changes (architecture.md,
"Caching").

The pack list and a pack's page answer the same URL two ways: a whole
page for the browser, and only the swapped part - the list - for htmx,
which says who it is with `HX-Request: true`. Their searches, filters and
folders push that URL into the browser's history. Two things then handed
the fragment back as if it were the page, and the reader got a bare list
with no header, no search box and no selection bar:

- **htmx's own restore.** On Back, htmx puts back a snapshot of the page
  it kept - ten at most, and none at all for a page too big for
  sessionStorage (a 2,049-model pack, scrolled to the end, is 4.97
  million characters). Without one it asks the server for the URL, marked
  `HX-History-Restore-Request: true`, and puts the answer in place of the
  whole <body>. htmx 2.0.10 also sends `HX-Request: true` with it
  (`historyRestoreAsHxRequest`), so every route answered with the
  fragment. htmx's contract is that this request gets the full page, so
  here it is simply not an htmx request: its `HX-Request` is dropped
  before any route sees it.
- **The browser's HTTP cache.** A search fetched `/packs/388?q=Luther` as
  a fragment; leaving the page by any link and pressing Back loaded that
  URL again - from the cache, where the fragment was the stored answer.
  Nothing said the response depended on `HX-Request`. Every HTML response
  now says so (`Vary: HX-Request`), so a stored fragment is never used for
  a page, nor a page for a swap.

One middleware, in front of every route, because the rule is about the
protocol, not about any one page: a route that learns to answer htmx
with a fragment tomorrow is covered without knowing this exists.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_RESTORE = b"hx-history-restore-request"
_HX_REQUEST = b"hx-request"


class HtmxHistory:
    """Pure ASGI rather than BaseHTTPMiddleware, so a streamed ZIP and the
    helper's long poll pass through untouched rather than buffered."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = scope["headers"]
        if any(name == _RESTORE and value.strip().lower() == b"true" for name, value in headers):
            scope = {**scope, "headers": [(name, value) for name, value in headers if name != _HX_REQUEST]}

        async def send_with_vary(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                if response_headers.get("content-type", "").startswith("text/html"):
                    response_headers.add_vary_header("HX-Request")
            await send(message)

        await self.app(scope, receive, send_with_vary)
