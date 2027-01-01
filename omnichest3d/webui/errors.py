"""WebUI-specific exceptions, translated into browser-friendly
responses by exception handlers registered in app.py (a redirect, not a
raw JSON error body), and the one exception of Python's that a typed
address can raise in any route (`number_no_row_has`).

The one program-facing API, the client helper's (routes_helper_api.py),
never raises these: deps.require_computer answers a JSON 401 itself, so
a helper is never redirected to the login page."""

from __future__ import annotations

from fastapi import Request

#: What sqlite3 raises, as OverflowError, for a number it cannot bind:
#: 2**63 or more, or below -2**63, past SQLite's 64-bit INTEGER.
PAST_SQLITE_INTEGER = "Python int too large to convert to SQLite INTEGER"


class NotAuthenticated(Exception):
    pass


class SetUpAlready(Exception):
    """A page for an installation with no account, asked once one exists."""


async def number_no_row_has(request: Request, exc: OverflowError):
    """A route's number too large for SQLite, answered as the route answers
    a number no row has: 404.

    A route takes a number as a Python int, which has no upper end, and
    hands it to SQLite, which stops at 2**63 - 1. A typed address such as
    /packs/9223372036854775808 would raise OverflowError out of the first
    statement and answer *Internal Server Error* with a traceback in the
    log, where /packs/999999 answers 404. The guards have run by then and
    no statement has, so nothing is left half done.

    One handler for every route, so that the next route cannot forget it,
    rather than a bound on every number of every route. Only sqlite3's own
    message is answered: any other OverflowError is a fault of the tool's,
    and goes on to the 500 and the traceback it deserves.
    """
    if str(exc) != PAST_SQLITE_INTEGER:
        raise exc
    # Imported here: error_pages draws a page, and the modules a page
    # needs import this one.
    from omnichest3d.webui.error_pages import not_found

    return await not_found(request)
