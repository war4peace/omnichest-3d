import io
import os
import shutil
import subprocess
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.discovery.models import (
    ArchiveConvention,
    IntakeKind,
    IntakeUnit,
    MultipartGroup,
    Sidecar,
    SourceFile,
)
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning.freespace import SequentialFreeSpaceGuard, estimate_extracted_size
from omnichest3d.planning.library_match import content_fingerprint
from omnichest3d.report.models import LibraryOption

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


_STL_TMP = Path("/scratch")
_STL_OUT = Path("/library")
#: The one library these tests file into (the guard counts per library).
_LIBRARY = LibraryOption(id=1, label="library", path=_STL_OUT)


def _free_space(monkeypatch, *, stl_tmp_gb: float, stl_out_gb: float) -> None:
    """Real free bytes per share, since the guard now reads two of them
    and they are independent pools."""
    free = {_STL_TMP: int(stl_tmp_gb * 1024**3), _STL_OUT: int(stl_out_gb * 1024**3)}

    def _usage(path):
        got = free[Path(path)]
        return _DiskUsage(got * 2, got, got)

    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", _usage)


@pytest.fixture
def guard(monkeypatch):
    # stl_tmp: 100 GB free, 50 GB floor -> 50 GB headroom. stl_out is
    # given far more than any of these tests spends, so they exercise
    # the stl_tmp side alone; the stl_out side has its own tests below.
    _free_space(monkeypatch, stl_tmp_gb=100, stl_out_gb=10_000)
    return SequentialFreeSpaceGuard(_STL_TMP, floor_gb=50.0, safety_margin=1.0)


def _single_archive_unit(ext: str, size_bytes: int) -> IntakeUnit:
    sf = SourceFile(name=f"pack.{ext}", path=Path("/x"), size_bytes=size_bytes, ext=ext)
    return IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(sf,), total_size_bytes=size_bytes)


def test_estimate_uses_measured_expansion_ratio_for_zip(tmp_path):
    # /x doesn't exist - list_archive_contents fails (OSError), so this
    # falls back to the ratio-based guess, same as a real unreadable
    # archive would.
    unit = _single_archive_unit("zip", 1000)
    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path)
    assert compressed == 1000
    assert ratio == 1.52
    assert is_exact is False


def test_estimate_ratio_1_for_loose_file_group(tmp_path):
    sf = SourceFile(name="model.stl", path=Path("/x"), size_bytes=1000, ext="stl")
    unit = IntakeUnit(kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(sf,), total_size_bytes=1000)
    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path)
    assert ratio == 1.0
    # No archive involved - total_size_bytes already IS the final size,
    # not a guess.
    assert is_exact is True


def test_estimate_exact_for_real_zip_archive(tmp_path):
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"x" * 5000)
    sf = SourceFile(name="pack.zip", path=archive, size_bytes=archive.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(sf,), total_size_bytes=sf.size_bytes
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert compressed == sf.size_bytes
    assert is_exact is True
    assert compressed * ratio == pytest.approx(5000)


def test_estimate_exact_is_cached_and_reused_without_reextracting(tmp_path, monkeypatch):
    # Real user-reported problem: profiling a real pre-check against
    # completely unchanged data found ~38.9s of a ~39s run inside this
    # exact-sizing path, redone from scratch every single time. Requested
    # directly: cache the exact result in library_db, keyed by the same
    # (unit_id, fingerprint) the hash cache already uses.
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"x" * 5000)
    sf = SourceFile(name="pack.zip", path=archive, size_bytes=archive.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(sf,), total_size_bytes=sf.size_bytes
    )
    fingerprint = content_fingerprint(unit)
    # The exact-size cache is UPDATE-only (see library_db.py's own
    # correction) - it only ever persists once a hash-cache row already
    # exists for this exact fingerprint, exactly as planning/dryrun.py's
    # real per-unit flow always guarantees (check_already_in_library runs
    # first).
    library_db.upsert_source_hash_cache(conn, unit.unit_id, fingerprint, "fake-hash")

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch", conn)
    assert is_exact is True
    assert compressed * ratio == pytest.approx(5000)
    assert library_db.get_cached_exact_extracted_bytes(conn, unit.unit_id, fingerprint) == 5000

    def _must_not_recompute(*args, **kwargs):
        raise AssertionError("exact size should have come from cache, not real extraction")

    monkeypatch.setattr(freespace_mod, "_exact_extracted_size", _must_not_recompute)

    compressed2, ratio2, is_exact2 = estimate_extracted_size(unit, tmp_path / "scratch", conn)
    assert is_exact2 is True
    assert compressed2 * ratio2 == pytest.approx(5000)

    conn.close()


