"""One real processing run, unit by unit (architecture.md, "The
processing workflow").

The plan is re-verified fresh here rather than trusted from the
pre-check - collisions and free space are facts about a moment, and the
moment that matters is this one - and then every PLANNED unit is
extracted or copied, compacted, categorized into `stl_out`, recorded in
the library database and finally separated from its source. Every real
action is journaled first, fsync'd, so a crash is recoverable from the
file rather than from memory.

**A unit's failure is a unit's failure.** Anything that goes wrong with
one is caught, recorded against it, and the batch carries on - the run
exists to make progress through a backlog, and one damaged archive out
of two hundred must not decide what happens to the other 199.

**This is the point of no return, and it is always.** A unit that
categorizes successfully is `accepted` the moment it is recorded: its
`stl_dl` source is deleted (journaled before the delete, so a crash
between the two is still recoverable), and `stl_out` then holds the only
copy. There is no switch for that and no separate Accept step. What
execution/cut_off_run.py protects is exactly this: a unit whose outcome is
`accepted` is never reverted, because there is nothing left to give back.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from omnichest3d import access_problems, deletions, library_db, library_folders, library_permissions, locked_leftovers
from omnichest3d import previews_folder, scratch_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import (
    VIDEO_SIDECAR_EXTS,
)
from omnichest3d.copying import copy_file
from omnichest3d.discovery.models import IntakeUnit, SourceFile
from omnichest3d.execution import (
    arrivals,
    containment,
    content_index,
    covers,
    cut_off_run,
    future_dates,
    junk,
    library_moves,
    merge,
    pictures_beside,
)
from omnichest3d.execution.categorize import PlaceTaken, categorize_into_stl_out
from omnichest3d.execution.compaction import CompactionStep
from omnichest3d.execution.archive_tools import effective_timeout_seconds
from omnichest3d.execution.dispatch import ExecutionOp, UnitExecutionResult, extract_unit
from omnichest3d.execution.journal import JournalWriter
from omnichest3d.execution.pack_scan import PackScan, scan_pack
from omnichest3d.execution.reconcile import refresh_pack
from omnichest3d.execution.run_state import (
    RUNNING_HERE,
    RunMeta,
    UnitRecord,
    cut_off,
    now_iso,
    process_started,
    read_current_run_pointer,
    read_run_meta,
    write_current_run_pointer,
    write_run_meta,
)
from omnichest3d.execution.signatures import hash_source, manifest_hash_from_entries
from omnichest3d.rendering import file_kind
from omnichest3d.rendering.video_poster import PosterUnavailable, render_poster
from omnichest3d.naming.marketing_strings import MarketingStringDB, load_with_override
from omnichest3d.planning import (
    content_verdict,
    pack_sets,
    pack_tags,
    spent_choices,
    volumes_apart,
)
from omnichest3d.paths import ensure_within, pack_folder_within_library
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.planning.prepared_list import PreparedList
from omnichest3d.report.models import (
    DryRunReport,
    IntakeUnitPlan,
    NeedsAttentionReason,
    PackSetPlan,
    PackSetResult,
    RealUnitOutcome,
    RealUnitResult,
    RunReport,
    RunSummary,
    UnitOutcome,
    deleted_as_already_held,
    deleted_as_holding_no_model,
    deleted_on_approval,
)

logger = logging.getLogger(__name__)

class PendingRunError(Exception):
    """Raised when a run is requested while another is unfinished: one
    another process is making, or one a restart cut off that could not
    all be tidied up."""


class RunProgress(Protocol):
    """Optional live-progress callback (WebUI's Import page - the
    same "what's it doing right now" feedback built for dry run, see
    planning.dryrun.DryRunProgress). Purely an observation hook -
    run_batch's return value and behavior are identical whether or not
    one is passed, and the CLI (omnichest3d.cli run) doesn't pass one
    at all. Unlike dry run's protocol, unit_started/unit_finished also
    carry the unit's real sizes - the WebUI shows the original
    (compressed/source) size as soon as a unit starts, and the real
    extracted size once it's actually measured on disk.

    verify_unit_started/verify_unit_finished cover a separate, earlier
    sub-phase: run_batch always re-runs the full pre-check scan fresh
    before processing anything for real (see module docstring's "belt-
    and-suspenders" note) - at real library scale that alone can take
    minutes, and used to give zero feedback beyond one static "Re-
    verifying plan..." line for the whole time (real feedback, 2026-08-
    25: a user watching that for minutes with no per-item ticking - the
    same feedback dry run's own progress log already gives - reasonably
    read it as hung). These mirror planning.dryrun.DryRunProgress's own
    unit_started/unit_finished shape exactly, since that's genuinely
    what's running underneath during this sub-phase."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def verify_unit_started(self, index: int, total: int, name: str) -> None: ...
    def verify_unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float) -> None: ...
    def unit_started(self, index: int, total: int, name: str, original_size_bytes: int) -> None: ...
    def unit_finished(
        self,
        index: int,
        total: int,
        name: str,
        original_size_bytes: int,
        extracted_size_bytes: int,
        elapsed_seconds: float,
        needs_attention_reasons: list[NeedsAttentionReason],
    ) -> None: ...
    # A download deleted because the library already holds every file of
    # it, or because the operator approved deleting it, said before its
    # unit_finished - which, for a unit already in the library, the live
    # log keeps quiet about. `why` finishes the sentence "Deleted <name> -
    # ...".
    def unit_deleted(self, index: int, total: int, name: str, why: str) -> None: ...


class _VerifyPhaseAdapter:
    """Bridges planning.dryrun.DryRunProgress's events (the real per-unit
    scan/collision-check progress of run_batch's internal, always-fresh
    re-verify pass) into RunProgress's verify_unit_started/
    verify_unit_finished. scan_started/scan_finished are deliberately
    no-ops here - run_batch's own outer scan_started() ("Re-verifying
    plan...") and scan_finished() (the real to-process count once
    verification completes) already cover those same two moments."""

    def __init__(self, on_progress: RunProgress) -> None:
        self._on_progress = on_progress

    def scan_started(self) -> None:
        pass

    def scan_finished(self, total_units: int) -> None:
        pass

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._on_progress.verify_unit_started(index, total, name)

    def unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float) -> None:
        self._on_progress.verify_unit_finished(index, total, name, elapsed_seconds)


def _new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"run-{stamp}-{uuid.uuid4().hex[:8]}"


def _tidy_a_cut_off_run(config: Config, cancel: threading.Event | None) -> None:
    """Tidies up the run a restart cut off before this one starts, and
    refuses to start while it cannot all be: a run started over
    half-made packs could give one pack two folders. Each press of Run…
    tries again. The server tries at its start too (webui/resume.py), so
    this mostly finds nothing.

    The words are UI text, not CLI text: shown verbatim in the WebUI's
    job panel, to a reader who "should not even know there is a CLI"."""
    pointer = read_current_run_pointer(config.config_path)
    meta = read_run_meta(config.config_path, pointer) if pointer is not None else None
    if meta is None or meta.status != "in_progress":
        return
    if not cut_off(meta):
        raise PendingRunError("Another run is in progress: wait for it to finish.")
    tidied = cut_off_run.tidy(config, cancel=cancel)
    if tidied is None:
        return
    lines = tidied.lines(stopped=is_cancelled(cancel))
    if tidied.left or is_cancelled(cancel):
        raise PendingRunError("\n".join(lines))
    for line in lines:
        logger.info("%s", line)


def _record_unit(unit: IntakeUnit, destination_path: str, marketing_strings_db_version: int) -> UnitRecord:
    return UnitRecord(
        unit_id=unit.unit_id,
        display_name=unit.display_name,
        kind=unit.kind.value,
        sources=[str(s.path) for s in unit.sources],
        destination_path=destination_path,
        marketing_strings_db_version=marketing_strings_db_version,
    )


def _total_bytes(scan: PackScan) -> int:
    """Real bytes on disk for the "Extracted size" column/live-progress
    log. Summed from the scan the unit already made rather than measured
    by its own walk - unlike dry run's exact sizing, which has to guess
    from archive listings without writing anything, a real run has
    already written the actual files."""
    return sum(size for _, size in scan.manifest_entries)


def _rmtree_or_gone(path: Path, config_path: Path | None = None) -> None:
    """Removes a folder download, or raises saying why it could not.

    Gone means proven gone (deletions.remove_tree). This used to be
    rmtree(ignore_errors=True) and then `path.exists()` - which on Python
    3.14 answers False for a folder the server may not look at, so the
    source read as deleted while it was all still there, and a failure
    said only "failed to delete directory".

    A share that showed another copy of what went has had it removed too;
    one that shows a different file of the same name keeps it, for the
    next pre-check to look at - everything this unit was made from has
    gone, so the unit is not failed for it.

    Nor for files kept for a handle still open elsewhere: they go by
    themselves, and the folder is remembered, to be removed once they have
    (locked_leftovers)."""
    # Whole: a download goes as one thing, and what it held went into the
    # library first, whatever its names (_copy_in_what_the_pack_lacks
    # carries every one).
    removal = deletions.remove_tree(path, whole=True)
    if removal.locked and removal.done:
        logger.info("deleted %s; %d file(s) still open elsewhere stay until they close", path, len(removal.locked))
        if config_path is not None:
            locked_leftovers.remember(config_path, path)
        return
    if removal.only_different:
        logger.warning("deleted %s, but %s", path, removal.describe())
    elif not removal.gone:
        raise RuntimeError(f"failed to delete directory {path}: {removal.describe()}")


def _files_of(unit: IntakeUnit) -> list[Path]:
    """Every file of a unit in stl_dl: its download's, and the pictures
    and videos beside it."""
    return [*(source.path for source in unit.sources), *(s.file.path for s in (*unit.cover_images, *unit.cover_videos))]


def _delete_sources(
    journal: JournalWriter,
    unit: IntakeUnit,
    paths: Iterable[Path],
    stl_dl_root: Path,
    *,
    record: UnitRecord | None = None,
) -> None:
    """Everything a unit was made from, removed from stl_dl one by one
    (_delete_source), once the library holds all of it. The files are
    written down before the first goes, so that the tidy-up of a run cut
    off between two of them can delete the rest: the other volumes of a
    set that lost its first are no download any more, and Prepare can
    only call them incomplete. `record` is "accepted" from the first
    deletion on: that is what tells the end of the run and a tidy-up
    that the source is gone."""
    paths = list(paths)
    for path in paths:
        try:
            about = os.lstat(path)
        except OSError:
            continue  # Gone already, or said by its deletion below.
        if stat.S_ISREG(about.st_mode):
            journal.append(
                unit.unit_id,
                unit.display_name,
                "to_delete",
                path,
                None,
                detail=json.dumps([about.st_size, about.st_mtime_ns]),
            )
    for path in paths:
        _delete_source(journal, unit.unit_id, unit.display_name, path, stl_dl_root)
        if record is not None:
            record.outcome = "accepted"


