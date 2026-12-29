"""The Filaments page's Export (architecture.md, "The Filaments page").

Export writes the spools the page shows, after the same search and in
the same order, one row per spool, so "2×" becomes two rows. Its columns
are named as the page names them: the List's, with the Spools cell as
State, Weight left and Dry first, a household's own fields after them,
then what a row unfolds to. The Spoolman column is left out, a column
holding one value throughout stays, and one empty for every spool
written goes.

The file is plain CSV (round 5): comma-separated, UTF-8 with no
byte-order mark, quoted only where a value needs it, lines ending CRLF
as RFC 4180 has them. A number is written plainly, its unit in the
heading as the page's Price (EUR) has it, and a moment as the day it
falls on where the reader is, as the page writes it: in the browser's
time zone, which the Export link sends, else the server's. A value is
otherwise written as Spoolman holds it; what another program makes of
it is that program's business (round 5).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnichest3d.webui.filament_list import Column, FilamentList, Row, Shown, ShownSpool


@dataclass(frozen=True)
class Field:
    """One column of the file: its heading, and its value for a spool."""

    heading: str
    value: Callable[[Row, ShownSpool], str]


def zone(name: str | None) -> tzinfo:
    """The time zone the browser names (`Europe/Bucharest`), else the
    server's own."""
    if name:
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError, ValueError:
            pass
    return datetime.now().astimezone().tzinfo or UTC


def day_of(moment: str, where: tzinfo) -> str:
    """The day an ISO moment falls on in `where`, as YYYY-MM-DD. A date
    with no time is that date; a moment with no zone is Spoolman's, so
    UTC; anything else is written as it is."""
    if not moment:
        return ""
    try:
        parsed = datetime.fromisoformat(moment)
    except ValueError:
        return moment
    if "T" not in moment and " " not in moment.strip():
        return parsed.date().isoformat()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(where).date().isoformat()


def number(value: float) -> str:
    """A number as Spoolman holds it: no thousands mark, no trailing
    ".0"."""
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def _written(column: Column, shown: Shown, where: tzinfo) -> str:
    if shown.date:
        return day_of(shown.date, where)
    if column.numeric and isinstance(shown.sort, (int, float)) and not isinstance(shown.sort, bool):
        return number(shown.sort)
    return shown.text


def _left(row: Row, spool: ShownSpool) -> str:
    """Grams, or what the line says instead: *full*, *not known*, or
    nothing for an Empty spool."""
    return number(spool.remaining) if spool.remaining is not None else spool.left


def fields(listing: FilamentList, where: tzinfo) -> list[Field]:
    """Every column the file can have, in the page's order."""
    by_key = {column.key: column for column in listing.every_column}

    def of_filament(key: str, heading: str = "") -> Field:
        column = by_key[key]
        return Field(heading or column.heading, lambda row, spool: _written(column, row.values[key], where))

    def of_spool(key: str, heading: str = "") -> Field:
        column = by_key[key]
        return Field(heading or column.heading, lambda row, spool: _written(column, spool.values[key], where))

    every = [
        of_filament("brand"),
        of_filament("name"),
        of_filament("material"),
        of_filament("color"),
        Field("Color hex", lambda row, spool: ",".join(row.colour_codes)),
        of_spool("format"),
        of_filament("diameter", "Diameter (mm)"),
        of_filament("weight", "Net weight (g)"),
        Field("State", lambda row, spool: spool.state),
        Field("Weight left (g)", _left),
        Field("Dry first", lambda row, spool: "Yes" if spool.dry else ""),
        of_spool("where"),
        of_spool("price"),
    ]
    every += [of_filament(c.key) for c in listing.every_column if c.key.startswith("filament.")]
    every += [of_spool(c.key) for c in listing.every_column if c.key.startswith("spool.")]
    every += [
        Field("Maker's page", lambda row, spool: row.maker_page),
        Field("Shop", lambda row, spool: spool.more.shop),
        Field("Date bought", lambda row, spool: day_of(spool.more.bought, where)),
        Field("First used", lambda row, spool: day_of(spool.more.opened, where)),
        Field("Emptied", lambda row, spool: day_of(spool.more.emptied, where)),
        Field("Filament comment", lambda row, spool: row.comment),
        Field("Spool comment", lambda row, spool: spool.more.comment),
    ]
    return every


def table(listing: FilamentList, rows: Iterable[Row], where: tzinfo) -> tuple[list[str], list[list[str]]]:
    """The headings and a line per spool of `rows`, less every column
    empty for all of them. With no spool, every heading stays: there is
    nothing to judge a column by."""
    every = fields(listing, where)
    body = [[field.value(row, spool) for field in every] for row in rows for spool in row.spools]
    keep = [i for i in range(len(every)) if any(line[i] for line in body)] if body else range(len(every))
    return [every[i].heading for i in keep], [[line[i] for i in keep] for line in body]


def csv_text(headings: list[str], body: list[list[str]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headings)
    writer.writerows(body)
    return out.getvalue()


def filename(day: date) -> str:
    """Named for the page and the day: `filaments-2026-12-04.csv`."""
    return f"filaments-{day.isoformat()}.csv"
