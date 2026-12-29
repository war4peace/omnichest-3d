"""The WebUI's themes.

A theme is one block of colour values in `static/style.css` and one entry
here. The account keeps the theme's name (`users.theme`, schema 63), with
no CHECK in the schema, so a theme added later needs no migration; NULL,
or a name since taken off this list, is *Same as this computer*, which
lets the browser follow the computer's own light or dark setting.
`tests/unit/test_themes.py` fails on an entry with no block, a block
with no entry, and a theme that does not name every value.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple


class Theme(NamedTuple):
    name: str
    label: str


#: In the order the top bar's menu lists them.
THEMES = (
    Theme("light", "Light"),
    Theme("dark", "Dark"),
    Theme("system", "Same as this computer"),
)

#: The theme of an account that has not chosen one, and of a page drawn
#: for no account (signing in, the first setup).
DEFAULT = "system"

_NAMES = frozenset(theme.name for theme in THEMES)


def is_theme(name: str) -> bool:
    return name in _NAMES


def theme_of(session: Mapping | None) -> str:
    """The theme a page is drawn in for this session's account."""
    if session is None:
        return DEFAULT
    try:
        name = session["theme"]
    except (KeyError, IndexError):
        return DEFAULT
    return name if name in _NAMES else DEFAULT


def stored(name: str) -> str | None:
    """What the account's column keeps for a chosen theme: nothing for the
    default, so an account that chose it reads as one that never chose."""
    return None if name == DEFAULT else name
