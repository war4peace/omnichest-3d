"""A download that has not finished must never be processed.

The defect these cover, measured against a copy of a real 3.0 GB archive
that was still arriving in stl_dl: `unrar lt` lists a truncated RAR,
warns on stderr and exits 1 - a warning, which every other caller is
right to treat as success - so partial extraction read the short listing
as ordinary damage, recorded a five-model pack, and deleted the source
the download manager was still writing to.
"""

import os
import shutil
import struct
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from omnichest3d.discovery.models import (
    ArchiveConvention,
    IntakeKind,
    IntakeUnit,
    MultipartGroup,
    SourceFile,
)
from omnichest3d.execution.archive_tools import list_rar_contents
from omnichest3d.planning.completeness import check_unit_is_complete


def _source(path: Path) -> SourceFile:
    return SourceFile(
        name=path.name,
        path=path,
        size_bytes=path.stat().st_size,
        ext=path.suffix.lstrip(".").lower(),
    )


def _single(path: Path) -> IntakeUnit:
    return IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE, display_name=path.stem, sources=(_source(path),)
    )


def _zip(path: Path, payload: bytes = b"x" * 4000) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("model.stl", payload)
    return path


# --- archives -------------------------------------------------------


def test_a_whole_zip_is_complete(tmp_path):
    assert check_unit_is_complete(_single(_zip(tmp_path / "pack.zip"))).complete


def test_a_truncated_zip_is_incomplete(tmp_path):
    whole = _zip(tmp_path / "whole.zip").read_bytes()
    half = tmp_path / "pack.zip"
    half.write_bytes(whole[: len(whole) // 2])

    verdict = check_unit_is_complete(_single(half))

    assert verdict.incomplete
    # The operator gets the filename, not just "incomplete" - a report
    # can carry two hundred of these at once.
    assert "pack.zip" in verdict.detail


def test_a_truncated_7z_is_incomplete(tmp_path):
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 20000)
    whole = tmp_path / "whole.7z"
    subprocess.run(["7z", "a", "-mx=0", str(whole), str(payload)], check=True, capture_output=True)
    half = tmp_path / "pack.7z"
    half.write_bytes(whole.read_bytes()[:120])

    assert check_unit_is_complete(_single(half)).incomplete


def test_an_empty_file_wearing_an_archive_extension_is_incomplete(tmp_path):
    """What a download looks like the instant it is created."""
    empty = tmp_path / "pack.zip"
    empty.write_bytes(b"")

    assert check_unit_is_complete(_single(empty)).incomplete


# --- the RAR hole, which is what the item was about ------------------

_TRUNCATED_LT = """UNRAR 7.20 freeware      Copyright (c) 1993-2026 Alexander Roshal

Archive: /x/Pack.rar
Details: RAR 5

        Name: Pack/model.stl
        Type: File
        Size: 12345
 Packed size: 6000
       Ratio: 48%
       mtime: 2026-01-01 00:00:00,000000000
  Attributes: ..A....
       CRC32: DEADBEEF
     Host OS: Windows
 Compression: RAR 5.0(v50) -m3

"""


def test_a_truncated_rar_listing_is_refused_even_though_unrar_exits_one(monkeypatch):
    """The exact shape measured on the real archive: exit 1 (a warning),
    a partial listing on stdout, and the truncation message on STDERR -
    which is where the parser was not looking.

    Without this the listing comes back as a short but plausible set of
    entries, and execution/dispatch.py reconciles a failed extraction
    against it into a "partial" pack whose source is then deleted.
    """

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout=_TRUNCATED_LT, stderr="\nUnexpected end of archive\n"
        )

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    assert list_rar_contents(Path("/x/Pack.rar")) is None


def test_an_ordinary_warning_still_lists(monkeypatch):
    """The rule this must not break: exit 1 means "non-fatal warning" for
    real archives, and treating it as failure would discard real content
    (architecture.md, "The archive programs")."""

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout=_TRUNCATED_LT, stderr="\nsome unrelated warning\n"
        )

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    entries = list_rar_contents(Path("/x/Pack.rar"))

    assert entries is not None
    assert [e.relative_path for e in entries] == ["Pack/model.stl"]


