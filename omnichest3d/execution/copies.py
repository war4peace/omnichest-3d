"""Whether a pack already holds a set of files - the one definition of a copy -
and removing a folder that is one.

**A set of files is held by a pack when the bytes of each are somewhere in that
pack at least once**, whatever their names and wherever they sit in it. Nothing
is lost by deleting such a set. Asking for each file as many times as the set
holds it would be too strict: a folder holding its own content twice, the other
pack once, would be no copy. Every feature that compares copies asks here, so
their rules cannot differ.

**What is proved is what the index holds** (content_index.is_indexed_content):
not the tool's own `_img_` previews, which are drawn again from the
models, nor what a Mac leaves, but the original images an archive
brought, which nothing can draw again.

**Proved again on disk at the moment of the delete**, since an index can
be days old: every file of the folder still the size and time its row
says, and the other pack still holding each of their bytes in a file the
size and time ITS row says.
"""

from __future__ import annotations

import logging
from collections import defaultdict
import os
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import deletions, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import content_index, covers, junk, reconcile
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.library_db import handover
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.report.render import format_size_short

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Lacking:
    """A file of a folder whose bytes the other pack does not hold."""

    #: Its path inside the folder.
    path: str
    size_bytes: int
    is_model: bool

    @property
    def size(self) -> str:
        return format_size_short(self.size_bytes)


def in_pack(folder: str, inside: str) -> str:
    """A path inside `folder` as its path in the pack ("" the pack)."""
    return f"{folder}/{inside}" if folder else inside


def _within(folder: str) -> tuple[str, tuple]:
    """The condition picking a folder's rows of a pack out of an index
    table, and its arguments after the pack's id: a range the (pack_id,
    relative_path) index answers, or the whole pack for ""."""
    if not folder:
        return "pack_id = ?", ()
    return "pack_id = ? AND relative_path >= ? AND relative_path < ?", (folder + "/", folder + "0")


def still_indexed(conn: sqlite3.Connection, pack_id: int, folder: str) -> bool:
    """Whether the index still holds a file in a folder of a pack ("" the
    whole pack). A folder a removal took has none: remove_folder forgets
    its rows as it goes."""
    where, args = _within(folder)
    return conn.execute(f"SELECT 1 FROM pack_files WHERE {where} LIMIT 1", (pack_id, *args)).fetchone() is not None


def folder_files(conn: sqlite3.Connection, pack_id: int, folder: str) -> dict[str, sqlite3.Row]:
    """The index's rows for the files a folder of a pack holds ("" the
    whole pack), by their path inside the folder."""
    where, args = _within(folder)
    rows = conn.execute(
        f"SELECT relative_path, size_bytes, mtime_ns, sha256 FROM pack_files WHERE {where}", (pack_id, *args)
    )
    cut = len(folder) + 1 if folder else 0
    return {row["relative_path"][cut:]: row for row in rows}


def lacking(
    conn: sqlite3.Connection, pack_id: int, folder: str, files: dict[str, sqlite3.Row], holder_id: int
) -> tuple[Lacking, ...]:
    """The files of `folder` in pack `pack_id` whose bytes pack
    `holder_id` holds nowhere: models first, then by path. Empty when the
    holder holds them all - the folder is a copy."""
    held = {
        row[0] for row in conn.execute("SELECT DISTINCT sha256 FROM pack_files WHERE pack_id = ?", (holder_id,))
    }
    missing = [(inside, row) for inside, row in files.items() if row["sha256"] not in held]
    if not missing:
        return ()
    where, args = _within(folder)
    cut = len(folder) + 1 if folder else 0
    models = {
        row[0][cut:] for row in conn.execute(f"SELECT relative_path FROM models WHERE {where}", (pack_id, *args))
    }
    found = [Lacking(inside, row["size_bytes"], inside in models) for inside, row in missing]
    return tuple(sorted(found, key=lambda each: (not each.is_model, each.path)))


