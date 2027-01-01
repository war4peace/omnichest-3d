"""Importing a library (architecture.md "Importing a library").

A new installation has no library. An admin starts the import with a button,
and the import has a page of its own, with statistics as they come and a
progress bar for each stage. A library added later is imported the same way.

**Its stages, reusing what already exists, in this order**:

1. **Discover and adopt packs** - reconcile, which adopts every pack folder
   with no row and moves nothing: the library is imported where it is.
2. **Content index** - execution/content_index.py over every pack not yet
   indexed. Hours at the target library, so it is the stage the others are
   measured against. Then **Pack names**, only for a library added with one
   press while Settings says so: its packs renamed by the naming rules.
3. **Covers** - the cover backfill. Minutes: a cover is chosen from an
   image already in the pack, so it runs before thumbnails and every pack
   has its picture long before its model renders.
4. **Print files** - the print files the index holds in the library's
   packs, each read as the print archive's scan reads it, and one read
   before and unchanged passed over. Only on a library that is part of
   the print archive (print_archive.holds_prints); on any other, the
   stage is done with nothing read, and the page leaves it out.
5. **Clean-up checks** - each clean-up step's look, in the steps' own order,
   handed in by the WebUI (CleanupCheck). A check only finds: what it finds
   waits for the admin on its step's page.
6. **Corrupted files** - the check of the models drawn before files were
   checked (execution/model_checks.py).
7. **Thumbnails** - handed to the thumbnail backfill's own slot and left
   running in the background: it takes a long time, and the library can be
   used meanwhile, without its pictures.

**Pre-check and Run are refused until the second stage has finished**
(intake_ refusal), so no download is ever judged against a partial index.
**The library is let go once Covers is done** (`let_go`): the stages after
it only read the share, so Run and the folder movers go ahead while they
run.

**A refresh** is an import of a library added before, one whose import has
finished. It runs the same stages as a first adding, which runs them after
its review, and says *Refreshing* where a first adding says *Adding*.

**Resumable.** Each stage is idempotent and cheap to repeat over what is
already done - reconcile adopts nothing twice, the index reads no file
whose size and mtime are unchanged, both backfills do only what is
missing. So a paused, failed or interrupted import is resumed from the
stage it stopped in, and that stage picks up where it was.

**Paused, or only interrupted**: an admin's Pause is recorded as `paused`
and stays paused through a restart; anything else that stops the worker - a
restart, a crash, a power cut - leaves `running`, which the server reads at
startup as "resume me".

**With nobody at the screen**: the adding of a library started with one
press waits for a share that goes away, and runs the stage it was in again
once the share is back (execution/share_watch.py). Anything else that goes
wrong stops it as `failed`, which the top bar's warning says
(webui/warning_watch.py).

No FastAPI here: the WebUI starts this in a job slot and reads the
ImportTracker; it never reaches back into app state.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace

from omnichest3d import access_problems, library_db, library_folders, needed
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import cleaning, colour_reading, junk, model_checks, print_archive
from omnichest3d.execution.content_index import IndexProgress, PackIndexResult, index_library
from omnichest3d.execution.covers import generate_missing_pack_covers
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.execution.library_watch import Placing
from omnichest3d.execution.reconcile import changed_files_line, reconcile_library
from omnichest3d.execution.rename_packs import rename_packs
from omnichest3d.execution.share_watch import ShareWatch
from omnichest3d.library_db.common import _now_iso
from omnichest3d.pace import LEAST_ITEMS, RecentPace
from omnichest3d.report.render import format_size, format_size_rounded, format_speed, format_time_left

logger = logging.getLogger(__name__)

STAGES: tuple[tuple[str, str], ...] = (
    ("discover", "Discover and adopt packs"),
    ("index", "Content index"),
    ("cleanup", "Clean-up"),
    ("names", "Pack names"),
    ("covers", "Covers"),
    ("prints", "Print files"),
    ("checks", "Clean-up checks"),
    ("corrupted", "Corrupted files"),
    ("colours", "Colors"),
    ("thumbnails", "Thumbnails"),
)
STAGE_TITLES = dict(STAGES)

#: A stage's status. "background" is the thumbnail stage once it has been
#: handed to its own slot: the import is finished, the rendering is not.
#: "paused" is also an import's status (library_imports), as are
#: "running", "failed" and "finished"; "stopped" is only ever how the
#: page draws a stage cut off under an import that is not running.
PENDING, RUNNING, DONE, STOPPED, FAILED, BACKGROUND, PAUSED = (
    "pending", "running", "done", "stopped", "failed", "background", "paused"
)
#: An import's status only (schema 44): a library's first reading, stopped
#: after discovery until an admin says it is the right library. Not a pause:
#: nothing resumes it, Resume included, and only the admin's answer
#: (library_db.review_import) lets the same import go on to its index.
REVIEW = "review"

#: How many packs that could not be renamed the Pack names stage names.
FAILED_NAMED = 50

#: How many of discovery's skipped items the review shows by name.
SKIPPED_SHOWN = 10

#: An import's action name in its job slot, which a library's forget and
#: the gone packs' forget share (execution/forget_library.py,
#: execution/gone_packs.py): only an import is paused, and only an import
#: is drawn as one.
IMPORT_ACTION = "library_import"

#: What `start_thumbnails` answers: it started the backfill, one was
#: already running (and reaches these packs), or an admin has it paused,
#: which a hand-off must not override.
THUMBNAILS_STARTED, THUMBNAILS_RUNNING, THUMBNAILS_PAUSED = "started", "running", "paused"

#: The hand-off's fourth answer, decided here rather than by
#: `start_thumbnails`: an admin holds this library's thumbnails, so
#: nothing is handed off.
THUMBNAILS_HELD = "held"

#: `start_thumbnails`' fifth: none was running, and the disk the
#: databases live on is under its floor, so none started.
THUMBNAILS_NO_ROOM = "no_room"

#: A look's answer alone (execution/library_look.py): its library owes no
#: thumbnail, so none was asked for.
THUMBNAILS_NOT_OWED = "not_owed"

#: How often a running stage's counts are written to the database, so that
#: a restart in the middle of a day-long index does not take the stage's
#: bar back to zero. A stage boundary is always written; in between, at
#: most this often. The work itself never depended on it - it is in the
#: rows - only the bar did.
SAVE_EVERY_SECONDS = 60.0

#: The stages whose work leaves out what is already done - the index reads
#: only the packs no pass has finished, covers only the unrendered ones -
#: so a continued one carries its counts on from where they were saved.
#: Discovery walks every pack folder again, so its count starts over.
CARRIED_STAGES = frozenset({"index", "covers"})

#: The stages that run with the library let go: they read the share and
#: write only rows, so nothing they do is upset by a folder moved under
#: them, and Run need not wait for them.
LET_GO_STAGES = frozenset({"prints", "checks", "corrupted", "colours"})

#: How many of a stage's lines its log keeps, the last ones: as many as a
#: job's log on the Import page keeps (webui/admin_common.py).
LOG_LINES = 500


@dataclass(frozen=True)
class StageState:
    key: str
    status: str = PENDING
    started_at: str | None = None
    finished_at: str | None = None
    total: int | None = None
    completed: int = 0
    bytes_done: int = 0
    bytes_expected: int | None = None
    # What it is doing this second, and its speed and time left. Live
    # only: neither is written to the database.
    current: str | None = None
    note: str | None = None
    lines: tuple[str, ...] = ()
    # Discovery's only: what it skipped, counted, and the first
    # SKIPPED_SHOWN by name - what the review says it left out - and
    # (kind, count) by reconcile.SkipNote.kind, the most first. Empty in
    # a reading made before they were kept.
    skipped_count: int = 0
    skipped: tuple[str, ...] = ()
    skipped_kinds: tuple[tuple[str, int], ...] = ()
    # What the stage counted, (name, value) pairs, which its first line is
    # written from - and drawn from again, so an import made before reads
    # in the same words as one made now. Empty in a stage stored before
    # they were kept: stage_counts reads its line back.
    counts: tuple[tuple[str, int | str], ...] = ()

    @property
    def title(self) -> str:
        return STAGE_TITLES[self.key]


_PERSISTED = (
    "key", "status", "started_at", "finished_at", "total", "completed", "bytes_done", "lines",
    "skipped_count", "skipped", "skipped_kinds", "counts",
)


def stages_to_json(stages: list[StageState]) -> str:
    return json.dumps([{k: v for k, v in asdict(s).items() if k in _PERSISTED} for s in stages])


def stages_from_json(text: str) -> list[StageState]:
    by_key = {item["key"]: item for item in json.loads(text)}
    out = []
    for key, _ in STAGES:
        item = by_key.get(key, {"key": key})
        out.append(
            StageState(
                **{
                    **item,
                    "lines": tuple(item.get("lines", ())),
                    "skipped": tuple(item.get("skipped", ())),
                    "skipped_kinds": tuple((kind, count) for kind, count in item.get("skipped_kinds", ())),
                    "counts": tuple((name, value) for name, value in item.get("counts", ())),
                }
            )
        )
    return out


#: How a step's line ends when its look found nothing to do.
NOTHING_TO_DO = "nothing to do."


@dataclass(frozen=True)
class CleanupCheck:
    """One clean-up step's look, as the Clean-up checks stage runs it:
    what the stage's line says while it runs (*Checking the archives*),
    how many steps it checks - the two Duplicates steps share one look -
    and its work, which looks and answers what it found, a line a step.
    Made by the WebUI (webui/cleanup.py, refresh_checks), which knows the
    steps; a stopped look keeps nothing, and answers nothing.

    The work is given what the Discover stage's walk saw (junk.Walks), or
    None when that stage ran before this leg of the import - a review
    answered, Resume - and a look walks for itself."""

    doing: str
    run: Callable[[threading.Event | None, junk.Walks | None], list[str]]
    steps: int = 1


class ImportAwaitsReview(RuntimeError):
    """An import started over a first reading that waits for review."""


class ImportTracker:
    """What the Libraries page reads while an import runs: the worker writes,
    a request reads a copy. Replaced wholesale per update, like
    PipelineJobRunner's JobState, so a reader never sees half of one.

    `on_save` is how the counts reach the database between stage
    boundaries: the worker sets it to a write on its own connection, and
    the tracker calls it, from the worker's thread, at most every
    SAVE_EVERY_SECONDS while a stage counts."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self.import_id: int | None = None
        self.folder_id: int | None = None
        self._stages: dict[str, StageState] = {}
        self._began: dict[str, float] = {}
        # Per stage, this leg's pace over its last half hour: of its
        # packs, and of its bytes.
        self._paces: dict[str, tuple[RecentPace, RecentPace]] = {}
        # Per stage, (completed, bytes_done) carried over from the leg
        # before a Continue - the counts this leg adds to, and leaves out
        # of its speed.
        self._base: dict[str, tuple[int, int]] = {}
        # A carried stage's total from before, until this leg's first
        # count says how much is left - see count().
        self._unsettled: dict[str, int] = {}
        self.on_save: Callable[[], None] | None = None
        self._saved_at: float | None = None
        # Per stage, the items it has gone through, its log on the
        # Libraries page: the last LOG_LINES, and how many there were. In
        # memory, as a job's log is, so a restart drops it. Kept while the
        # same import begins again - a review answered, or Resume - and
        # started afresh by another (`_logs_of`).
        self._logs: dict[str, deque[str]] = {}
        self._logged: dict[str, int] = {}
        self._logs_of: int | None = None
        #: Set by the Pause route before it cancels the worker, so the
        #: worker records `paused` rather than leaving `running` - which
        #: is what a cancel from Restart leaves, for the next start to
        #: resume.
        self.pause_requested = False
        #: What the Discover stage's walk saw, for the Clean-up checks
        #: stage's looks, which then walk no pack again. Kept in memory
        #: from one stage to the other of the same leg, and dropped
        #: after: a leg that begins after Discover - a review answered,
        #: Resume, a restart - has none.
        self.walked: junk.Walks | None = None
        #: Why the import waits for its library's share, or "".
        self.share_away = ""
        #: Called when what the pages read from the database has changed:
        #: the share gone or back, the library ready, the import stopped.
        self.told: Callable[[], None] = lambda: None

    def expect(self, folder_id: int) -> None:
        """Which library the import about to start is of, set when its job
        is started and before its worker begins: a page drawn in between
        draws the import under that library, from its saved state, rather
        than under the last one with that import's stages."""
        with self._lock:
            self.import_id = None
            self.folder_id = folder_id
            self._stages = {}
            self.share_away = ""

    def begin(self, import_id: int | None, stages: list[StageState], folder_id: int | None = None) -> None:
        """`import_id` is None for a look, whose row is written when it has
        finished (execution/library_look.py)."""
        with self._lock:
            self.import_id = import_id
            #: The library this import is of (library_imports.folder_id).
            self.folder_id = folder_id
            self._stages = {s.key: s for s in stages}
            self._began = {}
            self._paces = {}
            self._base = {}
            self._unsettled = {}
            self._saved_at = None
            self.pause_requested = False
            self.walked = None
            self.share_away = ""
            if import_id is None or import_id != self._logs_of:
                self._logs, self._logged, self._logs_of = {}, {}, import_id

    def note_saved(self) -> None:
        """The stages were just written; the next timed write is a whole
        SAVE_EVERY_SECONDS away."""
        self._saved_at = self._clock()

    def _maybe_save(self) -> None:
        # Outside the lock, which is never held across a database write.
        if self.on_save is None:
            return
        if self._saved_at is not None and self._clock() - self._saved_at < SAVE_EVERY_SECONDS:
            return
        self.on_save()

    def stage(self, key: str) -> StageState:
        with self._lock:
            return self._stages[key]

    def stages(self) -> list[StageState]:
        with self._lock:
            return [self._stages[key] for key, _ in STAGES if key in self._stages]

    def start_stage(self, key: str, *, carry: bool = False, **fields) -> None:
        """Mark a stage running. With `carry`, its counts go on from the
        ones it was left with - a stage in CARRIED_STAGES, continued.

        A continued stage keeps its total until this leg's first count
        settles it (`count`), because the start is saved too: a leg cut
        off before its first timed save has saved nothing else, and a
        total saved as unknown left the next leg nothing to settle from.
        It then carried the saved count as true, which on a library of
        1.2 million files was 9 where 20 packs were indexed."""
        with self._lock:
            before = self._stages[key]
            base = (before.completed, before.bytes_done) if carry else (0, 0)
            self._base[key] = base
            if carry and before.total is not None:
                self._unsettled[key] = before.total
            else:
                self._unsettled.pop(key, None)
            began = self._clock()
            self._began[key] = began
            self._paces[key] = (RecentPace(began, 0, least=LEAST_ITEMS), RecentPace(began, 0))
            self._stages[key] = replace(
                before,
                status=RUNNING,
                started_at=before.started_at if carry and before.started_at else _now_iso(),
                finished_at=None,
                total=before.total if carry else None,
                completed=base[0],
                bytes_done=base[1],
                current=None,
                note=None,
                lines=(),
                counts=(),
                **fields,
            )

    def update(self, key: str, **fields) -> None:
        with self._lock:
            before = self._stages[key]
            if "current" in fields:
                self._log(key, before.current, fields["current"])
            self._stages[key] = replace(before, **fields)

    def _log(self, key: str, before: str | None, after: str | None) -> None:
        """The item in hand goes into its stage's log once the stage
        moves past it. Under the lock."""
        if before is None or before == after:
            return
        self._logs.setdefault(key, deque(maxlen=LOG_LINES)).append(before)
        self._logged[key] = self._logged.get(key, 0) + 1

    def log(self, key: str) -> tuple[tuple[str, ...], int]:
        """A stage's log: its last lines, and how many it has written."""
        with self._lock:
            return tuple(self._logs.get(key, ())), self._logged.get(key, 0)

    def add_bytes(self, key: str, count: int) -> None:
        with self._lock:
            stage = self._stages[key]
            done = stage.bytes_done + count
            paces = self._paces.get(key)
            if paces is not None:
                paces[1].count(self._clock(), done - self._base.get(key, (0, 0))[1])
            self._stages[key] = replace(stage, bytes_done=done, note=self._byte_note(key, done, stage.bytes_expected))
        self._maybe_save()

    def count(self, key: str, completed: int, total: int | None) -> None:
        """`completed` and `total` as the stage's own pass counts them;
        a carried stage adds what its earlier legs did to both.

        What the earlier legs did is settled by this leg's first total:
        the stage's total from before, less what is left now - from the
        work list alone, never from the count that was saved, which is
        wrong in both directions. It can be up to a minute behind
        (SAVE_EVERY_SECONDS): on a library of 1.2 million files, 5 saved
        where 8 packs had been read. And it can be ahead: a leg cut off
        mid-pack has counted that pack, which is not indexed and is read
        again - on the same share two interruptions made an 11,772-pack
        stage 11,774 long. Settled this way the total stays the stage's,
        and the bar reaches it exactly when nothing is left."""
        with self._lock:
            stage = self._stages[key]
            before_total = self._unsettled.pop(key, None)
            if before_total is not None and total is not None:
                _saved, saved_bytes = self._base[key]
                self._base[key] = (max(0, before_total - total), saved_bytes)
            carried, _ = self._base.get(key, (0, 0))
            paces = self._paces.get(key)
            if paces is not None:
                paces[0].count(self._clock(), completed)
            completed += carried
            total = None if total is None else total + carried
            note = stage.note if stage.bytes_expected is not None else self._item_note(key, completed, total)
            self._log(key, stage.current, None)
            self._stages[key] = replace(stage, completed=completed, total=total, note=note, current=None)
        self._maybe_save()

    def _elapsed(self, key: str) -> float | None:
        began = self._began.get(key)
        return None if began is None else self._clock() - began

    def ran_seconds(self, key: str) -> float | None:
        """How long the stage `key` has gone on in this leg, which its time
        left is taken over (pace.left_words); None before it began."""
        return self._elapsed(key)

    def _byte_note(self, key: str, done: int, expected: int | None) -> str | None:
        """`done` is the stage's whole, carried legs included; the speed
        is this leg's alone, as `expected` is what this leg set out to
        read."""
        elapsed = self._elapsed(key)
        read = done - self._base.get(key, (0, 0))[1]
        if not elapsed or elapsed < 1 or not read:
            return None
        # The speed of the same half hour as the time left, so the
        # sentence's two numbers agree.
        span = self._span(key, 1, read)
        if span is None:
            return None
        # format_size and format_speed together, both 1024-based: the
        # WebUI's one convention, so a sentence cannot mix two.
        note = f"{format_size(done)} read at {format_speed(int(span[0]), span[1])}"
        left = self._bytes_left_seconds(key, done, expected, elapsed)
        if left is not None:
            note += f", {format_time_left(left, elapsed)}"
        return note

    def _bytes_left_seconds(self, key: str, done: int, expected: int | None, elapsed: float | None) -> float | None:
        read = done - self._base.get(key, (0, 0))[1]
        if not elapsed or elapsed < 1 or not read or not expected or expected <= read:
            return None
        span = self._span(key, 1, read)
        return None if span is None else (expected - read) * span[1] / span[0]

    def _item_note(self, key: str, completed: int, total: int | None) -> str | None:
        elapsed = self._elapsed(key)
        left = self._items_left_seconds(key, completed, total, elapsed)
        return None if left is None else format_time_left(left, elapsed)

    def _items_left_seconds(self, key: str, completed: int, total: int | None, elapsed: float | None) -> float | None:
        finished = completed - self._base.get(key, (0, 0))[0]
        # Below three, one slow first pack would set the estimate for the
        # whole stage - ThroughputEstimator's rule.
        if not elapsed or not total or finished < 3 or completed >= total:
            return None
        span = self._span(key, 0, finished)
        return None if span is None else (total - completed) * span[1] / span[0]

    def _span(self, key: str, which: int, done: int) -> tuple[float, float] | None:
        """(units, seconds) of this leg's last half hour, of its packs
        (`which` 0) or its bytes (1), `done` being this leg's own count."""
        paces = self._paces.get(key)
        return None if paces is None else paces[which].span(self._clock(), done)

    def seconds_left(self, key: str) -> float | None:
        """The running stage's time left, as its note says it, in seconds -
        by bytes where the stage reads them, by packs otherwise - for the
        progress control. Worked out as it is asked, so it does not wait
        for the stage's next count."""
        with self._lock:
            stage = self._stages.get(key)
            if stage is None:
                return None
            elapsed = self._elapsed(key)
            if stage.bytes_expected is not None:
                return self._bytes_left_seconds(key, stage.bytes_done, stage.bytes_expected, elapsed)
            return self._items_left_seconds(key, stage.completed, stage.total, elapsed)


