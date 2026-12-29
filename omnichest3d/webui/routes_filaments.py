"""The Filaments page (architecture.md, "The Filaments page").

Every account's, as Prints is: one inventory for the installation,
prices included, which nobody edits here. It reads Spoolman each time it
is opened, and on Refresh, never by itself, through the heartbeat's
`read` (webui/spoolman_watch.py), which keeps the answer as the copy and
gives the copy when Spoolman does not answer. webui/filament_list.py
says what the records mean.

With no address set, an admin's page says what Spoolman is and where its
address goes; the menu item is an admin's alone then, and a plain user
who types the address is told an admin connects one.

**The search box** is `q` (webui/filament_search.py): with none in the
address it holds `state:!empty`, and an empty one is a search for
everything. Typed into, it asks for the page again and puts its answer's
list, counts and controls in place, the box itself left as it is. **The
controls** write the box (`search_query.with_filter`): each sends its
own value, which is folded into `q`, and the page answers with a
redirect to the address that holds it, as the pack list's Category does.
Every address the page writes, Refresh's, Reset's and the headings',
keeps the search and the order.

**Two views**, the List and By color family, each account's choice, kept
in `users.filament_view` as the pack list's layout is in
`users.pack_view`: the View chips are the only links that name one, and
the page answers them with a redirect to the address without it, so a
view is never a place in the address or in history.

**Export** (`/filaments/export`, webui/filament_export.py) reads
Spoolman as the page does and writes the spools its search and order
show, in its view's order, as a CSV download. The link sends the
browser's time zone (`tz`) when it is clicked, for the days the file
writes and the one in its name.

**The line about Spoolman** asks for itself every 30 s, the heartbeat's
pace, so it changes while the list stays as it was read: *Spoolman
stopped answering at 14:02.* once the heartbeat counts it as not
answering, then *Spoolman answers again.* with a Refresh link. Its
address carries what the page last said (`said`) and when the list was
read (`read`); while the heartbeat has missed once and not yet twice it
answers 204, which keeps what is shown. A page whose own read failed
while the heartbeat counts Spoolman as answering says why (`said` is
`problem`), and its line keeps that until Refresh unless the heartbeat
counts Spoolman as not answering: a health check that answers says
nothing of a list that does not, as when Spoolman's database is locked.
The top bar's warning is the heartbeat's alone.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from omnichest3d import library_db, settings, spoolman
from omnichest3d.webui import colour_matches, filament_export, filament_list, filament_search
from omnichest3d.webui.deps import get_db, require_user
from omnichest3d.webui.downloads import content_disposition
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.search_query import with_filter
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: The line's pace: the heartbeat's own.
LINE_EVERY = "30s"
#: What the page's line last said: the heartbeat's *stopped answering*,
#: its *answers again*, or why the page's own read failed while the
#: heartbeat counted Spoolman as answering.
DOWN = "down"
BACK = "back"
PROBLEM = "problem"


#: The controls, by the parameter each sends.
CONTROLS = ("material", "color", "brand", "state", "dry")
#: The View chips, in the page's order.
VIEW_CHIPS = (("list", "List"), ("colour", "By color family"))


def _search(q: str | None) -> dict[str, str]:
    """`q` for an address: none for the box as it opens, so an empty one
    stays in the address as a search for everything."""
    return {} if q is None or q == filament_search.DEFAULT else {"q": q}


def _page_url(sort: str, q: str | None = None, view: str = "") -> str:
    """The page as it is looked at: what Refresh reads again. A View
    chip's names its view too."""
    query = (
        _search(q)
        | ({"sort": sort} if sort and sort != filament_list.DEFAULT_SORT else {})
        | ({"view": view} if view else {})
    )
    return "/filaments" + (f"?{urlencode(query)}" if query else "")


def _export_url(sort: str, q: str | None = None) -> str:
    """Export of the page as it is looked at."""
    return _page_url(sort, q).replace("/filaments", "/filaments/export", 1)


