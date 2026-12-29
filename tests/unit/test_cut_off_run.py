import errno
import logging
import os
import shutil
import threading
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest

from tests.unit.other_process import another_omnichest3d
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.run_state import (
    RunMeta,
    cut_off,
    read_current_run_pointer,
    read_run_meta,
    write_current_run_pointer,
    write_run_meta,
)
from omnichest3d.execution.runner import PendingRunError, run_batch
from omnichest3d.execution.cut_off_run import TidyResult, packs_the_tidy_up_would_take, tidy, waiting_lines
from omnichest3d.planning import freespace as freespace_mod

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path) -> Config:
    stl_dl = tmp_path / "stl_dl"
    stl_tmp = tmp_path / "stl_tmp"
    stl_out = tmp_path / "stl_out"
    cfg_dir = tmp_path / "config"
    for d in (stl_dl, stl_tmp, stl_out, cfg_dir):
        d.mkdir()
    return Config(
        stl_dl_path=stl_dl,
        stl_tmp_path=stl_tmp,
        stl_out_path=stl_out,
        config_path=cfg_dir,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _make_zip(path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _cut_off(cfg) -> None:
    """The last run as a restart leaves it: unfinished, its units not
    written yet (meta.json is written once, at the end of the batch),
    and no process making it. Its journal, written as it went, is the
    run's own."""
    meta = read_run_meta(cfg.config_path, read_current_run_pointer(cfg.config_path))
    meta.status, meta.units, meta.pid = "in_progress", [], None
    write_run_meta(cfg.config_path, meta)


@pytest.fixture
def interrupt_before_source_deletion(monkeypatch):
    """Leaves the named units genuinely half-made, by interrupting the
    run at the exact point a real crash would.

    Source deletion is unconditional, so a normal, uninterrupted run ends
    with every successful unit already "accepted" - permanent, source
    gone, kept by a tidy-up. The only way a real unit is still to be
    taken back afterwards is a run that died before that unit reached its
    point of no return, which is what this simulates: runner._delete_
    source raises for the named units, and run_batch's own existing
    handling does the rest (a failure between recording the packs row and
    deleting the source leaves the unit "extracted"). _cut_off then
    leaves the run as a restart does.

    Deliberately applied BEFORE run_batch: the journal, not meta.units,
    is what tells a tidy-up a source is gone, so the journal has to be
    the run's own."""
    import omnichest3d.execution.runner as runner_mod

    def _install(*display_names):
        real = runner_mod._delete_source

        def patched(journal, unit_id, display_name, raw_path, stl_dl_root):
            if display_name in display_names:
                raise RuntimeError(f"simulated interrupt before deleting {display_name}'s source")
            return real(journal, unit_id, display_name, raw_path, stl_dl_root)

        monkeypatch.setattr(runner_mod, "_delete_source", patched)

    return _install


def test_the_tidy_up_removes_extracted_content(tmp_path, interrupt_before_source_deletion):
    # Source deletion is unconditional, so a normally-completed unit is
    # already permanent - a tidy-up can only take back a unit an interrupted
    # run never got that far with (see the fixture).
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")

    report = run_batch(cfg)
    _cut_off(cfg)
    assert (cfg.stl_out_path / "_UNSORTED" / "pack").exists()
    assert not (report.stl_tmp_root / "pack").exists()  # moved away by categorization
    assert (cfg.stl_dl_path / "pack.zip").exists()  # never reached the point of no return

    result = tidy(cfg)

    assert result.run_id == report.run_id
    assert result.taken_back == ["pack"]
    assert result.kept == []
    assert not (cfg.stl_out_path / "_UNSORTED" / "pack").exists()
    # The run's own folder goes too.
    assert list(cfg.stl_tmp_path.iterdir()) == []
    assert read_run_meta(cfg.config_path, result.run_id).status == "completed"


def test_the_tidy_up_removes_stl_tmp_content_left_by_a_late_stl_out_collision(tmp_path, monkeypatch):
    # See test_runner.py's equivalent test for why the collision must be
    # injected during execution rather than pre-created before run_batch
    # (a pre-existing collision is caught earlier, by dry-run itself).
    import omnichest3d.execution.arrivals as arrivals_mod

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})

    real_compact = arrivals_mod.compact_destination

    def compact_then_simulate_concurrent_write(dest_dir):
        steps = real_compact(dest_dir)
        (cfg.stl_out_path / "_UNSORTED" / "pack").mkdir(parents=True)
        return steps

    monkeypatch.setattr(arrivals_mod, "compact_destination", compact_then_simulate_concurrent_write)

    report = run_batch(cfg)
    _cut_off(cfg)
    # Left behind deliberately, in the run's own folder, no "move" journaled.
    assert (report.stl_tmp_root / "pack").exists()
    assert report.stl_tmp_root.parent == cfg.stl_tmp_path

    tidy(cfg)

    assert list(cfg.stl_tmp_path.iterdir()) == []
    # The pre-existing stl_out folder that caused the collision is not
    # this run's content — the tidy-up must not touch it.
    assert (cfg.stl_out_path / "_UNSORTED" / "pack").exists()
    assert read_run_meta(cfg.config_path, report.run_id).status == "completed"


def test_a_tidied_run_is_finished_and_a_second_try_finds_nothing(tmp_path, interrupt_before_source_deletion):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    report = run_batch(cfg)
    _cut_off(cfg)

    first = tidy(cfg)

    meta = read_run_meta(cfg.config_path, report.run_id)
    assert first.run_id == report.run_id
    assert meta.tidied_at is not None and meta.completed_at == meta.tidied_at
    assert tidy(cfg) is None


