"""The page *After the restore*: what a restored backup leaves an admin
to do (omnichest3d/after_restore.py).

A library or a print folder that is not at the path the backup has for it
gets its new path here, and a printer gets its API key again. The page
opens at an admin's sign-in while something is left, and Admin -> Database
links to it; **Close** ends it, done or not. What it changes can be
changed later too, on the Libraries, Settings and Printers pages: a
library left alone stays set aside there.

A path is used by its button, since every pack of the library follows it,
and a folder that holds none of them is refused. A key is saved as it is
entered, as on the printer's own page. Nothing here is sent to a printer.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import after_restore, library_folders, print_folders
from omnichest3d.config import Config
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import notices
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_library_lock,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.routes_admin_jobs import start_thumbnail_backfill
from omnichest3d.webui.routes_admin_printers import save_api_key
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

PAGE = "/admin/after-restore"


@router.get(PAGE)
def after_the_restore(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    left = after_restore.left(conn, config, suggest=True)
    if left is None:
        return RedirectResponse("/admin/database", status_code=303)
    said = notices.taken(request)
    context = {"user": session, "left": left, "failed": said}
    return render(request, "admin/after_restore.html", context)


@router.post(PAGE + "/libraries/{folder_id:int}/path")
def use_library_path(
    request: Request,
    folder_id: int,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
):
    """A library at its new path (library_folders.repoint), and the start
    of the thumbnails the restore still owes it."""
    library = library_folders.folder(conn, folder_id)
    if library is None:
        raise HTTPException(status_code=404)
    error = ""
    with lock.held_by(lib_lock.LIBRARY_CHANGE) as blocked_by:
        if blocked_by is not None:
            error = lib_lock.busy_message(blocked_by)
        else:
            try:
                library_folders.repoint(conn, config, library, path)
            except library_folders.LibraryRefused as exc:
                error = str(exc)
    if error:
        return notices.redirect(request, PAGE, what=f"library-{folder_id}", error=error, typed=path)
    start_owed_thumbnails(conn, config, thumbnail_jobs, folder_id)
    return RedirectResponse(PAGE, status_code=303)


def start_owed_thumbnails(
    conn: sqlite3.Connection, config: Config, jobs: PipelineJobRunner, folder_id: int
) -> None:
    """The library is back: the thumbnails a restore still owes it come
    now, the way chosen at the restore. A pass already going reaches it."""
    _how, owed = after_restore.thumbnails_owed(conn)
    if folder_id in owed:
        start_thumbnail_backfill(config, jobs)


@router.post(PAGE + "/print-folders/{number:int}/path")
def use_print_folder_path(
    request: Request,
    number: int,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    left = after_restore.left(conn, config)
    folder = next((one for one in left.print_folders if one.number == number), None) if left is not None else None
    if folder is None:
        raise HTTPException(status_code=404)
    error = ""
    with lock.held_by(lib_lock.PRINT_FOLDERS) as blocked_by:
        if blocked_by is not None:
            error = lib_lock.busy_message(blocked_by)
        elif folder.now is None:
            try:
                new = print_folders.move(conn, config, Path(folder.old), path, user_id=session["user_id"])
                after_restore.print_folder_moved(conn, folder.old, new)
            except print_folders.PrintFolderRefused as exc:
                error = str(exc)
    if error:
        return notices.redirect(request, PAGE, what=f"prints-{number}", error=error, typed=path)
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/printers/{printer_id:int}/key")
def save_key(
    request: Request,
    printer_id: int,
    key: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The key saved, and the printer's row again: with htmx that row, and
    without it the page. An empty box saves nothing: on this page it means
    that the key was not entered yet."""
    error = save_api_key(request, conn, printer_id, key) if key.strip() else ""
    if not request.headers.get("hx-request"):
        said = {"what": f"printer-{printer_id}", "error": error} if error else {}
        return notices.redirect(request, PAGE, **said)
    left = after_restore.left(conn, config)
    printer = next((one for one in left.printers if one.id == printer_id), None) if left is not None else None
    if printer is None:
        raise HTTPException(status_code=404)
    context = {"printer": printer, "error": error, "user": session}
    return render(request, "partials/after_restore_printer.html", context)


@router.post(PAGE + "/close")
def close(session=Depends(require_admin), conn: sqlite3.Connection = Depends(get_db)):
    """The page is not opened again, whatever is left."""
    after_restore.close(conn)
    return RedirectResponse("/", status_code=303)
