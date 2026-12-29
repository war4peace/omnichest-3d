"""Files a Mac leaves behind in a library: found by every reading, listed
on an admin page, and removed when an admin presses for it.

A Mac leaves files of its own on every share it opens, and an archive
carries them along. They are found and removed, with care not to take a
useful file. What counts is macos_metadata.py's to say - its name rule
decides what is looked at, and the content of each file what goes. One
library held 21,636 such files, in `.DS_Store`, `._` forks, 1,005
`__MACOSX` folders and 23 iCloud placeholders, and seven of its packs
held nothing else.

**Found by the reading, at no cost of its own.** A reading walks every
pack folder of the library anyway (execution/pack_scan.py), and what it
saw is all the finding needs: of_scan() groups the names the rule
matches, each metadata folder as one entry. At the end of a whole
reading the library's record is written to
`macos_leftovers/<library id>.json` in the config folder, replacing the
last one; a dry run or a stopped reading writes none. Opening each file
waits for the removal, which visits only the packs the record names -
not the 11,787 a second walk would.

**Or by a look of its own** (look_for_leftovers()): the same walk, and
the same record, from the page's *Look for them*, in the import slot -
the content index never records a Mac's own files, so the Junk look
cannot see them, and a library not read lately would have no list and no
link to one.

**Removed when an admin presses for it**, from the page that lists what
the record holds: the button removes what the page showed, and nothing
else (remove_leftovers()). A pack whose folder held nothing else goes
with them - folder and row, as Delete Pack would take it - and the page
names each such pack before anything is pressed. A file whose content is
not what its name says is kept, and named.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, change_list, deletions, library_db, library_folders, locked_leftovers
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import PackScan, scan_pack
from omnichest3d.execution.signatures import manifest_hash_from_entries
from omnichest3d.macos_metadata import (
    is_macos_metadata_name,
    is_macos_metadata_path,
    strip_entry,
    strip_macos_metadata,
)
from omnichest3d.paths import ensure_within, pack_folder_within_library
from omnichest3d.execution import look_records

logger = logging.getLogger(__name__)

#: The import slot's job that removes them, and the one that looks for
#: them.
LEFTOVERS_ACTION = "macos_leftovers_removing"
LOOK_ACTION = "macos_leftovers_looking"

_PLACEHOLDER = re.compile(r"\.(.+)\.icloud", re.DOTALL)


@dataclass(frozen=True)
class Leftover:
    """One file the name rule matched, or one folder of them counted
    whole."""

    #: Inside its pack's folder; inside the library for one outside
    #: every pack.
    path: str
    folder: bool = False
    files: int = 1
    size: int = 0

    @property
    def stands_for(self) -> str | None:
        """The file an iCloud placeholder stands for, which never arrived."""
        match = None if self.folder else _PLACEHOLDER.fullmatch(PurePosixPath(self.path).name)
        return match.group(1) if match else None


@dataclass(frozen=True)
class PackLeftovers:
    #: The pack's folder inside the library, "Category/Pack".
    pack: str
    leftovers: tuple[Leftover, ...]
    #: No other file in the folder: the pack goes with them.
    nothing_else: bool = False

    @property
    def files(self) -> int:
        return sum(leftover.files for leftover in self.leftovers)

    @property
    def size(self) -> int:
        return sum(leftover.size for leftover in self.leftovers)

    def kinds(self) -> str:
        """What the folder holds, in words for the page."""
        return describe_kinds(self.leftovers)


def describe_kinds(leftovers: tuple[Leftover, ...]) -> str:
    """"2 .DS_Store, 5 ._ files, 1 __MACOSX folder (1,203 files)" - each
    kind there is, by its count."""
    names = [PurePosixPath(leftover.path).name for leftover in leftovers if not leftover.folder]
    counts = [
        (sum(name.lower() == ".ds_store" for name in names), ".DS_Store", ".DS_Store"),
        (sum(name.startswith("._") for name in names), "._ file", "._ files"),
        (sum(leftover.stands_for is not None for leftover in leftovers), "iCloud placeholder", "iCloud placeholders"),
        (sum(name == "Icon\r" for name in names), "folder icon", "folder icons"),
    ]
    parts = [f"{count:,} {one if count == 1 else many}" for count, one, many in counts if count]
    folders = [leftover for leftover in leftovers if leftover.folder]
    if folders:
        inside = sum(leftover.files for leftover in folders)
        named = {PurePosixPath(leftover.path).name for leftover in folders}
        word = named.pop() if len(named) == 1 else "metadata"
        parts.append(
            f"{len(folders):,} {word} folder{'' if len(folders) == 1 else 's'}"
            + (f" ({inside:,} file{'' if inside == 1 else 's'})" if inside else "")
        )
    return ", ".join(parts)


@dataclass(frozen=True)
class Found:
    """A library's record: what its last whole reading found."""

    looked_at: str
    #: The library's folder when it was read, so a record outlives
    #: neither a re-pointed library nor a forgotten one whose id is taken.
    library_path: str
    packs: tuple[PackLeftovers, ...] = ()
    #: At the library's top or in a category folder, where no pack is.
    outside: tuple[Leftover, ...] = ()
    #: What a removal kept because its content is not what its name
    #: says, inside the library.
    kept: tuple[str, ...] = ()

    @property
    def files(self) -> int:
        return sum(pack.files for pack in self.packs) + sum(leftover.files for leftover in self.outside)

    @property
    def size(self) -> int:
        return sum(pack.size for pack in self.packs) + sum(leftover.size for leftover in self.outside)

    @property
    def going_packs(self) -> tuple[PackLeftovers, ...]:
        return tuple(pack for pack in self.packs if pack.nothing_else)

    @property
    def placeholders(self) -> tuple[tuple[str, str], ...]:
        """(pack, the file a placeholder stands for), each."""
        return tuple(
            (pack.pack, leftover.stands_for)
            for pack in self.packs
            for leftover in pack.leftovers
            if leftover.stands_for is not None
        )

    @property
    def empty(self) -> bool:
        return not self.packs and not self.outside


