"""Packs moved to another library, a move at a time (schemas 104 and 106). The
rows only; execution/move_packs.py moves the packs.

A move is a list the database keeps, so that a restart, a Pause and the
moves ahead of it in the line lose nothing: which library its packs go to,
and of each pack what it was called, whether it has moved, and why it stays.
The packs of a move are gone through in the order they were asked for, and
the moves in the order they were pressed.

It is also the journal of the pack in hand. A share has no transactions, so
what is about to be done with a pack's folders is written here first
(`begin_step`), and the row of the pack takes its new place in the same
transaction as the step that lets the old folder be deleted (`pack_has_moved`):
no stop of the server can leave the one without the other.

A move of whole categories has two things more: the folders in them that were no
packs yet, which the move makes packs first (`to_read`), and the category folders
that it empties, which are then removed (`pack_move_folders`).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from omnichest3d.library_db.common import _now_iso, keep_pack_size

#: A move's states. A `running` one is started again after a restart; a
#: `paused` one waits for an admin, and so do the moves behind it.
MOVE_WAITING, MOVE_RUNNING, MOVE_PAUSED = "waiting", "running", "paused"
MOVE_FINISHED, MOVE_STOPPED = "finished", "stopped"
_ENDED = (MOVE_FINISHED, MOVE_STOPPED)

#: A pack's states in its move.
PACK_WAITS, PACK_MOVED, PACK_STAYS = "waiting", "moved", "stays"

#: And those of a category folder that a move empties.
FOLDER_WAITS, FOLDER_REMOVED, FOLDER_STAYS = "waiting", "removed", "stays"

#: What is being done with a pack's folders. "" for nothing: the pack waits,
#: or its move is over. A copy is made; the copy and the old folder change
#: places; the old folder, under its hidden name, is deleted.
STEP_COPY, STEP_EXCHANGE, STEP_DELETE = "copy", "exchange", "delete"

#: A file's size and modification time, in nanoseconds.
Stamp = tuple[int, int]

#: What the tool's own pictures add to each model of a pack, in bytes. They
#: are not in the content index, so not in `packs.size_bytes`: 54 kB for a
#: model of a real library, a fifth of a percent of its packs.
PREVIEW_BYTES = 64_000

#: How many moves that have ended are kept, for their pages.
KEPT_MOVES = 50


@dataclass(frozen=True)
class PackMove:
    id: int
    to_folder_id: int
    category: str | None
    state: str
    paused_for: str
    asked_at: str
    asked_by: int | None
    started_at: str | None
    ended_at: str | None


@dataclass(frozen=True)
class MovePack:
    """One pack of a move."""

    id: int
    pack_id: int | None
    name: str
    from_folder_id: int | None
    from_category: str | None
    new_name: str | None
    size_bytes: int
    state: str
    note: str
    #: The path of a folder that is no pack yet; None for a pack.
    to_read: str | None


@dataclass(frozen=True)
class FolderToRead:
    """A folder of a category that is no pack yet, asked to move as one."""

    path: str
    from_folder_id: int
    from_category: str
    #: The name chosen for it in the other library, None for the one it has.
    new_name: str | None
    size_bytes: int

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class MoveFolder:
    """A category folder that a move empties: the library it is in, and its
    name there."""

    id: int
    folder_id: int
    category: str
    state: str


@dataclass(frozen=True)
class MoveCounts:
    """How far a move is, by its packs and by their size."""

    packs: int
    moved: int
    stays: int
    #: Those that moved and left something to say.
    noted: int
    size_bytes: int
    #: The size of the packs that wait no longer.
    settled_bytes: int

    @property
    def settled(self) -> int:
        return self.moved + self.stays

    @property
    def waits(self) -> int:
        return self.packs - self.settled


@dataclass(frozen=True)
class PackInLine:
    """A pack that a move in the line has not come to: the name and the
    category it gets there, but for what is done to the pack until then."""

    pack_id: int | None
    to_folder_id: int
    category: str | None
    name: str
    #: The path of a folder that is no pack yet; None for a pack.
    to_read: str | None


@dataclass(frozen=True)
class PackStep:
    """What a pack's move has in hand."""

    id: int
    move_id: int
    pack_id: int | None
    name: str
    to_folder_id: int
    step: str
    from_path: str
    #: None for a rename, on one disk: nothing is copied.
    copy_path: str | None
    to_path: str
    old_path: str | None
    #: Each file copied, by its path inside the pack, with the size and the
    #: date it had. Empty until the copy is whole.
    copied: dict[str, Stamp]


