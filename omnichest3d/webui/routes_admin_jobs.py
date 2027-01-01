"""The Import page and the jobs it starts, Prepare and Run, with the
server's tidy-up of a run a restart cut off; and the jobs other pages
start that hand on to theirs: the thumbnail backfill, the print-archive
scan and the print files a run reads. Each with its live progress, and
its Stop.

Admin-only, like every module whose name starts `routes_admin`.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape as esc
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import after_restore, library_db, library_folders, settings
from omnichest3d.config import Config
from omnichest3d.execution import cut_off_run, thumbnailing
from omnichest3d.execution.library_import import (
    IMPORT_ACTION,
    THUMBNAILS_NO_ROOM,
    THUMBNAILS_PAUSED,
    THUMBNAILS_RUNNING,
    THUMBNAILS_STARTED,
    ImportTracker,
    intake_refusal,
)
from omnichest3d.execution.run_state import read_current_run_pointer, read_run_meta
from omnichest3d.execution.runner import run_batch
from omnichest3d.execution.print_archive import (
    describe_result,
    print_files_in_packs,
    read_print_files,
    scan_print_archive,
)
from omnichest3d.execution.drawing_pace import DrawingPace
from omnichest3d.execution.thumbnailing import (
    ModelIds,
    ThumbnailBackfillResult,
    count_missing_thumbnails,
    generate_missing_thumbnails,
)
from omnichest3d.planning.dryrun import (
    run_dry_run,
)
from omnichest3d.planning.prepared_list import PreparedList
from omnichest3d.report.models import (
    NeedsAttentionReason,
    RunReport,
)
from omnichest3d.report.render import (
    RefusedName,
    format_duration_in_words,
    format_elapsed,
    format_size,
    format_speed,
    format_time_left,
    render_dry_run_html,
    render_run_report_html,
)
from omnichest3d.webui.auth import (
    csrf_token_for,
)
from omnichest3d.execution.picture_thumbnails import shrink_large_pictures
from omnichest3d.webui import activity, import_tabs, notices, print_archive_panel, routes_open
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_download_deletions,
    get_import_tracker,
    get_job_slots,
    get_library_lock,
    get_pipeline_jobs,
    get_print_archive_jobs,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui.held_deletions import DownloadDeletions
from omnichest3d.webui.job_payloads import LibraryThumbnails, ThumbnailPass, ThumbnailPasses
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ThroughputEstimator

# The dashboard draws the pre-check report, and the cells in that report
# post to routes_admin_precheck: one import, downward, from the page to
# the thing it renders.
from omnichest3d.webui.routes_admin_precheck import _precheck_report_html, line_notes_html, line_summary_html
from omnichest3d.webui.admin_common import (
    _LiveProgressLog,
    _PIPELINE_ACTIONS,
    _PIPELINE_ACTIONS_THAT_MOVE_FOLDERS,
    _busy_notice,
    _processing,
    _start_holding_the_library,
    _stopped_or,
    _summary_note,
    ACTIVITY_PANEL,
    back_to_import,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.templating import render


# Every route below declares Depends(require_admin) itself, exactly
# as it did when they shared one module: the guard is on the route,
# so webui/route_audit.py sees it where it looks for it.
logger = logging.getLogger(__name__)

router = APIRouter(route_class=FormRoute)


class _LiveDryRunProgress(_LiveProgressLog):
    """Adapts planning.dryrun.DryRunProgress's callback events - one
    instance per dry-run job."""

    def scan_started(self) -> None:
        self._publish("Scanning stl_dl...", total=None, completed=0, current=None)

    def scan_finished(self, total_units: int) -> None:
        unit_word = "item" if total_units == 1 else "items"
        self._publish(f"Found {total_units} {unit_word}.", total=total_units, completed=0, current=None)

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._publish(None, total=total, completed=index, current=f"Processing {name}...")

    def unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float) -> None:
        self._publish(
            f"Processing {name}... done in {format_elapsed(elapsed_seconds)}",
            total=total,
            completed=index + 1,
            current=None,
        )


class _LiveTidyProgress(_LiveProgressLog):
    """Adapts execution.cut_off_run.TidyProgress's callback events - same
    panel as Prepare's, but each finished line also says whether the
    item was taken back or kept (a pack the run finished)."""

    def scan_started(self) -> None:
        self._publish("Reading what the cut-off run did...", total=None, completed=0, current=None)

    def scan_finished(self, total_units: int) -> None:
        unit_word = "item" if total_units == 1 else "items"
        self._publish(f"{total_units} {unit_word} to check.", total=total_units, completed=0, current=None)

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._publish(None, total=total, completed=index, current=f"Processing {name}...")

    def unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float, taken_back: bool) -> None:
        outcome = "taken back" if taken_back else "kept"
        self._publish(
            f"Processing {name}... {outcome} in {format_elapsed(elapsed_seconds)}",
            total=total,
            completed=index + 1,
            current=None,
        )


@dataclass(frozen=True)
class _Estimate:
    """What the thumbnail backfill's panel and the Libraries page say about
    the rest of a pass: ProgressSnapshot's rate_note, time_left and
    finishes_at, or none of them."""

    rate_note: str | None = None
    time_left: str | None = None
    finishes_at: str | None = None
    #: A line for each model drawn far past its size: "Processing
    #: Greater_Eagle_full_wing_B.chitubox (143 MB), 12 minutes...".
    late: tuple[str, ...] = ()


#: How often a pass's time left is worked out again while models are
#: drawn and none finishes: as often as the page asks for it.
TICK_SECONDS = 3.0


class _LiveThumbnailProgress(_LiveProgressLog):
    """Adapts execution.thumbnailing.ThumbnailProgress's callback events -
    same panel shape as pre-check's, but reports on the library-wide
    thumbnail backfill (execution.thumbnailing.generate_missing_
    thumbnails), running on its own independent job slot so it never
    blocks, or is blocked by, precheck/run/tidy-up."""

    def __init__(
        self,
        jobs: PipelineJobRunner,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        label: str = "",
    ) -> None:
        super().__init__(jobs)
        # The library this pass renders: one at a time, so its tab's
        # count is this pass's.
        self._label = label
        self._rate = ThroughputEstimator()
        self._now = now
        # The last estimate, kept for every snapshot until a model that
        # finishes replaces it. It used to go out with unit_finished
        # alone, and the next model's unit_started - milliseconds later,
        # with four rendering at once - published a snapshot without it,
        # so the 3-second poll almost never saw one.
        self._estimate = _Estimate()
        # The time left by the size left of each type, once the pass
        # hands it over (paced_by). The last count and line shown, so a
        # tick can show them again with a fresh estimate, and when it
        # last did.
        self._drawing: DrawingPace | None = None
        self._shown: tuple[int | None, int, str | None] = (None, 0, None)
        self._ticked = 0.0
        self._clock = time.monotonic
        self._per_item: float | None = None

    def _estimate_at(self, completed: int, total: int, *, again: bool = False) -> _Estimate:
        """None of it while saying anything would be a guess
        (ThroughputEstimator.estimate) - too few models yet, or none left.

        The models a second is the pace in models; the time left is the
        size left of each type's (execution/drawing_pace.py), worked out
        now, and none once only models far past their size are left, each
        named instead. Without a DrawingPace, a pass that hands none over,
        it is the pace in models times the models left, as it was."""
        if again:
            # The models a second as the last finished model left it: it
            # describes models drawn, and would grow while one is drawn.
            estimate = None if self._per_item is None else (self._per_item, 0.0)
        else:
            estimate = self._rate.estimate(completed, total)
            self._per_item = None if estimate is None else estimate[0]
        reading = None if self._drawing is None else self._drawing.reading()
        late = tuple(
            f"{_processing(one.name, one.size_bytes)}, {format_duration_in_words(one.seconds)}..."
            for one in (() if reading is None else reading.late)
        )
        if estimate is None:
            return _Estimate(late=late)
        per_item, remaining = estimate
        if reading is not None:
            remaining = reading.seconds_left
        note = f"{per_item:.1f}s per model · {total - completed:,} to go"
        if remaining is None:
            return _Estimate(rate_note=note, late=late)
        time_left = format_time_left(remaining, self._rate.ran_seconds())
        return _Estimate(
            rate_note=f"{note} · {time_left}",
            time_left=time_left,
            finishes_at=(self._now() + timedelta(seconds=remaining)).isoformat(timespec="seconds"),
            late=late,
        )

    def _publish_with_estimate(self, line: str | None, total: int | None, completed: int, current: str | None) -> None:
        self._shown = (total, completed, current)
        self._ticked = self._clock()
        # The models far past their size above the one started last, which
        # is not named twice.
        late = self._estimate.late
        if current is not None and any(one.startswith(current.removesuffix("...") + ",") for one in late):
            current = None
        shown = "\n".join([*late, *([current] if current else [])]) or None
        self._publish(
            line,
            total=total,
            completed=completed,
            current=shown,
            rate_note=self._estimate.rate_note,
            time_left=self._estimate.time_left,
            finishes_at=self._estimate.finishes_at,
            own_time_left=self._drawing is not None,
        )

    def paced_by(self, drawing: DrawingPace) -> None:
        self._drawing = drawing

    def tick(self) -> None:
        """While models are drawn and none finishes: the estimate worked
        out again every TICK_SECONDS, so the time left falls as a long
        model is drawn and one far past its size is named."""
        total, completed, current = self._shown
        if self._drawing is None or total is None or self._clock() - self._ticked < TICK_SECONDS:
            return
        self._estimate = self._estimate_at(completed, total, again=True)
        self._publish_with_estimate(None, total=total, completed=completed, current=current)

    def waiting_for(self, holder: str) -> None:
        self._publish(None, total=None, completed=0, current=f"Waiting. {holder} is drawing thumbnails.")

    def sorting_shared(self, done: int, total: int) -> None:
        # Each picture two models of one name still share is given to the
        # one it shows, before the scan. One line when it ends, and the
        # count meanwhile, not a line per batch.
        where = f" in “{self._label}”" if self._label else ""
        if done < total:
            self._publish(
                None,
                total=total,
                completed=done,
                current=f"Matching pictures shared by models of the same name{where}: {done:,} of {total:,}",
            )
            return
        picture_word = "picture" if total == 1 else "pictures"
        self._publish(
            f"Matched {total:,} {picture_word} shared by models of the same name{where} to the model each shows. "
            "The other models are drawn again for pictures of their own.",
            total=total,
            completed=done,
            current=None,
        )

    def scan_started(self) -> None:
        where = f"“{self._label}”" if self._label else "the library"
        self._publish(f"Scanning {where} for models with no thumbnail...", total=None, completed=0, current=None)

    def scan_finished(self, total_units: int, workers: int) -> None:
        # The concurrency is stated ONCE, here, rather than on every one
        # of ten thousand per-model lines. Without it the panel reads as
        # a sequential narrative and its own numbers look wrong: a line
        # saying 16 s while a new line lands every 4 s invites exactly
        # the conclusion that the timer is 4x off. See
        # execution/thumbnailing.py's ThumbnailProgress.
        model_word = "model" if total_units == 1 else "models"
        concurrency = (
            ""
            if workers <= 1
            else f". Rendering {workers} at a time, so {workers} finish in about the time each line reports"
        )
        of_library = f" of “{self._label}”" if self._label else ""
        self._rate.start()
        self._estimate = _Estimate()
        self._publish(
            f"{total_units} {model_word}{of_library} missing a thumbnail{concurrency}.",
            total=total_units,
            completed=0,
            current=None,
        )

    def more_found(self, count: int, completed: int, total: int) -> None:
        # Models added to the library while this pass ran - by a run, or
        # by an import - which it renders too. The total grows here, and
        # the rate stays cumulative, so the time left is the new
        # remainder at the speed seen so far.
        model_word = "model was" if count == 1 else "models were"
        self._estimate = self._estimate_at(completed, total)
        self._publish_with_estimate(
            f"{count:,} more {model_word} added to the library while this ran. Rendering them too.",
            total=total,
            completed=completed,
            current=None,
        )

    def unit_started(self, index: int, total: int, name: str, size_bytes: int) -> None:
        self._publish_with_estimate(None, total=total, completed=index, current=f"{_processing(name, size_bytes)}...")

    def unit_finished(
        self,
        index: int,
        total: int,
        name: str,
        size_bytes: int,
        elapsed_seconds: float,
        rendered: bool,
        skipped_as: str,
    ) -> None:
        # This line used to read "skipped (could not render)" for every
        # one of 1,480 models, which told a human nothing at all.
        # skipped_as names the actual reason.
        outcome = "rendered" if rendered else f"skipped - {skipped_as}"
        self._estimate = self._estimate_at(index + 1, total)
        self._publish_with_estimate(
            f"{_processing(name, size_bytes)}... {outcome} in {format_elapsed(elapsed_seconds)}",
            total=total,
            completed=index + 1,
            current=None,
        )


class _LivePrintArchiveProgress(_LiveProgressLog):
    """Adapts execution.print_archive.PrintArchiveProgress - the same
    four callbacks again, with job wording. The one difference worth
    having is that `unchanged` is reported rather than hidden: on a
    second pass every line says it, which is what tells a person the
    scan is working and not stuck."""

    def scan_started(self) -> None:
        self._publish("Walking the print archive...", total=None, completed=0, current=None)

    def scan_finished(self, total_units: int) -> None:
        job_word = "job" if total_units == 1 else "jobs"
        self._publish(
            f"{total_units} print {job_word} found.", total=total_units, completed=0, current=None
        )

    def unit_started(self, index: int, total: int, name: str) -> None:
        self._publish(None, total=total, completed=index, current=f"Reading {name}...")

    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, rendered: bool, skipped_as: str
    ) -> None:
        outcome = "read" if rendered else skipped_as
        self._publish(
            f"Reading {name}... {outcome} in {format_elapsed(elapsed_seconds)}",
            total=total,
            completed=index + 1,
            current=None,
        )


class _LiveRunPrintFilesProgress(_LivePrintArchiveProgress):
    """The scan's lines for a run's reading of the print files it filed
    (hand_print_files_on), which walks nothing: its list came with it."""

    def scan_started(self) -> None:
        self._publish("Reading the print files of the packs a run filed...", total=None, completed=0, current=None)

    def scan_finished(self, total_units: int) -> None:
        file_word = "file" if total_units == 1 else "files"
        self._publish(f"{total_units} print {file_word} to read.", total=total_units, completed=0, current=None)


class _LiveRunProgress(_LiveProgressLog):
    """Adapts execution.runner.RunProgress's callback events - same
    panel as dry run's, but each line also shows the unit's real
    original/extracted size (requested directly: "Display the
    currently processing item and its original size, add processing
    time and extracted size at the end, for each item, after it's
    processed")."""

    def scan_started(self) -> None:
        self._publish(
            "Checking the downloads again before the run. Each item is listed below as it is checked.",
            total=None,
            completed=0,
            current=None,
        )

    def scan_finished(self, total_units: int) -> None:
        unit_word = "item" if total_units == 1 else "items"
        self._publish(f"{total_units} {unit_word} to process.", total=total_units, completed=0, current=None)

    def verify_unit_started(self, index: int, total: int, name: str) -> None:
        self._publish(None, total=total, completed=index, current=f"Verifying {name}...")

    def verify_unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float) -> None:
        self._publish(
            f"Verifying {name}... done in {format_elapsed(elapsed_seconds)}",
            total=total,
            completed=index + 1,
            current=None,
        )

    def unit_started(self, index: int, total: int, name: str, original_size_bytes: int) -> None:
        self._publish(
            None, total=total, completed=index, current=f"Processing {name} ({format_size(original_size_bytes)})..."
        )

    # A unit that's already extracted (matched ALREADY_IN_LIBRARY, or its
    # stl_out destination already exists from a previous run - the same
    # "already done" case that report/render.py keeps out of "Attention
    # required") must not print "Processing X... done in 00:00.000,
    # extracted 0 B", since nothing was actually processed. These reasons
    # alone are exactly the set report/render.py's
    # _is_already_in_library_only / DESTINATION_COLLISION_STL_OUT
    # relabeling (see there) treat as routine, not a real event -
    # suppressed from the live log entirely rather than printed as a
    # misleading no-op line. Genuinely new problems (insufficient space,
    # unrecognized format, a real extraction failure) still print, since
    # those ARE worth seeing live.
    _ALREADY_EXTRACTED_REASONS = (
        [NeedsAttentionReason.ALREADY_IN_LIBRARY],
        [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT],
        # Not "already extracted" like the two above, but the same thing
        # is true of it: a download that has not finished is a routine
        # non-event the run could do nothing about, and there can be
        # hundreds in one batch. The finished report still lists every
        # one of them in its own section.
        [NeedsAttentionReason.STILL_BEING_WRITTEN],
        [NeedsAttentionReason.INCOMPLETE_ARCHIVE],
        # A download deleted as it held no model: unit_deleted has said
        # so already.
        [NeedsAttentionReason.HOLDS_NO_MODEL],
    )

    def unit_deleted(self, index: int, total: int, name: str, why: str) -> None:
        # The one already-in-library unit that is an event (a proven
        # copy, or an approved deletion): a download gone from stl_dl,
        # said as it happens. The unit_finished after it keeps quiet, as
        # it does for the others.
        self._publish(
            f"Deleted {name} - {why}",
            total=total,
            completed=index,
            current=None,
        )

    def unit_finished(
        self,
        index: int,
        total: int,
        name: str,
        original_size_bytes: int,
        extracted_size_bytes: int,
        elapsed_seconds: float,
        needs_attention_reasons: list[NeedsAttentionReason],
    ) -> None:
        if needs_attention_reasons in self._ALREADY_EXTRACTED_REASONS:
            self._publish(None, total=total, completed=index + 1, current=None)
            return
        line = f"Processing {name} ({format_size(original_size_bytes)})... done in {format_elapsed(elapsed_seconds)}"
        if not needs_attention_reasons:
            # A genuine extraction - the only case a transfer speed means
            # anything (requested directly: show it at the end of the
            # line, e.g. "extracted 12.3 MB at 18.85 MB/s").
            speed = format_speed(extracted_size_bytes, elapsed_seconds)
            line += f", extracted {format_size(extracted_size_bytes)}" + (f" at {speed}" if speed else "")
        else:
            line += f", extracted {format_size(extracted_size_bytes)}"
        self._publish(line, total=total, completed=index + 1, current=None)


