"""Reads what the watching of a library noticed
(execution/library_watch.py gathers it).

**By Refresh library's own code** (reconcile.reconcile_library, with
`noticed`), so a pack read by itself ends as one read by a press. Each is
read as *Read again* reads one: its models, its files and its cover, then
its print files, and its thumbnails are handed on. A folder moved between
two packs, or out of one, keeps what a user gave its models.

**A pack moved or renamed is followed first**. The notices name the old
place and the new, so its row is carried there and nothing is read or
compared, where a refresh has to match the files. A copy and a delete,
which is what a move between two shares is, is no move to Linux: that one
is matched by its files.

**A pack is marked gone only in a library that is there**, and only when
its folder is absent. A share that drops out is not a library emptied.

It reads, and changes no file. What it was given and did not read, since
it was stopped, is given back by its job and read later.

Every line it logs holds the word *Monitoring*, so the Logs page's search
lists them: what changed, and not a pack read for nothing, as most are
that the tool itself has just changed.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import library_import, new_folders, thumbnailing
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.execution.library_import import DONE, ImportTracker, StageState
from omnichest3d.execution.library_watch import Placing
from omnichest3d.execution.reconcile import Noticed, ReconcileResult, _adopted_unit_id, _folder_there, reconcile_library

logger = logging.getLogger(__name__)

#: The job's action name in its slot.
CHANGES_ACTION = "library_changes"

#: How many packs are followed in one turn of the library.
MOVES_A_TURN = 50

#: A category's packs moved together are one line in the log past this
#: many.
NAMED = 3


@dataclass
class ChangesRead:
    """What came of it, for the panel and the log."""

    label: str
    read: int = 0
    new: int = 0
    moved: int = 0
    gone: int = 0
    back: int = 0
    failed: int = 0
    finished: bool = False
    #: Where packs are now that were moved from where the tool knew none:
    #: new packs, to be read once they are quiet.
    unknown: list[str] = field(default_factory=list)
    #: The moves whose folder was not where they said, since it moved
    #: again: what the tool knows the pack by is still the first place.
    unfollowed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def anything(self) -> bool:
        return bool(self.read or self.new or self.moved or self.gone or self.back or self.failed)

    @property
    def line(self) -> str:
        """*“Models”: 2 packs changed, 1 new and 1 moved.*"""
        parts = [
            f"{count:,} {words}"
            for count, words in (
                (self.new, "new"),
                (self.read, "changed"),
                (self.moved, "moved"),
                (self.gone, "missing from the share"),
                (self.back, "back on the share"),
                (self.failed, "that could not be read: the log says why"),
            )
            if count
        ]
        if not parts:
            return f"“{self.label}”: nothing had changed."
        first, _, rest = parts[0].partition(" ")
        parts[0] = f"{first} {'pack' if first == '1' else 'packs'} {rest}"
        return f"“{self.label}”: {', '.join(parts[:-1])}{' and ' if len(parts) > 1 else ''}{parts[-1]}."


def carried_first(moves: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """`moves` in an order in which no pack comes to a place another has
    not left yet. Packs that changed names among themselves go round: the
    first of them by way of a name nothing has."""
    ordered: list[tuple[str, str]] = []
    left = dict(moves)
    while left:
        free = [(old, new) for old, new in left.items() if new not in left]
        if not free:
            old, new = next(iter(left.items()))
            aside = f"{new}.moving"
            ordered.append((old, aside))
            del left[old]
            left[aside] = new
            continue
        ordered.extend(free)
        for old, _new in free:
            del left[old]
    return ordered


def read_changes(
    config: Config,
    library: library_folders.LibraryFolder,
    *,
    moves: Sequence[tuple[str, str]],
    packs: Collection[str],
    gone: Collection[str],
    there: Collection[str],
    tracker: ImportTracker,
    start_thumbnails: Callable[[], object],
    cancel: threading.Event,
    way: Way = ALONE,
    placing: Placing | None = None,
) -> ChangesRead:
    """Read what was noticed in `library`: each of `moves`, a pack's folder
    where the tool knows it and where it is; the `packs` folders that
    changed or are new; and those `gone`. `there` is every pack folder the
    library has. Stopped, what it did is kept and `finished` is False.
    Raises library_folders.LibraryUnavailable for a library not there."""
    done = ChangesRead(library.label)
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        _must_be_there(conn, library)
        tracker.begin(None, [StageState("discover")], library.id)
        tracker.start_stage("discover")
        over = _follow(conn, library, moves, done, cancel, way)
        packs, gone = {*packs, *over.values()}, {*gone, *over}
        known = {path: _as_known(conn, path) for path in packs}
        newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM packs").fetchone()[0]
        result = ReconcileResult()
        if packs and not is_cancelled(cancel):
            result = reconcile_library(
                config,
                library_import._DiscoverProgress(tracker),
                cancel=cancel,
                folder_id=library.id,
                way=way,
                placing=placing,
                noticed=Noticed(frozenset(packs), there),
            )
            if result.unavailable:
                raise library_folders.LibraryUnavailable("; ".join(result.unavailable))
        changed = _say_what_was_read(conn, library, known, newest, result, done)
        _mark_gone(conn, library, gone, done, cancel, way)
        if is_cancelled(cancel):
            return done
        new_folders.read_prints(config, changed, cancel)
        if changed:
            debt = thumbnailing.thumbnail_debt(conn, library.id)
            if debt.owed or (debt.previews_owed and not library.read_only):
                start_thumbnails()
        tracker.update("discover", status=DONE, current=None)
        done.finished = not is_cancelled(cancel)
        return done
    finally:
        conn.close()


def _must_be_there(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> None:
    found = library_folders.state(conn, library)
    if found.unavailable:
        raise library_folders.LibraryUnavailable(found.why)


def _shown(path: str, library: library_folders.LibraryFolder) -> str:
    """*Cat/Pack*, as the log names a pack of the library it names."""
    folder = Path(path)
    return f"“{folder.relative_to(library.path) if folder.is_relative_to(library.path) else folder}”"


def _follow(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    moves: Sequence[tuple[str, str]],
    done: ChangesRead,
    cancel: threading.Event,
    way: Way,
) -> dict[str, str]:
    """Carry each moved pack's row to where its folder is. Returns the moves
    to a place another pack has the row of, as from where to where: one
    folder deleted, and another given its name. The place keeps the row it
    has, as at a refresh, and the pack that was moved there is gone."""
    waiting = carried_first(moves)
    real = dict(moves)
    over: dict[str, str] = {}
    followed: list[tuple[str, str]] = []
    left_hidden: list[tuple[int, str, str]] = []
    #: Rows on their way by a name nothing has, and where each began.
    aside: dict[str, str] = {}
    while waiting and not is_cancelled(cancel):
        with way.turn() as mine:
            if not mine:
                break
            taken = 0
            # A turn does not end with a row under a name nothing has.
            while taken < len(waiting) and (taken < MOVES_A_TURN or aside):
                old, new = waiting[taken]
                taken += 1
                began = aside.pop(old, old)
                ends = real.get(began, new)
                pack = library_db.find_pack_by_stl_out_path(conn, old)
                there = library_db.find_pack_by_stl_out_path(conn, new)
                if pack is None:
                    if there is None:
                        done.unknown.append(new)
                    continue
                if old == began and not Path(ends).is_dir():
                    done.unfollowed.append((old, new))
                    continue
                if there is not None:
                    over[began] = ends
                    if old != began:
                        _carry(conn, library, pack["id"], began)
                    continue
                _carry(conn, library, pack["id"], new)
                if new != ends:
                    aside[new] = began
                    continue
                followed.append((began, ends))
                now = library_db.get_pack(conn, pack["id"])
                if now["hidden"] and not pack["hidden"]:
                    left_hidden.append((now["id"], pack["category"], now["category"]))
            waiting = waiting[taken:]
            if not waiting and left_hidden:
                for name in library_db.hide_renamed_categories(conn, left_hidden):
                    logger.info("the category “%s” is hidden: every pack in it came out of a hidden one", name)
    done.moved = len(followed)
    _say_what_moved(library, followed)
    return over


def _carry(conn: sqlite3.Connection, library: library_folders.LibraryFolder, pack_id: int, to: str) -> None:
    unit_id = _adopted_unit_id(Path(to).relative_to(library.path).as_posix(), library.id)
    library_db.carry_pack(conn, pack_id, to, adopted_unit_id=unit_id)


def _say_what_moved(library: library_folders.LibraryFolder, followed: list[tuple[str, str]]) -> None:
    together: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for old, new in followed:
        kept_name = Path(old).name == Path(new).name
        key = (str(Path(old).parent), str(Path(new).parent)) if kept_name else (old, new)
        together.setdefault(key, []).append((old, new))
    for (was, now), packs in together.items():
        if len(packs) > NAMED:
            logger.info(
                "Monitoring: %d packs of “%s” moved from %s to %s",
                len(packs), library.label, _shown(was, library), _shown(now, library),
            )
            continue
        for old, new in packs:
            logger.info(
                "Monitoring: in “%s”, %s is now %s", library.label, _shown(old, library), _shown(new, library)
            )


@dataclass(frozen=True)
class _Known:
    """A pack before it was read, and after: its row's id, whether its
    folder is marked gone, and its files as the index has them. No id for a
    folder with no row."""

    pack_id: int | None = None
    is_gone: bool = False
    files: dict[str, tuple[int, int]] = field(default_factory=dict)


def _as_known(conn: sqlite3.Connection, path: str) -> _Known:
    pack = library_db.find_pack_by_stl_out_path(conn, path)
    if pack is None:
        return _Known()
    stamps = library_db.pack_file_stamps(conn, pack["id"])
    return _Known(pack["id"], pack["missing_since"] is not None, stamps)


def _say_what_was_read(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    known: dict[str, _Known],
    newest: int,
    result: ReconcileResult,
    done: ChangesRead,
) -> list[Path]:
    """Log what each pack's reading found, and count it. `newest` is the
    last pack there was before it. The folders of the packs in which
    anything changed."""
    changed: list[Path] = []
    for path, before in sorted(known.items()):
        now = _as_known(conn, path)
        if now.pack_id is None:
            continue
        new = len(now.files.keys() - before.files.keys())
        went = len(before.files.keys() - now.files.keys())
        other = sum(1 for name, stamp in now.files.items() if before.files.get(name, stamp) != stamp)
        files = f"{len(now.files):,} file{'' if len(now.files) == 1 else 's'}"
        if before.pack_id is None and now.pack_id <= newest:
            # A gone pack found here by its files, which is said below.
            done.moved += 1
        elif before.pack_id is None:
            done.new += 1
            logger.info("Monitoring: in “%s”, %s is a new pack, with %s", library.label, _shown(path, library), files)
        elif before.is_gone and not now.is_gone:
            done.back += 1
            logger.info("Monitoring: in “%s”, the folder of %s is back", library.label, _shown(path, library))
        elif new or went or other:
            done.read += 1
            parts = [
                f"{count:,} {'file' if count == 1 else 'files'} {words}"
                for count, words in ((new, "new"), (other, "changed"), (went, "missing"))
                if count
            ]
            logger.info(
                "Monitoring: in “%s”, %s was read again: %s",
                library.label, _shown(path, library), ", ".join(parts),
            )
        else:
            logger.debug("Monitoring: nothing had changed in %s", path)
            continue
        changed.append(Path(path))
    for moved in (*result.moved, *result.folders_carried, *result.folders_carried_in):
        logger.info("Monitoring: in “%s”, moved with its models: %s", library.label, moved)
    done.failed = len(result.failures) + len(result.conflicts)
    for what in (*result.failures, *result.conflicts, *result.moves_unclear):
        logger.warning("Monitoring: in “%s”, %s", library.label, what)
    return changed


def _mark_gone(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    gone: Collection[str],
    done: ChangesRead,
    cancel: threading.Event,
    way: Way,
) -> None:
    """Mark the packs whose folders are gone from the share. A pack the
    reading found somewhere else has its row there by now."""
    if not gone or is_cancelled(cancel):
        return
    with way.turn() as mine:
        if not mine:
            return
        rows = [library_db.find_pack_by_stl_out_path(conn, path) for path in sorted(gone)]
        absent = [
            row for row in rows if row is not None and row["missing_since"] is None and _folder_there(row) is False
        ]
        if not absent:
            return
        _must_be_there(conn, library)
        library_db.record_missing_packs(conn, [row["id"] for row in absent], ())
    done.gone = len(absent)
    for row in absent:
        pack = _shown(row["stl_out_path"], library)
        logger.info("Monitoring: in “%s”, the folder of %s is missing from the share", library.label, pack)
