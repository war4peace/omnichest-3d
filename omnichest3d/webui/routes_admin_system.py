"""The server itself: the log viewer, the restart button, and the
accounts.

Grouped because they are what an administrator does to the INSTALLATION
rather than to the library.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import deletions, library_db
from omnichest3d.config import Config
from omnichest3d.webui.auth import (
    display_name_problem,
    hash_password,
    new_password_problem,
)
from omnichest3d.webui import log_reader, notices, print_archive_panel
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.deps import (
    get_category_jobs,
    get_config,
    get_database_jobs,
    get_db,
    get_import_jobs,
    get_library_lock,
    get_look_jobs,
    get_pipeline_jobs,
    get_print_archive_jobs,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui import restart
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.admin_common import (
    RESUMABLE_SLOTS,
    _job_slots,
    _running_slot,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.templating import render

logger = logging.getLogger(__name__)


# Every route below declares Depends(require_admin) itself, exactly
# as it did when they shared one module: the guard is on the route,
# so webui/route_audit.py sees it where it looks for it.
router = APIRouter(route_class=FormRoute)


#: One screenful and then some. Large enough that "Older" is rarely
#: needed on a quiet day, small enough that a page with tracebacks on it
#: is still a page.
_LOG_PAGE_SIZE = 200

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


@router.get("/admin/logs")
def logs_page(
    request: Request,
    level: str = "INFO",
    http: str = "",
    q: str = "",
    older: int = 0,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """The Logs page (webui/log_reader.py holds the parsing and the
    reasoning behind its defaults).

    The log, read from the WebUI. Admin-only like everything else in
    this module, and for a stronger reason than most - a log is the one
    page that reliably contains paths, hostnames and whatever an
    exception was holding.

    `older` is an entry count rather than a byte offset, because the
    file it indexes into is rotated underneath the reader; see
    read_entries.
    """
    # A page of None means "this server has no log FILE", which is a
    # different thing from a configured file that does not exist yet -
    # the second is a server that has simply not written anything since
    # someone deleted it, and telling that operator they are logging to
    # stderr would be false. So the page is built whenever log_file is
    # set, even over no files at all; read_entries handles the empty
    # tuple and the template says which of the two it is.
    page = (
        log_reader.read_entries(
            log_reader.rotated_paths(config.log_file),
            limit=_LOG_PAGE_SIZE,
            skip=max(older, 0),
            min_level=level,
            include_http=bool(http),
            query=q,
        )
        if config.log_file
        else None
    )
    chosen_level = level.upper() if level.upper() in _LOG_LEVELS else "INFO"
    context = {
        "user": session,
        "log_file": config.log_file,
        "log_page": page,
        "levels": _LOG_LEVELS,
        "level": chosen_level,
        "show_http": bool(http),
        "query": q,
        "older": max(older, 0),
        "page_size": _LOG_PAGE_SIZE,
        # The current filters as a query string, so Older/Newer carry
        # them. Built here rather than in the template because it needs
        # real percent-encoding - a search for "GET /admin" is one an
        # operator will actually type.
        "filter_query": urlencode(
            {"level": chosen_level, "http": "1" if http else "", "q": q}
        ),
    }
    # Same shape as the Import page: htmx asks for the rows alone
    # and swaps them in place, a plain browser gets the whole page. The
    # filter form works either way - it is a real GET form.
    template = "partials/log_lines.html" if request.headers.get("hx-request") else "admin/logs.html"
    return render(request, template, context)


#: How long a Restart waits for the import and the thumbnail backfill to
#: reach an item boundary before it execs anyway. A render can take 90 s;
#: one abandoned is simply done again after the restart, since nothing of
#: it was recorded.
RESUME_WAIT_SECONDS = 15.0

_RESUMABLE_NAMES = {
    "import": "adding a library",
    "thumbnails": "drawing thumbnails",
    "looks": "the look for what changed on the share",
}


def _slots_that_refuse_a_restart(slots: dict[str, PipelineJobRunner]) -> dict[str, PipelineJobRunner]:
    """Every slot but those whose jobs the next start picks up."""
    return {name: runner for name, runner in slots.items() if name not in RESUMABLE_SLOTS}


def _wait_for(runners, timeout: float = RESUME_WAIT_SECONDS, clock=time.monotonic, sleep=time.sleep) -> bool:
    """Wait until none of `runners` is running, or `timeout` passes.
    Whether they all stopped in time."""
    deadline = clock() + timeout
    while any(r.current is not None and r.current.status == "running" for r in runners):
        if clock() >= deadline:
            return False
        sleep(0.1)
    return True


def stop_like_a_restart(
    slots: dict[str, PipelineJobRunner],
    *,
    wait=_wait_for,
    end_children=restart.end_child_processes,
) -> None:
    """A stop handled as a restart: `docker stop`, Unraid's Stop or an
    update, `systemctl stop`, Ctrl-C. Called by `omnichest3d serve` once
    the server has stopped answering.

    The import, the thumbnail backfill and a look are stopped at the item
    in hand WITHOUT a pause being recorded, as Restart stops them, so the
    next start resumes the two and looks again (webui/resume.py,
    webui/library_looks.py); every slot is closed, so nothing
    new starts in the moment left; and the workers are ended, as before a
    Restart's exec, so a render in hand holds the exit no longer than
    end_child_processes allows. Everything inside a container's 60
    seconds. A job of another slot - a run, a rename - is cut off as a
    power cut would cut it, and the next start tidies it up, as it always
    did after a stop; Restart is refused while one runs, but a stop
    cannot be."""
    resuming = [slots[name] for name in sorted(RESUMABLE_SLOTS)]
    for runner in resuming:
        runner.cancel()
    for runner in slots.values():
        runner.close()
    if not wait(resuming):
        logger.warning("stopping: %s did not stop in time and is cut off", ", ".join(
            _RESUMABLE_NAMES[name] for name in sorted(RESUMABLE_SLOTS) if _running_slot({name: slots[name]})
        ))
    left = end_children()
    if left:
        logger.warning("stopping: child process(es) %s would not end, even killed", ", ".join(map(str, left)))
    logger.info("stopped; the next start resumes what was running")


def restart_safely(
    slots: dict[str, PipelineJobRunner], lock: LibraryLock, *, on_failure=None
) -> str | None:
    """Schedule the restart, or say why not: the busy slot's name, or
    "library" for the library lock. The Restart button's steps, and a
    restore's, which first asks that nothing at all runs. `on_failure` runs
    too if the exec fails, after the lock is given back.

    The busy check, then the library lock as well as the slots: the five
    folder movers hold it for one request and occupy no slot, and an rmtree
    or a cross-share move of a big pack over NFS is minutes. Taken over from
    the import, and from nothing else: the import stops at the item in hand
    and resumes after the restart. The resumable slots are stopped WITHOUT a
    pause being recorded, so their rows still say running and the next start
    resumes them (webui/resume.py). The lock is HELD from there, not
    released: this process is about to be replaced, and between the click and
    the exec it must refuse every mover with the honest sentence naming "a
    restart"; only a failed exec gives it back, because only then is there
    still a server to hold it. The page first, the exec afterwards - see
    webui/restart.py for why the delay is not optional."""
    busy = _running_slot(_slots_that_refuse_a_restart(slots))
    if busy is not None:
        return busy
    if lock.take_over(lib_lock.RESTART, from_holder=lib_lock.IMPORT) is not None:
        return "library"
    resuming = [slots[name] for name in sorted(RESUMABLE_SLOTS)]
    for runner in resuming:
        runner.cancel()
    for runner in slots.values():
        runner.close()

    def failed() -> None:
        lock.release(lib_lock.RESTART)
        if on_failure is not None:
            on_failure()

    restart.schedule_restart(on_failure=failed, before_exec=lambda: _wait_for(resuming))
    return None


def restarting_page(request: Request, session, restoring: str | None = None):
    """The page a Restart answers with, and a Restore with the copy's
    name: it asks for the server until a new start of it answers, then
    goes to the Import page. `start` is this start's, which the page
    waits to see replaced."""
    return render(
        request,
        "admin/restarting.html",
        {
            "user": session,
            "restoring": restoring,
            "start": request.app.state.start,
            "start_header": restart.START_HEADER,
        },
    )


#: Where a refused restart lands, for a slot whose panel is not on the
#: Import page: the page that holds it, whose busy notice points to the
#: Stop below. The print archive scan is on the Prints page.
_PANEL_PAGES = {
    "print-archive": print_archive_panel.PAGE,
    "categories": "/admin/categories",
}


def _refused_restart_page(busy: str) -> str:
    return _PANEL_PAGES.get(busy, "/admin/import")


@router.get("/admin/restart/confirm")
def confirm_restart(
    request: Request,
    session=Depends(require_admin),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    print_archive_jobs: PipelineJobRunner = Depends(get_print_archive_jobs),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    database_jobs: PipelineJobRunner = Depends(get_database_jobs),
    category_jobs: PipelineJobRunner = Depends(get_category_jobs),
    look_jobs: PipelineJobRunner = Depends(get_look_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    slots = _job_slots(
        jobs, thumbnail_jobs, print_archive_jobs, import_jobs,
        database_jobs, category_jobs, look_jobs,
    )
    busy = _running_slot(_slots_that_refuse_a_restart(slots))
    if busy is not None:
        # The busy notice says what is running, which is more useful
        # than a page saying "no".
        return notices.redirect(request, _refused_restart_page(busy), busy=busy)
    # And the same for a folder mover, which holds no job slot at all: a
    # merge or a delete of a big pack over NFS is minutes of copying,
    # and the exec would take it mid-move. The import's hold is the one
    # exception: it resumes after the restart.
    if any(name != lib_lock.IMPORT for name, _ in lock.holders()):
        return notices.redirect(request, "/admin/import", busy="library")
    resuming = [name for name in sorted(RESUMABLE_SLOTS) if _running_slot({name: slots[name]})]
    return render(
        request,
        "admin/confirm.html",
        {
            "heading": "Restart the server?",
            "description": (
                "The server stops and starts again. Your libraries are not changed, and you stay logged in. "
                "A list that Prepare made is lost, but your changes to the list are kept: press Prepare again. "
                "Adding a library and drawing thumbnails continue after the restart."
                + (f" Running now: {', and '.join(_RESUMABLE_NAMES[name] for name in resuming)}." if resuming else "")
            ),
            "action_url": "/admin/restart",
            "submit_label": "Restart the server",
            "cancel_url": "/admin/import",
            "user": session,
        },
    )


@router.post("/admin/restart")
def restart_server(
    request: Request,
    session=Depends(require_admin),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    print_archive_jobs: PipelineJobRunner = Depends(get_print_archive_jobs),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    database_jobs: PipelineJobRunner = Depends(get_database_jobs),
    category_jobs: PipelineJobRunner = Depends(get_category_jobs),
    look_jobs: PipelineJobRunner = Depends(get_look_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    # Re-checked rather than trusted from the confirm page: a backfill
    # can be started from another tab while that page sits open, and
    # this is the click that would kill it.
    slots = _job_slots(
        jobs, thumbnail_jobs, print_archive_jobs, import_jobs,
        database_jobs, category_jobs, look_jobs,
    )
    refused = restart_safely(slots, lock)
    if refused is not None:
        return notices.redirect(request, _refused_restart_page(refused), busy=refused)
    return restarting_page(request, session)


# --- users ---


def _users_page(request: Request, conn: sqlite3.Connection, session, error: str | None = None, status_code: int = 200):
    """The accounts page, rendered the one way.

    Five routes answer with it - four of them only when something was
    refused - and a page that lists accounts must not list a stale set
    beside the sentence explaining why the last change did not take.
    """
    return render(
        request,
        "admin/users.html",
        {
            "users": library_db.list_users(conn),
            "error": error,
            "user": session,
            "active_admins": library_db.count_admins(conn),
        },
        status_code=status_code,
    )


@router.get("/admin/users")
def list_users_page(
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _users_page(request, conn, session)


@router.post("/admin/users")
def create_user(
    request: Request,
    display_name: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    role: str = Form("viewer"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    display_name = display_name.strip()
    error = None
    if (problem := display_name_problem(display_name)) is not None:
        error = problem
    elif (problem := new_password_problem(password, confirm_password)) is not None:
        error = problem
    elif role not in ("admin", "viewer"):
        error = "Invalid role."

    if error is None:
        try:
            user_id = library_db.add_user(conn, display_name, role=role)
        except sqlite3.IntegrityError:
            error = f"A user named {display_name!r} already exists."
        else:
            library_db.set_user_password_hash(conn, user_id, hash_password(password))

    if error:
        return _users_page(request, conn, session, error, status_code=400)
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/role")
def change_user_role(
    user_id: int,
    role: str = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    if user_id == session["user_id"]:
        raise HTTPException(status_code=400, detail="You cannot change your own role")
    if role not in ("admin", "viewer"):
        raise HTTPException(status_code=400, detail="Invalid role")
    library_db.set_user_role(conn, user_id, role)
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/password")
def reset_user_password(
    user_id: int,
    request: Request,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    error = new_password_problem(new_password, confirm_password)
    if error:
        return _users_page(request, conn, session, error, status_code=400)
    library_db.set_user_password_hash(conn, user_id, hash_password(new_password))
    # Every other session that account holds ends here. An admin reset is a
    # reset, not a second key: whoever was signed in with the old password is
    # signed out.
    library_db.delete_other_sessions(conn, user_id)
    return RedirectResponse("/admin/users", status_code=303)


def _guard_lifecycle(conn: sqlite3.Connection, user_id: int, session, verb: str) -> None:
    """The two rules that keep an install administrable.

    Both apply to disable and delete alike. Neither is a permission
    check - the caller is already an admin - they are guards against the
    one click that cannot be undone from the WebUI afterwards.

    The last-admin half is checked again by library_db under the write
    lock, which is where the guarantee lives; this one exists to answer
    with a sentence rather than a refusal, and to keep the button off
    the page in the first place.
    """
    if user_id == session["user_id"]:
        raise HTTPException(status_code=400, detail=f"You cannot {verb} your own account")
    if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
        raise HTTPException(status_code=404, detail="No such account")
    if library_db.is_last_active_admin(conn, user_id):
        raise HTTPException(status_code=400, detail=f"You cannot {verb} the last admin account")


@router.post("/admin/users/{user_id}/name")
def rename_user_account(
    user_id: int,
    request: Request,
    display_name: str = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Renames an account, which renames the login.

    A self-saving field: it posts on change and touches only its own
    value, so there is no Save button and no way to submit a name beside
    a password reset that was not meant to go with it.
    """
    display_name = display_name.strip()
    error = None
    if (problem := display_name_problem(display_name)) is not None:
        error = problem
    else:
        try:
            library_db.rename_user(conn, user_id, display_name)
        except sqlite3.IntegrityError:
            error = f"A user named {display_name!r} already exists."
    if error:
        return _users_page(request, conn, session, error, status_code=400)
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/status")
def change_user_status(
    user_id: int,
    status: str = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Disables or re-enables an account.

    Re-enabling deliberately restores nothing but the login: the computers
    disabled alongside it stay revoked and have to be paired again, because
    a key that was supposed to be dead should not come back with the
    account (ruling 5).
    """
    if status not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail="Invalid status")
    if status == "disabled":
        _guard_lifecycle(conn, user_id, session, "disable")
    try:
        library_db.set_user_status(conn, user_id, status)
    except library_db.LastAdminRefused as refusal:
        raise HTTPException(status_code=400, detail=f"Refused: {refusal}") from refusal
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/admin/users/{user_id}/delete/confirm")
def confirm_delete_user(
    user_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The page that says what goes and what stays.

    Both halves are counted, not assumed: "delete this account" reads as
    though the tags would go with it, and they do not.
    """
    _guard_lifecycle(conn, user_id, session, "delete")
    target = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return render(
        request,
        "admin/user_delete_confirm.html",
        {"account": target, "counts": library_db.account_contents(conn, user_id), "user": session},
    )


@router.post("/admin/users/{user_id}/delete")
def delete_user_account(
    user_id: int,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    _guard_lifecycle(conn, user_id, session, "delete")
    account = conn.execute("SELECT display_name, role FROM users WHERE id = ?", (user_id,)).fetchone()
    try:
        deleted = library_db.delete_user(conn, user_id)
    except library_db.LastAdminRefused as refusal:
        raise HTTPException(status_code=400, detail=f"Refused: {refusal}") from refusal
    if deleted:
        deletions.log.info(
            "%s deleted the %s account “%s” (user %d), with its sessions, marks and computers",
            session["display_name"],
            account["role"],
            account["display_name"],
            user_id,
        )
    return RedirectResponse("/admin/users", status_code=303)
