"""What a press says on the page it lands on, kept out of that page's
address.

A form posts, the server answers 303, and the browser asks for the page it
names. What that page has to say is not in its address: the address bar
would show the sentence, a reload would say it again, and a link copied
from the bar would say it to whoever opened it.

Now the redirect leaves it here, under a random token in a cookie scoped
to that page's path, and the page's first load takes it, once:

- **Only the page it is meant for**: the path the redirect names. A page
  opened meanwhile neither takes it nor loses it. What stays in an
  address is where the person is - a filter, a tab, a place in a walk.
- **Only a page load** (`Sec-Fetch-Mode: navigate`, or a client that does
  not say, as a test client does not). A form `base.html` posts by fetch
  follows the redirect inside the fetch and then loads the page it landed
  on (`window.location.href = response.url`); the message is for that
  second request, the one the person sees. **But for a fragment no page
  ever loads**, the progress control's panel: its forms post through htmx,
  whose XMLHttpRequest follows the redirect itself with `Sec-Fetch-Mode:
  cors`, and draws what it gets. Its route asks with `fragment=True`, and
  so does the Categories page when htmx asks for it, whose Hide redraws a
  part of the page itself; every other keeps the rule, so a fragment that
  polls cannot take a page's message.
- **Whichever cookie holds it**: a browser holding a message for a page
  and one for a page under it sends both cookies, of one name, the longer
  path first (RFC 6265, 5.4), and Starlette keeps the last of two of one
  name, the upper page's. Every one is read.
- **For two minutes**, and in this process's memory: a restart between
  a press and its page loses what the press said, and nothing else.

templating.render clears the cookie on the page that took it.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import RedirectResponse, Response

from omnichest3d.webui.auth import SAID_COOKIE_NAME, clear_said_cookie, set_said_cookie

#: The cookie holding a redirect's token, one per page path it names.
COOKIE = SAID_COOKIE_NAME

#: How long a message waits for its page.
KEEP_SECONDS = 120

#: The most messages waiting at once; the oldest goes first. A person
#: makes one at a time - this bounds a client that never comes back.
_MOST = 1000


class _Waiting:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._said: OrderedDict[str, tuple[float, str, dict[str, str]]] = OrderedDict()

    def leave(self, path: str, said: dict[str, str]) -> str:
        token = secrets.token_urlsafe(18)
        now = time.monotonic()
        with self._lock:
            self._drop_old(now)
            self._said[token] = (now + KEEP_SECONDS, path, said)
            while len(self._said) > _MOST:
                self._said.popitem(last=False)
        return token

    def take(self, token: str, path: str) -> dict[str, str] | None:
        """What was left under `token` for `path`, once; None when nothing
        was, or it was for another page, or it waited too long."""
        now = time.monotonic()
        with self._lock:
            self._drop_old(now)
            left = self._said.get(token)
            if left is None or left[1] != path:
                return None
            del self._said[token]
        # Its own deadline, not only the sweep's: the sweep stops at the
        # first message still in time.
        return left[2] if left[0] > now else None

    def _drop_old(self, now: float) -> None:
        while self._said:
            token, (until, _path, _said) = next(iter(self._said.items()))
            if until > now:
                break
            del self._said[token]


_WAITING = _Waiting()


def redirect(request: Request, url: str, **said: object) -> RedirectResponse:
    """A 303 to `url`, whose page says `said` - its values that are not
    empty, as text - when it is next loaded. Nothing to say, nothing
    left: a plain redirect. `request` for the cookie's attributes
    (auth.set_said_cookie)."""
    kept = {key: str(value) for key, value in said.items() if value is not None and value != "" and value is not False}
    response = RedirectResponse(url, status_code=303)
    if kept:
        path = urlsplit(url).path or "/"
        set_said_cookie(request, response, _WAITING.leave(path, kept), path, KEEP_SECONDS)
    return response


def taken(request: Request, *, fragment: bool = False) -> dict[str, str]:
    """What the redirect that brought the person here said, once: empty
    when nothing, or when this is a fetch rather than the page's load.
    `fragment` for a route only htmx asks for, which takes it from the
    fetch that follows the redirect: no page load comes after it."""
    if not fragment and request.headers.get("sec-fetch-mode", "navigate") != "navigate":
        return {}
    for token in _tokens(request):
        said = _WAITING.take(token, request.url.path)
        if said is not None:
            request.state.notices_taken = request.url.path
            return said
    return {}


def _tokens(request: Request) -> list[str]:
    """Every value of the cookie the request sends, in its order: one
    for this page, and one for each page above it with a message still
    waiting, which `request.cookies` would keep in its place."""
    tokens = []
    for header in request.headers.getlist("cookie"):
        for pair in header.split(";"):
            name, _, value = pair.strip().partition("=")
            if name == COOKIE and value.strip('"'):
                tokens.append(value.strip('"'))
    return tokens


def clear_taken(request: Request, response: Response) -> None:
    """The cookie of a message this request took, cleared on its page."""
    path = getattr(request.state, "notices_taken", None)
    if path is not None:
        clear_said_cookie(request, response, path)
