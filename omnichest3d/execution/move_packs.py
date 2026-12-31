"""Moving packs to another library: one move of the line, a pack at a time.

A library is a share, so another library is, as a rule, another disk: the
pack is copied, and its old folder deleted. That deletion is the one act
here that cannot be undone, and everything before it is so that it only ever
takes a file whose copy is known to be good:

1. **The copy** goes into a folder with a hidden name in the other library,
   which no reading lists. Each file is hashed as it is read, and compared
   with what the content index has of it. A file whose size and date are the
   index's and whose hash is not is damaged: the pack stays, and the note
   names the file.
2. **To the disk**: every file of the copy, and every folder.
3. **The old folder is listed again.** What changed meanwhile is copied
   again, until a listing shows what was copied.
4. **The exchange**, with both libraries held for a moment: the copy takes
   its name, the old folder a hidden one, and the pack's row its new place.
   A reading of either library finds the pack once, before and after.
5. **The old folder is deleted**, each file only if it still has the size
   and the date it was copied at.

Each step is written into the pack's row of the move before it is done
(library_db/pack_moves.py), and `settle` finishes or undoes at the next start
what a stop cut off. Where a rename reaches the other library, one rename
stands for the copy, and nothing is deleted.

**Only the pack in hand is held**, and only against what would change its
folder (`Hold`): the pack is used where it is until the exchange, and the
packs that wait are anyone's. What was done to a waiting pack counts at its
turn: a renamed one moves under its new name, and a deleted one stays out.

**Whole categories** move the same way, pack by pack (execution/category_moves.py).
The folders in them that are no packs yet are read before the first pack moves,
and are packs from then on. A category folder is removed once the move has come to
the last pack in it, if nothing else is in it.

**What ends or pauses a move**: a Pause, a Stop and a stop of the server set
`stop`, and the copy in hand is removed. A library that is not there is
waited for. Too little space pauses the move, since only a person can make
room. Anything wrong with one pack leaves that pack where it is, with the
reason, and the next goes on.
"""

from __future__ import annotations

import errno
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import (
    access_problems,
    content_kinds,
    copying,
    deletions,
    library_db,
    library_folders,
    library_permissions,
    locked_leftovers,
    share_address,
)
from omnichest3d.config import Config
from omnichest3d.execution import category_folders, content_index, library_moves, move_room, new_folders, reconcile
from omnichest3d.execution.category_folders import alike, is_folder
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import is_unsorted, pack_folder_within_library
from omnichest3d.priority import background_priority
from omnichest3d.report.render import format_size_short

logger = logging.getLogger(__name__)

#: What a refusal of a library says cannot be done with its packs.
DOING = "moved to another library"

#: And of the library that they go to.
NOT_TO_IT = "no pack can be moved to it"

#: Why a pack in `_UNSORTED` stays when no category was chosen for the move:
#: `_UNSORTED` grows only by importing, so the pack has nowhere to go.
NO_CATEGORY = "The pack has no category. Choose a category for the move, or give the pack a category first."

#: And one whose folder is not there.
NOT_ON_DISK = "The folder of the pack is not on the disk."

#: How often a library that is not there is asked for again, in seconds.
ASK_AGAIN_EVERY = 10.0

#: How many times a pack is listed and what changed in it copied again,
#: before it is one that something keeps writing to.
ROUNDS = 5

#: How many files are forced to the disk at once: a disk writes what waits
#: for it together.
_SYNCS = 8

#: What a write is refused with where there is no room.
_FULL = frozenset({errno.ENOSPC, errno.EDQUOT})

Stamp = tuple[int, int]


class Hold:
    """What keeps other work off the pack in hand and off the libraries.
    Here nothing else is at work: a test, a command in a terminal. The
    server's is webui/library_lock.MovesPacks."""

    @contextmanager
    def pack(self, pack_id: int) -> Iterator[None]:
        """Nothing else changes this pack's folder."""
        yield

    @contextmanager
    def libraries(self, folder_ids: Collection[int], stop: threading.Event) -> Iterator[bool]:
        """These libraries, for a moment, once whatever has one lets go.
        False when `stop` was set first: nothing is held."""
        yield True

    @contextmanager
    def reading(self, folder_id: int, stop: threading.Event) -> Iterator[bool]:
        """The same of one library, for as long as its folders that are no
        packs yet are read."""
        yield True


@dataclass
class Progress:
    """What the move is doing, for the pages. Written by its thread alone."""

    move_id: int
    pack_id: int | None = None
    name: str = ""
    size_bytes: int = 0
    copied_bytes: int = 0
    #: What it waits for, in words, or None.
    waits_for: str | None = None
    #: How many folders that were no packs yet it reads now.
    reads: int = 0
    #: The packs that such folders became, for the thumbnails.
    added: list[int] = field(default_factory=list)
    #: The packs of the move, and those that wait no longer, by their number
    #: and their size.
    packs: int = 0
    settled: int = 0
    total_bytes: int = 0
    settled_bytes: int = 0
    #: Told of what was copied, at most once a second.
    tell: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    _told_at: float = field(default=0.0, repr=False, compare=False)

    @property
    def done_bytes(self) -> int:
        """Of the whole move. What was copied of a pack is never more than
        its size: a file that changed is copied again."""
        return self.settled_bytes + min(self.copied_bytes, self.size_bytes)

    def count(self, counts: library_db.MoveCounts) -> None:
        self.packs, self.settled = counts.packs, counts.settled
        self.total_bytes, self.settled_bytes = counts.size_bytes, counts.settled_bytes

    def copied(self, count: int) -> None:
        self.copied_bytes += count
        now = time.monotonic()
        if self.tell is not None and now - self._told_at >= 1.0:
            self._told_at = now
            self.tell()


