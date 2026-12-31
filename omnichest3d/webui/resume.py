"""Picking up after a restart.

Two jobs resume: the library import, whose state is its own row in
`library_imports`, and the thumbnail backfill, whose state is its row in
`resumable_jobs`. Each is started again exactly the way its button starts it -
the import in its slot holding the library lock, as the admin who started it -
so a resumed job is not a second kind of job. A paused one is left alone, and
so is one that failed: failed work waits for an admin, or a job that fails at
startup would fail at every startup. The backfill's pause is each library's
own: a resumed backfill renders the libraries started, and no paused one.

A run a restart cut off is not resumed but tidied up
(execution/cut_off_run.py): what it half-made is taken back, its downloads
still in stl_dl, in the pipeline's slot holding the library lock, as Run…
holds it. Packs moved to another library go on, from the line that the database
keeps (webui/pack_mover.py), once the pack in hand is settled below. No other
move of packs is resumed: a copy to another disk is finished
or removed (execution/library_moves.settle), the rows of a folder a category's
rename or merge had moved are brought to it, and what it had not reached stays
as it was (execution/rename_category.settle,
execution/merge_categories.settle). A merge of packs is one act, so it is
finished (execution/merge.settle). Every other job is never started again by
itself, a run least of all: a run deletes its sources, and the Run page asks
an admin to confirm the downloads have finished.

Only `serve` resumes - this runs in the WebUI's lifespan. A command in a
terminal never does.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import cut_off_run, library_moves, merge, merge_categories, move_packs, rename_category
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import _start_holding_the_library
from omnichest3d.webui.routes_admin_libraries import start_import_job
from omnichest3d.execution.library_import import THUMBNAILS_NO_ROOM
from omnichest3d.webui.routes_admin_jobs import THUMBNAIL_JOB, _run_action, start_thumbnail_backfill

logger = logging.getLogger(__name__)


def settle_moves(config: Config) -> list[str]:
    """Finish the moves in a library the last stop cut off, and return what
    was finished, in words, for the log: the files of each copy to another
    disk (library_moves.settle), then the packs of a category's rename, or
    the one pack a merge of categories had in hand, brought to where their
    folder is, a merge of packs finished (merge.settle), and the pack that was
    on its way to another library brought there, or left where it was
    (move_packs.settle).
    Before any job that walks a library starts: to it, each of those
    packs would be there twice, or gone from one place and new in
    another."""
    finished: list[str] = []
    conn = library_db.connect(config.database_path)
    try:
        for settle in (
            lambda: library_moves.settle(conn, config.config_path),
            lambda: rename_category.settle(conn, config),
            lambda: merge_categories.settle(conn, config),
            lambda: merge.settle(conn, config),
            lambda: move_packs.settle(conn, config),
        ):
            try:
                finished += settle()
            except Exception:  # noqa: BLE001 - the server starts whatever this finds
                logger.exception("could not look at the moves the last stop cut off")
    finally:
        conn.close()
    for what in finished:
        logger.info("finished %s, which the last stop of the server cut off", what)
    return finished


def resume_interrupted_work(app: FastAPI, config: Config) -> list[str]:
    """Start again whatever a restart, a crash or a power cut cut off, and
    return what was started, in words, for the log."""
    conn = library_db.connect(config.database_path)
    try:
        interrupted = library_db.interrupted_import(conn)
        thumbnails = library_db.resumable_job_state(conn, THUMBNAIL_JOB)
        # The library it is of: an import row from before there were
        # several names none, and is the default library's, as
        # run_library_import reads it.
        library = None
        if interrupted is not None:
            folder_id = interrupted["folder_id"]
            library = (
                library_folders.folder(conn, folder_id)
                if folder_id is not None
                else library_folders.default_folder(conn, config)
            )
    finally:
        conn.close()
    state = app.state
    resumed = []
    #: Those whose line is already logged, with what ended them.
    told: set[str] = set()
    if interrupted is not None and library is None:
        logger.warning("the interrupted adding of a library could not be resumed: its library is not on the list")
    elif interrupted is not None:
        busy = start_import_job(
            config,
            state.import_jobs,
            state.thumbnail_backfill_jobs,
            state.import_tracker,
            state.library_lock,
            interrupted["started_by"],
            library,
        )
        if busy is None:
            resumed.append(f"the library import (#{interrupted['id']})")
        else:
            # Under the floor where the databases live, every slot says
            # no: that, not a busy slot, is why.
            why = state.import_jobs.short_of_room() or f"{busy} is busy"
            logger.warning("the interrupted adding of a library could not be resumed: %s", why)
    unfinished = cut_off_run.waiting(config)
    if unfinished is not None:
        jobs = state.pipeline_jobs
        busy = _start_holding_the_library(
            jobs,
            state.library_lock,
            action="tidy",
            slot="pipeline",
            holder=lib_lock.TIDY,
            target=lambda cancel: _run_action(config, "tidy", jobs, cancel),
        )
        run = cut_off_run.the_run(unfinished.started_at)
        if busy is None:
            # Said on its own line: what ended it is not always this
            # stop.
            logger.info("started the tidy-up of %s, %s", run, cut_off_run.what_ended(unfinished))
            resumed.append(f"the tidy-up of {run}")
            told.add(resumed[-1])
        else:
            # Run… tries again at each press (runner._tidy_a_cut_off_run).
            why = jobs.short_of_room() or f"{busy} is busy"
            logger.warning("%s could not be tidied up: %s", run[0].upper() + run[1:], why)
    if thumbnails == library_db.RUNNING_JOB:
        if start_thumbnail_backfill(config, state.thumbnail_backfill_jobs) == THUMBNAILS_NO_ROOM:
            logger.warning(
                "the thumbnail backfill could not be resumed: %s", state.thumbnail_backfill_jobs.short_of_room()
            )
        else:
            resumed.append("the thumbnail backfill")
    for what in resumed:
        if what not in told:
            logger.info("started %s, which the last stop of the server cut off", what)
    return resumed


def start_owed_previews(app: FastAPI, config: Config):
    """What to do when a library is found writable after being read-only
    (library_folders.when_found_writable): start the thumbnail backfill, which
    owes it the full-size previews its read-only renders left out - unless an
    admin paused it, and only while previews are on and some are owed. Nor for a
    library whose thumbnails are held, or whose first reading waits for review:
    its previews wait with them."""

    def found_writable(library: library_folders.LibraryFolder) -> None:
        if not config.save_full_size_previews:
            return
        conn = library_db.connect(config.database_path)
        try:
            now = library_folders.folder(conn, library.id)
            owed = library_db.count_previews_owed(conn, library.id)
        finally:
            conn.close()
        if not owed or now is None or now.thumbnails_held_at is not None or now.in_review:
            return
        started = start_thumbnail_backfill(config, app.state.thumbnail_backfill_jobs)
        logger.info(
            "%s is writable again and owes %d preview(s): the thumbnail backfill %s", library.label, owed, started
        )

    return found_writable
