"""The review after a library's first reading: what discovery found, laid out
for an admin to say whether the path was the right one before a day of indexing
- maybe the admin entered the wrong path, such as a subfolder of the whole
library.

Read from what discovery recorded: the packs and models it adopted, its stage's
skipped items and duration. Nothing here reads the share - but skipped_listing,
the page of everything the walk skips, which lists the share as it is now,
since the review names only ten.
"""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from omnichest3d import access_problems, library_db, library_folders
from omnichest3d.execution import reconcile
from omnichest3d.execution.library_import import stages_from_json
from omnichest3d.report.render import format_duration_coarse

#: How many packs the review picks out.
SAMPLE_SIZE = 10

#: The subpath hint. A path one level too deep reads each pack as a
#: category and each pack's subfolders as its packs, so most of its
#: "categories" hold one or two. Calibrated on a library of 1.2 million
#: files: at its own root 3% of its 59 categories hold two packs or fewer
#: (the median holds 36); at each of its 14 largest categories taken as a
#: root, 57% to 98% do (the median holds 1 or 2). Packs holding a single
#: model told nothing apart: 6% to 23% at every path. Below
#: SUBPATH_MIN_CATEGORIES a library is too small to have a shape.
SMALL_CATEGORY_PACKS = 2
SUBPATH_SHARE = 0.5
SUBPATH_MIN_CATEGORIES = 10


@dataclass(frozen=True)
class SkipKind:
    """One kind of entry the walk passes over (reconcile.SkipNote.kind),
    in words: what it is, and why it is not a pack - with what to do,
    where there is something to do."""

    one: str
    many: str
    why: str

    def counted(self, count: int) -> str:
        return f"{count:,} {self.one if count == 1 else self.many}"


#: Every kind, in the order the list gives them: the ones to act on first.
SKIP_KINDS: dict[str, SkipKind] = {
    reconcile.SKIP_FILE_IN_CATEGORY: SkipKind(
        "file in a category folder",
        "files in a category folder",
        "Only pack folders belong in a category folder. A file there is in no pack, so it is not in the "
        "library: put it into the pack it belongs to, or into a folder of its own inside the category, and "
        "Refresh library takes it in.",
    ),
    reconcile.SKIP_FILE_IN_LIBRARY: SkipKind(
        "file in the library's own folder",
        "files in the library's own folder",
        "Only category folders belong at the library's top. A file there is in no pack, so it is not in the "
        "library: a model there goes into a pack folder inside a category to be taken in. A note or a list "
        "can stay where it is.",
    ),
    reconcile.SKIP_ORPHANS: SkipKind(
        "orphan folder",
        "orphan folders",
        "Where an earlier run put files it could not place (_orphaned_ and a date). Never a pack: look "
        "through it and file what is wanted.",
    ),
    reconcile.SKIP_HIDDEN: SkipKind(
        "hidden folder",
        "hidden folders",
        "Its name starts with a dot, the mark of something not meant to be seen, such as a share's recycle "
        "bin (.Trash-1000). Never read as a category or a pack.",
    ),
    reconcile.SKIP_PREVIEWS: SkipKind(
        "preview folder",
        "preview folders",
        "The tool's own _img_ folder, where it writes the pictures it renders. Never a pack.",
    ),
    reconcile.SKIP_LINK: SkipKind(
        "link",
        "links",
        "A symbolic link, or a folder that leads outside the library. Never followed: everything the tool "
        "moves or deletes stays inside a library.",
    ),
    reconcile.SKIP_UNREADABLE: SkipKind(
        "entry that could not be read",
        "entries that could not be read",
        "The share would not show it, for the reason beside it, which is in the log too: usually its "
        "permissions. It is read again on every walk.",
    ),
    reconcile.SKIP_MACOS: SkipKind(
        "thing a Mac left",
        "things a Mac left",
        "Finder's .DS_Store, a ._ file or a __MACOSX folder, or a pack folder holding nothing else: no use on any "
        "other computer, and never a pack. Each is listed on the page that removes them, linked under the "
        "library once it is added.",
    ),
    reconcile.SKIP_UNNAMED: SkipKind(
        "folder whose name is not UTF-8",
        "folders whose names are not UTF-8",
        "A program using an older character set wrote its name, so the tool cannot read it as text: it is "
        "shown with \\x codes in place of the letters it cannot read. Rename the folder, and Refresh library "
        "takes it in.",
    ),
    reconcile.SKIP_OTHER: SkipKind("other entry", "other entries", "For the reason beside it."),
}