def _delete_source(
    journal: JournalWriter,
    unit_id: str,
    display_name: str,
    raw_path: Path,
    stl_dl_root: Path,
) -> None:
    """The point of no return for a unit: removes one stl_dl source,
    permanently. Every deletion in this module goes through here, so the
    journal entry cannot be forgotten at a call site and the ordering is
    stated once.

    **The journal entry is written BEFORE the removal, deliberately.**
    meta.json is only written after the whole per-unit block finishes, so it is
    not a durable record of this having happened - a crash between the first
    deletion and that write used to leave the source gone, stl_out holding the
    only copy, and meta.units with no record of the unit at all, which made
    execution/cut_off_run.py revert it and destroy that copy. The journal is
    fsync'd per entry, so it is.

    Writing first means an interrupt between the two leaves a `delete`
    entry for a source that still exists: a tidy-up then protects a unit
    that did not strictly need protecting, which is harmless, and deletes
    the source itself (_delete_sources wrote it down). The reverse
    ordering reinstates the data-loss window. Same reasoning
    execution/cut_off_run.py already applies to removing a packs row
    before its filesystem content."""
    source = ensure_within(raw_path, stl_dl_root, action="delete", root_label="stl_dl root")
    journal.append(unit_id, display_name, "delete", source, None)
    if source.is_dir():
        _rmtree_or_gone(source, journal.config_path)
        return
    # Removed again while the share shows another copy of it, the same
    # size and time.
    removal = deletions.remove_file(source)
    if removal.only_different:
        logger.warning("deleted %s, but %s - the next pre-check will look at it", source, removal.describe())
    elif not removal.gone:
        raise RuntimeError(f"failed to delete {source}: {removal.describe()}")


class FolderTaken(RuntimeError):
    """The run's folder already holds a folder of the unit's name: another
    unit of the same run left it there, for review or because it would not
    go. Not this unit's, so nothing of it is removed."""

    def __init__(self, folder: Path) -> None:
        super().__init__(f"{folder} is already there")
        self.folder = folder


def run_folder(config: Config, run_id: str) -> Path:
    """The run's own folder in stl_tmp: named after the run, so it says
    which run made it and when."""
    return config.stl_tmp_path / f"omnichest-{run_id}"


def _make_the_run_folder(config: Config, meta: RunMeta) -> Path:
    """Makes the run's own folder, written down in its meta first, so a
    run cut off right after is tidied up with it.

    The `mkdir` fails if the name is taken. A run's id carries the time to
    the second and eight random characters, so only something made to
    clash can, and then the run stops before it touches anything. Nothing
    else in stl_tmp is the run's: another program can use the share too,
    and so can another install of the tool."""
    folder = run_folder(config, meta.run_id)
    meta.work_folder = str(folder)
    write_run_meta(config.config_path, meta)
    config.stl_tmp_path.mkdir(parents=True, exist_ok=True)
    try:
        folder.mkdir()
    except FileExistsError:
        meta.work_folder = None
        write_run_meta(config.config_path, meta)
        raise RuntimeError(f"stl_tmp already holds a folder called {folder.name}, so the run did not start") from None
    return folder


def _work_dir(run: _Run, up: IntakeUnitPlan) -> Path:
    """Where `up` is extracted: a folder of its pack's name in the run's
    own folder."""
    return run.folder / up.destination.stl_tmp_folder_name


def _remove_its_folder(run: _Run, up: IntakeUnitPlan, dest_dir: Path, why: str) -> None:
    """Removes a failed unit's folder, but only one this unit made: a
    folder of its name another unit left is that unit's."""
    if run.made.get(dest_dir) != up.unit.unit_id:
        return
    run.journal.append(up.unit.unit_id, up.unit.display_name, "cleanup", dest_dir, None, detail=why)
    shutil.rmtree(dest_dir, ignore_errors=True)


def _skip_for_a_taken_folder(
    run: _Run, index: int, up: IntakeUnitPlan, record: UnitRecord, dest_dir: Path, unit_start: float
) -> None:
    """The unit whose folder name another unit of this run still holds:
    skipped, nothing extracted and nothing removed, the download kept for
    the next run, whose folder is a new one."""
    record.outcome = "skipped"
    elapsed = time.monotonic() - unit_start
    reasons = [NeedsAttentionReason.DESTINATION_COLLISION_STL_TMP]
    logger.warning("skipped %s: %s is already there", up.unit.display_name, dest_dir)
    run.results.append(
        RealUnitResult(
            unit=up.unit,
            outcome=RealUnitOutcome.SKIPPED,
            destination=up.destination,
            needs_attention_reasons=reasons,
            error_detail=f"{dest_dir} is already there.",
            original_size_bytes=up.unit.total_size_bytes,
            elapsed_seconds=elapsed,
        )
    )
    if run.on_progress is not None:
        run.on_progress.unit_finished(
            index, run.total, up.unit.display_name, up.unit.total_size_bytes, 0, elapsed, reasons
        )


def _clear_the_run_folder(folder: Path, made: dict[Path, str], left_for_review: set[Path]) -> None:
    """The run's end: what the run recorded removed, then its folder
    (scratch_folders.clear).

    What is recorded is each pack folder the run made and its `_scratch`.
    Each unit removes its own folder as it goes, so what is left of them is
    a pack left for review, which stays, or one whose removal failed, which
    is tried again here."""
    recorded = [dest for dest in made if dest not in left_for_review]
    scratch_folders.clear(folder, [*recorded, folder / scratch_folders.RUN_SCRATCH_NAME])


def _record_the_libraries(config: Config) -> None:
    """The library rows in step with the configuration before the run
    files a pack: a pack's row takes its library's id, and a library a
    variable names for the first time has no row yet."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
    finally:
        conn.close()


class ExtractionTimeout(RuntimeError):
    """An archive tool hit its time budget rather than failing.

    Distinct from a generic RuntimeError so the batch handler can report
    NeedsAttentionReason.EXTRACTION_TIMEOUT: a timeout says "run it
    again", a failure says "go look at this archive". Raised only via
    _raisable, so the two paths cannot drift.
    """


class VolumesApart(RuntimeError):
    """The volumes of a set do not belong together:
    NeedsAttentionReason.VOLUMES_APART, and the set is written down for
    the next pre-check (planning/volumes_apart.py)."""


def _raisable(result: UnitExecutionResult) -> RuntimeError:
    if result.volumes_apart:
        return VolumesApart(result.error_detail)
    error = ExtractionTimeout if result.timed_out else RuntimeError
    return error(result.error_detail)


def _reason_it_failed(config: Config, unit: IntakeUnit, error: Exception) -> NeedsAttentionReason:
    """Which reason a unit whose extraction raised `error` carries. A set
    whose volumes do not belong together is written down too, so the next
    pre-check says so and does not plan it again."""
    if isinstance(error, ExtractionTimeout):
        return NeedsAttentionReason.EXTRACTION_TIMEOUT
    if not isinstance(error, VolumesApart):
        return NeedsAttentionReason.EXTRACTION_FAILURE
    try:
        volumes_apart.remember(config.config_path, unit, str(error))
    except OSError:
        logger.exception("could not write down that the volumes of %s do not belong together", unit.display_name)
    return NeedsAttentionReason.VOLUMES_APART


class _PackSetAssembly:
    """Tracks the packs this run is building out of several archives each
    (planning/pack_sets.py) and says when one is complete.

    Only sets the pre-check called READY are tracked, which is what makes
    this small: a set holding a member that is not processable had every
    one of its members turned needs-attention by
    planning/dryrun._plan_pack_sets, so there is nothing here to wait for
    and nothing to decide.

    A member that does not land - a corrupt archive, a late stl_out
    collision, a database error after extraction - does not produce a
    smaller pack. It cancels the whole set, and the packs that did land
    stay where they are as ordinary separate packs. That is the direction
    that can be recovered from: unmerged packs can always be merged by
    hand afterwards, while a merged pack cannot take in the repaired
    archive without nesting it a level deeper.
    """

    def __init__(self, plans: list[PackSetPlan]) -> None:
        self._of_unit: dict[str, str] = {}
        self._pending: dict[str, set[str]] = {}
        self._pack_ids: dict[str, list[int]] = {}
        self._missing: dict[str, list[str]] = {}
        self._destination: dict[str, Path | None] = {}
        self._category: dict[str, str] = {}
        #: The sets that merge, each with its technology; a set that does
        #: not merge is not here (technology_for).
        self._technology: dict[str, str | None] = {}
        self._covers: dict[str, list[IntakeUnit]] = {}
        self._root_units: set[str] = set()
        self._at_root: dict[str, list[int]] = {}
        for plan in plans:
            if not plan.ready:
                continue
            self._pending[plan.name] = set(plan.member_unit_ids)
            self._root_units |= set(plan.root_unit_ids)
            self._at_root[plan.name] = []
            self._pack_ids[plan.name] = []
            self._missing[plan.name] = []
            self._covers[plan.name] = []
            self._destination[plan.name] = plan.destination
            self._category[plan.name] = plan.category
            if plan.merges:
                self._technology[plan.name] = plan.technology
            for unit_id in plan.member_unit_ids:
                self._of_unit[unit_id] = plan.name

    def __bool__(self) -> bool:
        return bool(self._pending)

    def unit_finished(
        self,
        unit_id: str,
        display_name: str,
        pack_id: int | None,
        *,
        cover: IntakeUnit | None = None,
    ) -> str | None:
        """Record what became of one member; return the set's name if that
        was the last one it was waiting for.

        `cover` is a member that was never going to become a pack - the
        loose image the operator named for this set - so it arrives with
        no pack_id and must NOT be counted as a member that failed to
        land. It is held here until the pack exists, which is the only
        moment it can be copied into.
        """
        name = self._of_unit.get(unit_id)
        if name is None:
            return None
        self._pending[name].discard(unit_id)
        if cover is not None:
            self._covers[name].append(cover)
        elif pack_id is None:
            self._missing[name].append(display_name)
        else:
            self._pack_ids[name].append(pack_id)
            if unit_id in self._root_units:
                self._at_root[name].append(pack_id)
        return name if not self._pending[name] else None

    def covers(self, name: str) -> list[IntakeUnit]:
        return list(self._covers.get(name, []))

    def pack_ids(self, name: str) -> list[int]:
        return list(self._pack_ids[name])

    def at_root(self, name: str) -> list[int]:
        """The packs whose files go in the set's pack itself: its model
        files that came without an archive."""
        return list(self._at_root[name])

    def missing(self, name: str) -> list[str]:
        return list(self._missing[name])

    def destination(self, name: str) -> Path | None:
        return self._destination[name]

    def category(self, name: str) -> str:
        """Where the pack is filed: the category chosen on the set's row
        in the pre-check, `_UNSORTED` when nobody chose one."""
        return self._category[name]

    def technology_for(self, up: IntakeUnitPlan) -> str | None:
        """The print technology a unit's pack is recorded with.

        A member of a set that merges gets its set's, chosen on the set's
        row, so the merge's fold leaves the set's on the pack and a set
        that fails to build leaves each of its packs with it. Any other
        unit gets its own, as its Tech cell showed it. That includes the
        archive in a set of one archive and its cover: such a set has no
        row to choose on and its technology is None, so it took the
        archive's away."""
        name = self._of_unit.get(up.unit.unit_id)
        if name is not None and name in self._technology:
            return self._technology[name]
        return up.technology

    def never_finished(self) -> list[str]:
        """The sets the loop never got through - a cancelled run, or one
        that broke out early. Reported rather than silently dropped: the
        packs their finished members produced are real and are sitting in
        the library separately."""
        return [name for name, pending in self._pending.items() if pending]


