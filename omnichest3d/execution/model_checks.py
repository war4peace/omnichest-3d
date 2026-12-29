"""Checking the model files drawn before files were checked
(architecture.md, "Corrupted files").

The thumbnail backfill judges every STL, OBJ, 3MF and Blender file it reads
(rendering/integrity.py). The models that an old version drew were never
judged, so there is **a one-off check job** on the Libraries page, reading
each once: *Check them*, in the import's slot.

**It reads every one of a library's STLs, OBJs, 3MFs and Blender files with
a thumbnail or a recorded failure and no verdict**, several files at once,
each in a spawn worker of its own (rendering/model_reading.py, _Readers),
and draws nothing. One the backfill has yet to draw is left to it: the
backfill judges what it draws. **Stopped, it keeps what it read**: the
verdicts are its progress, so the next press - after a stop or a restart -
reads the rest. It holds no lock; a verdict is kept only while the model is
the file it read (library_db.record_reading). What it writes to a library
is one thing: once it has read, the previews this tool drew of the models
found corrupted go from the share (execution/model_previews.py), each a
line in the deletions log.

**A thumbnail drawn wrong is let go** (library_db.redraw_model), so the
backfill draws it again, and writes over its `_img_` preview: a model found
damaged or cut short, or a binary STL holding believable records past its
header's count, or a text STL holding several solids, whose thumbnail was
drawn before DRAWN_RIGHT_SINCE. So is one the 3D view judged damaged or cut
short on its first opening, which the job does not read again.

Not read, and counted: a file gone since the library was read, one that has
changed (left for the next reading, which judges it again), one the share
will not let be read, and an OBJ larger than one render may hold - read
whole, as the backfill would refuse it. Each is recorded as passed over
(library_db.record_passed_over), with the library's reading it was found
under, and neither the job nor the Libraries page's count asks for it again
until the library is read again: a press would pass over it again, and the
line would never go. A reading is an import of the library from the
Libraries page, its library_imports row; a Refresh or a run is not one. A
model whose file a reading finds changed loses that record with its
pictures (library_db.model_file_changed): it is judged as it is drawn
again, or offered again if that judges nothing.

**A library that goes away part-way stops the check**: a file not there,
refused or not read is one the library is asked about again
(library_folders.read_refusal), and when the library is not there - its
share unmounted, leaving an empty folder - the check stops with its
sentence, as a Stop does: what it read is kept, and nothing is written of
the model in hand or of the reads still running. One file gone from a
library still there is passed over, as before.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import access_problems, library_db, library_folders, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import TEXT_STL_WEIGHT, Config, mesh_size_weight, render_cost_bytes
from omnichest3d.execution import drawing_turn, model_previews
from omnichest3d.execution.thumbnailing import RENDER_SECONDS_PER_MB, RENDER_TIME_FLOOR_SECONDS
from omnichest3d.rendering.integrity import CUT_SHORT, DAMAGED, Verdict
from omnichest3d.rendering.model_reading import CHECKED_EXTS, Reading, read_model
from omnichest3d.rendering.stl_thumbnail import is_text_stl

logger = logging.getLogger(__name__)

#: The import slot's job that reads them.
CHECK_ACTION = "models_checking"

#: Before these moments, an old version drew such files wrongly: a
#: damaged file's sound part, a text STL's whole facets and every solid,
#: and a binary STL's records past its count. A thumbnail drawn before
#: shows shards or part of such a file.
DRAWN_RIGHT_SINCE = "2026-10-29T21:13:46+00:00"

#: The verdicts whose files were drawn wrong before DRAWN_RIGHT_SINCE.
REDRAWN_KINDS = (DAMAGED, CUT_SHORT)

#: Verdicts written at a time, at the most, and how many seconds may
#: pass before those in hand are: short transactions, few of them.
_BATCH = 64
_BATCH_SECONDS = 2.0


class CheckRefused(RuntimeError):
    """The check cannot start: the sentence says why."""


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


@dataclass
class Checked:
    """What a check did, so far and in the end."""

    total: int = 0
    visited: int = 0
    corrupted: int = 0
    corrupted_packs: set[int] = field(default_factory=set)
    #: Thumbnails let go, to be drawn again.
    redrawn: int = 0
    #: Previews this tool drew of models found corrupted, removed.
    previews_removed: int = 0
    gone: int = 0
    #: Changed since the library was read: left for its next reading.
    changed: int = 0
    too_large: int = 0
    #: Read, and not judged: no reader could make anything of it.
    unreadable: int = 0
    finished: bool = False
    #: The library's sentence, when it went away part-way.
    refusal: str | None = None
    #: The model last read, by its path in its pack: what a refresh's Corrupted
    #: files stage logs.
    last: str | None = None
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        """What it read, what it found, and what it left and why."""
        lines = []
        if self.refusal is not None:
            lines.append(
                f"Stopped after {self.visited:,} of {_plural(self.total, 'model', 'models')}: {self.refusal} "
                "What it checked is kept, and Check them checks the rest once the library is back."
            )
        elif not self.finished:
            lines.append(
                f"Stopped after {self.visited:,} of {_plural(self.total, 'model', 'models')}; "
                "what it checked is kept, and Check them checks the rest."
            )
        elif not self.total:
            lines.append("Every model drawn in this library had been checked already.")
        else:
            lines.append(f"Checked {_plural(self.total, 'model', 'models')}.")
        if self.corrupted:
            # Of the ones it read: the page's line above counts every one.
            packs = _plural(len(self.corrupted_packs), "pack", "packs")
            verb = "is" if self.corrupted == 1 else "are"
            lines.append(f"{self.corrupted:,} of them, in {packs}, {verb} corrupted.")
        elif self.visited:
            lines.append("None of them is corrupted.")
        if self.redrawn:
            lines.append(
                f"{_plural(self.redrawn, 'thumbnail was', 'thumbnails were')} drawn wrong "
                "and will be drawn again."
            )
        if self.previews_removed:
            lines.append(
                f"{_plural(self.previews_removed, 'preview', 'previews')} drawn of a corrupted model "
                f"{'was' if self.previews_removed == 1 else 'were'} removed from the share."
            )
        if self.changed:
            lines.append(
                f"{_plural(self.changed, 'file', 'files')} had changed since the library was read, "
                "and will be checked when it is read again."
            )
        if self.gone:
            lines.append(f"{_plural(self.gone, 'file was', 'files were')} no longer there.")
        if self.too_large:
            lines.append(f"{_plural(self.too_large, 'file is', 'files are')} too large to read here.")
        if self.unreadable:
            lines.append(f"{_plural(self.unreadable, 'file', 'files')} could not be read.")
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


def to_check(conn: sqlite3.Connection, folder_id: int) -> int:
    """How many of the library's models the job has still to read."""
    return library_db.count_models_to_check(conn, folder_id, CHECKED_EXTS)


