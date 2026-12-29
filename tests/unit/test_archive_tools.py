import subprocess
import zipfile
import zlib
from pathlib import Path

import pytest

from omnichest3d.constants import EXTRACTION_TIMEOUT_SECONDS
from omnichest3d.execution.archive_tools import (
    ArchiveEntry,
    effective_timeout_seconds,
    extract_7z,
    extract_rar,
    extract_single_entry,
    extract_zip,
    list_7z_contents,
    list_archive_contents,
    list_rar_contents,
    list_rar_multivolume_contents,
    list_zip_contents,
)


def test_exit_code_1_is_success_with_warning_not_failure(tmp_path, monkeypatch):
    # Real bug found running against real downloads: unzip (and 7z,
    # unrar) exit 1 for a non-fatal warning while still extracting
    # content correctly - e.g. "appears to use backslashes as path
    # separators". Treating any non-zero exit as failure deleted real,
    # successfully-extracted content.
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="warning: something minor")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    result = extract_zip(Path("/x.zip"), Path("/dest"))

    assert result.success
    assert result.warning
    assert result.exit_code == 1


def test_exit_code_2_is_a_real_failure(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=2, stdout="", stderr="error in zipfile")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    result = extract_zip(Path("/x.zip"), Path("/dest"))

    assert not result.success
    assert not result.warning