def _is_a_clip(source: SourceFile) -> bool:
    """Whether this pack-set cover is a moving picture, asked of the
    file rather than of its name.

    The extension is the fallback and the sniff is the evidence, the
    same way discovery/scanner.py buckets an archive's own sidecars. It
    matters here for the same reason it matters there: a clip sent down
    the image path produces no picture at all, and this path writes an
    `admin` cover row that no automatic rule is ever allowed to replace.
    """
    kind = file_kind.sniff(source.path, conclusive_only=True)
    if kind in file_kind.VIDEO_KINDS:
        return True
    if kind in file_kind.IMAGE_KINDS:
        return False
    return source.ext in VIDEO_SIDECAR_EXTS


def _why_this_cannot_be_a_cover(source: SourceFile) -> str:
    """Whether this file will produce a picture, asked of the file still
    sitting in stl_dl.

    Asked BEFORE anything is copied or recorded, which is the same rule
    the admin cover picker states: a cover that will not decode must
    change nothing, rather than leave a pack holding an `admin` row no
    automatic rule is allowed to replace and no renderer can turn into
    an image.
    """
    if _is_a_clip(source):
        try:
            render_poster(source.path)
        except (PosterUnavailable, OSError) as exc:
            return f"“{source.name}” could not be used as a cover: {exc}."
        return ""
    render = covers.render_cover_thumbnail(source.path)
    return "" if render.image is not None else f"“{source.name}” could not be used as a cover: {render.describe()}."


def _attach_pack_set_cover(
    conn,
    journal: JournalWriter,
    stl_dl_root: Path,
    pack_id: int,
    pack_dir: Path,
    cover: IntakeUnit,
) -> str:
    """Carry one loose image or video into the pack it was named for, and
    make it that pack's cover. Returns what happened, in words.

    The same three moves a sidecar that arrived beside its archive gets
    (architecture.md, "Pack covers"): renamed to the pack, copied in,
    source deleted. The one difference is the recorded source - `admin`,
    because a person typing a pack's name next to an image is a choice,
    and `set_pack_cover` is what stops the next reconcile deriving over
    it.
    """
    source = cover.sources[0]
    if not source.path.exists():
        return f"“{source.name}” is no longer in the download folder, so “{source.name}” is not the cover."
    unusable = _why_this_cannot_be_a_cover(source)
    if unusable:
        return unusable
    # Contained by the pack's own library, and that library asked whether it
    # can be written. The pack was made by this run, so it can unless the
    # share changed under it.
    try:
        pack = library_db.get_pack(conn, pack_id)
        if pack is None:
            raise RuntimeError("the pack is no longer in the library")
        library = library_folders.library_of(conn, pack)
        library_folders.refuse_writes(conn, library, "given a cover")
        pack_folder_within_library(pack_dir, library.path, action="copy a cover into")
    except RuntimeError as exc:
        return f"“{source.name}” was not added to the pack, and stays in the download folder: {exc}"
    # Outside _form_the_pack_set's try, so an OSError here used to end
    # the whole run rather than this set's cover. The download stays in
    # stl_dl: the source is deleted only once the copy is in and
    # recorded.
    try:
        return _copy_in_the_cover(conn, journal, stl_dl_root, pack_id, pack_dir, cover, source)
    except OSError as exc:
        logger.exception("could not make %s the cover of %s", source.name, pack_dir)
        why = access_problems.describe(exc.filename or pack_dir, exc)
        return f"“{source.name}” could not be added to the pack, and stays in the download folder: {why}"


def _copy_into_the_pack(journal: JournalWriter, unit: IntakeUnit, source: Path, final: Path) -> None:
    """One file of `unit`, or a picture of it, copied into a pack of the
    library as `final` (library_moves.copy_in), in the run's journal twice:
    under its hidden name before the copy, so that the tidy-up of a run cut
    off midway finds it, and as `final` once it is there."""
    library_moves.copy_in(
        source,
        final,
        making=lambda hidden: journal.append(
            unit.unit_id, unit.display_name, "copy", source, hidden, detail="its name until it is whole"
        ),
    )
    journal.append(unit.unit_id, unit.display_name, "copy", source, final)


def _copy_in_the_cover(
    conn, journal: JournalWriter, stl_dl_root: Path, pack_id: int, pack_dir: Path, cover: IntakeUnit, source
) -> str:
    """_attach_pack_set_cover's writes, once the cover and its pack have
    been checked."""
    # The name a sidecar that arrived WITH an archive is given, so the
    # usual collision here is that exact file: the operator's set cover
    # and the paired one are the same picture under two filenames, which
    # is how it reached stl_dl twice in the first place. Copying it again
    # would leave the pack holding the same photograph twice, the second
    # under a name invented to avoid the first. Reusing what is already
    # there is safe to follow with the deletion below: a unit whose
    # source this run deleted is never reverted (execution/cut_off_run.py), so
    # the bytes cannot be taken back out from under this row.
    #
    # Its extension is its format's, as a picture's that arrives beside an archive is
    # (pictures_beside.honest_suffix): a JPEG saved without `.jpg`, which Prepare now
    # tells by its bytes, is not found as the pack's picture under `.part1_6`.
    natural = pack_dir / f"{pack_dir.name}{pictures_beside.honest_suffix(source)}"
    already_there = natural.is_file() and covers.sha1_of(natural) == covers.sha1_of(source.path)
    dest = natural if already_there else pictures_beside.unique_destination(pack_dir, natural.name)
    if not already_there:
        _copy_into_the_pack(journal, cover, source.path, dest)
        # Its date from stl_dl, set back if ahead before the index reads
        # it.
        _set_back_the_dates(journal, cover, pack_dir, joining=(conn, pack_id, [dest], None))
        # The pack was indexed before this picture was in it - at its
        # accept, or through the merge that built the set - so it is
        # recorded now, or the pack's size and every later content
        # comparison miss it until the next reconcile. Never a reason for
        # the cover to fail, by _index_accepted_pack's rule: an index
        # that could not be written is caught up later.
        try:
            content_index.index_new_files(conn, pack_id, pack_dir, [dest.name])
        except Exception:  # noqa: BLE001 - see above
            logger.exception("could not index %s; reconcile will", dest)

    is_video = _is_a_clip(source)
    library_db.set_pack_cover(
        conn,
        pack_id,
        previews_folder.poster_of(dest.name) if is_video else dest.name,
        covers.COVER_SOURCE_ADMIN,
        covers.sha1_of(dest),
        video_path=dest.name if is_video else None,
    )
    covers.render_and_record(conn, pack_id, pack_dir)
    _delete_source(journal, cover.unit_id, cover.display_name, source.path, stl_dl_root)
    if already_there:
        return f"“{source.name}” is the cover. The pack already had this picture."
    return f"“{source.name}” is the cover."


def _form_the_pack_set(
    conn,
    config: Config,
    journal: JournalWriter,
    assembly: _PackSetAssembly,
    name: str,
    stl_dl_root: Path,
    merged_by: int | None,
) -> PackSetResult:
    """Turn one set's freshly-made packs into the single pack the operator
    asked for, by handing them to the ordinary merge.

    execution/merge.py rather than a second way to build a pack: it moves
    the folders, re-points every models.id, folds print_technology and
    source_names, and re-detects the cover across the subfolders - which
    is the whole reason the renders archive was in the set. Reusing it
    also means a pack formed here and a pack merged by hand afterwards
    are the same thing on disk and in the database, with no second shape
    for reconcile, delete or a future unmerge to learn.

    Nothing here can fail the run. A refusal leaves the member packs
    exactly as they are - real, complete, separately usable - and says
    what to do, which is the same recovery a hand merge offers.

    `merged_by` is the run's acting user (the session's user, or the
    first active admin for a terminal run): the admin performing this
    merge, and so the author of every tag the pack carries across.
    """
    pack_ids = assembly.pack_ids(name)
    missing = assembly.missing(name)
    destination = assembly.destination(name)
    covering = assembly.covers(name)
    if missing:
        # The covers stay in stl_dl with the set still set, for the same
        # reason the archives that failed do: next run builds the whole
        # thing, and a cover carried into a pack that is about to be
        # merged by hand is a cover in the wrong folder.
        return PackSetResult(
            name=name,
            formed=False,
            pack_count=len(pack_ids),
            destination=destination,
            detail=(
                f"{', '.join(missing)} could not be imported. The library has the other downloads of the set "
                f"as separate packs: {len(pack_ids)}."
            ),
        )
    if len(pack_ids) == 1 and covering:
        # One archive and a cover: there is nothing to merge, and a
        # merge of one is a rename, which the Renamed box already did.
        # So the pack this archive made IS the pack, and the cover goes
        # into it (architecture.md,
        # "Pack sets").
        pack = library_db.get_pack(conn, pack_ids[0])
        return PackSetResult(
            name=name,
            formed=True,
            pack_count=1,
            destination=Path(pack["stl_out_path"]),
            detail="; ".join(
                _attach_pack_set_cover(
                    conn, journal, stl_dl_root, pack_ids[0], Path(pack["stl_out_path"]), cover
                )
                for cover in covering
            ),
        )
    if len(pack_ids) < pack_sets.MIN_MEMBERS:
        return PackSetResult(
            name=name,
            formed=False,
            pack_count=len(pack_ids),
            destination=destination,
            detail="A pack set must contain at least two packs.",
        )
    try:
        plan = merge.plan_merge(
            conn,
            config,
            pack_ids=pack_ids,
            category=assembly.category(name),
            folder_name=name,
            at_root=assembly.at_root(name),
            just_imported=True,
        )
        result = merge.apply_merge(conn, config, plan, merged_by=merged_by)
    except Exception as e:  # noqa: BLE001 - one set's failure must not abort the batch
        logger.exception("could not build the pack set %r", name)
        return PackSetResult(
            name=name,
            formed=False,
            pack_count=len(pack_ids),
            destination=destination,
            detail=(
                f"{e}. The library has the {len(pack_ids)} downloads of the set as separate packs. "
                "Merge packs puts them together."
            ),
        )
    journal.append(
        f"pack-set:{name}",
        name,
        "merge",
        None,
        result.destination,
        detail=f"{result.packs_merged} pack(s) into pack {result.pack_id}",
    )
    return PackSetResult(
        name=name,
        formed=True,
        pack_count=result.packs_merged,
        destination=result.destination,
        # After the merge, never before: the merge re-detects the cover
        # across the subfolders it just moved, and a cover recorded
        # first would be a row pointing into a folder that has since
        # become a subfolder of somewhere else.
        detail="; ".join(
            [
                *(
                    f"“{source.display_name}” has a folder of its own, because the pack already had a file of the "
                    "same name."
                    for source in plan.sources
                    if source.pack_id in assembly.at_root(name) and not source.at_root
                ),
                *(
                    _attach_pack_set_cover(conn, journal, stl_dl_root, result.pack_id, result.destination, cover)
                    for cover in covering
                ),
            ]
        ),
    )


