"""When each of a library's clean-up steps last acted, and when one was
skipped (schema 64), and when it last ran to its end (schema 68). A
step's record says when it was last looked at; nothing said when its
action ran, which an earlier step's look needs - an action changes what
every later step would find - nor that it was skipped, which is kept until
its next look.

`step` is the step's key in webui/cleanup.py, unchecked by the schema
as a theme's name is: the steps are a list in the code."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from omnichest3d.library_db.common import _now_iso


@dataclass(frozen=True)
class CleanupMarks:
    acted_at: str | None = None
    skipped_at: str | None = None
    #: When its action last ran to its end, not stopped and not failed
    #: (schema 68): the Libraries tab's *Run*.
    ran_at: str | None = None


def cleanup_marks(conn: sqlite3.Connection, folder_id: int) -> dict[str, CleanupMarks]:
    """Each step's marks for one library, by step; a step with none is not here."""
    return {
        row[0]: CleanupMarks(row[1], row[2], row[3])
        for row in conn.execute(
            "SELECT step, acted_at, skipped_at, ran_at FROM library_cleanup WHERE folder_id = ?", (folder_id,)
        )
    }


def mark_cleanup_acted(
    conn: sqlite3.Connection, folder_id: int, step: str, at: str | None = None, *, finished: bool = False
) -> None:
    """A step's action ran - to its end or not: either way the library
    changed. Its skip goes with it: an action is no skip. `finished` -
    it ran to its end, neither stopped nor failed - makes it the step's
    last successful run too."""
    at = at or _now_iso()
    with conn:
        conn.execute(
            "INSERT INTO library_cleanup (folder_id, step, acted_at, skipped_at, ran_at) VALUES (?, ?, ?, NULL, ?) "
            "ON CONFLICT(folder_id, step) DO UPDATE SET acted_at = excluded.acted_at, skipped_at = NULL, "
            "ran_at = coalesce(excluded.ran_at, library_cleanup.ran_at)",
            (folder_id, step, at, at if finished else None),
        )


def mark_cleanup_skipped(conn: sqlite3.Connection, folder_id: int, step: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO library_cleanup (folder_id, step, skipped_at) VALUES (?, ?, ?) "
            "ON CONFLICT(folder_id, step) DO UPDATE SET skipped_at = excluded.skipped_at",
            (folder_id, step, _now_iso()),
        )