def test_exit_code_0_is_clean_success(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    result = extract_zip(Path("/x.zip"), Path("/dest"))

    assert result.success
    assert not result.warning


# --- listing (real archives where the tool exists; monkeypatched subprocess
# output for rar, since only unrar (extraction/listing) is installed here,
# not the proprietary rar creation tool - same reasoning test_dispatch.py's
# rar tests already use). ---


def test_list_zip_contents_real_archive(tmp_path):
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Base/model.stl", b"x" * 100)
        zf.writestr("Base/", b"")  # explicit directory entry - must be excluded

    entries = list_zip_contents(archive)

    # With the CRC32 the zip's own header carries.
    assert entries == [ArchiveEntry("Base/model.stl", 100, zlib.crc32(b"x" * 100))]


def test_a_real_7z_listing_carries_each_files_crc32_and_an_empty_files_is_zero(tmp_path):
    """7-Zip prints no CRC for an empty file; an empty file's CRC32 is 0
    by definition, and a missing value must not read as unknown."""
    src = tmp_path / "src"
    (src / "Base").mkdir(parents=True)
    (src / "Base" / "model.stl").write_bytes(b"solid model" * 30)
    (src / "Base" / "empty.txt").write_bytes(b"")
    archive = tmp_path / "pack.7z"
    subprocess.run(["7z", "a", str(archive), "Base"], cwd=src, check=True, capture_output=True)

    entries = {e.relative_path: e for e in list_7z_contents(archive)}

    assert entries["Base/model.stl"].crc32 == zlib.crc32(b"solid model" * 30)
    assert entries["Base/empty.txt"].crc32 == 0


def test_list_zip_contents_corrupt_archive_returns_none(tmp_path):
    archive = tmp_path / "corrupt.zip"
    archive.write_bytes(b"not actually a zip file")

    assert list_zip_contents(archive) is None


def test_list_zip_contents_missing_archive_returns_none(tmp_path):
    assert list_zip_contents(tmp_path / "nope.zip") is None


def test_list_7z_contents_real_archive(tmp_path):
    src = tmp_path / "model.stl"
    src.write_bytes(b"y" * 250)
    archive = tmp_path / "pack.7z"
    subprocess.run(["7z", "a", str(archive), str(src)], check=True, capture_output=True)

    entries = list_7z_contents(archive)

    assert entries is not None
    assert [(e.relative_path, e.size_bytes) for e in entries] == [("model.stl", 250)]


def test_list_7z_contents_corrupt_archive_returns_none(tmp_path):
    archive = tmp_path / "corrupt.7z"
    archive.write_bytes(b"not actually a 7z file")

    assert list_7z_contents(archive) is None


def test_list_7z_contents_split_archive_excludes_volume_summary_block(tmp_path):
    # Real bug found writing this feature: `7z l -slt` on a SPLIT (multi-
    # volume, -v) archive's first part inserts an extra "Path = <name> /
    # Size = <total container size>" summary sub-block ahead of the real
    # entries, describing the split container itself - not a file. That
    # sub-block has Path+Size but no Attributes (real entries always have
    # one), so it must be excluded the same way the ordinary single-
    # archive preamble block already is - otherwise the container's own
    # size gets double-counted into the sum.
    src = tmp_path / "model.stl"
    src.write_bytes(b"y" * 8000)
    archive = tmp_path / "pack.7z"
    subprocess.run(["7z", "a", "-mx=0", "-v1k", str(archive), str(src)], check=True, capture_output=True)
    first_volume = tmp_path / "pack.7z.001"
    assert first_volume.exists()

    entries = list_7z_contents(first_volume)

    assert entries is not None
    assert [(e.relative_path, e.size_bytes) for e in entries] == [("model.stl", 8000)]


_UNRAR_LT_SAMPLE = """UNRAR 7.20 freeware      Copyright (c) 1993-2026 Alexander Roshal

Archive: /x/Pack.rar
Details: RAR 5

        Name: Pack/Base/model.stl
        Type: File
        Size: 12345
 Packed size: 6000
       Ratio: 48%
       mtime: 2026-01-01 00:00:00,000000000
  Attributes: ..A....
       CRC32: DEADBEEF
     Host OS: Windows
 Compression: RAR 5.0(v50) -m3

        Name: Pack/Base
        Type: Directory
       mtime: 2026-01-01 00:00:00,000000000
  Attributes: ...D...
       CRC32: 00000000
     Host OS: Windows
 Compression: RAR 5.0(v50) -m0

"""


def test_list_rar_contents_parses_technical_listing(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=_UNRAR_LT_SAMPLE, stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    entries = list_rar_contents(Path("/x/Pack.rar"))

    # The archive-info preamble block and the directory entry must both
    # be excluded - only the one real file entry survives.
    assert entries is not None
    assert [(e.relative_path, e.size_bytes) for e in entries] == [("Pack/Base/model.stl", 12345)]
    assert entries[0].crc32 == 0xDEADBEEF


def test_list_rar_contents_nonzero_exit_returns_none(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=2, stdout="", stderr="corrupt")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    assert list_rar_contents(Path("/x/bad.rar")) is None


_UNRAR_LT_VOLUME_1 = """UNRAR 7.20 freeware      Copyright (c) 1993-2026 Alexander Roshal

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

_UNRAR_LT_VOLUME_2 = """UNRAR 7.20 freeware      Copyright (c) 1993-2026 Alexander Roshal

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


def test_list_rar_multivolume_contents_unions_across_volumes(monkeypatch):
    # Real bug found with a real set of 9 volumes: `unrar lt` on volume
    # 1 alone only reports files whose header lives in volume 1
    # (confirmed real: 88 of 274 files) - the true listing is the union
    # across every volume.
    volume_output = {
        "/x/Pack.part1.rar": _UNRAR_LT_VOLUME_1,
        "/x/Pack.part2.rar": _UNRAR_LT_VOLUME_2,
    }

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=volume_output[cmd[-1]], stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    entries = list_rar_multivolume_contents([Path("/x/Pack.part1.rar"), Path("/x/Pack.part2.rar")])

    assert entries is not None
    assert {(e.relative_path, e.size_bytes) for e in entries} == {("Pack/a.stl", 1000), ("Pack/b.stl", 2000)}


def test_list_rar_multivolume_contents_dedupes_same_name_across_volumes(monkeypatch):
    # A file whose data spans a volume boundary is listed in every volume
    # it touches (see the next test), so the union dedupes by name.
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=_UNRAR_LT_VOLUME_1, stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    entries = list_rar_multivolume_contents([Path("/x/Pack.part1.rar"), Path("/x/Pack.part2.rar")])

    assert entries is not None
    assert [(e.relative_path, e.size_bytes) for e in entries] == [("Pack/a.stl", 1000)]


# The real shape of a file split across two volumes, from `unrar lt` on
# the "Marmots Factory 12-2025 - The Pine Hills" set: part 1 lists it
# with only its fragment's Pack-CRC32, part 2 again with the whole file's
# CRC32 - which is what the file extracted from the set really hashes to.
_UNRAR_LT_SPLIT_1 = """Archive: /x/Iron.part1.rar
Details: RAR 5, volume 1

        Name: Iron/Mossbank_Ogre_03_50mm_Base.stl
        Type: File
        Size: 19959984
 Packed size: 5070123
       Ratio: 25%
       mtime: 2025-12-01 00:00:00,000000000
  Attributes: ..A....
  Pack-CRC32: 5DBCD153
     Host OS: Windows
 Compression: RAR 5.0(v50) -m3

"""

_UNRAR_LT_SPLIT_2 = """Archive: /x/Iron.part2.rar
Details: RAR 5, volume 2

        Name: Iron/Mossbank_Ogre_03_50mm_Base.stl
        Type: File
        Size: 19959984
 Packed size: 1044188
       Ratio: 5%
       mtime: 2025-12-01 00:00:00,000000000
  Attributes: ..A....
       CRC32: 3FB34DC0
     Host OS: Windows
 Compression: RAR 5.0(v50) -m3

"""


@pytest.mark.parametrize("order", [("1", "2"), ("2", "1")])
def test_a_file_split_across_volumes_takes_the_crc32_of_the_volume_it_ends_in(monkeypatch, order):
    """The fragment's Pack-CRC32 is not the file's, and it must not be
    recorded as if it were - in either volume order."""
    outputs = {"/x/Iron.part1.rar": _UNRAR_LT_SPLIT_1, "/x/Iron.part2.rar": _UNRAR_LT_SPLIT_2}

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=outputs[cmd[-1]], stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    entries = list_rar_multivolume_contents([Path(f"/x/Iron.part{n}.rar") for n in order])

    assert entries == [ArchiveEntry("Iron/Mossbank_Ogre_03_50mm_Base.stl", 19959984, 0x3FB34DC0)]


def test_a_volume_that_does_not_end_the_file_gives_no_crc32(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=_UNRAR_LT_SPLIT_1, stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    (entry,) = list_rar_contents(Path("/x/Iron.part1.rar"))

    assert entry.crc32 is None


def test_list_rar_multivolume_contents_none_if_any_volume_fails(monkeypatch):
    def fake_run(cmd, **kwargs):
        if cmd[-1] == "/x/Pack.part1.rar":
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=_UNRAR_LT_VOLUME_1, stderr="")
        return subprocess.CompletedProcess(cmd, returncode=2, stdout="", stderr="corrupt volume")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    entries = list_rar_multivolume_contents([Path("/x/Pack.part1.rar"), Path("/x/Pack.part2.rar")])

    assert entries is None


def test_list_archive_contents_dispatches_by_extension(tmp_path):
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"z" * 10)

    assert list_archive_contents(archive, "zip") is not None
    assert list_archive_contents(archive, "unknown-ext") is None


# --- extract_single_entry (archive-within-an-archive: pulls one named
# entry out without extracting the rest - used both by real nested-
# archive extraction and dry-run recursive exact sizing). ---


def test_extract_single_entry_zip_lands_at_internal_path(tmp_path):
    archive = tmp_path / "outer.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Sub/inner.zip", b"inner-bytes")
        zf.writestr("Sub/other.txt", b"not this one")
    dest = tmp_path / "dest"

    result = extract_single_entry(archive, "zip", "Sub/inner.zip", dest)

    assert result == dest / "Sub/inner.zip"
    assert result.read_bytes() == b"inner-bytes"
    assert not (dest / "Sub/other.txt").exists()