@dataclass
class _Run:
    """One run's shared state, so the per-unit work can be a function
    rather than 600 lines inside a loop.

    A plain holder, not an abstraction: the lists are the run's own and
    are appended to, the connection and the journal are the run's, and
    nothing here decides anything.
    """

    config: Config
    conn: sqlite3.Connection
    journal: JournalWriter
    run_id: str
    meta: RunMeta
    dry_run_report: DryRunReport
    marketing_db: MarketingStringDB
    assembly: _PackSetAssembly
    results: list[RealUnitResult]
    unit_records: list[UnitRecord]
    pack_set_results: list[PackSetResult]
    on_progress: RunProgress | None
    total: int
    stl_dl_root: Path
    #: The run's own folder in stl_tmp: every pack folder is made in it,
    #: and the joined archives in its `_scratch`.
    folder: Path
    scratch_root: Path
    #: Each pack folder the run made, and the unit that made it: a unit
    #: removes only its own, and the run's end what is left of them.
    made: dict[Path, str]
    #: The pack folders left in the run's folder for review, which its
    #: end keeps.
    left_for_review: set[Path]
    #: unit_id -> the tags the operator typed into the pre-check
    #: (planning/pack_tags.py), read once for the whole run.
    tag_choices: dict[str, list[str]]
    #: Who the tags below are recorded as having been added by. The
    #: session's user for a run started from the WebUI, and the first
    #: active admin for one started from a terminal. None only on an
    #: install with no admin at all, which cannot happen through any
    #: route that reaches here.
    acting_user_id: int | None

@dataclass(frozen=True)
class _UnitOutcome:
    """What one unit leaves for the loop to do.

    A RETURN VALUE rather than a `continue`, and that is the point of
    the function existing at all: the loop's last act is to tell this
    unit's pack set what became of it, and a branch that ended the
    iteration early would skip that silently. Every exit has to say what
    it wants, in a value the caller reads.
    """

    #: The pack this unit became, or None - a set member that did not
    #: land is what cancels its set.
    accepted_pack_id: int | None = None
    #: False for a unit that has ALREADY told the assembly what it is:
    #: the loose cover, which joins a set as a passenger rather than as
    #: a member the pack is built out of.
    tell_the_set: bool = True


@dataclass(frozen=True)
class _PreparedTree:
    """A download extracted into its stl_tmp folder and made ready to
    become a pack, or part of one - what every route into the library
    shares."""

    exec_result: UnitExecutionResult
    nested_result: UnitExecutionResult
    compaction_steps: list[CompactionStep]
    #: The `_img_` files the archive itself carried.
    original_images: list[str]
    #: (what it was called, what it is called) for each file or folder
    #: whose name was not UTF-8, read in a DOS code page, for the run's
    #: report.
    names_read: list[tuple[str, str]]


def _junk_kinds(conn: sqlite3.Connection, folder_id: int | None) -> frozenset[junk.JunkKind]:
    """The kinds of junk a library's Junk page has switched on - what a
    run removes from a download filed there."""
    library = library_folders.folder(conn, folder_id) if folder_id is not None else None
    return junk.kinds_of(library) if library is not None else frozenset(junk.DEFAULT_KINDS)


def _prepare_the_tree(
    run: _Run,
    up: IntakeUnitPlan,
    dest_dir: Path,
    timeout_seconds: float,
    kinds: frozenset[junk.JunkKind],
) -> _PreparedTree:
    """Extract `up` into `dest_dir` and put the tree in the shape a pack
    has: steps 1 and 2 here, the folder made and the download extracted
    into it, and the rest by execution/arrivals.py - writable, no
    symlinks, no macOS metadata, no junk of `kinds`, nested archives
    opened, wrapper folders compacted, files without an extension named,
    mislabelled files renamed, and the `_img_` files the archive carried
    read. Every step is journaled. Raises on a failure, which the
    caller's handler turns into a failed unit with its stl_tmp folder
    removed."""
    journal, scratch_root = run.journal, run.scratch_root

    def journaled(op: ExecutionOp) -> None:
        journal.append(up.unit.unit_id, up.unit.display_name, op.op, op.source, op.destination, op.detail)

    try:
        dest_dir.mkdir(exist_ok=False)
    except FileExistsError:
        raise FolderTaken(dest_dir) from None
    run.made[dest_dir] = up.unit.unit_id
    journal.append(up.unit.unit_id, up.unit.display_name, "mkdir", None, dest_dir)

    exec_result = extract_unit(up.unit, dest_dir, scratch_root, timeout_seconds)
    for op in exec_result.operations:
        journaled(op)
    if not exec_result.success:
        raise _raisable(exec_result)

    # Steps 3 to 9, in their one order, each journaled: writable, no links,
    # no Mac's files, the library's junk swept, the archives inside opened
    # and swept again, a folder holding nothing but one folder moved up. An
    # archive inside that does not open fails the unit, its operations
    # journaled first.
    try:
        shaped = arrivals.shape(dest_dir, kinds, timeout_seconds, name=up.unit.display_name, on_step=journaled)
    except arrivals.InsideFails as failed:
        raise _raisable(failed.result) from None
    nested_result, compaction_steps = shaped.nested, shaped.compaction

    # Steps 10 and 11, the names put right, and 12, the author's
    # pictures read once nothing moves any more and before this runner
    # writes anything of its own into the pack.
    arrivals.name_files(dest_dir, on_step=journaled)
    original_images = arrivals.pictures_carried_in(dest_dir)

    names_read = _own_names_read(up.unit) + [done.words(dest_dir) for done in shaped.names_read]
    return _PreparedTree(exec_result, nested_result, compaction_steps, original_images, names_read)


def _own_names_read(unit: IntakeUnit) -> list[tuple[str, str]]:
    """(what it was called, what it is called) for each of the download's
    own files renamed in stl_dl because its name was not UTF-8
    (planning/download_names.py)."""
    return [
        (source.read_from, source.name)
        for source in (*unit.sources, *(sidecar.file for sidecar in (*unit.cover_images, *unit.cover_videos)))
        if source.read_from
    ]


def _set_back_the_dates(
    journal: JournalWriter,
    unit: IntakeUnit,
    where: Path,
    *,
    joining: tuple[sqlite3.Connection, int, list[Path], str | None] | None = None,
) -> None:
    """Every file a run brings in dated in the future set back to the
    newest date of its pack, as the Extensions and dates step would
    (execution/future_dates.py): a new pack's whole tree at `where`, or
    with `joining`, (the database, the pack, the files copied into it,
    its `accepted_at`), the files a run added to a pack there before.
    Journaled and logged when it set any; never a reason for the
    download to fail."""
    try:
        if joining is None:
            done = future_dates.set_back_in_tree(where)
        else:
            conn, pack_id, files, accepted_at = joining
            done = future_dates.set_back_joining(conn, pack_id, files, accepted_at=accepted_at)
    except Exception:  # noqa: BLE001 - the step lists what is left ahead
        logger.exception("%s: could not set back the dates in the future", unit.display_name)
        return
    if done.empty:
        return
    logger.info("%s: %s", unit.display_name, done.describe())
    journal.append(unit.unit_id, unit.display_name, "cleanup", where, None, detail=done.describe())


