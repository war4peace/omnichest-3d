"""The Categories page's table: what each category holds in each
library, as packs, files or space, in the order its headings ask for.

A category is one name across all the libraries, in any case, and
`_UNSORTED`, the folder of the packs without one, is the last row
whatever the order. The numbers are the tool's records, as a library's
statistics are (library_db.statistics.held_by_category), and each opens
the packs it counts.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import urlencode

from omnichest3d import library_db, library_folders
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.plan_move import several_libraries
from omnichest3d.library_db import statistics
from omnichest3d.library_db.statistics import CategoryHeld
from omnichest3d.paths import category_key, is_unsorted
from omnichest3d.report.render import format_size_rounded
from omnichest3d.webui.search_query import exactly, packs_of_library, with_filter

PACKS, FILES, SPACE = "packs", "files", "space"

#: The switch's choices, in its order.
SHOWS = ((PACKS, "Packs"), (FILES, "Files"), (SPACE, "Space"))

_BY_NAME, _BY_TOTAL = "name", "total"


@dataclass(frozen=True)
class Number:
    text: str
    #: The packs it counts; None for no packs.
    link: str | None


@dataclass(frozen=True)
class Heading:
    label: str
    link: str
    #: aria-sort's word, on the column that gives the order.
    direction: str | None
    numeric: bool


@dataclass(frozen=True)
class Choice:
    """One of the switch's three."""

    value: str
    label: str
    chosen: bool


@dataclass(frozen=True)
class Row:
    name: str
    link: str
    hidden: bool
    #: Its packs in every library, whatever the numbers show: the tick
    #: boxes count them.
    packs: int
    #: A number for each library, then the total.
    numbers: list[Number]
    #: Rename…, which `_UNSORTED` has not.
    rename_link: str | None


@dataclass(frozen=True)
class CategoriesPage:
    show: str
    sort: str
    choices: list[Choice]
    #: The address each choice adds itself to: the page in its order.
    switch_link: str
    headings: list[Heading]
    rows: list[Row]
    totals: list[Number]
    #: How many categories there are, `_UNSORTED` aside.
    categories: int
    #: Packs whose files and space are missing from the numbers shown.
    unindexed: int
    #: Whether there is another library to move a category to.
    movable: bool


def address(show: str, sort: str) -> str:
    """The page with that choice of the switch, in that order."""
    chosen = _chosen(show, sort)
    return "/admin/categories" + (f"?{urlencode(chosen)}" if chosen else "")


def _chosen(show: str, sort: str) -> list[tuple[str, str]]:
    """What an address says of the two, the page's own first choices left
    out."""
    chosen = (("show", show, PACKS), ("sort", sort, _BY_NAME))
    return [(key, value) for key, value, usual in chosen if value not in ("", usual)]


def _rename_link(name: str, show: str, sort: str) -> str | None:
    if is_unsorted(name):
        return None
    return "/admin/categories/rename?" + urlencode([("name", name), *_chosen(show, sort)])


