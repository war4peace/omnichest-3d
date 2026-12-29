"""When each library is looked through and its clean-up checks run by
themselves (schema 94), and whether it is watched for changes (schema 95):
the choices an admin makes in its Library settings, and since when each of
the first two counts its hours.

`look_from` and `checks_from` are the moment the last turn was taken, or
the choice made: an hour that came before it is past. So an hour is used
once, and *Daily at 02:00* chosen in the afternoon begins that night.

`checked_state` is what the library held as its checks last ran, as one
digest (`library_held`): the checks run again only when it holds something
else."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass

from omnichest3d.library_db.common import _now_iso

NEVER = "never"
DAILY = "daily"
WEEKLY = "weekly"
MONTHLY = "monthly"
NIGHTLY = "nightly"


@dataclass(frozen=True)
class LibrarySchedule:
    """One library's choices: the defaults are the starting values, and
    the schema's."""

    look_every: str = WEEKLY
    #: Monday is 0, as datetime.weekday() has it.
    look_weekday: int = 6
    #: 1 to 28, which every month has.
    look_monthday: int = 1
    look_hour: int = 2
    checks_every: str = NIGHTLY
    checks_hour: int = 3
    #: None for a library no schedule was made for yet.
    look_from: str | None = None
    checks_from: str | None = None
    checked_state: str | None = None
    #: Whether it is watched for changes: on from the start.
    watched: bool = True


_CHOICES = ("look_every", "look_weekday", "look_monthday", "look_hour", "checks_every", "checks_hour")


def library_schedule(conn: sqlite3.Connection, folder_id: int) -> LibrarySchedule:
    row = conn.execute(
        f"SELECT {', '.join(_CHOICES)}, look_from, checks_from, checked_state, watched "
        "FROM library_schedules WHERE folder_id = ?",
        (folder_id,),
    ).fetchone()
    return LibrarySchedule() if row is None else LibrarySchedule(**{**dict(row), "watched": bool(row["watched"])})


def give_libraries_a_schedule(conn: sqlite3.Connection) -> None:
    """A row for each library that has none, its hours counted from now:
    neither a library just added nor an install just updated starts a turn
    for an hour already past. Writes nothing when each has one."""
    missing = "SELECT id FROM library_folders WHERE id NOT IN (SELECT folder_id FROM library_schedules)"
    if conn.execute(f"{missing} LIMIT 1").fetchone() is None:
        return
    now = _now_iso()
    with conn:
        conn.execute(
            f"INSERT INTO library_schedules (folder_id, look_from, checks_from) SELECT id, ?, ? FROM ({missing})",
            (now, now),
        )


def choose_library_look(
    conn: sqlite3.Connection,
    folder_id: int,
    *,
    every: str,
    hour: int | None = None,
    weekday: int | None = None,
    monthday: int | None = None,
) -> None:
    """The *Full look* line, as it was saved. What the line did not show,
    a month's day beside *Weekly*, keeps its value (None)."""
    _choose(
        conn, folder_id, "look_from",
        look_every=every, look_hour=hour, look_weekday=weekday, look_monthday=monthday,
    )


def choose_library_checks(conn: sqlite3.Connection, folder_id: int, *, every: str, hour: int | None = None) -> None:
    """The *Clean-up checks* line, as it was saved."""
    _choose(conn, folder_id, "checks_from", checks_every=every, checks_hour=hour)


def _choose(conn: sqlite3.Connection, folder_id: int, since: str, **choices) -> None:
    give_libraries_a_schedule(conn)
    chosen = {column: value for column, value in choices.items() if value is not None}
    sets = ", ".join(f"{column} = :{column}" for column in chosen)
    with conn:
        conn.execute(
            f"UPDATE library_schedules SET {sets}, {since} = :now WHERE folder_id = :folder_id",
            {**chosen, "now": _now_iso(), "folder_id": folder_id},
        )


def choose_library_watched(conn: sqlite3.Connection, folder_id: int, watched: bool) -> None:
    """The *Watch for changes* line, as it was saved."""
    give_libraries_a_schedule(conn)
    with conn:
        conn.execute("UPDATE library_schedules SET watched = ? WHERE folder_id = ?", (int(watched), folder_id))


def take_library_look(conn: sqlite3.Connection, folder_id: int) -> None:
    """The look's hour is used: whatever comes of it, the next is the
    schedule's next."""
    with conn:
        conn.execute("UPDATE library_schedules SET look_from = ? WHERE folder_id = ?", (_now_iso(), folder_id))


def take_library_checks(conn: sqlite3.Connection, folder_id: int) -> None:
    """As take_library_look, for the checks."""
    with conn:
        conn.execute("UPDATE library_schedules SET checks_from = ? WHERE folder_id = ?", (_now_iso(), folder_id))


def give_back_library_checks(conn: sqlite3.Connection, folder_id: int, since: str) -> None:
    """The checks did not come to their end, for no fault of theirs: the
    hour they began for counts again."""
    with conn:
        conn.execute("UPDATE library_schedules SET checks_from = ? WHERE folder_id = ?", (since, folder_id))


def library_held(conn: sqlite3.Connection, folder_id: int) -> str:
    """What a library holds, as one digest: each pack and its folder, each
    file the index has with its size and date, and what counts as junk
    there. The same twice means that the checks would find what they
    found. About a second for 900,000 files."""
    held = hashlib.sha256()
    for query in (
        "SELECT junk_rules, modelless_packs FROM library_folders WHERE id = ?",
        "SELECT id, stl_out_path, missing_since IS NULL FROM packs WHERE folder_id = ? ORDER BY id",
        "SELECT f.pack_id, f.relative_path, f.size_bytes, f.mtime_ns FROM packs p "
        "CROSS JOIN pack_files f ON f.pack_id = p.id WHERE p.folder_id = ? ORDER BY p.id, f.relative_path",
    ):
        for row in conn.execute(query, (folder_id,)):
            held.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
        held.update(b"\0")
    return held.hexdigest()


def has_a_schedule(conn: sqlite3.Connection, folder_id: int) -> bool:
    return conn.execute("SELECT 1 FROM library_schedules WHERE folder_id = ?", (folder_id,)).fetchone() is not None


def record_library_checked(conn: sqlite3.Connection, folder_id: int, held: str) -> None:
    """Every clean-up check of the library ran to its end, by a refresh or
    at night, over what it `held` as they began."""
    with conn:
        conn.execute(
            "UPDATE library_schedules SET checked_state = ?, checked_at = ? WHERE folder_id = ?",
            (held, _now_iso(), folder_id),
        )
