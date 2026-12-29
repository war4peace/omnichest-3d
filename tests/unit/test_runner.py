import errno
import io
import logging
import os
import sqlite3
import threading
import zipfile
from pathlib import Path
from collections import namedtuple

import numpy as np
import pytest
from PIL import Image
from stl import mesh as stl_mesh

from tests.unit.mac_files import finder_state, fork
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.discovery.models import unit_id_of_name
from omnichest3d.execution.journal import read_journal
from omnichest3d.execution.run_state import (
    RunMeta,
    now_iso,
    read_current_run_pointer,
    read_run_meta,
    write_current_run_pointer,
    write_run_meta,
)
from omnichest3d.execution import content_index as content_index_mod
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui.downloads import iter_pack_files
from omnichest3d.execution.signatures import manifest_hash
from omnichest3d.planning import cover_choices
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning import name_overrides
from omnichest3d.planning import pack_sets
from omnichest3d.planning import pack_tags
from omnichest3d.planning import prepared_list
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, RealUnitOutcome
from omnichest3d.report.render import pack_set_state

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


def _cube_stl_bytes() -> bytes:
    vertices = np.array(
        [[-1, -1, -1], [1, -1, -1], [1, 1, -1], [-1, 1, -1], [-1, -1, 1], [1, -1, 1], [1, 1, 1], [-1, 1, 1]]
    )
    faces = np.array(
        [
            [0, 3, 1], [1, 3, 2], [4, 5, 7], [5, 6, 7], [0, 1, 5], [0, 5, 4],
            [2, 3, 7], [2, 7, 6], [1, 2, 6], [1, 6, 5], [0, 4, 7], [0, 7, 3],
        ]
    )
    mesh = stl_mesh.Mesh(np.zeros(faces.shape[0], dtype=stl_mesh.Mesh.dtype))
    for i, f in enumerate(faces):
        for j in range(3):
            mesh.vectors[i][j] = vertices[f[j]]
    buf = io.BytesIO()
    mesh.save("cube", fh=buf)
    return buf.getvalue()


