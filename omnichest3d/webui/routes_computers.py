"""The Computers page: pairing a client computer with your account, and the
list of those already paired (architecture.md, "Client computers and API
keys"). Step 1 of the client helper's build order; step 2 (architecture.md,
"The helper relay") added whether each helper is running and what it
reported, Identify, and the choice of which computer this browser's
models open on.

Its own module on the split-by-concern rule: this is every account's page,
so it cannot live in the routes_admin_* modules, whose routes are all
admin-only.
What an admin may do beyond a viewer - see and manage every account's
computers, and overwrite any account's entry when re-pairing - is an
ownership check here (`_may_manage`), not a separate route.

PAIRING IS TWO STEPS. Typing the code shows what asked to be paired - the
name it reported, the address it asked from, and any already-paired
computer of the same name - and only the second POST approves it. The
helper collects its key within seconds of approval, so a confirmation
after the fact would come too late to matter.

A WRONG CODE COSTS THE LOGIN FLOOR. Both POSTs are async and wait out
FAILED_LOGIN_FLOOR_SECONDS on every failure, with one message for every
kind of failure, exactly as routes_auth.post_login does for a password -
for the same reasons, including never locking anyone out.
"""

from __future__ import annotations

import logging
import sqlite3
import time

import anyio
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from fastapi.responses import FileResponse

from omnichest3d import deletions, library_db, library_folders
from omnichest3d.webui import client_folders, helper_dist, helper_updates, notices, pairing, session_prefs
from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui.auth import FAILED_LOGIN_FLOOR_SECONDS
from omnichest3d.webui.deps import get_db, get_relay, get_session_prefs, require_user
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.relay import Relay, RelayRefused
from omnichest3d.webui.routes_open import browser_address, browser_target, refusal_text, render_status, target_summary
from omnichest3d.webui.session_prefs import SessionPreferences
from omnichest3d.webui.templating import render

logger = logging.getLogger(__name__)

router = APIRouter(route_class=FormRoute)

BAD_CODE = "That code is not valid, or it has expired or already been used."
# The notices a redirect may ask for, by flag. The text is built here, so
# nothing typed into the address bar reaches the page.
_NOTICES = {
    "paired": "Approved. The computer collects its key by itself within a few seconds - "
    "reload this page if it is not listed yet.",
    "revoked": "Revoked. That computer's key stopped working at once; pair it again to use it.",
}
# The longest typed text a refused code is shown back with.
_TYPED_ECHO_MAX = 32


#: Where each platform's helper is downloaded from: the Windows one where
#: it always was.
DOWNLOADS = {platform: f"/computers/helper/{name}" for platform, name in helper_dist.PROGRAM_NAMES.items()}
#: Where each platform's licences are read, linked beside its hash.
NOTICES = {platform: f"/computers/helper/{platform}/{helper_dist.NOTICES_NAME}" for platform in helper_dist.PLATFORMS}


def _tested(conn: sqlite3.Connection) -> dict[str, frozenset[str]]:
    """The Tested ticks, each platform's."""
    return {platform: library_db.tested_slicers(conn, platform) for platform in helper_dist.PLATFORMS}


def _is_admin(session) -> bool:
    return session["role"] == "admin"


def _may_manage(session, computer: sqlite3.Row) -> bool:
    return computer["user_id"] == session["user_id"] or _is_admin(session)


def _overwrite_candidates(conn: sqlite3.Connection, session, computer_name: str) -> list[sqlite3.Row]:
    """The already-paired entries a re-pairing of `computer_name` may
    overwrite: the user's own, or any account's for an admin."""
    return library_db.find_same_named_computers(conn, computer_name, None if _is_admin(session) else session["user_id"])


def _browser_context(request: Request, conn: sqlite3.Connection, session) -> dict:
    """The "This browser" section: its address, where its models open and
    why, and the choice as it stands."""
    target = browser_target(conn, session, request, request.app.state.relay, request.app.state.session_prefs)
    return {
        "address": browser_address(request),
        "summary": target_summary(target),
        "pin": request.app.state.session_prefs.get(
            session["token_hash"], session_prefs.OPEN_TARGET, relay_mod.PIN_AUTO
        ),
    }


def _updates(computers, links, offered: dict) -> dict:
    """The build to offer each computer whose helper is older than it
    (helper_dist.is_older): told by the helper's wait while it runs, and
    otherwise by what its last one said, kept on the computer's row. A
    computer whose key stopped working has none."""
    found = {}
    for c in computers:
        if c["revoked_at"]:
            continue
        link = links.get(c["id"])
        if link is not None and link.online:
            told = (link.state.version, link.state.platform_name, link.state.built_at)
        else:
            told = (c["helper_version"] or "", c["helper_platform"] or "", c["helper_built_at"] or "")
        build = helper_updates.offered_for(*told, offered)
        if build is not None:
            found[c["id"]] = build
    return found


