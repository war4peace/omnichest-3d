"""The files that are no models, opened on the user's own computer through its
helper (architecture.md, "The helper relay"): the *Open...* menu of a file that
is already sliced for a printer, on the *Sliced files* tab of a pack and on the
page of a print, and *Open* beside a document on the *Documents* tab.

**A sliced file.** It is no model: nothing of it is in the models table, and a program
that opens models may not open it. So it has a request of its own
(relay.KIND_OPEN_SLICED), which an older helper is never handed, and its file is
in a library or in a print folder.

One file at a time. Each program of the menu is one the helper reported for the
format of the file, as for a model, and the POST asks the same again: the menu
may be a minute old.

**A document** opens in the default program of the computer
(relay.KIND_OPEN_DOCUMENT), so *Open* has no menu, and the request names no
program. The helper opens the library's own file, and only one that ends in
`.pdf`, `.txt` or `.md`.

A refusal is a sentence with status 200, as in webui/routes_open.py, whose parts
this module uses.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response

from omnichest3d import content_kinds, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.webui import print_file, routes_open
from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui.deps import get_config, get_db, get_relay, get_session_prefs, require_user, sees_hidden
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.pack_file_tabs import DOCUMENTS, SLICED, FileTab
from omnichest3d.webui.relay import Relay, RelayRefused, Resolution
from omnichest3d.webui.session_prefs import SessionPreferences
from omnichest3d.webui.templating import render

logger = logging.getLogger(__name__)

router = APIRouter(route_class=FormRoute)


@dataclass(frozen=True)
class ListedFile:
    """One sliced file or document, and the page it is listed on."""

    name: str
    #: Where its own routes are: <address>/open, and the others of its tab.
    address: str
    #: The page it is listed on, and what the link back says.
    back_url: str
    back_to: str
    #: The id of the element on that page that takes the answer.
    answer: str
    #: Whether *Its folder* closes the menu. A print's page has a button for it.
    has_folder: bool
    #: The folder of the server it is in, and its path inside that. None with a
    #: `problem`.
    root: Path | None = None
    in_print_folder: bool = False
    segments: tuple[str, ...] = ()
    size_bytes: int = 0
    #: Why the server has nothing to open.
    problem: str | None = None

    @property
    def format(self) -> str:
        return content_kinds.opened_as(self.name)


@dataclass(frozen=True)
class Menu:
    """What the menu of a file offers on this browser's computer: programs, or
    the sentence that says why there are none."""

    computer_name: str | None
    programs: tuple[relay_mod.Slicer, ...] = ()
    problem: str | None = None
    #: Whether the Computers page is where the problem is put right.
    computers_link: bool = False
    #: Whether the helper can show the file in its folder.
    shows_files: bool = False


def _in_pack(conn: sqlite3.Connection, session, pack_id: int, key: str, tab: FileTab = SLICED) -> ListedFile:
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    found = tab.with_keys(conn, pack_id, {key})
    if not found:
        raise HTTPException(status_code=404, detail="No such file")
    file = found[0]
    library = library_folders.folder_of(conn, pack)
    segments, problem = routes_open.file_segments(library, pack, file.path, "This file")
    return ListedFile(
        name=file.name,
        address=f"/packs/{pack_id}/{tab.name}/{key}",
        back_url=f"/packs/{pack_id}?tab={tab.name}",
        back_to=pack["display_name"],
        answer="open-status",
        has_folder=True,
        root=library.path if segments else None,
        segments=tuple(segments or ()),
        size_bytes=file.size_bytes,
        problem=problem,
    )


def _of_print(conn: sqlite3.Connection, config: Config, session, print_job_id: int) -> ListedFile:
    job = library_db.get_visible_print_job(conn, print_job_id, include_hidden=sees_hidden(session))
    if job is None:
        raise HTTPException(status_code=404, detail="No such print job")
    name = Path(job["path"]).name
    page = {
        "name": name,
        "address": f"/prints/{print_job_id}",
        "back_url": f"/prints/{print_job_id}",
        "back_to": name,
        "answer": "print-opened",
        "has_folder": False,
    }
    try:
        file = print_file.find(conn, config, job, to="open")
    except print_file.PrintFileRefused as refused:
        return ListedFile(**page, problem=refused.message)
    return ListedFile(
        **page,
        root=file.root,
        in_print_folder=file.in_print_folder,
        segments=tuple(file.path.relative_to(file.root.resolve()).parts),
        size_bytes=file.path.stat().st_size,
    )


def _menu(conn: sqlite3.Connection, target: Resolution, file: ListedFile) -> Menu:
    """What can be opened on this browser's computer now. In the order in which
    a request would be refused, so the menu draws no button whose only answer is
    a refusal it could have known."""
    name = target.computer_name
    if file.problem is not None:
        return Menu(name, problem=file.problem)
    problem = routes_open.folder_problem(
        conn, target, file.root, file.in_print_folder, relay_mod.KIND_OPEN_SLICED
    )
    if problem is not None:
        return Menu(name, problem=problem, computers_link=True)
    state = target.link.state
    shows_files = file.has_folder and relay_mod.KIND_SHOW_FILE in state.kinds
    programs = tuple(slicer for slicer in state.slicers if file.format in slicer.formats)
    if not programs:
        return Menu(name, problem=f"No program on {name} opens a .{file.format} file.", shows_files=shows_files)
    return Menu(name, programs, shows_files=shows_files)


def _send(
    request: Request, conn: sqlite3.Connection, session, relay: Relay, prefs, file: ListedFile, kind: str, payload: dict
) -> Response:
    """A request about a file of a pack that names no program: *Its folder* of a
    sliced file, and *Open* of a document. `payload` is what the kind says of
    the file; where the file is comes from here."""
    target = routes_open.browser_target(conn, session, request, relay, prefs)

    def refuse(problem: str, computers_link: bool = False) -> Response:
        return routes_open.render_status(
            request, session, problem=problem, back_url=file.back_url, computers_link=computers_link
        )

    if file.problem is not None:
        return refuse(file.problem)
    problem = routes_open.folder_problem(conn, target, file.root, False, kind)
    if problem is not None:
        return refuse(problem, True)
    try:
        view = relay.enqueue(
            kind=kind,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={**payload, "library_root": str(file.root), "path": list(file.segments)},
            requested_by=session["display_name"],
            model_name=file.name,
        )
    except RelayRefused as refused:
        return refuse(routes_open.refusal_text(refused.reason, target.computer_name), True)
    logger.info(
        "%s asked computer %r (id %d) for %s of %s (request %s)",
        session["display_name"],
        target.computer_name,
        target.computer_id,
        kind,
        file.address,
        view.id,
    )
    return routes_open.render_status(request, session, view=view, back_url=file.back_url)


def _draw_menu(request: Request, conn: sqlite3.Connection, session, relay: Relay, prefs, file: ListedFile) -> Response:
    """The menu as the page's own script puts it beside the button, or a small
    page of its own without JavaScript."""
    menu = _menu(conn, routes_open.browser_target(conn, session, request, relay, prefs), file)
    template = "partials/open_file_menu.html" if request.headers.get("hx-request") else "open_file.html"
    return render(request, template, {"user": session, "file": file, "menu": menu})


def _open(
    request: Request, conn: sqlite3.Connection, session, relay: Relay, prefs, file: ListedFile, program: str
) -> Response:
    target = routes_open.browser_target(conn, session, request, relay, prefs)
    menu = _menu(conn, target, file)

    def refuse(problem: str, computers_link: bool = False) -> Response:
        return routes_open.render_status(
            request, session, problem=problem, back_url=file.back_url, computers_link=computers_link
        )

    if menu.problem is not None:
        return refuse(menu.problem, menu.computers_link)
    chosen = next((slicer for slicer in menu.programs if slicer.id == program.strip()), None)
    if chosen is None:
        known = target.link.state.slicer(program.strip())
        if known is None:
            return refuse(f"{menu.computer_name}'s helper did not report that program.", True)
        return refuse(f"{known.name} on {menu.computer_name} does not open .{file.format} files.")
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_OPEN_SLICED,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={
                "slicer": chosen.id,
                "file": {"name": file.name, "format": file.format, "size_bytes": file.size_bytes},
                "library_root": str(file.root),
                "path": list(file.segments),
            },
            requested_by=session["display_name"],
            slicer_name=chosen.name,
            model_name=file.name,
        )
    except RelayRefused as refused:
        return refuse(routes_open.refusal_text(refused.reason, menu.computer_name), True)
    logger.info(
        "%s asked computer %r (id %d) to open the sliced file of %s in %s (request %s)",
        session["display_name"],
        menu.computer_name,
        target.computer_id,
        file.address,
        chosen.id,
        view.id,
    )
    return routes_open.render_status(request, session, view=view, back_url=file.back_url)


# --- the Sliced files tab ----------------------------------------------


@router.get("/packs/{pack_id}/sliced/{key}/open-menu")
def sliced_file_menu(
    pack_id: int,
    key: str,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
) -> Response:
    return _draw_menu(request, conn, session, relay, prefs, _in_pack(conn, session, pack_id, key))


@router.post("/packs/{pack_id}/sliced/{key}/open")
def open_sliced_file(
    pack_id: int,
    key: str,
    request: Request,
    slicer: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
) -> Response:
    return _open(request, conn, session, relay, prefs, _in_pack(conn, session, pack_id, key), slicer)


@router.post("/packs/{pack_id}/sliced/{key}/show")
def show_sliced_file(
    pack_id: int,
    key: str,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
) -> Response:
    """*Its folder*: the file, selected in its folder. The request of a model's
    *Its folder* (relay.KIND_SHOW_FILE), so a helper from before sliced files
    shows one too: of the request it reads the path alone."""
    file = _in_pack(conn, session, pack_id, key)
    model = {
        "id": 0,
        "pack_id": pack_id,
        "name": file.name,
        "format": file.format,
        "technology": None,
        "size_bytes": file.size_bytes,
    }
    return _send(request, conn, session, relay, prefs, file, relay_mod.KIND_SHOW_FILE, {"model": model})


# --- the Documents tab -------------------------------------------------


@router.post("/packs/{pack_id}/documents/{key}/open")
def open_document(
    pack_id: int,
    key: str,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
) -> Response:
    file = _in_pack(conn, session, pack_id, key, DOCUMENTS)
    document = {"name": file.name, "format": file.format, "size_bytes": file.size_bytes}
    return _send(request, conn, session, relay, prefs, file, relay_mod.KIND_OPEN_DOCUMENT, {"file": document})


# --- a print -----------------------------------------------------------


@router.get("/prints/{print_job_id}/open-menu")
def print_menu(
    print_job_id: int,
    request: Request,
    session=Depends(require_user),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
) -> Response:
    return _draw_menu(request, conn, session, relay, prefs, _of_print(conn, config, session, print_job_id))


@router.post("/prints/{print_job_id}/open")
def open_print(
    print_job_id: int,
    request: Request,
    slicer: str = Form(""),
    session=Depends(require_user),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
) -> Response:
    return _open(request, conn, session, relay, prefs, _of_print(conn, config, session, print_job_id), slicer)