# --- the stages' progress, into the tracker ----------------------------------------


class _DiscoverProgress:
    def __init__(self, tracker: ImportTracker) -> None:
        self._t = tracker

    def scan_started(self) -> None:
        self._t.update("discover", current="Looking for pack folders…")

    def scan_finished(self, total_units: int) -> None:
        self._t.count("discover", 0, total_units)

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._t.update("discover", current=f"Checking {name}")

    def unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float, outcome: str) -> None:
        self._t.count("discover", index + 1, total)


class _IndexProgress(IndexProgress):
    def __init__(self, tracker: ImportTracker) -> None:
        self._t = tracker

    def scan_finished(self, total_packs: int) -> None:
        self._t.count("index", 0, total_packs)

    def pack_started(self, index: int, total: int, name: str) -> None:
        self._t.update("index", current=f"Reading {name}")

    def bytes_read(self, count: int) -> None:
        self._t.add_bytes("index", count)

    def pack_finished(self, index: int, total: int, name: str, result: PackIndexResult) -> None:
        self._t.count("index", index + 1, total)


class _CoverProgress:
    def __init__(self, tracker: ImportTracker) -> None:
        self._t = tracker

    def scan_started(self) -> None:
        self._t.update("covers", current="Looking for covers to render…")

    def scan_finished(self, total_units: int) -> None:
        self._t.count("covers", 0, total_units)

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._t.update("covers", current=f"Rendering {name}")

    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, rendered: bool, skipped_as: str
    ) -> None:
        self._t.count("covers", index + 1, total)


