"""Deleting files, or a folder, from a pack on its page: Delete... in the
selection bar, for the models ticked in the list, and Delete this
folder... in the folder line, for the folder the page shows. Admin only,
like Delete pack, and drawn only where the pack's library can be written.

Each button opens its confirmation in a pop-up over the page (base.html,
data-fetch-modal): an HX-Request is answered with the fragment alone, and
without JavaScript the same GET is the page, whole. The pop-up shows what
goes - each ticked file with its picture, or the folder with what it
holds and the first of its pictures - and what goes with it: marks,
printed status, printer, turn, print links. A selection or a folder
holding every model of the pack is not deleted from here: the pop-up says
to delete the pack. A folder is taken only as the page spells one, and
never a previews folder, a Mac's or one the library holds nothing below:
its pop-up is not found, and its delete is refused before the library
lock is asked for.

The delete answers with a redirect to the pack page, to the folder it
was pressed in (the nearest one left, when the delete emptied it), with
a line saying what was deleted - and what was kept, and why - and
`models=clear`, which clears the page's ticks (base.html).
"""

from __future__ import annotations

import sqlite3
from pathlib import PurePosixPath
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from omnichest3d import access_problems, deletions, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import pack_file_deletion
from omnichest3d.execution.pack_deletion import models_said, what
from omnichest3d.report.render import format_size
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import model_selection, notices
from omnichest3d.webui.deps import get_config, get_db, get_library_lock, require_admin
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

MAX_DELETE = model_selection.MAX_DELETE

#: How many of a folder's pictures its pop-up shows.
FOLDER_PICTURES = 12

#: How many kept files a result line names before "and N more".
KEPT_NAMED = 3


