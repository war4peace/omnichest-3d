"""In-process background execution for admin-triggered pipeline actions
(architecture.md, "Jobs" - decided: precheck/run/tidy-up as background
tasks, not inline in the request/response cycle). The pipeline code
itself is synchronous (subprocess calls, file I/O), so this uses a
plain daemon thread - the same mechanism already established for
streaming zip downloads (omnichest3d/webui/downloads.py) - rather than
asyncio, which would need every pipeline function rewritten as async
for no real benefit here.

Single-job-at-a-time by design: the pipeline's own RunMeta/
PendingRunError already only tolerates one run in flight, and a
personal-tool admin has no reason to fire overlapping actions - a
global lock keeps the WebUI's own triggering honest about that rather
than silently queuing or racing.

Deliberately kept free of sqlite3/FastAPI so it's unit-testable
standalone.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from omnichest3d.pace import LEAST_ITEMS, RecentPace
from omnichest3d.webui.job_gate import JobGate
from omnichest3d.webui.job_payloads import ForLibrary

logger = logging.getLogger(__name__)


def finishes_at(seconds_left: float) -> str:
    """The moment a job's own estimate says it finishes, in UTC (ISO
    8601): what ProgressSnapshot.finishes_at holds, so a reader works out
    the time left when it reads rather than when the job last counted."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds_left)).isoformat(timespec="seconds")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ProgressSnapshot:
    """Live progress for a running job - rendered by job_status.html as
    a scrolling log + percentage bar (architecture.md, "Jobs" -
    dry-run progress feedback). Deliberately generic (not dry-run-
    specific): any long-running action could report through the same
    shape, though only dry run does today - see routes_admin_jobs.py's
    _LiveDryRunProgress for the dry-run-specific formatting/wiring."""

    log_lines: tuple[str, ...]
    total: int | None = None
    completed: int = 0
    current: str | None = None
    # What the job has found or done up to now, its tally: *12 junk files
    # and 3 empty folders found so far*. Said beside the bar, where
    # `current`, the item in hand, ends the log.
    so_far: str | None = None
    # Throughput and remaining-time estimate, already formatted, or None
    # when there is not enough to say. The thumbnail backfill sets it,
    # and the Libraries page's forget, gone-packs and renaming jobs; the
    # field lives here because any long job could.
    rate_note: str | None = None
    # The thumbnail backfill's estimate twice more: the time left as a
    # sentence for the Libraries page's line, which has no room for the
    # per-model rate - "5 days, 11 hours left based on the last 30
    # minutes of work" (pace.TIME_LEFT_BASIS) - and when that pace
    # finishes, an instant in UTC (ISO 8601) the page shows in the
    # reader's own local time (base.html's localizeTimes).
    time_left: str | None = None
    finishes_at: str | None = None
    # The job works out its own time left, so a reader shows that or none,
    # never a pace of its own: the thumbnails', by the size left of each
    # type, which says none once only models far past their size are left.
    # The progress control counted models.
    own_time_left: bool = False
    # How many lines the job has emitted in total, which is NOT
    # len(log_lines) once the cap has bitten (_LiveProgressLog's 500).
    # Kept because a finished job now shows its log rather than
    # discarding it, and "the last 500 lines" is a claim the panel has
    # to be able to make truthfully - a 10,653-model backfill keeps a
    # twentieth of what it printed, and saying so is the difference
    # between a trimmed log and a log that looks complete.
    log_lines_total: int = 0


#: How long a job counts before its pace says how long the rest takes:
#: a first minute is the pool starting and the first items, and a pace
#: from it would be a guess.
PACE_AFTER_SECONDS = 60.0


