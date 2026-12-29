"""Library imports (schema 34). The rows only;
execution/library_import.py runs an import and decides what its state
means for intake."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from omnichest3d.library_db.common import _now_iso


def _of_library(folder_id: int | None, column: str = "folder_id") -> tuple[str, tuple]:
    """A WHERE clause's condition and parameters for one library, or for
    every library when `folder_id` is None (schema 40)."""
    return ("1", ()) if folder_id is None else (f"{column} = ?", (folder_id,))


def start_import(
    conn: sqlite3.Connection,
    stages_json: str,
    started_by: int | None,
    folder_id: int | None = None,
    *,
    review_wanted: bool = False,
    unattended: bool = False,
    draw_thumbnails: bool = True,
    rename_packs: bool = False,
    cleanup_steps: Iterable[str] = (),
    packs_checked: int = 0,
) -> int:
    """`review_wanted`: a library's first reading, which stops after discovery
    for an admin's review (schema 44). It also holds the library's thumbnails,
    in the same transaction: the wizard's last step asks the admin to start
    them, and until they answer, an index left running overnight hands nothing
    to the backfill. A library already held keeps its hold's moment and admin.

    `unattended`: a library added with one press (schema 96), which stops for
    nothing. A hold an earlier reading left on its thumbnails is let go: the
    page said they are drawn once it is ready. Without `draw_thumbnails` they
    are held instead, until an admin starts them; `rename_packs` has the naming
    rules applied (schema 97), and `cleanup_steps` are the clean-up steps it
    runs by itself, by their keys (schema 98). `packs_checked` is how many packs
    the check before the press found (schema 99). A library in the line to be
    added leaves the line here."""
    assert not (review_wanted and unattended)
    with conn:
        cur = conn.execute(
            "INSERT INTO library_imports "
            "(started_at, status, stages, started_by, folder_id, review_wanted, unattended, rename_packs, "
            "cleanup_steps, packs_checked) VALUES (?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _now_iso(), stages_json, started_by, folder_id,
                int(review_wanted), int(unattended), int(unattended and rename_packs),
                ",".join(cleanup_steps) if unattended else "", packs_checked,
            ),
        )
        conn.execute("DELETE FROM library_line WHERE folder_id = ?", (folder_id,))
        if unattended and draw_thumbnails:
            conn.execute(
                "UPDATE library_folders SET thumbnails_held_at = NULL, thumbnails_held_by = NULL WHERE id = ?",
                (folder_id,),
            )
        if (review_wanted or (unattended and not draw_thumbnails)) and folder_id is not None:
            conn.execute(
                "UPDATE library_folders SET thumbnails_held_at = ?, thumbnails_held_by = ? "
                "WHERE id = ? AND thumbnails_held_at IS NULL",
                (_now_iso(), started_by, folder_id),
            )
    assert cur.lastrowid is not None
    return cur.lastrowid


def record_look(conn: sqlite3.Connection, folder_id: int, stages_json: str, started_at: str, *, after: int) -> bool:
    """A look through a library that has finished, recorded as the refresh
    it counts as, started by nobody. Written whole and only now: an import
    being read closes Prepare and Run, and one left `running` is resumed by
    the next start, neither of which a look may do. `after` is the import
    the look began after: with a later one, a refresh pressed meanwhile,
    this records nothing. Whether it did."""
    now = _now_iso()
    with conn:
        return bool(
            conn.execute(
                "INSERT INTO library_imports "
                "(started_at, finished_at, index_finished_at, status, stages, started_by, folder_id, review_wanted) "
                "SELECT ?, ?, ?, 'finished', ?, NULL, ?, 0 "
                "WHERE (SELECT MAX(id) FROM library_imports WHERE folder_id = ?) = ?",
                (started_at, now, now, stages_json, folder_id, folder_id, after),
            ).rowcount
        )


def review_import(conn: sqlite3.Connection, import_id: int, user_id: int | None) -> bool:
    """An admin's answer that the library read is the right one: the
    import may go on to its index. Only an import in review is answered,
    and a second answer keeps the first's moment and admin. Returns
    whether the import is in review and answered now."""
    with conn:
        conn.execute(
            "UPDATE library_imports SET reviewed_at = ?, reviewed_by = ? "
            "WHERE id = ? AND status = 'review' AND reviewed_at IS NULL",
            (_now_iso(), user_id, import_id),
        )
        row = conn.execute("SELECT status, reviewed_at FROM library_imports WHERE id = ?", (import_id,)).fetchone()
    return row is not None and row["status"] == "review" and row["reviewed_at"] is not None


def answer_import_thumbnails(conn: sqlite3.Connection, import_id: int, user_id: int | None) -> None:
    """The admin's answer to the wizard's last step (schema 45): Start them
    now or Hold them. A second answer keeps the first's moment and admin;
    what the answer did to the hold is the library's
    (hold_library_folder_thumbnails)."""
    with conn:
        conn.execute(
            "UPDATE library_imports SET thumbnails_answered_at = ?, thumbnails_answered_by = ? "
            "WHERE id = ? AND thumbnails_answered_at IS NULL",
            (_now_iso(), user_id, import_id),
        )


def answer_import_names(conn: sqlite3.Connection, import_id: int, user_id: int | None) -> None:
    """The admin's answer to the wizard's Pack names step (schema 47). A
    second answer keeps the first's moment and admin, as the thumbnails'
    does."""
    with conn:
        conn.execute(
            "UPDATE library_imports SET names_answered_at = ?, names_answered_by = ? "
            "WHERE id = ? AND names_answered_at IS NULL",
            (_now_iso(), user_id, import_id),
        )


def mark_library_ready(conn: sqlite3.Connection, import_id: int) -> bool:
    """The packs of a library added with one press can be browsed with
    their covers: viewers see them from now on, and the task list says so
    until an admin dismisses it. Once: a later call keeps the first's
    moment. Whether this call was the first."""
    with conn:
        return bool(
            conn.execute(
                "UPDATE library_imports SET ready_at = ? WHERE id = ? AND unattended = 1 AND ready_at IS NULL",
                (_now_iso(), import_id),
            ).rowcount
        )


def libraries_ready(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The libraries whose *ready* no admin has dismissed, the last first:
    each one's id and label, how many packs and models it holds now, and
    when it was ready."""
    return conn.execute(
        "SELECT f.id AS folder_id, f.label, li.ready_at, "
        "(SELECT COUNT(*) FROM packs p WHERE p.folder_id = f.id AND p.missing_since IS NULL) AS packs, "
        "(SELECT COUNT(*) FROM packs p JOIN models m ON m.pack_id = p.id "
        " WHERE p.folder_id = f.id AND p.missing_since IS NULL) AS models "
        "FROM library_imports li JOIN library_folders f ON f.id = li.folder_id "
        "WHERE li.ready_at IS NOT NULL AND li.ready_dismissed_at IS NULL AND f.set_aside_at IS NULL "
        "ORDER BY li.ready_at DESC"
    ).fetchall()


