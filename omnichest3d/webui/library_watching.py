"""Watches the libraries of a Docker install for changes, and has what
changed read.

**Which libraries.** Each whose *Watch for changes* is on, on Admin →
Settings, as every library's is from the start, and which is on this
computer: one on another computer's share reports none of that computer's
changes (share_address.on_another_computer). Watched from the moment it
has been added.

**What it decides**, once a second: whether something noticed is due and
nothing is in the way, and then starts its reading
(webui/library_changes.py). And once a minute: whether a library that is
to be watched is not, and then starts the look that begins it
(webui/library_looks.py). All of it in the looks' slot, one at a time.

**Nothing is read that the tool did itself.** A pack it has renamed has
its row at the new place, and one it has deleted has none: such a notice
starts nothing. A pack it wrote into is read, finds nothing new, and says
nothing in the log.

**A look an admin stopped** is not begun again after a minute: the library
is watched again from the next look through it, at its hour or after the
next start, or once its switch is turned off and on.

**When the watching fails**: a library that should be watched and is not
is named in the top bar's warnings once it has not been for the minutes
Admin → Settings sets, 10 to start with, and tried again every minute
meanwhile. One that needs more watched folders than the server allows is
named at once, since waiting does not mend it, and tried again once the
server allows more. One whose notices were lost keeps its watches until no
notice has come for a minute, and is then looked through. Its warning
dismissed, it stays away until the library has been watched again, or a
look or a refresh finds a change there that the watching would have told
of.

**Its scheduled look is skipped** while it has been watched without a
break since a look or a refresh of it finished (`continuous`): that look
would find nothing the watching did not."""

from __future__ import annotations

import errno
import logging
import sqlite3
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from markupsafe import Markup, escape

from omnichest3d import inotify, library_db, library_folders, needed, settings, share_address
from omnichest3d.config import Config
from omnichest3d.execution import library_look
from omnichest3d.execution.library_look import LOOK_ACTION
from omnichest3d.execution.library_watch import Placing, Taken, Watcher
from omnichest3d.library_db.common import _now_iso
from omnichest3d.webui import activity, library_changes, library_looks
from omnichest3d.webui.times_ago import ago
from omnichest3d.webui.tool_warnings import ToolWarning

logger = logging.getLogger(__name__)

EVERY = 1.0
#: How often a library that is to be watched and is not is looked after.
TRIES_EVERY = 60.0

ON, BUSY, OFF, FAULT = "on", "busy", "off", "fault"
#: A library's warning, by its id.
WARNING_KEY = needed.LIBRARY_WATCH
#: What a library needs that it lacks: the advice under its switch.
RAISE = "Raise fs.inotify.max_user_watches on the server. The tool then tries again within a minute."

SWITCHED_OFF = "Not monitored: switched off in Library settings."
#: Why a library is not watched after notices of it were lost.
LOST = "too many changes came at once. The tool looks through it once they stop"
ELSEWHERE = "Not monitored: this library is on another machine, which cannot report changes."


@dataclass(frozen=True)
class Watched:
    """How a library's watching stands, for the pages: green, blue, grey or
    orange, and the words behind the icon."""

    key: str
    words: Markup | str
    #: It can be watched, so its row has the switch; otherwise the words
    #: are in the switch's place.
    has_switch: bool = True
    switched_on: bool = True
    #: What an admin can do about it, under the switch.
    advice: str = ""

    @property
    def crossed_out(self) -> bool:
        return self.key in (OFF, FAULT)


