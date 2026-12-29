"""The warnings that were the Import page's red lines.

A thread started and stopped with the server, shaped like
webui/daily_backup.py. It looks once as the server starts, before the
first request, and every minute after. Each look puts a warning in the
top bar's triangle (webui/tool_warnings.py), or takes it away:

- **The daily copy of the database**, and the one in the external folder when a folder is set.
  While the last try failed, the warning says *The daily copy of the database was not made: <why>.*
  With no copy for more than two days, it says *No daily copy of the database has been made for
  more than two days.* (daily_backup.DailyStatus.overdue). Each links to Admin -> Database. A copy
  not made is told once on every computer with a helper (`notify`): a backup failing in silence is
  worse than none, because it is believed. A helper tells a warning again only after it went away
  and came back.
- **Each archive program not installed**: *unrar is not installed on the
  server: Prepare holds the archives that need it.*, linking to the
  Prepare tab. It sends no notification: Prepare's row says so when such
  an archive arrives, and the archive's Issue says how to install the
  program.

- **Each library whose adding stopped with nobody at the screen**, with why, a link to its tab and
  *Resume*. It sends no notification of its own: a helper tells a task that failed already.

Dismissed, a daily copy's stays away until the next one fails, its `episode`, an adding's until it
stops again, and a program's until the program is needed (execution/archive_tools.py tells
omnichest3d/needed.py).

A minute is soon enough for both: the daily copy is made once a day, and an archive program is
installed by hand. Everyone sees the warnings, and only an admin gets the links, as with every
admin's page.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from omnichest3d import library_db, needed
from omnichest3d.config import Config
from omnichest3d.execution import archive_tools
from omnichest3d.execution.library_import import FAILED
from omnichest3d.webui import daily_backup, import_tabs
from omnichest3d.webui.tool_warnings import ToolWarning, Warnings

logger = logging.getLogger(__name__)

EVERY = 60.0
#: The daily copies' page.
DATABASE_PAGE = "/admin/database"
#: Each warning's key: what this thread puts, it alone takes away.
HERE_KEY = "daily_copy"
EXTERNAL_KEY = "external_daily_copy"
PROGRAM_KEY = needed.ARCHIVE_PROGRAM
ADDING_KEY = "adding:"
#: Where a daily copy's *Try again* posts.
TRY_AGAIN = "/admin/database/daily/try-again"
#: The episode of two days without a copy.
OVERDUE = "overdue"


def copy_words(said: daily_backup.DailyStatus | None, there: str = "", now: datetime | None = None) -> str | None:
    """A daily copy's warning, without its full stop, or None while
    nothing is wrong with it. `there` names the external folder: " in the
    external folder"."""
    if said is None or not said.overdue(now):
        return None
    if said.failed_at is not None:
        why = (said.failed_why or "").strip().removesuffix(".")
        return f"The daily backup of the database{there} was not made" + (f": {why}" if why else "")
    return f"No daily backup of the database has been made{there} for more than two days"


def program_words(tool: str) -> str:
    return f"{tool} is not installed on the server: Prepare holds the archives that need it"


def adding_words(label: str, why: str | None) -> str:
    said = (why or "").strip().removesuffix(".")
    return f"Adding “{label}” has stopped" + (f": {said}" if said else "")


class WarningWatch:
    """The thread."""

    def __init__(self, config: Config, warnings: Warnings, *, every: float = EVERY) -> None:
        self._config = config
        self._warnings = warnings
        self._every = every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: The libraries whose adding was last found stopped.
        self._stopped: set[int] = set()
        self._looking_at_addings = threading.Lock()

    def start(self) -> None:
        """One look now, so the first page after a restart has the
        warnings and a helper is not told a warning that only seemed to
        go; then the thread."""
        self.look()
        self._thread = threading.Thread(target=self._run, name="warning-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def look(self) -> None:
        """One look at each, the daily copies first, as they matter more.
        A part that fails is logged, its warnings left as they were, and
        the others are still looked at."""
        for what, half in (
            ("the daily backups", self.look_at_the_copies),
            ("the archive programs", self._look_at_the_programs),
            ("the libraries being added", self.look_at_the_addings),
        ):
            try:
                half()
            except Exception:
                logger.exception("%s could not be looked at for the warnings", what)

    def look_at_the_copies(self) -> None:
        """Each daily copy's warning, put or taken: every minute, and as
        soon as a copy is made or fails."""
        conn = library_db.connect(self._config.database_path)
        try:
            here = daily_backup.status(conn)
            external = daily_backup.external_status(conn, self._config)
        finally:
            conn.close()
        self._say(HERE_KEY, copy_words(here), here)
        self._say(EXTERNAL_KEY, copy_words(external, " in the external folder"), external)

    def _say(self, key: str, words: str | None, said: daily_backup.DailyStatus | None) -> None:
        if words is None:
            self._warnings.take(key)
        else:
            self._warnings.put(
                ToolWarning(
                    key=key,
                    words=words,
                    page=DATABASE_PAGE,
                    notify=True,
                    episode=said.failed_at or OVERDUE,
                    retry=TRY_AGAIN,
                )
            )

    def look_at_the_addings(self) -> None:
        """Each adding that stopped: every minute, and as soon as one
        stops or goes on."""
        with self._looking_at_addings:
            conn = library_db.connect(self._config.database_path)
            try:
                stopped = {row["folder_id"]: row for row in library_db.addings_left_at(conn, FAILED)}
            finally:
                conn.close()
            for folder_id in self._stopped - set(stopped):
                self._warnings.take(f"{ADDING_KEY}{folder_id}")
            for folder_id, row in stopped.items():
                self._warnings.put(
                    ToolWarning(
                        key=f"{ADDING_KEY}{folder_id}",
                        words=adding_words(row["label"], row["stopped_reason"]),
                        page=f"/admin/libraries?library={folder_id}",
                        episode=row["stopped_at"] or "",
                        retry=f"/admin/libraries/{folder_id}/resume",
                        retry_word="Resume",
                    )
                )
            self._stopped = set(stopped)

    def _look_at_the_programs(self) -> None:
        missing = archive_tools.missing_tools()
        for tool in missing:
            key = PROGRAM_KEY + tool
            self._warnings.put(ToolWarning(key=key, words=program_words(tool), page=import_tabs.PREPARE))
        for tool in archive_tools.tools():
            if tool not in missing:
                self._warnings.take(PROGRAM_KEY + tool)

    def _run(self) -> None:
        while not self._stop.wait(self._every):
            self.look()