# --- multi-part -----------------------------------------------------


def _split_zip_unit(tmp_path: Path, *, final_volume: bool) -> IntakeUnit:
    """A PKZIP spanned set, optionally without its final `.zip`."""
    src = tmp_path / "model.stl"
    # Incompressible, or `zip -s` produces a single volume and there is
    # no spanned set to test.
    src.write_bytes(os.urandom(400000))
    subprocess.run(
        ["zip", "-s", "64k", "-r", str(tmp_path / "Set.zip"), src.name],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    parts = sorted(p for p in tmp_path.glob("Set.z*"))
    assert len(parts) > 1, f"fixture did not split: {[p.name for p in parts]}"
    if not final_volume:
        (tmp_path / "Set.zip").unlink()
        parts = [p for p in parts if p.suffix != ".zip"]
    numbered = []
    for p in sorted(parts):
        numbered.append((0 if p.suffix == ".zip" else int(p.suffix[2:]), p))
    numbered.sort()
    group = MultipartGroup(
        convention=ArchiveConvention.SPLIT_ZIP,
        base_name="Set",
        parts=tuple(_source(p) for _n, p in numbered),
        part_numbers=tuple(n for n, _p in numbered),
        is_complete=final_volume,
        missing_numbers=() if final_volume else (0,),
    )
    return IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name="Set",
        sources=group.parts,
        multipart=group,
    )


def test_a_spanned_zip_missing_only_its_final_volume_is_left_alone(tmp_path):
    """The one incompleteness the tool processes on purpose.

    A set whose `.zip` was deleted years ago is planned deliberately and
    lands as a partial extraction (architecture.md). This check must not
    re-park it - which it did until it learned to ask.
    """
    assert check_unit_is_complete(_split_zip_unit(tmp_path, final_volume=False)).complete


def test_a_whole_spanned_zip_is_complete(tmp_path):
    assert check_unit_is_complete(_split_zip_unit(tmp_path, final_volume=True)).complete


# --- loose model files ----------------------------------------------


# --- volume sets whose LAST volume has not arrived

RAR_FIXTURES = Path(__file__).parent / "rar_volume_fixtures"


def _rar_set_unit(
    tmp_path: Path,
    volumes: list[str],
    *,
    cut: dict[str, int] | None = None,
    names: list[str] | None = None,
    convention: ArchiveConvention = ArchiveConvention.PART_N_RAR,
) -> IntakeUnit:
    """A `.partN.rar` set made of the committed `rar`-written fixtures,
    as discovery groups it: the names run 1..N with no gap, so to the
    naming it is whole. `cut` keeps only the first N bytes of a volume,
    as a download still arriving has; `names` copies the volumes under
    other names, as an old-style `.rar .r00 .r01` set has."""
    parts = []
    for name, target_name in zip(volumes, names or volumes, strict=True):
        target = tmp_path / target_name
        shutil.copyfile(RAR_FIXTURES / name, target)
        if cut and name in cut:
            with target.open("r+b") as handle:
                handle.truncate(cut[name])
        parts.append(_source(target))
    group = MultipartGroup(
        convention=convention,
        base_name="tithe",
        parts=tuple(parts),
        part_numbers=tuple(range(1, len(parts) + 1)),
        is_complete=True,
        missing_numbers=(),
    )
    return IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="tithe", sources=group.parts, multipart=group
    )


def test_rar_set_whose_last_volume_is_missing_is_incomplete(tmp_path):
    """Part 1 lists perfectly well without part 3 - unrar reads forward
    and complains only when it gets there, which the run used to read as
    damage, file the rest as a partial pack and delete parts 1 and 2."""
    verdict = check_unit_is_complete(_rar_set_unit(tmp_path, ["tithe.part1.rar", "tithe.part2.rar"]))
    assert verdict.incomplete
    assert "is not the last volume of its set, and the next volume has not arrived" in verdict.detail
    assert "tithe.part2.rar" in verdict.detail