def check_drawn_models(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Checked], None] | None = None,
    in_process: bool = False,
) -> Checked:
    """Judge each of the library's models drawn before files were checked,
    and let go of the thumbnails drawn wrong. Refused with CheckRefused
    when the library cannot be read, at the start or part-way: then what
    was read is kept, and the sentence says how far the check got.
    `in_process` reads in this process rather than a worker, for the
    tests."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        config = settings.apply(config, conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise CheckRefused("There is no such library.")
        refusal = library_folders.read_refusal(conn, library)
        if refusal is not None:
            raise CheckRefused(refusal)
        result = Checked()
        reading_id = library_db.latest_reading_id(conn, folder_id)
        for model_id in library_db.judged_drawn_before(conn, folder_id, REDRAWN_KINDS, DRAWN_RIGHT_SINCE):
            with conn:
                result.redrawn += library_db.redraw_model(conn, model_id)
        models = library_db.models_to_check(conn, folder_id, CHECKED_EXTS)
        result.total = len(models)
        if on_progress is not None:
            on_progress(result)
        with drawing_turn.reading(), _Readers(in_process, cancel, READERS) as readers:
            result.finished = _check(conn, config, models, readers, result, on_progress, reading_id, library)
        if result.refusal is None:
            result.previews_removed = model_previews.remove_corrupted_previews(conn, folder_id, "Check them")
    finally:
        conn.close()
    result.access.log_summary("the library")
    logger.info(
        "checked %d of %d models drawn before files were checked: %d corrupted, %d thumbnail(s) to draw again",
        result.visited,
        result.total,
        result.corrupted,
        result.redrawn,
    )
    if result.refusal is not None:
        # A failure on the page and in the helpers' menus, as a refusal at
        # the start is: the check could not finish, and nobody stopped it.
        raise CheckRefused(result.summary())
    return result


@dataclass(frozen=True)
class _Read:
    model_id: int
    size_bytes: int
    verdict: Verdict
    #: Its thumbnail is let go when drawn before DRAWN_RIGHT_SINCE.
    redraw: bool


@dataclass(frozen=True)
class _Passed:
    """A model passed over, unjudged: library_db.PASSED_REASONS says why."""

    model_id: int
    size_bytes: int
    reason: str
    #: The file and what the share said, for one it refused.
    path: Path | None = None
    problem: OSError | None = None


def _check(
    conn: sqlite3.Connection,
    config: Config,
    models: list[sqlite3.Row],
    readers: _Readers,
    result: Checked,
    on_progress: Callable[[Checked], None] | None,
    reading_id: int = 0,
    library: library_folders.LibraryFolder | None = None,
) -> bool:
    """Every model's verdict - or why it was passed over - as its read
    ends, written in short batches from this thread alone. False when a
    Stop came, or the library went away (result.refusal): what was read
    is written first."""
    batch: list[_Read | _Passed] = []
    written_at = time.monotonic()

    def flush() -> None:
        if batch:
            with conn:
                for read in batch:
                    if isinstance(read, _Passed):
                        library_db.record_passed_over(
                            conn, read.model_id, read.size_bytes, read.reason, reading_id
                        )
                        continue
                    if not library_db.record_reading(conn, read.model_id, read.size_bytes, tuple(read.verdict)):
                        continue
                    if read.redraw and library_db.thumbnail_drawn_before(conn, read.model_id, DRAWN_RIGHT_SINCE):
                        result.redrawn += library_db.redraw_model(conn, read.model_id)
            batch.clear()

    for model, read in readers.outcomes(config, models):
        if result.refusal is not None:
            # Reads in hand when the library went: of no file it holds.
            continue
        if isinstance(read, _Passed) and read.reason in _ASK_THE_LIBRARY and library is not None:
            refusal = library_folders.read_refusal(conn, library)
            if refusal is not None:
                logger.warning("the check stopped: %s", refusal)
                result.refusal = refusal
                readers.halt()
                continue
        _count(result, read)
        result.visited += 1
        result.last = model["relative_path"]
        batch.append(read)
        if isinstance(read, _Read) and read.verdict.corrupted:
            result.corrupted += 1
            result.corrupted_packs.add(model["pack_id"])
            logger.info("model %s (%s): corrupted, %s", model["id"], model["relative_path"], read.verdict.describe())
        if len(batch) >= _BATCH or time.monotonic() - written_at >= _BATCH_SECONDS:
            flush()
            written_at = time.monotonic()
        if on_progress is not None:
            on_progress(result)
    flush()
    return not readers.stopped and result.refusal is None


#: The outcomes after which the library is asked whether it is still
#: there: a share that goes leaves its files absent, or refused, or cut
#: off mid-read.
_ASK_THE_LIBRARY = ("gone", "refused", "unreadable")


def _count(result: Checked, read: _Read | _Passed) -> None:
    """What a model passed over adds to the check's counts."""
    if not isinstance(read, _Passed):
        return
    if read.reason == "refused":
        result.access.add(read.path, read.problem, doing="checking a model file")
    elif read.reason == "gone":
        result.gone += 1
    elif read.reason == "changed":
        result.changed += 1
    elif read.reason == "too_large":
        result.too_large += 1
    else:
        result.unreadable += 1