def test_a_changed_archive_is_reextracted_and_the_size_cache_is_refreshed(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"x" * 5000)
    sf = SourceFile(name="pack.zip", path=archive, size_bytes=archive.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(sf,), total_size_bytes=sf.size_bytes
    )
    fingerprint = content_fingerprint(unit)
    library_db.upsert_source_hash_cache(conn, unit.unit_id, fingerprint, "fake-hash")
    estimate_extracted_size(unit, tmp_path / "scratch", conn)
    assert library_db.get_cached_exact_extracted_bytes(conn, unit.unit_id, fingerprint) == 5000

    # Real content change - new size, so a new fingerprint too.
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"x" * 9000)
    sf2 = SourceFile(name="pack.zip", path=archive, size_bytes=archive.stat().st_size, ext="zip")
    unit2 = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(sf2,), total_size_bytes=sf2.size_bytes
    )
    new_fingerprint = content_fingerprint(unit2)
    assert new_fingerprint != fingerprint
    library_db.upsert_source_hash_cache(conn, unit2.unit_id, new_fingerprint, "fake-hash-2")

    compressed, ratio, is_exact = estimate_extracted_size(unit2, tmp_path / "scratch", conn)

    assert is_exact is True
    assert compressed * ratio == pytest.approx(9000)  # re-extracted for real, not the stale 5000
    assert library_db.get_cached_exact_extracted_bytes(conn, unit2.unit_id, new_fingerprint) == 9000
    conn.close()


def test_estimate_exact_for_real_multipart_seven_z(tmp_path):
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"x" * 8000)
    seven_z_base = tmp_path / "BigPack.7z"
    subprocess.run(["7z", "a", "-mx=0", "-v1k", str(seven_z_base), str(payload)], check=True, capture_output=True)
    volumes = sorted(tmp_path.glob("BigPack.7z.0*"))
    assert len(volumes) >= 2

    parts = tuple(
        SourceFile(name=v.name, path=v, size_bytes=v.stat().st_size, ext=v.suffix.lstrip(".")) for v in volumes
    )
    group = MultipartGroup(
        convention=ArchiveConvention.SEVEN_Z_NATIVE,
        base_name="BigPack",
        parts=parts,
        part_numbers=tuple(range(1, len(parts) + 1)),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name="BigPack",
        sources=parts,
        multipart=group,
        total_size_bytes=sum(p.size_bytes for p in parts),
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is True
    assert compressed * ratio == pytest.approx(8000)


_UNRAR_LT_PART1 = """UNRAR 7.20 freeware      Copyright (c) 1993-2026 Alexander Roshal

Archive: /x/Pack.part1.rar
Details: RAR 5, volume 1

        Name: Pack/a.stl
        Type: File
        Size: 1000
 Packed size: 900
       Ratio: 90%
       mtime: 2026-01-01 00:00:00,000000000
  Attributes: ..A....
       CRC32: AAAAAAAA
     Host OS: Windows
 Compression: RAR 5.0(v50) -m3

"""

_UNRAR_LT_PART2 = """UNRAR 7.20 freeware      Copyright (c) 1993-2026 Alexander Roshal

Archive: /x/Pack.part2.rar
Details: RAR 5, volume 2

        Name: Pack/b.stl
        Type: File
        Size: 2000
 Packed size: 1900
       Ratio: 95%
       mtime: 2026-01-01 00:00:00,000000000
  Attributes: ..A....
       CRC32: BBBBBBBB
     Host OS: Windows
 Compression: RAR 5.0(v50) -m3

"""


def test_estimate_exact_for_multipart_rar_unions_all_volumes(tmp_path, monkeypatch):
    # Real bug found with a real set of 9 volumes: exact sizing used to
    # list only part 1 (unrar lt on a single volume only reports files
    # whose header lives in THAT volume), so the "exact" estimate
    # silently missed every file whose header lives in a later volume -
    # real numbers: part 1 alone reported 1.85 of the true 16.30 GB.
    # Must union every volume's own listing
    # (list_rar_multivolume_contents).
    volume_output = {
        "/x/Pack.part1.rar": _UNRAR_LT_PART1,
        "/x/Pack.part2.rar": _UNRAR_LT_PART2,
    }

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=volume_output[cmd[-1]], stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    parts = (
        SourceFile(name="Pack.part1.rar", path=Path("/x/Pack.part1.rar"), size_bytes=900, ext="rar"),
        SourceFile(name="Pack.part2.rar", path=Path("/x/Pack.part2.rar"), size_bytes=1900, ext="rar"),
    )
    group = MultipartGroup(
        convention=ArchiveConvention.PART_N_RAR,
        base_name="Pack",
        parts=parts,
        part_numbers=(1, 2),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name="Pack",
        sources=parts,
        multipart=group,
        total_size_bytes=sum(p.size_bytes for p in parts),
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is True
    # 1000 + 2000 = 3000 real uncompressed bytes across BOTH volumes -
    # not just the 1000 that part 1 alone would report.
    assert compressed * ratio == pytest.approx(3000)


def test_estimate_falls_back_to_ratio_for_corrupt_archive(tmp_path):
    sf = SourceFile(name="bad.zip", path=Path("/does/not/exist.zip"), size_bytes=1000, ext="zip")
    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="bad", sources=(sf,), total_size_bytes=1000)

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path)

    assert is_exact is False
    assert ratio == 1.52


