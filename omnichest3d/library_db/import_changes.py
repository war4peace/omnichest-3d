"""What adding a library changed on its share (schemas 97 and 98). One row
a change. Kept with the import, and gone with it when the library is
forgotten.

A pack's rename is written in the transaction that records the rename
itself. Every other change is made on the share alone, which has no
transaction: its row is written first and settled once the change is made
(omnichest3d/change_list.py), so the list never misses one a restart cut
off after. A row not settled is on no list; the next leg of the import
looks at the share and settles or drops it.

Paths are inside the library, so a library given a new path keeps its
list."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from omnichest3d.change_list import PACK
from omnichest3d.library_db.common import _now_iso

#: The step a change is made by: this one, or a clean-up step's key.
NAMES = "names"


@dataclass(frozen=True)
class Change:
    import_id: int
    step: str
    action: str
    path: str
    #: What it is called now, for a rename or a move.
    became: str | None
    reason: str
    kind: str = PACK
    size_bytes: int = 0


def note(conn: sqlite3.Connection, change: Change, pack_id: int | None, *, settled: bool = True) -> int:
    """Inside the caller's transaction, if there is one. The row's id."""
    cur = conn.execute(
        "INSERT INTO import_changes "
        "(import_id, changed_at, step, action, pack_id, path, became, reason, kind, size_bytes, settled) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            change.import_id, _now_iso(), change.step, change.action, pack_id, change.path, change.became,
            change.reason, change.kind, change.size_bytes, int(settled),
        ),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def settle(conn: sqlite3.Connection, change_id: int, size_bytes: int | None = None) -> None:
    """The change was made."""
    conn.execute(
        "UPDATE import_changes SET settled = 1, size_bytes = COALESCE(?, size_bytes) WHERE id = ?",
        (size_bytes, change_id),
    )


def drop(conn: sqlite3.Connection, change_id: int) -> None:
    """The change was not made."""
    conn.execute("DELETE FROM import_changes WHERE id = ?", (change_id,))


def unsettled_changes(conn: sqlite3.Connection, import_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM import_changes WHERE import_id = ? AND settled = 0 ORDER BY id", (import_id,)
    ).fetchall()


def import_change_count(conn: sqlite3.Connection, import_id: int, step: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM import_changes WHERE import_id = ? AND step = ? AND settled = 1", (import_id, step)
    ).fetchone()[0]


@dataclass(frozen=True)
class Tally:
    """One step's changes of one sort."""

    step: str
    action: str
    kind: str
    count: int
    size_bytes: int


_TALLY = "SELECT step, action, kind, COUNT(*), SUM(size_bytes) FROM import_changes WHERE settled = 1 AND "


def import_change_tallies(conn: sqlite3.Connection, import_id: int) -> list[Tally]:
    """What an import changed so far, by step, action and kind."""
    return [Tally(*row) for row in conn.execute(_TALLY + "import_id = ? GROUP BY 1, 2, 3", (import_id,))]


_OF_LIBRARY = "import_id IN (SELECT id FROM library_imports WHERE folder_id = ?)"


def library_change_tallies(conn: sqlite3.Connection, folder_id: int) -> list[Tally]:
    """What adding the library changed, by step, action and kind."""
    return [Tally(*row) for row in conn.execute(f"{_TALLY}{_OF_LIBRARY} GROUP BY 1, 2, 3", (folder_id,))]


def library_changes(
    conn: sqlite3.Connection, folder_id: int, *, limit: int = -1, offset: int = 0
) -> list[sqlite3.Row]:
    """The changes, step after step as they were made, each step's by
    path; every one without a `limit`."""
    return conn.execute(
        f"SELECT c.* FROM import_changes c JOIN ("
        f"SELECT step, MIN(id) AS began FROM import_changes WHERE {_OF_LIBRARY} GROUP BY step"
        f") s ON s.step = c.step WHERE c.settled = 1 AND c.{_OF_LIBRARY} "
        "ORDER BY s.began, c.path COLLATE NOCASE, c.id LIMIT ? OFFSET ?",
        (folder_id, folder_id, limit, offset),
    ).fetchall()
