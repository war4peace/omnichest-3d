"""The RAR header probe (discovery/rar_volume_header.py).

Fixtures are built byte by byte rather than by shelling out to `rar`,
which is not installed here and is not free software - and because the
point of these tests is the parse, so the bytes should be visible in the
test that asserts on them.
"""

import zlib
from pathlib import Path

import pytest

from omnichest3d.discovery.rar_volume_header import is_rar, probe_rar_end, probe_rar_volume

FIXTURES = Path(__file__).parent / "rar_volume_fixtures"

RAR5_SIGNATURE = b"Rar!\x1a\x07\x01\x00"
RAR4_SIGNATURE = b"Rar!\x1a\x07\x00"

MAIN, FILE, SERVICE, END = 1, 2, 3, 5
SPLIT_BEFORE = 0x08
DATA_AREA = 0x02


def _vint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if not n:
            return bytes(out + bytes([byte]))
        out.append(byte | 0x80)


def _block(header_type: int, flags: int, rest: bytes = b"", data: bytes = b"") -> bytes:
    """CRC32 (never checked by the probe) + size + body + data area."""
    body = _vint(header_type) + _vint(flags) + rest
    return b"\xde\xad\xbe\xef" + _vint(len(body)) + body + data


def _rar5(archive_flags: int, volume_number: int | None = None, blocks: bytes = b"") -> bytes:
    rest = _vint(archive_flags)
    if volume_number is not None:
        rest += _vint(volume_number)
    return RAR5_SIGNATURE + _block(MAIN, 0, rest) + blocks


def _rar4(main_flags: int) -> bytes:
    return RAR4_SIGNATURE + b"\xde\xad" + b"\x73" + main_flags.to_bytes(2, "little") + b"\x0d\x00"


def _write(tmp_path, name, payload):
    path = tmp_path / name
    path.write_bytes(payload)
    return path


def test_plain_rar5_archive_is_not_a_volume(tmp_path):
    info = probe_rar_volume(_write(tmp_path, "a.rar", _rar5(archive_flags=0)))
    assert info.generation == 5
    assert info.is_volume is False
    assert info.volume_number is None


def test_first_volume_carries_no_number_field_and_is_reported_as_1(tmp_path):
    # The volume-number field is ABSENT on volume 1 - that absence is the
    # statement, and reporting it as None would lose it.
    info = probe_rar_volume(_write(tmp_path, "a.rar", _rar5(archive_flags=0x01)))
    assert info.is_volume is True
    assert info.volume_number == 1


def test_stored_volume_number_counts_from_zero(tmp_path):
    # Volume 3 stores 2. Off by one here would misalign every set of
    # three or more against its own filenames.
    info = probe_rar_volume(_write(tmp_path, "a.rar", _rar5(archive_flags=0x03, volume_number=2)))
    assert info.volume_number == 3


def test_continuation_flag_of_the_first_file_block_is_read(tmp_path):
    payload = _rar5(archive_flags=0x03, volume_number=1, blocks=_block(FILE, SPLIT_BEFORE))
    assert probe_rar_volume(_write(tmp_path, "a.rar", payload)).continues_previous is True


def test_a_first_volumes_first_file_does_not_continue(tmp_path):
    payload = _rar5(archive_flags=0x01, blocks=_block(FILE, 0))
    assert probe_rar_volume(_write(tmp_path, "a.rar", payload)).continues_previous is False


def test_a_service_block_before_the_first_file_is_stepped_over(tmp_path):
    # An archive comment sits in exactly this position. Assuming the file
    # header comes first would read the comment's flags as a file's.
    comment = _block(SERVICE, DATA_AREA, rest=_vint(11), data=b"hello world")
    payload = _rar5(archive_flags=0x03, volume_number=1, blocks=comment + _block(FILE, SPLIT_BEFORE))
    assert probe_rar_volume(_write(tmp_path, "a.rar", payload)).continues_previous is True


