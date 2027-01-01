"""Browse… and the print folders.

**Browse…** lists the folders inside the container, one folder at a time,
in a pop-up over the box it fills: Add a library's, from `/libraries`,
and the print folders', from `/prints`, where the Docker template maps
them, and from there any folder in the container. *Use this folder* posts
it as the box's own button would, so a folder browsed to is checked as a
folder typed is. Without JavaScript the same list is a page.

**The print folders** are a list in the Settings page's Printers section
(print_folders.py). Add takes a folder typed or browsed to; Remove… says
first what leaves the Prints page, and so does an Add that takes prints
off it, the first folder added while the libraries' print files were
read. A folder that is not there gets a box for its new path, which its
prints follow (print_folders.move).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import after_restore, print_folders, share_address
from omnichest3d.config import Config
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import notices
from omnichest3d.webui.deps import get_config, get_db, get_library_lock, require_admin
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.routes_admin_settings import print_folders_row
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: What each Browse… is for: where it starts, the label of the button that
#: takes the folder, and where that button posts it.
_PURPOSES = {
    "library": {"start": "/libraries", "use": "Use this folder", "post": "/admin/libraries/add/check"},
    "first-library": {"start": "/libraries", "use": "Use this folder", "post": "/setup/library/check"},
    "print-folder": {"start": "/prints", "use": "Add this folder", "post": "/admin/settings/print-folders/add"},
    "set-aside": {
        "start": "/libraries", "use": "Use this folder", "post": "/admin/libraries/{item}/settings/path",
    },
    "print-folder-path": {
        "start": "/prints", "use": "Use this folder", "post": "/admin/settings/print-folders/{item}/path",
    },
    "after-restore-library": {
        "start": "/libraries", "use": "Use this folder", "post": "/admin/after-restore/libraries/{item}/path",
    },
    "after-restore-prints": {
        "start": "/prints", "use": "Use this folder", "post": "/admin/after-restore/print-folders/{item}/path",
    },
}
_BACK = {
    "library": "/admin/libraries/add",
    "first-library": "/setup/library",
    "print-folder": "/admin/settings#setting-print-folders",
    "print-folder-path": "/admin/settings#setting-print-folders",
    "set-aside": "/admin/libraries?library={item}",
    "after-restore-library": "/admin/after-restore",
    "after-restore-prints": "/admin/after-restore",
}

#: The most folders one list shows. A folder holding more is a library's
#: own pack folders, past which the path is typed.
SHOWN = 500

#: The most prints the pop-up names of those that leave the Prints page.
LEAVING_SHOWN = 20

SETTINGS_PAGE = "/admin/settings#setting-print-folders"


def _listing(at: Path) -> dict:
    """The folders in `at`, by name as a person sorts them, and what could
    not be shown: those past SHOWN, and names that are no text a page can
    show (a CR, bytes that are no UTF-8), which are typed or renamed."""
    folders, hidden = [], 0
    try:
        with os.scandir(at) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                if not entry.name.isprintable():
                    hidden += 1
                    continue
                folders.append(entry.name)
    except OSError as e:
        return {"folders": [], "more": 0, "hidden": 0, "error": f"{at} cannot be listed: {e.strerror or e}."}
    folders.sort(key=lambda name: (name.casefold(), name))
    return {
        "folders": [{"name": name, "path": str(at / name)} for name in folders[:SHOWN]],
        "more": max(0, len(folders) - SHOWN),
        "hidden": hidden,
        "error": "",
    }


def _where(purpose: str, at: str) -> tuple[Path, str]:
    """The folder to show, and why it is not the one asked for, if not:
    the purpose's own start when none is asked, or / when that is not
    there (an install with no such mapping); the nearest folder above one
    that is not there."""
    typed = at.strip() or _PURPOSES[purpose]["start"]
    if not typed.startswith("/"):
        return Path("/"), f"{typed} is not a path inside the container: it starts with /."
    path = Path(os.path.normpath(typed))
    if path.is_dir():
        return path, ""
    if not at.strip():
        return Path("/"), ""
    above = path.parent
    while not above.is_dir() and above != above.parent:
        above = above.parent
    return above, f"There is no folder at {path} inside the container."


@router.get("/admin/folders")
def browse(
    request: Request,
    at: str = "",
    purpose: str = "library",
    choices: str = "",
    item: int = 0,
    session=Depends(require_admin),
):
    """One folder's folders, for Browse…: the pop-up's body when asked
    with HX-Request (base.html, data-fetch-modal), and otherwise the page
    it is without JavaScript. `choices` are those of *With the wizard…*,
    which the folder used goes back to with them; `item` is the library or
    the print folder that gets the path, where the address names one."""
    if purpose not in _PURPOSES:
        raise HTTPException(status_code=404)
    path, note = _where(purpose, at)
    context = {
        "user": session,
        "purpose": purpose,
        "choices": choices,
        "at": str(path),
        "up": str(path.parent) if path != path.parent else "",
        "note": note,
        "not_mapped": share_address.inside_no_mapping(path),
        "item": item,
        "back": _BACK[purpose].format(item=item),
        **{name: text.format(item=item) for name, text in _PURPOSES[purpose].items()},
        **_listing(path),
    }
    template = "partials/folder_browser.html" if request.headers.get("hx-request") else "admin/folder_browser.html"
    return render(request, template, context)


# --- the print folders ------------------------------------------------------


def _change_context(
    conn: sqlite3.Connection, config: Config, *, path: Path, adding: bool, refusal: str = ""
) -> dict:
    """What Add or Remove would take off the Prints page, as its pop-up
    says it: how many prints, the links made by hand among them, the first
    of their files, and why they leave."""
    now = print_folders.named(config, conn)
    after = (*now, path) if adding else tuple(folder for folder in now if folder != path)
    gone = [] if refusal else print_folders.leaving(conn, config, after)
    if adding:
        why = "With a print folder listed, the print files in the libraries are no longer read."
    elif not after:
        why = "With no print folder listed, the print files in the libraries are read, and theirs are in none."
    else:
        why = "Their files are in no folder the tool reads anymore."
    return {
        "path": str(path),
        "adding": adding,
        "refusal": refusal,
        "leaving": len(gone),
        "confirmed": sum(row["confirmed"] for row in gone),
        "shown": [row["path"] for row in gone[:LEAVING_SHOWN]],
        "why": why,
    }


def _change_page(request: Request, session, context: dict):
    template = (
        "partials/print_folder_change.html"
        if request.headers.get("hx-request")
        else "admin/print_folder_change.html"
    )
    return render(request, template, {**context, "user": session})


def _row(request: Request, config: Config, conn: sqlite3.Connection, **said):
    return render(request, "partials/print_folders.html", print_folders_row(config, conn, **said))


@router.get("/admin/settings/print-folders/add")
def confirm_add(
    request: Request,
    path: str = "",
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Add's question, when the folder takes prints off the Prints page:
    what leaves, then Add or Cancel."""
    try:
        folder = print_folders.checked(conn, config, path)
    except print_folders.PrintFolderRefused as exc:
        return _change_page(
            request, session, _change_context(conn, config, path=Path(path), adding=True, refusal=str(exc))
        )
    return _change_page(request, session, _change_context(conn, config, path=folder, adding=True))


