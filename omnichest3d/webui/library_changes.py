"""The job that reads what the watching noticed, one library after
another: the packs that changed, and each once it has been quiet for a
minute. webui/library_watching.py starts it.

**In the looks' slot** (webui/library_looks.py), one at a time with them,
and giving way as they do: nothing waits for it, and what an admin
presses goes first. What it was given and did not read - stopped, its
library refreshed meanwhile, the server going down - is given back to the
watching, and read later; or, with the server, by the look after the next
start.

**A library that is not there, or whose reading fails,** is watched no
more until a look has gone through it: something was not read, and the
look finds what."""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_changes, library_look
from omnichest3d.execution.library_changes import CHANGES_ACTION
from omnichest3d.execution.library_watch import Taken
from omnichest3d.webui import activity, library_looks

logger = logging.getLogger(__name__)


def start(state, config: Config, noticed: Sequence[Taken]) -> bool:
    """Start reading what was `noticed`. False when the slot is taken:
    nothing was read."""
    return state.look_jobs.start(CHANGES_ACTION, lambda cancel: _read_each(state, config, noticed, cancel))


def _read_each(state, config: Config, noticed: Sequence[Taken], cancel: threading.Event) -> str:
    watcher = state.library_watching.watcher
    lines: list[str] = []
    conn = library_db.connect(config.database_path)
    try:
        for taken in noticed:
            library = library_folders.folder(conn, taken.library_id)
            if cancel.is_set() or library is None or library_look.why_not(conn, library) is not None:
                watcher.give_back(taken)
                continue
            lines.append(_one(state, config, conn, library, taken, cancel))
    finally:
        conn.close()
    state.look_jobs.attach_payload(None)
    if cancel.is_set():
        lines.append("Stopped. What is left is read later.")
    return "\n".join(lines) or "Nothing was left to read."


def _one(
    state, config: Config, conn, library: library_folders.LibraryFolder, taken: Taken, cancel: threading.Event
) -> str:
    watching = state.library_watching
    watcher = watching.watcher
    began = library_db.latest_import(conn, library.id)["id"]
    way, stop = library_looks.way_through(state, conn, library, cancel)
    state.look_jobs.attach_payload(library_looks.Looking(library.id, library.label, way))
    placing = watcher.reading(library.id)
    if placing is None:
        # Watched no more since: the look that begins it again finds it.
        return f"“{library.label}”: left to the next look through it."
    try:
        done = library_changes.read_changes(
            config,
            library,
            moves=[(move.old, move.new) for move in taken.moves],
            packs={change.path for change in taken.changes},
            gone=set(taken.gone),
            there=watcher.pack_folders(library.id),
            tracker=state.look_tracker,
            start_thumbnails=lambda: library_looks.start_thumbnail_backfill(config, state.thumbnail_backfill_jobs),
            cancel=stop,
            way=way,
            placing=placing,
        )
    except library_folders.LibraryUnavailable as exc:
        logger.warning("Monitoring: what changed in “%s” could not be read: %s", library.label, exc)
        watching.ended(library.id, "the library was not there")
        return f"“{library.label}”: not there, so what changed was not read."
    except Exception as exc:
        logger.exception("Monitoring: reading what changed in “%s” failed", library.label)
        watching.ended(library.id, "reading what changed failed, and the log says why")
        return f"“{library.label}”: failed ({exc}). The log has more."
    finally:
        placing.finished(False)
    if not done.finished:
        watcher.give_back(taken)
        return library_looks.left_to(conn, library, began)
    watcher.to_be_read(move.folder for move in taken.moves if move.new in done.unknown)
    # Moved again before it was read: known by the first place still.
    unfollowed = set(done.unfollowed)
    watcher.give_back(Taken(taken.library_id, tuple(one for one in taken.moves if (one.old, one.new) in unfollowed)))
    if done.anything:
        library_db.record_change_read(conn, library.id)
        activity.forget_glance(state)
    return done.line
