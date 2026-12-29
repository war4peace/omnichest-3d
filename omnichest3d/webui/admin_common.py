"""What the admin routers share: the "you clicked while something was
running" notices, the job slots, and the library lock's request-scoped
shape. The render that carries the CSRF token is every router's, and
lives in webui/templating.py.

The admin routes are several routers; this is the floor they stand on,
and it deliberately holds no route of its own.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import library_db, library_folders
from omnichest3d.execution.forget_library import FORGET_ACTION
from omnichest3d.execution.gone_packs import GONE_ACTION
from omnichest3d.execution.library_import import IMPORT_ACTION, RUNNING
from omnichest3d.execution.model_checks import CHECK_ACTION
from omnichest3d.execution.rename_packs import RENAME_ACTION
from omnichest3d.report.render import (
    format_size,
)
from omnichest3d.webui import activity, cleanup, notices
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.job_payloads import ForLibrary, Refreshing
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot


#: The two the Import page's buttons start. The third pipeline job, "tidy",
#: is started by the server itself (webui/resume.py).
_PIPELINE_ACTIONS = {"precheck", "run"}

#: Which of them move folders under stl_out, and so must hold the
#: library lock for as long as they run. A pre-check is not one of them:
#: it reads stl_dl and the database and writes nothing at all, so
#: holding the lock through one would refuse a rename for a scan that
#: could not possibly collide with it.
_PIPELINE_ACTIONS_THAT_MOVE_FOLDERS = {
    "run": lib_lock.RUN,
    "tidy": lib_lock.TIDY,
}


# --- pipeline actions ---


class _LiveProgressLog:
    """Shared log-accumulation plumbing for the
    pre-check/run/tidy-up/thumbnail-backfill live progress adapters below
    (architecture.md "Jobs" - the panel that shows the
    scan/discovered-count and a growing per-item log so a long-running job
    never looks stuck) - all publish a growing text log plus a
    completed/total count through the same ProgressSnapshot mechanism,
    differing only in how each event gets formatted. Log capped at
    _MAX_LOG_LINES against a pathologically large stl_dl/library - a real
    one is nowhere near that.

    `current` is the "in progress right now" line shown below the completed
    log lines. Each adapter below builds the COMPLETE current-line text
    itself (its own verb, its own trailing "...") and the template just
    prints it verbatim - lets a phase use whatever verb actually fits
    ("Verifying" vs "Processing") without the template guessing wrong."""

    _MAX_LOG_LINES = 500

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._log: list[str] = []
        self._emitted = 0

    def lines(self) -> tuple[tuple[str, ...], int]:
        """Its log as it stands: the last _MAX_LOG_LINES lines, and how
        many it has written in all. A backfill keeps each library's pass
        apart this way: the job's own log is the last pass's."""
        return tuple(self._log), self._emitted

    def _publish(
        self,
        line: str | None,
        total: int | None,
        completed: int,
        current: str | None,
        rate_note: str | None = None,
        time_left: str | None = None,
        finishes_at: str | None = None,
        own_time_left: bool = False,
    ) -> None:
        if line is not None:
            self._log.append(line)
            self._emitted += 1
            if len(self._log) > self._MAX_LOG_LINES:
                del self._log[: len(self._log) - self._MAX_LOG_LINES]
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=tuple(self._log),
                total=total,
                completed=completed,
                current=current,
                rate_note=rate_note,
                time_left=time_left,
                finishes_at=finishes_at,
                own_time_left=own_time_left,
                log_lines_total=self._emitted,
            )
        )


def _processing(name: str, size_bytes: int) -> str:
    """"Processing Scale.stl (1.72 GB)" - the stem of both of the
    thumbnail panel's per-model lines, so the in-flight one and the
    finished one cannot drift apart.

    The size is here because of what the in-flight line could not say: a
    panel parked on "Processing Scale.stl..." for minutes looks
    identical to a hung render, and the only thing that separates the
    two is how big the file is. format_size rather than thumbnailing's
    own _gb, which is GB-only by design - these models run from 658
    bytes to 1.8 GB, and "0.00 GB" would be worse than nothing.
    """
    return f"Processing {name} ({format_size(size_bytes)})"


def _stopped_or(job_name: str, cancel: threading.Event) -> str:
    """The first line of a finished job's summary.

    All three of these jobs are library-wide and idempotent, so a
    cancelled one needs no different report - the counts below it are
    exactly what it did, and the next press continues from here. Only
    the verb changes, and it has to: "complete" over a backfill that
    rendered a tenth of the library is the one word that would mislead.
    """
    if cancel.is_set():
        return f"{job_name} stopped. Press it again to carry on where this left off."
    return f"{job_name} complete."


def _summary_note(html: str) -> str:
    return f'\n<p class="meta run-followup">{html}</p>'


def _start_holding_the_library(
    jobs: PipelineJobRunner,
    lock: LibraryLock,
    *,
    action: str,
    slot: str,
    holder: str | None,
    target: Callable[[threading.Event], str],
    payload: ForLibrary | None = None,
    then: Callable[[], object] | None = None,
) -> str | None:
    """Start a job, holding the library lock for as long as it runs, and `then` once it
    has succeeded (PipelineJobRunner.start), the lock released by then. Returns None
    when it started, or the slot its busy notice names to redirect to when it did not.

    `holder` is None for a job that moves no pack folder - a pre-check, a
    clean-up step's look. With or without one, the job reads the
    libraries for as long as it runs (LibraryLock.start_reading), which
    is refused only while a category is renamed or merged: the import gives its
    holder back before its last stages, and they read too.

    `payload` is the library the job is for, on the job from its press
    (PipelineJobRunner.start), and the library whose lock it holds; None
    for a job of every library's, such as the pipeline's.

    The lock is taken HERE rather than inside the worker, and that is the
    whole reason the lock is a handover-able flag rather than an RLock: a
    job that cannot have it must be refused while there is still a
    request to answer. Taking it inside the thread would mean telling the
    browser the run started and then failing it a moment later, in a
    panel, for a reason that is not a failure.

    Released by the WORKER, in a finally, so it is held for exactly as
    long as the job runs and not one request longer - and released here
    too on the one path where no worker was ever started, which is a job
    slot that turned out to be taken.

    The SLOT is looked at before the lock, and the order is not
    arbitrary: a job holds the lock while it runs, so a second click on
    the same button would otherwise be refused by the lock it set itself
    and told "the library is being walked (a run)" instead of "a run job
    is already running - press Stop". Same refusal, worse sentence. The
    look is `jobs.current`, which is not the atomic check - `start()` is
    - so the atomic one still runs below and still hands the lock back if
    it loses.
    """
    folder_id = payload.folder_id if payload is not None else None
    current = jobs.current
    if current is not None and current.status == "running":
        return slot
    reader = activity.kind_of(slot, action).plain
    if lock.start_reading(reader) is not None:
        return "library"
    if holder is not None and lock.take(holder, folder_id) is not None:
        lock.stop_reading(reader)
        return "library"

    def give_back() -> None:
        # Its own hold only: a Restart may have taken the lock over from
        # the import (LibraryLock.take_over), and keeps it.
        if holder is not None:
            lock.release(holder, folder_id)
        lock.stop_reading(reader)

    def holding(cancel: threading.Event) -> str:
        try:
            return target(cancel)
        finally:
            give_back()

    if not jobs.start(action, holding, then, payload=payload):
        give_back()
        return slot
    return None


#: What each job of the import's slot is doing - a plain sentence, no
#: mechanics - for the two places that say so: the Forget pop-up's
#: refusal (slot_or_library_busy) and the notice a second press lands on
#: (_busy_notice). Its action ids are two words, which "A {action} job"
#: made "A extensions adding job".
IMPORT_SLOT_BUSY: dict[str, str] = {
    IMPORT_ACTION: "A library is being added",
    FORGET_ACTION: "A library is being forgotten",
    GONE_ACTION: "Packs missing from a library's share are being forgotten",
    RENAME_ACTION: "A library's packs are being renamed",
    # Without its row, the check was "A library is being imported".
    CHECK_ACTION: "A library's models are being checked",
    # Each clean-up step's look and action, from its declaration.
    **{action: words.busy for step in cleanup.STEPS for action, words in step.jobs()},
}


#: A library's refresh, the import of one added before.
REFRESHING_BUSY = "A library is being refreshed"


def _busy_words(job) -> str:
    """What the import slot's `job` is doing, a refresh told from an
    adding."""
    if isinstance(job.payload, Refreshing):
        return REFRESHING_BUSY
    return IMPORT_SLOT_BUSY.get(job.action, IMPORT_SLOT_BUSY[IMPORT_ACTION])


def _import_slot_notice(job, labels: dict[int, str], in_panel: bool = False) -> str:
    """A second press while the import's slot runs `job`: what it is doing,
    and where its button is - the Libraries page draws one library's tab, and
    the job may be another library's. The import pauses; the rest stop. The
    tab is named as it is now (`labels`, activity.labels), and by the name
    the library had when the job started only for one no longer listed. In
    the progress control's panel the button is on the job's own row."""
    what = _busy_words(job)
    button = "Pause" if job.action == IMPORT_ACTION else "Stop"
    if in_panel:
        return f"{what}: wait for it to finish, or press {button} on its row below."
    library = job.library
    label = labels.get(library.folder_id, library.label) if library is not None else None
    where = f"the “{label}” tab" if label is not None else "its library's tab"
    return f"{what}: wait for it to finish, or press {button} on its panel, on {where}."


def slot_or_library_busy(
    import_jobs: PipelineJobRunner, lock: LibraryLock, library: library_folders.LibraryFolder
) -> str | None:
    """Why a job in the import's slot cannot start this moment, though it
    may be pressed later: the slot is taken, or something holds the
    library - the Forget pop-up's refusal, and a clean-up step's
    (webui/cleanup_frame.py)."""
    job = import_jobs.current
    if job is not None and job.status == RUNNING:
        if job.action not in IMPORT_SLOT_BUSY or job.action == IMPORT_ACTION:
            return f"{_busy_words(job)}: pause it, or wait for it to finish."
        return f"{IMPORT_SLOT_BUSY[job.action]}: wait for it to finish."
    for holder, folder_id in lock.holders():
        if folder_id is None or folder_id == library.id:
            return lib_lock.busy_message(holder)
    return None


def own_job_running(lock: LibraryLock, holder: str, library: library_folders.LibraryFolder, why: str) -> str:
    """`why`, when the job that works from a page's own settings is running
    in this library - so they cannot change this moment - or "". A running
    action's own settings cannot be changed while it runs. Asked of the
    library's lock, which is taken in the request that starts the job,
    before it runs, and given back as it ends: so a setting is either in
    what the job read or refused, never saved and ignored. A refused change
    answers 200 with what was saved and *Not saved.*, since htmx does not
    swap a 4xx and the box would stay as it was clicked."""
    return why if (holder, library.id) in lock.holders() else ""


def library_or_404(conn: sqlite3.Connection, folder_id: int) -> library_folders.LibraryFolder:
    """A library that is not set aside, or 404."""
    library = library_folders.folder(conn, folder_id)
    if library is None or library.set_aside_at is not None:
        raise HTTPException(status_code=404, detail="No such library")
    return library


def _busy_notice(
    state, busy: str, slots: dict[str, PipelineJobRunner], lock: LibraryLock, *, in_panel: bool = False
) -> str | None:
    """The 'you clicked while something was running' message. `state` is
    the app's, for the libraries' names as they are now (activity.labels).

    `busy` names a SLOT, not just "busy": the three are independent
    PipelineJobRunner instances (webui/deps.py), a run and a thumbnail
    backfill are legitimately concurrent, and an unqualified notice would
    be wrong half the time. An unknown value renders nothing.

    PipelineJobRunner.start returns False when its slot is taken, and three call sites used to
    discard that and redirect to an unchanged dashboard, so a rejected click looked exactly like an
    accepted one.

    Rendered only while that slot is STILL running, so a notice that arrives after the job finished
    says nothing; the page the redirect brought takes it once (webui/notices.py). It also lives
    outside the #job-status element htmx swaps every 3s (admin/import.html, not
    partials/job_status.html), so polling can neither erase it nor resurrect it.

    This notice is what the Restart button redirects to when it refuses, and "wait for it to finish"
    was the whole of the advice on a job that can be six days long - the item's headline complaint.
    Naming the button is the difference between a refusal and an answer.

    A slot with nothing running that turned a job down for want of room says that instead.

    `in_panel` for the progress control's panel, where the job's Stop or Pause is on its own row,
    below the sentence.

    "library" is the one value that is not a slot: it means a folder move held the library lock,
    which is a REQUEST, not a job - there is no panel for it and nothing to press Stop on, so it
    gets the movers' own wording and no advice. It self-clears the same way, because by the time the
    notice is read the request that held it has almost always finished.
    """
    if busy == "library":
        holder = lock.in_use
        return None if holder is None else lib_lock.busy_message(holder)
    runner = slots.get(busy)
    if runner is None:
        return None
    if runner.closed:
        # A restart has been scheduled and this slot will not take
        # anything else. Without this the click would be refused in
        # silence.
        return "The server is restarting, so nothing new was started. Try again once it is back."
    if runner.current is None or runner.current.status != "running":
        # Refused for want of room where the databases live: said while
        # that is still so, and gone once there is room, as the rest of
        # this notice clears itself.
        return runner.short_of_room()
    if busy == "import":
        return _import_slot_notice(runner.current, activity.labels(state), in_panel)
    job = runner.current
    if in_panel:
        button = "Pause" if activity.kind_of(busy, job.action).pauses else "Stop"
        where = f"press {button} on its row below"
    else:
        where = "press Stop on its panel below"
    return f"{activity.words_of(busy, job)} is already running. Wait for it to finish, or {where}."


def _pack_or_404(conn: sqlite3.Connection, pack_id: int) -> sqlite3.Row:
    pack = library_db.get_pack(conn, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    return pack


def _back_to_pack(request: Request, pack_id: int, message: str = "") -> RedirectResponse:
    """The pack page, saying `message` as its error (webui/notices.py),
    never as raw JSON."""
    return notices.redirect(request, f"/packs/{pack_id}", error=message)


#: A return address on this site, whole: a path, with neither "/" nor "\"
#: after its first slash, and no backslash, whitespace or control
#: character anywhere. The last three because a browser reads "\" as "/"
#: and drops a tab or a newline from a link, so "/\evil.example" and
#: "/<tab>/evil.example" both lead to evil.example (measured in Chromium).
#: Anything a page sends is allowed through: the list's own addresses, and
#: the dock's `location.pathname + search`, where a browser leaves `!`,
#: `:`, `,` and the like unencoded.
_LOCAL_BACK = re.compile(r"/(?![/\\])[^\\\s\x00-\x1f\x7f]*")


def safe_back(url: str, default: str = "/packs") -> str:
    """A return address that came in on a form or a query, so it is a
    string a reader can edit. Only a path on this site is allowed
    through; anything else is `default`. It is rendered as a Back or
    Cancel link as well as redirected to, and a link is not escaped the
    way a Location header is: "/\\evil.example" redirected is
    "/%5Cevil.example", on this site, but followed as a link it is
    another host. It used to refuse only "//"."""
    return url if _LOCAL_BACK.fullmatch(url) else default


#: A library's wizard page, or its Pack names page: the return addresses the
#: buttons they share with the Libraries page - Read it, Pause, Resume, Start
#: Indexing, the thumbnails', Rename and its Stop - take from a form.
_WIZARD_PAGE = re.compile(r"/admin/libraries/(?:add/[0-9]+|[0-9]+/names)")


#: The progress control's panel: a button pressed in it returns the panel
#: drawn again, so the admin stays on the page they were on.
ACTIVITY_PANEL = "/activity/panel"


def back_to_import(back: str, default: str = "/admin/libraries") -> str:
    """Where one of those buttons returns to: the wizard or Pack names
    page it was pressed on, the progress control's panel, or `default`.
    Matched whole, so a form can send nothing else - no other path, and
    no other host."""
    return back if back == ACTIVITY_PANEL or _WIZARD_PAGE.fullmatch(back) else default


def busy_at(request: Request, back: str, busy: str, default: str = "/admin/libraries") -> RedirectResponse:
    """A start refused because `busy`'s slot is taken: its notice on the
    page the button was pressed on (back_to_import), or on `default` -
    the Libraries page at the library's own tab."""
    return notices.redirect(request, back_to_import(back, default), busy=busy)


