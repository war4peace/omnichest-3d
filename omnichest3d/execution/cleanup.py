"""The library cleanup pass: the one component that changes `stl_out`
after a pack is already in it.

Everything the intake pipeline knows how to normalize, it applies on the
way in and nowhere else. That is fine for a library this tool built, and it
is not fine for the library this tool exists for - a library sorted by
hand, which arrived by hand and carries whatever shape it arrived with. [A
library cleanup component] holds the full list of what such a pass had to
handle, all of it shipped: redundant wrapper folders, nested empty folders,
un-extracted nested archives, name normalization - and macOS metadata. This
module does two passes: macOS metadata, which went first, and file dates
set in the future (`_correct_future_timestamps`).

**Why macOS metadata went first.** It is the one item on that list whose
removal cannot rename a single path. Every other pass moves files, and
`models.relative_path` is the key reconcile diffs on, so a move made every
model in the pack look simultaneously removed and added - measured at 111
models and 76 rendered thumbnails on one real case, and catastrophic across
the 2,432 wrappers the real library would offer. This pass deletes only
files that were never `models` rows in the first place
(`execution/pack_scan.py` filters them out), so the database consequence is
small enough to get exactly right before the hard passes are built on top
of it.

Reconcile's resync keeps the row of a model moved inside its pack, when its
name and size are one file's on each side - what a wrapper pass needs. A
pass that moves two files of one name and size still has to rename their
rows itself.

**Reconcile and cleanup are deliberately two components, not one.**
`execution/reconcile.py`'s first invariant is that it never changes the
disk, and that is what makes it safe to run at any time, from a WebUI
button, unattended. This module is its mirror image: it changes the disk
and keeps the database in step behind it. Folding them together would
cost reconcile the property that makes it useful.

Three things follow from that, and all three are load-bearing:

1. **Dry run is the default.** `stl_out` is the permanent library and the
   standing project rule is that data there is not deleted without
   approval. `--apply` is that approval, given per invocation. Reconcile's
   flag runs the other way round (`--dry-run` opts in) because reconcile
   cannot destroy anything; this one can.

2. **No run state, ever** - no `write_run_meta`, no current-run pointer,
   for the same reason reconcile writes none: a pointer would make a
   cleanup cut off look like a run cut off, for the next start to tidy up
   (`execution/cut_off_run.py`). A journal IS
   written, because deletions inside `stl_out` are worth a durable
   record, and it is unreachable by `execution/cut_off_run.py` precisely
   because there is no meta file to go with it (`cut_off_run.tidy` raises
   on a missing one before it ever opens a journal).

3. **Resumability is idempotence, not a checkpoint file.** The sweep
   asks one question of every file and removes the ones that answer yes,
   so a pass interrupted halfway leaves a library that is simply
   half-clean, and re-running finishes the job. What a re-run costs is
   the walk, not the work - and the walk over the real 1M-file library
   is the cost this pass has anyway. A checkpoint would buy back that
   one walk at the price of a second source of truth about what is
   already clean, which is a bad trade until a pass exists that cannot
   be re-run cheaply.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from itertools import chain
from pathlib import Path
from typing import Protocol

from omnichest3d import access_problems, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import future_dates
from omnichest3d.execution.journal import JournalWriter
from omnichest3d.execution.macos_leftovers import keep_row_after_sweep
from omnichest3d.execution.reconcile import iter_pack_dirs
from omnichest3d.macos_metadata import StripResult, is_macos_metadata_path, strip_macos_metadata
from omnichest3d.paths import ensure_within

logger = logging.getLogger(__name__)


class _LazyJournal:
    """A `JournalWriter` that does not create its file until there is
    something to put in it.

    An empty journal is not harmless bookkeeping. `runs/` is where a
    later reader looks for evidence of what a pass did, and a zero-byte
    file there claims a pass ran and is indistinguishable from one that
    ran and died before its first write. Against a library that is
    already clean - which, once this has been run once, is every library
    - a cleanup writes nothing at all, so that is the common case and
    not the corner one.
    """

    def __init__(self, config_path: Path, run_id: str):
        self._config_path = config_path
        self._run_id = run_id
        self._writer: JournalWriter | None = None

    def append(self, *args, **kwargs) -> None:
        if self._writer is None:
            self._writer = JournalWriter(self._config_path, self._run_id)
        self._writer.append(*args, **kwargs)

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()


# A day, not a second: the Extensions and dates step's own tolerance
# (execution/future_dates.py says why).
_FUTURE_TOLERANCE_SECONDS = future_dates.TOLERANCE_SECONDS


@dataclass(frozen=True)
class TimestampResult:
    entries_corrected: int = 0
    # The mtime everything was set TO, readable, so the journal records
    # what was written and not only how much.
    corrected_to: str = ""
    # Whether the PACK FOLDER was one of them, which is the only case
    # with a database consequence - see reconcile's
    # _accepted_at_from_mtime.
    pack_dir_corrected: bool = False
    #: Of them, how many were given today's date: the share lets only
    #: their owner choose one (future_dates.set_date).
    today: int = 0

    @property
    def empty(self) -> bool:
        return self.entries_corrected == 0

    def describe(self) -> str:
        entries = "entry" if self.entries_corrected == 1 else "entries"
        today = f", {self.today} of them to today: the share lets only their owner choose a date" if self.today else ""
        return f"future timestamps corrected: {self.entries_corrected} {entries}, set to {self.corrected_to}{today}"


def _correct_future_timestamps(
    conn: sqlite3.Connection, pack_dir: Path, existing: sqlite3.Row | None, *, dry_run: bool, now: float
) -> TimestampResult:
    """Drags any mtime dated after today back to a date the pack itself
    already contains: the Extensions and dates step's rule
    (execution/future_dates.py), from a walk, since the terminal's pass
    also cleans a pack the database has no row for yet.

    Measured in one library: **2,262 files** dated between 2038 and 6666, across 7 packs,
    `_Warhammer` holding 2,172 of them. Not a joke, mostly - the dates are scattered over 2038,
    2039, 2041, 2065, 2090 and 2098, which is what garbage timestamps surviving an extraction look
    like rather than what someone typing 6666 looks like, though one pack does contain that too.

    **What it sets them to: the newest sane date of the pack's files**,
    as the content index keeps them where the pack has rows (the walk
    would count the tool's own `_img_` previews), then the day the pack
    came into the library, then the moment of the sweep. Files, not folders: a folder's date moves whenever anything
    in it is added or removed - this very pass's sweep moves it - so it
    says when the folder was last touched, not how old the pack is. "Now"
    is the obvious choice and is wrong for the case that matters - a
    DIRECTORY's mtime becomes `packs.accepted_at`, so stamping it with
    now takes a pack from forty years too new to zero days old, which is
    the same defect facing the other way.

    **A file the content index read keeps its row in step**
    (`library_db.set_indexed_mtime`): otherwise every later pass would
    take it for a changed file.

    Best-effort per entry, like the macOS sweep beside it: an entry whose mtime cannot be written is
    skipped and not counted, so the number reported is what actually changed. **A link is left
    out**, as the step leaves it: neither a file nor a folder of the pack, and its date is no date
    the pack's content has.
    """
    cutoff = now + _FUTURE_TOLERANCE_SECONDS
    future: list[tuple[Path, os.stat_result]] = []
    newest_sane = 0.0
    # The pack directory itself is included deliberately: it is the one
    # entry here with a database consequence, and rglob does not yield
    # the root it is called on.
    for path in chain([pack_dir], pack_dir.rglob("*")):
        try:
            found = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(found.st_mode):
            continue
        if found.st_mtime > cutoff:
            future.append((path, found))
        elif stat.S_ISREG(found.st_mode) and found.st_mtime > newest_sane:
            newest_sane = found.st_mtime

    if not future:
        return TimestampResult()

    # The index's own answer where the pack has one, as the step's: the
    # walk counts the tool's `_img_` previews among the files, and they
    # are dated the day they were drawn.
    indexed = (
        library_db.newest_dated_before(conn, existing["id"], int(cutoff * 1e9)) if existing is not None else None
    )
    accepted = future_dates.accepted_ns(existing["accepted_at"]) if existing is not None else None
    if indexed is not None:
        target = indexed / 1e9
    elif newest_sane:
        target = newest_sane
    else:
        target = accepted / 1e9 if accepted is not None else now
    rows = library_db.pack_file_stamps(conn, existing["id"]) if existing is not None and not dry_run else {}
    corrected = today = 0
    pack_dir_corrected = False
    for path, found in future:
        given_today = False
        if not dry_run:
            try:
                given_today = future_dates.set_date(path, int(target * 1e9))
            except OSError:
                continue
            today += given_today
            row = rows.get(path.relative_to(pack_dir).as_posix())
            if row is not None and library_db.as_indexed(found, *row):
                try:
                    library_db.set_indexed_mtime(
                        conn, existing["id"], path.relative_to(pack_dir).as_posix(), *row, path.lstat().st_mtime_ns
                    )
                except OSError:
                    pass
        corrected += 1
        # Given today's date, the folder keeps the moment reconcile adopted
        # it at, which is nearer the truth than today.
        pack_dir_corrected = pack_dir_corrected or (path == pack_dir and not given_today)

    return TimestampResult(
        entries_corrected=corrected,
        corrected_to=datetime.fromtimestamp(target, tz=timezone.utc).isoformat(),
        pack_dir_corrected=pack_dir_corrected,
        today=today,
    )


class CleanupOutcome(str, Enum):
    CLEANED = "cleaned"
    UNCHANGED = "unchanged"
    FAILED = "failed"


@dataclass
class CleanupResult:
    run_id: str = ""
    dry_run: bool = True
    packs_scanned: int = 0
    # (pack name, what the sweep removed) for every pack that had any.
    # Named rather than counted, unlike reconcile's cover totals: a pack
    # this pass deleted files out of is exactly what an operator wants
    # to read back, and the set is small by construction - the whole
    # point is that most packs are already clean.
    cleaned: list[tuple[str, StripResult]] = field(default_factory=list)
    files_removed: int = 0
    dirs_removed: int = 0
    bytes_removed: int = 0
    # `models` rows an older run recorded for a file this pass removed.
    # Zero against a library the current pipeline built - pack_scan has
    # filtered these out - and not zero against one adopted from before
    # that, which is the case this exists for.
    model_rows_removed: int = 0
    # (pack name, what the timestamp pass did) for every pack holding an
    # mtime dated after today. Kept apart from `cleaned` because the two
    # passes answer to different numbers - files removed versus entries
    # rewritten - and one total would report neither.
    retimed: list[tuple[str, TimestampResult]] = field(default_factory=list)
    timestamps_corrected: int = 0
    # Folders this pass could not list, each logged with its reason
    # (architecture.md, "Library permissions") - and so not swept.
    access: access_problems.Tally = field(default_factory=access_problems.Tally)
    # Packs whose stl_out_path has no `packs` row yet. Swept anyway (the
    # junk is junk either way), reported because a later reconcile is
    # what will adopt them, and it will adopt the cleaned tree.
    not_yet_adopted: list[str] = field(default_factory=list)
    # Packs with no real FILE left once the sweep has run - what remains
    # is at most a skeleton of empty folders, and in every real case
    # checked, not even that. Seven exist in the real library, holding
    # 118 files between them: five are a folder tree carrying nothing but
    # `.DS_Store`, and two add a `__MACOSX` shadow beside a real-named
    # folder whose files never arrived. Downloads that half-failed years
    # ago and have looked like packs ever since.
    #
    # Reported, never deleted: removing a pack FOLDER from stl_out is a
    # different and much larger decision than removing junk from inside
    # one, and reconcile does not delete a `packs` row either.
    left_empty: list[str] = field(default_factory=list)
    unchanged: int = 0
    failures: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # Libraries not cleaned, one line each: not there, or read-only - a
    # sweep can remove nothing from a library it may not write.
    libraries_not_cleaned: list[str] = field(default_factory=list)


class CleanupProgress(Protocol):
    """Optional live-progress callback, the same shape as
    execution.reconcile.ReconcileProgress."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def unit_started(self, index: int, total: int, name: str) -> None: ...
    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, outcome: str
    ) -> None: ...


