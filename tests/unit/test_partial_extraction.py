"""Partial extraction: keeping the 99% of an archive that is fine.

The case this exists for is real. `Mini Meadows Mayhem 2026-05 - Monster
Madness Vol 7` holds **244 files / 6.1 GB**, of which **2 files /
34.4 MB** fail their checksum - 0.55% of the bytes - and both are `.lys`
slicer projects whose intact `.stl` originals sit in the same archive.
`unrar` extracted the other 242 files perfectly; the runner deleted all
of it and kept the archive.

The tool behaviours encoded here were all measured against the real
binaries, not read out of documentation:

  * `unrar` DELETES a member that fails its checksum and exits 3, so the
    only way to see it is that the listing names a file that is not on
    disk.
  * `unzip` and `7z` LEAVE the member at its exact recorded length full
    of garbage and exit 2, naming it in their own output. Measured: a
    corrupt 200,000-byte member extracted as exactly 200,000 bytes, so
    no size check can find it.
"""

from __future__ import annotations

import io
import zipfile
from collections import namedtuple
from pathlib import Path

import numpy as np
import pytest
from stl import mesh as stl_mesh

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.archive_tools import (
    MISSING_ABSENT,
    MISSING_CHECKSUM,
    ArchiveEntry,
    ExtractResult,
    checksum_failures,
    damaged_zip_members,
    extract_zip,
    list_zip_contents,
)
from omnichest3d.execution.dispatch import _reconcile_partial
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.report.models import RealUnitOutcome

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    """Same mock test_runner.py uses: without it every unit here is
    skipped for free space on a machine that has plenty, and the test
    passes for the wrong reason."""
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))

# --- the three tools' real words for "this file did not survive" ---

UNZIP_OUTPUT = (
    "Archive:  /x/t.zip\n"
    "  inflating: /dest/sub dir/bad file.stl   bad CRC 0df84021  (should be b6e45bcd)\n"
    "  inflating: /dest/sub dir/keep me.stl  \n"
)
SEVEN_Z_OUTPUT = "ERROR: CRC Failed : sub dir/bad file.stl\nSub items Errors: 1\n"
UNRAR_OUTPUT = "sub dir/bad file.stl - checksum error\n"


def _result(stdout: str, exit_code: int = 2) -> ExtractResult:
    return ExtractResult(success=False, warning=False, exit_code=exit_code, stdout=stdout, stderr="")


@pytest.fixture
def dest(tmp_path) -> Path:
    root = tmp_path / "dest"
    (root / "sub dir").mkdir(parents=True)
    (root / "sub dir" / "bad file.stl").write_bytes(b"garbage")
    (root / "sub dir" / "keep me.stl").write_bytes(b"solid")
    return root


@pytest.mark.parametrize(
    "output,ext",
    [(UNZIP_OUTPUT, "zip"), (SEVEN_Z_OUTPUT, "7z"), (UNRAR_OUTPUT, "rar")],
)
def test_every_tools_own_words_are_understood(output, ext, dest, monkeypatch):
    """One captured line per tool, each naming a path WITH SPACES in it -
    the real Vol 7 paths are full of spaces and parentheses, so anything
    that split on whitespace would look fine on a synthetic fixture and
    fail on the archive this was built for.

    unzip names the DESTINATION path, the other two name the path inside
    the archive; both have to resolve to the same relative name.
    """
    monkeypatch.chdir(dest)
    output = output.replace("/dest/", f"{dest}/")

    assert checksum_failures(_result(output), ext, dest) == ["sub dir/bad file.stl"]


def test_a_file_the_tool_names_but_that_is_not_on_disk_is_not_reported(dest):
    """The safety property that makes parsing tool output acceptable at
    all. unrar deletes what it could not verify, so its own message names
    a path that is gone - and a parse that matched the wrong text would
    do the same thing. Either way the answer is "nothing", and the caller
    falls back to failing the unit."""
    (dest / "sub dir" / "bad file.stl").unlink()

    assert checksum_failures(_result(UNRAR_OUTPUT), "rar", dest) == []


def test_output_that_names_nothing_yields_nothing(dest):
    assert checksum_failures(_result("unrar: cannot open archive\n"), "rar", dest) == []
    assert checksum_failures(_result(""), "zip", dest) == []


def test_a_path_escaping_the_destination_is_never_reported(dest, tmp_path):
    """The parsed text is a path from a subprocess, so it is input.
    An absolute path outside the destination must not be resolved,
    reported, or - since the caller unlinks what this returns - deleted.
    """
    outsider = tmp_path / "outside.stl"
    outsider.write_bytes(b"solid")

    found = checksum_failures(_result(f"  inflating: {outsider}   bad CRC 1  (should be 2)\n"), "zip", dest)

    assert found == []
    assert outsider.exists()