@dataclass(frozen=True)
class ReviewSummary:
    import_id: int
    packs: int
    models: int
    model_bytes: int
    #: How long discovery took, in words; None when it did not record both
    #: ends.
    took: str | None
    #: (category, packs, models, the models' bytes), every one, the
    #: largest first.
    categories: list[tuple[str, int, int, int]]
    #: Category -> the other libraries that already hold it, by name.
    held_elsewhere: dict[str, list[str]]
    skipped_count: int
    skipped: tuple[str, ...]
    #: What was skipped, counted by kind in words ("908 files in a
    #: category folder"), the most first; empty for a reading made before
    #: they were kept.
    skipped_kinds: tuple[str, ...]
    #: (name, path inside the library) of SAMPLE_SIZE packs picked out.
    sample: list[tuple[str, str]]
    #: How many categories hold SMALL_CATEGORY_PACKS packs or fewer.
    small_categories: int
    subpath_hint: str | None = None


def took(stage) -> str | None:
    """How long a stage took, in words; None when it did not record both
    ends."""
    if not stage.started_at or not stage.finished_at:
        return None
    seconds = (datetime.fromisoformat(stage.finished_at) - datetime.fromisoformat(stage.started_at)).total_seconds()
    return format_duration_coarse(max(0.0, seconds))


def subpath_hint(category_count: int, small_categories: int) -> str | None:
    """The sentence when the library's shape is a path one level too deep,
    or None."""
    if category_count < SUBPATH_MIN_CATEGORIES or small_categories <= category_count * SUBPATH_SHARE:
        return None
    return (
        f"This looks like a folder inside a library rather than a library: {small_categories:,} of its "
        f"{category_count:,} top-level folders hold only one or two packs each. A library's own folder holds "
        "categories of many packs each, so check that the path is not one level too deep."
    )


def summary(conn: sqlite3.Connection, library: library_folders.LibraryFolder, latest: sqlite3.Row) -> ReviewSummary:
    """What the review shows for `library`, whose import `latest` waits
    for it. The packs picked out are the same on every poll of the page:
    an order fixed by the import's id, not a fresh random draw."""
    # Every category, with its size; the totals are their sums, so the
    # line above the table and the table agree. At one library, 125 ms
    # for both, where the two queries before took 164 ms for less.
    by_category = conn.execute(
        """
        SELECT category, COUNT(*) AS packs, SUM(models) AS models, SUM(model_bytes) AS model_bytes FROM (
            SELECT COALESCE(p.category, '') AS category,
                   (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id) AS models,
                   (SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m WHERE m.pack_id = p.id) AS model_bytes
            FROM packs p WHERE p.folder_id = ?
        )
        GROUP BY category
        ORDER BY packs DESC, models DESC, category COLLATE NOCASE
        """,
        (library.id,),
    ).fetchall()
    categories = [(row["category"], row["packs"], row["models"], row["model_bytes"]) for row in by_category]
    others = {
        folder_id: categories
        for folder_id, categories in library_db.categories_by_library_folder(conn).items()
        if folder_id != library.id
    }
    labels = {other.id: other.label for other in library_folders.folders(conn)}
    held_elsewhere = {}
    for category, *_ in categories:
        holders = sorted(labels[folder_id] for folder_id, categories in others.items() if category in categories)
        if holders:
            held_elsewhere[category] = holders
    sample = [
        (row["display_name"], _inside(row["stl_out_path"], library))
        for row in conn.execute(
            "SELECT display_name, stl_out_path FROM packs WHERE folder_id = ? "
            "ORDER BY (id * 2654435761 + ?) % 4294967296 LIMIT ?",
            (library.id, latest["id"], SAMPLE_SIZE),
        )
    ]
    small = sum(1 for row in by_category if row["packs"] <= SMALL_CATEGORY_PACKS)
    discover = next(stage for stage in stages_from_json(latest["stages"]) if stage.key == "discover")
    return ReviewSummary(
        import_id=latest["id"],
        packs=sum(packs for _, packs, _, _ in categories),
        models=sum(models for _, _, models, _ in categories),
        model_bytes=sum(size for *_, size in categories),
        took=took(discover),
        categories=categories,
        held_elsewhere=held_elsewhere,
        skipped_count=discover.skipped_count,
        skipped=discover.skipped,
        skipped_kinds=tuple(_kind(kind).counted(count) for kind, count in discover.skipped_kinds),
        sample=sample,
        small_categories=small,
        subpath_hint=subpath_hint(len(by_category), small),
    )


