"""Watches libraries for changes, and gathers what changed by pack.

**A watch on every folder.** Linux tells of what happens directly in a
watched folder (omnichest3d/inotify.py), so each library is kept here as a
tree of its folders, and a notice is a place in that tree: the library's
own folder, a category's, a pack's, or one inside a pack.

**The look places the watches.** A library is watched from a look through
it on (execution/library_look.py), which visits every folder already: each
is watched first and listed after (`Placing`), so what changes meanwhile is
in the listing, in the notices, or in both. So watched always means that
nothing was missed since that look began: after a start of the server,
after the switch, after a fault, it is the same look that begins it.

**A folder made later is listed here**, with everything in it, right after
its watch is placed: a file put into it a moment before is not told of, as
a trial on Unraid showed.

**Moved or gone.** A folder moved or renamed sends two notices, the place
it left and the place it came to, and Linux says that they are one move.
The folder keeps its watch, so here it only hangs elsewhere in the tree:
its pack, or every pack of its category, is remembered with the place the
tool knows it by. One whose second notice does not come has left the
libraries, and is gone, as one deleted is.

**What is not a change.** The tool's own pictures: no folder `_img_` is
watched, nor told of. What a Mac leaves in each folder it opens, and what
a filesystem keeps for a file still open after its deletion.

**When it is read** is asked of `take`: a move at once, a pack once nothing
in it has changed for a minute. Two packs a folder was moved between wait
for each other, so the one reading sees both ends and the models keep what
a person gave them.

Nothing here opens the database or a file. Names are as Python reads them,
a byte that is not UTF-8 as a lone surrogate: such a folder is no pack and
no part of one, and is not watched.
"""

from __future__ import annotations

import errno
import logging
import os
import queue
import select
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import access_problems, inotify
from omnichest3d.constants import IMG_FOLDER_NAME, ORPHANED_FOLDER_PREFIX
from omnichest3d.execution.pack_scan import PackSeen, see_pack
from omnichest3d.inotify import Inotify, Notice
from omnichest3d.library_db.common import _now_iso
from omnichest3d.locked_leftovers import is_locked_leftover
from omnichest3d.macos_metadata import is_macos_metadata_name

logger = logging.getLogger(__name__)

#: How long a pack must have had no change before it is read.
QUIET_SECONDS = 60.0

#: How long a move waits to be followed: long enough for one that goes by
#: way of another name.
MOVED_SECONDS = 2.0

#: How long the second notice of a move may take. Linux puts the two one
#: after the other.
_PAIRED_WITHIN = 1.0

#: Where a folder is in its library, counted from the library's own.
_LIBRARY, _CATEGORY, _PACK = 0, 1, 2


def _is_taken(depth: int, name: str) -> bool:
    """Whether a folder called `name` is one the tool reads, at `depth`:
    what reconcile's walk passes over, and no pack can have in it."""
    if name == IMG_FOLDER_NAME or is_macos_metadata_name(name) or not access_problems.nameable(name):
        return False
    if depth <= _PACK and name.startswith("."):
        return False
    return not (depth == _PACK and name.startswith(ORPHANED_FOLDER_PREFIX))


def _counts(name: str) -> bool:
    """Whether a file called `name` is a change of its pack's."""
    return not (is_macos_metadata_name(name) or is_locked_leftover(name))


class Folder:
    """One folder in a library's tree. A library's own has its whole path
    for a name."""

    __slots__ = ("name", "parent", "wd", "inside", "read_at", "unsure")

    def __init__(self, name: str, parent: Folder | None) -> None:
        self.name = name
        self.parent = parent
        #: Its watch's number, None until it has one.
        self.wd: int | None = None
        self.inside: dict[str, Folder] = {}
        #: A pack's: when a look last began to read it. What was noticed
        #: before is in what it read.
        self.read_at = float("-inf")
        #: A folder it was listed with was not there a moment later: gone,
        #: or this one, or one above it, has another name by now.
        self.unsure = False

    def up(self) -> list[Folder]:
        """It and every folder above it, its library's last."""
        line = [self]
        while line[-1].parent is not None:
            line.append(line[-1].parent)
        return line

    def below(self) -> Iterator[Folder]:
        """It and every folder under it."""
        waiting = [self]
        while waiting:
            folder = waiting.pop()
            waiting.extend(folder.inside.values())
            yield folder

    @property
    def path(self) -> str:
        return "/".join(folder.name for folder in reversed(self.up()))


