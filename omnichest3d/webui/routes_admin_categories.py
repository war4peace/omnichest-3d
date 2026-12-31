"""The Categories page: what each category holds in each library, hiding
one, giving one another name, and merging several (webui/categories.py,
webui/category_popup.py, execution/rename_category.py,
execution/merge_categories.py).

A rename and a merge are jobs of one slot, and run with nothing beside
them that reads or changes a library's folders: each takes every library
alone (LibraryLock.take_alone), and the thumbnails wait at their gate
(webui/job_gate.py) until it has ended.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse, Response

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import merge_categories, rename_category
from omnichest3d.execution.merge_categories import Merged
from omnichest3d.execution.new_folders import Added
from omnichest3d.execution.rename_category import Renamed
from omnichest3d.paths import is_unsorted
from omnichest3d.webui import activity, categories, category_popup, notices
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import _busy_notice
from omnichest3d.webui.category_popup import Popup
from omnichest3d.webui.deps import (
    get_category_jobs,
    get_config,
    get_db,
    get_library_lock,
    get_pack_mover,
    get_pipeline_jobs,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.job_payloads import CategoryMerge, CategoryRename
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pack_mover import PackMover
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot
from omnichest3d.webui.routes_admin_jobs import hand_packs_to_thumbnails
from omnichest3d.webui.routes_admin_precheck import categories_changed
from omnichest3d.webui.templating import render

logger = logging.getLogger(__name__)

router = APIRouter(route_class=FormRoute)

#: The slot's name, for its busy notice and its Stop.
SLOT = "categories"


@router.get("/admin/categories")
def list_categories_page(
    request: Request,
    show: str = Query(""),
    sort: str = Query(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    category_jobs: PipelineJobRunner = Depends(get_category_jobs),
    lock: LibraryLock = Depends(get_library_lock),
    mover: PackMover = Depends(get_pack_mover),
):
    """Every category with what it holds in each library
    (webui/categories.py). The switch, the headings and Hide / Unhide
    redraw the table in place, each by asking for this whole page. So a
    Hide that is refused says why to htmx's fetch, which no page load
    follows, and within `#categories`, the part that is drawn."""
    busy = notices.taken(request, fragment="hx-request" in request.headers).get("busy", "")
    # Before the numbers are read, so that a pack that moves meanwhile has
    # them drawn again.
    moved_mark = mover.moved.mark
    page = categories.categories_page(conn, show=show, sort=sort)
    return render(
        request,
        "admin/categories.html",
        {
            "page": page,
            "moved_mark": moved_mark,
            "job": category_jobs.current,
            "slot": SLOT,
            "busy_notice": _busy_notice(request.app.state, busy, {SLOT: category_jobs}, lock),
            "user": session,
        },
    )


@router.get("/admin/categories/job")
def change_progress(
    request: Request,
    session=Depends(require_admin),
    category_jobs: PipelineJobRunner = Depends(get_category_jobs),
):
    """The line above the table, as it asks for itself while a rename or
    a merge runs. Its last answer has the page load again, which lists
    the categories as they are then."""
    job = category_jobs.current
    response = render(request, "partials/category_job.html", {"job": job, "slot": SLOT, "user": session})
    if job is None or job.status != "running":
        response.headers["HX-Refresh"] = "true"
    return response


@router.post("/admin/categories/hidden")
def set_category_visibility(
    request: Request,
    name: str = Form(...),
    hidden: str = Form("on"),
    show: str = Form(""),
    sort: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Hiding a category is a flag on the NAME, so a pack filed into it
    later inherits the decision - which a bulk write over today's members
    could not do, and is the case the feature exists for. Not while one is
    being renamed or merged: the mark would be on a name that is going."""
    page = categories.categories_page(conn, show=show, sort=sort)
    address = categories.address(page.show, page.sort)
    if lock.start_reading(_HIDING) is not None:
        return notices.redirect(request, address, busy="library")
    try:
        library_db.set_category_hidden(conn, name, hidden=(hidden == "on"))
    finally:
        lock.stop_reading(_HIDING)
    return RedirectResponse(address, status_code=303)


_HIDING = "a category being hidden or shown"


def _answer(request: Request, popup: Popup, **context) -> Response:
    """The pop-up's body, or its page without JavaScript."""
    fragment = bool(request.headers.get("hx-request"))
    return render(
        request,
        "partials/category_change.html" if fragment else "admin/category_change.html",
        {"popup": popup, "hidden_says": category_popup.hidden_says(popup), **context},
    )


