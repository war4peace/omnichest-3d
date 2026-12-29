"""A category given another name (architecture.md, "The Categories page").

A category is one name across the libraries, and in each the folder its
packs sit in, so its new name is that folder renamed once in every
library that has it, and the rows of the packs below it with it
(library_db.rename_category). No pack's own folder is touched, so a
category of two packs and one of three thousand are the same work to the
share. A folder in it that the tool has not read yet goes along, and
becomes a pack if its box was ticked (execution/new_folders.py).

**What cannot be written stays, and the rest goes ahead**. `look` asks
each library, for the pop-up, and the caller asks again when its button is
pressed. A rename writes in the library's own folder and nowhere else, so
that is the folder asked about.

**The new name is nobody else's.** Two categories becoming one is a merge,
which says whose packs join whose first (execution/merge_categories.py),
so a name another category has, or a folder with anything in it, is
refused here. Names are compared as Windows compares them
(category_folders.fold): the share is read from there.

**The folder, then the rows, and the folder back if the rows refuse**,
as every mover does (execution/recategorize.py). A server cut off
between the two would leave every pack of the category recorded where it
is not, and adopted anew by the next reading, so what is about to be
renamed is written down first (`FILENAME`), and `settle` brings the rows
to wherever the folder is found at the next start.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, deletions, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import category_folders, library_moves, new_folders
from omnichest3d.execution.category_folders import (
    Unread,
    alike,
    clear_choices,
    folders_not_read_yet,
    is_folder,
    its_packs,
    waiting_for,
)
from omnichest3d.paths import category_key, is_unsorted

logger = logging.getLogger(__name__)

#: The renames begun and not yet finished, beside the choice files.
FILENAME = "category_renames.json"

#: How many disks of an Unraid share can each show their own part of a
#: folder under its old name, one after the other.
_DISKS = 30


RenameRefused = category_folders.ChangeRefused


class AlreadyACategory(RenameRefused):
    """The name typed is another category's, so this is a merge into it
    (execution/merge_categories.py)."""


@dataclass(frozen=True)
class Part:
    """The category in one library that can be written."""

    folder_id: int
    label: str
    folder: Path
    packs: int
    #: Folders in it that are not packs to the tool yet.
    unread: tuple[str, ...] = ()


@dataclass(frozen=True)
class Found:
    """What renaming `category` would take along, whatever its new name."""

    category: str
    parts: tuple[Part, ...]
    #: A sentence for each library that keeps the old name, and why.
    stays: tuple[str, ...]
    hidden: bool
    #: What waits on the Import page for this category: downloads, then
    #: pack sets, by name. Nothing while a library keeps the old name.
    waiting: tuple[str, ...]
    #: Every other category, and what each library's folder holds.
    others: tuple[str, ...]
    roots: tuple[tuple[str, Path, tuple[str, ...]], ...]

    @property
    def packs(self) -> int:
        return sum(part.packs for part in self.parts)

    @property
    def unread(self) -> tuple[Unread, ...]:
        """Each folder not read yet."""
        return tuple(
            Unread(part.folder / name, self.category, part.label) for part in self.parts for name in part.unread
        )

    @property
    def can_go(self) -> bool:
        """Whether there is anything to rename: a library that can be
        written, or a hidden name no library has a pack in."""
        return bool(self.parts) or not self.stays


@dataclass(frozen=True)
class Renamed:
    """What a rename did."""

    old: str
    new: str
    #: Each library renamed, with its packs.
    done: tuple[tuple[str, int], ...] = ()
    stays: tuple[str, ...] = ()
    #: What lost its choice on the Import page.
    cleared: tuple[str, ...] = ()
    #: The folders that became packs.
    added: new_folders.Added = new_folders.Added()

    @property
    def packs(self) -> int:
        return sum(packs for _label, packs in self.done)

    @property
    def changed(self) -> bool:
        return bool(self.done) or not self.stays

    @property
    def names(self) -> tuple[str, ...]:
        """The categories that are not what they were."""
        return self.old, self.new

    def lines(self) -> list[str]:
        """What the page and the progress control say it did."""
        lines = []
        if self.changed:
            moved = f": {self.packs:,} {'pack' if self.packs == 1 else 'packs'} moved" if self.done else ""
            lines.append(f"Renamed “{self.old}” to “{self.new}”{moved}.")
        else:
            lines.append(f"“{self.old}” was not renamed.")
        return [*lines, *self.added.lines(), *self.stays]


def look(conn: sqlite3.Connection, config: Config, category: str) -> Found:
    """Everything the pop-up says before a new name is typed, asked of the
    shares now."""
    if is_unsorted(category):
        raise RenameRefused("“_UNSORTED” is for packs without a category, and keeps its name.")
    category_folders.refuse_after_a_cut_off_run(config)
    library_folders.sync(conn, config)
    key = category_key(category)
    spelled = [name for name in library_db.list_categories(conn) if category_key(name) == key]
    hidden = [name for name in library_db.list_hidden_categories(conn) if category_key(name) == key]
    category = min(spelled or hidden or [category])
    counts = library_db.packs_by_library_in_category(conn, category)

    parts: list[Part] = []
    stays: list[str] = []
    roots: list[tuple[str, Path, tuple[str, ...]]] = []
    for library in library_folders.folders(conn):
        packs = counts.pop(library.id, 0)
        keeps = f"{its_packs(packs)} in “{category}”"
        refused = library_folders.refusal(conn, library, consequence=keeps)
        if refused:
            # One holding none of it has nothing to keep.
            if packs:
                stays.append(refused.sentence or "")
            continue
        try:
            names = tuple(sorted(os.listdir(library.path)))
            folders = [name for name in names if category_key(name) == key and is_folder(library.path / name)]
        except OSError as exc:
            stays.append(
                f"“{library.label}” could not be read ({access_problems.describe(library.path, exc)}), so {keeps}."
            )
            continue
        roots.append((library.label, library.path, names))
        if not folders:
            if packs:
                stays.append(f"“{library.label}” has no folder “{category}” now, so {keeps}.")
            continue
        if len(folders) > 1:
            named = " and ".join(f"“{name}”" for name in folders)
            stays.append(f"“{library.label}” has it as {len(folders)} folders, {named}, so they keep their names.")
            continue
        if not os.access(library.path, os.W_OK | os.X_OK):
            stays.append(f"“{library.label}” cannot be written now, so {keeps}.")
            continue
        folder = library.path / folders[0]
        parts.append(Part(library.id, library.label, folder, packs, folders_not_read_yet(conn, folder)))
    elsewhere = sum(counts.values())
    if elsewhere:
        stays.append(
            f"{elsewhere:,} {'pack is' if elsewhere == 1 else 'packs are'} in no library, "
            f"so {'it stays' if elsewhere == 1 else 'they stay'} in “{category}”."
        )
    if not parts and not stays and not hidden:
        raise RenameRefused(f"There is no category “{category}” anymore.")
    waiting = () if stays else waiting_for(config, category)
    known_names = {*library_db.list_categories(conn), *library_db.list_hidden_categories(conn)}
    return Found(
        category=category,
        parts=tuple(parts),
        stays=tuple(stays),
        hidden=bool(hidden),
        waiting=waiting,
        others=tuple(sorted(name for name in known_names if category_key(name) != key)),
        roots=tuple(roots),
    )


def new_name(found: Found, typed: str) -> str | None:
    """The name `typed` gives the category, or None while it changes
    nothing. Raises RenameRefused for one it cannot have."""
    name = library_moves.refuse_bad_component(typed, what="category name", refuse=RenameRefused)
    if is_unsorted(name):
        raise RenameRefused("“_UNSORTED” is for packs without a category. Type another name.")
    if name == found.category and all(part.folder.name == name for part in found.parts):
        return None
    for other in found.others:
        if alike(other, name):
            raise AlreadyACategory(f"“{other}” is already a category.")
    for label, root, names in found.roots:
        for entry in names:
            if category_key(entry) == category_key(found.category) or not alike(entry, name):
                continue
            # An empty folder of exactly this name gives way to the rename.
            if entry != name or not _is_empty_folder(root / entry):
                raise RenameRefused(f"“{label}” already has a folder “{entry}”. Type another name.")
    return name


def _is_empty_folder(path: Path) -> bool:
    try:
        return is_folder(path) and not os.listdir(path)
    except OSError:
        return False


def rename(
    conn: sqlite3.Connection,
    config: Config,
    found: Found,
    new: str,
    *,
    add: Collection[Path] = (),
    cancel: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Renamed:
    """Give the category its new name in every library `found` can write,
    one after the other. `cancel` stops between two. Then each folder of
    `add`, those not read yet, becomes a pack."""
    old = found.category
    total = found.packs + len(add)
    to_add: list[new_folders.NewFolder] = []
    begun = [
        {"old": old, "new": new, "folder_id": part.folder_id, "from": str(part.folder), "to": str(_named(part, new))}
        for part in found.parts
    ]
    _write_down(config, [*_written_down(config), *begun])
    done: list[tuple[str, int]] = []
    stays = list(found.stays)
    unsettled: list[str] = []
    reached = 0
    for part in found.parts:
        if on_progress is not None:
            on_progress(reached, total)
        reached += part.packs
        its_own = [
            new_folders.NewFolder(part.folder_id, _named(part, new) / name)
            for name in part.unread
            if part.folder / name in add
        ]
        keeps = f"{its_packs(part.packs)} in “{old}”"
        if is_cancelled(cancel):
            stays.append(f"Stop was pressed before “{part.label}”, so {keeps}.")
            continue
        target = _named(part, new)
        if part.folder == target:
            to_add.extend(its_own)
            continue
        try:
            os.rename(part.folder, target)
        except OSError as exc:
            logger.exception("could not rename %s to %s", part.folder, target)
            why = access_problems.describe(part.folder, exc)
            stays.append(f"“{part.label}” could not be changed ({why}), so {keeps}.")
            continue
        try:
            packs, emptied = _rows_follow(conn, part.folder_id, old, new, part.folder, target)
        except Exception as exc:  # noqa: BLE001 - put the folder back whatever went wrong
            logger.exception("could not record %s as %s; putting the folder back", part.folder, target)
            if not _put_back(part.folder, target):
                unsettled.append(str(part.folder))
            stays.append(f"“{part.label}” could not be recorded ({exc}), so {keeps}.")
            continue
        done.append((part.label, packs))
        to_add.extend(its_own)
        if not emptied:
            stays.append(
                f"“{part.label}” still has a folder “{part.folder.name}” with what could not be moved. "
                "The Logs page says why."
            )
        logger.info("renamed the category %s to %s in %s: %d pack(s)", old, new, part.label, packs)
    if on_progress is not None:
        on_progress(found.packs, total)
    if not found.parts:
        library_db.hidden_category_follows(conn, old, new)
    cleared = clear_choices(conn, config, old, new)
    settled = [entry for entry in begun if entry["from"] not in unsettled]
    _write_down(config, [entry for entry in _written_down(config) if entry not in settled])
    added = new_folders.add(
        conn, config, to_add, cancel=cancel, reached=found.packs, total=total, on_progress=on_progress
    )
    return Renamed(old, new, tuple(done), tuple(stays), tuple(cleared), added)


def _named(part: Part, new: str) -> Path:
    return part.folder.with_name(new)


def _rows_follow(
    conn: sqlite3.Connection, folder_id: int, old: str, new: str, source: Path, target: Path
) -> tuple[int, bool]:
    """The rows of a category whose folder is at `target` now: how many
    packs followed, and whether nothing is left at `source`."""
    left = _bring_the_rest(source, target)
    packs = library_db.rename_category(
        conn,
        folder_id,
        old=old,
        new=new,
        old_path=str(source),
        new_path=str(target),
        # A pack in both places is recorded at the new one.
        left=[name for name in left if not os.path.lexists(target / name)],
    )
    return packs, not left


def _bring_the_rest(source: Path, target: Path) -> list[str]:
    """What the share still shows under the old name, brought to the new
    one; the names of what would not come.

    An Unraid share can hold one folder on several disks, and show
    another disk's part under the old name once the first has gone. A
    pack split so is joined under the new name, and a file both disks
    hold is removed once (deletions.remove_left_behind)."""
    for _ in range(_DISKS):
        if not os.path.lexists(source) or _same_folder(source, target):
            return []
        moved = False
        for name in sorted(os.listdir(source)):
            try:
                if os.path.lexists(target / name):
                    moved = deletions.remove_left_behind(source / name, target / name).gone or moved
                else:
                    os.rename(source / name, target / name)
                    moved = True
            except OSError as exc:
                access_problems.report(source / name, exc, doing="rename")
        try:
            source.rmdir()
            moved = True
        except OSError as exc:
            access_problems.report(source, exc, doing="remove")
        if not moved:
            break
    return sorted(os.listdir(source)) if os.path.lexists(source) else []


def _same_folder(one: Path, other: Path) -> bool:
    """One folder under two spellings, where the share takes them for one."""
    try:
        return one.samefile(other)
    except OSError:
        return False


def _put_back(source: Path, target: Path) -> bool:
    """Whether the folder has its old name again. One that has not is
    still written down, and the next start settles it."""
    try:
        if os.path.lexists(source) and not _same_folder(source, target):
            return not _bring_the_rest(target, source)
        os.rename(target, source)
        return True
    except OSError:
        logger.exception("could not put %s back to %s", target, source)
        return False


# --- a rename a restart cut off ---


#: What each entry holds (category_folders.written_down).
_ENTRY = {"old": str, "new": str, "folder_id": int, "from": str, "to": str}


def _written_down(config: Config) -> list[dict]:
    return category_folders.written_down(config.config_path / FILENAME, _ENTRY)


def _write_down(config: Config, entries: list[dict]) -> None:
    category_folders.write_down(config.config_path / FILENAME, entries)


def settle(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Finish what a restart cut off, library by library: rows whose
    folder has its new name follow it, and a folder the rename had not
    reached keeps the old one. Nothing is renamed that was not. Returns
    what was finished, in words, for the log.

    A library that is not there is asked again at the next start: an
    unmounted share shows neither folder."""
    entries = _written_down(config)
    if not entries:
        return []
    finished: list[str] = []
    unknown: list[dict] = []
    for entry in entries:
        source, target = Path(entry["from"]), Path(entry["to"])
        reached = is_folder(target) and not (is_folder(source) and _is_empty_folder(target))
        if not reached:
            if not is_folder(source):
                unknown.append(entry)
            continue
        if source != target and _same_folder(source, target) and target.name not in os.listdir(target.parent):
            continue
        try:
            packs, _emptied = _rows_follow(conn, entry["folder_id"], entry["old"], entry["new"], source, target)
        except Exception:  # noqa: BLE001 - the server starts whatever this finds
            logger.exception("could not finish the rename of %s to %s", source, target)
            unknown.append(entry)
            continue
        if packs:
            finished.append(f"the rename of the category {source} to “{entry['new']}”, {packs} pack(s)")
    for old, new in dict.fromkeys((entry["old"], entry["new"]) for entry in entries if entry not in unknown):
        clear_choices(conn, config, old, new)
    _write_down(config, unknown)
    return finished

