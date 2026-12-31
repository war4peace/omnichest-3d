"""The progress control: what is running, for every page's top bar, and
the admin's panel of it.

Its own module because the bar is every account's - a viewer's draws the
plain words - while the panel, with its Stop, Pause and Resume, is an
admin's. Both are drawn from one snapshot (webui/activity.py), which
reads the job slots in memory; the panel alone reads the libraries'
paused tasks afresh, a row per library.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response

from omnichest3d import library_db
from omnichest3d.webui import activity, notices, tool_warnings
from omnichest3d.webui.admin_common import _busy_notice
from omnichest3d.webui.deps import (
    get_db,
    get_job_slots,
    get_library_lock,
    get_pack_mover,
    require_admin,
    require_user,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pack_mover import PackMover
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)


@router.get("/activity")
def activity_bar(request: Request, session: sqlite3.Row = Depends(require_user)) -> Response:
    """The bar's control, asked for again by itself: every 3 seconds while
    something runs, every 30 while nothing does, as it says in what it
    returns. Memory only, but for the libraries' glance (LibraryGlance)."""
    return render(
        request,
        "partials/activity_bar.html",
        {"user": session, "activity": activity.snapshot(request.app.state)},
    )


@router.post("/warnings/dismiss")
def dismiss_warning(
    request: Request,
    key: str = Form(...),
    episode: str = Form(""),
    session: sqlite3.Row = Depends(require_admin),
) -> Response:
    """Leave a warning out, for every account and helper, until it happens
    again, and draw the bar again."""
    tool_warnings.of(request.app.state).dismiss(key, episode)
    return activity_bar(request, session)


@router.get("/activity/moved")
def packs_moved(
    since: str = "", session: sqlite3.Row = Depends(require_user), mover: PackMover = Depends(get_pack_mover)
) -> dict:
    """The packs that moves to another library took out of the lists, or
    brought back, since a page was drawn, by their ids alone: `null` where that
    is not known. The page asks when the bar's mark is not its own
    (base.html)."""
    mark, packs = mover.moved.since(since)
    return {"mark": mark, "packs": packs}


@router.post("/activity/dismiss")
def dismiss_finished(
    request: Request,
    job: list[str] = Form(...),
    session: sqlite3.Row = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """Take finished tasks' lines out of the panel, one or all of those it
    drew, and draw the panel again. Each `job` is a slot and when its job
    started, or a move of packs, whose result the database keeps, by its
    number."""
    for one in job:
        slot, _, started_at = one.partition(" ")
        if slot == activity.MOVES and started_at.isdecimal():
            library_db.dismiss_pack_move(conn, int(started_at))
        else:
            activity.dismiss(request.app.state, slot, started_at)
    return RedirectResponse("/activity/panel", status_code=303)


@router.get("/activity/panel")
def activity_panel(
    request: Request,
    session: sqlite3.Row = Depends(require_admin),
    slots: dict[str, PipelineJobRunner] = Depends(get_job_slots),
    lock: LibraryLock = Depends(get_library_lock),
) -> Response:
    """The admin's panel: each task with its numbers and its button, the
    paused tasks with Resume, the last results. The libraries are read
    afresh for it, so a Resume pressed in it is gone from it at once; a
    button refused - its slot taken - says why here (`busy`)."""
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address. Taken from the
    # fetch that follows the press's redirect, since only htmx ever asks
    # for the panel and no page load follows; base.html keeps it through
    # the redraws every 3 seconds.
    said = notices.taken(request, fragment=True)
    busy = said.get("busy", "")
    activity.changed(request)
    response = render(
        request,
        "partials/activity_panel.html",
        {
            "user": session,
            "activity": activity.snapshot(request.app.state),
            "busy_notice": _busy_notice(request.app.state, busy, slots, lock, in_panel=True) if busy else None,
        },
    )
    # The bar is drawn again at once, so a Stop or a Resume shows there
    # too rather than at its next poll.
    response.headers["HX-Trigger"] = "activity-changed"
    return response