def _process_unit(run: _Run, index: int, up: IntakeUnitPlan) -> _UnitOutcome:
    """One unit, all the way through: extracted or copied, compacted,
    categorized into stl_out, recorded, and its source deleted.

    Lifted out of run_batch, which was 854 lines with 636 of them in
    here. Everything it needs from the run is unpacked into the names
    the body already used, so the body reads exactly as it did as the
    inside of a loop - the change is what an exit does, not what the
    work is.
    """
    config, conn, journal = run.config, run.conn, run.journal
    run_id, meta, dry_run_report = run.run_id, run.meta, run.dry_run_report
    marketing_db, assembly = run.marketing_db, run.assembly
    results, unit_records, pack_set_results = run.results, run.unit_records, run.pack_set_results
    on_progress, total = run.on_progress, run.total
    stl_dl_root = run.stl_dl_root
    original_size = up.unit.total_size_bytes
    unit_start = time.monotonic()

    if up.cover_for and up.outcome is UnitOutcome.PLANNED:
        # A cover becomes a file inside somebody else's
        # pack, and that pack does not exist yet - its
        # archives may not even have been reached. So it is
        # handed to the assembly and copied as the set is
        # formed, which is also the only moment the folder
        # it belongs in has its final name.
        ready = assembly.unit_finished(
            up.unit.unit_id, up.unit.display_name, None, cover=up.unit
        )
        if ready is not None:
            pack_set_results.append(
                _form_the_pack_set(
                    conn, config, journal, assembly, ready, stl_dl_root, run.acting_user_id
                )
            )
        results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=(
                    RealUnitOutcome.EXTRACTED
                    if not up.unit.sources[0].path.exists()
                    else RealUnitOutcome.SKIPPED
                ),
                elapsed_seconds=time.monotonic() - unit_start,
                original_size_bytes=original_size,
            )
        )
        # "accepted" only when the source really is gone,
        # which is what `spent` below reads to forget the
        # set entry and what a tidy-up protects a unit by.
        unit_records.append(
            UnitRecord(
                unit_id=up.unit.unit_id,
                display_name=up.unit.display_name,
                kind=up.unit.kind.value,
                sources=[str(s.path) for s in up.unit.sources],
                destination_path="",
                outcome=(
                    "accepted" if not up.unit.sources[0].path.exists() else "skipped"
                ),
            )
        )
        meta.units = unit_records
        write_run_meta(config.config_path, meta)
        if on_progress is not None:
            on_progress.unit_finished(
                index, total, up.unit.display_name, original_size, 0, 0.0, []
            )
        # It has already told the assembly what it is - a cover, not
        # a member that failed to land - so the caller must not say
        # it again.
        return _UnitOutcome(tell_the_set=False)

    if deleted_as_already_held(up):
        return _delete_what_the_library_holds(run, index, up)

    if deleted_on_approval(up):
        return _delete_on_approval(run, index, up)

    if up.adds_to is not None and up.outcome is UnitOutcome.PLANNED:
        return _add_to_pack(run, index, up)

    if up.outcome is UnitOutcome.NEEDS_ATTENTION or up.destination is None:
        # Skipped, and nothing of it touched. An Unrecognized item and a
        # picture no pack was chosen for included: a run leaves them in
        # stl_dl, where their rows offer Delete….
        reasons = list(up.needs_attention_reasons)
        results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=RealUnitOutcome.SKIPPED,
                destination=up.destination,
                needs_attention_reasons=reasons,
                original_size_bytes=original_size,
            )
        )
        if on_progress is not None:
            on_progress.unit_finished(index, total, up.unit.display_name, original_size, 0, 0.0, reasons)
        # Nothing was touched, so a set this unit belongs to stays
        # pending and is built by a later run - which is what
        # `never_finished` then reports.
        return _UnitOutcome(tell_the_set=False)

    dest_dir = _work_dir(run, up)
    record = _record_unit(up.unit, str(dest_dir), dry_run_report.marketing_strings_db_version)
    unit_records.append(record)
    # Read at the bottom of this iteration by the pack-set
    # assembly. None all the way through unless this unit
    # becomes a pack that is fully its own - recorded, cover
    # detected, sources gone - because a pack set is built
    # only out of members that got all the way there.
    accepted_pack_id: int | None = None

    # The archive-tool budget scales with what this unit is expected to
    # produce, rather than one flat 600 s for a 3 MB zip and an 11.5 GB
    # RAR set alike. space_estimate is populated for every PLANNED unit
    # and is exact for most of them; None only defensively.
    timeout_seconds = effective_timeout_seconds(
        config.extraction_timeout_seconds,
        up.space_estimate.estimated_extracted_bytes if up.space_estimate else None,
    )

    try:
        prepared = _prepare_the_tree(
            run, up, dest_dir, timeout_seconds, _junk_kinds(conn, up.library.id if up.library else None)
        )
        exec_result, nested_result = prepared.exec_result, prepared.nested_result
        compaction_steps, original_images = prepared.compaction_steps, prepared.original_images

        # Planned to be deleted as it holds no model, only pictures and
        # documents - and deleted only once the download as it came out
        # agrees.
        if deleted_as_holding_no_model(up):
            other = junk.first_other_file(dest_dir)
            if other is None:
                return _delete_a_download_holding_no_model(run, index, up, record, dest_dir, unit_start)
            logger.info("%s holds %s after all, so it is imported", up.unit.display_name, access_problems.shown(other))

        # The image downloaded beside the archive, carried
        # into the pack it belongs to (architecture.md,
        # "Pack covers"), and named after that pack.
        #
        # It used to keep its own filename, on the grounds that the
        # folder name and the sidecar stem go through the naming chain
        # from the SAME source string and so normalise identically -
        # which covers.find_cover's name test then matches. True for a
        # name the chain produced, and false the moment somebody types
        # one: reported, three packs renamed in the pre-check arrived
        # with their video sitting in them and no cover at all, because
        # `Triceratops_f85c8126fe` is not `Magnetic Triceratops` by any
        # normalisation. The image half failed more quietly - "Sherob
        # and Gorrum" fell through to first_image and took `0.jpg` over
        # the picture that was downloaded for it.
        #
        # Renaming here rather than loosening that name test in
        # covers.py: the test is what tells a download sidecar from a
        # turntable or a tutorial, and it returned None for all 20
        # root-level videos in one library. A pack whose only root video
        # became its cover automatically would be wrong about most of
        # them. The fact worth keeping is that THIS file arrived with
        # THIS archive, and the way to keep it is to write it into the
        # name rather than re-derive it later from one.
        #
        # AFTER compaction, and that is not a detail:
        # compact_destination stops the moment the
        # destination root holds any file at all
        # (`if len(subdirs) != 1 or files: break`), so
        # copying this in first would leave every pack with
        # a sidecar wearing the redundant wrapper folder
        # compaction exists to remove. Before the move, so
        # they are part of scan_pack's manifest and of the
        # dest_manifest_hash reconcile compares against.
        #
        # EVERY ONE OF THEM, images and videos alike. The cover rules
        # prefer a video, but that preference is a default an admin can
        # reverse, and a preference is only reversible while the thing
        # it falls back to is still on disk. Carrying only the winner
        # would make the setting undoable without re-downloading - and
        # carrying only the FIRST of several would leave the rest to be
        # swept into the orphan bag and deleted from stl_dl.
        #
        # THE EXTENSION IS THE FILE'S OWN, NOT THE ONE IT ARRIVED WITH.
        # A vendor that serves an MP4 named `.gif` is renamed honest
        # here, at the one moment the file is being renamed anyway. That
        # is what lets every rule downstream - the root video test in
        # execution/covers.py, the playability test on the pack page -
        # go on reading an extension and be right. Fixing it here rather
        # than teaching each of them to sniff is one read against a
        # check in every reader, for ever.
        copied_sidecars: list[tuple[SourceFile, Path]] = []
        for sidecar in (*up.unit.cover_images, *up.unit.cover_videos):
            source = sidecar.file
            if not source.path.exists():
                continue
            sidecar_dest = pictures_beside.unique_destination(
                dest_dir, f"{dest_dir.name}{pictures_beside.honest_suffix(source)}"
            )
            copy_file(source.path, sidecar_dest)
            journal.append(
                up.unit.unit_id, up.unit.display_name, "copy", source.path, sidecar_dest
            )
            copied_sidecars.append((source, sidecar_dest))

        stl_out_dest = up.destination.stl_out_path
        if stl_out_dest.exists():
            # Before the dates below are touched. The same refusal comes
            # from the move itself, for a folder made while it copied.
            raise PlaceTaken(stl_out_dest)

        # The dates in the future set back, the last change in stl_tmp,
        # once the sidecars are in: the files are the tool's own here,
        # so the date chosen is set, and the move keeps it.
        _set_back_the_dates(journal, up.unit, dest_dir)

        # Into the library the re-run pre-check resolved for it
        # (planning/library_choice.py), which the destination is inside.
        categorize_into_stl_out(
            dest_dir,
            stl_out_dest,
            stl_tmp_root=run.folder,
            stl_out_root=up.library.path,
            config_path=config.config_path,
            # A folder of this run's own, so the tidy-up of one cut off
            # removes it whole; it is gone once the pack has its place.
            staging=lambda staged: journal.append(
                up.unit.unit_id, up.unit.display_name, "mkdir", dest_dir, staged, detail="its name until it is whole"
            ),
            landed=lambda: journal.append(
                up.unit.unit_id, up.unit.display_name, "move", dest_dir, stl_out_dest
            ),
        )
        record.destination_path = str(stl_out_dest)
        # Reuse the hash pre-check already computed (planning/
        # dryrun.py) instead of reading the same archive a second
        # time - only recomputed when pre-check had no db yet to
        # check against (a from-scratch install's very first run).
        record.source_hash = up.source_hash if up.source_hash is not None else hash_source(up.unit)

        # THE walk. This tree used to be walked four times per accepted
        # unit - once for the size, once for the manifest hash, and
        # twice inside record_accepted_unit (resin detection, then model
        # rows). Counted on a real 653-file pack, that was 4,383
        # stat/lstat syscalls against 917 for this one, and every one of
        # them is an NFS round trip.
        #
        # After the move, deliberately: dest_manifest_hash is
        # a signature of what is in stl_out, so computing it
        # from the stl_tmp tree would attest to the source
        # instead - and this is the hash reconcile later
        # compares against to detect drift.
        scan = scan_pack(stl_out_dest)
        extracted_size = _total_bytes(scan)
        # NULL rather than a hash over a subset when a file
        # could not be stat'ed, same rule execution/
        # reconcile.py applies - a silently partial signature
        # would read as real drift later.
        record.dest_manifest_hash = (
            None if not scan.complete else manifest_hash_from_entries(scan.manifest_entries)
        )

        record.outcome = (
            "extracted_partial" if exec_result.missing_files else "extracted"
        )
        # Recording into library_db, then deleting the stl_dl source,
        # both happen unconditionally. Isolated in its own try/except so
        # a failure here (DB hiccup, permission error) never misreports
        # this unit's successful extraction as FAILED - it just stays
        # "extracted" (safe, undoable, retriable on the next run)
        # instead of becoming permanent.
        try:
            # What the pre-check's Tech cell showed, which is what the
            # pack gets; a name typed in its Pack name box is the one
            # chosen for it.
            pack_id = library_db.record_accepted_unit(
                conn,
                run_id,
                record,
                scan,
                print_technology=assembly.technology_for(up),
                chosen=up.destination.hand_set,
            )
            for name in run.tag_choices.get(up.unit.unit_id, ()):
                # The tags typed into the pre-check
                # (planning/pack_tags.py), written the moment
                # the pack they describe exists.
                #
                # In the SAME try/except as everything else
                # this unit records, and that is the right
                # place rather than a safer-looking one of its
                # own: a tag that did not get written is
                # exactly the class of failure this block's
                # docstring is about - it must never turn a
                # successfully extracted unit into a FAILED
                # one. The unit stays "extracted", which is
                # undoable and retriable.
                #
                # By NAME, because the tag row may not exist
                # either - add_tag_to_packs mints it if nobody
                # has - and idempotent per pack, so a retry
                # after a half-written unit adds nothing twice.
                library_db.add_tag_to_packs(
                    conn, [pack_id], name, user_id=run.acting_user_id
                )
            if original_images:
                # With the pack, in the same try/except as everything
                # else this unit records: a pack whose originals are not
                # written down is a pack whose author's pictures the
                # next backfill may overwrite.
                library_db.record_pack_original_images(conn, pack_id, original_images)
            if exec_result.missing_files:
                # Recorded WITH the pack, in the same
                # try/except, because a partial pack that
                # does not say it is partial is the one
                # genuinely bad outcome here: it looks
                # complete and silently is not.
                library_db.record_pack_missing_files(
                    conn,
                    pack_id,
                    [
                        (entry.relative_path, entry.size_bytes, entry.reason)
                        for entry in exec_result.missing_files
                    ],
                )
            # Detected HERE and not left to reconcile. A run
            # that produced a pack with an image in it -
            # whether this run copied the image in or the
            # archive always contained one - should produce
            # a pack with a cover, without anyone having to
            # refresh the library afterwards. It costs no extra
            # filesystem walk: `scan` is the one this unit
            # already made, and the only added read is
            # hashing the single file it settles on.
            detected = covers.detect_cover(
                conn,
                pack_id,
                stl_out_dest,
                stl_out_dest.name,
                scan.manifest_entries,
                marketing_db,
            )
            # Rendered here too, unlike a model thumbnail.
            # The reason they differ: a model render is ~37 s
            # and needs a process pool, so it is a separate
            # library-wide pass; a cover is one JPEG decode,
            # measured at ~12 ms against the real library.
            # Deferring that would mean a finished run still
            # showing borrowed model thumbnails until someone
            # pressed a second button.
            if detected is not None:
                covers.render_and_record(conn, pack_id, stl_out_dest)
            # The same deterministic sweep reconcile runs, so
            # a vendor logo extracted into two packs is
            # dropped by one rule rather than two that
            # disagree.
            library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES)
            # The pictures and videos beside it only once each has
            # actually been copied. The journal entry for that copy is
            # already written and fsync'd, so this cannot delete a sidecar
            # that has no copy anywhere.
            _delete_sources(
                journal,
                up.unit,
                [*(source.path for source in up.unit.sources), *(sidecar.path for sidecar, _dest in copied_sidecars)],
                stl_dl_root,
            )
            record.outcome = "accepted"
            accepted_pack_id = pack_id
        except Exception as e:
            # This used to be logged and nowhere else, so an
            # extracted-but-unrecorded unit was indistinguishable from
            # an accepted one in meta.json AND in the run report. The
            # detail rides on the UnitRecord (durable) and is threaded
            # onto the RealUnitResult below, which is what
            # report/render.py splits its "extracted but not recorded"
            # section on.
            record.error_detail = f"{type(e).__name__}: {e}"
            logger.exception(
                "failed to record unit %s into library_db after successful extraction",
                up.unit.display_name,
            )
        if accepted_pack_id is not None:
            _index_accepted_pack(conn, accepted_pack_id, stl_out_dest, up.unit.display_name, scan)
        meta.units = unit_records
        write_run_meta(config.config_path, meta)

        elapsed = time.monotonic() - unit_start
        results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=RealUnitOutcome.EXTRACTED,
                destination=up.destination,
                error_detail=record.error_detail,
                operation_summary=[op.op for op in exec_result.operations]
                + [op.op for op in nested_result.operations]
                + ["compact"] * len(compaction_steps)
                + ["categorize"],
                original_size_bytes=original_size,
                extracted_size_bytes=extracted_size,
                elapsed_seconds=elapsed,
                missing_files=[
                    (entry.relative_path, entry.size_bytes, entry.reason)
                    for entry in exec_result.missing_files
                ],
                names_read=prepared.names_read,
            )
        )
        if on_progress is not None:
            on_progress.unit_finished(
                index, total, up.unit.display_name, original_size, extracted_size, elapsed, []
            )
    except PlaceTaken as taken:
        # A late collision: the destination in the library appeared
        # between the pre-check and the move. It is not a failure - the
        # extracted content is good, and only the move is blocked - so it
        # is left for review in the run's folder in stl_tmp, which then
        # stays, and must not go through the handler below, which rmtrees
        # the folder. This function then returns with accepted_pack_id
        # still None, which is what tells the set it lost a member.
        #
        # There is no stl_out tree to scan, so the size comes from what is
        # left behind.
        extracted_size = _total_bytes(scan_pack(dest_dir, every_name=True))
        run.left_for_review.add(dest_dir)
        record.outcome = "skipped"
        elapsed = time.monotonic() - unit_start
        logger.warning("left %s in %s: %s", up.unit.display_name, dest_dir, taken)
        results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=RealUnitOutcome.SKIPPED,
                destination=up.destination,
                needs_attention_reasons=[NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT],
                # Where the files are: the run's report shows it on the
                # item's row.
                error_detail=f"{up.destination.stl_out_path} is already there. The unpacked files are in {dest_dir}.",
                original_size_bytes=original_size,
                extracted_size_bytes=extracted_size,
                elapsed_seconds=elapsed,
            )
        )
        if on_progress is not None:
            on_progress.unit_finished(
                index, total, up.unit.display_name, original_size, extracted_size, elapsed,
                [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT],
            )
    except FolderTaken:
        _skip_for_a_taken_folder(run, index, up, record, dest_dir, unit_start)
    except Exception as e:  # noqa: BLE001 - a single unit's failure must not abort the batch
        _remove_its_folder(run, up, dest_dir, str(e))
        reason = _reason_it_failed(config, up.unit, e)
        record.outcome = "failed"
        record.error_detail = str(e)
        elapsed = time.monotonic() - unit_start
        results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=RealUnitOutcome.FAILED,
                destination=up.destination,
                needs_attention_reasons=[reason],
                error_detail=str(e),
                original_size_bytes=original_size,
                elapsed_seconds=elapsed,
            )
        )
        if on_progress is not None:
            on_progress.unit_finished(
                index, total, up.unit.display_name, original_size, 0, elapsed,
                [reason],
            )

    return _UnitOutcome(accepted_pack_id=accepted_pack_id)


