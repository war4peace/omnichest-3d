"""Opening a model on the user's own computer, through its helper (architecture.md, "The helper
relay"): the browser half of the relay. Steps 2 and 4 of the client helper's build order: the route
a click posts to, and `open_offer`, which tells a library page which slicers it may draw a button
for.

A click queues a request in webui/relay.py and answers with a status
line that polls until the helper has answered. Everything the helper
gets is decided here, never taken from the page: the root of the
library the pack is in, the file's path inside it, and a slicer the helper itself reported - by id.

The models ticked on a pack page go the same way too (`open_models`): one request, and the helper
starts the slicer ONCE with every path, because a Cura reached with --single-instance clears its
plate for each launch it is handed (the fourth round). Its menu is fetched with the ticked ids
(`open_selection_menu`), so ticks that are not on screen count, and the format test runs on every
file.

The pack page's Open folder button goes the same way (`open_folder`), with a folder's path in place
of a file's and no slicer: the helper shows the folder in Explorer. The folder is the one the page
shows - the pack's own at the top, or one inside it the page has walked into. It replaced the Copy
local path button and its OMNICHEST_CLIENT_STL_OUT_PATH, which held one client path for the whole
server - wrong for a household whose machines name the share differently, when each helper already
knows its own ("The decisions so far", 19).

The Import page's Open download folder goes the same way too (`open_downloads`), an admin's alone:
the request names the download folder by the server's path for it and nothing inside it, and the
helper opens the one it has found for that.

A model's Its folder goes the same way too (`show_file`): the file's path, as for opening it, and
no slicer; the helper shows its folder in Explorer with the file selected. It is last in every
model's menu, and the only choice for a corrupted model: no slicer is offered one, and none is
handed one here, alone or among the ticked models - three of five slicers failed on a file with 328
scrambled triangles, and one of them hung the computer.

A print's Open folder goes the same way too (`open_print_folder`): the file that was printed,
selected in its folder. It is in a library, or in a print folder the helper has found by itself
(webui/client_folders.py).

A file that is already sliced, and a document, go the same way from
webui/routes_open_files.py.

WHICH COMPUTER. Only the signed-in user's own computers, whatever the
role: a click in one household account never launches anything on
another account's desktop. Among those, this browser's pin, or the one
online computer at the browser's address (relay.resolve). Every status
line names the computer, so a wrong guess is visible and can be pinned
away on the Computers page.

Refusals are sentences inside the status line, with status 200: htmx
does not swap an error status, and the buttons that post here want the
reason where the click happened. Only an unknown or invisible model is a
404, exactly as for its download.

Plain `def` routes: nothing here waits for the helper (the status line
polls), and the server-side stat of a file on the share can block.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import Response

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.paths import ensure_within, pack_folder_within_library
from omnichest3d.webui import file_checks, import_tabs, model_selection, print_file, session_prefs
from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_relay,
    get_session_prefs,
    require_admin,
    require_user,
    sees_hidden,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.relay import Relay, RelayRefused, RequestView, Resolution
from omnichest3d.webui.session_prefs import SessionPreferences
from omnichest3d.webui.templating import render

logger = logging.getLogger(__name__)

router = APIRouter(route_class=FormRoute)

# A back link the status page may carry: a path on this site, nothing else.
_LOCAL_PATH = re.compile(r"/[A-Za-z0-9_/-]*")

# What a helper's failure code means, finishing "X could not open it: ".
_FAILURES = {
    "not_mapped": "its helper has no folder set for this library",
    "not_found": "the file is not where its helper looked",
    # The helper asks on that computer whether to open the share, and
    # carries the request out once it is.
    "share_closed": "its library's share is not open there, and its helper offers to open it",
    "unknown_slicer": "its helper does not know that slicer",
    "unsupported_format": "that slicer does not open this kind of file",
    "launch_failed": "the slicer did not start",
    "unsupported": "its helper cannot do this yet",
    "other": "its helper reported a problem",
}
# The same codes for a folder, where two of them mean something else.
# {file_manager} is the platform's name for what shows a folder.
_FOLDER_FAILURES = {
    **_FAILURES,
    "not_found": "the folder is not where its helper looked",
    "launch_failed": "{file_manager} did not open it",
}
# And for the download folder, which is in no library.
_DOWNLOADS_FAILURES = {
    **_FOLDER_FAILURES,
    "not_mapped": "its helper has not found it",
    "share_closed": "the share it is on is not open there, and its helper offers to open it",
}
# And for a model's file shown in its folder.
_FILE_FOLDER_FAILURES = {
    **_FAILURES,
    "launch_failed": "{file_manager} did not open it",
}


# And for a print's file, which may be in no library.
_PRINT_FAILURES = {
    **_FILE_FOLDER_FAILURES,
    "not_mapped": "its helper has no folder set for the one the print file is in",
    "share_closed": "the share it is on is not open there, and its helper offers to open it",
}

# And for a sliced file opened in a program, which may be no slicer and whose
# file may be in no library.
_SLICED_FAILURES = {
    **_FAILURES,
    "not_mapped": "its helper has no folder set for the one the file is in",
    "share_closed": "the share it is on is not open there, and its helper offers to open it",
    "unknown_slicer": "its helper does not know that program",
    "unsupported_format": "that program does not open this kind of file",
    "launch_failed": "the program did not start",
}


# And for a document opened in its default program, which the request does not
# name.
_DOCUMENT_FAILURES = {
    **_FAILURES,
    "unsupported_format": "its helper does not open this kind of file",
    "launch_failed": "no program opened the file",
}


def file_manager(platform: str) -> str:
    """What shows a folder on a helper's platform: Explorer on Windows,
    whichever file manager the desktop has on Linux - Files, Dolphin - and
    Finder on a Mac, which a Mac helper names as Go does, "darwin". A helper
    that names no platform is a Windows one."""
    if platform == "linux":
        return "the file manager"
    return "Finder" if platform == "darwin" else "Explorer"


# And for several models at once, where the helper names the one file in
# its detail and nothing was opened.
_MODELS_FAILURES = {
    **_FAILURES,
    "not_found": "one of the files is not where its helper looked",
    "unsupported_format": "that slicer does not open one of the files",
}


# --- which computer ----------------------------------------------------


def browser_address(request: Request) -> str | None:
    return relay_mod.normalize_address(request.client.host if request.client else None)


def own_computers(conn: sqlite3.Connection, session) -> dict[int, str]:
    """The user's own computers as the database lists them right now."""
    return {c["id"]: c["name"] for c in library_db.list_client_computers(conn, session["user_id"])}