class _Stays(Exception):
    """This pack is not moved, with the reason: a sentence."""


class _Changed(Exception):
    """The pack is not where it was, or not as it was: begin it again."""


class _Away(Exception):
    """A library is not there."""


class _Full(Exception):
    """No room for the pack in hand."""


@dataclass(frozen=True)
class Listing:
    """What is in a pack's folder, by the path inside it."""

    files: dict[str, Stamp] = field(default_factory=dict)
    #: Each link, with what it says. Copied as a link, never followed.
    links: dict[str, tuple[str, Stamp]] = field(default_factory=dict)
    #: Each folder below the pack's own, a parent before what is in it.
    folders: tuple[str, ...] = ()

    @property
    def stamps(self) -> dict[str, Stamp]:
        return {**self.files, **{path: stamp for path, (_target, stamp) in self.links.items()}}


def listing(folder: Path) -> Listing:
    """Everything below `folder`, whatever its name: unlike a reading, a
    move leaves nothing out but what a filesystem keeps of a deleted file.
    Raises OSError for a folder that cannot be listed, and _Stays for what
    is neither a file, a folder nor a link."""
    files: dict[str, Stamp] = {}
    links: dict[str, tuple[str, Stamp]] = {}
    folders: list[str] = []
    pending = [""]
    while pending:
        inside = pending.pop()
        with os.scandir(folder / inside) as entries:
            for entry in entries:
                if locked_leftovers.is_locked_leftover(entry.name):
                    continue
                path = f"{inside}/{entry.name}" if inside else entry.name
                found = entry.stat(follow_symlinks=False)
                stamp = (found.st_size, found.st_mtime_ns)
                if stat.S_ISDIR(found.st_mode):
                    folders.append(path)
                    pending.append(path)
                elif stat.S_ISREG(found.st_mode):
                    files[path] = stamp
                elif stat.S_ISLNK(found.st_mode):
                    links[path] = (os.readlink(entry.path), stamp)
                else:
                    raise _Stays(f"“{access_problems.shown(path)}” in it is neither a file nor a folder.")
    return Listing(files, links, tuple(sorted(folders)))


def run_move(
    conn: sqlite3.Connection,
    config: Config,
    move_id: int,
    *,
    hold: Hold | None = None,
    stop: threading.Event | None = None,
    progress: Progress | None = None,
    changed: Callable[[], None] = lambda: None,
) -> str:
    """Move the packs that a move has left, and return the state it is in
    then: finished, paused, or as whoever set `stop` left it. `changed` is
    called after each pack."""
    mover = _Mover(conn, config, move_id, hold or Hold(), stop or threading.Event(), progress or Progress(move_id))
    with background_priority():
        mover.run(changed)
    move = library_db.pack_move(conn, move_id)
    return library_db.MOVE_STOPPED if move is None else move.state