def test_rar_set_whose_last_volume_is_present_is_complete(tmp_path):
    unit = _rar_set_unit(tmp_path, ["tithe.part1.rar", "tithe.part2.rar", "tithe.part3.rar"])
    assert check_unit_is_complete(unit).complete


TITHE = ["tithe.part1.rar", "tithe.part2.rar", "tithe.part3.rar"]


@pytest.mark.parametrize("keep", [5120, 300, 0], ids=["half", "300 bytes", "empty"])
def test_a_rar_set_whose_middle_volume_is_cut_short_is_incomplete(tmp_path, keep):
    """Telegram's queue finishes the last-queued file first, so part 3
    whole and part 2 half-written is a set still arriving - and part 1
    lists it without a word, because unrar steps over the data part 2 is
    missing. The pre-check said Planned and the run failed on a checksum
    error, sending the operator after a damaged archive. Every RAR5 volume
    ends with an end header; part 2 has none."""
    verdict = check_unit_is_complete(_rar_set_unit(tmp_path, TITHE, cut={"tithe.part2.rar": keep}))
    assert verdict.incomplete
    assert verdict.detail == (
        "“tithe.part1.rar” belongs to a set with “tithe.part2.rar”, which ends too early."
    )


def test_a_rar_set_whose_last_volume_is_cut_short_names_it(tmp_path):
    verdict = check_unit_is_complete(_rar_set_unit(tmp_path, TITHE, cut={"tithe.part3.rar": 2000}))
    assert verdict.incomplete
    assert "“tithe.part3.rar”, which ends too early" in verdict.detail


def test_an_old_style_rar_set_whose_middle_volume_is_cut_short_is_incomplete(tmp_path):
    """`.rar .r00 .r01` names, the same RAR5 volumes inside."""
    unit = _rar_set_unit(
        tmp_path,
        TITHE,
        cut={"tithe.part2.rar": 5120},
        names=["tithe.rar", "tithe.r00", "tithe.r01"],
        convention=ArchiveConvention.CLASSIC_RNN,
    )
    verdict = check_unit_is_complete(unit)
    assert verdict.incomplete
    assert "“tithe.r00”, which ends too early" in verdict.detail


def test_a_rar_set_no_volume_of_which_answers_as_rar5_keeps_the_listings_word(tmp_path, monkeypatch):
    """RAR4 leaves its end block optional, so a RAR4 volume without one
    says nothing about how much of it arrived: the set is planned as
    before, and a cut one still fails safely in the run. The same for a
    set none of whose volumes answers at all."""
    from omnichest3d.discovery.rar_volume_header import RarEnd
    from omnichest3d.planning import completeness

    answers = {"tithe.part1.rar": RarEnd(generation=4, is_last_volume=False), "tithe.part2.rar": None,
               "tithe.part3.rar": RarEnd(generation=4, is_last_volume=True)}
    monkeypatch.setattr(completeness, "probe_rar_end", lambda path: answers[path.name])
    assert check_unit_is_complete(_rar_set_unit(tmp_path, TITHE)).complete

    monkeypatch.setattr(completeness, "probe_rar_end", lambda path: None)
    assert check_unit_is_complete(_rar_set_unit(tmp_path, TITHE)).complete


