"""Deleting things for good: the log every deletion is written to, and
removing a folder with proof that it is gone.

**The log.** `omnichest3d.deletions` gets one line for each thing an admin
deletes from the WebUI - a pack, a tag, an account, a printer - and for each
paired computer revoked: who did it, what it was, and what went with it. One
logger rather than each route's own, so searching the Logs page for its name
finds every one of them. A pack delete logs its outcome whatever it was,
since one that stopped part-way has still removed files. A pack, or a
download deleted with Delete now, also gets a line BEFORE its first file
goes, as a run journals each deletion before making it: a kill part-way would
otherwise leave files gone with nothing saying who removed them. A run's
deletions from stl_dl are not here: its journal records each of them.

**The removal.** `shutil.rmtree(ignore_errors=True)` and then `Path.exists()`
was the shape both deleters of a folder had - Delete Pack, and a run removing
a folder download from stl_dl - and both halves are wrong. The first throws
every reason away and carries on past a failure, so part of a folder can be
gone with nothing said. The second is os.path.exists on Python 3.14, which
answers False for ANY stat failure, so a folder the server may not look at
reads as deleted. Only absence is absence (access_problems).

**A delete looks again, and deletes again**. An Unraid user share can hold
one path on more than one of its disks and shows one copy at a time; deleting
it shows the next. After a delete of a folder of a hundred files, ten were
still there, gone only on a second delete, and a rename of `Body 1:6.stl`
left a second, identical `Body 1:6.stl` beside `Body 1-6.stl`. So every
removal here looks at what it removed once more, and removes again each copy
that is the same size and modification time as the one it removed
- or, after a rename, as the one under the new name - for as long as
copies keep coming, up to EXTRA_PASSES. A copy that is not the same is
left where it is and named: it is a different file, and nobody asked for
it to go.

**What a filesystem keeps for a handle still open is not chased**. A file
deleted while something has it open becomes `.fuse_hidden…` on an Unraid
share, `.nfs…` on an NFS client, and goes by itself when the handle closes;
unlinking one only hides it again (locked_leftovers). A removal that leaves
nothing but those is `done`, and names them in `locked`; the caller remembers
the folder for locked_leftovers.sweep.

**Every file a deletion takes is named before it goes**. A folder or a pack
taken whole was one line, "34 models", and nothing named the 34; telling
which went took a backup compared with the database model by model. So a
folder's removal writes a line a file, by its path inside the deletion's
root, after the line before and before the first goes - from the listing the
removal reads anyway - and so do the Junk step's files and a Mac's leftovers.
A line a file rather than every path in one line: a pack holds up to 35,336
files, and one line of two megabytes is neither read nor found on the Logs
page; that pack's lines are about 5 MB of the log's 60. A deletion whose
caller names each file itself, in what goes or why, writes no more: the files
ticked on a pack page are listed in the line before.

**A deletion keeps four rules, and `deleting` keeps them for it**: the line
before, the line after, the folders it left empty, and the folder left
holding only files still open. Each deleter of a library opens one around
what it removes, so the next one cannot leave a rule out.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, change_list, locked_leftovers
from omnichest3d.locked_leftovers import files_below, is_locked_leftover

log = logging.getLogger("omnichest3d.deletions")

#: What rmdir answers for a folder with something still in it - POSIX
#: allows either. Not a problem of its own: whatever is inside it is.
_NOT_EMPTY = frozenset({errno.ENOTEMPTY, errno.EEXIST})

#: How many more times a removal looks again after its first. A share
#: shows one disk's copy at a time, and a path on more disks than this is
#: not an accident; a pass that removes nothing ends it sooner.
EXTRA_PASSES = 8

#: Said of a file left under a removed name because it is not the same as
#: the one removed.
DIFFERENT = "a different file of the same name is still there"

_ANOTHER_COPY = "%s another copy of %s, the same size and time - the share showed it after the first"

#: What was copied to another disk is removed file by file, which the log
#: need not say of each.
_COPIED_AWAY = "copied to another disk; deleted"


def _say_removed(what: str, path: Path) -> None:
    if what != _COPIED_AWAY:
        log.info(_ANOTHER_COPY, what, path)


#: What the line after a folder's deletion adds when it left files a
#: filesystem keeps for a handle still open.
_STILL_OPEN = "file(s) still open elsewhere stay until they close"


@dataclass
class Removal:
    """What removing a folder proved. `gone` only on the one answer that
    is proof, lstat's ENOENT/ENOTDIR. `problems` is (where, why) for each
    item that could not be removed, in the order met, with `where`
    relative to the folder and "." for the folder itself. `refused` says
    whether any was a permission refusal, which the Unraid advice is for."""

    gone: bool = False
    problems: list[tuple[str, str]] = field(default_factory=list)
    refused: bool = False
    #: Copies the share showed under a removed name afterwards, the same
    #: size and time, removed as well ("." for the target itself).
    copies: list[str] = field(default_factory=list)
    #: Files left under a removed name because they are not the same as
    #: the one removed; each is in `problems` too.
    different: list[str] = field(default_factory=list)
    #: Files a filesystem keeps for a handle still open elsewhere, left
    #: under the removed folder: they go by themselves, and are not
    #: problems.
    locked: list[str] = field(default_factory=list)
    #: The bytes of what went, for the list of changes (change_list.py).
    size_bytes: int = 0

    @property
    def done(self) -> bool:
        """Everything this removal was for has gone: the target, or all of
        it but locked leftovers, which go when the handles holding them
        close."""
        return self.gone or (bool(self.locked) and not self.problems)

    @property
    def only_different(self) -> bool:
        """Not gone, and for no reason but files that are not the ones
        removed: everything this was asked to remove went."""
        return not self.gone and bool(self.different) and all(where in self.different for where, _ in self.problems)

    def describe(self) -> str:
        """The first problem and how many more, for a one-line error."""
        if not self.problems:
            return "it is still there"
        where, why = self.problems[0]
        first = why if where == "." else f"{where}: {why}"
        more = len(self.problems) - 1
        return f"{first} (and {more} more)" if more else first


def _signature(st: os.stat_result) -> tuple[int, int]:
    return st.st_size, st.st_mtime_ns


def _files_below(target: Path) -> dict[str, tuple[int, int]]:
    """Every file below `target`, by its path inside it, with its size and
    modification time: what a removal is about to remove, so that a copy
    of it shown afterwards is known for one. Read before the removal,
    from the same listing the removal makes; one that cannot be read is
    the removal's to report."""
    files: dict[str, tuple[int, int]] = {}

    def walk(folder: Path) -> None:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                walk(Path(entry.path))
            else:
                files[Path(entry.path).relative_to(target).as_posix()] = _signature(st)

    walk(target)
    return files


