"""A page a browser opens and the server refuses, drawn as a page of the
tool's: *Page not found*, with the menu, instead of FastAPI's
`{"detail":"No such pack"}`. A user who refreshes the page of a pack
just deleted would get that line alone.

Only for a page: a GET whose browser asks for HTML, and not htmx's. A
fragment, a picture, a download, a pop-up's fetch (which sends
HX-Request) and the helper's API keep the short answer they had, which
their callers read. A server fault, 500 and up, is not drawn here: it
keeps its traceback in server.log and its plain answer.

A reader with no session is sent to log in, as every page sends one,
whatever the address: the login comes back to it, and only then says
whether anything is there."""

from __future__ import annotations

import logging

from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from omnichest3d import library_db
from omnichest3d.webui.auth import SESSION_COOKIE_NAME
from omnichest3d.webui.routes_auth import login_address
from omnichest3d.webui.templating import render

logger = logging.getLogger(__name__)

NOT_FOUND = "Page not found"
NOT_ALLOWED = "Not allowed"
REFUSED = "This page cannot be opened"

#: What a refusal's own words say when it has none of its own: Starlette's
#: names for its statuses, which say nothing a reader can use.
_NO_WORDS = {"Not Found", "Method Not Allowed", "Forbidden", "Bad Request", "Unprocessable Entity"}


def a_page_asked_for(request: Request) -> bool:
    """A browser opening an address: a GET asking for HTML, not htmx's."""
    return (
        request.method == "GET"
        and "text/html" in request.headers.get("accept", "")
        and "hx-request" not in request.headers
    )


def _signed_in(request: Request):
    """The session the cookie names, or None. Asked of the database by
    itself: the route's own connection is closed, or was never opened."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        conn = library_db.connect(request.app.state.config.database_path)
    except Exception:  # noqa: BLE001 - a refusal must not fail on its page
        logger.exception("could not read the session for a refused page")
        return None
    try:
        return library_db.get_session_with_user(conn, token)
    finally:
        conn.close()


def _sentence(words: str | None) -> str:
    words = (words or "").strip()
    if not words or words in _NO_WORDS:
        return ""
    return words if words[-1] in ".!?" else words + "."


def _page(request: Request, status_code: int, detail: str | None, headers=None) -> Response:
    session = _signed_in(request)
    if session is None:
        return RedirectResponse(login_address(request), status_code=303)
    said = _sentence(detail)
    if status_code in (404, 405):
        heading = NOT_FOUND
        sentence = (said or "Nothing is at this address.") + " It may have been deleted, or the address is wrong."
    elif status_code == 403:
        heading = NOT_ALLOWED
        sentence = "Only admins can open this page." if detail == "Admin access required" else said
    else:
        heading = REFUSED
        sentence = said
    response = render(
        request,
        "error_page.html",
        {"user": session, "heading": heading, "sentence": sentence},
        status_code=status_code,
    )
    for name, value in (headers or {}).items():
        response.headers[name] = value
    return response


async def refused(request: Request, exc: StarletteHTTPException) -> Response:
    """Every HTTPException a route or the router raises: a page for a
    page, the short answer for anything else."""
    if exc.status_code >= 500 or exc.status_code < 400 or not a_page_asked_for(request):
        return await http_exception_handler(request, exc)
    detail = exc.detail if isinstance(exc.detail, str) else None
    return _page(request, exc.status_code, detail, getattr(exc, "headers", None))


async def not_an_address(request: Request, exc: RequestValidationError) -> Response:
    """An address whose parts do not fit its route, such as /packs/abc:
    for a page, nothing is there, and it says so as a missing one does;
    for anything else, the 422 and its list of what did not fit."""
    if not a_page_asked_for(request):
        return await request_validation_exception_handler(request, exc)
    return _page(request, 404, None)


async def not_found(request: Request) -> Response:
    """A 404 with no words of its own, for a handler that has decided the
    address names nothing (errors.number_no_row_has)."""
    return await refused(request, HTTPException(status_code=404))
