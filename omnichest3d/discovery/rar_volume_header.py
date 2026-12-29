"""Does this `.rar` file say, in its own header, that it is one volume
of a multi-volume set?

Filenames are the only thing `discovery/multipart.py` gets to look at,
and a vendor who writes `Pack_part1.rar` instead of `Pack.part1.rar`
walks straight past every convention there. That is not a hypothetical:
`Copper_Lantern's_Lodge_26_02_Tales_from_Marble_Island_+_stats_part1.rar`
(exactly 3.000 GiB) and its `_part2.rar` sat in `stl_dl` as two
"separate archives", and extracting either alone would have produced a
pack missing most of its content, with both sources then deleted.

RAR states the answer outright, in the first few dozen bytes:

- **RAR5** (`Rar!\x1a\x07\x01\x00`) puts an archive-flags field in its
  main header. Bit 0 says "this is a volume"; bit 1 says a volume-number
  field follows, and that field is *absent on the first volume* — so its
  presence and value give a complete, 1-based ordering with no filename
  involved at all.
- **RAR5 file blocks** additionally carry a "continues from the previous
  volume" flag. The first file block of a continuation volume has it
  set, and no standalone archive ever does. This is the single strongest
  signal available: it is a statement about *data*, not about names.
- **RAR4** (`Rar!\x1a\x07\x00`) has the volume bit but **no volume
  number anywhere** — a RAR4 set's ordering lives entirely in its
  filenames. `MHD_FIRSTVOLUME` distinguishes first-or-not, and only for
  sets written by RAR 3.0 and later, so it is not enough to number by.
  Reported honestly as `volume_number=None` rather than guessed at.

Reading only, one `read()` per file, no seeking and no subprocess: the
cost against the NFS array is a single round trip per candidate. That is
what makes it affordable to ask this of *every* leftover `.rar` at scan
time rather than only of suspicious ones.

**The other end of the file says whether a volume is the last one**
(`probe_rar_end`). Every RAR5 volume closes with an end-of-archive header
(type 5) whose end-flags bit 0 means "another volume follows"; `rar -v`
pads the volume to its size with zeros after it. RAR4's ENDARC block
(type 0x7b) carries the same bit, `EARC_NEXT_VOLUME`, when the archiver
wrote one — RAR4 leaves the block optional, so there the answer can be
"no answer". A set whose last volume has not arrived is listable and
extractable from its first, and nothing in `unrar lt` says a volume is
missing until `unrar x` cannot find it; the end header of the last volume
*present* is the one place the fact is written down before anything is
extracted. Read from the last 64 KB, parsed rather than `rstrip`ped,
because the last volume's end-flags byte is itself `00`. The header is
mandatory in RAR5, so the pre-check asks it of every volume present: a
RAR5 volume giving no answer was cut before its end.

**Never raises.** A truncated volume is the normal state of a file
half-way through arriving here (planning/completeness.py), and a probe
that blew up on one would take down the whole pre-check. Anything
unparseable — short read, encrypted headers, not a RAR at all — comes
back as `None`, meaning "no answer", which callers must not read as
"not a volume".
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import file_head

_RAR5_SIGNATURE = b"Rar!\x1a\x07\x01\x00"
_RAR4_SIGNATURE = b"Rar!\x1a\x07\x00"

# The main archive header lives within the first few dozen bytes. The
# window is this wide only so the first FILE header is still reached
# when a comment or an encryption-parameters record is wedged in front
# of it, with room for a long UTF-8 path name.
_PROBE_BYTES = 8192

# How many blocks to step over looking for that first file header before
# giving up. Bounded so a malformed archive cannot spin here.
_MAX_BLOCKS_SCANNED = 8

_RAR5_MAIN_HEADER = 1
_RAR5_FILE_HEADER = 2
_RAR5_END_HEADER = 5

# RAR5 general header flags
_H_EXTRA_AREA = 0x0001
_H_DATA_AREA = 0x0002
_H_SPLIT_BEFORE = 0x0008  # this block's data continues FROM the previous volume

# RAR5 archive flags (main header)
_A_VOLUME = 0x0001
_A_VOLUME_NUMBER = 0x0002

# RAR4 main header flags
_MHD_VOLUME = 0x0001

# RAR5 end-of-archive flags: bit 0 set means "this archive is a volume
# and another volume follows it".
_END_NOT_LAST_VOLUME = 0x0001

# RAR4's end-of-archive block: HEAD_CRC u16, HEAD_TYPE 0x7b, HEAD_FLAGS
# u16, HEAD_SIZE u16, then up to 13 optional bytes the flags announce.
_RAR4_ENDARC = 0x7B
_EARC_NEXT_VOLUME = 0x0001
_RAR4_ENDARC_LEAST = 7
_RAR4_ENDARC_MOST = 7 + 4 + 2 + 7

# How much of the file's end is read for the end header. The header is a
# dozen bytes; the rest is room for the zero padding `rar -v` writes after
# it (218 bytes on a real volume off the share, measured).
_END_PROBE_BYTES = 65536

# RAR5 header CRC32 is a fixed-width field, unlike everything after it.
_CRC32_BYTES = 4


@dataclass(frozen=True)
class RarVolumeInfo:
    """What the archive itself says. Every field is read, never inferred."""

    generation: int  # 4 or 5
    is_volume: bool
    # 1-based, counting the first volume as 1. None when the format does
    # not record one (RAR4), which is a different thing from 1.
    volume_number: int | None
    # None when it could not be determined: RAR4, or no file block inside
    # the probe window. Again not the same as False.
    continues_previous: bool | None


def _vint(buf: bytes, i: int) -> tuple[int, int]:
    """RAR5's variable-length integer: 7 bits per byte, low byte first,
    high bit set means another byte follows. `buf[i]` raises IndexError
    past the end of a short read, which is how truncation surfaces."""
    value = shift = 0
    while True:
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            raise ValueError("overlong vint")


def _first_file_block_continues(buf: bytes, offset: int) -> bool | None:
    """Walk forward from the end of the main header to the first file
    block and report its "continues from previous volume" flag.

    Stepping rather than assuming the file header comes first: an
    archive comment is a service block (type 3) and sits in exactly that
    position when there is one.
    """
    try:
        for _ in range(_MAX_BLOCKS_SCANNED):
            i = offset + _CRC32_BYTES
            size, i = _vint(buf, i)
            body_end = i + size
            header_type, i = _vint(buf, i)
            flags, i = _vint(buf, i)
            if header_type == _RAR5_FILE_HEADER:
                return bool(flags & _H_SPLIT_BEFORE)
            if header_type == _RAR5_END_HEADER:
                return None  # an archive with no file blocks at all
            if flags & _H_EXTRA_AREA:
                _, i = _vint(buf, i)
            data_size = 0
            if flags & _H_DATA_AREA:
                data_size, i = _vint(buf, i)
            offset = body_end + data_size
    except (IndexError, ValueError):
        return None
    return None


def _probe_rar5(buf: bytes) -> RarVolumeInfo | None:
    i = len(_RAR5_SIGNATURE) + _CRC32_BYTES
    size, i = _vint(buf, i)
    main_header_end = i + size
    header_type, i = _vint(buf, i)
    if header_type != _RAR5_MAIN_HEADER:
        # An archive with encrypted headers leads with its crypt block,
        # and the answer is genuinely unavailable without the password.
        # Decline rather than report a confident "not a volume".
        return None
    flags, i = _vint(buf, i)
    if flags & _H_EXTRA_AREA:
        _, i = _vint(buf, i)
    if flags & _H_DATA_AREA:
        _, i = _vint(buf, i)
    archive_flags, i = _vint(buf, i)

    is_volume = bool(archive_flags & _A_VOLUME)
    if archive_flags & _A_VOLUME_NUMBER:
        stored, i = _vint(buf, i)
        volume_number = stored + 1  # the field counts from 0 and is omitted on volume 1
    else:
        volume_number = 1 if is_volume else None

    return RarVolumeInfo(
        generation=5,
        is_volume=is_volume,
        volume_number=volume_number,
        continues_previous=_first_file_block_continues(buf, main_header_end),
    )


def _probe_rar4(buf: bytes) -> RarVolumeInfo | None:
    # signature(7) + HEAD_CRC(2) + HEAD_TYPE(1), then HEAD_FLAGS, 2 bytes
    # little-endian. All fixed-width - RAR4 predates the vint encoding.
    if len(buf) < 12:
        return None
    flags = int.from_bytes(buf[10:12], "little")
    return RarVolumeInfo(
        generation=4,
        is_volume=bool(flags & _MHD_VOLUME),
        volume_number=None,
        continues_previous=None,
    )


def is_rar(path: Path) -> bool:
    """Whether this file's own first bytes are a RAR signature.

    Asked of the FIRST PART of a numbered `.001`/`.002` split, where the
    filename says nothing about what is inside it: 7-Zip's own
    multi-volume format and a raw byte split of somebody else's archive
    are the same shape on disk, and only the payload differs. See
    execution/dispatch.py - this decides which binary is asked to
    extract the set, and getting it wrong cost a real 2.3 GB pack.

    False for anything unreadable, which is the safe answer here: it
    routes to the existing 7z path rather than to a reassembly.
    """
    try:
        head = file_head.read_head(path, len(_RAR5_SIGNATURE))
    except OSError:
        return False
    return head.startswith(_RAR4_SIGNATURE) or head.startswith(_RAR5_SIGNATURE)


def probe_rar_volume(path: Path) -> RarVolumeInfo | None:
    """None means "no answer" - unreadable, truncated, encrypted headers,
    or not a RAR file. Callers must not read that as "not a volume"."""
    try:
        buf = file_head.read_head(path, _PROBE_BYTES)
    except OSError:
        return None
    try:
        if buf.startswith(_RAR5_SIGNATURE):
            return _probe_rar5(buf)
        if buf.startswith(_RAR4_SIGNATURE):
            return _probe_rar4(buf)
    except (IndexError, ValueError):
        return None
    return None


@dataclass(frozen=True)
class RarEnd:
    """What the volume's own end-of-archive header says."""

    generation: int  # 4 or 5
    is_last_volume: bool