def _gone(target: Path) -> bool | OSError:
    """True when lstat says `target` is absent, False when it is there,
    or the error that says neither."""
    try:
        os.lstat(target)
    except OSError as exc:
        return True if access_problems.is_absent(exc) else exc
    return False


def _remove_copies(
    root: Path,
    same_as: Callable[[str], tuple[int, int] | None],
    removal: Removal,
    what: str,
    name_unmatched: bool = False,
) -> int:
    """One more pass over what the share shows under `root` after a
    removal or a rename: each file the same size and time as the one it
    is a copy of (`same_as`, by its path inside `root`) removed, and each
    folder it empties. A file of a known name that is not the same is
    left and named in `different`. A file of a name `same_as` does not
    know is left too - one that arrived during a removal, or NFS's
    .nfsXXXX for a file still open - and named only when
    `name_unmatched`. How many it removed."""
    removed = 0

    def walk(folder: Path) -> None:
        nonlocal removed
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for entry in entries:
            path = Path(entry.path)
            inside = path.relative_to(root).as_posix()
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                walk(path)
                try:
                    os.rmdir(path)
                    removed += 1
                except OSError:
                    pass
                continue
            same = same_as(inside)
            if same == _signature(st):
                try:
                    os.unlink(path)
                except OSError:
                    continue
                removed += 1
                removal.copies.append(inside)
                _say_removed(what, path)
            elif (same is not None or name_unmatched) and inside not in removal.different:
                removal.different.append(inside)

    walk(root)
    try:
        os.rmdir(root)
        removed += 1
    except OSError:
        pass
    return removed


