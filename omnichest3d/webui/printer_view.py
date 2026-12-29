"""How a printer is shown: its state, its card, its details and where it
stands (architecture.md, "The Printers page").

A printer is in one of six states, each with an icon of its own: ready,
printing, paused, needs attention, off, and no live status. `state_of` is
the one place that says which, from what webui/printer_glance.py read, for
the cards, the (i) and the printer's own page alike. Its words are the
card's second row when nothing prints.

The list of them, searched, grouped and sorted, is webui/printer_list.py's.

Where it stands is an area, which may be empty, and a rack, which may not.
`by_place` puts a list of printers under their areas and racks, and `place`
writes one printer's: "Hall A, rack 2", or "Rack 2" where no area is named.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from omnichest3d import library_db, settings
from omnichest3d.execution.print_runs import describe_outcome
from omnichest3d.webui import printer_glance
from omnichest3d.webui.printer_glance import Look, Reading

READY, PRINTING, PAUSED, TROUBLE, OFF, NONE = "ready", "printing", "paused", "trouble", "off", "none"

#: Not a state: the first answer is on its way.
ASKING = "asking"

#: The states as the page counts them, in the order it names them.
STATE_NAMES = {
    PRINTING: "Printing",
    PAUSED: "Paused",
    TROUBLE: "Needs attention",
    READY: "Ready",
    OFF: "Off",
    NONE: "No live status",
}

#: Klipper not ready, in the few words a card holds.
_KLIPPER = {
    "shutdown": "Klipper shut down",
    "error": "Klipper error",
    "disconnected": "Klipper not connected",
}


@dataclass(frozen=True)
class State:
    key: str
    words: str


def state_of(printer: sqlite3.Row, reading: Reading | None) -> State:
    """Which of the six states a printer is in, and its words. `reading`
    is None when nothing has answered yet."""
    if printer["status"] == library_db.RETIRED:
        return State(NONE, "Retired")
    if printer_glance.why_not_monitored(printer):
        return State(NONE, STATE_NAMES[NONE])
    if reading is None:
        return State(ASKING, "Asking…")
    if reading.unreachable:
        return State(OFF, STATE_NAMES[OFF])
    status = reading.status
    if status is None:
        # 401 and 403: the one answer an admin puts right on this page.
        wants_key = re.search(r"HTTP 40[13]\b", reading.error)
        return State(TROUBLE, "Needs an API key" if wants_key else "Answered wrongly")
    if status.klippy_state == "startup":
        # On, and not ready yet: nothing to attend to, and nothing it says
        # of a print can be believed.
        return State(OFF, "Starting up")
    if status.klippy_state != "ready":
        return State(TROUBLE, _KLIPPER.get(status.klippy_state, f"Klipper {status.klippy_state}"))
    if status.state == "printing":
        return State(PRINTING, STATE_NAMES[PRINTING])
    if status.state == "paused":
        return State(PAUSED, STATE_NAMES[PAUSED])
    if status.state == "error":
        return State(TROUBLE, "Stopped with an error")
    return State(READY, STATE_NAMES[READY])


def left_words(seconds: float) -> str:
    """The time left as a card writes it: "24m", "2h 31m", "1d 3h"."""
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 24 * 60:
        return f"{minutes // 60}h {minutes % 60}m"
    hours = round(minutes / 60)
    return f"{hours // 24}d {hours % 24}h"


@dataclass(frozen=True)
class Card:
    """One printer as the page lists it, on a card or in the List's row.
    A card's second row is the percentage and the time of a print under
    way, "Paused" in the time's place for a paused one, and the state's
    words otherwise. `left` and `eta` are the same moment, written as the
    account chose."""

    printer: sqlite3.Row
    state: State
    #: 0 to 1, of a print under way or paused.
    progress: float | None = None
    seconds_left: float | None = None
    #: When it ends, ISO 8601 in UTC; "" for none.
    eta: str = ""
    #: The file on the bed, without its folders.
    file: str = ""

    @property
    def percent(self) -> str:
        return f"{self.progress * 100:.0f}%" if self.progress is not None else ""

    @property
    def left(self) -> str:
        return left_words(self.seconds_left) if self.seconds_left is not None else ""


def card(printer: sqlite3.Row, look: Look | None, finish: Callable[[float], datetime]) -> Card:
    """`finish` says when a print with so many seconds to go ends
    (PrinterGlance.finish)."""
    state = state_of(printer, look.reading if look else None)
    if look is None or state.key not in (PRINTING, PAUSED):
        return Card(printer, state)
    status = look.reading.status
    # A paused print's time left stands still; that it waits is what to
    # know.
    left = look.seconds_left if state.key == PRINTING else None
    return Card(
        printer,
        state,
        progress=status.progress,
        seconds_left=left,
        eta=finish(left).isoformat() if left is not None else "",
        file=(status.filename or "").rsplit("/", 1)[-1],
    )


# --- the helper's menu --------------------------------------------------


def for_menu(printers: Iterable[sqlite3.Row], watched: Iterable[tuple[sqlite3.Row, Look | None, dict]]) -> list[dict]:
    """Every printer in use, as the helper's *Printers* menu lists it under
    its state: what PrinterGlance.watched says of it, its `state`, and what
    its line opens. That is the printer's own web page, or, where it has no
    address to open, `page`, its page here. One that is off has neither:
    its page would not load."""
    seen = {printer["id"]: (look, entry) for printer, look, entry in watched}
    listed = []
    for printer in sorted(printers, key=by_name):
        if printer["status"] != library_db.IN_USE:
            continue
        look, entry = seen.get(printer["id"], (None, None))
        state = state_of(printer, look.reading if look else None).key
        is_off = look is not None and not look.reading.online
        # One without live status is not asked whether it is on.
        answers = entry is None or entry["online"]
        web_url = printer_glance.web_address(printer["moonraker_url"] or "") if answers else None
        if entry is None:
            entry = {"online": False, "summary": "", "printing": False, "glance": None, "eta": None}
        listed.append(
            entry
            | {
                "id": printer["id"],
                "name": printer["name"],
                # Not answered yet: no live status so far.
                "state": state if state in STATE_NAMES else NONE,
                "web_url": web_url,
                "page": None if web_url or is_off else f"/printers/{printer['id']}",
            }
        )
    return listed


# --- where it stands ----------------------------------------------------


def natural(text: str) -> list:
    """A sort key that puts "Rack 2" before "Rack 10", whatever its case."""
    return [(0, int(part), "") if part.isdecimal() else (1, 0, part) for part in re.split(r"(\d+)", text.casefold())]


def by_name(printer: sqlite3.Row) -> list:
    """The order printers are in when nothing else orders them."""
    return natural(printer["name"])


def rack_words(rack: str) -> str:
    """"rack 1"; a rack called "Rack by the door" is not said twice."""
    return rack if re.match(r"rack\b", rack, re.IGNORECASE) else f"rack {rack}"


def _first_capital(words: str) -> str:
    return words[:1].upper() + words[1:]


def place(printer: sqlite3.Row) -> str:
    rack = rack_words(printer["rack"])
    return f"{printer['area']}, {rack}" if printer["area"] else _first_capital(rack)


class _Counted:
    """What a heading says of its printers."""

    cards: list

    def tally(self) -> list[tuple[str, int]]:
        """How many of them are in a state worth its heading."""
        keys = [one.state.key for one in self.cards]
        return [(key, keys.count(key)) for key in (PRINTING, PAUSED, TROUBLE) if key in keys]


@dataclass
class Rack(_Counted):
    name: str
    cards: list = field(default_factory=list)


@dataclass
class Group(_Counted):
    """A heading of the page and what is under it: an area and its racks,
    or any other group (webui/printer_list.py) and one nameless rack of
    all its printers. `name` is empty when there is one place and nothing
    to call it; a rack's own heading is drawn when its area has more than
    one (`racks_named`)."""

    name: str
    racks: list[Rack]

    @property
    def cards(self) -> list:
        return [one for rack in self.racks for one in rack.cards]

    @property
    def racks_named(self) -> bool:
        return len(self.racks) > 1


NO_AREA = "No area"


def by_place(items: Iterable, printer_of: Callable = lambda item: item) -> list[Group]:
    """`items` under their areas and racks, in the order given within
    each: the racks alone as headings where no printer names an area, and
    "No area" last where only some do. "Hall A" and "hall a" are one area,
    called as its first printer by name calls it."""
    items = list(items)
    names: dict[str, str] = {}
    racks_called: dict[tuple[str, str], str] = {}
    areas: dict[str, dict[str, Rack]] = {}

    def keys(printer) -> tuple[str, str]:
        return (printer["area"] or "").casefold(), printer["rack"].casefold()

    for printer in sorted(map(printer_of, items), key=by_name):
        area, rack = keys(printer)
        names.setdefault(area, printer["area"] or NO_AREA)
        racks_called.setdefault((area, rack), _first_capital(rack_words(printer["rack"])))
    for item in items:
        area, rack = keys(printer_of(item))
        areas.setdefault(area, {}).setdefault(rack, Rack(racks_called[area, rack])).cards.append(item)

    def in_order(racks: dict[str, Rack]) -> list[Rack]:
        return [racks[key] for key in sorted(racks, key=natural)]

    if set(areas) <= {""}:
        racks = in_order(areas.get("", {}))
        if len(racks) < 2:
            return [Group("", racks)] if racks else []
        return [Group(rack.name, [rack]) for rack in racks]
    # An empty area sorts first, and is drawn last.
    return [Group(names[area], in_order(areas[area])) for area in sorted(areas, key=lambda a: (not a, natural(a)))]


def picker(printers: Iterable[sqlite3.Row], chosen: int | None) -> list[tuple[str, Sequence[sqlite3.Row]]]:
    """The printers a model can be marked as printed on, under their
    places: those in use, and the one the model already names, retired or
    not - left out, the picker would say "(no printer)" of a value that is
    set, and the next save would make that true. The place is empty where
    there is only one."""
    offered = sorted((p for p in printers if p["status"] == library_db.IN_USE or p["id"] == chosen), key=by_name)
    groups = [(place(rack.cards[0]), rack.cards) for area in by_place(offered) for rack in area.racks]
    return [("", groups[0][1])] if len(groups) == 1 else groups


# --- its details --------------------------------------------------------


def made(printer: sqlite3.Row) -> str:
    """"RatRig V-Core 3": the brand and the model, what there is of them."""
    return " ".join(filter(None, (printer["brand"], printer["model"])))


def technology(printer: sqlite3.Row) -> str:
    return library_db.PRINTER_TYPE_NAMES.get(printer["printer_type"], printer["printer_type"])


def technologies(conn: sqlite3.Connection, keeping: str | None = None) -> list[tuple[str, str]]:
    """What a printer's Technology box offers: the technologies ticked on
    Admin → Settings, and the one the printer has, ticked or not. Left
    out, the box would show another, and the next save would make that
    true."""
    ticked = settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES)
    return [(kind, name) for kind, name in library_db.PRINTER_TYPE_NAMES.items() if kind in ticked or kind == keeping]


#: The sizes printers are grouped and filtered by, each with the longest
#: side it stops short of, in mm.
SIZE_BANDS = (
    (200, "Under 200 mm"),
    (300, "200 to 299 mm"),
    (400, "300 to 399 mm"),
    (float("inf"), "400 mm and over"),
)


def longest_side(printer: sqlite3.Row) -> float | None:
    return max((printer[f"volume_{axis}_mm"] or 0 for axis in "xyz"), default=0) or None


def size_band(printer: sqlite3.Row) -> str:
    """Which of SIZE_BANDS a printer is in; "" when no side is given."""
    side = longest_side(printer)
    return "" if side is None else next(name for under, name in SIZE_BANDS if side < under)


def size(printer: sqlite3.Row) -> str:
    """"350 × 350 × 340 mm"; an axis nobody gave is a "?"."""
    axes = [printer[f"volume_{axis}_mm"] for axis in "xyz"]
    if not any(axes):
        return ""
    return " × ".join(f"{mm:g}" if mm else "?" for mm in axes) + " mm"


def prints(n: int, status: str | None = None) -> str:
    """"1 print", "473 prints", "22 “Klipper shut down” prints"."""
    ended = f"“{describe_outcome(status)}” " if status else ""
    return f"{n:,} {ended}print{'' if n == 1 else 's'}"


def facts(printer: sqlite3.Row) -> list[tuple[str, str]]:
    """What is known of a printer, a line each; what is not is left out."""
    return [
        (label, value)
        for label, value in (
            ("Model", made(printer)),
            ("Technology", technology(printer)),
            ("Size", size(printer)),
            ("Location", place(printer)),
            ("Purpose", printer["purpose"]),
        )
        if value
    ]