def _make_zip(path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _unextractable_zip(path) -> None:
    """A zip that LISTS cleanly and cannot be extracted.

    `b"garbage"` in a file called `bad.zip` is no stand-in for
    "extraction fails": the pre-check asks an archive for its own end
    marker before planning it, and seven bytes of garbage is - quite
    correctly - a file that has not finished arriving. Such a unit is
    parked before the run, so it never reaches the failure path these
    tests exist to cover.

    So the fixture models the real thing instead: one stored member whose
    bytes have been corrupted in place, leaving the central directory
    intact. It lists as a complete archive, `unzip` exits 2 on its CRC,
    and with its only model gone the partial-extraction path refuses too
    - which is EXTRACTION_FAILURE, the outcome under test.
    """
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("model.stl", b"solid x\n" + b"y" * 4000 + b"\nendsolid x\n")
    data = bytearray(raw.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
        info = zf.infolist()[0]
    start = info.header_offset + 30 + len(info.filename) + len(info.extra)
    for i in range(start + 100, start + 200):
        data[i] ^= 0xFF
    Path(path).write_bytes(bytes(data))


def _snapshot(dir_path):
    return sorted(str(p.relative_to(dir_path)) for p in dir_path.rglob("*"))


def test_success_path_journal_and_destination_correct(tmp_path):
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": b"solid"})

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    assert report.summary.failed_count == 0
    # Filler-char normalization (naming rule 2) turns "couch_clamp" into
    # "couch clamp" for the destination folder name. Final content lives
    # in stl_out under the manual-only-categorization holding folder, not
    # stl_tmp (which is just staging).
    assert (cfg.stl_out_path / "_UNSORTED" / "couch clamp" / "model.stl").read_bytes() == b"solid"
    assert not (cfg.stl_tmp_path / "couch clamp").exists()

    pointer = read_current_run_pointer(cfg.config_path)
    assert pointer == report.run_id
    meta = read_run_meta(cfg.config_path, report.run_id)
    assert meta.status == "completed"
    assert meta.units[0].outcome == "accepted"
    assert meta.units[0].destination_path == str(cfg.stl_out_path / "_UNSORTED" / "couch clamp")
    assert isinstance(meta.units[0].marketing_strings_db_version, int)

    entries = read_journal(cfg.config_path, report.run_id)
    ops = [e["op"] for e in entries]
    assert "mkdir" in ops
    assert "extract" in ops
    assert "move" in ops

    assert not archive.exists()  # source deleted - permanent as soon as it's processed


def test_failure_path_routes_to_extraction_failure_and_cleans_up(tmp_path):
    cfg = _config(tmp_path)
    _unextractable_zip(cfg.stl_dl_path / "corrupt.zip")
    before_dl = _snapshot(cfg.stl_dl_path)

    report = run_batch(cfg)

    assert report.summary.failed_count == 1
    assert report.summary.extracted_count == 0
    assert not (cfg.stl_tmp_path / "corrupt").exists()  # cleaned up, not left half-extracted

    meta = read_run_meta(cfg.config_path, report.run_id)
    assert meta.units[0].outcome == "failed"
    assert meta.units[0].error_detail

    entries = read_journal(cfg.config_path, report.run_id)
    assert any(e["op"] == "cleanup" for e in entries)

    assert _snapshot(cfg.stl_dl_path) == before_dl  # stl_dl untouched even on failure


def test_nested_archive_extracted_into_named_subfolder(tmp_path):
    # Real corner case (architecture.md "Archive intake"): an archive
    # containing archives, e.g. SV3D - Yola Sculpture.rar's 4 inner .zip
    # variants. run_batch must recursively extract the inner archive too,
    # not leave it sitting compressed inside the final pack. Modeled
    # directly on a real stl_dl pack (Spike Bull Dog Peaky Blinders.zip):
    # a nested archive sitting alongside a sibling file, both wrapped in
    # a redundant single-child folder chain the existing top-level
    # compaction still needs to collapse.
    cfg = _config(tmp_path)
    inner_buf_path = tmp_path / "_inner.zip"
    _make_zip(inner_buf_path, {"model.stl": b"variant-content"})
    outer = cfg.stl_dl_path / "Sculpture Pack.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.write(inner_buf_path, "Wrapper/Inner/Non Supported.zip")
        zf.writestr("Wrapper/Inner/cover.png", b"sibling-file")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    assert report.summary.failed_count == 0
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Sculpture Pack"
    assert (pack_dir / "Non Supported" / "model.stl").read_bytes() == b"variant-content"
    assert (pack_dir / "cover.png").read_bytes() == b"sibling-file"
    assert not (pack_dir / "Non Supported.zip").exists()
    assert not (pack_dir / "Wrapper").exists()  # redundant wrapper chain still collapsed


def test_solo_nested_archive_with_no_siblings_still_gets_flattened(tmp_path):
    # Real case (Derek Dalen--001.zip in stl_dl): an archive whose ENTIRE
    # content is a single nested archive and nothing else. The existing
    # top-level compaction is deliberately name-blind (any dir with
    # exactly one child and no files collapses, regardless of what that
    # child is named - architecture.md naming rule 4) - a nested-archive
    # subfolder is not special-cased against that when it's the pack's
    # only content, same as any other lone wrapper folder. The
    # named-subfolder guarantee is about not merging sibling variants
    # together, not about preserving a name that has no siblings to be
    # confused with.
    cfg = _config(tmp_path)
    inner_buf_path = tmp_path / "_inner.zip"
    _make_zip(inner_buf_path, {"model.stl": b"lone-content"})
    outer = cfg.stl_dl_path / "Solo Pack.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.write(inner_buf_path, "Variant Name.zip")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Solo Pack"
    assert (pack_dir / "model.stl").read_bytes() == b"lone-content"
    assert not (pack_dir / "Variant Name").exists()


def test_dashdash_false_split_never_reaches_execution(tmp_path):
    # Real bug (Derek Dalen in stl_dl): two independently-complete zips
    # that happen to match the --NNN naming convention. The
    # classification-time fix (discovery/volume_sets.py)
    # means this never even reaches the DASH_DASH_NNN concat/extract
    # path - it's just two ordinary SINGLE_ARCHIVE units, both fully
    # and correctly extracted, no content silently dropped.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Pack--001.zip", {"model_a.stl": b"a" * 100})
    _make_zip(cfg.stl_dl_path / "Pack--002.zip", {"model_b.stl": b"b" * 100})

    report = run_batch(cfg)

    assert report.summary.extracted_count == 2
    assert report.summary.failed_count == 0
    # Filler-char normalization (naming rule 2) turns "--" into " ".
    assert (cfg.stl_out_path / "_UNSORTED" / "Pack 001" / "model_a.stl").read_bytes() == b"a" * 100
    assert (cfg.stl_out_path / "_UNSORTED" / "Pack 002" / "model_b.stl").read_bytes() == b"b" * 100


def test_extracted_unit_records_source_and_dest_hash(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    report = run_batch(cfg)

    meta = read_run_meta(cfg.config_path, report.run_id)
    unit = meta.units[0]
    assert unit.outcome == "accepted"
    assert unit.source_hash
    assert unit.dest_manifest_hash
    assert unit.dest_manifest_hash == manifest_hash(cfg.stl_out_path / "_UNSORTED" / "couch clamp")


def test_failed_and_skipped_units_have_no_hash(tmp_path):
    cfg = _config(tmp_path)
    _unextractable_zip(cfg.stl_dl_path / "corrupt.zip")
    (cfg.stl_dl_path / "orphan.pdf").write_bytes(b"not a model")

    report = run_batch(cfg)

    meta = read_run_meta(cfg.config_path, report.run_id)
    by_name = {u.display_name: u for u in meta.units}
    assert by_name["corrupt"].outcome == "failed"
    assert by_name["corrupt"].source_hash is None
    assert by_name["corrupt"].dest_manifest_hash is None
    assert "orphan.pdf" not in by_name  # left in stl_dl, untouched


def test_no_double_hashing_within_one_run_when_db_already_exists(tmp_path, monkeypatch):
    # Pre-check (planning/dryrun.py, via run_batch's own internal call)
    # computes source_hash once and threads it forward on IntakeUnitPlan;
    # runner.py must reuse that value rather than reading the same
    # archive a second time. A db must already exist for pre-check to
    # even attempt the hash - an empty one is enough.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    from omnichest3d import library_db

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    conn.close()

    import omnichest3d.execution.runner as runner_mod
    import omnichest3d.planning.library_match as library_match_mod

    real_hash_source = runner_mod.hash_source
    calls = []

    def counting_hash_source(unit):
        calls.append(unit)
        return real_hash_source(unit)

    monkeypatch.setattr(runner_mod, "hash_source", counting_hash_source)
    monkeypatch.setattr(library_match_mod, "hash_source", counting_hash_source)

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    assert len(calls) == 1  # hashed once (during pre-check), never again


def test_mixed_batch_does_not_crash_on_one_failure(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "good.zip", {"model.stl": b"ok"})
    _unextractable_zip(cfg.stl_dl_path / "bad.zip")

    report = run_batch(cfg)

    assert report.summary.total_units == 2
    assert report.summary.extracted_count == 1
    assert report.summary.failed_count == 1


def test_completed_run_does_not_block_a_second_run(tmp_path):
    # Real bug found and fixed: a normally-completed run used to leave
    # status="completed_awaiting_decision" forever whenever source
    # deletion was disabled - that status is retired now (see
    # run_state.py's own correction), so a second run must proceed
    # normally instead of raising PendingRunError.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    run_batch(cfg)  # pack.zip is deleted (permanent - source deletion is unconditional)

    _make_zip(cfg.stl_dl_path / "pack2.zip", {"model.stl": b"y"})
    report = run_batch(cfg)  # must not raise

    assert report.summary.extracted_count == 1  # pack2 - the only thing left to process


def test_a_run_that_fails_before_touching_anything_does_not_block_the_next(tmp_path, monkeypatch):
    """The run is marked in progress before the verify phase, and
    anything that raised there - a locked database, an NFS error in the
    scan - left it in progress, so every later Run was refused until
    someone pressed Undo on a run that had done nothing."""
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Good Pack.zip"
    _make_zip(archive, {"model.stl": _cube_stl_bytes()})

    def broken(*args, **kwargs):
        raise OSError(116, "Stale file handle")

    real_dry_run = runner_mod.run_dry_run
    monkeypatch.setattr(runner_mod, "run_dry_run", broken)
    with pytest.raises(OSError):
        run_batch(cfg)

    pointer = read_current_run_pointer(cfg.config_path)
    meta = read_run_meta(cfg.config_path, pointer)
    assert meta.status == "completed"
    assert meta.completed_at is not None
    assert meta.units == []
    assert archive.exists()

    monkeypatch.setattr(runner_mod, "run_dry_run", real_dry_run)
    report = run_batch(cfg)
    assert [r.outcome for r in report.results] == [RealUnitOutcome.EXTRACTED]


def test_a_run_a_restart_cut_off_is_tidied_up_before_the_next_starts(tmp_path):
    """A crashed or cut-off run (status never reached "completed") is
    tidied up first, and the new run goes on.
    tests/unit/test_cut_off_run.py has what is taken back, and the run
    refused while something cannot be."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": _cube_stl_bytes()})
    write_run_meta(cfg.config_path, RunMeta(run_id="run-crashed", status="in_progress", started_at=now_iso()))
    write_current_run_pointer(cfg.config_path, "run-crashed")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    crashed = read_run_meta(cfg.config_path, "run-crashed")
    assert crashed.status == "completed" and crashed.tidied_at is not None


def test_second_run_deletes_a_re_downloaded_duplicate_of_already_recorded_content(tmp_path):
    # The actual incremental-rerun goal, end to end: since source
    # deletion is unconditional, a unit's own archive is gone from
    # stl_dl the moment it's successfully processed - what this actually
    # protects against is a genuine RE-DOWNLOAD (same content, filename
    # doesn't have to match) landing in stl_dl later. It must be
    # recognized as ALREADY_IN_LIBRARY and not re-extracted - and the
    # run deletes it, once every file of it is proven to be in the pack
    # by SHA-256.
    #
    # The SAME BYTES, which is what a re-download is. Building a second
    # zip here instead would make a different archive whenever the first
    # run crosses a two-second boundary (zipfile stamps each entry with
    # the time, at that resolution) - a flake under a loaded parallel
    # run. Content repackaged into a new archive is the content
    # verdict's job, not this match's.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"x"})
    download = (cfg.stl_dl_path / "pack.zip").read_bytes()
    run_batch(cfg)
    assert not (cfg.stl_dl_path / "pack.zip").exists()  # deleted - permanent

    (cfg.stl_dl_path / "pack (redownloaded).zip").write_bytes(download)  # same download, new name
    report2 = run_batch(cfg)

    assert report2.summary.extracted_count == 0
    assert report2.summary.already_in_library_count == 1
    assert report2.summary.skipped_count == 0
    result = report2.results[0]
    assert result.outcome is RealUnitOutcome.SKIPPED
    assert result.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    assert result.source_deleted
    assert not (cfg.stl_dl_path / "pack (redownloaded).zip").exists()
    assert len(list((cfg.stl_out_path / "_UNSORTED").iterdir())) == 1  # nothing new was made


def test_late_stl_out_collision_skips_without_deleting_stl_tmp_content(tmp_path, monkeypatch):
    # A collision that already exists before `run` even starts is caught
    # earlier, by dry-run's own check (see test_dryrun.py) — the unit
    # never reaches execution at all. To exercise runner.py's own late
    # re-check (belt-and-suspenders for a race between dry-run and this
    # specific unit's categorization step), the collision is injected
    # *during* execution, right after compaction succeeds (the last of
    # the steps arrivals.shape takes).
    import omnichest3d.execution.arrivals as arrivals_mod

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    real_compact = arrivals_mod.compact_destination

    def compact_then_simulate_concurrent_write(dest_dir):
        steps = real_compact(dest_dir)
        (cfg.stl_out_path / "_UNSORTED" / "couch clamp").mkdir(parents=True)
        return steps

    monkeypatch.setattr(arrivals_mod, "compact_destination", compact_then_simulate_concurrent_write)

    report = run_batch(cfg)

    assert report.summary.extracted_count == 0
    assert report.summary.skipped_count == 1
    result = report.results[0]
    assert result.outcome is RealUnitOutcome.SKIPPED
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in result.needs_attention_reasons

    # The good, fully extracted+compacted stl_tmp content must NOT be
    # deleted just because the move was blocked. It stays in the run's
    # folder, which stays with it, and the result says where.
    left = report.stl_tmp_root / "couch clamp"
    assert (left / "model.stl").read_bytes() == b"solid"
    assert str(left) in result.error_detail

    meta = read_run_meta(cfg.config_path, report.run_id)
    assert meta.units[0].outcome == "skipped"


def test_an_orphan_is_skipped_and_never_touches_stl_tmp(tmp_path):
    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "orphan.pdf").write_bytes(b"not a model")

    report = run_batch(cfg)

    assert report.summary.skipped_count == 1
    assert report.summary.extracted_count == 0
    assert list(cfg.stl_tmp_path.iterdir()) == []


def test_extracted_unit_has_real_original_extracted_size_and_elapsed_time(tmp_path):
    cfg = _config(tmp_path)
    payload = b"solid " * 1000
    archive = cfg.stl_dl_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": payload})
    original_archive_size = archive.stat().st_size

    report = run_batch(cfg)

    r = report.results[0]
    assert r.outcome is RealUnitOutcome.EXTRACTED
    assert r.original_size_bytes == original_archive_size
    assert r.extracted_size_bytes == len(payload)
    assert r.elapsed_seconds >= 0


class _RecordingRunProgress:
    def __init__(self):
        self.calls: list[tuple] = []

    def scan_started(self):
        self.calls.append(("scan_started",))

    def scan_finished(self, total_units):
        self.calls.append(("scan_finished", total_units))

    def verify_unit_started(self, index, total, name):
        self.calls.append(("verify_unit_started", index, total, name))

    def verify_unit_finished(self, index, total, name, elapsed_seconds):
        self.calls.append(("verify_unit_finished", index, total, name))

    def unit_started(self, index, total, name, original_size_bytes):
        self.calls.append(("unit_started", index, total, name, original_size_bytes))

    def unit_finished(
        self, index, total, name, original_size_bytes, extracted_size_bytes, elapsed_seconds, needs_attention_reasons
    ):
        self.calls.append(
            ("unit_finished", index, total, name, original_size_bytes, extracted_size_bytes, needs_attention_reasons)
        )


def test_on_progress_reports_scan_and_each_unit_with_real_sizes(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    (cfg.stl_dl_path / "orphan.pdf").write_bytes(b"not a model")

    progress = _RecordingRunProgress()
    run_batch(cfg, on_progress=progress)

    assert progress.calls[0] == ("scan_started",)
    # The internal re-verify pass (always redoes the full pre-check scan
    # fresh) reports its own real per-unit progress before the outer
    # scan_finished - the fix for a real reported gap: watching one
    # static "Re-verifying plan..." line with no ticking for however
    # long that scan takes at real library scale was indistinguishable
    # from hung.
    verify_started = [c for c in progress.calls if c[0] == "verify_unit_started"]
    verify_finished = [c for c in progress.calls if c[0] == "verify_unit_finished"]
    assert len(verify_started) == 2
    assert len(verify_finished) == 2

    assert ("scan_finished", 2) in progress.calls
    # The re-verify pass fully completes (all its events) before the
    # outer scan_finished, which itself precedes any real processing.
    scan_finished_index = progress.calls.index(("scan_finished", 2))
    assert all(
        c[0] in ("scan_started", "verify_unit_started", "verify_unit_finished")
        for c in progress.calls[:scan_finished_index]
    )

    started = [c for c in progress.calls if c[0] == "unit_started"]
    finished = [c for c in progress.calls if c[0] == "unit_finished"]
    assert len(started) == 2
    assert len(finished) == 2
    # Every unit_started carries a real, non-negative original size.
    for _, _index, total, _name, original_size in started:
        assert total == 2
        assert original_size >= 0
    # The pack's finish event carries a real extracted size; the orphan,
    # left in stl_dl, none, and its reason.
    by_name = {c[3]: c for c in finished}
    assert by_name["couch_clamp"][5] > 0
    assert by_name["orphan.pdf"][5] == 0
    assert by_name["orphan.pdf"][6] == [NeedsAttentionReason.UNRECOGNIZED_FORMAT]


def test_on_progress_defaults_to_none_and_changes_nothing(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    # No on_progress passed - must behave identically to before this
    # feature existed (the CLI doesn't pass one at all).
    report = run_batch(cfg)
    assert report.summary.extracted_count == 1


# --- retired execution/accept.py's responsibilities, now folded in here ---


def test_run_records_and_deletes_source_on_success(tmp_path):
    cfg = _config(tmp_path)
    good = cfg.stl_dl_path / "good.zip"
    _make_zip(good, {"model.stl": _cube_stl_bytes()})
    bad = cfg.stl_dl_path / "bad.zip"
    _unextractable_zip(bad)

    report = run_batch(cfg)

    assert not good.exists()  # extracted -> deleted immediately
    assert bad.exists()  # failed -> left alone for retry

    meta = read_run_meta(cfg.config_path, report.run_id)
    by_name = {u.display_name: u for u in meta.units}
    assert by_name["good"].outcome == "accepted"
    assert by_name["bad"].outcome == "failed"
    assert meta.status == "completed"

    conn = library_db.connect(cfg.config_path)
    try:
        packs = library_db.list_packs(conn)
        assert {p["display_name"] for p in packs} == {"good"}
        good_pack = packs[0]
        assert good_pack["marketing_strings_db_version"] is not None
        models = library_db.list_models(conn, good_pack["id"])
        assert len(models) == 1
    finally:
        conn.close()


def test_a_run_leaves_a_file_it_can_t_use_in_stl_dl(tmp_path):
    """An Unrecognized item stays where it is, with Delete… on its row."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "good.zip", {"model.stl": _cube_stl_bytes()})
    orphan = cfg.stl_dl_path / "random_notes.pdf"
    orphan.write_bytes(b"not a model")

    report = run_batch(cfg)

    assert orphan.read_bytes() == b"not a model"
    assert list(cfg.stl_out_path.rglob("_orphaned_*")) == []
    meta = read_run_meta(cfg.config_path, report.run_id)
    assert [u.display_name for u in meta.units] == ["good"]
    assert meta.units[0].outcome == "accepted"
    skipped = next(r for r in report.results if r.unit.display_name == "random_notes.pdf")
    assert skipped.outcome is RealUnitOutcome.SKIPPED
    assert skipped.needs_attention_reasons == [NeedsAttentionReason.UNRECOGNIZED_FORMAT]


def test_unique_destination_disambiguates_a_same_named_file(tmp_path):
    from omnichest3d.execution.pictures_beside import unique_destination

    d = tmp_path / "dest"
    d.mkdir()
    (d / "notes.pdf").write_bytes(b"first")

    first_pick = unique_destination(d, "other.pdf")
    assert first_pick == d / "other.pdf"

    second_pick = unique_destination(d, "notes.pdf")
    assert second_pick == d / "notes (2).pdf"

    (d / "notes (2).pdf").write_bytes(b"second")
    third_pick = unique_destination(d, "notes.pdf")
    assert third_pick == d / "notes (3).pdf"


def _journaled(cfg, run_id: str, op: str) -> list[Path]:
    return [Path(e["destination"]) for e in read_journal(cfg.config_path, run_id) if e["op"] == op]


def test_a_run_extracts_into_a_folder_of_its_own_and_removes_it_at_its_end(tmp_path):
    """`stl_tmp/omnichest-<run id>`, written down in the run's meta, holds each
    pack while it is made, and goes at the run's end."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    report = run_batch(cfg)

    folder = cfg.stl_tmp_path / f"omnichest-{report.run_id}"
    assert report.results[0].outcome is RealUnitOutcome.EXTRACTED
    assert report.stl_tmp_root == folder
    assert read_run_meta(cfg.config_path, report.run_id).work_folder == str(folder)
    assert _journaled(cfg, report.run_id, "mkdir") == [folder / "couch clamp"]
    assert list(cfg.stl_tmp_path.iterdir()) == []


def _split_zip(folder: Path, name: str, files: dict[str, bytes]) -> None:
    """One zip cut in two, `name--001.zip` and `name--002.zip`: the run
    joins them in its `_scratch` before unpacking."""
    whole = folder.parent / f"{name}.whole.zip"
    _make_zip(whole, files)
    raw = whole.read_bytes()
    (folder / f"{name}--001.zip").write_bytes(raw[: len(raw) // 2])
    (folder / f"{name}--002.zip").write_bytes(raw[len(raw) // 2 :])
    whole.unlink()


def test_a_run_leaves_what_other_programs_keep_in_stl_tmp_alone(tmp_path):
    """stl_tmp can be a share other programs use too. A run must not
    remove, at its end, a folder there that holds no file, whoever made it,
    nor a folder of a pack's name made after Prepare; nor write over a file
    in `_scratch` of a joined archive's name."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _split_zip(cfg.stl_dl_path, "Pack", {"part.stl": b"joined"})
    theirs = cfg.stl_tmp_path
    (theirs / "otherapp" / "incomplete").mkdir(parents=True)
    (theirs / "couch clamp").mkdir()
    (theirs / "couch clamp" / "their_file.bin").write_bytes(b"theirs")
    (theirs / "_scratch").mkdir()
    (theirs / "_scratch" / "Pack.zip").write_bytes(b"theirs too")

    report = run_batch(cfg)

    assert [r.outcome for r in report.results] == [RealUnitOutcome.EXTRACTED] * 2
    assert (cfg.stl_out_path / "_UNSORTED" / "Pack" / "part.stl").read_bytes() == b"joined"
    assert (theirs / "otherapp" / "incomplete").is_dir()
    assert (theirs / "couch clamp" / "their_file.bin").read_bytes() == b"theirs"
    assert (theirs / "_scratch" / "Pack.zip").read_bytes() == b"theirs too"
    assert sorted(child.name for child in theirs.iterdir()) == ["_scratch", "couch clamp", "otherapp"]


def test_a_folder_another_unit_of_the_run_holds_skips_the_unit_and_stays(tmp_path, monkeypatch, caplog):
    """Two downloads of one folder name in one run, the first left in the
    run's folder: the second is skipped, nothing of it extracted, and the
    first's folder kept, files and all. Its `mkdir` failing used to fail
    it, and the failure removed the folder it had not made. The run's
    folder stays, and the log says what is in it."""
    from omnichest3d.execution import runner

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    real = runner._prepare_the_tree

    def another_unit_was_here_first(run, up, dest_dir, *args, **kwargs):
        dest_dir.mkdir()
        (dest_dir / "the_first_ones.stl").write_bytes(b"first")
        return real(run, up, dest_dir, *args, **kwargs)

    monkeypatch.setattr(runner, "_prepare_the_tree", another_unit_was_here_first)
    caplog.set_level(logging.INFO)

    report = run_batch(cfg)

    (result,) = report.results
    assert result.outcome is RealUnitOutcome.SKIPPED
    assert result.needs_attention_reasons == [NeedsAttentionReason.DESTINATION_COLLISION_STL_TMP]
    assert (report.stl_tmp_root / "couch clamp" / "the_first_ones.stl").read_bytes() == b"first"
    assert (cfg.stl_dl_path / "couch_clamp.zip").exists()
    assert _journaled(cfg, report.run_id, "mkdir") == []
    assert f"kept the run's folder {report.stl_tmp_root}, which still holds couch clamp" in caplog.text


def test_a_unit_that_fails_before_making_its_folder_removes_none(tmp_path, monkeypatch):
    """A failed unit's handler removes its folder only if the unit made
    it: one of its name in the run's folder belongs to another unit."""
    from omnichest3d.execution import runner

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    def fails_first(run, up, dest_dir, *args, **kwargs):
        dest_dir.mkdir()
        (dest_dir / "the_first_ones.stl").write_bytes(b"first")
        raise RuntimeError("failed before its folder was made")

    monkeypatch.setattr(runner, "_prepare_the_tree", fails_first)

    report = run_batch(cfg)

    assert report.results[0].outcome is RealUnitOutcome.FAILED
    assert (report.stl_tmp_root / "couch clamp" / "the_first_ones.stl").read_bytes() == b"first"


def test_a_run_whose_folder_name_is_taken_does_not_start(tmp_path, monkeypatch):
    """The name is made new by a `mkdir` that fails if it is taken. Only
    something made to clash can take it, and then the run touches nothing,
    and leaves the folder as it is."""
    from omnichest3d.execution import runner

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    monkeypatch.setattr(runner, "_new_run_id", lambda: "run-20261221T000000Z-0000abcd")
    taken = cfg.stl_tmp_path / "omnichest-run-20261221T000000Z-0000abcd"
    taken.mkdir()
    (taken / "theirs.bin").write_bytes(b"theirs")

    with pytest.raises(RuntimeError, match="already holds a folder called omnichest-run-20261221T000000Z-0000abcd"):
        run_batch(cfg)

    meta = read_run_meta(cfg.config_path, "run-20261221T000000Z-0000abcd")
    assert meta.status == "completed" and meta.work_folder is None
    assert (taken / "theirs.bin").read_bytes() == b"theirs"
    assert (cfg.stl_dl_path / "couch_clamp.zip").exists()
    assert list((cfg.stl_out_path).iterdir()) == []


def test_a_run_folder_that_will_not_clear_does_not_fail_the_run(tmp_path, monkeypatch):
    """A clean-up never fails the run it follows: a run's folder may
    hold another account's leftover, on a share two installs use."""
    from omnichest3d.execution import runner

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    def fails(folder, recorded):
        raise RuntimeError("a clean-up that fails")

    monkeypatch.setattr(runner.scratch_folders, "clear", fails)

    report = run_batch(cfg)

    assert [result.outcome for result in report.results] == [runner.RealUnitOutcome.EXTRACTED]
    pointer = runner.read_current_run_pointer(cfg.config_path)
    assert runner.read_run_meta(cfg.config_path, pointer).status == "completed"


def test_run_never_renders_thumbnails(tmp_path, monkeypatch):
    # Run's own completion must be independent of rendering cost -
    # confirmed by proving it never even calls the renderer.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "good.zip", {"model.stl": _cube_stl_bytes()})

    import omnichest3d.execution.thumbnailing as thumbnailing_mod

    def _boom(*args, **kwargs):
        raise AssertionError("run must never render a thumbnail")

    monkeypatch.setattr(thumbnailing_mod, "_render_small_and_save_preview", _boom)

    run_batch(cfg)  # must not raise

    conn = library_db.connect(cfg.config_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_db_write_failure_leaves_the_unit_extracted_not_failed(tmp_path, monkeypatch):
    # A hiccup recording into library_db (or deleting the source) must
    # not misreport a unit whose extraction genuinely succeeded as
    # FAILED - it should just stay "extracted": safe, undoable, and
    # retriable on the next run, rather than becoming permanent.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "good.zip", {"model.stl": _cube_stl_bytes()})

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(library_db, "record_accepted_unit", _boom)

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    assert report.summary.failed_count == 0
    assert (cfg.stl_out_path / "_UNSORTED" / "good" / "model.stl").exists()
    assert (cfg.stl_dl_path / "good.zip").exists()  # not deleted - the db write never succeeded

    meta = read_run_meta(cfg.config_path, report.run_id)
    assert meta.units[0].outcome == "extracted"
    assert meta.status == "completed"

    # "extracted but not recorded" used to be visible only in server.log
    # - the run report showed it in "Extracted items" beside genuinely
    # accepted ones. The reason is carried now, on both the durable
    # record and the report.
    assert "simulated db failure" in meta.units[0].error_detail
    assert "simulated db failure" in report.results[0].error_detail


def test_a_re_download_onto_a_path_a_row_still_holds_is_refused_not_misfiled(tmp_path):
    """End to end, in the shape that actually reaches the check. A
    re-downloaded `pack.zip` has other bytes, and so another source_hash,
    than the one the first pack was made from, and the already-in-library
    pre-check matches on source_hash alone. Re-file the first pack inside
    stl_out (the hand-reorganize reconcile exists to absorb) and, until a
    reading carries its row, its old path is free on the share and claimed
    by that row: the destination-collision check has nothing left to catch
    either.

    INSERT OR IGNORE would file the new content's models under the OLD
    pack's row and return that row's id as though nothing were wrong, and
    the runner would delete the new archive on the strength of it.
    """
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "pack.zip"
    _make_zip(archive, {"first.stl": _cube_stl_bytes()})
    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        (pack,) = library_db.list_packs(conn)
        first_pack_id = pack["id"]
        original = Path(pack["stl_out_path"])
    finally:
        conn.close()

    # The user re-files it by hand, and no reading has carried the row yet,
    # so its path stays claimed.
    moved = cfg.stl_out_path / "Terrain" / original.name
    moved.parent.mkdir(parents=True)
    original.rename(moved)

    _make_zip(archive, {"second.stl": _cube_stl_bytes()})
    report = run_batch(cfg)

    assert archive.exists()  # the whole point: a db conflict must not cost the source

    conn = library_db.connect(cfg.config_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1
        assert [m["relative_path"] for m in library_db.list_models(conn, first_pack_id)] == ["first.stl"]
    finally:
        conn.close()

    (result,) = report.results
    assert result.outcome is RealUnitOutcome.EXTRACTED
    assert "PackConflictError" in result.error_detail


def test_a_second_download_of_the_same_name_becomes_a_pack_of_its_own(tmp_path):
    """Two downloads of one name are two downloads. The run must not
    put the second one's folder in the library and then refuse its row,
    since `packs.unit_id` is UNIQUE and a unit_id is the sha1 of a
    download's file names."""
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Wyvern.zip"
    _make_zip(archive, {"wyvern.stl": b"wyvern"})
    run_batch(cfg)
    _make_zip(archive, {"tank.stl": b"tank"})
    (plan,) = run_dry_run(cfg).unit_plans
    name_overrides.set_name(cfg.config_path, unit_id=plan.unit.unit_id, name="Tank", source_name="Wyvern.zip")

    report = run_batch(cfg)

    (result,) = report.results
    assert result.outcome is RealUnitOutcome.EXTRACTED and not result.error_detail
    assert not archive.exists()
    conn = library_db.connect(cfg.config_path)
    try:
        assert {
            pack["display_name"]: [m["relative_path"] for m in library_db.list_models(conn, pack["id"])]
            for pack in library_db.list_packs(conn)
        } == {"Wyvern": ["wyvern.stl"], "Tank": ["tank.stl"]}
    finally:
        conn.close()


# Source deletion is the point of no return, and the journal is the only
# durable record of it having happened (meta.json is written after the fact).
# execution/cut_off_run.py reads these entries to know a unit's stl_out content
# is the only remaining copy.
def test_source_deletion_is_journaled(tmp_path):
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "pack.zip"
    _make_zip(archive, {"model.stl": b"x"})

    report = run_batch(cfg)

    deletes = [e for e in read_journal(cfg.config_path, report.run_id) if e["op"] == "delete"]
    assert [e["source"] for e in deletes] == [str(archive)]
    assert deletes[0]["destination"] is None
    assert not archive.exists()


def test_every_source_of_a_multi_source_unit_is_journaled(tmp_path):
    # A loose file group is one unit with several stl_dl sources (a real
    # shape: a model file alongside its listing image). Each one deleted
    # needs its own entry, or a partially-deleted unit could look
    # revertible.
    cfg = _config(tmp_path)
    model = cfg.stl_dl_path / "widget.stl"
    image = cfg.stl_dl_path / "widget.jpg"
    model.write_bytes(_cube_stl_bytes())
    image.write_bytes(b"jpeg-ish")

    report = run_batch(cfg)

    deletes = [e for e in read_journal(cfg.config_path, report.run_id) if e["op"] == "delete"]
    assert {e["source"] for e in deletes} == {str(model), str(image)}
    assert not model.exists() and not image.exists()


def test_the_delete_entry_is_written_before_the_source_is_removed(tmp_path, monkeypatch):
    # The ordering is the whole fix. Journaling AFTER the removal would
    # leave exactly the crash window this closes: source gone, stl_out
    # holding the only copy, and nothing durable saying so.
    from omnichest3d.execution.journal import JournalWriter

    existed_when_journaled: dict[str, bool] = {}
    real_append = JournalWriter.append

    def spy(self, unit_id, display_name, op, source, destination, detail=None):
        if op == "delete":
            existed_when_journaled[str(source)] = Path(str(source)).exists()
        return real_append(self, unit_id, display_name, op, source, destination, detail)

    monkeypatch.setattr(JournalWriter, "append", spy)

    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "pack.zip"
    _make_zip(archive, {"model.stl": b"x"})

    run_batch(cfg)

    assert existed_when_journaled == {str(archive): True}
    assert not archive.exists()


def test_a_failed_unit_journals_no_deletion(tmp_path):
    cfg = _config(tmp_path)
    _unextractable_zip(cfg.stl_dl_path / "corrupt.zip")

    report = run_batch(cfg)

    assert report.summary.failed_count == 1
    assert not any(e["op"] == "delete" for e in read_journal(cfg.config_path, report.run_id))
    assert (cfg.stl_dl_path / "corrupt.zip").exists()


def test_a_timeout_reports_a_timeout_not_a_corrupt_archive(tmp_path, monkeypatch):
    # Before this, a timeout and a genuinely broken archive both
    # surfaced as EXTRACTION_FAILURE - whose report text tells the user
    # to go look at the file. For a timeout that is the wrong
    # instruction: the archive is fine, the run just needs more time.
    # Asserted on the serialized values, because that string is what
    # reaches the report and the run metadata.
    import subprocess

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Big Pack.zip", {"model.stl": _cube_stl_bytes()})

    def always_times_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", always_times_out)

    report = run_batch(cfg)

    assert report.summary.failed_count == 1
    reasons = [r.value for r in report.results[0].needs_attention_reasons]
    assert reasons == ["extraction_timeout"]


def test_a_timeout_leaves_no_half_extracted_tree_behind(tmp_path, monkeypatch):
    # The path where a partial tree hurts most: the units that can time
    # out are the biggest ones. Cleanup already happens for any failure;
    # this pins it for the timeout branch specifically.
    import subprocess

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Big Pack.zip", {"model.stl": _cube_stl_bytes()})
    before_dl = _snapshot(cfg.stl_dl_path)

    def times_out_after_writing_something(cmd, **kwargs):
        dest = Path(cmd[cmd.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "half-written.stl").write_bytes(b"partial")
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", times_out_after_writing_something)

    report = run_batch(cfg)

    assert report.summary.failed_count == 1
    assert not (cfg.stl_tmp_path / "Big Pack").exists()
    assert list(cfg.stl_out_path.rglob("*")) == []
    assert _snapshot(cfg.stl_dl_path) == before_dl


def test_a_large_unit_earns_a_bigger_extraction_budget_than_a_small_one(tmp_path, monkeypatch):
    # The budget handed to the subprocess must come from the unit's own
    # estimated extracted size, not from the flat constant. The estimate
    # used is SpaceEstimate.estimated_extracted_bytes, which already
    # includes the free-space safety margin - for a TIME budget that
    # extra margin is simply more headroom, which is the safe direction.
    # Here: 1 MB compressed x 11,550 expansion x the 1.15 margin
    # = 13.28 GB of expected output, earning 1,328 s at 10 MB/s.
    import subprocess

    from omnichest3d.planning import freespace as fs

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Huge Pack.zip", {"model.stl": _cube_stl_bytes()})

    monkeypatch.setattr(fs, "estimate_extracted_size", lambda *a, **k: (1_000_000, 11_550.0, True))

    seen = []
    real_run = subprocess.run

    def record_timeout(cmd, **kwargs):
        seen.append(kwargs["timeout"])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", record_timeout)

    run_batch(cfg)

    assert seen and max(seen) == 1328


def test_macos_metadata_never_reaches_stl_out(tmp_path):
    # A Finder-made zip: the real content, plus the __MACOSX shadow tree
    # mirroring it, plus the .DS_Store that sits in the REAL tree and so
    # survives any sweep that only knows about __MACOSX.
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Mogster.zip"
    _make_zip(
        archive,
        {
            "Spare Parts/Rear Light.stl": b"real model",
            "Spare Parts/.DS_Store": finder_state(12),
            "__MACOSX/Spare Parts/._Rear Light.stl": fork(4),
        },
    )

    report = run_batch(cfg)

    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Mogster"
    assert report.summary.extracted_count == 1
    assert (pack_dir / "Rear Light.stl").read_bytes() == b"real model"
    assert not (pack_dir / "__MACOSX").exists()
    assert not (pack_dir / ".DS_Store").exists()
    assert not any(p.name.startswith("._") for p in pack_dir.rglob("*"))

    entries = read_journal(cfg.config_path, report.run_id)
    cleanups = [e for e in entries if e["op"] == "cleanup" and "macOS metadata" in (e.get("detail") or "")]
    assert len(cleanups) == 1
    # One entry for the whole sweep, not one per file: the .DS_Store and
    # the fork, plus __MACOSX and its "Spare Parts" child.
    assert cleanups[0]["detail"] == "macOS metadata removed: 2 files, 2 directories, 16 bytes"


# --- symlinks an archive carries in ---

_SYMLINK_ATTR = 0xA1ED0000  # S_IFLNK | 0o755, in the high 16 bits: what `zip -y` writes


def _zip_with_links(path, files: dict[str, bytes], links: dict[str, str]) -> None:
    """A zip holding `files` and, for each of `links`, a symlink entry
    whose data is its target - the form `unzip` recreates as a link."""
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        for name, target in links.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3  # Unix, or unzip ignores the mode bits
            info.external_attr = _SYMLINK_ATTR
            zf.writestr(info, target)


def _cross_share(monkeypatch):
    """stl_tmp and stl_out are two NFS shares in production, so the move
    into the library is a COPY there - the path that dereferenced links.
    The same patch test_categorize.py uses, narrowed to that one move."""
    real_rename = Path.rename

    def rename(self, target):
        if "stl_tmp" in str(self) and "stl_out" in str(target):
            raise OSError(18, "simulated EXDEV: cross-device link")
        return real_rename(self, target)

    monkeypatch.setattr("pathlib.Path.rename", rename)


def _secret(tmp_path) -> Path:
    secret_dir = tmp_path / "host_secret"
    secret_dir.mkdir()
    (secret_dir / "users.db").write_bytes(b"SECRET bcrypt-hashes-here")
    return secret_dir


def _library_holds(stl_out: Path, needle: bytes) -> list[str]:
    return sorted(
        str(p.relative_to(stl_out)) for p in stl_out.rglob("*") if p.is_file() and needle in p.read_bytes()
    )


def test_no_symlink_an_archive_carries_in_reaches_the_library(tmp_path, monkeypatch):
    """A link to a file and a link to a directory, both outside every
    share. The cross-share copy must not turn each into real content
    holding the secret's bytes, nor scan_pack record leak.stl as a model
    any viewer can download."""
    cfg = _config(tmp_path)
    secret_dir = _secret(tmp_path)
    _zip_with_links(
        cfg.stl_dl_path / "EvilPack.zip",
        {"EvilPack/model.stl": _cube_stl_bytes()},
        {
            "EvilPack/leak.stl": str(secret_dir / "users.db"),  # absolute, as 7z writes them
            "EvilPack/extras": str(secret_dir),  # a directory
            "EvilPack/relative.stl": "../../../../host_secret/users.db",
            "EvilPack/dangling.stl": "nowhere.stl",  # made copytree raise, failing the unit
        },
    )
    _cross_share(monkeypatch)

    report = run_batch(cfg)

    assert [r.outcome for r in report.results] == [RealUnitOutcome.EXTRACTED]
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "EvilPack"
    assert sorted(p.name for p in pack_dir.iterdir()) == ["model.stl"]
    assert _library_holds(cfg.stl_out_path, b"SECRET") == []
    assert not [p for p in cfg.stl_out_path.rglob("*") if p.is_symlink()]
    conn = library_db.connect(cfg.config_path)
    assert [r["relative_path"] for r in conn.execute("SELECT relative_path FROM models")] == ["model.stl"]
    conn.close()
    assert (secret_dir / "users.db").read_bytes() == b"SECRET bcrypt-hashes-here"
    entries = read_journal(cfg.config_path, report.run_id)
    assert [e["detail"] for e in entries if e["op"] == "cleanup" and "symbolic" in (e.get("detail") or "")] == [
        "4 symbolic link(s) removed"
    ]


def test_a_link_to_the_library_itself_does_not_copy_the_library_into_the_pack(tmp_path, monkeypatch):
    """exp1b: `lib -> stl_out` made the staging copy recurse into itself,
    because the `.partial` staging folder sits inside the link's target."""
    cfg = _config(tmp_path)
    existing = cfg.stl_out_path / "_UNSORTED" / "Older Pack"
    existing.mkdir(parents=True)
    (existing / "kept.stl").write_bytes(b"an older pack")
    _zip_with_links(
        cfg.stl_dl_path / "LoopPack.zip",
        {"LoopPack/model.stl": _cube_stl_bytes()},
        {"LoopPack/lib": str(cfg.stl_out_path)},
    )
    _cross_share(monkeypatch)

    report = run_batch(cfg)

    assert [r.outcome for r in report.results] == [RealUnitOutcome.EXTRACTED]
    assert sorted(p.name for p in (cfg.stl_out_path / "_UNSORTED" / "LoopPack").iterdir()) == ["model.stl"]
    assert (existing / "kept.stl").read_bytes() == b"an older pack"


def test_an_inner_archives_symlinks_are_removed_too(tmp_path, monkeypatch):
    """An inner archive opens after the runner's own sweep has run, so
    extract_nested_archives sweeps each one it opens."""
    cfg = _config(tmp_path)
    secret_dir = _secret(tmp_path)
    inner = tmp_path / "inner.zip"
    _zip_with_links(inner, {"part.stl": _cube_stl_bytes()}, {"leak.stl": str(secret_dir / "users.db")})
    _make_zip(
        cfg.stl_dl_path / "Outer.zip",
        {"Outer/model.stl": _cube_stl_bytes(), "Outer/Variant.zip": inner.read_bytes()},
    )
    _cross_share(monkeypatch)

    report = run_batch(cfg)

    assert [r.outcome for r in report.results] == [RealUnitOutcome.EXTRACTED]
    assert _library_holds(cfg.stl_out_path, b"SECRET") == []
    assert not [p for p in cfg.stl_out_path.rglob("*") if p.is_symlink()]
    conn = library_db.connect(cfg.config_path)
    assert sorted(r["relative_path"] for r in conn.execute("SELECT relative_path FROM models")) == [
        "Variant/part.stl",
        "model.stl",
    ]
    conn.close()


def test_stripping_the_shadow_tree_unblocks_compaction(tmp_path):
    # Observed on the real library, pack 113: the pack's top level held
    # "January 2023 - The Badger's Den/" AND "__MACOSX/" - two subdirs,
    # so compaction.py's single-child rule never fired and the redundant
    # wrapper survived into stl_out. With the shadow tree gone first,
    # the wrapper collapses the way it does for every other pack.
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Badgers Den.zip"
    _make_zip(
        archive,
        {
            "Badgers Den/model.stl": b"real model",
            "__MACOSX/Badgers Den/._model.stl": fork(4),
        },
    )

    run_batch(cfg)

    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Badgers Den"
    assert (pack_dir / "model.stl").read_bytes() == b"real model"
    assert not (pack_dir / "Badgers Den").exists()


def test_an_appledouble_fork_of_an_archive_does_not_fail_the_unit(tmp_path):
    # nested_archives picks archives by suffix, and "._Inner.zip" has
    # one - so a 300-byte resource fork got handed to the zip extractor,
    # which fails, which fails the WHOLE unit. Latent in the real
    # library (neither live __MACOSX tree happens to hold a ._*.zip),
    # so this is the test that keeps it that way.
    cfg = _config(tmp_path)
    inner_buf_path = tmp_path / "_inner.zip"
    _make_zip(inner_buf_path, {"model.stl": b"variant-content"})
    archive = cfg.stl_dl_path / "Forked Pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(inner_buf_path, "Inner.zip")
        zf.writestr("__MACOSX/._Inner.zip", b"\x00\x05\x16\x07not an archive")

    report = run_batch(cfg)

    assert report.summary.failed_count == 0
    assert report.summary.extracted_count == 1
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Forked Pack"
    assert (pack_dir / "model.stl").read_bytes() == b"variant-content"


def test_an_accepted_unit_walks_its_tree_exactly_once(tmp_path, monkeypatch):
    """Asserted as the claim it actually makes.

    Each accepted unit used to walk its destination four times - the
    size, the manifest hash, and twice inside record_accepted_unit (resin
    detection, then the model rows). Counted on a real 653-file pack in
    stl_out that was 4,383 stat/lstat syscalls against 917 for one walk,
    and every one is an NFS round trip.
    """
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "first.zip", {"a.stl": b"x", "b.stl": b"yy"})
    _make_zip(cfg.stl_dl_path / "second.zip", {"c.stl": b"zzz"})

    walked = []
    real_scan_pack = runner_mod.scan_pack

    def counting_scan(pack_dir, *args, **kwargs):
        walked.append(Path(pack_dir).name)
        return real_scan_pack(pack_dir, *args, **kwargs)

    # And the content index's binding too, which the accept path now
    # also feeds: it must be handed the walk, not make a second one -
    # and counting only the runner's name would miss exactly that.
    monkeypatch.setattr(runner_mod, "scan_pack", counting_scan)
    monkeypatch.setattr(content_index_mod, "scan_pack", counting_scan)

    report = run_batch(cfg)

    assert report.summary.extracted_count == 2
    assert sorted(walked) == ["first", "second"]


def test_a_run_indexes_the_content_of_every_pack_it_accepts(tmp_path):
    """A pack a run makes is indexed by that run, so the next download of
    the same content is recognised without an import."""
    import hashlib
    import zlib

    cfg = _config(tmp_path)
    entries = {"a.stl": b"solid a" * 40, "nested/b.stl": b"solid b" * 70, "readme.txt": b"hi"}
    _make_zip(cfg.stl_dl_path / "pack.zip", entries)

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack = conn.execute("SELECT * FROM packs").fetchone()
        rows = {f.relative_path: f for f in library_db.pack_files(conn, pack["id"])}
    finally:
        conn.close()
    assert pack["files_indexed_at"] is not None
    assert set(rows) == set(entries)
    for path, data in entries.items():
        assert rows[path].sha256 == hashlib.sha256(data).digest()
        assert rows[path].crc32 == zlib.crc32(data)


def test_an_index_that_fails_never_fails_the_unit(tmp_path, monkeypatch):
    """The unit is already accepted and its source deleted when the index
    is written; a failure there leaves the pack for the next library-wide
    pass, and says so in the log."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"a.stl": b"x"})

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(content_index_mod, "index_pack", broken)
    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    assert not (cfg.stl_dl_path / "pack.zip").exists()
    conn = library_db.connect(cfg.config_path)
    try:
        pack = conn.execute("SELECT * FROM packs").fetchone()
    finally:
        conn.close()
    assert pack["files_indexed_at"] is None


def test_the_recorded_manifest_hash_still_describes_the_pack_on_disk(tmp_path):
    """The consolidation must not change the signature. reconcile compares
    what it computes against this stored value to detect drift, so a hash
    built from the scan has to equal one built by walking the tree."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"a.stl": b"x", "nested/b.stl": b"yy"})

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack = conn.execute("SELECT * FROM packs").fetchone()
    finally:
        conn.close()
    assert pack["dest_manifest_hash"] == manifest_hash(Path(pack["stl_out_path"]))


def test_resin_is_detected_through_the_shared_scan(tmp_path):
    """The signal here is a FOLDER name, which is the case a files-only
    refactor of the scan would silently lose - see pack_scan's entry_names.

    The sibling readme.txt is load-bearing: without it the pack is a
    single-child wrapper and compaction dissolves "Presupported/" before
    anything scans it, which is the very shape _detect_resin_signal's old
    docstring warned about."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "dragon.zip", {"Presupported/body.stl": b"x", "readme.txt": b"y"})

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        assert conn.execute("SELECT print_technology FROM packs").fetchone()[0] == "resin"
    finally:
        conn.close()


# --- sidecar cover images (architecture.md, "Pack covers") ---


def _jpeg_bytes(size=(60, 40), colour=(180, 40, 40)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, format="JPEG")
    return buf.getvalue()


# --- tags typed into the pre-check (planning/pack_tags.py) -----------


def _admins(cfg, *names):
    """Create admin accounts in order, so "the first active admin" has
    something to be first OF."""
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    ids = [library_db.add_user(conn, name, role="admin") for name in names]
    conn.commit()
    conn.close()
    return ids


def _tags_on_the_only_pack(cfg):
    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
        return [
            (row[0], row[1])
            for row in conn.execute(
                "SELECT t.name, pt.created_by FROM pack_tags pt "
                "JOIN tags t ON t.id = pt.tag_id WHERE pt.pack_id = ? ORDER BY t.name",
                (pack_id,),
            )
        ]
    finally:
        conn.close()


def test_tags_typed_into_the_precheck_land_on_the_pack(tmp_path):
    """The whole point of the column: a tag is the one thing about a pack
    that disk cannot re-derive, and the pre-check is where somebody is
    looking at the thing."""
    cfg = _config(tmp_path)
    _admins(cfg, "Ana")
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    unit_id = report.unit_plans[0].unit.unit_id
    for name in ("Gambrel", "Dragon"):
        pack_tags.add(cfg.config_path, unit_id=unit_id, name=name, source_name="Dragon.zip")

    result = run_batch(cfg)

    assert result.summary.extracted_count == 1
    assert [name for name, _by in _tags_on_the_only_pack(cfg)] == ["Dragon", "Gambrel"]


def test_a_terminal_run_records_the_first_active_admin_as_the_author(tmp_path):
    """A run from the terminal has no user, and is assigned to the
    admin. More than one is ordinary - the live database has two - so
    the lowest id breaks the tie, which is the account the library was
    created with.

    It matters that this is not NULL: `tags.viewer_may_rename` uses
    authorship, so an unowned tag is nobody's to fix.
    """
    cfg = _config(tmp_path)
    first, second = _admins(cfg, "Ana", "somebody later")
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    pack_tags.add(
        cfg.config_path, unit_id=report.unit_plans[0].unit.unit_id,
        name="Gambrel", source_name="Dragon.zip",
    )

    run_batch(cfg)

    assert _tags_on_the_only_pack(cfg) == [("Gambrel", first)]
    assert second != first


def test_a_webui_run_records_whoever_pressed_it(tmp_path):
    """A run started from the browser has a session, and that is a better
    answer than the fallback."""
    cfg = _config(tmp_path)
    _first, second = _admins(cfg, "Ana", "editor")
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    pack_tags.add(
        cfg.config_path, unit_id=report.unit_plans[0].unit.unit_id,
        name="Gambrel", source_name="Dragon.zip",
    )

    run_batch(cfg, acting_user_id=second)

    assert _tags_on_the_only_pack(cfg) == [("Gambrel", second)]


def test_the_tags_are_forgotten_once_their_archive_is_gone(tmp_path):
    """The same rule the hand-set name and the pack set follow: the entry
    named an archive in stl_dl, the run deleted it, and the tags are on
    the pack now."""
    cfg = _config(tmp_path)
    _admins(cfg, "Ana")
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    pack_tags.add(
        cfg.config_path, unit_id=report.unit_plans[0].unit.unit_id,
        name="Gambrel", source_name="Dragon.zip",
    )

    run_batch(cfg)

    assert pack_tags.load(cfg.config_path) == {}


def test_a_skipped_unit_keeps_the_tags_that_were_typed_for_it(tmp_path):
    """It is still sitting in stl_dl waiting for whatever blocked it, and
    the operator should not have to type them again."""
    cfg = _config(tmp_path)
    _admins(cfg, "Ana")
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    # A stl_out collision parks it: the destination is already taken.
    (cfg.stl_out_path / "_UNSORTED" / "Dragon").mkdir(parents=True)
    (cfg.stl_out_path / "_UNSORTED" / "Dragon" / "something.stl").write_bytes(b"solid")
    report = run_dry_run(cfg)
    unit_id = report.unit_plans[0].unit.unit_id
    pack_tags.add(cfg.config_path, unit_id=unit_id, name="Gambrel", source_name="Dragon.zip")

    result = run_batch(cfg)

    assert result.summary.extracted_count == 0
    assert pack_tags.load(cfg.config_path) == {unit_id: ["Gambrel"]}


def test_a_tag_that_will_not_write_does_not_fail_the_unit(tmp_path, monkeypatch):
    """The same guarantee everything else in that try/except has: a
    database hiccup must never turn a successfully extracted unit into a
    FAILED one, whose content is already correctly in stl_out."""
    cfg = _config(tmp_path)
    _admins(cfg, "Ana")
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    pack_tags.add(
        cfg.config_path, unit_id=report.unit_plans[0].unit.unit_id,
        name="Gambrel", source_name="Dragon.zip",
    )

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(library_db, "add_tag_to_packs", boom)

    result = run_batch(cfg)

    assert result.summary.extracted_count == 1
    assert (cfg.stl_out_path / "_UNSORTED" / "Dragon").is_dir()


# --- a category chosen in the pre-check (planning/pack_categories.py) ---


def test_a_chosen_category_is_where_the_run_files_the_pack(tmp_path):
    """The whole point: the pack is created in the folder the operator
    chose, and `packs.category` follows because it is read off the path
    - nothing had to carry the choice to the database."""
    from omnichest3d.planning import pack_categories

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    pack_categories.set_for(cfg.config_path, unit_id=unit_id, category="Fantasy", source_name="Dragon")

    result = run_batch(cfg)

    assert result.summary.extracted_count == 1
    assert (cfg.stl_out_path / "Fantasy" / "Dragon").is_dir()
    assert not (cfg.stl_out_path / "_UNSORTED" / "Dragon").exists()
    conn = library_db.connect(cfg.config_path)
    try:
        row = conn.execute("SELECT category FROM packs").fetchone()
    finally:
        conn.close()
    assert row[0] == "Fantasy"


def test_the_category_entry_is_forgotten_once_its_archive_is_gone(tmp_path):
    from omnichest3d.planning import pack_categories

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    pack_categories.set_for(cfg.config_path, unit_id=unit_id, category="Fantasy", source_name="Dragon")

    run_batch(cfg)

    assert pack_categories.load(cfg.config_path) == {}


def test_a_skipped_unit_keeps_its_category(tmp_path):
    """Still in stl_dl waiting for whatever blocked it - the operator
    should not have to choose again."""
    from omnichest3d.planning import pack_categories

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    pack_categories.set_for(cfg.config_path, unit_id=unit_id, category="Fantasy", source_name="Dragon")
    (cfg.stl_out_path / "Fantasy" / "Dragon").mkdir(parents=True)
    (cfg.stl_out_path / "Fantasy" / "Dragon" / "taken.stl").write_bytes(b"solid")

    result = run_batch(cfg)

    assert result.summary.extracted_count == 0
    assert pack_categories.load(cfg.config_path) == {unit_id: "Fantasy"}


def _png_bytes(size=(60, 40), colour=(40, 180, 40)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, format="PNG")
    return buf.getvalue()


def _only_pack_cover(cfg):
    """The one pack's cover row, for the tests that care which rule
    picked it."""
    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
        return library_db.get_pack_cover(conn, pack_id)
    finally:
        conn.close()


def _covers(cfg) -> dict[str, str | None]:
    conn = library_db.connect(cfg.config_path)
    try:
        return {
            row["display_name"]: (cover["relative_path"] if cover is not None else None)
            for row in conn.execute("SELECT id, display_name FROM packs")
            for cover in [library_db.get_pack_cover(conn, row["id"])]
        }
    finally:
        conn.close()


def test_a_run_does_not_give_its_pack_a_picture_other_packs_hold(tmp_path):
    """Two packs holding a vendor's logo lose it as their cover, and the
    next pack filed with it took it back, since only covers were asked
    about and no pack had it for one. It is left with no cover, as a
    reading leaves a pack whose pick is shared."""
    cfg = _config(tmp_path)
    logo = _png_bytes(colour=(10, 10, 10))
    for name in ("knight", "horse"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {f"{name}.stl": f"solid {name}".encode(), "logo.png": logo})
    run_batch(cfg)
    assert _covers(cfg) == {"knight": None, "horse": None}
    _make_zip(cfg.stl_dl_path / "rider.zip", {"rider.stl": b"solid rider", "logo.png": logo})

    run_batch(cfg)

    assert _covers(cfg) == {"knight": None, "horse": None, "rider": None}


def test_a_run_takes_a_picture_from_the_pack_that_has_it_for_a_cover(tmp_path):
    """The other way round: the one pack holding the logo has it for a
    cover, and loses it once a second pack is filed with it, as the
    deleting sweep took it."""
    cfg = _config(tmp_path)
    logo = _png_bytes(colour=(10, 10, 10))
    _make_zip(cfg.stl_dl_path / "knight.zip", {"knight.stl": b"solid knight", "logo.png": logo})
    run_batch(cfg)
    assert _covers(cfg) == {"knight": "logo.png"}
    _make_zip(cfg.stl_dl_path / "rider.zip", {"rider.stl": b"solid rider", "logo.png": logo})

    run_batch(cfg)

    assert _covers(cfg) == {"knight": None, "rider": None}


def test_a_sidecar_image_travels_into_the_pack_and_its_source_is_deleted(tmp_path):
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": b"solid"})
    sidecar = cfg.stl_dl_path / "couch_clamp.jpg"
    expected = _jpeg_bytes()
    sidecar.write_bytes(expected)

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    pack = cfg.stl_out_path / "_UNSORTED" / "couch clamp"
    # Named after the PACK, not after the file it came from. The two
    # used to normalise to the same thing so it did not matter; a name
    # typed in the pre-check is what proved that they need not (see
    # test_a_renamed_pack_still_gets_its_video_cover below).
    assert (pack / "couch clamp.jpg").read_bytes() == expected
    assert not (pack / "couch_clamp.jpg").exists()
    assert not sidecar.exists()
    assert not archive.exists()


def test_everything_a_run_puts_in_stl_out_is_left_0777_and_0666(tmp_path):
    """architecture.md, "Library permissions". The library is used from
    Windows over SMB by an account the "other" bits are the only ones
    certain to apply to. Reported: stl_lib held umask-022 folders and
    whatever modes the archives stored, and Windows refused both the
    files and a new folder. Every route in is covered here: the
    extracted tree (stored 0o555 / 0o600), the sidecar copied in from
    stl_dl and the category folder."""
    import os
    import stat

    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "couch_clamp.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        folder = zipfile.ZipInfo("Color/")
        folder.create_system = 3
        folder.external_attr = ((stat.S_IFDIR | 0o555) << 16) | 0x10
        zf.writestr(folder, b"")
        model = zipfile.ZipInfo("Color/model.stl")
        model.create_system = 3
        model.external_attr = (stat.S_IFREG | 0o600) << 16
        zf.writestr(model, _cube_stl_bytes())
        zf.writestr("readme.txt", b"hello")
    sidecar = cfg.stl_dl_path / "couch_clamp.jpg"
    sidecar.write_bytes(_jpeg_bytes())
    sidecar.chmod(0o600)

    report = run_batch(cfg)

    assert report.summary.failed_count == 0
    assert (cfg.stl_out_path / "_UNSORTED" / "couch clamp" / "couch clamp.jpg").is_file()
    entries = list(cfg.stl_out_path.rglob("*"))
    wrong = {
        str(e.relative_to(cfg.stl_out_path)): oct(stat.S_IMODE(os.lstat(e).st_mode))
        for e in entries
        if stat.S_IMODE(os.lstat(e).st_mode) != (0o777 if e.is_dir() else 0o666)
    }
    assert wrong == {}


def test_the_sidecar_is_copied_before_its_source_is_deleted(tmp_path):
    """Order, not just outcome. The journal entry for the copy is
    fsync'd before the delete, so an interrupt between the two can only
    ever leave a source that still exists - never an image with no copy
    anywhere."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid"})
    (cfg.stl_dl_path / "pack.jpg").write_bytes(_jpeg_bytes())

    report = run_batch(cfg)

    ops = [
        (e["op"], Path(e["source"]).name if e["source"] else None)
        for e in read_journal(cfg.config_path, report.run_id)
    ]
    copy_at = ops.index(("copy", "pack.jpg"))
    delete_at = ops.index(("delete", "pack.jpg"))
    assert copy_at < delete_at


def test_compaction_still_collapses_a_wrapper_when_the_unit_has_a_cover(tmp_path):
    """The trap that makes this a post-compaction copy.
    compact_destination stops the moment the destination root holds any
    file at all, so copying the image in first would leave every pack
    with a sidecar wearing the redundant wrapper folder."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"pack/model.stl": b"solid"})
    (cfg.stl_dl_path / "pack.jpg").write_bytes(_jpeg_bytes())

    run_batch(cfg)

    pack = cfg.stl_out_path / "_UNSORTED" / "pack"
    assert (pack / "model.stl").exists(), "the single-child wrapper was not collapsed"
    assert not (pack / "pack").exists()
    assert (pack / "pack.jpg").exists()


def test_a_run_records_the_cover_without_reconcile(tmp_path):
    """The gap this slice closes: cover detection used to live only in
    reconcile, so a freshly-run pack had no cover until someone pressed
    a button."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid"})
    (cfg.stl_dl_path / "pack.jpg").write_bytes(_jpeg_bytes())

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        cover = library_db.get_pack_cover(conn, pack_id)
        assert cover["relative_path"] == "pack.jpg"
        assert cover["source"] == "named"
        # Rendered too, not just detected: a finished run must not still
        # be showing a borrowed model thumbnail until someone presses
        # Cover Backfill.
        assert library_db.get_pack_cover_data(conn, cover["pack_id"]).startswith(b"\xff\xd8\xff")
        assert cover["generated_at"] is not None
    finally:
        conn.close()


def test_an_unrenderable_cover_does_not_fail_the_unit(tmp_path):
    """A cover that will not decode is a fact about the file. The unit
    extracted fine and must stay extracted."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid", "pack.jpg": b"not a jpeg at all"})

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        cover = library_db.get_pack_cover(conn, pack_id)
        assert cover["relative_path"] == "pack.jpg"
        assert library_db.get_pack_cover_data(conn, cover["pack_id"]) is None
    finally:
        conn.close()


def test_an_image_inside_the_archive_becomes_the_cover_too(tmp_path):
    """Nothing was downloaded beside this archive - the image was in it
    all along. Same rule, same moment, no sidecar involved."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid", "pack.jpg": _jpeg_bytes()})

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        cover = library_db.get_pack_cover(conn, pack_id)
        assert cover["relative_path"] == "pack.jpg"
        assert cover["source"] == "named"
    finally:
        conn.close()


