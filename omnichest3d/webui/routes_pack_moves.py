"""*Move to library…*, of selected packs and of whole categories, and the page of
a move.

Three steps, as the other pop-ups over the list of packs have: what will
happen, the same asked again as something is chosen or typed, and the press.
While the libraries are asked, the pop-up asks how far that is and says so.
The press puts the move in the line (webui/pack_mover.py), and the top bar shows
how far it is. A move can last for days, so it has a page of its own, which the
panel of the top bar opens: its packs, each with where it is up to and why it did
not move.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution.plan_move import Key
from omnichest3d.library_db import MoveCounts, MoveFolder, MovePack, PackMove
from omnichest3d.report.render import format_size_short
from omnichest3d.webui import activity, categories, move_popup, notices
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import ACTIVITY_PANEL, safe_back
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_library_lock,
    get_move_checks,
    get_pack_mover,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.move_popup import Checks, Popup, Superseded
from omnichest3d.webui.pack_mover import PackMover
from omnichest3d.webui.routes_library import selection_consumed
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: How many of the packs that wait, and of those that have moved, the page of
#: a move lists. Those that did not move are all listed, with the reasons.
LISTED = 500


def _is_popup(request: Request) -> bool:
    """And not its page, without JavaScript."""
    return bool(request.headers.get("hx-request"))


def _answer(
    request: Request, popup: Popup, back: str, session: sqlite3.Row, *, busy: str = "", check: str = ""
) -> Response:
    """The pop-up's body, or its page without JavaScript. `check` is the mark
    that it has already."""
    fragment = _is_popup(request)
    return render(
        request,
        "partials/pack_move_form.html" if fragment else "admin/pack_move_form.html",
        {
            "popup": popup,
            "size": format_size_short,
            "back": back,
            "busy": busy,
            "check": check or Checks.mark(),
            "user": session,
        },
    )


def _key(text: str) -> Key:
    """A pack's number, or the word for a folder that is no pack yet."""
    return int(text) if text.isdecimal() else text


def _typed(named: list[str], new_name: list[str], proposed: list[str], *, afresh: bool = False) -> dict[Key, str]:
    """What the boxes hold, by their packs. `afresh`, where the library or
    the category has changed, leaves out the names nobody typed, for the tool
    to propose others."""
    boxes = zip(named, new_name, proposed, strict=False)
    return {_key(pack): typed for pack, typed, offered in boxes if not (afresh and typed == offered)}


def _left_out(named: list[str], take: list[str]) -> set[Key]:
    """The packs whose box is unchecked."""
    return {_key(pack) for pack in set(named) - set(take)}