def _spanned_set(tmp_path: Path) -> list[Path]:
    src = tmp_path / "model.stl"
    src.write_bytes(os.urandom(400000))
    subprocess.run(
        ["zip", "-s", "64k", "-r", str(tmp_path / "Set.zip"), src.name],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    volumes = sorted(tmp_path.glob("Set.z*"))
    assert len(volumes) > 3, f"fixture did not split enough: {[p.name for p in volumes]}"
    return volumes


def _spanned_unit(volumes: list[Path]) -> IntakeUnit:
    """As discovery sees it: numbered by name, the `.zip` as 0, and whole
    by the names because no gap shows in them."""
    numbered = sorted((0 if p.suffix == ".zip" else int(p.suffix[2:]), p) for p in volumes)
    group = MultipartGroup(
        convention=ArchiveConvention.SPLIT_ZIP,
        base_name="Set",
        parts=tuple(_source(p) for _n, p in numbered),
        part_numbers=tuple(n for n, _p in numbered),
        is_complete=True,
        missing_numbers=(),
    )
    return IntakeUnit(kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="Set", sources=group.parts, multipart=group)


def test_spanned_zip_whose_last_data_volume_is_missing_is_incomplete(tmp_path):
    """The `.zip` holds the directory, so 7-Zip lists the set without its
    last `.zNN`; the names show no gap either. The `.zip`'s own record
    says how many volumes precede it."""
    volumes = _spanned_set(tmp_path)
    last_data = max(v for v in volumes if v.suffix != ".zip")
    last_data.unlink()
    verdict = check_unit_is_complete(_spanned_unit([v for v in volumes if v != last_data]))
    assert verdict.incomplete
    assert f"“Set.z{int(last_data.suffix[2:]):02d}”, which has not arrived" in verdict.detail


def test_spanned_zip_whose_last_data_volume_is_cut_short_is_incomplete(tmp_path):
    """Telegram's queue delivers the small `.zip` first and the big
    `.zNN` before it last; half of it is on disk and every name is here.
    The directory says where every member lies, and the span across the
    cut volume no longer holds the member that crosses it."""
    volumes = _spanned_set(tmp_path)
    last_data = max(v for v in volumes if v.suffix != ".zip")
    data = last_data.read_bytes()
    last_data.write_bytes(data[: len(data) // 2])
    verdict = check_unit_is_complete(_spanned_unit(volumes))
    assert verdict.incomplete
    assert f"“{last_data.name}”, and one of these ends too early" in verdict.detail


def test_a_whole_spanned_zip_read_against_its_own_directory_is_complete(tmp_path):
    assert check_unit_is_complete(_spanned_unit(_spanned_set(tmp_path))).complete


def _binary_stl(triangles: int) -> bytes:
    return b"\0" * 80 + struct.pack("<I", triangles) + b"\0" * (50 * triangles)


def test_a_whole_binary_stl_is_complete(tmp_path):
    path = tmp_path / "model.stl"
    path.write_bytes(_binary_stl(20))
    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(_source(path),)
    )

    assert check_unit_is_complete(unit).complete


def test_a_truncated_binary_stl_is_incomplete(tmp_path):
    """The header states the file's exact length, so a download stopped
    anywhere lands short of it: partway through a record, as one stops 49
    times in 50, or more than ten records short of a whole one. Up to ten
    on a whole record is an exporter's miscount, whole for the reader and
    so for the pre-check."""
    path = tmp_path / "model.stl"
    path.write_bytes(_binary_stl(20)[:-130])
    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(_source(path),)
    )

    assert check_unit_is_complete(unit).incomplete


def test_a_binary_stl_whose_header_says_solid_is_whole_by_its_length(tmp_path):
    """SolidWorks writes `solid <part name>` into a binary STL's 80-byte
    header, and there is no `endsolid` to find: such a file was held as
    truncated at every pre-check, for good. Its length is the proof, as
    it is for any binary STL - and a cut copy of it is still caught."""
    header = b"solid Printable 043 - Muffler_".ljust(80, b" ")
    body = struct.pack("<I", 12) + b"\x01" * (50 * 12)
    whole = tmp_path / "Printable 043 - Muffler.stl"
    whole.write_bytes(header + body)
    cut = tmp_path / "cut.stl"
    cut.write_bytes((header + body)[:-30])

    def verdict(path):
        return check_unit_is_complete(
            IntakeUnit(kind=IntakeKind.LOOSE_FILE_GROUP, display_name=path.stem, sources=(_source(path),))
        )

    assert whole.stat().st_size == 84 + 50 * 12
    assert verdict(whole).complete
    assert verdict(cut).incomplete
    assert verdict(cut).detail == "“cut.stl” ends too early."


def test_an_ascii_stl_without_its_end_marker_is_incomplete(tmp_path):
    whole = tmp_path / "whole.stl"
    whole.write_bytes(b"solid thing\n" + b"  facet normal 0 0 0\n" * 500 + b"endsolid thing\n")
    half = tmp_path / "model.stl"
    half.write_bytes(whole.read_bytes()[:-40])

    unit_whole = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP, display_name="whole", sources=(_source(whole),)
    )
    unit_half = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(_source(half),)
    )

    assert check_unit_is_complete(unit_whole).complete
    assert check_unit_is_complete(unit_half).incomplete


