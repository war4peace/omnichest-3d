"""A look through a library for what changed on the share, started by
nobody.

**It is a refresh without its clean-up checks.** The same stages in the
same order (execution/library_import.py): the packs compared with the
share and only those that differ read, the index, the covers, the print
files, the corrupted files, the colours, and the thumbnails handed to
their own slot. The clean-up checks have an hour of their own. After each
start, "for what changed while the tool was off".

**It gives way**, where a refresh holds its library until its covers are
drawn: each step takes the library for a moment, from the `Way` it is
given (execution/giving_way.py).

**It counts as a refresh once it has finished**, and only then: its row is
written whole at its end (library_db.record_look). So it closes neither
Prepare nor Run while it goes on, and one that a stop of the server cut
off leaves nothing to resume: the next start looks again.

**It places the library's watches** where the library is watched for
changes (execution/library_watch.py): it visits every folder already, and
what changed before it did is what it looks for. So the watching begins
with its first stage's end, and every start of it is a look.

**Which libraries** (`why_not`): those added, whose first reading is done
and every question of the wizard answered. One being refreshed, or whose
refresh is paused, is its admin's; a new library is looked through from
the start after it is added.

Every line it logs holds the word *Monitoring*, so the Logs page's search
lists them.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass

from omnichest3d import inotify, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import library_import, print_archive, thumbnailing
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.execution.library_watch import Placing
from omnichest3d.execution.library_import import (
    DONE,
    STAGES,
    THUMBNAILS_NOT_OWED,
    ImportTracker,
    StageState,
    stages_to_json,
)
from omnichest3d.library_db.common import _now_iso
from omnichest3d.report.render import format_duration_in_words

logger = logging.getLogger(__name__)

#: A look's action name in its job slot.
LOOK_ACTION = "library_look"


def why_not(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> str | None:
    """Why `library` is not looked through now, as the log says it after
    its name, or None when it is. Asked again whenever something else has
    had the library."""
    if library.set_aside_at is not None:
        return "is set aside"
    if library.forgotten_at is not None:
        return "is forgotten"
    latest = library_db.latest_import(conn, library.id)
    if latest is None:
        return "has not been added yet"
    if latest["status"] != "finished":
        added = library_db.an_import_has_finished(conn, library.id)
        doing = "refresh" if added else "first reading"
        return f"has its {doing} not finished yet"
    if latest["review_wanted"] and (latest["names_answered_at"] is None or latest["thumbnails_answered_at"] is None):
        return "waits for an answer in Add a library"
    return None


@dataclass(frozen=True)
class Looked:
    """What came of a look through one library."""

    #: The line the panel and the log say, its library's name in it.
    line: str
    finished: bool


def look_through(
    config: Config,
    library: library_folders.LibraryFolder,
    tracker: ImportTracker,
    *,
    start_thumbnails: Callable[[], str],
    cancel: threading.Event,
    way: Way = ALONE,
    placing: Placing | None = None,
) -> Looked:
    """Look through `library`, and record it as the refresh it counts as.
    `placing` places its watches on the way.
    Stopped, it keeps every pack it finished and records nothing. Raises
    library_folders.LibraryUnavailable for a library that is not there."""
    label = f"“{library.label}”"
    started_at = _now_iso()
    conn = library_db.connect(config.database_path)
    placed = False
    try:
        library_db.initialize_schema(conn)
        after = library_db.latest_import(conn, library.id)["id"]
        tracker.begin(None, [StageState(key) for key, _ in STAGES], library.id)
        reads_prints = print_archive.holds_prints(config, library.path)
        # Looked up as each runs, as run_library_import does.
        for key, work in (
            ("discover", library_import._discover),
            ("index", library_import._index),
            ("covers", library_import._covers),
        ):
            tracker.start_stage(key)
            # Only the first stage walks the library.
            watches = {"placing": placing} if placing is not None and key == "discover" else {}
            lines = work(config, tracker, cancel, conn, way, **watches)
            if is_cancelled(cancel):
                return Looked(f"{label}: stopped before the end.", False)
            if placing is not None and not placed:
                placed = True
                placing.finished(True)
                _log_watched(library, placing)
            tracker.update(key, status=DONE, finished_at=_now_iso(), current=None, lines=tuple(lines))
        for key, work in (
            ("prints", library_import._prints),
            ("corrupted", library_import._corrupted),
            ("colours", library_import._colours),
        ):
            if key != "prints" or reads_prints:
                lines = _beside_others(key, work, config, tracker, cancel, conn, way)
                if is_cancelled(cancel):
                    return Looked(f"{label}: stopped before the end.", False)
                tracker.update(key, lines=tuple(lines))
            tracker.update(key, status=DONE, finished_at=_now_iso(), current=None)

        def wanted_thumbnails() -> str:
            debt = thumbnailing.thumbnail_debt(conn, library.id)
            owes = debt.owed or (debt.previews_owed and not library.read_only)
            return start_thumbnails() if owes else THUMBNAILS_NOT_OWED

        with way.turn() as mine:
            if mine:
                library_import.hand_to_thumbnails(conn, tracker, library.id, wanted_thumbnails)
            if not mine or not library_db.record_look(
                conn, library.id, stages_to_json(tracker.stages()), started_at, after=after
            ):
                return Looked(f"{label}: stopped before the end.", False)
        return Looked(f"{label}: {what_changed(library_import.stage_counts(tracker.stage('discover')) or {})}", True)
    finally:
        if placing is not None and not placed:
            placing.finished(False)
        conn.close()


def _log_watched(library: library_folders.LibraryFolder, placing: Placing) -> None:
    folders, needs = placing.folders, placing.too_few
    if needs is not None:
        logger.warning(
            "Monitoring: “%s” is not monitored: it has %s folders, and this server allows %s to be monitored",
            library.label, f"{needs:,}", f"{inotify.watches_allowed() or 0:,}",
        )
    elif folders:
        logger.info("Monitoring: “%s” is monitored, in %s folders", library.label, f"{folders:,}")


def _beside_others(key: str, work, config, tracker: ImportTracker, cancel, conn, way: Way) -> list[str]:
    """One of the stages that only read the share and write rows, run
    again from what is left when something needed nothing else to be
    written meanwhile. Each reads only what it has not read yet."""
    while True:
        tracker.start_stage(key)
        with way.reading() as halt:
            lines = work(config, tracker, cancel if halt is None else halt, conn)
            let_go = halt is not None and halt.is_set()
        if not let_go or is_cancelled(cancel):
            return lines


def what_changed(counts: dict) -> str:
    """*466 packs, 2 new, 3 read again and 1 moved.*, or that nothing had
    changed, and how many packs' folders are gone, since this look or
    before."""
    found = counts.get("found", 0)
    parts = [
        f"{counts[name]:,} {words}"
        for name, words in (
            ("adopted", "new"),
            ("resynced", "read again"),
            ("moved", "moved"),
            ("moved_out", "moved out of a pack"),
        )
        if counts.get(name)
    ]
    line = f"{found:,} pack{'' if found == 1 else 's'}, "
    if parts:
        line += f"{', '.join(parts[:-1])}{' and ' if len(parts) > 1 else ''}{parts[-1]}."
    else:
        line += "nothing had changed."
    gone = counts.get("missing", 0)
    if gone:
        line += f" The folder{' of 1 pack is' if gone == 1 else f's of {gone:,} packs are'} missing from the share."
    return line


#: Why a library is looked through, as the log says it.
AFTER_A_START = "for what changed while the tool was off"
AT_ITS_HOUR = "at the hour set for it"
TO_WATCH_IT = "for what changed while it was not monitored"


def log_start(library: library_folders.LibraryFolder, why: str = AFTER_A_START) -> None:
    logger.info("Monitoring: looking through “%s” %s", library.label, why)


def log_end(looked: Looked, seconds: float) -> None:
    if looked.finished:
        logger.info("Monitoring: %s Looked through in %s.", looked.line, format_duration_in_words(seconds))
    else:
        logger.info("Monitoring: %s", looked.line)