def _chain_thumbnail_backfill(
    config: Config, extracted_count: int, thumbnail_jobs: PipelineJobRunner | None, run_id: str = ""
) -> str:
    """Hands what a run just accepted to the thumbnail slot, and returns the
    sentence the run's summary ends with.

    A run detects and renders the pack COVER itself, on the stated reasoning
    that a finished run should not still be showing borrowed model
    thumbnails until someone presses a second button. The model thumbnails
    must not be that second button either.

    Chained, not rendered inline. A run should finish when its files are
    filed, and at target scale rendering one batch is hours - so this
    starts the slot that has always been independent of the pipeline's
    and returns immediately. Nothing new is needed in thumbnailing.py:
    the backfill is already library-wide and idempotent, so "what this
    run produced" and "everything still missing" are the same job.

    Always says something, including when the switch is off or the slot
    is busy - the number is the point, and an operator who has turned
    the chaining off still needs to know there is rendering to do.

    And names the libraries it filed packs into whose thumbnails are held:
    those packs wait, and the page must say so.
    """
    if not extracted_count or thumbnail_jobs is None:
        return ""
    return _held_note(config, run_id) + _thumbnail_hand_off(config, thumbnail_jobs)


def _held_note(config: Config, run_id: str) -> str:
    if not run_id:
        return ""
    conn = library_db.connect(config.database_path)
    try:
        held = library_db.held_library_folders_of_run(conn, run_id)
    finally:
        conn.close()
    if not held:
        return ""
    where = held[0] if len(held) == 1 else f"{', '.join(held[:-1])} and {held[-1]}"
    return _summary_note(
        f"The new packs filed into {esc(where)} wait for their thumbnails: "
        f"{'its' if len(held) == 1 else 'their'} thumbnails are paused. Start them on the "
        '<a href="/admin/libraries">Libraries</a> page.'
    )


