"""Moving a pack folder inside stl_out, and the rules every such move
has to satisfy.

Extracted from `execution/merge.py`, which was the first feature to move
a pack folder. Recategorize, renaming, folder moves, the duplicate pairs
and categorization move them too. The rules below are not merge's rules,
they are the library's, and two copies of them would eventually disagree
about what a legal folder name is.

The one rule that governs all of them is architecture.md's "A move the
tool makes carries its row with it": reconcile finds a pack by `stl_out_path` and
by nothing else, so a folder that moves without its row is not seen as a
move at all — it is a missing pack plus a brand-new one, and everything
the pack carried that is not derivable from disk goes with it. This
module provides the moving half; every caller owes the other half in the
same operation.

**A copy cut off by a restart is settled at the next start**. A copy to another
disk lasts as long as the pack takes to cross the share. Stopped in the middle,
it would leave a hidden copy nothing lists or removes, or, once the copy has its
name, the pack twice. So `in_hand` writes each copy down before it begins, in a
file of its own, and `settle` finishes what the last stop left. The rows need
nothing new: with the old folder gone, the next reading carries the pack's row to
the new one, as after a rename.
"""

from __future__ import annotations

import errno
import logging
import os
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from omnichest3d import copying, deletions, library_folders, library_permissions
from omnichest3d.constants import IMG_FOLDER_NAME, ORPHANED_FOLDER_PREFIX, UNSORTED_CATEGORY_NAME
from omnichest3d.execution import in_hand as records
from omnichest3d.naming.windows import WINDOWS_FORBIDDEN_CHARACTERS, WINDOWS_RESERVED_NAMES  # noqa: F401
from omnichest3d.paths import is_unsorted

logger = logging.getLogger(__name__)

#: ext4, XFS and every filesystem this runs on cap one path component at
#: 255 bytes - bytes, not characters, so a name of emoji runs out four
#: times sooner than a name of Latin letters.
MAX_COMPONENT_BYTES = 255

#: What a copy into a library is called until it is whole: a pack copied
#: to another disk of its share, a file added to a pack, and what an
#: archive inside a pack held. A library's reading passes over a folder
#: whose name begins with a dot.
COPYING_PREFIX = ".omnichest-moving-"

#: The folder of the config folder each copy is written down in while it
#: is made (execution/in_hand.py).
IN_HAND = "copies_in_hand"
#: What each holds.
_ENTRY = {"hidden": str, "to": str, "from": (str, type(None))}

# What a Windows computer cannot have in a name, and the names it keeps for
# devices: one definition, naming/windows.py.


class MoveRefused(Exception):
    """A move the library will not make, with the reason in the message.

    Always shown to the person who asked for it, so the message is UI
    text and reads like one.
    """


