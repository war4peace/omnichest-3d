"""The step for redundant path length (its frame): the library's folders that
hold only pictures and one subfolder, each with what moving it up does
(execution/folder_compaction.py): some download managers add an extra level
when they extract. Drawn from the last look's record, because working the
list out takes seconds in a large library."""

from __future__ import annotations

from omnichest3d.execution import folder_compaction as compaction_mod
from omnichest3d.execution.folder_compaction import Compacted, compact
from omnichest3d.library_folders import FolderState
from omnichest3d.report.render import format_size_short, format_time_left
from omnichest3d.webui import cleanup
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot, ThroughputEstimator, finishes_at


def context(sr: StepRequest, state: FolderState) -> Found:
    """The last look's folders, those that repeat their pack's name
    first."""
    record = compaction_mod.load(sr.config.config_path, sr.library)
    listing = compaction_mod.listing_of(record) if record is not None else None
    shown = listing.shown if listing is not None else []
    line = cleanup.compaction_line(listing)
    return Found(
        listing.looked_at if listing is not None else None,
        line,
        {
            "listing": listing,
            "compaction_line": line,
            "repeating": [s for s in shown if s.move.repeats],
            "others": [s for s in shown if not s.move.repeats],
            # A record of an old version kept no sizes.
            "sizes_unknown": any(s.move.size_bytes is None for s in shown),
            "size": format_size_short,
        },
    )


class _CompactionLookProgress:
    """The look's progress, in the import slot's panel shape: packs looked
    at of the library's packs."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs

    def __call__(self, result) -> None:
        self._jobs.update_progress(
            ProgressSnapshot(log_lines=(), total=result.total, completed=result.visited, rate_note=None)
        )


class _CompactionProgress:
    """The run's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._rate = ThroughputEstimator()
        self._rate.start()

    def __call__(self, result: Compacted) -> None:
        estimate = self._rate.estimate(result.visited, result.total)
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.visited,
                so_far=f"{len(result.folders):,} folders compacted so far",
                rate_note=None if estimate is None else format_time_left(estimate[1], self._rate.ran_seconds()),
                finishes_at=None if estimate is None else finishes_at(estimate[1]),
            )
        )


def look(sr: StepRequest) -> Job:
    """Work out the list again."""
    config, library, jobs = sr.config, sr.library, sr.import_jobs
    return Job(
        work=lambda cancel: compaction_mod.look_for_compactions(
            config, library.id, cancel=cancel, on_progress=_CompactionLookProgress(jobs)
        ),
    )


def act(sr: StepRequest, fingerprint: str) -> Job:
    """Compact what the step showed: the list whose fingerprint is
    `fingerprint`."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who
    return Job(
        work=lambda cancel: compact(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=_CompactionProgress(jobs)
        ),
    )


PAGE = StepPage(
    cleanup.STEP["compaction"],
    "partials/compaction_body.html",
    context,
    look,
    act,
    act_path="",
)
