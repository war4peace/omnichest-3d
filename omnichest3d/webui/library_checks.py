"""The job that runs libraries' clean-up checks by themselves, each at its
hour, one library after another.

**In the looks' slot** (webui/library_looks.py), so the checks wait for a
look still running, and nothing waits for them: not a Restart, a Restore
or a copy of the database, nor any button of the Libraries page. An
admin who presses a clean-up step, or Refresh library, has the import's
slot, and the checks of that library wait until it is free
(`_a_step_of_it`).

**Cut off by a stop of the server, they are owed still**: many servers
stop their containers at night, for a backup or an update, and the hour
would be lost. The next start takes it again. Stopped by an admin, or
failed, they wait for the next night."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_look, night_checks
from omnichest3d.execution.giving_way import Way
from omnichest3d.execution.night_checks import CHECKS_ACTION
from omnichest3d.report.render import format_duration_in_words
from omnichest3d.webui import activity, cleanup, library_looks

logger = logging.getLogger(__name__)


def start(state, config: Config, chosen: dict[int, str]) -> bool:
    """Start the checks of the libraries `chosen`, each with the moment its
    hours counted from before this one was taken."""
    return state.look_jobs.start(CHECKS_ACTION, lambda cancel: _check_each(state, config, dict(chosen), cancel))


def _check_each(state, config: Config, owed: dict[int, str], cancel: threading.Event) -> str:
    lines: list[str] = []
    conn = library_db.connect(config.database_path)
    try:
        for folder_id in list(owed):
            if cancel.is_set():
                break
            library = library_folders.folder(conn, folder_id)
            if library is not None and library_look.why_not(conn, library) is None:
                lines.extend(_one(state, config, conn, library, cancel))
            if not cancel.is_set():
                del owed[folder_id]
        if cancel.is_set():
            if state.look_jobs.closed:
                for folder_id, since in owed.items():
                    library_db.give_back_library_checks(conn, folder_id, since)
                lines.append("Stopped with the server. The next start runs them again.")
            else:
                lines.append("Stopped. They run again on the next night.")
    finally:
        conn.close()
    state.look_jobs.attach_payload(None)
    return "\n".join(lines) or "Nothing was left to check."


def _one(state, config: Config, conn, library: library_folders.LibraryFolder, cancel: threading.Event) -> list[str]:
    began = library_db.latest_import(conn, library.id)["id"]
    way, stop = library_looks.way_through(state, conn, library, cancel, also=lambda: _a_step_of_it(state, library.id))
    state.look_jobs.attach_payload(library_looks.Looking(library.id, library.label, way))
    logger.info("Monitoring: running the clean-up checks of “%s”", library.label)
    started = time.monotonic()
    try:
        done = night_checks.run_checks(
            config,
            library,
            cleanup.refresh_checks(config, library, hold=lambda: _for_one_pack(way)),
            state.look_tracker,
            cancel=stop,
            way=way,
        )
    except library_folders.LibraryUnavailable as exc:
        logger.warning("Monitoring: the clean-up checks of “%s” did not run: %s", library.label, exc)
        return [f"“{library.label}”: not there, so its clean-up checks did not run."]
    except Exception as exc:
        logger.exception("Monitoring: the clean-up checks of “%s” failed", library.label)
        return [f"“{library.label}”: the clean-up checks failed ({exc}). The log has more."]
    if not done.finished and not cancel.is_set():
        done = night_checks.Checked((library_looks.left_to(conn, library, began),), False)
    if done.finished:
        took = format_duration_in_words(time.monotonic() - started)
        logger.info("Monitoring: %s They took %s.", " ".join(done.lines), took)
    else:
        logger.info("Monitoring: %s", " ".join(done.lines))
    activity.forget_glance(state)
    return list(done.lines)


@contextmanager
def _for_one_pack(way: Way) -> Iterator[str | None]:
    """The library held for a pack the Extensions look reads again, in the
    words library_lock.held_by answers with: None when it is held."""
    with way.turn() as mine:
        yield None if mine else "something else"


def _a_step_of_it(state, folder_id: int) -> str | None:
    """The import's slot running a job for the library: one of its clean-up
    steps writes the record a check writes."""
    job = state.import_jobs.current
    if job is not None and job.status == "running" and job.folder_id == folder_id:
        return activity.kind_of("import", job.action).plain
    return None
