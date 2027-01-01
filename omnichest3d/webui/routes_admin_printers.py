"""What an admin does to a printer: add it, change it, retire it, use it
again, delete it, change or retire several at once, and delete or assign
the prints of a retired one (architecture.md, "The Printers page"). The
pages are webui/routes_printers.py's, which draw these for an admin
alone; there is no Admin page of printers.

Every field saves itself: a route a field, or one for the five plain
texts, and one shared answer, `_field_saved`.

A printer whose print history is being read is not changed until that is
done. The history reads itself, in a second or two
(webui/printer_history.py), so a change waits for it, and is refused only
when it goes on for longer. A retired printer is not read, so *Use again*
waits for nothing.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from omnichest3d import deletions, library_db
from omnichest3d.moonraker import normalize_url as normalize_moonraker_url
from omnichest3d.webui import notices, printer_view
from omnichest3d.webui.deps import get_config, get_db, get_printer_histories, require_admin
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.printer_history import WAIT, PrinterHistories
from omnichest3d.webui.routes_printers import printer_or_404, printer_page_context
from omnichest3d.webui.templating import render

# Every route below declares Depends(require_admin) itself: the guard is
# on the route, so webui/route_audit.py sees it where it looks for it.
router = APIRouter(route_class=FormRoute)

logger = logging.getLogger(__name__)

#: How many of the models marked as printed on a printer its Delete…
#: pop-up lists.
MODELS_LISTED = 50

#: And how many of the prints to be deleted or assigned theirs do.
PRINTS_LISTED = 60


# --- what a box may say -------------------------------------------------


def _one_line(text: str) -> str:
    """A name or a place as it is kept: no spaces around it, one between
    its words, so "Hall  A" and "Hall A" are one area."""
    return " ".join(text.split())


def _size(text: str) -> tuple[float | None, str | None]:
    """An axis in mm and what is wrong with it. Empty is an axis nobody
    has measured, which is a real state; the three are independent."""
    if not text.strip():
        return None, None
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        return None, "That is not a number."
    if value < 0:
        return None, "A size cannot be negative."
    return value, None


def _address(text: str) -> tuple[str | None, str | None]:
    """A Moonraker address as it is kept, and what is wrong with it. It is
    stored without being tried: an address that answers nothing right now
    is inconvenient, not wrong, since printers are off more than they are
    on. Only an address that cannot be one is refused."""
    if not text.strip():
        return None, None
    try:
        return normalize_moonraker_url(text), None
    except ValueError as e:
        wrong = str(e)
        return None, f"{wrong[:1].upper()}{wrong[1:]}."


def _taken(name: str) -> str:
    return f"There is already a printer called {name}."


#: What a printer's plain texts are called beside their boxes.
PRINTER_LABELS = {"area": "Area or room", "rack": "Rack", "brand": "Brand", "model": "Model", "purpose": "Purpose"}

NAME_REQUIRED = "A printer needs a name."
RACK_REQUIRED = "A printer is always in a rack. The first is 1."
UNKNOWN_TECHNOLOGY = "That is not one of the technologies."
NOT_TICKED = "That technology is not offered. Check it on Admin → Settings first."


def _technology_refused(conn: sqlite3.Connection, printer_type: str, keeping: str | None = None) -> str | None:
    """Why a printer cannot be given this technology, or None: it must be
    one Admin → Settings ticks, or the one the printer already has."""
    if printer_type in dict(printer_view.technologies(conn, keeping)):
        return None
    return NOT_TICKED if printer_type in library_db.PRINTER_TYPES else UNKNOWN_TECHNOLOGY


# --- adding one ---------------------------------------------------------

#: The boxes of the Add printer… pop-up as they open.
_NEW = {
    "name": "",
    # None chosen, so the box shows the first one offered.
    "printer_type": "",
    "area": "",
    "rack": library_db.FIRST_RACK,
    "brand": "",
    "model": "",
    "purpose": "",
    "volume_x_mm": "",
    "volume_y_mm": "",
    "volume_z_mm": "",
    "moonraker_url": "",
}


def _add_popup(
    request: Request,
    conn: sqlite3.Connection,
    session,
    typed: dict[str, str],
    errors: dict[str, str] | None = None,
    *,
    key_again: bool = False,
):
    popup = bool(request.headers.get("hx-request"))
    return render(
        request,
        "partials/printer_add.html" if popup else "printer_popup.html",
        {
            "popup": "partials/printer_add.html",
            "title": "Add a printer",
            "typed": typed,
            "errors": errors or {},
            "key_again": key_again,
            "suggested": library_db.printer_texts_used(conn),
            "technologies": printer_view.technologies(conn),
            "user": session,
        },
        # 200 in the pop-up, whose script takes only a good answer for one
        # to draw; a page that was refused says so.
        status_code=400 if errors and not popup else 200,
    )


@router.get("/printers/add")
def add_printer_popup(
    request: Request, session=Depends(require_admin), conn: sqlite3.Connection = Depends(get_db)
):
    return _add_popup(request, conn, session, _NEW)


@router.post("/printers/add")
def add_printer(
    request: Request,
    name: str = Form(""),
    printer_type: str = Form(""),
    area: str = Form(""),
    rack: str = Form(""),
    brand: str = Form(""),
    model: str = Form(""),
    purpose: str = Form(""),
    volume_x_mm: str = Form(""),
    volume_y_mm: str = Form(""),
    volume_z_mm: str = Form(""),
    moonraker_url: str = Form(""),
    moonraker_key: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Only the name and the rack are asked for. What is wrong is said
    beside its box, all of it at once, and what was typed stays - but for
    the key, which is never written into a page."""
    typed = {
        "name": _one_line(name),
        "printer_type": printer_type,
        "area": _one_line(area),
        "rack": _one_line(rack),
        "brand": _one_line(brand),
        "model": _one_line(model),
        "purpose": _one_line(purpose),
        "volume_x_mm": volume_x_mm.strip(),
        "volume_y_mm": volume_y_mm.strip(),
        "volume_z_mm": volume_z_mm.strip(),
        "moonraker_url": moonraker_url.strip(),
    }
    errors: dict[str, str] = {}
    if not typed["name"]:
        errors["name"] = NAME_REQUIRED
    refused = _technology_refused(conn, printer_type)
    if refused:
        errors["printer_type"] = refused
    if not typed["rack"]:
        errors["rack"] = RACK_REQUIRED
    sizes: dict[str, float | None] = {}
    for box in ("volume_x_mm", "volume_y_mm", "volume_z_mm"):
        sizes[box], wrong = _size(typed[box])
        if wrong:
            errors["size"] = wrong
    address, wrong = _address(moonraker_url)
    if wrong:
        errors["moonraker_url"] = wrong
    printer_id = None
    if not errors:
        try:
            printer_id = library_db.add_printer(
                conn,
                typed["name"],
                printer_type,
                area=typed["area"] or None,
                rack=typed["rack"],
                brand=typed["brand"] or None,
                model=typed["model"] or None,
                purpose=typed["purpose"] or None,
                moonraker_url=address,
                moonraker_key=moonraker_key.strip() or None,
                **sizes,
            )
        except sqlite3.IntegrityError:
            errors["name"] = _taken(typed["name"])
    if printer_id is None:
        return _add_popup(request, conn, session, typed, errors, key_again=bool(moonraker_key.strip()))
    return notices.redirect(request, "/printers", added=str(printer_id))