def _page_context(
    request: Request,
    conn: sqlite3.Connection,
    session,
    *,
    error: str | None = None,
    typed_code: str = "",
    notice: str | None = None,
) -> dict:
    own = library_db.list_client_computers(conn, session["user_id"])
    others = []
    if _is_admin(session):
        others = [c for c in library_db.list_client_computers(conn) if c["user_id"] != session["user_id"]]
    relay: Relay = request.app.state.relay
    # Each platform's build, a tab each in a fixed order, this browser's
    # own platform's the one open.
    helpers = helper_dist.all_shipped()
    browser_platform = helper_dist.browser_platform(request.headers.get("user-agent"))
    built = [found.platform for found in helpers]
    helper_open = browser_platform if browser_platform in built else (built[0] if built else None)
    links = {c["id"]: relay.link(c["id"]) for c in [*own, *others]}
    return {
        "user": session,
        "own": own,
        "others": others,
        "links": links,
        # Every library not set aside, for each computer's line saying which it
        # has a folder for.
        "libraries": [library for library in library_folders.folders(conn) if library.set_aside_at is None],
        # And the download folder, on an admin's.
        "downloads_root": str(request.app.state.config.stl_dl_path),
        # And the print folders, on everyone's.
        "print_roots": client_folders.print_roots(conn, request.app.state.config),
        "helpers": helpers,
        "helper_open": helper_open,
        # The build each computer's helper is older than, for its "update
        # available": its own platform's.
        "updates": _updates([*own, *others], links, {found.platform: found for found in helpers}),
        "downloads": DOWNLOADS,
        "notices": NOTICES,
        # "version 0.1.4, Mac" on a computer's line.
        "platform_labels": helper_dist.PLATFORM_LABELS,
        "server_address": str(request.base_url).rstrip("/"),
        "browser": _browser_context(request, conn, session),
        "waiting": library_db.list_pending_computer_pairings(conn, session["user_id"]),
        "error": error,
        "typed_code": typed_code,
        "notice": notice,
        # The slicers ticked as tested, for every computer's Tested
        # column, each platform's own.
        "tested": _tested(conn),
    }


def _computer_for(conn: sqlite3.Connection, session, computer_id: int) -> sqlite3.Row:
    """The computer, if this session may manage it. Otherwise a 404, not a
    403, so another account's ids cannot be probed."""
    computer = library_db.get_client_computer(conn, computer_id)
    if computer is None or not _may_manage(session, computer):
        raise HTTPException(status_code=404, detail="No such computer")
    return computer


async def _refused(request: Request, conn: sqlite3.Connection, session, started: float, typed: str) -> Response:
    await anyio.sleep(max(0.0, FAILED_LOGIN_FLOOR_SECONDS - (time.monotonic() - started)))
    context = await run_in_threadpool(
        _page_context, request, conn, session, error=BAD_CODE, typed_code=typed[:_TYPED_ECHO_MAX]
    )
    return render(request, "computers.html", context, status_code=400)