def _delete_a_download_holding_no_model(
    run: _Run, index: int, up: IntakeUnitPlan, record: UnitRecord, dest_dir: Path, unit_start: float
) -> _UnitOutcome:
    """Delete a download that holds no model, only pictures, documents and junk,
    filed for a library whose Junk page deletes packs like that. It has been
    extracted, and what came out holds nothing else: the extracted copy goes,
    then the download and the pictures beside it, each through _delete_source,
    journaled before it happens, so a tidy-up protects the unit as it protects an
    accepted one."""
    no_model = up.no_model
    run.journal.append(up.unit.unit_id, up.unit.display_name, "cleanup", dest_dir, None, detail="holds no model")
    shutil.rmtree(dest_dir, ignore_errors=True)
    record.destination_path = ""
    record.outcome = "skipped"
    deleted = False
    try:
        _delete_sources(run.journal, up.unit, _files_of(up.unit), run.stl_dl_root, record=record)
        deleted = True
        note = f"Deleted: no model, only {no_model.holds}. “{no_model.library}” deletes packs without a model."
    except Exception as e:  # noqa: BLE001 - one unit's failure is that unit's
        logger.exception("could not finish deleting %s", up.unit.display_name)
        record.error_detail = str(e)
        note = f"Not all of the download could be deleted: {e}"
    run.meta.units = run.unit_records
    write_run_meta(run.config.config_path, run.meta)
    elapsed = time.monotonic() - unit_start
    run.results.append(
        RealUnitResult(
            unit=up.unit,
            outcome=RealUnitOutcome.SKIPPED,
            destination=up.destination,
            needs_attention_reasons=[NeedsAttentionReason.HOLDS_NO_MODEL],
            original_size_bytes=up.unit.total_size_bytes,
            elapsed_seconds=elapsed,
            note=note,
            source_deleted=deleted,
        )
    )
    if run.on_progress is not None:
        if deleted:
            run.on_progress.unit_deleted(
                index, run.total, up.unit.display_name,
                f"it holds no model, only {no_model.holds}, and “{no_model.library}” deletes packs like that",
            )
        run.on_progress.unit_finished(
            index, run.total, up.unit.display_name, up.unit.total_size_bytes, 0, elapsed,
            [NeedsAttentionReason.HOLDS_NO_MODEL],
        )
    return _UnitOutcome(tell_the_set=False)


def _delete_what_the_library_holds(run: _Run, index: int, up: IntakeUnitPlan) -> _UnitOutcome:
    """Delete a download every file of which is already in one pack - once that
    is proven file by file by SHA-256, with the pack itself re-read where it
    has changed (execution/containment.py).

    One file not proven and nothing is deleted: the download stays in
    stl_dl, and the note says why. Every deletion goes through
    _delete_source, so it is journaled before it happens and a tidy-up protects
    the unit exactly as it protects an accepted one."""
    unit_start = time.monotonic()
    pack = up.content_verdict.pack
    pack_dir = Path(pack.stl_out_path)
    record = UnitRecord(
        unit_id=up.unit.unit_id,
        display_name=up.unit.display_name,
        kind=up.unit.kind.value,
        sources=[str(s.path) for s in up.unit.sources],
        destination_path=str(pack_dir),
        outcome="skipped",
    )
    run.unit_records.append(record)
    proof = containment.prove_contained(
        run.conn,
        up.unit,
        pack.pack_id,
        pack_dir,
        timeout_seconds=effective_timeout_seconds(
            run.config.extraction_timeout_seconds, up.content_verdict.compared_bytes
        ),
    )
    deleted = False
    if proof.proven:
        try:
            _delete_sources(run.journal, up.unit, _files_of(up.unit), run.stl_dl_root, record=record)
            deleted = True
            held = "the one file is" if proof.files == 1 else f"all {proof.files} files are"
            note = f"Deleted: {held} in the pack “{pack.name}”, confirmed by SHA-256."
        except Exception as e:  # noqa: BLE001 - one unit's failure is that unit's
            logger.exception("could not finish deleting %s", up.unit.display_name)
            record.error_detail = str(e)
            note = f"Every file is in the pack “{pack.name}”, but not all of the download could be deleted: {e}"
    else:
        note = f"Kept: {proof.why}."
        logger.info("kept %s: %s", up.unit.display_name, proof.why)
    run.meta.units = run.unit_records
    write_run_meta(run.config.config_path, run.meta)
    elapsed = time.monotonic() - unit_start
    run.results.append(
        RealUnitResult(
            unit=up.unit,
            outcome=RealUnitOutcome.SKIPPED,
            destination=up.destination,
            needs_attention_reasons=[NeedsAttentionReason.ALREADY_IN_LIBRARY],
            original_size_bytes=up.unit.total_size_bytes,
            elapsed_seconds=elapsed,
            note=note,
            source_deleted=deleted,
        )
    )
    if run.on_progress is not None:
        if deleted:
            run.on_progress.unit_deleted(
                index, run.total, up.unit.display_name, f"every file of it is already in the pack “{pack.name}”"
            )
        run.on_progress.unit_finished(
            index, run.total, up.unit.display_name, up.unit.total_size_bytes, 0, elapsed,
            [NeedsAttentionReason.ALREADY_IN_LIBRARY],
        )
    return _UnitOutcome(tell_the_set=False)


def _delete_on_approval(run: _Run, index: int, up: IntakeUnitPlan) -> _UnitOutcome:
    """Delete the very archive a pack was made from, which the operator
    ticked "Delete in the run" for.

    No proof, and that is the point of the box: its files could not all
    be found in the pack - the pack was edited, or the download cannot be
    listed - so nothing CAN be proven, and the approval stands in for it.
    What still holds is what the pre-check this run just made found: the
    archive's bytes are the ones the pack was made from (the approval is
    applied only against that same pack, planning/delete_choices.py), and
    nothing else is wrong with it. The approval is of the archive: each
    picture beside it is seen in the pack first, copied in if the pack
    lacks it, and one that cannot be keeps all of the download. The
    deletions go through _delete_source, journaled before they happen, as
    a proven deletion's do."""
    unit_start = time.monotonic()
    pack = up.same_archive
    record = UnitRecord(
        unit_id=up.unit.unit_id,
        display_name=up.unit.display_name,
        kind=up.unit.kind.value,
        sources=[str(s.path) for s in up.unit.sources],
        destination_path=pack.stl_out_path,
        outcome="skipped",
    )
    run.unit_records.append(record)
    deleted = False
    try:
        pictures = pictures_beside.see_them_in_the_pack(
            run.conn,
            up.unit,
            pack.pack_id,
            run.marketing_db,
            copy=lambda source, final: _copy_into_the_pack(run.journal, up.unit, source, final),
        )
        _delete_sources(run.journal, up.unit, _files_of(up.unit), run.stl_dl_root, record=record)
        deleted = True
        note = f"Deleted, as you approved: the pack “{pack.name}” was made from this archive."
        if pictures.describe():
            said = pictures.describe()
            note += f" {said[0].upper()}{said[1:]}."
    except Exception as e:  # noqa: BLE001 - one unit's failure is that unit's
        logger.exception("could not finish deleting %s", up.unit.display_name)
        record.error_detail = str(e)
        note = (
            f"You approved the deletion, but not all of the download could be deleted: {e}"
            if record.outcome == "accepted"
            else f"You approved the deletion, but the download was kept: {e}"
        )
    run.meta.units = run.unit_records
    write_run_meta(run.config.config_path, run.meta)
    elapsed = time.monotonic() - unit_start
    run.results.append(
        RealUnitResult(
            unit=up.unit,
            outcome=RealUnitOutcome.SKIPPED,
            destination=up.destination,
            needs_attention_reasons=[NeedsAttentionReason.ALREADY_IN_LIBRARY],
            original_size_bytes=up.unit.total_size_bytes,
            elapsed_seconds=elapsed,
            note=note,
            source_deleted=deleted,
        )
    )
    if run.on_progress is not None:
        if deleted:
            run.on_progress.unit_deleted(
                index, run.total, up.unit.display_name,
                f"you approved it, as the archive the pack “{pack.name}” was made from",
            )
        run.on_progress.unit_finished(
            index, run.total, up.unit.display_name, up.unit.total_size_bytes, 0, elapsed,
            [NeedsAttentionReason.ALREADY_IN_LIBRARY],
        )
    return _UnitOutcome(tell_the_set=False)


