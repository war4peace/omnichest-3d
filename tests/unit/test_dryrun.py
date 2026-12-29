import io
import os
import subprocess
import threading
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.execution.signatures import hash_source
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning import name_overrides
from omnichest3d.planning import pack_sets
from omnichest3d.planning import dryrun as dryrun_mod
from omnichest3d.planning.dryrun import find_duplicate_destinations, run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, UnitOutcome
from omnichest3d.report.render import pack_set_hold_sentences, pack_set_notes

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])

# planning/completeness.py's "this file has a readable end" verdict, for
# the tests whose fixture is deliberately a header and not a whole
# archive.
_COMPLETE_STUB = namedtuple("_Completeness", ["incomplete", "detail"])(False, "")


def _touch(path, size=0):
    """A source file in stl_dl - a REAL archive when the name says it is
    one.

    Not `size` bytes of filler whatever the extension: the pre-check
    asks an archive for its own end marker before it plans anything, and
    ten bytes of filler is - correctly - a truncated zip.

    So the fixture makes a real one, padded to roughly `size` so the
    free-space and dataset-size assertions still mean what they did. A
    non-archive extension still gets plain filler; a `.rar` cannot be
    built (nothing here can create one) and is left as filler too, which
    every test using one already treats as an incomplete multipart set.
    """
    ext = path.suffix.lower().lstrip(".")
    if ext == "zip":
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("model.stl", b"x" * max(size, 1))
        return
    if ext == "7z":
        payload = path.parent / f".{path.stem}.payload"
        payload.write_bytes(b"x" * max(size, 1))
        subprocess.run(
            ["7z", "a", "-mx=0", str(path), str(payload)], check=True, capture_output=True
        )
        payload.unlink()
        return
    path.write_bytes(b"x" * size)


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(
        freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4)
    )


def _archive_bytes(payload: bytes) -> bytes:
    """Deterministic bytes of a real zip holding `payload`.

    The already-in-library tests below compare a recorded pack's
    source_hash against a re-download's, so both sides need the SAME
    bytes - and, bytes that are a readable zip. Deterministic because
    zipfile stamps a date from the ZipInfo it is given, and an unstamped
    one would make two identical payloads hash differently.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        info = zipfile.ZipInfo("model.stl", date_time=(2026, 1, 1, 0, 0, 0))
        zf.writestr(info, payload)
    return buffer.getvalue()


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


def test_mixed_batch_produces_correct_outcomes(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    _touch(cfg.stl_dl_path / "WARDEN.part09.rar", size=10)  # incomplete
    _touch(cfg.stl_dl_path / "orphan.pdf", size=10)

    report = run_dry_run(cfg)

    assert report.summary.total_units == 3
    assert report.summary.planned_count == 1
    assert report.summary.needs_attention_count == 2

    by_display = {up.unit.display_name: up for up in report.unit_plans}
    assert by_display["single"].outcome is UnitOutcome.PLANNED
    assert by_display["single"].destination.stl_tmp_folder_name == "single"

    assert by_display["WARDEN"].outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.INCOMPLETE_MULTIPART_GROUP in by_display["WARDEN"].needs_attention_reasons

    assert by_display["orphan.pdf"].outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.UNRECOGNIZED_FORMAT in by_display["orphan.pdf"].needs_attention_reasons


def test_one_unit_that_raises_does_not_end_the_pre_check_for_the_others(tmp_path, monkeypatch):
    """The runner has always isolated a failing unit; this loop - which
    the runner calls first - did not, so one archive a tool answered
    strangely ended the pre-check for everything in stl_dl."""
    cfg = _config(tmp_path)
    for name in ("Good Pack.zip", "Odd Names.zip"):
        with zipfile.ZipFile(cfg.stl_dl_path / name, "w") as zf:
            zf.writestr("model.stl", b"solid")
    real_check = dryrun_mod.check_unit_is_complete

    def check(unit):
        if unit.display_name == "Odd Names":
            raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid continuation byte")
        return real_check(unit)

    monkeypatch.setattr(dryrun_mod, "check_unit_is_complete", check)

    report = run_dry_run(cfg)

    by_name = {up.unit.display_name: up for up in report.unit_plans}
    assert by_name["Good Pack"].outcome is UnitOutcome.PLANNED
    odd = by_name["Odd Names"]
    assert odd.outcome is UnitOutcome.NEEDS_ATTENTION
    assert odd.needs_attention_reasons == [NeedsAttentionReason.PRECHECK_ERROR]
    assert odd.notes[0].startswith("The error: UnicodeDecodeError")


def test_a_missing_archive_program_holds_only_what_needs_it(tmp_path, monkeypatch):
    """A program is missing: the archives that program reads are held,
    with their own reason, and everything else is checked and planned as
    usual."""
    from omnichest3d.execution import archive_tools

    cfg = _config(tmp_path)
    with zipfile.ZipFile(cfg.stl_dl_path / "Good Pack.zip", "w") as zf:
        zf.writestr("model.stl", b"solid")
    (cfg.stl_dl_path / "Dragon.rar").write_bytes(b"Rar!\x1a\x07\x01\x00" + b"x" * 200)
    monkeypatch.setattr(archive_tools, "UNRAR_BIN", "unrar-not-installed")
    monkeypatch.setitem(archive_tools.TOOL_FOR_EXT, "rar", "unrar-not-installed")

    report = run_dry_run(cfg)

    by_name = {up.unit.display_name: up for up in report.unit_plans}
    assert by_name["Good Pack"].outcome is UnitOutcome.PLANNED
    held = by_name["Dragon"]
    assert held.outcome is UnitOutcome.NEEDS_ATTENTION
    assert held.needs_attention_reasons == [NeedsAttentionReason.ARCHIVE_TOOL_MISSING]
    assert "is not installed" in held.notes[0]
    # Not "still downloading": the clock must not upgrade a missing
    # program into a file that is still arriving.
    assert NeedsAttentionReason.STILL_BEING_WRITTEN not in held.needs_attention_reasons


def test_a_folder_of_the_packs_name_at_the_top_of_stl_tmp_is_no_collision(tmp_path):
    """A run extracts into a folder of its own, so a folder of the pack's
    name at the top of stl_tmp is in nobody's way. It can be another
    program's, and is left as it is, files and all."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    theirs = cfg.stl_tmp_path / "single"
    theirs.mkdir()
    (theirs / "their_file.bin").write_bytes(b"real content")

    up = run_dry_run(cfg).unit_plans[0]

    assert up.outcome is UnitOutcome.PLANNED
    assert (theirs / "their_file.bin").read_bytes() == b"real content"


def test_an_empty_folder_of_the_packs_name_in_stl_tmp_is_left_alone(tmp_path):
    """The pre-check does not remove an empty folder of the pack's name
    at the top of stl_tmp. On a share other programs use too, it can be
    theirs."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    theirs = cfg.stl_tmp_path / "single"
    (theirs / "incomplete").mkdir(parents=True)

    up = run_dry_run(cfg).unit_plans[0]

    assert up.outcome is UnitOutcome.PLANNED
    assert (theirs / "incomplete").is_dir()


def _zip_holding(path: Path, payload: bytes) -> Path:
    """A real zip, because these two tests turn on the archive's own
    bytes hashing differently - _touch would give two units the same
    content and the second would be an already-in-library skip."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("model.stl", payload)
    return path


def test_a_name_clash_says_what_is_on_the_name_and_that_it_is_not_this(tmp_path):
    """Are only the names identical, or is the pack the same?

    Only the names - and that is measured rather than inferred: the
    download's files were looked up in the content index and the pack on
    the name holds none of them. The note says exactly that, names the
    pack, and no longer calls it "a DIFFERENT pack", which was a
    conclusion drawn from one archive hash.
    """
    from omnichest3d.execution.runner import run_batch

    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Hornboy.zip", b"one thing")
    run_batch(cfg)
    # A DIFFERENT archive that resolves to the same folder name.
    _zip_holding(cfg.stl_dl_path / "Hornboy.zip", b"something else entirely")

    report = run_dry_run(cfg)
    up = report.unit_plans[0]

    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons
    # Not an already-in-library skip: the content genuinely differs.
    assert NeedsAttentionReason.ALREADY_IN_LIBRARY not in up.needs_attention_reasons
    note = "; ".join(up.notes)
    assert "The pack “Hornboy”, added on " in note
    assert "has none of the files of this download" in note
    # That nothing else holds it is not said.
    assert "in no pack" not in note
    assert "DIFFERENT" not in note


