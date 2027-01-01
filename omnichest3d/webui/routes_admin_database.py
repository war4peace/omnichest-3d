"""Admin -> Database: where the database and its copies are, Back up now, the
copies kept, each with its Download, and the Export of the database as it is now,
sent straight to the browser (omnichest3d/database_export.py). With an external
folder set (`OMNICHEST_EXTERNAL_BACKUP_PATH`), it is a third place on the page,
tested each time the page opens, and its copies are in the same list with their
Download and Restore. Back up now's row offers all three ways out: Internal,
External and Export.

The copies themselves - how one is made, what one holds, whether one
fits - are omnichest3d/database_copies.py; this is the page. A copy is a
job in its own slot, `database`, so the activity bar shows it and a
restart waits for it. A copy with its pictures first waits until
nothing else runs, the daily one for an hour at most
(daily_backup.WAIT), then holds every other job back while it copies,
since its two files are copied one after the other
(database_copies.PICTURES_COPY_HOLD).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from urllib.parse import unquote

from omnichest3d import after_restore, appdata, database_copies, database_export, database_restore, database_uploads
from omnichest3d.config import Config
from omnichest3d.database_copies import DATABASE_COPY_ACTION, EXTERNAL, HERE, PLACES, CopyRefused
from omnichest3d.execution import draw_estimate
from omnichest3d.execution.run_state import read_current_run_pointer, read_run_meta
from omnichest3d.report.render import format_duration_in_words
from omnichest3d.webui import activity, daily_backup, downloads, notices
from omnichest3d.webui.deps import (
    get_config,
    get_database_jobs,
    get_db,
    get_library_lock,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.routes_admin_system import restart_safely, restarting_page
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.routes_activity import activity_bar
from omnichest3d.webui.routes_admin_settings import DATABASE_PAGE, _sections
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)
logger = logging.getLogger(__name__)

#: How often a copy with pictures looks again whether it may begin.
WAIT_SECONDS = 5.0

#: What each of Back up now's two choices holds.
_HOLDS = {"library": False, "pictures": True}


def _when(taken: float) -> str:
    return datetime.fromtimestamp(taken, timezone.utc).isoformat(timespec="seconds")


def _size(num_bytes: int) -> str:
    return appdata.size_said(num_bytes)


def _back_up_now(config: Config, external) -> list[dict]:
    """What Back up now offers: for the library alone and for it with its
    pictures, the buttons Internal, External and Export, each with the size
    it would take or why it cannot be pressed."""
    exports = _export_sizes(config)
    return [
        {
            "holds": holds,
            "label": "Library and pictures" if with_pictures else "Library only",
            "places": [
                {"where": HERE, "label": "Internal", **_room(config, with_pictures, HERE)},
                {"where": EXTERNAL, "label": "External", **_external_room(config, with_pictures, external)},
            ],
            "export": exports.get(holds),
        }
        for holds, with_pictures in _HOLDS.items()
    ]


def _room(config: Config, with_pictures: bool, place: str) -> dict:
    try:
        room = database_copies.room_for_a_copy(config, with_pictures=with_pictures, place=place)
    except OSError as exc:
        folder = "external folder" if place == EXTERNAL else "backup folder"
        return {"said": "", "refusal": f"The {folder} cannot be read: {exc.strerror or exc}."}
    return {"said": room.said(), "refusal": room.refusal()}


def _external_room(config: Config, with_pictures: bool, external) -> dict:
    if external is None:
        return {"said": "", "refusal": "No external folder is set."}
    if not external.ok:
        return {"said": "", "refusal": f"The external folder is not working: {external.why}"}
    return _room(config, with_pictures, EXTERNAL)


def _export_sizes(config: Config) -> dict[str, str]:
    """What each Export would send now; empty where SQLite cannot read a
    database page by page."""
    if not database_export.supported():
        return {}
    try:
        library, pictures = database_export.sizes(config)
    except Exception:  # noqa: BLE001 - the page still opens; the link says why
        logger.exception("could not size the database for its export")
        library = pictures = 0
    return {
        "library": f"About {_size(library)} (.db)",
        "pictures": f"About {_size(library + pictures)} (.zip)",
    }


def _where(config: Config, external) -> list[dict]:
    rows = []
    for label, path in (("Database", config.database_path), ("Backups", config.backup_path)):
        try:
            free, error = _size(database_copies.free_in(path)) + " free", False
        except OSError as exc:
            free, error = f"cannot be read: {exc.strerror or exc}", True
        rows.append({"label": label, "path": str(path), "free": free, "error": error})
    if external is None:
        rows.append({"label": "External backups", "path": None, "free": "Not set", "error": False})
    elif external.ok:
        rows.append(
            {"label": "External backups", "path": str(external.path), "free": f"{_size(external.free)} free",
             "error": False}
        )
    else:
        rows.append(
            {"label": "External backups", "path": str(external.path), "free": f"Not working: {external.why}",
             "error": True}
        )
    return rows


#: Where a place's copies are fetched and restored from.
_COPY_URLS = {
    HERE: "/admin/database/copies",
    EXTERNAL: "/admin/database/external",
    "upload": "/admin/database/uploads",
}


def _copies(config: Config, external) -> list[dict]:
    """The copies of both places, newest first."""
    copies = database_copies.kept_copies(config)
    if external is not None:
        copies += database_copies.kept_copies(config, EXTERNAL)
    return copies_by_time(copies, _COPY_URLS)


def copies_by_time(copies: list[database_copies.KeptCopy], at: dict[str, str]) -> list[dict]:
    """Copies as a list shows them, newest first; `at` is where each
    place's are fetched and restored from."""
    copies = sorted(copies, key=lambda copy: copy.taken, reverse=True)
    return [
        {
            "name": copy.name,
            "taken": _when(copy.taken),
            "size": _size(copy.size_bytes),
            "holds": copy.holds_said,
            "made_by": copy.made_by_said,
            "theirs": not copy.of_this_database,
            "where": copy.where_said,
            "download": f"{at[copy.place]}/{copy.name}/download",
            "restore": f"{at[copy.place]}/{copy.name}/restore",
            "delete": f"{at[copy.place]}/{copy.name}/delete",
            "download_name": copy.download_name,
        }
        for copy in copies
    ]