def _read_one(config: Config, model: sqlite3.Row, reader: _Reader) -> _Read | _Passed:
    """One model's verdict, or why it was passed over: a file not read, or
    not judged. Runs in a reader's thread, and so changes nothing but
    what it returns; ReadStopped when a Stop reached the read."""
    path = Path(model["stl_out_path"]) / model["relative_path"]

    def passed(reason: str) -> _Passed:
        return _Passed(model["id"], model["size_bytes"], reason)

    try:
        size = os.stat(path).st_size
    except OSError as exc:
        if access_problems.is_absent(exc):
            return passed("gone")
        return _Passed(model["id"], model["size_bytes"], "refused", path, exc)
    if size != model["size_bytes"]:
        return passed("changed")
    ext = model["ext"].lower()
    limit = config.model_limit() if ext == "obj" else 0  # measured now
    if limit and render_cost_bytes(ext, size) > limit:
        return passed("too_large")
    reading = reader.read(path, ext, size)
    if reading is None or reading.verdict is None:
        return passed("unreadable")
    verdict = reading.verdict
    redraw = verdict.kind in REDRAWN_KINDS or reading.past_count or reading.several_solids
    return _Read(model["id"], size, verdict, redraw)


#: How many files the check reads at once, each in a worker of its own:
#: measured best on a library on one disk (see _Readers).
READERS = 4