class _PrintProgress:
    """The Print files stage's progress, in the print archive's four
    callbacks (print_archive.PrintArchiveProgress)."""

    def __init__(self, tracker: ImportTracker) -> None:
        self._t = tracker

    def scan_started(self) -> None:
        pass

    def scan_finished(self, total_units: int) -> None:
        self._t.count("prints", 0, total_units)

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._t.update("prints", current=f"Reading {name}")

    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, rendered: bool, skipped_as: str
    ) -> None:
        self._t.count("prints", index + 1, total)


class _ColoursProgress:
    """The Colours stage's progress: the `.3mf` files read, each into the
    stage's log as it is read."""

    def __init__(self, tracker: ImportTracker) -> None:
        self._t = tracker

    def __call__(self, result: colour_reading.ColoursRead) -> None:
        if result.visited and result.last is not None:
            self._t.update("colours", current=f"Reading {result.last}")
        self._t.count("colours", result.visited, result.total)


class _CheckedProgress:
    """The Corrupted files stage's progress: the models read, each into
    the stage's log as it is read."""

    def __init__(self, tracker: ImportTracker) -> None:
        self._t = tracker

    def __call__(self, result: model_checks.Checked) -> None:
        if result.visited and result.last is not None:
            self._t.update("corrupted", current=f"Checking {result.last}")
        self._t.count("corrupted", result.visited, result.total)


# --- the stages ------------------------------------------------------------------------


