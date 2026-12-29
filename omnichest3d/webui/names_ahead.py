"""Pack names worked out ahead.

The Pack names page works out what each naming rule would rename, on its
own, over every pack of the library, and what the switched-on rules
rename: 2.07 s on Models the first time after the server starts or the
packs change, 0.05 s after (planning/pack_renames.library_names keeps
it). This works it out before a page asks: half a minute after the
server starts, then every half minute, for each library whose packs, the
creator-tag list or whose switches changed since - while nothing runs in
the import's or the pipeline's slot, whose jobs change packs as they go.
Finding nothing changed reads each library's packs, 0.02 s on Models.

Not a library last found read-only, not there or set aside: its page
works nothing out either. Nothing here writes.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.planning import pack_renames

logger = logging.getLogger(__name__)

#: Seconds from the server starting to the first look, and between looks.
FIRST_LOOK = 30.0
EVERY = 30.0


def work_out_ahead(conn, config: Config) -> list[int]:
    """Works out the names of each library that needs it now; the ids of
    those it worked out."""
    marketing_db = load_with_override(config.config_path)
    worked_out = []
    for library in library_folders.folders(conn):
        if library_folders.refusal(conn, library, ask="never"):
            continue
        if pack_renames.work_out_ahead(conn, library, marketing_db):
            worked_out.append(library.id)
    return worked_out


class NamesAhead:
    """The thread that does it, started with the server and stopped with
    it. `busy` says whether a job that changes packs is running."""

    def __init__(
        self, config: Config, busy: Callable[[], bool], *, first: float = FIRST_LOOK, every: float = EVERY
    ) -> None:
        self._config = config
        self._busy = busy
        self._first = first
        self._every = every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="names-ahead", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def look(self) -> list[int]:
        """One look, unless a job that changes packs runs: the ids of the
        libraries whose names it worked out."""
        if self._busy():
            return []
        conn = library_db.connect(self._config.database_path)
        try:
            worked_out = work_out_ahead(conn, self._config)
        finally:
            conn.close()
        if worked_out:
            logger.debug("pack names worked out ahead for %s", ", ".join(f"library {i}" for i in worked_out))
        return worked_out

    def _run(self) -> None:
        if self._stop.wait(self._first):
            return
        while True:
            try:
                self.look()
            except Exception:
                # Never the server's: the page works the names out itself.
                logger.exception("working the pack names out ahead failed")
            if self._stop.wait(self._every):
                return


def slots_busy(*runners) -> Callable[[], bool]:
    """Whether any of the job slots `runners` runs a job."""

    def busy() -> bool:
        return any(r.current is not None and r.current.status == "running" for r in runners)

    return busy
