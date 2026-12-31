"""Several packs become ONE pack: the vendor split a product across
downloads, and this puts it back together (architecture.md, "Merging
several packs into one").

WHY IT CANNOT BE AUTOMATIC, which is the whole reason it is an admin
action rather than a rule. One library holds five packs whose names all
say "Michael Jameson". Four are one product - the one-piece cut, the
medium cuts, the big-printer cut, and a separate download holding only
the vendor's photographs. The fifth, "Michael Jameson Thriller by
Creative Gate MB", is a different sculpture by a different creator.
Every string signal that groups the four also groups the fifth, and
telling them apart means looking at the renders. So the tool provides
the operation and a person provides the judgement.

WHAT "MERGE" MEANS HERE. The folder name the admin types becomes a new
pack, and each merged pack becomes a SUBFOLDER inside it, keeping its
own name:

    Fantasy/Warden Michael Jameson Sculpture/
        One Piece/...
        Images/...
        Medium Cuts/...

The old packs stop being packs. That is not one option among several -
it is the only shape the library's own invariant allows. A pack folder
sits EXACTLY two levels below its library's root (see
paths.pack_folder_within_library and reconcile's iter_pack_dirs), so
leaving four pack rows at three levels would make them invisible to
reconcile's walk while a fifth row got adopted for the folder above,
owning the same models a second time. Nothing would report an error.

WHAT IT KEEPS. Every model row is re-POINTED rather than re-created, so
`models.id` survives and with it every thumbnail, printed status and
printer assignment - see library_db.merge_packs for why the order of
operations is load-bearing. Pack-level favourites and wishlist marks,
tags, and partial-extraction records come across too.

WHAT IT COSTS, stated up front because the confirmation page has to say
it: this is a one-way door. Undoing a merge by hand means moving the
subfolders back out and letting reconcile re-adopt them, which loses
exactly what the merge was careful to keep. Everything is validated
before the first folder moves, and a failure mid-move puts back what it
already moved, but there is no unmerge.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Sequence

from omnichest3d import access_problems, library_db, library_folders, library_permissions, previews_folder
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import covers, in_hand, library_moves
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import cut_off, read_current_run_pointer, read_run_meta, write_run_meta
from omnichest3d.execution.signatures import manifest_hash_from_entries
from omnichest3d.library_db import handover
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import is_unsorted, pack_folder_within_library

logger = logging.getLogger(__name__)

MIN_PACKS_TO_MERGE = 2

# Filesystems this runs on cap a single component at 255 bytes, and the
# admin types this one by hand.
class MergeRefused(library_moves.MoveRefused):
    """The merge cannot proceed, with a message written for the admin who
    typed the form. Raised by plan_merge before anything moves, and by
    apply_merge only on the checks it deliberately repeats."""


@dataclass(frozen=True)
class MergeSource:
    """One pack about to stop being a pack."""

    pack_id: int
    display_name: str
    folder: Path
    category: str
    # What it will be called INSIDE the merged pack. Normally its own
    # folder name; suffixed only when two selected packs from different
    # categories share one. "" for a pack whose files go in the merged
    # pack itself (`at_root`).
    subfolder: str
    model_count: int
    thumbnail_count: int
    missing_file_count: int
    pack_mark_count: int
    cover_relative_path: str | None
    cover_source: str | None
    #: Its files go in the merged pack itself, beside the other packs'
    #: folders, rather than in a folder of their own: a pack set's model
    #: file that came without an archive.
    at_root: bool = False

    @property
    def cover_is_admin_chosen(self) -> bool:
        return self.cover_source == covers.COVER_SOURCE_ADMIN

    def inside(self, relative_path: str) -> str:
        """A path inside this pack, as the merged pack will know it."""
        return f"{self.subfolder}/{relative_path}" if self.subfolder else relative_path


@dataclass
class MergePlan:
    """Everything the merge will do, computed before it does any of it,
    so the confirmation page shows the real thing rather than a
    description of it."""

    category: str
    folder_name: str
    destination: Path
    category_is_new: bool
    sources: list[MergeSource]
    #: The library every source is in, and the merged pack will be: its id,
    #: for the merged pack's unit_id, and its path, which destination is
    #: under.
    folder_id: int
    library_root: Path
    #: A pack set's: its packs were put in `_UNSORTED` by the run that
    #: merges them, so whether that is hidden says nothing about them.
    just_imported: bool = False
    # Things that are fine but worth seeing before pressing OK.
    notes: list[str] = field(default_factory=list)

    @property
    def model_count(self) -> int:
        return sum(source.model_count for source in self.sources)

    @property
    def thumbnail_count(self) -> int:
        return sum(source.thumbnail_count for source in self.sources)

    @property
    def carried_cover(self) -> MergeSource | None:
        """The one admin-chosen cover to carry across, if there is
        exactly one. Two would be a choice this code has no basis to
        make, so in that case nobody's is carried and detection runs on
        the merged pack like it would on any other."""
        chosen = [source for source in self.sources if source.cover_is_admin_chosen]
        return chosen[0] if len(chosen) == 1 else None


@dataclass
class MergeResult:
    pack_id: int
    run_id: str
    destination: Path
    display_name: str
    packs_merged: int
    counts: library_db.MergeCounts
    cover_source: str | None


def _refuse_bad_component(name: str, *, what: str) -> str:
    """The library's rule for a typed path component, raising merge's own
    exception so the message a merge shows still names a merge. The rule
    itself lives in execution/library_moves.py, because a rename and a
    recategorize have to enforce exactly the same one."""
    return library_moves.refuse_bad_component(name, what=what, refuse=MergeRefused)


def list_categories(stl_out_root: Path) -> list[str]:
    """The categories that exist, read off the filesystem.

    Off the FILESYSTEM and not out of `tags`, because the filesystem is
    where a category actually is: architecture.md's
    "Categorization" makes the category the thing that decides the folder, and a
    TAG is not a category and never becomes one - it is attached to the
    pack and is never a path. Reading `tags` here would offer the admin
    a list of labels beside a library with 59 real category folders in
    it.
    """
    if not stl_out_root.is_dir():
        return []
    names = []
    for entry in stl_out_root.iterdir():
        if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith("."):
            if entry.name != IMG_FOLDER_NAME:
                names.append(entry.name)
    return sorted(names, key=str.casefold)


def suggest_folder_name(display_names: Sequence[str]) -> str:
    """A default for the form: the longest run of words that appears in
    EVERY selected name.

    Only a suggestion - the admin overwrites it freely. It exists
    because the case this feature was built for has an obvious answer
    that is tedious to retype, and because the obvious implementation
    gets that case wrong. A common PREFIX finds nothing across

        Warden Michael Jameson Sculpture (One Piece)
        Michael Jameson Sculpture Medium Cuts (Saturn Size)
        Michael Jameson Sculpture Full Piece (Big Printers)
        Warden Michael Jameson Sculpture (Images)

    because two of the four start with the vendor and two start with the
    product. A common word RUN finds "Michael Jameson Sculpture", which
    is the answer. The same shape is what makes these packs findable at
    all: the vendor's convention is one download per variant, so the
    product name is the part they share and the variant is the part
    they do not.

    Matched case-insensitively on word boundaries, so "Sculpture" and
    "sculpture" are the same word, and returned in the first pack's own
    casing.
    """
    if not display_names:
        return ""
    words = display_names[0].split()
    others = [name.casefold().split() for name in display_names[1:]]

    def contains(haystack: list[str], needle: list[str]) -> bool:
        return any(
            haystack[i : i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1)
        )

    for length in range(len(words), 0, -1):
        for start in range(len(words) - length + 1):
            run = words[start : start + length]
            folded = [word.casefold() for word in run]
            if all(contains(other, folded) for other in others):
                candidate = " ".join(run).strip(" -–—_&,.([{").strip()
                if len(candidate) >= 3:
                    return candidate
    return display_names[0]


def _subfolder_names(rows: Sequence[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """(folder name, category) per pack -> the name each gets inside the
    merged pack, plus a note for any that had to be changed.

    Two packs in DIFFERENT categories can legitimately have the same
    folder name - `stl_out_path` is unique, `Fantasy/Dragon` and
    `Games/Dragon` are not the same path. Inside one pack they would be,
    so the later one takes its category as a suffix. Reported rather
    than done quietly: the admin sees the real subfolder names on the
    confirmation page before anything moves.
    """
    used: set[str] = set()
    names: list[str] = []
    notes: list[str] = []
    for folder_name, category in rows:
        candidate = folder_name
        if candidate in used:
            candidate = f"{folder_name} ({category})"
            suffix = 2
            while candidate in used:
                candidate = f"{folder_name} ({category}) {suffix}"
                suffix += 1
            notes.append(f"“{folder_name}” appears twice: the second becomes “{candidate}”")
        used.add(candidate)
        names.append(candidate)
    return names, notes


def _at_the_root(folders: Sequence[Path], subfolders: list[str], wanted: list[bool]) -> tuple[list[bool], list[str]]:
    """Which of the packs `wanted` at the merged pack's root can go
    there, plus a note for any that cannot.

    One whose file or folder is called what something already at the
    root is - another pack's folder, or a file another of these brought,
    compared ignoring letter case as Windows sees the share - keeps a
    folder of its own instead: nothing in the merged pack is renamed, and
    nothing is put in a folder that was another pack's. Two `_img_`
    folders are a clash too; the merged pack draws its previews again."""
    taken = {name.casefold() for name, root in zip(subfolders, wanted, strict=True) if not root}
    placed: list[bool] = []
    notes: list[str] = []
    for folder, root in zip(folders, wanted, strict=True):
        if not root:
            placed.append(False)
            continue
        names = sorted(child.name for child in folder.iterdir())
        clash = next((name for name in names if name.casefold() in taken), None)
        if clash is not None:
            notes.append(f"“{clash}” is already in the merged pack, so “{folder.name}” keeps a folder of its own")
            placed.append(False)
            continue
        taken |= {name.casefold() for name in names}
        placed.append(True)
    return placed, notes


def plan_hand_merge(
    conn, config: Config, *, pack_ids: Sequence[int], category: str, folder_name: str
) -> MergePlan:
    """plan_merge for the packs an admin merges by hand, which cannot take
    a pack that has a category into `_UNSORTED`. A pack set goes there
    when its import gave it no category."""
    plan = plan_merge(conn, config, pack_ids=pack_ids, category=category, folder_name=folder_name)
    if not all(is_unsorted(source.category) for source in plan.sources):
        library_moves.refuse_unsorted(plan.category, refuse=MergeRefused)
    return plan


def plan_merge(
    conn,
    config: Config,
    *,
    pack_ids: Sequence[int],
    category: str,
    folder_name: str,
    at_root: Collection[int] = (),
    just_imported: bool = False,
) -> MergePlan:
    """Validate everything and describe the result. Touches nothing.

    Within one library: every pack must be in the same one, which must be
    writable now, and the merged pack is made there. Packs of two
    libraries are moved to one library first (execution/move_packs.py).

    `at_root` are the packs whose files go in the merged pack itself rather
    than in a folder of their own - a pack set's model files that came
    without an archive; a hand merge has none. One whose names are taken
    there keeps its folder (_at_the_root)."""
    ordered_ids: list[int] = []
    for pack_id in pack_ids:
        if pack_id not in ordered_ids:
            ordered_ids.append(pack_id)
    if len(ordered_ids) < MIN_PACKS_TO_MERGE:
        raise MergeRefused(f"select at least {MIN_PACKS_TO_MERGE} packs to merge")

    category = _refuse_bad_component(category, what="category name")
    folder_name = _refuse_bad_component(folder_name, what="pack folder name")
    library_folders.sync(conn, config)

    rows = []
    for pack_id in ordered_ids:
        row = library_db.get_pack(conn, pack_id)
        if row is None:
            raise MergeRefused(f"pack {pack_id} is no longer in the library")
        rows.append(row)

    library = library_of_merge(conn, rows)
    stl_out_root = library.path
    destination = stl_out_root / category / folder_name

    folders: list[Path] = []
    for row in rows:
        try:
            folder = pack_folder_within_library(row["stl_out_path"], stl_out_root, action="merge")
        except RuntimeError as e:
            raise MergeRefused(str(e)) from e
        if not folder.is_dir():
            raise MergeRefused(
                f"“{row['display_name']}” is recorded at {folder}, which is not on disk. "
                f"Refresh the library before merging"
            )
        folders.append(folder)

    if destination.exists():
        raise MergeRefused(f"{destination} already exists. Choose another name.")
    if library_db.find_pack_by_stl_out_path(conn, str(destination)) is not None:
        raise MergeRefused(
            f"a pack row already claims {destination} even though nothing is there. "
            f"Refresh the library before merging"
        )

    subfolders, notes = _subfolder_names([(folder.name, folder.parent.name) for folder in folders])
    try:
        rooted, root_notes = _at_the_root(folders, subfolders, [row["id"] in at_root for row in rows])
    except OSError as e:
        where = e.filename or destination.parent
        raise MergeRefused(f"could not read {where}: {access_problems.describe(where, e)}") from e
    notes.extend(root_notes)

    sources = _sources(
        conn,
        [
            (row, folder, "" if root else subfolder)
            for row, folder, subfolder, root in zip(rows, folders, subfolders, rooted, strict=True)
        ],
    )

    source_categories = sorted({source.category for source in sources})
    if len(source_categories) > 1:
        notes.append(
            "the selected packs come from " + ", ".join(f"“{c}”" for c in source_categories)
            + f"; the merged pack lands in “{category}”"
        )
    elif source_categories and source_categories[0] != category:
        notes.append(f"moving out of “{source_categories[0]}” into “{category}”")

    plan = MergePlan(
        category=category,
        folder_name=folder_name,
        destination=destination,
        category_is_new=not (stl_out_root / category).is_dir(),
        sources=sources,
        notes=notes,
        folder_id=library.id,
        library_root=stl_out_root,
        just_imported=just_imported,
    )
    if plan.category_is_new:
        plan.notes.append(f"“{category}” is a new category folder and will be created")

    # The merged pack is hidden when any of them was, by its own mark or
    # its category's.
    among = set(handover.hidden_among(conn, ordered_ids, None if just_imported else category))
    hidden = [row["display_name"] for row in rows if row["id"] in among]
    if len(hidden) == 1:
        plan.notes.append(f"“{hidden[0]}” is hidden, so the merged pack is hidden too")
    elif hidden:
        plan.notes.append(f"{len(hidden)} of these packs are hidden, so the merged pack is hidden too")

    admin_covers = [source for source in sources if source.cover_is_admin_chosen]
    if len(admin_covers) > 1:
        plan.notes.append(
            f"{len(admin_covers)} of these packs have an admin-chosen cover: "
            f"none is carried over, and the merged pack detects its own"
        )
    return plan


def _sources(conn, packs: Sequence[tuple[sqlite3.Row, Path, str]]) -> list[MergeSource]:
    """Each pack's row, its folder, and the folder it gets in the merged
    pack, "" for one whose files go in the pack itself."""
    stats = library_db.pack_merge_stats(conn, [row["id"] for row, _folder, _subfolder in packs])
    return [
        MergeSource(
            pack_id=row["id"],
            display_name=row["display_name"],
            folder=folder,
            category=folder.parent.name,
            subfolder=subfolder,
            model_count=stats[row["id"]]["model_count"],
            thumbnail_count=stats[row["id"]]["thumbnail_count"],
            missing_file_count=stats[row["id"]]["missing_file_count"],
            pack_mark_count=stats[row["id"]]["pack_mark_count"],
            cover_relative_path=stats[row["id"]]["cover_relative_path"],
            cover_source=stats[row["id"]]["cover_source"],
            at_root=not subfolder,
        )
        for row, folder, subfolder in packs
    ]


#: The sentence a selection across libraries is refused with, on the
#: merge form.
ACROSS_LIBRARIES = (
    "Packs from different libraries cannot be merged. Move the packs to one library first, with “Move to library…”."
)


def library_of_merge(conn, rows: Sequence) -> library_folders.LibraryFolder:
    """The one library every pack in `rows` is in, when it can be written
    now; MergeRefused with the sentence otherwise. The merge form asks it
    before showing the form, so a refusal is the first thing said."""
    libraries = {}
    for row in rows:
        try:
            library = library_folders.library_of(conn, row)
        except RuntimeError as e:
            raise MergeRefused(str(e)) from e
        libraries[library.id] = library
    if len(libraries) > 1:
        raise MergeRefused(ACROSS_LIBRARIES)
    (library,) = libraries.values()
    refused = library_folders.refusal(conn, library, "merged")
    if refused:
        raise MergeRefused(refused.sentence)
    return library


def _merged_unit_id(relative_path: str, folder_id: int) -> str:
    """Deterministic on the destination's path relative to the library
    root, for the reason reconcile's _adopted_unit_id is: the library
    root can be mapped to another path, and an id made from the path
    inside the library survives that. The "merged-" prefix keeps this
    namespace disjoint from a real discovery unit_id (a bare 40-hex
    sha1) and from an adopted one, so the tidy-up of a cut-off run never
    reaches a merged row. And keyed on the library the same way
    _adopted_unit_id is: library 1 keeps today's ids, every other hashes
    `"<id>:" + path`.
    """
    keyed = relative_path if folder_id == 1 else f"{folder_id}:{relative_path}"
    return f"merged-{hashlib.sha1(keyed.encode('utf-8')).hexdigest()}"


def _fold_print_technology(values: Sequence[str | None]) -> str | None:
    """resin + fdm is 'both'; anything plus NULL is just the anything.

    A NULL means "not established", not "neither", so it must not drag
    an established value back to unknown - and it must not invent
    'both' either.
    """
    known = {value for value in values if value}
    if not known:
        return None
    if known == {"resin"} or known == {"fdm"} or known == {"both"}:
        return known.pop()
    return "both"


def _fold_source_names(rows: Sequence) -> str:
    """Every merged pack's source archive names, in order, deduplicated.

    Kept because it is the only surviving record of which downloads the
    merged pack came from - `source_hash` cannot be (see
    library_db.merge_packs).
    """
    names: list[str] = []
    for row in rows:
        try:
            parsed = json.loads(row["source_names"])
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, list):
            for name in parsed:
                if isinstance(name, str) and name not in names:
                    names.append(name)
    return json.dumps(names)


def _remove_emptied(folder: Path) -> None:
    """The folder of a pack whose files went in the merged pack itself,
    empty now. Never a reason for the merge to fail: what is left is an
    empty folder, which the log names."""
    try:
        folder.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("merged the files of %s, but could not remove the folder they left", folder, exc_info=True)


def _roll_back(
    moved: list[tuple[Path, Path]], destination: Path | None, created_category: Path | None, config_path: Path
) -> None:
    for original, current in reversed(moved):
        try:
            library_moves.move(current, original, config_path)
        except OSError:
            logger.exception("could not put %s back at %s; the library needs a look", current, original)
    for folder in (destination, created_category):
        library_moves.prune_if_empty(folder)


#: The folder of the config folder a merge is written down in while it is
#: made (execution/in_hand.py), and what each entry holds.
IN_HAND = "merges_in_hand"
_ENTRY = {
    "to": str,
    "made_category": bool,
    # Each pack's id, its folder, and the folder it gets in the merged pack.
    "packs": list,
    # Each folder or file that moves, and where to.
    "moves": list,
    "merged_by": (int, type(None)),
    "run": str,
    "just_imported": bool,
}


def _moves(plan: MergePlan) -> list[tuple[Path, Path]]:
    """Every move of the merge, in order: a pack's folder, or, for one
    whose files go in the merged pack itself, what it holds, one by one.
    The folder that one leaves is removed once the merge is recorded, and
    is where a roll-back puts them."""
    moves = []
    for source in plan.sources:
        if source.at_root:
            moves += [(child, plan.destination / child.name) for child in sorted(source.folder.iterdir())]
        else:
            moves.append((source.folder, plan.destination / source.subfolder))
    return moves


def apply_merge(conn, config: Config, plan: MergePlan, *, merged_by: int | None) -> MergeResult:
    """Do it: move the folders, then record the merge in one transaction.

    `merged_by` is the admin performing the merge - the session's user
    for a hand merge, the run's acting user for a pack set - and every
    tag the merged pack carries across is recorded as attached by them
    (library_db.merge_packs).

    Folders first and the database second, deliberately - the same order
    Delete Pack uses, for the same reason. The database half is one
    transaction that either records the whole merge or none of it, and
    if it raises, every folder that moved is moved back before the error
    reaches the caller.

    **Written down before the first folder moves**, and forgotten once it
    is done or put back: a merge a restart cuts off is finished at the
    next start (`settle`).
    """
    if plan.destination.exists():
        raise MergeRefused(f"{plan.destination} already exists. Choose another name.")
    run_id = f"merge-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    try:
        moves = _moves(plan)
    except OSError as e:
        raise MergeRefused(f"could not read {e.filename}: {access_problems.describe(e.filename, e)}") from e
    made_category = not plan.destination.parent.is_dir()
    record = in_hand.write_down(
        config.config_path,
        IN_HAND,
        {
            "to": str(plan.destination),
            "made_category": made_category,
            "packs": [[source.pack_id, str(source.folder), source.subfolder] for source in plan.sources],
            "moves": [[str(old), str(new)] for old, new in moves],
            "merged_by": merged_by,
            "run": run_id,
            "just_imported": plan.just_imported,
        },
    )
    try:
        result = _carry_out(conn, config, plan, moves, made_category=made_category, run_id=run_id, merged_by=merged_by)
    except Exception:
        record.unlink(missing_ok=True)
        raise
    record.unlink(missing_ok=True)
    return result


def _carry_out(
    conn,
    config: Config,
    plan: MergePlan,
    moves: Sequence[tuple[Path, Path]],
    *,
    made_category: bool,
    run_id: str,
    merged_by: int | None,
    begun: bool = False,
) -> MergeResult:
    """apply_merge's work: `moves`, then the rows, then the cover. `begun`
    where a restart cut it off: what is in the merged pack's folder by now
    is this merge's, and has moved."""
    created_category = plan.destination.parent if made_category else None
    made_destination = begun
    moved = [(old, new) for old, new in moves if begun and os.path.lexists(new)]
    doing = f"create {plan.destination}"
    try:
        # Inside the try with the moves: a folder that cannot be made - a
        # permission refusal, a full disk, a share remounted read-only - is
        # a sentence on the merge form, not a 500.
        if not plan.destination.parent.is_dir():
            library_permissions.make_dirs(plan.destination.parent)
        plan.destination.mkdir(exist_ok=begun)
        made_destination = True
        library_permissions.apply(plan.destination)
        there = {new for _old, new in moved}
        for old, new in moves:
            if new in there:
                continue
            doing = f"move “{next((s.display_name for s in plan.sources if old.is_relative_to(s.folder)), old.name)}”"
            library_moves.move(old, new, config.config_path)
            moved.append((old, new))
    except OSError as e:
        # The destination is pruned only if this call made it: one that
        # appeared since the check above is somebody else's.
        _roll_back(moved, plan.destination if made_destination else None, created_category, config.config_path)
        raise MergeRefused(f"could not {doing}: {access_problems.describe(e.filename or plan.destination, e)}") from e

    try:
        scan = scan_pack(plan.destination)
        manifest = None if not scan.complete else manifest_hash_from_entries(scan.manifest_entries)

        carried = plan.carried_cover
        cover = None
        if carried is not None and carried.cover_relative_path is not None:
            cover_row = library_db.get_pack_cover(conn, carried.pack_id)
            if cover_row is not None:
                # A video chosen as the cover is its VIDEO: its path
                # carried, and its poster's the merged pack's own, in its
                # `_img_`, since the old one stays in the subfolder's
                # (packs._cover_out_of alike).
                video = cover_row["video_path"]
                if video is not None:
                    video = carried.inside(video)
                    path = previews_folder.poster_of(video)
                else:
                    path = carried.inside(cover_row["relative_path"])
                cover = (path, cover_row["source"], cover_row["source_sha1"], video)

        rows = [library_db.get_pack(conn, source.pack_id) for source in plan.sources]
        counts = library_db.merge_packs(
            conn,
            unit_id=_merged_unit_id(str(plan.destination.relative_to(plan.library_root)), plan.folder_id),
            display_name=plan.folder_name,
            stl_out_path=str(plan.destination),
            source_names=_fold_source_names([row for row in rows if row is not None]),
            run_id=run_id,
            # The EARLIEST of the merged packs, not now. accepted_at is
            # the only "when" the library keeps about a pack's content,
            # and that content did not arrive today - only the row did.
            accepted_at=min(row["accepted_at"] for row in rows if row is not None),
            print_technology=_fold_print_technology([row["print_technology"] for row in rows if row is not None]),
            dest_manifest_hash=manifest,
            sources=[(source.pack_id, source.subfolder) for source in plan.sources],
            merged_by=merged_by,
            cover=cover,
            just_imported=plan.just_imported,
        )
    except Exception:
        _roll_back(moved, plan.destination, created_category, config.config_path)
        raise

    cover_source = _finish(
        conn,
        config,
        counts.pack_id,
        plan.destination,
        emptied=[source.folder for source in plan.sources if source.at_root],
        entries=scan.manifest_entries,
    )
    logger.info(
        "merged %d packs into %s (pack %d, run %s): %s",
        len(plan.sources),
        plan.destination,
        counts.pack_id,
        run_id,
        ", ".join(f"{source.display_name} -> {source.subfolder or '(the pack itself)'}" for source in plan.sources),
    )
    return MergeResult(
        pack_id=counts.pack_id,
        run_id=run_id,
        destination=plan.destination,
        display_name=plan.folder_name,
        packs_merged=len(plan.sources),
        counts=counts,
        cover_source=cover_source,
    )


