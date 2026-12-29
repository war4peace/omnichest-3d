"""The list of one library's models with no thumbnail, and why.

The rows are grouped under what each model was recorded as, "No embedded
preview", "Unreadable", one heading each, the largest first, all closed
when the page opens. A heading opens its rows, one per distinct thing a
file was found to be, each with *List them*, which opens its models under
it. A heading's *Detailed list* opens every model under it, with what
each file is, above its rows when both are open. Rows whose words differ
only in their numbers stay apart.

**What is open is the address's.** Each heading is a `<tbody>` of its
own, and every link in it carries that heading's state alone: open or
not, its Detailed list and its page, the row listed and its page. A
click asks for the page with that state and draws only that heading
again (hx-select), so the others stay as the admin left them; without
the swap, the whole page opens at the heading in that state. No state
is kept on the server.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlencode

from omnichest3d import library_db
from omnichest3d.rendering.result import SkipReason
from omnichest3d.report.render import format_size

#: How many models one open list shows at a time. The largest heading on
#: live, no embedded preview in Models, held 5,559, and a library of a
#: million files makes it far larger, so a list is paged rather than
#: printed whole.
PAGE_SIZE = 200

_LABELS = {reason.value: reason.label for reason in SkipReason}


def capital(text: str) -> str:
    """The text with a capital first letter, the rest as written: what a
    file is starts with a capital on the page, while a backfill's log
    writes it mid-sentence."""
    return text[:1].upper() + text[1:]


@dataclass(frozen=True)
class Asked:
    """What the address asks to have open: the headings whose rows show
    (`open`), the heading whose Detailed list shows and from which model
    (`detailed`, `detailed_offset`), and the row whose models show and
    from which (`reason`, `detail`, `offset`). `scope` is what every link
    carries: the library, and a backfill's start and finish when the page
    lists that backfill's."""

    scope: dict
    open: frozenset[str] = frozenset()
    detailed: str = ""
    detailed_offset: int = 0
    reason: str = ""
    detail: str = ""
    offset: int = 0


@dataclass(frozen=True)
class Listing:
    """One open list: its models, from `first` to `last` of `count`, and
    the addresses of its previous and next page, if any."""

    models: tuple[dict, ...]
    first: int
    last: int
    count: int
    previous: str
    next: str


@dataclass(frozen=True)
class Row:
    """One thing the files under a heading were found to be."""

    what: str
    count: int
    #: List them's address, or Hide's when the list is open.
    toggle: str
    listing: Listing | None


@dataclass(frozen=True)
class Section:
    """One heading: what its models were recorded as, and how many."""

    reason: str
    label: str
    #: The words of "Every model recorded as no geometry", as the
    #: Detailed list's caption writes them.
    recorded_as: str
    count: int
    is_open: bool
    #: The heading's own address, which opens or closes its rows.
    toggle: str
    #: Detailed list's address, or Hide the detailed list's.
    detailed_toggle: str
    detailed: Listing | None
    rows: tuple[Row, ...]

    @property
    def element_id(self) -> str:
        return f"skip-{self.reason}"


@dataclass(frozen=True)
class _State:
    """One heading's state, as its links carry it."""

    is_open: bool
    detailed: int | None
    listed: tuple[str, int] | None


def _address(asked: Asked, reason: str, state: _State) -> str:
    params = dict(asked.scope)
    if state.is_open:
        params["open"] = reason
    if state.detailed is not None:
        params["detailed"] = reason
        if state.detailed:
            params["detailed_offset"] = state.detailed
    if state.listed is not None:
        params["reason"] = reason
        params["detail"] = state.listed[0]
        if state.listed[1]:
            params["offset"] = state.listed[1]
    return f"/admin/thumbnails/skipped?{urlencode(params)}"