def _add_to_pack(run: _Run, index: int, up: IntakeUnitPlan) -> _UnitOutcome:
    """"Add the new files to <pack>": the download is extracted and prepared
    in stl_tmp exactly as a new pack would be, and then only the files the
    pack does not already hold are copied into it.

    Held is decided by SHA-256, against the pack as it is now - re-read where
    it changed - so this does not trust the pre-check's CRC32 any more than a
    deletion does. A file lands where the download's layout, lined up with the
    pack's by the files the two share, puts it (content_verdict.land); one
    whose path the pack already uses for different bytes is kept BESIDE it as
    `name (2).ext`, so nothing in the pack is ever overwritten. A picture
    beside the archive lands at the pack's root under the pack's name, as it
    does for a new pack.

    The order is the accept path's: every copy journaled, then the
    sources deleted, then the pack's rows brought up to date. A crash
    before the deletions leaves the copies for a tidy-up to remove - each is a
    file, and a tidy-up unlinks a file - and the download untouched."""
    config, conn, journal = run.config, run.conn, run.journal
    target = up.adds_to
    pack_dir = Path(target.stl_out_path)
    original_size = up.unit.total_size_bytes
    unit_start = time.monotonic()
    dest_dir = _work_dir(run, up)
    record = _record_unit(up.unit, str(pack_dir), run.dry_run_report.marketing_strings_db_version)
    run.unit_records.append(record)
    timeout_seconds = effective_timeout_seconds(
        config.extraction_timeout_seconds,
        up.space_estimate.estimated_extracted_bytes if up.space_estimate else None,
    )
    try:
        # In the pack's own library, refused before anything is extracted
        # when that library cannot be written: the download is kept, with
        # the sentence.
        pack_row = library_db.get_pack(conn, target.pack_id)
        if pack_row is None:
            raise RuntimeError(f"the pack {target.name!r} is no longer in the library")
        library = library_folders.library_of(conn, pack_row)
        library_folders.refuse_writes(conn, library, "added to")
        pack_folder_within_library(pack_dir, library.path, action="add files to")
        if not pack_dir.is_dir():
            raise RuntimeError(f"the pack {target.name!r} is no longer at {pack_dir}")
        prepared = _prepare_the_tree(run, up, dest_dir, timeout_seconds, junk.kinds_of(library))
        if prepared.exec_result.missing_files:
            # Adding part of a download and deleting all of it would lose
            # what did not come out; a new pack records its gaps, but a
            # pack that exists has no place to say which ones are this
            # download's.
            raise RuntimeError(
                "Not every file could be unpacked, so nothing was added to the pack, and the download was kept."
            )
        added, beside, held = _copy_in_what_the_pack_lacks(run, up, dest_dir, pack_dir, target.pack_id, prepared)
        # Before the pack's rows are read again below, which then keep
        # the date each has.
        _set_back_the_dates(
            journal, up.unit, pack_dir,
            joining=(conn, target.pack_id, [path for path, _size in added], pack_row["accepted_at"]),
        )

        there = [path for path in _files_of(up.unit) if os.path.lexists(path)]
        _delete_sources(journal, up.unit, there, run.stl_dl_root)
        record.outcome = "accepted"
        # What is left in stl_tmp is only what the pack already held.
        journal.append(up.unit.unit_id, up.unit.display_name, "cleanup", dest_dir, None, detail="already in the pack")
        shutil.rmtree(dest_dir, ignore_errors=True)

        try:
            refreshed = refresh_pack(conn, target.pack_id, pack_dir, run.marketing_db)
            logger.info(
                "added %d file(s) to %s: %d model row(s) added", len(added), target.name, refreshed.models_added
            )
        except Exception:  # noqa: BLE001 - the files are in; the rows are reconcile's to catch up
            logger.exception("added files to %s but could not update its records; reconcile will", target.name)

        copied_bytes = sum(size for _path, size in added)
        new = f"{len(added):,} new {'file' if len(added) == 1 else 'files'}"
        if beside:
            new += (
                f", {f'{beside:,} of them ' if len(added) > 1 else ''}under a name with (2), because the pack has "
                "another file of the same name"
            )
        note = f"Added {new}." + (f" The pack already had {held:,} of the files." if held else "")
        run.meta.units = run.unit_records
        write_run_meta(config.config_path, run.meta)
        elapsed = time.monotonic() - unit_start
        run.results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=RealUnitOutcome.EXTRACTED,
                destination=up.destination,
                original_size_bytes=original_size,
                extracted_size_bytes=copied_bytes,
                elapsed_seconds=elapsed,
                note=note,
                added_to=target.name,
                added_to_path=pack_dir,
                names_read=prepared.names_read,
            )
        )
        if run.on_progress is not None:
            run.on_progress.unit_finished(
                index, run.total, up.unit.display_name, original_size, copied_bytes, elapsed, []
            )
    except FolderTaken:
        _skip_for_a_taken_folder(run, index, up, record, dest_dir, unit_start)
    except Exception as e:  # noqa: BLE001 - a single unit's failure must not abort the batch
        _remove_its_folder(run, up, dest_dir, str(e))
        reason = _reason_it_failed(config, up.unit, e)
        if record.outcome != "accepted":
            record.outcome = "failed"
        record.error_detail = str(e)
        run.meta.units = run.unit_records
        write_run_meta(config.config_path, run.meta)
        elapsed = time.monotonic() - unit_start
        run.results.append(
            RealUnitResult(
                unit=up.unit,
                outcome=RealUnitOutcome.FAILED,
                destination=up.destination,
                needs_attention_reasons=[reason],
                error_detail=str(e),
                original_size_bytes=original_size,
                elapsed_seconds=elapsed,
            )
        )
        if run.on_progress is not None:
            run.on_progress.unit_finished(
                index, run.total, up.unit.display_name, original_size, 0, elapsed, [reason]
            )
    return _UnitOutcome(tell_the_set=False)


def _copy_in_what_the_pack_lacks(
    run: _Run,
    up: IntakeUnitPlan,
    dest_dir: Path,
    pack_dir: Path,
    pack_id: int,
    prepared: _PreparedTree,
) -> tuple[list[tuple[Path, int]], int, int]:
    """Copy into the pack every prepared file, and every picture beside the
    archive, whose bytes it does not hold. Returns (what was copied, with
    sizes; how many went beside a different file as "name (2)"; how many
    the pack already held)."""
    conn, journal = run.conn, run.journal
    by_sha = pictures_beside.held_by_hash(conn, pack_id, pack_dir)

    incoming: list[tuple[str, bytes, int]] = []
    # Every name, one that is not UTF-8 too: the download goes once this
    # is done, so what is not copied is lost. In the pack, the reading
    # leaves such a file out and names it.
    for f in scan_pack(dest_dir, every_name=True).files:
        if f.is_symlink:
            continue
        _crc, digest, read = content_index.hash_file(dest_dir / f.relative_path)
        incoming.append((f.relative_path, digest, read))
    offset = content_verdict.learn_offset([(path, by_sha[digest]) for path, digest, _ in incoming if digest in by_sha])

    added: list[tuple[Path, int]] = []
    beside = held = 0
    originals: set[str] = set()
    for relative_path, digest, size in incoming:
        if digest in by_sha:
            held += 1
            continue
        wanted = ensure_within(
            pack_dir / content_verdict.land(relative_path, offset), pack_dir, action="add to", root_label="pack"
        )
        library_permissions.make_dirs(wanted.parent)
        final = pictures_beside.unique_destination(wanted.parent, wanted.name)
        _copy_into_the_pack(journal, up.unit, dest_dir / relative_path, final)
        added.append((final, size))
        beside += final != wanted
        if relative_path in prepared.original_images:
            originals.add(final.relative_to(pack_dir).as_posix())
        by_sha.setdefault(digest, []).append(final.relative_to(pack_dir).as_posix())

    pictures = pictures_beside.copy_in_the_lacking(
        up.unit,
        pack_dir,
        by_sha,
        copy=lambda source, final: _copy_into_the_pack(journal, up.unit, source, final),
    )
    added += pictures.added
    beside += pictures.beside
    held += pictures.held

    if originals:
        # An `_img_` file the archive brought is the author's, and stays
        # one in this pack too - added to the ones it already has, never
        # in place of them.
        library_db.record_pack_original_images(
            conn, pack_id, library_db.pack_original_images(conn, pack_id) | originals
        )
    return added, beside, held


def _index_accepted_pack(conn, pack_id: int, pack_dir: Path, display_name: str, scan: PackScan) -> None:
    """Record what the pack a run just accepted holds, so the next download
    of the same content is recognised without anyone importing anything.

    Right after the accept, not at the end of the run: the files were just
    written, a run stopped halfway keeps what it indexed, and a pack set
    formed later in the same run inherits its members' rows through the
    merge instead of being read a second time.

    From THE walk the accept already made (one walk per pack, because every
    stat is an NFS round trip). It is complete for what the accept wrote:
    sidecars are copied in before the move it walks, and the tool's own
    `_img_` poster, written after, is left out of the index anyway. A
    pack-set cover copied in later is recorded by _attach_pack_set_cover
    itself.

    After the accept and outside it, like the cover rendering above it: the
    unit is already accepted and its source deleted, and an index that
    could not be written is a pack the next library-wide pass reads, never
    a reason to report the unit as anything but accepted.
    """
    try:
        outcome = content_index.index_pack(conn, pack_id, pack_dir, scan=scan)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("could not index the content of %s; the next index pass will", display_name)
        return
    logger.info(
        "indexed %s: %d file(s), %d byte(s) read",
        display_name,
        outcome.hashed,
        outcome.bytes_read,
    )


def run_batch(
    config: Config,
    on_progress: RunProgress | None = None,
    *,
    cancel: threading.Event | None = None,
    acting_user_id: int | None = None,
    listed: PreparedList | None = None,
) -> RunReport:
    """`listed` is what the Prepare it was pressed after listed, and the
    run files only those downloads, as they were then
    (planning/prepared_list.py); its report names the others, left in
    the download folder for the next Prepare. None files every download,
    as `omnichest3d run` does: the command line has no list.

    `cancel` stops the run between units, and a canceled run must leave
    no incomplete, hanging or partial pack. The loop below gives that
    for free because the check sits in exactly ONE place - the top of
    the per-unit block, above the `mkdir`
    - so a unit is either untouched (source still in stl_dl, nothing in
    stl_tmp or stl_out) or fully accepted. There is no third state,
    because the block is never entered part-way. See
    omnichest3d/cancellation.py.

    A cancelled run still finishes as `completed`, with the units it did
    not reach reported as skipped. That is not cosmetic: an unfinished
    run is one a restart cut off, and the next Run… would tidy up a run
    that made nothing. And a skipped unit keeps its hand-set name, by
    the same rule every other skip follows - see `spent` at the bottom.

    The run's id is in run_state.RUNNING_HERE while this runs, so it is
    never taken for one a restart cut off (run_state.cut_off).
    """
    _tidy_a_cut_off_run(config, cancel)
    run_id = _new_run_id()
    RUNNING_HERE.add(run_id)
    try:
        return _run(config, run_id, on_progress, cancel, acting_user_id, listed)
    except Exception as exc:
        _record_the_error(config, run_id, exc)
        raise
    finally:
        RUNNING_HERE.discard(run_id)


def _record_the_error(config: Config, run_id: str, exc: Exception) -> None:
    """Writes the error that ended a run into its meta, so the tidy-up
    says what ended it instead of blaming a stop of the server. Only a
    run that got as far as writing its meta has anything to tidy, and
    nothing here may hide the error itself."""
    try:
        meta = read_run_meta(config.config_path, run_id)
        if meta is None or meta.status != "in_progress":
            return
        meta.failed = str(exc) or type(exc).__name__
        meta.failed_at = now_iso()
        write_run_meta(config.config_path, meta)
    except Exception:  # noqa: BLE001 - the run's own error is the one to raise
        logger.exception("could not write down the error that ended the run %s", run_id)


