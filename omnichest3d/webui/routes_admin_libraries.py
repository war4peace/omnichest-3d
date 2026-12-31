"""The Libraries page: one button that brings a library in - discovery, the content
index, covers, then thumbnails in the background - and a progress bar for each stage.
The work itself is execution/library_import.py; this is only where it is started,
stopped and watched.

And *Add a library*: a folder, checked, and added with one press that runs to the end -
or step by step, which is the older wizard, below. *With the wizard…* goes through what
adding a library does first, for that library alone, and then is the same press
(webui/new_library_pages.py).

The wizard: one page per library that walks its five steps - the path, reading and its
review, the index, its pack names, the thumbnails - each opening when the one before it
is done. The same import, the same buttons; the step is read from what the import
recorded, never kept by the page.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from omnichest3d import library_db, library_folders, new_libraries, settings, share_address
from omnichest3d.config import Config
from omnichest3d.execution.forget_library import (
    FORGET_ACTION,
    ForgetResult,
    forget_library,
    forget_refusal,
)
from omnichest3d.execution import cleaning, folder_check, import_review
from omnichest3d.execution.rename_packs import (
    RENAME_ACTION,
    RenameResult,
    rename_packs,
    rename_refusal,
)
from omnichest3d.execution.gone_packs import (
    GONE_ACTION,
    GoneForgetResult,
    forget_gone_packs,
    gone_listing,
)
from omnichest3d.execution.library_import import (
    BACKGROUND,
    DONE,
    FAILED,
    IMPORT_ACTION,
    PAUSED,
    PENDING,
    REVIEW,
    RUNNING,
    STOPPED,
    THUMBNAILS_RUNNING,
    THUMBNAILS_STARTED,
    ImportTracker,
    intake_refusal,
    library_at_finish,
    run_library_import,
    shown_lines,
    since_line,
    stages_from_json,
)
from omnichest3d.execution import model_checks
from omnichest3d.execution.model_checks import CHECK_ACTION
from omnichest3d.execution.print_archive import holds_prints
from omnichest3d.execution.thumbnailing import ThumbnailDebt, thumbnail_debt
from omnichest3d.execution.library_moves import MoveRefused, refuse_bad_component
from omnichest3d.library_db.common import _now_iso
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames
from omnichest3d.report.render import format_size, format_size_short, format_time_left
from omnichest3d.webui import activity, after_adding, cleanup, library_line, library_looks, library_watching
from omnichest3d.webui import new_library_pages, notices
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import (
    _busy_notice,
    _start_holding_the_library,
    back_to_import,
    busy_at,
    library_or_404,
    own_job_running,
    slot_or_library_busy,
)
from omnichest3d.webui.auth import csrf_token_for
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_import_jobs,
    get_import_tracker,
    get_library_lock,
    get_pipeline_jobs,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_counts import LibraryCounts
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.library_statistics import library_statistics, repeated_files
from omnichest3d.webui.job_payloads import ForLibrary, Forgetting, Refreshing, Renaming
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot, ThroughputEstimator, finishes_at
from omnichest3d.webui.search_query import every_pack_of_library, packs_of_library
from omnichest3d.webui.shared_count import SharedCount
from omnichest3d.webui.routes_activity import activity_bar
from omnichest3d.webui.routes_admin_jobs import (
    rendering_now,
    restart_thumbnail_backfill,
    start_thumbnail_backfill,
)
from omnichest3d.webui.stage_lines import stage_line, thumbnail_line
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)
logger = logging.getLogger(__name__)

#: The word each stage state is shown with.
_STATUS_WORDS = {
    "pending": "waiting",
    "running": "running",
    "done": "done",
    "stopped": "stopped",
    "paused": "paused",
    "failed": "failed",
}

#: How a thumbnail backfill that is no longer running left the stage it
#: carries, when it left models still owed: a Stop, or an error.
_THUMBNAIL_JOB_ENDINGS = {"cancelled": "stopped", "failed": "failed"}


@dataclass(frozen=True)
class _StageView:
    #: The state the stage is drawn in - its colour (import-stage-<state>).
    state: str
    #: The word beside its title.
    word: str


def _stage_view(
    stage,
    thumbnail_job,
    debt: ThumbnailDebt | None,
    held: bool = False,
    in_review: bool = False,
    waiting_for: str | None = None,
) -> _StageView:
    """How a stage is drawn: its colour and its word, decided together so they
    cannot disagree (reported: the thumbnail stage read "done" beside the
    orange line of one still going).

    Every stage but the last is what it recorded. The thumbnail stage records
    only that it was handed to the thumbnail backfill, so it is derived, never
    stored: while a backfill runs, that job says what it is; otherwise the
    library does, through `debt` - the models still owed a first attempt. Not
    the last job's own ending: a backfill that finished before more packs came
    in is not done with them, and after a restart there is no job at all. A
    model whose failure is recorded is not owed, or the stage could never read
    done at a library holding files no renderer will draw.

    A library whose thumbnails an admin holds reads *paused* while it is owed
    anything, whatever the backfill is doing for the others: it is not
    rendering this one. The backfill renders one library at a time, so
    `thumbnail_job` is given only while it renders this one, and `waiting_for`
    names the one it renders while this one waits its turn.

    Under an import in review a stage still to come waits for the admin's
    answer, not for its turn."""
    if in_review and stage.status == PENDING:
        return _StageView(REVIEW, "waits for your review")
    if stage.status != BACKGROUND:
        return _StageView(stage.status, _STATUS_WORDS.get(stage.status, stage.status))
    if held:
        assert debt is not None, "a held thumbnail stage is drawn from what the library is owed"
        if not debt.owed:
            return _StageView("done", "done")
        return _StageView(PAUSED, f"paused: {debt.owed:,} model{' waits' if debt.owed == 1 else 's wait'}")
    if thumbnail_job is not None and thumbnail_job.status == "running":
        return _StageView("running", "rendering in the background")
    assert debt is not None, "an idle thumbnail stage is drawn from what the library is owed"
    if not debt.owed:
        return _StageView("done", "done")
    waiting = f"{debt.owed:,} model{' waits' if debt.owed == 1 else 's wait'}"
    if waiting_for is not None:
        return _StageView(BACKGROUND, f"waiting: {waiting} until the thumbnails of “{waiting_for}” are done")
    ending = _THUMBNAIL_JOB_ENDINGS.get(thumbnail_job.status) if thumbnail_job is not None else None
    if ending is None:
        return _StageView(BACKGROUND, waiting)
    return _StageView(ending, f"{_STATUS_WORDS[ending]}: {waiting}")


#: The wizard's steps, and DONE once the last has been answered.
PATH, READING, INDEX, NAMES, THUMBNAILS, WIZARD_DONE = 1, 2, 3, 4, 5, 6

#: Each step's name, as the wizard heads it and the Libraries page says it.
WIZARD_STEPS = {
    PATH: "The path",
    READING: "Reading",
    INDEX: "The index",
    NAMES: "Pack names",
    THUMBNAILS: "Thumbnails",
}

#: The steps the templates name rather than number.
WIZARD = {"names": NAMES, "thumbnails": THUMBNAILS, "done": WIZARD_DONE}


def _clears_to_read_again(job) -> bool:
    """A forget that clears a first reading to read it again (the review's
    Read it again), not one that forgets the library."""
    return isinstance(job.payload, Forgetting) and job.payload.again


def wizard_step(view: dict) -> int | None:
    """The step a library's wizard has reached, read from what its import
    recorded - so a page left and come back to finds it there, after a
    restart too. None when the library is not coming in by a first reading:
    it held packs before any import read it, or its last import was not its
    first reading (`review_wanted`). `view` is _library_context's.

    Reading lasts until the review is answered and the import has gone on;
    the index, until the import has finished; the pack names, until the
    admin has answered them, whatever has become of the thumbnails
    meanwhile; the thumbnails, until the admin has answered them - or until
    they are not held, whoever released them: then there is nothing left to
    ask."""
    latest = view["latest"]
    # Its first reading being forgotten to be read again (the review's
    # Read it again): back at reading, the old rows going.
    if view["forgetting"] and _clears_to_read_again(view["forget_job"]):
        return READING
    if latest is None:
        # Not read yet - or its reading is starting this moment, before
        # the worker has written its row.
        return READING if view["coverage"].packs == 0 else None
    if not latest["review_wanted"]:
        return None
    discover = view["stage_of"].get("discover")
    if discover is None or discover.status != DONE or view["review"] is not None:
        return READING
    if view["running"] or latest["status"] != "finished":
        return INDEX
    if latest["names_answered_at"] is None:
        return NAMES
    if latest["thumbnails_answered_at"] is None and view["library"].thumbnails_held_at is not None:
        return THUMBNAILS
    return WIZARD_DONE


def _corrupted_view(
    conn: sqlite3.Connection, library: library_folders.LibraryFolder, counts: LibraryCounts, polling: bool
) -> dict:
    """The Libraries page's corrupted-files check: how many files are
    corrupted, in how many packs, and the Packs view of them,
    `library:"<label>" corrupted:yes` - through the partial index of
    them, on every poll; and how many models were drawn before files
    were checked, which *Check them* reads - 68 ms at the target
    library, so kept for a moment while the page polls."""
    files, packs = library_db.corrupted_counts(conn, library.id)
    return {
        "files": files,
        "packs": packs,
        "url": packs_of_library(library.label, "corrupted", "yes"),
        "to_check": counts.count(
            (library.id, "to_check"), lambda: model_checks.to_check(conn, library.id), polling=polling
        ),
    }


def _library_context(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    importing: int | None,
    tracker: ImportTracker,
    thumbnail_job,
    forget_job=None,
    gone_job=None,
    rename_job=None,
    checks_job=None,
    counts: LibraryCounts | None = None,
    slot_running: bool = False,
    reads_prints: bool = True,
) -> dict:
    """One library's part of the page: its import, its stages, its thumbnails
    and its index - and, while it is forgotten or once it has been, that job;
    and the packs a reading found gone from its share, with the job that
    forgets them; and the renaming of its packs.

    `counts` keeps the two counts over the whole library while the page will
    poll again - `slot_running`, or a backfill running that renders this
    library or will reach it - and the render that stops the polling counts
    afresh (webui/library_counts.py).

    `reads_prints` is whether the library is part of the print archive
    (print_archive.holds_prints): only then is its Print files stage drawn."""
    running = importing == library.id
    latest = library_db.latest_import(conn, library.id)
    if running and tracker.import_id is not None:
        # Live, from the worker: counts, the item in hand, speed and time
        # left. The database copy is written only at stage boundaries.
        stages = tracker.stages()
    elif latest is not None:
        # A stage the database still calls running was cut off: the import
        # it belongs to is not running in this process. Its counts are the
        # ones last saved (at most a minute old, SAVE_EVERY_SECONDS), and
        # it is drawn as stopped, as the import is - not as an orange
        # "running" beside an import that says it stopped.
        cut_off = PAUSED if latest["status"] == PAUSED else STOPPED
        stages = [
            replace(stage, status=cut_off) if stage.status == RUNNING else stage
            for stage in stages_from_json(latest["stages"])
        ]
    else:
        stages = []
    if not reads_prints:
        stages = [stage for stage in stages if stage.key != "prints"]
    if latest is None or not latest["rename_packs"]:
        stages = [stage for stage in stages if stage.key != "names"]
    if latest is None or not latest["cleanup_steps"]:
        stages = [stage for stage in stages if stage.key != "cleanup"]
    handed_off = any(s.key == "thumbnails" and s.status == BACKGROUND for s in stages)
    # Held - paused, as the page says: the backfill passes over this
    # library, so its stage shows what the library is owed and none of
    # the backfill's progress. The backfill renders one library at a
    # time: its progress is this library's only while it renders this
    # one, and a library started waits its turn.
    held = library.thumbnails_held_at is not None
    this_pass = rendering_now(thumbnail_job)
    rendering_here = this_pass is not None and this_pass.folder_id == library.id
    backfill_running = thumbnail_job is not None and thumbnail_job.status == "running"
    thumbnails_running = handed_off and not held and rendering_here
    waiting_for = this_pass.label if handed_off and not held and this_pass is not None and not rendering_here else None
    # A backfill that has ended - stopped, failed - ended for every
    # library started; one running is shown only on its own library's tab.
    shown_job = None if not handed_off or held or (backfill_running and not rendering_here) else thumbnail_job
    # A running backfill that renders this library, or will reach it,
    # keeps the page polling: waiting its turn, to see its turn come, and
    # drawn after a press before the backfill has picked a library, to
    # see its pass begin.
    reached = handed_off and not held and backfill_running
    polling = slot_running or reached
    counts = counts if counts is not None else LibraryCounts()
    # Asked only when the stage is idle - one count over the models - and
    # never on the 3-second polls while the backfill renders, whose own
    # progress is the answer then. While something else keeps the page
    # polling, at most every thirty seconds.
    debt = (
        counts.count((library.id, "thumbnail_debt"), lambda: thumbnail_debt(conn, library.id), polling=polling)
        if handed_off and not thumbnails_running
        else None
    )
    # Pause is offered while this library's thumbnails are going, Start
    # once they are not: Start pressed over a library owed nothing ran a
    # pass of 3 s, and Pause stayed, over nothing being drawn. Going is
    # rendered now, or reached by the running backfill because it owes
    # models. Before the import hands them off, Pause while they are not
    # paused, so its end does not start them.
    owes = debt is not None and (debt.owed > 0 or (debt.previews_owed > 0 and not library.read_only))
    thumbnails_going = not held and (not handed_off or thumbnails_running or (reached and owes))
    # A first reading waiting for the admin: what discovery found, to say
    # whether it is the right one.
    in_review = latest is not None and latest["status"] == REVIEW and not running
    view = {
        "library": library,
        "running": running,
        "latest": latest,
        # Added before: its button refreshes it, and its import says
        # Refreshing.
        "refresh": library_db.an_import_has_finished(conn, library.id),
        # Its latest import is a refresh: one finished before it. A library
        # only added says *Never refreshed.*.
        "refreshed": latest is not None and library_db.an_import_has_finished(conn, library.id, before=latest["id"]),
        "stages": stages,
        # The wizard draws each stage under its own step.
        "stage_of": {stage.key: stage for stage in stages},
        "views": {stage.key: _stage_view(stage, shown_job, debt, held, in_review, waiting_for) for stage in stages},
        # What each stage said, as the page shows it (shown_lines).
        "lines": {stage.key: shown_lines(stage, stages) for stage in stages},
        "review": (review := import_review.summary(conn, library, latest) if in_review else None),
        # Added with one press: until it is ready, viewers see none of it,
        # and once it is, its tab says so until that is dismissed.
        "packs_url": every_pack_of_library(library.label),
        "unattended": latest is not None and bool(latest["unattended"]),
        "not_ready": latest is not None and bool(latest["unattended"]) and latest["ready_at"] is None,
        "ready": next((row for row in library_db.libraries_ready(conn) if row["folder_id"] == library.id), None),
        # What adding it changed on the share, and what is left to the
        # admin: filled by _context, from the checks.
        "changed": after_adding.changed(library_db.library_change_tallies(conn, library.id)),
        "waiting": [],
        "review_size": format_size_short(review.model_bytes) if review is not None else None,
        "review_sizes": {category: format_size_short(size) for category, *_, size in review.categories}
        if review is not None
        else {},
        "thumbnail_job": shown_job,
        "thumbnail_debt": debt,
        "thumbnails_running": thumbnails_running,
        "thumbnails_waiting_for": waiting_for,
        # Its Start thumbnails is not offered while the backfill runs: it
        # reaches a library started in its turn.
        "backfill_running": backfill_running,
        "thumbnails_held": held,
        # Which of its tab's two thumbnail buttons it offers.
        "thumbnails_going": thumbnails_going,
        # A running backfill renders this library or will reach it: the
        # page polls.
        "thumbnails_reached": reached,
        # Paused or failed - or still marked running with no worker in
        # this process, which the startup resume normally takes care of.
        "can_resume": latest is not None and latest["status"] in (PAUSED, FAILED, RUNNING) and not running,
        # Counted afresh as its import moves on: a count kept from before
        # the reading said *0 packs* under a library that was ready.
        "coverage": counts.count(
            (library.id, "coverage", *((latest["id"], latest["status"], latest["ready_at"]) if latest else ())),
            lambda: library_db.content_index_coverage(conn, library.id),
            polling=polling,
        ),
        "forget_job": forget_job,
        "forgetting": forget_job is not None and forget_job.status == RUNNING,
        # Counted by the partial index alone, on every poll: the page
        # that lists them is what looks at the share.
        "gone_count": library_db.gone_pack_count(conn, library.id),
        "gone_job": gone_job,
        "gone_running": gone_job is not None and gone_job.status == RUNNING,
        # The wizard's Pack names step draws the renaming's result.
        "rename_job": rename_job,
        "renaming": rename_job is not None and rename_job.status == RUNNING,
        # Its model files found corrupted, and those drawn before files were
        # checked.
        "corrupted": _corrupted_view(conn, library, counts, polling),
        "checks_job": checks_job,
        "checking": checks_job is not None and checks_job.status == RUNNING,
        # Its checks, one row each: filled by _context, which has the records'
        # place.
        "checks": [],
    }
    # What changed since a finished import, since today's counts beside
    # the import's would read as contradicting them: packs made since, by
    # their run ids, and the rest of the difference gone.
    view["since"] = (
        since_line(
            library_at_finish(stages),
            view["coverage"].packs,
            view["coverage"].files,
            library_db.packs_added_since(conn, library.id, latest["finished_at"]),
        )
        if latest is not None and latest["status"] == "finished" and latest["finished_at"] and not running
        else None
    )
    view["wizard_step"] = wizard_step(view)
    # Each stage drawn as the Prepare tab's line (webui/stage_lines.py),
    # its log while the import that wrote it is still held in memory.
    logged = (
        tracker.folder_id == library.id
        and tracker.import_id is not None
        and (running or (latest is not None and tracker.import_id == latest["id"]))
    )
    view["line"] = {
        stage.key: (
            thumbnail_line(
                stage,
                view["views"][stage.key].state,
                f"stage-{stage.key}",
                job=shown_job,
                drawing=thumbnails_running,
                owed=debt.owed if debt is not None else 0,
                waiting_for=waiting_for,
                folder_id=library.id,
            )
            if stage.key == "thumbnails"
            else stage_line(
                stage,
                view["views"][stage.key].state,
                f"stage-{stage.key}",
                view["lines"][stage.key],
                tracker.log(stage.key) if logged else ((), 0),
            )
        )
        for stage in stages
    }
    return view


@dataclass(frozen=True)
class _Slot:
    """The import's job slot this moment, which imports and forgets share:
    a forget is drawn under the library it names, the last one too once it
    is done, and is never an import."""

    job: object | None
    running: bool
    forgetting: bool
    #: The library the slot's forget names, running or not; None for an
    #: import.
    forgotten_id: int | None
    #: The library an import is running for; None when none is.
    importing: int | None
    #: The library whose gone packs the slot's job forgets, running or not;
    #: None for any other job.
    gone_id: int | None = None
    #: The library whose packs the slot's job renames, running or not;
    #: None for any other job.
    renamed_id: int | None = None
    #: The library whose models the slot's job checks for corrupted files,
    #: running or not.
    checks_id: int | None = None
    #: The clean-up step whose look or action the slot's job is, running or
    #: not, and the library it cleans (cleanup.step_of): its words are the
    #: step's declaration's.
    step: cleanup.Step | None = None
    cleaned_id: int | None = None

    @classmethod
    def of(cls, import_jobs: PipelineJobRunner, tracker: ImportTracker) -> _Slot:
        job = import_jobs.current
        running = job is not None and job.status == RUNNING
        forgetting = job is not None and job.action == FORGET_ACTION
        # Each job is known by its action, once it says which library it
        # is for (JobState.folder_id).
        folder_id = job.folder_id if job is not None else None
        step = cleanup.step_of(job)
        cleaned_id = folder_id if step is not None else None
        return cls(
            job=job,
            running=running,
            forgetting=forgetting,
            forgotten_id=folder_id if forgetting else None,
            importing=tracker.folder_id if running and job.action == IMPORT_ACTION else None,
            gone_id=folder_id if job is not None and job.action == GONE_ACTION else None,
            renamed_id=folder_id if job is not None and job.action == RENAME_ACTION else None,
            checks_id=folder_id if job is not None and job.action == CHECK_ACTION else None,
            step=step if cleaned_id is not None else None,
            cleaned_id=cleaned_id,
        )

    def forget_job(self, library: library_folders.LibraryFolder):
        return self.job if self.forgotten_id == library.id else None

    def gone_job(self, library: library_folders.LibraryFolder):
        return self.job if self.gone_id == library.id else None

    def rename_job(self, library: library_folders.LibraryFolder):
        return self.job if self.renamed_id == library.id else None

    def checks_job(self, library: library_folders.LibraryFolder):
        return self.job if self.checks_id == library.id else None

    def waiting_for(self, conn: sqlite3.Connection) -> str:
        """What a button the slot refuses says it waits for."""
        busy_id = (
            self.forgotten_id
            if self.forgetting
            else self.gone_id
            if self.gone_id is not None
            else self.renamed_id
            if self.renamed_id is not None
            else self.cleaned_id
            if self.cleaned_id is not None
            else self.checks_id
            if self.checks_id is not None
            else self.importing
        )
        busy = library_folders.folder(conn, busy_id) if busy_id is not None else None
        label = f"“{busy.label}”" if busy is not None else "another library"
        if self.forgetting:
            return f"{label} is being forgotten"
        if self.gone_id is not None:
            return f"the packs missing from {label} are being forgotten"
        if self.renamed_id is not None:
            return f"the packs of {label} are being renamed"
        if self.step is not None:
            return self.step.words_of(self.job).waiting.format(library=label)
        if self.checks_id is not None:
            return f"the models of {label} are being checked"
        return f"{label} is being added"


#: How a tab's status is drawn - its dot - and where it sorts: the
#: library that needs the admin first, then one at work, one paused or
#: away, one not imported, and the ones imported last. One set aside is
#: out of use, and comes after them all, in gray.
_NEEDS, _WORKING, _WAITING, _IDLE, _DONE, _ASIDE = "needs", "working", "waiting", "idle", "done", "aside"
_TONE_RANK = {_NEEDS: 0, _WORKING: 1, _WAITING: 2, _IDLE: 3, _DONE: 4, _ASIDE: 5}


@dataclass(frozen=True)
class _Tab:
    """One library's tab: its status in a few words, asked of its last
    import alone, so the libraries not shown cost one row each."""

    library: library_folders.LibraryFolder
    status: str
    tone: str
    #: A moment drawn as a date after the status ("Imported 23 Sep 2026").
    since: str | None = None
    selected: bool = False


def _tab(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    slot: _Slot,
    tracker: ImportTracker,
    in_line: frozenset[int] = frozenset(),
) -> _Tab:
    if slot.running and slot.forgotten_id == library.id:
        again = _clears_to_read_again(slot.job)
        return _Tab(library, "Clearing, to read it again" if again else "Being forgotten", _WORKING)
    if slot.running and slot.gone_id == library.id:
        return _Tab(library, "Forgetting its missing packs", _WORKING)
    if slot.running and slot.renamed_id == library.id:
        return _Tab(library, "Renaming its packs", _WORKING)
    if slot.running and slot.checks_id == library.id:
        return _Tab(library, "Checking its models", _WORKING)
    if slot.running and slot.step is not None and slot.cleaned_id == library.id:
        return _Tab(library, slot.step.words_of(slot.job).tab, _WORKING)
    if slot.importing == library.id and tracker.share_away:
        return _Tab(library, "Waiting for the folder", _WAITING)
    if slot.importing == library.id:
        stage = next((s.title for s in tracker.stages() if s.status == RUNNING), None)
        doing = "Refreshing" if isinstance(getattr(slot.job, "payload", None), Refreshing) else "Adding"
        return _Tab(library, f"{doing}: {stage.lower()}" if stage else doing, _WORKING)
    if library.set_aside_at:
        return _Tab(library, "Set aside", _ASIDE, since=library.set_aside_at)
    if library.id in in_line:
        return _Tab(library, "Waiting in line", _WAITING)
    if library.unavailable_since:
        return _Tab(library, "Folder missing", _WAITING)
    latest = library_db.latest_import(conn, library.id)
    if latest is None:
        return _Tab(library, "Forgotten" if library.forgotten_at else "Not added", _IDLE)
    status = latest["status"]
    if status == REVIEW:
        return _Tab(library, "Waits for your review", _NEEDS)
    if status == FAILED:
        return _Tab(library, "Failed", _NEEDS)
    if status == PAUSED:
        return _Tab(library, "Paused", _WAITING)
    if status == RUNNING:
        return _Tab(library, "Interrupted", _WAITING)
    # The wizard's last two steps, unanswered (wizard_step's NAMES and
    # THUMBNAILS).
    if latest["review_wanted"] and (
        latest["names_answered_at"] is None or (latest["thumbnails_answered_at"] is None and library.thumbnails_held_at)
    ):
        return _Tab(library, "Waits for your answer", _NEEDS)
    # The day it was last read: refreshed, once it had been added
    # before.
    refreshed = library_db.an_import_has_finished(conn, library.id, before=latest["id"])
    return _Tab(library, "Refreshed" if refreshed else "Added", _DONE, since=latest["finished_at"])


def _context(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    import_jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    tracker: ImportTracker,
    selected: int | None = None,
) -> dict:
    """The page: a tab per library, and the
    `selected` one's import drawn whole - or, with none named, the first
    tab's. One import runs at a time - it is one job slot - so a library
    whose button would start a second says which library is importing.

    Only the library shown is asked what it owes and what its review
    holds: the others' tabs are a row each, on every 3-second poll."""
    slot = _Slot.of(import_jobs, tracker)
    shown = library_folders.folders(conn)
    order = {library.id: n for n, library in enumerate(shown)}
    in_line = frozenset(one.folder_id for one in library_db.adding_line(conn))
    tabs = sorted(
        (_tab(conn, library, slot, tracker, in_line) for library in shown),
        key=lambda tab: (_TONE_RANK[tab.tone], order[tab.library.id]),
    )
    chosen = next((tab for tab in tabs if tab.library.id == selected), tabs[0] if tabs else None)
    tabs = [replace(tab, selected=tab is chosen) for tab in tabs]
    # A look through the library shown (webui/library_looks.py): what it
    # finds shows as it finds it, and *Refreshed* once it has finished.
    look = request.app.state.look_jobs.current
    looked_through = (
        chosen is not None
        and look is not None
        and look.status == RUNNING
        and look.folder_id == chosen.library.id
    )
    view = (
        _library_context(
            conn,
            chosen.library,
            slot.importing,
            tracker,
            thumbnail_jobs.current,
            forget_job=slot.forget_job(chosen.library),
            gone_job=slot.gone_job(chosen.library),
            rename_job=slot.rename_job(chosen.library),
            checks_job=slot.checks_job(chosen.library),
            counts=request.app.state.library_counts,
            slot_running=slot.running or looked_through,
            reads_prints=holds_prints(config, chosen.library.path),
        )
        if chosen is not None
        else None
    )
    if view is not None:
        # In a Docker install, whether it is watched for changes: the icon
        # beside its path.
        view["watched"] = library_watching.watched_of(request.app.state, conn, chosen.library)
        # In the line to be added, and what it waits for
        # (webui/library_line.py).
        waits = chosen.library.id in in_line and not view["running"]
        view["in_line"] = library_line.waits_for(request.app.state, conn, chosen.library.id) if waits else ""
        view["share_away"] = tracker.share_away if view["running"] else ""
        view["takes_downloads"] = library_folders.takes_downloads(conn, config, chosen.library)
    # One set aside has a panel of its own (partials/library_aside.html),
    # which nothing redraws under a path being typed.
    aside = view is not None and chosen.library.set_aside_at is not None and not view["forgetting"]
    if aside:
        view["aside"] = {"packs": library_db.pack_count_in_library_folder(conn, chosen.library.id)}
    if view is not None and _checks_shown(view):
        # Each check a row, worked out from its record as the wizard's
        # stepper is: 0.09 s on Models, so on every poll too.
        states = cleanup.step_states(conn, config, view["library"], import_jobs.current)
        view["checks"] = cleanup.rows(states, view["library"].id, import_jobs.current)
        if view["ready"]:
            view["waiting"] = after_adding.waiting(
                conn, config, view["library"], states, after_adding.refused(view["stages"])
            )
    return {
        "import_job": slot.job,
        "running": slot.running,
        "waiting_for": slot.waiting_for(conn),
        "tabs": tabs,
        "view": view,
        "wizard_steps": WIZARD_STEPS,
        "wizard": WIZARD,
        # Kept polling while a backfill renders the handed-off thumbnails,
        # or will reach them, so that stage's bar moves too; stopped once
        # nothing on the page can change.
        "polling": not aside
        and (
            slot.running or looked_through or (view is not None and (view["thumbnails_reached"] or view["in_line"]))
        ),
        "intake_refusal": intake_refusal(conn, config),
        "csrf_token": csrf_token_for(request),
        "user": session,
    }