def _context(request: Request, config: Config, conn: sqlite3.Connection, jobs: PipelineJobRunner, session) -> dict:
    said = notices.taken(request)
    job = jobs.current
    running = job is not None and job.status == "running"
    # Tested once per page: it writes a small file there and reads it back.
    external = database_copies.external_state(config)
    return {
        "where": _where(config, external),
        "external": external,
        "sections": _sections(
            config,
            conn,
            failed=said.get("setting", ""),
            error=said.get("error", ""),
            typed=said.get("typed", ""),
            page=DATABASE_PAGE,
        ),
        "back_up_now": _back_up_now(config, external),
        "copies": _copies(config, external),
        "job": job if job is not None and job.action == DATABASE_COPY_ACTION else None,
        "running": running,
        "waiting": getattr(request.app.state, "database_copy_waiting", None) if running else None,
        "refused": said.get("refused", ""),
        "list_open": said.get("list_open", ""),
        "daily_refused": said.get("daily_refused", ""),
        "daily": daily_backup.status(conn),
        "external_daily": daily_backup.external_status(conn, config),
        "restored": _restore_event(conn),
        "left_to_do": after_restore.anything_left(conn, config),
        "user": session,
    }


def _restore_event(conn) -> dict | None:
    """The last restore, done or not, for the page to say."""
    from omnichest3d import library_db

    done = library_db.get_meta(conn, "restored_from")
    failed = library_db.get_meta(conn, "restore_failed")
    events = []
    if done:
        when, _, name = done.partition("|")
        events.append({"at": when, "name": name, "why": ""})
    if failed:
        when, _, rest = failed.partition("|")
        name, _, why = rest.partition("|")
        events.append({"at": when, "name": name, "why": why})
    return max(events, key=lambda event: event["at"]) if events else None


def restore_failure(conn) -> dict | None:
    """The last restore when it did not happen, for the first page, which
    shows only while no account exists."""
    event = _restore_event(conn)
    return event if event is not None and event["why"] else None