def test_a_run_that_finished_is_never_tidied_up(tmp_path, interrupt_before_source_deletion):
    """Undo took back a finished run's units whose source was not deleted;
    the tidy-up takes back only a run a restart cut off."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    run_batch(cfg)

    assert tidy(cfg) is None
    assert (cfg.stl_out_path / "_UNSORTED" / "pack" / "model.stl").exists()


def test_the_tidy_up_protects_units_already_made_permanent_in_an_interrupted_run(
    tmp_path, interrupt_before_source_deletion
):
    # A run with source deletion enabled can be interrupted partway
    # through a large batch, even though some units are already
    # permanently accepted (source deleted from stl_dl, library_db row
    # written). The tidy-up's protection is per-unit (UnitRecord.outcome
    # == "accepted"), not whole-run status, so it must never rmtree the
    # already-accepted unit's stl_out content - the only remaining copy,
    # since its stl_dl source is already gone.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "already_accepted.zip", {"model.stl": b"x"})
    _make_zip(cfg.stl_dl_path / "still_pending.zip", {"model.stl": b"y"})
    # Only one unit reached the point of no return before the process
    # died; the other never got that far.
    interrupt_before_source_deletion("still_pending")
    run_batch(cfg)
    _cut_off(cfg)

    already_accepted_dest = cfg.stl_out_path / "_UNSORTED" / "already accepted"
    still_pending_dest = cfg.stl_out_path / "_UNSORTED" / "still pending"
    assert already_accepted_dest.exists()
    assert still_pending_dest.exists()

    result = tidy(cfg)

    assert result.taken_back == ["still_pending"]
    assert result.kept == ["already_accepted"]
    assert already_accepted_dest.exists()  # protected - NOT touched
    assert not still_pending_dest.exists()  # reverted normally


def test_with_no_run_there_is_nothing_to_tidy_up(tmp_path):
    cfg = _config(tmp_path)
    assert tidy(cfg) is None


class _RecordingProgress:
    def __init__(self):
        self.calls: list[tuple] = []

    def scan_started(self):
        self.calls.append(("scan_started",))

    def scan_finished(self, total_units):
        self.calls.append(("scan_finished", total_units))

    def unit_started(self, index, total, name):
        self.calls.append(("unit_started", index, total, name))

    def unit_finished(self, index, total, name, elapsed_seconds, reverted):
        self.calls.append(("unit_finished", index, total, name, reverted))


def test_the_tidy_up_reports_progress_for_each_unit_once(tmp_path, interrupt_before_source_deletion):
    # A successfully categorized unit has BOTH a "mkdir" (now-empty,
    # already-moved-away stl_tmp folder) and a "move" (real stl_out
    # destination) journal entry - progress must report each real unit
    # exactly once, not twice.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    run_batch(cfg)
    _cut_off(cfg)

    progress = _RecordingProgress()
    tidy(cfg, on_progress=progress)

    assert progress.calls[0] == ("scan_started",)
    assert progress.calls[1] == ("scan_finished", 1)
    assert progress.calls[2] == ("unit_started", 0, 1, "pack")
    assert progress.calls[3] == ("unit_finished", 0, 1, "pack", True)
    assert len(progress.calls) == 4


def test_the_tidy_up_progress_reports_protected_units_as_not_reverted(
    tmp_path, interrupt_before_source_deletion
):
    # Mirrors test_the_tidy_up_protects_units_already_made_permanent_in_an_
    # interrupted_run's simulated-interrupted-run setup above - needs at
    # least one non-accepted unit alongside the protected one, or the
    # whole run would have nothing to take back - and this test is about
    # the per-unit progress loop.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "already_accepted.zip", {"model.stl": b"x"})
    _make_zip(cfg.stl_dl_path / "still_pending.zip", {"model.stl": b"y"})
    interrupt_before_source_deletion("still_pending")
    run_batch(cfg)
    _cut_off(cfg)

    progress = _RecordingProgress()
    tidy(cfg, on_progress=progress)

    finished = {c[3]: c for c in progress.calls if c[0] == "unit_finished"}
    assert finished["already_accepted"][2] == 2  # total
    assert finished["already_accepted"][4] is False  # reverted=False - protected
    assert finished["still_pending"][4] is True  # taken back


def test_the_tidy_up_removes_the_library_db_row_for_a_reverted_unit(tmp_path, interrupt_before_source_deletion):
    # A unit that a tidy-up takes back (never made permanent) has a real packs
    # row that must be cleaned up too - otherwise it would keep matching future
    # pre-checks as ALREADY_IN_LIBRARY forever even though its stl_out content
    # is gone.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    run_batch(cfg)
    _cut_off(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        assert len(library_db.list_packs(conn)) == 1
    finally:
        conn.close()

    tidy(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        assert library_db.list_packs(conn) == []
    finally:
        conn.close()


def test_the_tidy_up_leaves_the_library_db_row_for_a_protected_accepted_unit(
    tmp_path, interrupt_before_source_deletion
):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "already_accepted.zip", {"model.stl": b"x"})
    _make_zip(cfg.stl_dl_path / "still_pending.zip", {"model.stl": b"y"})
    interrupt_before_source_deletion("still_pending")
    run_batch(cfg)
    _cut_off(cfg)

    tidy(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        rows = library_db.list_packs(conn)
        # "already accepted", not "already_accepted": the source archive
        # is already_accepted.zip, and naming rule 2 turns the filler
        # underscore into a space when destination.py names the folder.
        # A packs row is named after its FOLDER, so this assertion
        # changed when that was fixed - it had been quietly asserting
        # the raw source name all along.
        assert {r["display_name"] for r in rows} == {"already accepted"}
        assert [Path(r["stl_out_path"]).name for r in rows] == ["already accepted"]
    finally:
        conn.close()


def test_the_tidy_up_cleans_up_library_db_row_for_a_crash_before_the_point_of_no_return(
    tmp_path, interrupt_before_source_deletion
):
    # run_batch died after library_db.record_accepted_unit succeeded but
    # BEFORE the source was deleted - and before the final
    # write_run_meta, so meta.units never got populated, while the
    # journal (fsync'd per operation) and the packs row both exist for
    # real. The tidy-up's library_db cleanup is driven by the journal-derived
    # unit list, the same as its filesystem cleanup, so this unit's packs
    # row must not survive as a permanent, unrecoverable "ghost" -
    # matching ALREADY_IN_LIBRARY forever even though its content is
    # gone.
    #
    # This test used to cover the crash AFTER deletion too, and asserted
    # the same cleanup for it. That was wrong, and is now its own test
    # below: once the source is gone the packs row is not a ghost, it is
    # the record of the only remaining copy.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    run_batch(cfg)
    _cut_off(cfg)
    assert (cfg.stl_dl_path / "pack.zip").exists()  # deletion never happened

    result = tidy(cfg)

    assert result.taken_back == ["pack"]
    assert not (cfg.stl_out_path / "_UNSORTED" / "pack").exists()
    conn = library_db.connect(cfg.config_path)
    try:
        assert library_db.list_packs(conn) == []
    finally:
        conn.close()




def test_the_tidy_up_protects_a_unit_whose_source_was_already_deleted_when_the_run_crashed(tmp_path):
    # The data-loss window. run_batch deletes the
    # stl_dl source immediately after recording the packs row, but
    # meta.json is only written AFTER that - so a crash in between leaves
    # the source gone, stl_out holding the only copy, a durable packs row
    # and a durable journal, and meta.units with no record of this unit
    # at all. A tidy-up must read "past the point of no return" from the
    # journal (which is fsync'd per operation), not from meta.units
    # (which is not), or it reverts the unit and destroys the only copy.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    run_batch(cfg)
    _cut_off(cfg)

    assert not (cfg.stl_dl_path / "pack.zip").exists()  # really gone
    dest = cfg.stl_out_path / "_UNSORTED" / "pack"
    assert (dest / "model.stl").read_bytes() == b"x"  # the only remaining copy

    result = tidy(cfg)

    assert result.kept == ["pack"]
    assert result.taken_back == []
    assert (dest / "model.stl").read_bytes() == b"x"

    conn = library_db.connect(cfg.config_path)
    try:
        assert len(library_db.list_packs(conn)) == 1  # row belongs to real content
    finally:
        conn.close()


# --- stopping a tidy-up ---


class _StopAfter:
    """A TidyProgress that presses Stop once N units have finished."""

    def __init__(self, cancel, after):
        self._cancel = cancel
        self._after = after
        self.finished = []

    def scan_started(self): ...
    def scan_finished(self, total_units): ...
    def unit_started(self, index, total, name): ...

    def unit_finished(self, index, total, name, elapsed_seconds, reverted):
        self.finished.append(name)
        if len(self.finished) == self._after:
            self._cancel.set()


def test_a_stopped_tidy_up_leaves_the_run_unfinished(tmp_path, interrupt_before_source_deletion):
    """The one place cancelling is more than "do less".

    `meta.status == "completed"` is what ends the tidy-up's tries.
    Writing it over a half-finished tidy-up would make the units nobody got
    to beyond reach - content still in stl_out, packs rows still there,
    and downloads in stl_dl for the next run to make second packs of.
    """
    cfg = _config(tmp_path)
    for name in ("alpha", "bravo", "charlie"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("alpha", "bravo", "charlie")
    report = run_batch(cfg)
    _cut_off(cfg)
    cancel = threading.Event()

    stopped = tidy(cfg, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    assert len(stopped.taken_back) == 2
    assert read_run_meta(cfg.config_path, report.run_id).status == "in_progress"

    assert (cfg.stl_out_path / "_UNSORTED" / "charlie").exists()  # not reached

    # And the next try finishes the job rather than finding nothing,
    # which is exactly what the un-written status buys. It walks all
    # three - a unit already reverted has no destination left to remove
    # and no packs row to find, so re-visiting one is free.
    rest = tidy(cfg)
    assert sorted(rest.taken_back) == ["alpha", "bravo", "charlie"]
    assert read_run_meta(cfg.config_path, report.run_id).status == "completed"
    for name in ("alpha", "bravo", "charlie"):
        assert not (cfg.stl_out_path / "_UNSORTED" / name).exists()


# --- a removal that did not finish ---
#
# Undo, before the tidy-up, deleted a unit's packs row first and then rmtree(ignore_errors=True)
# its folders - with nothing checked. A folder that would not go was left
# with no row, for reconcile to adopt as a new pack; the unit was still
# called reverted; and the run was marked undone, so nothing could ever
# finish the job. Now the content goes first, proven gone, and the row
# only after it.


def _refusing(monkeypatch, *, unlink_named=None, look_at=None):
    """Refuse, until `lifted` is set: every unlink of a file called
    `unlink_named` (through the real rmtree, which unlinks by name beside
    a directory fd), and every lstat, stat or listing of `look_at`."""
    lifted = threading.Event()
    real_unlink, real_lstat, real_stat, real_scandir = os.unlink, os.lstat, os.stat, os.scandir

    def denied(path):
        return PermissionError(errno.EACCES, "Permission denied", os.fspath(path))

    def looked_at(path):
        return (
            not lifted.is_set()
            and look_at is not None
            and isinstance(path, (str, os.PathLike))
            and os.fspath(path) == os.fspath(look_at)
        )

    def unlink(path, *args, **kwargs):
        if not lifted.is_set() and unlink_named and os.path.basename(os.fspath(path)) == unlink_named:
            raise denied(path)
        return real_unlink(path, *args, **kwargs)

    def lstat(path, *args, **kwargs):
        if looked_at(path):
            raise denied(path)
        return real_lstat(path, *args, **kwargs)

    def stat_(path, *args, **kwargs):
        if looked_at(path):
            raise denied(path)
        return real_stat(path, *args, **kwargs)

    def scandir(path="."):
        if looked_at(path):
            raise denied(path)
        return real_scandir(path)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "scandir", scandir)
    return lifted


def _packs(cfg):
    conn = library_db.connect(cfg.config_path)
    try:
        return [
            (pack["display_name"], sorted(m["relative_path"] for m in library_db.list_models(conn, pack["id"])))
            for pack in library_db.list_packs(conn)
        ]
    finally:
        conn.close()


def test_a_unit_whose_folder_will_not_all_go_stays_and_a_later_try_finishes_it(
    tmp_path, monkeypatch, interrupt_before_source_deletion
):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"a.stl": b"x", "sub/stuck.stl": b"x"})
    interrupt_before_source_deletion("pack")
    report = run_batch(cfg)
    _cut_off(cfg)
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "pack"
    lifted = _refusing(monkeypatch, unlink_named="stuck.stl")

    result = tidy(cfg)

    assert result.taken_back == []
    [(name, why)] = result.left
    assert name == "pack"
    assert "sub/stuck.stl: permission denied" in why
    # The row stays, re-synced to what is left - not a folder with no row.
    assert _packs(cfg) == [("pack", ["sub/stuck.stl"])]
    assert read_run_meta(cfg.config_path, report.run_id).status == "in_progress"
    # Kept with the run, for the Run tab, whatever job the slot holds by
    # the time it is looked at.
    waiting = waiting_lines(cfg)
    assert "is not tidied up yet: 1 download could not be taken back." in waiting[0]
    assert waiting[1:] == [f"  - pack: {why}"]

    lifted.set()
    again = tidy(cfg)

    assert again.taken_back == ["pack"]
    assert again.left == []
    assert not pack_dir.exists()
    assert _packs(cfg) == []
    assert read_run_meta(cfg.config_path, report.run_id).status == "completed"
    assert read_run_meta(cfg.config_path, report.run_id).not_taken_back == []
    assert waiting_lines(cfg) == []


def test_a_cut_off_run_not_tried_yet_says_run_tidies_it_up_first(tmp_path, interrupt_before_source_deletion):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    report = run_batch(cfg)
    _cut_off(cfg)
    started = read_run_meta(cfg.config_path, report.run_id).started_at

    assert waiting_lines(cfg) == [
        f"The unfinished run of {started[:10]} at {started[11:16]} UTC is not tidied up yet. Run… tidies it up first."
    ]


def test_a_unit_folder_it_cannot_look_at_is_not_taken_back(
    tmp_path, monkeypatch, interrupt_before_source_deletion
):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    report = run_batch(cfg)
    _cut_off(cfg)
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "pack"
    lifted = _refusing(monkeypatch, look_at=pack_dir)

    result = tidy(cfg)
    lifted.set()

    assert result.taken_back == []
    [(name, why)] = result.left
    assert name == "pack" and "permission denied" in why
    assert (pack_dir / "model.stl").exists()
    assert _packs(cfg) == [("pack", ["model.stl"])]
    assert read_run_meta(cfg.config_path, report.run_id).status == "in_progress"


def test_what_the_tidy_up_says_names_what_it_could_not_finish():
    started = "2026-12-09T09:12:44.123+00:00"
    finished = TidyResult(run_id="r1", started_at=started, taken_back=["a", "b"], kept=["c"])
    left = [("b", "sub/x.stl: permission denied")]
    unfinished = TidyResult(run_id="r1", started_at=started, taken_back=["a"], left=left)

    assert finished.lines() == [
        "The unfinished run of 2026-12-09 at 09:12 UTC is tidied up.",
        "What it had half-made of 2 downloads was taken back. They are still in the download folder, "
        "for the next Prepare:",
        "  - a",
        "  - b",
        "The pack it finished stays in the library.",
    ]
    lines = unfinished.lines()
    assert lines[0] == (
        "The unfinished run of 2026-12-09 at 09:12 UTC is not tidied up yet: 1 download could not be taken back. "
        "Fix what stopped it and press Run…, which tries again first:"
    )
    assert "  - b: sub/x.stl: permission denied" in lines
    assert TidyResult(run_id="r1", started_at=started).lines(stopped=True)[0] == (
        "Tidying up the unfinished run of 2026-12-09 at 09:12 UTC was stopped. Run… carries on with it."
    )
    assert TidyResult(run_id="r1", started_at=started).lines() == [
        "The unfinished run of 2026-12-09 at 09:12 UTC is tidied up.",
        "It had made nothing yet.",
    ]

def test_the_tidy_up_leaves_a_pack_moved_since_the_run_where_it_is(tmp_path, interrupt_before_source_deletion):
    """A pack the run filed and an admin then moved, its row carried by a
    reading, is no longer the run's. The tidy-up leaves it and its row, says
    so, and the run is finished all the same."""
    from omnichest3d.execution.reconcile import reconcile_library

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    interrupt_before_source_deletion("pack")
    report = run_batch(cfg)
    _cut_off(cfg)
    filed = cfg.stl_out_path / "_UNSORTED" / "pack"
    moved = cfg.stl_out_path / "Props" / "Pack, moved"
    moved.parent.mkdir()
    filed.rename(moved)
    assert reconcile_library(cfg).moved == ["_UNSORTED/pack -> Props/Pack, moved"]
    conn = library_db.connect(cfg.config_path)
    try:
        assert packs_the_tidy_up_would_take(cfg, conn, 1) == []
    finally:
        conn.close()

    result = tidy(cfg)

    assert result.taken_back == [] and result.left == []
    assert result.moved == [("pack", str(moved))]
    assert f"  - pack: at {moved}" in result.lines()
    assert (moved / "model.stl").exists()
    conn = library_db.connect(cfg.config_path)
    try:
        assert library_db.find_pack_by_stl_out_path(conn, str(moved)) is not None
    finally:
        conn.close()
    assert read_run_meta(cfg.config_path, report.run_id).status == "completed"


class _PowerCut(BaseException):
    """What a restart is to the run: nothing in it catches this."""


# --- a download that has the name of an earlier one ---


def _a_later_download_of_the_same_name(cfg, entries):
    """*Wyvern* in the library, made from Wyvern.zip and tagged `painted`,
    and another Wyvern.zip in the download folder: the same file name, so
    the same unit_id. Returns (the pack's id, the new download's plan)."""
    from omnichest3d.planning.dryrun import run_dry_run

    _make_zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": b"body", "arm.stl": b"arm"})
    run_batch(cfg)
    conn = library_db.connect(cfg.config_path)
    try:
        (pack,) = library_db.list_packs(conn)
        library_db.add_tag_to_packs(conn, [pack["id"]], "painted", user_id=None)
    finally:
        conn.close()
    _make_zip(cfg.stl_dl_path / "Wyvern.zip", entries)
    (plan,) = run_dry_run(cfg).unit_plans
    return pack["id"], plan


def _run_cut_at(cfg, monkeypatch, name) -> None:
    """A run a power cut stops as it calls runner's `name`."""
    import omnichest3d.execution.runner as runner_mod

    def cut(*args, **kwargs):
        raise _PowerCut()

    with monkeypatch.context() as patched:
        where = runner_mod.library_db if name == "record_accepted_unit" else runner_mod
        patched.setattr(where, name, cut)
        with pytest.raises(_PowerCut):
            run_batch(cfg)


