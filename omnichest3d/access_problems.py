"""Content the tool cannot access: logged with the reason, never repaired.

architecture.md, "Library permissions". A library that already existed
keeps the permissions it came with, so when the tool meets something in
it that it cannot list or read, it says so - which path, what it was
doing, and why - and carries on. Nothing here changes a mode, and
nothing offers to. The most it does is point at the Unraid tool that
would: Tools -> New Permissions, on the share.

Every warning goes to one logger, `omnichest3d.access`, so the Logs page
can be filtered down to exactly these.

**Only absence is absence.** `ENOENT`/`ENOTDIR` mean the thing is not
there. Any other failure - a permission refusal above all - means the tool
could not look, and a caller that treats "could not look" as "gone"
deletes database rows for files that still exist. `is_absent` is the one
place that distinction is drawn. While a library is added with nobody at
the screen, it asks for the library as well.

**A name that is not UTF-8 is left out, and named**. A program using an
older character set - an old Windows zip tool, Windows-1252, GBK,
Shift-JIS - can write a name whose bytes are not UTF-8: `Caf\\xe9.stl`.
Python reads it with each such byte as a lone surrogate, which no database
row, page, hash or log line can hold as text. `nameable` is the one test,
and `shown` the one way such a name is written: each byte that is not
UTF-8 as `\\xNN`. A walk leaves the file or folder out, logs it here with
`Tally.unnamed`, and its summary says so: renamed, it is read like any
other.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("omnichest3d.access")

ADVICE = (
    "If the share is on Unraid, Tools -> New Permissions on that share resets it "
    "to nobody:users with folders 0777 and files 0666."
)

_ABSENT = frozenset({errno.ENOENT, errno.ENOTDIR})
_REFUSED = frozenset({errno.EACCES, errno.EPERM})

#: What a read-only share says, in place of strerror's "read-only file
#: system": the mount is the cause, and no mode on the item would change
#: it, so the New Permissions advice is never added to it.
READ_ONLY = "read-only (the share is mounted read-only)"


def nameable(name: str) -> bool:
    """Whether a name read from the disk can be kept as text: False for one
    whose bytes are not UTF-8."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def shown(text: str) -> str:
    """`text` as it can be written anywhere: each byte of a name that is
    not UTF-8 as `\\xNN` (`Caf\\xe9.stl`), everything else as it is."""
    if nameable(text):
        return text
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return raw.decode("utf-8", "backslashreplace")


#: Why something whose name is not UTF-8 is not deleted: no page ever
#: listed it, so nothing that showed what goes named it.
NEVER_SHOWN = "its name is not UTF-8, so no page has shown it: rename it, then try again"


#: The libraries watched now (`watching`): each one's folder, and what says
#: whether it is there. Replaced whole, so a reader needs no lock.
_watched: tuple[tuple[Path, Callable[[], bool]], ...] = ()
_watching = threading.Lock()


@contextmanager
def watching(root: Path, there: Callable[[], bool]) -> Iterator[None]:
    """While this goes on, nothing under `root` is absent unless `there`
    says that the library itself is there: a share that was unmounted
    answers "no such file" for all of it (execution/share_watch.py). In
    every thread, since the walks run in several."""
    global _watched
    entry = (root, there)
    with _watching:
        _watched = (*_watched, entry)
    try:
        yield
    finally:
        with _watching:
            _watched = tuple(one for one in _watched if one is not entry)


def out_of_reach(path: object) -> bool:
    """Whether `path` is in a watched library that is not there now. A path
    that is not known is asked of each."""
    if not _watched:
        return False
    try:
        inside = Path(os.fsdecode(path)) if path is not None else None  # type: ignore[arg-type]
    except TypeError:
        inside = None
    return any((inside is None or inside.is_relative_to(root)) and not there() for root, there in _watched)


def is_absent(exc: OSError) -> bool:
    return exc.errno in _ABSENT and not out_of_reach(exc.filename)


def is_refused(exc: OSError) -> bool:
    return exc.errno in _REFUSED


def is_read_only(exc: OSError) -> bool:
    return exc.errno == errno.EROFS