def _finish(
    conn,
    config: Config,
    pack_id: int,
    destination: Path,
    *,
    emptied: Sequence[Path],
    entries: Sequence[tuple[str, int]],
) -> str | None:
    """What follows the rows: the folders `emptied` of packs whose files
    went in the merged pack itself are removed, and its cover is drawn,
    the one carried across, or else found. The cover's source, or None.
    All of it can be done again."""
    for folder in emptied:
        _remove_emptied(folder)
    carried = library_db.get_pack_cover(conn, pack_id)
    if carried is not None:
        # Carried, an admin's choice, and drawn now as a detected one is:
        # its bytes went with the pack it came from, and a video's poster
        # is drawn at its new place. One that cannot be drawn is left to
        # the cover backfill.
        covers.render_and_record(conn, pack_id, destination)
        return carried["source"]
    cover_source = covers.detect_cover(
        conn, pack_id, destination, destination.name, entries, load_with_override(config.config_path)
    )
    if cover_source is not None:
        covers.render_and_record(conn, pack_id, destination)
    # A merged pack is a new pack as far as the vendor-logo rule is
    # concerned, and a single pack cannot see whether its bytes are
    # shared - same follow-up the runner's accept path makes.
    library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES)
    return cover_source


# --- the merge a restart cut off ---