def _thumbnail_hand_off(config: Config, thumbnail_jobs: PipelineJobRunner) -> str:
    missing = count_missing_thumbnails(config)
    if not missing:
        return ""
    pending = f"{missing} model needs" if missing == 1 else f"{missing} models need"
    # Asked now, not at startup: the switch is on the Settings page. The
    # button named is the library's own.
    if not settings.applied(config).render_after_run:
        return _summary_note(
            f"{pending} a thumbnail. Press <strong>Start thumbnails</strong> on the "
            '<a href="/admin/libraries">Libraries</a> page to render them (rendering after a run is off in '
            '<a href="/admin/settings">Settings</a>).'
        )
    handed = start_thumbnail_backfill(config, thumbnail_jobs)
    if handed == THUMBNAILS_PAUSED:
        # Every library's thumbnails are paused; a run is not a reason to
        # undo that.
        return _summary_note(
            f"Thumbnails are paused: {pending} a thumbnail. Start them on the "
            '<a href="/admin/libraries">Libraries</a> page.'
        )
    if handed == THUMBNAILS_NO_ROOM:
        return _summary_note(
            f"{pending} a thumbnail. {thumbnail_jobs.short_of_room() or ''} Then press "
            '<strong>Start thumbnails</strong> on the <a href="/admin/libraries">Libraries</a> page.'
        )
    if handed == THUMBNAILS_RUNNING:
        # Not an error and not worth retrying: a backfill already in
        # flight asks again when its list runs out, so it reaches these
        # models itself.
        return _summary_note(
            f"{pending} a thumbnail. The tool is already drawing thumbnails, and draws "
            f"{'this model' if missing == 1 else 'these models'} in turn."
        )
    return _summary_note(
        f"Rendering {missing} new {'thumbnail' if missing == 1 else 'thumbnails'}: "
        'see the <a href="/admin/libraries">Libraries</a> page.'
    )


