"""The libraries one library is made of (schema 40): the rows. What they mean
- which are configured, which pack is in which, whether one is there at all -
is omnichest3d/library_folders.py's to say; this module only reads and writes
them."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from omnichest3d.library_db import handover
from omnichest3d.library_db.common import _now_iso, thumbnails_wait_sql

#: Where a library was named: in OMNICHEST_STL_OUT_PATH, or on the Settings page.
ORIGIN_ENVIRONMENT, ORIGIN_PAGE = "environment", "page"

def folder_of_path_sql(path: str) -> str:
    """SQL for the library a pack folder is in, where `path` is an SQL
    expression - a column, or `?`: the library whose path is the longest
    prefix of it. Compared as text, never resolved, because both sides are
    stored as configured. Not LIKE, which ignores case and reads `_` and
    `%` in a folder's name as wildcards. NULL when it is in none."""
    return (
        "(SELECT f.id FROM library_folders f "
        f"WHERE substr({path}, 1, length(f.path) + 1) = f.path || '/' "
        "ORDER BY length(f.path) DESC LIMIT 1)"
    )


#: A library's row, with whether its first reading waits for an admin's review
#: (schema 44) - the import's state, carried on the library because every pass
#: over the libraries and every page that draws one asks it.
_LIBRARY_ROW = (
    "SELECT f.*, EXISTS (SELECT 1 FROM library_imports li WHERE li.folder_id = f.id AND li.status = 'review') "
    "AS in_review FROM library_folders f"
)


def library_folder_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every library, set aside or not, oldest first."""
    return conn.execute(f"{_LIBRARY_ROW} ORDER BY f.id").fetchall()


def library_folder_row(conn: sqlite3.Connection, folder_id: int) -> sqlite3.Row | None:
    return conn.execute(f"{_LIBRARY_ROW} WHERE f.id = ?", (folder_id,)).fetchone()


def library_folder_row_at(conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    """The library whose path is exactly `path`, as configured."""
    return conn.execute(f"{_LIBRARY_ROW} WHERE f.path = ?", (path,)).fetchone()


def add_library_folder(
    conn: sqlite3.Connection, path: str, label: str, origin: str, added_by: int | None = None
) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO library_folders (path, label, origin, added_at, added_by) VALUES (?, ?, ?, ?, ?)",
            (path, label, origin, _now_iso(), added_by),
        )
    return cur.lastrowid


def set_library_folders_aside(conn: sqlite3.Connection, folder_ids: Iterable[int]) -> None:
    """Set aside, never deleted: their packs keep their rows."""
    folder_ids = list(folder_ids)
    with conn:
        conn.executemany(
            "UPDATE library_folders SET set_aside_at = ? WHERE id = ? AND set_aside_at IS NULL",
            [(_now_iso(), folder_id) for folder_id in folder_ids],
        )
        conn.executemany("DELETE FROM library_line WHERE folder_id = ?", [(folder_id,) for folder_id in folder_ids])


def bring_library_folders_back(conn: sqlite3.Connection, folder_ids: Iterable[int]) -> None:
    with conn:
        conn.executemany(
            "UPDATE library_folders SET set_aside_at = NULL WHERE id = ?", [(folder_id,) for folder_id in folder_ids]
        )


def claim_library_folders_for_environment(conn: sqlite3.Connection, folder_ids: Iterable[int]) -> None:
    """Libraries added on the Settings page whose path the variable now
    names too: the variable's from now on, so the page cannot remove them."""
    with conn:
        conn.executemany(
            "UPDATE library_folders SET origin = 'environment' WHERE id = ?", [(folder_id,) for folder_id in folder_ids]
        )


def set_library_folder_label(conn: sqlite3.Connection, folder_id: int, label: str) -> None:
    with conn:
        conn.execute("UPDATE library_folders SET label = ? WHERE id = ?", (label, folder_id))


def set_library_folder_share(conn: sqlite3.Connection, folder_id: int, address: str | None) -> None:
    """The share a library is on, as computers open it (schema 78), or
    None for none."""
    with conn:
        conn.execute("UPDATE library_folders SET share_address = ? WHERE id = ?", (address, folder_id))