def holders(
    conn: sqlite3.Connection, pack_id: int, folder: str, *, among: Path, besides: Iterable[int] = ()
) -> list[sqlite3.Row]:
    """The packs directly in the folder `among` (a category) that hold
    every file of `folder` in pack `pack_id`, by name: never the pack
    itself, nor any in `besides`. One query, the content index's sha256
    index doing the work: a pack is counted for each distinct content of
    the folder it holds."""
    start, end = folder + "/", folder + "0"
    shas = "SELECT DISTINCT sha256 FROM pack_files WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?"
    total = conn.execute(f"SELECT COUNT(*) FROM ({shas})", (pack_id, start, end)).fetchone()[0]
    if not total:
        return []
    rows = conn.execute(
        f"""
        SELECT p.id, p.display_name, p.stl_out_path FROM packs p
        JOIN (
            SELECT pack_id FROM pack_files WHERE sha256 IN ({shas})
            GROUP BY pack_id HAVING COUNT(DISTINCT sha256) = ?
        ) h ON h.pack_id = p.id
        WHERE p.id != ? ORDER BY p.display_name COLLATE NOCASE
        """,
        (pack_id, start, end, total, pack_id),
    ).fetchall()
    skip = set(besides)
    return [row for row in rows if row["id"] not in skip and Path(row["stl_out_path"]).parent == among]