def _read_cost(model: sqlite3.Row) -> int:
    """What reading the model's file holds in memory, in config.
    render_cost_bytes' units: an OBJ and a large text STL are read whole,
    as to draw them; a binary STL, a 3MF and a Blender file a chunk or a
    block at a time, and a small text STL is small - none of those is
    worth counting."""
    ext = model["ext"].lower()
    size = model["size_bytes"]
    if ext == "obj":
        return render_cost_bytes(ext, size)
    if ext == "stl" and size >= TEXT_STL_CHECKED_FROM_BYTES:
        if is_text_stl(Path(model["stl_out_path"]) / model["relative_path"]):
            return int(size * TEXT_STL_WEIGHT)
    return 0


#: The size from which an STL is asked whether it is text, as the
#: backfill asks (thumbnailing.TEXT_STL_CHECKED_FROM_BYTES).
TEXT_STL_CHECKED_FROM_BYTES = 256_000_000


class _Readers:
    """The check's readers: READERS of them, each a _Reader with a worker
    of its own, handed the models in path order and handing back each one's
    outcome as its read ends - or, in this process for the tests, one
    reader, in turn.

    One reader read 132-146 MB/s at a fifth of a core: the check waits on
    the share, not on this machine. Measured on a library on one disk, over
    15 GB of the files still to check for each, read-only, the files in
    path order:

    | Readers | MB/s | Files/s (average file) |
    |---|---|---|
    | 1 | 139 | 4.6 (30 MB) |
    | 2 | 135 | 10.1 (13 MB) |
    | 4 | 210, 176, 182 | 13.5 (16 MB), 19.2 (9 MB), 9.6 (19 MB) |
    | 8 | 204, 165, 151 | 24.7 (8 MB), 7.5 (22 MB), 17.4 (9 MB) |
    | 16 | 181 | 11.6 (16 MB) |

    Four overlap the waits each file has - an open over NFS, a seek - and
    keep the disk busy; more make the one disk jump between them, and four
    beat eight on both pairs measured side by side. Spread across packs
    rather than in path order, four and eight read 172 MB/s: on one disk,
    that is seeks. One pass each, on a shared server: indicative, not a
    benchmark. A 725 MB text STL, read whole, peaked at 0.5 GB against its
    estimate of 1.1.

    Each keeps what a single reader did: a worker that dies or runs out of
    its time costs its own file alone, and a Stop reaches every read in
    hand within half a second. What the reads hold in memory at once
    (_read_cost) stays within what one render may use, measured as each
    read is handed out (config.model_limit), the most a single reader held:
    the next model waits for the reads before it to end when it does not
    fit beside them, and is read alone when it does not fit at all."""

    def __init__(
        self,
        in_process: bool,
        cancel: threading.Event | None,
        count: int,
        work: Callable[[str, str], object] | None = None,
    ) -> None:
        self.count = 1 if in_process else max(1, count)
        self._cancel = cancel
        # The check's own halt(): it ends every read, as a Stop does.
        self._halted = threading.Event()
        self._readers = [_Reader(in_process, cancel, self._halted, work) for _ in range(self.count)]
        #: Whether a Stop or halt() ended the reading.
        self.stopped = False

    def _asked_to_stop(self) -> bool:
        return is_cancelled(self._cancel) or self._halted.is_set()

    def halt(self) -> None:
        """Read nothing more: the library went away. The reads in hand
        end as a Stop ends them, and outcomes() hands back what they had
        read, for the caller to leave."""
        self._halted.set()

    def __enter__(self) -> _Readers:
        return self

    def __exit__(self, *exc: object) -> None:
        for reader in self._readers:
            reader.__exit__(*exc)

    def outcomes(self, config: Config, models: list[sqlite3.Row], read_one=None):
        """(model, outcome) for each model as its read ends. On a Stop it
        ends once the reads in hand have, those read handed back first,
        and `stopped` is set: a model whose read the Stop reached is
        neither judged nor passed over, and is read next time.
        `read_one(config, model, reader)` is what is done with each, the
        check's _read_one unless another reading of the files, the
        colours' (execution/colour_reading.py), gives its own."""
        read_one = read_one or _read_one
        if self.count == 1:
            yield from self._in_turn(config, models, read_one)
            return
        idle = list(self._readers)
        in_hand: dict = {}
        held = 0
        waiting = iter(models)
        following: tuple[sqlite3.Row, int] | None = None
        with ThreadPoolExecutor(self.count, thread_name_prefix="check-reader") as threads:
            while True:
                if self._asked_to_stop():
                    self.stopped = True
                while idle and not self.stopped:
                    if following is None:
                        model = next(waiting, None)
                        if model is None:
                            break
                        following = (model, _read_cost(model))
                    model, cost = following
                    # Measured as each read is about to be handed out. What
                    # the reads in hand have taken is out of the memory free
                    # now and counted again in `held`: the cautious way.
                    budget = config.model_limit() if in_hand else 0
                    if budget and held + cost > budget:
                        break
                    reader = idle.pop()
                    in_hand[threads.submit(read_one, config, model, reader)] = (model, cost, reader)
                    held += cost
                    following = None
                if not in_hand:
                    return
                done, _ = wait(in_hand, return_when=FIRST_COMPLETED)
                for future in done:
                    model, cost, reader = in_hand.pop(future)
                    held -= cost
                    idle.append(reader)
                    try:
                        outcome = future.result()
                    except ReadStopped:
                        self.stopped = True
                        continue
                    yield model, outcome

    def _in_turn(self, config: Config, models: list[sqlite3.Row], read_one):
        reader = self._readers[0]
        for model in models:
            if self._asked_to_stop():
                self.stopped = True
                return
            try:
                outcome = read_one(config, model, reader)
            except ReadStopped:
                self.stopped = True
                return
            yield model, outcome