def hold_library_folder_thumbnails(conn: sqlite3.Connection, folder_id: int, user_id: int | None) -> None:
    """An admin's hold on one library's thumbnails (schema 42). A library
    already held keeps the moment and the admin it was first held by."""
    with conn:
        conn.execute(
            "UPDATE library_folders SET thumbnails_held_at = ?, thumbnails_held_by = ? "
            "WHERE id = ? AND thumbnails_held_at IS NULL",
            (_now_iso(), user_id, folder_id),
        )


def switch_library_folder_name_rule(
    conn: sqlite3.Connection, folder_id: int, rule: str, on: bool, defaults: list[str]
) -> None:
    """One naming rule switched on or off for renaming a library's packs
    (schema 47), in one statement: read from the stored list - or from
    `defaults` while none is stored - and written back with this rule in it
    or out of it, so a switch pressed touches its own rule and no other an
    admin set meanwhile."""
    others = "SELECT value FROM json_each(COALESCE(name_rules, :defaults)) WHERE value != :rule"
    chosen = f"{others} UNION SELECT :rule" if on else others
    with conn:
        conn.execute(
            f"UPDATE library_folders SET name_rules = (SELECT json_group_array(value) FROM ({chosen})) "
            "WHERE id = :id",
            {"defaults": json.dumps(defaults), "rule": rule, "id": folder_id},
        )


def switch_library_folder_junk_kind(
    conn: sqlite3.Connection, folder_id: int, kind: str, on: bool, defaults: list[str]
) -> None:
    """One kind of junk switched on or off for a library (schema 52), in
    one statement, as a naming rule is: read from the stored list - or from
    `defaults` while none is stored - and written back with this kind in it
    or out of it, touching no other."""
    others = "SELECT value FROM json_each(COALESCE(junk_rules, :defaults)) WHERE value != :kind"
    chosen = f"{others} UNION SELECT :kind" if on else others
    with conn:
        conn.execute(
            f"UPDATE library_folders SET junk_rules = (SELECT json_group_array(value) FROM ({chosen})) "
            "WHERE id = :id",
            {"defaults": json.dumps(defaults), "kind": kind, "id": folder_id},
        )


def set_library_folder_modelless_packs(conn: sqlite3.Connection, folder_id: int, choice: str) -> None:
    """What happens to a library's packs holding no model: 'delete',
    'review' or 'keep' (schema 52)."""
    with conn:
        conn.execute("UPDATE library_folders SET modelless_packs = ? WHERE id = ?", (choice, folder_id))


def hold_every_library_folder_thumbnails(conn: sqlite3.Connection, user_id: int | None) -> None:
    """Every library's thumbnails held at once: the Import page's Pause. One
    held already keeps its moment and admin."""
    with conn:
        conn.execute(
            "UPDATE library_folders SET thumbnails_held_at = ?, thumbnails_held_by = ? "
            "WHERE thumbnails_held_at IS NULL",
            (_now_iso(), user_id),
        )


#: Released, and - when it was held - started now (schema 60), for the
#: order the backfill renders libraries in. A library not held keeps its
#: place: pressing Start over one already going does not send it back.
_RELEASE = (
    "UPDATE library_folders SET thumbnails_held_at = NULL, thumbnails_held_by = NULL, "
    "thumbnails_started_at = CASE WHEN thumbnails_held_at IS NULL THEN thumbnails_started_at ELSE ? END"
)


def release_library_folder_thumbnails(conn: sqlite3.Connection, folder_id: int) -> None:
    with conn:
        conn.execute(f"{_RELEASE} WHERE id = ?", (_now_iso(), folder_id))


def release_every_library_folder_thumbnails(conn: sqlite3.Connection) -> None:
    """Every library's thumbnails started at once: the Import page's
    button. Those started now share the moment, and render in the order
    they were added."""
    with conn:
        conn.execute(_RELEASE, (_now_iso(),))