def _rows(cfg) -> dict:
    """Each pack's id, model files and tags, by its folder."""
    conn = library_db.connect(cfg.config_path)
    try:
        return {
            Path(pack["stl_out_path"]).relative_to(cfg.stl_out_path).as_posix(): (
                pack["id"],
                sorted(m["relative_path"] for m in library_db.list_models(conn, pack["id"])),
                [
                    row[0]
                    for row in conn.execute(
                        "SELECT t.name FROM pack_tags pt JOIN tags t ON t.id = pt.tag_id WHERE pt.pack_id = ?",
                        (pack["id"],),
                    )
                ],
            )
            for pack in library_db.list_packs(conn)
        }
    finally:
        conn.close()


def _would_take(cfg) -> list[str]:
    conn = library_db.connect(cfg.config_path)
    try:
        return packs_the_tidy_up_would_take(cfg, conn, 1)
    finally:
        conn.close()


def test_the_tidy_up_keeps_the_pack_a_download_of_its_name_was_being_added_to(tmp_path, monkeypatch):
    """The row belongs to the run that made the pack, not to the download
    being added. Found by the download's name, it would be deleted with
    every tag and mark on it."""
    from omnichest3d.planning import overlap_choices
    from omnichest3d.planning.dryrun import run_dry_run

    cfg = _config(tmp_path)
    pack_id, plan = _a_later_download_of_the_same_name(
        cfg, {"body.stl": b"body", "arm.stl": b"arm", "wing.stl": b"wing"}
    )
    held = plan.content_verdict.pack
    overlap_choices.set_choice(
        cfg.config_path, unit_id=plan.unit.unit_id, choice=overlap_choices.ADD,
        pack_id=held.pack_id, pack_name=held.name, source_name="Wyvern.zip",
    )
    _run_cut_at(cfg, monkeypatch, "_delete_source")
    folder = cfg.stl_out_path / "_UNSORTED" / "Wyvern"
    assert (folder / "wing.stl").exists()
    assert _would_take(cfg) == []

    result = tidy(cfg)

    assert result.taken_back == ["Wyvern"] and result.left == [] and result.moved == []
    assert sorted(f.name for f in folder.iterdir()) == ["arm.stl", "body.stl"]
    assert _rows(cfg) == {"_UNSORTED/Wyvern": (pack_id, ["arm.stl", "body.stl"], ["painted"])}
    (again,) = run_dry_run(cfg).unit_plans
    assert again.adds_to is not None and again.adds_to.pack_id == pack_id