def of_scan(scan: PackScan) -> tuple[tuple[Leftover, ...], bool]:
    """What one pack folder's walk saw that the name rule matches, each
    metadata folder (`__MACOSX/`) one entry with its files counted; and
    whether that is all the folder holds - never said of a folder the
    walk could not see all of."""
    singles: list[Leftover] = []
    folders: dict[str, list[int]] = {}
    others = 0
    for scanned in scan.files:
        parts = scanned.relative_path.split("/")
        top = next((n for n, part in enumerate(parts) if is_macos_metadata_name(part)), None)
        if top is None:
            others += 1
        elif top == len(parts) - 1:
            singles.append(Leftover(scanned.relative_path, size=scanned.size_bytes))
        else:
            counted = folders.setdefault("/".join(parts[: top + 1]), [0, 0])
            counted[0] += 1
            counted[1] += scanned.size_bytes
    leftovers = tuple(
        sorted(
            singles + [Leftover(path, True, files, size) for path, (files, size) in folders.items()],
            key=lambda leftover: leftover.path,
        )
    )
    nothing_else = (
        bool(leftovers) and not others and not scan.has_unknowns and not scan.unreadable_files and not scan.unnamed
    )
    return leftovers, nothing_else


# --- the record ---------------------------------------------------------------------------


def _leftover_json(leftover: Leftover) -> list:
    return [leftover.path, leftover.folder, leftover.files, leftover.size]


def save(config_path: Path, folder_id: int, found: Found) -> None:
    look_records.save(
        config_path,
        look_records.MACOS_LEFTOVERS,
        folder_id=folder_id,
        library_path=found.library_path,
        looked_at=found.looked_at,
        body={
            "packs": [
                {
                    "pack": pack.pack,
                    "nothing_else": pack.nothing_else,
                    "leftovers": [_leftover_json(leftover) for leftover in pack.leftovers],
                }
                for pack in found.packs
            ],
            "outside": [_leftover_json(leftover) for leftover in found.outside],
            "kept": list(found.kept),
        },
    )


def load(config_path: Path, library: library_folders.LibraryFolder) -> Found | None:
    """The library's record, or None when no whole reading has written
    one for it as it is now (look_records.load, which reads it once per
    reading: the Libraries page asks on every 3-second poll)."""

    def decode(looked_at: str, data: dict) -> Found:
        return Found(
            looked_at=looked_at,
            library_path=str(library.path),
            packs=tuple(
                PackLeftovers(
                    str(pack["pack"]),
                    tuple(Leftover(str(p), bool(d), int(n), int(z)) for p, d, n, z in pack["leftovers"]),
                    bool(pack["nothing_else"]),
                )
                for pack in data["packs"]
            ),
            outside=tuple(Leftover(str(p), bool(d), int(n), int(z)) for p, d, n, z in data["outside"]),
            kept=tuple(str(path) for path in data.get("kept", ())),
        )

    return look_records.load(config_path, look_records.MACOS_LEFTOVERS, library, decode)