def _move(row: sqlite3.Row) -> PackMove:
    return PackMove(**{key: row[key] for key in PackMove.__annotations__})


def _pack(row: sqlite3.Row) -> MovePack:
    return MovePack(**{key: row[key] for key in MovePack.__annotations__})


def ask_pack_move(
    conn: sqlite3.Connection,
    packs: Iterable[tuple[int, str | None]],
    to_folder_id: int,
    *,
    category: str | None = None,
    asked_by: int | None = None,
    to_read: Iterable[FolderToRead] = (),
    emptied: Iterable[tuple[int, str]] = (),
) -> int:
    """A move put in the line: each pack by its id with the name chosen for
    it in the other library, None for the one it has. A pack whose row is
    gone is left out. Of a move of whole categories, `to_read` are the folders
    in them that are no packs yet, and `emptied` the category folders to remove
    when they are empty, each by its library and its name. Returns the move's
    id."""
    with conn:
        move_id = conn.execute(
            "INSERT INTO pack_moves (to_folder_id, category, asked_at, asked_by) VALUES (?, ?, ?, ?)",
            (to_folder_id, category, _now_iso(), asked_by),
        ).lastrowid
        conn.executemany(
            "INSERT INTO pack_move_packs (move_id, pack_id, name, from_folder_id, from_category, new_name, size_bytes) "
            f"SELECT ?, p.id, p.display_name, p.folder_id, p.category, ?, {_SIZE_SQL} FROM packs p WHERE p.id = ?",
            [(move_id, new_name, pack_id) for pack_id, new_name in packs],
        )
        conn.executemany(
            "INSERT INTO pack_move_packs (move_id, name, from_folder_id, from_category, new_name, size_bytes, to_read) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (move_id, one.name, one.from_folder_id, one.from_category, one.new_name, one.size_bytes, one.path)
                for one in to_read
            ],
        )
        conn.executemany(
            "INSERT INTO pack_move_folders (move_id, folder_id, category) VALUES (?, ?, ?)",
            [(move_id, folder_id, name) for folder_id, name in emptied],
        )
    return move_id


#: What a pack takes in a library: its files, and the tool's own pictures.
_SIZE_SQL = (
    f"COALESCE(p.size_bytes, 0) + {PREVIEW_BYTES} * (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id)"
)


def pack_move(conn: sqlite3.Connection, move_id: int) -> PackMove | None:
    row = conn.execute("SELECT * FROM pack_moves WHERE id = ?", (move_id,)).fetchone()
    return None if row is None else _move(row)


def pack_moves_in_line(conn: sqlite3.Connection) -> list[PackMove]:
    """The moves that have not ended, the first pressed first."""
    marks = ", ".join("?" * len(_ENDED))
    return [
        _move(row)
        for row in conn.execute(f"SELECT * FROM pack_moves WHERE state NOT IN ({marks}) ORDER BY id", _ENDED)
    ]


def packs_of_move(
    conn: sqlite3.Connection, move_id: int, state: str | None = None, *, most: int = -1
) -> list[MovePack]:
    """A move's packs, those in `state` or all, as they were asked for."""
    where, args = ("", ()) if state is None else (" AND state = ?", (state,))
    return [
        _pack(row)
        for row in conn.execute(
            f"SELECT * FROM pack_move_packs WHERE move_id = ?{where} ORDER BY id LIMIT ?", (move_id, *args, most)
        )
    ]