def describe(path: str | Path, exc: OSError) -> str:
    """The reason, in words: the OS error, then what the item itself says
    about its type, mode and owner - when it can still be looked at,
    which a refused listing usually still allows. A read-only share is
    said as one, and nothing more: its modes are not the cause."""
    if is_read_only(exc):
        return READ_ONLY
    words = os.strerror(exc.errno).lower() if exc.errno else (str(exc) or type(exc).__name__)
    try:
        st = os.lstat(path)
    except OSError:
        return words
    if stat.S_ISLNK(st.st_mode):
        try:
            return f"{words} (broken symlink to {os.readlink(path)})"
        except OSError:
            return f"{words} (symlink)"
    kind = "folder" if stat.S_ISDIR(st.st_mode) else "file"
    return f"{words} ({kind}, mode {stat.S_IMODE(st.st_mode):04o}, owner {st.st_uid}:{st.st_gid})"


def report(path: str | Path, exc: OSError, *, doing: str) -> str:
    """Log one item the tool could not access, and return the reason.
    `doing` completes "cannot ...": "list", "read", "look at"."""
    problem = Problem(str(path), doing, describe(path, exc))
    _log(problem)
    return problem.reason


def _log(problem: Problem) -> None:
    logger.warning("cannot %s %s: %s", problem.doing, problem.path, problem.reason)


def open_error(path: str | Path) -> OSError | None:
    """Whether `path` can be opened for reading: None if it can, else the
    error. For the places that are about to read the file anyway and
    want the failure before a response or an archive has started."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        return exc
    os.close(fd)
    return None


@dataclass(frozen=True)
class Problem:
    """One item a pass could not access, or left out for its name, as
    Tally counts and logs it: what a pass in a process of its own hands
    back, since nobody reads that process's log (execution/read_ahead.py)."""

    path: str
    #: "list", "read", "look at"; "" for a name that is not UTF-8.
    doing: str = ""
    reason: str = ""
    refused: bool = False
    read_only: bool = False


class Tally:
    """Counts a pass's problems so it can end with one summary line."""

    def __init__(self) -> None:
        self.count = 0
        self.refused = 0
        self.read_only = 0
        #: Files and folders left out for a name that is not UTF-8.
        self.unnamed_count = 0

    def add(self, path: str | Path, exc: OSError, *, doing: str) -> str:
        reason = describe(path, exc)
        self.take(Problem(str(path), doing, reason, refused=is_refused(exc), read_only=is_read_only(exc)))
        return reason

    def unnamed(self, path: str | Path) -> None:
        """A file or folder left out because its name is not UTF-8: logged
        by the name it has, written as `shown` writes it."""
        self.take(Problem(shown(str(path))))

    def take(self, problem: Problem) -> None:
        """Count one problem, and log it."""
        if not problem.doing:
            self.unnamed_count += 1
            logger.warning(
                "cannot name %s: its name is not UTF-8, so it is left out until it is renamed", problem.path
            )
            return
        self.count += 1
        self.refused += problem.refused
        self.read_only += problem.read_only
        _log(problem)

    def summary(self, where: str) -> str | None:
        """The closing line, or None when nothing went wrong."""
        lines = []
        if self.count:
            line = f"{self.count} item(s) in {where} could not be accessed; each is in the log."
            if self.read_only:
                line = f"{line} {self.read_only} of them because the share is mounted read-only."
            lines.append(f"{line} {ADVICE}" if self.refused else line)
        if self.unnamed_count:
            lines.append(
                f"{self.unnamed_count} item(s) in {where} have a name that is not UTF-8 and were left out; "
                "each is in the log. Renamed, each is read like any other."
            )
        return " ".join(lines) or None

    def log_summary(self, where: str) -> None:
        line = self.summary(where)
        if line is not None:
            logger.warning(line)


class Kept(Tally):
    """A tally that logs nothing and keeps each problem, for whoever
    started the pass to count and log (`Tally.take`)."""

    def __init__(self) -> None:
        super().__init__()
        self.problems: list[Problem] = []

    def take(self, problem: Problem) -> None:
        self.problems.append(problem)
