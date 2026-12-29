"""A file's first bytes, or a few bytes from inside it, read without
Python's buffer.

A buffered open sizes its reads by the block size the file system
reports, and an NFS share reports its `rsize`: 1 MB on an Unraid share.
So `open(path, "rb").read(4096)` asked the share for a megabyte, and the
kernel's readahead behind it for more. Measured on 200 STLs over 2 MB
each: 1.7 MB from the server for every 4 KB head, at 10 files a second,
against 19 KB and 23 files a second read unbuffered. The Extensions
step's look reads one head of every file in a library, the Junk look and
the Archives step one of each file they ask about.

A leaf: it imports nothing of the tool's, so the readers that name a
file by its bytes (content_kinds, rendering.file_kind) can all use it.
"""

from __future__ import annotations

import os
from pathlib import Path


def read_head(path: Path | str, size: int) -> bytes:
    """Up to `size` bytes from the start of the file: fewer only at its
    end. Raises OSError as open() does."""
    return read_at(path, 0, size)


def read_at(path: Path | str, offset: int, size: int) -> bytes:
    """Up to `size` bytes from `offset`: fewer only at the file's end."""
    with open(path, "rb", buffering=0) as fh:
        if offset:
            fh.seek(offset, os.SEEK_SET)
        return _read(fh, size)


def read_ends(path: Path | str, head_size: int, tail_size: int) -> tuple[bytes, bytes]:
    """The first `head_size` bytes and the last `tail_size`, by one open:
    a RAR volume's signature and its end-of-archive header."""
    with open(path, "rb", buffering=0) as fh:
        head = _read(fh, head_size)
        end = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, end - tail_size), os.SEEK_SET)
        return head, _read(fh, tail_size)


def _read(fh, size: int) -> bytes:
    """A read on an unbuffered file may return less than it was asked
    for, so it is asked again until the bytes are there or the file
    ends."""
    chunks: list[bytes] = []
    left = size
    while left > 0:
        chunk = fh.read(left)
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)