@router.post("/admin/settings/print-folders/add")
def add_print_folder(
    request: Request,
    path: str = Form(""),
    confirmed: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """A folder added to the list, once checked. One that would take
    prints off the Prints page is added only once that has been said and
    pressed (`confirmed`): until then the row says so, with Add it… to
    the question, and without JavaScript the question is the page."""
    hx = bool(request.headers.get("hx-request"))
    error, waiting = "", 0
    with lock.held_by(lib_lock.PRINT_FOLDERS) as blocked_by:
        try:
            if blocked_by is not None:
                raise print_folders.PrintFolderRefused(lib_lock.busy_message(blocked_by))
            folder = print_folders.checked(conn, config, path)
            after = (*print_folders.named(config, conn), folder)
            waiting = 0 if confirmed else len(print_folders.leaving(conn, config, after))
            if not waiting:
                print_folders.change(conn, config, after, user_id=session["user_id"])
        except print_folders.PrintFolderRefused as exc:
            error = str(exc)
    if hx and not confirmed:
        return _row(request, config, conn, error=error, typed=path if error or waiting else "", waiting=waiting)
    if waiting:
        return RedirectResponse(f"/admin/settings/print-folders/add?{urlencode({'path': path})}", status_code=303)
    if error:
        return notices.redirect(request, SETTINGS_PAGE, setting="print-folders", error=error, typed=path)
    return RedirectResponse(SETTINGS_PAGE, status_code=303)


@router.get("/admin/settings/print-folders/remove")
def confirm_remove(
    request: Request,
    path: str = "",
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Remove…'s question: what leaves the Prints page, then Remove or
    Cancel."""
    folder = Path(path)
    if folder not in print_folders.named(config, conn):
        raise HTTPException(status_code=404, detail="No such print folder")
    return _change_page(request, session, _change_context(conn, config, path=folder, adding=False))


@router.post("/admin/settings/print-folders/remove")
def remove_print_folder(
    request: Request,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """A folder taken off the list, and the prints that leaves out of
    every folder in force with it, as its question said. Back on the
    Settings page, which says a refusal under the box."""
    folder = Path(path)
    error = ""
    with lock.held_by(lib_lock.PRINT_FOLDERS) as blocked_by:
        now = print_folders.named(config, conn)
        if blocked_by is not None:
            error = lib_lock.busy_message(blocked_by)
        elif folder in now:
            print_folders.change(
                conn, config, tuple(other for other in now if other != folder), user_id=session["user_id"]
            )
    if error:
        return notices.redirect(request, SETTINGS_PAGE, setting="print-folders", error=error)
    return RedirectResponse(SETTINGS_PAGE, status_code=303)


@router.post("/admin/settings/print-folders/{number:int}/path")
def use_print_folder_path(
    request: Request,
    number: int,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """A print folder of the list at a new path, with its prints, as the
    page After the restore gives it one. One no longer in the list, and one
    that was moved meanwhile, is not touched: the row shows what is."""
    error = ""
    with lock.held_by(lib_lock.PRINT_FOLDERS) as blocked_by:
        folder = next(
            (one for one in print_folders.named(config, conn) if print_folders.number_of(one) == number), None
        )
        if blocked_by is not None:
            error = lib_lock.busy_message(blocked_by)
        elif folder is not None:
            try:
                new = print_folders.move(conn, config, folder, path, user_id=session["user_id"])
                after_restore.print_folder_moved(conn, str(folder), new)
            except print_folders.PrintFolderRefused as exc:
                error = str(exc)
    if request.headers.get("hx-request"):
        return _row(request, config, conn, error=error, typed=path if error else "", moving=number if error else 0)
    said = {"setting": "print-folders", "error": error, "typed": path, "moving": number} if error else {}
    return notices.redirect(request, SETTINGS_PAGE, **said)
