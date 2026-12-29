"""The line of libraries to be added: a second library waits in line and
starts by itself.

*Add library* puts the library in the line, and so does the warning's
*Resume*; the line is in the database (library_db/adding_line.py), so a
restart keeps it. A thread started and stopped with the server starts the
first one's adding once the import's slot is free, with nobody at the
screen. It looks every few seconds, and at once after a press (`look`).

What it waits for:

- a job in the import's slot, of any library;
- Prepare and Run, as the button for one import does: they judge the
  downloads against what the libraries hold;
- whatever holds the library, and room for the database;
- **an adding an admin paused.** Its Pause asked the tool to stop reading,
  so the next library does not take its place.

It does not wait for an adding that failed: that one waits for a person,
and the libraries behind it go on.

It also starts again an adding that was cut off and that the server's
start could not resume, once.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable

from omnichest3d import library_db, library_folders, new_libraries
from omnichest3d.config import Config
from omnichest3d.webui import activity

logger = logging.getLogger(__name__)

EVERY = 5.0
#: How long a library whose adding could not begin lets the next go first.
TRY_AGAIN_AFTER = 60.0


def _running(jobs) -> bool:
    return jobs.current is not None and jobs.current.status == "running"


class LibraryLine:
    """`start` is routes_admin_libraries.start_import_job."""

    def __init__(self, state, config: Config, start: Callable[..., str | None], *, every: float = EVERY) -> None:
        self._state = state
        self._config = config
        self._start = start
        self._every = every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._looking = threading.Lock()
        #: When each library's adding was last started from the line.
        self._tried: dict[int, float] = {}
        #: The cut-off addings started again here, by their import.
        self._resumed: set[int] = set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="library-line", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self._every):
            try:
                self.look()
            except Exception:
                logger.exception("the line of libraries to be added could not be looked at")

    def look(self) -> bool:
        """Start the next library's adding, if one waits and it can be.
        Whether it was."""
        with self._looking:
            state = self._state
            if state.import_jobs.closed or _running(state.import_jobs) or _running(state.pipeline_jobs):
                return False
            conn = library_db.connect(self._config.database_path)
            try:
                return self._next(conn)
            finally:
                conn.close()

    def pressed(self, folder_id: int) -> bool:
        """look, just after a press for a library, which waits for no
        earlier try."""
        self._tried.pop(folder_id, None)
        return self.look()

    def _next(self, conn: sqlite3.Connection) -> bool:
        for cut_off in library_db.addings_left_at(conn, "running"):
            # Asked again of the slot: a job begun since holds one too.
            if cut_off["id"] in self._resumed or _running(self._state.import_jobs):
                continue
            if self._begin(conn, cut_off["folder_id"], cut_off["started_by"], None):
                self._resumed.add(cut_off["id"])
                return True
        if library_db.addings_left_at(conn, "paused"):
            return False
        now = time.monotonic()
        for one in library_db.adding_line(conn):
            if now - self._tried.get(one.folder_id, -TRY_AGAIN_AFTER) < TRY_AGAIN_AFTER:
                continue
            started = self._begin(conn, one.folder_id, one.asked_by, one)
            if started:
                self._tried[one.folder_id] = now
            return started
        return False

    def _begin(self, conn: sqlite3.Connection, folder_id: int, by: int | None, one: library_db.InLine | None) -> bool:
        library = library_folders.folder(conn, folder_id)
        if library is None:
            return False
        state = self._state
        busy = self._start(
            self._config, state.import_jobs, state.thumbnail_backfill_jobs, state.import_tracker,
            state.library_lock, by, library,
            # A cut-off adding, or one that failed, keeps its own choices.
            added=None if one is None else new_libraries.Choices(
                draw_thumbnails=one.draw_thumbnails, rename_packs=one.rename_packs, cleanup=one.cleanup_steps
            ),
            packs_checked=0 if one is None else one.packs_checked,
        )
        if busy is None:
            logger.info("started adding “%s”%s", library.label, "" if one is None else ", the next in the line")
            activity.forget_glance(state)
        return busy is None


def waits_for(state, conn: sqlite3.Connection, folder_id: int) -> str:
    """Why the library in the line is not being added yet, and what has to
    happen, in a sentence or two."""
    line = library_db.adding_line(conn)
    me = library_folders.folder(conn, folder_id)
    label = f"“{me.label}”" if me is not None else "the library"
    then = f"The tool then starts adding {label} by itself."
    for jobs, slot in ((state.import_jobs, "import"), (state.pipeline_jobs, "pipeline")):
        if _running(jobs):
            task = next((t for t in activity.snapshot(state).tasks if t.slot == slot), None)
            if task is not None and task.kind == activity.IMPORT_ACTION and task.library:
                return f"The tool is adding “{task.library}” first. {then}"
            what = task.words if task is not None else "Another task"
            return f"The tool waits for this task to finish: {what}. {then}"
    paused = library_db.addings_left_at(conn, "paused")
    if paused:
        first = f"“{paused[0]['label']}”"
        return f"Adding {first} is paused. Resume {first}: the tool starts adding {label} once {first} has been added."
    ahead = next((one for one in line if one.folder_id != folder_id), None)
    if line and line[0].folder_id != folder_id and ahead is not None:
        other = library_folders.folder(conn, ahead.folder_id)
        if other is not None:
            return f"“{other.label}” is ahead in the line. {then}"
    return state.import_jobs.short_of_room() or f"The tool starts adding {label} in a moment."