def test_the_only_image_in_an_extracted_pack_becomes_the_cover(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid", "1.jpg": _jpeg_bytes()})

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        assert library_db.get_pack_cover(conn, pack_id)["source"] == "only_image"
    finally:
        conn.close()


def test_the_cover_copy_is_journaled_in_the_shape_a_tidy_up_can_take_back(tmp_path):
    """The tidy-up of a cut-off run needs no change for covers, and this
    is why: it collects `copy` ops and its removal step is type-aware,
    unlinking a file destination rather than rmtree-ing it. What it needs
    from here is a `copy` entry whose destination is a FILE - so that is
    what is asserted, rather than tidying up a run that finished, which
    it never does."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid"})
    (cfg.stl_dl_path / "pack.jpg").write_bytes(_jpeg_bytes())

    report = run_batch(cfg)

    copies = [
        e for e in read_journal(cfg.config_path, report.run_id)
        if e["op"] == "copy" and Path(e["source"]).name == "pack.jpg"
    ]
    assert len(copies) == 1
    destination = Path(copies[0]["destination"])
    assert destination.name == "pack.jpg"
    assert not destination.is_dir()


def test_both_sidecars_travel_into_the_pack_and_both_sources_are_deleted(
    tmp_path, make_video
):
    """The video is the cover, but the image goes too. The preference is
    a default that an admin can reverse in Settings later, and a
    preference is only reversible while the thing it falls back to is
    still on disk - carrying only the winner would make the setting
    undoable without re-downloading the pack."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Triceratops.zip", {"model.stl": b"solid"})
    image = cfg.stl_dl_path / "Triceratops.jpg"
    image.write_bytes(_jpeg_bytes())
    video = make_video(cfg.stl_dl_path / "Triceratops.mp4")
    video_bytes = video.read_bytes()

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    pack = cfg.stl_out_path / "_UNSORTED" / "Triceratops"
    assert (pack / "Triceratops.jpg").exists()
    assert (pack / "Triceratops.mp4").read_bytes() == video_bytes
    assert not image.exists()
    assert not video.exists()


