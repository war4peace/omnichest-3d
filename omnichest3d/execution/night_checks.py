"""A library's clean-up checks, run by themselves at its hour: the looks a
refresh's Clean-up checks stage runs (execution/library_import.py), so
that what they find waits under Clean-up. They only look; each step's
action stays the admin's.

**Only when the library holds something else than as they last ran**
(`changed`), by a refresh or at night.

**They give way** as a look does (execution/giving_way.py): what needs the
libraries alone, a Prepare, a run, and a clean-up step an admin has
pressed for the library, go first. The check in hand is stopped, which
keeps nothing of it, and begins again after.

Every line it logs holds the word *Monitoring*."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass

from omnichest3d import library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import library_import
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.execution.library_import import DONE, NOTHING_TO_DO, CleanupCheck, ImportTracker, StageState

logger = logging.getLogger(__name__)

#: The job's action name in its slot.
CHECKS_ACTION = "library_checks"


def changed(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> bool:
    """Whether the library holds anything else than it did as its clean-up
    checks last ran to their end. True when they never have."""
    last = library_db.library_schedule(conn, library.id).checked_state
    return last is None or last != library_db.library_held(conn, library.id)


@dataclass(frozen=True)
class Checked:
    """What came of one library's checks."""

    #: What the panel says: a line for the library, then one for each step
    #: with something to do.
    lines: tuple[str, ...]
    finished: bool


def run_checks(
    config: Config,
    library: library_folders.LibraryFolder,
    checks: Iterable[CleanupCheck],
    tracker: ImportTracker,
    *,
    cancel: threading.Event,
    way: Way = ALONE,
) -> Checked:
    """Run `checks` over `library`. Stopped, the checks that ran keep what
    they found. Raises library_folders.LibraryUnavailable for a library
    that is not there."""
    label = f"“{library.label}”"
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        refusal = library_folders.read_refusal(conn, library)
        if refusal is not None:
            raise library_folders.LibraryUnavailable(refusal)
        tracker.begin(None, [StageState("checks")], library.id)
        tracker.start_stage("checks")
        said = library_import._checks(config, tracker, cancel, conn, checks, way)
        if is_cancelled(cancel):
            return Checked((f"{label}: stopped before the last of its clean-up checks.",), False)
        tracker.update("checks", status=DONE, current=None)
    finally:
        conn.close()
    found = [line for line in said if not line.endswith(NOTHING_TO_DO)]
    if not found:
        return Checked((f"{label}: the clean-up checks found nothing to do.",), True)
    steps = "1 step has" if len(found) == 1 else f"{len(found)} steps have"
    return Checked((f"{label}: {steps} something to do under Clean-up.", *found), True)
