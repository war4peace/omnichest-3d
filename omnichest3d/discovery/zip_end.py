"""What a zip's end-of-central-directory record says about the zip.

Two questions read it. Is a `.zip` beside `.z01` the last volume of a
spanned set, or a whole zip of its own? Its record numbers the disk it
is on, and a spanned set's `.zip` is disk N, its `.zNN` volumes disks 0
to N - 1 (discovery/volume_sets.py). And does a spanned set's `.zip`
find every member where it says (planning/completeness.py)? The record
says where the central directory starts.

Past 65,535 entries or 4 GB the record's fields are all ones, and a
zip64 record, found through its locator just before the record, holds
the real numbers.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

_EOCD_SIGNATURE = b"PK\x05\x06"
_EOCD64_SIGNATURE = b"PK\x06\x06"
_EOCD64_LOCATOR_SIGNATURE = b"PK\x06\x07"
# The record is 22 bytes, followed by a comment of up to 65,535.
_EOCD_TAIL_BYTES = 65536 + 22


@dataclass(frozen=True)
class ZipEnd:
    """The record's numbers, the zip64 record's where those overflow."""

    #: The disk this record is on: 0 for a zip of one file, N for the
    #: `.zip` of a spanned set of N `.zNN` volumes before it.
    this_disk: int
    #: The disk the central directory starts on, and where on it.
    directory_disk: int
    directory_offset: int
    directory_size: int
    entries: int


def read_zip_end(path: Path) -> ZipEnd | None:
    """None means no answer: unreadable, no record in the last 64 KB, or
    a zip64 locator that leads nowhere. Never raises."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - _EOCD_TAIL_BYTES))
            tail = handle.read()
            at = tail.rfind(_EOCD_SIGNATURE)
            if at < 0 or at + 22 > len(tail):
                return None
            this_disk, cd_disk, _here, total, cd_size, cd_offset = struct.unpack_from("<HHHHII", tail, at + 4)
            if 0xFFFF in (this_disk, cd_disk, total) or 0xFFFFFFFF in (cd_size, cd_offset):
                locator = tail.rfind(_EOCD64_LOCATOR_SIGNATURE, 0, at)
                if locator < 0:
                    return None
                record_disk, record_offset, disks = struct.unpack_from("<IQI", tail, locator + 4)
                if this_disk == 0xFFFF:
                    this_disk = disks - 1
                if record_disk != this_disk:
                    return None
                handle.seek(record_offset)
                record = handle.read(56)
                if not record.startswith(_EOCD64_SIGNATURE):
                    return None
                this_disk, cd_disk, _here, total, cd_size, cd_offset = struct.unpack_from("<IIQQQQ", record, 16)
    except (OSError, struct.error):
        return None
    return ZipEnd(
        this_disk=this_disk,
        directory_disk=cd_disk,
        directory_offset=cd_offset,
        directory_size=cd_size,
        entries=total,
    )