def test_every_picture_beside_an_archive_travels_into_the_pack(tmp_path):
    """A unit used to hold one image, so the second one beside the same
    archive was classified as an ORPHAN - copied into the shared dated
    `_orphaned_<date>/` folder and deleted from stl_dl, with the filename
    stem as the only surviving link back to the pack it belonged to."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Windmill.zip", {"model.stl": b"solid"})
    (cfg.stl_dl_path / "Windmill.jpg").write_bytes(_jpeg_bytes())
    (cfg.stl_dl_path / "Windmill.png").write_bytes(_png_bytes())

    report = run_batch(cfg)

    pack = cfg.stl_out_path / "_UNSORTED" / "Windmill"
    assert report.summary.extracted_count == 1
    assert (pack / "Windmill.jpg").exists()
    assert (pack / "Windmill.png").exists()
    assert not list(cfg.stl_out_path.glob("_orphaned_*"))
    assert not list(cfg.stl_dl_path.iterdir())


def test_a_sidecar_that_lies_about_its_type_lands_under_its_real_name(tmp_path, make_video):
    """The reason the rename happens at intake rather than every reader
    learning to sniff.

    The real file from the live download folder is an MP4 called `.gif`.
    Copied in under that name it would be picked as an IMAGE cover by
    execution/covers.py, fail to render, and leave the pack with no
    picture at all. Renamed honest on the way in, every extension-driven
    rule downstream is right about it without opening it - including the
    one that decides whether a browser will play it.
    """
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Turbine.zip", {"model.stl": b"solid"})
    real_mp4 = make_video(cfg.stl_dl_path / "Turbine.mp4")
    lying = cfg.stl_dl_path / "Turbine.gif"
    real_mp4.rename(lying)

    report = run_batch(cfg)

    pack = cfg.stl_out_path / "_UNSORTED" / "Turbine"
    assert report.summary.extracted_count == 1
    assert (pack / "Turbine.mp4").exists(), sorted(p.name for p in pack.iterdir())
    assert not (pack / "Turbine.gif").exists()
    assert not lying.exists()

    # A video cover: the poster is what the card shows, and video_path
    # names the clip the hover panel plays.
    cover = _only_pack_cover(cfg)
    assert cover["video_path"] == "Turbine.mp4"
    assert cover["relative_path"] == "_img_/Turbine.poster.jpg"
    assert (pack / "_img_" / "Turbine.poster.jpg").exists()


def test_a_real_gif_beside_an_archive_is_still_an_image(tmp_path):
    """The other half: the sniff overrules a name only on positive
    evidence, so a genuine GIF keeps its extension, its image cover row
    and every bit of its old behaviour."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Banner.zip", {"model.stl": b"solid"})
    from PIL import Image

    Image.new("RGB", (40, 30), (200, 30, 30)).save(cfg.stl_dl_path / "Banner.gif")

    report = run_batch(cfg)

    pack = cfg.stl_out_path / "_UNSORTED" / "Banner"
    assert report.summary.extracted_count == 1
    assert (pack / "Banner.gif").exists()
    cover = _only_pack_cover(cfg)
    assert cover["relative_path"] == "Banner.gif"
    assert cover["video_path"] is None