@router.get("/admin/database")
def database_page(
    request: Request,
    part: str = "",
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_database_jobs),
):
    context = _context(request, config, conn, jobs, session)
    if request.headers.get("hx-request"):
        if part == "daily":
            return render(request, "partials/database_daily.html", {**context, "oob": True})
        return render(request, "partials/database_copies.html", context)
    return render(request, "admin/database.html", context)


@router.post("/admin/database/backup")
def back_up_now(
    request: Request,
    holds: str = Form(...),
    where: str = Form(HERE),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_database_jobs),
):
    """Make a copy now, as a job, here or in the external folder.
    Refused at once, saying why, when it would not fit or the external
    folder is not working; the job says so too if that changed
    meanwhile."""
    if holds not in _HOLDS or where not in PLACES:
        raise HTTPException(status_code=400, detail="choose library or pictures, here or external")
    with_pictures = _HOLDS[holds]
    refusal = None
    if where == EXTERNAL:
        external = database_copies.external_state(config)
        if external is None:
            raise HTTPException(status_code=400, detail="no external folder is set")
        if not external.ok:
            refusal = f"The external folder is not working: {external.why}"
    if refusal is None:
        try:
            refusal = database_copies.room_for_a_copy(config, with_pictures=with_pictures, place=where).refusal()
        except OSError as exc:
            folder = "external" if where == EXTERNAL else "backup"
            refusal = f"The {folder} folder cannot be read: {exc.strerror or exc}."
    if refusal is None:
        state = request.app.state
        started = jobs.start(
            DATABASE_COPY_ACTION, lambda cancel: copy_job(state, config, with_pictures, cancel, place=where)
        )
        if not started:
            refusal = jobs.short_of_room() or "A backup is already being made, or the server is about to restart."
    if refusal is not None:
        return notices.redirect(request, DATABASE_PAGE, refused=refusal)
    activity.changed(request)
    return RedirectResponse(DATABASE_PAGE, status_code=303)


@router.post("/admin/database/daily/try-again")
def try_again(request: Request, session=Depends(require_admin)):
    """Make the daily copy now, in both places: the button beside a
    failure on the page, which it lands on, and beside the warning in the
    top bar, which is drawn again."""
    refused = request.app.state.daily_backup.try_again()
    activity.changed(request)
    if request.headers.get("hx-request"):
        return activity_bar(request, session)
    if refused is not None:
        return notices.redirect(request, DATABASE_PAGE, daily_refused=refused)
    return RedirectResponse(DATABASE_PAGE, status_code=303)


def copy_job(
    state,
    config: Config,
    with_pictures: bool,
    cancel: threading.Event,
    made_by: str = "by-hand",
    place: str = HERE,
    wait_until: float | None = None,
) -> str:
    """A copy, made in the `database` slot: its summary, or CopyRefused.

    With its pictures, it first waits until nothing else runs, then holds
    every other job back (state.pictures_copy, read by every slot's
    `room`) for as long as it copies. Something that started in the
    moment between the look and the hold is waited for too. Back up now
    waits until it is stopped; the daily copy only until `wait_until`
    (`time.monotonic()`), and is refused if something still runs then."""
    if with_pictures:
        while True:
            busy = activity.anything_running(state, besides="database")
            if busy is None:
                state.pictures_copy.set()
                busy = activity.anything_running(state, besides="database")
                if busy is None:
                    # A look goes on, and writes nothing until this is done
                    # (webui/library_looks.py).
                    state.library_lock.no_turns_left()
                    break
                state.pictures_copy.clear()
            left = None if wait_until is None else wait_until - time.monotonic()
            if left is not None and left <= 0:
                state.database_copy_waiting = None
                raise CopyRefused(
                    f"{busy} was still running, and a backup with the pictures is made only while nothing else "
                    f"runs, so none went into {database_copies.FOLDER_SAID[place]}."
                )
            state.database_copy_waiting = f"Waiting for {busy} to finish before copying the pictures."
            if cancel.wait(WAIT_SECONDS if left is None else min(WAIT_SECONDS, left)):
                state.database_copy_waiting = None
                return "Stopped before anything was copied: no backup was made."
        state.database_copy_waiting = None
    try:
        made = database_copies.make_copy(
            config, with_pictures=with_pictures, made_by=made_by, cancel=cancel, place=place
        )
    except CopyRefused as refused:
        if cancel.is_set():
            return str(refused)
        raise
    finally:
        state.pictures_copy.clear()
    if made_by == "by-hand":
        _made_by_hand(state, config, place, with_pictures)
    there = " in the external folder" if place == EXTERNAL else ""
    return f"Made {made.name}{there}, {made.holds_said.lower()}, {_size(made.size_bytes)}."


