"""Your own account: what it is, its password, and the theme its pages are
drawn in.

Its own module for the reason routes_computers.py is: this is every
account's page, and the routes_admin_* modules are admin-only from the
first line. What an admin may do to OTHER accounts - rename, disable,
delete, reset a password without knowing it - lives there, not here.

A viewer cannot rename themselves and cannot delete themselves; both are
on purpose. The first because `display_name` is the login name, the second
because an account is a household's record of who wished for what, not a
personal possession to close.
"""

from __future__ import annotations

import sqlite3
import time

import anyio
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from omnichest3d import library_db
from omnichest3d.webui.auth import (
    FAILED_LOGIN_FLOOR_SECONDS,
    MAX_PASSWORD_BYTES,
    MIN_PASSWORD_LENGTH,
    hash_password,
    password_too_long,
    verify_password,
)
from omnichest3d.webui import date_formats, notices, themes
from omnichest3d.webui.deps import get_db, require_user
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)


def _page(request: Request, conn: sqlite3.Connection, session, status_code: int = 200, **extra) -> Response:
    account = conn.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    sessions = conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE user_id = ? AND token_hash <> ?",
        (session["user_id"], session["token_hash"]),
    ).fetchone()[0]
    context = {
        "user": session,
        "account": account,
        "other_sessions": sessions,
        "computers": len(library_db.list_client_computers(conn, session["user_id"])),
        "min_password_length": MIN_PASSWORD_LENGTH,
        "error": None,
        "notice": None,
    }
    return render(request, "account.html", {**context, **extra}, status_code=status_code)


@router.get("/account")
def account_page(
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    changed = said.get("changed", "")
    notice = "Password changed. Every other browser signed in as you was signed out." if changed == "1" else None
    return _page(request, conn, session, notice=notice)


@router.post("/account/password")
async def change_own_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The old password once, the new one twice.

    `async def` and the failed-login floor, for the reason
    routes_auth.post_login has both: this route verifies a password, so
    it is a password oracle unless a wrong one costs the same as a right
    one, and the bcrypt check belongs on the threadpool rather than the
    event loop.

    A success ends every OTHER session this account holds and keeps
    this one. That is the reason to change a password in the first
    place - a change that leaves the old sessions signed in has not done
    the thing the person asked for.
    """
    started = time.monotonic()

    account = conn.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    ok = await run_in_threadpool(verify_password, current_password, account["password_hash"])
    error = None
    if not ok:
        error = "That is not your current password."
    elif new_password != confirm_password:
        error = "The new passwords do not match."
    elif len(new_password) < MIN_PASSWORD_LENGTH:
        error = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    elif password_too_long(new_password):
        error = f"Password must be at most {MAX_PASSWORD_BYTES} bytes (bcrypt's limit)."
    elif new_password == current_password:
        error = "That is the password you already have."

    if error:
        if not ok:
            await anyio.sleep(max(0.0, FAILED_LOGIN_FLOOR_SECONDS - (time.monotonic() - started)))
        return _page(request, conn, session, error=error, status_code=400)

    hashed = await run_in_threadpool(hash_password, new_password)
    library_db.set_user_password_hash(conn, session["user_id"], hashed)
    library_db.delete_other_sessions(conn, session["user_id"], keep_token_hash=session["token_hash"])
    return notices.redirect(request, "/account", changed=1)


@router.post("/account/theme")
def choose_theme(
    theme: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The top bar's theme menu: any account's own choice, saved the
    moment it is made.

    204 and no page: the menu's script switches the page it is on, and a
    form sent without the script leaves the browser where it was, the
    choice saved for the next page."""
    if not themes.is_theme(theme):
        raise HTTPException(status_code=400, detail="No such theme.")
    library_db.set_theme(conn, session["user_id"], themes.stored(theme))
    return Response(status_code=204)


@router.post("/account/date-format")
def choose_date_format(
    date_format: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The same menu's date format: any account's own, saved the moment
    it is chosen, answered as the theme is - 204, the script rewriting
    the page's dates."""
    if not date_formats.is_format(date_format):
        raise HTTPException(status_code=400, detail="No such date format.")
    library_db.set_date_format(conn, session["user_id"], date_formats.stored(date_format))
    return Response(status_code=204)
