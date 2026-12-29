"""Files a Mac leaves behind, as they really begin. The sweep opens each
before it removes it, so a fixture's bytes are what a real one's are:
one library's 21,636 all began this way.
"""

from __future__ import annotations

import plistlib

#: An AppleDouble fork's header: magic, version 2, and the filler a Mac
#: writes.
APPLEDOUBLE_HEADER = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        "
#: Finder's `.DS_Store`: a version word, then its buddy allocator's magic.
FINDER_STATE_HEADER = b"\x00\x00\x00\x01Bud1"


def fork(size: int = 4096) -> bytes:
    """An AppleDouble fork of `size` bytes (at least its magic's four)."""
    assert size >= 4
    return (APPLEDOUBLE_HEADER + b"\x00" * size)[:size]


def finder_state(size: int = 6148) -> bytes:
    """A `.DS_Store` of `size` bytes (at least its magic's eight)."""
    assert size >= 8
    return (FINDER_STATE_HEADER + b"\x00" * size)[:size]


def placeholder(stands_for: str, size: int = 20_493_484) -> bytes:
    """The property list iCloud Drive leaves as `.<name>.icloud` for a
    file it has not downloaded - this one measured in one library."""
    return plistlib.dumps(
        {
            "NSURLNameKey": stands_for,
            "NSURLFileSizeKey": size,
            "NSURLFileResourceTypeKey": "NSURLFileResourceTypeRegular",
        },
        fmt=plistlib.FMT_BINARY,
    )