def resolve_target(session, request: Request, relay: Relay, prefs: SessionPreferences, own) -> Resolution:
    pin = prefs.get(session["token_hash"], session_prefs.OPEN_TARGET, relay_mod.PIN_AUTO)
    return relay.resolve(session["user_id"], browser_address(request), pin, own)


def browser_target(
    conn: sqlite3.Connection, session, request: Request, relay: Relay, prefs: SessionPreferences
) -> Resolution:
    """Where this browser's clicks go (relay.resolve)."""
    return resolve_target(session, request, relay, prefs, own_computers(conn, session))


def target_summary(target: Resolution, *, here: str = "below") -> str:
    """One sentence on where this browser's models open, and why. `here`
    says where the choice is made: "below" on the Computers page itself."""
    if target.reason == relay_mod.BY_PIN:
        state = "" if target.link is not None else " Its helper is not running right now."
        return f"Models open on {target.computer_name}, chosen for this browser.{state}"
    if target.reason == relay_mod.BY_ADDRESS:
        return f"Models open on {target.computer_name}, matched by this browser's address."
    if target.reason == relay_mod.NONE_CHOSEN:
        return f"This browser is set to open models on no computer; change that {here}."
    if target.reason == relay_mod.SHARED_ADDRESS:
        return (
            "Several computers with the helper running share this browser's address, so it is not "
            f"clear which one this is. Choose it {here}."
        )
    if target.candidates:
        return (
            "None of your computers with the helper running is at this browser's address. "
            f"If this browser is on one of them, choose it {here}."
        )
    return "None of your computers has the OmniChest 3D helper running."


def refusal_text(reason: str, computer_name: str) -> str:
    return {
        RelayRefused.OFFLINE: f"{computer_name}'s helper is not running.",
        RelayRefused.NOT_YOURS: f"{computer_name}'s helper is not running.",
        RelayRefused.KIND: f"{computer_name}'s helper cannot do this yet. Is it up to date?",
        RelayRefused.QUEUE_FULL: f"{computer_name} already has requests waiting. Try again in a moment.",
        RelayRefused.BUSY: "The server has too many requests waiting. Try again in a moment.",
    }.get(reason, f"{computer_name}'s helper is not running.")


# --- what a page may offer ---------------------------------------------


def model_technology(pack, model) -> str | None:
    """Which machine a model is for: its own answer, else its pack's.
    In one place because the menu and the request handed to the helper
    have to agree about it."""
    return model["print_technology"] or pack["print_technology"]