def test_a_zip_member_unzip_cannot_even_name_is_still_found(tmp_path):
    """unzip has two damage messages and only one carries a filename.
    `bad CRC <a> (should be <b>)` names the file; the commoner
    `invalid compressed data to inflate` is printed to stderr with no
    filename at all - reproduced against the real binary, which is why
    zip does not rely on parsing.

    Reading the members back names it either way, with no output format
    to depend on."""
    archive = tmp_path / "t.zip"
    _zip_with_one_corrupt_member(
        archive, "pack/broken.stl", {"pack/broken.stl": b"x" * 4000, "pack/fine.stl": b"y" * 4000}
    )

    assert damaged_zip_members(archive) == ["pack/broken.stl"]


def _stored_zip_with_a_wrong_byte(path: Path, damaged: str, names: tuple[str, ...], data: bytes) -> None:
    """A member stored without compression, one byte of it changed: it
    unpacks to its full length, and only its checksum tells."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        for name in names:
            zf.writestr(name, data)
        info = zf.getinfo(damaged)
    raw = bytearray(path.read_bytes())
    raw[info.header_offset + 30 + len(info.filename.encode()) + len(data) // 2] ^= 0xFF
    path.write_bytes(raw)


@pytest.mark.parametrize("damaged", ["pack/first.stl", "pack/the second.stl"])
def test_the_last_file_of_a_zip_is_not_blamed_for_the_damage_of_another(tmp_path, damaged):
    """unzip's own words, from the real program: the names on stdout, and
    " bad CRC ..." on stderr without a name. Read as one text, the last
    name on stdout ran on into the message, so the last file unpacked was
    called damaged, and deleted from the pack."""
    archive = tmp_path / "t.zip"
    names = ("pack/first.stl", "pack/the second.stl", "pack/the last.stl")
    _stored_zip_with_a_wrong_byte(archive, damaged, names, b"solid " * 100)
    dest = tmp_path / "dest"
    dest.mkdir()

    result = extract_zip(archive, dest)

    assert result.exit_code == 2 and "bad CRC" in result.stderr
    assert checksum_failures(result, "zip", dest) == []
    assert checksum_failures(result, "zip", dest, damaged_zip_members(archive)) == [damaged]


@pytest.mark.parametrize("ext", ["zip", "7z", "rar"])
def test_what_the_two_streams_say_is_not_read_as_one_line(ext, dest):
    result = ExtractResult(
        success=False, warning=False, exit_code=2,
        stdout=f"  inflating: {dest}/sub dir/keep me.stl  \n", stderr=" bad CRC 128f4cfb  (should be ddc05213)\n",
    )

    assert checksum_failures(result, ext, dest) == []


def test_an_unopenable_zip_reports_no_damaged_members(tmp_path):
    """"Unopenable" is not "every member is damaged" - it is knowing
    nothing, and the caller has to fail the unit rather than accept a
    pack it cannot describe."""
    archive = tmp_path / "t.zip"
    archive.write_bytes(b"PK\x03\x04 not really a zip")

    assert damaged_zip_members(archive) == []


# --- the reconciliation itself ---


def _expected(*names: str) -> list[ArchiveEntry]:
    return [ArchiveEntry(name, 100) for name in names]


def test_a_file_in_the_listing_but_not_on_disk_is_absent(dest):
    """The unrar shape: the tool deleted what failed, so the listing is
    the only witness."""
    result = _reconcile_partial(
        [], "rar", _result("", exit_code=3), dest, _expected("sub dir/keep me.stl", "sub dir/gone.stl")
    )

    assert result is not None and result.success
    assert [(m.relative_path, m.reason) for m in result.missing_files] == [
        ("sub dir/gone.stl", MISSING_ABSENT)
    ]


def test_a_damaged_file_is_deleted_rather_than_left_to_become_a_model(dest):
    """The unzip/7z shape, and the reason this cannot just record and
    move on: the damaged file is on disk at its full recorded length, so
    left alone it becomes a `models` row and gets a thumbnail rendered
    from noise."""
    output = UNZIP_OUTPUT.replace("/dest/", f"{dest}/")

    result = _reconcile_partial(
        [], "zip", _result(output), dest, _expected("sub dir/keep me.stl", "sub dir/bad file.stl")
    )

    assert result is not None and result.success
    assert [(m.relative_path, m.reason) for m in result.missing_files] == [
        ("sub dir/bad file.stl", MISSING_CHECKSUM)
    ]
    assert not (dest / "sub dir" / "bad file.stl").exists()
    assert (dest / "sub dir" / "keep me.stl").exists()


def test_both_kinds_are_reported_together(dest):
    output = UNZIP_OUTPUT.replace("/dest/", f"{dest}/")

    result = _reconcile_partial(
        [], "zip", _result(output), dest, _expected("sub dir/keep me.stl", "sub dir/bad file.stl", "gone.stl")
    )

    assert result is not None
    assert sorted((m.relative_path, m.reason) for m in result.missing_files) == [
        ("gone.stl", MISSING_ABSENT),
        ("sub dir/bad file.stl", MISSING_CHECKSUM),
    ]


def test_naming_nothing_means_knowing_nothing(dest):
    """The archive failed for a reason nothing here can describe. A pack
    nobody can characterise is worse than no pack, so this falls back to
    the old behaviour: the caller fails the unit."""
    assert _reconcile_partial([], "zip", _result("some other disaster"), dest, _expected(
        "sub dir/keep me.stl", "sub dir/bad file.stl"
    )) is None


def test_without_a_listing_there_is_nothing_to_reconcile_against(dest):
    assert _reconcile_partial([], "rar", _result("", exit_code=3), dest, None) is None


def test_a_timeout_is_never_partial(dest):
    """Extraction was cut off at an arbitrary point, so "what is missing"
    would be "whatever came after the clock ran out" - a fact about the
    timeout, not about the archive."""
    timed_out = ExtractResult(
        success=False, warning=False, exit_code=-1, stdout="", stderr="timed out", timed_out=True
    )

    assert _reconcile_partial([], "rar", timed_out, dest, _expected("sub dir/gone.stl")) is None


def test_a_pack_whose_models_all_failed_is_not_a_pack(dest):
    """Images and READMEs survived; every mesh did not. There is nothing
    here worth putting in a model library."""
    for path in dest.rglob("*.stl"):
        path.unlink()
    (dest / "readme.txt").write_bytes(b"hello")

    assert _reconcile_partial(
        [], "rar", _result("", exit_code=3), dest, _expected("sub dir/keep me.stl", "readme.txt")
    ) is None


# --- end to end, through the real runner, with a really corrupt zip ---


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


def _config(tmp_path) -> Config:
    for name in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / name).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _zip_with_one_corrupt_member(path: Path, corrupt_name: str, entries: dict[str, bytes]) -> None:
    """A genuinely damaged archive, not a mocked exit code.

    The bytes of ONE member's compressed payload are overwritten in
    place, found through its own local-header offset, so `unzip` really
    does inflate garbage and really does report a CRC mismatch - which is
    the whole thing under test.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    with zipfile.ZipFile(path) as zf:
        info = next(i for i in zf.infolist() if i.filename == corrupt_name)
        payload = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
        compressed = info.compress_size

    # The window is scaled to the member and clamped INSIDE it. A fixed
    # one is how this fixture was first written and it was wrong in a way
    # worth remembering: these members compress to ~145 bytes, so 160
    # bytes of damage ran past the end into the NEXT member's local
    # header and broke the archive's structure instead of one file's
    # data. unzip then reported "bad zipfile offset" and dropped a file
    # that was never damaged - a different failure entirely from the one
    # under test.
    start = payload + compressed // 3
    end = min(start + max(compressed // 3, 8), payload + compressed)
    raw = bytearray(path.read_bytes())
    for offset in range(start, end):
        raw[offset] ^= 0xFF
    path.write_bytes(raw)


def test_a_corrupt_member_costs_its_pack_one_file_not_the_whole_archive(tmp_path):
    """The Vol 7 case, end to end and small enough to run in a test.

    Everything the plan promises has to hold at once: the pack exists,
    the good models are in it, the damaged file is neither on disk nor a
    models row, the loss is recorded, and the source is deleted, since a
    run is the point of no return.
    """
    config = _config(tmp_path)
    archive = config.stl_dl_path / "monster madness.zip"
    good = _cube_stl_bytes()
    _zip_with_one_corrupt_member(
        archive,
        "pack/broken.stl",
        {"pack/broken.stl": good, "pack/fine.stl": good, "pack/also fine.stl": good},
    )

    report = run_batch(config)

    assert report.summary.extracted_count == 1
    assert report.summary.failed_count == 0
    result = report.results[0]
    assert result.outcome is RealUnitOutcome.EXTRACTED
    assert [(path, reason) for path, _size, reason in result.missing_files] == [
        ("pack/broken.stl", MISSING_CHECKSUM)
    ]

    pack_dir = config.stl_out_path / "_UNSORTED" / "monster madness"
    assert (pack_dir / "fine.stl").read_bytes() == good
    assert (pack_dir / "also fine.stl").read_bytes() == good
    assert not (pack_dir / "broken.stl").exists()
    assert not archive.exists()  # the source is gone, like any other successful run

    conn = library_db.connect(config.config_path)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
        assert sorted(m["relative_path"] for m in library_db.list_models(conn, pack_id)) == [
            "also fine.stl",
            "fine.stl",
        ]
        missing = library_db.list_pack_missing_files(conn, pack_id)
        assert [(m["relative_path"], m["reason"]) for m in missing] == [("pack/broken.stl", "checksum")]
        assert library_db.pack_list_stats(conn, [pack_id])[pack_id]["missing_file_count"] == 1
    finally:
        conn.close()


def test_an_archive_that_yields_nothing_is_never_accepted_and_keeps_its_source(tmp_path):
    """The floor. Nothing about partial acceptance may weaken what
    happens when an archive is simply unusable.

    This one never reaches extraction at all - the pre-check cannot list
    it, so it is NEEDS_ATTENTION before the runner touches it, and the
    partial path is downstream of that. Worth asserting anyway: it is
    the case a reader will ask about, and "0 extracted, source intact" is
    the guarantee either way."""
    config = _config(tmp_path)
    archive = config.stl_dl_path / "hopeless.zip"
    archive.write_bytes(b"PK\x03\x04 this is not a zip at all, not even slightly")

    report = run_batch(config)

    assert report.summary.extracted_count == 0
    assert report.results[0].outcome is not RealUnitOutcome.EXTRACTED
    assert archive.exists()


# --- a zip made on Windows --------------------


def _windows_made_zip(path: Path, members: dict[str, bytes]) -> None:
    r"""A zip whose member names use `\` and whose header says it came
    from DOS/Windows - which is what makes `unzip` translate the
    separator on the way out.

    STORED, so a member's bytes lie in the file literally and one can be
    corrupted afterwards without re-deriving anything.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        for name, payload in members.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 0  # 0 = MS-DOS/Windows; 3 is Unix
            info.compress_type = zipfile.ZIP_STORED
            zf.writestr(info, payload)


def test_a_windows_made_zip_reconciles_against_what_unzip_really_wrote(tmp_path):
    r"""`list_zip_contents` returns `Pack\a.stl` verbatim, because
    `extract_single_entry` needs the literal name to ask `zipfile` for
    that member - while `unzip` writes `Pack/a.stl`. Nothing matched, so
    all three files were recorded `absent`, and the member that failed
    its checksum was not found and so was neither deleted nor reported:
    it became a `models` row 200,000 bytes long and full of zeros, which
    is the exact outcome deletion exists to prevent.
    """
    archive = tmp_path / "pack.zip"
    damaged = b"D" * 200_000
    _windows_made_zip(
        archive,
        {
            "Backslash Pack\\keep me.stl": b"solid keep\n",
            "Backslash Pack\\also fine.stl": b"solid fine\n",
            "Backslash Pack\\damaged.stl": damaged,
        },
    )
    raw = archive.read_bytes()
    start = raw.index(damaged)
    archive.write_bytes(raw[:start] + b"\0" * 64 + raw[start + 64 :])

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_zip(archive, dest)
    listing = list_zip_contents(archive)

    assert not result.success, "the fixture is meant to be a damaged archive"
    assert [entry.relative_path for entry in listing] == [
        "Backslash Pack\\keep me.stl",
        "Backslash Pack\\also fine.stl",
        "Backslash Pack\\damaged.stl",
    ]

    partial = _reconcile_partial([], "zip", result, dest, listing, archive)

    assert partial is not None and partial.success
    assert [(m.relative_path, m.reason) for m in partial.missing_files] == [
        ("Backslash Pack/damaged.stl", MISSING_CHECKSUM)
    ]
    # The damaged member is gone; the two intact ones are the pack.
    assert not (dest / "Backslash Pack" / "damaged.stl").exists()
    assert (dest / "Backslash Pack" / "keep me.stl").read_bytes() == b"solid keep\n"
    assert (dest / "Backslash Pack" / "also fine.stl").read_bytes() == b"solid fine\n"


def test_a_listing_that_matches_nothing_on_disk_is_refused(dest):
    """The fourth refusal. If every listed name is missing while
    something WAS extracted, the listing is not describing this
    extraction - some translation nobody has thought of yet - and
    reconciling against it would be fiction. The unit fails and keeps
    its source, exactly as it did before partial extraction existed."""
    assert _reconcile_partial([], "zip", _result("", exit_code=2), dest, _expected(
        "nothing/like/this.stl", "nor/this.stl"
    )) is None