# --- changing one -------------------------------------------------------


def _field_saved(
    request: Request,
    conn: sqlite3.Connection,
    session,
    printer_id: int,
    field: str,
    *,
    error: str | None = None,
    typed: str | None = None,
    asks_again: bool = False,
):
    """What one field answers with - routes_library._saved's shape.

    With htmx, that field's own cell and nothing else. Without it, the
    redirect a form has always produced; or, when the value was refused,
    the whole page with the reason, since there is no cell to put it in.
    `typed` keeps a refused value in its box, so the person corrects it
    rather than retyping it. `asks_again` has the printer's live panel ask
    at once: what was saved is how the printer is reached."""
    printer = printer_or_404(conn, printer_id)
    if request.headers.get("hx-request"):
        response = render(
            request,
            "partials/printer_field.html",
            {
                "p": printer,
                "field": field,
                "technologies": printer_view.technologies(conn, printer["printer_type"]),
                "field_error": error,
                "typed": typed,
                "renamed": field == "name" and not error,
                "user": session,
            },
        )
        if asks_again and not error:
            response.headers["HX-Trigger"] = "printer-changed"
        return response
    if error:
        context = printer_page_context(
            request, conn, get_config(request), session, printer, edit=True, error=error
        )
        return render(request, "printer_detail.html", context, status_code=400)
    return RedirectResponse(f"/printers/{printer_id}?edit=1", status_code=303)


