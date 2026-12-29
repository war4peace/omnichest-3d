"""What counts as macOS metadata, and how to sweep it out of a tree.

Archives created on a Mac carry companion files that mean nothing off
HFS+/APFS. They extract verbatim, so without this they travel into the
library with the pack:

  - `__MACOSX/` - a parallel shadow tree the Finder's zip writer emits,
    mirroring the real tree file for file and containing nothing but the
    forks below;
  - `._Name.ext` - AppleDouble resource forks, a few hundred bytes each;
  - `.DS_Store` - Finder folder state, which (unlike the other two) sits
    in the REAL tree rather than the shadow one, so it survives anything
    that only looks at `__MACOSX`;
  - `.Name.ext.icloud` - the placeholder iCloud Drive leaves for a file
    it has not downloaded: the file itself never arrived;
  - `Icon\r` - a folder's custom icon, an empty file whose icon was in a
    resource fork that did not travel.

Measured against the real library: 1,188 of 11,064 `models` rows were
AppleDouble forks - two packs reporting exactly double their real model
count, because the shadow tree mirrors the real one.

**Names and sweeper live in one module deliberately.** The two halves of
this fix are a filter (don't index it) and a sweep (don't keep it), and
the failure mode that matters is the two drifting apart on what "it"
means - a file the filter hides from the database but the sweeper leaves
on disk is worse than either alone, because nothing then reports it.
`is_macos_metadata_name` is the single definition both go through.

**The name says what to look at; the content says what goes**. The name
rule is all the filter has - a path read out of the database or an
archive's listing has no content to open - so nothing a name matches is
ever indexed. The sweep opens each file before it removes it, and removes
only what is what its name says: an AppleDouble fork (its first four
bytes are `00 05 16 07`), Finder's state (`00 00 00 01 Bud1`), an iCloud
placeholder (a property list naming the file it stands for), an empty
`Icon\r`. Anything else is kept, logged and named, so a file the filter
hides and the sweep keeps is still reported. Measured against a library
of 1.2 million files: all 21,636 files the name rule matched were what
their names say
- 4,398 of them forks inside `__MACOSX` whose `._` a Windows extractor
had turned into `__` - and the real files a looser rule would have taken
sat beside them: `.25 B&K - 180g KLM.SLDPRT`, `.Birdcage bottoml.stl`, a
models folder named `Icon_`.

Not in `constants.py`: that file is pure constants, no functions, and
worth keeping that way. Not in `execution/dispatch.py` beside
`make_tree_writable` either, close as the two are in spirit -
`library_db` needs the predicate, and would then be importing the whole
extraction chain (archive tools, discovery models, concat) for a string
test.
"""

from __future__ import annotations

import logging
import os
import plistlib
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath

from omnichest3d import access_problems, deletions, file_head
from omnichest3d.locked_leftovers import is_locked_leftover

logger = logging.getLogger(__name__)

MACOS_METADATA_DIR = "__MACOSX"
APPLEDOUBLE_PREFIX = "._"
#: Compared lower-cased: one library holds two `.ds_store`, with
#: Finder's state in them like every other.
FINDER_STATE_NAME = ".ds_store"
FOLDER_ICON_NAME = "Icon\r"
_ICLOUD_PLACEHOLDER_NAME = re.compile(r"\..+\.icloud", re.DOTALL)


def is_macos_metadata_name(name: str) -> bool:
    """True for a single path COMPONENT - not a path. The one definition
    of macOS metadata in this codebase; everything else routes here.
    """
    return (
        name == MACOS_METADATA_DIR
        or name.startswith(APPLEDOUBLE_PREFIX)
        or name.lower() == FINDER_STATE_NAME
        or name == FOLDER_ICON_NAME
        or _ICLOUD_PLACEHOLDER_NAME.fullmatch(name) is not None
    )


def is_macos_metadata_path(path: str | PurePath) -> bool:
    """True if ANY component is metadata, so everything under a
    `__MACOSX/` tree is covered by the one rule that covers the tree
    itself. Accepts the relative-path strings the database stores as
    readily as a Path.
    """
    return any(is_macos_metadata_name(part) for part in PurePath(path).parts)