def _remove_file_copies(target: Path, same: tuple[int, int], removal: Removal, what: str) -> None:
    """`target` removed while what the share shows under it is the same
    size and time as `same`, up to EXTRA_PASSES times; the first removal
    is the caller's. Sets `gone`, or says why not."""
    for _ in range(EXTRA_PASSES + 1):
        try:
            st = os.lstat(target)
        except OSError as exc:
            if access_problems.is_absent(exc):
                removal.gone = True
            else:
                removal.problems.append((".", access_problems.report(target, exc, doing="look at")))
            return
        if stat.S_ISDIR(st.st_mode) or _signature(st) != same:
            removal.different.append(".")
            removal.problems.append((".", DIFFERENT))
            return
        try:
            os.unlink(target)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                removal.problems.append((".", access_problems.report(target, exc, doing="delete")))
                removal.refused = removal.refused or access_problems.is_refused(exc)
                return
            continue
        removal.copies.append(".")
        _say_removed(what, target)
    removal.problems.append((".", f"it was still there after {EXTRA_PASSES + 1} deletes"))


def remove_file(target: Path) -> Removal:
    """A file removed, proven gone by lstat afterwards - and removed again
    each time the share shows another copy of it, the same size and time.
    A different file that turns up under the name is left there and named."""
    removal = Removal()
    try:
        first = os.lstat(target)
    except OSError as exc:
        if access_problems.is_absent(exc):
            removal.gone = True
        else:
            removal.problems.append((".", access_problems.report(target, exc, doing="look at")))
        return removal
    try:
        os.unlink(target)
    except OSError as exc:
        if not access_problems.is_absent(exc):
            removal.problems.append((".", access_problems.report(target, exc, doing="delete")))
            removal.refused = access_problems.is_refused(exc)
            return removal
    removal.size_bytes = first.st_size
    _remove_file_copies(target, _signature(first), removal, "deleted")
    return removal


def _remove_known(old: Path, same_as: Callable[[str], tuple[int, int] | None], removal: Removal, what: str) -> None:
    """The folder `old` with every file in it that is as `same_as` has it,
    again while the share shows another copy of one. Anything else stays."""
    for _ in range(EXTRA_PASSES + 1):
        if not _remove_copies(old, same_as, removal, what, name_unmatched=True):
            break
        if _gone(old) is True:
            break
    removal.gone = _gone(old) is True
    removal.problems.extend((inside, DIFFERENT) for inside in removal.different)
    if not removal.gone and not removal.problems:
        others, locked = files_below(old)
        if locked and not others:
            removal.locked = locked


def remove_copied(old: Path, copied: Mapping[str, tuple[int, int]]) -> Removal:
    """The folder `old`, whose files were copied to another disk: each file
    that still has the size and the modification time it was copied at
    (`copied`, by its path inside `old`), and each folder that empties. A
    file that was changed or put in since stays, named in `different`."""
    removal = Removal()
    state = _gone(old)
    if state is True:
        removal.gone = True
    elif isinstance(state, OSError):
        removal.problems.append((".", access_problems.report(old, state, doing="look at")))
    else:
        _remove_known(old, copied.get, removal, _COPIED_AWAY)
    return removal


