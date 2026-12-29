"""The libraries waiting to be added (schema 99). The rows only;
webui/library_line.py starts the first one's adding when it can.

A row holds what the press of *Add library* chose, until the adding has a
row of its own in library_imports, which takes it over in one transaction
(start_import)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from omnichest3d.library_db.common import _now_iso


@dataclass(frozen=True)
class InLine:
    folder_id: int
    asked_at: str
    asked_by: int | None
    draw_thumbnails: bool = True
    rename_packs: bool = False
    cleanup_steps: tuple[str, ...] = ()
    #: How many packs the check before the press found.
    packs_checked: int = 0


def join_line(
    conn: sqlite3.Connection,
    folder_id: int,
    asked_by: int | None,
    *,
    draw_thumbnails: bool = True,
    rename_packs: bool = False,
    cleanup_steps: Iterable[str] = (),
    packs_checked: int = 0,
) -> None:
    """Pressed again, a library keeps its place and takes the later
    press's choices."""
    with conn:
        conn.execute(
            "INSERT INTO library_line "
            "(folder_id, asked_at, asked_by, draw_thumbnails, rename_packs, cleanup_steps, packs_checked) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(folder_id) DO UPDATE SET asked_by = excluded.asked_by, "
            "draw_thumbnails = excluded.draw_thumbnails, rename_packs = excluded.rename_packs, "
            "cleanup_steps = excluded.cleanup_steps, packs_checked = excluded.packs_checked",
            (
                folder_id, _now_iso(), asked_by, int(draw_thumbnails), int(rename_packs),
                ",".join(cleanup_steps), packs_checked,
            ),
        )


def leave_line(conn: sqlite3.Connection, folder_id: int) -> bool:
    """Whether it was in the line."""
    with conn:
        return bool(conn.execute("DELETE FROM library_line WHERE folder_id = ?", (folder_id,)).rowcount)


def adding_line(conn: sqlite3.Connection) -> list[InLine]:
    """The first to be added first."""
    return [
        InLine(
            row["folder_id"], row["asked_at"], row["asked_by"], bool(row["draw_thumbnails"]),
            bool(row["rename_packs"]), tuple(filter(None, row["cleanup_steps"].split(","))), row["packs_checked"],
        )
        for row in conn.execute(
            "SELECT l.* FROM library_line l JOIN library_folders f ON f.id = l.folder_id "
            "WHERE f.set_aside_at IS NULL ORDER BY l.asked_at, l.folder_id"
        )
    ]


#: Each library's last import, of the libraries on the list, when it is an
#: adding started with one press.
_LAST_ADDINGS = (
    "SELECT li.*, f.label FROM library_imports li JOIN library_folders f ON f.id = li.folder_id "
    "WHERE f.set_aside_at IS NULL AND li.unattended = 1 "
    "AND li.id = (SELECT MAX(id) FROM library_imports WHERE folder_id = li.folder_id) "
)


def addings_left_at(conn: sqlite3.Connection, status: str) -> list[sqlite3.Row]:
    """The libraries added with one press whose adding stands at `status`,
    each with its label, less those in the line to go on."""
    return conn.execute(
        _LAST_ADDINGS + "AND li.status = ? AND f.id NOT IN (SELECT folder_id FROM library_line) ORDER BY li.id",
        (status,),
    ).fetchall()