class _Mover:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        move_id: int,
        hold: Hold,
        stop: threading.Event,
        progress: Progress,
    ) -> None:
        self._conn = conn
        self._config = config
        self._move_id = move_id
        self._hold = hold
        self._stop = stop
        self._progress = progress
        #: The two libraries a rename was refused between, though one mount
        #: holds both: two volumes of one disk.
        self._apart: set[tuple[int, int]] = set()

    # --- the move ---

    def run(self, changed: Callable[[], None]) -> None:
        conn = self._conn
        if not library_db.begin_pack_move(conn, self._move_id):
            return
        while not self._stop.is_set():
            move = library_db.pack_move(conn, self._move_id)
            left = library_db.packs_of_move(conn, self._move_id, library_db.PACK_WAITS, most=1)
            if move is None or move.state != library_db.MOVE_RUNNING:
                return
            if not self._folders_removed():
                continue
            if not left:
                library_db.end_pack_move(conn, self._move_id, library_db.MOVE_FINISHED)
                logger.info("the move %d of packs to another library has finished", self._move_id)
                return
            pack = left[0]
            to = library_folders.folder(conn, move.to_folder_id)
            assert to is not None  # its rows go with the library's
            row = library_db.get_pack(conn, pack.pack_id) if pack.pack_id is not None else None
            origin = library_folders.folder_of(conn, row) if row is not None else None
            self._progress.pack_id, self._progress.name = pack.pack_id, pack.name
            self._progress.size_bytes, self._progress.copied_bytes = pack.size_bytes, 0
            if not self._there(to) or (origin is not None and not self._there(origin)):
                continue
            refused = cannot_take(conn, to)
            if refused is not None:
                self._pause(refused)
                return
            # What a stop, or a share that went, left of an earlier pack.
            settle(conn, self._config)
            try:
                missing = self._missing()
                if missing:
                    self._pause(_too_full(to, missing))
                    return
                if to_read := library_db.folders_to_read(conn, self._move_id):
                    self._read(to_read)
                    changed()
                    continue
                note = self._one(move, pack, to)
            except _Stays as why:
                self._stays(pack, str(why))
            except _Full:
                self._pause(f"“{to.label}” has no space left for “{pack.name}”.")
                return
            except _Away:
                self._stop.wait(1.0)
                continue
            except copying.CopyStopped:
                return
            except Exception as exc:  # noqa: BLE001 - one pack's trouble is not the move's
                logger.exception("could not move the pack %s to another library", pack.name)
                self._stays(pack, f"The move of the pack failed: {access_problems.shown(str(exc))}.")
            else:
                if note is None:
                    return
            changed()

    def _stays(self, pack: library_db.MovePack, why: str) -> None:
        logger.warning("the pack %s stays in its library: %s", pack.name, why)
        library_db.settle_move_pack(self._conn, pack.id, library_db.PACK_STAYS, why)

    def _pause(self, why: str) -> None:
        if library_db.pause_pack_move(self._conn, self._move_id, why):
            logger.warning("the move %d of packs to another library is paused: %s", self._move_id, why)

    def _missing(self) -> int:
        """How much space is missing for the packs that are left."""
        move = library_db.pack_move(self._conn, self._move_id)
        assert move is not None
        sizes = library_db.sizes_to_move(self._conn, self._move_id)
        libraries = {library.id: library.path for library in library_folders.folders(self._conn)}
        try:
            needs = move_room.room(self._config, libraries, move.to_folder_id, sizes, one_disk=self._one_disk)
        except OSError as exc:
            raise _Away from exc
        return needs.missing

    def _one_disk(self, one: Path, other: Path) -> bool:
        known = {library.path: library.id for library in library_folders.folders(self._conn)}
        return (known.get(one), known.get(other)) not in self._apart and share_address.one_mount(one, other)

    def _there(self, library: LibraryFolder) -> bool:
        """Whether a library is there; if not, wait a while, and say so. One
        that was set aside is not waited for: it is refused."""
        if library.set_aside_at is None:
            found = library_folders.state(self._conn, library)
            library_folders.remember(self._conn, library, found)
        if library.set_aside_at is not None or not found.unavailable:
            self._progress.waits_for = None
            return True
        self._progress.waits_for = f"“{library.label}” to be available"
        self._stop.wait(ASK_AGAIN_EVERY)
        return False

    # --- of a move of whole categories ---

    def _read(self, folders: Sequence[library_db.MovePack]) -> None:
        """The folders of one library that are no packs yet, made packs. All at
        once, since each reading walks the library."""
        conn = self._conn
        folders = [one for one in folders if one.from_folder_id == folders[0].from_folder_id]
        origin = library_folders.folder(conn, folders[0].from_folder_id) if folders[0].from_folder_id else None
        if origin is not None and not self._there(origin):
            return
        refused = "The folder is in no library." if origin is None else cannot_give(conn, origin)
        if refused is not None:
            for one in folders:
                self._stays(one, refused)
            return
        paths = {one.id: Path(one.to_read) for one in folders}

        def are_packs() -> None:
            """Those that are packs now, by this reading or by another one
            since the move was asked for."""
            found = {id: library_db.find_pack_by_stl_out_path(conn, str(path)) for id, path in paths.items()}
            packs = {id: pack["id"] for id, pack in found.items() if pack is not None}
            library_db.folders_are_packs(conn, packs)
            for id in packs:
                del paths[id]

        with self._hold.reading(origin.id, self._stop) as held:
            if not held:
                return
            are_packs()
            new = [new_folders.NewFolder(origin.id, path) for path in paths.values() if is_folder(path)]
            self._progress.reads = len(new)
            try:
                added = new_folders.add(conn, self._config, new, cancel=self._stop, adopted=are_packs)
            finally:
                self._progress.reads = 0
        self._progress.added += [pack_id for library in added.libraries for pack_id, _name in library.packs]
        if self._stop.is_set() or library_folders.state(conn, origin).unavailable:
            return
        for one in folders:
            if one.id in paths:
                gone = not is_folder(paths[one.id])
                self._stays(one, NOT_ON_DISK if gone else "The folder could not be read. The Logs page says why.")

    def _folders_removed(self) -> bool:
        """Remove the category folders that the last pack of this move has
        left. False where that has to wait."""
        for folder in library_db.folders_done(self._conn, self._move_id):
            origin = library_folders.folder(self._conn, folder.folder_id)
            assert origin is not None  # its rows go with the library's
            if not self._there(origin):
                return False
            path = origin.path / folder.category
            # Held, or a run could have made the folder for a pack of its own
            # a moment ago.
            with self._hold.libraries((origin.id,), self._stop) as held:
                if not held:
                    return False
                removed = category_folders.remove_emptied(path)
                library_db.settle_move_folder(self._conn, folder.id, removed=removed)
            logger.info("the category folder %s is %s", path, "empty, and removed" if removed else "not empty")
        return True

    # --- one pack ---

    def _one(self, move: library_db.PackMove, pack: library_db.MovePack, to: LibraryFolder) -> str | None:
        """Move one pack. What there is to say of it, "" as a rule, or None
        when the move was stopped before the exchange."""
        if pack.pack_id is None:
            raise _Stays("The pack was deleted.")
        with self._hold.pack(pack.pack_id):
            for _ in range(ROUNDS):
                try:
                    old = self._place(move, pack, to)
                    break
                except _Changed:
                    if self._stop.is_set():
                        return None
            else:
                raise _Stays(KEEPS_CHANGING)
        if old is None:
            return None
        return self._delete_old(pack, old)

    def _place(self, move: library_db.PackMove, pack: library_db.MovePack, to: LibraryFolder) -> Path | None:
        """The pack in the other library, and its old folder under a hidden
        name, which is returned. None when stopped first."""
        conn = self._conn
        left = self._in_hand(pack)
        if left is not None:
            # Written over, the only note of that copy would be lost.
            raise _Stays(f"An earlier copy of the pack could not be deleted: {left.copy_path or left.to_path}.")
        row = library_db.get_pack(conn, pack.pack_id)
        if row is None:
            raise _Stays("The pack was deleted.")
        origin = library_folders.library_of(conn, row)
        if origin.id == to.id:
            raise _Stays(f"The pack is in “{to.label}” already.")
        refused = library_folders.refusal(conn, origin, DOING)
        if refused:
            if refused.found.unavailable and origin.set_aside_at is None:
                raise _Away
            raise _Stays(refused.sentence or "")
        if library_folders.being_added(conn, origin):
            raise _Stays(not_added(origin, f"nothing in it can be {DOING}"))
        source = Path(row["stl_out_path"])
        pack_folder_within_library(source, origin.path, action="move")
        if not is_folder(source):
            if library_folders.state(conn, origin).unavailable:
                raise _Away
            raise _Stays(NOT_ON_DISK)
        if not move.category and has_no_category(row["category"]):
            raise _Stays(NO_CATEGORY)
        folder = category_folder(to.path, move.category or row["category"])
        target = folder / (pack.new_name or source.name)
        self._refuse_taken(target, to)
        token = library_moves.COPYING_PREFIX + secrets.token_hex(6)
        begun = _Begun(pack, row["id"], source, folder / token, target, source.with_name(token), origin, to)
        made = not folder.exists()
        try:
            library_permissions.make_dirs(folder)
        except OSError as exc:
            raise self._meant(begun, exc) from exc
        try:
            if (origin.id, to.id) not in self._apart and share_address.one_mount(source, folder):
                try:
                    return self._rename(begun)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise _Stays(_cannot_leave(origin, source, exc)) from exc
                    self._apart.add((origin.id, to.id))
            return self._copy(begun, row)
        finally:
            if made:
                library_moves.prune_if_empty(folder)

    def _refuse_taken(self, target: Path, to: LibraryFolder) -> None:
        taken = library_db.pack_names_below(self._conn, str(target.parent))
        if target.parent.is_dir():
            taken = taken.union(os.listdir(target.parent))
        if any(alike(name, target.name) for name in taken):
            raise _Stays(name_taken(to, target.parent.name, target.name))

    # --- on one disk ---

    def _rename(self, begun: _Begun) -> Path | None:
        """One rename in place of the copy. Raises OSError when it is
        refused, with nothing changed."""
        with self._hold.libraries((begun.origin.id, begun.to.id), self._stop) as held:
            if not held:
                return None
            self._still_there(begun)
            self._refuse_taken(begun.target, begun.to)
            self._write_down(begun, library_db.STEP_EXCHANGE, copy=False)
            try:
                os.rename(begun.source, begun.target)
            except OSError:
                library_db.drop_step(self._conn, begun.pack.id)
                raise
            try:
                _record(self._conn, begun.pack.id, begun.pack_id, begun.target, begun.to)
            except Exception:
                os.rename(begun.target, begun.source)
                library_db.drop_step(self._conn, begun.pack.id)
                raise
            _other_copy(begun.source, lambda: deletions.remove_left_behind(begun.source, begun.target))
        logger.info("moved the pack %s to %s", begun.source, begun.target)
        return begun.old

    # --- to another disk ---

    def _copy(self, begun: _Begun, row: sqlite3.Row) -> Path | None:
        try:
            now = listing(begun.source)
            _refuse_undeletable(begun, now)
            self._write_down(begun, library_db.STEP_COPY)
            copy = _Copy(self._conn, begun, row["id"], self._stop, self._progress)
            os.mkdir(begun.copy)
            for _ in range(ROUNDS):
                copy.bring(now)
                copy.finish()
                now = listing(begun.source)
                if not copy.has(now):
                    continue
                with self._hold.libraries((begun.origin.id, begun.to.id), self._stop) as held:
                    if not held:
                        raise copying.CopyStopped
                    now = listing(begun.source)
                    if copy.has(now):
                        self._exchange(begun, copy, now)
                        break
            else:
                raise _Stays(KEEPS_CHANGING)
        except BaseException as exc:
            meant = self._meant(begun, exc) if isinstance(exc, OSError) else exc
            self._undo_copy(begun)
            if meant is not exc:
                raise meant from exc
            raise
        self._bring_index(begun, copy)
        logger.info("copied the pack %s to %s", begun.source, begun.target)
        return begun.old

    def _exchange(self, begun: _Begun, copy: _Copy, now: Listing) -> None:
        """The copy in its place, and the pack's row with it. What fails
        before the row is written is put back; nothing after it fails."""
        self._still_there(begun)
        self._refuse_taken(begun.target, begun.to)
        self._write_down(begun, library_db.STEP_EXCHANGE, copied=now.stamps)
        os.rename(begun.copy, begun.target)
        try:
            try:
                os.rename(begun.source, begun.old)
            except OSError as exc:
                raise _Stays(_cannot_leave(begun.origin, begun.source, exc)) from exc
            copying.force_to_disk(begun.target.parent)
            _record(self._conn, begun.pack.id, begun.pack_id, begun.target, begun.to)
        except BaseException:
            if _is_there(begun.old):
                os.rename(begun.old, begun.source)
            os.rename(begun.target, begun.copy)
            raise
        _other_copy(begun.source, lambda: deletions.remove_copied(begun.source, now.stamps))

    def _bring_index(self, begun: _Begun, copy: _Copy) -> None:
        """The content index told what the copy found out: the dates that the
        other disk keeps less exactly, and each file that was not as the
        last reading had it, whose models and cover are brought in line as
        well. A failure costs nothing: the next reading finds the same."""
        try:
            library_db.restamp_pack_files(self._conn, begun.pack_id, copy.dates_there())
            if copy.unlike_the_index():
                with self._hold.libraries((begun.to.id,), self._stop) as held:
                    if held:
                        reconcile.refresh_pack(
                            self._conn,
                            begun.pack_id,
                            begun.target,
                            load_with_override(self._config.config_path),
                            known=copy.known(),
                        )
        except Exception:  # noqa: BLE001 - the pack has moved; the next reading does this
            logger.exception("could not bring the index of %s in line after its move", begun.target)

    def _undo_copy(self, begun: _Begun) -> None:
        """The copy removed, and the pack left as it was. What cannot be done
        now stays written down, for `settle`: at the next pack, or at the
        next start."""
        step = self._in_hand(begun.pack)
        if step is None:
            return
        try:
            with _watched(self._conn, begun.to, begun.origin):
                _undone(self._conn, step)
        except OSError as exc:
            logger.warning("the copy %s is not removed yet: %s", begun.copy, exc)

    def _meant(self, begun: _Begun, exc: OSError) -> Exception:
        """What an error of the share says of the move."""
        for library in (begun.to, begun.origin):
            if library_folders.state(self._conn, library).unavailable:
                return _Away()
        if exc.errno in _FULL:
            return _Full()
        if access_problems.is_absent(exc):
            return _Changed()
        where = Path(exc.filename) if isinstance(exc.filename, str) else begun.source
        inside = next(
            (where.relative_to(root).as_posix() for root in (begun.source, begun.copy) if where.is_relative_to(root)),
            str(where),
        )
        what = "The folder of the pack" if inside == "." else f"“{access_problems.shown(inside)}”"
        return _Stays(f"{what} could not be copied: {access_problems.describe(where, exc)}.")

    # --- both ---

    def _still_there(self, begun: _Begun) -> None:
        row = library_db.get_pack(self._conn, begun.pack_id)
        if row is None or row["stl_out_path"] != str(begun.source):
            raise _Changed

    def _write_down(
        self, begun: _Begun, step: str, *, copy: bool = True, copied: Mapping[str, Stamp] | None = None
    ) -> None:
        library_db.begin_step(
            self._conn,
            begun.pack.id,
            step,
            from_path=str(begun.source),
            copy_path=str(begun.copy) if copy else None,
            to_path=str(begun.target),
            old_path=str(begun.old) if copy else None,
            copied=copied,
        )

    def _in_hand(self, pack: library_db.MovePack) -> library_db.PackStep | None:
        return next((one for one in library_db.steps_in_hand(self._conn) if one.id == pack.id), None)

    def _delete_old(self, pack: library_db.MovePack, old: Path) -> str:
        step = self._in_hand(pack)
        return "" if step is None else _delete_old(self._conn, self._config, step)