#: What each kind of file starts with. AppleSingle is AppleDouble's
#: one-file sibling, and as much a fork.
APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"
APPLESINGLE_MAGIC = b"\x00\x05\x16\x00"
FINDER_STATE_MAGIC = b"\x00\x00\x00\x01Bud1"
PROPERTY_LIST_MAGIC = b"bplist00"
#: A placeholder is a few hundred bytes (173 measured); one larger than
#: this is not one.
_PLACEHOLDER_LIMIT = 64 * 1024

#: What confirmed() finds a file to be.
FORK = "fork"
FINDER_STATE = "finder state"
PLACEHOLDER = "placeholder"
FOLDER_ICON = "folder icon"


def confirmed(path: Path, *, in_metadata_folder: bool = False) -> str | None:
    """What a file the name rule matched turns out to be, read from its
    first bytes - FORK, FINDER_STATE, PLACEHOLDER or FOLDER_ICON - or
    None when its content is not what its name says, or it cannot be
    read, or it is not a plain file. `in_metadata_folder`: the file is
    below a `__MACOSX` folder, where a fork may have any name - a
    Windows extractor turns `._` into `__`.
    """
    name = path.name
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if name == FOLDER_ICON_NAME and not in_metadata_folder:
        return FOLDER_ICON if st.st_size == 0 else None
    placeholder = _ICLOUD_PLACEHOLDER_NAME.fullmatch(name) is not None and not in_metadata_folder
    if placeholder and st.st_size > _PLACEHOLDER_LIMIT:
        return None
    try:
        head = file_head.read_head(path, _PLACEHOLDER_LIMIT if placeholder else len(FINDER_STATE_MAGIC))
    except OSError:
        return None
    if head.startswith((APPLEDOUBLE_MAGIC, APPLESINGLE_MAGIC)) and (
        in_metadata_folder or name.startswith(APPLEDOUBLE_PREFIX)
    ):
        return FORK
    if head.startswith(FINDER_STATE_MAGIC) and (in_metadata_folder or name.lower() == FINDER_STATE_NAME):
        return FINDER_STATE
    if placeholder and head.startswith(PROPERTY_LIST_MAGIC):
        try:
            stands_for = plistlib.loads(head)
        except Exception:  # noqa: BLE001 - not a property list after all
            return None
        if isinstance(stands_for, dict) and isinstance(stands_for.get("NSURLNameKey"), str):
            return PLACEHOLDER
    return None


@dataclass(frozen=True)
class StripResult:
    files_removed: int = 0
    dirs_removed: int = 0
    bytes_removed: int = 0
    #: Files the name rule matched whose content is not what the name
    #: says, by their paths inside the root swept: kept, each logged.
    kept: tuple[str, ...] = ()
    #: Files the share would not delete, (path inside the root swept,
    #: why), for a caller that says them.
    refused: tuple[tuple[str, str], ...] = ()

    @property
    def empty(self) -> bool:
        return self.files_removed == 0 and self.dirs_removed == 0

    def describe(self) -> str:
        files = "file" if self.files_removed == 1 else "files"
        dirs = "directory" if self.dirs_removed == 1 else "directories"
        line = (
            f"macOS metadata removed: {self.files_removed} {files}, "
            f"{self.dirs_removed} {dirs}, {self.bytes_removed} bytes"
        )
        if self.kept:
            named = ", ".join(self.kept[:5]) + (f" and {len(self.kept) - 5} more" if len(self.kept) > 5 else "")
            says = "its name says" if len(self.kept) == 1 else "their names say"
            line += f"; {len(self.kept)} kept, not what {says}: {named}"
        return line