def _save(
    request: Request,
    conn: sqlite3.Connection,
    session,
    printer_id: int,
    field: str,
    write,
    *,
    error: str | None = None,
    typed: str | None = None,
    asks_again: bool = False,
):
    """Writes one field unless something is wrong with it, or the printer's
    history is still being read. `write` may raise IntegrityError: the
    name's."""
    printer_or_404(conn, printer_id)
    if error is None:
        with get_printer_histories(request).held([printer_id]) as held:
            try:
                if held:
                    write()
                else:
                    error = WAIT
            except sqlite3.IntegrityError:
                error = _taken(typed or "")
    return _field_saved(
        request,
        conn,
        session,
        printer_id,
        field,
        error=error,
        typed=typed if error else None,
        asks_again=asks_again,
    )


@router.post("/printers/{printer_id:int}/name")
def save_printer_name(
    printer_id: int,
    request: Request,
    name: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The one field the database can refuse: a name is one printer's."""
    name = _one_line(name)
    return _save(
        request,
        conn,
        session,
        printer_id,
        "name",
        lambda: library_db.set_printer_name(conn, printer_id, name),
        error=None if name else NAME_REQUIRED,
        typed=name,
    )


@router.post("/printers/{printer_id:int}/type")
def save_printer_type(
    printer_id: int,
    request: Request,
    printer_type: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    printer = printer_or_404(conn, printer_id)
    return _save(
        request,
        conn,
        session,
        printer_id,
        "type",
        lambda: library_db.set_printer_type(conn, printer_id, printer_type),
        error=_technology_refused(conn, printer_type, printer["printer_type"]),
    )


@router.post("/printers/{printer_id:int}/volume-{axis}")
def save_printer_volume(
    printer_id: int,
    axis: str,
    request: Request,
    mm: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    if axis not in ("x", "y", "z"):
        raise HTTPException(status_code=404, detail="No such printer field")
    value, wrong = _size(mm)
    return _save(
        request,
        conn,
        session,
        printer_id,
        f"volume-{axis}",
        lambda: library_db.set_printer_volume(conn, printer_id, axis, value),
        error=wrong,
        typed=mm.strip(),
    )


@router.post("/printers/{printer_id:int}/moonraker-url")
def save_printer_moonraker_url(
    printer_id: int,
    request: Request,
    url: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    address, wrong = _address(url)
    return _save(
        request,
        conn,
        session,
        printer_id,
        "moonraker-url",
        lambda: library_db.set_printer_moonraker_url(conn, printer_id, address),
        error=wrong,
        typed=url,
        asks_again=True,
    )


def save_api_key(request: Request, conn: sqlite3.Connection, printer_id: int, key: str) -> str:
    """A printer's key saved from another page than its own (After the
    restore): "", or why it was not, as `_save` says it."""
    printer_or_404(conn, printer_id)
    with get_printer_histories(request).held([printer_id]) as held:
        if not held:
            return WAIT
        library_db.set_printer_moonraker_key(conn, printer_id, key.strip())
    return ""


@router.post("/printers/{printer_id:int}/moonraker-key")
def save_printer_moonraker_key(
    printer_id: int,
    request: Request,
    key: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Empty clears it. The key is never written back into a page - the
    box says only whether one is set."""
    return _save(
        request,
        conn,
        session,
        printer_id,
        "moonraker-key",
        lambda: library_db.set_printer_moonraker_key(conn, printer_id, key.strip() or None),
        asks_again=True,
    )


@router.post("/printers/{printer_id:int}/monitoring")
def save_printer_monitoring(
    printer_id: int,
    request: Request,
    monitoring: str = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    if monitoring not in ("on", "off"):
        raise HTTPException(status_code=400, detail="Invalid monitoring value")
    return _save(
        request,
        conn,
        session,
        printer_id,
        "monitoring",
        lambda: library_db.set_printer_monitoring(conn, printer_id, monitoring == "on"),
        asks_again=True,
    )


# --- several at once ----------------------------------------------------

#: What a change of several is told that waited in vain.
SEVERAL_WAIT = "The print history of one of them is being read. Try again in a moment."

#: What *Change…* sets on several printers, as its boxes are named.
CHANGED_TOGETHER = ("area", "rack", "purpose", "brand", "model")


def _ticked(conn: sqlite3.Connection, *ids: str) -> list[sqlite3.Row]:
    """The printers in use among `ids`, each a number or several with
    commas between, by name. One that was deleted or retired since it was
    ticked is left out."""
    # Compared as text: what is no number names no printer.
    wanted = {one.strip() for text in ids for one in text.split(",")}
    printers = [
        p for p in library_db.list_printers(conn) if str(p["id"]) in wanted and p["status"] == library_db.IN_USE
    ]
    return sorted(printers, key=printer_view.by_name)


def _several_popup(
    request: Request, session, printers: list[sqlite3.Row], template: str, words: str, back: str, **more
):
    """A pop-up about the ticked printers, each named in it: they may be
    out of sight, found by another search."""
    popup = bool(request.headers.get("hx-request"))
    n = len(printers)
    return render(
        request,
        template if popup else "printer_popup.html",
        {
            "popup": template,
            "title": f"{words} {n:,} printer{'' if n == 1 else 's'}",
            "printers": printers,
            "ids": ",".join(str(p["id"]) for p in printers),
            "back": _back(back),
            "cannot": None if printers else "No printer is selected.",
            "user": session,
        }
        | more,
    )


def _back(address: str) -> str:
    """The page the printers were ticked on, its search and order with it;
    the page as it opens for anything else."""
    return address if address == "/printers" or address.startswith("/printers?") else "/printers"


def _change_popup(request: Request, conn: sqlite3.Connection, session, printers, back: str, typed=None, error=""):
    def now(column: str) -> str:
        """What they all say, for the box to show while it is empty."""
        said = {p[column] or "" for p in printers}
        return said.pop() or "not given" if len(said) == 1 else "several"

    return _several_popup(
        request,
        session,
        printers,
        "partials/printers_change.html",
        "Change",
        back,
        boxes=[(column, PRINTER_LABELS[column], now(column)) for column in CHANGED_TOGETHER],
        typed=typed or {},
        error=error,
        suggested=library_db.printer_texts_used(conn),
    )


@router.get("/printers/change")
def change_printers_popup(
    request: Request,
    printer: list[str] = Query(default=[]),
    also: str = "",
    back: str = "",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _change_popup(request, conn, session, _ticked(conn, *printer, also), back)


@router.post("/printers/change")
def change_printers(
    request: Request,
    printers: str = Form(""),
    back: str = Form(""),
    area: str = Form(""),
    rack: str = Form(""),
    purpose: str = Form(""),
    brand: str = Form(""),
    model: str = Form(""),
    monitoring: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    """Writes what was filled in, and nothing for a box left empty. The
    pop-up that named them is the confirmation."""
    ticked = _ticked(conn, printers)
    ids = [p["id"] for p in ticked]
    typed = {
        column: _one_line(text)
        for column, text in zip(CHANGED_TOGETHER, (area, rack, purpose, brand, model), strict=True)
    }
    typed = {column: text for column, text in typed.items() if text}
    watched = {"on": True, "off": False}.get(monitoring)
    error = "" if typed or watched is not None else "Every box is empty, so nothing would change."
    if ticked and not error:
        with histories.held(ids) as held:
            if held:
                library_db.change_printers(conn, ids, typed, monitoring=watched)
            else:
                error = SEVERAL_WAIT
    if error or not ticked:
        return _change_popup(request, conn, session, ticked, back, typed | {"monitoring": monitoring}, error)
    return notices.redirect(request, _back(back), changed=len(ticked))


@router.get("/printers/retire")
def retire_printers_popup(
    request: Request,
    printer: list[str] = Query(default=[]),
    also: str = "",
    back: str = "",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _retire_several_popup(request, session, _ticked(conn, *printer, also), back)


def _retire_several_popup(request: Request, session, ticked: list[sqlite3.Row], back: str, error: str = ""):
    template = "partials/printers_retire.html"
    return _several_popup(request, session, ticked, template, "Retire", back, error=error)


@router.post("/printers/retire")
def retire_printers(
    request: Request,
    printers: str = Form(""),
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    ticked = _ticked(conn, printers)
    ids = [p["id"] for p in ticked]
    with histories.held(ids) as held:
        if not ticked or not held:
            return _retire_several_popup(request, session, ticked, back, "" if held else SEVERAL_WAIT)
        library_db.retire_printers(conn, ids)
    return notices.redirect(request, _back(back), retired_now=len(ticked))


# --- retiring, using again, deleting ------------------------------------


def _popup(request: Request, session, printer: sqlite3.Row, template: str, title: str, **more):
    """A pop-up that asks about one printer, or the page of it without
    JavaScript."""
    return render(
        request,
        template if request.headers.get("hx-request") else "printer_popup.html",
        {"popup": template, "title": title, "p": printer, "user": session} | more,
    )


def _retire_popup(request: Request, session, printer: sqlite3.Row, error: str = ""):
    title = f"Retire {printer['name']}?"
    return _popup(request, session, printer, "partials/printer_retire.html", title, error=error)


@router.get("/printers/{printer_id:int}/retire")
def retire_printer_popup(
    printer_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _retire_popup(request, session, printer_or_404(conn, printer_id))


@router.post("/printers/{printer_id:int}/retire")
def retire_printer(
    printer_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    printer = printer_or_404(conn, printer_id)
    with histories.held([printer_id]) as held:
        if not held:
            return _retire_popup(request, session, printer, WAIT)
        library_db.set_printer_status(conn, printer_id, library_db.RETIRED)
    return RedirectResponse(f"/printers/{printer_id}", status_code=303)


@router.get("/printers/{printer_id:int}/use-again")
def use_printer_again_popup(
    printer_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """What comes back with it, before it does."""
    printer = printer_or_404(conn, printer_id)
    title = f"Use {printer['name']} again?"
    away = library_db.count_runs_assigned_away(conn, printer_id)
    read_again = bool(printer["moonraker_url"] and printer["monitoring_enabled"])
    template = "partials/printer_use_again.html"
    return _popup(request, session, printer, template, title, away=away, read_again=read_again)


@router.post("/printers/{printer_id:int}/use-again")
def use_printer_again(
    printer_id: int,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    """It may have printed meanwhile, so its history is read once it
    answers."""
    printer_or_404(conn, printer_id)
    library_db.set_printer_status(conn, printer_id, library_db.IN_USE)
    histories.again(printer_id)
    return RedirectResponse(f"/printers/{printer_id}", status_code=303)


def _delete_popup(request: Request, conn: sqlite3.Connection, session, printer: sqlite3.Row, error: str = ""):
    """What goes with the printer, before it goes: the models that stop
    naming it."""
    cannot = None
    if runs := library_db.count_print_runs(conn, printer["id"]):
        prints = "1 recorded print" if runs == 1 else f"{runs:,} recorded prints"
        cannot = f"{printer['name']} has {prints}, so it cannot be deleted. " + (
            "Delete its prints first, or assign them to another printer."
            if printer["status"] == library_db.RETIRED
            else "Once it is retired, its prints can be deleted or assigned to another printer."
        )
    total, models = library_db.models_printed_on(conn, printer["id"], MODELS_LISTED)
    title = f"Delete {printer['name']}?"
    template = "partials/printer_delete.html"
    return _popup(
        request, session, printer, template, title, cannot=cannot, models=models, models_total=total, error=error
    )


@router.get("/printers/{printer_id:int}/delete")
def delete_printer_popup(
    printer_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _delete_popup(request, conn, session, printer_or_404(conn, printer_id))


@router.post("/printers/{printer_id:int}/delete")
def delete_printer(
    printer_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    """Only a printer with no recorded print: a history read since the
    pop-up opened has it say so instead."""
    printer = printer_or_404(conn, printer_id)
    with histories.held([printer_id]) as held:
        if not held or library_db.remove_printer(conn, printer_id):
            return _delete_popup(request, conn, session, printer, "" if held else WAIT)
    deletions.log.info("%s deleted the printer “%s” (printer %d)", session["display_name"], printer["name"], printer_id)
    return notices.redirect(request, "/printers", deleted=printer["name"])


# --- a retired printer's prints -----------------------------------------


def _picked(printer_id: int, runs: list[str], outcome: str) -> library_db.PickedRuns:
    """The ticked prints, or, with none ticked, all of them or all that
    ended as the page shows."""
    # A number longer than any id has names no print.
    ids = tuple(int(one) for one in runs if one.isdecimal() and len(one) < 19)
    if runs:
        return library_db.PickedRuns(printer_id, ids=ids)
    return library_db.PickedRuns(printer_id, status=outcome or None)


def _prints_popup(
    request: Request,
    conn: sqlite3.Connection,
    session,
    printer: sqlite3.Row,
    picked: library_db.PickedRuns,
    outcome: str,
    *,
    verb: str,
    error: str = "",
    **more,
):
    """Which prints they are, before anything is done with them. `verb` is
    what is done, and the pop-up's name."""
    n = library_db.count_picked_runs(conn, picked)
    cannot = None
    if printer["status"] != library_db.RETIRED:
        cannot = f"{printer['name']} is in use. Retire it first: its history would bring its prints back."
    elif not n:
        cannot = "These prints are not here anymore."
    words = printer_view.prints(n, picked.status)
    return _popup(
        request,
        session,
        printer,
        f"partials/printer_prints_{verb}.html",
        f"{verb.capitalize()} {words} of {printer['name']}{'?' if verb == 'delete' else ''}",
        cannot=cannot,
        error=error,
        shown=n,
        press=f"{verb.capitalize()} {words}",
        runs=[
            {"started_at": run["started_at"], "name": (run["job_path"] or run["remote_path"]).rsplit("/", 1)[-1]}
            for run in library_db.list_printer_runs(conn, picked, PRINTS_LISTED)
        ],
        ids="" if picked.ids is None else ",".join(map(str, picked.ids)),
        outcome=outcome,
        back=_prints_page(printer, outcome),
        **more,
    )


def _prints_page(printer: sqlite3.Row, outcome: str) -> str:
    """The printer's page as the prints were picked on it."""
    return f"/printers/{printer['id']}" + (f"?{urlencode({'outcome': outcome})}" if outcome else "")


#: What a press is told when the prints are not those its pop-up showed.
PRINTS_CHANGED = "These prints have changed meanwhile. This is what there is now."


def _number(text: str) -> int:
    """How many prints a pop-up showed, as its form says it; -1 is none it
    can have."""
    return int(text) if text.isdecimal() and len(text) < 19 else -1


@router.get("/printers/{printer_id:int}/prints/delete")
def delete_prints_popup(
    printer_id: int,
    request: Request,
    run: list[str] = Query(default=[]),
    outcome: str = "",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    printer = printer_or_404(conn, printer_id)
    picked = _picked(printer_id, run, outcome)
    return _prints_popup(request, conn, session, printer, picked, outcome, verb="delete")


@router.post("/printers/{printer_id:int}/prints/delete")
def delete_prints(
    printer_id: int,
    request: Request,
    runs: str = Form(""),
    outcome: str = Form(""),
    shown: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The records alone: the print files stay where they are."""
    printer = printer_or_404(conn, printer_id)
    picked, n = _picked(printer_id, runs.split(",") if runs else [], outcome), _number(shown)
    if not n or not library_db.delete_print_runs(conn, picked, shown=n):
        return _prints_popup(
            request, conn, session, printer, picked, outcome, verb="delete", error=PRINTS_CHANGED
        )
    deletions.log.info(
        "%s deleted the records of %s of the printer “%s” (printer %d)",
        session["display_name"], printer_view.prints(n, picked.status), printer["name"], printer_id,
    )
    return notices.redirect(request, _prints_page(printer, outcome), prints_deleted=n)


def _assignable(conn: sqlite3.Connection, printer: sqlite3.Row) -> list[tuple[str, list[sqlite3.Row]]]:
    """The printers its prints can go to, under their headings: any other
    of its technology, the same model first, and those in use before the
    retired."""
    others = sorted(
        (
            p for p in library_db.list_printers(conn)
            if p["id"] != printer["id"] and p["printer_type"] == printer["printer_type"]
        ),
        key=lambda p: (p["status"] == library_db.RETIRED, printer_view.by_name(p)),
    )
    model = printer_view.made(printer).casefold() if printer["model"] else None
    same = [p for p in others if p["model"] and printer_view.made(p).casefold() == model]
    rest = [p for p in others if p not in same]
    technology = printer_view.technology(printer)
    return [group for group in (("The same model", same), (f"Other {technology} printers", rest)) if group[1]]


def _assign_popup(request: Request, conn, session, printer, picked, outcome: str, *, to: str = "", error: str = ""):
    return _prints_popup(
        request, conn, session, printer, picked, outcome,
        verb="assign", error=error, to=to, printers=_assignable(conn, printer),
    )


@router.get("/printers/{printer_id:int}/prints/assign")
def assign_prints_popup(
    printer_id: int,
    request: Request,
    run: list[str] = Query(default=[]),
    outcome: str = "",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    printer = printer_or_404(conn, printer_id)
    return _assign_popup(request, conn, session, printer, _picked(printer_id, run, outcome), outcome)


@router.post("/printers/{printer_id:int}/prints/assign")
def assign_prints(
    printer_id: int,
    request: Request,
    runs: str = Form(""),
    outcome: str = Form(""),
    shown: str = Form(""),
    to: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    histories: PrinterHistories = Depends(get_printer_histories),
):
    printer = printer_or_404(conn, printer_id)
    picked, n = _picked(printer_id, runs.split(",") if runs else [], outcome), _number(shown)
    target = next((p for _, group in _assignable(conn, printer) for p in group if str(p["id"]) == to), None)
    gone, error = None, "Choose the printer they go to."
    if target is not None:
        with histories.held([target["id"]]) as held:
            if not held:
                error = f"The print history of {target['name']} is being read. Try again in a moment."
            else:
                error = PRINTS_CHANGED
                gone = library_db.assign_print_runs(conn, picked, target["id"], shown=n) if n else None
    if gone is None:
        return _assign_popup(request, conn, session, printer, picked, outcome, to=to, error=error)
    logger.info(
        "%s assigned %s of the printer “%s” (printer %d) to “%s” (printer %d)",
        session["display_name"], printer_view.prints(gone, picked.status), printer["name"], printer_id,
        target["name"], target["id"],
    )
    page, stayed = _prints_page(printer, outcome), n - gone
    return notices.redirect(
        request, page, prints_assigned=gone or "", prints_stayed=stayed or "", to=target["id"]
    )


# Last, since it would take any address above it: a printer's plain texts,
# which are saved alike.
@router.post("/printers/{printer_id:int}/{column}")
def save_printer_text(
    printer_id: int,
    column: str,
    request: Request,
    text: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The area, the rack, the brand, the model or the purpose. Empty is
    "not given", but for the rack."""
    if column not in library_db.PRINTER_TEXTS:
        raise HTTPException(status_code=404, detail="No such printer field")
    text = _one_line(text)
    return _save(
        request,
        conn,
        session,
        printer_id,
        column,
        lambda: library_db.set_printer_text(conn, printer_id, column, text),
        error=RACK_REQUIRED if column == "rack" and not text else None,
        typed=text,
    )