@router.get("/admin/packs/library")
def move_to_library_form(
    request: Request,
    ids: list[int] = Query(default=[]),
    name: list[str] = Query(default=[]),
    show: str = Query(""),
    sort: str = Query(""),
    back: str = Query("/packs"),
    session: sqlite3.Row = Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """The dock's button and the pack page's, and with the categories checked
    (`name`) the Categories page's, opened as a pop-up (base.html,
    data-fetch-modal), which asks for its check as it opens."""
    popup = move_popup.asked(conn, config, ids, whole=name, check=not _is_popup(request))
    return _answer(request, popup, categories.address(show, sort) if name else safe_back(back), session)


@router.get("/admin/packs/library/checking/{check}")
def move_to_library_checking(
    check: str,
    session: sqlite3.Row = Depends(require_admin),
    checks: Checks = Depends(get_move_checks),
) -> Response:
    """How far the check of an open pop-up is, for the pop-up to say; nothing
    where there is no check, or none that knows yet."""
    step = checks.step(check)
    if step is None:
        return Response(status_code=204)
    return JSONResponse({"words": step.words, "percent": step.percent})


@router.post("/admin/packs/library/check")
def move_to_library_check(
    request: Request,
    ids: list[int] = Form(default=[]),
    name: list[str] = Form(default=[]),
    offered: list[int] = Form(default=[]),
    library: list[int] = Form(default=[]),
    to: str = Form(""),
    category: str = Form(""),
    new_category: str = Form(""),
    named: list[str] = Form(default=[]),
    new_name: list[str] = Form(default=[]),
    proposed: list[str] = Form(default=[]),
    take: list[str] = Form(default=[]),
    afresh: str = Form(""),
    check: str = Form(""),
    back: str = Form("/packs"),
    session: sqlite3.Row = Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    checks: Checks = Depends(get_move_checks),
) -> Response:
    """What the pop-up says of what is chosen now. It changes nothing, and
    is a POST for the length of what it is asked."""
    try:
        with checks.of(check) as report:
            popup = move_popup.asked(
                conn,
                config,
                ids,
                whole=name,
                left_alone=set(offered) - set(library),
                to_id=_number(to),
                category=category,
                new_category=new_category,
                names=_typed(named, new_name, proposed, afresh=bool(afresh)),
                left_out=_left_out(named, take),
                report=report,
            )
    except Superseded:
        return Response(status_code=204)
    return render(
        request,
        "partials/pack_move_says.html",
        {"popup": popup, "size": format_size_short, "back": safe_back(back), "user": session},
    )


@router.post("/admin/packs/library")
def move_to_library(
    request: Request,
    ids: list[int] = Form(default=[]),
    name: list[str] = Form(default=[]),
    offered: list[int] = Form(default=[]),
    library: list[int] = Form(default=[]),
    to: str = Form(""),
    category: str = Form(""),
    new_category: str = Form(""),
    named: list[str] = Form(default=[]),
    new_name: list[str] = Form(default=[]),
    proposed: list[str] = Form(default=[]),
    take: list[str] = Form(default=[]),
    seen: str = Form(""),
    seen_for: str = Form(""),
    check: str = Form(""),
    back: str = Form("/packs"),
    session: sqlite3.Row = Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
    mover: PackMover = Depends(get_pack_mover),
    checks: Checks = Depends(get_move_checks),
) -> Response:
    """The libraries are asked again, and what the pop-up has not said yet
    is said before anything moves. The move then waits for its turn, and holds
    a library only for the moment in which a pack changes places."""
    back = safe_back(back)
    busy = lock.start_reading(_ASKING)
    try:
        with checks.of(check, pressed=True) as report:
            popup = move_popup.asked(
                conn,
                config,
                ids,
                whole=name,
                left_alone=set(offered) - set(library),
                to_id=_number(to),
                category=category,
                new_category=new_category,
                names=_typed(named, new_name, proposed),
                left_out=_left_out(named, take),
                report=report,
            )
        if busy is not None:
            return _answer(request, popup, back, session, busy=lib_lock.busy_message(busy), check=check)
        if not popup.ready or seen != popup.seen:
            # Said again without a word where it had not answered yet for
            # what was chosen last.
            changed = popup.plan is not None and seen_for == popup.seen_for and seen != popup.seen
            return _answer(request, move_popup.replace(popup, changed=changed), back, session, check=check)
        assert popup.plan is not None and popup.to is not None  # it is ready
        mover.ask(
            conn,
            popup.plan.packs,
            popup.to.id,
            category=popup.plan.category,
            asked_by=session["user_id"],
            to_read=popup.plan.to_read,
            emptied=popup.emptied,
        )
    finally:
        if busy is None:
            lock.stop_reading(_ASKING)
    activity.changed(request)
    if back.startswith("/packs/"):
        return notices.redirect(request, back, notice=f"The pack will be moved to “{popup.to.label}”.")
    return RedirectResponse(back if popup.whole else selection_consumed(back), status_code=303)


#: What a press calls itself while it asks the libraries.
_ASKING = "a move of packs being checked"


def _number(text: str) -> int | None:
    return int(text) if text.isdecimal() else None


# --- the page of a move ---


@dataclass(frozen=True)
class MovePage:
    move: PackMove
    counts: MoveCounts
    to: str
    #: The libraries by their numbers, for where each pack came from.
    labels: dict[int, str]
    #: The move's task, while it runs, and the pack in hand.
    task: activity.Task | None
    in_hand: MovePack | None
    copied: str
    #: How many folders that were no packs yet it reads now.
    reads: int
    stays: list[MovePack]
    waits: list[MovePack]
    moved: list[MovePack]
    #: The category folders that it emptied, or was to.
    folders: list[MoveFolder]
    listed: int = LISTED

    @property
    def words(self) -> str:
        return activity.move_words(self.counts.packs, self.to)

    @property
    def moved_words(self) -> str:
        return activity.moved_words(self.counts)

    @property
    def is_over(self) -> bool:
        """It is over once its job is too, which a Stop leaves a copy to
        remove."""
        return self.task is None and self.move.state in (library_db.MOVE_FINISHED, library_db.MOVE_STOPPED)

    @property
    def is_paused(self) -> bool:
        return self.move.state == library_db.MOVE_PAUSED

    @property
    def not_moved(self) -> int:
        """Of a move that was stopped, the packs that waited too."""
        return self.counts.stays + (self.counts.waits if self.is_over else 0)


def _page(conn: sqlite3.Connection, state, move_id: int) -> MovePage:
    move = library_db.pack_move(conn, move_id)
    if move is None:
        raise HTTPException(status_code=404, detail="The tool keeps no record of this move.")
    labels = {library.id: library.label for library in library_folders.folders(conn)}
    page = activity.move_page(move_id)
    task = next((one for one in activity.snapshot(state).tasks if one.page == page), None)
    progress = state.pack_mover.progress
    waits = library_db.packs_of_move(conn, move_id, library_db.PACK_WAITS, most=LISTED)
    in_hand, reads = None, 0
    if task is not None and progress is not None and progress.move_id == move_id:
        reads = progress.reads
        in_hand = next((pack for pack in waits[:1] if pack.pack_id and pack.pack_id == progress.pack_id), None)
    copied = ""
    if in_hand is not None and progress is not None and progress.copied_bytes and progress.size_bytes:
        copied = f"{min(99, progress.copied_bytes * 100 // progress.size_bytes)}%"
    return MovePage(
        move=move,
        counts=library_db.move_counts(conn, move_id),
        to=labels[move.to_folder_id],
        labels=labels,
        task=task,
        in_hand=in_hand,
        copied=copied,
        reads=reads,
        stays=library_db.packs_of_move(conn, move_id, library_db.PACK_STAYS),
        waits=waits[1:] if in_hand is not None else waits,
        moved=library_db.packs_of_move(conn, move_id, library_db.PACK_MOVED, most=LISTED),
        folders=[one for one in library_db.folders_of_move(conn, move_id) if one.state != library_db.FOLDER_WAITS],
    )


@router.get("/admin/packs/moves/{move_id}")
def pack_move_page(
    request: Request,
    move_id: int,
    session: sqlite3.Row = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """A move's packs, and how far it is. It asks for itself until the move
    is over (webui/polling.py)."""
    page = _page(conn, request.app.state, move_id)
    fragment = bool(request.headers.get("hx-request"))
    return render(
        request,
        "partials/pack_move.html" if fragment else "admin/pack_move.html",
        {"page": page, "size": format_size_short, "user": session},
    )


def _pressed(request: Request, move_id: int, back: str) -> Response:
    """Back to the panel or to the move's page, whose button was pressed. A
    press that came too late changes nothing, and what is drawn says so."""
    activity.changed(request)
    return RedirectResponse(back if back == ACTIVITY_PANEL else activity.move_page(move_id), status_code=303)


@router.post("/admin/packs/moves/{move_id}/pause")
def pause_pack_move(
    request: Request,
    move_id: int,
    back: str = Form(""),
    session: sqlite3.Row = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    mover: PackMover = Depends(get_pack_mover),
) -> Response:
    """The copy in hand is removed, and the packs that are left wait for
    Resume."""
    mover.pause(conn, move_id)
    return _pressed(request, move_id, back)


@router.post("/admin/packs/moves/{move_id}/resume")
def resume_pack_move(
    request: Request,
    move_id: int,
    back: str = Form(""),
    session: sqlite3.Row = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    mover: PackMover = Depends(get_pack_mover),
) -> Response:
    """In the line again, where it was. The free space is asked again before
    the first pack."""
    mover.resume(conn, move_id)
    return _pressed(request, move_id, back)


@router.post("/admin/packs/moves/{move_id}/stop")
def stop_pack_move(
    request: Request,
    move_id: int,
    back: str = Form(""),
    session: sqlite3.Row = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    mover: PackMover = Depends(get_pack_mover),
) -> Response:
    """The copy in hand is removed, and the packs that wait stay where they
    are. What has moved stays moved. Remove, for a move in the line, is this
    too."""
    mover.end(conn, move_id)
    return _pressed(request, move_id, back)