def remove_left_behind(old: Path, new: Path, *, copied: bool = False) -> Removal:
    """After `old` was renamed to `new`, or `copied` there: whatever the share still shows
    under `old` that is the same size and time as its counterpart under `new` is a second
    copy the share held, and is removed; anything else stays, named in `different`. `gone`
    when nothing is left under `old`."""
    removal = Removal()
    what = _COPIED_AWAY if copied else "renamed away; deleted"
    state = _gone(old)
    if state is True:
        removal.gone = True
        return removal
    if isinstance(state, OSError):
        removal.problems.append((".", access_problems.report(old, state, doing="look at")))
        return removal
    if stat.S_ISDIR(os.lstat(old).st_mode):

        def counterpart(inside: str) -> tuple[int, int] | None:
            try:
                return _signature(os.lstat(new / inside))
            except OSError:
                return None

        _remove_known(old, counterpart, removal, what)
        return removal
    try:
        same = _signature(os.lstat(new))
    except OSError:
        same = (-1, -1)
    _remove_file_copies(old, same, removal, what)
    return removal


def remove_tree(
    target: Path, *, whole: bool = False, naming: Callable[[list[str]], None] | None = None
) -> Removal:
    """rmtree, with every failure reported through access_problems and the
    outcome proven by lstat afterwards - and, while the share shows copies
    of what it removed, removed again.

    **Nothing whose name is not UTF-8 is removed unshown**: no reading
    lists such a file, so no page that said what goes named it, and a
    folder holding one is left whole, each such file a problem saying so.
    `whole` is for a download in stl_dl, which goes as one thing, whatever
    is in it.

    `naming` is handed every file below `target`, by its path inside it
    and in order, once the removal is sure to start and before anything
    goes: Deletion.tree logs them."""
    removal = Removal()
    removing = _files_below(target)
    unnamed = [inside for inside in removing if not access_problems.nameable(inside)]
    if unnamed and not whole:
        removal.problems.extend((access_problems.shown(inside), access_problems.NEVER_SHOWN) for inside in unnamed)
        log.warning("left %s whole: %s", target, removal.describe())
        return removal
    if naming is not None and removing:
        naming(sorted(removing))
    held: list[tuple[str, OSError]] = []

    def note(path: str | Path, exc: OSError, doing: str) -> None:
        reason = access_problems.report(path, exc, doing=doing)
        try:
            where = Path(path).relative_to(target).as_posix()
        except ValueError:
            where = str(path)
        removal.problems.append((access_problems.shown(where), reason))
        removal.refused = removal.refused or access_problems.is_refused(exc)

    def failed(_function: Callable, path: str, exc: OSError) -> None:
        if access_problems.is_absent(exc):
            return  # already gone, which is the point
        if is_locked_leftover(Path(path).name):
            return  # kept for a handle still open, and goes by itself
        if exc.errno in _NOT_EMPTY:
            held.append((path, exc))
            return
        note(path, exc, "delete")

    shutil.rmtree(target, onexc=failed)
    # A folder that would not go for still holding something, and nothing
    # refused: the share may be showing another disk's copy of what went.
    # Removed again, the copies that are the same, until none is left or
    # none comes.
    if held and not removal.problems:
        for _ in range(EXTRA_PASSES):
            if _gone(target) is not False or not _remove_copies(target, removing.get, removal, "deleted"):
                break
        removal.problems.extend((inside, DIFFERENT) for inside in removal.different)
    if not removal.problems and _gone(target) is False:
        others, locked = files_below(target)
        if locked and not others:
            # Nothing left but what a filesystem keeps for a handle still
            # open: the delete is done, and those go by themselves.
            removal.locked = locked
        else:
            # A folder left non-empty with nothing in it refused:
            # something arrived during the removal. Then the folder is the
            # thing to name.
            for path, exc in held:
                note(path, exc, "delete")
    try:
        os.lstat(target)
    except OSError as exc:
        if access_problems.is_absent(exc):
            removal.gone = True
        elif not removal.problems:
            note(target, exc, "look at")
    removal.size_bytes = sum(size for size, _mtime in removing.values())
    if not removal.gone:
        left = _files_below(target)
        removal.size_bytes -= sum(size for inside, (size, _mtime) in removing.items() if inside in left)
    return removal


