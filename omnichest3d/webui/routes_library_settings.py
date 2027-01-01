"""A library's own settings: the pop-up of *Library settings…* on its tab
of the Libraries page, and what a library that is set aside offers there.

Admin → Settings is for what concerns the tool as a whole, and of the
libraries it has the default one alone (webui/routes_admin_settings.py).
Each line here saves itself on change and answers with itself, so what is
being typed in another stays. What the tab behind the pop-up shows of it,
the name and the monitoring's icon, is drawn again on `library-changed`
(admin/libraries.html). Without JavaScript the pop-up is a page.
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import library_db, library_folders, schedules
from omnichest3d.config import Config
from omnichest3d.execution.library_import import IMPORT_ACTION, ImportTracker
from omnichest3d.webui import activity, client_folders, library_looks, library_watching, notices
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import library_or_404
from omnichest3d.webui.auth import csrf_token_for
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_import_jobs,
    get_import_tracker,
    get_library_lock,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.routes_after_restore import start_owed_thumbnails
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

logger = logging.getLogger(__name__)


def _library(conn: sqlite3.Connection, folder_id: int) -> library_folders.LibraryFolder:
    """One set aside too, which library_or_404 leaves out."""
    library = library_folders.folder(conn, folder_id)
    if library is None:
        raise HTTPException(status_code=404, detail="No such library")
    return library


def _page(folder_id: int) -> str:
    return f"/admin/libraries/{folder_id}/settings"


def _tab(folder_id: int) -> str:
    return f"/admin/libraries?library={folder_id}"


def _view(
    request: Request, conn: sqlite3.Connection, library: library_folders.LibraryFolder, failed: dict | None = None
) -> dict:
    """What the lines show. `failed` is a refusal: `at` the line it belongs
    under ("name", "share" or "aside"), its `error`, and what was `typed`."""
    return {
        "library": library,
        "failed": failed or {},
        "packs": library_db.pack_count_in_library_folder(conn, library.id),
        "from_the_variable": library.origin == library_db.ORIGIN_ENVIRONMENT,
        # When it is looked through and checked by itself, where the tool
        # does.
        "schedule": library_db.library_schedule(conn, library.id) if library_looks.looks_here() else None,
        # And how its watching for changes stands.
        "watched": library_watching.watched_of(request.app.state, conn, library),
        # What the helpers are told while no address is typed: the share
        # this server works out from its own mount. In a container, a
        # folder mapped from an Unraid share is on the computer the
        # browser reached the tool at, as it is for a helper on the one it
        # reached (share_address.suggested).
        "worked_out_share": client_folders.share(conn, library.path, host=request.url.hostname),
    }


def _answer(request: Request, conn: sqlite3.Connection, folder_id: int, line: str, *, error: str, typed: str):
    """One line of the pop-up, or, without JavaScript, its page with the
    refusal under the box it came from."""
    if not request.headers.get("hx-request"):
        said = {"at": line, "error": error, "typed": typed} if error else {}
        return notices.redirect(request, _page(folder_id), **said)
    failed = {"at": line, "error": error, "typed": typed} if error else None
    view = _view(request, conn, library_or_404(conn, folder_id), failed)
    return render(request, f"partials/library_{line}_line.html", {"view": view, "csrf_token": csrf_token_for(request)})


def _changed(response):
    """The tab behind the pop-up shows this too, and draws itself again."""
    response.headers["HX-Trigger"] = "library-changed"
    return response


@router.get("/admin/libraries/{folder_id}/settings")
def library_settings(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The pop-up, or its page. One set aside has its tab instead."""
    library = _library(conn, folder_id)
    if library.set_aside_at is not None:
        return RedirectResponse(_tab(folder_id), status_code=303)
    return _settings(request, conn, library, session, notices.taken(request))


def _settings(request: Request, conn, library: library_folders.LibraryFolder, session, failed: dict | None = None):
    template = "partials/library_settings.html" if request.headers.get("hx-request") else "admin/library_settings.html"
    return render(
        request,
        template,
        {
            "view": _view(request, conn, library, failed),
            "hours": schedules,
            "csrf_token": csrf_token_for(request),
            "user": session,
        },
    )