def _discover(
    config: Config,
    tracker: ImportTracker,
    cancel: threading.Event,
    conn: sqlite3.Connection,
    way: Way = ALONE,
    placing: Placing | None = None,
):
    walked = junk.Walks()
    result = reconcile_library(
        config, _DiscoverProgress(tracker), cancel=cancel, folder_id=tracker.folder_id, on_scan=walked.note,
        way=way, placing=placing,
    )
    # Only a whole walk: a stopped one leaves its packs to the looks' own.
    if not is_cancelled(cancel):
        tracker.walked = walked
    if result.unavailable:
        # Not a discovery that found nothing: the stage fails, the import
        # with it, and intake stays closed until the library is back.
        raise library_folders.LibraryUnavailable("; ".join(result.unavailable))
    found = tracker.stage("discover").total or 0
    counts = {
        "found": found,
        "adopted": len(result.adopted),
        "adopted_models": result.adopted_models,
        "moved": len(result.moved),
        "moved_out": len(result.folders_carried),
        "resynced": len(result.resynced),
        "unchanged": result.unchanged,
        "missing": len(result.missing_on_disk),
        PROBLEMS: len(result.failures) + len(result.conflicts) + result.access.count + result.access.unnamed_count,
    }
    tracker.update(
        "discover",
        skipped_count=len(result.skipped),
        skipped=tuple(result.skipped[:SKIPPED_SHOWN]),
        skipped_kinds=tuple(sorted(result.skip_kinds.items(), key=lambda kind: (-kind[1], kind[0]))),
        counts=tuple(counts.items()),
    )
    if any(counts[what] for what in ("adopted", "moved", "moved_out", "resynced")):
        # Had it been watched, this would have been read by now.
        needed.tell(f"{needed.LIBRARY_WATCH}{tracker.folder_id}")
    lines = [discover_line(counts)]
    left_by_a_mac = result.macos.get(tracker.folder_id, [])
    if left_by_a_mac:
        # Listed on the page that removes them.
        files = sum(pack.files for pack in left_by_a_mac)
        lines.append(f"{files:,} file(s) a Mac leaves behind, in {len(left_by_a_mac):,} pack folder(s).")
    if result.models_moved:
        lines.append(f"{result.models_moved} model file(s) moved inside their pack kept their rows.")
    if result.models_resized:
        lines.append(changed_files_line(result.models_resized))
    for label, items in (
        ("moved by hand and carried", result.moved),
        ("moved out of a pack by hand and carried", result.folders_carried),
        ("moved into another pack by hand and carried", result.folders_carried_in),
        ("not carried", result.moves_unclear),
        ("skipped", result.skipped),
        ("conflict", result.conflicts),
        ("failed", result.failures),
        ("recorded but missing on disk", result.missing_on_disk),
    ):
        if items:
            lines.append(f"{len(items)} {label}: " + "; ".join(items[:5]) + (" …" if len(items) > 5 else ""))
    access = result.access.summary("the library")
    if access is not None:
        lines.append(access)
    return lines


# --- what each stage says --------------------------------------------------------------
#
# A count that rises, or a number without the rest it is a part of, tells an admin
# nothing. So each stage's first line is written from its counts, in one vocabulary -
# pack folders found, packs read, packs with a cover - with every count shown with its
# thousands separator and every pack of the library accounted for; the page draws an old
# import from its counts too (stage_counts), and says what changed since (since_line).


def _counted(count: int, one: str, many: str | None = None) -> str:
    return f"{count:,} {one if count == 1 else (many or one + 's')}"


def discover_line(counts: dict) -> str:
    """Discovery's first line: the pack folders found, and what became of
    them - only the counts that are not 0 (a first reading's "0
    re-synced, 0 unchanged" says nothing)."""
    found = counts["found"]
    if not found:
        return "Found no pack folders."
    head = f"Found {_counted(found, 'pack folder')}"
    adopted, unchanged = counts.get("adopted", 0), counts.get("unchanged", 0)
    models = _counted(counts.get("adopted_models", 0), "model")
    if adopted == found:
        return f"{head}, {'new' if found == 1 else 'all new'}: {_counted(adopted, 'pack')} added, with {models}."
    if unchanged == found:
        return f"{head}, {'unchanged' if found == 1 else 'all unchanged'}."
    parts = [f"{adopted:,} new (added, with {models})"] if adopted else []
    for name, label in (
        ("moved", "moved by hand"),
        ("moved_out", "moved out of a pack by hand"),
        ("resynced", "changed (read again)"),
        ("unchanged", "unchanged"),
    ):
        if counts.get(name):
            parts.append(f"{counts[name]:,} {label}")
    return f"{head}: {', '.join(parts)}." if parts else f"{head}."


def index_line(counts: dict) -> str:
    """The index's first line: the packs it read of the library's, and
    their files. An import reads only the packs no pass has finished, so
    an import made again says how many were indexed already."""
    packs, of = counts["packs"], counts.get("library_packs")
    if not packs:
        return "Every pack was indexed already: nothing to read." if of else "No pack to read."
    size = counts.get("size") or format_size_rounded(counts.get("bytes_read", 0))
    speed = counts.get("speed") or format_speed(counts.get("bytes_read", 0), counts.get("seconds", 0))
    every = of is None or of <= packs
    if every:
        head = "Read its pack, not indexed yet" if packs == 1 else f"Read all {packs:,} packs, none indexed yet"
    else:
        head = f"Read the {_counted(packs, 'pack')} not indexed yet"
    line = f"{head}: {_counted(counts['files_read'], 'file')}, {size}" + (f" at {speed}." if speed else ".")
    if not every:
        others = of - packs
        line += f" The other {'one was' if others == 1 else f'{others:,} were'} indexed already."
    unchanged = counts.get("files_unchanged", 0)
    if unchanged:
        line += (
            f" {_counted(unchanged, 'file')} had been read before and had not changed, "
            f"so {'it was' if unchanged == 1 else 'they were'} not read again."
        )
    return line


def covers_line(counts: dict) -> str:
    """The covers' first line: of the library's packs as the import left
    them, how many have a cover from a picture of their own, and what the
    rest show instead - not only the covers this import made."""
    made = counts.get("made", 0)
    packs, with_cover, with_picture = counts.get("packs"), counts.get("with_cover"), counts.get("with_picture")
    if packs is None or with_cover is None or with_picture is None:
        # Stored before the import counted its packs' covers, and not a
        # first reading, where every cover was made by it.
        return f"Made {_counted(made, 'cover')}, each from a picture in its pack." if made else (
            "No cover was waiting to be made: every picture chosen for one was drawn already."
        )
    if not packs:
        return "No pack to make a cover for."
    rest, undrawn = packs - with_cover, with_picture - with_cover
    own = "its own" if packs == 1 else "their own"
    if not rest:
        line = f"{'Its pack' if packs == 1 else f'All {packs:,} packs'} had a cover from a picture of {own}"
    elif not with_cover:
        line = "Its pack had no cover" if packs == 1 else f"None of the {packs:,} packs had a cover"
        line += f" from a picture of {own}"
    else:
        line = f"{with_cover:,} of the {packs:,} packs had a cover from a picture of their own"
    if made and made != with_cover:
        line += f", {made:,} of them made by this import"
    if not rest:
        return line + "."
    if not undrawn:
        if with_cover:
            return f"{line}. The other {rest:,} had none, and show a model's thumbnail instead."
        return f"{line}: {'it shows' if packs == 1 else 'they show'} a model's thumbnail instead."
    who = f"The other {rest:,} show" if with_cover else ("It shows" if packs == 1 else "They show")
    return (
        f"{line}. {who} a model's thumbnail instead: {packs - with_picture:,} had no picture "
        f"of {own}, and {undrawn:,} had one that could not be drawn."
    )


_LINE_OF = {"discover": discover_line, "index": index_line, "covers": covers_line}

# The first lines an old version wrote, read back into their counts.
_OLD_DISCOVER = re.compile(r"(\d+) pack folder\(s\)(?:: (.*))?\.")
_OLD_DISCOVER_PART = re.compile(r"(\d+) (adopted|moved by hand|re-synced|unchanged)(?: \((\d+) model\(s\)\))?")
_OLD_MISSING = re.compile(r"(\d+) recorded but missing on disk: ")
_OLD_INDEX = re.compile(
    r"(\d+) pack\(s\) indexed: (\d+) file\(s\) read, (.+) at (.+); (\d+) unchanged, not read again\."
)
_OLD_COVERS = re.compile(r"(\d+) cover\(s\) rendered across (\d+) pack\(s\)\.")
_OLD_COVERS_NONE = "Nothing was waiting to be rendered."
_OLD_COVERS_SKIPS = re.compile(r"\d+ pack\(s\) produced nothing: (.*)\.")
_OLD_NAMES = {"adopted": "adopted", "moved by hand": "moved", "re-synced": "resynced", "unchanged": "unchanged"}