def hand_a_pack_to_thumbnails(config: Config, jobs: PipelineJobRunner, folder_id: int, to_draw: int) -> str:
    """The sentence Read again adds when the pack it read has `to_draw`
    models to draw, having handed them to the thumbnail backfill as a
    run hands its new models. Under the same switch as a run's
    (Settings, *render after a run*), and only while the pack's
    library's thumbnails are started: a Pause holds against it, and so
    does a library whose first reading waits for review. Empty when
    there is nothing to draw."""
    if to_draw <= 0:
        return ""
    count = f"{to_draw:,} {'thumbnail' if to_draw == 1 else 'thumbnails'}"
    waits = f"{count} {'waits' if to_draw == 1 else 'wait'}"
    if not settings.applied(config).render_after_run:
        return f"{waits}: rendering after a run is off in Settings."
    if not _still_rendered(config, folder_id):
        return f"{waits}: this library's thumbnails are paused."
    handed = start_thumbnail_backfill(config, jobs)
    if handed == THUMBNAILS_STARTED:
        return f"Drawing {count}."
    if handed == THUMBNAILS_RUNNING:
        return f"{count} to draw: thumbnails are already running and reach {'it' if to_draw == 1 else 'them'} in turn."
    if handed == THUMBNAILS_NO_ROOM:
        return f"{waits}: {jobs.short_of_room() or 'there is no room where the databases live.'}"
    return f"{waits}: this library's thumbnails are paused."


def hand_packs_to_thumbnails(
    conn: sqlite3.Connection, config: Config, jobs: PipelineJobRunner, folder_id: int, pack_ids: Iterable[int]
) -> str:
    """The same for several packs of one library: those that were folders the
    tool had not read yet."""
    to_draw = sum(
        len(
            library_db.pack_models_to_draw(
                conn, pack_id, tuple(sorted(thumbnailing.RENDERABLE_EXTS)), drawing=thumbnailing.DRAWING_VERSION
            )
        )
        for pack_id in pack_ids
    )
    return hand_a_pack_to_thumbnails(config, jobs, folder_id, to_draw)


def hand_print_files_on(
    config: Config, report: RunReport, jobs: PipelineJobRunner | None, lock: LibraryLock
) -> str:
    """Hands the print files in the packs a run filed to the print
    archive's slot, as the run hands its models to the thumbnails', and
    returns the sentence the run's summary says it with. Only the files
    the print archive holds: those in a library the scan walks when no
    folder is named, and those under a folder named otherwise
    (print_files_in_packs). Empty when there are none, which on a library
    outside the print archive is always.

    Read in the slot, not in the run: a run should finish when its files
    are filed. A stopped run hands on what it filed before it stopped,
    as it does its models. With the slot busy, the files are read once
    its job has ended, whatever that job is: a scan that walked a pack
    folder before the run filed into it did not see the files. With no
    room for a job, they wait for the next scan. They are read where the
    run filed them, so from here until they have been no category is
    renamed (LibraryLock.start_reading). That cannot be refused here: the
    run holds the library.

    Never fails the run, which has filed its packs by now: a library
    database that cannot be read leaves the files to the next scan, and
    says so."""
    if jobs is None:
        return ""
    try:
        files, unlistable = print_files_in_packs(config, report.filed_folders())
    except Exception:  # noqa: BLE001 - the run's packs are filed; its report must stand
        logger.exception("could not find the print files of the packs a run filed")
        return _summary_note(
            "The print files in the new packs could not be found: the print archive's next scan reads them."
        )
    if not files:
        return ""
    what = "the print file" if len(files) == 1 else f"the {len(files):,} print files"
    prints = '<a href="/prints">Prints</a>'

    reader = activity.kind_of("print-archive", print_archive_panel.RUN_READ).plain
    lock.start_reading(reader)

    def read(cancel: threading.Event) -> str:
        try:
            return _run_print_files(config, jobs, files, unlistable, cancel)
        finally:
            lock.stop_reading(reader)

    def start() -> bool:
        return jobs.start(print_archive_panel.RUN_READ, read)

    if start():
        return _summary_note(f"Reading {what} in the new packs: see the {prints} page.")
    running = jobs.current is not None and jobs.current.status == "running"
    if not running and jobs.short_of_room() is not None:
        lock.stop_reading(reader)
        wait = "waits" if len(files) == 1 else "wait"
        return _summary_note(
            f"{what.capitalize()} in the new packs {wait} to be read. {jobs.short_of_room()} "
            f"Then read {'it' if len(files) == 1 else 'them'} from the {prints} page."
        )
    _start_once_free(jobs, start, given_up=lambda: lock.stop_reading(reader))
    return _summary_note(
        f"The print archive is being read already: {what} in the new packs "
        f"{'is' if len(files) == 1 else 'are'} read once it is done. See the {prints} page."
    )


def _start_once_free(jobs: PipelineJobRunner, start: Callable[[], bool], given_up: Callable[[], None]) -> None:
    """Calls `start` once the slot's running job has ended, and again
    after any job that took the slot first, until it starts: a restart,
    which closes the slot, and want of room end the wait, the second with
    `given_up`. In a thread of its own, as restart_thumbnail_backfill's
    wait is."""

    def wait() -> None:
        while not jobs.closed:
            while jobs.current is not None and jobs.current.status == "running":
                time.sleep(0.2)
            if start():
                return
            refused = jobs.short_of_room()
            if refused is not None:
                logger.warning("the print files a run filed wait for the next scan: %s", refused)
                given_up()
                return

    threading.Thread(target=wait, daemon=True).start()


def _run_print_files(
    config: Config, jobs: PipelineJobRunner, files: list[Path], unlistable: tuple[str, ...], cancel: threading.Event
) -> str:
    """The job hand_print_files_on starts: the files read, their plates
    linked, and the result kept for the (i) on the Prints page's line."""
    result = read_print_files(
        config, files, unlistable=unlistable, on_progress=_LiveRunPrintFilesProgress(jobs), cancel=cancel
    )
    jobs.attach_payload(result)
    lines = describe_result(result)
    if cancel.is_set():
        lines.append("The print archive's next scan reads the rest.")
    return "\n".join(lines)