def refuse_bad_component(name: str, *, what: str, refuse: type[Exception] = MoveRefused) -> str:
    """One path component a person typed, validated for the filesystem
    AND for reconcile. Edge whitespace is taken off; a name that still
    ends in a dot is refused.

    The second half is the one that is easy to miss: reconcile's
    _is_skippable ignores a dot-prefixed folder, the generated `_img_`
    folder and the `_orphaned_` folders of old runs. A pack that landed in a folder
    named any of those would be skipped by every future reconcile pass -
    present on disk, present in the database, and never checked again.

    And a name a Windows computer cannot open is refused, with the reason: the
    library is browsed from Windows and the helper opens models by a Windows path.
    Only typed names come through here; what the pipeline names after a download is
    its naming chain's.

    `refuse` lets a caller keep its own exception name in its own
    messages while sharing one definition of a legal name.
    """
    cleaned = name.strip()
    if not cleaned:
        raise refuse(f"the {what} cannot be empty")
    if "/" in cleaned:
        raise refuse(f"the {what} cannot contain a slash")
    forbidden = sorted({character for character in cleaned if character in WINDOWS_FORBIDDEN_CHARACTERS})
    if forbidden:
        shown = " or ".join(dict.fromkeys(f"“{c}”" if c.isprintable() else "a control character" for c in forbidden))
        raise refuse(f"a {what} cannot contain {shown}. A Windows computer could not open it")
    if cleaned in (".", ".."):
        raise refuse(f"“{cleaned}” is not a usable {what}")
    if cleaned.startswith("."):
        raise refuse(f"a {what} cannot start with a dot")
    if cleaned.endswith("."):
        # Windows drops a trailing dot from a folder's name, so over the
        # share neither Explorer nor the helper could open it. The naming
        # chain takes one off; a typed one is refused, so the renamer and
        # the destination agree.
        raise refuse(f"a {what} cannot end in a dot: a Windows computer could not open it")
    if cleaned.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        raise refuse(f"“{cleaned}” is a name Windows keeps for a device: a Windows computer could not open it")
    if cleaned == IMG_FOLDER_NAME or cleaned.startswith(ORPHANED_FOLDER_PREFIX):
        raise refuse(f"“{cleaned}” is a name the tool reserves")
    if len(cleaned.encode("utf-8")) > MAX_COMPONENT_BYTES:
        raise refuse(f"the {what} is longer than {MAX_COMPONENT_BYTES} bytes")
    return cleaned


def refuse_unsorted(category: str, *, refuse: type[Exception] = MoveRefused) -> None:
    """`_UNSORTED` is where an import leaves the packs nobody gave a
    category, and nothing else adds to it."""
    if is_unsorted(category):
        raise refuse(f"“{UNSORTED_CATEGORY_NAME}” is only for packs imported without a category. Choose another one")


def move(source: Path, target: Path, config_path: Path) -> None:
    """Rename, falling back to a real copy across filesystems.

    Usually the rename applies and is atomic, which is what makes a
    caller's rollback trustworthy. The EXDEV fallback is not
    theoretical: copying.move's own docstring records that an Unraid
    user share spans physical disks, so a rename WITHIN one share can
    raise EXDEV. `target` is never there by half: a copy has a hidden
    name until it is whole, and what is at `source` goes after that.
    Both are written down under `config_path` until they are done.
    """
    copied = False
    with in_hand(config_path, target, source) as making:
        try:
            os.rename(source, target)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            _copy_whole(source, target, making=making)
            copied = True
        # What was copied is still under the old name, and so, after a
        # rename, can be another disk's copy: an Unraid share can hold a
        # path on more than one disk and show one. What is the same as its
        # counterpart under the new name goes; anything else stays, and is
        # said in the log.
        if os.path.lexists(source):
            _remove_old(source, target, copied=copied)


def _remove_old(source: Path, target: Path, *, copied: bool) -> None:
    left = deletions.remove_left_behind(source, target, copied=copied)
    if not left.done:
        logger.warning("moved %s to %s, but %s under the old name", source, target, left.describe())


def copy_in(
    source: Path,
    target: Path,
    *,
    making: Callable[[Path], None],
    check: Callable[[Path], None] = lambda _hidden: None,
) -> None:
    """`source`, a file or a folder from outside the library, copied into
    a pack as `target`, with the library's modes. `making` is told the
    hidden name before the copy begins, for the caller to write down - a
    run in its journal, any other with `in_hand`: a server stopped midway
    leaves that name there, and never half a file under a real one.
    `check` is asked of the copy before it takes its name, and refuses it
    by raising."""

    def finish(hidden: Path) -> None:
        library_permissions.apply_tree(hidden)
        check(hidden)

    _copy_whole(source, target, making=making, finish=finish)


