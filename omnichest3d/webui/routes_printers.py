"""The Printers page, its cards, and each printer's own page (architecture.md,
"The Printers page"). Open to every signed-in account; what only an admin may
do to a printer is in webui/routes_admin_printers.py, and drawn on these pages
for an admin alone.

NOTHING HERE IS STORED. A poll reads the printers and renders what they
said. Not even `last_seen_at`: that is a fact the reading of a history
records, and a poll every five seconds writing it would be a database write
per printer per open tab for a timestamp nobody asked for. The durable
record is `print_runs`, which webui/printer_history.py has read when a poll
sees a printer come on or finish a print. The printer's own page then draws
its prints again: its panel's poll names the prints the page shows, and the
answer says when there are others.

ONE REQUEST DRAWS EVERY CARD. A page of a hundred printers asking once a
card would be a hundred requests every five seconds, so `/printers/cards`
answers for them all, and webui/printer_glance.py asks the printers behind
it: together, each at most once in five seconds however many pages and
helpers look, and once a minute when it is off. One that is off never
holds up the page or the card beside it. The page itself waits for none of
them: it is drawn with what is known, and the cards follow.

THE ADDRESS HOLDS WHAT IS LOOKED AT, THE ACCOUNT HOW. `q` and `sort` are the
search and the order. Cards or the List, what the printers are grouped by, and
whether a print's time is what is left or when it ends are the account's, kept
in `users`. webui/printer_list.py finds, groups and sorts them.

THE FILE ON THE BED is resolved by execution/print_runs.match_print_job,
the join its history is linked by, so these pages and the prints cannot
disagree about what a file is. Its packs are shown through get_visible_pack: a
viewer is never told the name of a pack an admin has hidden. Only the (i)
and the printer's own page link it: a card has no room for it, and the
List writes its name alone.
"""

from __future__ import annotations

import sqlite3
import zlib
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import library_db, print_folders
from omnichest3d.config import Config
from omnichest3d.execution.print_runs import describe_outcome, index_print_jobs, match_print_job
from omnichest3d.report.render import format_duration_coarse
from omnichest3d.webui import notices, printer_list, printer_search, printer_view, routes_open
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_printer_glance,
    get_printer_histories,
    page_number,
    require_user,
    sees_hidden,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.printer_glance import ACTIVE_STATES, CARDS_WAIT, Look, PrinterGlance, why_not_monitored
from omnichest3d.webui.printer_history import PrinterHistories
from omnichest3d.webui.search_query import with_filter
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: How many of a printer's prints its (i) shows.
LAST_PRINTS = 5

#: How many a printer's own page draws at a time; the rest come as it is
#: scrolled.
PRINTS_PAGE_SIZE = 100

#: The most of those chunks drawn at once, when the prints are drawn again
#: under somebody who has scrolled down them.
CHUNKS_AT_ONCE = 50

#: The next poll of one printer's own panel. Backed off whenever a poll
#: got nothing usable - switched off, or answering wrongly (a key it now
#: wants): both last, and neither is worth a request every five seconds.
POLL_NORMAL = "5s"
POLL_BACKED_OFF = "60s"


# --- the page and its cards ---------------------------------------------


#: The filters, by the parameter each sends, which is its key in the
#: box.
FILTERS = ("area", "rack", "purpose", "brand", "model", "technology", "size")


@dataclass(frozen=True)
class Drawn:
    """How the page is drawn: the search and the order, which its address
    holds, and what the account keeps, which it does not."""

    q: str
    sort: str
    view: str
    grouping: str
    time: str

    def address(self, path: str = "/printers", **more: str) -> str:
        query = {"q": self.q} if self.q else {}
        if self.sort != printer_list.DEFAULT_SORT:
            query["sort"] = self.sort
        query |= more
        return path + (f"?{urlencode(query)}" if query else "")

    def cards_address(self) -> str:
        """What the cards' poll asks for: the page as this tab drew it,
        whatever another tab of the account chose since."""
        return self.address("/printers/cards", view=self.view, group=self.grouping, time=self.time)

    def searching(self, key: str, value: str | None) -> str:
        """The page with `key` set to `value` in the box, or taken out."""
        return replace(self, q=with_filter(self.q, key, value)).address()

    def sorted_by(self, key: str) -> str:
        """A heading's link: by its column, or the other way round."""
        return replace(self, sort=f"-{key}" if self.sort == key else key).address()