def _line_url(said: str, read: str, sort: str, q: str | None = None) -> str:
    query = {key: value for key, value in (("said", said), ("read", read), ("sort", sort)) if value}
    return "/filaments/line" + (f"?{urlencode(query | _search(q))}" if query or _search(q) else "")


def problem_said(exc: spoolman.SpoolmanError | None) -> str:
    """Why this read has no answer, in the page's words."""
    if exc is None or isinstance(exc, spoolman.SpoolmanUnreachable):
        return "Spoolman does not answer."
    if exc.redirect:
        return "Spoolman's address sends the tool to another one."
    if exc.status in (401, 403):
        return "Spoolman asks for a login, which the tool cannot give."
    if exc.status is None or exc.status == 404:
        return "Something answers at Spoolman's address, but not as Spoolman does."
    return f"Spoolman answered with an error (HTTP {exc.status})."


def _iso(moment: datetime | None) -> str:
    return moment.isoformat(timespec="seconds") if moment else ""


def _moment_or_nothing(text: str) -> str:
    """A moment the page's own address carries back, or "" for anything
    that is not one."""
    try:
        return _iso(datetime.fromisoformat(text)) if text else ""
    except ValueError:
        return ""


def _line(request: Request, *, said: str, read: str, sort: str, q: str | None, stopped: str = "", problem: str = ""):
    return render(
        request,
        "partials/filament_spoolman_line.html",
        {
            "said": said,
            "read": read,
            "stopped": stopped,
            "problem": problem,
            "line_url": _line_url(said, read, sort, q),
            "refresh_url": _page_url(sort, q),
        },
    )