def _old_counts(stage: StageState) -> dict | None:
    first = stage.lines[0] if stage.lines else ""
    if stage.key == "discover" and (match := _OLD_DISCOVER.fullmatch(first)):
        counts = {"found": int(match.group(1))}
        for part in _OLD_DISCOVER_PART.finditer(match.group(2) or ""):
            counts[_OLD_NAMES[part.group(2)]] = int(part.group(1))
            if part.group(3) is not None:
                counts["adopted_models"] = int(part.group(3))
        missing = next((m for line in stage.lines[1:] if (m := _OLD_MISSING.match(line))), None)
        counts["missing"] = int(missing.group(1)) if missing else 0
        return counts
    if stage.key == "index" and (match := _OLD_INDEX.fullmatch(first)):
        packs, files, size, speed, unchanged = match.groups()
        return {"packs": int(packs), "files_read": int(files), "size": size, "speed": speed,
                "files_unchanged": int(unchanged)}
    if stage.key == "covers":
        if first == _OLD_COVERS_NONE:
            return {"made": 0, "tried": 0}
        if match := _OLD_COVERS.fullmatch(first):
            return {"made": int(match.group(1)), "tried": int(match.group(2))}
    return None


def stage_counts(stage: StageState, stages: Iterable[StageState] = ()) -> dict | None:
    """What `stage` counted: kept with it, or read back from the first
    line of an import stored before they were - None when neither has
    them. `stages` is the rest of its import, which an old index and
    covers line is read against: how many packs the import found, and
    whether it was the library's first reading, when every cover was
    made by it."""
    if stage.counts:
        return dict(stage.counts)
    counts = _old_counts(stage)
    if counts is None or stage.key == "discover":
        return counts
    found = next((stage_counts(s) for s in stages if s.key == "discover" and s is not stage), None)
    if found is None:
        return counts
    packs = found["found"] + found.get("missing", 0)
    if stage.key == "index":
        counts["library_packs"] = packs
    elif found.get("adopted", 0) == found["found"]:
        # A first reading: no pack had a cover before it, so the covers it
        # tried are the packs with a picture, and the ones it made those
        # with a cover.
        counts.update(packs=packs, with_cover=counts["made"], with_picture=counts["tried"])
    return counts


def shown_lines(stage: StageState, stages: Iterable[StageState] = ()) -> list[str]:
    """What a stage said, as the Libraries page shows it: its first line
    written again from its counts (stage_counts), so every import reads in
    today's words, and the lines after it as stored. Discovery's line
    naming five skipped entries is left out: the review lists them, and
    the stage counts them beside a link to every one."""
    lines = list(stage.lines)
    # A failed stage's one line is its error, never written over.
    counts = stage_counts(stage, stages) if stage.key in _LINE_OF and stage.status != FAILED else None
    if counts is not None and lines:
        lines[0] = _LINE_OF[stage.key](counts)
    if stage.key == "covers":
        lines = [f"Not drawn: {m.group(1)}." if (m := _OLD_COVERS_SKIPS.fullmatch(line)) else line for line in lines]
    if stage.key != "discover":
        return lines
    skipped = f"{stage.skipped_count} skipped: "
    return [line for line in lines if not (stage.skipped_count and line.startswith(skipped))]


def library_at_finish(stages: Iterable[StageState]) -> tuple[int | None, int | None]:
    """(packs, files) in the library as its import left it - counted then,
    or for an import stored before, what its stages read: the pack
    folders found, and the files read when it read every pack. None for
    what neither says."""
    stages = list(stages)
    counted = {s.key: stage_counts(s, stages) for s in stages}
    covers = counted.get("covers") or {}
    if "packs" in covers and "files" in covers:
        return covers["packs"], covers["files"]
    found, index = counted.get("discover"), counted.get("index")
    if found is None:
        return None, None
    packs = found["found"] + found.get("missing", 0)
    if index is None or index["packs"] != packs:
        return packs, None
    return packs, index["files_read"] + index.get("files_unchanged", 0)


#: What made a pack, by the first word of its run id - which goes on to
#: the moment it was made (packs.run_id).
PACK_ORIGINS = {
    "split": "split off from other packs by folder moves",
    "run": "filed by runs",
    "reconcile": "found on the share by a reading",
    "merge": "made by merging packs",
}


def since_line(then: tuple[int | None, int | None], packs: int, files: int, added: dict[str, int]) -> str | None:
    """What changed in a library since its import: `then` is (packs,
    files) as the import left it (library_at_finish), `packs` and `files`
    are today's, and `added` the packs made since, by what made them
    (library_db.packs_added_since). Packs gone are what is left over:
    deleted, merged into another, forgotten, or moved to another library.
    None when nothing it can count has changed."""
    then_packs, then_files = then
    parts = []
    if then_packs is not None:
        gone = then_packs + sum(added.values()) - packs
        why = [
            f"{count:,} {PACK_ORIGINS.get(origin, 'added')}"
            for origin, count in sorted(added.items(), key=lambda item: (-item[1], item[0]))
        ]
        if gone > 0:
            why.append(f"{gone:,} removed")
        elif gone < 0:
            why.append(f"{-gone:,} from another library")
        net = packs - then_packs
        if net or why:
            head = _counted(abs(net), "more pack", "more packs") if net > 0 else (
                _counted(-net, "fewer pack", "fewer packs") if net else "as many packs"
            )
            parts.append(f"{head} ({', '.join(why)})" if why else head)
    if then_files is not None and files != then_files:
        change = files - then_files
        parts.append(_counted(abs(change), "more file" if change > 0 else "fewer file",
                              "more files" if change > 0 else "fewer files"))
    return " and ".join(parts) if parts else None


def _index(
    config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection, way: Way = ALONE
):
    tracker.update("index", bytes_expected=library_db.unindexed_model_bytes(conn, tracker.folder_id))
    result = index_library(config, _IndexProgress(tracker), cancel=cancel, folder_id=tracker.folder_id, way=way)
    counts = {
        "packs": result.packs_indexed,
        "files_read": result.files_hashed,
        "files_unchanged": result.files_unchanged,
        "bytes_read": result.bytes_read,
        "seconds": round(result.elapsed_seconds, 3),
        "library_packs": library_db.pack_count_in_library_folder(conn, tracker.folder_id),
    }
    tracker.update("index", counts=tuple(counts.items()))
    lines = [index_line(counts)]
    if result.changed_while_reading:
        lines.append(f"{result.changed_while_reading} file(s) changed while being read; Refresh library reads them.")
    for label, items in (("skipped", result.skipped), ("failed", result.failures)):
        if items:
            lines.append(f"{len(items)} {label}: " + "; ".join(items[:5]) + (" …" if len(items) > 5 else ""))
    access = result.access.summary("the library")
    if access is not None:
        lines.append(access)
    return lines


def _cleanup(
    config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection, steps: Iterable[str]
):
    """The clean-up steps chosen for new libraries, before the packs are
    renamed and with nobody asked: only for a library added with one press.
    Items counts the steps (execution/cleaning.py). Resumed, it begins again
    from the first step, which finds what the last leg left. A read-only
    share is passed over, as the page said before the start."""
    assert tracker.folder_id is not None and tracker.import_id is not None
    library = library_folders.folder(conn, tracker.folder_id)
    if library is not None and library.read_only:
        return ["Nothing was cleaned up: the share is read-only."]
    result = cleaning.clean(
        config,
        tracker.folder_id,
        tracker.import_id,
        steps,
        cancel=cancel,
        walked=tracker.walked,
        doing=lambda words: tracker.update("cleanup", current=words, note=None),
        progress=lambda done, of: tracker.update("cleanup", note=f"{done:,} of {of:,}"),
        step_done=lambda done, of: tracker.count("cleanup", done, of),
    )
    if result.changed:
        # What the walk saw is no longer what is there.
        tracker.walked = None
    tracker.update(
        "cleanup",
        note=None,
        counts=(
            *((f"{REFUSED}{key}", percent) for key, percent in result.refused.items()),
            *(((PROBLEMS, result.left),) if result.left else ()),
        ),
    )
    return result.lines


