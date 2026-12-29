"""Linux's notices of changes to a folder, inotify(7), through the C
library.

Through ctypes, so the tool depends on nothing more. What is here is only
what Linux offers: a watch on one folder, and the notices of what was
made, written, moved or deleted directly in it. What they mean for a
library is execution/library_watch.py's.

**One instance for the whole tool.** Linux allows each user few instances
(128) and shares the watches among them, and on Unraid many containers run
as the same user. A process of the tool's own can place watches on that
instance too: `Inotify` can be sent to one as it starts.
"""

from __future__ import annotations

import ctypes
import os
import struct
from multiprocessing import reduction
from pathlib import Path
from typing import NamedTuple

MODIFY = 0x2
CLOSE_WRITE = 0x8
MOVED_FROM = 0x40
MOVED_TO = 0x80
CREATE = 0x100
DELETE = 0x200
DELETE_SELF = 0x400
MOVE_SELF = 0x800
#: Told, never asked for.
UNMOUNT = 0x2000
OVERFLOW = 0x4000
IGNORED = 0x8000
ISDIR = 0x40000000

_ONLYDIR = 0x1000000
_DONT_FOLLOW = 0x2000000
_EXCL_UNLINK = 0x4000000

#: What a folder of a library is watched for. Not its reads, which were
#: most of the notices in the test, nor ATTRIB: Unraid's New Permissions
#: touches every file of a share and changes none.
CHANGES = MODIFY | CLOSE_WRITE | MOVED_FROM | MOVED_TO | CREATE | DELETE
#: A library's own folder is watched for its own going too.
ITSELF = DELETE_SELF | MOVE_SELF

_HEAD = struct.Struct("iIII")
_AT_ONCE = 1 << 20

_WATCHES_ALLOWED = Path("/proc/sys/fs/inotify/max_user_watches")

_libc = ctypes.CDLL(None, use_errno=True)


class Notice(NamedTuple):
    """One notice. `name` is as Python reads a file's name, a byte that is
    not UTF-8 as a lone surrogate, and empty when it is of the watched
    folder itself. `cookie` pairs the two ends of a move."""

    wd: int
    mask: int
    cookie: int
    name: str


def _failed(what: str) -> OSError:
    number = ctypes.get_errno()
    return OSError(number, os.strerror(number), what)


class Inotify:
    """One inotify instance. Any thread may place a watch; one reads."""

    def __init__(self, fd: int | None = None) -> None:
        if fd is None:
            fd = _libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
            if fd < 0:
                raise _failed("inotify")
        self._fd = fd

    def __reduce__(self):
        """Sent to a process being started: the same instance there, whose
        watches are told of here."""
        return _sent, (reduction.DupFd(self._fd),)

    def fileno(self) -> int:
        return self._fd

    def add(self, folder: str, *, itself: bool = False) -> int:
        """Watch `folder`, never through a link, and give the watch's
        number: the one it has when it is watched already. OSError when it
        cannot be: ENOSPC when the server allows no more."""
        mask = CHANGES | (ITSELF if itself else 0) | _ONLYDIR | _DONT_FOLLOW | _EXCL_UNLINK
        wd = _libc.inotify_add_watch(self._fd, os.fsencode(folder), ctypes.c_uint32(mask))
        if wd < 0:
            raise _failed(folder)
        return wd

    def remove(self, wd: int) -> None:
        """Give a watch back. One that went with its folder is gone already."""
        _libc.inotify_rm_watch(self._fd, wd)

    def read(self) -> list[Notice]:
        """The notices waiting, none when there are none."""
        try:
            data = os.read(self._fd, _AT_ONCE)
        except BlockingIOError:
            return []
        notices, at = [], 0
        while at < len(data):
            wd, mask, cookie, length = _HEAD.unpack_from(data, at)
            at += _HEAD.size
            notices.append(Notice(wd, mask, cookie, os.fsdecode(data[at : at + length].rstrip(b"\0"))))
            at += length
        return notices

    def close(self) -> None:
        fd, self._fd = self._fd, -1
        if fd >= 0:
            os.close(fd)


def _sent(duplicate) -> Inotify:
    return Inotify(duplicate.detach())


def watches_allowed() -> int | None:
    """How many watched folders the server allows each user, or None when
    it does not say."""
    try:
        return int(_WATCHES_ALLOWED.read_text())
    except (OSError, ValueError):
        return None