def _drawn(session, q: str, sort: str, *, view: str = "", grouping: str = "", time: str = "") -> Drawn:
    """`view`, `grouping` and `time` as given, where the page knows them,
    else as the account keeps them."""

    def chosen(given: str, kept: str | None, known, otherwise: str) -> str:
        return given if given in known else kept if kept in known else otherwise

    return Drawn(
        q=q,
        sort=printer_list.known_sort(sort),
        view=chosen(view, session["printer_view"], library_db.PRINTER_VIEWS, library_db.PRINTER_VIEWS[0]),
        grouping=chosen(grouping, session["printer_group"], printer_list.GROUPINGS, printer_list.BY_PLACE),
        time=chosen(time, session["printer_time"], library_db.PRINTER_TIMES, library_db.PRINTER_TIMES[0]),
    )


def _listed(conn: sqlite3.Connection, glance: PrinterGlance, drawn: Drawn, *, wait: float) -> dict:
    """The printers as `drawn` asks for them, for the page and for its
    cards' poll."""
    printers = library_db.list_printers(conn)
    glance.forget_all_but(printers)
    in_use = [p for p in printers if p["status"] == library_db.IN_USE]
    query = printer_search.parse(drawn.q)
    # Which printers a search by state finds is not known until they have
    # answered, so its page waits for them as the poll does.
    looks = glance.looks(in_use, wait=CARDS_WAIT if query.asks_state else wait)
    cards = [printer_view.card(p, looks.get(p["id"]), glance.finish) for p in in_use]
    retired = [printer_view.card(p, None, glance.finish) for p in printers if p["status"] == library_db.RETIRED]
    return {
        "drawn": drawn,
        "query": query,
        "listing": printer_list.build(cards, query, sort=drawn.sort, grouping=drawn.grouping),
        "groupings": printer_list.GROUPINGS,
        "in_use": [p["id"] for p in in_use],
        "reset_url": replace(drawn, q="").address(),
        # With no printer to ask there is nothing to ask again.
        "live": bool(looks),
        "any_retired": bool(retired),
        "retired": sorted(
            (card for card in retired if query.keeps(card)), key=lambda card: printer_view.by_name(card.printer)
        ),
    }


def _said(request: Request, conn: sqlite3.Connection) -> dict:
    """What the press that brought the person here said (webui/notices.py),
    once. The notice names a printer by its id; its name is the
    database's."""
    said = notices.taken(request)
    added = library_db.get_printer(conn, int(said["added"])) if said.get("added", "").isdecimal() else None
    several = {key: int(said[key]) if said.get(key, "").isdecimal() else 0 for key in ("changed", "retired_now")}
    return {"added": added, "deleted": said.get("deleted")} | several


def _prints_said(request: Request, conn: sqlite3.Connection) -> dict:
    """The same for a printer's own page: what was done with its prints."""
    said = notices.taken(request)

    def number(key: str) -> int:
        return int(said[key]) if said.get(key, "").isdecimal() else 0

    return {
        "prints_deleted": number("prints_deleted"),
        "prints_assigned": number("prints_assigned"),
        "prints_stayed": number("prints_stayed"),
        "assigned_to": library_db.get_printer(conn, number("to")),
    }


@router.get("/printers")
def printers_page(
    request: Request,
    q: str = "",
    sort: str = "",
    area: str | None = None,
    rack: str | None = None,
    purpose: str | None = None,
    brand: str | None = None,
    model: str | None = None,
    technology: str | None = None,
    size: str | None = None,
    view: str | None = None,
    group: str | None = None,
    time: str | None = None,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    glance: PrinterGlance = Depends(get_printer_glance),
):
    drawn = _drawn(session, q, sort)
    # A choice of how the page is drawn is kept on the account, one the
    # page does not know ignored, and a filter's is folded into the box:
    # either way the page is the address without it, as the Filaments
    # page's is, so a view is never a place in the browser's history.
    if view in library_db.PRINTER_VIEWS:
        library_db.set_printer_view(conn, session["user_id"], view)
    if group in printer_list.GROUPINGS:
        library_db.set_printer_group(conn, session["user_id"], group)
    if time in library_db.PRINTER_TIMES:
        library_db.set_printer_time(conn, session["user_id"], time)
    filters = dict(zip(FILTERS, (area, rack, purpose, brand, model, technology, size), strict=True))
    if any(choice is not None for choice in (view, group, time, *filters.values())):
        box = q
        for key, value in filters.items():
            if value is not None:
                box = with_filter(box, key, value or None)
        return RedirectResponse(replace(drawn, q=box).address(), status_code=303)

    context = _listed(conn, glance, drawn, wait=0) | {"user": session}
    if session["role"] == "admin":
        context |= _said(request, conn)
    return render(request, "printers.html", context)