def _copy_whole(
    source: Path,
    target: Path,
    *,
    making: Callable[[Path], None],
    finish: Callable[[Path], None] = lambda _hidden: None,
) -> None:
    """`source` copied to `target` under a hidden name beside it, which
    becomes `target` once everything is in it and `finish` is done with
    it. A copy that fails is removed, and `source` is as it was. So is
    whatever took the name `target` while it copied.

    Through omnichest3d.copying rather than shutil, so it cannot use
    copy_file_range, which is what left undeletable artifacts behind over
    NFS (tests/unit/test_copying.py guards it)."""
    hidden = target.with_name(COPYING_PREFIX + secrets.token_hex(6))
    making(hidden)
    try:
        if source.is_symlink():
            os.symlink(os.readlink(source), hidden)
        elif source.is_dir():
            copying.copy_tree(source, hidden)
        else:
            copying.copy_file(source, hidden)
        finish(hidden)
        if os.path.lexists(target):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
        os.rename(hidden, target)
    except BaseException:
        if os.path.lexists(hidden):
            _remove_copy(hidden)
        raise


def _remove_copy(hidden: Path) -> None:
    removed = (
        deletions.remove_tree(hidden, whole=True)
        if hidden.is_dir() and not hidden.is_symlink()
        else deletions.remove_file(hidden)
    )
    if not removed.done:
        logger.warning("could not remove %s, a copy cut short: %s", hidden, removed.describe())


# --- the copies a restart cut off ---


@contextmanager
def in_hand(config_path: Path, target: Path, source: Path | None = None) -> Iterator[Callable[[Path], None]]:
    """What `making` is to be told, for a copy that becomes `target`: it
    writes the copy down, and leaving this forgets it. `source` is the old
    place of what moves, removed once the copy has its name; None where
    nothing at the source is this copy's to remove. A hidden copy that
    could not be removed stays written down, for the next start."""
    written: list[tuple[Path, Path]] = []

    def making(hidden: Path) -> None:
        entry = {"hidden": str(hidden), "to": str(target), "from": str(source) if source is not None else None}
        written.append((hidden, records.write_down(config_path, IN_HAND, entry)))

    try:
        yield making
    finally:
        for hidden, record in written:
            if not os.path.lexists(hidden):
                record.unlink(missing_ok=True)


def settle(conn: sqlite3.Connection, config_path: Path) -> list[str]:
    """Finish each copy a restart cut off, and return what was finished, in
    words, for the log. One whose hidden name is still there was not whole:
    it goes, and what it was made from is whole in its old place. One that
    has its name is whole: what is left at the old place goes, each file
    only if its copy has the same size and time.

    A library that is not there, or cannot be written, is asked again at
    the next start, and a copy another process of this tool is making is
    its own."""
    finished: list[str] = []
    libraries = library_folders.folders(conn)
    for record, entry in records.cut_off(config_path, IN_HAND, _ENTRY):
        hidden, target = Path(entry["hidden"]), Path(entry["to"])
        source = Path(entry["from"]) if entry["from"] is not None else None
        library = library_folders.containing(libraries, target)
        if library is None:
            logger.warning("%s is in no library now, so a copy cut short there is left alone", target)
            record.unlink(missing_ok=True)
            continue
        refused = library_folders.refusal(conn, library, "tidied up", keep=False)
        if refused:
            logger.warning("the copy to %s, cut short, waits for the next start: %s", target, refused.sentence)
            continue
        if os.path.lexists(hidden):
            _remove_copy(hidden)
            if os.path.lexists(hidden):
                continue
            prune_if_empty(target.parent)
            finished.append(f"the tidy-up of a copy to {target}")
        elif source is not None and os.path.lexists(source) and os.path.lexists(target):
            _remove_old(source, target, copied=True)
            finished.append(f"the move of {source} to {target}")
        record.unlink(missing_ok=True)
    return finished


def prune_if_empty(folder: Path | None) -> None:
    """Remove a category folder this operation created and then did not
    use. Never removes one that has anything in it, so a category that
    was already there survives whatever happens above it."""
    if folder is None:
        return
    try:
        folder.rmdir()
    except OSError:
        pass