def _checks_shown(view: dict) -> bool:
    """A library's checks are rows on its tab once an import of it has
    finished, while it is there and not being forgotten: they read its
    index."""
    latest, library = view["latest"], view["library"]
    return (
        latest is not None
        and latest["status"] == "finished"
        and not view["running"]
        and not view["forgetting"]
        and not library.unavailable_since
        and not library.set_aside_at
    )


@router.get("/admin/libraries")
def import_page(
    request: Request,
    library: int | None = None,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    busy = said.get("busy", "")
    context = _context(request, session, config, conn, import_jobs, thumbnail_jobs, tracker, library)
    # The three slots an import can be turned away by, named the way the
    # dashboard names them, and the thumbnail slot, which the thumbnail
    # stage's own button can find taken; drawn only while still true, like
    # every busy notice.
    context["busy_notice"] = _busy_notice(
        request.app.state,
        busy,
        {"import": import_jobs, "pipeline": jobs, "thumbnails": thumbnail_jobs},
        lock,
    )
    # Why a set-aside library's path, or its Remove, was refused
    # (webui/routes_library_settings.py).
    context["aside_error"], context["aside_typed"] = said.get("aside_error", ""), said.get("aside_typed", "")
    return render(request, "admin/libraries.html", context)


@router.get("/admin/libraries/status")
def import_status(
    request: Request,
    library: int | None = None,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
):
    context = _context(request, session, config, conn, import_jobs, thumbnail_jobs, tracker, library)
    return render(request, "partials/import_status.html", context)


def start_import_job(
    config: Config,
    import_jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    tracker: ImportTracker,
    lock: LibraryLock,
    started_by: int | None,
    library: library_folders.LibraryFolder,
    *,
    added: new_libraries.Choices | None = None,
    packs_checked: int = 0,
) -> str | None:
    """Start the import of `library` in its slot, holding that library's lock, or resume
    its last one (run_library_import decides which, inside the worker, so a refused
    start never leaves a row behind). None when it started, or the slot its busy notice
    names. Shared by the button and by the startup resume (webui/resume.py), which is
    the same start, pressed by nobody. The job says its library from the press, as every
    job of the slot does, so that a second press's notice names the tab.

    The thumbnails it hands off respect an admin's Pause: an import is
    not a reason to undo it.

    `added`: *Add library*'s, which stops for no review and does what
    Settings has new libraries do (run_library_import), and
    `packs_checked` is what its check found. It comes from the line
    (webui/library_line.py).

    A library added before is refreshed (Refreshing). Its Clean-up checks stage runs
    every clean-up step's look (cleanup.refresh_checks), and the library's lock is given
    back as the stages after Covers begin, so Run goes ahead while they read."""
    current = import_jobs.current
    if current is None or current.status != RUNNING:
        tracker.expect(library.id)
    conn = library_db.connect(config.database_path)
    try:
        refresh = library_db.an_import_has_finished(conn, library.id)
    finally:
        conn.close()
    return _start_holding_the_library(
        import_jobs,
        lock,
        action="library_import",
        slot="import",
        holder=lib_lock.IMPORT,
        payload=(Refreshing if refresh else ForLibrary)(library.id, library.label),
        target=lambda cancel: run_library_import(
            config,
            tracker,
            cancel=cancel,
            start_thumbnails=lambda: start_thumbnail_backfill(config, thumbnail_jobs),
            started_by=started_by,
            folder_id=library.id,
            unattended=added is not None,
            draw_thumbnails=added is None or added.draw_thumbnails,
            renames=added is not None and added.rename_packs,
            cleanup=added.cleanup if added is not None else (),
            packs_checked=packs_checked,
            checks=cleanup.refresh_checks(
                config, library, hold=lambda: lock.held_by(lib_lock.READ_AGAIN, library.id)
            ),
            let_go=lambda: lock.release(lib_lock.IMPORT, library.id),
        ),
    )


@router.post("/admin/libraries")
def start_import(
    request: Request,
    folder_id: int | None = Form(None),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Start the import of one library - `folder_id`, or the default one -
    or resume its last one if it was paused, failed or cut off.

    Refused while a pre-check or a run is going: one is reading stl_dl
    against the library the import is changing. The library lock covers
    the folder movers.

    The wizard's Read it and Resume are this button, and return to it
    (`back`).
    """
    tab = "/admin/libraries" if folder_id is None else f"/admin/libraries?library={folder_id}"
    if jobs.current is not None and jobs.current.status == RUNNING:
        return busy_at(request, back, "pipeline", tab)
    library = (
        library_folders.default_folder(conn, config) if folder_id is None else library_folders.folder(conn, folder_id)
    )
    if library is None or library.set_aside_at is not None:
        raise HTTPException(status_code=404, detail="No such library")
    # A first reading waiting for its review is answered there, by Index
    # it or by forgetting it, and never read again past it.
    if library.in_review:
        return RedirectResponse(back_to_import(back, f"/admin/libraries?library={library.id}"), status_code=303)
    # The user is read off the request here and closed over, never looked
    # up inside the worker, which must not touch app state.
    busy = start_import_job(config, import_jobs, thumbnail_jobs, tracker, lock, session["user_id"], library)
    activity.changed(request)
    if busy is not None:
        return busy_at(request, back, busy, f"/admin/libraries?library={library.id}")
    return RedirectResponse(back_to_import(back, f"/admin/libraries?library={library.id}"), status_code=303)


@router.post("/admin/libraries/{folder_id}/review/index")
def index_reviewed_library(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Start Indexing: the admin's answer that the library read is the right
    one. The same import goes on from its index stage, its bars carrying on.
    Refused as an import is, while a pre-check or a run is going, before the
    answer is recorded. One recorded whose import the library lock then
    refused stays in review, answered, and is pressed again: only a start
    reads past it."""
    library = library_or_404(conn, folder_id)
    here = back_to_import(back, f"/admin/libraries?library={folder_id}")
    latest = library_db.latest_import(conn, folder_id)
    if latest is None or latest["status"] != REVIEW:
        return RedirectResponse(here, status_code=303)
    for slot, runner in (("pipeline", jobs), ("import", import_jobs)):
        if runner.current is not None and runner.current.status == RUNNING:
            return busy_at(request, back, slot, f"/admin/libraries?library={folder_id}")
    library_db.review_import(conn, latest["id"], session["user_id"])
    busy = start_import_job(config, import_jobs, thumbnail_jobs, tracker, lock, session["user_id"], library)
    if busy is not None:
        return busy_at(request, back, busy, f"/admin/libraries?library={folder_id}")
    return RedirectResponse(here, status_code=303)


def _answer_thumbnails(conn: sqlite3.Connection, folder_id: int, user_id: int | None) -> None:
    """Record a press of Hold or Start as the answer to the wizard's last
    step, once its first reading has finished: on the wizard or on the
    Libraries page, it is the same admin saying the same thing."""
    latest = library_db.latest_import(conn, folder_id)
    if latest is not None and latest["review_wanted"] and latest["status"] == "finished":
        library_db.answer_import_thumbnails(conn, latest["id"], user_id)


@router.post("/admin/libraries/{folder_id}/thumbnails/hold")
def hold_library_thumbnails(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
):
    """Pause one library's thumbnails - its tab's *Pause thumbnails*, and
    the wizard's *Skip this step*: for a library to be cleaned up before
    a week of rendering, or one an admin wants left alone. This library
    only: a backfill rendering it ends its pass after the current model
    and goes on to the next library started; one rendering another goes
    on, and passes over this one. Held first, so a backfill about to
    start on it finds it held."""
    library = library_or_404(conn, folder_id)
    _answer_thumbnails(conn, folder_id, session["user_id"])
    if library.thumbnails_held_at is None:
        library_folders.hold_thumbnails(conn, library, user_id=session["user_id"])
        activity.changed(request)
        this_pass = rendering_now(thumbnail_jobs.current)
        if this_pass is not None and this_pass.folder_id == folder_id:
            this_pass.stop.set()
    return RedirectResponse(back_to_import(back, f"/admin/libraries?library={folder_id}"), status_code=303)


@router.post("/admin/libraries/{folder_id}/thumbnails/start")
def start_library_thumbnails(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
):
    """Start a library's thumbnails and render them - its tab's *Start
    thumbnails*, and the wizard's *Start them now*. This library only: a
    paused library stays paused. A backfill rendering another reaches
    this one in its turn, after the libraries started before it;
    otherwise one starts. When none can, for want of room where the
    databases live, the page the button was pressed on says so."""
    library = library_or_404(conn, folder_id)
    _answer_thumbnails(conn, folder_id, session["user_id"])
    library_folders.release_thumbnails(conn, library)
    activity.changed(request)
    its_tab = f"/admin/libraries?library={folder_id}"
    if start_thumbnail_backfill(config, thumbnail_jobs) not in (THUMBNAILS_STARTED, THUMBNAILS_RUNNING):
        return busy_at(request, back, "thumbnails", default=its_tab)
    return RedirectResponse(back_to_import(back, its_tab), status_code=303)


# --- what the walk skips ---


def _reading_skipped(conn: sqlite3.Connection, folder_id: int) -> tuple[str, int] | None:
    """(when, how many) the library's last reading skipped, or None when
    no reading of it has finished."""
    latest = library_db.latest_import(conn, folder_id)
    if latest is None:
        return None
    discover = next(stage for stage in stages_from_json(latest["stages"]) if stage.key == "discover")
    if discover.status != DONE or discover.finished_at is None:
        return None
    return discover.finished_at, discover.skipped_count


@router.get("/admin/libraries/{folder_id}/watching")
def watching_of_library(
    folder_id: int,
    request: Request,
    at: str = "",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """How a library's watching for changes stands, as its icon
    (webui/library_watching.py), which asks again while a look goes on:
    the tab's, or with `at` its Library settings'."""
    library = library_or_404(conn, folder_id)
    return render(
        request,
        "partials/library_watch_icon.html",
        {"library": library, "watched": library_watching.watched_of(request.app.state, conn, library), "at": at},
    )


@router.get("/admin/libraries/{folder_id}/skipped")
def skipped_in_library(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Everything the walk passes over in one library, grouped by what it
    is, each kind saying why and what to do (import_review.skipped_listing):
    the review names ten, and this the rest, so that an admin can act on
    them. Listed from the share as it is now, so an entry put right on the
    share is gone on the next look."""
    library = library_or_404(conn, folder_id)
    return render(
        request,
        "admin/import_skipped.html",
        {
            "library": library,
            "listing": import_review.skipped_listing(library),
            "reading": _reading_skipped(conn, folder_id),
            "user": session,
        },
    )


@router.get("/admin/libraries/{folder_id}/skipped.txt")
def skipped_in_library_text(
    folder_id: int,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The same list as a text file, one entry a line."""
    library = library_or_404(conn, folder_id)
    listing = import_review.skipped_listing(library)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", library.label).strip("-") or f"library-{library.id}"
    return Response(
        import_review.skipped_text(library, listing, _now_iso()),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="skipped-in-{name}.txt"'},
    )


#: How many changes one page of the list shows. Models' naming rules would
#: rename 2,879 packs in one adding.
CHANGES_SHOWN = 500


@router.get("/admin/libraries/{folder_id}/changes")
def changes_while_adding(
    folder_id: int,
    request: Request,
    page: int = 1,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Every change adding the library made on its share, and why."""
    library = library_or_404(conn, folder_id)
    tallies = library_db.library_change_tallies(conn, folder_id)
    total = sum(tally.count for tally in tallies)
    pages = max(1, -(-total // CHANGES_SHOWN))
    page = min(max(page, 1), pages)
    first = (page - 1) * CHANGES_SHOWN
    return render(
        request,
        "admin/library_changes.html",
        {
            "library": library,
            "changed": after_adding.changed(tallies),
            "step_titles": cleaning.STEP_TITLES,
            "changes": library_db.library_changes(conn, folder_id, limit=CHANGES_SHOWN, offset=first),
            "total": total,
            "first": first + 1,
            "page": page,
            "pages": pages,
            "user": session,
        },
    )


@router.get("/admin/libraries/{folder_id}/changes.txt")
def changes_while_adding_text(
    folder_id: int,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The same list as a text file, one change a line."""
    library = library_or_404(conn, folder_id)
    lines = ["\t".join(("# when", "step", "what was done", "to what", "size in bytes", "before", "after", "why"))]
    for change in library_db.library_changes(conn, folder_id):
        fields = (
            change["changed_at"],
            cleaning.STEP_TITLES.get(change["step"], change["step"]),
            change["action"],
            change["kind"],
            str(change["size_bytes"]) if change["size_bytes"] else "",
            change["path"],
            change["became"] or "",
            change["reason"],
        )
        # A name may hold a tab or a line's end.
        lines.append("\t".join(re.sub(r"[\t\r\n]", " ", field) for field in fields))
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", library.label).strip("-") or f"library-{library.id}"
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="changes-in-{name}.txt"'},
    )


# --- packs gone from the share ---


def _relative(library: library_folders.LibraryFolder, row: sqlite3.Row) -> str:
    """A gone pack's folder inside its library, as the list shows it."""
    folder = Path(row["stl_out_path"])
    return folder.relative_to(library.path).as_posix() if folder.is_relative_to(library.path) else str(folder)


@router.get("/admin/libraries/{folder_id}/statistics")
def statistics_of_library(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """What the library holds, in charts (webui/library_statistics.py).
    Its tab links here once an import of it has finished."""
    library = library_or_404(conn, folder_id)
    counts: SharedCount = request.app.state.statistics_counts
    stats = counts.of(("page", folder_id), lambda: library_statistics(conn, library))
    return render(request, "admin/library_statistics.html", {"library": library, "stats": stats, "user": session})


@router.get("/admin/libraries/{folder_id}/statistics/repeated-files")
def repeated_files_of_library(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The statistics page's last section, which the page asks for once it
    is drawn: it takes as long to count as the rest of the page."""
    library = library_or_404(conn, folder_id)
    counts: SharedCount = request.app.state.statistics_counts
    repeated = counts.of(("repeated files", folder_id), lambda: repeated_files(conn, library))
    return render(request, "partials/repeated_files.html", {"repeated": repeated})


@router.get("/admin/libraries/{folder_id}/gone")
def gone_from_library(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
):
    """The packs a reading found gone from the library's share whose
    folders are still absent (execution/gone_packs.py), by category, each
    with what is attached to it - and the buttons that forget them, all
    or a category's, each opening a pop-up that shows what goes before
    anything does."""
    library = library_or_404(conn, folder_id)
    listing = gone_listing(conn, library)
    gone_job = _Slot.of(import_jobs, tracker).gone_job(library)
    return render(
        request,
        "admin/import_gone.html",
        {
            "library": library,
            "listing": listing,
            "model_size": format_size(listing.model_bytes),
            "folders": {row["id"]: _relative(library, row) for row in listing.packs},
            "sizes": {row["id"]: format_size(row["model_bytes"]) for row in listing.packs},
            "category_sizes": {
                category: format_size(sum(row["model_bytes"] for row in rows)) for category, rows in listing.by_category
            },
            "forgetting": gone_job is not None and gone_job.status == RUNNING,
            "user": session,
        },
    )


@router.get("/admin/libraries/{folder_id}/gone/forget")
def confirm_forget_gone(
    folder_id: int,
    request: Request,
    category: str | None = None,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """What forgetting the gone packs takes out of the database - every
    one listed, or `category`'s - before anything goes: the counts, the
    packs by name, and what refuses it now. The pop-up of the list's
    Forget… buttons (base.html, data-fetch-modal), and without
    JavaScript the same page, whole. Its form carries the packs it
    shows, by id, and nothing else is forgotten."""
    library = library_or_404(conn, folder_id)
    listing = gone_listing(conn, library, category=category)
    summary = library_db.gone_summary(conn, listing.ids)
    template = (
        "partials/gone_forget_confirm.html" if request.headers.get("hx-request") else "admin/gone_forget_confirm.html"
    )
    return render(
        request,
        template,
        {
            "library": library,
            "category": category,
            "listing": listing,
            "summary": summary,
            "model_size": format_size(summary["model_bytes"]),
            "ids": ",".join(str(pack_id) for pack_id in listing.ids),
            "refusal": listing.unavailable or listing.wait or slot_or_library_busy(import_jobs, lock, library),
            "csrf_token": csrf_token_for(request),
            "user": session,
        },
    )


class _GoneProgress:
    """The gone packs' forget's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._rate = ThroughputEstimator()
        self._rate.start()

    def __call__(self, result: GoneForgetResult) -> None:
        estimate = self._rate.estimate(result.packs, result.total)
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.packs,
                so_far=f"{result.models:,} models and {result.files:,} indexed files so far",
                rate_note=None if estimate is None else format_time_left(estimate[1], self._rate.ran_seconds()),
                finishes_at=None if estimate is None else finishes_at(estimate[1]),
            )
        )


def start_gone_job(
    config: Config,
    import_jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    lock: LibraryLock,
    who: str,
    library: library_folders.LibraryFolder,
    pack_ids: list[int],
    category: str | None = None,
) -> str | None:
    """Forget the gone packs `pack_ids` of `library` in the import's slot,
    holding the library's lock: one at a time with imports and a library's
    forget, and no reading walks the library meanwhile. None when it
    started, or the slot its busy notice names.

    A thumbnail backfill rendering now holds the forgotten models in its
    list, as after a library's forget (start_forget_job): it starts again
    from what is still missing, unless the library's thumbnails are held."""

    def forget(cancel) -> str:
        result = forget_gone_packs(
            config,
            library.id,
            pack_ids,
            category=category,
            who=who,
            cancel=cancel,
            on_progress=_GoneProgress(import_jobs),
        )
        if result.models and library.thumbnails_held_at is None:
            restart_thumbnail_backfill(config, thumbnail_jobs, library.id)
        return result.summary()

    return _start_holding_the_library(
        import_jobs,
        lock,
        action=GONE_ACTION,
        slot="import",
        holder=lib_lock.FORGET_GONE,
        payload=ForLibrary(library.id, library.label),
        target=forget,
    )


@router.post("/admin/libraries/{folder_id}/gone/forget")
def forget_gone_route(
    folder_id: int,
    request: Request,
    ids: str = Form(""),
    category: str | None = Form(None),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Forget the gone packs the pop-up named, by id - one comma-separated
    field, since a deleted category is thousands of packs and a form's
    fields are counted. The Libraries page, at the library's tab, draws the
    job; a slot or a lock that is taken goes to its notice there."""
    library = library_or_404(conn, folder_id)
    pack_ids = [int(part) for part in ids.split(",") if part.strip().isdigit()]
    tab = f"/admin/libraries?library={folder_id}"
    if not pack_ids:
        return RedirectResponse(f"/admin/libraries/{folder_id}/gone", status_code=303)
    busy = start_gone_job(
        config, import_jobs, thumbnail_jobs, lock, session["display_name"], library, pack_ids, category
    )
    if busy is not None:
        return busy_at(request, "", busy, tab)
    return RedirectResponse(tab, status_code=303)


# --- corrupted files ---


class _CheckProgress:
    """The check's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs

    def __call__(self, result: model_checks.Checked) -> None:
        corrupted = f"{result.corrupted:,} corrupted so far" if result.visited else None
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(), total=result.total, completed=result.visited, so_far=corrupted, rate_note=None
            )
        )


def start_checks_job(
    config: Config, import_jobs: PipelineJobRunner, lock: LibraryLock, library: library_folders.LibraryFolder
) -> str | None:
    """Check the models of `library` drawn before files were checked, in
    the import's slot. It holds no lock: it writes nothing to the share.
    None when it started, or the slot its busy notice names."""

    def run(cancel) -> str:
        result = model_checks.check_drawn_models(
            config, library.id, cancel=cancel, on_progress=_CheckProgress(import_jobs)
        )
        return result.summary()

    return _start_holding_the_library(
        import_jobs,
        lock,
        action=CHECK_ACTION,
        slot="import",
        holder=None,
        payload=ForLibrary(library.id, library.label),
        target=run,
    )


@router.post("/admin/libraries/{folder_id}/corrupted/check")
def check_models(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Read each of the library's models drawn before files were checked,
    for whether it is corrupted: a one-off check job. The Libraries page,
    at the library's tab, draws the job."""
    library = library_or_404(conn, folder_id)
    tab = f"/admin/libraries?library={folder_id}"
    busy = start_checks_job(config, import_jobs, lock, library)
    if busy is not None:
        return busy_at(request, "", busy, tab)
    return RedirectResponse(tab, status_code=303)


# --- what a running rename locks ---

#: Why a naming rule, a typed name or Skip is not saved now.
NAMES_RENAMING = "The packs are being renamed: no rule or name can change until the renaming has finished."


def _names_renaming(lock: LibraryLock, library: library_folders.LibraryFolder) -> str:
    """Rename running for this library's packs: it renames by the rules and
    the names typed as they were when it started."""
    return own_job_running(lock, lib_lock.RENAME_PACKS, library, NAMES_RENAMING)


# --- forgetting a library ---


@router.get("/admin/libraries/{folder_id}/forget")
def confirm_forget_library(
    folder_id: int,
    request: Request,
    remove: bool = False,
    again: bool = False,
    back: str = "",
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """What forgetting a library takes out of the database, before anything
    goes: the counts, its first categories, and what refuses it now. The
    pop-up of the Libraries page's Forget this library… (base.html,
    data-fetch-modal), and without JavaScript the same page, whole."""
    library = library_folders.folder(conn, folder_id)
    if library is None:
        raise HTTPException(status_code=404, detail="No such library")
    summary = library_db.forget_summary(conn, folder_id)
    template = (
        "partials/library_forget_confirm.html"
        if request.headers.get("hx-request")
        else "admin/library_forget_confirm.html"
    )
    return render(
        request,
        template,
        {
            "library": library,
            "summary": summary,
            "model_size": format_size(summary["model_bytes"]),
            # As many as the pre-check's samples.
            "categories": library_db.largest_categories(conn, folder_id, import_review.SAMPLE_SIZE),
            "refusal": forget_refusal(conn, config, library, again=again)
            or slot_or_library_busy(import_jobs, lock, library),
            # The review's Wrong library: one added on the page goes off
            # the list too.
            "remove": remove and library.origin == library_db.ORIGIN_PAGE and not again,
            # The review's Read it again: forgotten, then read.
            "again": again,
            "back": back_to_import(back, ""),
            "csrf_token": csrf_token_for(request),
            "user": session,
        },
    )


class _ForgetProgress:
    """The forget's progress, in the import slot's panel shape: packs
    forgotten of the packs there were, and the time left."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._rate = ThroughputEstimator()
        self._rate.start()

    def __call__(self, result: ForgetResult) -> None:
        estimate = self._rate.estimate(result.packs, result.total)
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.packs,
                so_far=f"{result.models:,} models and {result.files:,} indexed files so far",
                rate_note=None if estimate is None else format_time_left(estimate[1], self._rate.ran_seconds()),
                finishes_at=None if estimate is None else finishes_at(estimate[1]),
            )
        )


def start_forget_job(
    config: Config,
    import_jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    lock: LibraryLock,
    user_id: int | None,
    library: library_folders.LibraryFolder,
    remove: bool = False,
    *,
    again: bool = False,
    tracker: ImportTracker | None = None,
    busy_slots: tuple[PipelineJobRunner, ...] = (),
) -> str | None:
    """Forget `library` in the import's slot, holding its lock - and with
    `remove`, take a library added on the page off the list once it is
    forgotten. None when it started, or the slot its busy notice names.

    With `again`, a first reading in review is forgotten to be read again
    (the review's Refresh: the share may have been cleaned up while its
    reading waited for review). Once the rows are gone the import starts
    in the same slot (PipelineJobRunner.start's `then`), a first reading
    again - unless one of `busy_slots` (a pre-check or a run) has started
    meanwhile, which an import must not run beside: then the library waits
    at Read it.

    A thumbnail backfill rendering now renders from a list asked for
    before, which holds the forgotten models: their renders would be
    thrown away, for a week at a library of 1.2 million files. So once the
    rows are gone a running pass starts again from what is still missing -
    unless the library's thumbnails were held, and the list never had
    them."""

    def forget(cancel) -> str:
        result = forget_library(
            config,
            library.id,
            user_id=user_id,
            cancel=cancel,
            on_progress=_ForgetProgress(import_jobs),
            remove=remove,
            again=again,
        )
        if result.models and library.thumbnails_held_at is None:
            restart_thumbnail_backfill(config, thumbnail_jobs, library.id)
        return result.summary()

    def read_again() -> None:
        if any(runner.current is not None and runner.current.status == RUNNING for runner in busy_slots):
            logger.warning("%s was not read again: a pre-check or a run started meanwhile", library.label)
            return
        busy = start_import_job(config, import_jobs, thumbnail_jobs, tracker, lock, user_id, library)
        if busy is not None:
            logger.warning("%s was not read again: the %s is busy", library.label, busy)

    return _start_holding_the_library(
        import_jobs,
        lock,
        action=FORGET_ACTION,
        slot="import",
        holder=lib_lock.FORGET,
        payload=Forgetting(library.id, library.label, again=again),
        target=forget,
        then=read_again if again and tracker is not None else None,
    )


@router.post("/admin/libraries/{folder_id}/forget")
def forget_library_route(
    folder_id: int,
    request: Request,
    remove: bool = Form(False),
    again: bool = Form(False),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Forget a library: every row it holds out of the database, nothing
    off its share. A refusal goes back to the page that says it; a slot
    or a lock that is taken, to the Libraries page's notice."""
    library = library_folders.folder(conn, folder_id)
    if library is None:
        raise HTTPException(status_code=404, detail="No such library")
    if forget_refusal(conn, config, library, again=again) is not None:
        query = "?again=1" if again else "?remove=1" if remove else ""
        return RedirectResponse(f"/admin/libraries/{folder_id}/forget{query}", status_code=303)
    busy = start_forget_job(
        config,
        import_jobs,
        thumbnail_jobs,
        lock,
        session["user_id"],
        library,
        remove=remove and not again,
        again=again,
        tracker=tracker,
        busy_slots=(jobs,),
    )
    if busy is not None:
        return busy_at(request, back, busy, f"/admin/libraries?library={folder_id}")
    return RedirectResponse(back_to_import(back, f"/admin/libraries?library={folder_id}"), status_code=303)


# --- the wizard ---


def _wizard_context(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    import_jobs: PipelineJobRunner,
    thumbnail_jobs: PipelineJobRunner,
    tracker: ImportTracker,
    library: library_folders.LibraryFolder,
) -> dict:
    """One library's wizard: its section of the Libraries page, and the step
    it has reached - with, at the pack names, what its switches come to."""
    slot = _Slot.of(import_jobs, tracker)
    view = _library_context(
        conn,
        library,
        slot.importing,
        tracker,
        thumbnail_jobs.current,
        forget_job=slot.forget_job(library),
        gone_job=slot.gone_job(library),
        rename_job=slot.rename_job(library),
        checks_job=slot.checks_job(library),
        counts=request.app.state.library_counts,
        slot_running=slot.running,
        reads_prints=holds_prints(config, library.path),
    )
    back = f"/admin/libraries/add/{library.id}"
    step = view["wizard_step"]
    return {
        **(_names_card(conn, config, library, slot, back=back, in_wizard=True) if step == NAMES else {}),
        # Past the step: how many packs it renamed (its word), and the
        # renaming's result while the slot still holds it.
        "renamed_packs": library_db.renamed_pack_count(conn, library.id) if step and step > NAMES else 0,
        "view": view,
        "library": library,
        "step": view["wizard_step"],
        "steps": WIZARD_STEPS,
        "wizard": WIZARD,
        "import_job": slot.job,
        "running": slot.running,
        "waiting_for": slot.waiting_for(conn),
        # Every button the wizard shares with the Libraries page comes back
        # here (back_to_import).
        "back": back,
        "polling": slot.running or view["thumbnails_reached"],
        "csrf_token": csrf_token_for(request),
        "user": session,
    }


@dataclass(frozen=True)
class Checked:
    """The folder typed on *Add a library*, looked at: what it holds, or
    why it cannot be a library."""

    typed: str
    error: str = ""
    found: folder_check.FolderCheck | None = None


def check_folder(conn: sqlite3.Connection, config: Config, typed: str) -> Checked:
    listed = library_folders.never_read_at(conn, typed)
    try:
        path = library_folders.checked_path(conn, config, typed, keep=(listed.id,) if listed is not None else ())
        return Checked(str(path), found=folder_check.check(path))
    except library_folders.LibraryRefused as exc:
        return Checked(typed, error=str(exc))
    except OSError as exc:
        return Checked(typed, error=f"{typed} cannot be listed: {exc.strerror or exc}.")


def _can_monitor(path: str) -> str:
    """Whether a library at `path` can be monitored: "yes", "elsewhere" for
    one on another computer's share, or "" where nothing is."""
    if not library_looks.looks_here():
        return ""
    return "elsewhere" if share_address.on_another_computer(path) else "yes"


def found_context(
    conn: sqlite3.Connection, config: Config, checked: Checked | None, chosen: new_libraries.Choices
) -> dict:
    """What the check found, and what adding the folder would do as
    `chosen` (partials/library_found.html)."""
    found = checked.found if checked is not None else None
    back = library_folders.folder_at(conn, checked.typed) if found is not None else None
    # One set aside comes back with its packs, and is not read from the
    # start.
    returning = back is not None and back.set_aside_at is not None
    return {
        "checked": checked,
        "found": found,
        "returning": returning,
        "takes_downloads": found is not None and library_folders.takes_downloads(conn, config, back),
        "asks": found is not None and found.can_add and bool(found.packs or found.partial) and not returning,
        "chosen": chosen,
        "rules_in_all": len(NameRule),
        "monitoring": _can_monitor(found.path) if found is not None else "",
    }


def _add_page(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    checked: Checked | None,
    *,
    busy_notice: str = "",
) -> Response:
    """Add a library: the folder, what it holds once checked, and the
    ways to add it. A folder refused is said under what was typed, kept."""
    # What Settings has a new library do by itself.
    chosen = new_libraries.choices(conn)
    context = found_context(conn, config, checked, chosen)
    found = context["found"]
    return render(
        request,
        "admin/library_add.html",
        {
            **context,
            "in_wizard": False,
            "above_at": f"/admin/libraries/add?{urlencode({'path': found.above})}" if found is not None else "",
            "wizard_at": new_library_pages.address(checked.typed, new_library_pages.COVERS, chosen) if found else "",
            "busy_notice": busy_notice,
            "csrf_token": csrf_token_for(request),
            "user": session,
        },
    )


def _wizard_folder(conn: sqlite3.Connection, config: Config, path: str) -> dict:
    """What the wizard's steps before the last say of the folder: whether
    its share is read-only, and whether it can be monitored. Its names are
    counted on the last step alone."""
    listed = library_folders.never_read_at(conn, path)
    try:
        at = library_folders.checked_path(conn, config, path, keep=(listed.id,) if listed is not None else ())
        read_only = library_folders.is_read_only(at)
    except library_folders.LibraryRefused as exc:
        return {"read_only": False, "folders": [{"path": path, "refused": str(exc)}], "can_monitor": True}
    except OSError as exc:
        refused = f"{path} cannot be read: {exc.strerror or exc}."
        return {"read_only": False, "folders": [{"path": path, "refused": refused}], "can_monitor": True}
    elsewhere = _can_monitor(str(at)) == "elsewhere"
    return {
        "read_only": read_only,
        "folders": [{"path": str(at), "elsewhere": elsewhere}],
        "can_monitor": not elsewhere,
    }


def _choices_page(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    path: str,
    step: new_library_pages.Step,
    chosen: new_libraries.Choices,
    *,
    checked: Checked | None = None,
    busy_notice: str = "",
) -> Response:
    """One step of *With the wizard…* (webui/new_library_pages.py). The
    last one is the folder and what will happen, and has *Add library*."""
    steps = new_library_pages.steps(monitors=library_looks.looks_here())
    at = steps.index(step)
    carried = new_library_pages.carried(chosen)
    if step is new_library_pages.LIBRARY:
        checked = checked or check_folder(conn, config, path)
        context = found_context(conn, config, checked, chosen)
        if context["found"] is not None:
            context["above_at"] = new_library_pages.address(context["found"].above, step, chosen)
        path = checked.typed
    else:
        context = _wizard_folder(conn, config, path)
    return render(
        request,
        "admin/library_wizard.html",
        {
            **new_library_pages.naming_rules(chosen.rules, on=chosen.rename_packs),
            **new_library_pages.cleanup_steps(chosen.cleanup, chosen.modelless),
            **context,
            "in_wizard": True,
            "address": new_library_pages.WIZARD,
            "path": path,
            "steps": steps,
            "step": step,
            "at": at,
            "chosen": chosen,
            "carried": carried,
            "choices": urlencode(carried),
            "busy_notice": busy_notice,
            "csrf_token": csrf_token_for(request),
            "user": session,
        },
    )


def _choices_sent(fields, start: new_libraries.Choices) -> new_libraries.Choices:
    try:
        return new_library_pages.chosen_in(fields, start)
    except settings.SettingRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


async def fields_posted(request: Request) -> list[tuple[str, str]]:
    return [(name, value) for name, value in (await request.form()).multi_items() if isinstance(value, str)]


@router.get("/admin/libraries/add")
def add_library_page(
    request: Request,
    path: str | None = None,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Add a library, the one way in: the folder, then, with `path`, what
    the check found in it. Only read: a reload checks again."""
    return _add_page(request, session, config, conn, check_folder(conn, config, path) if path is not None else None)


@router.get(new_library_pages.WIZARD)
def add_library_wizard(
    request: Request,
    path: str = "",
    step: str = new_library_pages.COVERS.key,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """*With the wizard…*: the choices for the folder at `path` alone, a
    step at a time. Only read: the address holds every choice, and
    Settings keeps its own."""
    if not path.strip():
        return RedirectResponse("/admin/libraries/add", status_code=303)
    steps = new_library_pages.steps(monitors=library_looks.looks_here())
    shown = next((one for one in steps if one.key == step), None)
    if shown is None:
        raise HTTPException(status_code=404)
    chosen = _choices_sent(request.query_params.multi_items(), new_libraries.choices(conn))
    return _choices_page(request, session, config, conn, path, shown, chosen)


@router.post("/admin/libraries/add/check")
def check_library_folder(path: str = Form(""), choices: str = Form(""), session=Depends(require_admin)):
    """Browse…'s *Use this folder*, which posts as every purpose's does
    (webui/routes_folders.py): back to the page it was pressed on, which
    for the wizard is the one with these `choices`."""
    if choices:
        return RedirectResponse(new_library_pages.address_with_path(choices, path), status_code=303)
    return RedirectResponse(f"/admin/libraries/add?{urlencode({'path': path})}", status_code=303)


def _add_folder(
    conn: sqlite3.Connection,
    config: Config,
    lock: LibraryLock,
    path: str,
    user_id: int | None,
    chosen: new_libraries.Choices,
) -> tuple[library_folders.LibraryFolder | None, str]:
    """The library at `path`, added now or listed already and never read,
    or why not. Its naming rules and its monitoring start as `chosen`
    (new_libraries.give).

    The lock is held over this library alone, so that one is added while
    another is read; a library not listed yet has no id, and 0 is none's.
    What holds the whole collection, a run, still refuses it."""
    listed = library_folders.folder_at(conn, path.strip())
    with lock.held_by(lib_lock.LIBRARY_CHANGE, listed.id if listed is not None else 0) as blocked_by:
        if blocked_by is not None:
            return None, lib_lock.busy_message(blocked_by)
        library = library_folders.never_read_at(conn, path)
        if library is None:
            try:
                library = library_folders.add(conn, config, path, user_id=user_id)
            except library_folders.LibraryRefused as exc:
                return None, str(exc)
        new_libraries.give(conn, library, chosen)
        return library, ""


@router.post("/admin/libraries/add")
def import_wizard_add(
    request: Request,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """*Step by step…*: the path, checked on the spot and added
    (library_folders.add), and on to the library's own page, at reading."""
    library, error = _add_folder(conn, config, lock, path, session["user_id"], new_libraries.choices(conn))
    if library is None:
        return _add_page(request, session, config, conn, Checked(path, error=error))
    # Read by hand from here on.
    library_db.leave_line(conn, library.id)
    return RedirectResponse(f"/admin/libraries/add/{library.id}", status_code=303)


def add_in_one(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    jobs: PipelineJobRunner,
    lock: LibraryLock,
    path: str,
    chosen: new_libraries.Choices,
) -> library_folders.LibraryFolder | tuple[Checked, str]:
    """*Add library*, on whichever page it is: the folder checked once
    more, added, and read to the end without a stop as `chosen`. While
    something else goes on it waits in the line and starts by itself. The
    library, or what to draw the page again with: the folder as checked,
    and what holds every library, a run."""
    checked = check_folder(conn, config, path)
    if jobs.current is not None and jobs.current.status == RUNNING and (None in [held for _, held in lock.holders()]):
        return checked, _busy_notice(request.app.state, "pipeline", {"pipeline": jobs}, lock)
    if checked.found is None or not checked.found.can_add:
        return checked, ""
    library, error = _add_folder(conn, config, lock, path, session["user_id"], chosen)
    if library is None:
        return Checked(path, error=error), ""
    library_db.join_line(
        conn, library.id, session["user_id"],
        draw_thumbnails=chosen.draw_thumbnails, rename_packs=chosen.rename_packs, cleanup_steps=chosen.cleanup,
        packs_checked=checked.found.packs,
    )
    request.app.state.library_line.pressed(library.id)
    activity.changed(request)
    return library


@router.post("/admin/libraries/add/all")
def add_library_in_one(
    request: Request,
    path: str = Form(""),
    fields: list[tuple[str, str]] = Depends(fields_posted),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """*Add library* (add_in_one). It does what Settings has new libraries
    do, or, from the wizard's last step, what was chosen there."""
    chosen = _choices_sent(fields, new_libraries.choices(conn))
    added = add_in_one(request, session, config, conn, jobs, lock, path, chosen)
    if isinstance(added, library_folders.LibraryFolder):
        return RedirectResponse(f"/admin/libraries?library={added.id}", status_code=303)
    checked, notice = added
    if new_library_pages.any_chosen(fields):
        step = new_library_pages.LIBRARY
        return _choices_page(
            request, session, config, conn, path, step, chosen, checked=checked, busy_notice=notice
        )
    return _add_page(request, session, config, conn, checked, busy_notice=notice)


@router.post("/admin/libraries/{folder_id}/line/leave")
def leave_the_line(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """*Remove from the line*: the library stays on the list, not added."""
    library_or_404(conn, folder_id)
    library_db.leave_line(conn, folder_id)
    activity.changed(request)
    return RedirectResponse(back_to_import(back, f"/admin/libraries?library={folder_id}"), status_code=303)


@router.post("/admin/libraries/{folder_id}/resume")
def resume_adding(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The warning's *Resume*: the adding that stopped goes on from its
    stage, now or once its turn in the line comes. Pressed twice, or on a
    page drawn before the adding went on, it changes nothing."""
    library_or_404(conn, folder_id)
    if any(one["folder_id"] == folder_id for one in library_db.addings_left_at(conn, FAILED)):
        library_db.join_line(conn, folder_id, session["user_id"])
        request.app.state.library_line.pressed(folder_id)
        request.app.state.warning_watch.look_at_the_addings()
        activity.changed(request)
    if request.headers.get("hx-request"):
        return activity_bar(request, session)
    return RedirectResponse(f"/admin/libraries?library={folder_id}", status_code=303)


@router.post("/admin/libraries/{folder_id}/ready/dismiss")
def dismiss_ready(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """*“Models” is ready*, dismissed for every admin, on the library's tab
    or in the task list."""
    library_or_404(conn, folder_id)
    library_db.dismiss_library_ready(conn, folder_id)
    activity.changed(request)
    return RedirectResponse(back_to_import(back, f"/admin/libraries?library={folder_id}"), status_code=303)


@router.get("/admin/libraries/add/{folder_id}")
def import_wizard(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    """A library's wizard, at the step it has reached. A library not
    coming in by a first reading has no wizard: its section of the
    Libraries page is where it is."""
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    busy = said.get("busy", "")
    library = library_or_404(conn, folder_id)
    context = _wizard_context(request, session, config, conn, import_jobs, thumbnail_jobs, tracker, library)
    if context["step"] is None:
        return RedirectResponse(f"/admin/libraries?library={folder_id}", status_code=303)
    context["busy_notice"] = _busy_notice(
        request.app.state,
        busy,
        {"import": import_jobs, "pipeline": jobs, "thumbnails": thumbnail_jobs},
        lock,
    )
    return render(request, "admin/import_wizard.html", context)


@router.get("/admin/libraries/add/{folder_id}/status")
def import_wizard_status(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
):
    """The wizard's steps, polled every 3s while its import's slot is
    busy or its thumbnails render."""
    library = library_or_404(conn, folder_id)
    context = _wizard_context(request, session, config, conn, import_jobs, thumbnail_jobs, tracker, library)
    return render(request, "partials/import_wizard_steps.html", context)


# --- the pack names ---


def _names_back(back: str, folder_id: int) -> str:
    """Where a switch or Skip returns to: the library's wizard or its
    Pack names page, matched whole, or that page."""
    page = f"/admin/libraries/{folder_id}/names"
    return back if back in (f"/admin/libraries/add/{folder_id}", page) else page


def _names_card(
    conn: sqlite3.Connection,
    config: Config,
    library: library_folders.LibraryFolder,
    slot: _Slot,
    *,
    back: str,
    in_wizard: bool,
) -> dict:
    """The Pack names card's part of a page: the switches, each rule's own
    count with a few of its renames, and what the switched-on rules come
    to - or, while its packs are being renamed, that job's bar. A library
    that cannot be written is said so, and nothing is worked out for it:
    on the wizard it can only be skipped.

    Rename waits, saying why, while the import's slot holds another job.
    It is not refused while the library's thumbnails render: the backfill
    renders a renamed pack's models at its new folder."""
    job = slot.rename_job(library)
    renaming_now = job is not None and job.status == RUNNING
    refusal = library_folders.refusal(conn, library, "renamed").sentence
    names = (
        None
        if refusal is not None or renaming_now
        else pack_renames.library_names(conn, library, load_with_override(config.config_path))
    )
    return {
        "names": names,
        "names_refusal": refusal,
        "rule_labels": pack_renames.RULE_LABELS,
        "rule_help": {rule: shown.help for rule, shown in pack_renames.RULES_SHOWN.items()},
        "names_back": back,
        "names_in_wizard": in_wizard,
        "names_job": job,
        "names_renaming": renaming_now,
        "names_result": job.payload.result if job is not None and isinstance(job.payload, Renaming) else None,
        "names_waiting": slot.waiting_for(conn) if slot.running and not renaming_now else None,
    }


def _names_answerable(conn: sqlite3.Connection, folder_id: int) -> sqlite3.Row | None:
    """The import whose Pack names step is open: the library's first
    reading, finished and not yet answered. None otherwise."""
    latest = library_db.latest_import(conn, folder_id)
    if (
        latest is not None
        and latest["review_wanted"]
        and latest["status"] == "finished"
        and latest["names_answered_at"] is None
    ):
        return latest
    return None


def _names_page_context(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    import_jobs: PipelineJobRunner,
    tracker: ImportTracker,
    library: library_folders.LibraryFolder,
) -> dict:
    slot = _Slot.of(import_jobs, tracker)
    page = f"/admin/libraries/{library.id}/names"
    return {
        **_names_card(conn, config, library, slot, back=page, in_wizard=False),
        "library": library,
        # Polled while its packs are being renamed, for the bar.
        "names_polling": slot.running and slot.renamed_id == library.id,
        "csrf_token": csrf_token_for(request),
        "user": session,
    }


@router.get("/admin/libraries/{folder_id}/names")
def pack_names_page(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    """A library's pack names on a page of its own, for any imported
    library at any time: a library already in, or a creator-tag list
    grown since, needs it as much as an import does. The wizard's card,
    without Skip."""
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    busy = said.get("busy", "")
    library = library_or_404(conn, folder_id)
    context = _names_page_context(request, session, config, conn, import_jobs, tracker, library)
    context["busy_notice"] = _busy_notice(
        request.app.state,
        busy,
        {"import": import_jobs, "pipeline": jobs, "thumbnails": thumbnail_jobs},
        lock,
    )
    return render(request, "admin/import_names.html", context)


@router.get("/admin/libraries/{folder_id}/names/card")
def pack_names_card(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
):
    """The Pack names page's card, polled every 3s while the library's
    packs are being renamed."""
    library = library_or_404(conn, folder_id)
    context = _names_page_context(request, session, config, conn, import_jobs, tracker, library)
    return render(request, "partials/pack_names.html", context)


@router.post("/admin/libraries/{folder_id}/names/rule")
def switch_name_rule(
    folder_id: int,
    request: Request,
    rule: str = Form(...),
    value: str = Form(""),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    tracker: ImportTracker = Depends(get_import_tracker),
    lock: LibraryLock = Depends(get_library_lock),
):
    """One switch, saved as it is pressed, with no confirm button:
    `rule` on when its box is ticked - the box's "on" comes after the
    hidden "off" and wins, as on the Settings page. The card comes back
    redrawn for htmx; without JavaScript, the page it was on. Not while
    the packs are being renamed: the card draws that job's bar then, and
    a switch pressed on one drawn before says *Not saved.*"""
    library = library_or_404(conn, folder_id)
    try:
        switched = NameRule(rule)
    except ValueError:
        raise HTTPException(status_code=400, detail="No such rule") from None
    refused = _names_renaming(lock, library)
    if not refused:
        pack_renames.switch_rule(conn, library, switched, value == "on")
    here = _names_back(back, folder_id)
    if not request.headers.get("hx-request"):
        return RedirectResponse(here, status_code=303)
    library = library_or_404(conn, folder_id)
    slot = _Slot.of(import_jobs, tracker)
    context = {
        **_names_card(conn, config, library, slot, back=here, in_wizard=here.startswith("/admin/libraries/add/")),
        "library": library,
        "names_refused": refused,
        "csrf_token": csrf_token_for(request),
        "user": session,
    }
    return render(request, "partials/pack_names.html", context)


@router.post("/admin/libraries/{folder_id}/names/skip")
def skip_pack_names(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Skip: every pack keeps its name, and the wizard goes on to the
    thumbnails. Answers only the step that is open; pressed again, or for
    a library not at it, it changes nothing. Not while the packs are
    being renamed, when every pack keeping its name is not so: the import
    slot's notice says what runs."""
    library = library_or_404(conn, folder_id)
    if _names_renaming(lock, library):
        return busy_at(request, back, "import", f"/admin/libraries?library={folder_id}")
    latest = _names_answerable(conn, folder_id)
    if latest is not None:
        library_db.answer_import_names(conn, latest["id"], session["user_id"])
    return RedirectResponse(back_to_import(back, f"/admin/libraries?library={folder_id}"), status_code=303)


@router.get("/admin/libraries/{folder_id}/names/list")
def pack_names_list(
    folder_id: int,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Every rename the switches make, by category, and every pack that
    keeps its name and why: the page the step's count opens in a new tab (of
    the text file it replaces: "make it a human-readable html file which
    opens in a new tab"). What each rename takes out of a name and puts in
    is marked. Each New name is a box an admin types a name of their own
    into, saved as it is left (choose_pack_name); typing the name a pack has
    keeps it out of the renaming. Filtering the list is still to come."""
    library = library_or_404(conn, folder_id)
    names = pack_renames.library_names(conn, library, load_with_override(config.config_path))
    context = {
        "library": library,
        "listing": pack_renames.names_list(names),
        "rule_labels": pack_renames.RULE_LABELS,
        "refusal": library_folders.refusal(conn, library, "renamed").sentence,
        # Each New name box drawn disabled while the packs are renamed.
        "names_locked": _names_renaming(lock, library),
        "worked_out": _now_iso(),
        "csrf_token": csrf_token_for(request),
        "user": session,
    }
    return render(request, "admin/pack_names_list.html", context)


@router.post("/admin/libraries/{folder_id}/names/packs/{pack_id}")
def choose_pack_name(
    folder_id: int,
    pack_id: int,
    request: Request,
    new_name: str = Form(""),
    reset: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """A name typed over the proposed one on the list of pack renames,
    saved as the box is left, as the pre-check's Pack name is. Nothing
    moves: the renaming renames it.

    A name that is no folder name is refused and nothing is stored, the
    typed text kept in the box to be put right. A name that is taken is
    stored, and its box comes back light orange: that pack keeps its name
    unless another is typed. An empty box, or ↺, leaves the pack to the
    rules again; the rules' own name, typed where nothing was chosen, is
    no choice.

    The box comes back, and with it every row whose box changed - a name
    taken by the one typed, or freed by it - and the counts. Not while the
    packs are being renamed: the box comes back as it was saved, saying
    why."""
    library = library_or_404(conn, folder_id)
    renaming = _names_renaming(lock, library)
    marketing_db = load_with_override(config.config_path)
    before_names = pack_renames.library_names(conn, library, marketing_db)
    pack = next((p for p in pack_renames.pack_folders(conn, folder_id) if p.pack_id == pack_id), None)
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack in this library")
    before = pack_renames.names_list(before_names)
    typed = new_name.strip()
    error = None
    if renaming:
        pass  # nothing stored: the box comes back as it was saved
    elif reset or not typed:
        library_db.choose_pack_name(conn, pack_id, None)
    else:
        try:
            name = refuse_bad_component(typed, what="pack name")
        except MoveRefused as refused:
            error = str(refused)
        else:
            if pack.chosen is not None or name != pack_renames.proposed_name(before_names, pack, marketing_db):
                library_db.choose_pack_name(conn, pack_id, name)
    if not request.headers.get("hx-request"):
        return RedirectResponse(f"/admin/libraries/{folder_id}/names/list", status_code=303)
    after = pack_renames.names_list(pack_renames.library_names(conn, library, marketing_db))
    row = after.row(pack_id) or pack_renames.unlisted_row(pack)
    changed = [
        other
        for _, rows in after.by_category
        for other in rows
        if other.pack_id != pack_id and other != before.row(other.pack_id)
    ]
    context = {
        "library": library,
        "listing": after,
        "row": row,
        "error": error[:1].upper() + error[1:] + "." if error else None,
        "attempted": typed,
        "refused": renaming,
        "names_locked": renaming,
        "changed": changed,
        "rule_labels": pack_renames.RULE_LABELS,
        "csrf_token": csrf_token_for(request),
        "user": session,
    }
    return render(request, "partials/names_list_saved.html", context)


class _RenameProgress:
    """The renaming's progress, in the import slot's panel shape: packs
    tried of the packs to rename, and the time left."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._rate = ThroughputEstimator()
        self._rate.start()

    def __call__(self, result: RenameResult) -> None:
        estimate = self._rate.estimate(result.done, result.total)
        failed = f", {len(result.failed):,} could not be" if result.failed else ""
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.done,
                so_far=f"{result.renamed:,} renamed{failed}",
                rate_note=None if estimate is None else format_time_left(estimate[1], self._rate.ran_seconds()),
                finishes_at=None if estimate is None else finishes_at(estimate[1]),
            )
        )


def start_rename_job(
    config: Config,
    import_jobs: PipelineJobRunner,
    lock: LibraryLock,
    user_id: int | None,
    library: library_folders.LibraryFolder,
) -> str | None:
    """Rename `library`'s packs by its switches in the import's slot,
    holding its lock (execution/rename_packs.py). None when it started, or
    the slot its busy notice names."""

    def rename(cancel) -> str:
        result = rename_packs(
            config,
            library.id,
            user_id=user_id,
            cancel=cancel,
            on_progress=_RenameProgress(import_jobs),
        )
        import_jobs.attach_payload(Renaming(library.id, library.label, result=result))
        return result.summary()

    return _start_holding_the_library(
        import_jobs,
        lock,
        action=RENAME_ACTION,
        slot="import",
        holder=lib_lock.RENAME_PACKS,
        payload=Renaming(library.id, library.label),
        target=rename,
    )


@router.post("/admin/libraries/{folder_id}/names/rename")
def rename_library_packs(
    folder_id: int,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Rename N packs: the switched-on rules applied to the library's pack
    folders, as the card says, in a job. Back to the page it was pressed on,
    which draws its bar; a refusal there is the card's own sentence, and a
    taken slot or lock its busy notice."""
    library = library_or_404(conn, folder_id)
    here = back_to_import(back, f"/admin/libraries/{folder_id}/names")
    if rename_refusal(conn, library):
        return RedirectResponse(here, status_code=303)
    busy = start_rename_job(config, import_jobs, lock, session["user_id"], library)
    if busy is not None:
        return busy_at(request, back, busy, here)
    return RedirectResponse(here, status_code=303)
