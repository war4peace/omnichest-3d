"""Deleting files, or a folder, from a pack: chosen by an admin on the
pack's page - the models ticked in its list, or the folder it shows. What a
pack page has always had for a whole pack (execution/pack_deletion.py), for
part of one.

WHAT A PERSON DID GOES WITH THEM, as it goes with a deleted pack: the
pop-up names the marks, printed status, printer, turn and print links
first, and the delete goes ahead. Not the Junk page's rule, which keeps
such a file: nobody chose junk, and here somebody chose the file.

WHAT IS LOOKED AT AGAIN. Each file, just before it goes: one that is not
the file the library read - another size, or another time than its row in
the content index - is kept, and the page says so. The pop-up showed the
file as it was read, and a file replaced since under the same name is not
the one that was chosen. A folder is walked once, just before it goes: one
holding a file the library has not read, or one that changed since it read
it, is not deleted, and the page says to press Read again - the pop-up
showed what the library read, and a model put in since is not what was
chosen. What the Duplicates and Junk removals do for a folder or a pack
they take.

WHICH FOLDER. The folder is read twice - as a path on disk and as the
prefix its rows are found under - so it is taken only as the pack page
spells one: parts joined by single slashes, none empty, `.` or `..`. `./A`
or `A//B` reach the folder on disk and no row below it, and would take the
files and leave every row. Never a previews folder (`_img_`), whose
pictures go with their models, or what a Mac left behind, which the
Libraries page removes; and never a folder the library holds nothing below,
whatever is on disk. Each is refused before the share is touched, and the
pack page draws no button for it.

WHAT GOES ON DISK BESIDE THEM. A model's `_img_` preview, which this tool
drew of it - unless the archive brought it (pack_original_images), another
model left in its folder has the same stem and so the same preview (`X.stl`
beside `X.lys`), or it is the pack's cover. And each folder the delete
leaves empty, up to the pack's own and never the pack's: an empty folder
holds nothing, and people browse the share. Every file the tool removes is
a line in the deletions log, before it goes.

The caller holds the library lock (lib_lock.FILES_DELETION) for the
length of a call.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, deletions, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import content_index, copies, model_previews, reconcile
from omnichest3d.execution.pack_deletion import models_said, what
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import ensure_within, pack_folder_within_library

#: What a file that is not the one the library read is kept for.
CHANGED = "it changed since the library last read it"

#: Said when a selection or a folder holds every model of its pack: a
#: pack with no model left is not what the page offers to make.
EVERY_MODEL = "Delete the pack instead."

#: Said for a folder the pack page would not spell so, or one outside it.
NOT_INSIDE = "This folder is not inside the pack."

#: Said for a folder the library holds nothing below.
GONE = "This folder is not in the pack anymore."

#: Said for a pack's `_img_` folder, or a folder inside one.
PREVIEWS = "This is a previews folder: its pictures go with their models."

#: Said for a `__MACOSX` folder, or another a Mac left behind.
MAC_LEFT = "A Mac left this folder behind: the Libraries page removes Mac leftovers."


class NotDeleted(RuntimeError):
    """Nothing was deleted, with the sentence that says why."""


@dataclass
class FilesDeleted:
    """What deleting the ticked models did."""

    #: Their paths in the pack, each gone from disk and from the library.
    deleted: list[str] = field(default_factory=list)
    #: (path in the pack, why it stays), for each one that stayed.
    kept: list[tuple[str, str]] = field(default_factory=list)
    #: Whether any was a permission refusal, which the Unraid advice is for.
    refused: bool = False
    #: The folders removed for being left empty, in the pack.
    emptied: list[str] = field(default_factory=list)


@dataclass
class FolderDeleted:
    """What deleting a folder did."""

    #: How many of its models left the library.
    models: int = 0
    #: Why it is not all gone, or None when it is.
    problem: str | None = None
    #: The folders above it removed for being left empty, in the pack.
    emptied: list[str] = field(default_factory=list)


def _pack_dir(conn: sqlite3.Connection, pack: sqlite3.Row) -> Path:
    """The pack's folder, once its library has said it can be written
    (library_folders.refuse_writes) and the guard Delete pack uses has
    found it a pack folder. Raises RuntimeError with the sentence."""
    library = library_folders.library_of(conn, pack)
    library_folders.refuse_writes(conn, library, "deleted")
    return pack_folder_within_library(pack["stl_out_path"], library.path, action="delete from")


def refuse_folder(folder: str) -> None:
    """Raises NotDeleted unless `folder` is spelt as the pack page spells a
    folder - parts joined by single slashes, none empty, `.` or `..`, no
    NUL - and is neither a previews folder nor one a Mac left behind. Looks
    at nothing but the string."""
    parts = folder.split("/")
    if not folder or any(part in ("", ".", "..") or "\0" in part for part in parts):
        raise NotDeleted(NOT_INSIDE)
    if IMG_FOLDER_NAME in parts:
        raise NotDeleted(PREVIEWS)
    if is_macos_metadata_path(folder):
        raise NotDeleted(MAC_LEFT)


def offers_folder(conn: sqlite3.Connection, pack_id: int, folder: str) -> bool:
    """Whether Delete this folder... is offered for `folder`: spelt as the
    page spells one, not a previews or a Mac's folder, and holding
    something the library knows of."""
    try:
        refuse_folder(folder)
    except NotDeleted:
        return False
    return library_db.holds_anything_below(conn, pack_id, folder)


def folder_inside(pack_dir: Path, folder: str) -> Path:
    """`folder`, a path inside the pack as its page names one, as a path
    on disk - strictly inside the pack, and reached without a link or a
    `..` on the way, so it is the folder the page showed and nothing it
    points at. Raises NotDeleted."""
    refuse_folder(folder)
    expected = pack_dir.resolve().joinpath(*folder.split("/"))
    try:
        found = ensure_within(pack_dir / folder, pack_dir, action="delete", root_label="the pack")
    except RuntimeError:
        raise NotDeleted(NOT_INSIDE) from None
    if found != expected:
        raise NotDeleted(NOT_INSIDE)
    return found


def every_model(summary: sqlite3.Row) -> bool:
    """Whether what a summary counted is every model of its pack."""
    return summary["model_count"] > 0 and summary["model_count"] >= summary["pack_model_count"]


def delete_models(
    conn: sqlite3.Connection, config: Config, pack: sqlite3.Row, models: Sequence[sqlite3.Row], who: str
) -> FilesDeleted:
    """Deletes these models of `pack` - rows of `models` - from disk and
    from the library, each looked at again first. Raises NotDeleted, or
    the RuntimeError of a refusing library, before anything goes."""
    pack_dir = _pack_dir(conn, pack)
    if len(models) >= library_db.count_models(conn, pack["id"]):
        raise NotDeleted(f"These are all of the pack's models. {EVERY_MODEL}")
    named = what(pack)
    result = FilesDeleted()
    going: list[sqlite3.Row] = []
    for model in models:
        relative = model["relative_path"]
        path = pack_dir / relative
        try:
            ensure_within(path, pack_dir, action="delete", root_label="the pack")
        except RuntimeError:
            result.kept.append((relative, "it is not inside the pack"))
            continue
        try:
            found = os.lstat(path)
        except OSError as exc:
            if access_problems.is_absent(exc):
                going.append(model)  # gone already: its rows go
            else:
                result.kept.append((relative, access_problems.report(path, exc, doing="look at")))
            continue
        if not stat.S_ISREG(found.st_mode):
            result.kept.append((relative, "it is not a file"))
            continue
        if _changed(conn, pack["id"], model, found):
            result.kept.append((relative, CHANGED))
            continue
        going.append(model)

    if not going:
        return result
    # One deletion for the press (deletions.deleting): the line before
    # names every file, the line after says how many went, and the
    # folders they alone were in go too.
    relatives = [model["relative_path"] for model in going]
    with deletions.deleting(who, pack_dir, named, f"{_files(len(going))} from {named}", ", ".join(relatives)) as files:
        for relative in relatives:
            removal = files.file(relative)
            if not removal.done:
                result.kept.append((relative, f"it could not be deleted: {removal.describe()}"))
                result.refused = result.refused or removal.refused
                continue
            library_db.delete_model(conn, pack["id"], relative)
            library_db.forget_pack_files(conn, pack["id"], [relative])
            result.deleted.append(relative)
    result.emptied = list(files.emptied)
    _remove_previews(conn, pack, pack_dir, result, who, named)
    return result


def _changed(conn: sqlite3.Connection, pack_id: int, model: sqlite3.Row, found: os.stat_result) -> bool:
    """Whether the file on disk is not the one the library read: its size
    and time against its row in the content index, or its size against
    the model's row for a pack the index has not read."""
    indexed = conn.execute(
        "SELECT size_bytes, mtime_ns FROM pack_files WHERE pack_id = ? AND relative_path = ?",
        (pack_id, model["relative_path"]),
    ).fetchone()
    if indexed is not None:
        return not library_db.as_indexed(found, indexed["size_bytes"], indexed["mtime_ns"])
    return found.st_size != model["size_bytes"]