def _made_by_hand(state, config: Config, place: str, with_pictures: bool) -> None:
    """The daily copy's warning goes when this copy will do. The copy is
    made whatever becomes of saying so."""
    try:
        daily_backup.made_by_hand(config, place, with_pictures=with_pictures)
        watch = getattr(state, "warning_watch", None)
        if watch is not None:
            watch.look_at_the_copies()
    except sqlite3.Error:
        logger.exception("the backup made by hand could not be recorded for the daily backup's warning")


@router.get("/admin/database/copies/{name}/download")
def download_copy(
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """A kept copy, as a file: the `.db` itself, or a zip of the folder's
    two files, stored as they are. Only a copy the listing found."""
    return _download(_copy_or_404(config, name, HERE))


@router.get("/admin/database/external/{name}/download")
def download_external_copy(
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """A copy in the external folder, as a file, as a kept copy's
    Download sends it."""
    return _download(_copy_or_404(config, name, EXTERNAL))


def _copy_or_404(config: Config, name: str, place: str):
    copy = database_copies.copy_named(config, name, place)
    if copy is None:
        raise HTTPException(status_code=404, detail="No such backup")
    return copy


def _download(copy):
    if copy.path.is_file():
        return FileResponse(copy.path, filename=copy.download_name, media_type="application/vnd.sqlite3")
    files = [(copy.library_file, database_copies.LIBRARY_FILE)]
    if copy.pictures_file is not None:
        files.append((copy.pictures_file, database_copies.PICTURES_FILE))
    return StreamingResponse(
        downloads.stream_zip(files),
        media_type="application/zip",
        headers={"Content-Disposition": downloads.content_disposition(copy.download_name)},
    )


@router.get("/admin/database/export")
def export_database(
    holds: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """The database as it is now, sent as it is read: the library alone
    as its `.db`, or with its pictures as a zip of both, from one
    snapshot, with nothing written on the server
    (omnichest3d/database_export.py)."""
    if holds not in _HOLDS:
        raise HTTPException(status_code=400, detail="choose library or pictures")
    if not database_export.supported():
        raise HTTPException(status_code=501, detail="This server's SQLite cannot read the database page by page.")
    export = database_export.Export(config, with_pictures=_HOLDS[holds])
    logger.info("exporting the database as %s", export.name)
    headers = {"Content-Disposition": downloads.content_disposition(export.name)}
    if export.length is not None:
        headers["Content-Length"] = str(export.length)
    return StreamingResponse(
        export.chunks(),
        media_type="application/zip" if export.with_pictures else "application/vnd.sqlite3",
        headers=headers,
    )


# --- Restore -----------------------------------


def _slots(state) -> dict[str, PipelineJobRunner]:
    return {slot: getattr(state, attribute) for slot, attribute in activity.SLOTS}


def _why_not_now(state, config: Config) -> str | None:
    """Why no restore may start now: anything running, or a run left
    unfinished, whose tidy-up needs the database it ran against."""
    busy = activity.anything_running(state)
    if busy is not None:
        return f"{busy} is running: a backup is restored only while nothing else runs."
    pointer = read_current_run_pointer(config.config_path)
    meta = read_run_meta(config.config_path, pointer) if pointer else None
    if meta is not None and meta.status == "in_progress":
        return "A run a restart cut off is not tidied up yet: the Import page's Run tab says what is left."
    return None


def restore_context(
    request: Request, config: Config, copy, *, at: dict[str, str], refused: str = "", upload: str | None = None
) -> dict:
    """What the confirmation of a restore shows, on Admin -> Database and on
    the first page (webui/routes_first_restore.py). `at` is where each
    place's copies are restored from there, and under `upload` where an
    upload is."""
    # Every page is read when Restore is pressed, beside the database
    # (database_restore.stage); here, what opens at once.
    refusal = refused or database_restore.check_copy(copy.library_file, copy.pictures_file, thorough=False)
    said = None
    if refusal is None:
        try:
            said = database_restore.summary(config, copy.library_file, copy.pictures_file)
        except sqlite3.DatabaseError as exc:
            refusal = f"The backup cannot be read: {exc}."
    return {
        "copy": copy,
        "taken": _when(copy.taken),
        "refusal": refusal or _why_not_now(request.app.state, config),
        "summary": said,
        "draw_basis": draw_estimate.BASIS,
        "words": format_duration_in_words,
        "restore_url": f"{at['upload']}/{upload}/restore" if upload else f"{at[copy.place]}/{copy.name}/restore",
        "upload": upload,
    }


def _restore_context(
    request: Request, config: Config, copy, session, *, refused: str = "", upload: str | None = None
) -> dict:
    return {
        **restore_context(request, config, copy, at=_COPY_URLS, refused=refused, upload=upload),
        "user": session,
    }


# --- deleting one --------------------
#
# Only the daily copies count against the number kept, so a copy made by
# hand, before a restore or imported stays until an admin deletes it
# here. The pop-up says what goes before anything does.


def _why_not_delete(jobs: PipelineJobRunner) -> str | None:
    """A copy being made prunes the copies when it is done: none is
    deleted meanwhile."""
    job = jobs.current
    if job is not None and job.status == "running":
        return "A backup is being made: delete this one when it is done."
    return None


def _delete_context(request: Request, config: Config, copy, jobs: PipelineJobRunner, session, refused: str = ""):
    others = [each for place in PLACES for each in database_copies.kept_copies(config, place) if each.path != copy.path]
    return {
        "copy": copy,
        "taken": _when(copy.taken),
        "size": _size(copy.size_bytes),
        "only_one": not others,
        "refusal": refused or _why_not_delete(jobs),
        "delete_url": f"{_COPY_URLS[copy.place]}/{copy.name}/delete",
        "user": session,
    }


def _delete_confirm(request: Request, config: Config, copy, jobs: PipelineJobRunner, session, refused: str = ""):
    template = "partials/database_delete.html" if request.headers.get("hx-request") else "admin/database_delete.html"
    return render(request, template, _delete_context(request, config, copy, jobs, session, refused))


def _delete(request: Request, config: Config, copy, jobs: PipelineJobRunner, session):
    refused = _why_not_delete(jobs) or database_copies.delete(config, copy, session["display_name"])
    if refused is not None:
        return _delete_confirm(request, config, copy, jobs, session, refused)
    return notices.redirect(request, DATABASE_PAGE, list_open=True)


@router.get("/admin/database/copies/{name}/delete")
def delete_confirm(
    request: Request,
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_database_jobs),
):
    """What deleting this copy takes, before anything goes."""
    return _delete_confirm(request, config, _copy_or_404(config, name, HERE), jobs, session)


@router.get("/admin/database/external/{name}/delete")
def delete_external_confirm(
    request: Request,
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_database_jobs),
):
    """What deleting this copy in the external folder takes."""
    return _delete_confirm(request, config, _copy_or_404(config, name, EXTERNAL), jobs, session)


@router.post("/admin/database/copies/{name}/delete")
def delete_copy(
    request: Request,
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_database_jobs),
):
    """The copy deleted, through the deletions log."""
    return _delete(request, config, _copy_or_404(config, name, HERE), jobs, session)