#: Said of a pack that something writes to for as long as it is copied.
KEEPS_CHANGING = (
    "Files in the pack kept changing while the tool copied the pack. "
    "Move the pack again when no other program writes to the pack."
)


@dataclass(frozen=True)
class _Begun:
    """One pack's folders: where the pack is, its copy under a hidden name,
    its place in the other library, and the hidden name its old folder
    gets."""

    pack: library_db.MovePack
    pack_id: int
    source: Path
    copy: Path
    target: Path
    old: Path
    origin: LibraryFolder
    to: LibraryFolder


@dataclass(frozen=True)
class _File:
    """A file copied: as it was listed, and what was read of it."""

    stamp: Stamp
    copied: copying.Copied


class _Copy:
    """The copy of one pack, under its hidden name."""

    def __init__(
        self, conn: sqlite3.Connection, begun: _Begun, pack_id: int, stop: threading.Event, progress: Progress
    ) -> None:
        self._begun = begun
        self._stop = stop
        self._progress = progress
        self._index = {row.relative_path: row for row in library_db.pack_files(conn, pack_id)}
        self._originals = library_db.pack_original_images(conn, pack_id)
        self._files: dict[str, _File] = {}
        self._links: dict[str, tuple[str, Stamp]] = {}
        self._folders: tuple[str, ...] = ()
        #: What was written since the last `finish`.
        self._new: list[Path] = []
        self._there: dict[str, Stamp] = {}

    def has(self, now: Listing) -> bool:
        """Whether the copy is of what is listed `now`, file by file."""
        return (
            {path: one.stamp for path, one in self._files.items()} == now.files
            and self._links == now.links
            and self._folders == now.folders
        )

    def bring(self, now: Listing) -> None:
        """Copy what the copy has not, or has as it was before, and take out
        of it what is gone."""
        source, copy = self._begun.source, self._begun.copy
        for path in [*(self._files.keys() - now.files.keys()), *(self._links.keys() - now.links.keys())]:
            (copy / path).unlink(missing_ok=True)
            self._files.pop(path, None)
            self._links.pop(path, None)
        for path in sorted(set(self._folders) - set(now.folders), reverse=True):
            (copy / path).rmdir()
        for path in now.folders:
            (copy / path).mkdir(exist_ok=True)
        self._folders = now.folders
        for path, (says, stamp) in now.links.items():
            if self._links.get(path) != (says, stamp):
                (copy / path).unlink(missing_ok=True)
                os.symlink(says, copy / path)
                self._links[path] = (says, stamp)
        for path, stamp in sorted(now.files.items()):
            if path not in self._files or self._files[path].stamp != stamp:
                self._one(source / path, copy / path, path, stamp)

    def _one(self, source: Path, copy: Path, path: str, stamp: Stamp) -> None:
        if self._stop.is_set():
            raise copying.CopyStopped
        self._files.pop(path, None)
        copy.unlink(missing_ok=True)

        try:
            copied = copying.copy_hashed(
                source, copy, head_bytes=content_kinds.HEAD_BYTES, cancel=self._stop, on_bytes=self._progress.copied
            )
            after = os.lstat(source)
        except OSError as exc:
            if exc.filename != str(source) or not access_problems.is_absent(exc):
                raise
            # Deleted or renamed meanwhile, or the whole pack was: the next
            # listing tells.
            copy.unlink(missing_ok=True)
            return
        if (after.st_size, after.st_mtime_ns) != stamp or copied.size_bytes != stamp[0]:
            # Written to meanwhile: the next listing shows it as it is then.
            copy.unlink(missing_ok=True)
            return
        known = self._index.get(path)
        if (
            known is not None
            and (known.size_bytes, known.mtime_ns) == library_db.stamp_of(*stamp)
            and known.sha256 != copied.sha256
        ):
            raise _Stays(
                f"“{access_problems.shown(path)}” is damaged: the content of the file has changed since the tool "
                "read the file, and the size and the date have not. Replace the file or delete the file, "
                "then move the pack again."
            )
        self._files[path] = _File(stamp, copied)
        self._new.append(copy)

    def finish(self) -> None:
        """What was written is the library's, whole, and on its disk."""
        source, copy = self._begun.source, self._begun.copy
        library_permissions.apply_tree(copy)
        for path in (*sorted(self._folders, reverse=True), "."):
            try:
                shutil.copystat(source / path, copy / path)
            except OSError:
                pass  # a folder's date is worth nothing to a pack
            library_permissions.apply(copy / path)
        found = listing(copy)
        self._there = found.files
        short = [path for path, one in self._files.items() if found.files.get(path, (-1, 0))[0] != one.stamp[0]]
        if short:
            raise _Stays(f"The copy of “{access_problems.shown(short[0])}” does not have the size of the file.")
        new, self._new = [path for path in self._new if path.exists()], []
        with ThreadPoolExecutor(_SYNCS, thread_name_prefix="to-the-disk") as pool:
            for _ in pool.map(self._to_disk, new):
                pass
        for path in (*found.folders, "."):
            copying.force_to_disk(copy / path)
        copying.force_to_disk(copy.parent)

    def _to_disk(self, path: Path) -> None:
        if self._stop.is_set():
            raise copying.CopyStopped
        copying.force_to_disk(path)

    # --- for the content index ---

    def _is_as_indexed(self, path: str) -> bool:
        known = self._index.get(path)
        return known is not None and (known.size_bytes, known.mtime_ns) == library_db.stamp_of(*self._files[path].stamp)

    def dates_there(self) -> list[tuple[str, int]]:
        """Each file the index knows whose date is another one on the disk
        it was copied to."""
        return [
            (path, self._there[path][1])
            for path in self._index.keys() & self._files.keys()
            if self._is_as_indexed(path) and self._there[path][1] != self._files[path].stamp[1]
        ]

    def unlike_the_index(self) -> bool:
        return bool(self._index.keys() - self._files.keys()) or bool(self.known())

    def known(self) -> dict[str, library_db.IndexedFile]:
        """Each file that the index does not have as it is."""
        found = {}
        for path, one in self._files.items():
            if self._is_as_indexed(path) or not content_index.is_indexed_content(path, self._originals):
                continue
            size, mtime_ns = self._there[path]
            if not access_problems.nameable(path):
                continue
            read = one.copied
            ext = content_kinds.content_ext(Path(path).name, read.head, size, self._begun.target / path)
            found[path] = library_db.IndexedFile(path, size, mtime_ns, read.crc32, read.sha256, ext)
        return found