def test_an_archive_with_no_file_blocks_answers_none_not_false(tmp_path):
    payload = _rar5(archive_flags=0x01, blocks=_block(END, 0, rest=_vint(0)))
    assert probe_rar_volume(_write(tmp_path, "a.rar", payload)).continues_previous is None


def test_rar4_volume_is_recognised_but_reports_no_number(tmp_path):
    # RAR4 records no volume number anywhere. Inventing one from
    # MHD_FIRSTVOLUME would be a guess presented as a reading.
    info = probe_rar_volume(_write(tmp_path, "a.rar", _rar4(main_flags=0x0001 | 0x0100)))
    assert info.generation == 4
    assert info.is_volume is True
    assert info.volume_number is None
    assert info.continues_previous is None


def test_rar4_non_volume(tmp_path):
    assert probe_rar_volume(_write(tmp_path, "a.rar", _rar4(main_flags=0x0000))).is_volume is False


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"PK\x03\x04not a rar at all", id="a zip"),
        pytest.param(RAR5_SIGNATURE, id="signature only"),
        pytest.param(RAR5_SIGNATURE + b"\xde\xad\xbe\xef\x10\x01", id="header truncated mid-field"),
        pytest.param(RAR5_SIGNATURE + b"\xff" * 40, id="garbage where the header should be"),
        pytest.param(RAR4_SIGNATURE + b"\xde\xad", id="rar4 truncated before its flags"),
    ],
)
def test_unreadable_input_answers_none_and_never_raises(tmp_path, payload):
    # A volume half-way through arriving IS a truncated file here
    # (planning/completeness.py), so this is the normal case, not the
    # exotic one - and a probe that raised would take down the whole
    # pre-check rather than one unit.
    assert probe_rar_volume(_write(tmp_path, "a.rar", payload)) is None


def test_encrypted_headers_decline_rather_than_claim_not_a_volume(tmp_path):
    # An archive with encrypted headers leads with its crypt block (type
    # 4), and the answer is genuinely unavailable. "None" must not be
    # read by callers as "not a volume".
    payload = RAR5_SIGNATURE + _block(4, 0, rest=_vint(0))
    assert probe_rar_volume(_write(tmp_path, "a.rar", payload)) is None


def test_a_missing_file_answers_none(tmp_path):
    assert probe_rar_volume(tmp_path / "nothing here.rar") is None


def test_is_rar_reads_the_signature_of_both_generations(tmp_path):
    # Asked of the first part of a `.001` split, where the filename says
    # nothing: 7-Zip's own multi-volume format is the same raw split
    # (execution/dispatch.py's is_reassembled_rar_split).
    assert is_rar(_write(tmp_path, "a.rar", _rar5(archive_flags=0))) is True
    assert is_rar(_write(tmp_path, "b.rar", _rar4(main_flags=0))) is True
    assert is_rar(_write(tmp_path, "c.7z", b"7z\xbc\xaf\x27\x1c" + b"\x00" * 40)) is False
    assert is_rar(_write(tmp_path, "d.zip", b"PK\x03\x04" + b"\x00" * 40)) is False


def test_is_rar_is_false_for_what_it_cannot_read(tmp_path):
    # False, not an exception, and false is the safe answer: it routes a
    # set to the existing 7z path rather than to a reassembly.
    assert is_rar(tmp_path / "missing.rar") is False
    assert is_rar(_write(tmp_path, "empty.rar", b"")) is False
    assert is_rar(_write(tmp_path, "short.rar", b"Rar")) is False


# --- the end of the file: is this the last volume?


def _end_block(end_flags: int, padding: int = 0) -> bytes:
    """A RAR5 end-of-archive header with a REAL CRC32 - the end probe
    checks it, unlike the head probe - and the zero padding `rar -v`
    writes after it."""
    body = _vint(END) + _vint(0x04) + _vint(end_flags)
    sized = _vint(len(body)) + body
    return zlib.crc32(sized).to_bytes(4, "little") + sized + b"\x00" * padding