def dismiss_library_ready(conn: sqlite3.Connection, folder_id: int) -> None:
    with conn:
        conn.execute(
            "UPDATE library_imports SET ready_dismissed_at = ? "
            "WHERE folder_id = ? AND ready_at IS NOT NULL AND ready_dismissed_at IS NULL",
            (_now_iso(), folder_id),
        )


def library_folders_not_ready(conn: sqlite3.Connection) -> set[int]:
    """The libraries being added with one press that are not ready yet."""
    return {
        row[0]
        for row in conn.execute("SELECT folder_id FROM library_imports WHERE unattended = 1 AND ready_at IS NULL")
    }


def library_folders_in_review(conn: sqlite3.Connection) -> set[int]:
    """The libraries whose first reading waits for an admin's review."""
    return {row[0] for row in conn.execute("SELECT folder_id FROM library_imports WHERE status = 'review'")}


def latest_import(conn: sqlite3.Connection, folder_id: int | None = None) -> sqlite3.Row | None:
    """The last import of one library, or of any when `folder_id` is None."""
    where, params = _of_library(folder_id)
    return conn.execute(f"SELECT * FROM library_imports WHERE {where} ORDER BY id DESC LIMIT 1", params).fetchone()


def interrupted_import(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The import still marked running, of whichever library: at startup,
    the one a restart cut off. Only one runs at a time, so there is at
    most one."""
    return conn.execute(
        "SELECT * FROM library_imports WHERE status = 'running' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def an_import_has_indexed(conn: sqlite3.Connection, folder_id: int | None = None) -> bool:
    where, params = _of_library(folder_id)
    return conn.execute(
        f"SELECT 1 FROM library_imports WHERE index_finished_at IS NOT NULL AND {where} LIMIT 1", params
    ).fetchone() is not None


def an_import_has_finished(conn: sqlite3.Connection, folder_id: int, before: int | None = None) -> bool:
    """Whether the library has been added: an import of it has finished -
    one before the import `before`, when given. Its next import is a
    refresh, and its first, until one finishes, an adding. A forget takes
    its imports out, so it is added again."""
    return conn.execute(
        "SELECT 1 FROM library_imports WHERE status = 'finished' AND folder_id = ? AND id < ? LIMIT 1",
        (folder_id, before if before is not None else 2**62),
    ).fetchone() is not None


def finished_since(conn: sqlite3.Connection, folder_id: int, moment: str) -> bool:
    """Whether a refresh or a look of the library that began at `moment`
    or later has finished: what the watching of it is continuous since."""
    return conn.execute(
        "SELECT 1 FROM library_imports WHERE folder_id = ? AND status = 'finished' AND started_at >= ? LIMIT 1",
        (folder_id, moment),
    ).fetchone() is not None


def print_file_paths(conn: sqlite3.Connection, folder_id: int, suffixes: tuple[str, ...]) -> list[str]:
    """Where each file the index holds in the library's packs whose name
    ends in one of `suffixes` (lower case) is, sorted: a refresh's Print
    files stage, read from the index rather than a walk of the share.
    0.3 s over a library of 949,215 files."""
    if not suffixes:
        return []
    ends = " OR ".join("lower(f.relative_path) LIKE ?" for _ in suffixes)
    rows = conn.execute(
        "SELECT p.stl_out_path, f.relative_path FROM pack_files f JOIN packs p ON p.id = f.pack_id "
        f"WHERE p.folder_id = ? AND p.missing_since IS NULL AND ({ends})",
        (folder_id, *(f"%{suffix}" for suffix in suffixes)),
    ).fetchall()
    return sorted(f"{pack}/{relative}" for pack, relative in rows)


def save_import(
    conn: sqlite3.Connection,
    import_id: int,
    stages_json: str,
    *,
    status: str,
    stopped_reason: str | None = None,
    index_finished: bool = False,
) -> None:
    """Record where an import is. `index_finished` stamps the moment its
    content index stage finished - once, never cleared."""
    now = _now_iso()
    with conn:
        conn.execute(
            """
            UPDATE library_imports SET
                stages = ?,
                status = ?,
                stopped_reason = ?,
                stopped_at = CASE WHEN ? = 'failed' THEN ? END,
                finished_at = CASE WHEN ? = 'finished' THEN ? ELSE finished_at END,
                index_finished_at = CASE WHEN ? AND index_finished_at IS NULL THEN ? ELSE index_finished_at END
            WHERE id = ?
            """,
            (stages_json, status, stopped_reason, status, now, status, now, index_finished, now, import_id),
        )


def pause_import(conn: sqlite3.Connection, import_id: int) -> bool:
    """Record an admin's Pause at once, before the worker has reached the item
    boundary where it stops. A server killed in between then finds it paused,
    not running, and leaves it alone - the admin asked for it to stay stopped.
    Only a running import can be paused; returns whether this one was."""
    with conn:
        return bool(
            conn.execute(
                "UPDATE library_imports SET status = 'paused', stopped_reason = 'paused by an admin' "
                "WHERE id = ? AND status = 'running'",
                (import_id,),
            ).rowcount
        )


def count_unindexed_packs(conn: sqlite3.Connection, folder_id: int | None = None) -> int:
    where, params = _of_library(folder_id)
    return conn.execute(f"SELECT COUNT(*) FROM packs WHERE files_indexed_at IS NULL AND {where}", params).fetchone()[0]


def unindexed_model_bytes(conn: sqlite3.Connection, folder_id: int | None = None) -> int:
    """What the content index stage can expect to read, near enough: the
    model files of every pack not indexed yet. Images and instructions are
    not models, so it is a slight underestimate - good for a time left,
    not for a promise."""
    where, params = _of_library(folder_id, "p.folder_id")
    return conn.execute(
        "SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m JOIN packs p ON p.id = m.pack_id "
        f"WHERE p.files_indexed_at IS NULL AND {where}",
        params,
    ).fetchone()[0]