# --- the pieces that a start needs too ---


def _too_full(to: LibraryFolder, missing: int) -> str:
    more = format_size_short(missing)
    return f"Not enough free space in “{to.label}” for the packs that are left: {more} more is needed."


def _cannot_leave(origin: LibraryFolder, source: Path, exc: OSError) -> str:
    return f"The folder of the pack in “{origin.label}” cannot be changed: {access_problems.describe(source, exc)}."


def _refuse_undeletable(begun: _Begun, now: Listing) -> None:
    """A pack whose old folder the tool could not delete is not copied: the
    files of another account on a network share can be read and no more."""
    refused = cannot_delete(begun.origin, begun.source, now.folders)
    if refused is not None:
        raise _Stays(refused)


# --- what the pop-up asks before a move, and the move of each pack again ---


def not_added(library: LibraryFolder, consequence: str) -> str:
    return f"“{library.label}” has not been added yet, so {consequence}."


def cannot_take(conn: sqlite3.Connection, to: LibraryFolder) -> str | None:
    """Why no pack can be moved to the library `to` now, in a sentence, or
    None."""
    refused = library_folders.refusal(conn, to, DOING, consequence=NOT_TO_IT).sentence
    if refused is None and (to.forgotten_at is not None or library_folders.being_added(conn, to)):
        refused = not_added(to, NOT_TO_IT)
    return refused