def _inside(path: str, library: library_folders.LibraryFolder) -> str:
    root = str(library.path).rstrip("/") + "/"
    return path[len(root):] if path.startswith(root) else path


def _kind(kind: str) -> SkipKind:
    return SKIP_KINDS.get(kind, SKIP_KINDS[reconcile.SKIP_OTHER])


# --- everything the walk skips ---


@dataclass(frozen=True)
class SkippedGroup:
    kind: str
    words: SkipKind
    #: (folder inside the library, "" for its own folder; the entries in
    #: it, by name, each with its reason when it says more than the kind).
    by_folder: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    #: (extension, count) of the files among them, the most first.
    types: tuple[tuple[str, int], ...]

    @property
    def count(self) -> int:
        return sum(len(entries) for _, entries in self.by_folder)


@dataclass(frozen=True)
class SkippedListing:
    notes: tuple[reconcile.SkipNote, ...]
    groups: tuple[SkippedGroup, ...]
    seconds: float
    #: Why the library could not be walked at all, or None.
    unavailable: str | None = None

    @property
    def total(self) -> int:
        return len(self.notes)


#: The reasons a kind's name already says, so the list does not repeat
#: them beside every entry.
_SAID_BY_KIND = {"not a directory", "dot-prefixed", "generated preview folder", "orphan dump folder"}


def skipped_listing(
    library: library_folders.LibraryFolder, clock: Callable[[], float] = time.monotonic
) -> SkippedListing:
    """Everything the walk passes over in `library`, from its share as it
    is now: the same walk discovery and reconcile make
    (reconcile.walk_pack_dirs), two levels and no pack read, 8 s at a
    library of 1.2 million files. Not what a reading recorded - that is the
    review's count - so an entry dealt with on the share is gone from it at
    once."""
    started = clock()
    if not library.path.is_dir():
        return SkippedListing((), (), 0.0, unavailable=f"{library.path} is not there, or is not a folder.")
    _, notes = reconcile.walk_pack_dirs(library.path, access_problems.Tally())
    by_kind: dict[str, dict[str, list[tuple[str, str]]]] = {}
    types: dict[str, Counter] = {}
    for note in notes:
        folder, _, name = note.path.rpartition("/") if not note.category_level else ("", "", note.path)
        reason = "" if note.reason in _SAID_BY_KIND else note.reason
        by_kind.setdefault(note.kind, {}).setdefault(folder, []).append((name, reason))
        if note.kind in (reconcile.SKIP_FILE_IN_CATEGORY, reconcile.SKIP_FILE_IN_LIBRARY):
            extension = name.rsplit(".", 1)[1].lower() if "." in name.lstrip(".") else "no extension"
            types.setdefault(note.kind, Counter())[extension] += 1
    groups = tuple(
        SkippedGroup(
            kind=kind,
            words=words,
            by_folder=tuple(
                (folder, tuple(entries))
                for folder, entries in sorted(by_kind[kind].items(), key=lambda item: item[0].casefold())
            ),
            types=tuple(sorted(types.get(kind, Counter()).items(), key=lambda t: (-t[1], t[0]))),
        )
        for kind, words in SKIP_KINDS.items()
        if kind in by_kind
    )
    return SkippedListing(tuple(notes), groups, clock() - started)


def skipped_text(library: library_folders.LibraryFolder, listing: SkippedListing, when: str) -> str:
    """The list as a text file, one entry a line - what it is, a tab, its
    path inside the library - for a script or a spreadsheet."""
    lines = [
        f"# Skipped when “{library.label}” ({library.path}) is walked, listed {when}: {listing.total:,}",
        "# what it is<TAB>its path inside the library[<TAB>why, when the first column does not say]",
    ]
    for note in listing.notes:
        why = "" if note.reason in _SAID_BY_KIND else f"\t{note.reason}"
        lines.append(f"{_kind(note.kind).one}\t{note.path}{why}")
    return "\n".join(lines) + "\n"