def record_reading(
    config_path: Path,
    library: library_folders.LibraryFolder,
    packs: list[PackLeftovers],
    outside: list[Leftover],
) -> None:
    """A whole reading's or a look's finding, replacing the library's last
    record. Its stamp is what a removal is held to, kept to the
    microsecond (look_records.stamp): a look made within the second of the
    reading before it would have carried that reading's stamp."""
    save(
        config_path,
        library.id,
        Found(
            looked_at=look_records.stamp(),
            library_path=str(library.path),
            packs=tuple(sorted(packs, key=lambda pack: pack.pack)),
            outside=tuple(sorted(outside, key=lambda leftover: leftover.path)),
        ),
    )


def forget(config_path: Path, folder_id: int) -> None:
    """A forgotten library's record goes with it."""
    look_records.forget(config_path, look_records.MACOS_LEFTOVERS, folder_id)


# --- the look -----------------------------------------------------


@dataclass
class Looked:
    """What a look did, so far and in the end."""

    #: Pack folders to look in, and looked in.
    total: int = 0
    visited: int = 0
    files: int = 0
    found: Found | None = None
    finished: bool = False
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        from omnichest3d.report.render import format_size

        found = self.found
        if not self.finished or found is None:
            lines = [
                f"Stopped after {self.visited:,} of {self.total:,} packs; nothing was kept. Press Refresh to finish."
            ]
        elif found.empty:
            lines = ["Found nothing a Mac left behind."]
        else:
            packs = len(found.packs)
            line = (
                f"Found {found.files:,} file{'' if found.files == 1 else 's'} a Mac left behind "
                f"({format_size(found.size)}) in {packs:,} pack{'' if packs == 1 else 's'}"
            )
            if found.outside:
                line += f", and {len(found.outside):,} where no pack is"
            line += "."
            going = len(found.going_packs)
            if going == 1:
                line += " 1 of the packs holds nothing else, and goes with them: the page names it."
            elif going:
                line += f" {going:,} of the packs hold nothing else, and go with them: the page names them."
            lines = [line]
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


def look_for_leftovers(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Looked], None] | None = None,
) -> Looked:
    """Walk library `folder_id`'s pack folders, and what sits at its top
    or in a category, as a whole reading does, and keep what a Mac left
    as the library's record - the one a reading writes, so the page and
    its removal read it alike. A stopped look keeps nothing: the record
    before it stays. A library whose share is not there is refused,
    never recorded as holding nothing, in the sentence every look's
    refusal says (library_folders.read_refusal). It only reads."""
    # reconcile reads this module for of_scan, so its walk comes in here.
    from omnichest3d.execution.reconcile import SKIP_MACOS, walk_pack_dirs

    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise LeftoversRefused("There is no such library.")
        refusal = library_folders.read_refusal(conn, library)
    finally:
        conn.close()
    if refusal is not None:
        raise LeftoversRefused(refusal)

    result = Looked()
    pack_dirs, skipped = walk_pack_dirs(library.path, result.access)
    outside = [Leftover(note.path, folder=note.folder, files=0) for note in skipped if note.kind == SKIP_MACOS]
    result.total = len(pack_dirs)
    if on_progress is not None:
        on_progress(result)
    packs: list[PackLeftovers] = []
    for pack_dir in pack_dirs:
        if is_cancelled(cancel):
            return result
        leftovers, nothing_else = of_scan(scan_pack(pack_dir, result.access))
        if leftovers:
            packs.append(PackLeftovers(pack_dir.relative_to(library.path).as_posix(), leftovers, nothing_else))
            result.files += sum(leftover.files for leftover in leftovers)
        result.visited += 1
        if on_progress is not None and (result.visited % 50 == 0 or result.visited == result.total):
            on_progress(result)
    record_reading(config.config_path, library, packs, outside)
    result.found = load(config.config_path, library)
    result.finished = True
    result.access.log_summary("the library")
    return result


# --- the removal -------------------------------------------------------------------------


class LeftoversRefused(RuntimeError):
    """The removal cannot start: the sentence says why."""