def test_extract_single_entry_zip_missing_entry_returns_none(tmp_path):
    archive = tmp_path / "outer.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("model.stl", b"x")

    assert extract_single_entry(archive, "zip", "does-not-exist.zip", tmp_path / "dest") is None


def test_extract_single_entry_seven_z_lands_at_internal_path(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    inner = src_dir / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("model.stl", b"deep-content")
    archive = tmp_path / "outer.7z"
    subprocess.run(["7z", "a", str(archive), str(inner)], check=True, capture_output=True)
    dest = tmp_path / "dest"

    result = extract_single_entry(archive, "7z", "inner.zip", dest)

    assert result == dest / "inner.zip"
    with zipfile.ZipFile(result) as zf:
        assert zf.read("model.stl") == b"deep-content"


def test_extract_single_entry_rar_lands_at_internal_path(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        # Simulates `unrar x -o+ -y <archive> <entry> <dest>/` actually
        # writing the extracted entry, same as the real tool would.
        dest_arg = Path(cmd[-1])
        entry_arg = cmd[-2]
        out = dest_arg / entry_arg
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"rar-inner-bytes")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)
    dest = tmp_path / "dest"

    result = extract_single_entry(Path("/x/outer.rar"), "rar", "Sub/inner.7z", dest)

    assert result == dest / "Sub/inner.7z"
    assert result.read_bytes() == b"rar-inner-bytes"


