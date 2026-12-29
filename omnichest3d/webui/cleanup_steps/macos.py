"""The step for what a Mac left in a library (its frame): Finder's
`.DS_Store`, the `._` files and `__MACOSX` folders, and iCloud's
placeholders, as the last reading or look listed them
(execution/macos_leftovers.py), the packs that go with them named before
anything is pressed. Its look holds no lock, as the other looks; its removal
is held to the stamp of the record the page was drawn from."""

from __future__ import annotations

from omnichest3d import library_db
from omnichest3d.execution import macos_leftovers
from omnichest3d.execution.macos_leftovers import Removed, remove_leftovers
from omnichest3d.library_folders import FolderState
from omnichest3d.report.render import format_size_short, format_time_left
from omnichest3d.webui import cleanup
from omnichest3d.webui import going as going_mod
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot, ThroughputEstimator, finishes_at


def context(sr: StepRequest, state: FolderState) -> Found:
    """The record, and each pack that goes with what it lists, as every list
    of packs going reads one."""
    found = macos_leftovers.load(sr.config.config_path, sr.library)
    line = cleanup.macos_line(found)
    # Each pack that goes with them, with its row when it has one.
    going = [
        (pack, library_db.find_pack_by_stl_out_path(sr.conn, str(sr.library.path / pack.pack)))
        for pack in (found.going_packs if found is not None else ())
    ]
    return Found(
        found.looked_at if found is not None else None,
        line,
        {
            "found": found,
            "macos_line": line,
            "going": going,
            "packs_going": going_mod.packs(sr.conn, [row["id"] for _pack, row in going if row is not None]),
            "sizes": {pack.pack: format_size_short(pack.size) for pack in (found.packs if found is not None else ())},
        },
    )


class _LeftoversProgress:
    """The removal's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._rate = ThroughputEstimator()
        self._rate.start()

    def __call__(self, result: Removed) -> None:
        estimate = self._rate.estimate(result.visited, result.total)
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.visited,
                so_far=f"{result.files:,} files removed so far",
                rate_note=None if estimate is None else format_time_left(estimate[1], self._rate.ran_seconds()),
                finishes_at=None if estimate is None else finishes_at(estimate[1]),
            )
        )


class _LeftoversLookProgress:
    """The look's progress, in the import slot's panel shape: pack
    folders looked in, of the library's."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs
        self._rate = ThroughputEstimator()
        self._rate.start()

    def __call__(self, result: macos_leftovers.Looked) -> None:
        estimate = self._rate.estimate(result.visited, result.total)
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.visited,
                so_far=f"{result.files:,} files found so far",
                rate_note=None if estimate is None else format_time_left(estimate[1], self._rate.ran_seconds()),
                finishes_at=None if estimate is None else finishes_at(estimate[1]),
            )
        )


def look(sr: StepRequest) -> Job:
    """Walk the library for what a Mac left, and keep it as its record."""
    config, library, jobs = sr.config, sr.library, sr.import_jobs
    return Job(
        work=lambda cancel: macos_leftovers.look_for_leftovers(
            config, library.id, cancel=cancel, on_progress=_LeftoversLookProgress(jobs)
        ),
    )


def act(sr: StepRequest, fingerprint: str) -> Job:
    """Remove what the step showed: the record stamped `fingerprint`."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who
    return Job(
        work=lambda cancel: remove_leftovers(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=_LeftoversProgress(jobs)
        ),
    )


PAGE = StepPage(
    cleanup.STEP["macos"],
    "partials/macos_body.html",
    context,
    look,
    act,
    act_path="/remove",
)
