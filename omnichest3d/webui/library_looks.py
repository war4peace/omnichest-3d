"""The job that looks through the libraries for what changed while the
tool was off, one library after another, in a slot of its own. And
through each at the hour set for it (webui/library_hours.py starts it).

**A slot of its own, and no press is refused for it.** In the import's, a
look would hold back every button of the Libraries page for as long as it
took. Nor does anything wait for the slot: Restart and Restore stop the
look, since the next start looks again; the copy of the database with its
pictures is made between two of its turns; and everything that takes a
library's lock has it once the pack in hand is done
(library_lock.GivesWay).

**Started with the server, in a Docker install** (`start_after_a_start`).
Elsewhere a library is refreshed by its button, as before: monitoring is
the Docker install's.

**It begins the watching** of each library that is watched for changes
(webui/library_watching.py): the look places the watches as it goes,
after a start, after the switch and after a fault.

**A library being refreshed is left to its refresh**, which reads all a
look would: the look goes on to the next library, when the press came
before it or in the middle.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from omnichest3d import library_db, library_folders, share_address
from omnichest3d.config import Config
from omnichest3d.execution import library_look
from omnichest3d.execution.library_look import LOOK_ACTION
from omnichest3d.webui import activity, library_watching
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.library_lock import GivesWay
from omnichest3d.webui.routes_admin_jobs import start_thumbnail_backfill

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Looking(ForLibrary):
    """The library a look is going through now."""

    way: GivesWay | None = field(default=None, compare=False)
    #: Why it looks, as the log says it (library_look.AFTER_A_START).
    why: str = ""

    @property
    def waits_for(self) -> str | None:
        """What it lets go first, as the top bar says it, or None."""
        return self.way.waits_for if self.way is not None else None


def looks_here() -> bool:
    """Whether this install looks through its libraries by itself."""
    return share_address.in_a_container()


def start_after_a_start(state, config: Config) -> bool:
    """Start the look through every library, once the server has started.
    Whether it did."""
    if not looks_here():
        return False
    return start(state, config)


def start(
    state, config: Config, *, only: list[int] | None = None, why: str = library_look.AFTER_A_START
) -> bool:
    """Start the look through every library that can be, and log why for
    each that cannot: all of them as the server starts, or `only` those
    whose hour has come, or whose watching is to begin. `why` is what the
    log says of it. No job when none can: a tool just installed has
    nothing to say it looked through."""
    chosen: list[int] = []
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        for library in library_folders.folders(conn):
            if only is not None and library.id not in only:
                continue
            why_not = library_look.why_not(conn, library)
            if why_not is None:
                chosen.append(library.id)
            elif library.set_aside_at is None:
                logger.info("Monitoring: “%s” %s, so it is not looked through", library.label, why_not)
    finally:
        conn.close()
    return bool(chosen) and state.look_jobs.start(
        LOOK_ACTION, lambda cancel: _look_through_each(state, config, chosen, cancel, why=why)
    )


def _look_through_each(state, config: Config, chosen: list[int], cancel: threading.Event, *, why: str) -> str:
    lines: list[str] = []
    conn = library_db.connect(config.database_path)
    try:
        for folder_id in chosen:
            if cancel.is_set():
                break
            # As it is when its turn comes: those before it can take an hour.
            library = library_folders.folder(conn, folder_id)
            if library is not None and library_look.why_not(conn, library) is None:
                lines.append(_one(state, config, conn, library, cancel, why=why))
        if cancel.is_set() and not state.look_jobs.closed:
            library_watching.stopped_by_hand(state, conn, chosen)
    finally:
        conn.close()
    state.look_jobs.attach_payload(None)
    if cancel.is_set():
        lines.append("Stopped. The next start of the server looks again.")
    return "\n".join(lines) or "Nothing was left to look through."


def way_through(
    state,
    conn,
    library: library_folders.LibraryFolder,
    cancel: threading.Event,
    *,
    also: Callable[[], str | None] = lambda: None,
) -> tuple[GivesWay, threading.Event]:
    """A look's way through `library`, and its Stop: the job's, or set when
    the library is being refreshed, forgotten or taken off the list, which
    leaves it to that. `also` names what else the look waits for, beside
    what every look does."""
    began = library_db.latest_import(conn, library.id)["id"]
    stop = _Stop(cancel)

    def still_its_own() -> bool:
        now = library_folders.folder(conn, library.id)
        return (
            now is not None
            and now.path == library.path
            and library_look.why_not(conn, now) is None
            and library_db.latest_import(conn, library.id)["id"] == began
        )

    way = GivesWay(
        state.library_lock,
        library.id,
        stop=stop,
        also=lambda: what_else_it_waits_for(state) or also(),
        still=still_its_own,
    )
    return way, stop


def _one(
    state,
    config: Config,
    conn,
    library: library_folders.LibraryFolder,
    cancel: threading.Event,
    *,
    why: str,
) -> str:
    """One library's look: its line. A library that cannot be read costs
    itself alone."""
    began = library_db.latest_import(conn, library.id)["id"]
    way, stop = way_through(state, conn, library, cancel)
    state.look_jobs.attach_payload(Looking(library.id, library.label, way, why))
    library_look.log_start(library, why)
    watching = library_watching.of(state)
    placing = watching.placing(conn, library) if watching is not None else None
    started = time.monotonic()
    try:
        looked = library_look.look_through(
            config,
            library,
            state.look_tracker,
            start_thumbnails=lambda: start_thumbnail_backfill(config, state.thumbnail_backfill_jobs),
            cancel=stop,
            way=way,
            placing=placing,
        )
    except library_folders.LibraryUnavailable as exc:
        logger.warning("Monitoring: “%s” could not be looked through: %s", library.label, exc)
        return f"“{library.label}”: not there, so it was not looked through."
    except Exception as exc:
        logger.exception("Monitoring: looking through “%s” failed", library.label)
        return f"“{library.label}”: failed ({exc}). The log has more."
    finally:
        if placing is not None:
            watching.looked(library, by_hand=False)
    if not looked.finished and not cancel.is_set():
        looked = library_look.Looked(left_to(conn, library, began), False)
    library_look.log_end(looked, time.monotonic() - started)
    activity.forget_glance(state)
    return looked.line


def left_to(conn, library: library_folders.LibraryFolder, began: int) -> str:
    """What to say of a library that stopped being the look's, which began
    after its import `began`."""
    latest = library_db.latest_import(conn, library.id)
    refreshed = latest is not None and latest["id"] != began
    return f"“{library.label}”: left {'to its refresh' if refreshed else 'as it is now'}."


class _Stop(threading.Event):
    """One library's Stop: the job's, or its own, set when the library is
    the look's no more (GivesWay's `still`)."""

    def __init__(self, job: threading.Event) -> None:
        super().__init__()
        self._job = job

    def is_set(self) -> bool:
        return super().is_set() or self._job.is_set()


def what_else_it_waits_for(state) -> str | None:
    """What a look lets go first though it holds no library: a Prepare,
    which judges the downloads against what the library holds, and the
    copy of the database with its pictures, whose two files must be of one
    moment."""
    if state.pictures_copy.is_set():
        return "the database being backed up"
    job = state.pipeline_jobs.current
    if job is not None and job.status == "running":
        return activity.kind_of("pipeline", job.action).plain
    return None