def test_extract_single_entry_rar_failure_returns_none(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=2, stdout="", stderr="corrupt")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    assert extract_single_entry(Path("/x/outer.rar"), "rar", "inner.zip", tmp_path / "dest") is None


def test_a_timeout_is_flagged_as_a_timeout_not_just_a_failure(monkeypatch):
    # A timeout and a corrupt archive both reported EXTRACTION_FAILURE,
    # which tells the user to inspect a file that is very likely fine.
    # The two need to be distinguishable at the source, and by a field
    # rather than by sniffing stderr for "timed out" - that phrase is not
    # ours, it is subprocess's, and a tool is free to print it too.
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], output="partial", stderr=None)

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    result = extract_zip(Path("/x.zip"), Path("/dest"))

    assert not result.success
    assert result.timed_out


def test_an_ordinary_failure_is_not_flagged_as_a_timeout(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=2, stdout="", stderr="error in zipfile")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    assert not extract_zip(Path("/x.zip"), Path("/dest")).timed_out


def test_an_os_error_is_not_flagged_as_a_timeout(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise OSError("unrar: not found")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    assert not extract_zip(Path("/x.zip"), Path("/dest")).timed_out


def test_extraction_uses_the_budget_it_is_given_not_the_module_constant(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    for extract in (extract_zip, extract_rar, extract_7z):
        seen.clear()
        extract(Path("/x.arc"), Path("/dest"), timeout_seconds=1234)
        assert seen["timeout"] == 1234, extract.__name__


def test_listing_keeps_the_base_budget_rather_than_a_units_scaled_one(monkeypatch):
    # A 12 GB unit earns a 20-minute extraction budget. A LISTING of the
    # same archive that has not answered in 10 minutes is pathological
    # either way, so the cheap read-only calls stay on the base constant.
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    list_rar_contents(Path("/x.rar"))
    extract_single_entry(Path("/x.rar"), "rar", "inner.zip", Path("/dest"))

    assert seen == [EXTRACTION_TIMEOUT_SECONDS, EXTRACTION_TIMEOUT_SECONDS]


def test_effective_timeout_never_drops_below_the_base():
    # A small unit must not get a SMALLER budget than the flat one it has
    # today - the scaling only ever adds headroom.
    assert effective_timeout_seconds(600, 0) == 600
    assert effective_timeout_seconds(600, 1_000_000) == 600
    assert effective_timeout_seconds(600, None) == 600


def test_effective_timeout_scales_with_the_content_to_be_written():
    # The real ceiling in the library: "Monster Madness Vol 3", 11.55 GB
    # uncompressed, measured at 114.1 s. MIN_EXTRACTION_BYTES_PER_SECOND
    # is deliberately ~10x below the measured rate, so this is a
    # hung-process bound, not a performance prediction.
    assert effective_timeout_seconds(600, 11_550_000_000) == 1155
    assert effective_timeout_seconds(600, 60_000_000_000) == 6000


def test_a_listing_that_only_lost_its_final_volume_is_still_trusted():
    """7-Zip enumerates a whole spanned set even with the last volume
    gone, and exits non-zero saying so. That listing is the only thing
    the partial-extraction path can compare against, so it is accepted -
    but only when a missing volume is ALL that went wrong."""
    from omnichest3d.execution.archive_tools import ExtractResult, _failed_only_for_a_missing_volume

    missing_volume = ExtractResult(
        success=False, warning=False, exit_code=2,
        stdout="ERRORS:\nERROR = Missing volume : Undead Army.zip\nVolumes: 2\n", stderr="",
    )
    assert _failed_only_for_a_missing_volume(missing_volume)


def test_a_listing_that_failed_for_any_other_reason_is_not_trusted():
    """The safety valve behind acting on parsed tool output: if 7-Zip is
    unhappy about anything else as well, we do not know what the archive
    was supposed to contain, and a partial accept is refused."""
    from omnichest3d.execution.archive_tools import ExtractResult, _failed_only_for_a_missing_volume

    for stdout in (
        "ERRORS:\nERROR = Missing volume : Pack.zip\nERROR: Data Error : Pack/model.stl\n",
        "ERROR: Can not open the file as archive\n",
        "",
    ):
        result = ExtractResult(success=False, warning=False, exit_code=2, stdout=stdout, stderr="")
        assert not _failed_only_for_a_missing_volume(result), stdout

    assert not _failed_only_for_a_missing_volume(
        ExtractResult(success=False, warning=False, exit_code=-1, stdout="", stderr="timed out", timed_out=True)
    )


# --- _run never raises -------------------------------


def test_a_tool_that_prints_a_byte_that_is_not_utf8_does_not_raise():
    """unzip or 7z echoing a CP437 or Latin-1 member name raised
    UnicodeDecodeError out of _run - "Never raises" - and ended the whole
    pre-check. The byte is replaced instead."""
    import sys

    from omnichest3d.execution.archive_tools import _run

    result = _run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'caf\\xe9.stl\\n')"], 30)

    assert result.success
    assert result.stdout == "caf�.stl\n"


def test_a_tool_never_gets_the_terminal_as_its_stdin(monkeypatch):
    """7z and unrar ask for an encrypted archive's password when stdin is
    a terminal, and every call from the CLI would then wait out its
    budget."""
    from omnichest3d.execution.archive_tools import _run

    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    _run(["7z", "l", "x.7z"], 30)

    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["errors"] == "replace"
    assert "text" not in seen


def test_a_timeout_hands_back_text_not_bytes(monkeypatch):
    """TimeoutExpired carries bytes whatever the text setting, and the
    partial output goes on into messages and the journal."""
    from omnichest3d.execution.archive_tools import _run

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1, output=b"partial caf\xe9")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    result = _run(["unrar", "x", "big.rar"], 1)

    assert result.timed_out
    assert result.stdout == "partial caf�"