def _remove_previews(
    conn: sqlite3.Connection, pack: sqlite3.Row, pack_dir: Path, result: FilesDeleted, who: str, named: str
) -> None:
    """The `_img_` previews of the deleted models that are this tool's and
    nobody else's (model_previews.ToolPreviews), removed, each a deletion
    of its own, and the folders that leaves empty added to the result's.
    One the share keeps is said with the files kept, by its own name and
    the share's reason: its model's rows are gone, so nothing would list
    it again."""
    rule = model_previews.ToolPreviews(conn, pack["id"])
    for relative in result.deleted:
        for preview in rule.of(relative):
            why = f"the preview of {relative}"
            removal = model_previews.remove(pack_dir, preview, who, named, why, emptied=result.emptied)
            if removal is not None and not removal.done:
                result.kept.append((preview, f"it could not be deleted: {removal.describe()}"))
                result.refused = result.refused or removal.refused


def delete_folder(conn: sqlite3.Connection, config: Config, pack: sqlite3.Row, folder: str, who: str) -> FolderDeleted:
    """Deletes `folder`, a folder inside `pack`, and everything in it, from
    disk and from the library - once a walk of it has found nothing the
    library has not read and nothing changed since. Raises NotDeleted, or the RuntimeError of
    a refusing library, before anything goes; once something may have
    gone, what stopped it is the result's `problem`, with the pack read
    again so its rows say what is left."""
    refuse_folder(folder)
    pack_dir = _pack_dir(conn, pack)
    target = folder_inside(pack_dir, folder)
    summary = library_db.model_deletion_summary(conn, pack["id"], folder=folder)
    if not summary["model_count"] and not summary["file_count"]:
        raise NotDeleted(GONE)
    if every_model(summary):
        raise NotDeleted(f"This folder holds every model of the pack. {EVERY_MODEL}")
    named = what(pack)
    try:
        found = os.lstat(target)
    except OSError as exc:
        if not access_problems.is_absent(exc):
            raise NotDeleted(access_problems.report(target, exc, doing="look at")) from None
        found = None
    if found is not None and not stat.S_ISDIR(found.st_mode):
        raise NotDeleted("This is not a folder.")
    if found is not None and (why := _not_as_read(conn, pack, folder, target)) is not None:
        raise NotDeleted(why)

    had_cover = cover_in(conn, pack["id"], folder)
    # One deletion (deletions.deleting): the lines before and after, the
    # folders above it left empty, and the files still open elsewhere.
    # A folder already gone is gone at once, and its rows go.
    what_goes = f"the folder {folder} from {named}"
    why = models_said(summary["model_count"])
    with deletions.deleting(who, pack_dir, named, what_goes, why, config_path=config.config_path) as going:
        removal = going.tree(folder)
        if not removal.done:
            before = summary["model_count"]
            reconcile.refresh_pack(conn, pack["id"], pack_dir, load_with_override(config.config_path))
            left = library_db.model_deletion_summary(conn, pack["id"], folder=folder)["model_count"]
            return FolderDeleted(models=before - left, problem=_unfinished(folder, removal, before - left, left))
        models = library_db.forget_folder_in_pack(conn, pack["id"], folder)
        if had_cover and library_db.get_pack_cover(conn, pack["id"]) is None:
            copies.find_cover_again(conn, pack["id"], pack_dir, load_with_override(config.config_path))
        going.said(models_said(models))
    return FolderDeleted(models=models, emptied=going.emptied)