def folders_to_read(conn: sqlite3.Connection, move_id: int) -> list[MovePack]:
    """The folders of a move that it has still to make packs."""
    return [
        _pack(row)
        for row in conn.execute(
            "SELECT * FROM pack_move_packs WHERE move_id = ? AND state = ? AND to_read IS NOT NULL ORDER BY id",
            (move_id, PACK_WAITS),
        )
    ]


def folders_are_packs(conn: sqlite3.Connection, packs: Mapping[int, int]) -> None:
    """These folders of a move, by their rows' numbers, are packs now: each
    has the pack that it became."""
    with conn:
        conn.executemany(
            "UPDATE pack_move_packs SET pack_id = ?, to_read = NULL WHERE id = ?",
            [(pack_id, move_pack_id) for move_pack_id, pack_id in packs.items()],
        )


def folders_of_move(conn: sqlite3.Connection, move_id: int) -> list[MoveFolder]:
    """The category folders that a move empties."""
    return [
        MoveFolder(**{key: row[key] for key in MoveFolder.__annotations__})
        for row in conn.execute("SELECT * FROM pack_move_folders WHERE move_id = ? ORDER BY id", (move_id,))
    ]


def folders_done(conn: sqlite3.Connection, move_id: int) -> list[MoveFolder]:
    """Those of them that no pack of the move is left in to move, and that
    nothing was done with yet."""
    return [
        MoveFolder(**{key: row[key] for key in MoveFolder.__annotations__})
        for row in conn.execute(
            "SELECT * FROM pack_move_folders f WHERE move_id = ? AND state = ? AND NOT EXISTS ("
            "SELECT 1 FROM pack_move_packs mp WHERE mp.move_id = f.move_id AND mp.state = ? "
            "AND mp.from_folder_id = f.folder_id AND mp.from_category = f.category COLLATE NOCASE) ORDER BY id",
            (move_id, FOLDER_WAITS, PACK_WAITS),
        )
    ]


def settle_move_folder(conn: sqlite3.Connection, move_folder_id: int, *, removed: bool) -> None:
    with conn:
        conn.execute(
            "UPDATE pack_move_folders SET state = ? WHERE id = ?",
            (FOLDER_REMOVED if removed else FOLDER_STAYS, move_folder_id),
        )


def move_counts(conn: sqlite3.Connection, move_id: int) -> MoveCounts:
    row = conn.execute(
        "SELECT COUNT(*) AS packs, COALESCE(SUM(state = ?1), 0) AS moved, COALESCE(SUM(state = ?2), 0) AS stays, "
        "COALESCE(SUM(state = ?1 AND note <> ''), 0) AS noted, COALESCE(SUM(size_bytes), 0) AS size_bytes, "
        "COALESCE(SUM(CASE WHEN state <> ?3 THEN size_bytes END), 0) AS settled_bytes "
        "FROM pack_move_packs WHERE move_id = ?4",
        (PACK_MOVED, PACK_STAYS, PACK_WAITS, move_id),
    ).fetchone()
    return MoveCounts(**dict(row))


def last_settled(conn: sqlite3.Connection, move_id: int, most: int) -> list[int]:
    """The last `most` packs that a move has come to, moved or staying, but
    for one deleted since."""
    return [
        row["pack_id"]
        for row in conn.execute(
            "SELECT pack_id FROM pack_move_packs WHERE move_id = ? AND state IN (?, ?) "
            "ORDER BY ended_at DESC, id DESC LIMIT ?",
            (move_id, PACK_MOVED, PACK_STAYS, most),
        )
        if row["pack_id"] is not None
    ]


#: The pack of a move's row. A folder is a pack from the moment its library is
#: read, and the row takes the pack's number only when all of them are read.
_PACK_SQL = "COALESCE(mp.pack_id, (SELECT w.id FROM packs w WHERE w.stl_out_path = mp.to_read))"