def test_a_run_gives_a_video_pack_its_cover_and_its_poster(tmp_path, make_video):
    """End to end. A finished run should not still be showing a borrowed
    model thumbnail until somebody presses a second button."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Triceratops.zip", {"model.stl": b"solid"})
    make_video(cfg.stl_dl_path / "Triceratops.mp4")

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        cover = library_db.get_pack_cover(conn, pack_id)
        assert cover["source"] == "video"
        assert cover["video_path"] == "Triceratops.mp4"
        assert cover["relative_path"] == "_img_/Triceratops.poster.jpg"
        assert library_db.get_pack_cover_data(conn, cover["pack_id"]).startswith(b"\xff\xd8\xff")
    finally:
        conn.close()
    assert (cfg.stl_out_path / "_UNSORTED" / "Triceratops" / "_img_" / "Triceratops.poster.jpg").exists()


def test_a_video_sidecar_is_copied_before_its_source_is_deleted(tmp_path, make_video):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "pack.zip", {"model.stl": b"solid"})
    make_video(cfg.stl_dl_path / "pack.mp4")

    report = run_batch(cfg)

    ops = [
        (e["op"], Path(e["source"]).name if e["source"] else None)
        for e in read_journal(cfg.config_path, report.run_id)
    ]
    assert ops.index(("copy", "pack.mp4")) < ops.index(("delete", "pack.mp4"))


def test_a_renamed_pack_still_gets_its_video_cover(tmp_path, make_video):
    """Reported, after a real run: three packs renamed in the pre-check
    came out with their video sitting in them and no cover at all, while
    the ones that kept their automatic name were fine.

    covers.find_cover only accepts a root video that is NAMED after the
    pack - that test is what tells a download sidecar from a turntable,
    and it correctly rejects all 20 root videos in one library - so
    `Triceratops_f85c8126fe.mp4` in a pack somebody called "Magnetic
    Triceratops" matched nothing. The sidecar is named after the pack
    now, so the fact that it arrived with this archive is written down
    rather than re-derived from a filename later."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Triceratops_f85c8126fe.zip", {"model.stl": b"solid"})
    make_video(cfg.stl_dl_path / "Triceratops_f85c8126fe.mp4")
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(
        cfg.config_path, unit_id=unit_id, name="Magnetic Triceratops", source_name="Triceratops"
    )

    run_batch(cfg)

    pack = cfg.stl_out_path / "_UNSORTED" / "Magnetic Triceratops"
    assert (pack / "Magnetic Triceratops.mp4").exists()
    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        cover = library_db.get_pack_cover(conn, pack_id)
        assert cover is not None, "a renamed pack lost the cover it was downloaded with"
        assert cover["source"] == "video"
        assert cover["video_path"] == "Magnetic Triceratops.mp4"
    finally:
        conn.close()


def test_a_renamed_pack_keeps_the_image_it_was_downloaded_with(tmp_path):
    """The quieter half of the same bug. An image sidecar in a renamed
    pack failed the same name test, but the image rules have a
    fall-through - so a cover still appeared and it was the wrong file:
    the real "Sherob and Gorrum" took `0.jpg` out of the archive over
    the picture that was downloaded for it."""
    cfg = _config(tmp_path)
    _make_zip(
        cfg.stl_dl_path / "Sherob + gorrum.zip",
        {"0.jpg": _jpeg_bytes(), "model.stl": b"solid"},
    )
    (cfg.stl_dl_path / "Sherob + gorrum.jpg").write_bytes(_jpeg_bytes(size=(40, 40)))
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(
        cfg.config_path, unit_id=unit_id, name="Sherob and Gorrum", source_name="Sherob + gorrum"
    )

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()["id"]
        cover = library_db.get_pack_cover(conn, pack_id)
        assert cover["relative_path"] == "Sherob and Gorrum.jpg"
        assert cover["source"] == "named"
    finally:
        conn.close()


def test_a_run_uses_the_hand_set_name_and_then_forgets_it(tmp_path):
    # The name the operator typed into the pre-check's Renamed column is
    # the folder the run makes, and once the archive it applied to has
    # been deleted the name has nothing left to name.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Heron bambu 7 colors v2.zip", {"model.stl": _cube_stl_bytes()})
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(
        cfg.config_path, unit_id=unit_id, name="Heron Bambu 7 colors version 2", source_name="src"
    )

    report = run_batch(cfg)
    assert report.results[0].outcome is RealUnitOutcome.EXTRACTED
    assert (cfg.stl_out_path / "_UNSORTED" / "Heron Bambu 7 colors version 2").is_dir()
    assert name_overrides.load(cfg.config_path) == {}


def test_two_packs_given_the_same_name_leave_one_of_them_untouched(tmp_path):
    """What the WebUI's warning promises actually happens.

    A name that is already taken is stored rather than refused, on the
    grounds that the run is what acts on it - so the run has to: the
    first unit is processed, the second is skipped with a reason and its
    source archive is still in stl_dl, unextracted, when it is over."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "first.zip", {"model.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "second.zip", {"model.stl": _cube_stl_bytes()})
    for up in run_dry_run(cfg).unit_plans:
        name_overrides.set_name(
            cfg.config_path,
            unit_id=up.unit.unit_id,
            name="Same Pack",
            source_name=up.unit.display_name,
        )

    report = run_batch(cfg)
    by_name = {r.unit.display_name: r for r in report.results}

    assert by_name["first"].outcome is RealUnitOutcome.EXTRACTED
    assert by_name["second"].outcome is RealUnitOutcome.SKIPPED
    assert (
        NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH
        in by_name["second"].needs_attention_reasons
    )
    # Skipped before extraction, not after: nothing of the second unit
    # was unpacked, and its archive is still where it was.
    assert (cfg.stl_dl_path / "second.zip").is_file()
    assert not (cfg.stl_tmp_path / "Same Pack").exists()
    assert (cfg.stl_out_path / "_UNSORTED" / "Same Pack").is_dir()
    # And its name is still typed in, since its source still needs one.
    assert list(name_overrides.load(cfg.config_path).values()) == ["Same Pack"]


def test_a_skipped_unit_keeps_its_hand_set_name(tmp_path):
    # Its source is still sitting in stl_dl waiting for whatever blocked
    # it - the operator should not have to type the name a second time.
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "single.zip", {"model.stl": _cube_stl_bytes()})
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(cfg.config_path, unit_id=unit_id, name="Taken", source_name="single")
    occupied = cfg.stl_out_path / "_UNSORTED" / "Taken"
    occupied.mkdir(parents=True)
    (occupied / "leftover.stl").write_bytes(b"real content")

    report = run_batch(cfg)
    assert report.results[0].outcome is RealUnitOutcome.SKIPPED
    assert name_overrides.load(cfg.config_path) == {unit_id: "Taken"}


def test_an_in_progress_download_is_not_relocated_or_deleted(tmp_path):
    """The half that a new reason alone would NOT fix.

    The orphan branch in run_batch fires *because* a unit is
    needs-attention: an ORPHAN is copied into `_orphaned_<date>/` and its
    source deleted on exactly that path. So a browser's part-written
    `Foo.zip.crdownload` was copied at whatever length it had reached and
    then removed from under the download - measured on a real 4 MB
    prefix, and still happening after the pre-check learned to flag it.
    """
    cfg = _config(tmp_path)
    partial = cfg.stl_dl_path / "Pack.zip.crdownload"
    partial.write_bytes(b"the first megabyte or so")
    before = partial.read_bytes()

    report = run_batch(cfg)

    assert partial.exists(), "the download was deleted from under the downloader"
    assert partial.read_bytes() == before
    assert list(cfg.stl_out_path.rglob("*.crdownload")) == []
    (result,) = report.results
    assert result.outcome is RealUnitOutcome.SKIPPED


def _cover_jpeg(path: Path, colour=(200, 60, 60)) -> Path:
    """A real, decodable JPEG. The attach path renders it before it
    records anything, so a fake with a .jpg name would test the refusal
    rather than the feature."""
    from PIL import Image

    Image.new("RGB", (600, 400), colour).save(path, format="JPEG")
    return path


def _doom_shaper(cfg, *, archives=3, cover="H3rb Creator - Doom Shaper TDAR.jpg"):
    """The real shape reported: several archives whose stems the cover
    image matches none of, so discovery/scanner.py cannot pair it and
    the operator names it in the Pack set box.
    """
    names = [f"H3rb Creator - Doom Shaper TDAR - {v}" for v in ("PRE supported", "Renders", "Unsupported")]
    for name in names[:archives]:
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {f"{name}.stl": _cube_stl_bytes()})
    if cover:
        _cover_jpeg(cfg.stl_dl_path / cover)
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for member in names[:archives] + ([cover] if cover else []):
        pack_sets.set_for(
            cfg.config_path, unit_id=ids[member], name="H3rb Creator - Doom Shaper", source_name=member
        )
    return ids


def test_a_loose_cover_named_for_a_pack_set_is_carried_into_the_merged_pack(tmp_path):
    """The feature: an image belonging to a pack made of several
    archives is named after none of them, so nothing can pair it and the
    operator says so instead."""
    cfg = _config(tmp_path)
    ids = _doom_shaper(cfg)

    report = run_batch(cfg)

    pack_dir = cfg.stl_out_path / "_UNSORTED" / "H3rb Creator - Doom Shaper"
    # One folder per archive, named by the naming chain as always - the
    # cover is the one member that does NOT become a folder.
    assert len([p for p in pack_dir.iterdir() if p.is_dir()]) == 3
    # Renamed to the pack, exactly as a paired sidecar is.
    assert (pack_dir / "H3rb Creator - Doom Shaper.jpg").is_file()
    # And gone from stl_dl, like every other consumed source.
    assert not (cfg.stl_dl_path / "H3rb Creator - Doom Shaper TDAR.jpg").exists()
    assert list(cfg.stl_out_path.rglob("_orphaned_*")) == []

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id,) = conn.execute("SELECT id FROM packs").fetchone()
    cover = library_db.get_pack_cover(conn, pack_id)
    conn.close()
    assert cover["relative_path"] == "H3rb Creator - Doom Shaper.jpg"
    # 'admin', so the next reconcile cannot derive a render out of the
    # archives over the picture a person chose.
    assert cover["source"] == "admin"
    assert cover["generated_at"] is not None

    (formed,) = report.pack_sets
    assert formed.formed is True
    assert "“H3rb Creator - Doom Shaper TDAR.jpg” is the cover." in formed.detail
    # The set entry goes when its sources do, cover included.
    assert pack_sets.load(cfg.config_path) == {}
    assert ids  # the fixture really did put four units in one set


def _indexed_against_disk(cfg):
    """(pack_dir, the index's rows by path, the pack's size, what its
    folder holds but the tool's own renders) for the one pack a run made."""
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id, pack_path) = conn.execute("SELECT id, stl_out_path FROM packs").fetchone()
    rows = {f.relative_path: f.size_bytes for f in library_db.pack_files(conn, pack_id)}
    size = library_db.pack_list_stats(conn, [pack_id])[pack_id]["size_bytes"]
    conn.close()
    pack_dir = Path(pack_path)
    on_disk = sum(
        path.stat().st_size
        for path in pack_dir.rglob("*")
        if path.is_file() and IMG_FOLDER_NAME not in path.relative_to(pack_dir).parts[:-1]
    )
    return pack_dir, rows, size, on_disk


def test_a_pack_set_goes_into_its_category_shown_though_unsorted_is_hidden(tmp_path):
    """Its downloads wait in `_UNSORTED` until they are merged, which is
    no choice about them."""
    cfg = _config(tmp_path)
    _doom_shaper(cfg, cover=None)
    pack_sets.set_category(cfg.config_path, name="H3rb Creator - Doom Shaper", category="Games")
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    library_db.set_category_hidden(conn, "_UNSORTED", hidden=True)

    run_batch(cfg)

    (pack,) = library_db.list_packs(conn)
    conn.close()
    assert (pack["category"], pack["hidden"]) == ("Games", 0)


def test_a_pack_set_cover_is_in_the_content_index_with_the_rest_of_the_pack(tmp_path):
    """The cover is copied in after the merge that built the set, and
    the merged pack's rows were the members' - so the picture was in the
    folder and not in the index until a reconcile. Found as a pack
    110,331 bytes smaller than its folder."""
    cfg = _config(tmp_path)
    _doom_shaper(cfg)

    run_batch(cfg)

    pack_dir, rows, size, on_disk = _indexed_against_disk(cfg)
    assert rows["H3rb Creator - Doom Shaper.jpg"] == (pack_dir / "H3rb Creator - Doom Shaper.jpg").stat().st_size
    assert size == on_disk


def test_a_set_cover_kept_beside_the_archive_s_own_picture_is_indexed_too(tmp_path):
    """One archive with its own paired picture, and a different picture
    chosen as the set's cover, which therefore lands beside it as "name
    (2).jpg" - into a pack indexed at its accept, moments before."""
    cfg = _config(tmp_path)
    member = "H3rb Creator - Doom Shaper TDAR - PRE supported"
    _cover_jpeg(cfg.stl_dl_path / f"{member}.jpg", colour=(10, 200, 10))
    _doom_shaper(cfg, archives=1)

    run_batch(cfg)

    pack_dir, rows, size, on_disk = _indexed_against_disk(cfg)
    beside = f"{pack_dir.name} (2).jpg"
    assert (pack_dir / beside).is_file(), sorted(p.name for p in pack_dir.iterdir())
    assert rows[beside] == (pack_dir / beside).stat().st_size
    assert size == on_disk


def test_one_archive_and_a_cover_is_that_archive_s_own_pack(tmp_path):
    """No merge: a merge of one is a rename, and the Renamed box already
    does that. So the set name is only the label joining the two, and
    the pack is the one the archive would have made anyway."""
    cfg = _config(tmp_path)
    _doom_shaper(cfg, archives=1)

    report = run_batch(cfg)

    # Nothing was merged, so there is no folder named after the set.
    assert not (cfg.stl_out_path / "_UNSORTED" / "H3rb Creator - Doom Shaper").exists()

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id, pack_path, kind) = conn.execute("SELECT id, stl_out_path, kind FROM packs").fetchone()
    cover = library_db.get_pack_cover(conn, pack_id)
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1
    conn.close()
    pack_dir = Path(pack_path)
    assert kind != "merged"
    assert (pack_dir / f"{pack_dir.name}.jpg").is_file()
    assert (cover["relative_path"], cover["source"]) == (f"{pack_dir.name}.jpg", "admin")

    (formed,) = report.pack_sets
    assert formed.pack_count == 1
    assert formed.destination == pack_dir


def test_a_set_cover_saved_without_its_extension_goes_in_with_it(tmp_path):
    """A JPEG whose name ends in `.part1_6`, told by its bytes, is the
    pack's `.jpg`, which is how the library knows a picture."""
    cfg = _config(tmp_path)
    _doom_shaper(cfg, archives=1, cover="H3rb Creator - Doom Shaper TDAR.part1_6")

    report = run_batch(cfg)

    (formed,) = report.pack_sets
    assert (formed.destination / f"{formed.destination.name}.jpg").is_file()
    assert list(cfg.stl_out_path.rglob("*.part1_6")) == []


def test_one_archive_and_a_cover_is_filed_in_the_archive_s_own_category(tmp_path):
    """The set merges nothing, so the pack is the archive's own - named
    by its own box and filed by its own box. It used to land in
    _UNSORTED whatever that box said."""
    from omnichest3d.planning import pack_categories

    cfg = _config(tmp_path)
    ids = _doom_shaper(cfg, archives=1)
    archive = next(name for name in ids if name.endswith("PRE supported"))
    pack_categories.set_for(cfg.config_path, unit_id=ids[archive], category="Doom", source_name=archive)

    run_batch(cfg)

    (pack_dir,) = [p for p in (cfg.stl_out_path / "Doom").iterdir() if p.is_dir()]
    assert (pack_dir / f"{pack_dir.name}.jpg").is_file()
    assert not (cfg.stl_out_path / "_UNSORTED").exists() or not any((cfg.stl_out_path / "_UNSORTED").iterdir())


def test_the_same_picture_under_two_names_does_not_land_twice(tmp_path):
    """The real `prototype …` case: the archive arrived with a paired
    sidecar AND a second byte-identical copy whose name the pairing
    could not place, so the operator put that one in a set. Copying it
    in as well would leave the pack holding the same photograph twice,
    the second under a name invented to avoid the first.
    """
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "phantom.zip", {"model.stl": _cube_stl_bytes()})
    paired = _cover_jpeg(cfg.stl_dl_path / "phantom.jpg")
    stray = cfg.stl_dl_path / "phantomjpg.jpg"
    stray.write_bytes(paired.read_bytes())
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for member in ("phantom", stray.name):
        pack_sets.set_for(cfg.config_path, unit_id=ids[member], name="phantom", source_name=member)

    report = run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id, pack_path) = conn.execute("SELECT id, stl_out_path FROM packs").fetchone()
    cover = library_db.get_pack_cover(conn, pack_id)
    conn.close()
    pack_dir = Path(pack_path)

    assert [p.name for p in sorted(pack_dir.glob("*.jpg"))] == [f"{pack_dir.name}.jpg"]
    assert cover["relative_path"] == f"{pack_dir.name}.jpg"
    # An admin cover, not the `named` one detection would have found:
    # the operator said which picture this is.
    assert cover["source"] == "admin"
    # Both copies are gone from stl_dl - the stray was consumed, not
    # left behind to be an Attention required row forever.
    assert sorted(p.name for p in cfg.stl_dl_path.iterdir()) == []
    (formed,) = report.pack_sets
    assert "The pack already had this picture." in formed.detail


def test_a_cover_that_will_not_decode_changes_nothing_about_the_pack(tmp_path):
    """"Render first, record second" - the rule the admin cover picker
    states. A cover recorded and then found unreadable leaves an 'admin'
    row no automatic rule is allowed to replace and no renderer can turn
    into an image: a pack permanently showing a borrowed thumbnail."""
    cfg = _config(tmp_path)
    _doom_shaper(cfg, cover=None)
    broken = cfg.stl_dl_path / "H3rb Creator - Doom Shaper TDAR.jpg"
    broken.write_bytes(b"not an image at all")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    pack_sets.set_for(
        cfg.config_path,
        unit_id=ids[broken.name],
        name="H3rb Creator - Doom Shaper",
        source_name=broken.name,
    )

    report = run_batch(cfg)

    pack_dir = cfg.stl_out_path / "_UNSORTED" / "H3rb Creator - Doom Shaper"
    assert pack_dir.is_dir(), "the pack is still built - one bad file is not a failed run"
    assert not (pack_dir / "H3rb Creator - Doom Shaper.jpg").exists()
    assert broken.exists(), "and the file is still in stl_dl, not deleted for nothing"

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id,) = conn.execute("SELECT id FROM packs").fetchone()
    assert library_db.get_pack_cover(conn, pack_id) is None
    conn.close()

    (formed,) = report.pack_sets
    assert "could not be used as a cover" in formed.detail