def test_a_folder_the_library_never_recorded_says_that_instead(tmp_path):
    """The other answer, and it is a different one: a folder somebody put
    there by hand has nothing to compare against, and saying "a different
    pack" about it would be a claim the tool cannot support."""
    cfg = _config(tmp_path)
    # A library that exists but has never heard of this folder - which is
    # the case being tested. With no database at all the answer is a
    # different (and also true) sentence; see the no-db branch.
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    conn.close()
    _zip_holding(cfg.stl_dl_path / "Hornboy.zip", b"one thing")
    (cfg.stl_out_path / "_UNSORTED" / "Hornboy").mkdir(parents=True)
    (cfg.stl_out_path / "_UNSORTED" / "Hornboy" / "by_hand.stl").write_bytes(b"x" * 90)

    report = run_dry_run(cfg)
    up = report.unit_plans[0]

    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons
    note = "; ".join(up.notes)
    assert "the library does not list the folder as a pack" in note
    assert "DIFFERENT pack" not in note


def test_stl_out_collision_routes_to_needs_attention(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    (cfg.stl_out_path / "_UNSORTED" / "single").mkdir(parents=True)  # pre-existing categorized destination

    report = run_dry_run(cfg)
    up = report.unit_plans[0]
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons


def _accept_pack(cfg, name, content: bytes) -> None:
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    dest = cfg.stl_out_path / "_UNSORTED" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"whatever is inside the pack")

    fake_source = cfg.stl_dl_path / f"__seed_{name}.zip"
    fake_source.write_bytes(_archive_bytes(content))
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE,
        display_name=name,
        sources=(
            SourceFile(
                name=fake_source.name,
                path=fake_source,
                size_bytes=fake_source.stat().st_size,
                ext="zip",
            ),
        ),
    )
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=[str(fake_source)],
        destination_path=str(dest),
        outcome="extracted",
        source_hash=hash_source(unit),
    )
    library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    conn.close()
    fake_source.unlink()  # the real source has since been deleted by accept - only the DB row remains


def test_same_destination_and_content_is_already_in_library_not_generic_collision(tmp_path):
    cfg = _config(tmp_path)
    content = b"identical archive bytes"
    _accept_pack(cfg, "single", content)
    (cfg.stl_dl_path / "single.zip").write_bytes(_archive_bytes(content))  # exact re-download

    report = run_dry_run(cfg)

    up = next(up for up in report.unit_plans if up.unit.display_name == "single")
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.ALREADY_IN_LIBRARY in up.needs_attention_reasons
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT not in up.needs_attention_reasons
    assert any("The pack “single” in _UNSORTED was made from this archive" in n for n in up.notes)


def test_already_in_library_only_unit_counted_separately_from_needs_attention(tmp_path):
    # A unit whose ONLY reason is ALREADY_IN_LIBRARY is a routine,
    # already-handled repeat, not a genuine problem needing a human
    # - counted in its own summary bucket, excluded from
    # needs_attention_count, so "Attention required" stays meaningful once a
    # growing library means most re-scanned units are repeats.
    cfg = _config(tmp_path)
    content = b"identical archive bytes"
    _accept_pack(cfg, "single", content)
    (cfg.stl_dl_path / "single.zip").write_bytes(_archive_bytes(content))  # exact re-download

    report = run_dry_run(cfg)

    assert report.summary.already_in_library_count == 1
    assert report.summary.needs_attention_count == 0


def test_a_genuine_collision_with_no_library_match_stays_needs_attention(tmp_path):
    # A real, separate problem (here: a different-content collision, so
    # ALREADY_IN_LIBRARY never matches at all) must land in the real
    # needs-attention bucket, not get miscounted into the quiet one -
    # the split must only ever pull out the exact ALREADY_IN_LIBRARY-only
    # case, nothing else.
    cfg = _config(tmp_path)
    _accept_pack(cfg, "single", b"original archive bytes")
    (cfg.stl_dl_path / "single.zip").write_bytes(_archive_bytes(b"a completely different archive"))

    report = run_dry_run(cfg)

    assert report.summary.already_in_library_count == 0
    assert report.summary.needs_attention_count == 1


def test_same_destination_different_content_still_generic_collision_only(tmp_path):
    cfg = _config(tmp_path)
    _accept_pack(cfg, "single", b"original archive bytes")
    (cfg.stl_dl_path / "single.zip").write_bytes(_archive_bytes(b"a completely different archive"))

    report = run_dry_run(cfg)

    up = next(up for up in report.unit_plans if up.unit.display_name == "single")
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons
    assert NeedsAttentionReason.ALREADY_IN_LIBRARY not in up.needs_attention_reasons


def test_identical_content_under_a_different_filename_still_flagged(tmp_path):
    # The headline capability of the redesign: a pack re-downloaded under
    # a DIFFERENT name resolves to a different, non-colliding destination
    # - but must still be flagged, since the content is a real duplicate.
    cfg = _config(tmp_path)
    content = b"identical archive bytes, different filename"
    _accept_pack(cfg, "original name", content)
    (cfg.stl_dl_path / "totally different name.zip").write_bytes(_archive_bytes(content))

    report = run_dry_run(cfg)

    up = next(up for up in report.unit_plans if up.unit.display_name == "totally different name")
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.ALREADY_IN_LIBRARY in up.needs_attention_reasons
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT not in up.needs_attention_reasons
    assert any("original name" in n for n in up.notes)


def test_no_db_file_means_no_db_created_and_generic_collision_still_works(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    (cfg.stl_out_path / "_UNSORTED" / "single").mkdir(parents=True)

    assert not library_db.db_path(cfg.config_path).exists()
    report = run_dry_run(cfg)
    assert not library_db.db_path(cfg.config_path).exists()  # never created just by dry-running

    up = report.unit_plans[0]
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons


def test_duplicate_pair_routes_to_needs_attention(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Stillwood Forest Rose.zip", size=10)
    (cfg.stl_dl_path / "Stillwood Forest Rose").mkdir()

    report = run_dry_run(cfg)
    assert report.summary.total_units == 1
    up = report.unit_plans[0]
    assert up.unit.kind is IntakeKind.DUPLICATE_PAIR
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.FOLDER_ARCHIVE_DUPLICATE in up.needs_attention_reasons


def test_duplicate_pair_verified_identical_becomes_planned(tmp_path):
    cfg = _config(tmp_path)
    folder = cfg.stl_dl_path / "Stillwood Forest Rose"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)
    with zipfile.ZipFile(cfg.stl_dl_path / "Stillwood Forest Rose.zip", "w") as zf:
        zf.writestr("model.stl", b"x" * 100)

    report = run_dry_run(cfg)

    up = report.unit_plans[0]
    assert up.unit.kind is IntakeKind.DUPLICATE_PAIR
    assert up.outcome is UnitOutcome.PLANNED
    assert up.needs_attention_reasons == []
    assert any("The folder has every file of the archive" in n for n in up.notes)
    assert up.destination.stl_tmp_folder_name == "Stillwood Forest Rose"


def test_duplicate_pair_verified_unsafe_stays_needs_attention_with_note(tmp_path):
    cfg = _config(tmp_path)
    folder = cfg.stl_dl_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)
    with zipfile.ZipFile(cfg.stl_dl_path / "Pack.zip", "w") as zf:
        zf.writestr("model.stl", b"x" * 100)
        zf.writestr("extra_only_in_archive.stl", b"z" * 20)

    report = run_dry_run(cfg)

    up = report.unit_plans[0]
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.FOLDER_ARCHIVE_DUPLICATE in up.needs_attention_reasons
    assert any("The folder lacks 1 file of the archive." in n for n in up.notes)


def test_marketing_strings_db_version_is_populated(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)

    report = run_dry_run(cfg)

    assert isinstance(report.marketing_strings_db_version, int)


