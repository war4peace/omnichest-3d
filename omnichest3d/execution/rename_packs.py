"""Renaming a library's packs by the naming rules its admin switched on:
the import wizard's Pack names step, and Rename packs... on the Libraries
page.

A job in the import's slot, holding that library's lock, so it is one at
a time with imports and forgetting, and no reading walks the library
while its folders change names. The renames are worked out again as it
starts (planning/pack_renames.py): a name may have changed since the page
was drawn.

**Each pack is the one-pack rename** (execution/renaming.py): the library
can still be written, the folder is inside it, the new name is free on
disk, the folder moves first and the row second, and the folder goes
back if the row refuses. The row records the name the pack had in the
same statement (`packs.original_name`, schema 48), keeping one already
there, so a second renaming - after the creator-tag list has grown - does
not lose the first name, and the pack page's Revert can always put it
back.

**A pack it cannot rename** - gone, renamed by hand meanwhile, refused
by the share - is listed with its sentence, and the job goes on.

**A Stop stops between two packs**: the packs renamed stay renamed, each
with its original name, and the rest are renamed by pressing it again.
Nothing resumes it after a restart.

**It runs while the thumbnails render.** The backfill reads each model's
row again as it renders it, so a renamed pack's models are rendered at its
new folder (execution/thumbnailing.py). It was refused while they
rendered, and held them while it ran, until then.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from omnichest3d import change_list, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import renaming
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames

logger = logging.getLogger(__name__)

#: The job slot's action name, which the Libraries page tells a renaming
#: from an import or a forget by.
RENAME_ACTION = "pack_renaming"


class RenameRefused(ValueError):
    """A library whose packs may not be renamed now, with the sentence why."""


@dataclass
class RenameResult:
    folder_id: int
    label: str
    #: The renames worked out when the job began.
    total: int = 0
    renamed: int = 0
    #: Packs the switches would rename that keep their names: another
    #: pack has the new name, or it is no folder name.
    kept: int = 0
    #: (pack id, its name, why) for each pack that could not be renamed.
    failed: list[tuple[int, str, str]] = field(default_factory=list)
    #: Each renamed pack's folder, before and after.
    moved: dict[str, str] = field(default_factory=dict)
    stopped: bool = False
    #: The longest one rename took, the folder's move and the row's commit.
    longest_seconds: float = 0.0
    seconds: float = 0.0

    @property
    def done(self) -> int:
        return self.renamed + len(self.failed)

    def summary(self) -> str:
        if self.stopped:
            head = (
                f"Renaming the packs of “{self.label}” stopped after {self.renamed:,} of {self.total:,}. "
                "Press Rename again to rename the rest."
            )
        else:
            head = f"Renamed {self.renamed:,} pack{'' if self.renamed == 1 else 's'} in “{self.label}”."
        lines = [head]
        if self.failed:
            lines.append(f"{len(self.failed):,} could not be renamed:")
            lines.extend(f"  {name}: {why}" for _, name, why in self.failed)
        return "\n".join(lines)


def rename_refusal(conn: sqlite3.Connection, library: library_folders.LibraryFolder | None) -> str | None:
    """Why `library`'s packs may not be renamed now, or None: a library
    that is not there, or one that cannot be written (its one sentence).
    The library lock - an import, a reconcile, a mover - is the job's own
    refusal."""
    if library is None:
        return "There is no such library."
    return library_folders.refusal(conn, library, "renamed").sentence


def rename_packs(
    config: Config,
    folder_id: int,
    *,
    user_id: int | None = None,
    cancel: threading.Event | None = None,
    on_progress: Callable[[RenameResult], None] | None = None,
    import_id: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RenameResult:
    """Rename library `folder_id`'s packs by its switches, and answer its
    wizard's Pack names step once every one has been tried. Refused with
    RenameRefused, before anything moves, by rename_refusal - asked again
    here, on the worker's own connection, since the page that offered
    the button was drawn a while ago. `on_progress` is handed the result
    so far after every pack. `import_id` is the adding that renames
    (execution/library_import.py), whose list of changes has each one."""
    started = clock()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        refusal = rename_refusal(conn, library)
        if refusal is not None:
            raise RenameRefused(refusal)
        rules = pack_renames.rules_of(library)
        marketing_db = load_with_override(config.config_path)
        worked = pack_renames.work_out(pack_renames.pack_folders(conn, folder_id), marketing_db, rules)
        result = RenameResult(
            folder_id,
            library.label,
            total=len(worked.renames),
            kept=len(worked.clashes) + len(worked.unusable),
        )
        stamp = marketing_db.version if NameRule.CREATOR_TAGS in rules else None
        logger.info("renaming %d pack(s) in %s (%s)", result.total, library.label, library.path)
        if on_progress is not None:
            on_progress(result)
        for rename in worked.renames:
            if is_cancelled(cancel):
                result.stopped = True
                break
            one_started = clock()
            try:
                plan = renaming.plan_rename(conn, config, pack_id=rename.pack_id, new_name=rename.new_name)
                if plan.old_name != rename.old_name:
                    raise renaming.RenameRefused(f"it was renamed meanwhile, to “{plan.old_name}”")
                change = None
                if import_id is not None:
                    change = library_db.Change(
                        import_id,
                        library_db.NAMES,
                        change_list.RENAMED,
                        path=plan.source.relative_to(library.path).as_posix(),
                        became=plan.destination.relative_to(library.path).as_posix(),
                        reason=pack_renames.why(rename),
                    )
                renaming.apply_rename(
                    conn, config, plan,
                    original=library_db.ORIGINAL_RECORDED, marketing_version=stamp, change=change,
                )
                result.renamed += 1
                result.moved[str(plan.source)] = str(plan.destination)
            except (renaming.RenameRefused, RuntimeError) as exc:
                # RuntimeError: pack_folder_within_library's containment
                # and depth guards, as the pack page's rename catches.
                result.failed.append((rename.pack_id, rename.old_name, str(exc)))
            result.longest_seconds = max(result.longest_seconds, clock() - one_started)
            if on_progress is not None:
                on_progress(result)
        if not result.stopped:
            latest = library_db.latest_import(conn, folder_id)
            if (
                latest is not None
                and latest["review_wanted"]
                and latest["status"] == "finished"
                and latest["names_answered_at"] is None
            ):
                library_db.answer_import_names(conn, latest["id"], user_id)
        result.seconds = clock() - started
        logger.info(
            "%s the packs of %s: %d of %d renamed, %d could not be, %d kept their names; "
            "the longest rename %.3f s, %.1f s in all",
            "stopped renaming" if result.stopped else "renamed",
            library.label, result.renamed, result.total, len(result.failed), result.kept,
            result.longest_seconds, result.seconds,
        )
        return result
    finally:
        conn.close()