def test_an_ascii_stl_with_a_byte_order_mark_is_whole(tmp_path):
    """The mark before `solid` held a whole text STL as a download that
    stops early, for good."""
    body = b"solid thing\n" + b"  facet normal 0 0 0\n" * 500 + b"endsolid thing\n"
    whole = tmp_path / "whole.stl"
    whole.write_bytes(b"\xef\xbb\xbf" + body)
    half = tmp_path / "half.stl"
    half.write_bytes(whole.read_bytes()[:-40])

    def verdict(path):
        return check_unit_is_complete(
            IntakeUnit(kind=IntakeKind.LOOSE_FILE_GROUP, display_name=path.stem, sources=(_source(path),))
        )

    assert verdict(whole).complete
    assert verdict(half).incomplete


def _records(vectors, normals) -> bytes:
    import numpy as np

    from tests.unit.test_rendering import _RECORD

    records = np.zeros(len(vectors), dtype=_RECORD)
    records["n"], records["v"] = normals, vectors
    return records.tobytes()


def _binary(count: int, body: bytes) -> bytes:
    return b"\0" * 80 + struct.pack("<I", count) + body


def _text(prefix: bytes = b"", upper: bool = False, end: bytes = b"endsolid thing\r\n") -> bytes:
    from tests.unit.test_rendering import _facet_text, _sound_cube

    data = b"solid thing\r\n" + b"".join(_facet_text(*_sound_cube())) + end
    return prefix + (data.upper() if upper else data)


def _loose_stls() -> dict[str, tuple[bytes, bool]]:
    """(the file's bytes, whether it is whole) for the five sound kinds the
    pre-check held and the cut kinds it must."""
    from tests.unit.test_rendering import _sound_cube

    vectors, normals = _sound_cube()
    records = _records(vectors, normals)
    return {
        "past its count": (_binary(10, records), True),
        "a newline after its records": (_binary(len(vectors), records) + b"\n", True),
        "blank space before solid": (_text(prefix=b"\r\n  "), True),
        "upper-case SOLID": (_text(upper=True), True),
        "padded with zeros after endsolid": (_text(end=b"endsolid thing\r\n" + b"\0" * 70_000), True),
        "a byte-order mark": (_text(prefix=b"\xef\xbb\xbf"), True),
        "a solid named facet": (_text().replace(b"thing", b"facetted"), True),
        "text written after its counted records": (
            _binary(len(vectors), records) + b"solid note\r\nmade by a seller, see example.com\r\nendsolid note\r\n",
            True,
        ),
        "fewer records than counted": (_binary(len(vectors) + 100, records), False),
        "cut mid-record past its count": (_binary(10, records) + records[:20], False),
        "cut mid-record": (_binary(len(vectors), records[:-10]), False),
        "a text STL cut short": (_text(end=b"")[:-40], False),
        "zeros and no endsolid": (_text(end=b"\0" * 2_000), False),
        "a picture under the name": (b"\x89PNG\r\n\x1a\n" + b"\0" * 72 + struct.pack("<I", 2) + b"\x01" * 124, False),
    }


