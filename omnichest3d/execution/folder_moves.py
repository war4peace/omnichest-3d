"""Moving folders out of a pack: each top-level folder an admin ticks
becomes a pack of its own in the category they choose (architecture.md,
"Moving folders out of a pack").

For a "pack" that is really many packs in one folder. The merge run
backwards (execution/merge.py): the rows are re-pointed, never re-created,
so a moved folder keeps its models' ids, and with them its thumbnails,
printed status and content index.

**A folder's rows move with it, in the same operation** - reconcile
finds a pack by its path and by nothing else, so a folder moved without
its row is adopted as new while the host's rows are dropped as vanished.

**Per folder, not all or nothing**, like a category change and unlike the
merge: a hundred folders are a hundred independent facts. Each moves first
and its rows second, and rows that fail put the folder back. A folder that
cannot be put back either is named with where it is and where it was, to
be moved back by hand.

**A name already taken in the category, whatever its letter case, keeps
the folder in the host** - `Fortress Grenade Launcher` beside `fortress
grenade launcher` is two folders on the share and one on a Windows
computer - **unless the folder is a copy, which is deleted**: the bytes of
every file in it are already in the pack holding that name, at least once,
wherever they sit there. Nothing would be lost. What a copy is, and its
proof, are execution/copies.py's: the content index, read again on disk at
the moment of the delete. A copy is kept anyway when deleting it would
lose something a person did: a printed status, a printer, a turn, a mark,
a print, or the cover an admin chose. **A folder that stays says why**,
and when the other pack lacks some of its files, names them, and any other
pack in the category holding them all.

**A host left with nothing in it is removed**: nothing but empty folders
and the tool's own `_img_` previews. Its marks go first to every pack that
move took out of it, and to the packs that already held its copies.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Sequence

from omnichest3d import access_problems, deletions, library_db, library_folders, library_permissions
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import copies as content_copies
from omnichest3d.execution import covers, library_moves
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.library_db import handover
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import pack_folder_within_library

logger = logging.getLogger(__name__)

MoveRefused = library_moves.MoveRefused

#: Said of a ticked name the pack no longer holds as a folder: moved or
#: renamed since the page was drawn.
NOT_A_FOLDER = "it is no longer a folder of this pack"


@dataclass(frozen=True)
class FolderMove:
    folder: str
    source: Path
    destination: Path


@dataclass(frozen=True)
class FolderCopy:
    """A ticked folder that is a copy of the pack already holding its
    name in the category: deleted rather than moved."""

    folder: str
    source: Path
    holder_id: int
    #: The holder's folder name, as it is on the share.
    holder_name: str
    holder_dir: Path
    #: How many of the folder's files the proof covered.
    files: int


@dataclass(frozen=True)
class KeptFolder:
    """A ticked folder that stays in the pack, and why. When the pack
    holding its name in the category lacks some of its files, `lacking`
    names them, models first; `held_by` is every other pack in the
    category that holds them all, as (pack id, name)."""

    folder: str
    why: str
    lacking: tuple[content_copies.Lacking, ...] = ()
    held_by: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class FolderMovesPlan:
    """What a move would do, worked out before anything moves. `kept`
    are the ticked folders that stay in the pack, with why."""

    pack_id: int
    pack_name: str
    host_dir: Path
    library_id: int
    library_path: Path
    category: str
    category_is_new: bool
    keep_tags: bool
    #: The host's tags, by name: what keeping them keeps.
    tags: tuple[str, ...] = ()
    moves: tuple[FolderMove, ...] = ()
    copies: tuple[FolderCopy, ...] = ()
    kept: tuple[KeptFolder, ...] = ()
    #: Nothing is left in the host once these move, so it is removed.
    host_removed: bool = False
    #: Every folder holding models moves, yet the host keeps this many
    #: files (or could not be read all through), so it stays.
    files_left: int = 0
    #: The host's favourite and wishlist marks, given to every moved
    #: pack when the host is removed.
    marks: int = 0
    #: The host is hidden, and so is every pack moved out of it: a new
    #: pack inherits its master pack's visibility.
    hidden: bool = False
    #: The prints linked to the host alone, when it is removed: given to
    #: `links_to`, the one pack taking what it holds, or let go when it is
    #: "" - several are, and a print names one pack.
    links: int = 0
    links_to: str = ""


@dataclass(frozen=True)
class StrandedFolder:
    """A folder moved into the category whose pack could not be recorded,
    and that could not be moved back either: on the share at `now_at`,
    while the host's rows still list its models where it was, at `was_at`
    - both as a confirmation shows a folder. Either way nothing is lost:
    the next reading carries it to a pack of its own where it is, as it
    carries any folder moved out of a pack by hand, or it is moved back
    by hand."""

    folder: str
    now_at: str
    was_at: str
    #: Why its pack could not be recorded, and why it could not go back.
    not_recorded: str
    not_back: str


@dataclass(frozen=True)
class FolderMovesResult:
    category: str
    #: (folder, the new pack's id), in the order they moved.
    moved: tuple[tuple[str, int], ...] = ()
    #: (folder, the holder's name): copies deleted.
    deleted: tuple[tuple[str, str], ...] = ()
    kept: tuple[KeptFolder, ...] = ()
    #: (folder, why): copies the pop-up said would go, kept because they
    #: could not be proved again at the moment of the delete.
    unproved: tuple[tuple[str, str], ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    #: Folders that moved but could not be recorded or put back.
    stranded: tuple[StrandedFolder, ...] = ()
    host_removed: bool = False
    #: Why the host was not removed although the plan said it would be.
    host_stays: str | None = None
    marks_given: int = 0

    @property
    def complete(self) -> bool:
        """Every planned folder moved, and every planned copy deleted. A
        host that stays because a file appeared in it since the plan is
        said, not a failure."""
        return not self.failed and not self.unproved and not self.stranded


def plan_folder_moves(
    conn: sqlite3.Connection,
    config: Config,
    *,
    pack_id: int,
    folders: Sequence[str],
    category: str,
    keep_tags: bool,
) -> FolderMovesPlan:
    """Work out every move. What applies to the whole request - the
    pack, the category, the library - raises MoveRefused; a folder that
    cannot move is kept, with its reason, so one is no reason to refuse
    the rest."""
    category = library_moves.refuse_bad_component(category, what="category name")
    library_moves.refuse_unsorted(category)
    library_folders.sync(conn, config)
    pack = library_db.get_pack(conn, pack_id)
    if pack is None:
        raise MoveRefused("This pack is no longer in the library.")
    try:
        library = library_folders.library_of(conn, pack)
    except RuntimeError as exc:
        raise MoveRefused(str(exc)) from exc
    refused = library_folders.refusal(conn, library, "moved")
    if refused:
        raise MoveRefused(refused.sentence)
    try:
        host_dir = pack_folder_within_library(pack["stl_out_path"], library.path, action="move folders out of")
    except RuntimeError as exc:
        raise MoveRefused(str(exc)) from exc
    if not host_dir.is_dir():
        raise MoveRefused("This pack's folder is not on disk.")

    category_folder = library.path / category
    try:
        taken = {name.casefold(): name for name in os.listdir(category_folder)}
    except OSError as exc:
        if not access_problems.is_absent(exc):
            raise MoveRefused(
                f"{category} could not be read: {access_problems.describe(category_folder, exc)}"
            ) from exc
        taken = {}

    # Junk proves nothing either way.
    ignore = content_copies.ProvesNothing(config, conn, library).of(pack_id)
    children, files_here = library_db.folder_children(conn, pack_id, None)
    listed = [child.name for child in children]
    ticked = set(folders)
    on_disk = set(taken)
    moves: list[FolderMove] = []
    copies: list[FolderCopy] = []
    kept: list[KeptFolder] = []
    for name in dict.fromkeys(folders):
        if name not in listed:
            kept.append(KeptFolder(name, NOT_A_FOLDER))
    for name in listed:
        if name not in ticked:
            continue
        try:
            library_moves.refuse_bad_component(name, what="folder name")
        except MoveRefused as exc:
            kept.append(KeptFolder(name, str(exc)))
            continue
        source = host_dir / name
        if not source.is_dir():
            kept.append(KeptFolder(name, "its folder is not on disk"))
            continue
        holder = taken.get(name.casefold())
        if holder is not None and name.casefold() in on_disk:
            verdict = _copy_verdict(conn, pack, name, source, category_folder / holder, category, ignore)
            if isinstance(verdict, FolderCopy):
                copies.append(verdict)
            else:
                kept.append(verdict)
            continue
        if holder is not None:
            kept.append(KeptFolder(name, f"a folder called “{holder}” is already in {category}"))
            continue
        taken[name.casefold()] = name
        moves.append(FolderMove(folder=name, source=source, destination=category_folder / name))

    # Removed only when every folder holding models goes and nothing but
    # empty folders and our own previews is left. Short of every folder,
    # the host keeps models and nothing is walked.
    host_removed, files_left = False, 0
    leaving = {move.folder for move in moves} | {copy.folder for copy in copies}
    if leaving and files_here == 0 and leaving == set(listed):
        files_left = _files_left(host_dir, leaving)
        host_removed = files_left == 0

    tags = tuple(
        row[0]
        for row in conn.execute(
            "SELECT t.name FROM pack_tags pt JOIN tags t ON t.id = pt.tag_id WHERE pt.pack_id = ? "
            "ORDER BY t.name COLLATE NOCASE",
            (pack_id,),
        )
    )
    marks = conn.execute(
        "SELECT COUNT(*) FROM user_marks WHERE pack_id = ?", (pack_id,)
    ).fetchone()[0]
    # The packs taking what it holds when it goes: each moved folder's,
    # and each pack holding one of its copies.
    receivers = [move.folder for move in moves] + list(dict.fromkeys(copy.holder_name for copy in copies))
    return FolderMovesPlan(
        pack_id=pack_id,
        pack_name=pack["display_name"],
        host_dir=host_dir,
        library_id=library.id,
        library_path=library.path,
        category=category,
        category_is_new=not category_folder.is_dir(),
        keep_tags=keep_tags,
        tags=tags,
        moves=tuple(moves),
        copies=tuple(copies),
        kept=tuple(kept),
        host_removed=host_removed,
        files_left=files_left,
        marks=marks if host_removed else 0,
        hidden=handover.hidden_from(conn, [pack_id], category),
        links=handover.linked_to(conn, pack_id) if host_removed else 0,
        links_to=receivers[0] if len(receivers) == 1 else "",
    )


def _files_left(host_dir: Path, leaving: set[str]) -> int:
    """How many files the host would still hold once `leaving` is gone,
    the tool's own `_img_` previews aside. A folder that cannot be read
    counts as one, because what it holds is not known."""
    left = 0
    try:
        entries = list(os.scandir(host_dir))
    except OSError:
        return 1
    for entry in entries:
        if entry.name in leaving:
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            left += 1
            continue
        if not is_dir:
            left += 1
            continue
        if entry.name == IMG_FOLDER_NAME:
            continue
        unreadable: list[OSError] = []
        for _top, dirs, files in os.walk(entry.path, onerror=unreadable.append):
            dirs[:] = [name for name in dirs if name != IMG_FOLDER_NAME]
            left += len(files)
        left += len(unreadable)
    return left


def _copy_verdict(
    conn: sqlite3.Connection,
    host: sqlite3.Row,
    folder: str,
    source: Path,
    holder_dir: Path,
    category: str,
    ignore: Callable[[str, int], bool],
) -> FolderCopy | KeptFolder:
    """Whether `folder` is a copy of the pack at `holder_dir` - nothing
    would be lost: the bytes of every file it holds are in that pack at
    least once (execution/copies.py); the other pack may hold more. From
    the content index, which both packs need; and only if deleting it
    loses nothing a user did. Otherwise why it stays: the files the other
    pack lacks named, and any other pack in the category holding them
    all."""
    holder_name = holder_dir.name
    taken = f"a folder called “{holder_name}” is already in {category}"
    holder = library_db.find_pack_by_stl_out_path(conn, str(holder_dir))
    if holder is None or holder["id"] == host["id"]:
        # Not a pack, or the host itself - a folder named as its own pack
        # moving into the pack's own category. Every file of it is "in"
        # the host, so it would prove itself a copy of itself.
        return KeptFolder(folder, taken)
    unindexed = "this pack is" if host["files_indexed_at"] is None else (
        "it is" if holder["files_indexed_at"] is None else None
    )
    every = content_copies.folder_files(conn, host["id"], folder)
    if unindexed is None and not every:
        unindexed = "this folder is"
    if unindexed is not None:
        return KeptFolder(
            folder, f"{taken}, and {unindexed} not indexed yet, so it is not known whether this is a copy"
        )
    files = {inside: row for inside, row in every.items() if not ignore(f"{folder}/{inside}", row["size_bytes"])}
    if not files:
        return KeptFolder(folder, f"{taken}, and it holds nothing but junk, which proves nothing")
    lacking = content_copies.lacking(conn, host["id"], folder, files, holder["id"])
    if lacking:
        others = content_copies.holders(conn, host["id"], folder, among=holder_dir.parent, besides=(holder["id"],))
        return KeptFolder(
            folder,
            _lacking_said(taken, lacking, len(files)),
            lacking=lacking,
            held_by=tuple((row["id"], row["display_name"]) for row in others),
        )
    # What a person did in it passes to the pack holding its files when
    # it goes (handover.to_twins), or keeps it.
    kept = handover.to_twins(
        conn, host["id"], host["stl_out_path"], folder, holder["id"], holder["stl_out_path"]
    ).kept
    if kept:
        return KeptFolder(folder, f"every file is already in “{holder_name}” in {category}, but {kept}")
    return FolderCopy(
        folder=folder,
        source=source,
        holder_id=holder["id"],
        holder_name=holder_name,
        holder_dir=holder_dir,
        files=len(every),
    )


def _lacking_said(taken: str, lacking: tuple[content_copies.Lacking, ...], total: int) -> str:
    """Why a folder stays when the pack holding its name lacks some of its
    files: how many, of how many, and whether they are models or only
    leftovers such as `Thumbs.db`. The files themselves are listed under
    it."""
    count = len(lacking)
    models = sum(each.is_model for each in lacking)
    if count == 1:
        kind = "a model" if models else "not a model"
    elif models == 0:
        kind = "none of them a model"
    elif models == count:
        kind = "all of them models"
    elif models == 1:
        kind = "1 of them a model"
    else:
        kind = f"{models:,} of them models"
    verb = "is" if count == 1 else "are"
    return f"{taken}, and {count:,} of this folder's {total:,} files {verb} not in it, {kind}"


def apply_folder_moves(
    conn: sqlite3.Connection,
    config: Config,
    plan: FolderMovesPlan,
    *,
    moved_by: int | None,
    who: str,
) -> FolderMovesResult:
    """Move each folder and make its row, one folder at a time; then
    delete each copy, proved again on disk first; then the covers; then,
    when nothing is left, the host removed."""
    for kept in plan.kept:
        logger.info("%s kept %s in %s: %s", who, kept.folder, plan.host_dir, kept.why)
    if not plan.moves and not plan.copies:
        return FolderMovesResult(category=plan.category, kept=plan.kept)

    run_id = f"split-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    library = library_folders.folder(conn, plan.library_id)
    ignore = content_copies.ProvesNothing(config, conn, library).of(plan.pack_id) if library else None
    moved: list[tuple[str, int]] = []
    failed: list[tuple[str, str]] = []
    stranded: list[StrandedFolder] = []
    created: Path | None = None
    for move in plan.moves:
        category_folder = move.destination.parent
        try:
            if not category_folder.is_dir():
                library_permissions.make_dirs(category_folder)
                created = category_folder
            library_moves.move(move.source, move.destination, config.config_path)
        except OSError as exc:
            logger.exception("could not move %s into %s", move.source, plan.category)
            failed.append((move.folder, f"could not be moved: {access_problems.describe(move.source, exc)}"))
            continue
        relative = move.destination.relative_to(plan.library_path).as_posix()
        try:
            pack_id = library_db.move_folder_out(
                conn,
                host_id=plan.pack_id,
                folder=move.folder,
                stl_out_path=str(move.destination),
                unit_id=library_db.split_unit_id(relative, plan.library_id, run_id),
                run_id=run_id,
                keep_tags=plan.keep_tags,
                moved_by=moved_by,
            )
        except Exception as exc:  # noqa: BLE001 - put the folder back whatever went wrong
            logger.exception("could not record %s as a pack; putting the folder back", move.destination)
            try:
                library_moves.move(move.destination, move.source, config.config_path)
            except OSError as back:
                logger.exception(
                    "could not put %s back at %s - it needs moving back by hand", move.destination, move.source
                )
                stranded.append(
                    StrandedFolder(
                        folder=move.folder,
                        now_at=_shown(conn, plan, move.destination),
                        was_at=_shown(conn, plan, move.source),
                        not_recorded=str(exc),
                        not_back=access_problems.describe(move.destination, back),
                    )
                )
                continue
            failed.append((move.folder, f"could not be recorded: {exc}"))
            continue
        logger.info(
            "%s moved %s out of %s into %s (pack %d, run %s)",
            who, move.folder, plan.host_dir, plan.category, pack_id, run_id,
        )
        moved.append((move.folder, pack_id))

    if created is not None and not moved:
        # Nothing landed in the category this call made: leave the
        # library as it was found.
        library_moves.prune_if_empty(created)

    deleted: list[tuple[str, str]] = []
    holders: list[int] = []
    unproved: list[tuple[str, str]] = []
    for copy in plan.copies:
        outcome = _delete_copy(conn, config, plan, copy, who, ignore)
        if outcome is None:
            deleted.append((copy.folder, copy.holder_name))
            holders.append(copy.holder_id)
        elif outcome[0] == "kept":
            unproved.append((copy.folder, outcome[1]))
        else:
            failed.append((copy.folder, outcome[1]))

    _find_covers(conn, config, plan, moved)

    host_removed, host_stays, given = False, None, 0
    # A stranded folder's models are still the host's rows: removing the
    # host would leave its folder nothing to be moved back into.
    if plan.host_removed and not failed and not stranded:
        # The marks go where the folders went, and where a deleted copy's
        # bytes already were.
        receivers = list(dict.fromkeys([pack_id for _, pack_id in moved] + holders))
        host_removed, host_stays, given = _remove_host(conn, config, plan, receivers, who)
    return FolderMovesResult(
        category=plan.category,
        moved=tuple(moved),
        deleted=tuple(deleted),
        kept=plan.kept,
        unproved=tuple(unproved),
        failed=tuple(failed),
        stranded=tuple(stranded),
        host_removed=host_removed,
        host_stays=host_stays,
        marks_given=given,
    )


def _shown(conn: sqlite3.Connection, plan: FolderMovesPlan, folder: Path) -> str:
    """A folder of the plan's library as a confirmation shows a pack's."""
    return library_folders.shown_path(conn, {"stl_out_path": str(folder), "folder_id": plan.library_id})


def _find_covers(
    conn: sqlite3.Connection, config: Config, plan: FolderMovesPlan, moved: Sequence[tuple[str, int]]
) -> None:
    """A cover for each moved pack, and for the host when its own went
    with a folder: found the way a merge finds its pack's. A failure is
    logged and leaves that pack for the cover backfill - the move has
    happened, and nothing about it depends on a picture."""
    targets = [(pack_id, plan.library_path / plan.category / folder) for folder, pack_id in moved]
    if not plan.host_removed and library_db.get_pack_cover(conn, plan.pack_id) is None:
        targets.append((plan.pack_id, plan.host_dir))
    if not targets:
        return
    marketing_db = load_with_override(config.config_path)
    looked_at = 0
    for pack_id, pack_dir in targets:
        try:
            row = library_db.get_pack_cover(conn, pack_id)
            if row is not None:
                # Carried, an admin's choice: drawn again only for a
                # video, whose poster stayed in the host's `_img_`.
                if row["video_path"] is not None:
                    covers.render_and_record(conn, pack_id, pack_dir)
                continue
            scan = scan_pack(pack_dir)
            if covers.detect_cover(
                conn, pack_id, pack_dir, pack_dir.name, scan.manifest_entries, marketing_db
            ) is not None:
                covers.render_and_record(conn, pack_id, pack_dir)
            looked_at += 1
        except Exception:  # noqa: BLE001 - a cover is never worth a failed move
            logger.exception("could not find a cover for pack %d at %s", pack_id, pack_dir)
    if looked_at:
        library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES)


def _delete_copy(
    conn: sqlite3.Connection,
    config: Config,
    plan: FolderMovesPlan,
    copy: FolderCopy,
    who: str,
    ignore: Callable[[str, int], bool] | None = None,
) -> tuple[str, str] | None:
    """One copy deleted, by execution/copies.py: proved again on disk,
    logged before and after. None when it is gone; ("kept", why) or
    ("failed", why) otherwise."""
    return content_copies.remove_folder(
        conn,
        config,
        pack_id=plan.pack_id,
        pack_dir=plan.host_dir,
        folder=copy.folder,
        holder_id=copy.holder_id,
        holder_dir=copy.holder_dir,
        holder_name=copy.holder_name,
        named=f"the pack “{plan.pack_name}” (pack {plan.pack_id}, {plan.host_dir})",
        what=f"the folder “{copy.folder}” of the pack “{plan.pack_name}” (pack {plan.pack_id}, {copy.source})",
        where=f"“{copy.holder_name}” in {plan.category} (pack {copy.holder_id})",
        files=copy.files,
        who=who,
        ignore=ignore,
    )


def _remove_host(
    conn: sqlite3.Connection, config: Config, plan: FolderMovesPlan, moved_ids: Sequence[int], who: str
) -> tuple[bool, str | None, int]:
    """The host, emptied by the move, removed: looked at once more, its
    folder removed with proof, and then its row, its marks given first
    to `moved_ids` - every moved pack and every pack that held one of its
    copies. Returns (removed, why it stays, marks given)."""
    what = f"the pack “{plan.pack_name}” (pack {plan.pack_id}, {plan.host_dir})"
    left = _files_left(plan.host_dir, set())
    if left:
        logger.info("%s kept %s: it still holds %d file(s)", who, what, left)
        return False, f"it still holds {left} file{'' if left == 1 else 's'}", 0
    # One deletion (deletions.deleting): the lines before and after, and
    # files kept for a handle still open elsewhere, gone by themselves
    # when it closes, the folder swept after.
    why = "every folder moved out of it, nothing left"
    with deletions.deleting(who, plan.host_dir, what, why=why, config_path=config.config_path) as going:
        removal = going.tree()
        if not removal.done:
            return False, f"its folder could not be removed: {removal.describe()}", 0
        given = library_db.remove_emptied_pack(conn, plan.pack_id, moved_ids)
        let_go = (
            f"; {given.links_let_go} print link(s) to it let go, a print naming one pack" if given.links_let_go else ""
        )
        going.said(
            f"{given.marks} mark(s) and {given.links} print link(s) given to the {len(moved_ids)} pack(s) "
            f"its folders went to{let_go}"
        )
    return True, None, given.marks
