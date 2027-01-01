"""First-run admin setup, login, logout (architecture.md, "Authentication is mandatory" -
decided: first-run wizard instead of env-var-seeded credentials, real
accounts only ever created through the WebUI, never the CLI)."""

from __future__ import annotations

import sqlite3
import time
from urllib.parse import urlencode

import anyio
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from omnichest3d import after_restore, library_db
from omnichest3d.webui import library_looks, new_library_pages, restart, routes_after_restore, session_prefs
from omnichest3d.webui.admin_common import safe_back
from omnichest3d.webui.auth import (
    FAILED_LOGIN_FLOOR_SECONDS,
    SESSION_COOKIE_NAME,
    clear_session_cookie,
    csrf_checked,
    display_name_problem,
    hash_password,
    new_password_problem,
    new_token,
    session_expiry_iso,
    set_session_cookie,
    verify_password,
)
from omnichest3d.webui.deps import get_config, get_db, get_session_prefs, require_user
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.routes_admin_database import restore_failure
from omnichest3d.webui.routes_first_restore import ALREADY
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)


def login_address(request: Request) -> str:
    """Where a reader with no session is sent: the login, carrying the
    page they asked for, so the login can go back to it. Without it, a
    user who pairs a helper through a second address of this server,
    where they have no session, would log in and then see the pack list,
    while the helper waits with the code.

    Only for a page: a GET that is not htmx's. A form's address is not
    one to come back to, nor is a fragment's - a poll that found the
    session gone would send the reader back to a piece of a page."""
    if request.method != "GET" or request.headers.get("HX-Request") or request.url.path == "/":
        return "/login"
    asked = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return "/login?" + urlencode({"next": asked})


def _issue_session(request: Request, response: RedirectResponse, conn: sqlite3.Connection, user_id: int) -> None:
    token = new_token()
    library_db.create_session(conn, token, user_id, session_expiry_iso())
    set_session_cookie(request, response, token)


def _setup_page(
    request: Request, conn: sqlite3.Connection, *, error: str = "", typed: str = "", status_code: int = 200
):
    """The setup wizard's first step: no account exists yet. The other
    steps are webui/routes_setup.py's, and the page's other way, a
    backup restored, is webui/routes_first_restore.py's.

    It says which start of the server gave it, as the login page does: a
    restore from the first page that failed ends here, and the page that
    waits for the restart is sent here by the login page."""
    steps = new_library_pages.setup_steps(monitors=library_looks.looks_here(), first=True)
    response = render(
        request,
        "setup.html",
        {"error": error, "typed": typed, "steps": steps, "failure": restore_failure(conn)},
        status_code=status_code,
    )
    response.headers[restart.START_HEADER] = request.app.state.start
    return response