#: How often the reader looks for a Stop while a file is being read, the
#: render loop's own poll.
_READ_POLL_SECONDS = 0.5


class ReadStopped(Exception):
    """A Stop reached the file being read: the check ends, and that file
    is neither judged nor passed over."""


def read_time_limit(size_bytes: int, ext: str) -> float:
    """Seconds one file may take to read, the backfill's own clock for a
    render: ten minutes plus five seconds per MB of the mesh the file
    holds (config.mesh_size_weight)."""
    return RENDER_TIME_FLOOR_SECONDS + size_bytes * mesh_size_weight(ext) / 1e6 * RENDER_SECONDS_PER_MB


class _Reader:
    """One of the check's readers (_Readers): one file at a time in a spawn
    worker of its own, kept for the whole check - or in this process, for
    the tests. A worker that dies on a file - its memory taken, a reader
    crashed - costs that file its verdict, and the next file gets a new
    worker; so does one that runs out of the file's time (a reader that
    hangs on a pathological file would hold the check for good, and its
    Stop with it), killed by this parent as the render loop kills a render
    over its limit. A Stop is looked for every half second while a file is
    read, and ends the read."""

    def __init__(
        self,
        in_process: bool,
        cancel: threading.Event | None = None,
        halted: threading.Event | None = None,
        work: Callable[[str, str], object] | None = None,
    ) -> None:
        self._in_process = in_process
        self._cancel = cancel
        #: _Readers.halt(): the library went away.
        self._halted = halted
        #: What the worker does with a file, `work(path, ext)`: the check
        #: reads it whole (read_model); the Colours stage reads its colours.
        self._work = work or read_model
        self._pool: ProcessPoolExecutor | None = None

    def __enter__(self) -> _Reader:
        return self

    def __exit__(self, *exc: object) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)

    def read(self, path: Path, ext: str, size_bytes: int) -> Reading | None:
        if self._in_process:
            return self._work(str(path), ext)
        if self._pool is None:
            self._pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
        deadline = time.monotonic() + read_time_limit(size_bytes, ext)
        try:
            future = self._pool.submit(self._work, str(path), ext)
            while True:
                left = deadline - time.monotonic()
                try:
                    return future.result(timeout=max(0.0, min(_READ_POLL_SECONDS, left)))
                except TimeoutError:
                    if is_cancelled(self._cancel) or is_cancelled(self._halted):
                        why = "on request" if is_cancelled(self._cancel) else "with the check"
                        logger.info("%s: stopped %s while it was being read", path, why)
                        self._kill()
                        raise ReadStopped from None
                    if left <= 0:
                        logger.warning(
                            "%s: not read within %d seconds, its worker killed; it is not judged",
                            path,
                            read_time_limit(size_bytes, ext),
                        )
                        self._kill()
                        return None
        except BrokenProcessPool:
            logger.warning("%s: the reader's worker died on it; it is not judged", path)
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
            return None

    def _kill(self) -> None:
        """The worker killed and the pool let go; the next file gets a new
        one. The processes are reached as webui/mesh_export does: there is
        no public way, and a Python that moves them leaves the worker to
        finish on its own."""
        pool, self._pool = self._pool, None
        if pool is None:
            return
        for process in list(getattr(pool, "_processes", {}).values()):
            with contextlib.suppress(Exception):
                process.kill()
        pool.shutdown(wait=False, cancel_futures=True)