@dataclass(frozen=True)
class OpenOffer:
    """Everything a library page needs to draw an "Open in ..." menu,
    resolved ONCE per request. A pack page draws 200 rows a chunk, so
    `for_model` is a frozenset lookup and nothing here touches the
    database or the relay again (routes_library._row_context).

    `paired` is what decides whether a row shows the Open link at all:
    with no paired computer the pages look exactly as they did before
    the helper existed, and with one, the menu is where every answer
    lives - including "its helper is not running", which is a sentence
    worth reading rather than a missing button.
    """

    paired: bool
    computer_name: str | None
    summary: str
    slicers: tuple[relay_mod.Slicer, ...]
    # The request kinds the helper said it handles: an older one cannot
    # open a selection, and the menu says so before anything is clicked.
    kinds: frozenset[str] = frozenset()
    # Whether this browser's computer is running its helper with a folder
    # for the pack's library - what every choice in the menu needs.
    ready: bool = False

    #: What a corrupted model's menu says, and what open_model answers for
    #: one.
    CORRUPTED: ClassVar[str] = "This file is corrupted, so no slicer is offered."

    @property
    def opens_several(self) -> bool:
        return relay_mod.KIND_OPEN_MODELS in self.kinds

    @property
    def shows_files(self) -> bool:
        """Whether the helper can show a model's file in its folder - Its
        folder; one from before it cannot."""
        return relay_mod.KIND_SHOW_FILE in self.kinds

    @property
    def cannot_show_files(self) -> str:
        return cannot_show_files(self.computer_name)

    def for_model(self, model) -> tuple[relay_mod.Slicer, ...]:
        """The slicers that would actually open this file, in the order
        the helper reported them (for_models, for one).

        THE FORMAT IS THE ONLY FILTER, and it is the same test open_model
        refuses on, so the menu never draws a button whose only answer
        could be "that slicer does not open this kind of file". A
        corrupted model is offered no slicer at all, which the menu
        decides from its badge's verdict and open_model refuses on,
        before this is asked.

        PRINT TECHNOLOGY DELIBERATELY FILTERS NOTHING - not the model's,
        not its pack's. A resin pack can be printed on an FDM printer,
        resized and with FDM supports. The mark says what a model was
        drawn for, not what may be done with it, and somebody picking a
        slicer out of this menu has already decided. The technology still
        travels to the helper (model_technology, above) as information,
        never as a refusal.
        """
        return self.for_models((model,))

    def for_models(self, models) -> tuple[relay_mod.Slicer, ...]:
        """The slicers that would open EVERY one of these files - one
        launch carries them all, so a slicer that cannot read one of them
        is no choice for the lot. The same format test, and still the only
        filter (for_model)."""
        exts = {(model["ext"] or "").lower() for model in models}
        return tuple(slicer for slicer in self.slicers if exts <= slicer.formats)


def cannot_show_files(computer_name: str | None) -> str:
    """What the menu says where Its folder would be, for a helper from
    before it, and what show_file answers for one."""
    return f"{computer_name}'s helper cannot show a file yet. Is it up to date?"


def open_offer(request: Request, conn: sqlite3.Connection, session, pack) -> OpenOffer:
    """Where this browser's models of `pack` would open, for the pages
    that draw the menu. Reads the relay and the session's pin off the app
    the way routes_computers._browser_context does, so a page route does
    not have to grow two dependencies to ask one question."""
    own = own_computers(conn, session)
    if not own:
        return OpenOffer(paired=False, computer_name=None, summary="", slicers=())
    target = resolve_target(
        session, request, request.app.state.relay, request.app.state.session_prefs, own
    )
    link = target.link
    if link is None:
        return OpenOffer(True, None, target_summary(target, here="on the Computers page"), ())
    # The same check open_model refuses on: a helper that has not been
    # told where this pack's library is would fail every button in the
    # menu, so the menu says that instead of drawing them.
    library = library_folders.folder_of(conn, pack)
    if library is None or not link.state.has_library(str(library.path)):
        return OpenOffer(True, link.name, no_folder_for(conn, link.name, library), ())
    return OpenOffer(
        True,
        link.name,
        target_summary(target, here="on the Computers page"),
        link.state.slicers,
        link.state.kinds,
        ready=True,
    )


def no_folder_for(conn: sqlite3.Connection, computer_name: str, library) -> str:
    """The sentence for a helper with no folder for a pack's library - named by
    the library's label once there is more than one, as the pack page names it:
    *"DESKTOP-PC's helper has no folder set for “Models”."*"""
    several = sum(1 for f in library_folders.folders(conn) if f.set_aside_at is None) > 1
    which = f"“{library.label}”" if library is not None and several else "this library"
    return f"{computer_name}'s helper has no folder set for {which}."


# --- the status line ---------------------------------------------------