def not_in_line_sql(conn: sqlite3.Connection | None, pack_id: str = "p.id") -> str:
    """What leaves the packs out that a move in the line has still to move,
    paused or not: the lists show them again where they are when the move is
    over. "" while there are none, which is nearly always, so that no search
    pays for it."""
    ended = ", ".join(f"'{state}'" for state in _ENDED)
    waiting = (
        f"SELECT {_PACK_SQL} FROM pack_moves v JOIN pack_move_packs mp ON mp.move_id = v.id "
        f"WHERE v.state NOT IN ({ended}) AND mp.state = '{PACK_WAITS}' AND {_PACK_SQL} IS NOT NULL"
    )
    if conn is None or conn.execute(f"{waiting} LIMIT 1").fetchone() is None:
        return ""
    return f"{pack_id} NOT IN ({waiting})"


def packs_in_line(conn: sqlite3.Connection) -> list[PackInLine]:
    """Every pack that a move in the line has still to move."""
    marks = ", ".join("?" * len(_ENDED))
    return [
        PackInLine(**dict(row))
        for row in conn.execute(
            f"SELECT {_PACK_SQL} AS pack_id, v.to_folder_id, COALESCE(v.category, mp.from_category) AS category, "
            "COALESCE(mp.new_name, mp.name) AS name, mp.to_read "
            "FROM pack_move_packs mp JOIN pack_moves v ON v.id = mp.move_id "
            f"WHERE mp.state = ? AND v.state NOT IN ({marks}) ORDER BY mp.id",
            (PACK_WAITS, *_ENDED),
        )
    ]


def sizes_of_packs(conn: sqlite3.Connection, pack_ids: Iterable[int]) -> dict[int, int]:
    """What each pack takes in a library, as a move of it would record."""
    from omnichest3d.library_db.packs import _picked_packs

    with _picked_packs(conn, list(pack_ids)):
        return dict(conn.execute(f"SELECT p.id, {_SIZE_SQL} FROM packs p WHERE p.id IN picked_packs").fetchall())


def results_of_moves(conn: sqlite3.Connection) -> list[PackMove]:
    """The moves that are over and not dismissed, the last one first."""
    marks = ", ".join("?" * len(_ENDED))
    return [
        _move(row)
        for row in conn.execute(
            f"SELECT * FROM pack_moves WHERE state IN ({marks}) AND dismissed_at IS NULL "
            "ORDER BY ended_at DESC, id DESC",
            _ENDED,
        )
    ]


def dismiss_pack_move(conn: sqlite3.Connection, move_id: int) -> None:
    """Its result out of the panel; its page keeps it. One that is not over
    has no result to dismiss."""
    marks = ", ".join("?" * len(_ENDED))
    with conn:
        conn.execute(
            f"UPDATE pack_moves SET dismissed_at = ? WHERE id = ? AND state IN ({marks})",
            (_now_iso(), move_id, *_ENDED),
        )


def moves_follow_category(conn: sqlite3.Connection, old: str, new: str) -> None:
    """A category has another name now: a move whose packs all go to that
    category goes to the new one, and one that empties the category's folder
    empties the new folder."""
    marks = ", ".join("?" * len(_ENDED))
    with conn:
        conn.execute(
            f"UPDATE pack_moves SET category = ? WHERE category = ? COLLATE NOCASE AND state NOT IN ({marks})",
            (new, old, *_ENDED),
        )
        in_line = f"move_id IN (SELECT id FROM pack_moves WHERE state NOT IN ({marks}))"
        conn.execute(
            f"UPDATE pack_move_folders SET category = ? WHERE category = ? COLLATE NOCASE AND {in_line}",
            (new, old, *_ENDED),
        )
        its = f"from_category = ? COLLATE NOCASE AND state = ? AND {in_line}"
        to_read = conn.execute(
            f"SELECT id, to_read FROM pack_move_packs WHERE to_read IS NOT NULL AND {its}", (old, PACK_WAITS, *_ENDED)
        ).fetchall()
        for row in to_read:
            library, _old, name = row["to_read"].rsplit("/", 2)
            conn.execute("UPDATE pack_move_packs SET to_read = ? WHERE id = ?", (f"{library}/{new}/{name}", row["id"]))
        conn.execute(f"UPDATE pack_move_packs SET from_category = ? WHERE {its}", (new, old, PACK_WAITS, *_ENDED))