def cannot_give(conn: sqlite3.Connection, origin: LibraryFolder) -> str | None:
    """Why no pack of the library `origin` can be moved to another one now, in
    a sentence, or None."""
    refused = library_folders.refusal(conn, origin, DOING).sentence
    if refused is None and library_folders.being_added(conn, origin):
        refused = not_added(origin, f"nothing in it can be {DOING}")
    return refused


def has_no_category(category: str | None) -> bool:
    return not category or is_unsorted(category)


def name_taken(to: LibraryFolder, category: str, name: str) -> str:
    return f"“{to.label}” already has a pack “{name}” in “{category}”."


def cannot_delete(origin: LibraryFolder, source: Path, folders: Sequence[str] = ()) -> str | None:
    """Why the tool could not delete a pack's folder at `source` once the
    pack is copied, in a sentence, or None: of that folder, the one that it is
    in, and the `folders` inside it."""
    for folder in (source.parent, source, *(source / path for path in folders)):
        if not os.access(folder, os.W_OK | os.X_OK):
            refused = PermissionError(errno.EACCES, os.strerror(errno.EACCES))
            inside = folder.relative_to(source.parent).as_posix()
            what = source.parent.name if inside == "." else inside
            return (
                f"The tool cannot delete files in the folder “{access_problems.shown(what)}” "
                f"of “{origin.label}”: {access_problems.describe(folder, refused)}."
            )
    return None