# --- restarting the server ---


def _running_slot(slots: dict[str, PipelineJobRunner]) -> str | None:
    """The name of a slot with a job running, or None.

    The counterpart to _busy_notice above: that one is asked "is THIS
    slot busy", this one is asked "is ANY of them", because a restart
    is not per-slot - it kills whatever is in flight.
    """
    for name, runner in slots.items():
        if runner.current is not None and runner.current.status == "running":
            return name
    return None


#: The slots whose jobs resume after a restart, so a Restart does not wait for
#: them: it stops them at the item in hand, and the next start picks them up
#: (webui/resume.py). A look is one of them since the next start looks again
#: (webui/library_looks.py): nothing may wait for it.
RESUMABLE_SLOTS = frozenset({"import", "thumbnails", "looks"})


def _job_slots(
    jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    print_archive_jobs: PipelineJobRunner,
    import_jobs: PipelineJobRunner,
    database_jobs: PipelineJobRunner,
    category_jobs: PipelineJobRunner,
    look_jobs: PipelineJobRunner,
) -> dict[str, PipelineJobRunner]:
    return {
        "pipeline": jobs,
        "thumbnails": thumbnail_jobs,
        "print-archive": print_archive_jobs,
        "import": import_jobs,
        "database": database_jobs,
        "categories": category_jobs,
        "looks": look_jobs,
    }
