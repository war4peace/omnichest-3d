"""The models ticked on one pack page (architecture.md, "A selection"), and the
limits on what the page's selection bar does with them: download them as
one ZIP, or - with the helper - open them all in one slicer.

The browser holds the selection, per pack page (base.html), so what
arrives here is only the list of ids the page believed were ticked. A
model can have been deleted or moved to another pack since, and an id can
be typed into a URL, so each action takes what `read` finds IN THIS PACK
and leaves the rest out. Leaving one out is not an error: the dock's own
selection behaves the same way when a pack it named has gone.

A module of its own because both routes_library (the ZIP) and
routes_open (opening) use it, and routes_library already imports
routes_open.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from omnichest3d import library_db

#: The most models one ZIP of a selection holds. A pack or a folder has
#: its own ZIP for anything bigger, and a selection is ticked one model
#: at a time, with no "tick all". Also the number of rows one chunk of
#: the pack page draws, so without JavaScript - where only the ticks on
#: the page are sent - nobody can reach it.
MAX_ZIP = 200

#: The most models one Open hands a slicer: one launch carries them all.
#: The helper holds the same line itself, since the server only asks.
MAX_OPEN = 10

#: The most ticked models one Delete... deletes: a ZIP's, the most the
#: page draws at once without JavaScript. A folder has its own Delete
#: for more.
MAX_DELETE = MAX_ZIP

#: More ids than this is not a selection anybody ticked by hand, so it is
#: refused before the query, which binds one SQLite variable per id.
MAX_IDS = 1000


@dataclass(frozen=True)
class Selected:
    """What a list of ticked ids turned out to be."""

    #: The distinct ids asked for - the number the page's bar showed.
    requested: int
    #: The ones that are models of this pack, in path order.
    models: tuple[sqlite3.Row, ...]
    #: The ones that are not, or are no longer.
    stale: tuple[int, ...]

    def over(self, cap: int) -> bool:
        return len(self.models) > cap or self.requested > MAX_IDS


def read(conn: sqlite3.Connection, pack_id: int, ids: Iterable[int]) -> Selected:
    """The pack's models among `ids`. Duplicates count once; an absurd
    number of ids is not looked up at all (`Selected.over` says so)."""
    unique = list(dict.fromkeys(ids))
    if len(unique) > MAX_IDS:
        return Selected(requested=len(unique), models=(), stale=())
    models = tuple(library_db.list_pack_models_by_id(conn, pack_id, unique))
    found = {model["id"] for model in models}
    return Selected(
        requested=len(unique),
        models=models,
        stale=tuple(model_id for model_id in unique if model_id not in found),
    )