def begin_pack_move(conn: sqlite3.Connection, move_id: int) -> bool:
    """It moves packs from now on: begun, or gone on with after a Resume or
    a restart. The moment it first began stays. False for one that was
    paused or stopped since it was read."""
    with conn:
        return bool(
            conn.execute(
                "UPDATE pack_moves SET state = ?, started_at = COALESCE(started_at, ?) "
                "WHERE id = ? AND state IN (?, ?)",
                (MOVE_RUNNING, _now_iso(), move_id, MOVE_WAITING, MOVE_RUNNING),
            ).rowcount
        )


def pause_pack_move(conn: sqlite3.Connection, move_id: int, why: str = "") -> bool:
    """`why` where the tool pauses it, in a sentence. False for one that is
    paused already, or over."""
    with conn:
        return bool(
            conn.execute(
                "UPDATE pack_moves SET state = ?, paused_for = ? WHERE id = ? AND state IN (?, ?)",
                (MOVE_PAUSED, why, move_id, MOVE_WAITING, MOVE_RUNNING),
            ).rowcount
        )


def resume_pack_move(conn: sqlite3.Connection, move_id: int) -> bool:
    """In the line again, where it was. False for one that is not paused."""
    with conn:
        return bool(
            conn.execute(
                "UPDATE pack_moves SET state = ?, paused_for = '' WHERE id = ? AND state = ?",
                (MOVE_WAITING, move_id, MOVE_PAUSED),
            ).rowcount
        )


def end_pack_move(conn: sqlite3.Connection, move_id: int, state: str) -> bool:
    """It is over, `finished` or `stopped`; of the moves that are, the last
    KEPT_MOVES keep their rows, and any whose old folder still waits to be
    deleted. False for one that was over. One stopped before it began has
    done nothing, and has no result for the panel."""
    if state not in _ENDED:
        raise ValueError(f"a move does not end as {state!r}")
    marks = ", ".join("?" * len(_ENDED))
    now = _now_iso()
    with conn:
        ended = conn.execute(
            "UPDATE pack_moves SET state = ?, paused_for = '', ended_at = ?, "
            f"dismissed_at = CASE WHEN started_at IS NULL THEN ? END WHERE id = ? AND state NOT IN ({marks})",
            (state, now, now, move_id, *_ENDED),
        ).rowcount
        conn.execute(
            f"DELETE FROM pack_moves WHERE state IN ({marks}) AND id NOT IN "
            f"(SELECT id FROM pack_moves WHERE state IN ({marks}) ORDER BY ended_at DESC, id DESC LIMIT ?) "
            "AND id NOT IN (SELECT move_id FROM pack_move_packs WHERE step != '')",
            (*_ENDED, *_ENDED, KEPT_MOVES),
        )
    return bool(ended)


def settle_move_pack(conn: sqlite3.Connection, move_pack_id: int, state: str, note: str = "") -> None:
    """One pack of a move has moved, with nothing of it in hand any more, or
    stays: what a copy of it left that could not be deleted is in hand
    still."""
    with conn:
        conn.execute(
            "UPDATE pack_move_packs SET state = ?, note = ?, ended_at = ? WHERE id = ?",
            (state, note, _now_iso(), move_pack_id),
        )
        if state == PACK_MOVED:
            _nothing_in_hand(conn, move_pack_id)


def _nothing_in_hand(conn: sqlite3.Connection, move_pack_id: int) -> None:
    conn.execute(
        "UPDATE pack_move_packs SET step = '', from_path = NULL, copy_path = NULL, to_path = NULL, "
        "old_path = NULL, copied = NULL WHERE id = ?",
        (move_pack_id,),
    )