def _run(
    config: Config,
    run_id: str,
    on_progress: RunProgress | None,
    cancel: threading.Event | None,
    acting_user_id: int | None,
    listed: PreparedList | None = None,
) -> RunReport:
    """run_batch's body, the run's id taken."""
    # Folders a delete had to leave for files still open elsewhere, removed
    # now if those have gone.
    locked_leftovers.sweep(config.config_path)

    meta = RunMeta(
        run_id=run_id,
        status="in_progress",
        started_at=now_iso(),
        pid=os.getpid(),
        pid_started=process_started(os.getpid()),
    )
    write_run_meta(config.config_path, meta)
    write_current_run_pointer(config.config_path, run_id)

    # Everything up to the per-unit loop touches nothing, so a failure in
    # it must not leave the run `in_progress`: that blocked every later
    # Run until somebody took back a run with nothing to take back - a
    # locked database, an NFS error in the scan, anything. It is closed
    # as completed with no units, and the error goes on up. A crash
    # INSIDE the loop is different and stays in progress, because there a
    # unit may be half done.
    try:
        if on_progress is not None:
            on_progress.scan_started()
        verify_progress = _VerifyPhaseAdapter(on_progress) if on_progress is not None else None
        # The verify phase is the full pre-check scan again, which at target
        # scale is the longest thing a run does before it touches anything -
        # so Stop has to work during it too, or the button is dead for the
        # first hour. A cancel here leaves `unit_plans` holding whatever was
        # verified, and the loop below then breaks on its first iteration and
        # reports all of them as not reached. Nothing was touched either way.
        dry_run_report = run_dry_run(config, on_progress=verify_progress, cancel=cancel, listed=listed)
        # Loaded once for the run: the accept path below hands it to
        # execution/covers.py, which compares an image's name with the pack's
        # through the same naming chain planning/destination.py uses.
        marketing_db = load_with_override(config.config_path)
        _record_the_libraries(config)
        # The last thing before the loop: an empty folder is all a failure
        # from here on can leave.
        folder = _make_the_run_folder(config, meta)
    except BaseException:
        meta.status = "completed"
        meta.completed_at = now_iso()
        write_run_meta(config.config_path, meta)
        raise
    scratch_root = folder / scratch_folders.RUN_SCRATCH_NAME
    made: dict[Path, str] = {}
    left_for_review: set[Path] = set()
    stl_dl_root = config.stl_dl_path.resolve()

    total = len(dry_run_report.unit_plans)
    if on_progress is not None:
        on_progress.scan_finished(total)
    if dry_run_report.not_listed:
        logger.info(
            "left %d download(s) its Prepare did not list in the download folder: %s",
            len(dry_run_report.not_listed),
            ", ".join(dry_run_report.not_listed),
        )

    results: list[RealUnitResult] = []
    unit_records: list[UnitRecord] = []
    # The packs this run was asked to build out of several archives each
    # (planning/pack_sets.py). Built from the verify scan just done, so
    # it is the same answer the operator was shown - and empty for every
    # batch nobody grouped anything in, which costs nothing.
    assembly = _PackSetAssembly(dry_run_report.pack_sets)
    pack_set_results: list[PackSetResult] = []
    # The index the cancel check broke on, or None. Not a bool: the units
    # from here on are the ones to report as not reached.
    stopped_at: int | None = None

    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    try:
        with JournalWriter(config.config_path, run_id) as journal:
            # Everything one unit's work needs, gathered once. The lists
            # are this run's own and are appended to as it goes.
            run = _Run(
                config=config,
                conn=conn,
                journal=journal,
                run_id=run_id,
                meta=meta,
                dry_run_report=dry_run_report,
                marketing_db=marketing_db,
                assembly=assembly,
                results=results,
                unit_records=unit_records,
                pack_set_results=pack_set_results,
                on_progress=on_progress,
                total=total,
                stl_dl_root=stl_dl_root,
                folder=folder,
                scratch_root=scratch_root,
                made=made,
                left_for_review=left_for_review,
                tag_choices=pack_tags.load(config.config_path),
                # Resolved once, here, rather than per unit: it is a
                # database read, and the answer cannot change mid-run in
                # any way this run should follow.
                acting_user_id=acting_user_id or library_db.first_active_admin_id(conn),
            )
            for index, up in enumerate(dry_run_report.unit_plans):
                # THE cancel check, and deliberately the only one in this
                # function (omnichest3d/cancellation.py states the rule;
                # this is the instance it exists for). Above
                # on_progress, above the NEEDS_ATTENTION branch, above
                # `dest_dir.mkdir` - above every line
                # that can put a byte anywhere. Everything below it is
                # one unit's worth of work that runs to completion.
                #
                # A cancel arriving mid-unit therefore waits for that
                # unit: about two minutes for the largest real archive
                # (11.5 GB). That wait is the price of the guarantee, and
                # the Stop button says so rather than implying otherwise.
                if is_cancelled(cancel):
                    stopped_at = index
                    break
                if on_progress is not None:
                    on_progress.unit_started(index, total, up.unit.display_name, up.unit.total_size_bytes)

                outcome = _process_unit(run, index, up)

                # The last thing each iteration does, and OUTSIDE
                # _process_unit rather than at the end of its accept
                # path - which is not tidiness. A MergeRefused raised in
                # there would be caught by that function's broad
                # handler, which would rmtree a dest_dir that has
                # already been moved away and report a unit that
                # extracted perfectly well as FAILED.
                #
                # Every exit reaches here, which is the point: a member
                # that failed reports its absence, and that is what
                # cancels the set (see _PackSetAssembly). A unit cannot
                # skip it by accident - _UnitOutcome makes each exit say
                # what it wants done.
                if assembly and outcome.tell_the_set:
                    ready = assembly.unit_finished(
                        up.unit.unit_id, up.unit.display_name, outcome.accepted_pack_id
                    )
                    if ready is not None:
                        pack_set_results.append(
                            _form_the_pack_set(
                                conn, config, journal, assembly, ready, stl_dl_root, run.acting_user_id
                            )
                        )

            # Every unit the run never got to, recorded as skipped rather
            # than dropped out of the report. Synthesized in one pass
            # here instead of by letting the loop run on and short-
            # circuit each one: the loop would publish a progress line
            # per unit, and a run stopped at unit 10 of 5,000 would then
            # spend its last act writing 4,990 log lines saying nothing
            # happened.
            #
            # No journal entry and no meta.units record, because there is
            # nothing to take back - the point of the check above is that
            # these were never touched.
            if stopped_at is not None:
                for up in dry_run_report.unit_plans[stopped_at:]:
                    results.append(
                        RealUnitResult(
                            unit=up.unit,
                            outcome=RealUnitOutcome.SKIPPED,
                            destination=up.destination,
                            needs_attention_reasons=[NeedsAttentionReason.RUN_CANCELLED],
                            original_size_bytes=up.unit.total_size_bytes,
                        )
                    )
                logger.info(
                    "run stopped on request before unit %d of %d; %d unit(s) not reached",
                    stopped_at + 1,
                    total,
                    len(dry_run_report.unit_plans) - stopped_at,
                )
    finally:
        conn.close()

    try:
        _clear_the_run_folder(folder, made, left_for_review)
    except Exception:  # noqa: BLE001 - a cleanup never fails the run it follows
        logger.exception("the run's folder %s could not be cleared", folder)

    # A hand-set name (planning/name_overrides.py) applies to an archive
    # in stl_dl, and this run has deleted the ones it processed - so the
    # name has nothing left to name. A unit whose source is still there
    # keeps its override: it is waiting for whatever blocked it to be
    # dealt with, and the operator should not have to type the name
    # again.
    #
    # "Spent" is the source being GONE, which is exactly what
    # UnitRecord.outcome == "accepted" records - the same signal
    # execution/cut_off_run.py protects a unit by. "Not SKIPPED" would also
    # sweep up a FAILED unit: a corrupt archive is still sitting in stl_dl
    # afterwards, and its typed name must stay.
    #
    # Every choice file is forgotten the same way (planning/spent_choices.py),
    # which Delete now forgets through too: each volume of a set the scan
    # joined included - the operator may have typed on a volume's own row
    # before the join, under the id that one file had as a unit of its own, and
    # that file is gone too.
    spent = [
        unit_id
        for record in unit_records
        if record.outcome == "accepted"
        for unit_id in spent_choices.spent_ids(record.unit_id, record.sources)
    ]
    for what, count in spent_choices.forget(config.config_path, spent):
        logger.info("forgot %d %s whose downloads are now gone", count, what)

    # Sets the loop never got through - a cancelled run, or one that
    # broke out early. Their finished members are real packs sitting in
    # the library separately, so this is said out loud rather than left
    # for the operator to notice.
    for name in assembly.never_finished():
        pack_set_results.append(
            PackSetResult(
                name=name,
                formed=False,
                pack_count=len(assembly.pack_ids(name)),
                destination=assembly.destination(name),
                detail=(
                    "The run ended before every download of this set was imported. "
                    "The pack set stays for the next run."
                ),
            )
        )
    for formed in pack_set_results:
        logger.info(
            "pack set %r: %s (%d pack(s))%s",
            formed.name,
            "built" if formed.formed else "not built",
            formed.pack_count,
            f" - {formed.detail}" if formed.detail else "",
        )

    meta.status = "completed"
    meta.completed_at = now_iso()
    meta.units = unit_records
    write_run_meta(config.config_path, meta)

    # A unit whose only reason for being skipped is ALREADY_IN_LIBRARY
    # was recognized as already fully processed by a previous run, not a
    # real problem needing a human - counted separately so it doesn't
    # drown out genuine attention-needed skips (collisions, insufficient
    # space, extraction failures) in the summary/report (see
    # report/render.py).
    already_in_library_count = sum(
        1
        for r in results
        if r.outcome is RealUnitOutcome.SKIPPED
        and r.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    )
    # Same split as already_in_library_count above, for the same reason:
    # "Skipped" on this report means "needed attention at pre-check time",
    # and a run stopped at unit 10 of 5,000 must not report 4,990 units as
    # needing a human.
    cancelled_count = sum(
        1
        for r in results
        if r.outcome is RealUnitOutcome.SKIPPED
        and r.needs_attention_reasons == [NeedsAttentionReason.RUN_CANCELLED]
    )
    # And again for a download deleted as it held no model: the run did
    # what its library's option says, which is not a skip.
    no_model_count = sum(
        1
        for r in results
        if r.outcome is RealUnitOutcome.SKIPPED
        and r.needs_attention_reasons == [NeedsAttentionReason.HOLDS_NO_MODEL]
    )
    summary = RunSummary(
        total_units=len(results),
        extracted_count=sum(1 for r in results if r.outcome is RealUnitOutcome.EXTRACTED),
        failed_count=sum(1 for r in results if r.outcome is RealUnitOutcome.FAILED),
        skipped_count=sum(1 for r in results if r.outcome is RealUnitOutcome.SKIPPED)
        - already_in_library_count
        - cancelled_count
        - no_model_count,
        already_in_library_count=already_in_library_count,
        cancelled_count=cancelled_count,
        no_model_count=no_model_count,
    )
    return RunReport(
        run_id=run_id,
        generated_at=datetime.now(timezone.utc),
        source_root=config.stl_dl_path,
        stl_tmp_root=folder,
        results=results,
        summary=summary,
        pack_sets=sorted(pack_set_results, key=lambda s: s.name.lower()),
        names_not_read=dry_run_report.names_not_read,
        not_listed=dry_run_report.not_listed,
    )
