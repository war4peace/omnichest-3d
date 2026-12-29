"""What a folder holds, before it is added as a library: its categories,
its packs, and what would be left out, from the names alone.

The library is added with one press and nothing stops for a review, so
what the review said after a reading is said here before it: that the
folder is not sorted into categories and packs, or that the path is one
level too deep. What is a category and what is a pack is the reading's own
answer (execution/reconcile.py's categories_in and packs_in_category),
never a second one. No file is opened and no row is written.

A page waits for it, so it stops at SECONDS and says that it did: the
counts are then the least there is.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, library_folders
from omnichest3d.constants import ARCHIVE_EXTS, MODEL_EXTS
from omnichest3d.execution import import_review, reconcile

#: How long a page waits for the check.
SECONDS = 20.0
#: The most files outside any pack the page names.
SHOWN = 200
#: How many of the folder's own folders the *not sorted* case draws.
EXAMPLES = 2

#: What would be in a pack, had the folder been sorted.
_CONTENT_EXTS = frozenset(MODEL_EXTS) | frozenset(ARCHIVE_EXTS)


@dataclass(frozen=True)
class FolderCheck:
    path: str
    #: (category, how many packs it holds), as the folder lists them.
    categories: tuple[tuple[str, int], ...]
    #: Files in no pack, in the folder itself or in a category: how many,
    #: and the first SHOWN of them.
    outside: int
    outside_shown: tuple[str, ...]
    #: How many categories hold models or archives directly, and how many
    #: of those files are in the folder itself.
    holding_files: int
    loose_files: int
    #: (folder, a file directly in it), EXAMPLES of them.
    examples: tuple[tuple[str, str], ...]
    #: Folders that could not be read.
    unreadable: tuple[str, ...]
    read_only: bool
    #: It stopped at SECONDS: every count is the least there is.
    partial: bool

    @property
    def packs(self) -> int:
        return sum(packs for _, packs in self.categories)

    @property
    def above(self) -> str:
        """The folder it is in: the library, when what was chosen is one
        of its categories."""
        return str(Path(self.path).parent)

    @property
    def unsorted(self) -> bool:
        """Its models are where categories and packs should be: most of
        its folders hold them directly, or no pack was found and there
        are such files."""
        if self.holding_files * 2 > len(self.categories):
            return True
        return not self.packs and bool(self.holding_files or self.loose_files)

    @property
    def small_categories(self) -> int:
        return sum(1 for _, packs in self.categories if packs <= import_review.SMALL_CATEGORY_PACKS)

    @property
    def too_deep(self) -> bool:
        """The shape of a path one level too deep, as the review's hint
        tells it (import_review.subpath_hint)."""
        return not self.unsorted and import_review.subpath_hint(len(self.categories), self.small_categories) is not None

    @property
    def empty(self) -> bool:
        return not (self.categories or self.outside or self.unreadable or self.partial)

    @property
    def can_add(self) -> bool:
        return not self.unsorted


def _is_content(name: str) -> bool:
    return os.path.splitext(name)[1].lower().lstrip(".") in _CONTENT_EXTS


def check(path: Path, clock: Callable[[], float] = time.monotonic) -> FolderCheck:
    """Look at `path`, which library_folders.checked_path let through. An
    OSError for a folder that has gone since."""
    ends = clock() + SECONDS

    def late() -> bool:
        return clock() >= ends

    tally = access_problems.Tally()
    categories: list[tuple[str, int]] = []
    outside: list[str] = []
    count = holding = loose = 0
    examples: list[tuple[str, str]] = []
    unreadable: list[str] = []
    partial = False

    def leave_out(note: reconcile.SkipNote) -> None:
        nonlocal count
        if note.kind in (reconcile.SKIP_FILE_IN_LIBRARY, reconcile.SKIP_FILE_IN_CATEGORY):
            count += 1
            if len(outside) < SHOWN:
                outside.append(note.path)
        elif note.kind in (reconcile.SKIP_UNREADABLE, reconcile.SKIP_UNNAMED):
            unreadable.append(note.path)

    for entry, note in reconcile.categories_in(path, tally):
        if late():
            partial = True
            break
        if note is not None:
            leave_out(note)
            loose += note.kind == reconcile.SKIP_FILE_IN_LIBRARY and _is_content(note.path)
            continue
        packs, notes = reconcile.packs_in_category(entry, tally, until=late)
        for one in notes:
            leave_out(one)
        content = next((n.path for n in notes if n.kind == reconcile.SKIP_FILE_IN_CATEGORY and _is_content(n.path)), "")
        if content:
            holding += 1
            if len(examples) < EXAMPLES:
                examples.append((entry.name, content.partition("/")[2]))
        if not any(n.category_level for n in notes):  # one that could not be listed is no category
            categories.append((entry.name, len(packs)))
    return FolderCheck(
        path=str(path),
        categories=tuple(categories),
        outside=count,
        outside_shown=tuple(outside),
        holding_files=holding,
        loose_files=loose,
        examples=tuple(examples),
        unreadable=tuple(unreadable),
        read_only=library_folders.is_read_only(path),
        partial=partial or late(),
    )