def describe(view: RequestView) -> tuple[str, str | None]:
    """The status line's sentence, and the helper's own detail if any."""
    c = view.computer_name
    what = view.model_name or "the model"
    if view.status == relay_mod.QUEUED:
        return f"Waiting for {c}'s helper…", None
    if view.status == relay_mod.SENT:
        return f"Sent to {c}…", None
    downloads = view.kind == relay_mod.KIND_OPEN_DOWNLOADS
    folder = downloads or view.kind == relay_mod.KIND_OPEN_FOLDER
    several = view.kind == relay_mod.KIND_OPEN_MODELS
    is_print = view.kind == relay_mod.KIND_SHOW_PRINT
    shown = is_print or view.kind == relay_mod.KIND_SHOW_FILE
    if view.status == relay_mod.DONE:
        if view.kind == relay_mod.KIND_IDENTIFY:
            return f"{c} answered: its helper can be reached from here.", None
        if folder:
            return f"Opened {view.model_name or 'the folder'} in {file_manager(view.platform)} on {c}.", None
        if shown:
            return f"Opened the folder of {what} on {c}.", None
        if view.kind == relay_mod.KIND_OPEN_DOCUMENT:
            return f"Opened {what} on {c}.", None
        return f"Opened {what} in {view.slicer_name or 'the slicer'} on {c}.", None
    if view.status == relay_mod.FAILED:
        failures = (
            _DOWNLOADS_FAILURES
            if downloads
            else _FOLDER_FAILURES
            if folder
            else _MODELS_FAILURES
            if several
            else _PRINT_FAILURES
            if is_print
            else _FILE_FOLDER_FAILURES
            if shown
            else _SLICED_FAILURES
            if view.kind == relay_mod.KIND_OPEN_SLICED
            else _DOCUMENT_FAILURES
            if view.kind == relay_mod.KIND_OPEN_DOCUMENT
            else _FAILURES
        )
        reason = failures.get(view.error or "other", failures["other"])
        reason = reason.replace("{file_manager}", file_manager(view.platform))
        if view.kind == relay_mod.KIND_IDENTIFY:
            return f"{c} answered with a problem: {reason}.", view.detail
        if folder:
            return f"{c} could not open {view.model_name or 'the folder'}: {reason}.", view.detail
        if shown:
            return f"{c} could not open the folder of {what}: {reason}.", view.detail
        return f"{c} could not open {what}: {reason}.", view.detail
    if view.status == relay_mod.EXPIRED:
        return f"{c}'s helper did not pick this up. Is it running?", None
    if view.status == relay_mod.UNANSWERED:
        return f"{c}'s helper did not answer.", None
    return f"{c} was revoked or paired again before it answered.", None


def render_status(
    request: Request,
    session,
    *,
    view: RequestView | None = None,
    problem: str | None = None,
    back_url: str | None = None,
    computers_link: bool = False,
) -> Response:
    """The status line: a partial for htmx, a small page otherwise. With
    neither a request nor a problem, the request is no longer known.
    `computers_link` adds a link to the Computers page, for a problem that is
    fixed there."""
    if view is None and problem is None:
        problem = "This request is no longer known - the server may have restarted. Try again."
    message, detail = describe(view) if view is not None else (problem, None)
    context = {
        "user": session,
        "view": view,
        "message": message,
        "detail": detail,
        "ok": view is not None and view.status == relay_mod.DONE,
        "failed": view is None or view.status not in relay_mod.PENDING | {relay_mod.DONE},
        "back_url": back_url,
        "computers_link": computers_link,
    }
    template = "partials/open_status.html" if request.headers.get("hx-request") else "open_status_page.html"
    return render(request, template, context)


# --- routes ------------------------------------------------------------


def file_segments(
    library, pack, relative_path: str, what: str = "This model's file"
) -> tuple[list[str] | None, str | None]:
    """The path of a pack's file inside the pack's library, as segments, or
    why the server will not send one. `what` names the file in that sentence."""
    if library is None:
        return None, f"{what} is not inside the library on the server."
    library_root = library.path
    pack_dir = Path(pack["stl_out_path"])
    try:
        ensure_within(pack_dir, library_root, action="open", root_label="the library")
        # Resolved, like the download: a symlink out of the pack is refused.
        abs_path = ensure_within(pack_dir / relative_path, pack_dir, action="open", root_label="the pack")
    except RuntimeError, OSError:
        return None, f"{what} is not inside the library on the server."
    _, problem = file_checks.readable_file(abs_path)
    if problem is not None:
        if problem.status == 404:
            return None, f"{what} is missing on the server, so there is nothing to open."
        return None, problem.message
    return list(abs_path.relative_to(library_root.resolve()).parts), None


def _folder_segments(library, pack, inside: str = "") -> tuple[list[str] | None, str | None]:
    """The path inside its library - category, pack, then `inside`, a
    folder of the pack ("" the pack's own) - or why the server will not
    send one. The pack's folder passes the guard Delete Pack uses, so a
    category folder (or the library itself) can never be what a helper
    is told to show; the folder inside it has to be strictly inside it,
    resolved, so neither `..` nor a link reaches out of the pack."""
    if library is None:
        return None, "This pack's folder is not inside the library on the server."
    library_root = library.path
    try:
        folder = pack_folder_within_library(pack["stl_out_path"], library_root, action="open")
    except RuntimeError, OSError:
        return None, "This pack's folder is not inside the library on the server."
    if not folder.is_dir():
        return None, "This pack's folder is missing on the server, so there is nothing to open."
    if inside:
        try:
            folder = ensure_within(folder / inside, folder, action="open", root_label="the pack")
        except RuntimeError, OSError:
            return None, "This folder is not inside the pack on the server."
        if not folder.is_dir():
            return None, "This folder is missing on the server, so there is nothing to open."
    return list(folder.relative_to(library_root.resolve()).parts), None