#: Before a clean-up step's key in the Clean-up stage's counts: the share
#: of the library, in percent, the step was not let delete.
REFUSED = "refused."

#: In a stage's counts: the files and folders it could not read or change,
#: each of which is in the log.
PROBLEMS = "problems"


def _names(config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection):
    """The library's packs renamed by its naming rules, before the covers
    and with nobody asked: only for a library added with one press, while
    Settings said so. The renaming is the Pack names page's own
    (execution/rename_packs.py), and each is on the library's list of
    changes. A pack that cannot be renamed keeps its name and is said; a
    read-only share is passed over, as the page said before the start."""
    assert tracker.folder_id is not None and tracker.import_id is not None
    library = library_folders.folder(conn, tracker.folder_id)
    if library is not None and library.read_only:
        return ["No pack was renamed: the share is read-only."]
    result = rename_packs(
        config,
        tracker.folder_id,
        cancel=cancel,
        import_id=tracker.import_id,
        on_progress=lambda result: tracker.count("names", result.done, result.total),
    )
    if tracker.walked is not None:
        # What the walk saw is kept by each pack's folder, for the
        # Clean-up checks.
        seen = tracker.walked.packs
        for before, after in result.moved.items():
            if before in seen:
                seen[after] = seen.pop(before)
    tracker.update("names", counts=((PROBLEMS, len(result.failed)),))
    # Counted from the list: a resumed adding renamed some before.
    renamed = library_db.import_change_count(conn, tracker.import_id, library_db.NAMES)
    lines = [f"{_counted(renamed, 'pack')} renamed."]
    if result.kept:
        lines.append(
            f"{_counted(result.kept, 'pack')} kept the old name, because the new name is taken or cannot be used."
        )
    lines.extend(f"“{name}” could not be renamed: {why}" for _, name, why in result.failed[:FAILED_NAMED])
    if len(result.failed) > FAILED_NAMED:
        lines.append(f"{len(result.failed) - FAILED_NAMED:,} more could not be renamed. The log has their names.")
    return lines


def _covers(
    config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection, way: Way = ALONE
):
    result = generate_missing_pack_covers(
        config, _CoverProgress(tracker), cancel=cancel, folder_id=tracker.folder_id, way=way
    )
    # The library as the import leaves it, this being its last stage that
    # reads: what the covers line accounts for, and what the page measures
    # today's library against (library_at_finish).
    coverage = library_db.content_index_coverage(conn, tracker.folder_id)
    with_picture, with_cover = library_db.count_pack_covers(conn, tracker.folder_id)
    counts = {
        "made": result.rendered,
        "tried": result.processed,
        "packs": coverage.packs,
        "files": coverage.files,
        "with_cover": with_cover,
        "with_picture": with_picture,
    }
    tracker.update("covers", counts=tuple(counts.items()))
    lines = [covers_line(counts)]
    if result.skipped_count:
        lines.append(f"Not drawn: {result.describe_skips()}.")
    return lines


def _prints(config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection):
    """The print files in the library's packs, as a run reads those of the
    packs it files: nothing is removed, since a file not on the list is
    not known to be gone. The Prints page's next scan does that."""
    files = print_archive.library_print_files(config, conn, tracker.folder_id)
    result = print_archive.read_print_files(config, files, on_progress=_PrintProgress(tracker), cancel=cancel)
    return print_archive.describe_result(result)


def _checks(
    config: Config,
    tracker: ImportTracker,
    cancel: threading.Event,
    conn: sqlite3.Connection,
    checks: Iterable[CleanupCheck],
    way: Way = ALONE,
):
    """Each clean-up step's look, in the steps' order: Items counts the
    steps checked, 3/8, and the line names the look in hand. A Stop ends
    the stage after the look it stops, which keeps nothing; the stage
    starts over when the import is resumed. Each look is given what the
    Discover stage's walk saw, which is dropped after.

    The checks a library runs by themselves at night are these too
    (execution/night_checks.py), with a `way`: a look something waits for
    is stopped, and begins again after. Both run to their end, the library
    remembers what it held as they began, and the next night's run only
    over something else (library_db.library_held)."""
    checks = tuple(checks)
    remembers = checks and library_db.has_a_schedule(conn, tracker.folder_id)
    held = library_db.library_held(conn, tracker.folder_id) if remembers else None
    total = sum(check.steps for check in checks)
    tracker.count("checks", 0, total)
    lines: list[str] = []
    done = 0
    walked, tracker.walked = tracker.walked, None
    for check in checks:
        if is_cancelled(cancel):
            break
        tracker.update("checks", current=check.doing)
        while True:
            with way.reading() as halt:
                found = check.run(cancel if halt is None else halt, walked)
                let_go = halt is not None and halt.is_set()
            if not let_go or is_cancelled(cancel):
                break
        if is_cancelled(cancel):
            break
        lines.extend(found)
        done += check.steps
        tracker.count("checks", done, total)
    if held is not None and not is_cancelled(cancel):
        library_db.record_library_checked(conn, tracker.folder_id, held)
    return lines


def _corrupted(config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection):
    """The check of the library's models drawn before files were checked:
    Items counts the models read. Most libraries have none left to read:
    the thumbnails judge every model they draw."""
    result = model_checks.check_drawn_models(
        config, tracker.folder_id, cancel=cancel, on_progress=_CheckedProgress(tracker)
    )
    return result.summary().splitlines()


def _colours(config: Config, tracker: ImportTracker, cancel: threading.Event, conn: sqlite3.Connection):
    """The colours of the library's `.3mf` files the thumbnails drew
    before there were colours to read: Items counts the files read. The
    thumbnails read a file's colours as they draw it, so a library
    refreshed once has few left."""
    result = colour_reading.read_library_colours(
        config, tracker.folder_id, cancel=cancel, on_progress=_ColoursProgress(tracker)
    )
    return result.summary().splitlines()


def _wants_review(conn: sqlite3.Connection, folder_id: int) -> bool:
    """Whether a new import of `folder_id` is the library's first reading, which
    stops for the admin's review after discovery: it holds no packs. Import
    again, of a library already read, does not stop - nor of one added empty,
    whose first packs a refresh finds."""
    return library_db.pack_count_in_library_folder(conn, folder_id) == 0 and not library_db.an_import_has_finished(
        conn, folder_id
    )


def _save(conn: sqlite3.Connection, tracker: ImportTracker, status: str, **kwargs) -> None:
    assert tracker.import_id is not None
    library_db.save_import(conn, tracker.import_id, stages_to_json(tracker.stages()), status=status, **kwargs)
    tracker.note_saved()


def _with_the_share(
    share: ShareWatch,
    conn: sqlite3.Connection,
    tracker: ImportTracker,
    library: library_folders.LibraryFolder,
    key: str,
    work: Callable,
    config: Config,
    cancel: threading.Event,
) -> Iterable[str]:
    """One stage of an adding with nobody at the screen: once the library
    is there, and again when the share went away during it, whatever the
    stage made of that. What it says, or nothing once stopped."""

    def away(why: str) -> None:
        logger.warning("adding “%s” waits for the library's folder: %s", library.label, why)
        library_folders.remember(conn, library, library_folders.FolderState(False, True, why))
        tracker.share_away = why
        tracker.told()

    def back() -> None:
        logger.info("the folder of “%s” is back, and the adding goes on", library.label)
        library_folders.remember(conn, library, library_folders.state(conn, library))
        tracker.share_away = ""
        # Its time left is taken from now.
        tracker.start_stage(key, carry=key in CARRIED_STAGES)
        tracker.told()

    with access_problems.watching(library.path, share.there):
        while share.wait(away, back):
            try:
                lines = work(config, tracker, share, conn)
            except Exception as e:
                if is_cancelled(cancel) or not share.went():
                    raise
                logger.warning("%s of “%s” was cut short: %s", STAGE_TITLES[key], library.label, e)
            else:
                if is_cancelled(cancel) or not share.went():
                    return lines
            logger.warning(
                "the folder of “%s” went away during %s, which begins again", library.label, STAGE_TITLES[key]
            )
            tracker.start_stage(key, carry=key in CARRIED_STAGES)
    return ()