@router.post("/admin/libraries/{folder_id}/settings/name")
def rename_library(
    request: Request,
    folder_id: int,
    label: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """A library's name, saved on change."""
    library = library_or_404(conn, folder_id)
    error = ""
    try:
        library_folders.relabel(conn, library, label)
    except library_folders.LibraryRefused as exc:
        error = str(exc)
    else:
        # The progress control and the busy notice read the names again now,
        # not at their next thirty-second read.
        activity.changed(request)
    answer = _answer(request, conn, folder_id, "name", error=error, typed=label)
    return answer if error else _changed(answer)


@router.post("/admin/libraries/{folder_id}/settings/share")
def set_library_share(
    request: Request,
    folder_id: int,
    share: str = Form("", max_length=400),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The share a library is on, as computers open it, saved on change;
    empty, the helpers are told the one the server works out."""
    library = library_or_404(conn, folder_id)
    error = ""
    try:
        library_folders.set_share(conn, library, share)
    except library_folders.LibraryRefused as exc:
        error = str(exc)
    return _answer(request, conn, folder_id, "share", error=error, typed=share)


@router.post("/admin/libraries/{folder_id}/settings/look")
def set_library_look(
    request: Request,
    folder_id: int,
    every: str = Form(""),
    hour: int | None = Form(None),
    weekday: int | None = Form(None),
    monthday: int | None = Form(None),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """When a library is looked through by itself, saved on change. Answers
    with its line only."""
    library = _library_with_hours(conn, folder_id)
    if (
        every not in schedules.LOOK_CHOICES
        or (hour is not None and hour not in schedules.HOURS)
        or (weekday is not None and weekday not in range(7))
        or (monthday is not None and monthday not in schedules.MONTHDAYS)
    ):
        raise HTTPException(status_code=400, detail="No such time for a full look")
    library_db.choose_library_look(conn, folder_id, every=every, hour=hour, weekday=weekday, monthday=monthday)
    words = schedules.look_words(library_db.library_schedule(conn, folder_id))
    logger.info("Monitoring: the full look of “%s” is set to %s", library.label, words)
    return _hours_line(request, conn, library, "look")


@router.post("/admin/libraries/{folder_id}/settings/checks")
def set_library_checks(
    request: Request,
    folder_id: int,
    every: str = Form(""),
    hour: int | None = Form(None),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """When a library's clean-up checks run by themselves, as
    set_library_look."""
    library = _library_with_hours(conn, folder_id)
    if every not in schedules.CHECKS_CHOICES or (hour is not None and hour not in schedules.HOURS):
        raise HTTPException(status_code=400, detail="No such time for the clean-up checks")
    library_db.choose_library_checks(conn, folder_id, every=every, hour=hour)
    words = schedules.checks_words(library_db.library_schedule(conn, folder_id))
    logger.info("Monitoring: the clean-up checks of “%s” are set to %s", library.label, words)
    return _hours_line(request, conn, library, "checks")


@router.post("/admin/libraries/{folder_id}/settings/watch")
def set_library_watched(
    request: Request,
    folder_id: int,
    watched: str = Form("off"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Whether a library is watched for changes, saved on change. Off, the
    watching ends at once; on, a look through the library begins it. Answers
    with its line only."""
    library, on = _library_with_hours(conn, folder_id), watched == "on"
    library_db.choose_library_watched(conn, folder_id, on)
    watching = library_watching.of(request.app.state)
    if watching is not None:
        watching.switched(folder_id, on)
    logger.info("Monitoring: switched %s for “%s”", "on" if on else "off", library.label)
    return _changed(_hours_line(request, conn, library, "watch"))


def _library_with_hours(conn: sqlite3.Connection, folder_id: int) -> library_folders.LibraryFolder:
    """A library that has the three lines, or a 404: only where the tool
    looks by itself."""
    library = library_or_404(conn, folder_id)
    if library.set_aside_at is not None or not library_looks.looks_here():
        raise HTTPException(status_code=404, detail="No such library")
    return library


def _hours_line(request: Request, conn: sqlite3.Connection, library: library_folders.LibraryFolder, line: str):
    if not request.headers.get("hx-request"):
        return RedirectResponse(f"{_page(library.id)}#library-{library.id}-{line}", status_code=303)
    view = {
        "library": library,
        "schedule": library_db.library_schedule(conn, library.id),
        "watched": library_watching.watched_of(request.app.state, conn, library),
    }
    return render(request, f"partials/library_{line}_line.html", {"view": view, "hours": schedules})


def _importing(import_jobs: PipelineJobRunner, tracker: ImportTracker, folder_id: int) -> bool:
    job = import_jobs.current
    return (
        job is not None and job.status == "running" and job.action == IMPORT_ACTION and tracker.folder_id == folder_id
    )


@router.post("/admin/libraries/{folder_id}/settings/remove")
def remove_library(
    request: Request,
    folder_id: int,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
):
    """Set aside a library the page added, or remove one that holds no
    packs (library_folders.remove). Nothing on the share is touched. Done,
    the browser goes to its tab; refused, the pop-up says why, or the tab
    of one set aside does."""
    library = _library(conn, folder_id)
    error, done = "", ""
    if _importing(import_jobs, tracker, folder_id):
        error = f"“{library.label}” is being added: pause it first."
    else:
        with lock.held_by(lib_lock.LIBRARY_CHANGE) as blocked_by:
            if blocked_by is not None:
                error = lib_lock.busy_message(blocked_by)
            else:
                try:
                    done = library_folders.remove(conn, config, library)
                except library_folders.LibraryRefused as exc:
                    error = str(exc)
    if not error:
        return RedirectResponse(
            "/admin/libraries" if done == library_folders.REMOVED else _tab(folder_id), status_code=303
        )
    if library.set_aside_at is not None:
        return notices.redirect(request, _tab(folder_id), aside_error=error)
    if request.headers.get("hx-request"):
        return _settings(request, conn, library, session, {"at": "aside", "error": error})
    return notices.redirect(request, _page(folder_id), at="aside", error=error)


@router.post("/admin/libraries/{folder_id}/settings/path")
def repoint_library(
    request: Request,
    folder_id: int,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
):
    """A set-aside library's share at a new path, from its tab: every
    pack's and print job's path rewritten in one transaction, every id kept
    (library_folders.repoint). Holds the whole collection's lock: no pass
    may read a path while it changes."""
    library = _library(conn, folder_id)
    error = ""
    with lock.held_by(lib_lock.LIBRARY_CHANGE) as blocked_by:
        if blocked_by is not None:
            error = lib_lock.busy_message(blocked_by)
        else:
            try:
                library_folders.repoint(conn, config, library, path)
            except library_folders.LibraryRefused as exc:
                error = str(exc)
    if not error:
        start_owed_thumbnails(conn, config, thumbnail_jobs, folder_id)
    said = {"aside_error": error, "aside_typed": path} if error else {}
    return notices.redirect(request, _tab(folder_id), **said)