class SeeAndWatch:
    """reconcile's look at one pack folder (pack_scan.see_pack), with a
    watch placed on each of its folders before that folder is listed. Sent
    to the process that reads packs ahead, where the watches are placed on
    the same instance."""

    def __init__(self, notices: Inotify) -> None:
        self._notices = notices
        #: The server allows no more: none is asked for again.
        self._full = False

    def __call__(self, pack_dir: Path, library_root: Path) -> PackSeen:
        watches: list[tuple[int, str]] = []
        refused: list[tuple[str, int]] = []
        start = len(str(pack_dir)) + 1

        def place(folder: str) -> None:
            inside = folder[start:]
            if not all(_is_taken(_PACK + 1, part) for part in inside.split("/") if part):
                return
            if self._full:
                refused.append((inside or ".", errno.ENOSPC))
                return
            try:
                watches.append((self._notices.add(folder), inside or "."))
            except OSError as exc:
                self._full = self._full or exc.errno == errno.ENOSPC
                refused.append((inside or ".", exc.errno or 0))

        seen = see_pack(pack_dir, library_root, place)
        return PackSeen(
            seen.inside, seen.scan, seen.problems, seen.seconds, seen.began, tuple(watches), tuple(refused)
        )


def _ready(notices: Inotify) -> bool:
    """Whether notices wait to be read, asked without waiting."""
    waiting = select.poll()
    waiting.register(notices.fileno(), select.POLLIN)
    return bool(waiting.poll(0))


@dataclass
class _Library:
    """One library, and how its watching stands."""

    id: int
    root: Folder
    #: How many walks place watches in it now: a look, or the reading of
    #: what was noticed.
    placing: int = 0
    #: Every folder of it is watched, since the look that began at `since`.
    whole: bool = False
    since: str | None = None
    #: The server allowed too few: how many folders it has, once counted.
    too_few: bool = False
    needs: int = 0
    #: The folders that could not be looked at, and so have no watch.
    blind: set[str] = field(default_factory=set)
    #: What went while watches were placed, by its path, with when: a pack
    #: read before that is not put back.
    went: dict[str, float] = field(default_factory=dict)
    #: Notices of it were lost: its watches are kept only to tell when it
    #: is quiet, `heard` its last notice, and the next look places them
    #: anew.
    lost: bool = False
    heard: float = 0.0


@dataclass(frozen=True)
class Move:
    """A pack's folder, where the tool knows it and where it is."""

    folder: Folder = field(repr=False)
    old: str
    new: str


@dataclass(frozen=True)
class Change:
    """A pack's folder in which something changed, or that is new."""

    folder: Folder = field(repr=False)
    path: str


@dataclass(frozen=True)
class Taken:
    """What `take` gives to be read, of one library."""

    library_id: int
    moves: tuple[Move, ...] = ()
    changes: tuple[Change, ...] = ()
    #: The folders of packs that are there no more, as the tool knows them.
    gone: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.moves or self.changes or self.gone)


@dataclass
class _Left:
    """A folder that left its place, until its second notice comes."""

    folder: Folder
    library: _Library
    path: str
    depth: int
    #: The pack it was inside of, for a folder of a pack.
    pack: Folder | None
    at: float
    #: It left while a look read the library: not all it holds is known.
    half_read: bool
    #: The notices from inside it meanwhile, for when its place is known.
    later: list[tuple[Notice, float]] = field(default_factory=list)
    #: When this was noted, by the computer's clock.
    since: float = field(default_factory=time.monotonic)


