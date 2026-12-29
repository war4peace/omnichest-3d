"""The Printers page's list of printers in use: searched, filtered,
grouped and sorted (architecture.md, "The Printers page").

Nothing here asks a printer or keeps anything: `build` takes the cards
(webui/printer_view.py) and the box (webui/printer_search.py) and returns
what the template draws, as cards or as the List, which hold the same
printers in the same order.

- **The filters**, Area, Purpose, Brand, Model, Technology and Size, offer
  the values of every printer in use, each with how many have it, and
  write their key into the box. One with a single value to offer is left
  out, as on the Filaments page. Where no printer names an area, Rack is
  offered in its place.
- **The states** are filters too, and their counts are of what the rest of
  the search finds, so they say how many a press would show.
- **The groupings**: by location to start with, its racks inside their
  area, or by any other detail, or not at all. What is not given comes
  last, under *Not given*.
- **The order** is the List's headings', the name to start with; a blank
  is last either way. It is the cards' order too, within their group.
- **A detail no printer has** has no column in the List, nor has one the
  group's heading says in full. A state's and a size's stay: the heading
  says "Needs attention" and "200 to 299 mm", the row what is wrong and
  the size itself. What a search leaves never makes one come or go.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from omnichest3d.webui import printer_view
from omnichest3d.webui.keyed_search import KeyedQuery
from omnichest3d.webui.printer_search import NOT_GIVEN, PrinterQuery, state_word
from omnichest3d.webui.printer_view import Card, Group, Rack, natural
from omnichest3d.webui.search_query import exactly

#: What nothing given is called, in a filter and as a heading.
NOT_GIVEN_SHOWN = "Not given"

#: How the account may have them grouped, in the order *Group by* offers.
BY_PLACE, NO_GROUPS = "place", "nothing"
GROUPINGS = {
    NO_GROUPS: "Nothing",
    BY_PLACE: "Location",
    "purpose": "Purpose",
    "brand": "Brand",
    "model": "Model",
    "technology": "Technology",
    "size": "Size",
    "state": "State",
}

DEFAULT_SORT = "name"

_BANDS = [name for _, name in printer_view.SIZE_BANDS]
_STATES = list(printer_view.STATE_NAMES.values())


def _detail(card: Card, key: str) -> str:
    """What a filter or a grouping goes by; "" when it is not given."""
    printer = card.printer
    if key == "model":
        return printer_view.made(printer) if printer["model"] else ""
    if key == "technology":
        return printer_view.technology(printer)
    if key == "size":
        return printer_view.size_band(printer)
    if key == "state":
        return state_word(card)
    return printer[key] or ""


def _rank(key: str) -> Callable[[str], Any]:
    """The order of a detail's values: the sizes and the states in theirs,
    the rest as a person reads them, and nothing given last."""
    listed = {"size": _BANDS, "state": _STATES}.get(key)
    if listed is None:
        return lambda value: (not value, natural(value))
    return lambda value: listed.index(value) if value in listed else len(listed)


# --- the filters --------------------------------------------------------


@dataclass(frozen=True)
class Option:
    """One value a filter offers: how it is written in the box, how it is
    shown, and how many printers have it."""

    value: str
    shown: str
    count: int

    @property
    def written(self) -> str:
        return exactly(self.value)


@dataclass(frozen=True)
class Control:
    key: str
    label: str
    options: tuple[Option, ...]

    def picked(self, query: KeyedQuery) -> str | None:
        """What the filter shows for `query`: "" for All, an option's
        value, or None for what it cannot show."""
        return query.chosen(self.key, [option.value for option in self.options])


def _controls(cards: Sequence[Card]) -> list[Control]:
    where = ("area", "Area") if any(card.printer["area"] for card in cards) else ("rack", "Rack")
    controls = []
    for key, label in (
        where,
        ("purpose", "Purpose"),
        ("brand", "Brand"),
        ("model", "Model"),
        ("technology", "Technology"),
        ("size", "Size"),
    ):
        # "Hall A" and "hall a" are one value, called as the first printer
        # by name says it, which is the heading's way too.
        called: dict[str, str] = {}
        counts: dict[str, int] = {}
        for card in cards:
            value = _detail(card, key)
            folded = value.casefold()
            called.setdefault(folded, value)
            counts[folded] = counts.get(folded, 0) + 1
        if len(counts) > 1:
            rank = _rank(key)
            controls.append(
                Control(
                    key,
                    label,
                    tuple(
                        Option(called[folded] or NOT_GIVEN, called[folded] or NOT_GIVEN_SHOWN, counts[folded])
                        for folded in sorted(counts, key=lambda folded: rank(called[folded]))
                    ),
                )
            )
    return controls


# --- the groups ---------------------------------------------------------


def _groups(cards: Sequence[Card], grouping: str) -> list[Group]:
    if not cards:
        return []
    if grouping == NO_GROUPS:
        return [Group("", [Rack("", list(cards))])]
    if grouping == BY_PLACE:
        return printer_view.by_place(cards, lambda card: card.printer)
    called: dict[str, str] = {}
    for card in sorted(cards, key=lambda card: printer_view.by_name(card.printer)):
        called.setdefault(_detail(card, grouping).casefold(), _detail(card, grouping))
    found: dict[str, list[Card]] = {}
    for card in cards:
        found.setdefault(_detail(card, grouping).casefold(), []).append(card)
    nothing = "Asking…" if grouping == "state" else NOT_GIVEN_SHOWN
    rank = _rank(grouping)
    return [
        Group(called[folded] or nothing, [Rack("", found[folded])])
        for folded in sorted(found, key=lambda folded: rank(called[folded]))
    ]


# --- the order, and the List's columns ----------------------------------


@dataclass(frozen=True)
class Column:
    #: What `?sort=` names it by.
    key: str
    heading: str
    numeric: bool = False


_COLUMNS = (
    Column("name", "Printer"),
    Column("state", "State"),
    Column("done", "Done", numeric=True),
    Column("left", "Remaining", numeric=True),
    Column("file", "File"),
    Column("place", "Location"),
    Column("purpose", "Purpose"),
    Column("model", "Model"),
    Column("technology", "Technology"),
    Column("size", "Size"),
)


#: The groupings whose heading says all their column would.
_SAID_BY_THE_HEADING = frozenset({"place", "purpose", "model", "technology"})


def _place(card: Card) -> Any:
    area = card.printer["area"] or ""
    return not area, natural(area), natural(card.printer["rack"])


def _state(card: Card) -> int | None:
    word = state_word(card)
    return _STATES.index(word) if word in _STATES else None


def _words(text: str) -> list | None:
    return natural(text) if text else None


#: What each column sorts by; None for a blank.
_SORTS: dict[str, Callable[[Card], Any]] = {
    "name": lambda card: printer_view.by_name(card.printer),
    "state": _state,
    "done": lambda card: card.progress,
    "left": lambda card: card.seconds_left,
    "file": lambda card: _words(card.file),
    "place": _place,
    "purpose": lambda card: _words(card.printer["purpose"] or ""),
    "model": lambda card: _words(printer_view.made(card.printer)),
    "technology": lambda card: _words(printer_view.technology(card.printer)),
    "size": lambda card: printer_view.longest_side(card.printer),
}


def known_sort(sort: str) -> str:
    """`sort` if a column has it, "-" before it for the other way round;
    the name otherwise, as for a stale bookmark."""
    return sort if sort.removeprefix("-") in _SORTS else DEFAULT_SORT


def _sorted(cards: Iterable[Card], sort: str) -> list[Card]:
    by = _SORTS[sort.removeprefix("-")]
    cards = sorted(cards, key=_SORTS["name"])
    known = [card for card in cards if by(card) is not None]
    return sorted(known, key=by, reverse=sort.startswith("-")) + [card for card in cards if by(card) is None]


# --- all of it ----------------------------------------------------------


@dataclass(frozen=True)
class StateChip:
    """One state as a filter: its icon's key, its name, how many printers
    the rest of the search finds in it, and whether the box names it."""

    key: str
    name: str
    count: int
    on: bool


@dataclass
class Listing:
    groups: list[Group]
    #: How many the search leaves, and how many it would with no word on
    #: the state.
    found: int
    found_whatever_state: int
    states: list[StateChip]
    controls: list[Control]
    columns: list[Column]
    sort: str
    grouping: str
    #: Printers in use, the search not applied.
    total: int

    def is_sorted_by(self, key: str) -> bool:
        return self.sort.removeprefix("-") == key

    @property
    def descending(self) -> bool:
        return self.sort.startswith("-")

    @property
    def tallied(self) -> bool:
        """Whether a heading says how many print, wait or need attention:
        not where the heading is the state."""
        return self.grouping != "state"


def build(cards: Sequence[Card], query: PrinterQuery, *, sort: str = "", grouping: str = BY_PLACE) -> Listing:
    """`cards` is every printer in use."""
    sort = known_sort(sort)
    cards = sorted(cards, key=lambda card: printer_view.by_name(card.printer))
    whatever = query.whatever_state()
    found = [card for card in cards if whatever.keeps(card)]
    states = [state_word(card) for card in found]
    picked = query.chosen("state", _STATES)
    chips = [
        StateChip(key, name, states.count(name), picked == name)
        for key, name in printer_view.STATE_NAMES.items()
        if name in states or picked == name
    ]
    kept = _sorted((card for card in found if query.keeps(card)), sort) if query.asks_state else _sorted(found, sort)
    given = {
        "purpose": any(card.printer["purpose"] for card in cards),
        "model": any(printer_view.made(card.printer) for card in cards),
        "size": any(printer_view.longest_side(card.printer) for card in cards),
    }
    return Listing(
        groups=_groups(kept, grouping),
        found=len(kept),
        found_whatever_state=len(found),
        states=chips,
        controls=_controls(cards),
        columns=[
            column
            for column in _COLUMNS
            if given.get(column.key, True) and not (column.key == grouping and grouping in _SAID_BY_THE_HEADING)
        ],
        sort=sort,
        grouping=grouping,
        total=len(cards),
    )