@pytest.mark.parametrize("case", list(_loose_stls()))
def test_a_loose_stl_is_whole_exactly_when_its_reader_reads_it_whole(tmp_path, case):
    """The pre-check asks the reader's rule. Its own disagreed in five
    ways, and each held a sound loose STL as a download that stops
    early, for good; a download cut short, or cut mid-record, is still
    held."""
    from omnichest3d.rendering import integrity
    from omnichest3d.rendering.stl_thumbnail import render_stl_thumbnail

    data, whole = _loose_stls()[case]
    path = tmp_path / "model.stl"
    path.write_bytes(data)
    unit = IntakeUnit(kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(_source(path),))

    verdict = check_unit_is_complete(unit)

    assert verdict.complete is whole, case
    if whole:
        assert render_stl_thumbnail(path, 64).verdict == integrity.SOUND, case
    else:
        assert "ends too early" in verdict.detail


def test_a_text_stl_holding_no_facet_has_finished_arriving(tmp_path):
    """Whole as a file, and the reader's to call empty: holding it as a
    download that stops early kept it out of the library for good."""
    from omnichest3d.rendering.stl_thumbnail import render_stl_thumbnail

    path = tmp_path / "model.stl"
    path.write_bytes(b"solid x\nendsolid x\n")
    unit = IntakeUnit(kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(_source(path),))

    assert check_unit_is_complete(unit).complete
    assert render_stl_thumbnail(path, 64).verdict.kind == "empty"


@pytest.mark.parametrize("ext", ["blend", "lys", "obj"])
def test_a_format_with_no_end_marker_is_accepted_as_is(tmp_path, ext):
    """The accepted gap, recorded so it is a decision rather than an
    oversight: these carry no end marker this tool can read, and closing
    the hole would need a clock as a safety, which is exactly what the
    Telegram queue rules out.
    """
    path = tmp_path / f"model.{ext}"
    path.write_bytes(b"truncated who knows")
    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP, display_name="model", sources=(_source(path),)
    )

    assert check_unit_is_complete(unit).complete


# --- what a downloader calls its own working file --------------------


@pytest.mark.parametrize("suffix", [".part", ".crdownload", ".!qB", ".tmp"])
def test_an_in_progress_download_is_recognised_by_name(tmp_path, suffix):
    """These never reach a content check: they are not archives, so they
    are ORPHANs, and the runner copies an orphan into `_orphaned_<date>/`
    and deletes its source. The name is the only signal available before
    that happens."""
    path = tmp_path / f"Pack.zip{suffix}"
    path.write_bytes(b"partial bytes")
    unit = IntakeUnit(kind=IntakeKind.ORPHAN, display_name=path.name, sources=(_source(path),))

    assert check_unit_is_complete(unit).incomplete


def test_an_ordinary_orphan_is_not_called_a_download(tmp_path):
    path = tmp_path / "notes.pdf"
    path.write_bytes(b"%PDF-1.4 whatever")
    unit = IntakeUnit(kind=IntakeKind.ORPHAN, display_name=path.name, sources=(_source(path),))

    assert check_unit_is_complete(unit).complete


def test_a_directory_is_never_probed(tmp_path):
    """A LOOSE_DIRECTORY is out of scope by decision: detecting one still
    being copied in means walking it, and a run does not delete a
    directory source anyway."""
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x")
    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_DIRECTORY,
        display_name="Pack",
        sources=(SourceFile(name="Pack", path=folder, size_bytes=0, ext="", is_dir=True),),
    )

    assert check_unit_is_complete(unit).complete


def test_the_check_does_not_read_a_large_archive_end_to_end(tmp_path):
    """Cheapness is a feature, not an accident: this runs for every unit
    in a batch that can hold hundreds, before anything is hashed. zip
    keeps its directory at the end of the file, so the answer costs a
    seek rather than a read of 5 MB."""
    path = tmp_path / "big.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("model.stl", os.urandom(5_000_000))

    started = time.perf_counter()
    assert check_unit_is_complete(_single(path)).complete
    elapsed = time.perf_counter() - started

    assert path.stat().st_size > 4_000_000
    # Generous by three orders of magnitude against reading the file;
    # this only has to fail if the implementation starts streaming it.
    assert elapsed < 0.5