def test_a_cover_whose_set_is_not_ready_is_left_exactly_where_it_is(tmp_path):
    """The real `prototype … .jpg` shape: an image put in a set of its
    own, with the archive it belongs to never joined to it. It is not a
    cover of anything yet, so it must not be carried anywhere - and it
    must not be swept into _orphaned_ either, which is what would have
    thrown away the only copy."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"model.stl": _cube_stl_bytes()})
    lonely = _cover_jpeg(cfg.stl_dl_path / "Skellion.jpg")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    pack_sets.set_for(cfg.config_path, unit_id=ids["Skellion.jpg"], name="Skellion", source_name="Skellion.jpg")

    report = run_batch(cfg)

    assert lonely.exists()
    assert list(cfg.stl_out_path.rglob("_orphaned_*")) == []
    assert list(cfg.stl_out_path.rglob("Skellion.jpg")) == []
    # It still reports as what it is, rather than as a cover that went
    # somewhere: the reason is on the result, not swallowed by the
    # cover branch.
    held = next(r for r in report.results if r.unit.display_name == "Skellion.jpg")
    assert held.outcome is RealUnitOutcome.SKIPPED
    assert NeedsAttentionReason.UNRECOGNIZED_FORMAT in held.needs_attention_reasons
    # The archive that was never joined to it is unaffected.
    assert (cfg.stl_out_path / "_UNSORTED" / "Skellion Bust").is_dir()


def test_a_cover_waiting_on_its_set_is_not_carried_anywhere(tmp_path):
    """The set has archives, so the image IS the cover of something -
    but not yet. Until the set is ready it is an ordinary held member:
    left in stl_dl, reported with its own reason, and not quietly
    counted as done because the cover branch reached it first.
    """
    cfg = _config(tmp_path)
    ids = _doom_shaper(cfg)
    # One member cannot land, so the whole set is held.
    occupied = cfg.stl_out_path / "_UNSORTED" / "H3rb Creator - Doom Shaper TDAR - Renders"
    occupied.mkdir(parents=True)
    (occupied / "leftover.stl").write_bytes(b"real content")

    report = run_batch(cfg)

    cover = cfg.stl_dl_path / "H3rb Creator - Doom Shaper TDAR.jpg"
    assert cover.exists()
    assert list(cfg.stl_out_path.rglob("*.jpg")) == []
    held = next(r for r in report.results if r.unit.display_name == cover.name)
    assert held.outcome is RealUnitOutcome.SKIPPED
    assert held.needs_attention_reasons != []
    # And the set survives intact for the next run, cover included.
    assert set(pack_sets.load(cfg.config_path)) == set(ids.values())


def test_a_held_set_member_is_not_swept_into_the_orphan_folder(tmp_path):
    """"Nothing is touched by a hold" (planning/pack_sets.py) was true of
    every member except an orphan, because the orphan branch never asked
    whether the unit was in a set.

    A cover image that the operator put in a set with three archives must
    not be taken for an orphan by the very run that is holding the set
    FOR it - the next run would then build the pack without it. The sweep
    itself is right and stays; what it must not do is sweep something a
    person has spoken for.
    """
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"model.stl": _cube_stl_bytes()})
    stuck = cfg.stl_dl_path / "notes.log"
    stuck.write_bytes(b"a log file")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for name in ("Skellion Bust", "notes.log"):
        pack_sets.set_for(cfg.config_path, unit_id=ids[name], name="Skellion", source_name=name)

    run_batch(cfg)

    assert stuck.read_bytes() == b"a log file"
    assert list(cfg.stl_out_path.rglob("_orphaned_*")) == []
    # And the set is still set, so the next run picks it up with the
    # name still typed.
    assert pack_sets.load(cfg.config_path)[ids["notes.log"]] == "Skellion"


def test_an_unfinished_archive_is_skipped_with_its_source_intact(tmp_path):
    cfg = _config(tmp_path)
    whole = tmp_path / "whole.zip"
    _make_zip(whole, {"model.stl": b"x" * 4000})
    arriving = cfg.stl_dl_path / "arriving.zip"
    arriving.write_bytes(whole.read_bytes()[:200])

    report = run_batch(cfg)

    assert arriving.exists()
    assert report.summary.extracted_count == 0
    assert list(cfg.stl_out_path.rglob("*.stl")) == []
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 0
    conn.close()


# --- stopping a run ---


class _StopAfter:
    """A RunProgress that presses Stop once N units have finished.

    A real callback rather than a timer, so the cancel lands at an exact,
    reproducible point in the loop - which is the whole thing being
    tested here.
    """

    def __init__(self, cancel, after_units):
        self._cancel = cancel
        self._after = after_units
        self.finished = []

    def scan_started(self): ...
    def scan_finished(self, total_units): ...
    def verify_unit_started(self, index, total, name): ...
    def verify_unit_finished(self, index, total, name, elapsed_seconds): ...
    def unit_started(self, index, total, name, original_size_bytes): ...

    def unit_finished(self, index, total, name, original_size_bytes, extracted_size_bytes,
                      elapsed_seconds, needs_attention_reasons):
        self.finished.append(name)
        if len(self.finished) == self._after:
            self._cancel.set()


def test_a_cancelled_run_leaves_no_partial_pack_and_needs_no_undo(tmp_path):
    """The condition on this feature: a cancelled run must leave no
    incomplete, hanging or partial pack.

    The check sits at the top of the per-unit block, above the mkdir, so
    a unit is either untouched or fully accepted - there is no third
    state, because the block is never entered part-way. Everything below
    asserts one half of that on a three-unit batch stopped after two.
    """
    cfg = _config(tmp_path)
    for name in ("alpha", "bravo", "charlie"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {"model.stl": _cube_stl_bytes()})
    cancel = threading.Event()

    report = run_batch(cfg, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    # Two accepted, whole, with their sources gone.
    assert report.summary.extracted_count == 2
    for name in ("alpha", "bravo"):
        assert (cfg.stl_out_path / "_UNSORTED" / name / "model.stl").exists()
        assert not (cfg.stl_dl_path / f"{name}.zip").exists()

    # The third untouched: source still there, nothing anywhere else.
    assert (cfg.stl_dl_path / "charlie.zip").exists()
    assert not (cfg.stl_out_path / "_UNSORTED" / "charlie").exists()
    assert not (cfg.stl_tmp_path / "charlie").exists()

    # No half pack anywhere, and no scratch left behind.
    assert list(cfg.stl_tmp_path.iterdir()) == []

    not_reached = [
        r for r in report.results
        if r.needs_attention_reasons == [NeedsAttentionReason.RUN_CANCELLED]
    ]
    assert [r.unit.display_name for r in not_reached] == ["charlie"]
    assert report.summary.cancelled_count == 1
    # Not counted as needing attention: "Skipped" on this report means
    # "needed attention at pre-check time", and a run stopped at unit 10
    # of 5,000 must not report 4,990 units as needing a human.
    assert report.summary.skipped_count == 0

    # Resolved, so the next Run has nothing to tidy up first.
    meta = read_run_meta(cfg.config_path, report.run_id)
    assert meta.status == "completed"
    second = run_batch(cfg)
    assert second.summary.extracted_count == 1
    assert (cfg.stl_out_path / "_UNSORTED" / "charlie" / "model.stl").exists()


def test_a_unit_the_run_never_reached_keeps_its_hand_set_name(tmp_path):
    """The same rule every other skip follows: an override applies to an
    archive in stl_dl, and this one is still sitting there. Making the
    operator retype it would be the tool punishing them for stopping."""
    cfg = _config(tmp_path)
    for name in ("alpha", "zulu"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {"model.stl": _cube_stl_bytes()})
    plans = {p.unit.display_name: p.unit.unit_id for p in run_dry_run(cfg).unit_plans}
    name_overrides.set_name(cfg.config_path, unit_id=plans["zulu"], name="Zulu Dawn", source_name="zulu")
    cancel = threading.Event()

    run_batch(cfg, on_progress=_StopAfter(cancel, 1), cancel=cancel)

    assert name_overrides.load(cfg.config_path) == {plans["zulu"]: "Zulu Dawn"}
    # And it is still the name the next run gives it.
    run_batch(cfg)
    assert (cfg.stl_out_path / "_UNSORTED" / "Zulu Dawn").is_dir()


def test_a_run_cancelled_during_the_verify_phase_touches_nothing(tmp_path):
    """Stop has to work during the re-verify scan too - at target scale
    that is the longest thing a run does before it touches anything, so a
    button that only works afterwards is dead for the first hour."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "alpha.zip", {"model.stl": _cube_stl_bytes()})
    cancel = threading.Event()
    cancel.set()

    report = run_batch(cfg, cancel=cancel)

    assert report.summary.extracted_count == 0
    assert (cfg.stl_dl_path / "alpha.zip").exists()
    assert list(cfg.stl_tmp_path.iterdir()) == []
    assert read_run_meta(cfg.config_path, report.run_id).status == "completed"


# --- packs built out of several archives (planning/pack_sets.py) ---


def _join_set(cfg, name: str, *sources: str) -> None:
    """Put each named archive into the pack set `name`, by asking a
    pre-check what unit_id each one has."""
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for source in sources:
        pack_sets.set_for(cfg.config_path, unit_id=ids[source], name=name, source_name=source)


def test_a_pack_set_becomes_one_pack_with_a_subfolder_each(tmp_path):
    """The whole feature, end to end: three archives in, one pack out,
    the same shape a hand merge makes."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"bust.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "Skellion Fullsize.zip", {"full.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "Skellion Renders.zip", {"render.jpg": b"\xff\xd8\xff not really"})
    _join_set(cfg, "Skellion", "Skellion Bust", "Skellion Fullsize", "Skellion Renders")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 3
    assert [(s.name, s.formed, s.pack_count) for s in report.pack_sets] == [("Skellion", True, 3)]

    merged = cfg.stl_out_path / "_UNSORTED" / "Skellion"
    assert (merged / "Skellion Bust" / "bust.stl").is_file()
    assert (merged / "Skellion Fullsize" / "full.stl").is_file()
    assert (merged / "Skellion Renders" / "render.jpg").is_file()
    # The three packs the members briefly were are gone from disk...
    assert not (cfg.stl_out_path / "_UNSORTED" / "Skellion Bust").exists()
    # ...and from the library, which now holds exactly one pack.
    conn = library_db.connect(cfg.config_path)
    try:
        (pack,) = library_db.list_packs(conn)
        assert pack["display_name"] == "Skellion"
        assert pack["kind"] == "merged"
        assert {Path(m["relative_path"]).parts[0] for m in library_db.list_models(conn, pack["id"])} == {
            "Skellion Bust",
            "Skellion Fullsize",
        }
    finally:
        conn.close()
    # Recorded, and inert to undo by construction (execution/journal.py).
    merges = [e for e in read_journal(cfg.config_path, report.run_id) if e["op"] == "merge"]
    assert len(merges) == 1
    assert merges[0]["destination"] == str(merged)
    # Every source is gone, so no set entry is left naming one.
    assert pack_sets.load(cfg.config_path) == {}


def test_a_model_file_that_came_without_an_archive_goes_in_the_set_s_pack_itself(tmp_path):
    """An archive and a `.3mf` beside it, the set's name typed on the
    two rows in two letter cases. One set, and the `.3mf` at the root of
    its pack, beside the archive's folder."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Not+From+Mars.+Street+Food+Style++_++NO-AMS.zip", {"body.stl": _cube_stl_bytes()})
    _make_zip(
        cfg.stl_dl_path / "Not+From+Mars+RTG.3mf",
        {"[Content_Types].xml": b"<Types/>", "3D/3dmodel.model": b"<model/>"},
    )
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    pack_sets.set_for(cfg.config_path, unit_id=ids["Not+From+Mars+RTG"], name="Not From Mars Alien", source_name="x")
    pack_sets.set_for(
        cfg.config_path,
        unit_id=ids["Not+From+Mars.+Street+Food+Style++_++NO-AMS"],
        name="Not From mars Alien",
        source_name="y",
    )
    (described,) = run_dry_run(cfg).pack_sets
    assert (described.name, described.ready, described.root_unit_ids) == (
        "Not From Mars Alien",
        True,
        [ids["Not+From+Mars+RTG"]],
    )

    report = run_batch(cfg)

    assert [(s.name, s.formed, s.pack_count) for s in report.pack_sets] == [("Not From Mars Alien", True, 2)]
    merged = cfg.stl_out_path / "_UNSORTED" / "Not From Mars Alien"
    (folder,) = [p for p in merged.iterdir() if p.is_dir()]
    assert (folder / "body.stl").is_file()
    assert (merged / "Not+From+Mars+RTG.3mf").is_file()
    assert sorted(p.name for p in (cfg.stl_out_path / "_UNSORTED").iterdir()) == ["Not From Mars Alien"]
    conn = library_db.connect(cfg.config_path)
    try:
        (pack,) = library_db.list_packs(conn)
        assert sorted(m["relative_path"] for m in library_db.list_models(conn, pack["id"])) == sorted(
            ["Not+From+Mars+RTG.3mf", f"{folder.name}/body.stl"]
        )
    finally:
        conn.close()


def _tag_the_set(cfg, name: str, *tags: str) -> None:
    """What the set's Tags box does: give each tag to every archive in it."""
    for unit_id, set_name in pack_sets.load(cfg.config_path).items():
        if set_name == name:
            for tag in tags:
                pack_tags.add(cfg.config_path, unit_id=unit_id, name=tag, source_name="x")