def settle(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Finish each merge a restart cut off, and return what was finished,
    in words, for the log. The packs not moved yet are moved and the merge
    is recorded, as it would have been. One that cannot be is put back,
    every pack in its own folder, as a merge that fails is. After
    library_moves.settle, which sees that no move of it is half done.

    A library that is not there, or cannot be written, is asked again at
    the next start."""
    finished: list[str] = []
    for record, entry in in_hand.cut_off(config.config_path, IN_HAND, _ENTRY):
        destination = Path(entry["to"])
        library = library_folders.containing(library_folders.folders(conn), destination)
        refused = library_folders.refusal(conn, library, "merged", keep=False) if library is not None else None
        if refused:
            logger.warning("the merge into %s waits for the next start: %s", destination, refused.sentence)
            continue
        count = len(entry["packs"])
        try:
            if library is None:
                raise MergeRefused(f"{destination} is in no library now")
            _finish_begun(conn, config, library, entry)
        except Exception as exc:  # noqa: BLE001 - the server starts whatever this finds
            logger.exception("could not finish the merge into %s", destination)
            said = f"and could not be finished: {exc}. Its {count} packs are separate. Merge packs puts them together."
        else:
            said = f"and is finished, from {count} packs."
            finished.append(f"the merge of {count} packs into {destination}")
        if entry["just_imported"]:
            _tell_the_run(config, f"The pack set “{destination.name}” was being built when the run was cut off, {said}")
        record.unlink(missing_ok=True)
    return finished


def _finish_begun(conn, config: Config, library: library_folders.LibraryFolder, entry: dict) -> None:
    destination = Path(entry["to"])
    merged = library_db.find_pack_by_stl_out_path(conn, str(destination))
    if merged is not None:
        # Recorded: only what follows the rows is left.
        _finish(
            conn,
            config,
            merged["id"],
            destination,
            emptied=[Path(folder) for _id, folder, subfolder in entry["packs"] if not subfolder],
            entries=scan_pack(destination).manifest_entries,
        )
        return
    moves = [(Path(old), Path(new)) for old, new in entry["moves"]]
    rows = [library_db.get_pack(conn, pack_id) for pack_id, _folder, _subfolder in entry["packs"]]
    if any(row is None for row in rows):
        _roll_back(
            [(old, new) for old, new in moves if os.path.lexists(new)],
            destination,
            destination.parent if entry["made_category"] else None,
            config.config_path,
        )
        raise MergeRefused("a pack of it is no longer in the library")
    plan = MergePlan(
        category=destination.parent.name,
        folder_name=destination.name,
        destination=destination,
        category_is_new=entry["made_category"],
        sources=_sources(
            conn,
            [
                (row, Path(folder), subfolder)
                for row, (_id, folder, subfolder) in zip(rows, entry["packs"], strict=True)
            ],
        ),
        folder_id=library.id,
        library_root=library.path,
        just_imported=entry["just_imported"],
    )
    _carry_out(
        conn,
        config,
        plan,
        moves,
        made_category=entry["made_category"],
        run_id=entry["run"],
        merged_by=entry["merged_by"],
        begun=True,
    )


def _tell_the_run(config: Config, sentence: str) -> None:
    """Kept with the run that was cut off, for its tidy-up to say
    (cut_off_run.TidyResult)."""
    pointer = read_current_run_pointer(config.config_path)
    meta = read_run_meta(config.config_path, pointer) if pointer is not None else None
    if meta is not None and cut_off(meta):
        meta.pack_sets.append(sentence)
        write_run_meta(config.config_path, meta)