def cleanup_library(
    config: Config, on_progress: CleanupProgress | None = None, *, dry_run: bool = True
) -> CleanupResult:
    """Sweeps macOS metadata out of every pack in the library, and keeps
    the database in step with what it removed - library by library, and
    only those that are there and may be written.

    `dry_run=True` - the default, see this module's docstring - walks and
    counts and writes nothing, to neither the disk, the database, nor the
    journal.
    """
    run_id = f"cleanup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    result = CleanupResult(run_id=run_id, dry_run=dry_run)

    conn = library_db.connect(config.database_path)
    journal: _LazyJournal | None = None
    try:
        library_db.initialize_schema(conn)
        walkable, result.libraries_not_cleaned = library_folders.to_walk(conn, config, writes=not dry_run)
        writable = []
        for library, found in walkable:
            if found.read_only:
                result.libraries_not_cleaned.append(f"{library.label}: read-only")
            else:
                writable.append(library)

        if on_progress is not None:
            on_progress.scan_started()
        pack_dirs: list[tuple[Path, Path]] = []
        for library in writable:
            found_dirs, skipped = iter_pack_dirs(library.path, result.access)
            named = f"{library.label}: " if len(writable) > 1 else ""
            result.skipped.extend(named + note for note in skipped)
            pack_dirs.extend((library.path, pack_dir) for pack_dir in found_dirs)
        total = len(pack_dirs)
        result.packs_scanned = total
        if on_progress is not None:
            on_progress.scan_finished(total)

        # A dry run gets no journal at all, and a real pass gets one
        # that only comes into existence if it sweeps something. Both
        # halves of that are the same rule: a journal file on disk means
        # a change was made.
        if not dry_run:
            journal = _LazyJournal(config.config_path, run_id)

        # One clock reading for the whole pass, not one per pack. A pass
        # over a million files takes minutes, and a cutoff that crept
        # forward as it ran would make "is this in the future" depend on
        # how far down the library a pack happened to sit.
        now = time.time()

        for index, (library_root, pack_dir) in enumerate(pack_dirs):
            if on_progress is not None:
                on_progress.unit_started(index, total, pack_dir.name)
            start = time.monotonic()
            try:
                outcome = _clean_one(conn, pack_dir, library_root, journal, result, dry_run, now)
            except Exception as e:  # noqa: BLE001 - one pack's failure must not abort the pass
                logger.exception("cleanup failed for pack %s", pack_dir)
                result.failures.append(f"{pack_dir.name}: {e}")
                outcome = CleanupOutcome.FAILED
            if on_progress is not None:
                on_progress.unit_finished(
                    index, total, pack_dir.name, time.monotonic() - start, outcome.value
                )
    finally:
        if journal is not None:
            journal.close()
        conn.close()

    result.access.log_summary("the library")
    return result