#: What the result says of thumbnails that were not started. Started, it
#: says nothing of them: they have a line of their own in the task list.
_THUMBNAILS_SAID = {
    THUMBNAILS_PAUSED: "Thumbnails are paused, and will be drawn once they are resumed.",
    THUMBNAILS_HELD: "Thumbnails are paused for this library. Start them on the Libraries page.",
    THUMBNAILS_NO_ROOM: "Thumbnails did not start, because there is not enough free space where the database lives.",
}


def _result(conn: sqlite3.Connection, tracker: ImportTracker, folder_id: int, *, refreshed: bool, handed: str) -> str:
    """What a finished import leaves in the task list, a line each: the
    packs and models, what was changed, and what an admin has to know.
    Every stage's own lines were quoted there until then, the clean-up
    steps that changed nothing among them; the log has them
    (_log_stages)."""
    counts = {stage.key: dict(stage.counts) for stage in tracker.stages()}
    if refreshed:
        found = counts.get("discover", {})
        lines = ["Library refreshed." + (f" {discover_line(found)}" if "found" in found else "")]
    else:
        packs = library_db.pack_count_in_library_folder(conn, folder_id)
        models = library_db.model_count_in_library_folder(conn, folder_id)
        lines = [f"Library added: {_counted(packs, 'pack')} with {_counted(models, 'model')}."]
    changed = cleaning.steps_said(library_db.import_change_tallies(conn, tracker.import_id))
    if changed:
        lines.append("Changed: " + "; ".join(f"{title} ({said})" for title, said in changed) + ".")
    lines.extend(
        cleaning.refused_said(name.removeprefix(REFUSED), percent)
        for name, percent in counts.get("cleanup", {}).items()
        if name.startswith(REFUSED)
    )
    coverage = library_db.content_index_coverage(conn, folder_id)
    problems = coverage.packs - coverage.indexed_packs + sum(each.get(PROBLEMS, 0) for each in counts.values())
    if problems:
        lines.append(f"{_counted(problems, 'item')} could not be read or changed. The log says why.")
    if handed in _THUMBNAILS_SAID:
        lines.append(_THUMBNAILS_SAID[handed])
    return "\n".join(lines)


def _log_stages(tracker: ImportTracker, doing: str) -> None:
    """What each stage did, in the log: the task list gives only the result."""
    for stage in tracker.stages():
        if stage.lines:
            logger.info("%s: %s: %s", doing, stage.title, " ".join(stage.lines))


def hand_to_thumbnails(
    conn: sqlite3.Connection, tracker: ImportTracker, folder_id: int, start_thumbnails: Callable[[], str]
) -> str:
    """The Thumbnails stage: the library's new models handed to the
    thumbnail backfill's own slot, unless its thumbnails are held. What
    came of it, as `start_thumbnails` answers it."""
    library = library_folders.folder(conn, folder_id)
    held = library is not None and library.thumbnails_held_at is not None
    handed = THUMBNAILS_HELD if held else start_thumbnails()
    tracker.update(
        "thumbnails",
        status=BACKGROUND,
        started_at=_now_iso(),
        lines=(
            {
                THUMBNAILS_STARTED: "Rendering in the background, in the thumbnail backfill's own slot.",
                THUMBNAILS_RUNNING: "The thumbnail backfill was already running, and it reaches these packs too.",
                THUMBNAILS_PAUSED: "Thumbnails are paused, so the backfill was not started: "
                "resume it, and it renders these packs too.",
                THUMBNAILS_HELD: "Thumbnails are paused for this library: start them here when it is ready.",
                THUMBNAILS_NO_ROOM: "The thumbnails did not start: there is not enough free space where the "
                "database lives. Free some space there, then start them here.",
                THUMBNAILS_NOT_OWED: "Every model had its thumbnail already.",
            }[handed],
        ),
    )
    return handed