def _rar4_endarc(flags: int, padding: int = 0) -> bytes:
    """RAR4's ENDARC block: HEAD_CRC is the low 16 bits of the CRC32 over
    the block from HEAD_TYPE on. Built from the format specification -
    `rar` 7.20 cannot write a RAR4 archive, so there is no real one to
    read - and that is the half of the probe this test proves."""
    rest = b"\x7b" + flags.to_bytes(2, "little") + (7).to_bytes(2, "little")
    return (zlib.crc32(rest) & 0xFFFF).to_bytes(2, "little") + rest + b"\x00" * padding


def test_a_middle_volume_says_another_follows(tmp_path):
    payload = _rar5(0x0001 | 0x0002, volume_number=1) + _end_block(0x0001, padding=218)
    end = probe_rar_end(_write(tmp_path, "a.part2.rar", payload))
    assert end.generation == 5
    assert end.is_last_volume is False


def test_the_last_volume_says_so_although_its_flags_byte_is_zero(tmp_path):
    # The end-flags byte of the last volume is itself 00, which is what a
    # probe that merely stripped zeros would eat.
    payload = _rar5(0x0001 | 0x0002, volume_number=2) + _end_block(0x0000, padding=1)
    assert probe_rar_end(_write(tmp_path, "a.part3.rar", payload)).is_last_volume is True


def test_an_end_header_whose_crc_does_not_match_is_not_read(tmp_path):
    block = bytearray(_end_block(0x0001))
    block[0] ^= 0xFF
    assert probe_rar_end(_write(tmp_path, "a.rar", _rar5(0x0001) + bytes(block))) is None


def test_the_real_sets_end_where_rar_says_they_do():
    """The committed sets were written by `rar` itself (make_fixtures.sh)."""
    assert probe_rar_end(FIXTURES / "tithe.part1.rar").is_last_volume is False
    assert probe_rar_end(FIXTURES / "tithe.part2.rar").is_last_volume is False
    assert probe_rar_end(FIXTURES / "tithe.part3.rar").is_last_volume is True
    assert probe_rar_end(FIXTURES / "other.part1.rar").is_last_volume is False
    assert probe_rar_end(FIXTURES / "other.part3.rar").is_last_volume is True
    assert probe_rar_end(FIXTURES / "whole.rar").is_last_volume is True


def test_a_volume_cut_before_its_end_header_has_no_answer(tmp_path):
    whole = (FIXTURES / "tithe.part1.rar").read_bytes()
    assert probe_rar_end(_write(tmp_path, "a.part1.rar", whole[: len(whole) // 2])) is None


def test_rar4_endarc_next_volume_bit_is_read(tmp_path):
    middle = _rar4(main_flags=0x0001) + b"\x00" * 40 + _rar4_endarc(0x0001, padding=9)
    end = probe_rar_end(_write(tmp_path, "a.part1.rar", middle))
    assert end.generation == 4
    assert end.is_last_volume is False
    last = _rar4(main_flags=0x0001) + b"\x00" * 40 + _rar4_endarc(0x0000)
    assert probe_rar_end(_write(tmp_path, "a.part2.rar", last)).is_last_volume is True


def test_a_rar4_archive_written_without_an_end_block_has_no_answer(tmp_path):
    # RAR4 leaves ENDARC optional; "no answer" is the honest reading, and
    # the caller keeps the listing's word.
    assert probe_rar_end(_write(tmp_path, "a.rar", _rar4(main_flags=0x0001) + b"\x11" * 40)) is None


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"PK\x03\x04not a rar at all", id="a zip"),
        pytest.param(RAR5_SIGNATURE, id="signature only"),
        pytest.param(RAR5_SIGNATURE + b"\xff" * 40, id="garbage where the end should be"),
        pytest.param(RAR4_SIGNATURE + b"\x7b" * 20, id="rar4 type bytes with no header around them"),
    ],
)
def test_the_end_probe_answers_none_and_never_raises(tmp_path, payload):
    assert probe_rar_end(_write(tmp_path, "a.rar", payload)) is None


def test_the_end_probe_of_a_missing_file_is_none(tmp_path):
    assert probe_rar_end(tmp_path / "gone.rar") is None