def _reachable(
    conn: sqlite3.Connection, session, request: Request, relay: Relay, prefs: SessionPreferences, library
) -> tuple[Resolution, str | None]:
    """This browser's computer, and whether a request about a pack in
    `library` can go to it now - or the sentence saying why not. The same
    three checks before every kind of request; the third asks whether
    the helper has a folder for THAT library."""
    target = browser_target(conn, session, request, relay, prefs)
    if target.computer_id is None:
        return target, target_summary(target, here="on the Computers page")
    if target.link is None:
        return target, f"{target.computer_name}'s helper is not running."
    if not target.link.state.has_library(str(library.path)):
        return target, no_folder_for(conn, target.computer_name, library)
    return target, None


def _extensions(exts, conjunction: str) -> str:
    """".stl", ".3mf and .stl", ".3mf, .lys and .stl" - for a sentence."""
    named = [f".{ext}" for ext in sorted(exts)]
    return named[0] if len(named) == 1 else f"{', '.join(named[:-1])} {conjunction} {named[-1]}"


@router.post("/packs/{pack_id}/open/{model_id}")
def open_model(
    pack_id: int,
    model_id: int,
    request: Request,
    slicer: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    model = library_db.get_model(conn, model_id)
    if pack is None or model is None or model["pack_id"] != pack_id:
        raise HTTPException(status_code=404, detail="No such model")
    back_url = f"/packs/{pack_id}"

    def refuse(problem: str) -> Response:
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=True)

    # What the menu says in place of its slicers: a menu drawn before
    # the file was checked, or a request typed by hand, is answered the
    # same way.
    if library_db.is_corrupted(conn, model_id):
        return render_status(request, session, problem=OpenOffer.CORRUPTED, back_url=back_url)

    library = library_folders.folder_of(conn, pack)
    segments, problem = file_segments(library, pack, model["relative_path"])
    if problem is not None:
        return render_status(request, session, problem=problem, back_url=back_url)

    target, problem = _reachable(conn, session, request, relay, prefs, library)
    if problem is not None:
        return refuse(problem)
    name, link = target.computer_name, target.link
    chosen = link.state.slicer(slicer.strip())
    if chosen is None:
        return refuse(f"{name}'s helper did not report that slicer.")
    if model["ext"] not in chosen.formats:
        return refuse(f"{chosen.name} on {name} does not open .{model['ext']} files.")

    file_name = segments[-1]
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_OPEN,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={
                "slicer": chosen.id,
                "model": {
                    "id": model["id"],
                    "pack_id": pack_id,
                    "name": file_name,
                    "format": model["ext"],
                    "technology": model_technology(pack, model),
                    "size_bytes": model["size_bytes"],
                },
                # The pack's own library, which the segments are under.
                "library_root": str(library.path),
                "path": segments,
            },
            requested_by=session["display_name"],
            slicer_name=chosen.name,
            model_name=file_name,
        )
    except RelayRefused as refused:
        return refuse(refusal_text(refused.reason, name))
    logger.info(
        "%s asked computer %r (id %d) to open model %d in %s (request %s)",
        session["display_name"],
        name,
        target.computer_id,
        model_id,
        chosen.id,
        view.id,
    )
    return render_status(request, session, view=view, back_url=back_url)


@router.post("/packs/{pack_id}/show/{model_id}")
def show_file(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    """Show this model's file in Explorer on this browser's computer,
    selected in its folder: Its folder. The path is the one opening it
    would send, and no slicer is named, so a corrupted model goes too -
    it is what its menu offers in place of the slicers."""
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    model = library_db.get_model(conn, model_id)
    if pack is None or model is None or model["pack_id"] != pack_id:
        raise HTTPException(status_code=404, detail="No such model")
    back_url = f"/packs/{pack_id}"

    def refuse(problem: str) -> Response:
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=True)

    library = library_folders.folder_of(conn, pack)
    segments, problem = file_segments(library, pack, model["relative_path"])
    if problem is not None:
        return render_status(request, session, problem=problem, back_url=back_url)

    target, problem = _reachable(conn, session, request, relay, prefs, library)
    if problem is not None:
        return refuse(problem)
    name, link = target.computer_name, target.link
    if relay_mod.KIND_SHOW_FILE not in link.state.kinds:
        return refuse(cannot_show_files(name))

    file_name = segments[-1]
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_SHOW_FILE,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={
                "model": {
                    "id": model["id"],
                    "pack_id": pack_id,
                    "name": file_name,
                    "format": model["ext"],
                    "technology": model_technology(pack, model),
                    "size_bytes": model["size_bytes"],
                },
                "library_root": str(library.path),
                "path": segments,
            },
            requested_by=session["display_name"],
            model_name=file_name,
        )
    except RelayRefused as refused:
        return refuse(refusal_text(refused.reason, name))
    logger.info(
        "%s asked computer %r (id %d) to show the file of model %d in its folder (request %s)",
        session["display_name"],
        name,
        target.computer_id,
        model_id,
        view.id,
    )
    return render_status(request, session, view=view, back_url=back_url)