def _clean_one(
    conn: sqlite3.Connection,
    pack_dir: Path,
    stl_out_root: Path,
    journal: _LazyJournal | None,
    result: CleanupResult,
    dry_run: bool,
    now: float,
) -> CleanupOutcome:
    # The second line of defence, not the only one: iter_pack_dirs walks
    # exactly two levels down from the root of the library being cleaned
    # and skips
    # symlinks, so nothing outside should reach here. But this is the
    # first code in the project that unlinks inside stl_out, and the
    # cost of being wrong is a file in the permanent library rather than
    # in scratch - so the guard is stated rather than assumed.
    ensure_within(pack_dir, stl_out_root, action="clean up", root_label="its library")

    # The row is fetched BEFORE anything on disk moves, and that ordering
    # is the point rather than an accident: every step after this changes
    # the library and then records what it changed, so a database failure
    # here means nothing has happened yet, while the same failure a few
    # lines lower would mean files were deleted and nothing recorded it.
    existing = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))

    # Timestamps BEFORE the sweep, deliberately. Removing a file rewrites
    # its parent directory's mtime to now, so a sweep that ran first
    # would destroy some of the very sane dates this pass picks its
    # replacement value from - and would do it silently, since a
    # directory freshly stamped with now is not in the future and is
    # therefore never looked at again.
    stamps = _correct_future_timestamps(conn, pack_dir, existing, dry_run=dry_run, now=now)
    stripped = strip_macos_metadata(pack_dir, dry_run=dry_run, tally=result.access)

    if stamps.empty and stripped.empty:
        result.unchanged += 1
        return CleanupOutcome.UNCHANGED

    if not stamps.empty:
        result.retimed.append((pack_dir.name, stamps))
        result.timestamps_corrected += stamps.entries_corrected
        if journal is not None:
            journal.append(
                _unit_id(existing, pack_dir), pack_dir.name, "cleanup", pack_dir, None,
                detail=stamps.describe(),
            )
        # The database half, and the only one this pass has: accepted_at
        # was read off this folder's mtime at adoption and is never
        # re-derived, so a row written before the folder was corrected
        # keeps the wrong date forever unless it is corrected here too.
        if stamps.pack_dir_corrected and existing is not None and not dry_run:
            library_db.set_pack_accepted_at(conn, existing["id"], stamps.corrected_to)

    if stripped.empty:
        return CleanupOutcome.CLEANED

    result.cleaned.append((pack_dir.name, stripped))
    result.files_removed += stripped.files_removed
    result.dirs_removed += stripped.dirs_removed
    result.bytes_removed += stripped.bytes_removed

    if not _holds_anything_real(pack_dir):
        result.left_empty.append(pack_dir.name)

    if existing is None:
        result.not_yet_adopted.append(pack_dir.name)
    elif not dry_run:
        _resync_after_sweep(conn, pack_dir, existing, result)

    if journal is not None:
        # AFTER the sweep, carrying its counts - the same shape
        # execution/runner.py journals its own strip with, and for the
        # same reason: a real Finder-made pack carries ~1,500 of these
        # and the journal fsyncs per entry, so one entry per pack is the
        # only affordable granularity.
        #
        # Writing it afterwards means a crash mid-sweep leaves no record
        # of a partial one. That is acceptable here and would not be for
        # a move: what went missing is junk by definition, and re-running
        # the pass finishes it.
        journal.append(
            _unit_id(existing, pack_dir), pack_dir.name, "cleanup", pack_dir, None,
            detail=stripped.describe(),
        )

    return CleanupOutcome.CLEANED