def remove_emptied_folders(root: Path, folders: Iterable[str], who: str, named: str) -> list[str]:
    """Each folder in `folders` - paths inside `root`, "" for `root`
    itself - and each above it that a delete left with nothing in it,
    removed: deepest first, up to `root` and never it. rmdir removes only
    an empty folder, so whatever is still in one keeps it. Each removed
    folder is a line in this log, as `who` removing it from `named`; the
    removed paths are returned. Every deleter that takes files out of a
    pack asks this (the Junk page's removal once did not, and left 370
    empty folders on a share)."""
    removed: list[str] = []
    for folder in sorted(set(folders), key=lambda f: (-len(PurePosixPath(f).parts), f)):
        current = PurePosixPath(folder)
        while current.parts:
            path = root.joinpath(*current.parts)
            with change_list.making(change_list.DELETED, change_list.FOLDER, path, why=LEFT_EMPTY) as change:
                try:
                    os.rmdir(path)
                except OSError:
                    break
                change.done()
            removed.append(current.as_posix())
            log.info("%s deleted the folder %s from %s, left empty", who, current.as_posix(), named)
            current = current.parent if str(current.parent) != "." else PurePosixPath()
    return removed


def remove_empty_folder(target: Path) -> Removal:
    """`target` and every folder in it removed, deepest first, while they
    hold nothing: rmdir takes only an empty folder, so a file put in since
    keeps it, and one that was never empty is never touched. The Junk
    step's empty folders. `gone` once it is, or when it was not there."""
    removal = Removal()
    try:
        found = os.lstat(target)
    except OSError as exc:
        if access_problems.is_absent(exc):
            removal.gone = True
        else:
            removal.problems.append((".", access_problems.report(target, exc, doing="look at")))
        return removal
    if not stat.S_ISDIR(found.st_mode):
        removal.problems.append((".", "it is not a folder now"))
        return removal
    for top, dirs, names in os.walk(target, topdown=False):
        if names or any(os.path.islink(Path(top) / d) for d in dirs):
            removal.problems.append((".", "it holds something now"))
            return removal
        try:
            os.rmdir(top)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                removal.problems.append((".", access_problems.report(Path(top), exc, doing="remove")))
                return removal
    removal.gone = True
    return removal


#: Why a folder a deletion emptied is on the list of changes.
LEFT_EMPTY = "The folder was left empty."


