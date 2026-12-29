"""What every clean-up step and its jobs do, written once (architecture review candidate
1).

A step is a declaration in webui/cleanup.py (its jobs, their words, the
lock its action holds) and a module of its own under
webui/cleanup_steps/: what its body draws from its record, and what its
look and its action run. Everything else a step does is here, and the
four routes in webui/routes_cleanup.py serve every step through it:

- **drawn**: the context a step's body is drawn with - where it stands (cleanup.state_of),
  its own look or action running or just ended, whether its look starts by itself, where
  its forms return, the wizard's bar, and why its action cannot be pressed now: the library
  not there or its share read-only, in the sentence its action says when pressed
  (library_folders.refusal, in the step's word), or the import's slot or the library taken.
- **start**: a step's look or action in the import's slot, for its library from the press
  (webui/job_payloads.py: the step declares nothing to be drawn under). An action holds the
  step's library lock, taken in the request before the job starts, and records as it ends -
  in a `finally`, run to its end or not - that it ran (`cleanup.acted`): every later step's
  look is older than it.
- **back_to_step**: where a look or an action returns, its notice there
  when the slot or the library was taken.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution.library_import import RUNNING
from omnichest3d.webui import cleanup
from omnichest3d.webui.admin_common import _start_holding_the_library, busy_at, slot_or_library_busy
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.auth import csrf_token_for
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner


@dataclass(frozen=True)
class StepRequest:
    """One request to a step: who asked, the app's parts it needs, the
    library, and `back`, where its forms return."""

    request: Request
    session: dict
    config: Config
    conn: sqlite3.Connection
    import_jobs: PipelineJobRunner
    lock: LibraryLock
    library: library_folders.LibraryFolder
    back: str = ""

    @property
    def who(self) -> str:
        return self.session["display_name"]


@dataclass(frozen=True)
class Found:
    """What a step's own module read for its body: its record's look, the
    line saying what that look found to do (None for nothing), a note for
    a step not looked at, and what its body draws besides the frame."""

    looked_at: str | None
    to_do: str | None
    drawn: dict = field(default_factory=dict)
    note: str | None = None


@dataclass(frozen=True)
class Job:
    """A step's look or action, as its own module hands it over: its work,
    run in the import slot's worker after the request has ended - so it
    may not reach the request or its connection. The frame starts it for
    the step's library (`start`)."""

    work: Callable[[threading.Event], object]


@dataclass(frozen=True)
class StepPage:
    """A step's own module, as the frame and the routes use it."""

    step: cleanup.Step
    #: Its body (`partials/…_body.html`), drawn in Clean up this library:
    #: a step has no page of its own.
    body: str
    context: Callable[[StepRequest, library_folders.FolderState], Found]
    look: Callable[[StepRequest], Job]
    #: Its action, a job held to the fingerprint the step was drawn with;
    #: or, for the Windows names step, made in the request (seconds at one
    #: library's 45 names) from what the page showed, its result drawn as
    #: `result`.
    act: Callable[[StepRequest, str], Job] | None = None
    act_in_request: Callable[[StepRequest, str], object] | None = None
    #: Where its action is posted, after its address (Step.page):
    #: `/remove`, or "" for the address itself; or `act_address`, `{id}`
    #: the library's, for one posted elsewhere (the pairs'
    #: `/duplicates/remove-pairs`).
    act_path: str = "/remove"
    act_address: str | None = None
    #: The routes of its options, saved as they are switched (Junk's
    #: kinds, Duplicates' left-out boxes), or None.
    options: APIRouter | None = None
    #: For a step whose old address read `?show=&page=` (the pairs'
    #: tabs): (library, show, page) -> where that address leads now, its
    #: place in Clean up this library with the tab and the page of pairs.
    place: Callable[[int, str | None, int], str] | None = None

    def __post_init__(self) -> None:
        if (self.act is None) == (self.act_in_request is None):
            raise ValueError(f"step {self.step.key}: an action is a job or made in the request, one of the two")

    def act_url(self) -> str:
        """Its action's address, `{id}` the library's."""
        return self.act_address or f"{self.step.page}{self.act_path}"