def _run_action(
    config: Config,
    action: str,
    jobs: PipelineJobRunner,
    cancel: threading.Event,
    thumbnail_jobs: PipelineJobRunner | None = None,
    acting_user_id: int | None = None,
    print_archive_jobs: PipelineJobRunner | None = None,
    listed: PreparedList | None = None,
    lock: LibraryLock | None = None,
) -> str:
    """Returns HTML for dryrun/run (rendered as a table on the admin
    dashboard - see report/render.py's render_dry_run_html/
    render_run_report_html) and plain text for the tidy-up of a run a
    restart cut off (a few lines, a table would be overkill). job_status.html decides
    which of the two job.summary is based on job.action - except for a
    pre-check, whose report the dashboard re-renders per request instead
    (see _precheck_report_html)."""
    if action == "precheck":
        report = run_dry_run(config, on_progress=_LiveDryRunProgress(jobs), cancel=cancel)
        if cancel.is_set():
            # The payload is deliberately NOT attached: it is what makes
            # the panel's report editable, and an editable half-report
            # invites naming units in a list that stops short of the ones
            # still to come. A pre-check writes nothing, so there is
            # nothing to keep - only a sentence saying how far it got.
            scanned = len(report.unit_plans)
            return _summary_note(
                f"Prepare stopped after {scanned} "
                f"{'item' if scanned == 1 else 'items'}. Nothing was changed. "
                "Press <strong>Prepare</strong> again for a full report."
            )
        # The report itself is kept, not just this rendering of it: the
        # dashboard re-renders it per request with that request's CSRF
        # token so the editable names are real forms, and an edit
        # re-resolves one unit's destination from it (see
        # set_planned_unit_name below). The HTML returned here is what
        # shows if the report is ever gone - a plain, uneditable report
        # rather than an empty panel.
        jobs.attach_payload(report)
        return render_dry_run_html(report)
    if action == "run":
        report = run_batch(
            config,
            on_progress=_LiveRunProgress(jobs),
            cancel=cancel,
            acting_user_id=acting_user_id,
            # Only what its Prepare listed.
            listed=listed,
        )
        # The full report either way, and that is the point of how the
        # cancel is modelled: a stopped run did real, permanent work on
        # the units it reached, and the units it did not are in the
        # report's own "Not reached" section. There is no separate story
        # to tell here.
        #
        # The chained backfill still runs, for the same reason: the models
        # it accepted before stopping need thumbnails as much as any
        # others, and stopping a run is not a statement about rendering.
        #
        # The report is kept with the job for its Summary, which the Run
        # tab's (i) shows (line_summary_html).
        jobs.attach_payload(report)
        return (
            render_run_report_html(report)
            + _chain_thumbnail_backfill(config, report.summary.extracted_count, thumbnail_jobs, report.run_id)
            + hand_print_files_on(config, report, print_archive_jobs, lock or LibraryLock())
        )
    if action == "tidy":
        result = cut_off_run.tidy(config, on_progress=_LiveTidyProgress(jobs), cancel=cancel)
        if result is None:
            return "No run waits to be tidied up."
        return "\n".join(result.lines(stopped=cancel.is_set()))
    raise ValueError(f"unknown pipeline action: {action!r}")


#: The thumbnail backfill's name in resumable_jobs (schema 39).
THUMBNAIL_JOB = "thumbnails"


def _paused_or_finished(cancel: threading.Event) -> str:
    """_stopped_or for the thumbnail backfill, whose Stop is a Pause: the
    summary of a cancelled one says paused, and names the button that
    carries it on. The Pause pauses every library, and each one's tab starts
    it again. A Restart's cancel needs no words: the process is replaced
    before anyone reads them."""
    if cancel.is_set():
        return "Paused drawing thumbnails. To continue, press Start thumbnails on a library's tab."
    return "Finished drawing thumbnails."


class ThumbnailsStopped(RuntimeError):
    """A library went while the backfill drew it. Raised once the other
    libraries are done, with the whole report, so the job has failed, as
    Check them fails then: a failed job is what the helpers' menus tell
    of."""


class _AnyStop(threading.Event):
    """A pass's cancel: the job's - a Pause for every library, a Restart -
    the pass's own, its library's Pause, or the slot's gate closing
    (webui/job_gate.py). Read only through is_set, as every cancel is
    (cancellation.is_cancelled)."""

    def __init__(self, *stops: threading.Event) -> None:
        super().__init__()
        self._stops = stops
        #: Whether the pass was told to stop. Kept, since a gate can open
        #: again before the pass has ended.
        self.told = False

    def is_set(self) -> bool:
        self.told = self.told or any(stop.is_set() for stop in self._stops)
        return self.told


def rendering_now(job) -> ThumbnailPass | None:
    """The library the backfill - its slot's current job - is rendering,
    or None when it renders none: not running, or between two libraries."""
    if job is None or job.status != "running" or not isinstance(job.payload, ThumbnailPass):
        return None
    return job.payload


def _libraries_to_render(config: Config) -> list[library_folders.LibraryFolder]:
    conn = library_db.connect(config.database_path)
    try:
        library_folders.sync(conn, config)
        return library_folders.to_render(conn)
    finally:
        conn.close()


def _still_rendered(config: Config, folder_id: int) -> bool:
    return any(library.id == folder_id for library in _libraries_to_render(config))


def start_thumbnail_backfill(config: Config, jobs: PipelineJobRunner) -> str:
    """Start the thumbnail backfill in its slot, from any of its starters,
    and say what happened: THUMBNAILS_STARTED, THUMBNAILS_RUNNING (one is
    already going, and reaches these models), or THUMBNAILS_PAUSED: every
    library's thumbnails are paused, and there is nothing to start.

    The backfill renders the libraries whose thumbnails are started and no
    other, whoever starts it: a button pressed starts its own library's
    first - its tab's *Start thumbnails*, the Import page's every
    library's - and a starter nobody pressed, a run's chaining or the
    import's hand-off, starts none, so an admin's Pause holds against it."""
    if not _libraries_to_render(config):
        return THUMBNAILS_PAUSED
    if jobs.start("thumbnail_backfill", lambda cancel: _run_thumbnail_backfill(config, jobs, cancel)):
        return THUMBNAILS_STARTED
    running = jobs.current is not None and jobs.current.status == "running"
    if not running and jobs.short_of_room() is not None:
        return THUMBNAILS_NO_ROOM
    return THUMBNAILS_RUNNING


def restart_thumbnail_backfill(config: Config, jobs: PipelineJobRunner, folder_id: int | None = None) -> bool:
    """Start a running backfill's pass again from a fresh list, and say
    whether one was running: for a library whose thumbnails were held or
    released while it rendered.

    A pass renders from a list it asks for when it starts, and at a
    library of 1.2 million files one list is a week: a hold pressed in the
    middle has to take effect now, not at the next round. So the pass is
    cancelled - not paused: nothing is recorded, it finishes the models in
    hand and keeps every one it rendered - and started again once it has
    stopped, from what is still missing now. An admin's Pause pressed in
    between holds, as against any starter nobody pressed.

    Not when it could not start again for want of room where the databases
    live: a running job is never stopped for that, so the pass goes on,
    and its next round takes the change. With `folder_id`, only while it
    renders that library: a pass is one library's, and another's list
    holds none of its models."""
    if folder_id is not None:
        this_pass = rendering_now(jobs.current)
        if this_pass is None or this_pass.folder_id != folder_id:
            return False
    if jobs.short_of_room() is not None:
        return jobs.current is not None and jobs.current.status == "running"
    if not jobs.cancel():
        return False

    def again() -> None:
        while jobs.current is not None and jobs.current.status == "running":
            time.sleep(0.2)
        start_thumbnail_backfill(config, jobs)

    threading.Thread(target=again, daemon=True).start()
    return True