def strip_macos_metadata(
    root: Path,
    *,
    dry_run: bool = False,
    tally: access_problems.Tally | None = None,
    naming: Callable[[Path], None] | None = None,
) -> StripResult:
    """Removes every macOS metadata file and directory under `root`,
    plus any directory left empty by doing so.

    Best-effort per entry, like `make_tree_writable`: a file that cannot
    be unlinked is skipped rather than raising, since failing a whole
    intake unit over a 300-byte resource fork would trade a cosmetic
    problem for a real one. The returned counts are what was actually
    removed, so a caller that journals them records the truth.

    Two callers, sitting on opposite sides of the standing stl_dl/
    stl_out rule. `execution/runner.py` sweeps `stl_tmp` during a run,
    before the tree is moved out, so it never touches anything that rule
    covers. `execution/cleanup.py` runs the same sweep over a pack that
    is ALREADY in the library - the one place in this codebase that
    deletes inside `stl_out` - and that is what `dry_run` is for.

    **`dry_run=True` walks and counts, and removes nothing.** One walk,
    one predicate, one code path; the only difference is whether the
    unlink and the rmdir actually happen. A separate survey function
    would read better and would reintroduce exactly the drift this
    module exists to prevent - two definitions of "it", disagreeing.

    **Each file is opened before it goes** (confirmed()): one whose
    content is not what its name says is kept, logged, and named in the
    result's `kept`, and so is every folder above it.

    Its `dirs_removed` is a FLOOR, deliberately. The trailing sweep
    below settles a parent directory's fate by letting `rmdir` refuse,
    and with the files still in place there is nothing yet to refuse -
    so a dry run counts the metadata directories themselves and stops
    there. Predicting the rest would mean writing a second emptiness
    rule for the first one to disagree with. Files and bytes cover
    everything the predicate matched, which is what the sweep removes
    unless the filesystem refuses an individual unlink.

    **`naming` is handed each file just before it goes**: a sweep of a
    pack in the library names every file in the deletions log, as a
    folder's removal does. Never on a dry run.
    """
    files_removed = 0
    dirs_removed = 0
    bytes_removed = 0
    kept: list[Path] = []
    refused: list[tuple[Path, str]] = []
    # Directories we took something out of. Their own emptiness is
    # settled afterwards, walking upward - a directory holding only a
    # `__MACOSX` tree is itself junk once the tree is gone, and so is
    # its parent if that was all IT held.
    emptied: set[Path] = set()

    tally = tally if tally is not None else access_problems.Tally()

    def unlisted(exc: OSError) -> None:
        # A folder this cannot list is a folder it cannot sweep, and
        # says so (architecture.md, "Library permissions").
        if not access_problems.is_absent(exc):
            tally.add(exc.filename or root, exc, doing="list")

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=unlisted):
        base = Path(dirpath)
        # A name that is not UTF-8 is left as it is, and what is below it:
        # no page listed it.
        dirnames[:] = [name for name in dirnames if access_problems.nameable(name)]
        filenames = [name for name in filenames if access_problems.nameable(name)]
        for name in list(dirnames):
            if not is_macos_metadata_name(name):
                continue
            # Pruned from dirnames so os.walk never descends into it -
            # _remove_tree has already dealt with everything inside, and
            # descending would double-count.
            dirnames.remove(name)
            files, dirs, size, tree_kept = _remove_tree(base / name, dry_run, refused, naming)
            files_removed += files
            dirs_removed += dirs
            bytes_removed += size
            kept.extend(tree_kept)
            emptied.add(base)
        for name in filenames:
            if not is_macos_metadata_name(name):
                continue
            if confirmed(base / name) is None:
                kept.append(base / name)
                continue
            size = _unlink(base / name, dry_run, in_metadata_folder=False, refused=refused, naming=naming)
            if size is None:
                continue
            files_removed += 1
            bytes_removed += size
            emptied.add(base)

    # Deepest first, so a directory's children are settled before it is
    # considered. rmdir on a non-empty directory raises, which is exactly
    # the test wanted - an archive is allowed to ship a genuinely empty
    # folder, and one we did not empty is never reached.
    #
    # Skipped whole on a dry run. Not because it would delete anything -
    # it could not, since every directory in `emptied` still holds the
    # metadata that put it there - but because "we call rmdir on the
    # permanent library and rely on it failing" is a worse contract than
    # not calling it, and because on NFS it is thousands of round trips
    # bought for a guaranteed refusal. A dry run issues no removal
    # syscall at all, and the test says so.
    if not dry_run:
        for start in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
            current = start
            while current != root:
                try:
                    current.rmdir()
                except OSError:
                    break
                dirs_removed += 1
                current = current.parent

    for path in kept:
        logger.warning("kept %s: its name says macOS metadata, and its content does not", path)
    return StripResult(
        files_removed=files_removed,
        dirs_removed=dirs_removed,
        bytes_removed=bytes_removed,
        kept=tuple(path.relative_to(root).as_posix() for path in kept),
        refused=tuple((path.relative_to(root).as_posix(), why) for path, why in refused),
    )