class Deletion:
    """One deletion under way, as `deleting` opens it: what it was handed
    to remove, what went and what stayed, and the folders to sweep."""

    def __init__(
        self, who: str, root: Path, named: str, what: str, config_path: Path | None, listed: str = ""
    ) -> None:
        self.who = who
        self._listed = listed
        self.root = root
        self.named = named
        self.what = what
        self._config_path = config_path
        self._parents: set[str] = set()
        self._went = 0
        self._stayed: list[tuple[str, str]] = []
        self._locked = 0
        self._detail = ""
        #: The folders the sweep removed, once the deletion has ended.
        self.emptied: list[str] = []

    def file(self, relative: str, *, listed: change_list.Listed | None = None) -> Removal:
        """The file at `relative`, removed (remove_file). `listed` is how
        the list of what adding a library changed has it."""
        path = self._inside(relative)
        with self._listing(path, change_list.FILE, listed) as change:
            removal = remove_file(path)
            if removal.done:
                change.done(removal.size_bytes)
        return self._took(relative, removal)

    def _listing(self, path: Path, kind: str, listed: change_list.Listed | None):
        listed = listed or change_list.Listed()
        return change_list.making(
            listed.action, listed.kind or kind, path, became=listed.became, why=listed.why or self._listed
        )

    def tree(self, relative: str = "", *, listed: change_list.Listed | None = None) -> Removal:
        """The folder at `relative` - the root itself for "" - and all in
        it, removed (remove_tree). One that leaves nothing but files a
        filesystem keeps for a handle still open is remembered, to be
        removed once they close."""
        if self._config_path is None:
            raise ValueError("a folder's deletion needs config_path, to remember files still open")
        target = self._inside(relative)
        with self._listing(target, change_list.FOLDER, listed) as change:
            removal = remove_tree(
                target, naming=lambda inside: self.naming(_joined(relative, each) for each in inside)
            )
            if removal.done:
                change.done(removal.size_bytes)
            elif removal.size_bytes:
                change.in_part(removal.size_bytes)
        if removal.done and removal.locked:
            locked_leftovers.remember(self._config_path, target)
            self._locked += len(removal.locked)
        return self._took(relative, removal)

    def naming(self, relatives: Iterable[str]) -> None:
        """A line in the log for each file about to go, by its path inside
        the root: what a folder taken whole holds, and what a caller
        removes without naming it in its line before."""
        within = self.root.name or str(self.root)
        for relative in relatives:
            log.info("%s is deleting %s from %s", self.who, relative, within)

    def empty_folder(self, relative: str) -> Removal:
        """The folder at `relative`, removed while it is empty
        (remove_empty_folder)."""
        path = self._inside(relative)
        with self._listing(path, change_list.FOLDER, None) as change:
            removal = remove_empty_folder(path)
            if removal.done:
                change.done()
        return self._took(relative, removal)

    def made(self, went: int, stayed: Sequence[tuple[str, str]] = ()) -> None:
        """A removal the caller made its own way, counted as if handed
        over: `went` items removed, `stayed` (path, why) for each that
        was not."""
        self._went += went
        self._stayed.extend(stayed)

    def said(self, detail: str) -> None:
        """What the line after adds: what the caller knows once the
        removal is made."""
        self._detail = detail

    def _inside(self, relative: str) -> Path:
        if not relative:
            return self.root
        inside = PurePosixPath(relative)
        if inside.is_absolute() or ".." in inside.parts:
            raise ValueError(f"{relative!r} is not inside {self.root}")
        return self.root / relative

    def _took(self, relative: str, removal: Removal) -> Removal:
        if removal.done:
            self._went += 1
            parent = str(PurePosixPath(relative).parent) if relative else "."
            if relative and parent != ".":
                self._parents.add(parent)
        else:
            self._stayed.append((relative, removal.describe()))
        return removal

    def _end(self) -> None:
        """The line after, then the sweep."""
        detail = f": {self._detail}" if self._detail else ""
        if not self._stayed:
            still_open = f"; {self._locked} {_STILL_OPEN}" if self._locked else ""
            log.info("%s deleted %s%s%s", self.who, self.what, detail, still_open)
        else:
            where, why = self._stayed[0]
            problem = f"{where}: {why}" if where and where not in self.what else why
            if not self._went:
                more = f"; {self._detail}" if self._detail else ""
                log.warning("%s could not delete %s: %s%s", self.who, self.what, problem, more)
            else:
                log.warning("%s deleted %s, all but %d: %s", self.who, self.what, len(self._stayed), problem)
        self.emptied.extend(remove_emptied_folders(self.root, self._parents, self.who, self.named))
        self._parents.clear()


def _joined(folder: str, inside: str) -> str:
    """A path inside `folder` as a path inside the folder holding it."""
    return f"{folder}/{inside}" if folder else inside


@contextmanager
def deleting(
    who: str,
    root: Path,
    named: str,
    what: str | None = None,
    why: str = "",
    *,
    config_path: Path | None = None,
    listed: str = "",
) -> Iterator[Deletion]:
    """One deletion from under `root`, with the four rules every deletion
    keeps: a line in this log before the first file goes, saying `what`
    goes and `why`; one after, saying what went or what stopped it
    (`Deletion.said` adds the caller's detail); the folders it left empty
    removed, deepest first, up to `root` and never it, each a line naming
    `named`; and a folder left holding only files still open elsewhere
    remembered. The block hands the Deletion what to remove; leaving it -
    an exception too, which then goes on - writes the line after and
    sweeps. `what` defaults to `named`: the root itself. `listed` is why,
    in words for a person, on the list of what adding a library changed
    (change_list.py); no other deletion writes there.

    One deletion is what one line before can name: one thing, or the
    batch one step takes from one pack in one go."""
    going = Deletion(who, root, named, what or named, config_path, listed or why)
    log.info("%s is deleting %s%s", who, going.what, f": {why}" if why else "")
    try:
        yield going
    finally:
        going._end()