def _rar5_end_header_at(buf: bytes, start: int, header_end: int) -> RarEnd | None:
    """The RAR5 end header if one occupies exactly `buf[start:header_end]`.

    Its CRC32 covers the bytes from the size field to the header's end,
    so a match is a reading and not a coincidence of a few bytes.
    """
    if start < 0:
        return None
    crc = int.from_bytes(buf[start : start + _CRC32_BYTES], "little")
    i = start + _CRC32_BYTES
    size, i = _vint(buf, i)
    if i + size != header_end or zlib.crc32(buf[start + _CRC32_BYTES : header_end]) != crc:
        return None
    header_type, i = _vint(buf, i)
    if header_type != _RAR5_END_HEADER:
        return None
    flags, i = _vint(buf, i)
    if flags & _H_EXTRA_AREA:
        _, i = _vint(buf, i)
    if flags & _H_DATA_AREA:
        _, i = _vint(buf, i)
    end_flags, _ = _vint(buf, i)
    return RarEnd(generation=5, is_last_volume=not end_flags & _END_NOT_LAST_VOLUME)


def _rar5_end(tail: bytes) -> RarEnd | None:
    # The end header is the last block in the file, followed only by the
    # zero padding `rar -v` fills the volume with. Its end-flags byte is
    # `00` on the last volume, so the header may end one byte past the
    # last non-zero byte; both ends are tried, and every start that could
    # hold a header of that length.
    end = len(tail)
    while end > 0 and tail[end - 1] == 0:
        end -= 1
    for header_end in (end, end + 1):
        if header_end > len(tail):
            continue
        for start in range(header_end - 8, header_end - 33, -1):
            found = _rar5_end_header_at(tail, start, header_end)
            if found is not None:
                return found
    return None