def run_library_import(
    config: Config,
    tracker: ImportTracker,
    *,
    cancel: threading.Event | None = None,
    start_thumbnails: Callable[[], str],
    started_by: int | None = None,
    folder_id: int | None = None,
    unattended: bool = False,
    draw_thumbnails: bool = True,
    renames: bool = False,
    cleanup: Iterable[str] = (),
    packs_checked: int = 0,
    checks: Iterable[CleanupCheck] = (),
    let_go: Callable[[], None] = lambda: None,
) -> str:
    """Run an import - or resume the last one, if it was paused, failed or cut
    off - and return its summary. `start_thumbnails` hands the thumbnails to
    the backfill's own slot and answers THUMBNAILS_STARTED, THUMBNAILS_RUNNING
    (one already going reaches these packs too, because it asks again when its
    list runs out) or THUMBNAILS_PAUSED (an admin paused them, and a hand-off
    does not override that). It is not called for a library whose thumbnails
    are held: the stage says THUMBNAILS_HELD and waits for the admin.

    Only ever called with no import running in this process, so a latest
    import still marked `running` was cut off - by a restart, a crash, a
    power cut - and is resumed like a paused one.

    Of the library `folder_id` names, or of the default one when it is None:
    discovery, the index and covers reach that library only, and its import
    is its own.

    A library's first reading - begun while it held no packs - stops after
    discovery in REVIEW, and goes on to the index only once an admin has
    answered it (library_db.review_import), as the same import. Started over
    one not yet answered, it raises ImportAwaitsReview.

    `unattended`: a library added with one press, its folder checked before
    the press, so a first reading goes on without a review. It is ready once
    its covers are chosen: viewers see it from then on, and its thumbnails,
    handed over at the end, may be drawn. One continued is what it was started
    as. `draw_thumbnails`, `cleanup` and `renames` are Settings' choices for
    new libraries as it was started, and act only on such a library:
    thumbnails not wanted are held, `cleanup` are the clean-up steps taken
    after the index, and `renames` has its packs renamed after them.
    `packs_checked` is how many packs the check before the press found: a
    folder found empty since then is a share that is not mounted, and is
    waited for.

    `checks` are the clean-up steps' looks the Clean-up checks stage runs
    (CleanupCheck), and `let_go` gives the library back to the folder movers
    and Run as the stages after Covers begin: the WebUI's release of the lock
    it took for the import, called at most once a stage and harmless twice."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
        if folder_id is None:
            default = library_folders.default_folder(conn, config)
            if default is None:
                raise library_folders.LibraryUnavailable(without_a_library(conn))
            folder_id = default.id
        # A forgotten library is walked again by its own import, and by
        # nothing else.
        library_db.clear_library_folder_forgotten(conn, folder_id)
        latest = library_db.latest_import(conn, folder_id)
        doing = "Refreshing" if library_db.an_import_has_finished(conn, folder_id) else "Adding"
        library = library_folders.folder(conn, folder_id)
        reads_prints = library is not None and print_archive.holds_prints(config, library.path)
        if latest is not None and latest["status"] == REVIEW and latest["reviewed_at"] is None:
            # The routes and the startup never get here; a start that did
            # would read the library again past its review.
            raise ImportAwaitsReview(
                "This library's first reading waits for your review: say whether it is the right "
                "library on the Libraries page."
            )
        continuing = latest is not None and latest["status"] in (RUNNING, PAUSED, FAILED, REVIEW)
        if continuing:
            stages = stages_from_json(latest["stages"])
            tracker.begin(latest["id"], stages, folder_id)
            review_wanted = bool(latest["review_wanted"]) and latest["reviewed_at"] is None
            unattended = bool(latest["unattended"])
            renames = bool(latest["rename_packs"])
            cleanup = tuple(filter(None, latest["cleanup_steps"].split(",")))
            packs_checked = latest["packs_checked"]
        else:
            stages = [StageState(key) for key, _ in STAGES]
            first = _wants_review(conn, folder_id)
            unattended = unattended and first
            cleanup = tuple(cleanup) if unattended else ()
            review_wanted = first and not unattended
            import_id = library_db.start_import(
                conn, stages_to_json(stages), started_by, folder_id,
                review_wanted=review_wanted, unattended=unattended,
                draw_thumbnails=draw_thumbnails, rename_packs=renames,
                cleanup_steps=cleanup, packs_checked=packs_checked if unattended else 0,
            )
            tracker.begin(import_id, stages, folder_id)
        _save(conn, tracker, RUNNING)
        # Only once it is running: an adding that failed and is in no line has
        # stopped, and a page drawn between the two said so again. A new one
        # left the line as it was recorded.
        library_db.leave_line(conn, folder_id)
        # Between stage boundaries the counts are written at most once a
        # minute (SAVE_EVERY_SECONDS), from this thread and connection -
        # as paused, once Pause has been pressed, so a timed save in the
        # last item cannot write `running` back over the admin's pause.
        tracker.on_save = lambda: _save(conn, tracker, PAUSED if tracker.pause_requested else RUNNING)
        tracker.told()

        cancel = cancel if cancel is not None else threading.Event()
        share = None
        if unattended and library is not None:
            share = ShareWatch(
                cancel, library.path,
                lambda: max(packs_checked, library_db.pack_count_in_library_folder(conn, folder_id)),
            )

        # Named here, not in a module-level tuple, so each stage is looked
        # up when the import runs - which is also what lets a test stand
        # one in.
        stopped_in = None
        for key, work in (
            ("discover", _discover),
            ("index", _index),
            ("cleanup", lambda config, tracker, cancel, conn: _cleanup(config, tracker, cancel, conn, cleanup)),
            ("names", _names),
            ("covers", _covers),
            ("prints", _prints),
            ("checks", lambda config, tracker, cancel, conn: _checks(config, tracker, cancel, conn, checks)),
            ("corrupted", _corrupted),
            ("colours", _colours),
        ):
            if key in LET_GO_STAGES:
                # Past the covers, on this leg or one before it.
                if unattended:
                    if library_db.mark_library_ready(conn, tracker.import_id):
                        tracker.told()
                let_go()
            if tracker.stage(key).status == DONE:
                continue
            if is_cancelled(cancel):
                break
            asked = {"prints": reads_prints, "cleanup": bool(cleanup), "names": unattended and renames}
            if not asked.get(key, True):
                # Not part of the print archive: nothing of it is a print.
                # Or no clean-up, or renaming, asked for. The page leaves
                # the stage out.
                tracker.update(key, status=DONE, started_at=_now_iso(), finished_at=_now_iso())
                continue
            tracker.start_stage(key, carry=continuing and key in CARRIED_STAGES)
            _save(conn, tracker, RUNNING)
            try:
                if share is None:
                    lines = work(config, tracker, cancel, conn)
                else:
                    lines = _with_the_share(share, conn, tracker, library, key, work, config, cancel)
            except Exception as e:
                tracker.update(key, status=FAILED, current=None, note=None, lines=(f"{type(e).__name__}: {e}",))
                _save(conn, tracker, FAILED, stopped_reason=f"{STAGE_TITLES[key]} failed: {e}")
                tracker.told()
                raise
            if is_cancelled(cancel):
                stopped_in = key
                tracker.update(key, current=None, lines=tuple(lines))
                break
            tracker.update(key, status=DONE, finished_at=_now_iso(), current=None, lines=tuple(lines))
            if key == "discover" and review_wanted:
                _save(conn, tracker, REVIEW)
                found = tracker.stage("discover").total or 0
                return (
                    f"Read {_counted(found, 'pack folder')}. Nothing is indexed until you say this is the right "
                    "library: its review is on the Libraries page."
                )
            _save(conn, tracker, RUNNING, index_finished=key == "index")

        if is_cancelled(cancel):
            if tracker.pause_requested:
                if stopped_in is not None:
                    tracker.update(stopped_in, status=PAUSED)
                _save(conn, tracker, PAUSED, stopped_reason="paused by an admin")
                return f"{doing} paused. Resume carries on from where it stopped."
            # Cancelled by a Restart: left `running`, with the stage it was
            # in still running, so the next start resumes it.
            _save(conn, tracker, RUNNING)
            return f"{doing} interrupted by a restart. It resumes when the server is back."

        handed = hand_to_thumbnails(conn, tracker, folder_id, start_thumbnails)
        _save(conn, tracker, "finished")
        _log_stages(tracker, f"{doing} “{library.label}”" if library is not None else doing)
        return _result(conn, tracker, folder_id, refreshed=doing == "Refreshing", handed=handed)
    finally:
        tracker.on_save = None
        conn.close()


#: Why intake is closed while there is no library at all, as a fresh
#: container starts.
NO_LIBRARY = "There is no library yet. Add one on the Libraries page first."
#: And while there are libraries, all set aside, as a restore on another
#: machine can leave them: the folder added at its new path would be a second
#: library beside the first.
ALL_SET_ASIDE = "Every library is set aside. Bring a library back, or add a new library, on the Libraries page."


def without_a_library(conn: sqlite3.Connection) -> str:
    """Which of the two it is, once no library is in use."""
    return ALL_SET_ASIDE if any(f.forgotten_at is None for f in library_folders.folders(conn)) else NO_LIBRARY


def intake_refusal(conn: sqlite3.Connection, config: Config | None = None) -> str | None:
    """Why pre-check and Run are refused right now, or None when they are not.
    Not until an import's content index stage has finished, so no download is
    judged against a partial index.

    Asked of every library that is not set aside, and the sentence names the
    one that closes it. Two cases close it. An import whose index stage has not
    finished - running, paused, failed, or cut off by a restart. And a library
    no import has ever indexed that holds packs no pass has read: an older
    library, adopted before there was an index. A library whose every pack is
    indexed some other way (`omnichest3d index`) is open, and so is an empty
    one. Before the libraries are recorded at all, the whole collection is
    asked as one. A forgotten library is not asked: its index was taken out on
    purpose, and one whose forget was cut off part-way holds packs no import
    will finish reading.

    With the `config`, a third case closes it: the default library - where a
    new pack goes when its category does not decide, and what every Library
    cell starts on - cannot be written now: read-only, or not there. A run
    would fail each such download at the move, half-way through, or file it
    into the empty mount point of a share that is not mounted. It opens again
    when the share is back or another library is made the default. With no
    library in use at all it stays closed (without_a_library) until one is
    added or brought back.
    """
    in_use = [f for f in library_folders.folders(conn) if f.set_aside_at is None]
    libraries = [(f.id, f.label) for f in in_use if f.forgotten_at is None] if in_use else [(None, None)]
    for folder_id, label in libraries:
        refusal = _library_refusal(conn, folder_id, label)
        if refusal is not None:
            return refusal
    if config is not None:
        default = library_folders.default_folder(conn, config)
        if default is None:
            return without_a_library(conn)
        return library_folders.refusal(conn, default, consequence=library_folders.NO_NEW_PACKS).sentence
    return None


def _library_refusal(conn: sqlite3.Connection, folder_id: int | None, label: str | None) -> str | None:
    named = f"“{label}”" if label else ""
    latest = library_db.latest_import(conn, folder_id)
    if latest is not None and latest["index_finished_at"] is None:
        # A refresh says so: its library was added before.
        refresh = folder_id is not None and library_db.an_import_has_finished(conn, folder_id)
        doing = "Refreshing" if refresh else "Adding"
        what = f"{doing} {named}" if named else f"{doing} the library"
        if latest["status"] == REVIEW:
            return (
                f"{named or 'The library'} waits for its review: say whether it is the right library "
                "on the Libraries page."
            )
        if latest["status"] == RUNNING:
            return (
                f"{named or 'The library'} is being processed. Prepare and Run will be enabled again "
                "as soon as the library Content index stage has finished."
            )
        if latest["status"] == PAUSED:
            return (
                f"{what} is paused before its Content index stage finished. "
                "Resume it, and Prepare and Run will be enabled again once that stage is done."
            )
        why = f" ({latest['stopped_reason']})" if latest["stopped_reason"] else ""
        return (
            f"{what} stopped before its Content index stage finished{why}. "
            "Resume it, and Prepare and Run will be enabled again once that stage is done."
        )
    if not library_db.an_import_has_indexed(conn, folder_id):
        unread = library_db.count_unindexed_packs(conn, folder_id)
        if unread:
            return (
                f"{named or 'This library'} has not been added yet: {unread} pack(s) have not been indexed, "
                "so Prepare could not tell a download already in the library from a new one. "
                "Add it first."
            )
    return None