@router.post("/packs/{pack_id}/open-folder")
def open_folder(
    pack_id: int,
    request: Request,
    folder: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    """Show the folder the pack's page shows in Explorer on this
    browser's computer: the pack's own, or `folder` inside it, which the
    page's folder line hands the button as it walks. The helper turns
    the segments into its own path for the library, so every machine
    gets the folder as it names the share. Its tray notice and the
    status line name the folder: the pack, or the folder's own name."""
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    back_url = f"/packs/{pack_id}"

    def refuse(problem: str) -> Response:
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=True)

    library = library_folders.folder_of(conn, pack)
    segments, problem = _folder_segments(library, pack, folder)
    if problem is not None:
        return render_status(request, session, problem=problem, back_url=back_url)
    shown = segments[-1] if folder else pack["display_name"]

    target, problem = _reachable(conn, session, request, relay, prefs, library)
    if problem is not None:
        return refuse(problem)
    name = target.computer_name

    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_OPEN_FOLDER,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={
                # The name is what the helper's notice says it opens.
                "pack": {"id": pack_id, "name": shown},
                "library_root": str(library.path),
                "path": segments,
            },
            requested_by=session["display_name"],
            model_name=shown,
        )
    except RelayRefused as refused:
        return refuse(refusal_text(refused.reason, name))
    logger.info(
        "%s asked computer %r (id %d) to open the folder of pack %d%s (request %s)",
        session["display_name"],
        name,
        target.computer_id,
        pack_id,
        f", {folder!r}" if folder else "",
        view.id,
    )
    return render_status(request, session, view=view, back_url=back_url)


# --- the download folder -------------------------------------------------


#: Where the Import page's button posts. Two segments after /admin/import,
#: so it is not one of the page's actions (routes_admin_jobs).
OPEN_DOWNLOADS_URL = "/admin/import/downloads/open"
_DOWNLOADS_NAME = "the download folder"


def _downloads_problem(config: Config, target: Resolution) -> str | None:
    """Why the download folder cannot be opened on this browser's computer
    now, or None: the checks _reachable makes for a library, for the one
    folder that is in none."""
    if target.computer_id is None:
        return target_summary(target, here="on the Computers page")
    name = target.computer_name
    if target.link is None:
        return f"{name}'s helper is not running."
    if not target.link.state.opens_downloads:
        return refusal_text(RelayRefused.KIND, name)
    if not target.link.state.has_downloads(str(config.stl_dl_path)):
        return (
            f"{name}'s helper has not found the download folder. "
            "Choose it in the helper's menu, under Download folder."
        )
    return None


@router.post(OPEN_DOWNLOADS_URL)
def open_downloads(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    """Show the download folder in this browser's computer's file
    manager: one button for the page, since it is one folder."""
    back_url = import_tabs.PREPARE
    if not config.stl_dl_path.is_dir():
        problem = "The download folder is missing on the server, so there is nothing to open."
        return render_status(request, session, problem=problem, back_url=back_url)
    target = browser_target(conn, session, request, relay, prefs)
    problem = _downloads_problem(config, target)
    if problem is not None:
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=True)
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_OPEN_DOWNLOADS,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={"library_root": str(config.stl_dl_path)},
            requested_by=session["display_name"],
            model_name=_DOWNLOADS_NAME,
        )
    except RelayRefused as refused:
        problem = refusal_text(refused.reason, target.computer_name)
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=True)
    logger.info(
        "%s asked computer %r (id %d) to open the download folder (request %s)",
        session["display_name"],
        target.computer_name,
        target.computer_id,
        view.id,
    )
    return render_status(request, session, view=view, back_url=back_url)


# --- a print ---------------------------------------------------------------


def has_computer(conn: sqlite3.Connection, session) -> bool:
    """Whether this account has a paired computer, and so a page shows it
    Open folder on a print: one whose helper is off or out of date answers
    with a sentence, not with a missing button, as on a pack's page."""
    return bool(own_computers(conn, session))