class ProvesNothing:
    """What is left out of every comparison in one library: an empty file,
    whose bytes every empty file shares; junk of the kinds the library
    switches on, by its name; and the junk the Junk page's last look
    confirmed by its content - a Mac's `_name` among it, which its name
    alone cannot say - while the file is still as that look found it."""

    def __init__(self, config: Config, conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> None:
        self._kinds = junk.kinds_of(library)
        self._looked: dict[int, set[tuple[str, int, int]]] = defaultdict(set)
        record = junk.load(config.config_path, library)
        for f in record.files if record is not None else ():
            if f.kind in self._kinds:
                self._looked[f.pack_id].add((f.path, f.size_bytes, f.mtime_ns))
        self._conn = conn

    def of(self, pack_id: int) -> Callable[[str, int], bool]:
        """For one pack: (its path, its size) -> left out."""
        confirmed: set[str] = set()
        if self._looked.get(pack_id):
            for path, size, mtime in self._looked[pack_id]:
                row = self._conn.execute(
                    "SELECT size_bytes, mtime_ns FROM pack_files WHERE pack_id = ? AND relative_path = ?",
                    (pack_id, path),
                ).fetchone()
                if row is not None and (row[0], row[1]) == (size, mtime):
                    confirmed.add(path)
        kinds = self._kinds
        return lambda path, size: (
            size == 0 or path in confirmed or junk.proves_nothing(path.rsplit("/", 1)[-1], size, kinds)
        )


def prove_again(
    conn: sqlite3.Connection,
    pack_id: int,
    folder: str,
    source: Path,
    holder_id: int,
    holder_dir: Path,
    holder_name: str,
    ignore: Callable[[str, int], bool] | None = None,
) -> str | None:
    """`folder` of pack `pack_id`, at `source`, proved a copy of the pack
    at `holder_dir` once more, on disk. None when proved, otherwise why
    it stays. The holder may be the pack itself (execution/duplicates.py):
    the folder's own files then prove nothing. `ignore` - (its path in
    the pack, its size) - names what proves nothing either way
    (ProvesNothing)."""
    rows = folder_files(conn, pack_id, folder)
    originals = set(library_db.pack_original_images(conn, pack_id))
    need: set[bytes] = set()
    unreadable: list[OSError] = []
    for top, _dirs, files in os.walk(source, onerror=unreadable.append):
        for name in files:
            path = Path(top) / name
            inside = path.relative_to(source).as_posix()
            if not content_index.is_indexed_content(in_pack(folder, inside), originals):
                continue
            row = rows.get(inside)
            if row is None:
                return "it holds a file put in since it was indexed"
            if ignore is not None and ignore(in_pack(folder, inside), row["size_bytes"]):
                continue
            try:
                found = os.lstat(path)
            except OSError:
                return "a file in it could not be looked at"
            if not library_db.as_indexed(found, row["size_bytes"], row["mtime_ns"]):
                return "a file in it changed since it was indexed"
            need.add(row["sha256"])
    if unreadable:
        return "part of it could not be read"
    have: set[bytes] = set()
    own = folder + "/" if holder_id == pack_id else None
    for row in conn.execute(
        "SELECT relative_path, size_bytes, mtime_ns, sha256 FROM pack_files WHERE pack_id = ?", (holder_id,)
    ):
        if row["sha256"] not in need or row["sha256"] in have:
            continue
        if own is not None and row["relative_path"].startswith(own):
            continue
        try:
            found = os.lstat(holder_dir / row["relative_path"])
        except OSError:
            continue
        if library_db.as_indexed(found, row["size_bytes"], row["mtime_ns"]):
            have.add(row["sha256"])
    if need - have:
        return f"“{holder_name}” changed since it was indexed"
    return None


def remove_folder(
    conn: sqlite3.Connection,
    config: Config,
    *,
    pack_id: int,
    pack_dir: Path,
    folder: str,
    holder_id: int,
    holder_dir: Path,
    holder_name: str,
    named: str,
    what: str,
    where: str,
    files: int,
    who: str,
    ignore: Callable[[str, int], bool] | None = None,
    prefer: str = "",
    listed: str = "",
) -> tuple[str, str] | None:
    """One copy deleted: what a person did in it asked again, proved again
    on disk, what a person did handed over to the holder (handover, its
    folder `prefer` first), then a line in the deletions log before its
    first file goes, its folder removed with proof, its rows after
    (library_db.forget_folder_in_pack), and a line saying so - one
    deletion (deletions.deleting), which takes the folders above it that
    it alone was in. `named` names its pack, `what` the folder and `where`
    the pack holding its files, for the log: a folder left empty is said
    as in `named`. `listed` is why, on the list of what adding a library
    changed (omnichest3d/change_list.py). None when it is gone; ("kept",
    why) when what a person did cannot all pass, or it could not be
    proved, and it stays untouched; ("failed", why) when its removal
    stopped part-way, the pack then read again so its rows say what is
    left - what was handed over stays handed over, on a model holding the
    same bytes."""
    source = pack_dir / folder
    handed = handover.to_twins(conn, pack_id, pack_dir, folder, holder_id, holder_dir, prefer)
    if handed.keeps:
        logger.info("%s kept %s: %s", who, what, handed.kept)
        return "kept", handed.kept
    unproved = prove_again(conn, pack_id, folder, source, holder_id, holder_dir, holder_name, ignore)
    if unproved is not None:
        logger.info("%s kept %s: not proved a copy of %s - %s", who, what, where, unproved)
        return "kept", unproved
    if handed.did:
        handover.give(conn, handed, holder_id)
        deletions.log.info("%s gave %s of %s to %s before deleting it", who, handed.did, what, where)
    why = f"every one of its {files} files is already in {where}"
    with deletions.deleting(who, pack_dir, named, what, why, config_path=config.config_path, listed=listed) as going:
        removal = going.tree(folder)
        if removal.done:
            models = library_db.forget_folder_in_pack(conn, pack_id, folder)
            going.said(f"a copy of {where}, {models} model(s)")
            return None
        reconcile.refresh_pack(conn, pack_id, pack_dir, load_with_override(config.config_path))
    return "failed", f"could not be deleted: {removal.describe()}"


def find_cover_again(conn: sqlite3.Connection, pack_id: int, pack_dir: Path, marketing_db) -> None:
    """A cover found for a pack whose cover went with a folder removed
    from it, as a merge finds one: execution/duplicates.py's and
    execution/duplicate_pairs.py's removals call it once a pack has lost
    its cover."""
    try:
        scan = scan_pack(pack_dir)
        if covers.detect_cover(conn, pack_id, pack_dir, pack_dir.name, scan.manifest_entries, marketing_db):
            covers.render_and_record(conn, pack_id, pack_dir)
            library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES)
    except Exception:  # noqa: BLE001 - a cover is never worth a failed removal
        logger.exception("could not find a cover again for pack %d at %s", pack_id, pack_dir)