def test_a_pack_set_is_filed_in_its_own_category_and_carries_its_tags(tmp_path):
    """Asked: seven archives in one set, and nowhere to say where the
    pack they make belongs or what it is."""
    cfg = _config(tmp_path)
    (owner,) = _admins(cfg, "owner")
    _make_zip(cfg.stl_dl_path / "Duskpool.zip", {"duskpool.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "Elektra.zip", {"elektra.stl": _cube_stl_bytes()})
    _join_set(cfg, "Thunderheads", "Duskpool", "Elektra")
    pack_sets.set_category(cfg.config_path, name="Thunderheads", category="Marvel")
    _tag_the_set(cfg, "Thunderheads", "Marvel", "Anti-heroes")

    report = run_batch(cfg)

    assert [(s.name, s.formed) for s in report.pack_sets] == [("Thunderheads", True)]
    merged = cfg.stl_out_path / "Marvel" / "Thunderheads"
    assert (merged / "Duskpool" / "duskpool.stl").is_file()
    assert (merged / "Elektra" / "elektra.stl").is_file()
    # Nothing left behind where the members were extracted to first.
    assert list((cfg.stl_out_path / "_UNSORTED").iterdir()) == []
    conn = library_db.connect(cfg.config_path)
    try:
        (pack,) = library_db.list_packs(conn)
        assert pack["category"] == "Marvel"
        assert pack["kind"] == "merged"
    finally:
        conn.close()
    # Attached by the run's acting admin - the one performing the merge.
    assert _tags_on_the_only_pack(cfg) == [("Anti-heroes", owner), ("Marvel", owner)]
    # The set is built: its members, its category and its tags are spent.
    assert pack_sets.load(cfg.config_path) == {}
    assert pack_sets.categories(cfg.config_path) == {}
    assert pack_tags.load(cfg.config_path) == {}


def test_a_set_that_cannot_be_built_leaves_each_pack_tagged_and_keeps_its_category(tmp_path):
    """Why the set's tags are written to every archive rather than kept
    for the pack: the packs that did land are separate, and each is still
    the thing it was tagged as. The category waits with the member that
    failed, for the run that builds the set."""
    cfg = _config(tmp_path)
    _admins(cfg, "owner")
    _make_zip(cfg.stl_dl_path / "good one.zip", {"a.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "good two.zip", {"b.stl": _cube_stl_bytes()})
    _unextractable_zip(cfg.stl_dl_path / "bad one.zip")
    _join_set(cfg, "Thunderheads", "good one", "good two", "bad one")
    pack_sets.set_category(cfg.config_path, name="Thunderheads", category="Marvel")
    _tag_the_set(cfg, "Thunderheads", "Marvel")

    report = run_batch(cfg)

    assert report.pack_sets[0].formed is False
    conn = library_db.connect(cfg.config_path)
    try:
        packs = library_db.list_packs(conn)
        assert len(packs) == 2
        for pack in packs:
            names = [row["name"] for row in library_db.tags_for_pack(conn, pack["id"], user_id=None)]
            assert names == ["Marvel"]
    finally:
        conn.close()
    assert pack_sets.categories(cfg.config_path) == {"Thunderheads": "Marvel"}


def test_a_member_that_fails_leaves_the_others_as_separate_packs(tmp_path):
    """Not a smaller pack: a merged pack cannot take in the repaired
    archive afterwards, while separate packs can always be merged by
    hand."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "good one.zip", {"a.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "good two.zip", {"b.stl": _cube_stl_bytes()})
    _unextractable_zip(cfg.stl_dl_path / "bad one.zip")
    _join_set(cfg, "Skellion", "good one", "good two", "bad one")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 2
    assert report.summary.failed_count == 1
    (formed,) = report.pack_sets
    assert formed.formed is False
    assert formed.pack_count == 2
    assert "bad one could not be imported." in formed.detail

    assert not (cfg.stl_out_path / "_UNSORTED" / "Skellion").exists()
    assert (cfg.stl_out_path / "_UNSORTED" / "good one" / "a.stl").is_file()
    assert (cfg.stl_out_path / "_UNSORTED" / "good two" / "b.stl").is_file()
    conn = library_db.connect(cfg.config_path)
    try:
        assert {p["display_name"] for p in library_db.list_packs(conn)} == {"good one", "good two"}
    finally:
        conn.close()
    # The failed archive is still in stl_dl, and still in the set - a
    # unit whose source survived keeps what was typed about it.
    assert (cfg.stl_dl_path / "bad one.zip").is_file()
    assert list(pack_sets.load(cfg.config_path).values()) == ["Skellion"]


def test_a_pack_set_whose_destination_is_taken_is_reported_not_forced(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"a.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "Skellion Renders.zip", {"b.stl": _cube_stl_bytes()})
    _join_set(cfg, "Skellion", "Skellion Bust", "Skellion Renders")
    occupied = cfg.stl_out_path / "_UNSORTED" / "Skellion"
    occupied.mkdir(parents=True)
    (occupied / "someone else.stl").write_bytes(b"solid")

    report = run_batch(cfg)

    (formed,) = report.pack_sets
    assert formed.formed is False
    assert "already exists" in formed.detail
    assert "Merge packs puts them together." in formed.detail
    # The two packs are real and untouched, and so is what was in the way.
    assert (occupied / "someone else.stl").is_file()
    assert (cfg.stl_out_path / "_UNSORTED" / "Skellion Bust" / "a.stl").is_file()
    assert report.summary.extracted_count == 2


def test_a_held_pack_set_processes_nothing_and_keeps_its_entries(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "ready.zip", {"a.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "elsewhere.zip", {"b.stl": _cube_stl_bytes()})
    _join_set(cfg, "Skellion", "ready")  # a set of one is held

    report = run_batch(cfg)

    by_name = {r.unit.display_name: r for r in report.results}
    assert by_name["ready"].outcome is RealUnitOutcome.SKIPPED
    assert by_name["ready"].needs_attention_reasons == [NeedsAttentionReason.PACK_SET_INCOMPLETE]
    assert by_name["elsewhere"].outcome is RealUnitOutcome.EXTRACTED
    # Nothing touched: the archive is where it was, with its set intact.
    assert (cfg.stl_dl_path / "ready.zip").is_file()
    assert list(pack_sets.load(cfg.config_path).values()) == ["Skellion"]
    # Held sets are not "not built" - nothing was ever attempted.
    assert report.pack_sets == []


def test_a_run_stopped_mid_set_merges_nothing_and_says_so(tmp_path):
    cfg = _config(tmp_path)
    for name in ("alpha", "bravo", "charlie"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {f"{name}.stl": _cube_stl_bytes()})
    _join_set(cfg, "Skellion", "alpha", "bravo", "charlie")

    cancel = threading.Event()

    class _StopAfterTheFirst:
        def scan_started(self): pass
        def scan_finished(self, total): pass
        def verify_unit_started(self, i, total, name): pass
        def verify_unit_finished(self, i, total, name, elapsed): pass
        def unit_started(self, i, total, name, size): pass
        def unit_finished(self, i, total, name, size, extracted, elapsed, reasons):
            cancel.set()

    report = run_batch(cfg, on_progress=_StopAfterTheFirst(), cancel=cancel)

    (formed,) = report.pack_sets
    assert formed.formed is False
    assert "The pack set stays for the next run." in formed.detail
    assert not (cfg.stl_out_path / "_UNSORTED" / "Skellion").exists()
    assert (cfg.stl_out_path / "_UNSORTED" / "alpha" / "alpha.stl").is_file()
    # The member that was processed has left the set; the two that were
    # never reached are still in it.
    assert sorted(pack_sets.load(cfg.config_path).values()) == ["Skellion", "Skellion"]


def test_a_member_that_hits_the_late_collision_reports_to_its_set(tmp_path):
    """The late-collision branch ended the unit with `continue`, which
    skipped the assembly block at the bottom of the loop - the one whose
    comment says "both exits reach here". The set then stayed pending
    for ever and the run said "the run ended before every archive in
    this set was processed", where the truth was "bravo could not be
    imported.".

    Late means the destination appeared BETWEEN the pre-check and the
    move, which is why it is made here from the progress hook rather
    than up front: a collision the pre-check can see is a different
    branch entirely.
    """
    cfg = _config(tmp_path)
    for name in ("alpha", "bravo"):
        _make_zip(cfg.stl_dl_path / f"{name}.zip", {f"{name}.stl": _cube_stl_bytes()})
    _join_set(cfg, "Skellion", "alpha", "bravo")
    collision = cfg.stl_out_path / "_UNSORTED" / "bravo"

    class _CollideAfterTheFirst:
        def scan_started(self): pass
        def scan_finished(self, total): pass
        def verify_unit_started(self, i, total, name): pass
        def verify_unit_finished(self, i, total, name, elapsed): pass
        def unit_started(self, i, total, name, size): pass

        def unit_finished(self, i, total, name, size, extracted, elapsed, reasons):
            collision.mkdir(parents=True, exist_ok=True)
            (collision / "someone else was here.stl").write_bytes(b"x")

    report = run_batch(cfg, on_progress=_CollideAfterTheFirst())

    (result,) = [r for r in report.results if r.unit.display_name == "bravo"]
    assert result.outcome is RealUnitOutcome.SKIPPED
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in result.needs_attention_reasons

    # The set heard about it, and says which member it was.
    (pack_set,) = report.pack_sets
    assert pack_set.formed is False
    assert "bravo could not be imported." in pack_set.detail
    assert "The pack set stays for the next run." not in pack_set.detail

    # And the branch's own promise is kept: the extracted content is
    # still in stl_tmp, not deleted, and the collision is untouched.
    assert (collision / "someone else was here.stl").is_file()
    assert any(cfg.stl_tmp_path.rglob("bravo.stl")), "good work was thrown away"


def test_a_folder_made_while_the_pack_is_copied_is_a_late_collision(tmp_path, monkeypatch):
    """The unit is left in stl_tmp, its archive in stl_dl, and the folder
    somebody made is not touched."""
    from omnichest3d.execution import categorize

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "alpha.zip", {"alpha.stl": _cube_stl_bytes()})
    place = cfg.stl_out_path / "_UNSORTED" / "alpha"
    real_rename, real_copy = Path.rename, categorize.copy_tree

    def rename(self, target):
        if self.is_relative_to(cfg.stl_tmp_path) and Path(target) == place:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(self, target)

    def copy_tree(*args, **kwargs):
        real_copy(*args, **kwargs)
        place.mkdir()
        (place / "someone else was here.stl").write_bytes(b"x")

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(categorize, "copy_tree", copy_tree)

    (result,) = run_batch(cfg).results

    assert result.outcome is RealUnitOutcome.SKIPPED
    assert result.needs_attention_reasons == [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT]
    assert [f.name for f in place.iterdir()] == ["someone else was here.stl"]
    assert [f.name for f in place.parent.iterdir()] == ["alpha"]
    assert any(cfg.stl_tmp_path.rglob("alpha.stl")) and (cfg.stl_dl_path / "alpha.zip").is_file()


def test_a_failed_unit_keeps_its_hand_set_name(tmp_path):
    """Its archive is still in stl_dl - a corrupt download is repaired or
    re-fetched, and the name typed for it should still be there when it
    is."""
    cfg = _config(tmp_path)
    _unextractable_zip(cfg.stl_dl_path / "broken.zip")
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(cfg.config_path, unit_id=unit_id, name="Repaired", source_name="broken")

    report = run_batch(cfg)

    assert report.results[0].outcome is RealUnitOutcome.FAILED
    assert (cfg.stl_dl_path / "broken.zip").is_file()
    assert name_overrides.load(cfg.config_path) == {unit_id: "Repaired"}


def test_a_mislabeled_file_is_fixed_before_the_pack_reaches_the_library(tmp_path):
    """A PNG named `.stl` is not filed as a model: the rename happens in
    stl_tmp, before scan_pack looks, so no `models` row is ever written
    for a picture."""
    import io as _io

    from PIL import Image as _Image

    buffer = _io.BytesIO()
    _Image.new("RGB", (8, 8), (200, 40, 40)).save(buffer, format="PNG")
    png = buffer.getvalue()

    cfg = _config(tmp_path)
    _make_zip(
        cfg.stl_dl_path / "wands.zip",
        {
            "images/card_preview_Fleur.stl": png,
            "wand.stl": b"a genuine header" + b"\x00" * 200,
        },
    )

    report = run_batch(cfg)
    assert report.summary.extracted_count == 1

    pack = cfg.stl_out_path / "_UNSORTED" / "wands"
    assert (pack / "images" / "card_preview_Fleur.png").read_bytes() == png
    assert not (pack / "images" / "card_preview_Fleur.stl").exists()

    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = library_db.list_packs(conn)[0]["id"]
        # The whole point: one model row, not two.
        assert [row["relative_path"] for row in library_db.list_models(conn, pack_id)] == ["wand.stl"]
    finally:
        conn.close()

    entries = read_journal(cfg.config_path, report.run_id)
    relabels = [e for e in entries if e["op"] == "relabel"]
    assert len(relabels) == 1
    assert relabels[0]["detail"] == "PNG image"
    assert relabels[0]["destination"].endswith("card_preview_Fleur.png")


def test_intake_leaves_a_real_model_alone_and_names_an_archive(tmp_path):
    """A genuine STL, whose 80-byte header is free-form and can start with
    anything, is never touched. An archive named like a model is renamed."""
    cfg = _config(tmp_path)
    _make_zip(
        cfg.stl_dl_path / "mixed.zip",
        {
            # Starts with BMP's entire two-byte signature - file_kind's
            # own "BMW chassis" example.
            "chassis.stl": b"BMW chassis, exported 2026" + b"\x00" * 200,
            "bundle.stl": b"PK\x03\x04" + b"\x00" * 200,
        },
    )

    report = run_batch(cfg)
    assert report.summary.extracted_count == 1

    pack = cfg.stl_out_path / "_UNSORTED" / "mixed"
    assert (pack / "chassis.stl").exists()
    assert (pack / "bundle.zip").exists() and not (pack / "bundle.stl").exists()
    assert not list(pack.glob("*.bmp"))
    relabels = [e for e in read_journal(cfg.config_path, report.run_id) if e["op"] == "relabel"]
    assert [(e["source"].rsplit("/", 1)[-1], e["destination"].rsplit("/", 1)[-1]) for e in relabels] == [
        ("bundle.stl", "bundle.zip")
    ]


# --- the `_img_` folder an archive carried in --


def _jpeg(text: str) -> bytes:
    """A real, decodable JPEG with a comment in it, so a test can tell
    the author's file from one the tool wrote over it."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (400, 300), (30, 90, 160)).save(buffer, format="JPEG", comment=text.encode())
    return buffer.getvalue()


def _pack_with_its_own_previews(cfg, name="Shipped Previews"):
    """One archive holding a model and an `_img_` folder of its own -
    which is kept, and never treated as the tool's own."""
    _make_zip(
        cfg.stl_dl_path / f"{name}.zip",
        {
            f"{name}/dragon.stl": _cube_stl_bytes(),
            f"{name}/_img_/dragon.jpg": _jpeg("ORIGINAL preview from the archive"),
            f"{name}/_img_/dragon_painted.jpg": _jpeg("ORIGINAL painted render"),
        },
    )
    return cfg.stl_out_path / "_UNSORTED" / name


def _comment_of(path: Path) -> bytes | None:
    from PIL import Image

    with Image.open(path) as image:
        return image.info.get("comment")


def test_an_archives_own_img_folder_is_recorded_as_the_authors(tmp_path):
    """`_img_` means "this tool's previews" everywhere in the code, and
    an archive can carry one in. Intake is the only moment the
    difference is knowable: afterwards a JPEG in there may be the
    author's or one of this tool's renders from an earlier pass."""
    cfg = _config(tmp_path)
    pack_dir = _pack_with_its_own_previews(cfg)

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id,) = conn.execute("SELECT id FROM packs").fetchone()
    originals = library_db.pack_original_images(conn, pack_id)
    conn.close()

    assert originals == {"_img_/dragon.jpg", "_img_/dragon_painted.jpg"}
    assert _comment_of(pack_dir / "_img_" / "dragon.jpg") == b"ORIGINAL preview from the archive"


def test_the_backfill_never_writes_over_a_preview_the_archive_carried_in(tmp_path):
    """The loss itself: the backfill is chained after every run, so an
    author's `_img_/<stem>.jpg` beside a model of the same stem was
    replaced by this tool's render minutes after filing - an original
    file under stl_out, gone."""
    cfg = _config(tmp_path)
    pack_dir = _pack_with_its_own_previews(cfg)

    run_batch(cfg)
    generate_missing_thumbnails(cfg)

    assert _comment_of(pack_dir / "_img_" / "dragon.jpg") == b"ORIGINAL preview from the archive"
    assert _comment_of(pack_dir / "_img_" / "dragon_painted.jpg") == b"ORIGINAL painted render"
    # And the model still got its thumbnail - the BLOB is what the card
    # draws, and it is not what was being protected.
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (model_id,) = conn.execute("SELECT id FROM models").fetchone()
    assert library_db.get_thumbnail_data(conn, model_id) is not None
    conn.close()


def test_a_packs_own_pictures_are_in_its_zip_and_the_tools_renders_are_not(tmp_path):
    """`iter_pack_files` skipped every `_img_` subfolder outright, so a
    download left the author's pictures out of the pack they came in
    with."""
    cfg = _config(tmp_path)
    _pack_with_its_own_previews(cfg)
    run_batch(cfg)
    generate_missing_thumbnails(cfg)  # writes nothing here, and would have

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id,) = conn.execute("SELECT id FROM packs").fetchone()
    originals = library_db.pack_original_images(conn, pack_id)
    conn.close()
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Shipped Previews"

    names = sorted(arcname for _, arcname in iter_pack_files(pack_dir, "Shipped Previews", originals))

    assert names == [
        "Shipped Previews/_img_/dragon.jpg",
        "Shipped Previews/_img_/dragon_painted.jpg",
        "Shipped Previews/dragon.stl",
    ]


def test_a_pack_whose_only_pictures_are_its_own_img_folder_gets_one_as_its_cover(tmp_path):
    """`find_cover` skipped anything under `_img_`, so a pack whose only
    pictures are the author's renders got the tool's model render on its
    card instead of the artwork."""
    cfg = _config(tmp_path)
    _pack_with_its_own_previews(cfg)

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id,) = conn.execute("SELECT id FROM packs").fetchone()
    cover = library_db.get_pack_cover(conn, pack_id)
    conn.close()

    assert cover is not None, "the author's own pictures are pictures"
    assert cover["relative_path"] == "_img_/dragon.jpg"


def test_a_pack_that_never_passed_through_intake_behaves_exactly_as_before(tmp_path):
    """The negative, and the reason this is recorded at intake rather
    than guessed later: a pack reconcile adopted has no rows, so its
    `_img_` folder is this tool's own previews and stays out of the zip
    and off the card."""
    cfg = _config(tmp_path)
    pack_dir = cfg.stl_out_path / "_UNSORTED" / "Adopted"
    (pack_dir / "_img_").mkdir(parents=True)
    (pack_dir / "dragon.stl").write_bytes(_cube_stl_bytes())
    (pack_dir / "_img_" / "dragon.jpg").write_bytes(_jpeg("a render this tool made"))

    reconcile_library(cfg)

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    (pack_id,) = conn.execute("SELECT id FROM packs").fetchone()
    originals = library_db.pack_original_images(conn, pack_id)
    cover = library_db.get_pack_cover(conn, pack_id)
    conn.close()

    assert originals == set()
    assert cover is None, "a preview this tool rendered is not a cover"
    names = [arcname for _, arcname in iter_pack_files(pack_dir, "Adopted", originals)]
    assert names == ["Adopted/dragon.stl"]


# --- removing a folder download, proven ---
#
# Never rmtree(ignore_errors=True) and then path.exists(): a folder the
# server may not look at would read as deleted, and a folder that would
# not go would say only "failed to delete directory".


def _refuse_unlinks_under(monkeypatch, root, name):
    """Refuse every unlink of a file called `name` beneath `root` - by
    name beside a directory fd, the way the real rmtree unlinks."""
    real_unlink = os.unlink

    def unlink(path, *args, dir_fd=None, **kwargs):
        folder = os.readlink(f"/proc/self/fd/{dir_fd}") if dir_fd is not None else os.path.dirname(os.fspath(path))
        if os.path.basename(os.fspath(path)) == name and folder.startswith(os.fspath(root)):
            raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
        return real_unlink(path, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)


def test_a_source_folder_that_cannot_be_looked_at_is_not_taken_for_deleted(tmp_path, monkeypatch):
    source = tmp_path / "stl_dl" / "Folder Pack"
    source.mkdir(parents=True)
    (source / "model.stl").write_bytes(b"x")
    real_lstat, real_stat = os.lstat, os.stat

    def refused(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) == os.fspath(source):
                raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
            return real(path, *args, **kwargs)

        return call

    monkeypatch.setattr(os, "lstat", refused(real_lstat))
    monkeypatch.setattr(os, "stat", refused(real_stat))

    with pytest.raises(RuntimeError, match="permission denied"):
        runner_mod._rmtree_or_gone(source)

    monkeypatch.undo()
    assert (source / "model.stl").exists()


def test_a_source_folder_that_will_not_go_says_why_in_the_report(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    folder = cfg.stl_dl_path / "Folder Pack"
    (folder / "sub").mkdir(parents=True)
    (folder / "model.stl").write_bytes(_cube_stl_bytes())
    (folder / "sub" / "stuck.stl").write_bytes(_cube_stl_bytes())
    _refuse_unlinks_under(monkeypatch, cfg.stl_dl_path, "stuck.stl")

    report = run_batch(cfg)

    detail = report.results[0].error_detail
    assert "failed to delete directory" in detail
    assert "sub/stuck.stl: permission denied" in detail
    assert (folder / "sub" / "stuck.stl").exists()


# --- names that are not UTF-8, and sets inside ------------


def _zip_with_a_dos_name(path, data: bytes) -> None:
    """A zip naming its picture in code page 850, without the UTF-8
    mark. Python's zipfile writes no such name, so a placeholder of the
    same length is written and its bytes put right in both headers."""
    _make_zip(path, {"Chess/images/Xadrez coloca@#o das pe@as.png": data, "Chess/King.stl": b"solid"})
    raw = path.read_bytes()
    raw = raw.replace(b"coloca@#o das pe@as", b"coloca\x87\xc6o das pe\x87as")
    path.write_bytes(raw)


def test_a_name_that_is_not_utf8_arrives_read_in_its_code_page(tmp_path):
    """The Models share refused the raw name, and the download failed
    twice; it is read on the way in, and the report says so."""
    from omnichest3d.report.render import render_run_report_html, render_run_report_text

    cfg = _config(tmp_path)
    _zip_with_a_dos_name(cfg.stl_dl_path / "Sumerian Chess.zip", b"png-bytes")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1, [r.error_detail for r in report.results]
    pack = cfg.stl_out_path / "_UNSORTED" / "Sumerian Chess"
    assert (pack / "images" / "Xadrez colocação das peças.png").read_bytes() == b"png-bytes"
    [result] = report.results
    assert result.names_read == [
        ("images/Xadrez coloca\\x87\\xc6o das pe\\x87as.png", "images/Xadrez colocação das peças.png")
    ]
    relabels = [e for e in read_journal(cfg.config_path, report.run_id) if e["op"] == "relabel"]
    assert [e["detail"] for e in relabels] == ["its name was not UTF-8: read in code page 850"]
    html = render_run_report_html(report)
    assert "Names read in an old code page (1)" in html
    assert "images/Xadrez coloca\\x87\\xc6o das pe\\x87as.png</td>" in html
    assert "Sumerian Chess: images/Xadrez coloca" in render_run_report_text(report)


def test_a_zips_own_unicode_name_is_the_name_the_run_files(tmp_path):
    """A zip from Info-ZIP or 7-Zip names an entry in a legacy code page
    and its Unicode Path field beside it: the pre-check plans it, the run
    files `Голова.stl` from the field, and only the entry whose field's
    checksum is another name's is read in a code page and listed as such."""
    from tests.unit.test_dos_names import GLOWA, GOLOVA, unicode_path_field, zip_with_legacy_names

    cfg = _config(tmp_path)
    zip_with_legacy_names(
        cfg.stl_dl_path / "Pack.zip",
        {
            b"King.stl": (_cube_stl_bytes(), b""),
            GOLOVA: (_another_cube(), unicode_path_field("Голова.stl", GOLOVA)),
            GLOWA: (b"glowa", unicode_path_field("Wrong.stl", b"another name")),
        },
    )

    assert [plan.outcome.value for plan in run_dry_run(cfg).unit_plans] == ["planned"]
    report = run_batch(cfg)

    assert report.summary.extracted_count == 1, [r.error_detail for r in report.results]
    pack = cfg.stl_out_path / "_UNSORTED" / "Pack"
    assert (pack / "Голова.stl").read_bytes() == _another_cube()
    [result] = report.results
    assert result.names_read == [("G\\x88owa.stl", "Gêowa.stl")]


# --- a download whose own name is not UTF-8 ---------


def _touch_raw(folder: Path, raw: bytes, data: bytes) -> None:
    with open(os.path.join(os.fsencode(folder), raw), "wb") as fh:
        fh.write(data)


def _another_cube() -> bytes:
    """A cube whose bytes are not `_cube_stl_bytes()`'s: its header differs."""
    return b"another cube".ljust(80, b" ") + _cube_stl_bytes()[80:]


def test_a_download_whose_own_name_is_not_utf8_is_renamed_and_every_download_filed(tmp_path):
    """`T\\xeate.stl` beside `Knight.stl` stopped the pre-check and the
    run, and nothing was filed. The pre-check renames it in stl_dl to its
    reading in a DOS code page, and its row says so, again on a later
    pre-check; the run files both, and its report names the rename the
    pre-check made."""
    from omnichest3d.report.models import UnitOutcome
    from omnichest3d.report.render import render_run_report_html, render_run_report_text

    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "Knight.stl").write_bytes(_cube_stl_bytes())
    _touch_raw(cfg.stl_dl_path, b"T\xeate.stl", _another_cube())

    first = run_dry_run(cfg)

    assert sorted(os.listdir(cfg.stl_dl_path)) == ["Knight.stl", "TÛte.stl"]
    note = "“TÛte.stl” was called “T\\xeate.stl”, a name in the old code page 850."
    for precheck in (first, run_dry_run(cfg)):
        rows = {up.unit.display_name: up for up in precheck.unit_plans}
        assert sorted(rows) == ["Knight", "TÛte"]
        assert {up.outcome for up in rows.values()} == {UnitOutcome.PLANNED}
        assert note in rows["TÛte"].notes
        assert not any("was called" in n for n in rows["Knight"].notes)
        assert precheck.names_not_read == []

    report = run_batch(cfg)

    assert report.summary.extracted_count == 2, [r.error_detail for r in report.results]
    assert os.listdir(cfg.stl_dl_path) == []
    assert (cfg.stl_out_path / "_UNSORTED" / "TÛte" / "TÛte.stl").read_bytes() == _another_cube()
    read = {r.unit.display_name: r.names_read for r in report.results}
    assert read == {"Knight": [], "TÛte": [("T\\xeate.stl", "TÛte.stl")]}
    assert "Names read in an old code page (1)" in render_run_report_html(report)
    assert "TÛte: T\\xeate.stl -> TÛte.stl" in render_run_report_text(report)
    # Filed and gone from stl_dl, so the next pre-check forgets the name.
    run_dry_run(cfg)
    assert '"read": {}' in (cfg.config_path / "download_names_read.json").read_text(encoding="utf-8")


def test_a_download_the_folder_will_not_rename_is_listed_and_every_other_goes_on(tmp_path, monkeypatch):
    """Where the share refuses the rename, the download stays as it is,
    listed under Attention required, and the run files the rest."""
    from omnichest3d.execution import dos_names
    from omnichest3d.report.render import (
        render_dry_run_html,
        render_dry_run_summary_html,
        render_json,
        render_run_report_html,
        render_run_report_json,
        render_run_summary_html,
        render_text,
    )

    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "Knight.stl").write_bytes(_cube_stl_bytes())
    _make_zip(tmp_path / "made.zip", {"a.stl": _another_cube()})
    _touch_raw(cfg.stl_dl_path, b"T\xeate Pack.zip", (tmp_path / "made.zip").read_bytes())

    def refuse(folder, raw):
        raise OSError(errno.EROFS, os.strerror(errno.EROFS))

    monkeypatch.setattr(dos_names, "rename", refuse)

    precheck = run_dry_run(cfg)

    assert [up.unit.display_name for up in precheck.unit_plans] == ["Knight"]
    assert precheck.names_not_read == ["T\\xeate Pack.zip"]
    for editable in (False, True):
        html = render_dry_run_html(precheck, editable=editable)
        assert "Attention required</th><td>1</td>" in render_dry_run_summary_html(precheck)
        assert "<h4>Attention required (1)</h4>" in html
        assert "<tr><td>T\\xeate Pack.zip</td>" in html
        assert "the download folder refused a new name. Rename the download yourself." in html
    assert "T\\xeate Pack.zip -> name not UTF-8" in render_text(precheck)
    assert "Needs attention:      1" in render_text(precheck)
    assert '"names_not_read": [\n    "T\\\\xeate Pack.zip"\n  ]' in render_json(precheck)

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1
    assert report.names_not_read == ["T\\xeate Pack.zip"]
    assert os.listdir(os.fsencode(cfg.stl_dl_path)) == [b"T\xeate Pack.zip"]
    html = render_run_report_html(report)
    assert "Skipped</th><td>1</td>" in render_run_summary_html(report)
    assert "<h4>Skipped items: Attention required in Prepare (1)</h4>" in html
    assert "<tr><td>T\\xeate Pack.zip</td>" in html
    assert '"names_not_read": [' in render_run_report_json(report)