@dataclass
class Removed:
    """What a removal did, so far and in the end."""

    #: Packs and entries outside packs, to visit and visited.
    total: int = 0
    visited: int = 0
    files: int = 0
    size: int = 0
    packs_cleaned: int = 0
    #: Packs whose folder held nothing else, deleted with its row.
    packs_deleted: list[str] = field(default_factory=list)
    #: A pack whose folder would not go, or a file the share would not
    #: delete, and why.
    not_deleted: list[str] = field(default_factory=list)
    #: Inside the library: kept, not what its name says.
    kept: list[str] = field(default_factory=list)
    #: Listed, and gone since.
    gone: int = 0
    finished: bool = False
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        from omnichest3d.report.render import format_size

        lines = [
            f"Removed {self.files:,} file{'' if self.files == 1 else 's'} a Mac leaves behind "
            f"({format_size(self.size)}) from {self.packs_cleaned + len(self.packs_deleted):,} "
            f"pack{'' if self.packs_cleaned + len(self.packs_deleted) == 1 else 's'}."
        ]
        if self.packs_deleted:
            lines.append(
                f"Deleted {len(self.packs_deleted):,} pack{'' if len(self.packs_deleted) == 1 else 's'} "
                f"that held nothing else: {', '.join(self.packs_deleted)}."
            )
        if self.not_deleted:
            lines.append("Not deleted: " + "; ".join(self.not_deleted) + ".")
        if self.kept:
            lines.append(
                f"Kept {len(self.kept):,} file{'' if len(self.kept) == 1 else 's'} whose content is not what "
                f"{'its name says' if len(self.kept) == 1 else 'their names say'}: "
                + ", ".join(self.kept[:20])
                + (f" and {len(self.kept) - 20:,} more" if len(self.kept) > 20 else "")
                + "."
            )
        if self.gone:
            lines.append(f"{self.gone:,} listed {'was' if self.gone == 1 else 'were'} already missing.")
        if not self.finished:
            lines.append(f"Stopped after {self.visited:,} of {self.total:,}; Remove them again finishes it.")
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