@router.get("/printers/cards")
def printer_cards(
    request: Request,
    q: str = "",
    sort: str = "",
    view: str = "",
    group: str = "",
    time: str = "",
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    glance: PrinterGlance = Depends(get_printer_glance),
):
    """Every card again, for the page's poll, as the page drew them. What
    it names is not kept on the account."""
    drawn = _drawn(session, q, sort, view=view, grouping=group, time=time)
    return render(
        request, "partials/printer_cards.html", _listed(conn, glance, drawn, wait=CARDS_WAIT) | {"user": session}
    )


# --- one printer --------------------------------------------------------


def printer_or_404(conn: sqlite3.Connection, printer_id: int) -> sqlite3.Row:
    printer = library_db.get_printer(conn, printer_id)
    if printer is None:
        raise HTTPException(status_code=404, detail="No such printer")
    return printer


def _hidden_prints(conn: sqlite3.Connection, session) -> frozenset[int]:
    """The prints this account is not shown: a hidden pack's, to a viewer."""
    return frozenset() if sees_hidden(session) else library_db.prints_hidden_from_viewers(conn)


def _run_view(run: sqlite3.Row, roots: tuple[Path, ...], hidden: frozenset[int]) -> dict:
    """One run, as its row draws it. The print of a hidden pack reads to a viewer
    as a run without a file: the printer ran it, under the printer's own name."""
    row = dict(run)
    if row["print_job_id"] in hidden:
        row |= {"print_job_id": None, "job_path": None}
    job_path = row["job_path"]
    return {
        "row": row,
        "outcome": describe_outcome(run["status"]),
        "duration": format_duration_coarse(run["print_seconds"]) if run["print_seconds"] else "",
        "name": (job_path or run["remote_path"]).rsplit("/", 1)[-1],
        "folder": _archive_folder(job_path, roots) if job_path else "",
    }


def _archive_folder(job_path: str, roots: tuple[Path, ...]) -> str:
    """The folder a print's file is in, from the print archive's own on:
    `roots`, print_folders.roots."""
    folder = Path(job_path).parent
    for root in roots:
        if folder.is_relative_to(root):
            inside = folder.relative_to(root)
            return "" if inside == Path(".") else str(inside)
    return str(folder)


def _live(conn: sqlite3.Connection, printer: sqlite3.Row, look: Look | None, glance: PrinterGlance, session) -> dict:
    """One look at one printer, as its panel and its (i) draw it."""
    reading = look.reading if look else None
    context: dict = {"p": printer, "user": session, "state": printer_view.state_of(printer, reading)}
    context["why_not"] = why_not_monitored(printer)
    if context["why_not"]:
        return context
    status = reading.status if reading else None
    context |= {"poll": POLL_NORMAL if reading is None or status else POLL_BACKED_OFF, "reading": reading}
    if status is None or status.klippy_state != "ready":
        return context
    context |= {"status": status, "active": status.state in ACTIVE_STATES}
    if status.print_seconds:
        context["elapsed"] = format_duration_coarse(status.print_seconds)
    if look.seconds_left is not None:
        context["left"] = printer_view.left_words(look.seconds_left)
        context["eta"] = glance.finish(look.seconds_left).isoformat()
    if status.filename:
        name = status.filename.rsplit("/", 1)[-1]
        context["file_name"] = name
        match = match_print_job(status.filename, index_print_jobs(library_db.list_fdm_print_jobs_named(conn, name)))
        if match.print_job_id is not None and match.print_job_id not in _hidden_prints(conn, session):
            context["job_id"] = match.print_job_id
            context["packs"] = _visible_packs(conn, match.print_job_id, session)
    return context


