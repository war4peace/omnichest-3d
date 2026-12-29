"""Starts each library's full look and its clean-up checks at their hours.

A thread started and stopped with the server in a Docker install, shaped
like webui/daily_backup.py: it wakes every minute and reads the choices on
Admin → Settings again, so a change needs no restart. Both run in the
looks' slot, one job at a time, so a turn whose hour comes while the slot
is taken waits for the next minute that finds it free: the checks run
after a look.

**A turn is taken as it starts** (library_db.take_library_look), whatever
comes of it: a library that is not there is not tried again every minute,
filling the log. The checks a stop of the server cut off are the one
exception (webui/library_checks.py).

**A turn with nothing to do is taken too.** The look, when a look or a
refresh has finished since its hour came: a server that was off at the
hour has looked as it started. The checks, when the library holds what it
held as they last ran."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timezone

from omnichest3d import library_db, library_folders, schedules
from omnichest3d.config import Config
from omnichest3d.execution import library_look, night_checks
from omnichest3d.webui import library_checks, library_looks, library_watching

logger = logging.getLogger(__name__)

EVERY = 60.0


class LibraryHours:
    def __init__(
        self, state, config: Config, *, every: float = EVERY, clock: Callable[[], datetime] = datetime.now
    ) -> None:
        self._state = state
        self._config = config
        self._every = every
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="library-hours", daemon=True)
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
                logger.exception("the libraries' hours could not be looked at")

    def look(self) -> bool:
        """Start what is due, the looks before the checks. Whether it
        started anything. Not while the watching decides the same for the
        same slot (webui/library_watching.py)."""
        with self._state.look_starts:
            return self._start_what_is_due()

    def _start_what_is_due(self) -> bool:
        jobs = self._state.look_jobs
        if jobs.closed or (jobs.current is not None and jobs.current.status == "running"):
            return False
        now = self._clock()
        conn = library_db.connect(self._config.database_path)
        try:
            library_db.initialize_schema(conn)
            library_db.give_libraries_a_schedule(conn)
            libraries = [one for one in library_folders.folders(conn) if one.set_aside_at is None]
            due = [one for one in libraries if self._look_is_due(conn, one, now)]
            for library in due:
                library_db.take_library_look(conn, library.id)
            looks = [one.id for one in due if not self._watched_since_a_look(conn, one)]
            if looks:
                return library_looks.start(self._state, self._config, only=looks, why=library_look.AT_ITS_HOUR)
            checks = {}
            for library in libraries:
                since = self._checks_are_due(conn, library, now)
                if since is not None:
                    checks[library.id] = since
                    library_db.take_library_checks(conn, library.id)
        finally:
            conn.close()
        return bool(checks) and library_checks.start(self._state, self._config, checks)

    def _watched_since_a_look(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> bool:
        """Whether its look is skipped: it has been watched without a break
        since a look of it finished. The log says so."""
        watching = library_watching.of(self._state)
        since = watching.continuous(conn, library) if watching is not None else None
        if since is None:
            return False
        logger.info(
            "Monitoring: the full look of “%s” is skipped: it has been monitored without a break since its look "
            "of %s, and would find nothing",
            library.label, _utc_words(since),
        )
        return True

    def _look_is_due(self, conn: sqlite3.Connection, library: library_folders.LibraryFolder, now: datetime) -> bool:
        schedule = library_db.library_schedule(conn, library.id)
        hour = schedules.last_look_hour(schedule, now)
        if not schedules.is_after(hour, schedule.look_from):
            return False
        latest = library_db.latest_import(conn, library.id)
        if latest is None or latest["status"] != "finished" or schedules.is_after(hour, latest["finished_at"]):
            return True
        library_db.take_library_look(conn, library.id)
        return False

    def _checks_are_due(
        self, conn: sqlite3.Connection, library: library_folders.LibraryFolder, now: datetime
    ) -> str | None:
        """Since when its hours counted, if its checks are to run now."""
        schedule = library_db.library_schedule(conn, library.id)
        if not schedules.is_after(schedules.last_checks_hour(schedule, now), schedule.checks_from):
            return None
        why = library_look.why_not(conn, library)
        if why is not None:
            logger.info("Monitoring: “%s” %s, so its clean-up checks do not run", library.label, why)
        elif not night_checks.changed(conn, library):
            logger.info(
                "Monitoring: nothing has changed in “%s” since its clean-up checks last ran, so they do not run",
                library.label,
            )
        else:
            return schedule.checks_from
        library_db.take_library_checks(conn, library.id)
        return None


def _utc_words(iso: str) -> str:
    """A moment as the log writes one: 2026-12-20 20:07 UTC."""
    return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
