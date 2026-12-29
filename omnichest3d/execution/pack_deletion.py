"""Deleting one pack - its folder from the share, then its row - as Delete
pack, the action panel's Delete..., and the Junk page's removal of packs
holding no model all do (moved here from webui/routes_admin_packs.py so
they share it)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from omnichest3d import access_problems, change_list, deletions, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import reconcile
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import pack_folder_within_library


def what(pack: sqlite3.Row) -> str:
    """A pack as the deletions log names it."""
    return f"the pack “{pack['display_name']}” (pack {pack['id']}, {pack['stl_out_path']})"


def delete_pack(
    conn: sqlite3.Connection,
    config: Config,
    pack: sqlite3.Row,
    who: str,
    *,
    because: str = "",
    listed: str = "",
    before_row: Callable[[], None] | None = None,
) -> str | None:
    """Deletes one pack, with the library lock already held - by Delete
    pack for one, by the dock's Delete... for a whole selection, by the
    Duplicates page for a pack another holds (`because` says so in the
    log's first line: execution/duplicate_pairs.py). None
    once its folder is proven gone and its row with it; otherwise the
    sentence its page shows, saying what stopped it. Every outcome is one
    line in the deletions log (omnichest3d/deletions.py): one that
    stopped part-way has still removed files, and a refusal is why a pack
    is still there. A removal also writes one as it starts.

    `listed` is why, in words for a person, when a list of changes is kept
    (omnichest3d/change_list.py).

    `before_row` runs once the folder is proven gone, before the row goes:
    what the pack gives another as it goes - the Duplicates page's tags
    and marks - is given only when it does go."""
    pack_id = pack["id"]
    named = what(pack)
    try:
        # In the pack's own library, asked first whether it can be
        # written now.
        library = library_folders.library_of(conn, pack)
        library_folders.refuse_writes(conn, library, "deleted")
        target = pack_folder_within_library(pack["stl_out_path"], library.path, action="delete")
    except RuntimeError as exc:
        deletions.log.warning("%s could not delete %s: %s", who, named, exc)
        return str(exc)
    models = len(library_db.list_models(conn, pack_id))

    # Files FIRST, row second. The other order - which this used to use -
    # leaves the content on disk with no row when the removal fails, and
    # reconcile then re-adopts it as a brand-new pack, silently dropping
    # its marks, printed status and print technology. So the row goes
    # only once the folder is PROVEN gone.
    #
    # And a line in the deletions log BEFORE the removal as well as after
    # it, the deletion's: a kill part-way through a large folder would
    # otherwise leave files gone with nothing saying who removed them.
    # Files kept for a handle still open elsewhere go by themselves: the
    # deletion remembers the folder, removed once they have - before a
    # reading could take what is left for a pack with no models.
    why = models_said(models) + (f"; {because}" if because else "")
    with deletions.deleting(who, target, named, why=why, config_path=config.config_path) as going:
        removal = going.tree(listed=change_list.Listed(listed, kind=change_list.PACK))
        if removal.done:
            if before_row is not None:
                before_row()
            library_db.delete_pack(conn, pack_id)
            going.said(models_said(models))
            return None

        # Not gone - and perhaps half gone, since rmtree carries on past
        # what it cannot remove. The pack stays, brought in line with
        # what is left the way a run's additions are - a model whose file
        # went loses its row, one that could not be looked at keeps it -
        # and the page says what stopped it.
        refreshed = reconcile.refresh_pack(conn, pack_id, target, load_with_override(config.config_path))
        remaining = len(library_db.list_models(conn, pack_id))
        if refreshed.models_removed:
            going.said(f"{models_said(refreshed.models_removed)} removed, {remaining} left")
    return _unfinished_delete_message(pack["display_name"], target, removal, refreshed.models_removed, remaining)


def models_said(count: int) -> str:
    return "1 model" if count == 1 else f"{count} models"


def _unfinished_delete_message(
    name: str, target: Path, removal: deletions.Removal, removed: int, remaining: int
) -> str:
    """What the pack page says when the folder is not gone: what stopped
    it, what the library holds now, and what to do. Never "nothing was
    removed" - by the time this is said, some of it may have been."""
    head = f"“{name}” was only partly deleted" if removed else f"“{name}” was not deleted"
    if removal.problems:
        where, why = removal.problems[0]
        if len(removal.problems) == 1:
            cause = f"{'Its folder' if where == '.' else where} could not be removed: {why}."
        else:
            where = "its folder" if where == "." else where
            cause = f"{len(removal.problems)} items could not be removed, among them {where}: {why}."
    else:
        cause = f"It is still on disk at {target}."
    if removed:
        held = (
            f"{models_said(removed)} {'was' if removed == 1 else 'were'} removed from the library, "
            f"{'none' if not remaining else remaining} {'remains' if remaining == 1 else 'remain'}."
        )
    elif remaining:
        held = f"Its {models_said(remaining)} {'is' if remaining == 1 else 'are all'} still in the library."
    else:
        held = "It is still in the library."
    parts = [f"{head}. {cause}", held]
    if removal.problems:
        parts.append("Each problem is in the log.")
    if removal.refused:
        parts.append(access_problems.ADVICE)
    parts.append("Delete it again to finish.")
    return " ".join(parts)