class LibraryWatching:
    def __init__(
        self,
        state,
        config: Config,
        *,
        watcher: Watcher | None = None,
        every: float = EVERY,
        tries_every: float = TRIES_EVERY,
    ) -> None:
        self._state = state
        self._config = config
        self.watcher = watcher or Watcher()
        self._every = every
        self._tries_every = tries_every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: Held while the watching is opened, and while the server closes it.
        self._opening = threading.Lock()
        #: When the libraries not watched are next looked after.
        self._next_try = 0.0
        #: Why each library that should be watched is not, and since when.
        self._why: dict[int, tuple[str, str]] = {}
        #: How many watches the server allowed when a library needed more.
        self._allowed: dict[int, int | None] = {}
        #: Those whose look an admin stopped.
        self._stopped: set[int] = set()
        #: Why the watching could not be opened, and since when.
        self._closed: tuple[str, str] | None = None
        #: When the warnings are next looked at, and the keys put.
        self._next_warning = 0.0
        self._warned: set[str] = set()
        #: The warnings of the libraries where a change was missed since.
        self._missed: set[str] = set()

    # --- its life ---

    def start(self) -> None:
        """Open the watching, and begin to look after it. Before the look
        after a start, which places the first watches."""
        self._open()
        self._thread = threading.Thread(target=self._run, name="library-watching", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._opening:
            self.watcher.stop()

    def _open(self) -> bool:
        """Open the watching if it is not: whether it is open now. Never
        once the server stops: the look after a start, still going, would
        open it again as it reached a library."""
        with self._opening:
            if self._stop.is_set():
                return False
            if self.watcher.listening:
                self._closed = None
                return True
            try:
                self.watcher.start()
            except OSError as exc:
                if self._closed is None:
                    logger.warning(
                        "Monitoring: no library can be monitored: %s. It is tried again every minute", exc
                    )
                    self._closed = (_cannot_open(exc), _now_iso())
                return False
            self._closed = None
            return True

    def _run(self) -> None:
        # The look after a start comes first.
        self._next_try = time.monotonic() + self._tries_every
        while not self._stop.wait(self._every):
            try:
                self.look_after()
            except Exception:
                logger.exception("the libraries being watched could not be looked after")

    # --- what it decides ---

    def look_after(self) -> bool:
        """Start what is due, if nothing is in the way. Whether it started
        anything."""
        if time.monotonic() >= self._next_warning:
            self._next_warning = time.monotonic() + self._tries_every
            self.warn()
        jobs = self._state.look_jobs
        with self._state.look_starts:
            if jobs.closed or (jobs.current is not None and jobs.current.status == "running"):
                return False
            if library_looks.what_else_it_waits_for(self._state) is not None:
                return False
            noticed = self._due()
            if noticed:
                if library_changes.start(self._state, self._config, noticed):
                    return True
                for taken in noticed:
                    self.watcher.give_back(taken)
                return False
            if time.monotonic() < self._next_try:
                return False
            self._next_try = time.monotonic() + self._tries_every
            chosen = self._to_begin()
            return bool(chosen) and library_looks.start(
                self._state, self._config, only=chosen, why=library_look.TO_WATCH_IT
            )

    def _due(self) -> list[Taken]:
        """What was noticed and can be read now, less what the tool knows."""
        taken = [self.watcher.take(library_id) for library_id in self.watcher.whole()]
        taken = [one for one in taken if one]
        if not taken:
            return []
        held = {folder_id for _holder, folder_id in self._state.library_lock.holders()}
        noticed = []
        conn = library_db.connect(self._config.database_path)
        try:
            for one in taken:
                if None in held or one.library_id in held:
                    # A press has the library: read when it has ended.
                    self.watcher.give_back(one)
                else:
                    noticed.append(self._less_what_is_known(conn, one))
        finally:
            conn.close()
        return [one for one in noticed if one]

    def _less_what_is_known(self, conn: sqlite3.Connection, taken: Taken) -> Taken:
        def row(path: str) -> sqlite3.Row | None:
            return library_db.find_pack_by_stl_out_path(conn, path)

        moves = tuple(move for move in taken.moves if row(move.old) is not None)
        new = [move.folder for move in taken.moves if row(move.old) is None and row(move.new) is None]
        self.watcher.to_be_read(new)
        gone = []
        for path in taken.gone:
            pack = row(path)
            if pack is not None and pack["missing_since"] is None:
                gone.append(path)
        return Taken(taken.library_id, moves, taken.changes, tuple(gone))

    def _to_begin(self) -> list[int]:
        """The libraries that are to be watched, are not, and can be looked
        through now. Those no longer to be watched are let go."""
        if not self._open():
            return []
        chosen = []
        conn = library_db.connect(self._config.database_path)
        try:
            known = library_folders.folders(conn)
            for library_id in self.watcher.known() - {library.id for library in known}:
                self.watcher.leave(library_id)
            for library in known:
                if not self._is_to_be_watched(conn, library):
                    self.watcher.leave(library.id)
                elif self.watcher.is_whole(library.id) or not self._can_begin(conn, library):
                    # One watched is not asked whether it is there: every
                    # minute, that could keep a server's disks awake.
                    continue
                elif self.watcher.is_lost(library.id) and not self.watcher.is_quiet(library.id):
                    # A look now would find the changes still coming.
                    with self._lock:
                        self._say_why(library.id, LOST)
                elif library_folders.state(conn, library).unavailable:
                    self.ended(library.id, "the library is not there")
                else:
                    chosen.append(library.id)
        finally:
            conn.close()
        return chosen

    def _is_to_be_watched(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> bool:
        return (
            library.set_aside_at is None
            and library.forgotten_at is None
            and library_db.library_schedule(conn, library.id).watched
            and not share_address.on_another_computer(library.path)
        )

    def _can_begin(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> bool:
        if library.id in self._stopped or library_look.why_not(conn, library) is not None:
            return False
        # Too few allowed, as many as then: looking again would change
        # nothing.
        return library.id not in self._allowed or self._allowed[library.id] != inotify.watches_allowed()

    # --- what the looks and the readings tell it ---

    def placing(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> Placing | None:
        """How a look through `library` places its watches; None when it is
        not to be watched."""
        if not self._is_to_be_watched(conn, library) or not self._open():
            return None
        return self.watcher.placing(library.id, library.path)

    def looked(self, library: library_folders.LibraryFolder, *, by_hand: bool) -> None:
        """A look that placed watches is over, stopped `by_hand` or not."""
        with self._lock:
            self._stopped.discard(library.id)
            self._allowed.pop(library.id, None)
            if self.watcher.is_whole(library.id):
                self._why.pop(library.id, None)
                return
            needs = self.watcher.too_few(library.id)
            if self.watcher.is_lost(library.id):
                why = LOST
            elif needs is not None:
                allowed = self._allowed[library.id] = inotify.watches_allowed()
                why = f"this server allows {allowed or 0:,} monitored folders, and this library needs {needs:,}"
            elif by_hand:
                self._stopped.add(library.id)
                why = "the first look through the library was stopped"
            else:
                why = "the first look through the library did not finish"
            self._say_why(library.id, why)

    def continuous(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> str | None:
        """Since when a library has been watched without a break, when a
        look or a refresh of it that began since has finished; None
        otherwise."""
        since = self.watcher.since(library.id)
        if since is None or not library_db.finished_since(conn, library.id, since):
            return None
        return since

    def warn(self) -> None:
        """Put in the top bar's warnings each library that should be
        watched and has not been for long enough, and take out the rest.
        One that is watched again, or is not to be, is over; any other is
        left out for now, as while a look goes through it."""
        warnings = getattr(self._state, "tool_warnings", None)
        if warnings is None:
            return
        conn = library_db.connect(self._config.database_path)
        try:
            after = timedelta(minutes=settings.saved_or_default(conn, settings.WATCH_WARNING_MINUTES))
            put, waiting = {}, set()
            for library in library_folders.folders(conn):
                warning = self._warning(conn, library, after)
                if warning is not None:
                    put[warning.key] = warning
                elif self._is_to_be_watched(conn, library) and not self.watcher.is_whole(library.id):
                    waiting.add(f"{WARNING_KEY}{library.id}")
                else:
                    warnings.take(f"{WARNING_KEY}{library.id}")
        finally:
            conn.close()
        for key in self._warned - put.keys():
            if key in waiting:
                warnings.withdraw(key)
            else:
                warnings.take(key)
        missed, self._missed = self._missed, set()
        for warning in put.values():
            warnings.put(warning)
            if warning.key in missed:
                warnings.needed(warning.key)
        self._warned = set(put)

    def missed(self, key: str) -> None:
        """A look or a refresh found a change in the library of the
        warning `key`. Judged at the next `warn`: the look may have begun
        the watching."""
        self._missed.add(key)

    def _warning(
        self, conn: sqlite3.Connection, library: library_folders.LibraryFolder, after: timedelta
    ) -> ToolWarning | None:
        watched = self.of(conn, library)
        if watched is None or watched.key != FAULT:
            return None
        key, name = f"{WARNING_KEY}{library.id}", f"“{library.label}”"
        needs = self.watcher.too_few(library.id)
        if needs is not None and self.watcher.listening:
            allowed = inotify.watches_allowed() or 0
            words = (
                f"{name} is not monitored: this server allows {allowed:,} monitored folders, "
                f"and it needs {needs:,}"
            )
            page = f"/admin/libraries/{library.id}/settings#library-{library.id}-watch"
            return ToolWarning(key=key, words=words, page=page)
        since = self._closed[1] if self._closed is not None else self._why.get(library.id, ("", None))[1]
        began = _moment(since)
        if began is None or datetime.now(timezone.utc) - began < after:
            return None
        return ToolWarning(
            key=key,
            words=f"{name} has not been monitored since",
            page=f"/admin/libraries?library={library.id}",
            since=since,
        )

    def ended(self, library_id: int, why: str) -> None:
        """A library is watched no more, for `why`, until a look has gone
        through it."""
        self.watcher.leave(library_id)
        with self._lock:
            self._say_why(library_id, why)

    def _say_why(self, library_id: int, why: str) -> None:
        since = self._why[library_id][1] if library_id in self._why else _now_iso()
        self._why[library_id] = (why, since)

    def switched(self, library_id: int, on: bool) -> None:
        """The switch was turned: off, it is watched no more at once; on, a
        look through it starts as soon as nothing is in the way."""
        with self._lock:
            self._stopped.discard(library_id)
            self._allowed.pop(library_id, None)
            self._why.pop(library_id, None)
        if on:
            self._next_try = 0.0
        else:
            self.watcher.leave(library_id)

    # --- what the pages say ---

    def of(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> Watched | None:
        """How a library's watching stands; None for one it has nothing to
        say of, set aside or forgotten."""
        if library.set_aside_at is not None or library.forgotten_at is not None:
            return None
        if share_address.on_another_computer(library.path):
            return Watched(OFF, ELSEWHERE, has_switch=False)
        if not library_db.library_schedule(conn, library.id).watched:
            return Watched(OFF, SWITCHED_OFF, switched_on=False)
        looking = self._looking(library.id)
        if looking is not None:
            return Watched(BUSY, looking)
        if self.watcher.is_whole(library.id):
            return Watched(ON, self._watched_words(conn, library.id))
        if library_look.why_not(conn, library) is not None:
            latest = library_db.latest_import(conn, library.id)
            if latest is not None and latest["status"] == "finished":
                return Watched(OFF, "Not monitored yet: Add a library waits for an answer.")
            added = library_db.an_import_has_finished(conn, library.id)
            until = "refreshed" if added else "added"
            return Watched(OFF, f"Not monitored yet: monitoring begins once the library is {until}.")
        if not self.watcher.listening:
            why, since = self._closed or ("the tool could not listen for changes", _now_iso())
            return Watched(FAULT, Markup("Not monitored since {}: {}.").format(_time(since), why))
        why = self._why.get(library.id)
        if why is not None:
            advice = RAISE if self.watcher.too_few(library.id) is not None else ""
            words = Markup("Not monitored since {}: {}.").format(_time(why[1]), escape(why[0]))
            return Watched(FAULT, words, advice=advice)
        return Watched(BUSY, "Not monitored yet: the tool looks through the library first.")

    def _watched_words(self, conn: sqlite3.Connection, library_id: int) -> Markup:
        read_at = library_db.change_read_at(conn, library_id)
        if read_at is not None:
            return Markup("Monitored. Last change read {}.").format(ago(read_at))
        since = self.watcher.since(library_id)
        return Markup("Monitored since {}. No change yet.").format(_time(since))

    def _looking(self, library_id: int) -> str | None:
        """What a look through the library says of itself."""
        job = self._state.look_jobs.current
        if job is None or job.status != "running" or job.action != LOOK_ACTION or job.folder_id != library_id:
            return None
        task = next((one for one in activity.snapshot(self._state, glance=False).tasks if one.slot == "looks"), None)
        far = f": {task.percent}" if task is not None and task.share is not None else ""
        doing = job.payload.why if job.payload.why == library_look.AFTER_A_START else "for changes"
        return f"Looking {doing}{far}. Changes made now are read too."


def _cannot_open(exc: OSError) -> str:
    """Why the watching could not be opened, as the icon says it."""
    if exc.errno == errno.EMFILE:
        return "the server allows no more programs to monitor folders (fs.inotify.max_user_instances)"
    return f"the tool could not listen for changes ({exc.strerror or exc})"


def _moment(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _time(iso: str | None) -> Markup:
    """A moment, which the page writes by its reader's clock."""
    return Markup('<time datetime="{0}">{0}</time>').format(iso or "")


def of(state) -> LibraryWatching | None:
    """The install's watching, or None where it has none."""
    return getattr(state, "library_watching", None)


def watched_of(state, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> Watched | None:
    watching = of(state)
    return None if watching is None else watching.of(conn, library)


def stopped_by_hand(state, conn: sqlite3.Connection, library_ids: Iterable[int]) -> None:
    """An admin stopped the look before it came to these libraries."""
    watching = of(state)
    if watching is None:
        return
    for library in library_folders.folders(conn):
        if library.id in set(library_ids) and not watching.watcher.is_whole(library.id):
            watching.looked(library, by_hand=True)


__all__: Sequence[str] = ("LibraryWatching", "Watched", "of", "stopped_by_hand", "watched_of")