def library_folders_to_render(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The libraries whose thumbnails the backfill renders, in the order
    it renders them: whose thumbnails do not wait (thumbnails_wait_sql:
    held, waiting for a review, or set aside), not forgotten - in the
    order their thumbnails were started, one never started when it was
    added."""
    return conn.execute(
        f"{_LIBRARY_ROW} WHERE NOT {thumbnails_wait_sql('f')} AND f.forgotten_at IS NULL "
        "ORDER BY COALESCE(f.thumbnails_started_at, f.added_at), f.id"
    ).fetchall()


def set_library_folder_name_rules(conn: sqlite3.Connection, folder_id: int, rules: list[str] | None) -> None:
    """The naming rules a library being added starts with; None is every
    rule, as a library no rule was switched for has them."""
    with conn:
        conn.execute(
            "UPDATE library_folders SET name_rules = ? WHERE id = ?",
            (None if rules is None else json.dumps(rules), folder_id),
        )


def mark_library_folder_forgotten(conn: sqlite3.Connection, folder_id: int, user_id: int | None) -> int:
    """The first step of forgetting a library (schema 43), before any of its
    packs goes: its imports deleted and the moment recorded, in one
    transaction. Imports first, so a forget cut off part-way leaves no
    import for the startup to resume - which would walk the share and bring
    every pack back. The totals its growth is drawn from go with them
    (schema 87): added again, it starts counting again. Returns how many
    imports went.

    Pressed again over a forget that was cut off, it keeps the first
    moment, as a hold does."""
    with conn:
        imports = conn.execute("DELETE FROM library_imports WHERE folder_id = ?", (folder_id,)).rowcount
        conn.execute("DELETE FROM library_totals WHERE folder_id = ?", (folder_id,))
        conn.execute("DELETE FROM library_line WHERE folder_id = ?", (folder_id,))
        conn.execute(
            "UPDATE library_folders SET forgotten_at = ?, forgotten_by = ? WHERE id = ? AND forgotten_at IS NULL",
            (_now_iso(), user_id, folder_id),
        )
    return imports


def clear_library_folder_forgotten(conn: sqlite3.Connection, folder_id: int) -> None:
    """The library's own import has started: it is walked again."""
    with conn:
        conn.execute(
            "UPDATE library_folders SET forgotten_at = NULL, forgotten_by = NULL "
            "WHERE id = ? AND forgotten_at IS NOT NULL",
            (folder_id,),
        )


def held_library_folders_of_run(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """The labels of the libraries a run filed new packs into whose
    thumbnails are held."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT f.label, f.id FROM packs p JOIN library_folders f ON f.id = p.folder_id "
            "WHERE p.run_id = ? AND f.thumbnails_held_at IS NOT NULL ORDER BY f.id",
            (run_id,),
        )
    ]


def bring_library_folder_back_as(conn: sqlite3.Connection, folder_id: int, origin: str, added_by: int | None) -> None:
    """A set-aside library named again on the Settings page: back, as the
    page's or the variable's."""
    with conn:
        conn.execute(
            "UPDATE library_folders SET set_aside_at = NULL, origin = ?, "
            "added_by = CASE WHEN ? = 'page' THEN ? ELSE added_by END WHERE id = ?",
            (origin, origin, added_by, folder_id),
        )


def delete_library_folder(conn: sqlite3.Connection, folder_id: int) -> None:
    """A library that holds no packs, removed for good - with the imports
    of it, which imported nothing that is still there. The caller has
    made sure it holds no packs; the foreign key refuses it otherwise."""
    with conn:
        conn.execute("DELETE FROM library_imports WHERE folder_id = ?", (folder_id,))
        conn.execute("DELETE FROM library_folders WHERE id = ?", (folder_id,))


def repoint_library_folder(
    conn: sqlite3.Connection, folder_id: int, path: str, *, origin: str, absorbing: int | None = None
) -> tuple[int, int]:
    """A library's share at a new container path, in one transaction: the
    library's own path, the path prefix of every pack in it, and of every
    print job under it. Ids do not change - they hold the library's id, not
    its path.

    `absorbing` is a library already recorded at `path` that holds no
    packs - the empty row `sync` makes when the variable names the share's
    new path - and goes, with its imports, so this one takes its place.
    A print recorded under both paths keeps the old row, which holds its
    history, renamed (handover.prints_follow). Returns (packs, print jobs)
    rewritten."""
    old = conn.execute("SELECT path FROM library_folders WHERE id = ?", (folder_id,)).fetchone()["path"]
    with conn:
        if absorbing is not None:
            conn.execute("DELETE FROM library_imports WHERE folder_id = ?", (absorbing,))
            conn.execute("DELETE FROM library_folders WHERE id = ?", (absorbing,))
        packs = conn.execute(
            "UPDATE packs SET stl_out_path = ? || substr(stl_out_path, ?) WHERE folder_id = ?",
            (path, len(old) + 1, folder_id),
        ).rowcount
        jobs = handover.prints_follow(conn, old, path)
        conn.execute(
            "UPDATE library_folders SET path = ?, origin = ?, set_aside_at = NULL, unavailable_since = NULL "
            "WHERE id = ?",
            (path, origin, folder_id),
        )
    return packs, jobs


def categories_by_library_folder(conn: sqlite3.Connection) -> dict[int, frozenset[str]]:
    """library id -> the categories its packs are in: which library "holds a
    category", for where a new pack goes. Off the database, as list_categories
    reads them."""
    found: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT folder_id, category FROM packs "
        "WHERE folder_id IS NOT NULL AND category IS NOT NULL AND category <> ''"
    ):
        found.setdefault(row[0], set()).add(row[1])
    return {folder_id: frozenset(categories) for folder_id, categories in found.items()}


def packs_waiting_for_a_library(conn: sqlite3.Connection) -> bool:
    """Whether a pack with no library has one to be given: a row written
    before its library was, or before schema 40. A pack outside every
    library has none, and is not waiting."""
    return bool(
        conn.execute(
            f"SELECT EXISTS (SELECT 1 FROM packs p WHERE p.folder_id IS NULL "
            f"AND {folder_of_path_sql('p.stl_out_path')} IS NOT NULL)"
        ).fetchone()[0]
    )


def give_packs_their_library(conn: sqlite3.Connection) -> int:
    """Every pack with no library, given the one its folder is in.
    Returns how many were given one."""
    with conn:
        cur = conn.execute(
            f"UPDATE packs SET folder_id = {folder_of_path_sql('packs.stl_out_path')} "
            f"WHERE folder_id IS NULL AND {folder_of_path_sql('packs.stl_out_path')} IS NOT NULL"
        )
    return cur.rowcount


def imports_without_a_library(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT EXISTS (SELECT 1 FROM library_imports WHERE folder_id IS NULL)").fetchone()[0] == 1


def give_imports_a_library(conn: sqlite3.Connection, folder_id: int) -> None:
    """Every import made before schema 40 was of the one library there
    was, which is the first."""
    with conn:
        conn.execute("UPDATE library_imports SET folder_id = ? WHERE folder_id IS NULL", (folder_id,))


def record_library_folder_state(
    conn: sqlite3.Connection, folder_id: int, *, read_only: bool, unavailable: bool
) -> bool:
    """What library_folders.state found. `unavailable_since` keeps the
    first moment it was found missing, and is cleared once it is back.
    `read_only` is kept as it was while the library is missing, when
    nothing could be learnt about it.

    Writes only what changed - every writer asks before it writes, and an
    unchanged answer is no reason for a write transaction. Returns whether
    the library has just been found writable after being read-only."""
    row = conn.execute(
        "SELECT read_only, unavailable_since FROM library_folders WHERE id = ?", (folder_id,)
    ).fetchone()
    if row is None:
        return False
    was_read_only, was_unavailable = bool(row["read_only"]), row["unavailable_since"] is not None
    now_read_only = was_read_only if unavailable else read_only
    if (now_read_only, unavailable) == (was_read_only, was_unavailable):
        return False
    with conn:
        conn.execute(
            "UPDATE library_folders SET read_only = ?, "
            "unavailable_since = CASE WHEN ? THEN COALESCE(unavailable_since, ?) ELSE NULL END "
            "WHERE id = ?",
            (int(now_read_only), int(unavailable), _now_iso(), folder_id),
        )
    return was_read_only and not now_read_only and not unavailable


def library_folder_of_pack(conn: sqlite3.Connection, pack_id: int) -> int | None:
    """The library a pack is in, by its id; None when it is in none, or
    the pack is gone."""
    row = conn.execute("SELECT folder_id FROM packs WHERE id = ?", (pack_id,)).fetchone()
    return None if row is None else row["folder_id"]


def pack_count_in_library_folder(conn: sqlite3.Connection, folder_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM packs WHERE folder_id = ?", (folder_id,)).fetchone()[0]


def pack_paths_in_library_folder(conn: sqlite3.Connection, folder_id: int) -> list[str]:
    """Where a library's packs are recorded, oldest first."""
    return [
        row[0] for row in conn.execute("SELECT stl_out_path FROM packs WHERE folder_id = ? ORDER BY id", (folder_id,))
    ]


def model_count_in_library_folder(conn: sqlite3.Connection, folder_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM models m JOIN packs p ON p.id = m.pack_id WHERE p.folder_id = ?", (folder_id,)
    ).fetchone()[0]