def _not_as_read(conn: sqlite3.Connection, pack: sqlite3.Row, folder: str, target: Path) -> str | None:
    """Why the folder on disk is not the one the library read, or None.
    Walked once: every file the content index would hold - the tool's own
    `_img_` previews and what a Mac left are passed over, as the index
    passes them over - must have its row, with the same size and time.
    For a pack the index has not read, a model file is held to its model
    row's size, and any other file is one the library cannot vouch for. A
    file gone since is not a reason: absence is proof. A part that cannot
    be looked at is."""
    indexed = bool(pack["files_indexed_at"])
    rows = copies.folder_files(conn, pack["id"], folder) if indexed else {}
    sizes = {} if indexed else _model_sizes(conn, pack["id"], folder)
    originals = set(library_db.pack_original_images(conn, pack["id"]))
    unreadable: list[OSError] = []
    differ = 0
    unnamed: list[str] = []
    for top, _dirs, names in os.walk(target, onerror=unreadable.append):
        here = Path(top).relative_to(target).as_posix()
        for name in names:
            inside = name if here == "." else f"{here}/{name}"
            if not access_problems.nameable(inside):
                # No page listed it.
                unnamed.append(inside)
                continue
            if not content_index.is_indexed_content(f"{folder}/{inside}", originals):
                continue
            try:
                found = os.lstat(Path(top) / name)
            except OSError as exc:
                if not access_problems.is_absent(exc):
                    unreadable.append(exc)
                continue
            if indexed:
                row = rows.get(inside)
                same = row is not None and library_db.as_indexed(found, row["size_bytes"], row["mtime_ns"])
            else:
                same = sizes.get(inside) == found.st_size
            differ += not same
    name = PurePosixPath(folder).name
    if unreadable:
        first = unreadable[0]
        reason = access_problems.report(first.filename or target, first, doing="look at")
        return f"Part of “{name}” could not be looked at, so nothing was deleted: {reason}"
    if unnamed:
        more = f" and {_files(len(unnamed) - 1)} more like it" if len(unnamed) > 1 else ""
        return (
            f"“{name}” holds “{access_problems.shown(unnamed[0])}”{more}, whose name is not UTF-8, so no page "
            "has shown it: rename it, then delete the folder."
        )
    if differ:
        unread = f"{_files(differ)} the library has not read, or that changed since"
        return f"“{name}” holds {unread}: press Read again, then delete it."
    return None