def categories_page(conn: sqlite3.Connection, *, show: str, sort: str) -> CategoriesPage:
    """The page as its address asks for it. `sort` is `name`, `total` or a
    library's id, with a `-` before it for the other way round. What it
    does not know is read as the page's own first choice: a library can
    have gone since the address was saved."""
    held: dict[str, dict[int | None, CategoryHeld]] = defaultdict(dict)
    for one in statistics.held_by_category(conn):
        held[one.key][one.folder_id] = one

    # By name, as the pack list's own choice of a library. One being
    # removed has its column until its last pack is off the records, and a
    # pack outside every library counts in the total alone.
    holding = {folder_id for by_library in held.values() for folder_id in by_library}
    columns = sorted(
        (
            (library.id, library.label)
            for library in library_folders.folders(conn)
            if library.forgotten_at is None or library.id in holding
        ),
        key=lambda column: column[1].casefold(),
    )

    show = show if show in dict(SHOWS) else PACKS
    known = {_BY_NAME, _BY_TOTAL, *(str(folder_id) for folder_id, _label in columns)}
    sort = sort if sort.removeprefix("-") in known else _BY_NAME
    by, reverse = sort.removeprefix("-"), sort.startswith("-")

    def counted(one: CategoryHeld | None) -> int:
        return 0 if one is None else {PACKS: one.packs, FILES: one.files, SPACE: one.size}[show]

    def amount(key: str, column: str) -> int:
        by_library = held.get(key, {})
        if column == _BY_TOTAL:
            return sum(counted(one) for one in by_library.values())
        return counted(by_library.get(int(column)))

    def number(ones: list[CategoryHeld], link: str) -> Number:
        total = sum(counted(one) for one in ones)
        if not any(one.packs for one in ones):
            return Number("0", None)
        return Number(format_size_rounded(total) if show == SPACE else f"{total:,}", link)

    hidden = {category_key(name): name for name in library_db.list_hidden_categories(conn)}
    names = {key: min(one.category for one in by_library.values()) for key, by_library in held.items()}
    # A hidden category stays listed with no packs in it, or nothing could
    # unhide it; `_UNSORTED` stays because an import can add to it.
    names = {**hidden, category_key(UNSORTED_CATEGORY_NAME): UNSORTED_CATEGORY_NAME, **names}

    named = sorted((key for key in names if not is_unsorted(key)), key=lambda key: (names[key].casefold(), names[key]))
    if by == _BY_NAME:
        order = named[::-1] if reverse else named
    else:
        # Largest first, and the same names first among equals either way.
        order = sorted(named, key=lambda key: amount(key, by), reverse=not reverse)

    rows = []
    for key in [*order, category_key(UNSORTED_CATEGORY_NAME)]:
        name, by_library = names[key], held.get(key, {})
        everywhere = _packs_in(name)
        numbers = [
            number([by_library[folder_id]] if folder_id in by_library else [], _packs_in(name, label))
            for folder_id, label in columns
        ]
        numbers.append(number(list(by_library.values()), everywhere))
        packs = sum(one.packs for one in by_library.values())
        rows.append(Row(name, everywhere, key in hidden, packs, numbers, _rename_link(name, show, sort)))

    every = [one for by_library in held.values() for one in by_library.values()]
    totals = [
        number([one for one in every if one.folder_id == folder_id], _packs_of(label)) for folder_id, label in columns
    ]
    return CategoriesPage(
        show=show,
        sort=sort,
        choices=[Choice(value, label, value == show) for value, label in SHOWS],
        switch_link=address(PACKS, sort),
        headings=[
            _heading("Category", _BY_NAME, show, sort),
            *(_heading(f"“{label}”", str(folder_id), show, sort) for folder_id, label in columns),
            _heading("Total", _BY_TOTAL, show, sort),
        ],
        rows=rows,
        totals=[*totals, number(every, "/packs")],
        categories=len(named),
        unindexed=0 if show == PACKS else sum(one.unindexed for one in every),
        movable=several_libraries(conn),
    )


def _heading(label: str, key: str, show: str, sort: str) -> Heading:
    """A heading sorts by its own column, and reverses the order it
    already gives."""
    given = sort.removeprefix("-") == key
    reversed_ = sort.startswith("-")
    direction = None
    if given:
        direction = "ascending" if (key == _BY_NAME) != reversed_ else "descending"
    return Heading(label, address(show, f"-{key}" if sort == key else key), direction, key != _BY_NAME)


def _packs_of(label: str) -> str:
    return "/packs?" + urlencode({"q": with_filter("", "library", exactly(label))})


def _packs_in(name: str, label: str | None = None) -> str:
    if label is None:
        return "/packs?" + urlencode({"q": with_filter("", "in", exactly(name))})
    return packs_of_library(label, "in", exactly(name))