@dataclass
class JobState:
    action: str
    status: str  # "running" | "succeeded" | "failed" | "cancelled"
    started_at: str
    finished_at: str | None = None
    summary: str | None = None
    error: str | None = None
    progress: ProgressSnapshot | None = None
    # What the job tells the pages about itself (webui/job_payloads.py):
    # for a job a page started for a library, a ForLibrary - read through
    # `library` and `folder_id` below, never by its attributes' names. Or
    # the structured result behind `summary`, kept so a finished job can
    # still be acted on rather than only read: the pre-check keeps its
    # DryRunReport here, and editing a planned unit's name re-resolves
    # that unit's destination and re-renders from the report, which is
    # the only way the two Planned units tables can re-partition
    # correctly (report/render.py's render_planned_units_html). Typed as
    # `object` deliberately - this module stays free of the report models
    # the same way it stays free of sqlite3 and FastAPI.
    payload: object | None = None
    # The stop signal handed to the worker (omnichest3d/cancellation.py
    # holds the contract). One per JobState, so a cancel can never leak
    # from a job into the next one that takes this slot - `start` builds
    # a fresh state, and dataclasses.replace carries THIS event through
    # every later transition unchanged.
    cancel: threading.Event = field(default_factory=threading.Event)
    #: Where its count stood when it began counting towards its present total -
    #: (monotonic seconds, completed, total) - for its time left at its recent
    #: pace: kept by update_progress, begun again when the total changes (a
    #: run's second phase) or the count goes back, None while there is no total.
    counting: tuple[float, int, int] | None = None
    #: Its pace over the last half hour of that counting
    #: (pace.RecentPace): begun with `counting`, and carried, as `cancel`
    #: is, through every later transition.
    pace: RecentPace | None = field(default=None, compare=False, repr=False)

    def seconds_left(self, now: float | None = None) -> float | None:
        """Its time left at the pace of its last half hour of counting
        towards its total, or None while that would be a guess: under a
        minute of counting, nothing counted yet, or nothing left."""
        progress, counting, pace = self.progress, self.counting, self.pace
        if self.status != "running" or progress is None or counting is None or pace is None or not progress.total:
            return None
        began, counted_from, total = counting
        now = time.monotonic() if now is None else now
        done = progress.completed - counted_from
        if total != progress.total or now - began < PACE_AFTER_SECONDS or done <= 0 or progress.completed >= total:
            return None
        return pace.seconds_left(now, progress.completed, total)

    def paced_seconds(self, now: float | None = None) -> float | None:
        """How long it has counted towards its present total, which its
        time left is taken over (seconds_left); None while it is not."""
        if self.counting is None:
            return None
        return (time.monotonic() if now is None else now) - self.counting[0]

    @property
    def library(self) -> ForLibrary | None:
        """The library this job is for, as its payload says; None for a job
        for no library, or one whose payload says none."""
        return self.payload if isinstance(self.payload, ForLibrary) else None

    @property
    def folder_id(self) -> int | None:
        """The id of the library this job is for (`library`), or None."""
        library = self.library
        return library.folder_id if library is not None else None

    @property
    def cancel_requested(self) -> bool:
        """Whether a stop has been asked for but the job has not reached
        its next check yet - which is what the panel says out loud, since
        a job stops between units and the largest real unit is about two
        minutes long. A property rather than a second field: the Event is
        the one piece of state, and a bool beside it is how the two come
        to disagree."""
        return self.cancel.is_set()


class ThroughputEstimator:
    """How fast a job is completing items, and how long the rest will
    take, from WALL-CLOCK completions.

    From completions, and emphatically not from the per-item durations the same
    job reports. The two differ by the worker count: the thumbnail backfill
    renders four models at once, so each reports ~16 s while one finishes every
    ~4 s. Averaging the reported durations would produce an ETA four times too
    long - the same confusion that made the panel's own numbers look broken,
    arrived at from the other direction.

    Over the last half hour (pace.RecentPace), not since the start. A cumulative
    average converged, and that was the trouble: when the thumbnails drew their
    large models one at a time after the rest, it said 16 minutes left on Models
    with ten hours to go. For the thumbnails it gives the models a second alone:
    their time left is by the size left of each type (execution/drawing_pace.py).
    Half an hour, not the last few completions: items are wildly uneven - 2.03M
    triangles took 3.66 s where 2.49M took 10.71 s - and a rate over a handful
    swings hard enough to be worse than no estimate.

    The clock is injectable so a test can assert exact numbers instead
    of sleeping.
    """

    # Below this, one unlucky first item sets the estimate for the whole
    # run. Better to show nothing for a few seconds.
    MIN_SAMPLES = 3

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._pace: RecentPace | None = None
        self._began: float | None = None

    def start(self) -> None:
        """Called when work begins, NOT at the first completion: the pool
        spawn and the first wave are real time the remaining items will
        also pay, and excluding them makes the early estimate optimistic."""
        self._began = self._clock()
        self._pace = RecentPace(self._began, 0, least=LEAST_ITEMS)

    def ran_seconds(self) -> float | None:
        """How long the work has gone on since start(), for what follows
        its time left (pace.left_words); None before it started."""
        return None if self._began is None else self._clock() - self._began

    def estimate(self, completed: int, total: int) -> tuple[float, float] | None:
        """(seconds per item, seconds remaining), or None while saying
        anything would be a guess - too few samples, or already done."""
        if self._pace is None or total <= 0:
            return None
        if completed < self.MIN_SAMPLES or completed >= total:
            return None
        now = self._clock()
        self._pace.count(now, completed)
        per_item = self._pace.seconds_per_unit(now, completed)
        if per_item is None:
            return None
        return per_item, per_item * (total - completed)