# --- an archive that wants a password ---------


def test_no_tool_call_can_wait_for_a_password(tmp_path):
    """The switches, not the behaviour: every command this module runs
    carries its program's "do not ask" switch. Checked as a property of
    the command lines because the behaviour it prevents can only be seen
    from a terminal, and a test has none.

    `stdin=DEVNULL` was the first half and is not enough: measured from
    a real terminal, 7z gives up once stdin is /dev/null, but `unzip`
    opens /dev/tty itself and waited out its whole budget - six seconds
    of a six-second test, and 600 of a real run."""
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    import omnichest3d.execution.archive_tools as tools

    original = tools.subprocess.run
    tools.subprocess.run = fake_run
    try:
        archive = tmp_path / "pack.rar"
        dest = tmp_path / "out"
        tools.extract_zip(tmp_path / "pack.zip", dest)
        tools.extract_rar(archive, dest)
        tools.extract_7z(tmp_path / "pack.7z", dest)
        tools.list_rar_contents(archive)
        tools.list_7z_contents(tmp_path / "pack.7z")
        tools.extract_single_entry(archive, "rar", "inner.zip", dest)
        tools.extract_single_entry(tmp_path / "pack.7z", "7z", "inner.zip", dest)
    finally:
        tools.subprocess.run = original

    assert len(seen) == 7
    for cmd in seen:
        program = Path(cmd[0]).name
        if program == "unzip":
            assert cmd[1:3] == ["-P", ""], cmd
        elif program == "unrar":
            assert "-p-" in cmd, cmd
        else:
            assert "-p" in cmd, cmd


def test_an_encrypted_7z_says_so_instead_of_asking(tmp_path):
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 2000)
    archive = tmp_path / "secret.7z"
    subprocess.run(
        ["7z", "a", "-mhe=on", "-pswordfish", str(archive), str(payload)], check=True, capture_output=True
    )

    from omnichest3d.execution.archive_tools import needs_password

    assert list_7z_contents(archive) is None
    assert needs_password(archive, "7z") is True