def _run_cut_while_copying(cfg, monkeypatch, name) -> None:
    """A run a power cut stops half-way through copying a file whose name
    is `name` into a library: nothing after it runs, no clean-up either."""
    from omnichest3d.execution import library_moves

    real = library_moves.copying.copy_file

    def cut(source, target):
        if Path(source).name != name:
            return real(source, target)
        Path(target).write_bytes(Path(source).read_bytes()[:3])
        raise _PowerCut()

    with monkeypatch.context() as patched:
        patched.setattr(library_moves.copying, "copy_file", cut)
        patched.setattr(library_moves, "_remove_copy", lambda hidden: None)
        with pytest.raises(_PowerCut):
            run_batch(cfg)


@pytest.mark.parametrize("cut", ["wing.stl", "Wyvern.jpg"])
def test_a_file_cut_short_on_its_way_into_a_pack_is_taken_back(tmp_path, monkeypatch, cut):
    """A model and a picture added to a pack the library has: the half
    of it went under its own name, the tidy-up did not know of it, and
    the next run put the whole one beside it as "(2)"."""
    from PIL import Image

    from omnichest3d.planning import overlap_choices

    cfg = _config(tmp_path)
    pack_id, plan = _a_later_download_of_the_same_name(
        cfg, {"body.stl": b"body", "arm.stl": b"arm", "wing.stl": b"wing"}
    )
    Image.new("RGB", (32, 32), (5, 5, 5)).save(cfg.stl_dl_path / "Wyvern.jpg", "JPEG")
    picture = (cfg.stl_dl_path / "Wyvern.jpg").read_bytes()
    held = plan.content_verdict.pack
    overlap_choices.set_choice(
        cfg.config_path, unit_id=plan.unit.unit_id, choice=overlap_choices.ADD,
        pack_id=held.pack_id, pack_name=held.name, source_name="Wyvern.zip",
    )
    folder = cfg.stl_out_path / "_UNSORTED" / "Wyvern"
    _run_cut_while_copying(cfg, monkeypatch, cut)
    (half,) = [f for f in folder.iterdir() if f.stat().st_size == 3 and f.name != "arm.stl"]
    assert half.name.startswith(".omnichest-moving-")

    result = tidy(cfg)

    assert result.taken_back == ["Wyvern"] and result.left == []
    assert sorted(f.name for f in folder.iterdir()) == ["arm.stl", "body.stl"]

    run_batch(cfg)

    assert {f.name: f.read_bytes() for f in folder.iterdir() if f.is_file()} == {
        "arm.stl": b"arm", "body.stl": b"body", "wing.stl": b"wing", "Wyvern.jpg": picture,
    }
    assert _rows(cfg)["_UNSORTED/Wyvern"] == (pack_id, ["arm.stl", "body.stl", "wing.stl"], ["painted"])
    assert list(cfg.stl_dl_path.iterdir()) == []


