"""Renaming a pack, which renames its folder.

The third and smallest of the folder-movers, after the merge and the
recategorization, and it obeys the same rule they do: anything that
moves a pack folder moves its database row with it. Reconcile finds a
pack by `stl_out_path` and by nothing else, so the rename and the row
update are one operation.

**`display_name` IS the folder name.** Not a coincidence and not a
convention this module invents - `library_db.record_accepted_unit` reads
it back off the destination folder rather than taking discovery's raw
string, and reconcile's adopter has used `pack_dir.name` from the start.
A rename that changed one without the other would put this module back
in the class of bug that correction was written to close.

**What a rename does NOT change**, because it is the first question
anyone asks: `unit_id`, `source_hash` and `dest_manifest_hash` all stay
as they are. They describe where the pack came from and what is inside
it, neither of which a new name alters - so re-processing the same
archive still recognises it as a duplicate, and the change journal still
names the source it was built from.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_moves
from omnichest3d.paths import pack_folder_within_library

logger = logging.getLogger(__name__)

RenameRefused = library_moves.MoveRefused


@dataclass(frozen=True)
class RenamePlan:
    pack_id: int
    old_name: str
    new_name: str
    source: Path
    destination: Path

    @property
    def unchanged(self) -> bool:
        return self.source == self.destination


def plan_rename(conn: sqlite3.Connection, config: Config, *, pack_id: int, new_name: str) -> RenamePlan:
    """Check everything before anything moves, and refuse with a reason
    a person can act on.

    In the pack's own library: contained by it, and refused first, in one
    sentence, when it cannot be written - read-only, not there, or set
    aside."""
    library_folders.sync(conn, config)
    row = library_db.get_pack(conn, pack_id)
    if row is None:
        raise RenameRefused("that pack is no longer in the library")
    library = library_folders.library_of(conn, row)
    refused = library_folders.refusal(conn, library, "renamed")
    if refused:
        raise RenameRefused(refused.sentence)
    cleaned = library_moves.refuse_bad_component(new_name, what="pack name")
    source = pack_folder_within_library(row["stl_out_path"], library.path, action="rename")
    if not source.is_dir():
        raise RenameRefused(f"“{row['display_name']}” is not on disk: nothing to rename")

    destination = source.parent / cleaned
    if destination != source and destination.exists() and not _same_folder(source, destination):
        raise RenameRefused(f"“{cleaned}” already exists in {source.parent.name}")
    return RenamePlan(
        pack_id=pack_id,
        old_name=row["display_name"],
        new_name=cleaned,
        source=source,
        destination=destination,
    )


def _same_folder(source: Path, destination: Path) -> bool:
    """True when the two paths are the same directory under different
    spellings, which is what a case-only rename looks like on a
    case-insensitive filesystem.

    Worth handling rather than refusing: this library is full of names
    like “WARDEN Dr Stronge Sculpture”, and correcting the case of one is
    exactly the edit this feature is for. `os.rename` performs it
    happily; only the exists() check above would have stood in the way.

    **Unreachable on a case-sensitive filesystem**, which is every one
    this currently runs on: there the destination simply does not exist
    and the check never gets here. So no end-to-end test can prove this
    branch is needed - the outcome is covered by
    test_a_case_only_change_is_allowed, and the function itself by
    test_same_folder_recognises_one_directory_under_two_names. It stays
    because the Dockerfile does not get to choose what the host mounts.
    """
    try:
        return source.samefile(destination)
    except OSError:
        return False


def apply_rename(
    conn: sqlite3.Connection,
    config: Config,
    plan: RenamePlan,
    *,
    original: str = library_db.ORIGINAL_KEPT,
    marketing_version: int | None = None,
    chosen: bool = False,
    change: library_db.Change | None = None,
) -> None:
    """Move the folder, then rewrite the row - and put the folder back if
    the row will not take it.

    `original` is what becomes of the pack's original name, in the row's one
    statement (library_db.set_pack_name): a rename by hand keeps it; the
    import's renaming records the name it renames from
    (execution/rename_packs.py); the pack page's Revert clears it. `chosen`
    records the new name as a person's choice, which the naming rules never
    rename: the pack page's rename and its Revert. `change` is the line an
    adding keeps of it (library_db/import_changes.py).

    Folder first and database second, the same order the merge, the
    recategorization and Delete Pack all use. The failure this ordering
    protects against is a row pointing at a folder that is not there,
    which is a pack that has vanished from the library; a folder with no
    row is merely re-adopted under a new identity, which is worse but
    recoverable.
    """
    if plan.unchanged:
        if original == library_db.ORIGINAL_CLEARED:
            # A pack already under its original name - typed back by hand -
            # has nothing to move, and nothing left to put back.
            library_db.set_pack_name(
                conn, plan.pack_id, plan.new_name, str(plan.destination), original=original, chosen=chosen
            )
        return
    try:
        library_moves.move(plan.source, plan.destination, config.config_path)
    except OSError as exc:
        # A permission refusal or a full disk, or a share remounted
        # read-only since the plan asked: a sentence, never a 500.
        logger.exception("could not rename %s to %s", plan.source, plan.destination)
        raise RenameRefused(
            f"“{plan.old_name}” could not be renamed: {access_problems.describe(plan.source, exc)}"
        ) from exc
    try:
        library_db.set_pack_name(
            conn,
            plan.pack_id,
            plan.new_name,
            str(plan.destination),
            original=original,
            marketing_version=marketing_version,
            chosen=chosen,
            change=change,
        )
    except Exception as exc:
        logger.exception("could not record the rename of %s; putting the folder back", plan.old_name)
        try:
            library_moves.move(plan.destination, plan.source, config.config_path)
        except OSError:
            logger.exception(
                "could not put %s back at %s; the library needs a look", plan.destination, plan.source
            )
        raise RenameRefused(f"“{plan.new_name}” could not be recorded: {exc}") from exc