@router.post("/admin/database/external/{name}/delete")
def delete_external_copy(
    request: Request,
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_database_jobs),
):
    """A copy in the external folder deleted, through the deletions log."""
    return _delete(request, config, _copy_or_404(config, name, EXTERNAL), jobs, session)


@router.get("/admin/database/copies/{name}/restore")
def restore_confirm(
    request: Request,
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """What restoring this copy would change, before anything does."""
    return _confirm(request, config, _copy_or_404(config, name, HERE), session)


@router.get("/admin/database/external/{name}/restore")
def restore_external_confirm(
    request: Request,
    name: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """What restoring this copy in the external folder would change."""
    return _confirm(request, config, _copy_or_404(config, name, EXTERNAL), session)


def _confirm(request: Request, config: Config, copy, session):
    template = "partials/database_restore.html" if request.headers.get("hx-request") else "admin/database_restore.html"
    return render(request, template, _restore_context(request, config, copy, session))


@router.post("/admin/database/copies/{name}/restore")
def restore_copy(
    request: Request,
    name: str,
    thumbnails: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Restore it: checked again, staged beside the database, a copy of
    the database as it is now made first, and the server restarted onto
    it (database_restore). A copy of the library alone needs its
    thumbnails' way back chosen."""
    return _restore(request, config, _copy_or_404(config, name, HERE), thumbnails, session, lock)


@router.post("/admin/database/external/{name}/restore")
def restore_external_copy(
    request: Request,
    name: str,
    thumbnails: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Restore a copy in the external folder: its files are staged
    beside the database before the restart, as any copy's are."""
    return _restore(request, config, _copy_or_404(config, name, EXTERNAL), thumbnails, session, lock)


def _restore(request: Request, config: Config, copy, thumbnails: str, session, lock: LibraryLock):
    refused = start_restore(request.app.state, config, copy, thumbnails, lock)
    if refused is not None:
        context = _restore_context(request, config, copy, session, refused=refused)
        return render(request, "admin/database_restore.html", context, status_code=409)
    return restarting_page(request, session, restoring=copy.name)


def start_restore(state, config: Config, copy, thumbnails: str, lock: LibraryLock, *, still=None, undone=None):
    """The copy staged and the server's restart onto it scheduled: None, or
    why not, with nothing left staged. `still`, for the first page, is asked
    once the copy is staged, which takes minutes for a large one, and says
    why the restore may no longer happen. `undone` runs if the restart
    fails."""
    if not copy.with_pictures and thumbnails not in (database_restore.SHRINK, database_restore.DRAW):
        refused = "Choose how the thumbnails come back."
    else:
        refused = _why_not_now(state, config)
    # A copy with its pictures is undone with them: the copy made first
    # holds them too, so every job is held back while it is made, as for
    # any copy with pictures, and anything that started in the moment
    # before is refused over.
    hold = state.pictures_copy if copy.with_pictures and refused is None else None
    if hold is not None:
        hold.set()
        refused = _why_not_now(state, config)
        if refused is None:
            lock.no_turns_left()
    try:
        if refused is None:
            database_restore.stage(
                config,
                copy.library_file,
                copy.pictures_file,
                name=copy.name,
                thumbnails=None if copy.with_pictures else thumbnails,
            )
    except database_restore.RestoreRefused as exc:
        refused = str(exc)
    finally:
        if hold is not None:
            hold.clear()
    if refused is not None:
        return refused

    def failed() -> None:
        database_restore.cancel(config)
        if undone is not None:
            undone()

    try:
        refused = still() if still is not None else None
        if refused is None and restart_safely(_slots(state), lock, on_failure=failed) is not None:
            refused = "Something started meanwhile: try again once nothing runs."
    except BaseException:
        # Left staged, the next start would put it in place all the same.
        database_restore.cancel(config)
        raise
    if refused is not None:
        database_restore.cancel(config)
    return refused


# --- Import ---------------------------------------

#: The upload's bytes gathered before each write: a write per chunk the
#: server hands over, 64 KB, would be a trip to the thread pool for each.
_WRITE_EVERY = 8 * 1024 * 1024


async def _receive(request: Request, path: Path) -> None:
    """The request's body written to `path` as it arrives, every write
    in the thread pool. The parts are handed over as they came, never
    joined on the loop: a client may send the whole file as one."""
    fh = await run_in_threadpool(open, path, "wb")
    try:
        parts: list[bytes] = []
        gathered = 0
        async for chunk in request.stream():
            parts.append(chunk)
            gathered += len(chunk)
            if gathered >= _WRITE_EVERY:
                await run_in_threadpool(fh.writelines, parts)
                parts, gathered = [], 0
        if parts:
            await run_in_threadpool(fh.writelines, parts)
    finally:
        await run_in_threadpool(fh.close)


@router.post("/admin/database/import")
async def import_copy(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """A copy uploaded from the admin's computer, read as it arrives into
    the backup folder (database_uploads), checked, and answered with
    where its Restore confirmation is - or why it is refused."""
    return await received_upload(request, config, who=session["display_name"], at=_COPY_URLS["upload"])


async def received_upload(request: Request, config: Config, *, who: str, at: str) -> JSONResponse:
    """The upload of Import, and of the first page. The page's script
    (partials/database_import.html) sends the file as the body, its name in
    `X-File-Name`; `at` is where the uploads are confirmed, and `who` is
    whose upload the deletions log names if it is refused.

    `async`, to read the body as it arrives, so the route runs on the
    event loop, and whatever it does there no other request is answered
    meanwhile: no page, no poll, no helper. Every touch of the disk goes
    to the thread pool, the unpacking and the check of every page above
    all - 46 s for the live pictures alone."""
    length = int(request.headers.get("content-length") or 0)
    if length <= 0:
        return JSONResponse({"refused": "Choose a file to import."}, status_code=400)
    try:
        free = await run_in_threadpool(database_copies.free_in, config.backup_path)
    except OSError as exc:
        return JSONResponse({"refused": f"The backup folder cannot be read: {exc.strerror or exc}."}, status_code=400)
    if free - 2 * length < appdata.DATA_FLOOR_MIN_BYTES:
        return JSONResponse(
            {
                "refused": f"Not enough room in the backup folder: the file is {_size(length)}, and "
                f"{_size(free)} is free there."
            },
            status_code=413,
        )
    filename = unquote(request.headers.get("x-file-name", "")) or "the uploaded file"
    token, folder = await run_in_threadpool(database_uploads.new_folder, config, filename)
    try:
        await _receive(request, database_uploads.landing(folder))
        await run_in_threadpool(database_uploads.finish, folder, who, config.config_path)
    except database_uploads.UploadRefused as refused:
        return JSONResponse({"refused": str(refused)}, status_code=400)
    except Exception as exc:
        await run_in_threadpool(
            database_uploads.discard_folder,
            folder,
            who=who,
            why=f"the upload failed: {str(exc) or type(exc).__name__}",
            config_path=config.config_path,
        )
        raise
    return JSONResponse({"restore": f"{at}/{token}/restore"})


def _upload(config: Config, token: str):
    copy = database_uploads.as_copy(config, token)
    if copy is None:
        raise HTTPException(status_code=404, detail="No such upload")
    return copy


@router.get("/admin/database/uploads/{token}/restore")
def upload_confirm(
    request: Request,
    token: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """What restoring the upload would change, before anything does."""
    copy = _upload(config, token)
    template = "partials/database_restore.html" if request.headers.get("hx-request") else "admin/database_restore.html"
    return render(request, template, _restore_context(request, config, copy, session, upload=token))


@router.post("/admin/database/uploads/{token}/restore")
def restore_upload(
    request: Request,
    token: str,
    thumbnails: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """The upload kept among the copies, *Imported*, then restored as
    any kept copy is."""
    _upload(config, token)
    try:
        copy = database_uploads.keep(config, token)
    except database_uploads.UploadRefused as refused:
        return notices.redirect(request, DATABASE_PAGE, refused=str(refused))
    return _restore(request, config, copy, thumbnails, session, lock)


@router.post("/admin/database/uploads/{token}/discard")
def discard_upload(
    request: Request,
    token: str,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
):
    """Not to be restored after all: the upload removed."""
    database_uploads.discard(config, token, session["display_name"])
    return RedirectResponse(DATABASE_PAGE, status_code=303)
