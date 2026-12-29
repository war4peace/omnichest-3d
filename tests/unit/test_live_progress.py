"""Tests for the WebUI's live progress-log formatting (webui/routes_admin_jobs.py's
_Live*Progress adapters) - real user-reported bugs:
1. Run's verify phase showed "Processing Verifying X......" (the template
   used to wrap `current` in "Processing "..."" unconditionally, but the
   verify phase already built its own "Verifying X..." text).
2. An already-extracted unit (ALREADY_IN_LIBRARY / a stl_out destination
   that already existed) printed a confusing no-op line: "Processing
   X... done in 00:00.000, extracted 0 B".
3. A genuine extraction's line was missing a transfer speed.

Exercises the adapters directly with a minimal fake job runner - no
threading/HTTP needed, since all the interesting behavior is pure text
formatting driven by the events execution/runner.py's RunProgress
protocol already provides.
"""

from omnichest3d.report.models import NeedsAttentionReason
from omnichest3d.webui.routes_admin_jobs import (
    _LiveDryRunProgress,
    _LiveRunProgress,
    _LiveThumbnailProgress,
)


class _FakeJobs:
    def __init__(self):
        self.snapshots = []

    def update_progress(self, snapshot):
        self.snapshots.append(snapshot)


def test_verify_phase_current_line_says_verifying_not_processing_verifying():
    jobs = _FakeJobs()
    progress = _LiveRunProgress(jobs)

    progress.verify_unit_started(0, 3, "pack")

    assert jobs.snapshots[-1].current == "Verifying pack..."


def test_extraction_phase_current_line_says_processing():
    jobs = _FakeJobs()
    progress = _LiveRunProgress(jobs)

    progress.unit_started(0, 3, "pack", 1024)

    assert jobs.snapshots[-1].current == "Processing pack (1.02 KB)..."


def test_dry_run_current_line_says_processing():
    jobs = _FakeJobs()
    progress = _LiveDryRunProgress(jobs)

    progress.unit_started(0, 3, "pack")

    assert jobs.snapshots[-1].current == "Processing pack..."


def test_already_in_library_unit_produces_no_log_line():
    jobs = _FakeJobs()
    progress = _LiveRunProgress(jobs)

    progress.unit_finished(0, 1, "pack", 1000, 0, 0.0, [NeedsAttentionReason.ALREADY_IN_LIBRARY])

    assert jobs.snapshots[-1].log_lines == ()  # nothing appended - not a real event


def test_already_extracted_at_destination_produces_no_log_line():
    jobs = _FakeJobs()
    progress = _LiveRunProgress(jobs)

    progress.unit_finished(0, 1, "pack", 1000, 0, 0.0, [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT])

    assert jobs.snapshots[-1].log_lines == ()


def test_genuine_extraction_line_includes_transfer_speed():
    jobs = _FakeJobs()
    progress = _LiveRunProgress(jobs)

    ten_mb = 10 * 1024 * 1024
    progress.unit_finished(0, 1, "pack", ten_mb, ten_mb, 2.0, [])

    line = jobs.snapshots[-1].log_lines[-1]
    assert "done in 00:02.000" in line
    assert "extracted 10.49 MB at 5.24 MB/s" in line


def test_genuinely_new_problem_still_logs_a_line_without_speed():
    # Real, new problems (insufficient space, unrecognized format, an
    # actual extraction failure) are NOT "already extracted" - they must
    # still be visible in the live log, just without a speed (nothing
    # was transferred).
    jobs = _FakeJobs()
    progress = _LiveRunProgress(jobs)

    progress.unit_finished(0, 1, "bad", 1000, 0, 0.5, [NeedsAttentionReason.EXTRACTION_FAILURE])

    line = jobs.snapshots[-1].log_lines[-1]
    assert "bad" in line
    assert "extracted 0 B" in line
    assert "MB/s" not in line


def test_thumbnail_lines_say_how_big_the_model_is():
    """Reported: the panel sat on "Processing Scale.stl..." long enough
    to read as a hang, and nothing on it could distinguish that from a
    very large file. Both lines carry the size now, and the IN-FLIGHT
    one is the one that had to."""
    jobs = _FakeJobs()
    progress = _LiveThumbnailProgress(jobs)
    progress.scan_finished(2, 1)

    progress.unit_started(0, 2, "Scale.stl", 1_849_688_064)
    assert jobs.snapshots[-1].current == "Processing Scale.stl (1.85 GB)..."

    progress.unit_finished(0, 2, "Base_1_full.stl", 124_363_571, 10.148, True, "")
    assert (
        jobs.snapshots[-1].log_lines[-1]
        == "Processing Base_1_full.stl (124.36 MB)... rendered in 00:10.148"
    )


def test_a_skipped_thumbnail_line_keeps_both_the_size_and_the_reason():
    jobs = _FakeJobs()
    progress = _LiveThumbnailProgress(jobs)
    progress.scan_finished(1, 1)

    progress.unit_finished(
        0, 1, "card_preview_Fleur.stl", 27_933, 0.002, False, "not a model (PNG image with a .stl extension)"
    )

    line = jobs.snapshots[-1].log_lines[-1]
    assert line == (
        "Processing card_preview_Fleur.stl (27.93 KB)... "
        "skipped - not a model (PNG image with a .stl extension) in 00:00.002"
    )


def test_models_added_while_the_backfill_ran_are_announced_and_counted():
    """The backfill asks again when its list runs out, and the panel's
    total grows by what it found."""
    jobs = _FakeJobs()
    progress = _LiveThumbnailProgress(jobs)
    progress.scan_finished(10, 4)

    progress.more_found(1_234, 10, 1_244)

    snapshot = jobs.snapshots[-1]
    assert snapshot.log_lines[-1] == (
        "1,234 more models were added to the library while this ran. Rendering them too."
    )
    assert (snapshot.completed, snapshot.total) == (10, 1_244)

    progress.more_found(1, 1_244, 1_245)
    assert jobs.snapshots[-1].log_lines[-1].startswith("1 more model was added")