@router.get("/filaments")
def filaments(
    request: Request,
    sort: str = "",
    q: str | None = None,
    material: str | None = None,
    color: str | None = None,
    brand: str | None = None,
    state: str | None = None,
    dry: str | None = None,
    view: str | None = None,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    watch = request.app.state.spoolman_watch
    address = watch.address
    context: dict = {"user": session, "address": address}
    q = q and filament_search.american(q)
    if not address:
        return render(request, "filaments.html", context)

    # A View chip's choice is kept on the account, one that is neither
    # view ignored, as a stale bookmark's would be.
    stored_view = session["filament_view"] or library_db.FILAMENT_VIEWS[0]
    if view in library_db.FILAMENT_VIEWS and view != stored_view:
        library_db.set_filament_view(conn, session["user_id"], view)
    # A control's choice, folded into the box: "" for All.
    chosen = dict(zip(CONTROLS, (material, color, brand, state, dry), strict=True))
    if view is not None or any(value is not None for value in chosen.values()):
        box = filament_search.DEFAULT if q is None else q
        for key, value in chosen.items():
            if value is not None:
                box = with_filter(box, key, value or None)
        return RedirectResponse(_page_url(sort, box), status_code=303)

    box = filament_search.DEFAULT if q is None else q
    query = filament_search.parse(box)
    reading = watch.read(address, spoolman.read_inventory)
    stopped = watch.stopped_at(address)
    kept = reading.kept
    listing = filament_list.build(kept.value, sort=sort, query=query) if kept is not None else None
    # The order asked for is kept while there is no list to judge it by.
    sort = listing.sort if listing is not None else sort
    read = _iso(kept.read_at) if kept is not None else ""
    said = "" if reading.fresh else DOWN if stopped else PROBLEM
    context |= {
        "listing": listing,
        "q": box,
        "query": query,
        "sort": sort,
        "default_sort": filament_list.DEFAULT_SORT,
        "all_but_empty": filament_list.ALL_BUT_EMPTY,
        "fresh": reading.fresh,
        "read": read,
        "said": said,
        "stopped": _iso(stopped),
        "problem": "" if stopped else problem_said(reading.problem),
        "line_url": _line_url(said, read, sort, q),
        "refresh_url": _page_url(sort, q),
        "reset_url": _page_url(sort),
        "export_url": _export_url(sort, q),
        "sort_url": lambda key: _page_url(f"-{key}" if listing is not None and listing.sort == key else key, q),
        "view": stored_view,
        "view_chips": VIEW_CHIPS,
        "view_url": lambda name: _page_url(sort, q, name),
    }
    return render(request, "filaments.html", context)


@router.get("/filaments/export")
def filaments_export(
    request: Request,
    sort: str = "",
    q: str | None = None,
    tz: str = "",
    session=Depends(require_user),
):
    """The spools the page shows, as a CSV file: read as the page reads,
    the copy while Spoolman does not answer. With nothing to write from,
    the page, which says why."""
    watch = request.app.state.spoolman_watch
    address = watch.address
    kept = watch.read(address, spoolman.read_inventory).kept if address else None
    if kept is None:
        return RedirectResponse(_page_url(sort, q), status_code=303)
    query = filament_search.parse(filament_search.DEFAULT if q is None else q)
    listing = filament_list.build(kept.value, sort=sort, query=query)
    if (session["filament_view"] or library_db.FILAMENT_VIEWS[0]) == "colour":
        rows = [row for family in listing.families for row in family.rows]
    else:
        rows = listing.rows
    where = filament_export.zone(tz)
    headings, body = filament_export.table(listing, rows, where)
    return Response(
        filament_export.csv_text(headings, body).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": content_disposition(filament_export.filename(datetime.now(where).date()))},
    )


@router.get("/filaments/near")
def filaments_near(
    request: Request,
    code: str,
    q: str = "",
    read: bool = False,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The filaments nearest to a color, for the 3D view's color box, of
    those whose name and material hold the words typed. Spoolman is read as
    the box opens, as the colors pop-up reads it; with `read`, the box asks
    again for another color or other words, and is answered from the copy."""
    watch = request.app.state.spoolman_watch
    address = watch.address
    if not address:
        return _near([], 0, said="No Spoolman is connected, so there are no filaments to pick from.")
    said, kept = "", watch.kept(address) if read else None
    if kept is None:
        reading = watch.read(address, spoolman.read_inventory)
        kept = reading.kept
        if not reading.fresh:
            said = problem_said(reading.problem)
    if kept is None:
        return _near([], 0, said=said)
    materials = colour_matches.Materials(settings.saved_or_default(conn, settings.MATERIALS_ALIKE))
    try:
        found, count = colour_matches.nearest(kept.value, materials, code, q)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _near(found, count, said=f"{said} The filaments are from its last answer." if said else "")


def _near(found: list, count: int, *, said: str) -> JSONResponse:
    return JSONResponse(
        {
            "said": said,
            "count": count,
            "filaments": [
                {
                    "id": filament.id,
                    "name": filament.name,
                    "material": filament.material,
                    "codes": [f"#{colour.rgb}" for colour in filament.colours],
                    "opacity": filament.opacity,
                    "empty": not filament.in_stock,
                }
                for filament in found
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/filaments/line")
def filaments_line(
    request: Request,
    said: str = "",
    read: str = "",
    sort: str = "",
    q: str | None = None,
    session=Depends(require_user),
):
    """The line about Spoolman, for the page that asks: what the heartbeat
    knows now, set against what the page last said."""
    watch = request.app.state.spoolman_watch
    address = watch.address
    said = said if said in (DOWN, BACK, PROBLEM) else ""
    read = _moment_or_nothing(read)
    if not address:
        return _line(request, said="", read=read, sort=sort, q=q)
    stopped = watch.stopped_at(address)
    if stopped is not None:
        return _line(request, said=DOWN, read=read, sort=sort, q=q, stopped=_iso(stopped))
    if said == PROBLEM:
        # The page's own read failed while the heartbeat counted Spoolman
        # as answering: the heartbeat's answer says nothing of it, so what
        # the page says stands until Refresh.
        return Response(status_code=204)
    if watch.last_answered(address):
        return _line(request, said=BACK if said else "", read=read, sort=sort, q=q)
    # One miss and not yet two: what the page says stands.
    return Response(status_code=204)