def _on_two_shares(monkeypatch, cfg) -> None:
    """stl_tmp and the library as they are on live: no rename between them."""
    real = Path.rename

    def rename(self, target):
        if self.is_relative_to(cfg.stl_tmp_path) and Path(target).is_relative_to(cfg.stl_out_path):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)


@pytest.mark.parametrize("at", ["copying to the library", "emptying stl_tmp"])
def test_a_pack_cut_off_between_the_shares_is_taken_back(tmp_path, monkeypatch, at):
    """Cut off while it is copied, the staged folder stayed beside the
    packs, hidden; while stl_tmp is emptied after it, the pack stayed and
    the tidy-up did not know of it."""
    from omnichest3d.execution import categorize

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Alpha.zip", {"body.stl": b"body", "arm.stl": b"arm"})
    with monkeypatch.context() as patched:
        _on_two_shares(patched, cfg)
        real_copy, real_rmtree = categorize.copy_tree, categorize.shutil.rmtree

        def copy_tree(source, target):
            if at == "emptying stl_tmp":
                return real_copy(source, target)
            Path(target).mkdir()
            (Path(target) / "arm.stl").write_bytes(b"a")
            # What removes it after a failure is not there to run either.
            patched.setattr(categorize.shutil, "rmtree", lambda *a, **k: None)
            raise _PowerCut()

        def rmtree(path, *args, **kwargs):
            if Path(path).name == "Alpha" and Path(path).is_relative_to(cfg.stl_tmp_path):
                raise _PowerCut()
            return real_rmtree(path, *args, **kwargs)

        patched.setattr(categorize, "copy_tree", copy_tree)
        if at == "emptying stl_tmp":
            patched.setattr(categorize.shutil, "rmtree", rmtree)
        with pytest.raises(_PowerCut):
            run_batch(cfg)
    (left,) = (cfg.stl_out_path / "_UNSORTED").iterdir()
    assert left.name == (".Alpha.partial" if at == "copying to the library" else "Alpha")

    result = tidy(cfg)

    assert result.taken_back == ["Alpha"] and result.left == []
    assert list((cfg.stl_out_path / "_UNSORTED").iterdir()) == []
    assert list(cfg.stl_tmp_path.iterdir()) == []
    assert (cfg.stl_dl_path / "Alpha.zip").exists()


