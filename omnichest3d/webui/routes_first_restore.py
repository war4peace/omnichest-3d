"""Restoring a backup on the first page, in place of a new admin account.

A user who moves the tool to another machine, or installs it again, has a
backup with every account in it. An account made first only to reach Admin
-> Database is one more to delete, and its name may be in the backup too.
So the first page offers two ways while no account exists: the account
(routes_auth.py), and this.

**No session exists yet**, so these routes are open, as the first page is,
and each refuses once an account exists: `before_the_first_account`, or,
for the upload, whose answer a script reads, a sentence. What an open page
grants here is no more than the first page grants: whoever opens it first
may make themselves the admin.

**An account and a restore never both happen.** The restore holds
`app.state.first_restore` from its press until the server's restart
replaces the process, and the first page makes no account meanwhile
(routes_auth.post_setup). An account made in the moment before is found
once the backup is staged, and the restore gives way to it: it would take
that account away with no copy made of it.

The rest is Admin -> Database's: the same checks, the same staging beside
the database and the same swap at the next start
(routes_admin_database.start_restore, database_restore). No copy of the
database is made first, since it holds nothing.
"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from omnichest3d import database_copies, database_uploads, library_db
from omnichest3d.config import Config
from omnichest3d.database_copies import EXTERNAL, HERE
from omnichest3d.webui import new_library_pages, notices
from omnichest3d.webui.auth import csrf_checked
from omnichest3d.webui.deps import before_the_first_account, get_config, get_db, get_library_lock
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.routes_admin_database import (
    copies_by_time,
    received_upload,
    restore_context,
    restore_failure,
    start_restore,
)
from omnichest3d.webui.routes_admin_system import restarting_page
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

PAGE = "/restore"
#: Where each place's copies, and an upload, are restored from.
_URLS = {HERE: "/restore/copies", EXTERNAL: "/restore/external", "upload": "/restore/uploads"}

#: Whose upload it was, in the deletions log: nobody has an account yet.
_WHO = "the first page"

#: Copies whose packs are counted at once: the time is the share's.
_READERS = 8

ALREADY = "A backup is being restored. Wait until the server restarts."

#: This way's own steps, beside the page as the setup wizard's are.
STEPS = (
    new_library_pages.Step("choose", "Choose a backup"),
    new_library_pages.Step("restore", "Restore the backup"),
)


def _listed(config: Config, place: str) -> dict | None:
    """A place's copies as the page lists them, or why it has none; None
    for an external folder not set. The external folder is tested only when
    nothing is found in it: a restore reads, and never needs to write
    there."""
    folder = database_copies.folder_of(config, place)
    if folder is None:
        return None
    copies = database_copies.kept_copies(config, place)
    rows = copies_by_time(copies, _URLS)
    if copies:
        by_name = dict(zip((copy.name for copy in copies), _packs(copies), strict=True))
        for row in rows:
            row["packs"] = by_name[row["name"]]
    why = None
    if not copies and place == EXTERNAL:
        state = database_copies.external_state(config)
        why = state.why if state is not None else None
    return {"path": str(folder), "copies": rows, "why": why}


def _packs(copies: list[database_copies.KeptCopy]) -> list[int | None]:
    with ThreadPoolExecutor(_READERS, thread_name_prefix="packs-in-copies") as readers:
        return list(readers.map(database_copies.packs_in, copies))


def _copy_or_404(config: Config, name: str, place: str) -> database_copies.KeptCopy:
    copy = database_copies.copy_named(config, name, place)
    if copy is None:
        raise HTTPException(status_code=404, detail="No such backup")
    return copy


@router.get(PAGE, dependencies=[Depends(before_the_first_account)])
def choose_a_backup(
    request: Request, config: Config = Depends(get_config), conn: sqlite3.Connection = Depends(get_db)
):
    """The backups this installation can reach, and a file from the user's
    computer."""
    return render(
        request,
        "first_restore.html",
        {
            "steps": STEPS,
            "here": _listed(config, HERE),
            "external": _listed(config, EXTERNAL),
            "failure": restore_failure(conn),
            "refused": notices.taken(request).get("refused", ""),
        },
    )


def _confirm(request: Request, config: Config, copy, *, refused: str = "", upload: str | None = None):
    context = restore_context(request, config, copy, at=_URLS, refused=refused, upload=upload)
    return render(
        request, "first_restore_confirm.html", {**context, "steps": STEPS}, status_code=409 if refused else 200
    )


def _restore(request: Request, config: Config, copy, thumbnails: str, lock: LibraryLock):
    state = request.app.state
    if not state.first_restore.acquire(blocking=False):
        return _confirm(request, config, copy, refused=ALREADY)
    refused = "The backup was not restored."  # what an exception below leaves
    try:
        refused = start_restore(
            state,
            config,
            copy,
            thumbnails,
            lock,
            still=lambda: "An admin account exists now." if _has_accounts(config) else None,
            undone=state.first_restore.release,
        )
    finally:
        # Held on until the restart, which replaces this process.
        if refused is not None:
            state.first_restore.release()
    if refused is None:
        return restarting_page(request, None, restoring=copy.name)
    if _has_accounts(config):
        return RedirectResponse("/login", status_code=303)
    return _confirm(request, config, copy, refused=refused)


def _has_accounts(config: Config) -> bool:
    conn = library_db.connect(config.database_path)
    try:
        return library_db.count_users(conn) > 0
    finally:
        conn.close()


@router.get("/restore/copies/{name}/restore", dependencies=[Depends(before_the_first_account)])
def confirm_copy(request: Request, name: str, config: Config = Depends(get_config)):
    """What this copy in the backup folder holds, before anything happens."""
    return _confirm(request, config, _copy_or_404(config, name, HERE))


@router.get("/restore/external/{name}/restore", dependencies=[Depends(before_the_first_account)])
def confirm_external_copy(request: Request, name: str, config: Config = Depends(get_config)):
    """What this copy in the external folder holds."""
    return _confirm(request, config, _copy_or_404(config, name, EXTERNAL))


@router.post(
    "/restore/copies/{name}/restore", dependencies=[Depends(csrf_checked), Depends(before_the_first_account)]
)
def restore_copy(
    request: Request,
    name: str,
    thumbnails: str = Form(""),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Restore it: checked again, staged beside the database, and the server
    restarted onto it."""
    return _restore(request, config, _copy_or_404(config, name, HERE), thumbnails, lock)