def folder_problem(
    conn: sqlite3.Connection, target: Resolution, root: Path, is_print_folder: bool, kind: str
) -> str | None:
    """Why a request of `kind` about a file under `root` cannot go to this
    browser's computer now, or None: the checks _reachable makes for a
    library, for a helper that may be from before such requests and a folder
    that may be a print folder."""
    if target.computer_id is None:
        return target_summary(target, here="on the Computers page")
    name = target.computer_name
    if target.link is None:
        return f"{name}'s helper is not running."
    state = target.link.state
    if kind not in state.kinds:
        return refusal_text(RelayRefused.KIND, name)
    if is_print_folder:
        if state.has_prints(str(root)):
            return None
        return (
            f"{name}'s helper has not found the print folder. Choose it in the helper's menu, under Print folder."
        )
    if state.has_library(str(root)):
        return None
    library = next((folder for folder in library_folders.folders(conn) if folder.path == root), None)
    return no_folder_for(conn, name, library)


@router.post("/prints/{print_job_id}/open-folder")
def open_print_folder(
    print_job_id: int,
    request: Request,
    session=Depends(require_user),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    """Show a print's file in this browser's computer's file manager,
    selected in its folder, for every account, as the Prints page is."""
    job = library_db.get_visible_print_job(conn, print_job_id, include_hidden=sees_hidden(session))
    if job is None:
        raise HTTPException(status_code=404, detail="No such print job")
    back_url = f"/prints/{print_job_id}"

    def refuse(problem: str, computers_link: bool = False) -> Response:
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=computers_link)

    try:
        file = print_file.find(conn, config, job, to="open")
    except print_file.PrintFileRefused as refused:
        return refuse(refused.message)

    target = browser_target(conn, session, request, relay, prefs)
    problem = folder_problem(conn, target, file.root, file.in_print_folder, relay_mod.KIND_SHOW_PRINT)
    if problem is not None:
        return refuse(problem, computers_link=True)
    segments = list(file.path.relative_to(file.root.resolve()).parts)
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_SHOW_PRINT,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={
                "print": {"id": print_job_id, "name": segments[-1]},
                "library_root": str(file.root),
                "path": segments,
            },
            requested_by=session["display_name"],
            model_name=segments[-1],
        )
    except RelayRefused as refused:
        return refuse(refusal_text(refused.reason, target.computer_name), computers_link=True)
    logger.info(
        "%s asked computer %r (id %d) to show the file of print %d in its folder (request %s)",
        session["display_name"],
        target.computer_name,
        target.computer_id,
        print_job_id,
        view.id,
    )
    return render_status(request, session, view=view, back_url=back_url)


# --- the models ticked on a pack page ------------------------------------


def corrupted_problem(models, corrupted: set[int]) -> str | None:
    """Why the ticked models are not opened while one of them is
    corrupted, naming it - or None. All or nothing, as for every other
    refusal here: opening the rest without a word would be read as all
    of them."""
    names = [Path(model["relative_path"]).name for model in models if model["id"] in corrupted]
    if not names:
        return None
    if len(names) == len(models):
        if len(names) == 1:
            return f"{names[0]} is corrupted, so no slicer is offered."
        return f"All {len(names)} selected models are corrupted, so no slicer is offered."
    if len(names) == 1:
        return f"{names[0]} is corrupted. Deselect it to open the rest."
    listed = f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{len(names)} of the selected models are corrupted: {listed}. Deselect them to open the rest."


def _selection_problem(
    selected: model_selection.Selected, offer: OpenOffer, asked: bool, corrupted: set[int]
) -> tuple[str | None, bool]:
    """Why the selection's menu has no slicer to offer, if it has none -
    and whether the Computers page is where that is put right. In the order
    open_selected would refuse, so the menu never draws a button whose
    only answer is a refusal it could have seen coming."""
    if not asked:
        return "Select the models to open first.", False
    if selected.over(model_selection.MAX_OPEN):
        return (
            f"Up to {model_selection.MAX_OPEN} models open at once, and {selected.requested} are selected. "
            "Deselect some, or download them as one ZIP.",
            False,
        )
    if not selected.models:
        return "None of the selected models is in this pack anymore.", False
    if problem := corrupted_problem(selected.models, corrupted):
        return problem, False
    if not offer.paired:
        return "None of your computers has the OmniChest 3D helper.", True
    if offer.computer_name is None:
        return offer.summary, True
    name = offer.computer_name
    if not offer.slicers:
        # No folder for this library, or no slicer at all: the summary says which.
        return offer.summary, False
    if not offer.opens_several:
        return f"{name}'s helper cannot open several models at once yet. Is it up to date?", False
    if not offer.for_models(selected.models):
        exts = {(model["ext"] or "").lower() for model in selected.models}
        if len(exts) == 1:
            return f"No slicer on {name} opens a {_extensions(exts, 'and')} file.", False
        return f"No slicer on {name} opens all of {_extensions(exts, 'and')}.", False
    return None, False