def _rar4_end(tail: bytes) -> RarEnd | None:
    # ENDARC's optional fields (archive CRC, volume number, reserved
    # space) may themselves end in zero bytes, so the block may end up to
    # 13 bytes past the last non-zero one. HEAD_CRC is the low 16 bits of
    # the CRC32 over the block from HEAD_TYPE on, which settles it.
    end = len(tail)
    while end > 0 and tail[end - 1] == 0:
        end -= 1
    for header_end in range(end, min(len(tail), end + _RAR4_ENDARC_MOST - _RAR4_ENDARC_LEAST) + 1):
        for size in range(_RAR4_ENDARC_LEAST, _RAR4_ENDARC_MOST + 1):
            start = header_end - size
            if start < 0 or tail[start + 2] != _RAR4_ENDARC:
                continue
            if int.from_bytes(tail[start + 5 : start + 7], "little") != size:
                continue
            if zlib.crc32(tail[start + 2 : header_end]) & 0xFFFF != int.from_bytes(tail[start : start + 2], "little"):
                continue
            flags = int.from_bytes(tail[start + 3 : start + 5], "little")
            return RarEnd(generation=4, is_last_volume=not flags & _EARC_NEXT_VOLUME)
    return None


def probe_rar_end(path: Path) -> RarEnd | None:
    """Whether this volume's own end-of-archive header says it is the
    last one of its set.

    None means "no answer": unreadable, not a RAR, truncated before its
    end header, or a RAR4 archive written without one. Callers must not
    read that as "the last volume" or as "not the last volume" - it is
    the state of a file half-way through arriving (planning/completeness.py),
    and the probe never raises on one.
    """
    try:
        head, tail = file_head.read_ends(path, len(_RAR5_SIGNATURE), _END_PROBE_BYTES)
    except OSError:
        return None
    try:
        if head.startswith(_RAR5_SIGNATURE):
            return _rar5_end(tail)
        if head.startswith(_RAR4_SIGNATURE):
            return _rar4_end(tail)
    except (IndexError, ValueError):
        return None
    return None