# --- a program that is not installed ----------------


def test_a_missing_program_is_said_so_not_called_an_incomplete_download(tmp_path, monkeypatch):
    """Without Debian's non-free `unrar` - the likeliest first mistake in
    an image somebody builds - every RAR read as a download that "stops
    early", which sends the operator after the wrong problem."""
    from omnichest3d.execution import archive_tools

    monkeypatch.setattr(archive_tools, "UNRAR_BIN", "unrar-not-installed")
    monkeypatch.setitem(archive_tools.TOOL_FOR_EXT, "rar", "unrar-not-installed")
    archive = tmp_path / "Pack.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"x" * 200)

    answer = check_unit_is_complete(_single(archive))

    assert answer.incomplete
    assert answer.tool_missing
    assert "needs the program unrar-not-installed, which is not installed" in answer.detail
    assert "stops early" not in answer.detail


def test_an_installed_program_and_a_truncated_archive_still_read_as_incomplete(tmp_path):
    """The other half: with the program there, a file that really does
    stop early says so."""
    archive = tmp_path / "Pack.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"x" * 200)

    answer = check_unit_is_complete(_single(archive))

    assert answer.incomplete
    assert not answer.tool_missing
    assert "ends too early" in answer.detail


def test_missing_tools_names_only_what_is_absent(monkeypatch):
    from omnichest3d.execution import archive_tools

    assert archive_tools.missing_tools() == []

    monkeypatch.setattr(archive_tools, "UNRAR_BIN", "unrar-not-installed")

    assert archive_tools.missing_tools() == ["unrar-not-installed"]


# --- encrypted archives -----------------------


def test_an_encrypted_7z_is_reported_as_password_protected_not_as_a_short_download(tmp_path):
    """Nothing read it, so "the archive has no readable end - it stops
    early" is the wrong thing to tell the operator: it sends them to
    wait for a volume that was never missing. And it must answer at ONCE
    - from a terminal, 7z sat out its whole budget waiting for a
    password nobody could type."""
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 20000)
    archive = tmp_path / "pack.7z"
    subprocess.run(
        ["7z", "a", "-mhe=on", "-pswordfish", str(archive), str(payload)],
        check=True,
        capture_output=True,
    )

    started = time.monotonic()
    verdict = check_unit_is_complete(_single(archive))
    elapsed = time.monotonic() - started

    assert verdict.incomplete
    assert verdict.password_protected
    assert not verdict.tool_missing
    assert "asks for a password" in verdict.detail
    assert "pack.7z" in verdict.detail
    assert elapsed < 2.0, f"it waited {elapsed:.1f}s for a password"


def test_an_ordinary_7z_is_not_called_password_protected(tmp_path):
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 20000)
    archive = tmp_path / "pack.7z"
    subprocess.run(["7z", "a", "-mx=0", str(archive), str(payload)], check=True, capture_output=True)

    verdict = check_unit_is_complete(_single(archive))

    assert verdict.complete
    assert not verdict.password_protected


def test_a_truncated_7z_is_still_a_short_download_and_not_a_password(tmp_path):
    """The probe must not turn every unreadable archive into an
    encrypted one: it asks, and this one says no."""
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 20000)
    whole = tmp_path / "whole.7z"
    subprocess.run(["7z", "a", "-mx=0", str(whole), str(payload)], check=True, capture_output=True)
    half = tmp_path / "pack.7z"
    half.write_bytes(whole.read_bytes()[:120])

    verdict = check_unit_is_complete(_single(half))

    assert verdict.incomplete
    assert not verdict.password_protected
    assert "ends too early" in verdict.detail
