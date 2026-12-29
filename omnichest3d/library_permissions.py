"""The permissions everything this tool puts in `stl_out` is left with.

Folders `0777`, files `0666` - Unraid's own convention, and what an
existing library on Unraid already has (architecture.md, "Library
permissions"). The library is used from Windows over SMB by an account
that neither owns the files nor is reliably in their group, so the
"other" bits are the only ones certain to apply to it; what a root
process leaves under umask `022`, or whatever mode an archive stored,
locks that account out.

Explicit chmods rather than a process-wide umask: a umask would loosen
appdata too, cannot be toggled per call in a threaded server, and does
not reach the modes that extractors and `copystat` write anyway.

**A symlink is never chmod'ed.** `chmod` follows a link, and an archive
can carry one pointing anywhere on the host - `unzip -o` writes them
verbatim. Every function here skips links, and changes modes with
`follow_symlinks=False` so a link cannot be followed even if one appears
between the check and the call.

Best-effort throughout: a mode that cannot be changed never fails the
operation that produced the content, but it is logged - a quiet failure
here is the bug this module exists to prevent.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

DIRECTORY_MODE = 0o777
FILE_MODE = 0o666


def _chmod(path: str | Path, mode: int) -> None:
    try:
        os.chmod(path, mode, follow_symlinks=False)
    except NotImplementedError:
        # Linux raises this for an actual symlink, and a platform with no
        # no-follow chmod raises it for everything. Only the second may
        # fall through to a plain chmod.
        if os.path.islink(path):
            return
        os.chmod(path, mode)


def apply(path: Path) -> bool:
    """Give one entry the library mode for its type. Returns False when
    it could not be changed; a symlink is skipped and counts as done."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        want = DIRECTORY_MODE if stat.S_ISDIR(st.st_mode) else FILE_MODE
        if stat.S_IMODE(st.st_mode) != want:
            _chmod(path, want)
    except OSError as exc:
        logger.warning("could not set library permissions on %s: %s", path, exc)
        return False
    return True


def apply_tree(root: Path) -> int:
    """`apply` to `root` and everything under it, without following a
    symlink anywhere. Returns how many entries could not be changed.

    No stat per entry: the directory entry's own type says which mode it
    gets, and a chmod to the mode something already has is one syscall
    either way - over NFS, the stat would be the second round trip.
    """
    failures: list[tuple[str, OSError]] = []

    def chmod(path: str, mode: int) -> None:
        try:
            _chmod(path, mode)
        except OSError as exc:
            failures.append((path, exc))

    if not os.path.isdir(root) or os.path.islink(root):
        return 0 if apply(root) else 1
    chmod(os.fspath(root), DIRECTORY_MODE)
    pending = [os.fspath(root)]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError as exc:
                        failures.append((entry.path, exc))
                        continue
                    if is_dir:
                        chmod(entry.path, DIRECTORY_MODE)
                        pending.append(entry.path)
                    else:
                        chmod(entry.path, FILE_MODE)
        except OSError as exc:
            failures.append((current, exc))

    if failures:
        path, exc = failures[0]
        logger.warning(
            "could not set library permissions on %d entr%s under %s (first: %s: %s)",
            len(failures),
            "y" if len(failures) == 1 else "ies",
            root,
            path,
            exc,
        )
    return len(failures)


def make_dirs(path: Path, *, parents: bool = True) -> None:
    """`path.mkdir(parents=True, exist_ok=True)`, with every folder it
    creates given the library mode. Folders that already existed are
    left as they are - they are not this call's to change.

    `parents=False` creates `path` alone and raises FileNotFoundError if
    its parent is missing: for a folder that belongs inside something
    that must already be there, like a preview folder beside a model
    whose pack may have just been deleted."""
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        if not parents or current.parent == current:
            break
        current = current.parent
    path.mkdir(parents=parents, exist_ok=True)
    for folder in reversed(missing):
        apply(folder)