def begin_step(
    conn: sqlite3.Connection,
    move_pack_id: int,
    step: str,
    *,
    from_path: str,
    copy_path: str | None,
    to_path: str,
    old_path: str | None,
    copied: Mapping[str, Stamp] | None = None,
) -> None:
    """What is about to be done with a pack's folders, on the disk before
    it is done."""
    with conn:
        conn.execute(
            "UPDATE pack_move_packs SET step = ?, from_path = ?, copy_path = ?, to_path = ?, old_path = ?, copied = ? "
            "WHERE id = ?",
            # A file's name need not be UTF-8, which only an escape writes.
            (step, from_path, copy_path, to_path, old_path, json.dumps(copied or {}), move_pack_id),
        )


def drop_step(conn: sqlite3.Connection, move_pack_id: int) -> None:
    """What was in hand is undone: the pack waits, as before it began."""
    with conn:
        _nothing_in_hand(conn, move_pack_id)


def pack_has_moved(
    conn: sqlite3.Connection, move_pack_id: int, pack_id: int, to_path: str, *, adopted_unit_id: str
) -> None:
    """The pack is at `to_path` from now on, and its old folder, under its
    hidden name, may be deleted: one transaction."""
    from omnichest3d.library_db.packs import carry_row

    with conn:
        carry_row(conn, pack_id, to_path, adopted_unit_id=adopted_unit_id)
        conn.execute(
            "UPDATE pack_move_packs SET state = ?, step = ?, ended_at = ? WHERE id = ?",
            (PACK_MOVED, STEP_DELETE, _now_iso(), move_pack_id),
        )


def steps_in_hand(conn: sqlite3.Connection) -> list[PackStep]:
    """Every pack whose folders a move has in hand: one at most, and any
    whose old folder could not be deleted yet."""
    found = []
    for row in conn.execute(
        "SELECT mp.*, v.to_folder_id FROM pack_move_packs mp JOIN pack_moves v ON v.id = mp.move_id "
        "WHERE mp.step != '' ORDER BY mp.id"
    ):
        values = {key: row[key] for key in PackStep.__annotations__}
        values["copied"] = {path: (stamp[0], stamp[1]) for path, stamp in json.loads(row["copied"] or "{}").items()}
        found.append(PackStep(**values))
    return found


def sizes_to_move(conn: sqlite3.Connection, move_id: int) -> list[tuple[int, int]]:
    """The packs a move has left, each as the library it is in now and the
    size it had when it was asked for, and the folders that are no packs yet.
    One that is deleted, or in the other library already, takes no room."""
    now_in = "CASE WHEN mp.to_read IS NULL THEN p.folder_id ELSE mp.from_folder_id END"
    return [
        (row[0], row[1])
        for row in conn.execute(
            f"SELECT {now_in}, mp.size_bytes FROM pack_move_packs mp "
            "JOIN pack_moves v ON v.id = mp.move_id LEFT JOIN packs p ON p.id = mp.pack_id "
            f"WHERE mp.move_id = ? AND mp.state = ? AND {now_in} <> v.to_folder_id ORDER BY mp.id",
            (move_id, PACK_WAITS),
        )
    ]


def restamp_pack_files(conn: sqlite3.Connection, pack_id: int, stamps: Iterable[tuple[str, int]]) -> None:
    """The date each file has now, where the disk a pack was copied to
    keeps dates less exactly than the one it came from. The copy was
    compared with the index by its hash, so the file is the one the row
    names, and no reading need read it again."""
    from omnichest3d.library_db.pack_files import stamp_of

    with conn:
        conn.executemany(
            "UPDATE pack_files SET mtime_ns = ? WHERE pack_id = ? AND relative_path = ?",
            [(stamp_of(0, mtime_ns)[1], pack_id, path) for path, mtime_ns in stamps],
        )
        keep_pack_size(conn, pack_id)
