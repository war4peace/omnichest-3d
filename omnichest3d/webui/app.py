"""FastAPI app factory (architecture.md, "How a page is built" - decided: FastAPI +
uvicorn, same process as the pipeline). Route registration lives in
routes_auth.py/routes_library.py/routes_admin_*.py/routes_prints.py/
routes_filaments.py/routes_printers.py/routes_computers.py/routes_open.py/
routes_help.py, split by concern -
see those modules' docstrings for what each covers - plus
routes_helper_api.py, the JSON API a paired client helper talks to."""

from __future__ import annotations

import logging
import secrets
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from omnichest3d.execution.library_import import ImportTracker
from omnichest3d import after_restore, library_db, library_folders, needed
from omnichest3d.appdata import database_left_behind, room_for_a_job, tidy_appdata
from omnichest3d.config import Config, ConfigError
from omnichest3d import database_restore
from omnichest3d.database_copies import PICTURES_COPY_HOLD
from omnichest3d.webui import (
    error_pages,
    routes_account,
    routes_activity,
    routes_admin_libraries,
    routes_after_restore,
    routes_cleanup,
    routes_admin_database,
    routes_admin_settings,
    routes_library_settings,
    routes_folders,
    routes_admin_categories,
    routes_admin_jobs,
    routes_admin_pack_files,
    routes_admin_packs,
    routes_admin_precheck,
    routes_admin_printers,
    routes_admin_system,
    routes_auth,
    routes_computers,
        routes_filaments,
    routes_first_restore,
    routes_help,
    routes_helper_api,
    routes_library,
    routes_setup,
    routes_open,
    routes_open_files,
    routes_pack_files,
    routes_pack_moves,
    routes_printers,
    routes_prints,
    routes_tags,
    static_assets,
)
from omnichest3d.webui.activity import LibraryGlance
from omnichest3d.webui.body_limit import BodyLimit
from omnichest3d.webui.errors import NotAuthenticated, SetUpAlready, number_no_row_has
from omnichest3d.webui.htmx_history import HtmxHistory
from omnichest3d.webui.library_counts import LibraryCounts
from omnichest3d.webui.shared_count import SharedCount
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.held_deletions import DownloadDeletions
from omnichest3d.webui.mesh_export import MeshConverter
from omnichest3d.webui.thumbnail_render import ThumbnailRenderer
from omnichest3d.webui.tool_warnings import Warnings
from omnichest3d.webui.warning_watch import WarningWatch
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.printer_glance import PrinterGlance
from omnichest3d.webui.printer_history import PrinterHistories
from omnichest3d.webui.library_totals import LibraryTotals
from omnichest3d.webui.names_ahead import NamesAhead, slots_busy
from omnichest3d.webui.daily_backup import DailyBackup
from omnichest3d.webui.routes_admin_database import copy_job
from omnichest3d.webui.routes_admin_jobs import start_thumbnail_backfill
from omnichest3d.webui.relay import Relay
from omnichest3d.webui import activity, library_looks
from omnichest3d.webui.library_hours import LibraryHours
from omnichest3d.webui.library_line import LibraryLine
from omnichest3d.webui.move_popup import Checks
from omnichest3d.webui.pack_mover import PackMover
from omnichest3d.webui.routes_admin_libraries import start_import_job
from omnichest3d.webui.library_watching import LibraryWatching
from omnichest3d.webui.resume import resume_interrupted_work, settle_moves, start_owed_previews
from omnichest3d.webui.session_prefs import SessionPreferences
from omnichest3d.webui import spoolman_watch
from omnichest3d.webui.spoolman_watch import SpoolmanWatch
from omnichest3d.webui.templating import load_every_template, templates

logger = logging.getLogger(__name__)


def _save_dismissed(config: Config, dismissed: dict[str, str]) -> None:
    conn = library_db.connect(config.database_path)
    try:
        library_db.save_dismissed_warnings(conn, dismissed)
    finally:
        conn.close()