def category_folder(library: Path, category: str, names: Collection[str] | None = None) -> Path:
    """The folder of `category` in a library: the one it has, in its own
    letter case, or the one to make. `names` is what is in the library, for
    who has listed it."""
    names = os.listdir(library) if names is None else names
    if category in names:
        return library / category
    same = [name for name in names if alike(name, category) and is_folder(library / name)]
    return library / (same[0] if same else category)


def _record(conn: sqlite3.Connection, move_pack_id: int, pack_id: int, target: Path, to: LibraryFolder) -> None:
    unit_id = reconcile._adopted_unit_id(target.relative_to(to.path).as_posix(), to.id)
    library_db.pack_has_moved(conn, move_pack_id, pack_id, str(target), adopted_unit_id=unit_id)


@contextmanager
def _watched(conn: sqlite3.Connection, *libraries: LibraryFolder | None) -> Iterator[None]:
    """While this goes on, nothing in these libraries is taken for deleted
    that is only out of reach: a share that was unmounted answers "no such
    file" for all of it."""
    with ExitStack() as watching:
        for library in libraries:
            if library is None:
                continue
            held = library_db.pack_count_in_library_folder(conn, library.id)
            watching.enter_context(
                access_problems.watching(
                    library.path, lambda path=library.path, held=held: not library_folders.look(path, held).unavailable
                )
            )
        yield


def _is_there(path: Path) -> bool:
    """Raises OSError when nobody can tell."""
    try:
        os.lstat(path)
    except OSError as exc:
        if access_problems.is_absent(exc):
            return False
        raise
    return True


def _other_copy(source: Path, remove: Callable[[], deletions.Removal]) -> None:
    """After a pack left `source`: an Unraid share can hold a folder on two
    disks and show one, and then shows the other. The pack has moved, so
    nothing here may fail."""
    try:
        if os.path.lexists(source):
            left = remove()
            if not left.done:
                logger.warning("the pack at %s has moved, but %s under the old name", source, left.describe())
    except OSError:
        logger.exception("could not look for another copy of %s", source)


def _removed(hidden: Path) -> bool:
    """Whether a copy that is not wanted is gone, after an attempt."""
    if not _is_there(hidden):
        return True
    left = deletions.remove_tree(hidden, whole=True)
    if not left.done:
        logger.warning("could not remove %s, a copy cut short: %s", hidden, left.describe())
    return left.done


