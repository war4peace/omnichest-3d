"""Every file copy this tool performs goes through here, and none of them
use `copy_file_range()`.

The requirement this exists to satisfy: *every copy or move must be
deterministic and final - a slower copy is preferable to being unable to
remove a theoretically empty folder afterwards.*

`shutil.copyfile` - and therefore `copy2`, `copytree` and `move` - issues
`copy_file_range()` on Linux. All four content shares are NFSv4.2 exports
of Unraid user shares, and over NFSv4.2 that syscall becomes the
protocol's server-side COPY operation: measured at 39 MB in 0.03 s, which
is not a network transfer at all. The server still holds the file open
when the client's `unlink` arrives, so libfuse renames it to
`.fuse_hiddenXXXX` instead of removing it, and the parent directory then
refuses `rmdir` with "Directory not empty" - cascading to every ancestor,
since none of them are empty while a descendant refuses to go.

That is 100% deterministic in both directions, not flaky infrastructure,
and it is NOT recoverable by retrying: unlinking a hidden file whose
handle is still open simply hides it again under a new name. The artifact
survives well past 400 s.

**The cost of avoiding it is one network round trip per byte.**
`os.sendfile` is what CPython itself falls back to, and it is still a
zero-copy kernel path - just a client-side one, so the data really does
cross the wire. Measured on the same 39 MB, same share: 0.06 s with
`copy_file_range` and a source cleanup that FAILS, against 0.23 s with
`sendfile` and a cleanup that succeeds on the first attempt.

Belt and braces, deliberately, because a missed call site reintroduces
the problem silently and nothing fails loudly enough to notice:

1. `shutil._USE_CP_COPY_FILE_RANGE` is turned off process-wide below.
   It is a private CPython attribute, hence the `hasattr` guard - a
   future interpreter may rename or remove it, and that must not be an
   ImportError at startup.
2. Every helper here passes `copy_function` explicitly, so the behaviour
   does not depend on that private flag surviving a Python upgrade.
3. tests/unit/test_copying.py walks this package's AST and fails if a
   `shutil` copy call appears anywhere outside this module.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import threading
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

if hasattr(shutil, "_USE_CP_COPY_FILE_RANGE"):
    shutil._USE_CP_COPY_FILE_RANGE = False

# CPython uses 2**23 for its own sendfile fast path on Linux, arrived at
# by benchmark rather than by principle. No reason to differ.
_SENDFILE_BLOCKSIZE = 8 * 1024 * 1024


def _sendfile_all(fsrc, fdst) -> None:
    """Explicit offsets rather than the file position, so a short send
    resumes exactly where it stopped - `os.sendfile` is documented to
    return fewer bytes than asked for, and does under real load."""
    in_fd = fsrc.fileno()
    out_fd = fdst.fileno()
    offset = 0
    while True:
        sent = os.sendfile(out_fd, in_fd, offset, _SENDFILE_BLOCKSIZE)
        if sent == 0:  # EOF
            break
        offset += sent


def _same_file(src, dst) -> bool:
    try:
        return os.path.samefile(src, dst)
    except OSError:
        return False  # dst almost always does not exist yet


def copy_file(src, dst):
    """`shutil.copy2` without `copy_file_range` - content plus mode,
    timestamps and xattrs, and the same `(src, dst) -> dst` contract, so
    this drops straight into `copytree`/`move` as their `copy_function`.

    No `follow_symlinks` parameter, deliberately: `copy2` has one, but
    `copytree` and `move` never pass it (they handle symlinks themselves,
    and only call `copy_function` positionally). Accepting it and then
    always copying the target's content would be a parameter that
    silently does the opposite of what it says.

    The same-file check is not paranoia: without it, opening `dst` for
    writing truncates `src` before a single byte is read. `copy2` has
    that guard, so replacing `copy2` has to keep it."""
    if _same_file(src, dst):
        raise shutil.SameFileError(f"{src!r} and {dst!r} are the same file")

    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        if hasattr(os, "sendfile"):
            try:
                _sendfile_all(fsrc, fdst)
            except OSError:
                # Truncate before retrying: sendfile may have written a
                # prefix before failing, and appending to it would leave
                # a file that is silently longer than its source.
                fdst.seek(0)
                fdst.truncate()
                fsrc.seek(0)
                shutil.copyfileobj(fsrc, fdst)
        else:
            shutil.copyfileobj(fsrc, fdst)

    shutil.copystat(src, dst)
    return dst


def copy_tree(src, dst) -> str:
    """`shutil.copytree` with every file going through `copy_file`, and
    every symlink copied as a link.

    `symlinks=True` is the point. copytree's default follows each link,
    so a link an archive carried in came out as a regular file holding
    its target's bytes, and a link to a directory was copied whole -
    into the library, where no later check could tell it had ever been a
    link. The runner removes every link before a copy is reached
    (execution/dispatch.drop_symlinks); this keeps any present or future
    caller from dereferencing one anyway.
    """
    return shutil.copytree(src, dst, symlinks=True, copy_function=copy_file)


def move(src: Path | str, dst: Path | str) -> str:
    """`shutil.move` with every file going through `copy_file`.

    Worth routing even though `move` prefers a plain rename: Unraid user
    shares span physical disks, so a rename WITHIN one share can still
    raise EXDEV and fall back to copy-then-delete (confirmed real - see
    execution/dispatch.py's make_tree_writable). And `shutil.move` lets
    the delete half's failure propagate as a hard error, so an artifact
    there fails the whole unit rather than leaving litter."""
    return shutil.move(str(src), str(dst), copy_function=copy_file)


# --- a copy whose bytes are known (execution/move_packs.py) ---

#: One read's size, and how often a copy asks whether it is to stop.
_CHUNK_BYTES = 4 * 1024 * 1024

#: What a filesystem answers that has no way to force a file to its disk.
_NO_SYNC = frozenset({errno.EINVAL, errno.ENOTSUP, errno.ENOSYS})


class CopyStopped(Exception):
    """The copy was told to stop. What it had written is there still."""


@dataclass(frozen=True)
class Copied:
    """What went through a copy: the two hashes the content index keeps, how
    many bytes, and the first of them."""

    crc32: int
    sha256: bytes
    size_bytes: int
    head: bytes


def copy_hashed(
    src: Path,
    dst: Path,
    *,
    head_bytes: int,
    cancel: threading.Event | None = None,
    on_bytes: Callable[[int], None] | None = None,
) -> Copied:
    """`src` copied to `dst`, which must not be there, with its dates, and
    what was read of it hashed on the way: a copy and a check in one read of
    the source. Raises CopyStopped between two chunks once `cancel` is set.

    The bytes go through this process, so neither copy_file_range nor
    sendfile can be used."""
    crc, digest, size, head = 0, hashlib.sha256(), 0, b""
    with open(src, "rb") as fsrc, open(dst, "xb") as fdst:
        while chunk := fsrc.read(_CHUNK_BYTES):
            if cancel is not None and cancel.is_set():
                raise CopyStopped
            if not size:
                head = chunk[:head_bytes]
            fdst.write(chunk)
            digest.update(chunk)
            crc = zlib.crc32(chunk, crc)
            size += len(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))
    shutil.copystat(src, dst)
    return Copied(crc, digest.digest(), size, head)


def force_to_disk(path: Path) -> None:
    """Return once what was written to the file `path`, or which names the
    folder `path` holds, is on its disk: a power cut later loses nothing of
    it. A filesystem that cannot be asked is taken at its word."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _NO_SYNC:
            raise
    finally:
        os.close(fd)
