"""The Settings page's saved values (schema 35). The rows only;
omnichest3d/settings.py says what each setting is, how it is parsed, and
what it falls back to when nothing is saved."""

from __future__ import annotations

import json
import sqlite3

from omnichest3d.library_db.common import _now_iso

#: The `meta` key of the warnings an admin dismissed.
WARNINGS_DISMISSED = "warnings_dismissed"

#: The `meta` keys of when a change in each watched library was last read,
#: each followed by the library's id.
CHANGE_READ_PREFIX = "library_change_read_"


def get_setting(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    """The saved row, or None when it was never saved."""
    return conn.execute("SELECT key, value FROM settings WHERE key = ?", (key,)).fetchone()


def saved_settings(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Every saved row, by key, in one read - for applying them all."""
    return {row["key"]: row for row in conn.execute("SELECT key, value FROM settings")}


def set_setting(conn: sqlite3.Connection, key: str, value: str, *, user_id: int | None) -> None:
    with conn:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at, "
            "updated_by = excluded.updated_by",
            (key, value, _now_iso(), user_id),
        )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """A value the tool keeps for itself in the library's `meta` table: the
    daily backup's last copy and last failure, beside `store_id` and the
    schema's own."""
    row = conn.execute("SELECT value FROM main.meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def dismissed_warnings(conn: sqlite3.Connection) -> dict[str, str]:
    """The top bar's warnings an admin dismissed: each key, and which time
    it was (webui/tool_warnings.py)."""
    return json.loads(get_meta(conn, WARNINGS_DISMISSED) or "{}")


def save_dismissed_warnings(conn: sqlite3.Connection, dismissed: dict[str, str]) -> None:
    set_meta(conn, WARNINGS_DISMISSED, json.dumps(dismissed))


def change_read_at(conn: sqlite3.Connection, folder_id: int) -> str | None:
    """When something that changed in a watched library was last read, a
    restart of the server or not; None where nothing has been."""
    return get_meta(conn, f"{CHANGE_READ_PREFIX}{folder_id}")


def record_change_read(conn: sqlite3.Connection, folder_id: int) -> None:
    set_meta(conn, f"{CHANGE_READ_PREFIX}{folder_id}", _now_iso())


def forget_meta(conn: sqlite3.Connection, key: str) -> None:
    with conn:
        conn.execute("DELETE FROM main.meta WHERE key = ?", (key,))


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO main.meta (key, value) VALUES (?, ?)", (key, value))