def test_estimate_not_exact_for_duplicate_pair(tmp_path):
    # The redundant archive's compressed size stands in for the real
    # (unmeasured here) folder content - a proxy, not verified.
    dir_source = SourceFile(name="Pack", path=Path("/x"), size_bytes=0, ext="", is_dir=True)
    archive_source = SourceFile(name="Pack.zip", path=Path("/x/Pack.zip"), size_bytes=1000, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name="Pack",
        sources=(dir_source, archive_source),
        total_size_bytes=1000,
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path)

    assert ratio == 1.0
    assert is_exact is False


# --- Nested archives (an archive containing archives - real data: 25 of
# ~193 top-level archives in stl_dl contain at least one nested archive,
# e.g. Images.zip/Non Supported.zip/One Piece.zip/X Pose.zip sitting side
# by side inside one outer rar). ---


def test_estimate_exact_recurses_into_nested_zip_in_zip(tmp_path):
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w") as zf:
        zf.writestr("model.stl", b"x" * 3000)
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("Variant/inner.zip", inner_buf.getvalue())
    sf = SourceFile(name="outer.zip", path=outer, size_bytes=outer.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="outer", sources=(sf,), total_size_bytes=sf.size_bytes
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is True
    assert compressed * ratio == pytest.approx(3000)


def test_estimate_exact_recurses_into_nested_zip_in_seven_z(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    inner = src_dir / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("model.stl", b"y" * 4000)
    archive = tmp_path / "outer.7z"
    subprocess.run(["7z", "a", str(archive), str(inner)], check=True, capture_output=True)
    sf = SourceFile(name="outer.7z", path=archive, size_bytes=archive.stat().st_size, ext="7z")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="outer", sources=(sf,), total_size_bytes=sf.size_bytes
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is True
    assert compressed * ratio == pytest.approx(4000)


def test_estimate_falls_back_when_nested_entry_is_corrupt(tmp_path):
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("broken.zip", b"not actually a zip")
    sf = SourceFile(name="outer.zip", path=outer, size_bytes=outer.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="outer", sources=(sf,), total_size_bytes=sf.size_bytes
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is False


def test_estimate_falls_back_when_nested_entry_exceeds_size_cap(tmp_path, monkeypatch):
    # Real data: a handful of huge nested entries (28 of 97, 36.4 of
    # 42.7 GB) otherwise dominate dry-run wall-clock time (~485s for a
    # real full run) - MAX_NESTED_ENTRY_EXACT_SIZE_BYTES trades exactness
    # for the rare huge case to keep dry run fast for the common one.
    monkeypatch.setattr(freespace_mod, "MAX_NESTED_ENTRY_EXACT_SIZE_BYTES", 100)
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w") as zf:
        zf.writestr("model.stl", b"x" * 3000)
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("inner.zip", inner_buf.getvalue())  # inner.zip's own size > the 100-byte cap
    sf = SourceFile(name="outer.zip", path=outer, size_bytes=outer.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="outer", sources=(sf,), total_size_bytes=sf.size_bytes
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is False


def test_estimate_falls_back_when_nesting_exceeds_depth_cap(tmp_path):
    # A pathological chain nested well past MAX_NESTED_ARCHIVE_DEPTH -
    # the whole unit must fall back to the ratio guess rather than loop
    # forever or crash.
    current_bytes = b"x" * 100
    current_name = "model.stl"
    for i in range(freespace_mod.MAX_NESTED_ARCHIVE_DEPTH + 3):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(current_name, current_bytes)
        current_bytes = buf.getvalue()
        current_name = f"level{i}.zip"
    archive = tmp_path / "outer.zip"
    archive.write_bytes(current_bytes)
    sf = SourceFile(name="outer.zip", path=archive, size_bytes=archive.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="outer", sources=(sf,), total_size_bytes=sf.size_bytes
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is False


def test_nested_archive_scratch_files_are_cleaned_up(tmp_path):
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w") as zf:
        zf.writestr("model.stl", b"x" * 10)
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("inner.zip", inner_buf.getvalue())
    sf = SourceFile(name="outer.zip", path=outer, size_bytes=outer.stat().st_size, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name="outer", sources=(sf,), total_size_bytes=sf.size_bytes
    )
    scratch = tmp_path / "scratch"

    estimate_extracted_size(unit, scratch)

    assert not scratch.exists() or not any(scratch.iterdir())


def test_unit_within_headroom_is_sufficient(guard):
    unit = _single_archive_unit("zip", 10 * 1024**3)  # 10GB * 1.52 = 15.2GB, well under 50GB
    estimate = guard.check(unit, _LIBRARY)
    assert estimate.sufficient


def test_units_are_checked_independently_not_cumulatively(guard):
    # Real bug found against real downloads: two units that individually
    # fit comfortably (15GB * 2.68 ~= 40.2GB each, under the 50GB
    # headroom) used to get summed into a running total that then
    # exceeded headroom on the second check - flagging 14 real units
    # "Insufficient free space" that easily fit on their own. Now that
    # stl_out lives on a separate pool from stl_tmp (see
    # architecture.md), each unit's transient stl_tmp scratch is freed
    # before the next one starts, so each check must be independent.
    big = _single_archive_unit("7z", 15 * 1024**3)
    first = guard.check(big, _LIBRARY)
    assert first.sufficient

    second = _single_archive_unit("7z", 15 * 1024**3)  # would have failed under the old cumulative model
    result = guard.check(second, _LIBRARY)
    assert result.sufficient


def test_insufficient_unit_does_not_affect_a_later_check(guard):
    too_big = _single_archive_unit("7z", 100 * 1024**3)
    result = guard.check(too_big, _LIBRARY)
    assert not result.sufficient

    fits = _single_archive_unit("zip", 1 * 1024**3)
    result2 = guard.check(fits, _LIBRARY)
    assert result2.sufficient


def test_dashdash_nnn_estimate_includes_scratch_overhead(tmp_path):
    sf = SourceFile(name="pack--001.zip", path=Path("/x"), size_bytes=1000, ext="zip")
    group = MultipartGroup(
        convention=ArchiveConvention.DASH_DASH_NNN,
        base_name="pack.zip",
        parts=(sf,),
        part_numbers=(1,),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name="pack",
        sources=(sf,),
        multipart=group,
        total_size_bytes=1000,
    )
    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path)
    # Normal zip ratio (1.52) + 1.0x for the transient scratch reassembly copy.
    assert compressed == 1000
    assert ratio == pytest.approx(2.52)
    assert is_exact is False


@pytest.mark.skipif(shutil.which("zip") is None, reason="needs `zip` to build a real spanned set")
def test_estimate_is_exact_for_a_spanned_zip_missing_its_final_volume(tmp_path):
    """The guard has to protect a run it is now allowed to plan.

    A headless spanned set is processed rather than parked, so something
    must size it - and 7-Zip's listing exits non-zero for it, which is
    normally the signal to give up and guess. Without the deliberate
    tolerance the estimate silently degrades to the zip expansion RATIO,
    which is exactly the case this convention is least like: the whole
    reason it is processed is that the real content is knowable.
    """
    tree = tmp_path / "tree" / "Pack"
    tree.mkdir(parents=True)
    payload = 0
    for i in range(1, 9):
        data = os.urandom(400_000)
        (tree / f"model{i}.stl").write_bytes(data)
        payload += len(data)
    subprocess.run(
        ["zip", "-q", "-s", "1m", "-r", str(tmp_path / "Undead.zip"), "."],
        cwd=tmp_path / "tree", check=True, capture_output=True,
    )
    (tmp_path / "Undead.zip").unlink()  # the volume that goes missing in the real world
    volumes = sorted(tmp_path.glob("Undead.z*"))
    assert len(volumes) >= 2

    parts = tuple(
        SourceFile(name=v.name, path=v, size_bytes=v.stat().st_size, ext=v.suffix.lstrip(".").lower())
        for v in volumes
    )
    group = MultipartGroup(
        convention=ArchiveConvention.SPLIT_ZIP, base_name="Undead", parts=parts,
        part_numbers=tuple(range(1, len(parts) + 1)), is_complete=False, missing_numbers=(0,),
    )
    unit = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="Undead", sources=parts,
        multipart=group, total_size_bytes=sum(p.size_bytes for p in parts),
    )

    compressed, ratio, is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert is_exact is True
    assert compressed * ratio == pytest.approx(payload, rel=0.01)


def test_both_sidecars_are_added_after_the_ratio_not_before_it(guard):
    """A unit can carry an image AND a video, the runner copies both, so
    the estimate has to cover both - and neither is expanded, so they
    are added flat rather than multiplied by the archive's ratio.

    Videos are the larger by an order of magnitude: one batch's seven
    run 1.0 to 5.1 MB against a 65-280 kB image, so getting this wrong
    is not a rounding error on a 15 GB batch.
    """
    archive = SourceFile(name="pack.zip", path=Path("/x"), size_bytes=1000, ext="zip")
    unit = IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE,
        display_name="pack",
        sources=(archive,),
        cover_images=(
            Sidecar(SourceFile(name="pack.jpg", path=Path("/x"), size_bytes=95_000, ext="jpg")),
        ),
        cover_videos=(
            Sidecar(SourceFile(name="pack.mp4", path=Path("/x"), size_bytes=5_000_000, ext="mp4")),
        ),
        total_size_bytes=1000,
    )

    estimate = guard.check(unit, _LIBRARY)

    # 1000 * 1.52 (zip) * 1.0 margin, then the two sidecars flat.
    assert estimate.estimated_extracted_bytes == 1520 + 95_000 + 5_000_000


# --- stl_out is checked too, and cumulatively ---


def test_stl_out_has_its_own_floor(monkeypatch):
    # The share every accepted unit lands on permanently had no floor at
    # all: the guard read disk_usage(stl_tmp_root) and nothing else, which
    # was right only while the two shared one pool. A unit that fits the
    # scratch share comfortably and does not fit the library share is
    # exactly the case that went unreported.
    _free_space(monkeypatch, stl_tmp_gb=1000, stl_out_gb=51)
    guard = SequentialFreeSpaceGuard(_STL_TMP, floor_gb=50.0, safety_margin=1.0)

    estimate = guard.check(_single_archive_unit("zip", 10 * 1024**3), _LIBRARY)

    assert not estimate.sufficient
    assert estimate.short_shares == ("stl_out",)


def test_the_share_that_is_short_is_named(monkeypatch):
    # "Free up disk space" is useless advice without the drive to free it
    # on, and with two independent pools the report cannot guess.
    _free_space(monkeypatch, stl_tmp_gb=51, stl_out_gb=51)
    guard = SequentialFreeSpaceGuard(_STL_TMP, floor_gb=50.0, safety_margin=1.0)

    estimate = guard.check(_single_archive_unit("zip", 10 * 1024**3), _LIBRARY)

    assert estimate.short_shares == ("stl_tmp", "stl_out")


def test_stl_out_is_cumulative_across_the_batch(monkeypatch):
    # The opposite model from stl_tmp's, and for the same reason that
    # made stl_tmp's per-unit: a unit that has been moved into stl_out
    # has not given its bytes back. Three units of 30.4 GB each fit
    # one at a time and do not fit together.
    _free_space(monkeypatch, stl_tmp_gb=1000, stl_out_gb=120)
    guard = SequentialFreeSpaceGuard(_STL_TMP, floor_gb=50.0, safety_margin=1.0)

    # 20 GB * 1.52 = 30.4 GB each, against 70 GB of stl_out headroom.
    first = guard.check(_single_archive_unit("zip", 20 * 1024**3), _LIBRARY)
    second = guard.check(_single_archive_unit("zip", 20 * 1024**3), _LIBRARY)
    third = guard.check(_single_archive_unit("zip", 20 * 1024**3), _LIBRARY)

    assert first.sufficient and second.sufficient
    assert not third.sufficient
    assert third.short_shares == ("stl_out",)


def test_a_unit_that_does_not_fit_claims_no_stl_out_space(monkeypatch):
    # "Process sequentially, skip what doesn't fit" - a skipped unit is
    # never extracted, so it never lands in stl_out and must not shrink
    # the headroom the units after it are measured against.
    _free_space(monkeypatch, stl_tmp_gb=1000, stl_out_gb=120)
    guard = SequentialFreeSpaceGuard(_STL_TMP, floor_gb=50.0, safety_margin=1.0)

    too_big = guard.check(_single_archive_unit("zip", 100 * 1024**3), _LIBRARY)
    assert not too_big.sufficient

    fits = guard.check(_single_archive_unit("zip", 20 * 1024**3), _LIBRARY)
    assert fits.sufficient
    assert fits.stl_out_headroom_bytes == 70 * 1024**3


def test_stl_out_headroom_reported_is_what_is_left_at_that_point(monkeypatch):
    # Unlike headroom_bytes, which is the same figure for every unit in
    # the batch, this one is what the report has to explain: the space
    # left once everything planned ahead of this unit has landed.
    _free_space(monkeypatch, stl_tmp_gb=1000, stl_out_gb=150)
    guard = SequentialFreeSpaceGuard(_STL_TMP, floor_gb=50.0, safety_margin=1.0)

    first = guard.check(_single_archive_unit("zip", 20 * 1024**3), _LIBRARY)
    second = guard.check(_single_archive_unit("zip", 20 * 1024**3), _LIBRARY)

    assert first.stl_out_headroom_bytes == 100 * 1024**3
    assert second.stl_out_headroom_bytes == 100 * 1024**3 - first.estimated_extracted_bytes


def _numbered_split_unit(tmp_path, base: str, first_bytes: bytes) -> IntakeUnit:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    parts = []
    for suffix, data in (("001", first_bytes), ("002", b"\x00" * 1000)):
        path = src / f"{base}.{suffix}"
        path.write_bytes(data)
        parts.append(SourceFile(name=path.name, path=path, size_bytes=len(data), ext=suffix))
    parts = tuple(parts)
    group = MultipartGroup(
        convention=ArchiveConvention.SEVEN_Z_NATIVE,
        base_name=base,
        parts=parts,
        part_numbers=(1, 2),
        is_complete=True,
        missing_numbers=(),
    )
    return IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name=base,
        sources=parts,
        multipart=group,
        total_size_bytes=sum(p.size_bytes for p in parts),
    )


def _only_the_ratio(monkeypatch) -> None:
    """These two fixtures are a signature and some padding, not real
    archives - enough for the routing question they are asking, not
    enough to be listed. Pinning the exact path off says so, rather than
    depending on what a tool makes of a file that is not one."""
    monkeypatch.setattr(freespace_mod, "_exact_extracted_size", lambda *a, **k: None)


def test_a_numbered_split_of_rar_content_is_priced_as_rar_plus_its_scratch_copy(tmp_path, monkeypatch):
    """The run reassembles this one before extracting it
    (execution/dispatch.py - 7-Zip cannot decode rar), so stl_tmp holds
    the whole 2.3 GB-class archive AGAIN beside what comes out of it.
    A guard that priced it as a bare 7z would leave a run to discover
    that halfway through."""
    _only_the_ratio(monkeypatch)
    unit = _numbered_split_unit(tmp_path, "Pack.rar", b"Rar!\x1a\x07\x00" + b"\x00" * 1000)

    _compressed, ratio, _is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert ratio == pytest.approx(2.29 + 1.0)  # the rar ratio, plus the reassembled copy


def test_a_real_numbered_7z_split_keeps_the_7z_ratio_and_no_scratch_copy(tmp_path, monkeypatch):
    _only_the_ratio(monkeypatch)
    unit = _numbered_split_unit(tmp_path, "Pack.7z", b"7z\xbc\xaf\x27\x1c" + b"\x00" * 1000)

    _compressed, ratio, _is_exact = estimate_extracted_size(unit, tmp_path / "scratch")

    assert ratio == pytest.approx(2.68)
