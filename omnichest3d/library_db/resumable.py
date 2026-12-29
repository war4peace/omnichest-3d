"""The long jobs that resume after a restart (schema 39): one row per job
owed work. The import keeps its own state in library_imports; this is for
the ones that have no table of their own - the thumbnail backfill, today."""

from __future__ import annotations

import sqlite3

from omnichest3d.library_db.common import _now_iso

#: A row's two states.
RUNNING_JOB, PAUSED_JOB = "running", "paused"


def resumable_job_state(conn: sqlite3.Connection, name: str) -> str | None:
    """'running' (start it again at startup), 'paused' (an admin's), or
    None - nothing owed."""
    row = conn.execute("SELECT state FROM resumable_jobs WHERE name = ?", (name,)).fetchone()
    return None if row is None else row[0]


def set_resumable_job_state(
    conn: sqlite3.Connection, name: str, state: str, updated_by: int | None = None
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO resumable_jobs (name, state, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at, "
            "updated_by = excluded.updated_by",
            (name, state, _now_iso(), updated_by),
        )


def forget_resumable_job(conn: sqlite3.Connection, name: str) -> None:
    """Nothing owed anymore: the job finished its list, or failed."""
    with conn:
        conn.execute("DELETE FROM resumable_jobs WHERE name = ?", (name,))
