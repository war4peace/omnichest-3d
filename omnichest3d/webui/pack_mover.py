"""The line of moves of packs to another library, in the server.

The moves are in the database (library_db/pack_moves.py), so a restart keeps
them, and so does a Pause. A thread started and stopped with the server
starts the first one's job in the slot of the moves; it looks every few
seconds, and at once after a press. One move after another, and one pack at a
time (execution/move_packs.py): two copies at once would make the disks slower
for both.

A move that is paused, by an admin or for want of space, keeps its place, and
those behind it wait: they were checked for the space that it leaves them.

A Pause and a Stop are written down before the job is told, so a server
killed in between finds what was pressed. A stop of the server and a Restart
tell the job and write nothing: the move is `running` still, and goes on
after the start.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import threading
from collections import defaultdict, deque
from collections.abc import Iterable

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import move_packs
from omnichest3d.webui import activity
from omnichest3d.webui.job_payloads import MovingPacks
from omnichest3d.webui.library_lock import MovesPacks
from omnichest3d.webui.pipeline_jobs import ProgressSnapshot

logger = logging.getLogger(__name__)

EVERY = 5.0

#: What a move calls itself to what needs the libraries alone.
_READER = activity.KINDS[activity.MOVE_ACTION].plain


class MovedPacks:
    """The packs whose place in the lists has changed since this server
    started: a move was asked for them, they have moved, or they stay after
    all. For the pages that were drawn before: each page keeps the mark it was
    drawn with, and asks what changed since when the top bar, which asks for
    itself, has another."""

    #: How many packs back it can say; a page drawn before that is drawn again.
    KEPT = 5000

    def __init__(self) -> None:
        #: Of this start: a number alone would mean other packs after the next.
        self._start = secrets.token_hex(4)
        self._count = 0
        self._packs: deque[int] = deque(maxlen=self.KEPT)
        self._lock = threading.Lock()

    def add(self, packs: list[int]) -> None:
        """Once the database has the change, so that a page drawn with the
        new mark shows it."""
        with self._lock:
            self._packs.extend(packs)
            self._count += len(packs)

    @property
    def mark(self) -> str:
        return f"{self._start}-{self._count}"

    def since(self, mark: str) -> tuple[str, list[int] | None]:
        """The mark now, and the packs changed since `mark`; None where that is
        not known, before this start or too many packs ago."""
        with self._lock:
            start, _, count = mark.partition("-")
            if start != self._start or not count.isdecimal() or len(count) > 15:
                return self.mark, None
            missed, kept = self._count - int(count), list(self._packs)
            if not 0 <= missed <= len(kept):
                return self.mark, None
            return self.mark, sorted(set(kept[len(kept) - missed :]))


class PackMover:
    def __init__(self, state, config: Config, *, every: float = EVERY) -> None:
        self._state = state
        self._config = config
        self._every = every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._looking = threading.Lock()
        #: What the job in the slot is doing; None when there is none.
        self.progress: move_packs.Progress | None = None
        self.moved = MovedPacks()
        #: Set by a Stop of the move in hand, for what the pages say of it.
        self._ending = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="pack-mover", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """The pack in hand is let go of, and the move goes on at the next
        start."""
        self._stop.set()
        self._state.move_jobs.cancel()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            try:
                self.look()
            except Exception:
                logger.exception("the line of moves to another library could not be looked at")
            if self._stop.wait(self._every):
                return

    def look(self) -> bool:
        """Start the first move of the line, if it is not paused and nothing
        is in the way. Whether it was."""
        with self._looking:
            jobs = self._state.move_jobs
            running = jobs.current is not None and jobs.current.status == "running"
            if self._stop.is_set() or jobs.closed or running or jobs.short_of_room() is not None:
                return False
            conn = library_db.connect(self._config.database_path)
            try:
                first = next(iter(library_db.pack_moves_in_line(conn)), None)
                if first is None or first.state == library_db.MOVE_PAUSED:
                    return False
                progress = move_packs.Progress(first.id)
                progress.count(library_db.move_counts(conn, first.id))
                to = library_folders.folder(conn, first.to_folder_id)
            finally:
                conn.close()
            assert to is not None  # its rows go with the library's
            # Refused while a category is renamed or merged, which needs the
            # libraries' folders to itself.
            if self._state.library_lock.start_reading(_READER) is not None:
                return False
            self._ending = threading.Event()
            payload = MovingPacks(first.id, activity.move_words(progress.packs, to.label), progress, self._ending)
            started = jobs.start(
                activity.MOVE_ACTION, lambda cancel: self._move(progress, cancel), then=self.look, payload=payload
            )
            if not started:
                self._state.library_lock.stop_reading(_READER)
            return started

    def _move(self, progress: move_packs.Progress, cancel: threading.Event) -> str:
        state, move_id = self._state, progress.move_id
        self.progress = progress
        progress.tell = lambda: self._tell(progress)
        hold = MovesPacks(
            state.library_lock,
            self.progress,
            also=lambda: "the database being backed up" if state.pictures_copy.is_set() else None,
        )
        conn = library_db.connect(self._config.database_path)

        settled = library_db.move_counts(conn, move_id).settled

        def counted() -> library_db.MoveCounts:
            # More than one where a pack that a stop had cut off was finished
            # first.
            nonlocal settled
            counts = library_db.move_counts(conn, move_id)
            if counts.settled > settled:
                self.moved.add(library_db.last_settled(conn, move_id, counts.settled - settled))
            settled = counts.settled
            return counts

        def after_a_pack() -> None:
            progress.count(counted())
            progress.copied_bytes = 0
            self._tell(progress)

        try:
            self._tell(progress)
            move_packs.run_move(
                conn, self._config, move_id, hold=hold, stop=cancel, progress=progress, changed=after_a_pack
            )
            counts = counted()
            self._draw(conn, progress.added)
        except Exception as exc:
            # Begun again every few seconds, it would fail as often.
            library_db.pause_pack_move(conn, move_id, f"The move ended with an error: {exc}.")
            raise
        finally:
            conn.close()
            self.progress = None
            state.library_lock.stop_reading(_READER)
            # Over, or paused by itself: the panel lists it as it is now.
            activity.forget_glance(state)
        return activity.moved_words(counts)

    def _draw(self, conn: sqlite3.Connection, pack_ids: Iterable[int]) -> None:
        """The packs that this move read first, handed to the thumbnails of
        the library each is in now."""
        from omnichest3d.webui.routes_admin_jobs import hand_packs_to_thumbnails

        by_library: dict[int, list[int]] = defaultdict(list)
        try:
            for pack_id in pack_ids:
                pack = library_db.get_pack(conn, pack_id)
                if pack is not None and pack["folder_id"] is not None:
                    by_library[pack["folder_id"]].append(pack_id)
            for folder_id, packs in by_library.items():
                hand_packs_to_thumbnails(conn, self._config, self._state.thumbnail_backfill_jobs, folder_id, packs)
        except Exception:  # noqa: BLE001 - the packs have moved, and the next pass draws them
            logger.exception("could not hand the new packs to the thumbnails")

    def _tell(self, progress: move_packs.Progress) -> None:
        """How far the move is, by size, for its share and its time left."""
        self._state.move_jobs.update_progress(
            ProgressSnapshot(log_lines=(), total=progress.total_bytes, completed=progress.done_bytes)
        )

    # --- what an admin presses ---

    def ask(
        self,
        conn: sqlite3.Connection,
        packs: Iterable[tuple[int, str | None]],
        to_folder_id: int,
        *,
        category: str | None = None,
        asked_by: int | None = None,
        to_read: Iterable[library_db.FolderToRead] = (),
        emptied: Iterable[tuple[int, str]] = (),
    ) -> int:
        """A move put in the line, and its number. Its packs are in no list
        from now on, until each has moved, or stays. `to_read` and `emptied`
        are of a move of whole categories (library_db.ask_pack_move)."""
        packs = list(packs)
        move_id = library_db.ask_pack_move(
            conn, packs, to_folder_id, category=category, asked_by=asked_by, to_read=to_read, emptied=emptied
        )
        self.moved.add([pack_id for pack_id, _name in packs])
        self.look()
        return move_id

    def pause(self, conn: sqlite3.Connection, move_id: int) -> bool:
        return library_db.pause_pack_move(conn, move_id) and self._let_go(move_id)

    def pause_what_runs(self, conn: sqlite3.Connection) -> bool:
        """The Pause of the activity panel, which names a slot and no move."""
        progress = self.progress
        return progress is not None and self.pause(conn, progress.move_id)

    def end(self, conn: sqlite3.Connection, move_id: int) -> bool:
        """Stop: the packs that wait are forgotten, and the moved stay moved."""
        waiting = library_db.packs_of_move(conn, move_id, library_db.PACK_WAITS)
        ended = library_db.end_pack_move(conn, move_id, library_db.MOVE_STOPPED) and self._let_go(move_id, ending=True)
        if ended:
            self.moved.add([pack.pack_id for pack in waiting if pack.pack_id is not None])
        self.look()
        return ended

    def resume(self, conn: sqlite3.Connection, move_id: int) -> bool:
        resumed = library_db.resume_pack_move(conn, move_id)
        self.look()
        return resumed

    def _let_go(self, move_id: int, *, ending: bool = False) -> bool:
        progress = self.progress
        if progress is not None and progress.move_id == move_id:
            if ending:
                self._ending.set()
            self._state.move_jobs.cancel()
        return True
