"""What each library holds, saved once a day for its page's *Growth*.

A thread started and stopped with the server, shaped like
webui/daily_backup.py. It looks every minute, and at the first look of a
day on this server's clock it counts every library and saves the totals
under the month (library_db/statistics.save_totals). It looks as the
server starts too, before a job can change much: what a library holds
then is what it held when the server last stopped.

**A library's counting starts when its first index finishes**, at the
next look. Until then its files are still being found, and they are what
it starts with, not growth. One forgotten has no import left, so it
stops, and starts again when it is added again.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import date

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.library_db import statistics

logger = logging.getLogger(__name__)

EVERY = 60.0


class LibraryTotals:
    """The thread. `today` is the day by the server's clock."""

    def __init__(self, config: Config, *, every: float = EVERY, today: Callable[[], date] = date.today) -> None:
        self._config = config
        self._every = every
        self._today = today
        #: The last day every library was counted on.
        self._counted_on: date | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="library-totals", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def look(self) -> list[int]:
        """One look: the ids of the libraries whose totals it saved."""
        today = self._today()
        saved = []
        conn = library_db.connect(self._config.database_path)
        try:
            for library in library_folders.folders(conn):
                if not library_db.an_import_has_indexed(conn, library.id):
                    continue
                if today == self._counted_on and statistics.counting_has_started(conn, library.id):
                    continue
                statistics.save_totals(conn, library.id, today)
                saved.append(library.id)
        finally:
            conn.close()
        self._counted_on = today
        return saved

    def _run(self) -> None:
        while True:
            try:
                self.look()
            except Exception:
                # Nothing is lost: the next look counts again.
                logger.exception("the libraries' totals could not be saved")
            if self._stop.wait(self._every):
                return