def test_zero_filesystem_writes(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    _touch(cfg.stl_dl_path / "loose_model.stl", size=10)

    before_dl = sorted(p.name for p in cfg.stl_dl_path.iterdir())
    before_tmp = sorted(p.name for p in cfg.stl_tmp_path.iterdir())
    before_out = sorted(p.name for p in cfg.stl_out_path.iterdir())

    run_dry_run(cfg)

    assert sorted(p.name for p in cfg.stl_dl_path.iterdir()) == before_dl
    assert sorted(p.name for p in cfg.stl_tmp_path.iterdir()) == before_tmp
    assert sorted(p.name for p in cfg.stl_out_path.iterdir()) == before_out


class _RecordingProgress:
    """Records every DryRunProgress callback call, in order, for
    assertion - see planning.dryrun.DryRunProgress."""

    def __init__(self):
        self.calls: list[tuple] = []

    def scan_started(self):
        self.calls.append(("scan_started",))

    def scan_finished(self, total_units):
        self.calls.append(("scan_finished", total_units))

    def unit_started(self, index, total, name):
        self.calls.append(("unit_started", index, total, name))

    def unit_finished(self, index, total, name, elapsed_seconds):
        self.calls.append(("unit_finished", index, total, name, elapsed_seconds))


def test_on_progress_reports_scan_and_each_unit_in_order(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    _touch(cfg.stl_dl_path / "orphan.pdf", size=10)

    progress = _RecordingProgress()
    report = run_dry_run(cfg, on_progress=progress)

    assert progress.calls[0] == ("scan_started",)
    assert progress.calls[1] == ("scan_finished", 2)

    # Two units -> unit_started/unit_finished pairs, in the same order
    # run_dry_run actually processed them (alphabetical by display_name:
    # "orphan.pdf" before "single").
    names_in_order = [c[3] for c in progress.calls if c[0] == "unit_started"]
    assert names_in_order == ["orphan.pdf", "single"]

    finished = [c for c in progress.calls if c[0] == "unit_finished"]
    assert len(finished) == 2
    for index, (_, call_index, total, _name, elapsed) in enumerate(finished):
        assert call_index == index
        assert total == 2
        assert elapsed >= 0

    assert report.summary.total_units == 2


def test_on_progress_defaults_to_none_and_changes_nothing(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)

    # No on_progress passed - must behave identically to before this
    # feature existed (the CLI doesn't pass one at all).
    report = run_dry_run(cfg)
    assert report.summary.total_units == 1


def test_two_separate_dry_run_calls_hash_an_unchanged_unit_only_once(tmp_path, monkeypatch):
    # The actual real-world scenario reported: Pre-check followed by Run
    # (each a fully independent call to run_dry_run - Run's own internal
    # re-verify pass has no other connection to a prior Pre-check) must
    # not pay the expensive full-content hash twice for a file that
    # hasn't changed in between. source_hash_cache (library_db.py),
    # consulted by planning/library_match.py, is what makes this work.
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    conn.close()

    run_dry_run(cfg)  # simulates Pre-check - populates the cache

    import omnichest3d.execution.signatures as signatures_mod

    real_hash_source = signatures_mod.hash_source
    calls = []

    def counting_hash_source(unit):
        calls.append(unit)
        return real_hash_source(unit)

    monkeypatch.setattr(signatures_mod, "hash_source", counting_hash_source)
    import omnichest3d.planning.library_match as library_match_mod

    monkeypatch.setattr(library_match_mod, "hash_source", counting_hash_source)

    run_dry_run(cfg)  # simulates Run's own internal re-verify pass

    assert calls == []  # the unchanged archive was never re-hashed


def test_two_separate_dry_run_calls_exact_size_an_unchanged_unit_only_once(tmp_path, monkeypatch):
    # Same real-world scenario as the hash-cache test above, for the
    # OTHER expensive step: profiling found exact-size estimation (real
    # archive extraction, not hashing) was the actual bottleneck behind
    # a ~39s pre-check against unchanged data - requested directly to
    # cache it the same way.
    cfg = _config(tmp_path)
    archive = cfg.stl_dl_path / "single.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"x" * 5000)

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    conn.close()

    run_dry_run(cfg)  # simulates Pre-check - populates both caches

    import omnichest3d.planning.freespace as freespace_real_mod

    def _must_not_recompute(*args, **kwargs):
        raise AssertionError("exact size should have come from cache, not real extraction")

    monkeypatch.setattr(freespace_real_mod, "_exact_extracted_size", _must_not_recompute)

    report = run_dry_run(cfg)  # simulates Run's own internal re-verify pass

    up = report.unit_plans[0]
    assert up.space_estimate.is_exact is True
    assert up.space_estimate.compressed_size_bytes * up.space_estimate.expansion_ratio_used == pytest.approx(5000)


def test_space_estimation_is_skipped_for_a_unit_already_flagged_by_an_earlier_check(tmp_path, monkeypatch):
    # Real profiling finding: SequentialFreeSpaceGuard.check used to run
    # unconditionally, even for a unit already known (from the checks
    # right above it) to be skipped for an unrelated reason - its
    # estimate would never be used. Proven here with a genuine
    # ALREADY_IN_LIBRARY match, whose exact-size computation would
    # otherwise mean real archive extraction for nothing.
    cfg = _config(tmp_path)
    content = b"identical archive bytes"
    _accept_pack(cfg, "single", content)
    (cfg.stl_dl_path / "single.zip").write_bytes(_archive_bytes(content))  # exact re-download

    import omnichest3d.planning.freespace as freespace_real_mod

    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("space estimation should have been skipped - unit already had a reason")

    monkeypatch.setattr(freespace_real_mod.SequentialFreeSpaceGuard, "check", _must_not_be_called)

    report = run_dry_run(cfg)  # must not raise

    up = next(up for up in report.unit_plans if up.unit.display_name == "single")
    assert NeedsAttentionReason.ALREADY_IN_LIBRARY in up.needs_attention_reasons
    assert up.space_estimate is None


def test_a_spanned_zip_missing_only_its_final_volume_is_planned_not_parked(tmp_path):
    """Every other incomplete multi-part group is needs-attention, because
    a human can go and find the missing part. This one they cannot: the
    real case had lost its `.zip` years before the tool existed. 7-Zip
    reads the rest anyway - 201 of 201 files off the real set - so parking
    it would mean refusing 4 GB of models with no action a person could
    take."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Undead Army.z01", size=1000)
    _touch(cfg.stl_dl_path / "Undead Army.z02", size=1000)

    report = run_dry_run(cfg)

    (plan,) = report.unit_plans
    assert plan.outcome is UnitOutcome.PLANNED
    assert NeedsAttentionReason.INCOMPLETE_MULTIPART_GROUP not in plan.needs_attention_reasons
    assert any("The last volume, the .zip file, is missing." in note for note in plan.notes)


def test_a_spanned_zip_with_a_hole_in_the_middle_is_still_parked(tmp_path):
    """Everything after the hole is genuinely unreadable, so this keeps
    the old behaviour - the exemption is for a missing TAIL only. A real
    spanned set: a whole zip named `.zip` beside them is no set at all."""
    cfg = _config(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    (work / "army.stl").write_bytes(os.urandom(250_000))
    subprocess.run(
        ["zip", "-q", "-0", "-s", "64k", str(cfg.stl_dl_path / "Undead Army.zip"), "army.stl"],
        cwd=work,
        check=True,
        capture_output=True,
    )
    assert (cfg.stl_dl_path / "Undead Army.z03").exists()
    (cfg.stl_dl_path / "Undead Army.z02").unlink()

    report = run_dry_run(cfg)

    (plan,) = report.unit_plans
    assert NeedsAttentionReason.INCOMPLETE_MULTIPART_GROUP in plan.needs_attention_reasons


def test_the_precheck_pairs_covers_and_writes_no_note_naming_them(tmp_path):
    """The row's picture shows the cover. A line "cover image: <its name>"
    would only repeat it. How each was paired is the scanner's, as before:
    exact, on the normalised name, or as the name plus a tag."""
    config = _config(tmp_path)
    _touch(config.stl_dl_path / "Warriors of Rowan.zip", size=10)
    _touch(config.stl_dl_path / "Warriors of Rowan.jpg", size=5)
    _touch(config.stl_dl_path / "Topaz_Dragon_2_7z.001", size=10)
    _touch(config.stl_dl_path / "Topaz_Dragon_2_7z.002", size=10)
    _touch(config.stl_dl_path / "Topaz_Dragon_2_.jpg", size=5)
    _touch(config.stl_dl_path / "League.part1.rar", size=10)
    _touch(config.stl_dl_path / "League.part2.rar", size=10)
    _touch(config.stl_dl_path / "League.part1.jpg", size=5)
    _touch(config.stl_dl_path / "League.part1a.jpg", size=5)

    report = run_dry_run(config)
    plans = {p.unit.display_name: p for p in report.unit_plans}

    def covers(name):
        return [(s.file.name, s.normalised, s.tagged) for s in plans[name].unit.cover_images]

    assert covers("Warriors of Rowan") == [("Warriors of Rowan.jpg", False, False)]
    assert covers("Topaz_Dragon_2_7z") == [("Topaz_Dragon_2_.jpg", True, False)]
    assert covers("League") == [("League.part1.jpg", False, False), ("League.part1a.jpg", False, True)]
    assert not [n for p in report.unit_plans for n in p.notes if n.startswith("cover ")]


# --- names the operator typed into a previous pre-check ---


def test_a_hand_set_name_becomes_the_planned_destination(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Heron bambu 7 colors v2.zip", size=10)

    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(
        cfg.config_path,
        unit_id=unit_id,
        name="Heron Bambu 7 colors version 2",
        source_name="Heron bambu 7 colors v2",
    )

    up = run_dry_run(cfg).unit_plans[0]
    assert up.outcome is UnitOutcome.PLANNED
    assert up.destination.stl_tmp_folder_name == "Heron Bambu 7 colors version 2"
    assert up.destination.hand_set is True
    assert any("You typed this name." in note for note in up.notes)


def test_a_hand_set_name_is_still_checked_for_collisions(tmp_path):
    # The override decides the name, not the outcome: a name that lands
    # on a folder already in the library is the same collision it would
    # have been if the naming chain had produced it.
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    occupied = cfg.stl_out_path / "_UNSORTED" / "Taken"
    occupied.mkdir(parents=True)
    (occupied / "leftover.stl").write_bytes(b"real content")

    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    name_overrides.set_name(cfg.config_path, unit_id=unit_id, name="Taken", source_name="single")

    up = run_dry_run(cfg).unit_plans[0]
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons


def test_an_override_for_some_other_unit_does_not_touch_this_one(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)
    name_overrides.set_name(cfg.config_path, unit_id="not-this-unit", name="Elsewhere", source_name="other")

    up = run_dry_run(cfg).unit_plans[0]
    assert up.destination.stl_tmp_folder_name == "single"
    assert up.destination.hand_set is False


def test_two_units_heading_for_one_name_park_the_second(tmp_path):
    """The collision neither filesystem check can see.

    Neither folder exists yet, so stl_tmp and stl_out both come back
    clear, and the clash only surfaces mid-run - after the first unit has
    been extracted, moved and had its source deleted, with the second
    one's extraction already paid for."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "first.zip", size=10)
    _touch(cfg.stl_dl_path / "second.zip", size=10)
    plans = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for source_name, unit_id in plans.items():
        name_overrides.set_name(cfg.config_path, unit_id=unit_id, name="Same Pack", source_name=source_name)

    report = run_dry_run(cfg)
    by_name = {up.unit.display_name: up for up in report.unit_plans}

    # First in scan order keeps it - which is what the run does anyway,
    # since it is the one that creates the folder the other then finds.
    assert by_name["first"].outcome is UnitOutcome.PLANNED
    assert by_name["second"].outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH in by_name["second"].needs_attention_reasons
    assert "“first” makes a pack called “Same Pack” too, and comes first, so this download needs another name." in (
        by_name["second"].notes
    )
    assert report.summary.planned_count == 1
    assert report.summary.needs_attention_count == 1


def test_two_vendor_names_that_normalize_alike_collide_the_same_way(tmp_path):
    # Not only a typing mistake: the naming chain can reduce two
    # different filenames to the same string on its own.
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Dragon_60d34d9f27.zip", size=10)
    _touch(cfg.stl_dl_path / "Dragon_f85c8126fe.zip", size=10)

    report = run_dry_run(cfg)
    outcomes = sorted(up.outcome.value for up in report.unit_plans)

    assert {up.destination.stl_tmp_folder_name for up in report.unit_plans} == {"Dragon"}
    assert outcomes == ["needs_attention", "planned"]


def test_a_name_free_again_after_the_clash_is_cleared_replans(tmp_path):
    # Nothing sticks: the check is recomputed from the batch every time.
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "first.zip", size=10)
    _touch(cfg.stl_dl_path / "second.zip", size=10)
    by_name = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    name_overrides.set_name(
        cfg.config_path, unit_id=by_name["second"], name="first", source_name="second"
    )
    assert any(
        up.outcome is UnitOutcome.NEEDS_ATTENTION for up in run_dry_run(cfg).unit_plans
    )

    name_overrides.clear(cfg.config_path, by_name["second"])

    assert all(up.outcome is UnitOutcome.PLANNED for up in run_dry_run(cfg).unit_plans)


# --- A download that has not finished -----------


def _half_a_zip(path, size=4000):
    """A zip cut short, exactly as a download in progress is."""
    whole = path.parent / f".{path.name}.whole"
    _touch(whole, size=size)
    path.write_bytes(whole.read_bytes()[: size // 2])
    whole.unlink()


def test_an_unfinished_download_is_never_planned(tmp_path):
    """The defect this closes, measured on a copy of a real 3.0 GB
    archive still arriving in stl_dl: it was PLANNED, extracted, recorded
    as a five-model pack, and its source deleted underneath the download.
    """
    cfg = _config(tmp_path)
    _half_a_zip(cfg.stl_dl_path / "arriving.zip")

    report = run_dry_run(cfg)

    (up,) = report.unit_plans
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert up.needs_attention_reasons == [NeedsAttentionReason.INCOMPLETE_ARCHIVE]
    assert report.summary.planned_count == 0
    # Its own count, kept out of needs_attention: a Telegram queue can
    # put 200 of these in one report and must not bury the real problems.
    assert report.summary.still_downloading_count == 1
    assert report.summary.needs_attention_count == 0


def test_a_file_still_growing_says_so(tmp_path, monkeypatch):
    """The clock's only job. Both reasons keep the source and neither is
    ever processed - what changes is which of two true sentences the
    operator reads."""
    cfg = _config(tmp_path)
    target = cfg.stl_dl_path / "arriving.zip"
    _half_a_zip(target)

    real_sleep = dryrun_mod.time.sleep

    def grow(_seconds):
        # What a download manager does while the probe waits.
        with target.open("ab") as fh:
            fh.write(b"more bytes arriving")
        real_sleep(0)

    monkeypatch.setattr(dryrun_mod.time, "sleep", grow)

    report = run_dry_run(cfg)

    (up,) = report.unit_plans
    assert up.needs_attention_reasons == [NeedsAttentionReason.STILL_BEING_WRITTEN]
    assert any("grew while" in note for note in up.notes)
    assert report.summary.still_downloading_count == 1


def test_the_probe_is_not_paid_when_nothing_is_suspect(tmp_path, monkeypatch):
    """A clean backlog never sleeps. The wait exists for a batch that has
    something unfinished in it, and is paid once for the whole batch
    rather than per unit."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "whole.zip", size=4000)

    slept = []
    monkeypatch.setattr(dryrun_mod.time, "sleep", lambda seconds: slept.append(seconds))

    report = run_dry_run(cfg)

    assert report.summary.planned_count == 1
    assert slept == []


def test_one_wait_covers_a_whole_queue(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    for i in range(5):
        _half_a_zip(cfg.stl_dl_path / f"arriving{i}.zip")

    slept = []
    monkeypatch.setattr(dryrun_mod.time, "sleep", lambda seconds: slept.append(seconds))

    report = run_dry_run(cfg)

    assert report.summary.still_downloading_count == 5
    assert len(slept) == 1


def test_the_shipped_probe_is_three_seconds(short_download_probe):
    """The suite probes for 50 ms (tests/conftest.py); this is what stops
    that from quietly becoming the only length anything checks."""
    assert short_download_probe == 3.0


def test_a_config_that_does_not_name_the_probe_reads_the_default_when_built(tmp_path, monkeypatch):
    """The knob is really wired: the default is read when a Config is
    built, not frozen into the class - which is the only reason the suite
    can shorten it - and the probe waits for exactly what the Config
    says."""
    from omnichest3d import config as config_mod

    monkeypatch.setattr(config_mod, "DEFAULT_DOWNLOAD_PROBE_SECONDS", 0.25)
    cfg = _config(tmp_path)
    assert cfg.download_probe_seconds == 0.25
    _half_a_zip(cfg.stl_dl_path / "arriving.zip")

    slept = []
    monkeypatch.setattr(dryrun_mod.time, "sleep", lambda seconds: slept.append(seconds))
    run_dry_run(cfg)

    assert slept == [0.25]


def test_an_in_progress_download_is_not_called_an_unrecognized_file(tmp_path):
    """A browser's part-written file is an ORPHAN only because it has not
    finished being a zip yet. Telling the operator it is an unrecognized
    file invites them to delete it - and the reason list has to stay a
    pure "still arriving" one, or the unit lands in Attention required
    instead of its own section."""
    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "Pack.zip.crdownload").write_bytes(b"partial bytes")

    report = run_dry_run(cfg)

    (up,) = report.unit_plans
    assert up.needs_attention_reasons == [NeedsAttentionReason.INCOMPLETE_ARCHIVE]
    assert NeedsAttentionReason.UNRECOGNIZED_FORMAT not in up.needs_attention_reasons


def test_an_unfinished_download_costs_no_hashing_or_sizing(tmp_path, monkeypatch):
    """The check runs before the expensive ones on purpose: a queue of
    200 unfinished downloads must not each pay for a full-archive hash
    and a real extraction."""
    cfg = _config(tmp_path)
    _half_a_zip(cfg.stl_dl_path / "arriving.zip")

    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("an unfinished download must not be hashed or sized")

    monkeypatch.setattr(dryrun_mod, "check_already_in_library", _must_not_be_called)
    monkeypatch.setattr(freespace_mod.SequentialFreeSpaceGuard, "check", _must_not_be_called)

    report = run_dry_run(cfg)

    assert report.summary.still_downloading_count == 1


def test_a_unit_short_only_on_stl_out_is_flagged_and_the_note_names_it(tmp_path, monkeypatch):
    """stl_out is a different pool from stl_tmp, so a batch can have all
    the scratch space it needs and nowhere to put the result, and the
    pre-check says so."""
    cfg = _config(tmp_path)

    def _usage(path):
        free = 1024**4 if Path(path) == cfg.stl_tmp_path else int(50.001 * 1024**3)
        return _DiskUsage(free * 2, free, free)

    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", _usage)
    _touch(cfg.stl_dl_path / "single.zip", size=10 * 1024 * 1024)

    report = run_dry_run(cfg)

    plan = report.unit_plans[0]
    assert plan.needs_attention_reasons == [NeedsAttentionReason.INSUFFICIENT_FREE_SPACE]
    note = "; ".join(plan.notes)
    assert "“stl_out” has" in note
    assert "stl_tmp" not in note  # the scratch share is fine; saying so would only mislead


# --- stopping a pre-check ---


class _StopAfter:
    """A DryRunProgress that presses Stop once N units have finished."""

    def __init__(self, cancel, after):
        self._cancel = cancel
        self._after = after
        self.finished = []

    def scan_started(self): ...
    def scan_finished(self, total_units): ...
    def unit_started(self, index, total, name): ...

    def unit_finished(self, index, total, name, elapsed_seconds):
        self.finished.append(name)
        if len(self.finished) == self._after:
            self._cancel.set()


def test_a_cancelled_pre_check_reports_on_what_it_reached(tmp_path):
    """A pre-check writes nothing, so a partial report is only ever a
    partial answer - never a partial action. The run that matters redoes
    this scan from scratch (execution/runner.py), so a short report can
    never become a short run."""
    cfg = _config(tmp_path)
    for name in ("alpha", "bravo", "charlie", "delta"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    cancel = threading.Event()

    report = run_dry_run(cfg, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    assert len(report.unit_plans) == 2
    assert [p.unit.display_name for p in report.unit_plans] == ["alpha", "bravo"]
    # Nothing moved, nothing written - the same as any other pre-check.
    assert sorted(p.name for p in cfg.stl_dl_path.iterdir()) == [
        "alpha.zip", "bravo.zip", "charlie.zip", "delta.zip"
    ]
    assert list(cfg.stl_tmp_path.iterdir()) == []

    # And the next one sees everything again.
    assert len(run_dry_run(cfg).unit_plans) == 4


# --- the hash cache stops growing ---


def _cached_units(cfg) -> set[str]:
    conn = library_db.connect(cfg.config_path)
    try:
        return {row[0] for row in conn.execute("SELECT unit_id FROM source_hash_cache")}
    finally:
        conn.close()


def _seed_cache(cfg, *unit_ids) -> None:
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    for unit_id in unit_ids:
        library_db.upsert_source_hash_cache(conn, unit_id, f"fp-{unit_id}", f"hash-{unit_id}")
    conn.close()


def test_a_full_pre_check_drops_cache_rows_for_archives_that_have_gone(tmp_path):
    """The pre-check is the only thing that knows the complete live set,
    which is why the prune lives there. 301 rows had outlived their
    archives in the real appdata."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "alpha.zip", size=10)
    _seed_cache(cfg, "unit-that-has-gone")

    run_dry_run(cfg)

    cached = _cached_units(cfg)
    assert "unit-that-has-gone" not in cached
    # And the unit that IS there kept (in fact gained) its row.
    assert cached


def test_a_cancelled_pre_check_prunes_nothing(tmp_path):
    """A stopped scan has a partial unit list, and everything it never
    reached would look exactly like an archive that had gone."""
    cfg = _config(tmp_path)
    for name in ("alpha", "bravo", "charlie", "delta"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    _seed_cache(cfg, "unit-that-has-gone")
    cancel = threading.Event()

    run_dry_run(cfg, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    assert "unit-that-has-gone" in _cached_units(cfg)


def test_a_pre_check_that_finds_nothing_prunes_nothing(tmp_path):
    """An unmounted share scans clean and looks exactly like an empty
    backlog. The cost of being wrong is every remaining archive re-hashed,
    so no units found is treated as no information."""
    cfg = _config(tmp_path)
    _seed_cache(cfg, "unit-1", "unit-2")

    report = run_dry_run(cfg)

    assert report.summary.total_units == 0
    assert _cached_units(cfg) == {"unit-1", "unit-2"}


# --- packs the operator said are made of several archives ---


def _unit_ids(cfg) -> dict[str, str]:
    return {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}


def _join_set(cfg, ids: dict[str, str], name: str, *members: str) -> None:
    for member in members:
        pack_sets.set_for(cfg.config_path, unit_id=ids[member], name=name, source_name=member)


def test_a_ready_pack_set_leaves_its_members_planned(tmp_path):
    cfg = _config(tmp_path)
    for name in ("Skellion Bust", "Skellion Renders"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    _join_set(cfg, _unit_ids(cfg), "Skellion", "Skellion Bust", "Skellion Renders")

    report = run_dry_run(cfg)

    assert all(up.outcome is UnitOutcome.PLANNED for up in report.unit_plans)
    assert len(report.pack_sets) == 1
    formed = report.pack_sets[0]
    assert formed.name == "Skellion"
    assert formed.ready is True
    assert formed.blocked_by == []
    assert len(formed.member_unit_ids) == 2
    assert formed.destination == cfg.stl_out_path / "_UNSORTED" / "Skellion"
    assert formed.warning == ""


def test_a_pack_set_holds_every_member_when_one_is_not_ready(tmp_path):
    """Whole or not at all. A merged pack cannot absorb a latecomer, so
    processing the ready half now is the manual cleanup this feature
    exists to remove."""
    cfg = _config(tmp_path)
    for name in ("ready", "blocked"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    occupied = cfg.stl_out_path / "_UNSORTED" / "blocked"
    occupied.mkdir(parents=True)
    (occupied / "leftover.stl").write_bytes(b"real content")
    _join_set(cfg, _unit_ids(cfg), "Skellion", "ready", "blocked")

    report = run_dry_run(cfg)
    by_name = {up.unit.display_name: up for up in report.unit_plans}

    assert by_name["ready"].outcome is UnitOutcome.NEEDS_ATTENTION
    assert by_name["ready"].needs_attention_reasons == [NeedsAttentionReason.PACK_SET_INCOMPLETE]
    # Why is said from the set's plan, not written on the unit.
    assert by_name["ready"].notes == []
    assert pack_set_hold_sentences(report.pack_sets[0], by_name["ready"].unit.unit_id) == (
        "blocked needs another name."
    )
    # The blocking unit keeps its own reason and does not gain this one.
    assert NeedsAttentionReason.PACK_SET_INCOMPLETE not in by_name["blocked"].needs_attention_reasons

    formed = report.pack_sets[0]
    assert formed.ready is False
    assert [(b.display_name, b.why, b.permanent) for b in formed.blocked_by] == [
        ("blocked", "Name already taken", False)
    ]


def _cover_jpeg(path):
    from PIL import Image

    Image.new("RGB", (120, 80), (200, 60, 60)).save(path, format="JPEG")
    return path


def test_a_cover_in_a_set_does_not_hold_it_up(tmp_path):
    """A cover is an ORPHAN by classification - that is exactly why the
    operator had to place it by hand - so reading UNRECOGNIZED_FORMAT
    back as evidence would hold the set for the fact that made it
    necessary."""
    cfg = _config(tmp_path)
    for name in ("Skellion Bust", "Skellion Renders"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    _cover_jpeg(cfg.stl_dl_path / "Skellion.jpg")
    ids = _unit_ids(cfg)
    _join_set(cfg, ids, "Skellion", "Skellion Bust", "Skellion Renders", "Skellion.jpg")

    report = run_dry_run(cfg)
    (plan,) = report.pack_sets
    by_name = {up.unit.display_name: up for up in report.unit_plans}

    assert plan.ready is True
    assert plan.blocked_by == []
    assert plan.cover_unit_ids == [ids["Skellion.jpg"]]
    assert plan.archive_count == 2
    # And the cover is work the run will do, not a file to deal with.
    assert by_name["Skellion.jpg"].outcome is UnitOutcome.PLANNED
    assert by_name["Skellion.jpg"].cover_for == "Skellion"
    assert by_name["Skellion.jpg"].needs_attention_reasons == []


def test_a_cover_does_not_count_towards_the_two_a_set_needs(tmp_path):
    """One archive plus its cover is READY and is not a merge - the
    archive's own pack with the picture attached."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Skellion Bust.zip", size=10)
    _cover_jpeg(cfg.stl_dl_path / "Skellion.jpg")
    ids = _unit_ids(cfg)
    _join_set(cfg, ids, "Skellion", "Skellion Bust", "Skellion.jpg")

    (plan,) = run_dry_run(cfg).pack_sets

    assert (plan.ready, plan.lone, plan.archive_count) == (True, False, 1)


def test_an_archive_named_after_its_own_cover_set_is_not_told_to_rename(tmp_path):
    """Reported, on exactly the edit the feature asks for: the operator
    renamed an archive's pack and gave the set that same name, and was
    told "Give the download or the pack set another name.".

    The warning is about a folder named after the SET colliding with a
    member's - real when the set is merged into a folder of its own, and
    meaningless when it is not. One archive plus its cover merges
    nothing: the pack is the one the archive makes, and the name they
    share is the point.
    """
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "phantom_ii_80mm_edf_v1.zip", size=10)
    _cover_jpeg(cfg.stl_dl_path / "phantom_ii_80mm_edf_v1jpg.jpg")
    ids = _unit_ids(cfg)
    name_overrides.set_name(
        cfg.config_path,
        unit_id=ids["phantom_ii_80mm_edf_v1"],
        name="phantom ii 80mm",
        source_name="phantom_ii_80mm_edf_v1",
    )
    _join_set(cfg, ids, "phantom ii 80mm", "phantom_ii_80mm_edf_v1", "phantom_ii_80mm_edf_v1jpg.jpg")

    (plan,) = run_dry_run(cfg).pack_sets

    assert plan.warning == ""
    assert plan.ready is True


def test_two_archives_still_cannot_share_the_name_of_their_own_set(tmp_path):
    """The other side of the same rule: a set of two IS merged into a
    folder of its own, and a member landing there first is what stops
    the merge being made at all."""
    cfg = _config(tmp_path)
    for name in ("Skellion Bust", "Skellion Renders"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    ids = _unit_ids(cfg)
    name_overrides.set_name(
        cfg.config_path, unit_id=ids["Skellion Bust"], name="Skellion", source_name="Skellion Bust"
    )
    _join_set(cfg, ids, "Skellion", "Skellion Bust", "Skellion Renders")

    (plan,) = run_dry_run(cfg).pack_sets

    assert "Give the download or the pack set another name." in plan.warning


def _edited_on_the_page(cfg, report):
    """What the Import page does after a set's box changes: the sets
    described again from the file, then their holds and covers planned
    again (webui/routes_admin_precheck._redescribe and _replan)."""
    from omnichest3d.planning import library_choice

    sets = pack_sets.as_scanned(pack_sets.load(cfg.config_path), [up.unit for up in report.unit_plans])
    report.pack_sets = dryrun_mod.describe_pack_sets(
        report.unit_plans, sets, report.libraries, library_choice.chosen(cfg.config_path, report.libraries)
    )
    dryrun_mod.replan_pack_sets(report.unit_plans, report.pack_sets)
    return {up.unit.display_name: up for up in report.unit_plans}


def test_a_set_completed_on_the_page_is_planned_at_once_and_held_again_when_split(tmp_path):
    """The hold the scan put on a set of one must not outlive the second
    download typed into it. Planned again both ways, as the run would
    plan it."""
    cfg = _config(tmp_path)
    for name in ("Harry", "Marv"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    ids = _unit_ids(cfg)
    _join_set(cfg, ids, "Home Alone", "Harry")
    report = run_dry_run(cfg)
    assert {up.unit.display_name: up.outcome for up in report.unit_plans}["Harry"] is UnitOutcome.NEEDS_ATTENTION

    _join_set(cfg, ids, "Home Alone", "Marv")
    by_name = _edited_on_the_page(cfg, report)

    assert report.pack_sets[0].ready
    for name in ("Harry", "Marv"):
        assert by_name[name].outcome is UnitOutcome.PLANNED
        assert by_name[name].needs_attention_reasons == []

    pack_sets.clear(cfg.config_path, ids["Marv"])
    by_name = _edited_on_the_page(cfg, report)

    assert by_name["Harry"].outcome is UnitOutcome.NEEDS_ATTENTION
    assert by_name["Harry"].needs_attention_reasons == [NeedsAttentionReason.PACK_SET_INCOMPLETE]
    assert by_name["Marv"].outcome is UnitOutcome.PLANNED
    # And what the page says agrees with what a scan of the same choices says.
    rescanned = {up.unit.display_name: up for up in run_dry_run(cfg).unit_plans}
    for name in ("Harry", "Marv"):
        assert rescanned[name].outcome is by_name[name].outcome
        assert rescanned[name].needs_attention_reasons == by_name[name].needs_attention_reasons


def test_a_cover_follows_its_set_both_ways_on_the_page(tmp_path):
    """A picture in a ready set is work for the run; taken out of the
    set's only archive, it is an unrecognized file again."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Skellion Bust.zip", size=10)
    _cover_jpeg(cfg.stl_dl_path / "Skellion.jpg")
    ids = _unit_ids(cfg)
    _join_set(cfg, ids, "Skellion", "Skellion.jpg")
    report = run_dry_run(cfg)

    _join_set(cfg, ids, "Skellion", "Skellion Bust")
    by_name = _edited_on_the_page(cfg, report)

    cover = by_name["Skellion.jpg"]
    assert cover.outcome is UnitOutcome.PLANNED
    assert NeedsAttentionReason.UNRECOGNIZED_FORMAT not in cover.needs_attention_reasons
    assert cover.notes == ["The cover for the pack “Skellion”."]

    pack_sets.clear(cfg.config_path, ids["Skellion Bust"])
    by_name = _edited_on_the_page(cfg, report)

    cover = by_name["Skellion.jpg"]
    assert cover.outcome is UnitOutcome.NEEDS_ATTENTION
    assert cover.needs_attention_reasons == [NeedsAttentionReason.UNRECOGNIZED_FORMAT]
    assert cover.notes == []



def test_a_cover_with_no_archive_to_join_is_held_and_says_so(tmp_path):
    """The real `prototype … .jpg` shape: the image was put in a set of
    its own while the archive it belonged to was never joined to it."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "Skellion Bust.zip", size=10)
    _cover_jpeg(cfg.stl_dl_path / "Skellion.jpg")
    ids = _unit_ids(cfg)
    _join_set(cfg, ids, "Skellion", "Skellion.jpg")

    report = run_dry_run(cfg)
    (plan,) = report.pack_sets
    by_name = {up.unit.display_name: up for up in report.unit_plans}

    assert plan.ready is False
    assert by_name["Skellion.jpg"].cover_for == ""
    assert pack_set_hold_sentences(plan, ids["Skellion.jpg"]) == "This picture has no pack in the set to join."
    # Said on its row, not under its box.
    assert ids["Skellion.jpg"] not in pack_set_notes(report)
    # The archive that was never joined is untouched by any of it.
    assert by_name["Skellion Bust"].outcome is UnitOutcome.PLANNED


def test_a_cover_that_is_still_downloading_still_holds_its_set(tmp_path):
    """Only "it is an unrecognized file" stops counting as a blocker.
    Copying a half-arrived JPEG would put a truncated picture in the
    pack and delete the good one."""
    cfg = _config(tmp_path)
    for name in ("Skellion Bust", "Skellion Renders"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    arriving = cfg.stl_dl_path / "Skellion.jpg"
    _cover_jpeg(arriving)
    ids = _unit_ids(cfg)
    _join_set(cfg, ids, "Skellion", "Skellion Bust", "Skellion Renders", "Skellion.jpg")

    arriving_stub = namedtuple("_Completeness", ["incomplete", "detail"])(True, "still arriving")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        dryrun_mod,
        "check_unit_is_complete",
        lambda unit: arriving_stub if unit.display_name == "Skellion.jpg" else _COMPLETE_STUB,
    )
    try:
        (plan,) = run_dry_run(cfg).pack_sets
    finally:
        monkeypatch.undo()

    assert plan.ready is False
    assert any(b.unit_id == ids["Skellion.jpg"] for b in plan.blocked_by)


def test_a_pack_set_of_one_is_held_and_says_which_fix_to_reach_for(tmp_path):
    """The likeliest way to get one is a typo in the fifth box, which
    would otherwise split a set into four plus one silently."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "lonely.zip", size=10)
    _join_set(cfg, _unit_ids(cfg), "Skellion", "lonely")

    report = run_dry_run(cfg)
    up = report.unit_plans[0]

    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert up.needs_attention_reasons == [NeedsAttentionReason.PACK_SET_INCOMPLETE]
    said = pack_set_hold_sentences(report.pack_sets[0], up.unit.unit_id)
    assert said == "A pack set must contain at least two packs."
    assert up.notes == []
    assert report.pack_sets[0].ready is False
    assert report.pack_sets[0].blocked_by == []
    assert report.pack_sets[0].lone is True


def test_a_member_that_is_no_longer_in_stl_dl_does_not_hold_the_rest(tmp_path):
    """Nothing can be held forever by a file that is gone: the members
    are the units this scan found."""
    cfg = _config(tmp_path)
    for name in ("first", "second", "gone"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    _join_set(cfg, _unit_ids(cfg), "Skellion", "first", "second", "gone")
    (cfg.stl_dl_path / "gone.zip").unlink()

    report = run_dry_run(cfg)

    assert all(up.outcome is UnitOutcome.PLANNED for up in report.unit_plans)
    assert report.pack_sets[0].ready is True
    assert len(report.pack_sets[0].member_unit_ids) == 2


def test_a_pack_set_warns_when_its_destination_already_exists(tmp_path):
    cfg = _config(tmp_path)
    for name in ("Skellion Bust", "Skellion Renders"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    (cfg.stl_out_path / "_UNSORTED" / "Skellion").mkdir(parents=True)
    _join_set(cfg, _unit_ids(cfg), "Skellion", "Skellion Bust", "Skellion Renders")

    report = run_dry_run(cfg)

    # A warning, not a hold - the operator can rename either side, and
    # the run says the same thing again if they do not.
    assert report.pack_sets[0].ready is True
    assert "already has a pack called" in report.pack_sets[0].warning


def test_a_pack_set_warns_when_a_unit_in_the_batch_is_taking_its_name(tmp_path):
    """A member called exactly what the set is called lands at the set's
    own destination first, and then the merge cannot be made."""
    cfg = _config(tmp_path)
    for name in ("Skellion", "Skellion Renders"):
        _touch(cfg.stl_dl_path / f"{name}.zip", size=10)
    _join_set(cfg, _unit_ids(cfg), "Skellion", "Skellion", "Skellion Renders")

    report = run_dry_run(cfg)

    assert report.pack_sets[0].ready is True
    assert "also makes a pack called" in report.pack_sets[0].warning


def test_no_pack_sets_means_no_extra_work_and_an_empty_list(tmp_path):
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "single.zip", size=10)

    report = run_dry_run(cfg)

    assert report.pack_sets == []
    assert report.unit_plans[0].outcome is UnitOutcome.PLANNED


def test_a_lone_rar_volume_is_flagged_rather_than_planned(tmp_path, make_rar_volume, monkeypatch):
    # A `.rar` that says in its own header it is one volume of a set,
    # with no sibling volume beside it to group it with
    # (discovery/scanner.py groups the ones that have siblings).
    #
    # The danger is that extracting it WOULD succeed: unrar reads a lone
    # continuation volume without complaint and exits 0, reporting the
    # entries whose headers happen to live in that volume - so nothing
    # downstream raises, and the run builds a pack out of a fraction of
    # the archive and deletes the source. Measured on the real 3.000 GiB
    # pair in stl_dl: volume 2 alone lists 289 entries and 2.7 GB
    # against the set's true 288 and 6.4 GB.
    cfg = _config(tmp_path)
    make_rar_volume(cfg.stl_dl_path / "Pack_part2.rar", volume_number=2)
    # The fixture writes a real volume header, not a whole archive, so
    # the completeness probe would call it a truncated download first -
    # true of the fixture, not of the case under test.
    monkeypatch.setattr(dryrun_mod, "check_unit_is_complete", lambda unit: _COMPLETE_STUB)

    report = run_dry_run(cfg)

    up = report.unit_plans[0]
    assert up.unit.kind is IntakeKind.SINGLE_ARCHIVE
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert NeedsAttentionReason.UNGROUPED_RAR_VOLUME in up.needs_attention_reasons


def test_an_ordinary_rar_archive_is_not_flagged_as_a_volume(tmp_path, make_rar_volume, monkeypatch):
    cfg = _config(tmp_path)
    make_rar_volume(cfg.stl_dl_path / "Pack.rar")
    monkeypatch.setattr(dryrun_mod, "check_unit_is_complete", lambda unit: _COMPLETE_STUB)

    report = run_dry_run(cfg)

    assert NeedsAttentionReason.UNGROUPED_RAR_VOLUME not in report.unit_plans[0].needs_attention_reasons


def test_a_still_arriving_volume_is_called_an_incomplete_download_first(tmp_path, make_rar_volume):
    # Order matters to the operator's next move: sending them looking for
    # a sibling volume that is in fact still downloading sends them after
    # the wrong thing. No monkeypatch here - the truncated fixture is
    # exactly the state being asserted about.
    cfg = _config(tmp_path)
    make_rar_volume(cfg.stl_dl_path / "Pack_part2.rar", volume_number=2)

    up = run_dry_run(cfg).unit_plans[0]

    assert NeedsAttentionReason.INCOMPLETE_ARCHIVE in up.needs_attention_reasons
    assert NeedsAttentionReason.UNGROUPED_RAR_VOLUME not in up.needs_attention_reasons


def test_two_whole_rars_named_part1_and_part2_are_two_downloads_not_one_set(tmp_path):
    """One group to the names, the pair was planned with no note, part 1
    extracted, unrar never needing part 2, and both deleted, `body.stl`
    with them. Each says in its own header that it is no volume
    (discovery/volume_sets.py), so each is a download."""
    cfg = _config(tmp_path)
    for name, model in (("Dragon.part1.rar", "head.stl"), ("Dragon.part2.rar", "body.stl")):
        work = tmp_path / f"src-{name}"
        work.mkdir()
        (work / model).write_bytes(os.urandom(2_000))
        subprocess.run(
            ["rar", "a", "-ma5", "-idq", str(cfg.stl_dl_path / name), model], cwd=work, check=True, capture_output=True
        )

    report = run_dry_run(cfg)

    assert sorted((up.unit.kind, up.unit.display_name) for up in report.unit_plans) == [
        (IntakeKind.SINGLE_ARCHIVE, "Dragon.part1"),
        (IntakeKind.SINGLE_ARCHIVE, "Dragon.part2"),
    ]
    assert all(up.outcome is UnitOutcome.PLANNED for up in report.unit_plans)


# --- a category chosen in the pre-check (planning/pack_categories.py) ---


def _choose(cfg, unit_id, category):
    from omnichest3d.planning import pack_categories

    pack_categories.set_for(cfg.config_path, unit_id=unit_id, category=category, source_name="x")


def test_a_chosen_category_is_where_the_unit_is_planned_to_land(tmp_path):
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a dragon")
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    _choose(cfg, unit_id, "Fantasy")

    up = run_dry_run(cfg).unit_plans[0]

    assert up.outcome is UnitOutcome.PLANNED
    assert up.destination.stl_out_path == cfg.stl_out_path / "Fantasy" / "Dragon"


def test_the_collision_check_asks_about_the_chosen_category(tmp_path):
    """The existence check is handed the destination path, so it follows
    the category without knowing what one is - a pack already in
    Fantasy/Dragon parks this unit, and one in _UNSORTED/Dragon does not."""
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a dragon")
    unit_id = run_dry_run(cfg).unit_plans[0].unit.unit_id
    (cfg.stl_out_path / "_UNSORTED" / "Dragon").mkdir(parents=True)
    (cfg.stl_out_path / "_UNSORTED" / "Dragon" / "x.stl").write_bytes(b"x" * 90)

    # Parked in _UNSORTED, where the name is taken…
    assert run_dry_run(cfg).unit_plans[0].outcome is UnitOutcome.NEEDS_ATTENTION
    # …and free in Fantasy, where it is not.
    _choose(cfg, unit_id, "Fantasy")
    assert run_dry_run(cfg).unit_plans[0].outcome is UnitOutcome.PLANNED


def test_a_pack_set_member_is_filed_with_its_set_not_by_its_own_category(tmp_path):
    """Several archives becoming one pack are filed as one, by the set's
    own category; each is extracted into _UNSORTED until the merge moves
    it there. The member's choice is kept in the file - it applies again
    if the archive leaves the set."""
    from omnichest3d.planning import pack_categories

    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a dragon")
    _zip_holding(cfg.stl_dl_path / "Dragon Renders.zip", b"its renders")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    _choose(cfg, ids["Dragon"], "Fantasy")
    for name, unit_id in ids.items():
        pack_sets.set_for(cfg.config_path, unit_id=unit_id, name="Dragons", source_name=name)

    up = next(up for up in run_dry_run(cfg).unit_plans if up.unit.display_name == "Dragon")

    assert up.set_merges
    assert up.destination.category == "_UNSORTED"
    assert pack_categories.load(cfg.config_path) == {ids["Dragon"]: "Fantasy"}


def _dragons(cfg):
    """Two archives in the pack set "Dragons"; returns their unit ids by name."""
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a dragon")
    _zip_holding(cfg.stl_dl_path / "Dragon Renders.zip", b"its renders")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for name, unit_id in ids.items():
        pack_sets.set_for(cfg.config_path, unit_id=unit_id, name="Dragons", source_name=name)
    return ids


def test_a_set_s_own_category_files_the_pack_it_makes(tmp_path):
    """Chosen on the set's row. The members are still extracted into
    _UNSORTED - the merge moves them."""
    cfg = _config(tmp_path)
    _dragons(cfg)
    pack_sets.set_category(cfg.config_path, name="Dragons", category="Fantasy")

    report = run_dry_run(cfg)

    (plan,) = report.pack_sets
    assert plan.ready
    assert plan.category == "Fantasy"
    assert plan.destination == cfg.stl_out_path / "Fantasy" / "Dragons"
    assert {up.destination.category for up in report.unit_plans} == {"_UNSORTED"}


def test_a_set_without_a_category_is_filed_in_unsorted(tmp_path):
    cfg = _config(tmp_path)
    _dragons(cfg)

    (plan,) = run_dry_run(cfg).pack_sets

    assert plan.category == "_UNSORTED"
    assert plan.destination == cfg.stl_out_path / "_UNSORTED" / "Dragons"


def test_a_set_s_warning_is_about_the_folder_in_its_own_category(tmp_path):
    cfg = _config(tmp_path)
    _dragons(cfg)
    pack_sets.set_category(cfg.config_path, name="Dragons", category="Fantasy")
    # Taken in _UNSORTED, which is not where this set is going...
    (cfg.stl_out_path / "_UNSORTED" / "Dragons").mkdir(parents=True)
    assert run_dry_run(cfg).pack_sets[0].warning == ""

    # ...and in Fantasy, which is.
    (cfg.stl_out_path / "Fantasy" / "Dragons").mkdir(parents=True)
    assert run_dry_run(cfg).pack_sets[0].warning == (
        "Fantasy already has a pack called “Dragons”. Give the pack set another name."
    )


def test_a_member_wearing_the_set_s_name_is_in_the_way_only_in_unsorted(tmp_path):
    """Every member lands in _UNSORTED first. One named exactly what the
    set is called sits at the set's own folder when the set is filed
    there too - and nowhere near it when the set is filed in Fantasy."""
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragons.zip", b"a dragon")
    _zip_holding(cfg.stl_dl_path / "Dragon Renders.zip", b"its renders")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Dragons", source_name="x")

    assert "also makes a pack called" in run_dry_run(cfg).pack_sets[0].warning
    pack_sets.set_category(cfg.config_path, name="Dragons", category="Fantasy")
    assert run_dry_run(cfg).pack_sets[0].warning == ""


def test_a_set_s_tags_are_its_archives_tags_together(tmp_path):
    """What the merge leaves on the pack, and so what the set's row shows:
    every archive's tags, once each, in the order the archives come."""
    from omnichest3d.planning import pack_tags

    cfg = _config(tmp_path)
    ids = _dragons(cfg)
    for name, tags in (("Dragon", ["red", "Wyrm"]), ("Dragon Renders", ["wyrm", "renders"])):
        for tag in tags:
            pack_tags.add(cfg.config_path, unit_id=ids[name], name=tag, source_name=name)

    (plan,) = run_dry_run(cfg).pack_sets

    assert plan.tags == ["red", "Wyrm", "renders"]


def test_a_set_of_one_archive_and_its_cover_is_filed_by_the_archive(tmp_path):
    """Nothing merges, so a category left on the set's name from an
    earlier arrangement does not move the archive's own pack."""
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a dragon")
    _cover_jpeg(cfg.stl_dl_path / "painted.jpg")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Dragons", source_name="x")
    pack_sets.set_category(cfg.config_path, name="Dragons", category="Fantasy")

    (plan,) = run_dry_run(cfg).pack_sets

    assert not plan.merges
    assert plan.category == "_UNSORTED"


def test_a_picture_already_in_a_set_stays_there_when_a_pass_could_pair_it(tmp_path):
    """`…part1a.jpg` placed in a pack set with its archive by hand,
    before the tag pass could pair it. The set stays as the admin made
    it - one archive and its cover, ready."""
    cfg = _config(tmp_path)
    _touch(cfg.stl_dl_path / "League.part1.rar", size=10)
    _touch(cfg.stl_dl_path / "League.part2.rar", size=10)
    _cover_jpeg(cfg.stl_dl_path / "League.part1a.jpg")
    group = run_dry_run(cfg).unit_plans[0]
    picture = group.unit.cover_images[0].file
    from omnichest3d.discovery.models import unit_id_of

    for unit_id, name in ((group.unit.unit_id, "League"), (unit_id_of((picture,)), "League.part1a.jpg")):
        pack_sets.set_for(cfg.config_path, unit_id=unit_id, name="League", source_name=name)

    report = run_dry_run(cfg)

    (plan,) = report.pack_sets
    assert plan.archive_count == 1 and len(plan.cover_unit_ids) == 1
    assert not plan.lone


def test_a_set_of_one_archive_and_its_cover_keeps_the_archives_category(tmp_path):
    """Nothing is merged: the archive builds its own pack, named by its
    own box - and filed by its own box too. It used to land in _UNSORTED
    whatever its Category box said."""
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a dragon")
    _cover_jpeg(cfg.stl_dl_path / "a picture of it.jpg")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    _choose(cfg, ids["Dragon"], "Fantasy")
    for name, unit_id in ids.items():
        pack_sets.set_for(cfg.config_path, unit_id=unit_id, name="Dragon", source_name=name)

    report = run_dry_run(cfg)
    up = next(up for up in report.unit_plans if up.unit.display_name == "Dragon")

    assert not up.set_merges
    assert up.destination.category == "Fantasy"
    assert report.pack_sets[0].ready


def test_two_units_one_name_different_categories_do_not_clash(tmp_path):
    """The batch duplicate check keys on category AND name. It used to
    be the bare name, which was the same thing while every pack went to
    _UNSORTED; the shared stl_tmp folder is released between the two
    units, one at a time."""
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a fantasy dragon")
    _zip_holding(cfg.stl_dl_path / "Dragon (1).zip", b"an animal dragon")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    _choose(cfg, ids["Dragon"], "Fantasy")
    _choose(cfg, ids["Dragon (1)"], "Animals")

    report = run_dry_run(cfg)

    assert all(up.outcome is UnitOutcome.PLANNED for up in report.unit_plans)
    assert find_duplicate_destinations(report.unit_plans) == {}


def test_two_units_one_name_one_category_still_clash(tmp_path):
    cfg = _config(tmp_path)
    _zip_holding(cfg.stl_dl_path / "Dragon.zip", b"a fantasy dragon")
    _zip_holding(cfg.stl_dl_path / "Dragon (1).zip", b"another fantasy dragon")
    for up in run_dry_run(cfg).unit_plans:
        _choose(cfg, up.unit.unit_id, "Fantasy")

    report = run_dry_run(cfg)

    # The dry run has already acted on the clash: the first in scan order
    # keeps the folder and the second is parked, which is why asking
    # find_duplicate_destinations again afterwards finds nothing left.
    outcomes = sorted(up.outcome.value for up in report.unit_plans)
    assert outcomes == ["needs_attention", "planned"]
    parked = next(up for up in report.unit_plans if up.outcome is UnitOutcome.NEEDS_ATTENTION)
    assert NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH in parked.needs_attention_reasons