def _record_thumbnail_state(config: Config, state: str | None) -> None:
    conn = library_db.connect(config.database_path)
    try:
        if state is None:
            library_db.forget_resumable_job(conn, THUMBNAIL_JOB)
        else:
            library_db.set_resumable_job_state(conn, THUMBNAIL_JOB, state)
    finally:
        conn.close()


def _shrink_after_a_restore(
    config: Config, library: library_folders.LibraryFolder, halt: threading.Event
) -> int | None:
    """The library's thumbnails after a restore of a backup without
    pictures: when the admin chose the quicker way, each model is first
    given the thumbnail its large picture shrinks to, where it will do, and
    only the rest are drawn (execution/picture_thumbnails.py). Returns how
    many were shrunk, or None when there was nothing to shrink.

    Its turn has come (after_restore.thumbnails_back) once every picture
    was looked at. One stopped before that, or a library that is not there,
    is shrunk the next time."""
    conn = library_db.connect(config.database_path)
    try:
        how, owed = after_restore.thumbnails_owed(conn)
        if library.id not in owed or library_folders.state(conn, library).unavailable:
            return None
    finally:
        conn.close()
    shrunk = None
    if how == after_restore.SHRINK:
        shrunk = shrink_large_pictures(config, folder_id=library.id, cancel=halt).shrunk
        if halt.is_set():
            return shrunk
    conn = library_db.connect(config.database_path)
    try:
        after_restore.thumbnails_back(conn, library.id)
    finally:
        conn.close()
    return shrunk


def _run_thumbnail_backfill(config: Config, jobs: PipelineJobRunner, cancel: threading.Event) -> str:
    """The backfill as a job, recording what it owes so a restart can resume
    it (schema 39): running while it runs; nothing once it has finished its
    list or failed - failed work waits for a person, or one that fails at
    startup would fail at every startup. A backfill that was cancelled leaves
    the row as it is: `running` if a Restart cancelled it, for the next start
    to pick up; none if the Import page's Pause took it, having paused every
    library.

    **One library at a time**: the first library whose thumbnails are started,
    in the order they were started, is rendered until it is owed nothing this
    job has not tried; then the next. The libraries are asked for after every
    pass, so one started meanwhile is reached in its turn and one paused is
    passed over. A library found done is asked again only after another pass
    did work - models may have been filed into it meanwhile - so the job ends
    once every library started has been found done since the last work. A
    model tried in one pass is not tried again in the next. Its library's
    Pause ends a pass after the current model (ThumbnailPass), and so does the
    slot's gate, where the job then waits to go on with the same library
    (webui/job_gate.py)."""
    _record_thumbnail_state(config, library_db.RUNNING_JOB)
    passes: list[LibraryThumbnails] = []
    attempted = ModelIds()
    # How many passes had done work when each library was last found
    # done: one is asked again once that number has grown.
    work = 0
    found_done: dict[int, int] = {}
    #: The libraries that went while they were drawn and have not come back.
    dropped: set[int] = set()
    shrunk: int | None = None
    try:
        while not cancel.is_set():
            # Not while a category is renamed or merged, which moves the
            # folders a pass works in (webui/job_gate.py).
            if not jobs.gate.enter(cancel):
                break
            try:
                library = next(
                    (one for one in _libraries_to_render(config) if found_done.get(one.id, -1) < work), None
                )
                if library is None:
                    break
                this = ThumbnailPass(library.id, library.label)
                jobs.attach_payload(this)
                halt = _AnyStop(cancel, this.stop, jobs.gate.closing)
                # Asked again with the pass in place: a Pause pressed since
                # the list above either held the library before this reads
                # it, or finds the pass and stops it.
                if not _still_rendered(config, library.id):
                    continue
                started = time.monotonic()
                from_pictures = _shrink_after_a_restore(config, library, halt)
                if from_pictures is not None:
                    shrunk = (shrunk or 0) + from_pictures
                progress = _LiveThumbnailProgress(jobs, label=library.label)
                result = generate_missing_thumbnails(
                    config,
                    on_progress=progress,
                    cancel=halt,
                    folder_id=library.id,
                    attempted=attempted,
                )
                paused = this.stop.is_set() and not cancel.is_set()
                if result.processed_models:
                    work += 1
                if result.dropped:
                    dropped.add(library.id)
                elif not result.away:
                    dropped.discard(library.id)
                # One that is not there is said once, whenever it went.
                said = any(one.result.away for one in passes if one.folder_id == library.id)
                not_there = bool(result.away) and not said
                if result.processed_models or paused or not_there:
                    # Its own lines, kept with it: the job's log is the
                    # last pass's, which may be another library's.
                    log_lines, log_lines_total = progress.lines()
                    passes.append(
                        LibraryThumbnails(
                            library.label,
                            result,
                            time.monotonic() - started,
                            paused,
                            folder_id=library.id,
                            log_lines=log_lines,
                            log_lines_total=log_lines_total,
                        )
                    )
                if paused or halt.told:
                    # Not done: started again, or let through the gate
                    # again, it is rendered again.
                    found_done.pop(library.id, None)
                else:
                    found_done[library.id] = work
            finally:
                jobs.gate.leave()
    except Exception:
        _record_thumbnail_state(config, None)
        raise
    if not cancel.is_set():
        _record_thumbnail_state(config, None)
    # For the panel's link to the list of files it could not do, which is
    # HTML under the summary rather than a path inside it.
    done = ThumbnailPasses(tuple(passes))
    jobs.attach_payload(done)
    stopped = bool(dropped) and not cancel.is_set()
    summary = _backfill_summary(done, cancel, stopped=stopped)
    if shrunk is not None:
        shrank = f"{shrunk:,} {'thumbnail' if shrunk == 1 else 'thumbnails'} shrunk from the large pictures."
        summary = f"{shrank} {summary}"
    if stopped:
        raise ThumbnailsStopped(summary)
    return summary


def _backfill_summary(done: ThumbnailPasses, cancel: threading.Event, *, stopped: bool = False) -> str:
    """What a backfill did, library by library:

        Finished drawing thumbnails.
        Models: rendered 21 thumbnails across 36 models.
        Took 6m 26s, 10.7s per model.
    """
    lines = ["Stopped drawing thumbnails." if stopped else _paused_or_finished(cancel)]
    if not done.passes and not cancel.is_set():
        lines[0] += " No library was owed a thumbnail."
    for one in done.passes:
        lines.append(one.said)
        if one.took is not None:
            lines.append(one.took)
        lines.extend(_describe_skipped_models(one.result))
    return "\n".join(lines)


