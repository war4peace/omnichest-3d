"""A model's full-size preview in `_img_` that this tool drew, and nobody
else's: what may go when the model does, or when it is found corrupted.

**This tool's, and nobody else's**: not a picture the archive brought
(`pack_original_images` - `_img_` is content when an author filled it),
not the pack's cover, and not one another model in the same folder draws.
`X.stl` beside `X.lys` each have their own, `_img_/X.stl.jpg` and
`_img_/X.lys.jpg` (`preview_by_name`), or one keeps `_img_/X.jpg` and the
other is named by its whole name; two drawn by an old version still share
`_img_/X.jpg`, until the thumbnail backfill gives it to the one it shows
(execution/shared_previews.py), and until then it is neither's. Delete
files (execution/pack_file_deletion.py) asks it of the files it deletes.

**A corrupted model gets no preview, in the tool or on disk**. A render
of a damaged file is its sound part, which looks whole in Explorer, where
no badge follows it. The backfill writes none for a model it finds
corrupted (thumbnailing._stored), and remove_corrupted_previews takes the
one this tool wrote before the verdict: the backfill asks it at the end
of a pass, and Check them at the end of its run, so a verdict from
either, or from the 3D view's first look, is followed on the share. Each
removal is a line in the deletions log, before and after, with the
share's second copy looked for (deletions.remove_file).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from pathlib import Path, PurePosixPath

from omnichest3d import deletions, library_db, library_folders, previews_folder
from omnichest3d.paths import ensure_within

logger = logging.getLogger(__name__)


def folder_refusal(img_dir: Path, library_root: Path | None) -> str:
    """Why `img_dir` is no place for this tool's pictures, or "" when it
    is one: none is written into it, and none in it is taken for a model's
    drawing. `library_root` is the library the model's pack is in, and
    None for a pack outside every library.

    An `_img_` folder that is itself a link is refused outright -
    `make_dirs` would accept it, and every preview would land wherever
    it points, or be another pack's. A folder that resolves outside the
    library, through a linked parent, is refused too. Intake removes every
    link an archive carries in (execution/dispatch.drop_symlinks), so this
    is for the library that never passed through intake: packs reconcile
    adopted, or folders arranged by hand.
    """
    if img_dir.is_symlink():
        return f"full-size preview not written: {img_dir} is a symbolic link"
    if library_root is None:
        return f"full-size preview not written: {img_dir} is in no library"
    try:
        ensure_within(img_dir, library_root, action="write a preview into", root_label="the library")
    except RuntimeError as exc:
        return f"full-size preview not written: {exc}"
    return ""


class ToolPreviews:
    """One pack's rule for which `_img_` previews are this tool's and
    nobody else's - read once, asked of each model."""

    def __init__(self, conn: sqlite3.Connection, pack_id: int) -> None:
        self._conn = conn
        self._pack_id = pack_id
        self._originals = set(library_db.pack_original_images(conn, pack_id))
        cover = library_db.get_pack_cover(conn, pack_id)
        self._covers = {cover["relative_path"], cover["video_path"]} if cover is not None else set()
        self._models: dict[str, dict[str, bool]] = {}

    def of(self, relative: str) -> list[str]:
        """The paths in the pack of the model at `relative`'s previews that
        are this tool's and nobody else's - whether or not they are there.
        A preview named by the model's whole name is its alone; one named
        by its stem is not while another model there has it too."""
        model = PurePosixPath(relative)
        folder = "" if str(model.parent) == "." else str(model.parent)
        beside = self._in(folder)
        by_name = beside.get(relative, False)
        if not by_name and any(
            PurePosixPath(other).stem == model.stem and not theirs
            for other, theirs in beside.items()
            if other != relative
        ):
            return []  # another model there draws the same preview
        return [
            p
            for p in previews_folder.previews_of(relative, by_name)
            if p not in self._originals and p not in self._covers
        ]

    def _in(self, folder: str) -> dict[str, bool]:
        """The models directly in `folder` of the pack, as the rows are
        now, each with whether its preview is named by its whole name."""
        if folder not in self._models:
            if folder:
                rows = self._conn.execute(
                    "SELECT relative_path, preview_by_name FROM models "
                    "WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
                    (self._pack_id, folder + "/", folder + "0"),
                )
            else:
                rows = self._conn.execute(
                    "SELECT relative_path, preview_by_name FROM models "
                    "WHERE pack_id = ? AND instr(relative_path, '/') = 0",
                    (self._pack_id,),
                )
            self._models[folder] = {
                path: bool(by_name)
                for path, by_name in rows
                if str(PurePosixPath(path).parent) == (folder or ".")
            }
        return self._models[folder]


def remove(
    pack_dir: Path, preview: str, who: str, named: str, why: str, *, emptied: list[str] | None = None
) -> deletions.Removal | None:
    """One preview removed with proof, a deletion of its own
    (deletions.deleting): the removal - gone once it is `done`, kept
    with the share's reason otherwise - or None when there was none to
    remove (not there, or no file). An `_img_` left empty goes too, and
    the folders above it it alone was in; `emptied`, when given, is told
    which."""
    path = pack_dir / preview
    try:
        found = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(found.st_mode):
        return None
    with deletions.deleting(who, pack_dir, named, f"{preview} from {named}", why) as going:
        removal = going.file(preview)
    if emptied is not None:
        emptied.extend(going.emptied)
    return removal


def remove_corrupted_previews(conn: sqlite3.Connection, folder_id: int | None, who: str) -> int:
    """The previews this tool drew of the library's models found corrupted
    - every library's for None - removed from the share; how many. A
    library that cannot be written now is left as it is, for the next
    pass. Never a picture the archive brought, the cover, or one another
    model in the folder draws."""
    rows = conn.execute(
        "SELECT p.id AS pack_id, p.stl_out_path, p.display_name, p.folder_id, m.relative_path "
        "FROM model_checks k JOIN models m ON m.id = k.model_id JOIN packs p ON p.id = m.pack_id "
        "WHERE k.kind IS NOT NULL AND (? IS NULL OR p.folder_id = ?) ORDER BY p.id, m.relative_path",
        (folder_id, folder_id),
    ).fetchall()
    removed = 0
    refused: dict[int, str | None] = {}
    rules: dict[int, ToolPreviews] = {}
    for row in rows:
        library_id = row["folder_id"]
        if library_id not in refused:
            library = library_folders.folder(conn, library_id) if library_id is not None else None
            refused[library_id] = (
                "no library" if library is None else library_folders.refusal(conn, library, "cleaned").sentence
            )
        if refused[library_id] is not None:
            continue
        rule = rules.setdefault(row["pack_id"], ToolPreviews(conn, row["pack_id"]))
        named = f"the pack “{row['display_name']}” (pack {row['pack_id']})"
        for preview in rule.of(row["relative_path"]):
            why = f"the preview of {row['relative_path']}, found corrupted"
            removal = remove(Path(row["stl_out_path"]), preview, who, named, why)
            removed += removal is not None and removal.done
    if removed:
        logger.info("removed %d preview(s) drawn of models found corrupted", removed)
    return removed