def test_a_pack_sets_cover_cut_short_on_its_way_in_is_taken_back(tmp_path, monkeypatch):
    """The set is built and its downloads are gone; the picture is still
    in the download folder, whole."""
    from PIL import Image

    from omnichest3d.planning import pack_sets
    from omnichest3d.planning.dryrun import run_dry_run

    cfg = _config(tmp_path)
    for part in ("Body", "Arms"):
        _make_zip(cfg.stl_dl_path / f"{part}.zip", {f"{part}.stl": part.encode()})
    Image.new("RGB", (32, 32), (5, 5, 5)).save(cfg.stl_dl_path / "painted.jpg", "JPEG")
    for plan in run_dry_run(cfg).unit_plans:
        unit = plan.unit
        pack_sets.set_for(cfg.config_path, unit_id=unit.unit_id, name="Hero", source_name=unit.sources[0].name)
    folder = cfg.stl_out_path / "_UNSORTED" / "Hero"
    _run_cut_while_copying(cfg, monkeypatch, "painted.jpg")
    assert [f.name[:len(".omnichest-moving-")] for f in folder.iterdir() if f.is_file()] == [".omnichest-moving-"]

    result = tidy(cfg)

    assert result.taken_back == ["painted.jpg"] and sorted(result.kept) == ["Arms", "Body"]
    assert [f for f in folder.iterdir() if f.is_file()] == []
    assert sorted(f.name for f in folder.rglob("*.stl")) == ["Arms.stl", "Body.stl"]
    assert (cfg.stl_dl_path / "painted.jpg").exists()


@pytest.mark.parametrize("cut_at", ["record_accepted_unit", "_delete_source"])
def test_the_tidy_up_takes_back_the_pack_the_run_made_and_not_the_one_of_its_downloads_name(
    tmp_path, monkeypatch, cut_at
):
    """A second Wyvern.zip, filed as *Tank* and cut off before its row and
    after it. The tidy-up must not take *Wyvern* for this download's pack,
    call it moved, and leave *Tank* half-made."""
    from omnichest3d.planning import name_overrides

    cfg = _config(tmp_path)
    pack_id, plan = _a_later_download_of_the_same_name(cfg, {"tank.stl": b"tank"})
    name_overrides.set_name(
        cfg.config_path, unit_id=plan.unit.unit_id, name="Tank", source_name="Wyvern.zip"
    )
    _run_cut_at(cfg, monkeypatch, cut_at)
    assert (cfg.stl_out_path / "_UNSORTED" / "Tank" / "tank.stl").exists()
    assert _would_take(cfg) == ([] if cut_at == "record_accepted_unit" else ["Tank"])
    wyvern = {"_UNSORTED/Wyvern": (pack_id, ["arm.stl", "body.stl"], ["painted"])}

    result = tidy(cfg)

    assert result.taken_back == ["Wyvern"] and result.left == [] and result.moved == []
    assert not (cfg.stl_out_path / "_UNSORTED" / "Tank").exists()
    assert _rows(cfg) == wyvern

    run_batch(cfg)

    rows = _rows(cfg)
    assert rows.pop("_UNSORTED/Tank")[1:] == (["tank.stl"], [])
    assert rows == wyvern
    assert not (cfg.stl_dl_path / "Wyvern.zip").exists()


@pytest.mark.parametrize("deleted", [False, True])
def test_a_pack_set_cut_off_while_it_is_built_is_finished_and_the_tidy_up_says_so(tmp_path, monkeypatch, deleted):
    """Its downloads are deleted by then, so no later run could build it;
    and where it cannot be finished, the Run tab says that too."""
    from omnichest3d.execution import library_moves, merge
    from omnichest3d.planning import pack_sets
    from omnichest3d.planning.dryrun import run_dry_run
    from omnichest3d.webui.resume import settle_moves

    cfg = _config(tmp_path)
    for part in ("Body", "Arms"):
        _make_zip(cfg.stl_dl_path / f"{part}.zip", {f"{part}.stl": part.encode()})
    for plan in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(
            cfg.config_path, unit_id=plan.unit.unit_id, name="Hero", source_name=plan.unit.sources[0].name
        )
    real, moved = library_moves.move, []

    def move(source, target, config_path):
        if target.parent.name == "Hero":
            moved.append(source)
            if len(moved) == 2:
                raise _PowerCut()
        real(source, target, config_path)

    with monkeypatch.context() as patched:
        patched.setattr(merge.library_moves, "move", move)
        with pytest.raises(_PowerCut):
            run_batch(cfg)
    if deleted:
        shutil.rmtree(moved[1])

    settle_moves(cfg)
    lines = tidy(cfg).lines()

    library = cfg.stl_out_path / "_UNSORTED"
    assert "The 2 packs it finished stay in the library." in lines
    if deleted:
        assert lines[-1].startswith(
            "The pack set “Hero” was being built when the run was cut off, and could not be finished: "
        )
        assert lines[-1].endswith(" Its 2 packs are separate. Merge packs puts them together.")
        assert [f.name for f in library.iterdir()] == [moved[0].name]
    else:
        assert lines[-1] == (
            "The pack set “Hero” was being built when the run was cut off, and is finished, from 2 packs."
        )
        assert [f.name for f in library.iterdir()] == ["Hero"]
        (row,) = _rows(cfg).values()
        assert row[1] == ["Arms/Arms.stl", "Body/Body.stl"]


# --- what is cut off, and who tidies it up ---