@router.post(
    "/restore/external/{name}/restore", dependencies=[Depends(csrf_checked), Depends(before_the_first_account)]
)
def restore_external_copy(
    request: Request,
    name: str,
    thumbnails: str = Form(""),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Restore a copy in the external folder."""
    return _restore(request, config, _copy_or_404(config, name, EXTERNAL), thumbnails, lock)


# --- a file from the user's computer ---


@router.post("/restore/import", dependencies=[Depends(csrf_checked)])
async def import_copy(request: Request, config: Config = Depends(get_config)):
    """The file, read as it arrives into the backup folder, checked, and
    answered with where its confirmation is. Asked first whether an account
    exists, before a byte is read; the page's script shows the sentence."""
    if await run_in_threadpool(_has_accounts, config):
        return JSONResponse({"refused": "An admin account exists now. Reload the page to sign in."}, status_code=409)
    return await received_upload(request, config, who=_WHO, at=_URLS["upload"])


def _upload(config: Config, token: str):
    copy = database_uploads.as_copy(config, token)
    if copy is None:
        raise HTTPException(status_code=404, detail="No such upload")
    return copy


@router.get("/restore/uploads/{token}/restore", dependencies=[Depends(before_the_first_account)])
def confirm_upload(request: Request, token: str, config: Config = Depends(get_config)):
    """What the upload holds."""
    return _confirm(request, config, _upload(config, token), upload=token)


@router.post(
    "/restore/uploads/{token}/restore", dependencies=[Depends(csrf_checked), Depends(before_the_first_account)]
)
def restore_upload(
    request: Request,
    token: str,
    thumbnails: str = Form(""),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """The upload kept among the backups, *Imported*, then restored as any
    kept copy is."""
    _upload(config, token)
    try:
        copy = database_uploads.keep(config, token)
    except database_uploads.UploadRefused as refused:
        return notices.redirect(request, PAGE, refused=str(refused))
    return _restore(request, config, copy, thumbnails, lock)


@router.post(
    "/restore/uploads/{token}/discard", dependencies=[Depends(csrf_checked), Depends(before_the_first_account)]
)
def discard_upload(token: str, config: Config = Depends(get_config)):
    """Another backup after all: the upload removed."""
    database_uploads.discard(config, token, _WHO)
    return RedirectResponse(PAGE, status_code=303)
