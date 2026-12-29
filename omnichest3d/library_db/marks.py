"""Favourites, the shared wishlist, and the bulk writes behind them.

`fav:` is per-user and `wish:` is everybody's, which is the whole reason
the two are not one flag (architecture.md, "Print technology, printed
status, marks").
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence



from omnichest3d.library_db.common import _chunked, _now_iso


def add_mark(
    conn: sqlite3.Connection, user_id: int, kind: str, *, pack_id: int | None = None, model_id: int | None = None
) -> None:
    if (pack_id is None) == (model_id is None):
        raise ValueError("add_mark requires exactly one of pack_id or model_id")
    with conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO user_marks (user_id, kind, pack_id, model_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, kind, pack_id, model_id, _now_iso()),
        )


def toggle_mark(
    conn: sqlite3.Connection, user_id: int, kind: str, *, pack_id: int | None = None, model_id: int | None = None
) -> bool:
    """Returns the new state: True if now marked, False if now unmarked."""
    if (pack_id is None) == (model_id is None):
        raise ValueError("toggle_mark requires exactly one of pack_id or model_id")
    if pack_id is not None:
        existing = conn.execute(
            "SELECT 1 FROM user_marks WHERE user_id = ? AND kind = ? AND pack_id = ?", (user_id, kind, pack_id)
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT 1 FROM user_marks WHERE user_id = ? AND kind = ? AND model_id = ?", (user_id, kind, model_id)
        ).fetchone()

    if existing:
        remove_mark(conn, user_id, kind, pack_id=pack_id, model_id=model_id)
        return False
    add_mark(conn, user_id, kind, pack_id=pack_id, model_id=model_id)
    return True


def set_pack_marks(
    conn: sqlite3.Connection, user_id: int, kind: str, pack_ids: Sequence[int], *, marked: bool
) -> int:
    """Add or remove one kind of mark on a whole selection of packs, in
    ONE transaction, and return how many packs it actually applied to.

    Not a loop over add_mark/remove_mark: each of those opens its own
    transaction, so a selection of two hundred would take two hundred
    write locks - and would leave the library half-marked if the
    ninetieth failed.

    **Ids that name no pack are dropped, not an error.** A selection is
    held in the browser across filters and page loads, so it can easily
    outlive one of the packs in it - a merge consumes four ids and makes
    a fifth. Failing the whole action because one member has since gone
    would punish the reader for the only thing they could not have
    known.
    """
    ids = list(dict.fromkeys(pack_ids))
    if not ids:
        return 0
    applied = 0
    now = _now_iso()
    with conn:
        for chunk in _chunked(ids):
            placeholders = ",".join("?" * len(chunk))
            live = [row[0] for row in conn.execute(f"SELECT id FROM packs WHERE id IN ({placeholders})", chunk)]
            if not live:
                continue
            applied += len(live)
            if marked:
                conn.executemany(
                    "INSERT OR IGNORE INTO user_marks (user_id, kind, pack_id, model_id, created_at) "
                    "VALUES (?, ?, ?, NULL, ?)",
                    [(user_id, kind, pack_id, now) for pack_id in live],
                )
            else:
                conn.execute(
                    f"DELETE FROM user_marks WHERE user_id = ? AND kind = ? "
                    f"AND pack_id IN ({','.join('?' * len(live))})",
                    [user_id, kind, *live],
                )
    return applied


def remove_mark(
    conn: sqlite3.Connection, user_id: int, kind: str, *, pack_id: int | None = None, model_id: int | None = None
) -> None:
    if (pack_id is None) == (model_id is None):
        raise ValueError("remove_mark requires exactly one of pack_id or model_id")
    with conn:
        if pack_id is not None:
            conn.execute(
                "DELETE FROM user_marks WHERE user_id = ? AND kind = ? AND pack_id = ?",
                (user_id, kind, pack_id),
            )
        else:
            conn.execute(
                "DELETE FROM user_marks WHERE user_id = ? AND kind = ? AND model_id = ?",
                (user_id, kind, model_id),
            )