def _models(rows, *, with_what: bool, label: str) -> tuple[dict, ...]:
    # Sizes from report/render.py's format_size, binary ("33.47 MB"), as
    # the backfill's log writes them: two units for one file looks like
    # a bug in whichever is read second.
    return tuple(
        {
            "pack_id": row["pack_id"],
            "display_name": row["display_name"],
            "relative_path": row["relative_path"],
            "size": format_size(row["size_bytes"]),
            "what": capital(row["detail"] or label) if with_what else "",
        }
        for row in rows
    )


def _listing(models: tuple[dict, ...], offset: int, count: int, page: Callable[[int], str]) -> Listing:
    return Listing(
        models=models,
        first=offset + 1,
        last=offset + len(models),
        count=count,
        previous=page(max(offset - PAGE_SIZE, 0)) if offset and models else "",
        next=page(offset + PAGE_SIZE) if models and offset + len(models) < count else "",
    )


def sections(
    conn: sqlite3.Connection, asked: Asked, *, folder_id: int, since: str | None, until: str | None
) -> list[Section]:
    """The headings of one library's list, the largest first, each with
    its rows and whatever the address opened in it."""
    scope = {"since": since, "until": until, "folder_id": folder_id}
    by_reason: dict[str, list] = {}
    for row in library_db.count_thumbnail_failures_by_detail(conn, **scope):
        by_reason.setdefault(row["reason"], []).append(row)
    drawn = [_section(conn, asked, reason, rows, scope) for reason, rows in by_reason.items()]
    # The largest first; a tie by its words, so the order holds.
    drawn.sort(key=lambda section: (-section.count, section.label))
    return drawn


def _section(conn: sqlite3.Connection, asked: Asked, reason: str, rows: list, scope: dict) -> Section:
    """One heading, its rows, and what the address opened in it."""
    label = _LABELS.get(reason, reason)
    listed_here = asked.reason == reason and any(row["detail"] == asked.detail for row in rows)
    state = _State(
        is_open=reason in asked.open or listed_here,
        detailed=asked.detailed_offset if asked.detailed == reason else None,
        listed=(asked.detail, asked.offset) if listed_here else None,
    )
    count = sum(row["n"] for row in rows)

    def detailed_page(offset: int) -> str:
        return _address(asked, reason, _State(state.is_open, offset, state.listed))

    detailed = None
    if state.detailed is not None:
        every = library_db.list_thumbnail_failures(
            conn, reason=reason, detail=None, limit=PAGE_SIZE, offset=state.detailed, **scope
        )
        detailed = _listing(_models(every, with_what=True, label=label), state.detailed, count, detailed_page)
    return Section(
        reason=reason,
        label=capital(label),
        recorded_as=label,
        count=count,
        is_open=state.is_open,
        # Closing the rows closes the one listed under its row too.
        toggle=_address(asked, reason, _State(not state.is_open, state.detailed, None)),
        detailed_toggle=_address(
            asked, reason, _State(state.is_open, None if state.detailed is not None else 0, state.listed)
        ),
        detailed=detailed,
        rows=tuple(_row(conn, asked, reason, label, state, row, scope) for row in rows),
    )


def _row(conn: sqlite3.Connection, asked: Asked, reason: str, label: str, state: _State, row, scope: dict) -> Row:
    """One row under an open heading, with its models when it is the
    one listed."""
    detail = row["detail"]
    this = state.listed is not None and state.listed[0] == detail

    def page(offset: int) -> str:
        return _address(asked, reason, _State(True, state.detailed, (detail, offset)))

    listing = None
    if this:
        offset = state.listed[1]
        models = library_db.list_thumbnail_failures(
            conn, reason=reason, detail=detail, limit=PAGE_SIZE, offset=offset, **scope
        )
        listing = _listing(_models(models, with_what=False, label=label), offset, row["n"], page)
    return Row(
        what=capital(detail or label),
        count=row["n"],
        toggle=_address(asked, reason, _State(True, state.detailed, None if this else (detail, 0))),
        listing=listing,
    )