@router.get("/setup")
def get_setup(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    if library_db.count_users(conn) > 0:
        return RedirectResponse("/login", status_code=303)
    return _setup_page(request, conn)


# No session exists yet at either of these, so no guard checks their
# token: each declares the check itself.
@router.post("/setup", dependencies=[Depends(csrf_checked)])
def post_setup(
    request: Request,
    display_name: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    conn: sqlite3.Connection = Depends(get_db),
):
    if library_db.count_users(conn) > 0:
        return RedirectResponse("/login", status_code=303)

    error = None
    display_name = display_name.strip()
    if (problem := display_name_problem(display_name)) is not None:
        error = problem
    elif (problem := new_password_problem(password, confirm_password)) is not None:
        error = problem

    if error:
        return _setup_page(request, conn, error=error, typed=display_name, status_code=400)
    if request.app.state.first_restore.locked():
        return _setup_page(request, conn, error=ALREADY, typed=display_name, status_code=409)

    user_id = library_db.add_user(conn, display_name, role="admin")
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    library_db.set_setup_step(conn, user_id, new_library_pages.THEME.key)

    response = RedirectResponse(f"/setup/{new_library_pages.THEME.key}", status_code=303)
    _issue_session(request, response, conn, user_id)
    return response


@router.get("/login")
def get_login(request: Request, next: str = "", conn: sqlite3.Connection = Depends(get_db)):
    """`next` is the page asked for (login_address), held to a path on
    this site by safe_back, the rule every return address keeps.

    Every answer says which start of the server gave it
    (restart.START_HEADER): the page a Restart answers with asks here
    until a new one does."""
    if library_db.count_users(conn) == 0:
        response = RedirectResponse("/setup", status_code=303)
    else:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token and library_db.get_session_with_user(conn, token) is not None:
            response = RedirectResponse(safe_back(next, "/"), status_code=303)
        else:
            response = render(request, "login.html", {"error": None, "next": safe_back(next, "")})
    response.headers[restart.START_HEADER] = request.app.state.start
    return response


def _credentials_ok(conn: sqlite3.Connection, display_name: str, password: str) -> sqlite3.Row | None:
    """The blocking half of a login: one indexed query and a ~187 ms
    bcrypt check. Kept together so post_login hands the threadpool one
    piece of work rather than two."""
    user = library_db.get_user_by_display_name(conn, display_name.strip())
    if user is None or not verify_password(password, user["password_hash"]):
        return None
    return user


@router.post("/login", dependencies=[Depends(csrf_checked)])
async def post_login(
    request: Request,
    display_name: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
):
    """`async def`, and the wait is awaited rather than slept - both on
    purpose.

    Every other route in this app is a sync def, so it runs on anyio's
    40-thread pool. A time.sleep here would hold one of those workers
    for the whole floor, and 40 concurrent failures would stall the
    entire WebUI for three seconds - sixteen times worse than the 187 ms
    hold the floor exists to limit. Awaited, the wait costs no thread at
    all. The blocking work goes to the threadpool explicitly so it does
    not block the event loop instead.

    A FLOOR rather than an added delay: a failed login takes the same
    total time whether the account exists or not. Without that, an
    unknown display name returns without touching bcrypt while a real
    one pays 187 ms, which is an account-enumeration oracle. Measuring
    from the top and sleeping the remainder removes it without a dummy
    hash.

    A success is never delayed, and there is no lockout - five wrong
    passwords do not stand between the real user and the sixth, correct
    one.
    """
    started = time.monotonic()

    user = await run_in_threadpool(_credentials_ok, conn, display_name, password)
    # A disabled account is told so rather than given the generic sentence.
    # That leaks the account's existence, which on a LAN-only household tool
    # is worth less than a child staring at a password they know is right.
    # It takes the same floor as any other refusal, so it is not a timing
    # oracle either.
    disabled = user is not None and user["status"] == "disabled"
    if user is None or disabled:
        await anyio.sleep(max(0.0, FAILED_LOGIN_FLOOR_SECONDS - (time.monotonic() - started)))
        error = (
            "This account has been disabled. Ask an admin to enable it."
            if disabled
            else "Invalid display name or password."
        )
        return render(request, "login.html", {"error": error, "next": safe_back(next, "")}, status_code=400)

    # Back to the page asked for, or the pack list; an admin in the middle
    # of the setup, to the step reached, which is where / leads. After a
    # restore, an admin first sees what is left to do.
    admin = user["role"] == "admin"
    if user["setup_step"] is not None and admin:
        goes_to = "/"
    elif admin and await run_in_threadpool(after_restore.is_open, conn, get_config(request)):
        goes_to = routes_after_restore.PAGE
    else:
        goes_to = safe_back(next, "/")
    response = RedirectResponse(goes_to, status_code=303)
    await run_in_threadpool(_issue_session, request, response, conn, user["id"])
    return response


@router.post("/logout")
def post_logout(
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    prefs: session_prefs.SessionPreferences = Depends(get_session_prefs),
):
    library_db.delete_session(conn, session["token_hash"])
    # The session's UI choices go with the session,
    # (webui/session_prefs.py).
    prefs.forget(session["token_hash"])
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(request, response)
    return response