def _delete_old(conn: sqlite3.Connection, config: Config, step: library_db.PackStep) -> str:
    """The old folder of a pack that has moved, deleted, and what there is
    to say of it. In hand still when its library is not there."""
    note = ""
    if step.old_path is not None:
        old = Path(step.old_path)
        library = library_folders.containing(library_folders.folders(conn), old)
        with _watched(conn, library):
            left = deletions.remove_copied(old, step.copied)
        if not left.done and library is not None and library_folders.state(conn, library).unavailable:
            logger.warning("%s is deleted once “%s” is available again", old, library.label)
            return ""
        if left.locked:
            locked_leftovers.remember(config.config_path, old)
        if not left.done:
            note = f"Some files of the old folder could not be deleted: {left.describe()}. The files are in {old}."
            logger.warning("moved %s to %s, but %s", step.from_path, step.to_path, note)
    library_db.settle_move_pack(conn, step.id, library_db.PACK_MOVED, note)
    return note


def settle(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Finish or undo what a stop cut off, and return what was done, in
    words, for the log: a copy that was not whole is removed, an exchange
    that had begun is finished, and an old folder whose pack has moved is
    deleted. A library that is not there is asked again later. Never while a
    pack is in hand."""
    done: list[str] = []
    steps = library_db.steps_in_hand(conn)
    libraries = library_folders.folders(conn) if steps else []
    for step in steps:
        try:
            said = _settle_one(conn, config, libraries, step)
        except Exception:  # noqa: BLE001 - the server starts whatever this finds
            logger.exception("could not settle the move of %s to %s", step.from_path, step.to_path)
            continue
        if said:
            done.append(said)
    return done


def _settle_one(
    conn: sqlite3.Connection, config: Config, libraries: list[LibraryFolder], step: library_db.PackStep
) -> str:
    source, target = Path(step.from_path), Path(step.to_path)
    origin = library_folders.containing(libraries, source)
    to = library_folders.containing(libraries, target)
    for library in (origin, to):
        # A deletion asks nothing of the library that has the pack now.
        if library is None or (library is to and step.step == library_db.STEP_DELETE):
            continue
        refused = library_folders.refusal(conn, library, "tidied up", keep=False)
        if refused:
            logger.warning("the move of %s to %s, cut short, waits: %s", source, target, refused.sentence)
            return ""
    if step.step == library_db.STEP_DELETE:
        _delete_old(conn, config, step)
        return f"the deletion of {source}, whose pack is at {target} now"
    with _watched(conn, origin, to):
        if step.step == library_db.STEP_EXCHANGE and to is not None and _finished_exchange(conn, step, to):
            _delete_old(conn, config, step)
            return f"the move of {source} to {target}"
        return _undone(conn, step)


def _finished_exchange(conn: sqlite3.Connection, step: library_db.PackStep, to: LibraryFolder) -> bool:
    """An exchange that a stop cut off, finished: the copy has its name, and
    is whole, and nothing has changed where the pack was. False, with
    nothing done, when any of that is not so."""
    source, target = Path(step.from_path), Path(step.to_path)
    row = library_db.get_pack(conn, step.pack_id) if step.pack_id is not None else None
    if row is None or row["stl_out_path"] != step.from_path or not is_folder(target):
        return False
    if step.copy_path is None:
        # A rename, which leaves something only where the share has a
        # second copy of it.
        if _is_there(source) and not listing(source).stamps.items() <= listing(target).stamps.items():
            return False
        _record(conn, step.id, step.pack_id, target, to)
        _other_copy(source, lambda: deletions.remove_left_behind(source, target))
        return True
    if _is_there(Path(step.copy_path)):
        return False
    there = listing(target).stamps
    if any(path not in there or there[path][0] != size for path, (size, _mtime) in step.copied.items()):
        return False
    old = Path(step.old_path or "")
    if _is_there(source):
        if _is_there(old) or listing(source).stamps != step.copied:
            return False
        os.rename(source, old)
    _record(conn, step.id, step.pack_id, target, to)
    return True


def _undone(conn: sqlite3.Connection, step: library_db.PackStep) -> str:
    """The pack where it was, and what was made of a copy of it removed."""
    source, target = Path(step.from_path), Path(step.to_path)
    if step.copy_path is not None:
        copy, old = Path(step.copy_path), Path(step.old_path or "")
        if step.step == library_db.STEP_EXCHANGE:
            if _is_there(old) and not _is_there(source):
                os.rename(old, source)
            if is_folder(source) and is_folder(target) and not _is_there(copy) and _is_its_copy(target, step):
                os.rename(target, copy)
        if not _removed(copy):
            return ""
        library_moves.prune_if_empty(target.parent)
    library_db.drop_step(conn, step.id)
    return f"the tidy-up of a copy to {target}"


def _is_its_copy(target: Path, step: library_db.PackStep) -> bool:
    """Whether a folder with the name that a copy was to have is that copy,
    whole or in part, and not a pack that got the name since."""
    there = listing(target).stamps
    return all(path in step.copied and size <= step.copied[path][0] for path, (size, _mtime) in there.items())
