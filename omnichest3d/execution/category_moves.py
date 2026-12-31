"""Whole categories moved to another library: what each library has of them.

A category is a folder, so the packs of a category are those that the database
has in it and the folders in it that no reading has seen yet. The first are
known at once; the second are asked of the shares, one listing for each category
folder. What a move does with both is plan_move.py's and move_packs.py's: a
folder that is no pack yet is read first, and then moves as a pack.

A category folder that a move empties is removed, except `_UNSORTED`, which a
library keeps for the packs without a category.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, library_db, library_folders
from omnichest3d.execution import move_packs
from omnichest3d.execution.category_folders import is_folder
from omnichest3d.execution.plan_move import Going, MoveRefused, Report, UnreadFolder, each
from omnichest3d.execution.reconcile import packs_in_category
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.paths import category_key, is_unsorted


@dataclass(frozen=True)
class Origin:
    """A library that can give packs of the categories."""

    id: int
    label: str
    packs: tuple[int, ...]
    folders: tuple[UnreadFolder, ...]

    @property
    def count(self) -> int:
        return len(self.packs) + len(self.folders)


@dataclass(frozen=True)
class Found:
    #: By their labels.
    origins: tuple[Origin, ...]
    #: The packs of a library that can give none now, or of no library. A plan
    #: says why each of them stays.
    kept: tuple[int, ...]


def packs_of(conn: sqlite3.Connection, categories: Sequence[str]) -> dict[int | None, list[int]]:
    """The packs of the categories, by the library each is in. Those that a
    move in the line takes already are not among them: no list shows them."""
    in_line = {pack.pack_id for pack in library_db.packs_in_line(conn)}
    found: dict[int | None, list[int]] = defaultdict(list)
    for row in library_db.packs_in_categories(conn, categories):
        if row["id"] not in in_line:
            found[row["folder_id"]].append(row["id"])
    return found


def look(conn: sqlite3.Connection, categories: Sequence[str], to: LibraryFolder, report: Report) -> Found:
    """What each library but `to` has of the categories. Raises MoveRefused
    for one that cannot be read, with a sentence."""
    packs = packs_of(conn, categories)
    in_line = {pack.to_read for pack in library_db.packs_in_line(conn)}
    keys = {category_key(name) for name in categories}
    giving: list[LibraryFolder] = []
    kept = packs.pop(None, [])
    packs.pop(to.id, None)
    folders: list[tuple[LibraryFolder, Path, Collection[str]]] = []
    for library in sorted(library_folders.folders(conn), key=lambda one: one.label.casefold()):
        if library.id == to.id:
            continue
        if library.forgotten_at is not None or move_packs.cannot_give(conn, library) is not None:
            kept += packs.get(library.id, [])
            continue
        giving.append(library)
        try:
            names = sorted(name for name in os.listdir(library.path) if category_key(name) in keys)
        except OSError as exc:
            raise MoveRefused(f"“{library.label}” cannot be read: {exc.strerror}.") from exc
        for name in names:
            folder = library.path / name
            if is_folder(folder):
                folders.append((library, folder, library_db.pack_names_below(conn, str(folder))))

    def unread(one: tuple[LibraryFolder, Path, Collection[str]]) -> list[Path]:
        _library, folder, known = one
        return packs_in_category(folder, access_problems.Tally(), but=known)[0]

    found = each(report, folders, unread, "Checking category folders", "Checking the category folder…")
    new: dict[int, list[UnreadFolder]] = defaultdict(list)
    for (library, _folder, _known), its in zip(folders, found, strict=True):
        new[library.id] += [UnreadFolder(library.id, path) for path in its if str(path) not in in_line]
    origins = [
        Origin(library.id, library.label, tuple(packs.get(library.id, ())), tuple(new[library.id]))
        for library in giving
    ]
    return Found(tuple(one for one in origins if one.count), tuple(kept))


def emptied(going: Iterable[Going]) -> list[tuple[int, str]]:
    """The category folders that packs leave, each by its library and its name
    there: what a move of whole categories removes once they are empty."""
    folders = {(pack.from_folder_id, pack.path.parent.name) for pack in going}
    return sorted(one for one in folders if not is_unsorted(one[1]))