@router.get("/packs/{pack_id}/open-menu")
def open_selection_menu(
    pack_id: int,
    request: Request,
    ids: list[int] = Query(default=[]),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The menu for the models ticked on the pack page: the slicers on
    this browser's computer that open every one of them, or a sentence.
    Asked for WITH the ids, so ticks that are not on screen count.

    A floating menu for the page's bar; without JavaScript the bar's
    button is a plain GET here, and this answers with a small page that
    lists what was ticked."""
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    selected = model_selection.read(conn, pack_id, ids)
    offer = open_offer(request, conn, session, pack)
    corrupted = library_db.corrupted_among(conn, [model["id"] for model in selected.models])
    problem, computers_link = _selection_problem(selected, offer, bool(ids), corrupted)
    template = "partials/selection_menu.html" if request.headers.get("hx-request") else "open_selection.html"
    return render(
        request,
        template,
        {
            "user": session,
            "pack": pack,
            "selected": selected,
            "offer": offer,
            "slicers": () if problem else offer.for_models(selected.models),
            "problem": problem,
            "computers_link": computers_link,
        },
    )


@router.post("/packs/{pack_id}/open-selected")
def open_selected(
    pack_id: int,
    request: Request,
    ids: list[int] = Form(default=[]),
    slicer: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
    prefs: SessionPreferences = Depends(get_session_prefs),
):
    """Open the ticked models in one slicer on this browser's computer:
    ONE request, which the helper turns into ONE launch carrying every
    path. One request per model would not do: a Cura reached with
    --single-instance clears its plate for each launch, and would end
    holding only the last one.

    All or nothing. A file the server cannot send, or a format the slicer
    does not open, refuses the lot before anything is queued - part of a
    selection, opened without a word, would be read as all of it."""
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    back_url = f"/packs/{pack_id}"

    def refuse(problem: str, computers_link: bool = False) -> Response:
        return render_status(request, session, problem=problem, back_url=back_url, computers_link=computers_link)

    if not ids:
        return refuse("Select the models to open first.")
    selected = model_selection.read(conn, pack_id, ids)
    if selected.over(model_selection.MAX_OPEN):
        return refuse(
            f"Up to {model_selection.MAX_OPEN} models open at once, and {selected.requested} are selected."
        )
    if not selected.models:
        return refuse("None of the selected models is in this pack anymore.")
    corrupted = library_db.corrupted_among(conn, [model["id"] for model in selected.models])
    if problem := corrupted_problem(selected.models, corrupted):
        return refuse(problem)

    # One library per request: every model ticked is on one pack page.
    library = library_folders.folder_of(conn, pack)
    files = []
    for model in selected.models:
        segments, problem = file_segments(library, pack, model["relative_path"])
        if problem is not None:
            return refuse(f"{Path(model['relative_path']).name}: {problem}")
        files.append((model, segments))

    target, problem = _reachable(conn, session, request, relay, prefs, library)
    if problem is not None:
        return refuse(problem, computers_link=True)
    name, link = target.computer_name, target.link
    chosen = link.state.slicer(slicer.strip())
    if chosen is None:
        return refuse(f"{name}'s helper did not report that slicer.", computers_link=True)
    unread = {model["ext"] for model, _ in files if model["ext"] not in chosen.formats}
    if unread:
        return refuse(f"{chosen.name} on {name} does not open {_extensions(unread, 'or')} files.")

    what = files[0][1][-1] if len(files) == 1 else f"{len(files)} models"
    try:
        view = relay.enqueue(
            kind=relay_mod.KIND_OPEN_MODELS,
            user_id=session["user_id"],
            computer_id=target.computer_id,
            payload={
                "slicer": chosen.id,
                "pack": {"id": pack_id, "name": pack["display_name"]},
                "models": [
                    {
                        "id": model["id"],
                        "pack_id": pack_id,
                        "name": segments[-1],
                        "format": model["ext"],
                        "technology": model_technology(pack, model),
                        "size_bytes": model["size_bytes"],
                        "path": segments,
                    }
                    for model, segments in files
                ],
                "library_root": str(library.path),
            },
            requested_by=session["display_name"],
            slicer_name=chosen.name,
            model_name=what,
        )
    except RelayRefused as refused:
        return refuse(refusal_text(refused.reason, name), computers_link=True)
    logger.info(
        "%s asked computer %r (id %d) to open %d models of pack %d in %s (request %s)",
        session["display_name"],
        name,
        target.computer_id,
        len(files),
        pack_id,
        chosen.id,
        view.id,
    )
    return render_status(request, session, view=view, back_url=back_url)


@router.get("/open-requests/{request_id}")
def open_request_status(
    request: Request,
    request_id: str,
    back: str = "",
    session=Depends(require_user),
    relay: Relay = Depends(get_relay),
):
    """The status line again, for its own poll. Another user's request is
    as unknown as one the server has forgotten."""
    view = relay.status(request_id, session["user_id"]) if len(request_id) <= 64 else None
    # Only a path on this site, never an address typed into the URL.
    back_url = back if _LOCAL_PATH.fullmatch(back) and not back.startswith("//") else None
    return render_status(request, session, view=view, back_url=back_url)