class PipelineJobRunner:
    def __init__(self, room: Callable[[], str | None] | None = None, *, for_libraries: bool = False) -> None:
        self._lock = threading.Lock()
        self.current: JobState | None = None
        #: Every job it runs is a library's, and says which from its press (the
        #: import's slot): `start` and `attach_payload` refuse a payload that
        #: is no ForLibrary, so a job of the slot that forgets its library
        #: fails its first test, where it would be drawn under no library.
        self.for_libraries = for_libraries
        #: Where the slot's job waits while something it cannot work
        #: beside goes on (webui/job_gate.py): the thumbnails, while a
        #: category is renamed or merged.
        self.gate = JobGate()
        #: Asked before a job starts: why there is no room for one, or
        #: None - the disk the databases live on, under its floor
        #: (appdata.room_for_a_job). A job that is running is never
        #: stopped for it.
        self._room = room
        #: Set once a restart has been scheduled. The process is about
        #: to be replaced by `os.execv`, which would kill a job started
        #: in the second or so before it goes, mid-unit. A slot that is
        #: closed stays closed: nothing reopens it, because the thing
        #: that would is the new process.
        self.closed = False

    def close(self) -> None:
        """Refuse anything new from now on. Not reversible."""
        with self._lock:
            self.closed = True

    def short_of_room(self) -> str | None:
        """Why no job may start here now for want of room, or None."""
        return None if self._room is None else self._room()

    def start(
        self,
        action: str,
        target: Callable[[threading.Event], str],
        then: Callable[[], object] | None = None,
        *,
        payload: object | None = None,
    ) -> bool:
        """Starts target() in a background thread and returns True, or
        returns False without starting anything if a job is already running
        - or if this slot has been closed by a scheduled restart.

        `target` is handed this job's stop signal rather than reaching back
        for it through `self.current`, which by the time a long job looks
        would be whatever state the slot holds by then. An argument makes it
        the one this job was started with, for the life of the job, and
        makes a target that ignores cancellation say so in its own
        signature.

        Every update below replaces self.current wholesale (dataclasses.
        replace) rather than mutating its fields in place - a single
        reference assignment is atomic under the GIL, so a reader (e.g.
        a route handler rendering the dashboard) never needs its own
        lock and can never observe a JobState mid-transition (e.g.
        status already "failed" but error still None).

        `then` is called once the job has succeeded and its slot shows it
        finished - never after a Stop or a failure - so it may start the
        next job in this same slot: a review's Read it again forgets the
        first reading, then reads. Its own failure is logged, never the
        job's.

        `payload` is on the job's first state, so a page drawn before its
        thread has run a line draws it for its library
        (webui/job_payloads.py).

        Nor when there is no room for one (short_of_room): the page that
        asked says why, through the same busy notice a taken slot gets
        (admin_common._busy_notice)."""
        self._for_a_library(action, payload)
        refused = self.short_of_room()
        if refused is not None:
            logger.warning("not starting %r: %s", action, refused)
            return False
        with self._lock:
            if self.closed:
                return False
            if self.current is not None and self.current.status == "running":
                return False
            self.current = JobState(action=action, status="running", started_at=_now_iso(), payload=payload)
            cancel = self.current.cancel

        def worker() -> None:
            try:
                summary = target(cancel)
                with self._lock:
                    # "cancelled", not "succeeded", for a job that
                    # returned because it was asked to stop. It returned
                    # NORMALLY - every loop here finishes its current item
                    # and falls out the bottom rather than raising, so the
                    # summary is real and says how far it got - but a
                    # panel reading "succeeded" over a backfill that
                    # rendered a tenth of the library would be the wrong
                    # word for it.
                    self.current = replace(
                        self.current,
                        status="cancelled" if cancel.is_set() else "succeeded",
                        summary=summary,
                        finished_at=_now_iso(),
                    )
                    succeeded = self.current.status == "succeeded"
            except Exception as exc:
                # Never the raw formatted traceback: a plain traceback
                # with file paths and code lines is not a "what went
                # wrong" message. The full traceback goes to the server
                # log for debugging; only a plain str(exc) reaches the
                # UI. Exceptions raised by this pipeline
                # (PendingRunError, UndoError, ...) already carry clean,
                # standalone-readable English messages, so this needs no
                # per-exception-type handling.
                logger.exception("pipeline job %r failed", action)
                with self._lock:
                    self.current = replace(
                        self.current,
                        status="failed",
                        error=str(exc),
                        finished_at=_now_iso(),
                    )
                return
            if then is not None and succeeded:
                try:
                    then()
                except Exception:
                    logger.exception("what follows the job %r failed", action)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def cancel(self) -> bool:
        """Asks the running job to stop, and says whether there was one.

        Sets the Event in place rather than replacing the JobState, and
        that is the one deliberate exception to this class's replace-
        wholesale rule. The rule exists so a reader never sees a state
        half-way through a transition; this is not a transition. The job
        is still running and still says so - the Event is a message TO
        the worker, and the status change is the worker's own answer to
        it, arriving through the same replace as every other one. Setting
        the flag and the status here would announce a stop the loop has
        not taken yet.

        Idempotent: a second Stop on a job that is taking its time
        finishing the current item is not an error, and there is nothing
        stronger to escalate to. Returns False only when nothing is
        running, which is what makes a stale Stop click (the job finished
        between the poll and the press) reportable rather than silent.
        """
        with self._lock:
            if self.current is None or self.current.status != "running":
                return False
            self.current.cancel.set()
            return True

    def attach_payload(self, payload: object) -> None:
        """Publish the structured result the job is building, from inside
        the worker thread while it is still running - target() returns
        only the rendered summary, and by the time it does the payload
        would have nowhere to go. Same atomic whole-JobState replace as
        every other transition here."""
        if self.current is not None:
            self._for_a_library(self.current.action, payload)
        with self._lock:
            if self.current is not None and self.current.status == "running":
                self.current = replace(self.current, payload=payload)

    def _for_a_library(self, action: str, payload: object | None) -> None:
        if self.for_libraries and not isinstance(payload, ForLibrary):
            raise TypeError(
                f"{action!r}: every job of this slot is a library's - start it with "
                f"payload=job_payloads.ForLibrary(...), not {type(payload).__name__}"
            )

    def revise_result(self, *, summary: str, payload: object) -> None:
        """Replace a FINISHED job's rendered summary and payload together,
        for an edit made to its result after the fact (the pre-check's
        editable pack names). Both or neither: a summary rendered from a
        report the job no longer holds is exactly the drift this pairing
        exists to prevent.

        Guarded on "succeeded" rather than "not running" so a late edit
        can never resurrect a failed job's output, and so an edit racing
        a freshly-started next job is dropped rather than applied to it."""
        with self._lock:
            if self.current is not None and self.current.status == "succeeded":
                self.current = replace(self.current, summary=summary, payload=payload)

    def update_progress(self, snapshot: ProgressSnapshot) -> None:
        """Called from the worker thread (potentially many times during
        one job) to publish a live progress snapshot. Same atomic
        whole-JobState-reference replace as the terminal succeeded/
        failed transitions above - a reader never needs its own lock.
        No-ops if the job already finished (or was never started) by
        the time a stale/late progress call arrives."""
        with self._lock:
            if self.current is not None and self.current.status == "running":
                counting, pace = self.current.counting, self.current.pace
                now = time.monotonic()
                if not snapshot.total:
                    counting = pace = None
                elif counting is None or counting[2] != snapshot.total or snapshot.completed < counting[1]:
                    counting = (now, snapshot.completed, snapshot.total)
                    pace = RecentPace(now, snapshot.completed, least=LEAST_ITEMS)
                elif pace is not None:
                    pace.count(now, snapshot.completed)
                self.current = replace(self.current, progress=snapshot, counting=counting, pace=pace)