def _describe_skipped_models(result: ThumbnailBackfillResult) -> list[str]:
    """The "produced nothing" report, which used to be one line naming
    reasons and no subjects:

        339 models produced nothing: 328 not a model, 11 no embedded preview.

    Reported: a reader has no way to tell from that whether anything is
    wrong, "which leads to it being read as an error", and no way at all to
    learn WHAT those files are. Against the real library the 328 are 325 PNG
    images and 3 Photoshop documents wearing a .stl extension, 325 of them
    one vendor's `card_preview_*.stl` in a single pack - none of which is a
    defect in anything.

    So: three buckets, each titled and itemised in a sentence a reader needs
    nothing else for (ThumbnailBackfillResult.skip_buckets), the problem
    bucket last. No line introduces the buckets, since the titles say it, and
    the list of files is a link under the panel
    (partials/thumbnail_job_status.html) rather than a path to type.
    """
    if not result.skipped_count:
        return []
    model_word = "model" if result.skipped_count == 1 else "models"
    out = ["", f"{result.skipped_count} {model_word} produced no thumbnail."]
    for bucket in result.skip_buckets():
        out.append(f"  {bucket.title}")
        out.extend(f"    {line}" for line in bucket.lines)
    access = result.access.summary("the library")
    if access is not None:
        out.append(access)
    return out


def _run_print_archive_scan(config: Config, jobs: PipelineJobRunner, cancel: threading.Event) -> str:
    result = scan_print_archive(config, on_progress=_LivePrintArchiveProgress(jobs), cancel=cancel)
    # Kept, for the Summary behind the (i) on the scan's line on the
    # Prints page (webui/print_archive_panel.py).
    jobs.attach_payload(result)
    lines = describe_result(result)
    lines[0] = f"{_stopped_or('Print archive scan', cancel)} {lines[0]}"
    return "\n".join(lines)


def _refused_said(unit_id: str, message: str, typed: str) -> RefusedName | None:
    if not unit_id or not message:
        return None
    return RefusedName(unit_id=unit_id, attempted=typed, message=message)


@router.get(import_tabs.PAGE)
@router.get(import_tabs.PREPARE)
@router.get(import_tabs.RUN)
def pipeline_dashboard(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    slots: dict[str, PipelineJobRunner] = Depends(get_job_slots),
    lock: LibraryLock = Depends(get_library_lock),
    deletions: DownloadDeletions = Depends(get_download_deletions),
    # For the Tags column's <datalist>: the vocabulary the library
    # already holds, so the common case is picking a name rather than
    # inventing a fourth spelling of it (report/render.py).
    conn: sqlite3.Connection = Depends(get_db),
):
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    busy = said.get("busy", "")
    rename_unit = said.get("rename_unit", "")
    rename_error = said.get("rename_error", "")
    rename_typed = said.get("rename_typed", "")
    set_unit = said.get("set_unit", "")
    set_error = said.get("set_error", "")
    set_typed = said.get("set_typed", "")
    set_rename_error = said.get("set_rename_error", "")
    pointer = read_current_run_pointer(config.config_path)
    run_meta = read_run_meta(config.config_path, pointer) if pointer else None
    csrf_token = csrf_token_for(request)
    job = jobs.current
    # The tab the address names, or the latest job's
    # (webui/import_tabs.py); the slot's job is shown on its own tab.
    tab = import_tabs.tab_for(request.url.path, job)
    tab_job = job if job is not None and import_tabs.TAB_OF_ACTION.get(job.action) == tab else None
    context = {
        # Why pre-check and Run are refused right now, or None. On every
        # render rather than after a refused click, so the buttons are
        # never pressable into a no.
        "intake_refusal": intake_refusal(conn, config),
        # The slot's job greys both tabs' buttons while it runs; the panel
        # shows it on its own tab only.
        "job": job,
        # Run… waits for a Prepare that finished.
        "prepared": import_tabs.prepared(job),
        "tab": tab,
        "tab_job": tab_job,
        # After a run the Prepare tab holds nothing the run has not
        # changed; the Run tab names what a cut-off run's tidy-up left,
        # whatever job the slot holds since.
        "after_a_run": tab == "prepare" and job is not None and job.action == "run" and job.status != "running",
        "cut_off_lines": cut_off_run.waiting_lines(config) if tab == "run" and tab_job is None else [],
        # What the (i) and Notes on the tab's line show on hover.
        "line_summary": (
            import_tabs.summary_tooltip(tab, summary) if (summary := line_summary_html(tab_job)) else ""
        ),
        "line_notes": line_notes_html(tab_job),
        # A pre-check's report is rendered here, not stored: the editable
        # names in it are real forms and need this request's CSRF token. A
        # refusal on the no-JavaScript path arrives with the redirect
        # (webui/notices.py), once: reloading after fixing the name shows
        # the box, not the error.
        "report_html": _precheck_report_html(
            config,
            tab_job,
            csrf_token,
            _refused_said(rename_unit, rename_error, rename_typed),
            _refused_said(set_unit, set_error, set_typed),
            set_rename_error,
            tag_vocabulary=library_db.tag_names(conn),
            category_vocabulary=library_db.list_categories(conn),
            deletions=deletions,
        ),
        "run_meta": run_meta,
        # Open download folder, for an admin with a paired computer.
        "opens_downloads": bool(routes_open.own_computers(conn, session)),
        "open_downloads_url": routes_open.OPEN_DOWNLOADS_URL,
        "busy_notice": _busy_notice(
            request.app.state,
            busy,
            slots,
            lock,
        ),
        "user": session,
    }
    redraw = bool(request.headers.get("hx-request"))
    # A redraw of the job panel: its last one also draws the buttons again,
    # enabled (partials/pipeline_actions.html).
    context["redraw"] = redraw
    template = "partials/job_status.html" if redraw else "admin/import.html"
    return render(request, template, context)