class Watcher:
    """Every library's tree, the one instance that tells of them, and the
    two threads that keep them: one reads the notices as they come, so
    that their queue does not fill, and one takes each in its turn, which
    can mean listing a folder of a thousand packs."""

    def __init__(
        self,
        *,
        quiet: float = QUIET_SECONDS,
        moved: float = MOVED_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._quiet = quiet
        self._moved_after = moved
        self._clock = clock
        self._notices: Inotify | None = None
        self._lock = threading.RLock()
        self._libraries: dict[int, _Library] = {}
        self._roots: dict[Folder, _Library] = {}
        self._folders: dict[int, Folder] = {}
        #: Notices of a watch nobody has told of yet: placed by the process
        #: that reads ahead, whose answer is on its way.
        self._unknown: dict[int, list[tuple[Notice, float]]] = {}
        #: Watches given back, whose numbers a walk may still tell of: it
        #: had the same watch from the same folder, by another path.
        self._ended: set[int] = set()
        self._left: dict[int, _Left] = {}
        self._changed: dict[Folder, float] = {}
        self._moves: dict[Folder, tuple[str, float]] = {}
        self._gone: dict[str, tuple[int, float]] = {}
        self._together: dict[Folder, set[Folder]] = {}
        self._came: queue.SimpleQueue[tuple[list[Notice], float] | None] = queue.SimpleQueue()
        #: The pipe that tells the reading thread to end, made at the start.
        self._ends = self._end = -1
        self._threads: list[threading.Thread] = []
        self._busy = False
        self._listening = False

    # --- its life ---

    def start(self) -> None:
        """Open the instance, and begin to listen. OSError when the server
        allows this user no more of them."""
        if self._listening:
            return
        if self._ends != -1:
            # Ended by itself, a failure of its reading.
            for thread in self._threads:
                thread.join(timeout=5)
            self._close()
        # A new instance numbers its watches from 1 again.
        self._folders.clear()
        self._unknown.clear()
        self._ended.clear()
        self._notices = Inotify()
        self._ends, self._end = os.pipe()
        self._listening = True
        self._threads = [
            threading.Thread(target=self._read, name="library-notices", daemon=True),
            threading.Thread(target=self._work, name="library-watch", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    @property
    def listening(self) -> bool:
        return self._listening

    def stop(self) -> None:
        """Listen no more. A walk still placing watches is refused each from
        here on, and comes to its end."""
        if not self._listening:
            if self._notices is not None and self._ends != -1:
                # Its threads ended by themselves.
                self._close()
            return
        self._listening = False
        os.write(self._end, b"\0")
        for thread in self._threads:
            thread.join(timeout=5)
        self._close()

    def _close(self) -> None:
        self._notices.close()
        os.close(self._ends)
        os.close(self._end)
        self._ends = self._end = -1

    def _read(self) -> None:
        notices = self._notices
        waiting = select.poll()
        waiting.register(notices.fileno(), select.POLLIN)
        waiting.register(self._ends, select.POLLIN)
        while True:
            # poll and not select, which takes no file numbered past 1023:
            # a server with many files open has those.
            ready = {fd for fd, _events in waiting.poll()}
            if self._ends in ready:
                self._came.put(None)
                return
            try:
                self._came.put((notices.read(), self._clock()))
            except OSError:
                logger.exception("Monitoring: the notices of changes could not be read: nothing is monitored now")
                with self._lock:
                    for library in self._libraries.values():
                        self._forget(library)
                    # Opened again by the next start: the other thread
                    # ends with this one.
                    self._listening = False
                self._came.put(None)
                return

    def _work(self) -> None:
        while True:
            try:
                came = self._came.get(timeout=_PAIRED_WITHIN / 2)
            except queue.Empty:
                came = ([], self._clock())
            if came is None:
                return
            self._busy = True
            for notice in came[0]:
                try:
                    self._handle(notice, came[1])
                except Exception:  # noqa: BLE001 - one notice must not end the watching
                    logger.exception("Monitoring: a notice could not be followed: %r", notice)
                    self._lose(notice.wd)
            self._settle_left()
            self._busy = False

    def caught_up(self, within: float = 10.0) -> bool:
        """Whether every notice so far has been taken in its turn, waited
        for: for the tests."""
        deadline = time.monotonic() + within
        still = 0
        while time.monotonic() < deadline and still < 3:
            time.sleep(0.01)
            more = _ready(self._notices)
            still = 0 if more or self._busy or self._left or not self._came.empty() else still + 1
        return still == 3

    # --- a library's watches, placed by a look ---

    def placing(self, library_id: int, path: Path) -> Placing:
        """Begin to place a library's watches, or to place them again, with
        a look through all of it."""
        with self._lock:
            library = self._libraries.get(library_id)
            if library is not None and library.root.name != str(path):
                self.leave(library_id)
                library = None
            if library is None:
                library = _Library(library_id, Folder(str(path), None))
                self._libraries[library_id] = library
                self._roots[library.root] = library
            elif library.lost:
                # What the tree holds may be wrong: begun anew.
                self._forget(library)
            library.placing += 1
            library.too_few = False
            library.needs = 0
            library.blind.clear()
            return Placing(self, library, self._notices)

    def reading(self, library_id: int) -> Placing | None:
        """As `placing`, for the packs `take` gave: a folder of theirs may
        have no watch yet."""
        with self._lock:
            library = self._libraries.get(library_id)
            if library is None or not library.whole:
                return None
            library.placing += 1
            return Placing(self, library, self._notices)

    def leave(self, library_id: int) -> None:
        """Stop watching a library, and forget what was noticed of it."""
        with self._lock:
            library = self._libraries.pop(library_id, None)
            if library is None:
                return
            self._roots.pop(library.root, None)
            self._forget(library)

    def _forget(self, library: _Library) -> None:
        """Give every watch of it back, and what was noticed with them."""
        library.whole = False
        library.since = None
        library.lost = False
        self._drop(library.root)
        for category in library.root.inside.values():
            category.parent = None
        library.root.inside.clear()
        for path in [path for path, (library_id, _at) in self._gone.items() if library_id == library.id]:
            del self._gone[path]

    def _drop(self, folder: Folder) -> None:
        """A folder taken out of the tree, and all under it, are watched no
        more."""
        for one in folder.below():
            if one.wd is not None:
                if self._folders.get(one.wd) is one:
                    del self._folders[one.wd]
                    self._unwatch(one.wd)
                one.wd = None
            self._changed.pop(one, None)
            self._moves.pop(one, None)
            self._apart(one)

    # --- what the pages and the job ask ---

    def is_whole(self, library_id: int) -> bool:
        """Whether every folder of a library is watched."""
        with self._lock:
            library = self._libraries.get(library_id)
            return library is not None and library.whole

    def whole(self) -> list[int]:
        """The libraries every folder of which is watched."""
        with self._lock:
            return [library.id for library in self._libraries.values() if library.whole]

    def known(self) -> set[int]:
        """The libraries it has anything of."""
        with self._lock:
            return set(self._libraries)

    def since(self, library_id: int) -> str | None:
        """When the look that the watching is whole since began."""
        with self._lock:
            library = self._libraries.get(library_id)
            return library.since if library is not None and library.whole else None

    def too_few(self, library_id: int) -> int | None:
        """How many folders a library has, when the server allowed too few
        to be watched."""
        with self._lock:
            library = self._libraries.get(library_id)
            return library.needs if library is not None and library.too_few else None

    def blind(self, library_id: int) -> int:
        """How many of its folders could not be looked at, and so are not
        watched."""
        with self._lock:
            library = self._libraries.get(library_id)
            return len(library.blind) if library is not None else 0

    def folders(self, library_id: int) -> int:
        """How many folders of a library are watched."""
        with self._lock:
            library = self._libraries.get(library_id)
            return 0 if library is None else sum(1 for one in library.root.below() if one.wd is not None)

    def pack_folders(self, library_id: int) -> set[str]:
        """Every pack folder of a library, as the notices have it."""
        with self._lock:
            library = self._libraries.get(library_id)
            if library is None:
                return set()
            return {pack.path for category in library.root.inside.values() for pack in category.inside.values()}

    def _library_of(self, folder: Folder, library_id: int) -> bool:
        library = self._roots.get(folder.up()[-1])
        return library is not None and library.id == library_id

    def take(self, library_id: int) -> Taken:
        """What can be read now, of a library watched whole, and no longer
        remembered here: whatever changes from now on is another change.
        What was not read after all is given back (`give_back`)."""
        now = self._clock()
        with self._lock:
            library = self._libraries.get(library_id)
            if library is None or not library.whole:
                return Taken(library_id)
            moves = [
                Move(folder, old, folder.path)
                for folder, (old, at) in self._moves.items()
                if now - at >= self._moved_after and self._library_of(folder, library_id)
            ]
            changes = [
                Change(folder, folder.path)
                for folder in self._changed
                if self._library_of(folder, library_id) and self._is_quiet(folder, now)
            ]
            gone = [
                path for path, (where, at) in self._gone.items() if where == library_id and now - at >= self._quiet
            ]
            for move in moves:
                del self._moves[move.folder]
            for change in changes:
                del self._changed[change.folder]
            for change in changes:
                self._apart(change.folder)
            for path in gone:
                del self._gone[path]
            return Taken(library_id, tuple(moves), tuple(changes), tuple(gone))

    def give_back(self, taken: Taken) -> None:
        """What was taken and not read, to be read later."""
        now = self._clock()
        with self._lock:
            if taken.library_id not in self._libraries:
                return
            for move in taken.moves:
                # What happened to it since, it is still known by the first
                # place.
                if not self._is_a_pack(move.folder):
                    for one in dict.fromkeys((move.old, move.new)):
                        library = self._libraries[taken.library_id]
                        self._gone.setdefault(one, (self._whose(one, library), now))
                elif move.folder.path == move.old:
                    self._moves.pop(move.folder, None)
                else:
                    self._moves[move.folder] = (move.old, self._moves.get(move.folder, ("", now))[1])
            for change in taken.changes:
                if self._is_a_pack(change.folder):
                    self._changed.setdefault(change.folder, now)
            for path in taken.gone:
                self._gone.setdefault(path, (taken.library_id, now))

    def to_be_read(self, packs: Iterable[Folder]) -> None:
        """Have these packs read once they are quiet, as if something had
        changed in each: a pack moved that the tool did not know."""
        with self._lock:
            for pack in packs:
                if self._is_a_pack(pack):
                    self._changed.setdefault(pack, self._clock())

    def _is_a_pack(self, folder: Folder) -> bool:
        """Whether a folder that was a pack still is: not one gone, nor one
        moved into another."""
        up = folder.up()
        return len(up) == _PACK + 1 and up[-1] in self._roots

    def _is_quiet(self, pack: Folder, now: float) -> bool:
        """Whether nothing has changed for a minute in the pack, nor in any
        a folder of it was moved to or from."""
        waiting, asked = [pack], {pack}
        while waiting:
            one = waiting.pop()
            changed = self._changed.get(one)
            if changed is not None and now - changed < self._quiet:
                return False
            for other in self._together.get(one, ()):
                if other not in asked:
                    asked.add(other)
                    waiting.append(other)
        return True

    # --- what a notice means ---

    def _handle(self, notice: Notice, at: float) -> None:
        if notice.mask & inotify.OVERFLOW:
            self._lose_everything()
            return
        with self._lock:
            folder = self._folders.get(notice.wd)
            if folder is None:
                self._not_known(notice, at)
                return
            if notice.mask & (inotify.IGNORED | inotify.UNMOUNT | inotify.ITSELF):
                self._watch_ended(notice, folder)
                return
            top = folder.up()[-1]
            if top not in self._roots:
                # Inside a folder whose new place is not known yet.
                for left in self._left.values():
                    if left.folder is top:
                        left.later.append((notice, at))
                return
            library = self._roots[top]
            if library.lost:
                library.heard = max(library.heard, at)
        if notice.mask & inotify.ISDIR:
            self._folder_changed(notice, folder, at)
        elif _counts(notice.name):
            self._changed_in(folder, at)

    def _not_known(self, notice: Notice, at: float) -> None:
        if any(library.placing for library in self._libraries.values()):
            # Its number is on its way, in the answer of the process that
            # placed it.
            self._unknown.setdefault(notice.wd, []).append((notice, at))
        elif not notice.mask & inotify.IGNORED:
            # Placed by a look that was stopped before it told of it.
            self._notices.remove(notice.wd)

    def _watch_ended(self, notice: Notice, folder: Folder) -> None:
        library = self._roots.get(folder)
        if library is not None:
            # The library's own folder: taken away, or its share.
            logger.warning("Monitoring: %s went, and is not monitored anymore", folder.name)
            self._forget(library)
        elif notice.mask & inotify.IGNORED:
            # Its folder's going has a notice of its own.
            del self._folders[notice.wd]
            folder.wd = None

    def _lose(self, wd: int) -> None:
        """A notice was not followed: its library's tree cannot be trusted."""
        with self._lock:
            folder = self._folders.get(wd)
            library = self._roots.get(folder.up()[-1]) if folder is not None else None
            for one in [library] if library is not None else list(self._libraries.values()):
                self._forget(one)

    def _lose_everything(self) -> None:
        logger.warning(
            "Monitoring: more changes came at once than the server keeps, and some were lost: each library is "
            "looked through once it has been quiet for a minute"
        )
        with self._lock:
            for library in self._libraries.values():
                self._lost(library)

    def _lost(self, library: _Library) -> None:
        """What was noticed of it is not all that changed: none of it is
        read, and a look reads all. Its watches stay, to tell when the
        changes have stopped."""
        library.whole = False
        library.since = None
        library.lost = True
        library.heard = self._clock()
        for folder in [one for one in (*self._changed, *self._moves) if self._library_of(one, library.id)]:
            self._changed.pop(folder, None)
            self._moves.pop(folder, None)
        for path in [path for path, (library_id, _at) in self._gone.items() if library_id == library.id]:
            del self._gone[path]

    def is_lost(self, library_id: int) -> bool:
        """Whether notices of it were lost, and no look has begun since."""
        with self._lock:
            library = self._libraries.get(library_id)
            return library is not None and library.lost

    def is_quiet(self, library_id: int) -> bool:
        """Whether nothing has been told of it for a minute."""
        with self._lock:
            library = self._libraries.get(library_id)
            return library is not None and self._clock() - library.heard >= self._quiet

    def _changed_in(self, folder: Folder, at: float) -> None:
        """Something changed directly in `folder`: its pack changed, when
        it is in one."""
        with self._lock:
            up = folder.up()
            if up[-1] in self._roots and len(up) > _PACK:
                self._note(up[-1 - _PACK], at)

    def _note(self, pack: Folder, at: float) -> None:
        if at >= pack.read_at:
            self._changed[pack] = max(at, self._changed.get(pack, at))

    def _folder_changed(self, notice: Notice, parent: Folder, at: float) -> None:
        with self._lock:
            up = parent.up()
            library = self._roots.get(up[-1])
        if library is None:
            return
        depth = len(up)
        if notice.mask & inotify.MOVED_FROM:
            self._leaves(library, parent, notice, depth, at)
        elif notice.mask & inotify.DELETE:
            self._deleted(library, parent, notice.name, depth, at)
        elif notice.mask & (inotify.CREATE | inotify.MOVED_TO):
            with self._lock:
                left = self._left.pop(notice.cookie, None) if notice.mask & inotify.MOVED_TO else None
            if left is None:
                if _is_taken(depth, notice.name):
                    self._grow(parent, notice.name, at)
            elif _is_taken(depth, notice.name):
                self._arrives(library, left, parent, notice.name, depth, at)
            else:
                self._is_gone(left, at)

    def _leaves(self, library: _Library, parent: Folder, notice: Notice, depth: int, at: float) -> None:
        with self._lock:
            path = f"{parent.path}/{notice.name}"
            if library.placing:
                library.went[path] = at
            if _is_taken(depth, notice.name):
                # Now, while the pack it was in is where it was.
                self._changed_in(parent, at)
            folder = parent.inside.pop(notice.name, None)
            if folder is None:
                self._unseen_went(library, parent, notice.name, depth, at)
                return
            pack = parent.up()[-1 - _PACK] if depth > _PACK else None
            folder.parent = None
            self._left[notice.cookie] = _Left(folder, library, path, depth, pack, at, library.placing > 0)

    def _deleted(self, library: _Library, parent: Folder, name: str, depth: int, at: float) -> None:
        with self._lock:
            path = f"{parent.path}/{name}"
            if library.placing:
                library.went[path] = at
            if _is_taken(depth, name):
                self._changed_in(parent, at)
            folder = parent.inside.pop(name, None)
            if folder is None:
                self._unseen_went(library, parent, name, depth, at)
                return
            pack = parent.up()[-1 - _PACK] if depth > _PACK else None
            folder.parent = None
            self._is_gone(_Left(folder, library, path, depth, pack, at, False), at)

    def _unseen_went(self, library: _Library, parent: Folder, name: str, depth: int, at: float) -> None:
        """A folder that had no watch here went: for a pack, one a look is
        reading."""
        if depth == _PACK and _is_taken(depth, name):
            self._gone[f"{parent.path}/{name}"] = (library.id, at)

    def _settle_left(self) -> None:
        """The folders whose second notice did not come: gone from the
        libraries."""
        with self._lock:
            late = time.monotonic() - _PAIRED_WITHIN
            for cookie in [cookie for cookie, left in self._left.items() if left.since <= late]:
                left = self._left.pop(cookie)
                self._is_gone(left, left.at)
            if not any(library.placing for library in self._libraries.values()):
                self._ended.clear()

    def _is_gone(self, left: _Left, at: float) -> None:
        with self._lock:
            self._packs_left(left, at)
            self._drop(left.folder)

    def _packs_left(self, left: _Left, at: float) -> None:
        """The packs a folder was, or held, are gone from where they were.
        The one it was inside of has changed, and was told of as it left."""
        if left.depth > _PACK:
            return
        packs = [left.folder] if left.depth == _PACK else list(left.folder.inside.values())
        for pack in packs:
            path = left.path if pack is left.folder else f"{left.path}/{pack.name}"
            known_as = self._moves.pop(pack, (path, 0.0))[0]
            # Known by where it came from, and by where it was, which a
            # reading of that place, before its move was followed, may have
            # given a row of its own.
            for one in dict.fromkeys((known_as, path)):
                self._gone[one] = (self._whose(one, left.library), at)
            self._changed.pop(pack, None)
            self._apart(pack)

    def _whose(self, path: str, otherwise: _Library) -> int:
        """The library a pack's folder is in, by its path."""
        for root, library in self._roots.items():
            if path.startswith(root.name + "/"):
                return library.id
        return otherwise.id

    def _arrives(
        self, library: _Library, left: _Left, parent: Folder, name: str, depth: int, at: float
    ) -> None:
        """A folder moved to a new place: hung there, with all it holds."""
        folder = left.folder
        with self._lock:
            taken = parent.inside.pop(name, None)
            if taken is not None:
                # One moved over an empty folder tells nothing of that one.
                taken.parent = None
                self._drop(taken)
            if left.depth == depth and depth <= _PACK:
                # Still the packs they were, somewhere else.
                packs = [folder] if depth == _PACK else list(folder.inside.values())
                was = {pack: left.path if pack is folder else f"{left.path}/{pack.name}" for pack in packs}
            else:
                self._packs_left(left, at)
                was = {}
            folder.name, folder.parent = name, parent
            parent.inside[name] = folder
            for pack, old in was.items():
                known_as = self._moves.get(pack, (old, 0.0))[0]
                if known_as == pack.path:
                    del self._moves[pack]
                else:
                    self._moves[pack] = (known_as, at)
            came = self._packs_at(folder, depth) if not was else []
            for pack in came:
                self._note(pack, at)
                if left.pack is not None and left.pack is not pack and self._is_a_pack(left.pack):
                    self._tie(left.pack, pack)
            # Listed here anew, as one whose watch did not follow: a folder
            # that left or came while a look reads, which tells of what it
            # holds by its old place; one renamed while it was being listed;
            # and one that is something else now, since a category, a pack
            # and a pack's folder are not watched for the same folders.
            same = left.depth == depth or (left.depth > _PACK and depth > _PACK)
            unsure = left.half_read or library.placing or any(one.unsure for one in folder.below())
            path, wd = folder.path, folder.wd if same and not unsure else None
        self._did_it_follow(folder, path, wd, at)
        for notice, then in left.later:
            self._handle(notice, then)

    def _did_it_follow(self, folder: Folder, path: str, wd: int | None, at: float) -> None:
        """Whether the folder's watch went with it, as Linux has it: the
        same folder watched again is the same watch. Otherwise everything
        under it is watched anew, and read."""
        try:
            now = self._notices.add(path)
        except OSError:
            return  # moved again since: that has its own notice
        if now == wd:
            return
        with self._lock:
            parent, name = folder.parent, folder.name
            if parent is None or parent.inside.get(name) is not folder:
                return
            depth = len(parent.up())
            known = {pack.path: self._moves[pack] for pack in self._packs_at(folder, depth) if pack in self._moves}
            del parent.inside[name]
            folder.parent = None
            self._drop(folder)
        self._grow(parent, name, at)
        with self._lock:
            again = parent.inside.get(name)
            for pack in self._packs_at(again, depth) if again is not None else ():
                if pack.path in known:
                    self._moves[pack] = known[pack.path]

    def _packs_at(self, folder: Folder, depth: int) -> list[Folder]:
        """The packs a folder at `depth` is, holds, or is inside of."""
        if depth == _CATEGORY:
            return list(folder.inside.values())
        return [folder.up()[-1 - _PACK]]

    def _grow(self, parent: Folder, name: str, at: float) -> None:
        """A folder that came: watched, listed, and so each inside it. The
        packs it brings, or the one it is in, have changed."""
        waiting = [(parent, name)]
        while waiting:
            above, name = waiting.pop()
            with self._lock:
                up = above.up()
                library = self._roots.get(up[-1])
                if library is None:
                    continue  # it has left its place since
                known = above.inside.get(name)
                if known is not None and known.wd is not None:
                    continue
                folder = known or Folder(name, above)
                above.inside[name] = folder
                path, depth = folder.path, len(up)
            found = self._list(path, folder, library)
            if library.too_few:
                return
            if found is None:
                with self._lock:
                    if above.inside.get(name) is folder:
                        del above.inside[name]
                        folder.parent = None
                        self._drop(folder)
                    above.unsure = True
                continue
            if depth >= _PACK:
                self._changed_in(folder, at)
            waiting.extend((folder, one) for one in found if _is_taken(depth + 1, one))

    def _list(self, path: str, folder: Folder, library: _Library) -> list[str] | None:
        """Watch a folder, then list the folders in it. None when it is
        there no more."""
        for _try in range(3):
            if folder.wd is not None:
                break
            try:
                wd = self._notices.add(path)
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    self._no_more(library)
                if exc.errno not in (errno.EACCES, errno.EPERM):
                    return None
                library.blind.add(path)
                return []
            with self._lock:
                if wd not in self._ended:
                    self._know(wd, folder, now=True)
        if folder.wd is None:
            return None  # given back each time: taken as one that went
        try:
            with os.scandir(path) as entries:
                return [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
        except OSError as exc:
            if access_problems.is_absent(exc):
                return None
            library.blind.add(path)
            return []

    def _no_more(self, library: _Library) -> None:
        """The server allows no more watches: the library is not watched at
        all, rather than partly."""
        with self._lock:
            library.needs = sum(1 for _one in library.root.below())
            self._forget(library)
            library.too_few = True

    # --- small things, all under the lock ---

    def _know(self, wd: int, folder: Folder, *, now: bool = False) -> None:
        """A watch's number is told of, with what was noticed by it before.
        One known already stays what it is, when the folder was read a
        while ago: the notices since say better where it is. Not when it
        was watched just `now`, by the path it has."""
        before = self._folders.get(wd)
        if before is folder or (before is not None and not now):
            return
        if before is not None:
            before.wd = None
        self._folders[wd] = folder
        folder.wd = wd
        waited = self._unknown.pop(wd, None)
        for notice, at in waited or ():
            self._came.put(([notice], at))

    def _unwatch(self, wd: int) -> None:
        self._ended.add(wd)
        self._notices.remove(wd)

    def _tie(self, one: Folder, other: Folder) -> None:
        self._together.setdefault(one, set()).add(other)
        self._together.setdefault(other, set()).add(one)

    def _apart(self, folder: Folder) -> None:
        for other in self._together.pop(folder, ()):
            ties = self._together.get(other)
            if ties is not None:
                ties.discard(folder)
                if not ties:
                    del self._together[other]


class Placing:
    """A library's watches as a look places them, folder by folder. What
    reconcile's walk is given (reconcile.reconcile_library, `placing`)."""

    def __init__(self, watcher: Watcher, library: _Library, notices: Inotify) -> None:
        self._watcher = watcher
        self._library = library
        self._notices = notices
        self._began = _now_iso()
        #: What each pack folder is seen by, in the walk's other process.
        self.see = SeeAndWatch(notices)

    @property
    def folders(self) -> int:
        """How many of the library's folders are watched."""
        return self._watcher.folders(self._library.id) if self._is_its else 0

    @property
    def too_few(self) -> int | None:
        """How many folders the library has, when the server allows too few
        to be watched."""
        return self._watcher.too_few(self._library.id) if self._is_its else None

    @property
    def _is_its(self) -> bool:
        """Whether the library is still the one this look places watches
        in: not one whose switch was turned off meanwhile."""
        return self._watcher._libraries.get(self._library.id) is self._library

    def listing(self, folder: Path) -> None:
        """Before the library's own folder is listed, and each category's."""
        watcher, library = self._watcher, self._library
        with watcher._lock:
            if not self._is_its:
                return
            own = str(folder) == library.root.name
            library.needs += 1
            if library.too_few:
                return
            if not own and not _is_taken(_CATEGORY, folder.name):
                return
            try:
                wd = self._notices.add(str(folder), itself=own)
            except OSError as exc:
                self._refused(str(folder), exc.errno or 0)
                return
            one = library.root if own else library.root.inside.setdefault(
                folder.name, Folder(folder.name, library.root)
            )
            library.blind.discard(str(folder))
            watcher._know(wd, one, now=True)

    def seen(self, pack_dir: Path, seen: PackSeen) -> None:
        """A pack folder was read: its watches are told of, and what was
        noticed in it before the reading began is read."""
        watcher, library = self._watcher, self._library
        with watcher._lock:
            library.needs += len(seen.watches) + len(seen.refused)
            category = library.root.inside.get(pack_dir.parent.name) if self._is_its else None
            paths = (str(pack_dir), str(pack_dir.parent))
            went = max(library.went.get(path, 0.0) for path in paths) > seen.began
            if category is None or library.too_few or went:
                self._give_back(seen)
                if self._is_its and not library.too_few:
                    # Read where it is no more.
                    watcher._gone[str(pack_dir)] = (library.id, watcher._clock())
                return
            for inside, number in seen.refused:
                self._refused(str(pack_dir) if inside == "." else f"{pack_dir}/{inside}", number)
                if library.too_few:
                    self._give_back(seen)
                    return
            for wd, inside in seen.watches:
                library.blind.discard(str(pack_dir) if inside == "." else f"{pack_dir}/{inside}")
                above, folder = category, category
                for part in (pack_dir.name, *(inside.split("/") if inside != "." else ())):
                    above, folder = folder, folder.inside.setdefault(part, Folder(part, folder))
                known = watcher._folders.get(wd)
                if known is None and wd not in watcher._ended:
                    watcher._know(wd, folder)
                elif known is not folder and folder.wd is None and above.wd is not None:
                    # Known somewhere else, or watched no more: it was moved
                    # about this time, and which of its places is the later
                    # one only the share can say. Looked for there in its
                    # turn, after the notices that came before this.
                    came = Notice(above.wd, inotify.CREATE | inotify.ISDIR, 0, folder.name)
                    watcher._came.put(([came], watcher._clock()))
            pack = category.inside.get(pack_dir.name)
            if pack is not None:
                pack.read_at = seen.began
                if watcher._changed.get(pack, seen.began) < seen.began:
                    del watcher._changed[pack]

    def _refused(self, folder: str, number: int) -> None:
        if number == errno.ENOSPC:
            needs = self._library.needs
            self._watcher._forget(self._library)
            self._library.too_few, self._library.needs = True, needs
        elif number in (errno.EACCES, errno.EPERM):
            self._library.blind.add(folder)
        # Anything else is a folder that went, or a link, since it was
        # listed: its notice says so.

    def _give_back(self, seen: PackSeen) -> None:
        for wd, _inside in seen.watches:
            if wd not in self._watcher._folders:
                self._watcher._unwatch(wd)

    def finished(self, whole: bool) -> None:
        """The walk is over. `whole`, every folder of the library was seen,
        and it is watched from here on."""
        watcher, library = self._watcher, self._library
        with watcher._lock:
            library.placing -= 1
            if not library.placing:
                library.went.clear()
            if not any(one.placing for one in watcher._libraries.values()):
                for wd in watcher._unknown:
                    self._notices.remove(wd)
                watcher._unknown.clear()
            if not self._is_its or library.too_few:
                return
            if whole and library.root.wd is not None and not library.lost:
                library.whole = True
                library.since = self._began
            elif not library.whole and not library.lost:
                # A lost one keeps them, to tell when it is quiet.
                watcher._forget(library)