def remove_leftovers(
    config: Config,
    folder_id: int,
    looked_at: str,
    *,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[Removed], None] | None = None,
) -> Removed:
    """Remove what library `folder_id`'s record holds - the record the
    page showed, stamped `looked_at` - each file opened first, on the
    worker's own connection. Refused with LeftoversRefused, before
    anything goes, when the library is not there, may not be written, or
    has been read again since. `who` is for the deletions log."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise LeftoversRefused("There is no such library.")
        # The library first, as every step's action asks it: its refusal
        # is the sentence the step's page draws.
        try:
            library_folders.refuse_writes(conn, library, "removed")
        except library_folders.WriteRefused as exc:
            raise LeftoversRefused(str(exc)) from exc
        found = load(config.config_path, library)
        if found is None or found.looked_at != looked_at:
            raise LeftoversRefused("The library has been read again since the page was drawn: look at the list again.")

        entries: list[PackLeftovers | Leftover] = [*found.packs, *found.outside]
        result = Removed(total=len(entries))
        rest: list[PackLeftovers | Leftover] = []
        for n, entry in enumerate(entries):
            if is_cancelled(cancel):
                rest = entries[n:]
                break
            if isinstance(entry, PackLeftovers):
                _remove_from_pack(conn, config, library, entry, who, result)
            else:
                _remove_outside(library, entry, who, result)
            result.visited += 1
            if on_progress is not None:
                on_progress(result)
        else:
            result.finished = True
        # What is still to do stays listed, and what was kept is named,
        # under the same stamp: Remove them again finishes a stopped one.
        save(
            config.config_path,
            library.id,
            replace(
                found,
                packs=tuple(entry for entry in rest if isinstance(entry, PackLeftovers)),
                outside=tuple(entry for entry in rest if isinstance(entry, Leftover)),
                kept=found.kept + tuple(result.kept),
            ),
        )
    finally:
        conn.close()
    result.access.log_summary("the library")
    return result


def _remove_from_pack(
    conn: sqlite3.Connection,
    config: Config,
    library: library_folders.LibraryFolder,
    pack: PackLeftovers,
    who: str,
    result: Removed,
) -> None:
    folder = library.path / pack.pack
    try:
        pack_folder_within_library(folder, library.path, action="clean up")
    except RuntimeError as exc:
        result.not_deleted.append(f"{pack.pack}: {exc}")
        return
    if not os.path.lexists(folder):
        result.gone += 1
        return
    # A deletion of its own (deletions.deleting): the line before the
    # sweep and the line after, what the share would not delete in it.
    with deletions.deleting(who, folder, pack.pack, f"files a Mac leaves behind from {pack.pack}") as going:
        listed: list[change_list.Making] = []
        stripped = strip_macos_metadata(folder, tally=result.access, naming=_naming(going, listed))
        for change in listed:
            change.done_if_gone()
        going.made(stripped.files_removed, stripped.refused)
        going.said(stripped.describe())
    result.files += stripped.files_removed
    result.size += stripped.bytes_removed
    result.kept.extend(f"{pack.pack}/{kept}" for kept in stripped.kept)
    result.not_deleted.extend(f"{pack.pack}/{where}: {why}" for where, why in stripped.refused)
    row = library_db.find_pack_by_stl_out_path(conn, str(folder))
    others, _locked = locked_leftovers.files_below(folder)

    if pack.nothing_else and not others:
        # The page named it as going with them. A pack with a row goes as
        # Delete pack takes one: a line before and after, files first and
        # the row once they are proven gone, the pack read again when they
        # are not. Imported here: the reading imports this module.
        because = f"it held only files a Mac leaves behind ({stripped.describe()})"
        if row is not None:
            from omnichest3d.execution import pack_deletion

            problem = pack_deletion.delete_pack(conn, config, row, who, because=because, listed=_NOTHING_ELSE)
            if problem is not None:
                result.not_deleted.append(f"{pack.pack}: {problem}")
                return
            result.packs_deleted.append(pack.pack)
            return
        # A folder no row is for: a deletion of its own, as every
        # delete is (deletions.deleting).
        what = f"the folder {pack.pack!r}"
        with deletions.deleting(
            who, folder, what, why=because, config_path=config.config_path, listed=_NOTHING_ELSE
        ) as going:
            removal = going.tree()
            if removal.done:
                going.said(because)
        if not removal.done:
            result.not_deleted.append(f"{pack.pack}: {removal.describe()}")
            return
        result.packs_deleted.append(pack.pack)
        return

    if stripped.empty:
        return
    result.packs_cleaned += 1
    if row is not None:
        keep_row_after_sweep(conn, folder, row["id"])


#: Why a pack goes with what a Mac left, on the list of changes.
_NOTHING_ELSE = "The pack held only files that a Mac leaves behind."


def _naming(going: deletions.Deletion, listed: list[change_list.Making]) -> Callable[[Path], None]:
    """Each file a sweep is about to remove, a line in the deletions log
    by its path inside the deletion's root, and a change begun on the
    list, which the caller ends."""

    def name(path: Path) -> None:
        going.naming([path.relative_to(going.root).as_posix()])
        try:
            size = os.lstat(path).st_size
        except OSError:
            size = 0
        listed.append(
            change_list.begin(change_list.DELETED, change_list.FILE, path, why="Mac leftover.", size_bytes=size)
        )

    return name


def keep_row_after_sweep(conn: sqlite3.Connection, pack_dir: Path, pack_id: int) -> int:
    """A pack's row kept in step with a sweep of its folder - for the
    removal here and for execution/cleanup.py's pass, whose
    _resync_after_sweep says what a sweep can change. The `models` rows
    it removed.

    And the content index's rows the name rule now calls metadata: an
    iCloud placeholder or a lower-case `.ds_store` was indexed by an old
    version, and the size the index sums for the pack goes with them
    (forget_pack_files keeps it)."""
    stale = [
        row["relative_path"]
        for row in library_db.list_models(conn, pack_id)
        if is_macos_metadata_path(row["relative_path"])
    ]
    for relative_path in stale:
        library_db.delete_model(conn, pack_id, relative_path)
    indexed = [path for path in library_db.pack_file_paths(conn, pack_id) if is_macos_metadata_path(path)]
    if indexed:
        library_db.forget_pack_files(conn, pack_id, indexed)

    # One walk, after the sweep, so the hash describes what is on disk
    # now. NULL rather than a hash computed over a subset when the walk
    # could not read something, matching what reconcile stores.
    scan = scan_pack(pack_dir)
    library_db.set_pack_dest_manifest_hash(
        conn,
        pack_id,
        None if not scan.complete else manifest_hash_from_entries(scan.manifest_entries),
    )
    return len(stale)


def _remove_outside(
    library: library_folders.LibraryFolder, leftover: Leftover, who: str, result: Removed
) -> None:
    path = library.path / leftover.path
    try:
        ensure_within(path, library.path, action="clean up", root_label="its library")
    except RuntimeError as exc:
        result.not_deleted.append(f"{leftover.path}: {exc}")
        return
    if not os.path.lexists(path):
        result.gone += 1
        return
    what = f"what a Mac leaves behind at {leftover.path}"
    with deletions.deleting(who, library.path, library.label, what) as going:
        listed: list[change_list.Making] = []
        stripped = strip_entry(path, library.path, _naming(going, listed))
        for change in listed:
            change.done_if_gone()
        going.made(stripped.files_removed, stripped.refused)
        going.said(stripped.describe())
    result.files += stripped.files_removed
    result.size += stripped.bytes_removed
    result.kept.extend(stripped.kept)
    result.not_deleted.extend(f"{where}: {why}" for where, why in stripped.refused)