def _model_sizes(conn: sqlite3.Connection, pack_id: int, folder: str) -> dict[str, int]:
    """The sizes of a pack's model rows below `folder`, by their path in it."""
    start, end = folder + "/", folder + "0"
    rows = conn.execute(
        "SELECT relative_path, size_bytes FROM models WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
        (pack_id, start, end),
    )
    return {relative[len(start) :]: size for relative, size in rows}


def cover_in(conn: sqlite3.Connection, pack_id: int, folder: str) -> bool:
    """Whether the pack's cover, whoever chose it, is a file in `folder`."""
    cover = library_db.get_pack_cover(conn, pack_id)
    start = folder + "/"
    paths = (cover["relative_path"], cover["video_path"]) if cover is not None else ()
    return any(path and path.startswith(start) for path in paths)


def _unfinished(folder: str, removal: deletions.Removal, removed: int, left: int) -> str:
    """What the page says when the folder is not gone - and perhaps half
    gone, since rmtree carries on past what it cannot remove."""
    name = PurePosixPath(folder).name
    head = f"“{name}” was only partly deleted" if removed else f"“{name}” was not deleted"
    if removal.problems:
        where, why = removal.problems[0]
        where = "the folder" if where == "." else where
        more = len(removal.problems) - 1
        cause = f"{where}: {why}" + (f" (and {more} more)" if more else "")
    else:
        cause = "it is still on disk"
    parts = [f"{head}: {cause}."]
    if removed:
        remain = "remains" if left == 1 else "remain"
        parts.append(f"{models_said(removed)} left the library, {left or 'none'} {remain}.")
    if removal.refused:
        parts.append(access_problems.ADVICE)
    parts.append("Delete it again to finish.")
    return " ".join(parts)


def _files(count: int) -> str:
    return "1 file" if count == 1 else f"{count} files"