@router.get("/admin/categories/rename")
@router.get("/admin/categories/merge")
def ask_for_a_name(
    request: Request,
    name: list[str] = Query([]),
    new: str | None = Query(None),
    show: str = Query(""),
    sort: str = Query(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Rename… and Merge…: what will happen, asked of every library before
    anything does. Opened as a pop-up (base.html, data-fetch-modal)."""
    popup = category_popup.asked(conn, config, name, new)
    if len(name) == 1 and is_unsorted(name[0]) and request.url.path.endswith("/rename"):
        popup = replace(popup, cannot="“_UNSORTED” is for packs without a category, and keeps its name.")
    return _answer(request, popup, show=show, sort=sort, back=categories.address(show, sort), user=session)


@router.post("/admin/categories/check")
def check_the_name(
    request: Request,
    name: list[str] = Form([]),
    new: str = Form(""),
    offered: list[str] = Form([]),
    tag: list[str] = Form([]),
    folders: str = Form(""),
    add: list[str] = Form([]),
    show: str = Form(""),
    sort: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """What the pop-up says of the name in its box, asked as it is typed.
    It changes nothing, and is a POST for the length of what it is asked:
    every category ticked."""
    popup = category_popup.asked(conn, config, name, new, offered=offered, tags=tag, folders=folders, add=add)
    if popup.cannot:
        popup = replace(popup, refused=popup.cannot)
    return render(
        request,
        "partials/category_change_says.html",
        {
            "popup": popup,
            "hidden_says": category_popup.hidden_says(popup),
            "back": categories.address(show, sort),
            "user": session,
        },
    )


@router.post("/admin/categories/rename")
@router.post("/admin/categories/merge")
def start_a_change(
    request: Request,
    name: list[str] = Form([]),
    new: str = Form(""),
    offered: list[str] = Form([]),
    tag: list[str] = Form([]),
    folders: str = Form(""),
    add: list[str] = Form([]),
    seen: str = Form(""),
    seen_for: str = Form(""),
    show: str = Form(""),
    sort: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    category_jobs: PipelineJobRunner = Depends(get_category_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Every library is asked again, and what the pop-up has not said yet
    is said before anything moves: that the name exists, above all. Back
    to the page, which shows how far it is and what it did."""
    page = categories.categories_page(conn, show=show, sort=sort)
    address = categories.address(page.show, page.sort)
    current = category_jobs.current
    if current is not None and current.status == "running":
        return notices.redirect(request, address, busy=SLOT)
    holder = lib_lock.CATEGORY_MERGE if category_popup.merges(conn, name, new) else lib_lock.CATEGORY_RENAME
    if lock.take_alone(holder) is not None:
        return notices.redirect(request, address, busy="library")
    started = False
    try:
        popup = category_popup.asked(
            conn, config, name, new, offered=offered, tags=tag, folders=folders, add=add, pressed=True
        )
        if not popup.ready or seen != popup.seen:
            return _answer(
                request,
                popup,
                # A merge pressed before the pop-up had answered for this
                # name is shown what it does: nothing changed.
                changed=popup.ready and seen != popup.seen and (not popup.merges or seen_for == new),
                show=page.show,
                sort=page.sort,
                back=address,
                user=session,
            )
        if popup.merges:
            change = _a_merge(config, popup, session["user_id"])
        else:
            change = _a_rename(config, popup)
        started = _start(config, change, holder, jobs, thumbnail_jobs, category_jobs, lock)
        if not started:
            # No room where the databases live, or a restart on its way.
            return notices.redirect(request, address, busy=SLOT)
    finally:
        if not started:
            lock.release(holder)
    activity.changed(request)
    return RedirectResponse(address, status_code=303)


@dataclass(frozen=True)
class _Change:
    """What the slot's job does, and what it says while it does."""

    action: str
    payload: CategoryRename | CategoryMerge
    #: Said when Stop was pressed before it began.
    stopped: str
    work: Callable[[sqlite3.Connection, threading.Event, Callable[[int, int], None]], Renamed | Merged]


def _a_rename(config: Config, popup: Popup) -> _Change:
    found, new = popup.found, popup.new
    assert found is not None and new is not None, "a pop-up that is ready has both"
    return _Change(
        activity.CATEGORY_RENAME_ACTION,
        CategoryRename(found.category, new, adds=bool(popup.to_add)),
        f"Stopped before “{found.category}” was renamed.",
        lambda conn, cancel, progress: rename_category.rename(
            conn, config, found, new, add=popup.to_add, cancel=cancel, on_progress=progress
        ),
    )


def _a_merge(config: Config, popup: Popup, user_id: int) -> _Change:
    plan = popup.plan
    assert plan is not None, "a pop-up that is ready has one"
    tags = {row.name for row in popup.rows if row.ticked}
    return _Change(
        activity.CATEGORY_MERGE_ACTION,
        CategoryMerge(plan.moving, plan.target),
        "Stopped before a pack moved.",
        lambda conn, cancel, progress: merge_categories.merge(
            conn,
            config,
            plan,
            tags=tags,
            add=popup.to_add,
            user_id=user_id,
            cancel=cancel,
            on_progress=progress,
        ),
    )


def _start(
    config: Config,
    change: _Change,
    holder: str,
    jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    category_jobs: PipelineJobRunner,
    lock: LibraryLock,
) -> bool:
    """The change as its slot's job, which gives the libraries back."""

    def progress(done: int, total: int) -> None:
        category_jobs.update_progress(ProgressSnapshot(log_lines=(), total=total, completed=done))

    def work(cancel: threading.Event) -> str:
        try:
            if not thumbnail_jobs.gate.close(holder, cancel):
                return change.stopped
            try:
                own = library_db.connect(config.database_path)
                try:
                    result = change.work(own, cancel, progress)
                    category_jobs.attach_payload(replace(change.payload, result=result))
                    categories_changed(config, jobs, own, result.names)
                finally:
                    own.close()
            finally:
                thumbnail_jobs.gate.open()
        finally:
            lock.release(holder)
        if result.added.libraries:
            try:
                result = replace(result, added=_drawn(config, thumbnail_jobs, result.added))
                category_jobs.attach_payload(replace(change.payload, result=result))
            except Exception:  # noqa: BLE001 - what was asked is done, and the next pass draws them
                logger.exception("could not hand the new packs to the thumbnails")
        return "\n".join(result.lines())

    return category_jobs.start(change.action, work, payload=change.payload)


def _drawn(config: Config, thumbnail_jobs: PipelineJobRunner, added: Added) -> Added:
    """The models of the folders that became packs, handed to the
    thumbnails as a run's are, with what was said of it by library."""
    conn = library_db.connect(config.database_path)
    try:
        libraries = []
        for one in added.libraries:
            packs = [pack_id for pack_id, _name in one.packs]
            drawing = hand_packs_to_thumbnails(conn, config, thumbnail_jobs, one.folder_id, packs)
            libraries.append(replace(one, drawing=drawing))
    finally:
        conn.close()
    return replace(added, libraries=tuple(libraries))
