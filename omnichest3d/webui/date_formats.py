"""How a page writes a date.

The server sends each date as ISO in a `<time datetime>`, and base.html's
script writes it for the reader. No page can read the Windows region
format: Chrome and Edge write a date by the browser's language, so an
English (US) browser writes 9/24/2026. Each account chooses: as the
browser does (the default, how every page wrote dates before), or one of
the patterns below, a time with it in 24-hour form (13:39).

The account keeps the name (`users.date_format`, schema 66), unchecked by
the schema, as a theme's is: NULL, or a name since taken off this list,
is the browser's. base.html's script knows each name's pattern.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple


class DateFormat(NamedTuple):
    name: str
    label: str


#: In the order the top bar's menu lists them; each pattern's label is
#: 24 September 2026 written in it.
FORMATS = (
    DateFormat("browser", "This browser's"),
    DateFormat("dd.mm.yyyy", "24.09.2026"),
    DateFormat("dd/mm/yyyy", "24/09/2026"),
    DateFormat("yyyy-mm-dd", "2026-09-24"),
)

DEFAULT = "browser"

_NAMES = frozenset(f.name for f in FORMATS)


def is_format(name: str) -> bool:
    return name in _NAMES


def format_of(session: Mapping | None) -> str:
    """The date format a page is written in for this session's account."""
    if session is None:
        return DEFAULT
    try:
        name = session["date_format"]
    except (KeyError, IndexError):
        return DEFAULT
    return name if name in _NAMES else DEFAULT


def stored(name: str) -> str | None:
    """What the account's column keeps: nothing for the default."""
    return None if name == DEFAULT else name