def test_a_run_a_power_cut_stops_is_cut_off_and_taken_back(tmp_path, monkeypatch):
    import omnichest3d.execution.runner as runner_mod

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "first.zip", {"model.stl": b"x"})
    _make_zip(cfg.stl_dl_path / "second.zip", {"model.stl": b"y"})
    real = runner_mod._delete_source

    def cut(journal, unit_id, display_name, raw_path, stl_dl_root):
        if display_name == "second":
            raise _PowerCut()
        return real(journal, unit_id, display_name, raw_path, stl_dl_root)

    monkeypatch.setattr(runner_mod, "_delete_source", cut)
    with pytest.raises(_PowerCut):
        run_batch(cfg)
    meta = read_run_meta(cfg.config_path, read_current_run_pointer(cfg.config_path))
    assert meta.status == "in_progress" and meta.pid == os.getpid()
    assert cut_off(meta)

    result = tidy(cfg)

    assert result.kept == ["first"] and result.taken_back == ["second"]
    assert (cfg.stl_out_path / "_UNSORTED" / "first" / "model.stl").exists()
    assert not (cfg.stl_out_path / "_UNSORTED" / "second").exists()
    assert (cfg.stl_dl_path / "second.zip").exists()
    assert read_run_meta(cfg.config_path, meta.run_id).status == "completed"


def _cut_between_two_deletions(tmp_path, monkeypatch):
    """*Beta* filed from an archive and the picture beside it, and the
    power gone once the archive was deleted."""
    import omnichest3d.execution.runner as runner_mod

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Beta.zip", {"model.stl": b"x"})
    (cfg.stl_dl_path / "Beta.jpg").write_bytes(b"a picture")
    real = runner_mod._delete_source

    def cut(journal, unit_id, display_name, raw_path, stl_dl_root):
        if raw_path.suffix == ".jpg":
            raise _PowerCut()
        return real(journal, unit_id, display_name, raw_path, stl_dl_root)

    with monkeypatch.context() as patched:
        patched.setattr(runner_mod, "_delete_source", cut)
        with pytest.raises(_PowerCut):
            run_batch(cfg)
    assert [f.name for f in cfg.stl_dl_path.iterdir()] == ["Beta.jpg"]
    return cfg


def test_the_rest_of_a_download_cut_off_between_two_deletions_goes(tmp_path, monkeypatch):
    """The other volumes of a set that lost its first stayed for good,
    which every Prepare called incomplete."""
    cfg = _cut_between_two_deletions(tmp_path, monkeypatch)

    result = tidy(cfg)

    assert result.kept == ["Beta"] and result.rest_deleted == [("Beta", 1)]
    assert result.lines()[-2:] == [
        "What was left in the download folder of a download it was deleting is deleted:",
        "  - Beta: 1 file",
    ]
    assert list(cfg.stl_dl_path.iterdir()) == []
    assert len(list((cfg.stl_out_path / "_UNSORTED" / "Beta").iterdir())) == 2
    assert tidy(cfg) is None


@pytest.mark.parametrize("since", ["another file has its name", "its pack is gone", "it cannot be deleted"])
def test_the_rest_of_a_download_stays_where_it_may_not_go(tmp_path, monkeypatch, since):
    cfg = _cut_between_two_deletions(tmp_path, monkeypatch)
    picture = cfg.stl_dl_path / "Beta.jpg"
    if since == "another file has its name":
        picture.write_bytes(b"a newer download")
    elif since == "its pack is gone":
        shutil.rmtree(cfg.stl_out_path / "_UNSORTED" / "Beta")
    else:
        from omnichest3d import deletions

        def refuse(target):
            return deletions.Removal(problems=[(".", "the share refused it")])

        monkeypatch.setattr(deletions, "remove_file", refuse)

    result = tidy(cfg)

    assert result.kept == ["Beta"] and result.rest_deleted == [] and picture.exists()
    assert [name for name, _why in result.rest_stays] == (["Beta"] if since == "it cannot be deleted" else [])
    # Nothing the run waits for: the next one may start.
    assert tidy(cfg) is None


def test_a_run_another_process_makes_is_not_cut_off(tmp_path):
    other = another_omnichest3d()
    try:
        meta = RunMeta(run_id="r1", status="in_progress", started_at="2026-12-09T09:12:00+00:00", pid=other.pid)
        assert not cut_off(meta)
    finally:
        other.kill()
        other.wait()
    # Gone, its number is no run's.
    assert cut_off(meta)
    # A run written before the process was recorded, and one this process
    # left unfinished, are cut off too.
    assert cut_off(RunMeta(run_id="r2", status="in_progress", started_at=meta.started_at))
    assert cut_off(RunMeta(run_id="r3", status="in_progress", started_at=meta.started_at, pid=os.getpid()))
    assert not cut_off(RunMeta(run_id="r4", status="completed", started_at=meta.started_at))


def test_a_run_this_process_is_making_is_not_cut_off(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    seen = []

    class _Looks:
        def __getattr__(self, name):
            def look(*args):
                meta = read_run_meta(cfg.config_path, read_current_run_pointer(cfg.config_path))
                if name == "unit_started" and meta is not None:
                    seen.append((meta.status, cut_off(meta)))

            return look

    run_batch(cfg, on_progress=_Looks())

    assert seen == [("in_progress", False)]


def test_run_tidies_up_a_cut_off_run_first_and_files_the_download_once(
    tmp_path, monkeypatch, interrupt_before_source_deletion, caplog
):
    """A run started over half-made packs could give one pack two
    folders: `pack` and `pack (2)`."""
    import omnichest3d.execution.runner as runner_mod

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    real = runner_mod._delete_source
    interrupt_before_source_deletion("pack")
    first = run_batch(cfg)
    _cut_off(cfg)
    monkeypatch.setattr(runner_mod, "_delete_source", real)

    with caplog.at_level(logging.INFO, logger="omnichest3d.execution.runner"):
        second = run_batch(cfg)

    assert read_run_meta(cfg.config_path, first.run_id).status == "completed"
    assert second.summary.extracted_count == 1
    assert sorted(p.name for p in (cfg.stl_out_path / "_UNSORTED").iterdir()) == ["pack"]
    assert not (cfg.stl_dl_path / "pack.zip").exists()
    assert "is tidied up." in caplog.text


def test_run_refuses_while_the_cut_off_run_cannot_all_be_tidied_up(
    tmp_path, monkeypatch, interrupt_before_source_deletion
):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"a.stl": b"x", "sub/stuck.stl": b"x"})
    interrupt_before_source_deletion("pack")
    first = run_batch(cfg)
    _cut_off(cfg)
    lifted = _refusing(monkeypatch, unlink_named="stuck.stl")

    with pytest.raises(PendingRunError) as refused:
        run_batch(cfg)

    said = str(refused.value)
    assert "is not tidied up yet: 1 download could not be taken back" in said
    assert "press Run…, which tries again first" in said
    assert "  - pack: " in said and "sub/stuck.stl: permission denied" in said
    assert read_current_run_pointer(cfg.config_path) == first.run_id  # no run started

    lifted.set()
    assert run_batch(cfg).summary.extracted_count == 1
    assert read_run_meta(cfg.config_path, first.run_id).status == "completed"