def _pack(conn: sqlite3.Connection, pack_id: int) -> sqlite3.Row:
    pack = library_db.get_pack(conn, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    return pack


def _write_refusal(conn: sqlite3.Connection, pack: sqlite3.Row) -> str | None:
    """Why nothing in `pack` can be deleted now, said before anything is
    pressed, or None."""
    try:
        library = library_folders.library_of(conn, pack)
    except RuntimeError as exc:
        return str(exc)
    return library_folders.refusal(conn, library, "deleted").sentence


def _pack_url(pack_id: int, folder: str = "", **said: str) -> str:
    """The pack page, in `folder`, with `said`'s instructions to it."""
    params = {"folder": folder} if folder else {}
    params |= {key: value for key, value in said.items() if value}
    return f"/packs/{pack_id}" + (f"?{urlencode(params)}" if params else "")


def _clean_folder(folder: str) -> str:
    """A folder as the pack page names one: a path in the pack, "" its own.
    A trailing slash is let go; a leading one is kept, so a path from the
    root is refused as one, not read as a folder of the pack."""
    return folder.rstrip("/")


def _shown(model: sqlite3.Row) -> dict:
    """One ticked model as its pop-up lists it."""
    path = PurePosixPath(model["relative_path"])
    return {
        "row": model,
        "name": path.name,
        "folder": "" if str(path.parent) == "." else str(path.parent),
        "size": format_size(model["size_bytes"]),
    }


def _template(request: Request, fragment: str) -> str:
    return f"partials/{fragment}" if request.headers.get("hx-request") else f"admin/{fragment}"


@router.get("/packs/{pack_id}/delete-models")
def confirm_delete_models(
    pack_id: int,
    request: Request,
    ids: list[int] = Query(default=[]),
    folder: str = Query(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The selection bar's Delete...: the ticked models, each with its
    picture, path and size, and what goes with them, before anything goes."""
    pack = _pack(conn, pack_id)
    selected = model_selection.read(conn, pack_id, ids)
    over = selected.over(MAX_DELETE)
    model_ids = [] if over else [model["id"] for model in selected.models]
    summary = library_db.model_deletion_summary(conn, pack_id, model_ids=model_ids)
    shown = library_db.models_shown_for_deletion(conn, pack_id, model_ids=model_ids)
    return render(
        request,
        _template(request, "models_delete_confirm.html"),
        {
            "pack": pack,
            "refusal": _write_refusal(conn, pack),
            "models": [_shown(model) for model in shown],
            "requested": selected.requested,
            "stale": len(selected.stale) if not over else 0,
            "over": over,
            "max_delete": MAX_DELETE,
            "every": pack_file_deletion.every_model(summary),
            "summary": summary,
            "model_size": format_size(summary["model_bytes"]),
            "folder": _clean_folder(folder),
            "user": session,
        },
    )


@router.post("/packs/{pack_id}/delete-models")
def delete_models(
    pack_id: int,
    request: Request,
    ids: list[int] = Form(default=[]),
    folder: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Deletes the ticked models of this pack, each looked at again first
    (execution/pack_file_deletion.py), under the library lock."""
    pack = _pack(conn, pack_id)
    folder = _clean_folder(folder)
    selected = model_selection.read(conn, pack_id, ids)
    if selected.over(MAX_DELETE):
        return _back(request, pack_id, folder, error=f"Delete takes up to {MAX_DELETE} files at a time.")
    if not selected.models:
        return _back(request, pack_id, folder, error="None of the selected models is in this pack anymore.", clear=True)

    who = session["display_name"]
    blocked_by = lock.take(lib_lock.FILES_DELETION, pack["folder_id"], packs=(pack_id,))
    if blocked_by is not None:
        deletions.log.warning(
            "%s could not delete %d file(s) from %s: the library was busy (%s)",
            who,
            len(selected.models),
            what(pack),
            blocked_by,
        )
        return _back(request, pack_id, folder, error=lib_lock.busy_message(blocked_by))
    try:
        result = pack_file_deletion.delete_models(conn, config, pack, selected.models, who)
    except RuntimeError as exc:
        deletions.log.warning("%s could not delete files from %s: %s", who, what(pack), exc)
        return _back(request, pack_id, folder, error=str(exc))
    finally:
        lock.release(lib_lock.FILES_DELETION, pack["folder_id"])

    folder = _left(folder, result.emptied)
    said = _deleted_files(result.deleted)
    if not result.kept:
        return _back(request, pack_id, folder, notice=said, clear=True)
    return _back(request, pack_id, folder, error=" ".join(part for part in (said, _kept(result)) if part), clear=True)


@router.get("/packs/{pack_id}/delete-folder")
def confirm_delete_folder(
    pack_id: int,
    request: Request,
    folder: str = Query(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Delete this folder...: the folder, what it holds and the first of
    its pictures, and what goes with its models, before anything goes."""
    pack = _pack(conn, pack_id)
    folder = _clean_folder(folder)
    if not pack_file_deletion.offers_folder(conn, pack_id, folder):
        raise HTTPException(status_code=404, detail="No such folder")
    summary = library_db.model_deletion_summary(conn, pack_id, folder=folder)
    pictures = library_db.models_shown_for_deletion(conn, pack_id, folder=folder, limit=FOLDER_PICTURES)
    return render(
        request,
        _template(request, "folder_delete_confirm.html"),
        {
            "pack": pack,
            "refusal": _write_refusal(conn, pack),
            "folder": folder,
            "name": PurePosixPath(folder).name,
            "pictures": [_shown(model) for model in pictures],
            "every": pack_file_deletion.every_model(summary),
            "summary": summary,
            "model_size": format_size(summary["model_bytes"]),
            "file_size": format_size(summary["file_bytes"]),
            "cover_in": pack_file_deletion.cover_in(conn, pack_id, folder),
            "user": session,
        },
    )


@router.post("/packs/{pack_id}/delete-folder")
def delete_folder(
    pack_id: int,
    request: Request,
    folder: str = Form(...),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Deletes the folder and everything in it (execution/pack_file_deletion.py),
    under the library lock, and goes back to the folder above it."""
    pack = _pack(conn, pack_id)
    folder = _clean_folder(folder)
    try:
        pack_file_deletion.refuse_folder(folder)
    except pack_file_deletion.NotDeleted as exc:
        return _back(request, pack_id, "", error=str(exc))
    name = PurePosixPath(folder).name
    who = session["display_name"]
    blocked_by = lock.take(lib_lock.FILES_DELETION, pack["folder_id"], packs=(pack_id,))
    if blocked_by is not None:
        deletions.log.warning(
            "%s could not delete the folder %s from %s: the library was busy (%s)", who, folder, what(pack), blocked_by
        )
        return _back(request, pack_id, folder, error=lib_lock.busy_message(blocked_by))
    try:
        result = pack_file_deletion.delete_folder(conn, config, pack, folder, who)
    except RuntimeError as exc:
        deletions.log.warning("%s could not delete the folder %s from %s: %s", who, folder, what(pack), exc)
        return _back(request, pack_id, folder, error=str(exc))
    finally:
        lock.release(lib_lock.FILES_DELETION, pack["folder_id"])

    if result.problem is not None:
        return _back(request, pack_id, folder, error=result.problem, clear=True)
    parent = _left(_parent(folder), result.emptied)
    return _back(
        request, pack_id, parent, notice=f"Deleted the folder “{name}”: {models_said(result.models)}.", clear=True
    )


def _back(
    request: Request, pack_id: int, folder: str, *, notice: str = "", error: str = "", clear: bool = False
) -> RedirectResponse:
    """The pack page in `folder`, saying what the delete said
    (webui/notices.py). `models=clear` stays in the address: it tells the
    page to let go of the models chosen, not something to say."""
    return notices.redirect(
        request, _pack_url(pack_id, folder, models="clear" if clear else ""), notice=notice, error=error
    )


def _parent(folder: str) -> str:
    parent = str(PurePosixPath(folder).parent)
    return "" if parent == "." else parent


def _left(folder: str, emptied: list[str]) -> str:
    """`folder`, or the nearest folder above it the delete did not remove."""
    while folder and folder in emptied:
        folder = _parent(folder)
    return folder


def _deleted_files(deleted: list[str]) -> str:
    if not deleted:
        return "Nothing was deleted."
    if len(deleted) == 1:
        return f"Deleted {PurePosixPath(deleted[0]).name}."
    return f"Deleted {len(deleted)} files."


def _kept(result: pack_file_deletion.FilesDeleted) -> str:
    """Which files stayed and why: the first few by name, then how many more."""
    named = [f"{PurePosixPath(path).name} ({why})" for path, why in result.kept[:KEPT_NAMED]]
    more = len(result.kept) - len(named)
    said = f"Not deleted: {'; '.join(named)}" + (f"; and {more} more." if more else ".")
    if any(why == pack_file_deletion.CHANGED for _, why in result.kept):
        said += " Press Read again, then delete it."
    if result.refused:
        said += f" {access_problems.ADVICE}"
    return said
