"""FastAPI dependencies shared across WebUI routes."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Generator

from fastapi import Depends, HTTPException, Request

from omnichest3d.execution.library_import import ImportTracker
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.webui import activity, pairing
from omnichest3d.webui.auth import SESSION_COOKIE_NAME, csrf_checked
from omnichest3d.webui.errors import NotAuthenticated, SetUpAlready
from omnichest3d.webui.held_deletions import DownloadDeletions
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.move_popup import Checks
from omnichest3d.webui.pack_mover import PackMover
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.printer_glance import PrinterGlance
from omnichest3d.webui.printer_history import PrinterHistories
from omnichest3d.webui.relay import Relay
from omnichest3d.webui.session_prefs import SessionPreferences

logger = logging.getLogger(__name__)

#: SQLite's answers when another connection holds the write lock.
_WRITE_LOCK_HELD = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})

#: SQLite's largest INTEGER, and so the largest offset a list can ask.
LARGEST_OFFSET = 2**63 - 1


def page_number(page: int, page_size: int) -> int:
    """The page of a list to draw: the one asked for, from the first up to
    the last whose offset SQLite can still bind.

    A page past the end is drawn empty, as page 99999 always was. Page
    10**30 is one too, where its offset was past SQLite's largest number
    and failed the page. Not the 404 of errors.number_no_row_has: a page
    number names no row.
    """
    return min(max(page, 1), LARGEST_OFFSET // page_size)


def get_config(request: Request) -> Config:
    return request.app.state.config


def get_db(config: Config = Depends(get_config)) -> Generator[sqlite3.Connection, None, None]:
    conn = library_db.connect(config.database_path)
    try:
        yield conn
    finally:
        conn.close()


def signed_in(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    """Who is asking: the session the cookie names, or the login page."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        session = library_db.get_session_with_user(conn, token)
        if session is not None:
            # A library remembered as not there hides its packs from viewers;
            # asked again here, at most every half minute, so they come back
            # soon after the share does. Nothing is asked of a library
            # remembered there.
            library_folders.look_again_at_missing(conn)
            return session
    raise NotAuthenticated()