def _needed(state, key: str) -> None:
    """Something was needed and missing (omnichest3d/needed.py): its
    warning, dismissed, comes back. A library's own watching judges it."""
    if not key.startswith(needed.LIBRARY_WATCH):
        state.tool_warnings.needed(key)
    elif state.library_watching is not None:
        state.library_watching.missed(key)


def _adding_told(state) -> None:
    """From the import's worker, which a failure here must not stop."""
    try:
        activity.forget_glance(state)
        state.warning_watch.look_at_the_addings()
    except Exception:
        logger.exception("the warnings of a library being added could not be looked at")


def create_app(config: Config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # A database folder named without the move: `serve` refuses it
        # before it gets here, and so does any other start, before the
        # first connect makes the folder an empty database.
        left_behind = database_left_behind(config)
        if left_behind is not None:
            logger.error("%s", left_behind)
            raise ConfigError(left_behind)
        # A copy being restored goes in before anything opens the database:
        # this server keeps a connection for its whole life, so the swap
        # happens here or not at all.
        database_restore.apply_pending(config)
        # A library found writable after being read-only - now, or by any
        # pass or writer later - starts the thumbnail backfill, which owes
        # it its previews.
        stop_listening = library_folders.when_found_writable(start_owed_previews(app, config))
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            # Nothing else ever removes these, and get_session_with_user
            # only filters them out. Startup is enough: SESSION_LIFETIME
            # is 30 days, so there is never a hurry, and doing it here
            # costs one statement on a connection that is already open.
            expired = library_db.delete_expired_sessions(conn)
            if expired:
                logger.info("pruned %d expired session(s)", expired)
            # The same for client-computer pairings, which a new pairing
            # also purges - but only when one is asked for.
            expired = library_db.delete_expired_computer_pairings(conn)
            if expired:
                logger.info("pruned %d expired computer pairing(s)", expired)
            # The libraries OMNICHEST_STL_OUT_PATH names, as rows, and every pack
            # given the one it is in (omnichest3d/library_folders.py) - and
            # each looked at, so the pages and the dock start from whether
            # it is read-only or there at all now, not when last walked.
            library_folders.sync(conn, config)
            library_folders.look_at_every_library(conn)
            # What a restore left to do, and its libraries that are at their
            # old path again (omnichest3d/after_restore.py).
            after_restore.look(conn, config)
            thumbnails_owed = after_restore.thumbnails_can_start(conn)
            # The Spoolman address the heartbeat checks, until Admin ->
            # Settings changes it (webui/spoolman_watch.py).
            app.state.spoolman_watch.follow(spoolman_watch.address_in_force(config, conn))
            # The warnings dismissed before, and what brings one back
            # (webui/tool_warnings.py, omnichest3d/needed.py).
            app.state.tool_warnings.remember(
                library_db.dismissed_warnings(conn), lambda dismissed: _save_dismissed(config, dismissed)
            )
        finally:
            conn.close()
        # One connection open for as long as the server runs, reading
        # nothing. Every request opens its own (deps.get_db), and with no
        # other open, each was the last as it closed: it folded the log
        # back, flushed and deleted both databases' -wal and -shm under
        # an exclusive lock that every other opening waits for, and the
        # next request created them again. On a slow disk that held every
        # page for seconds; a long job's connection hid it while the job
        # ran. Commits still fold the log back every 1,000 frames, and
        # this close the rest. A Restart is an exec and never reaches the
        # close: the files stay, and the next start reads them back, as
        # after a crash.
        kept = library_db.connect(config.database_path)
        # Same reasoning one directory up (omnichest3d/appdata.py): run
        # files, and one folder an earlier design left behind. Startup
        # is enough for both - they grow by two files per run - and this
        # is the one place with a Config in hand. It cannot raise; a
        # tidy that stops the server starting would be a worse problem
        # than the mess.
        tidy_appdata(config)
        # A move of packs the last stop cut off, before any job below
        # begins. Only the thumbnails of a library found writable above
        # may have begun, and they ask where a pack is for each model.
        settle_moves(config)
        # What each library holds, saved once a day for its statistics
        # page's growth (webui/library_totals.py). Started before the
        # resume below: its first look finds what the server last left.
        library_totals = LibraryTotals(config)
        library_totals.start()
        # A stage's news - a share gone or back, a library ready, an adding
        # stopped - is drawn at the next ask, and its warning put at once.
        app.state.import_tracker.told = lambda: _adding_told(app.state)
        # What the last stop of the server cut off - the library import, the
        # thumbnail backfill - is started again; what an admin paused stays
        # paused. After the schema is migrated, above, and before the first
        # request. webui/resume.py says what is never resumed, and why. Also
        # the thumbnails a restored copy of the library alone left missing,
        # until each library's turn has come.
        resume_interrupted_work(app, config)
        if thumbnails_owed:
            start_thumbnail_backfill(config, app.state.thumbnail_backfill_jobs)
        # In a Docker install, each library is watched for changes, from
        # the look below on.
        watching = LibraryWatching(app.state, config) if library_looks.looks_here() else None
        app.state.library_watching = watching
        needed.listen(lambda key: _needed(app.state, key))
        if watching is not None:
            watching.start()
        # What changed in them while the tool was off. After the resume,
        # which a library being refreshed is left to.
        library_looks.start_after_a_start(app.state, config)
        # The libraries waiting to be added, after what the resume above
        # started (webui/library_line.py).
        app.state.library_line.start()
        # And the packs moved to another library: the move a stop cut off,
        # and those behind it.
        app.state.pack_mover.start()
        # And at the hours each library has for a look and for its clean-up
        # checks, read again every minute.
        library_hours = LibraryHours(app.state, config) if library_looks.looks_here() else None
        if library_hours is not None:
            library_hours.start()
        # Pack names worked out before a page asks, while no job that changes
        # packs runs.
        names_ahead = NamesAhead(
            config, slots_busy(app.state.import_jobs, app.state.pipeline_jobs, app.state.category_jobs)
        )
        names_ahead.start()
        # The daily copy of the database: its hour and what it holds are read
        # again every minute.
        daily_backup = app.state.daily_backup = DailyBackup(
            config,
            app.state.database_jobs,
            lambda pictures, cancel, place, wait_until: copy_job(
                app.state, config, pictures, cancel, made_by="daily", place=place, wait_until=wait_until
            ),
            recorded=app.state.warning_watch.look_at_the_copies,
        )
        daily_backup.start()
        # The daily copies' warnings and the archive programs' in the top
        # bar (webui/warning_watch.py): looked at now, before the first
        # request, and every minute after.
        app.state.warning_watch.start()
        # Spoolman's heartbeat: whether it answers, checked now and every 30
        # s after, all the time an address is set.
        app.state.spoolman_watch.start()
        # The one moment this can be said out loud. Switched on without
        # TLS in front, every form POST comes back 403 (the Secure CSRF
        # cookie is stored and then never sent) and every page needing a
        # session redirects to /login - and no part of either response
        # mentions cookies. One log line at startup is the difference
        # between that and a five-second diagnosis.
        if config.secure_cookies:
            logger.warning(
                "OMNICHEST_SECURE_COOKIES is on: cookies are issued with Secure, so this "
                "WebUI must be reached over https:// (i.e. through a TLS-terminating "
                "reverse proxy). Over plain http:// no form will submit and no login "
                "will complete."
            )
        yield
        needed.listen(None)
        app.state.library_line.stop()
        app.state.pack_mover.stop()
        if library_hours is not None:
            library_hours.stop()
        if watching is not None:
            watching.stop()
        names_ahead.stop()
        library_totals.stop()
        daily_backup.stop()
        app.state.warning_watch.stop()
        app.state.spoolman_watch.stop()
        app.state.printer_glance.close()
        stop_listening()
        # The one spawn worker the 3D viewer converts meshes in
        # (webui/mesh_export.py). Shut it down so a reload or a clean stop
        # does not leave it orphaned; it is recreated on the next
        # conversion if the process keeps running. A WebUI restart never
        # gets here - it is an exec - so webui/restart.py ends both
        # workers itself.
        app.state.mesh_converter.shutdown()
        # Same, for the worker that re-renders one model's thumbnail when
        # an admin saves an orientation (webui/thumbnail_render.py).
        app.state.thumbnail_renderer.shutdown()
        kept.close()

    # No interactive API documentation, and no schema. FastAPI serves
    # /docs, /redoc and /openapi.json to ANYONE by default, and an
    # anonymous GET of the last one returned the whole 97-path route map
    # with every admin POST in it - against this project's own "no
    # unauthenticated access to the WebUI at all". Nobody here uses
    # them: the API has one client, the helper, and it is written
    # against architecture.md. Off rather than behind require_admin,
    # because the two pages also fetch their JavaScript and CSS from a
    # CDN, the only third-party origin this otherwise self-hosted UI
    # would ever ask a browser to contact. webui/route_audit.py walks
    # what is left, and a test fails if a route ever answers anonymously
    # without being on its list.
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    # Which start of the server this is (webui/restart.py, START_HEADER):
    # a Restart or a Restore execs a new image, which makes another.
    app.state.start = secrets.token_hex(8)

    def room() -> str | None:
        # Every slot asks before it starts a job: none starts when the disk
        # the databases live on is under its floor, nor while a copy of the
        # database with its pictures is being made, so the two files it
        # copies one after the other stay a pair.
        if app.state.pictures_copy.is_set():
            return PICTURES_COPY_HOLD
        return room_for_a_job(config.database_path)

    app.state.pipeline_jobs = PipelineJobRunner(room)
    # A second, independent slot specifically for thumbnail backfill
    # (execution/thumbnailing.py's generate_missing_thumbnails) - it can
    # run for days at real library scale and must never block, or be
    # blocked by, precheck/run/tidy-up (architecture.md, "Jobs").
    # Same reusable class, just a separate instance - no changes needed
    # to PipelineJobRunner itself.
    app.state.thumbnail_backfill_jobs = PipelineJobRunner(room)
    # A third, for reading the print archive (execution/print_archive.py's
    # scan_print_archive). Same reasoning as the one above, plus one of
    # its own: the roots it walks are network mounts this tool does not
    # own, so a stall there must not be able to stall anything else.
    app.state.print_archive_jobs = PipelineJobRunner(room)
    # A fourth, for importing a library (execution/library_import.py): a
    # library's reading, stage by stage, then thumbnails handed to their
    # own slot above. Hours at the target library, and never a reason to
    # block the browsing it leaves open. Every job of it is a library's,
    # and says which from its press.
    app.state.import_jobs = PipelineJobRunner(room, for_libraries=True)
    # A fifth, for the database's copies: Back up now on Admin -> Database,
    # and the daily copy. A copy of the library is seconds; one with its
    # pictures is minutes, and sets `pictures_copy` while it copies, which
    # `room` above reads.
    app.state.database_jobs = PipelineJobRunner(room)
    app.state.pictures_copy = threading.Event()
    # Held while a backup is restored from the first page, until the
    # restart (webui/routes_first_restore.py): no account is made meanwhile.
    app.state.first_restore = threading.Lock()
    # A sixth, for a category's new name and for categories merged
    # (execution/rename_category.py, execution/merge_categories.py), each
    # of which runs with nothing beside it that reads or changes a
    # library's folders (LibraryLock.take_alone).
    app.state.category_jobs = PipelineJobRunner(room)
    # A seventh, for the look through the libraries after a start of the
    # server (webui/library_looks.py), which no press waits for.
    app.state.look_jobs = PipelineJobRunner(room)
    # An eighth, for packs moved to another library, one move of the line
    # after another (webui/pack_mover.py).
    app.state.move_jobs = PipelineJobRunner(room)
    app.state.pack_mover = PackMover(app.state, config)
    # How far the check of each open *Move to library…* is.
    app.state.move_checks = Checks()
    # Held by what starts a job there by itself - the hours, the watching -
    # from asking whether it is free until it is taken.
    app.state.look_starts = threading.Lock()
    # The watching of the libraries, in a Docker install, made as the
    # server starts.
    app.state.library_watching = None
    # What that import has got to, stage by stage, for its page to read.
    # Written only by the import's worker; not a job slot.
    app.state.import_tracker = ImportTracker()
    # The libraries waiting to be added after it; its thread starts with
    # the server.
    app.state.library_line = LibraryLine(app.state, config, start_import_job)
    # And what a look has got to, for the top bar.
    app.state.look_tracker = ImportTracker()
    # Each library's label and its paused tasks, for the progress control
    # (webui/activity.py): read at most every thirty seconds, so the bar
    # every page draws costs it no query. Not a job slot.
    app.state.library_glance = LibraryGlance(config.database_path)
    #: The finished jobs an admin dismissed from the panel, when each
    #: started by its slot (webui/activity.py, `dismiss`).
    app.state.dismissed_jobs = {}
    # The two counts the Libraries page makes over a whole library, kept for
    # thirty seconds while it polls (webui/library_counts.py). Not a job
    # slot either.
    app.state.library_counts = LibraryCounts()
    # And those of a library's statistics page, which takes seconds: who
    # asks while one runs is given its result (webui/shared_count.py).
    app.state.statistics_counts = SharedCount()
    # Not a job slot either, and deliberately not one per slot: the one
    # advisory lock that says the library is being walked or moved
    # (webui/library_lock.py). A run holds it for its whole duration, an
    # import for its stages up to Covers, and each route that moves a
    # folder for the length of one request. The thumbnail backfill never
    # takes it.
    app.state.library_lock = LibraryLock()
    # Not a job slot: Delete now on the pre-check page
    # (webui/held_deletions.py) queues beside the pipeline slot rather
    # than in it, because that slot holds the pre-check report the page is
    # drawn from. Each deletion takes the lock above.
    app.state.download_deletions = DownloadDeletions(config, app.state.library_lock)
    # Not a job slot: the UI choices a session has made, held for
    # exactly as long as this process lives (webui/session_prefs.py).
    app.state.session_prefs = SessionPreferences()
    # The 3D viewer's mesh-conversion worker (webui/mesh_export.py). One
    # spawn process, created on the first non-STL model opened and kept,
    # because the first conversion pays for importing numpy-stl and VTK
    # into the worker. Off the request path and off the server process,
    # so a mesh too large for memory takes the worker, not the server.
    app.state.mesh_converter = MeshConverter()
    # The worker that re-renders one model's thumbnail when an admin saves
    # an orientation correction (webui/thumbnail_render.py). One spawn
    # process, created on the first save and kept, off the request path
    # and off the server process so a huge model takes the worker, not the
    # server.
    app.state.thumbnail_renderer = ThumbnailRenderer()
    # The helper relay (webui/relay.py): which paired computers are
    # waiting for work, and the requests on their way to them. In memory
    # on purpose - all of it matters for seconds.
    app.state.relay = Relay()
    # What each monitored printer is doing, one line each, for the helpers'
    # tray menus and the Printers page (webui/printer_glance.py). In memory
    # for seconds, and shared, so any number of both cost one poll per
    # printer. What it sees of a printer also has its print history read,
    # when it comes on or finishes a print (webui/printer_history.py).
    app.state.printer_histories = PrinterHistories(config)
    app.state.printer_glance = PrinterGlance(on_reading=app.state.printer_histories.seen)
    # What is wrong with the tool as a whole, for the top bar's warning
    # icon (webui/tool_warnings.py): Spoolman not answering, a daily copy
    # not made, an archive program not installed.
    app.state.tool_warnings = Warnings()
    # Whether Spoolman answers, and the copy of what it last answered
    # (webui/spoolman_watch.py); its thread starts with the server.
    app.state.spoolman_watch = SpoolmanWatch(app.state.tool_warnings)
    # The daily copies and the archive programs, which the Import page's
    # red lines said (webui/warning_watch.py); its thread starts with the
    # server.
    app.state.warning_watch = WarningWatch(config, app.state.tool_warnings)
    # Whether the server is shutting down, asked by the relay's long poll
    # every second so a stop is not held up by helpers waiting. cli.py's
    # `serve` replaces this with uvicorn's own flag; under a test client
    # nothing ever stops.
    app.state.stopping = lambda: False

    # Every page's template, read now and kept until the next restart
    # (webui/templating.py), so an edit on disk waits for the Python that
    # goes with it. The static folder is still served as it is on disk: a
    # stylesheet or script ahead of its page can look wrong until the
    # restart, but it cannot fail the page. Each page names a file by its
    # content, and the file says how long to keep it
    # (webui/static_assets.py), so a browser never runs an old copy beside
    # a newer page.
    load_every_template(templates)
    app.mount("/static", static_assets.StaticAssets(directory=str(static_assets.STATIC_DIR)), name="static")

    @app.exception_handler(NotAuthenticated)
    async def _not_authenticated(request, exc):
        return RedirectResponse(routes_auth.login_address(request), status_code=303)

    # Plainly to the login, never with the address asked for: a signed-in
    # user would be sent back to it, and from there to the login again.
    @app.exception_handler(SetUpAlready)
    async def _set_up_already(request, exc):
        return RedirectResponse("/login", status_code=303)

    # A number past SQLite's largest, typed into any route's address or
    # form, answers 404 as a number no row has does.
    app.add_exception_handler(OverflowError, number_no_row_has)
    # A page the server refuses, or an address that names nothing, is a
    # page of the tool's for a browser, not a line of JSON.
    app.add_exception_handler(StarletteHTTPException, error_pages.refused)
    app.add_exception_handler(RequestValidationError, error_pages.not_an_address)

    app.include_router(routes_auth.router)
    app.include_router(routes_setup.router)
    app.include_router(routes_first_restore.router)
    app.include_router(routes_after_restore.router)
    app.include_router(routes_account.router)
    app.include_router(routes_activity.router)
    app.include_router(routes_library.router)
    app.include_router(routes_pack_files.router)
    app.include_router(routes_tags.router)
    # Several admin routers rather than one. No route in one router can
    # catch a path another declares, so this order is not load-bearing;
    # within a router it is, because Starlette matches in registration
    # order (test_no_route_catches_a_path_another_router_declares).
    app.include_router(routes_admin_jobs.router)
    app.include_router(routes_admin_libraries.router)
    app.include_router(routes_cleanup.router)
    app.include_router(routes_admin_precheck.router)
    app.include_router(routes_admin_categories.router)
    app.include_router(routes_admin_packs.router)
    app.include_router(routes_pack_moves.router)
    app.include_router(routes_admin_pack_files.router)
    app.include_router(routes_admin_system.router)
    app.include_router(routes_admin_settings.router)
    app.include_router(routes_library_settings.router)
    app.include_router(routes_folders.router)
    app.include_router(routes_admin_database.router)
    app.include_router(routes_admin_printers.router)
    app.include_router(routes_prints.router)
    app.include_router(routes_filaments.router)
    app.include_router(routes_printers.router)
    app.include_router(routes_computers.router)
    app.include_router(routes_open.router)
    app.include_router(routes_open_files.router)
    app.include_router(routes_help.router)
    app.include_router(routes_helper_api.router)

    # The back button on a page whose URL htmx changed must come back as a
    # page, never as the list htmx swaps into it (webui/htmx_history.py).
    app.add_middleware(HtmxHistory)
    # Last, so outermost: a body is bounded before anything reads it
    # (webui/body_limit.py).
    app.add_middleware(BodyLimit)

    return app
