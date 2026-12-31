"""Changing a pack's MAIN category, which moves its folder.

architecture.md, "Categorization": a pack has one main category and it
is the folder the pack sits in, so assigning one is a filesystem move
and a row update, and those two are one operation. Reconcile finds a
pack by `stl_out_path` and by nothing else, so a folder that moves
without its row is not seen as a move: the old row lands in
`missing_on_disk` and the new folder is adopted as a brand-new pack,
losing every thing the pack carried that disk cannot re-derive — its
marks, its printed statuses, its `accepted_at`, and its thumbnails,
which are the most expensive rows in the database.

**A batch is not one unit, and this is the deliberate difference from
the merge.** A merge rolls back wholesale because a half-merged pack is
meaningless. Fifty independent recategorizations are fifty independent
facts: moving forty and reporting the ten that failed is a better
outcome than undoing forty successful moves because the forty-first hit
a permission error. So the rollback here is per pack — a move whose row
update fails is put back, and the walk continues.

**A pack stays in its own library**: the category folder is the one in
the library the pack is in, created there if it is new. A selection can
span libraries, and a pack in one that cannot be written is a refusal
like any other, with its sentence. Moving a pack to another library is a
different action (execution/move_packs.py).
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from omnichest3d import access_problems, library_db, library_folders, library_permissions
from omnichest3d.config import Config
from omnichest3d.execution import library_moves
from omnichest3d.library_db import handover
from omnichest3d.paths import pack_folder_within_library

logger = logging.getLogger(__name__)

RecategorizeRefused = library_moves.MoveRefused


@dataclass(frozen=True)
class PackMove:
    pack_id: int
    display_name: str
    from_category: str
    source: Path
    destination: Path


@dataclass(frozen=True)
class RecategorizePlan:
    """What would happen, worked out before anything moves.

    `refusals` are packs this plan will not touch and why - shown on the
    confirmation page rather than raised, because one pack that cannot
    move is no reason to refuse the other forty.
    """

    category: str
    #: The libraries, by label, whose category folder this plan creates.
    new_in: tuple[str, ...] = ()
    #: How many libraries the packs to move are in: the page names them
    #: only when there is more than one.
    library_count: int = 1
    moves: tuple[PackMove, ...] = ()
    already_there: tuple[str, ...] = ()
    refusals: tuple[tuple[str, str], ...] = ()
    #: The ids of the packs to move that only the category they leave
    #: hides: each stays hidden, by a mark of its own.
    stay_hidden: tuple[int, ...] = ()

    @property
    def category_is_new(self) -> bool:
        return bool(self.new_in)

    @property
    def hidden_says(self) -> str:
        """What the page says of `stay_hidden` before anything moves."""
        if not self.stay_hidden:
            return ""
        leaves = sorted({m.from_category for m in self.moves if m.pack_id in self.stay_hidden}, key=str.lower)
        hidden = " and ".join(f"“{name}”" for name in leaves)
        are = "is hidden" if len(leaves) == 1 else "are hidden"
        if len(self.moves) == 1:
            return f"{hidden} {are}, so this pack stays hidden from viewers."
        if len(self.stay_hidden) == len(self.moves):
            return f"{hidden} {are}, so these packs stay hidden from viewers."
        count = len(self.stay_hidden)
        return f"{hidden} {are}, so {count} of these packs {'stays' if count == 1 else 'stay'} hidden from viewers."


@dataclass(frozen=True)
class RecategorizeResult:
    category: str
    moved: tuple[int, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()

    @property
    def complete(self) -> bool:
        return not self.failed


def plan_recategorize(
    conn: sqlite3.Connection, config: Config, *, pack_ids: Sequence[int], category: str
) -> RecategorizePlan:
    """Work out every move, and refuse the ones that cannot be made.

    A bad CATEGORY raises, because it applies to the whole request and
    there is nothing partial to do. A bad PACK is collected instead: the
    selection was assembled by hand across filters and may easily hold
    one pack that has since been merged away.
    """
    category = library_moves.refuse_bad_component(category, what="category name")
    library_moves.refuse_unsorted(category)
    # Every pack given its library first: a row written before its
    # library was has none until a sync (library_folders.sync).
    library_folders.sync(conn, config)

    moves: list[PackMove] = []
    already_there: list[str] = []
    refusals: list[tuple[str, str]] = []
    # Destinations this plan will itself create, so two selected packs
    # with the same folder name collide here rather than at the second
    # rename - which would have already moved the first one.
    claimed: dict[Path, str] = {}
    # Asked once per library, not once per pack: the answer is the
    # filesystem's, and fifty packs in one share ask the same question.
    refused_libraries: dict[int, str | None] = {}
    new_in: dict[int, str] = {}
    libraries: set[int] = set()

    for pack_id in dict.fromkeys(pack_ids):
        row = library_db.get_pack(conn, pack_id)
        if row is None:
            refusals.append((f"pack {pack_id}", "no longer in the library"))
            continue
        name = row["display_name"]
        try:
            library = library_folders.library_of(conn, row)
            if library.id not in refused_libraries:
                refused_libraries[library.id] = library_folders.refusal(
                    conn, library, "moved to another category"
                ).sentence
            if refused_libraries[library.id] is not None:
                refusals.append((name, refused_libraries[library.id]))
                continue
            source = pack_folder_within_library(row["stl_out_path"], library.path, action="move")
        except RuntimeError as exc:
            refusals.append((name, str(exc)))
            continue
        category_folder = library.path / category
        if not source.is_dir():
            refusals.append((name, "its folder is not on disk"))
            continue
        if source.parent.name == category:
            already_there.append(name)
            continue

        destination = category_folder / source.name
        if destination in claimed:
            refusals.append((
                name,
                f"“{claimed[destination]}” in this selection already takes "
                f"the name “{source.name}” in {category}",
            ))
            continue
        if destination.exists():
            refusals.append((name, f"a folder called “{source.name}” is already in {category}"))
            continue
        claimed[destination] = name
        libraries.add(library.id)
        if not category_folder.is_dir():
            new_in[library.id] = library.label
        moves.append(
            PackMove(
                pack_id=pack_id,
                display_name=name,
                from_category=source.parent.name,
                source=source,
                destination=destination,
            )
        )

    ids = [move.pack_id for move in moves]
    marked = set(handover.hidden_among(conn, ids, None))
    return RecategorizePlan(
        category=category,
        new_in=tuple(new_in.values()),
        library_count=len(libraries),
        moves=tuple(moves),
        already_there=tuple(already_there),
        refusals=tuple(refusals),
        stay_hidden=tuple(i for i in handover.hidden_among(conn, ids, category) if i not in marked),
    )


def apply_recategorize(
    conn: sqlite3.Connection, config: Config, plan: RecategorizePlan
) -> RecategorizeResult:
    """Move each folder and rewrite its row, one pack at a time.

    Folder first, row second - the same order the merge and Delete Pack
    use. If the row update fails, the folder goes straight back, so the
    pair can never come apart in the direction that costs anything: a
    row pointing at a folder that is not there is a pack that vanishes
    from the library, while a folder with no row is re-adopted with a
    new identity.
    """
    if not plan.moves:
        return RecategorizeResult(category=plan.category)

    # The category folder of each library a pack moves within, created
    # where it is new - inside the per-pack try below, so a folder that
    # cannot be made is that pack's failure, not a 500.
    created: list[Path] = []
    landed: set[Path] = set()
    moved: list[int] = []
    failed: list[tuple[str, str]] = []
    for move in plan.moves:
        category_folder = move.destination.parent
        try:
            if not category_folder.is_dir():
                library_permissions.make_dirs(category_folder)
                created.append(category_folder)
            library_moves.move(move.source, move.destination, config.config_path)
        except OSError as exc:
            logger.exception("could not move %s into %s", move.source, plan.category)
            failed.append((move.display_name, f"could not be moved: {access_problems.describe(move.source, exc)}"))
            continue
        try:
            library_db.set_pack_category(conn, move.pack_id, plan.category, str(move.destination))
        except Exception as exc:  # noqa: BLE001 - put the folder back whatever went wrong
            logger.exception("could not record %s in %s; putting the folder back", move.display_name, plan.category)
            try:
                library_moves.move(move.destination, move.source, config.config_path)
            except OSError:
                logger.exception(
                    "could not put %s back at %s; the library needs a look", move.destination, move.source
                )
            failed.append((move.display_name, f"could not be recorded: {exc}"))
            continue
        moved.append(move.pack_id)
        landed.add(category_folder)

    for folder in created:
        if folder not in landed:
            # Nothing landed in the category this call created, so leave
            # that library exactly as it was found.
            library_moves.prune_if_empty(folder)

    return RecategorizeResult(category=plan.category, moved=tuple(moved), failed=tuple(failed))