@router.get("/computers")
def computers_page(
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    paired = said.get("paired", "")
    revoked = said.get("revoked", "")
    notice = _NOTICES["paired"] if paired == "1" else _NOTICES["revoked"] if revoked == "1" else None
    return render(request, "computers.html", _page_context(request, conn, session, notice=notice))


def _confirmation(conn: sqlite3.Connection, session, typed: str, browser_ip: str | None) -> dict | None:
    code = pairing.normalize_user_code(typed)
    if code is None:
        return None
    found = library_db.get_computer_pairing_by_user_code(conn, code)
    if found is None or found["approved_user_id"] is not None:
        return None
    return {
        "user": session,
        "pairing": found,
        "code": pairing.format_user_code(code),
        "same_named": _overwrite_candidates(conn, session, found["computer_name"]),
        "browser_ip": browser_ip,
    }


@router.post("/computers/pair")
async def enter_pairing_code(
    request: Request,
    user_code: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The first step: show what asked to be paired. Approves nothing."""
    started = time.monotonic()
    browser_ip = request.client.host if request.client else None
    view = await run_in_threadpool(_confirmation, conn, session, user_code, browser_ip)
    if view is None:
        return await _refused(request, conn, session, started, user_code)
    return render(request, "computer_pair_confirm.html", view)


def _approve(conn: sqlite3.Connection, session, typed: str, replace_raw: str) -> sqlite3.Row | None:
    code = pairing.normalize_user_code(typed)
    if code is None:
        return None
    found = library_db.get_computer_pairing_by_user_code(conn, code)
    if found is None or found["approved_user_id"] is not None:
        return None
    replace_id = None
    if replace_raw.strip():
        try:
            replace_id = int(replace_raw)
        except ValueError:
            return None
        # Only an entry the confirmation page could have offered: same
        # name, and one this account may manage.
        allowed = {c["id"] for c in _overwrite_candidates(conn, session, found["computer_name"])}
        if replace_id not in allowed:
            return None
    try:
        approved = library_db.approve_computer_pairing(conn, code, session["user_id"], replace_id)
    except sqlite3.IntegrityError:
        # The entry to overwrite was revoked between the check and now.
        return None
    if approved is not None:
        logger.info(
            "%s approved pairing %r%s",
            session["display_name"],
            approved["computer_name"],
            f" to overwrite computer id {replace_id}" if replace_id is not None else "",
        )
    return approved


@router.post("/computers/pair/confirm")
async def confirm_pairing(
    request: Request,
    user_code: str = Form(""),
    replace_computer_id: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The second step: approve, for a new entry or over an existing one.
    Held to the same floor as the first, since it can be posted directly."""
    started = time.monotonic()
    approved = await run_in_threadpool(_approve, conn, session, user_code, replace_computer_id)
    if approved is None:
        return await _refused(request, conn, session, started, user_code)
    return notices.redirect(request, "/computers", paired=1)


def _name_saved(
    request: Request,
    conn: sqlite3.Connection,
    session,
    computer_id: int,
    *,
    error: str | None = None,
    typed: str | None = None,
):
    """routes_admin_printers._printer_field_saved's shape: with htmx, the name's own
    cell - with the reason inside it when refused, since htmx does not
    swap an error status - and without htmx, the redirect or the whole
    page."""
    if request.headers.get("hx-request"):
        return render(
            request,
            "partials/computer_name_field.html",
            {
                "c": library_db.get_client_computer(conn, computer_id),
                "field_error": error,
                "typed": typed,
                "user": session,
            },
        )
    if error:
        return render(request, "computers.html", _page_context(request, conn, session, error=error), status_code=400)
    return RedirectResponse("/computers", status_code=303)


@router.post("/computers/{computer_id}/name")
def rename_computer(
    request: Request,
    computer_id: int,
    name: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    computer = _computer_for(conn, session, computer_id)
    cleaned = pairing.clean_computer_name(name)
    if not cleaned:
        return _name_saved(request, conn, session, computer_id, error="A name is required.", typed=name)
    try:
        library_db.set_client_computer_name(conn, computer_id, cleaned)
    except sqlite3.IntegrityError:
        whose = (
            "You already have" if computer["user_id"] == session["user_id"] else f"{computer['owner_name']} already has"
        )
        return _name_saved(
            request, conn, session, computer_id, error=f"{whose} a computer named {cleaned}.", typed=name
        )
    return _name_saved(request, conn, session, computer_id)


@router.post("/computers/{computer_id}/revoke")
def revoke_computer(
    computer_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
):
    """No confirmation page, as with deleting a printer: pairing the
    computer again undoes it."""
    computer = _computer_for(conn, session, computer_id)
    library_db.delete_client_computer(conn, computer_id)
    # Its key already fails; this ends a wait it is holding right now.
    relay.forget(computer_id)
    deletions.log.info(
        "%s revoked the computer “%s” of %s (computer %d)",
        session["display_name"],
        computer["name"],
        computer["owner_name"],
        computer_id,
    )
    return notices.redirect(request, "/computers", revoked=1)


@router.post("/computers/slicers/tested")
def mark_slicer_tested(
    request: Request,
    slicer: str = Form(""),
    tested: str = Form(""),
    platform: str = Form("windows"),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Tick a slicer as tested, or take the tick off: for the whole server,
    so every computer's line for it changes, and every helper's tray within
    one wait. Any account may, for a slicer one of the computers it sees
    reports
    - and not one added by hand, which has no tick. One check mark a slicer
    on each platform: a Windows computer's tick is every Windows
    computer's, and no Linux one's. Answers htmx with the slicer's tick on
    each line of that platform that lists it; without JavaScript, the page
    again."""
    platform = helper_dist.platform_of(platform)
    context = _page_context(request, conn, session)
    lines = [
        (computer_id, found)
        for computer_id, link in context["links"].items()
        if link is not None and link.online and link.state.platform_name == platform
        for found in link.state.slicers
        if found.id == slicer
    ]
    if not lines or slicer.startswith("custom-"):
        raise HTTPException(status_code=404, detail="No such slicer")
    library_db.mark_slicer_tested(conn, slicer, tested == "1", session["user_id"], platform)
    logger.info(
        "%s %s %s (%s) as tested on %s",
        session["display_name"],
        "ticked" if tested == "1" else "unticked",
        lines[0][1].name,
        slicer,
        platform,
    )
    if not request.headers.get("hx-request"):
        return RedirectResponse("/computers", status_code=303)
    # Not the tick clicked (HX-Trigger, its form's id): it already shows
    # what it saved, and drawn anew it would take the keyboard's focus
    # away from the person on it.
    clicked = request.headers.get("hx-trigger", "")
    return render(
        request,
        "partials/slicer_tested_answer.html",
        {
            "computer_ids": [
                computer_id for computer_id, _found in lines if f"tested-{computer_id}-{slicer}" != clicked
            ],
            "slicer": lines[0][1],
            "platform": platform,
            "tested": _tested(conn),
        },
    )


@router.post("/computers/{computer_id}/identify")
def identify_computer(
    request: Request,
    computer_id: int,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
):
    """Ask one of your own computers' helper to say it heard: the relay end
    to end, without opening anything. Your own only, admins included - an
    admin may manage another account's computer, not signal its desktop."""
    computer = _computer_for(conn, session, computer_id)
    if computer["user_id"] != session["user_id"]:
        raise HTTPException(status_code=404, detail="No such computer")
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_IDENTIFY,
            user_id=session["user_id"],
            computer_id=computer_id,
            payload={"browser_address": browser_address(request)},
            requested_by=session["display_name"],
        )
    except RelayRefused as refused:
        return render_status(
            request, session, problem=refusal_text(refused.reason, computer["name"]), back_url="/computers"
        )
    logger.info(
        "%s asked computer %r (id %d) to identify itself", session["display_name"], computer["name"], computer_id
    )
    return render_status(request, session, view=view, back_url="/computers")


@router.post("/computers/this-browser")
def set_browser_target(
    request: Request,
    computer: str = Form(relay_mod.PIN_AUTO),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    """Which computer this browser's models open on: automatic, none, or
    one of your own. Saves itself, like every other choice on the page."""
    choice = computer.strip()
    own = {str(c["id"]) for c in library_db.list_client_computers(conn, session["user_id"])}
    error = None
    if choice in (relay_mod.PIN_AUTO, relay_mod.PIN_NONE) or choice in own:
        prefs.set(session["token_hash"], session_prefs.OPEN_TARGET, choice)
    else:
        error = "Choose one of your own computers."
    if request.headers.get("hx-request"):
        return render(
            request,
            "partials/this_browser.html",
            {
                "user": session,
                "own": library_db.list_client_computers(conn, session["user_id"]),
                "browser": _browser_context(request, conn, session),
                "browser_error": error,
            },
        )
    if error:
        return render(request, "computers.html", _page_context(request, conn, session, error=error), status_code=400)
    return RedirectResponse("/computers#this-browser", status_code=303)


def _download(platform: str) -> FileResponse:
    shipped = helper_dist.shipped(platform)
    if shipped is None:
        raise HTTPException(
            status_code=404,
            detail=f"This server has no helper built for {helper_dist.PLATFORM_LABELS[platform]}. "
            "See scripts/build-helper.sh.",
        )
    return FileResponse(
        shipped.path,
        media_type=shipped.media_type,
        filename=shipped.file_name,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get(DOWNLOADS[helper_dist.WINDOWS])
def download_helper(session=Depends(require_user)):
    """The Windows helper itself, for any account to install on its own
    computers. A login is required like everywhere else; the program is
    the same for everyone, and carries no key."""
    return _download(helper_dist.WINDOWS)


@router.get(DOWNLOADS[helper_dist.LINUX])
def download_linux_helper(session=Depends(require_user)):
    """The Linux helper, the same way. The browser saves it as it is, not
    allowed to run: the page's first step says how to allow it."""
    return _download(helper_dist.LINUX)


@router.get("/computers/helper/{platform}/" + helper_dist.NOTICES_NAME)
def helper_notices(platform: str, session=Depends(require_user)):
    """The licences of the code compiled into a platform's helper, which
    each asks to go with a copy handed on, shown in the browser as text."""
    shipped = helper_dist.shipped(platform) if platform in helper_dist.PLATFORMS else None
    if shipped is None or shipped.notices is None:
        raise HTTPException(status_code=404, detail="This server has no notices for that helper.")
    return FileResponse(
        shipped.notices, media_type="text/plain; charset=utf-8", headers={"X-Content-Type-Options": "nosniff"}
    )


@router.get(DOWNLOADS[helper_dist.DARWIN])
def download_mac_helper():
    """The Mac helper, a zip of the app, with no login: the Terminal command
    the Computers page gives fetches it with `curl`, which has no browser session,
    and the program does nothing until it is paired. It is the same for
    everyone and carries no key."""
    return _download(helper_dist.DARWIN)