def test_a_set_of_volumes_inside_a_download_arrives_whole(tmp_path):
    """The B3DWARF Neptune download, whose inner `(Stl Pre
    Supported).part1.rar` and `.part2.rar` were opened one by one."""
    import subprocess

    cfg = _config(tmp_path)
    work = tmp_path / "work"
    (work / "Pre Supported").mkdir(parents=True)
    boot = os.urandom(25_000)
    (work / "Pre Supported" / "Boot.stl").write_bytes(boot)
    subprocess.run(
        ["rar", "a", "-ma5", "-m0", "-v10k", "-idq", "-r", str(work / "Pre Supported.rar"), "Pre Supported"],
        cwd=work,
        check=True,
        capture_output=True,
    )
    volumes = sorted(work.glob("Pre Supported.part*.rar"))
    assert len(volumes) >= 3
    with zipfile.ZipFile(cfg.stl_dl_path / "Neptune.zip", "w") as zf:
        for volume in volumes:
            zf.write(volume, f"Neptune/{volume.name}")
        zf.writestr("Neptune/Bust.stl", b"solid")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1, [r.error_detail for r in report.results]
    pack = cfg.stl_out_path / "_UNSORTED" / "Neptune"
    assert (pack / "Pre Supported" / "Boot.stl").read_bytes() == boot
    assert not list(pack.rglob("*.rar"))


# --- A run files only what its Prepare listed ---


def test_a_run_files_only_the_downloads_its_prepare_listed(tmp_path):
    """Run takes only what Prepare listed. The one that arrived later
    stays in stl_dl, untouched, and the report names it."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": _cube_stl_bytes()})
    listed = prepared_list.of(run_dry_run(cfg))
    late = cfg.stl_dl_path / "Late arrival.zip"
    _make_zip(late, {"body.stl": _cube_stl_bytes()})
    before = late.read_bytes()

    report = run_batch(cfg, listed=listed)

    assert report.summary.total_units == 1 and report.summary.extracted_count == 1
    assert (cfg.stl_out_path / "_UNSORTED" / "Wyvern").is_dir()
    assert not (cfg.stl_dl_path / "Wyvern.zip").exists()
    assert report.not_listed == ["Late arrival"]
    assert late.read_bytes() == before
    assert not (cfg.stl_out_path / "_UNSORTED" / "Late arrival").exists()
    assert [r.unit.display_name for r in report.results] == ["Wyvern"]


def test_a_download_that_arrived_later_holds_back_none_prepare_listed(tmp_path):
    """Left out before anything is planned, so it takes no name: the two
    names come to one folder, and the late one, first in scan order,
    would have parked the listed one as a second download heading for
    the same name."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon_f85c8126fe @Print3DHouse.zip", {"body.stl": _cube_stl_bytes()})
    listed = prepared_list.of(run_dry_run(cfg))
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": _cube_stl_bytes()})

    report = run_batch(cfg, listed=listed)

    assert report.summary.extracted_count == 1
    assert [r.unit.display_name for r in report.results] == ["Dragon_f85c8126fe @Print3DHouse"]
    assert (cfg.stl_out_path / "_UNSORTED" / "Dragon").is_dir()
    assert (cfg.stl_dl_path / "Dragon.zip").exists()
    assert report.not_listed == ["Dragon"]


# --- And as its Prepare saw it ---


def _left_for_the_next_prepare(cfg, listed, *names) -> None:
    """A run pressed after `listed` leaves everything in stl_dl as it is,
    files nothing, and names `names`."""
    before = {p: p.read_bytes() for p in cfg.stl_dl_path.rglob("*") if p.is_file()}
    report = run_batch(cfg, listed=listed)
    assert report.not_listed == list(names)
    assert report.results == []
    assert {p: p.read_bytes() for p in cfg.stl_dl_path.rglob("*") if p.is_file()} == before
    assert [p for p in cfg.stl_out_path.rglob("*") if p.is_file()] == []


def test_a_download_that_finished_arriving_after_prepare_is_left(tmp_path):
    """Listed as still arriving, it had no name or category box, and the
    run filed it under what the tool chose."""
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Dragon.zip"
    _make_zip(archive, {"body.stl": _cube_stl_bytes(), "arm.stl": _cube_stl_bytes()})
    whole = archive.read_bytes()
    archive.write_bytes(whole[: len(whole) // 2])
    report = run_dry_run(cfg)
    assert report.unit_plans[0].needs_attention_reasons == [NeedsAttentionReason.INCOMPLETE_ARCHIVE]
    archive.write_bytes(whole)

    _left_for_the_next_prepare(cfg, prepared_list.of(report), "Dragon")


def test_a_download_still_arriving_is_still_said_to_be(tmp_path):
    """Nothing changed since Prepare, so it is on the list, and the run
    says what Prepare said."""
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Dragon.zip"
    _make_zip(archive, {"body.stl": _cube_stl_bytes()})
    archive.write_bytes(archive.read_bytes()[:200])

    report = run_batch(cfg, listed=prepared_list.of(run_dry_run(cfg)))

    assert report.not_listed == []
    assert report.results[0].needs_attention_reasons == [NeedsAttentionReason.INCOMPLETE_ARCHIVE]


@pytest.mark.parametrize("change", ["a file added", "a file edited to the same size"])
def test_a_folder_that_changed_after_prepare_is_left(tmp_path, change):
    cfg = _config(tmp_path)
    folder = cfg.stl_dl_path / "Goblins"
    (folder / "parts").mkdir(parents=True)
    (folder / "parts" / "goblin.stl").write_bytes(b"goblin")
    os.utime(folder / "parts" / "goblin.stl", (1_700_000_000, 1_700_000_000))
    listed = prepared_list.of(run_dry_run(cfg))
    if change == "a file added":
        (folder / "parts" / "late.stl").write_bytes(b"late")
    else:
        (folder / "parts" / "goblin.stl").write_bytes(b"GOBLIN")

    _left_for_the_next_prepare(cfg, listed, "Goblins")


def test_another_archive_saved_under_a_listed_name_is_left(tmp_path):
    """The run filed it under the name typed for the first, which it
    still has for the next Prepare."""
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "Knight.zip"
    _make_zip(archive, {"knight.stl": _cube_stl_bytes()})
    report = run_dry_run(cfg)
    unit_id = report.unit_plans[0].unit.unit_id
    name_overrides.set_name(cfg.config_path, unit_id=unit_id, name="Knight of the Rose", source_name="Knight.zip")
    _make_zip(archive, {"tank.stl": _cube_stl_bytes(), "tracks.stl": _cube_stl_bytes()})

    _left_for_the_next_prepare(cfg, prepared_list.of(report), "Knight")

    assert name_overrides.load(cfg.config_path) == {unit_id: "Knight of the Rose"}


@pytest.mark.parametrize("name", ["Ogre.jpg", "Ogre.part1_6"])
def test_a_picture_that_arrived_after_prepare_is_left(tmp_path, name):
    """Named after a listed download, by its extension or told by its
    bytes: the pack is filed as Prepare showed it."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Ogre.zip", {"ogre.stl": _cube_stl_bytes()})
    listed = prepared_list.of(run_dry_run(cfg))
    Image.new("RGB", (32, 32), (5, 5, 5)).save(cfg.stl_dl_path / name, "JPEG")

    report = run_batch(cfg, listed=listed)

    assert report.summary.extracted_count == 1 and report.not_listed == [name]
    assert [p.name for p in cfg.stl_dl_path.iterdir()] == [name]
    assert [p.name for p in (cfg.stl_out_path / "_UNSORTED" / "Ogre").iterdir()] == ["ogre.stl"]


def test_a_picture_put_with_a_download_after_prepare_goes_with_it(tmp_path):
    """Prepare listed it, a lone picture then, and the admin chose its
    download on the list: the run takes it."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Ogre.zip", {"ogre.stl": _cube_stl_bytes()})
    Image.new("RGB", (32, 32), (5, 5, 5)).save(cfg.stl_dl_path / "painted.jpg", "JPEG")
    report = run_dry_run(cfg)
    ids = {up.unit.display_name: up.unit.unit_id for up in report.unit_plans}
    cover_choices.set_for(
        cfg.config_path, unit_id=ids["painted.jpg"], target_unit_id=ids["Ogre"],
        source_name="painted.jpg", target_name="Ogre",
    )

    run = run_batch(cfg, listed=prepared_list.of(report))

    assert run.not_listed == [] and list(cfg.stl_dl_path.iterdir()) == []
    assert (cfg.stl_out_path / "_UNSORTED" / "Ogre" / "Ogre.jpg").exists()


def test_a_pack_set_waits_for_a_member_that_changed_after_prepare(tmp_path):
    """Three downloads put in one pack set, and one is another file by
    the time of the run. Built without it, the set's pack could not take
    it in later."""
    cfg = _config(tmp_path)
    for part in ("Body", "Arms", "Base"):
        _make_zip(cfg.stl_dl_path / f"{part}.zip", {f"{part}.stl": part.encode()})
        pack_sets.set_for(
            cfg.config_path, unit_id=unit_id_of_name(f"{part}.zip"), name="Hero", source_name=f"{part}.zip"
        )
    listed = prepared_list.of(run_dry_run(cfg))
    _make_zip(cfg.stl_dl_path / "Base.zip", {"Base.stl": b"a round one"})
    before = _snapshot(cfg.stl_dl_path)

    report = run_batch(cfg, listed=listed)

    assert report.not_listed == ["Base"]
    assert [(r.unit.display_name, r.needs_attention_reasons) for r in report.results] == [
        ("Arms", [NeedsAttentionReason.PACK_SET_INCOMPLETE]),
        ("Body", [NeedsAttentionReason.PACK_SET_INCOMPLETE]),
    ]
    assert _snapshot(cfg.stl_dl_path) == before
    (plan,) = run_dry_run(cfg, listed=listed).pack_sets
    assert pack_set_state(plan) == "Waiting for Base: it changed after Prepare."

    # One deleted since is no member any more, as ever.
    (cfg.stl_dl_path / "Base.zip").unlink()
    run_batch(cfg, listed=listed)
    assert sorted(p.name for p in (cfg.stl_out_path / "_UNSORTED" / "Hero").rglob("*.stl")) == ["Arms.stl", "Body.stl"]


def test_with_no_list_a_run_files_every_download(tmp_path):
    """`omnichest3d run` has no list, and files as it always has."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Wyvern.zip", {"body.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "Late arrival.zip", {"body.stl": _cube_stl_bytes()})

    report = run_batch(cfg)

    assert report.summary.extracted_count == 2 and report.not_listed == []
    assert not list(cfg.stl_dl_path.glob("*.zip"))