@router.post("/admin/import/{action}")
def trigger_pipeline_action(
    action: str,
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    # Only `run` uses it, and it is taken here rather than looked up
    # inside the worker so the thread never touches app state.
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
    # Only `run` uses it too, for the print files of the packs it files.
    print_archive_jobs: PipelineJobRunner = Depends(get_print_archive_jobs),
    lock: LibraryLock = Depends(get_library_lock),
    downloads_finished: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_db),
):
    if action not in _PIPELINE_ACTIONS:
        raise HTTPException(status_code=404, detail="No such pipeline action")
    if action in _ACTIONS_THE_IMPORT_HOLDS and intake_refusal(conn, config) is not None:
        # Refused where the job starts, not only where the button is: a
        # pre-check judged against a library that is only partly indexed
        # would call downloads new that are already there. The dashboard
        # says why, for as long as it holds.
        return RedirectResponse(import_tabs.address_of(action), status_code=303)
    if action == "run" and not downloads_finished:
        # The pop-up's Continue always sends it, so a browser never gets
        # here without it - but the statement is what makes Run safe to
        # press, so it is checked where the run starts, not only where
        # the button is. Nothing is started, and the question is asked
        # again.
        return RedirectResponse("/admin/import/run/confirm", status_code=303)
    if action == "run" and _waits_for_prepare(jobs):
        # Refused where the run starts, not only where Run… is greyed: a
        # press from a page drawn before the slot's Prepare was
        # replaced. The Run tab's button says why.
        return RedirectResponse(import_tabs.RUN, status_code=303)
    # What Prepare listed, read here before the run takes its place in the
    # slot: all the run files.
    listed = import_tabs.listed(jobs.current) if action == "run" else None
    busy = _start_holding_the_library(
        jobs,
        lock,
        action=action,
        slot="pipeline",
        holder=_PIPELINE_ACTIONS_THAT_MOVE_FOLDERS.get(action),
        # The user id is read HERE, off the request, and closed over -
        # never looked up inside the worker, which must not touch app
        # state. It is who the tags this run writes are recorded as
        # coming from (planning/pack_tags.py).
        target=lambda cancel: _run_action(
            config,
            action,
            jobs,
            cancel,
            thumbnail_jobs,
            acting_user_id=session["user_id"],
            print_archive_jobs=print_archive_jobs,
            listed=listed,
            lock=lock,
        ),
    )
    # Pressing a button opens its tab, confirming Run… the Run tab.
    tab = import_tabs.address_of(action)
    if busy is not None:
        return notices.redirect(request, tab, busy=busy)
    return RedirectResponse(tab, status_code=303)


@router.post("/admin/jobs/{slot}/cancel")
def cancel_job(
    slot: str,
    request: Request,
    back: str = Form(""),
    session=Depends(require_admin),
    slots: dict[str, PipelineJobRunner] = Depends(get_job_slots),
    tracker: ImportTracker = Depends(get_import_tracker),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Stop whatever is running in one slot - or, for the three jobs that
    resume after a restart, pause it.

    One route for all of them rather than a Stop endpoint per panel: the
    slots already have names, every one of them cancels the same way, and
    the alternative is as many bodies that differ only in which dependency
    they read.

    Returns to the page the panel is on either way - the dashboard for all
    but the print-history import, whose panel sits beside the printer
    addresses it reads, and the import, whose Pause is on the Libraries page
    and on its wizard's (`back`). A Stop that arrives after the job finished
    - the panel polls every three seconds, so there is always a window - is
    not an error and not worth a page of its own; the redirect just shows a
    page where that panel says it is done, which is the true answer to what
    was asked.
    """
    runner = slots.get(slot)
    if runner is None:
        raise HTTPException(status_code=404, detail="No such job slot")
    # Pause, for the import, the thumbnails and the packs moved to another
    # library: recorded BEFORE the cancel, so a
    # server killed while the job finishes its last item finds it paused and
    # leaves it alone. A cancel with nothing recorded is what Restart sends, and
    # leaves the job `running` for the next start to resume.
    if runner.current is not None and runner.current.status == "running":
        if slot == "thumbnails":
            # Every library's thumbnails paused, each started again on
            # its own tab; nothing left for a restart to resume.
            library_folders.hold_every_library(conn, user_id=session["user_id"])
            library_db.forget_resumable_job(conn, THUMBNAIL_JOB)
        elif slot == "import" and tracker.import_id is not None and runner.current.action == IMPORT_ACTION:
            # A forget in this slot - a library's, or its gone packs'
            # - is simply stopped: pressing it again finishes it.
            tracker.pause_requested = True
            library_db.pause_import(conn, tracker.import_id)
        elif slot == activity.MOVES:
            request.app.state.pack_mover.pause_what_runs(conn)
    runner.cancel()
    activity.changed(request)
    page = _SLOT_PAGES.get(slot, "/admin/import")
    if back == ACTIVITY_PANEL:
        return RedirectResponse(ACTIVITY_PANEL, status_code=303)
    return RedirectResponse(back_to_import(back, page) if slot == "import" else page, status_code=303)


#: Where a slot's panel lives, for the few that are not on the dashboard.
_SLOT_PAGES = {
    "import": "/admin/libraries",
    "print-archive": print_archive_panel.PAGE,
    "categories": "/admin/categories",
    "looks": "/admin/libraries",
    "moves": "/admin/libraries",
}

#: What waits for an import's content index: the two actions that judge
#: downloads against the library.
_ACTIONS_THE_IMPORT_HOLDS = frozenset({"precheck", "run"})


@router.get("/admin/print-archive/scan/status")
def print_archive_scan_status(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    print_archive_jobs: PipelineJobRunner = Depends(get_print_archive_jobs),
):
    """The scan's panel on the Prints page, drawn again by its poll. The
    last redraw, the one that says the scan has ended, also draws the
    button again, which it enables; and when the scan read or removed a
    print, it has the page load again, since the list under the panel
    has changed."""
    redraw = bool(request.headers.get("hx-request"))
    context = print_archive_panel.context(conn, config, print_archive_jobs) | {"user": session, "redraw": redraw}
    response = render(request, "partials/print_archive_job_status.html", context)
    if redraw and print_archive_panel.changed_the_list(print_archive_jobs):
        response.headers["HX-Refresh"] = "true"
    return response


@router.post("/admin/print-archive/scan")
def trigger_print_archive_scan(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    print_archive_jobs: PipelineJobRunner = Depends(get_print_archive_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """The scan, pressed on the Prints page, which it returns to."""
    busy = _start_holding_the_library(
        print_archive_jobs,
        lock,
        action=print_archive_panel.SCAN,
        slot=print_archive_panel.KEY,
        holder=None,
        target=lambda cancel: _run_print_archive_scan(config, print_archive_jobs, cancel),
    )
    if busy is not None:
        return notices.redirect(request, print_archive_panel.PAGE, busy=busy)
    return RedirectResponse(print_archive_panel.PAGE, status_code=303)


def _waits_for_prepare(jobs: PipelineJobRunner) -> bool:
    """Whether Run… is refused for want of a Prepare that finished
    (import_tabs.prepared). Not while the slot's job runs: the busy
    notice says that, as it always has."""
    job = jobs.current
    return not (job is not None and job.status == "running") and not import_tabs.prepared(job)


@router.get("/admin/import/run/confirm")
def confirm_run(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
):
    """Run's question, in a pop-up on the Import page: *Make sure every
    download has finished*, Continue or Cancel. The Run... link opens it
    there (base.html, data-fetch-modal), which asks with HX-Request and
    gets the body alone; without JavaScript the link reaches it as a
    page.

    It was a page of its own until then, listing again what the run would
    do - names typed, pack sets, downloads deleted as already held or on
    approval or holding no model, downloads added to packs, paused
    thumbnails - every one of which Prepare's list, on the Prepare tab,
    shows. What stays is the statement Run cannot be pressed without:
    whether stl_dl has finished arriving is the operator's to say, not
    the tool's (architecture.md, "Is the download finished?"). Continue
    is that statement, and the run checks it was made."""
    if intake_refusal(conn, config) is not None or _waits_for_prepare(jobs):
        # A confirmation for a click that would be refused is a question
        # with no right answer.
        return RedirectResponse(import_tabs.RUN, status_code=303)
    template = "partials/run_confirm.html" if request.headers.get("hx-request") else "admin/run_confirm.html"
    return render(request, template, {"user": session})