def authenticate_computer(conn: sqlite3.Connection, request: Request) -> sqlite3.Row:
    """The paired client computer a helper request comes from
    (architecture.md, "Client computers and API keys").

    Reads `Authorization: Bearer <key>` and nothing else: no cookie is
    ever consulted here, and require_user never looks at this header, so
    a key is not a WebUI login and a login is not a key. Failure is a
    JSON 401 rather than NotAuthenticated, whose handler would redirect a
    program to the login page.

    The visit is recorded only when it is news - the throttle has passed
    or the address changed - and that is checked on the row already in
    hand first, so an ordinary request never waits for the write lock
    behind a running pipeline job. When it is news and the lock stays
    held past the connection's busy timeout, the visit is skipped, never
    the request: the next request records it.

    A plain function as well as the dependency below, because the relay's
    long poll must not hold a get_db connection for its whole wait: it
    calls this on a connection of its own and closes it straight away.
    """
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    key = key.strip()
    computer = None
    if scheme.lower() == "bearer" and key and len(key) <= pairing.MAX_SECRET_LENGTH:
        computer = library_db.get_client_computer_by_key_hash(conn, pairing.hash_secret(key))
    if computer is None:
        raise HTTPException(
            status_code=401,
            detail="A valid helper API key is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    ip = request.client.host if request.client else None
    threshold = pairing.seen_threshold_iso()
    last_seen = computer["last_seen_at"]
    if last_seen is None or last_seen < threshold or computer["last_seen_ip"] != ip:
        try:
            library_db.mark_client_computer_seen(conn, computer["computer_id"], ip, unless_seen_since=threshold)
        except sqlite3.OperationalError as exc:
            # The visit is a courtesy. Raised, it answered the helper's
            # long poll with a 500, and the helper said it could not reach
            # a server that was up, with a key that was good: behind a
            # stalled disk, for one. Any other error is a real fault, and
            # is still raised.
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in _WRITE_LOCK_HELD:
                raise
            logger.info(
                "did not record the visit of computer %r (id %d): the database was busy; its next request will",
                computer["computer_name"],
                computer["computer_id"],
            )
    return computer


def require_computer(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    return authenticate_computer(conn, request)


def an_admin(session: sqlite3.Row = Depends(signed_in)) -> sqlite3.Row:
    """Who is asking, and that it is an admin."""
    if session["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return session


def before_the_first_account(conn: sqlite3.Connection = Depends(get_db)) -> None:
    """Only while no account exists: the first page's restore
    (webui/routes_first_restore.py). After that, the login page."""
    if library_db.count_users(conn) > 0:
        raise SetUpAlready()


# The two guards a browser's route sits behind (webui/route_audit.py).
# Each ends with the CSRF check, so a route that changes something has
# it by being behind one. FastAPI solves a function's dependencies in
# the order they are written, so the order is who is asking, what that
# person may do, then the token: an anonymous post is sent to log in and
# a viewer's post to an admin page is refused for the role, as before
# the check moved here. The route's own fields are read after all three,
# so a post without its token is refused for that rather than answered
# 422 for a field it also lacks.


def require_user(
    session: sqlite3.Row = Depends(signed_in), _token: None = Depends(csrf_checked)
) -> sqlite3.Row:
    return session


def require_admin(
    session: sqlite3.Row = Depends(an_admin), _token: None = Depends(csrf_checked)
) -> sqlite3.Row:
    return session



def get_pipeline_jobs(request: Request) -> PipelineJobRunner:
    return request.app.state.pipeline_jobs


def get_thumbnail_backfill_jobs(request: Request) -> PipelineJobRunner:
    return request.app.state.thumbnail_backfill_jobs


def get_print_archive_jobs(request: Request) -> PipelineJobRunner:
    return request.app.state.print_archive_jobs


def get_import_jobs(request: Request) -> PipelineJobRunner:
    return request.app.state.import_jobs


def get_category_jobs(request: Request) -> PipelineJobRunner:
    """A category's new name."""
    return request.app.state.category_jobs


def get_pack_mover(request: Request) -> PackMover:
    """The line of packs moved to another library."""
    return request.app.state.pack_mover


def get_move_checks(request: Request) -> Checks:
    """How far the check of each open *Move to library…* is."""
    return request.app.state.move_checks


def get_job_slots(request: Request) -> dict[str, PipelineJobRunner]:
    """Every slot, by its name."""
    return {slot: getattr(request.app.state, attribute) for slot, attribute in activity.SLOTS}


def get_database_jobs(request: Request) -> PipelineJobRunner:
    """The database's copies."""
    return request.app.state.database_jobs


def get_import_tracker(request: Request) -> ImportTracker:
    """What the running import has got to (execution/library_import.py),
    for the Libraries page to read."""
    return request.app.state.import_tracker


def get_library_lock(request: Request) -> LibraryLock:
    """The advisory "the library is being walked or moved" lock. One per
    process, like the job slots."""
    return request.app.state.library_lock


def get_download_deletions(request: Request) -> DownloadDeletions:
    """The Delete now queue (webui/held_deletions.py). One per process,
    beside the job slots."""
    return request.app.state.download_deletions


def get_session_prefs(request: Request) -> SessionPreferences:
    return request.app.state.session_prefs


def get_relay(request: Request) -> Relay:
    """The helper relay (webui/relay.py). One per process, in memory."""
    return request.app.state.relay


def get_printer_glance(request: Request) -> PrinterGlance:
    """The printer readings helpers share (webui/printer_glance.py). One
    per process, in memory."""
    return request.app.state.printer_glance


def get_printer_histories(request: Request) -> PrinterHistories:
    """Each printer's print history, read by itself
    (webui/printer_history.py). One per process, in memory."""
    return request.app.state.printer_histories


def sees_hidden(session) -> bool:
    """Whether this session may see hidden packs. Admins may; viewers
    may not (architecture.md, "Hidden packs and categories" - hiding is an admin-set property
    of a pack, and hidden means hidden from viewer accounts).

    Here rather than in routes_library.py, since a print's page and the
    Printers page show packs too. A function rather than an inline role
    check at every call site, because the day a third role appears every
    one of those has to be found again - and the one that is missed
    serves a hidden pack to somebody who should not see it.
    """
    return session["role"] == "admin"