def _unit_id(existing: sqlite3.Row | None, pack_dir: Path) -> str:
    """A pack that reconcile has not adopted yet still gets journalled;
    it just has no unit_id of its own to be journalled under."""
    return existing["unit_id"] if existing is not None else f"unadopted-{pack_dir.name}"


def _holds_anything_real(pack_dir: Path) -> bool:
    """True if any file under `pack_dir` is not macOS metadata.

    Asked AFTER the sweep on a real pass and BEFORE it on a dry run, and
    the answer is the same either way, which is the point: the sweep
    removes exactly the files this predicate rejects, so both modes
    report the same packs as about-to-be-empty without either one
    simulating the other. `is_macos_metadata_path` is once again the
    single definition - a second notion of "real file" here would be the
    same drift this module's dependency was written to avoid.

    Directories are deliberately not consulted. A pack that keeps a
    genuinely empty folder the archive shipped is not "empty" in any
    sense worth reporting, and the sweep never created that folder.
    """
    for path in pack_dir.rglob("*"):
        if path.is_file() and not is_macos_metadata_path(path.relative_to(pack_dir)):
            return True
    return False


def _resync_after_sweep(
    conn: sqlite3.Connection, pack_dir: Path, existing: sqlite3.Row, result: CleanupResult
) -> None:
    """The database half of one pack's sweep.

    Deliberately NOT a general re-sync. Reconcile diffs a pack's whole
    model set against the disk and is the right thing to run when
    anything might have changed; this corrects exactly what this pass
    just caused, and nothing else. Two components, two jobs - and a
    cleanup that quietly adopted new models or renamed a pack would be
    doing reconcile's work at a moment when nobody asked for it.

    What the sweep can change is smaller than it looks:

    - **`models` rows.** None, for a library the current pipeline built:
      `execution/pack_scan.py` excludes macOS metadata from
      `model_rows`, so no row points at a file this sweep removes. The
      code is here for a library adopted by an old version, which did
      not: one had 1,188 such rows. `is_macos_metadata_path` is the same
      predicate the sweeper used, so the two cannot disagree about which
      rows those are.

    - **`packs.dest_manifest_hash`.** Always, because
      `signatures.manifest_hash` covers every file on disk, metadata
      included. Refreshed here rather than left to reconcile, which
      would not catch it: reconcile refreshes the hash only when the
      MODEL set drifted, and a pack that lost nothing but `.DS_Store`
      files reports UNCHANGED and keeps a hash that is now wrong.
    """
    result.model_rows_removed += keep_row_after_sweep(conn, pack_dir, existing["id"])