def strip_entry(path: Path, root: Path, naming: Callable[[Path], None] | None = None) -> StripResult:
    """One file or folder the name rule matched where no pack is - at a
    library's top or in a category folder - removed if it is what its
    name says, as strip_macos_metadata removes one inside a pack, each
    file handed to `naming` first. `kept` is inside `root`."""
    try:
        st = os.lstat(path)
    except OSError:
        return StripResult()
    refused: list[tuple[Path, str]] = []
    if stat.S_ISDIR(st.st_mode):
        files, dirs, size, kept = _remove_tree(path, refused=refused, naming=naming)
    elif confirmed(path) is None:
        files, dirs, size, kept = 0, 0, 0, [path]
    else:
        freed = _unlink(path, in_metadata_folder=False, refused=refused, naming=naming)
        files, dirs, size, kept = (0, 0, 0, []) if freed is None else (1, 0, freed, [])
    for each in kept:
        logger.warning("kept %s: its name says macOS metadata, and its content does not", each)
    return StripResult(
        files_removed=files,
        dirs_removed=dirs,
        bytes_removed=size,
        kept=tuple(each.relative_to(root).as_posix() for each in kept),
        refused=tuple((each.relative_to(root).as_posix(), why) for each, why in refused),
    )


def _remove_tree(
    tree: Path,
    dry_run: bool = False,
    refused: list[tuple[Path, str]] | None = None,
    naming: Callable[[Path], None] | None = None,
) -> tuple[int, int, int, list[Path]]:
    """rmtree with a tally, of the files that are what the folder says.
    Returns (files, dirs, bytes) actually removed - shutil.rmtree would
    be shorter but reports nothing, and the counts are the whole point
    of journaling this - and the files kept: each opened first
    (confirmed), and one that is not a fork or Finder's state stays,
    with every folder above it. What a filesystem keeps for a file still
    open elsewhere stays too, unnamed.

    A dry run's directory count is exact HERE, unlike its caller's: the
    whole tree goes but for what is kept, so every other directory the
    walk yields is one this would remove. Nothing has to be predicted.
    """
    files_removed = 0
    dirs_removed = 0
    bytes_removed = 0
    kept: list[Path] = []
    # Folders something stays in. Bottom-up, so a folder's children are
    # settled before it is.
    staying: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(tree, topdown=False):
        base = Path(dirpath)
        for name in filenames:
            path = base / name
            if is_locked_leftover(name):
                staying.add(base)
                continue
            if confirmed(path, in_metadata_folder=True) is None:
                kept.append(path)
                staying.add(base)
                continue
            size = _unlink(path, dry_run, in_metadata_folder=True, refused=refused, naming=naming)
            if size is None:
                staying.add(base)
                continue
            files_removed += 1
            bytes_removed += size
        for name in dirnames:
            if base / name in staying:
                staying.add(base)
                continue
            if dry_run:
                dirs_removed += 1
                continue
            try:
                (base / name).rmdir()
            except OSError:
                staying.add(base)
                continue
            dirs_removed += 1

    if tree in staying:
        pass
    elif dry_run:
        dirs_removed += 1
    else:
        try:
            tree.rmdir()
        except OSError:
            pass
        else:
            dirs_removed += 1

    return files_removed, dirs_removed, bytes_removed, kept


def _unlink(
    path: Path,
    dry_run: bool = False,
    *,
    in_metadata_folder: bool,
    refused: list[tuple[Path, str]] | None = None,
    naming: Callable[[Path], None] | None = None,
) -> int | None:
    """Bytes freed, or None if the file could not be removed - and then,
    when the share refused it, (path, why) added to `refused`. The stat
    happens first because the size is unknowable afterwards - and on a
    dry run that stat is the whole of the work.

    A share that keeps one path on more than one disk shows the next
    copy once the first is gone: a copy that is as much what its name
    says - opened, as the first was - goes too.
    """
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if dry_run:
        return size
    if naming is not None:
        naming(path)
    try:
        path.unlink()
    except OSError as exc:
        if refused is not None and not access_problems.is_absent(exc):
            refused.append((path, access_problems.describe(path, exc)))
        return None
    for _ in range(deletions.EXTRA_PASSES):
        if not os.path.lexists(path) or confirmed(path, in_metadata_folder=in_metadata_folder) is None:
            break
        try:
            path.unlink()
        except OSError:
            break
    return size