def _a_zip_unzip_refuses_outright(tmp_path):
    """A ZipCrypto-encrypted zip that `unzip -P ""` refuses as a wrong
    password, and the result of that refusal.

    WHY THIS IS NOT ONE `zip -P` CALL. ZipCrypto checks a password against
    ONE byte of the entry's 12-byte encryption header, so a wrong password
    - the empty one every extraction here passes - gets through that check
    about one time in 256. unzip then decrypts with the wrong key and
    reports "invalid compressed data to inflate", leaving a file of
    garbage behind, instead of "incorrect password". `zip` seeds that
    header randomly, so a test built on one archive failed one run in 256:
    found, when it failed the full check.

    That case is the format's, not this code's, and it cannot mislabel a
    real download: the pre-check asks `needs_password`, which reads the
    encryption flag out of the entry headers and runs no tool at all, so
    an encrypted zip is parked before extraction is ever tried. What this
    test pins is that unzip's refusal, WHEN it refuses, is recognised - so
    it builds an archive until unzip does. Eight attempts fail together
    one time in 256**8.
    """
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 2000)
    for attempt in range(8):
        archive = tmp_path / f"secret-{attempt}.zip"
        subprocess.run(
            ["zip", "-q", "-P", "swordfish", "-j", str(archive), str(payload)],
            check=True,
            capture_output=True,
        )
        out = tmp_path / f"out-{attempt}"
        result = extract_zip(archive, out)
        if "invalid compressed data" not in f"{result.stdout}{result.stderr}":
            return archive, out, result
    raise AssertionError("ZipCrypto accepted the empty password eight times running")


def test_an_encrypted_zip_lists_its_names_and_refuses_to_give_them_up(tmp_path):
    """A zip encrypts each entry's CONTENT, not the central directory,
    so the listing succeeds and the extraction is what fails - which is
    why the encryption flag in the entry headers, not a tool, answers
    for this format."""
    from omnichest3d.execution.archive_tools import needs_password

    archive, out, result = _a_zip_unzip_refuses_outright(tmp_path)

    assert [e.relative_path for e in list_zip_contents(archive)] == ["model.stl"]
    assert needs_password(archive, "zip") is True
    assert not result.success
    assert result.password_protected
    assert not (out / "model.stl").exists()


def test_an_ordinary_archive_is_not_password_protected(tmp_path):
    payload = tmp_path / "model.stl"
    payload.write_bytes(b"y" * 2000)
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as zf:
        zf.write(payload, "model.stl")

    from omnichest3d.execution.archive_tools import needs_password

    assert needs_password(plain, "zip") is False
    result = extract_zip(plain, tmp_path / "out")
    assert result.success
    assert not result.password_protected
    assert (tmp_path / "out" / "model.stl").read_bytes() == b"y" * 2000


def test_a_volume_is_missing_reads_both_tools_words():
    from omnichest3d.execution.archive_tools import ExtractResult, a_volume_is_missing

    unrar = ExtractResult(success=False, warning=False, exit_code=6, stdout="Total errors: 2\n",
                          stderr="\nCannot find volume X.part4.rar\nPack/model_0.stl     - checksum error")
    seven_z = ExtractResult(success=False, warning=False, exit_code=2,
                            stdout="ERROR = Missing volume : Z.z03\nSub items Errors: 3\n", stderr="")
    damage = ExtractResult(success=False, warning=False, exit_code=3, stdout="",
                           stderr="Pack/model_0.stl : packed data checksum error in volume X.part2.rar")
    assert a_volume_is_missing(unrar)
    assert a_volume_is_missing(seven_z)
    assert not a_volume_is_missing(damage)


def test_a_watched_tool_is_killed_on_the_stop():
    """With a cancel event, `_run` looks at it every half second and kills
    the tool, the result saying so."""
    import threading

    from omnichest3d.execution.archive_tools import _run

    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()

    result = _run(["sleep", "30"], 60, cancel)

    assert result.stopped and not result.success and not result.timed_out
    assert result.stderr == "stopped on request"