def _visible_packs(conn: sqlite3.Connection, print_job_id: int, session) -> list[sqlite3.Row]:
    """The packs on that plate this account may see, once each."""
    seen: dict[int, sqlite3.Row] = {}
    for row in library_db.list_print_job_objects(conn, print_job_id):
        if row["pack_id"] is None or row["pack_id"] in seen:
            continue
        pack = library_db.get_visible_pack(conn, row["pack_id"], include_hidden=sees_hidden(session))
        if pack is not None:
            seen[row["pack_id"]] = pack
    return list(seen.values())


@router.get("/printers/{printer_id:int}/status")
def printer_status(
    printer_id: int,
    request: Request,
    prints: str = "",
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    glance: PrinterGlance = Depends(get_printer_glance),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    """What a printer is doing, for the panel on its page; a whole page
    without htmx, which is the no-JS path - a panel that cannot poll can
    still be looked at. `prints` is the mark of the prints the page shows:
    when there are others, the page draws them (`printer-prints`)."""
    printer = printer_or_404(conn, printer_id)
    context = _live(conn, printer, glance.look(printer), glance, session)
    if not request.headers.get("hx-request"):
        return render(request, "printer_status_page.html", context)
    if prints:
        by_status = library_db.printer_runs_by_status(conn, printer_id)
        context["prints_mark"] = _prints_mark(by_status, _history_trouble(printer, histories, session))
    response = render(request, "partials/printer_panel.html", context)
    if prints and prints != context["prints_mark"]:
        response.headers["HX-Trigger"] = "printer-prints"
    return response


@router.get("/printers/{printer_id:int}/about")
def printer_about(
    printer_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    glance: PrinterGlance = Depends(get_printer_glance),
):
    """What a card's (i) shows: everything, and the last prints. Fetched
    when the pointer rests on it, so a page of a hundred cards carries none
    of a hundred; asked again while it is open."""
    printer = printer_or_404(conn, printer_id)
    if not (request.headers.get("hx-request")):
        return RedirectResponse(f"/printers/{printer_id}", status_code=303)
    context = _live(conn, printer, glance.look(printer), glance, session)
    runs = library_db.list_printer_runs(conn, library_db.PickedRuns(printer_id), LAST_PRINTS)
    roots, hidden = print_folders.roots(config, conn), _hidden_prints(conn, session)
    return render(
        request,
        "partials/printer_about.html",
        context | {"facts": printer_view.facts(printer), "runs": [_run_view(run, roots, hidden) for run in runs]},
    )


def printer_page_context(
    request: Request,
    conn: sqlite3.Connection,
    config: Config,
    session,
    printer: sqlite3.Row,
    *,
    outcome: str = "",
    page: int = 1,
    edit: bool = False,
    error: str | None = None,
) -> dict:
    """Everything printer_detail.html reads, for the page and for an
    admin's field refused without JavaScript."""
    histories = get_printer_histories(request)
    context = _prints_context(conn, config, histories, session, printer, outcome=outcome, page=page) | {
        "why_not": why_not_monitored(printer),
        "facts": printer_view.facts(printer),
        "edit": edit and session["role"] == "admin" and printer["status"] == library_db.IN_USE,
        "error": error,
    }
    if context["edit"]:
        context["suggested"] = library_db.printer_texts_used(conn)
        context["technologies"] = printer_view.technologies(conn, printer["printer_type"])
    return context


def _history_trouble(printer: sqlite3.Row, histories: PrinterHistories, session) -> str:
    """Why a printer's new prints are not read, for an admin, or ""."""
    if session["role"] != "admin" or printer["status"] != library_db.IN_USE or not printer["moonraker_url"]:
        return ""
    if not printer["monitoring_enabled"]:
        return "Live status is off, so its new prints are not read."
    trouble = histories.trouble(printer["id"], printer["moonraker_url"], printer["moonraker_key"])
    return f"Its print history could not be read: {trouble}. Asked again every ten minutes." if trouble else ""


def _prints_mark(by_status: dict[str, int], trouble: str) -> str:
    """What a printer's prints are known by: another mark is another print,
    one that ended, or other trouble with them."""
    return f"{zlib.crc32(repr((sorted(by_status.items()), trouble)).encode()):08x}"


def _prints_context(
    conn: sqlite3.Connection,
    config: Config,
    histories: PrinterHistories,
    session,
    printer: sqlite3.Row,
    *,
    outcome: str,
    page: int = 1,
    chunks: int = 1,
) -> dict:
    """Everything partials/printer_prints.html reads."""
    by_status = library_db.printer_runs_by_status(conn, printer["id"])
    if outcome not in by_status:
        outcome = ""
    trouble = _history_trouble(printer, histories, session)
    listed = by_status[outcome] if outcome else sum(by_status.values())
    return _rows_context(conn, config, session, printer, outcome=outcome, page=page, chunks=chunks) | {
        "p": printer,
        "retired": printer["status"] == library_db.RETIRED,
        "outcome": outcome,
        "all_of_them": ("" if listed == 1 else "all ") + printer_view.prints(listed, outcome),
        "outcomes": [(status, describe_outcome(status), n) for status, n in by_status.items()],
        "total_runs": sum(by_status.values()),
        "history_trouble": trouble,
        "prints_mark": _prints_mark(by_status, trouble),
    }


def _rows_context(
    conn: sqlite3.Connection,
    config: Config,
    session,
    printer: sqlite3.Row,
    *,
    outcome: str,
    page: int,
    chunks: int = 1,
) -> dict:
    """So many chunks of a printer's prints, and where the next one is. An
    admin ticks a retired printer's, to delete or assign them."""
    page = page_number(page, PRINTS_PAGE_SIZE)
    rows = chunks * PRINTS_PAGE_SIZE
    # One more than fits says whether there is another chunk to ask for.
    picked = library_db.PickedRuns(printer["id"], status=outcome or None)
    runs = library_db.list_printer_runs(conn, picked, rows + 1, offset=(page - 1) * PRINTS_PAGE_SIZE)

    def url(**more) -> str:
        fields = ({"outcome": outcome} if outcome else {}) | {"page": page + chunks} | more
        return f"/printers/{printer['id']}?{urlencode(fields)}"

    more = len(runs) > rows
    roots, hidden = print_folders.roots(config, conn), _hidden_prints(conn, session)
    return {
        "user": session,
        "ticks": session["role"] == "admin" and printer["status"] == library_db.RETIRED,
        # Open folder on each print whose file is in the print archive.
        "paired": routes_open.has_computer(conn, session),
        "runs": [_run_view(run, roots, hidden) for run in runs[:rows]],
        "next_url": url(chunk=1) if more else None,
        "next_page_url": url() if more else None,
    }


@router.get("/printers/{printer_id:int}/prints")
def printer_prints(
    printer_id: int,
    request: Request,
    outcome: str = "",
    shown: int = 0,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    """A printer's prints again, for its page once there are others: as
    many of them as it has `shown`, in whole chunks, so whoever scrolled
    down them stays where they were."""
    printer = printer_or_404(conn, printer_id)
    if not request.headers.get("hx-request"):
        return RedirectResponse(f"/printers/{printer_id}", status_code=303)
    chunks = min(max(1, -(-shown // PRINTS_PAGE_SIZE)), CHUNKS_AT_ONCE)
    context = _prints_context(conn, config, histories, session, printer, outcome=outcome, chunks=chunks)
    return render(request, "partials/printer_prints.html", context)


@router.get("/printers/{printer_id:int}")
def printer_page(
    printer_id: int,
    request: Request,
    outcome: str = "",
    page: int = 1,
    chunk: int = 0,
    edit: int = 0,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """One printer: what it is doing, what is known of it, and all it
    printed. `chunk` asks for the next rows of the prints alone, as the
    Prints page's does. The page waits for no printer: its panel loads by
    itself."""
    printer = printer_or_404(conn, printer_id)
    if chunk:
        rows = _rows_context(conn, config, session, printer, outcome=outcome, page=page)
        return render(request, "partials/printer_print_rows.html", rows)
    context = printer_page_context(
        request, conn, config, session, printer, outcome=outcome, page=page, edit=bool(edit)
    )
    if session["role"] == "admin":
        context |= _prints_said(request, conn)
    return render(request, "printer_detail.html", context)