def test_run_waits_for_a_run_another_process_is_making(tmp_path):
    cfg = _config(tmp_path)
    other = another_omnichest3d()
    try:
        write_run_meta(
            cfg.config_path,
            RunMeta(run_id="r1", status="in_progress", started_at="2026-12-09T09:12:00+00:00", pid=other.pid),
        )
        write_current_run_pointer(cfg.config_path, "r1")
        with pytest.raises(PendingRunError, match="Another run is in progress: wait for it to finish."):
            run_batch(cfg)
        assert tidy(cfg) is None
    finally:
        other.kill()
        other.wait()



# --- a pack the run had filed and not yet read ---


def _read_into_the_index(cfg) -> dict[str, list[str] | None]:
    """The files the index holds of each pack, by its folder, or None for a
    pack not read into it yet."""
    conn = library_db.connect(cfg.config_path)
    try:
        return {
            Path(pack["stl_out_path"]).relative_to(cfg.stl_out_path).as_posix(): (
                sorted(row[0] for row in conn.execute(
                    "SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack["id"],)
                ))
                if pack["files_indexed_at"] is not None
                else None
            )
            for pack in library_db.list_packs(conn)
        }
    finally:
        conn.close()


def test_the_tidy_up_reads_a_pack_cut_off_after_its_download_was_deleted(tmp_path, monkeypatch):
    """The pack stays, since its download is gone. It is read too: unread,
    Prepare and Run would stay off in a library no page had added, and
    elsewhere a download holding its files would pass for new."""
    from omnichest3d.execution.library_import import intake_refusal

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": b"body", "arm.stl": b"arm"})
    _run_cut_at(cfg, monkeypatch, "_index_accepted_pack")
    assert list(cfg.stl_dl_path.iterdir()) == []
    assert _read_into_the_index(cfg) == {"_UNSORTED/Wyvern": None}

    result = tidy(cfg)

    assert result.kept == ["Wyvern"] and result.taken_back == [] and result.left == []
    assert _read_into_the_index(cfg) == {"_UNSORTED/Wyvern": ["arm.stl", "body.stl"]}
    conn = library_db.connect(cfg.config_path)
    try:
        assert intake_refusal(conn, cfg) is None
    finally:
        conn.close()


def test_the_tidy_up_reads_the_files_a_cut_off_download_added_to_a_pack(tmp_path, monkeypatch):
    """The pack has the files and its download is gone, but its rows were
    from before. What was unpacked beside the libraries goes too: the pack
    holds all of it."""
    from omnichest3d.planning import overlap_choices

    cfg = _config(tmp_path)
    pack_id, plan = _a_later_download_of_the_same_name(
        cfg, {"body.stl": b"body", "arm.stl": b"arm", "wing.stl": b"wing"}
    )
    held = plan.content_verdict.pack
    overlap_choices.set_choice(
        cfg.config_path, unit_id=plan.unit.unit_id, choice=overlap_choices.ADD,
        pack_id=held.pack_id, pack_name=held.name, source_name="Wyvern.zip",
    )
    real = shutil.rmtree

    def cut(path, *args, **kwargs):
        if Path(path).name == "Wyvern" and cfg.stl_tmp_path in Path(path).parents:
            raise _PowerCut()
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(shutil, "rmtree", cut)
        with pytest.raises(_PowerCut):
            run_batch(cfg)
    assert list(cfg.stl_dl_path.iterdir()) == []
    assert _rows(cfg) == {"_UNSORTED/Wyvern": (pack_id, ["arm.stl", "body.stl"], ["painted"])}

    result = tidy(cfg)

    assert result.kept == ["Wyvern"] and result.taken_back == [] and result.left == []
    everything = ["arm.stl", "body.stl", "wing.stl"]
    assert sorted(f.name for f in (cfg.stl_out_path / "_UNSORTED" / "Wyvern").iterdir()) == everything
    assert _rows(cfg) == {"_UNSORTED/Wyvern": (pack_id, everything, ["painted"])}
    assert _read_into_the_index(cfg) == {"_UNSORTED/Wyvern": everything}
    assert list(cfg.stl_tmp_path.iterdir()) == []


def test_a_filed_pack_that_cannot_be_read_does_not_hold_the_tidy_up(tmp_path, monkeypatch, caplog):
    import omnichest3d.execution.cut_off_run as cut_off_run_mod

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": b"body"})
    _run_cut_at(cfg, monkeypatch, "_index_accepted_pack")

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "the share hiccuped")

    monkeypatch.setattr(cut_off_run_mod, "refresh_pack", broken)
    result = tidy(cfg)

    assert result.kept == ["Wyvern"] and result.left == []
    assert read_run_meta(cfg.config_path, result.run_id).status == "completed"
    assert "could not read" in caplog.text and "Wyvern" in caplog.text


def test_the_tidy_up_reads_no_pack_the_run_had_finished(tmp_path, monkeypatch):
    """Only the one in hand when the run stopped: the others were read as
    they were filed, and reading a pack takes its time on a share."""
    import omnichest3d.execution.cut_off_run as cut_off_run_mod
    import omnichest3d.execution.runner as runner_mod

    cfg = _config(tmp_path)
    for name in ("first", "second", "third"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {"model.stl": name.encode()})
    real = runner_mod._index_accepted_pack

    def cut(conn, pack_id, pack_dir, display_name, scan):
        if display_name == "third":
            raise _PowerCut()
        return real(conn, pack_id, pack_dir, display_name, scan)

    with monkeypatch.context() as patched:
        patched.setattr(runner_mod, "_index_accepted_pack", cut)
        with pytest.raises(_PowerCut):
            run_batch(cfg)
    read = []
    refresh = cut_off_run_mod.refresh_pack
    monkeypatch.setattr(
        cut_off_run_mod, "refresh_pack", lambda conn, pack_id, folder, db: read.append(folder.name) or
        refresh(conn, pack_id, folder, db),
    )

    assert tidy(cfg).kept == ["first", "second", "third"]
    assert read == ["third"]
    assert None not in _read_into_the_index(cfg).values()
