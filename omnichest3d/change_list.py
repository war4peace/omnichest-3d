"""The list of what adding a library changes, as the changes are made.

The clean-up steps an adding runs by itself are the actions behind the
Clean-up page's own buttons. They do not know who pressed: each change is
made inside `making`, which writes nothing unless a list is being kept.
`recording` keeps one, for the thread it is opened in and for nothing
else, so a button pressed meanwhile on another library is on no list.

**A row is written before its change and settled after**, because a share
has no transactions. A kill in between leaves the row unsettled, and
`look_again` asks the share, as the next leg begins, whether the change
was made. What cannot be listed is not changed: a list that cannot be
written stops the step before its file goes.

The rows go through a connection of their own that does not wait for the
disk at each one, or a library with a hundred thousand of a Mac's files
would wait two hundred thousand times. A process that dies loses none of
them; a power cut may lose the last.

`library_db` is imported where it is used: it reads modules that delete.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from omnichest3d import access_problems

if TYPE_CHECKING:
    from omnichest3d import library_db

#: What was done.
RENAMED, DELETED, MOVED, UNPACKED, DATED = "renamed", "deleted", "moved", "unpacked", "dated"
#: To what.
PACK, FOLDER, FILE, ARCHIVE = "pack", "folder", "file", "archive"


#: Added to why a folder went, when only part of it did.
IN_PART = " (some of the files could not be deleted)"


@dataclass(frozen=True)
class Listed:
    """How a deletion is listed: why, in words for a person, and what it
    was when it is not a file or a folder deleted."""

    why: str = ""
    action: str = DELETED
    kind: str | None = None
    became: Path | None = None


def _rows():
    from omnichest3d.library_db import import_changes

    return import_changes


class Making:
    """One change under way. Not listed unless `done` is called."""

    def __init__(self, recorder: Recorder | None = None, change_id: int = 0, path: Path | None = None) -> None:
        self._recorder = recorder
        self._id = change_id
        self._path = path
        self._over = recorder is None

    def done(self, size_bytes: int | None = None) -> None:
        if not self._over:
            self._over = True
            _rows().settle(self._recorder.conn, self._id, size_bytes)

    def in_part(self, size_bytes: int) -> None:
        """A folder of which something would not go."""
        if not self._over:
            self._recorder.conn.execute(
                "UPDATE import_changes SET reason = reason || ? WHERE id = ?", (IN_PART, self._id)
            )
            self.done(size_bytes)

    def dropped(self) -> None:
        """Not made. While the share is away nobody can tell: the row stays
        unsettled, for `look_again` once the share is back."""
        if not self._over:
            self._over = True
            if not access_problems.out_of_reach(self._path):
                _rows().drop(self._recorder.conn, self._id)

    def done_if_gone(self, size_bytes: int | None = None) -> None:
        """For what another function deletes: listed when the share no
        longer has the path."""
        if self._over:
            return
        (self.done(size_bytes) if _absent(self._path) else self.dropped())


class Recorder:
    """One import's list, open for writing. `step` is the clean-up step
    at work."""

    def __init__(self, conn: sqlite3.Connection, import_id: int, root: Path) -> None:
        self.conn = conn
        self.import_id = import_id
        self.root = root
        self.step = ""

    def inside(self, path: Path) -> str | None:
        """`path` as the list has it, or None for one outside the library."""
        try:
            return access_problems.shown(path.relative_to(self.root).as_posix())
        except ValueError:
            return None

    def _pack_of(self, path: Path) -> int | None:
        parts = path.relative_to(self.root).parts
        if len(parts) < 2:
            return None
        row = self.conn.execute(
            "SELECT id FROM packs WHERE stl_out_path = ?", (access_problems.shown(str(self.root.joinpath(*parts[:2]))),)
        ).fetchone()
        return None if row is None else row[0]

    def change(
        self, action: str, kind: str, path: Path, became: Path | str | None, why: str, size_bytes: int = 0
    ) -> library_db.Change:
        after = self.inside(became) if isinstance(became, Path) else became
        inside = self.inside(path)
        assert inside is not None
        return _rows().Change(self.import_id, self.step, action, inside, after, why, kind, size_bytes)

    def begin(
        self, action: str, kind: str, path: Path, became: Path | str | None, why: str, size_bytes: int
    ) -> Making:
        if self.inside(path) is None:
            return Making()
        change = self.change(action, kind, path, became, why, size_bytes)
        return Making(self, _rows().note(self.conn, change, self._pack_of(path), settled=False), path)


_KEEPING: ContextVar[Recorder | None] = ContextVar("omnichest3d_change_list", default=None)


@contextmanager
def recording(database_path: Path, import_id: int, root: Path) -> Iterator[Recorder]:
    """Every change made in this thread inside the library at `root`, on
    the list of import `import_id`."""
    from omnichest3d import library_db

    conn = library_db.connect(database_path)
    try:
        conn.isolation_level = None  # each row at once
        conn.execute("PRAGMA synchronous = NORMAL")
        recorder = Recorder(conn, import_id, root)
        token = _KEEPING.set(recorder)
        try:
            yield recorder
        finally:
            _KEEPING.reset(token)
    finally:
        conn.close()


def begin(
    action: str, kind: str, path: Path, *, became: Path | str | None = None, why: str = "", size_bytes: int = 0
) -> Making:
    """A change about to be made, for a caller that cannot hold it in a
    `with`. The caller ends it."""
    recorder = _KEEPING.get()
    return Making() if recorder is None else recorder.begin(action, kind, path, became, why, size_bytes)


@contextmanager
def making(
    action: str, kind: str, path: Path, *, became: Path | str | None = None, why: str = "", size_bytes: int = 0
) -> Iterator[Making]:
    """One change, listed once its `done` is called inside the block, and
    not at all when the block is left without."""
    change = begin(action, kind, path, became=became, why=why, size_bytes=size_bytes)
    try:
        yield change
    finally:
        change.dropped()


def pack_rename(source: Path, destination: Path, why: str) -> library_db.Change | None:
    """A pack folder's rename, for the transaction that records it
    (execution/renaming.py's apply_rename)."""
    recorder = _KEEPING.get()
    return None if recorder is None else recorder.change(RENAMED, PACK, source, destination, why)


def _absent(path: Path | None) -> bool:
    try:
        os.lstat(path)
    except OSError as exc:
        return access_problems.is_absent(exc)
    return False


def look_again(conn: sqlite3.Connection, import_id: int, root: Path) -> list[Path]:
    """The changes the last leg of the import was cut off in, asked of the
    share: made, they are listed; not made, or not to be told, they are
    dropped, since the step is about to look for them again. Returned are
    the archives unpacked and not deleted yet."""
    unpacked = []
    with conn:
        for row in _rows().unsettled_changes(conn, import_id):
            gone = _absent(root / row["path"])
            if row["action"] in (RENAMED, MOVED):
                made = gone and not _absent(root / row["became"])
            else:
                made = gone or row["action"] == DATED
            (_rows().settle if made else _rows().drop)(conn, row["id"])
            if row["action"] == UNPACKED and not made:
                unpacked.append(root / row["path"])
    return unpacked