def step_frame(
    conn: sqlite3.Connection,
    import_jobs: PipelineJobRunner,
    lock: LibraryLock,
    library: library_folders.LibraryFolder,
    key: str,
    *,
    looked_at: str | None,
    to_do: str | None,
    back: str = "",
    note: str | None = None,
    unavailable: str = "",
    job: JobState | None,
) -> dict:
    """What every clean-up step draws (webui/cleanup.py, _cleanup.html): where it stands, its own
    look or action running or just ended, whether its look starts by itself, where its forms return
    - its place in Clean up this library, or the library's tab for a look started from its row - and
    in the wizard, its bar. `unavailable` is why the library cannot be read - the sentence that says
    it is not there - "" when it can. `job` is the import slot's job as it was before the step's
    context was read (drawn)."""
    defined = cleanup.STEP[key]
    own = job if defined.owns(job) and job.folder_id == library.id else None
    step = cleanup.state_of(
        defined,
        folder_id=library.id,
        looked_at=looked_at,
        to_do=to_do,
        marks=library_db.cleanup_marks(conn, library.id),
        job=job,
        note=note,
    )
    busy = slot_or_library_busy(import_jobs, lock, library)
    look_refusal = unavailable or busy or ""
    running = own is not None and own.status == RUNNING
    due = (
        step.look_due
        and defined.looks_by_itself
        and not cleanup.own_job_ended_short(defined, library.id, job)
        and not unavailable
    )
    back = cleanup.back_of(back, library.id, key)
    page = cleanup.page_of(defined, library.id)
    return {
        "step": step,
        "step_id": key.replace("_", "-"),
        "own_job": own,
        "running": running,
        "auto_look": due and not look_refusal,
        # Asked for again every 3 seconds while its own job runs, and while
        # its look waits for the slot - so it starts when the slot is free.
        "polling": running or (due and bool(busy)),
        "look_refusal": look_refusal,
        "back": back,
        "body_url": f"{page}/body?back={cleanup.quoted(back)}",
        "wizard_bar": cleanup.bar_of(step, library.id, running) if cleanup.in_wizard(back, library.id) else None,
    }


def drawn(
    page: StepPage,
    sr: StepRequest,
    *,
    refusal: str = "",
    refused: library_folders.Refusal | None = None,
    **extra,
) -> dict:
    """The context `page`'s body is drawn with: its own
    module's, in the frame every step has. `refusal` comes before the
    frame's own (an action made in the request refused by the lock), and
    `extra` after the module's (its result).

    The library is asked whether it may be written, in the step's word
    (library_folders.refusal): what its share was found to be is the
    step's context's, and a library that cannot be written is said in the
    sentence the step's action says when pressed, its look's button hidden
    as well when it is not there. `refused` is what the request already
    found, said here in this step's word, so a request that asked asks no
    more. A step's library is never set aside (library_or_404), so it is
    always asked.

    The import slot's job is read first, before anything it changes: a job
    that ends while the step's lists are read is drawn as still running,
    and the next poll draws its result beside the lists as it left them.
    Read after, a removal ending in between was drawn ended beside the
    list of what it had just removed, its button with it. A JobState is
    replaced, never changed, so this one stays as it was read."""
    job = sr.import_jobs.current
    if refused is None:
        refused = library_folders.refusal(sr.conn, sr.library, page.step.doing)
    else:
        refused = replace(refused, doing=page.step.doing)
    found = page.context(sr, refused.found)
    unavailable = refused.sentence if refused.found.unavailable else ""
    frame = step_frame(
        sr.conn,
        sr.import_jobs,
        sr.lock,
        sr.library,
        page.step.key,
        looked_at=found.looked_at,
        to_do=found.to_do,
        back=sr.back,
        note=found.note,
        unavailable=unavailable,
        job=job,
    )
    return {
        **frame,
        "library": sr.library,
        **found.drawn,
        **extra,
        "refusal": refusal or refused.sentence or slot_or_library_busy(sr.import_jobs, sr.lock, sr.library) or "",
        "csrf_token": csrf_token_for(sr.request),
        "user": sr.session,
    }


def start(sr: StepRequest, step: cleanup.Step, job: Job, *, acting: bool) -> str | None:
    """`job`, `step`'s look or (`acting`) its action, in the import's slot.
    None when it started, or the slot its busy notice names: the slot taken, or the
    library held by another holder when it is an action."""
    jobs, config, library = sr.import_jobs, sr.config, sr.library

    def run(cancel: threading.Event) -> str:
        if acting:
            finished = False
            try:
                result = job.work(cancel)
                finished = result.finished
            finally:
                cleanup.acted(config.database_path, library.id, step.key, finished=finished)
        else:
            result = job.work(cancel)
        return result.summary()

    return _start_holding_the_library(
        jobs,
        sr.lock,
        action=step.acts[0] if acting else step.look,
        slot="import",
        holder=step.holder if acting else None,
        payload=ForLibrary(library.id, library.label),
        target=run,
    )


def back_to_step(
    request: Request, back: str, library: library_folders.LibraryFolder, key: str, busy: str | None
) -> RedirectResponse:
    """A step's look or action started, or refused because the slot or the
    library is taken: back to where it was pressed (cleanup.back_of), its
    notice there."""
    target = cleanup.back_of(back, library.id, key)
    if busy is not None:
        return busy_at(request, "", busy, target)
    return RedirectResponse(target, status_code=303)
