"""The archives inside a library's packs (the look; the action is
execution/archives_action.py).

A pack found with archives in it should have them extracted, and its junk
removed. But not every archive holds something new: of the 214 archives inside
the packs of one library, 210 held nothing the library lacks but pictures,
documents and junk, and opening them would have made about 48 GB of copies. So
each archive is one of:

- **a copy**: every file in it that is not a picture, a document, a video, a
  program or junk is in the library already, by size and CRC32 - its own pack
  first (beside_copies). It is to be removed, proved byte for byte first; the
  pictures, documents and videos only it holds go into the pack.
- **to open**: it holds a file the library lacks that is none of those.
  It is to be opened into its pack, then removed.
- **does not open**: its listing fails, and it needs no password - cut short,
  or damaged. Its pack is to be deleted when it holds nothing else; otherwise
  it is listed and stays.
- **kept**: it needs a password, or is one part of a set. Listed, never
  touched.

**The look opens nothing.** Each archive is found from the index - named
`.zip`, `.rar` or `.7z`, or one whose bytes the index found to be one -
and told by its first bytes, so a Mac's Finder data named `_x.zip` is no
archive. It is listed with the archive's own headers
(`archive_tools.list_archive_contents`): every file's size and CRC32,
none of its content read. An archive nested in one, when what decides is
what the nested one holds, is pulled out alone into `stl_tmp` and listed
the same way, then removed.

**A name junk only by what is in it is content here**: a `_name` is a
Mac's Finder data only once its bytes say so, and an archive's are not
read - so an archive holding a `_Base.stl` the library lacks is opened,
never called a copy.

**Kept as a record** (`<config>/archives/<library id>.json`), as the Junk
look's is: the page draws from it, and the action is held to its
fingerprint (listing()). What is listed of a pack whose archive does not
open - whether the pack goes - is asked of the database each time.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from omnichest3d.discovery import multipart, volume_sets
from omnichest3d.discovery.models import SourceFile
from omnichest3d.discovery.rar_volume_header import probe_rar_volume
from omnichest3d import access_problems, content_kinds, file_head, library_db, library_folders, scratch_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import ARCHIVE_EXTS
from omnichest3d.execution import junk, look_records
from omnichest3d.execution.archive_tools import (
    ArchiveEntry,
    extract_single_entry,
    list_archive_contents,
    needs_password,
)
from omnichest3d.execution.junk import JunkKind
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.planning.content_verdict import is_model_path

logger = logging.getLogger(__name__)

#: The import slot's jobs: the look, and the action that opens and removes
#: (execution/archives_action.py).
ARCHIVES_LOOK_ACTION = "archives_looking"
ARCHIVES_REMOVE_ACTION = "archives_removing"

#: How much of a file is read to tell an archive by its bytes.
HEAD_BYTES = 64

#: How deep the look follows archives nested in archives.
NESTED_DEPTH = 2

#: What a pack's line names of an archive's new files.
NEW_NAMED = 6

_ALL_KINDS = frozenset(JunkKind)

#: A piece that carries on a set: `.r00`, `.z01`, `.001`. Never an
#: archive of its own, whatever the rest of its folder holds.
_CONTINUATIONS = (multipart.RE_RNN, multipart.RE_SPLIT_ZIP, multipart.RE_7Z_NUM)


def one_of_a_set(pack_dir: Path, relative: str, kind: str, sets: dict[Path, set[str]] | None = None) -> bool:
    """Whether the archive at `relative` is one volume of a set. Acting on
    the first volume alone would delete it and leave the rest behind, so
    the look keeps every one.

    A set is what intake takes for one (discovery/volume_sets.py): named
    like one - `.partN.rar`, `x.rar` beside `x.r00`, `x.zip` beside
    `x.z01`, `x--001.zip` - and not denied by its own files. Two whole
    archives named `x.part1.rar` and `x.part2.rar` are each an archive of
    its own. Every `.rNN`, `.zNN` or `.NNN` piece is one of a set as well,
    and so is a `.rar` whose own header says it is a volume, whatever its
    name.

    `sets` keeps each folder's sets for the rest of one look: a set of
    twenty volumes is read once, not twenty times."""
    folder_part, _slash, name = relative.rpartition("/")
    if any(pattern.match(name) for pattern in _CONTINUATIONS):
        return True
    folder = pack_dir / folder_part
    in_sets = sets.get(folder) if sets is not None else None
    if in_sets is None:
        in_sets = _names_in_sets(folder)
        if sets is not None:
            sets[folder] = in_sets
    if name in in_sets:
        return True
    if kind == "rar":
        try:
            info = probe_rar_volume(pack_dir / relative)
        except OSError:
            return False
        return info is not None and info.is_volume
    return False


def _names_in_sets(folder: Path) -> set[str]:
    """The names of the files in `folder` that are in a set of volumes."""
    try:
        with os.scandir(folder) as entries:
            files = [
                SourceFile(
                    name=entry.name,
                    path=Path(entry.path),
                    size_bytes=entry.stat(follow_symlinks=False).st_size,
                    ext=_ext(entry.name),
                )
                for entry in entries
                if entry.is_file(follow_symlinks=False)
            ]
    except OSError:
        return set()
    _groups, consumed = volume_sets.group(files)
    return consumed


class Verdict(StrEnum):
    COPY = "copy"
    OPEN = "open"
    BROKEN = "broken"
    KEPT = "kept"


@dataclass(frozen=True)
class Archive:
    """One archive inside a pack, as the look found it."""

    pack_id: int
    path: str
    #: What it is by its bytes: zip, rar or 7z.
    kind: str
    size_bytes: int
    mtime_ns: int
    verdict: Verdict
    #: Its files, a Mac's left out, nested archives' included.
    files: int = 0
    models: int = 0
    unpacked_bytes: int = 0
    #: Its files its own pack holds, and the other packs holding the rest
    #: as (pack id, how many), the most first.
    in_pack: int = 0
    holders: tuple[tuple[int, int], ...] = ()
    #: What the library lacks in it: how many, how many of those are
    #: models, in words (junk.what_it_holds), and the first few paths.
    new_files: int = 0
    new_models: int = 0
    new_words: str = ""
    new_named: tuple[str, ...] = ()
    #: Why it does not open, or why it is kept.
    why: str = ""


@dataclass(frozen=True)
class Record:
    """What the last look found in a library."""

    folder_id: int
    library_path: str
    looked_at: str
    archives: tuple[Archive, ...]
    #: Named like an archive, and not one by its bytes.
    not_archives: int = 0
    unreadable: int = 0


_FIELDS = (
    "pack_id",
    "path",
    "kind",
    "size_bytes",
    "mtime_ns",
    "verdict",
    "files",
    "models",
    "unpacked_bytes",
    "in_pack",
    "holders",
    "new_files",
    "new_models",
    "new_words",
    "new_named",
    "why",
)


def save(config_path: Path, record: Record) -> None:
    look_records.save(
        config_path,
        look_records.ARCHIVES,
        folder_id=record.folder_id,
        library_path=record.library_path,
        looked_at=record.looked_at,
        body={
            "archives": [[getattr(a, name) for name in _FIELDS] for a in record.archives],
            "not_archives": record.not_archives,
            "unreadable": record.unreadable,
        },
    )


def _archive_of(row: list) -> Archive:
    values = dict(zip(_FIELDS, row, strict=True))
    values["verdict"] = Verdict(values["verdict"])
    values["holders"] = tuple((int(p), int(n)) for p, n in values["holders"])
    values["new_named"] = tuple(values["new_named"])
    return Archive(**values)


def load(config_path: Path, library: library_folders.LibraryFolder) -> Record | None:
    """The last look's record, or None - none taken, or taken of a path the
    library no longer has (look_records.load)."""

    def decode(looked_at: str, doc: dict) -> Record:
        return Record(
            folder_id=library.id,
            library_path=str(library.path),
            looked_at=looked_at,
            archives=tuple(_archive_of(row) for row in doc["archives"]),
            not_archives=int(doc.get("not_archives", 0)),
            unreadable=int(doc.get("unreadable", 0)),
        )

    return look_records.load(config_path, look_records.ARCHIVES, library, decode)


def forget(config_path: Path, folder_id: int) -> None:
    look_records.forget(config_path, look_records.ARCHIVES, folder_id)


# --- what an archive holds ----------------------------------------------------------


def beside_copies(name: str, size: int) -> bool:
    """Whether a file named `name` may be in an archive the library lacks
    and the archive still be a copy: a picture, a document, a video or a
    program (the video goes into the pack, the program is deleted), or junk
    by its name alone - a `_name`, junk only once its bytes say so, is
    content here, and so is a material file, junk only by what is around
    it."""
    return (
        junk.picture_or_document(name)
        or bool(junk.video_or_program(name))
        or junk.proves_nothing(name, size, _ALL_KINDS)
    )


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[1].lower() if "." in name else ""


class _Holdings:
    """Where a library holds a file of a given size and CRC32: its own pack
    first, then the library's other packs - asked of the index."""

    def __init__(self, conn: sqlite3.Connection, folder_id: int) -> None:
        self._conn = conn
        self._folder_id = folder_id

    def holder(self, pack_id: int, entry: ArchiveEntry) -> int | None:
        if entry.crc32 is None:
            return None
        own = self._conn.execute(
            "SELECT 1 FROM pack_files WHERE pack_id = ? AND size_bytes = ? AND crc32 = ? LIMIT 1",
            (pack_id, entry.size_bytes, entry.crc32),
        ).fetchone()
        if own is not None:
            return pack_id
        row = self._conn.execute(
            "SELECT f.pack_id FROM pack_files f JOIN packs p ON p.id = f.pack_id "
            "WHERE f.size_bytes = ? AND f.crc32 = ? AND p.folder_id = ? AND p.missing_since IS NULL "
            "ORDER BY f.pack_id LIMIT 1",
            (entry.size_bytes, entry.crc32, self._folder_id),
        ).fetchone()
        return None if row is None else int(row[0])


@dataclass
class _Read:
    """An archive's listing, nested archives followed: each file and the
    pack that holds it, None for one the library lacks."""

    entries: list[tuple[str, int, int | None]] = field(default_factory=list)


def _files_of(entries: Iterable[ArchiveEntry]) -> list[ArchiveEntry]:
    return [e for e in entries if not is_macos_metadata_path(e.relative_path) and not e.relative_path.endswith("/")]


def _read(
    archive: Path,
    kind: str,
    pack_id: int,
    holdings: _Holdings,
    scratch: Path | None,
    depth: int = 0,
    prefix: str = "",
) -> _Read | None:
    """What `archive` holds and who holds it, or None when it does not
    list. A nested archive the library lacks whose content decides - one
    not beside copies - is pulled out alone into `scratch` and read the
    same way, while there is room for it."""
    listed = list_archive_contents(archive, kind)
    if listed is None:
        return None
    read = _Read()
    for entry in _files_of(listed):
        name = entry.relative_path.rsplit("/", 1)[-1]
        holder = holdings.holder(pack_id, entry)
        inner = _ext(name)
        if holder is None and inner in ARCHIVE_EXTS and depth < NESTED_DEPTH and scratch is not None:
            nested = _read_nested(archive, kind, entry, inner, pack_id, holdings, scratch, depth, prefix)
            if nested is not None:
                read.entries.extend(nested.entries)
                continue
        read.entries.append((prefix + entry.relative_path, entry.size_bytes, holder))
    return read


def _read_nested(
    archive: Path,
    kind: str,
    entry: ArchiveEntry,
    inner: str,
    pack_id: int,
    holdings: _Holdings,
    scratch: Path,
    depth: int,
    prefix: str,
) -> _Read | None:
    try:
        room = shutil.disk_usage(scratch).free
    except OSError:
        return None
    if entry.size_bytes * 2 > room:
        logger.info(
            "%s in %s was not looked into: the unpacking folder does not have enough free space for it",
            entry.relative_path,
            archive,
        )
        return None
    here = Path(tempfile.mkdtemp(dir=scratch, prefix="nested-"))
    try:
        pulled = extract_single_entry(archive, kind, entry.relative_path, here)
        if pulled is None:
            return None
        return _read(pulled, inner, pack_id, holdings, scratch, depth + 1, prefix=f"{prefix}{entry.relative_path}/")
    finally:
        # An archive can keep its folders read-only.
        scratch_folders.remove_tree(here)


def judge(pack_id: int, path: str, kind: str, size: int, mtime_ns: int, read: _Read) -> Archive:
    """An archive that lists: a copy, or to open."""
    in_pack = 0
    holders: Counter[int] = Counter()
    new: list[tuple[str, int]] = []
    for relative, file_size, holder in read.entries:
        if holder == pack_id:
            in_pack += 1
        elif holder is not None:
            holders[holder] += 1
        else:
            new.append((relative, file_size))
    copy = all(beside_copies(p.rsplit("/", 1)[-1], s) for p, s in new)
    return Archive(
        pack_id=pack_id,
        path=path,
        kind=kind,
        size_bytes=size,
        mtime_ns=mtime_ns,
        verdict=Verdict.COPY if copy else Verdict.OPEN,
        files=len(read.entries),
        models=sum(1 for p, _s, _h in read.entries if is_model_path(p)),
        unpacked_bytes=sum(s for _p, s, _h in read.entries),
        in_pack=in_pack,
        holders=tuple(sorted(holders.items(), key=lambda kv: (-kv[1], kv[0]))),
        new_files=len(new),
        new_models=sum(1 for p, _s in new if is_model_path(p)),
        new_words=junk.what_it_holds(new)[0] if new else "",
        new_named=tuple(p for p, _s in new[:NEW_NAMED]),
    )


# --- the look -----------------------------------------------------------------------


class ArchivesRefused(RuntimeError):
    """A look cannot start: the sentence says why."""


@dataclass
class Looked:
    """What a look did, so far and in the end."""

    total: int = 0
    visited: int = 0
    found: Counter = field(default_factory=Counter)
    #: Named like an archive, and not one by its bytes.
    not_archives: int = 0
    unreadable: int = 0
    #: Gone from the share since the index read them.
    gone: int = 0
    packs: int = 0
    finished: bool = False

    def summary(self) -> str:
        if not self.finished:
            return f"Stopped after {self.visited:,} of {self.total:,} files; nothing was kept. Press Refresh to finish."
        archives = sum(self.found.values())
        if not archives:
            line = "No pack in this library holds an archive."
        else:
            parts = []
            if self.found[Verdict.COPY]:
                n = self.found[Verdict.COPY]
                parts.append(f"{n:,} {'is a copy' if n == 1 else 'are copies'} of what the library holds")
            if self.found[Verdict.OPEN]:
                n = self.found[Verdict.OPEN]
                parts.append(f"{n:,} {'holds' if n == 1 else 'hold'} files the library does not have")
            if self.found[Verdict.BROKEN]:
                n = self.found[Verdict.BROKEN]
                parts.append(f"{n:,} {'does' if n == 1 else 'do'} not open")
            if self.found[Verdict.KEPT]:
                n = self.found[Verdict.KEPT]
                parts.append(f"{n:,} {'is' if n == 1 else 'are'} kept as {'it is' if n == 1 else 'they are'}")
            said = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + ", and " + parts[-1]
            where = f"{self.packs:,} pack{'' if self.packs == 1 else 's'}"
            line = f"Checked {archives:,} archive{'' if archives == 1 else 's'} in {where}: {said}."
        notes = []
        if self.not_archives:
            n = self.not_archives
            are = "is" if n == 1 else "are"
            notes.append(f"{n:,} file{'' if n == 1 else 's'} named like an archive {are} not one.")
        if self.unreadable:
            n = self.unreadable
            notes.append(f"{n:,} could not be read; the log says why.")
        if self.gone:
            n = self.gone
            notes.append(f"{n:,} {'was' if n == 1 else 'were'} no longer there.")
        return " ".join([line, *notes])


def _candidates(conn: sqlite3.Connection, folder_id: int, packs: dict[int, Path]) -> list[tuple[sqlite3.Row, bool]]:
    """The index's files named like an archive, or found to be one by
    their bytes, and the files whose name has no extension - an archive
    that lost its name is found here, before the Extensions step names it
    - each with whether its name says it is an archive. A Mac's metadata
    left out."""
    named = conn.execute(
        "SELECT pack_id, relative_path, size_bytes, mtime_ns FROM pack_files "
        "WHERE lower(relative_path) LIKE '%.zip' OR lower(relative_path) LIKE '%.rar' "
        "OR lower(relative_path) LIKE '%.7z' OR content_ext IN ('zip', 'rar', '7z')"
    ).fetchall()
    found = [(row, True) for row in named]
    seen = {(row["pack_id"], row["relative_path"]) for row in named}
    for row in library_db.files_without_extension(conn, folder_id):
        name = row["relative_path"].rsplit("/", 1)[-1]
        if (row["pack_id"], row["relative_path"]) not in seen and not name.startswith(".") and "." not in name:
            if name.lower() not in ("ds_store", "_ds_store"):
                found.append((row, False))
    return sorted(
        (
            (row, said)
            for row, said in found
            if row["pack_id"] in packs and not is_macos_metadata_path(row["relative_path"])
        ),
        key=lambda pair: (pair[0]["pack_id"], pair[0]["relative_path"]),
    )


def _kind_by_bytes(path: Path, size: int) -> str | None:
    """zip, rar or 7z by the file's first bytes, or None: a Mac's Finder
    data, another kind of file, or a 3MF - a zip, told by its listing."""
    head = file_head.read_head(path, HEAD_BYTES)
    held = content_kinds.what_it_holds(head, size, path)
    return held[1] if held is not None and held[1] in ARCHIVE_EXTS else None


def look_at_archives(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Looked], None] | None = None,
) -> Looked:
    """List every archive in the library's packs and keep what each is as
    the library's record. A stopped look keeps nothing: the record before
    it stays."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise ArchivesRefused("There is no such library.")
        refusal = library_folders.read_refusal(conn, library)
        if refusal is not None:
            raise ArchivesRefused(refusal)
        packs = {
            row["id"]: Path(row["stl_out_path"])
            for row in conn.execute(
                "SELECT id, stl_out_path FROM packs WHERE folder_id = ? AND missing_since IS NULL", (library.id,)
            )
        }
        candidates = _candidates(conn, library.id, packs)
        holdings = _Holdings(conn, library.id)
        result = Looked(total=len(candidates))
        archives: list[Archive] = []
        scratch = scratch_folders.make(config.config_path, Path(config.stl_tmp_path), ".omnichest-archives-look-")
        sets: dict[Path, set[str]] = {}
        try:
            for row, named in candidates:
                if is_cancelled(cancel):
                    return result
                found = _look_at(row, named, packs[row["pack_id"]], holdings, scratch, result, sets)
                if found is not None:
                    archives.append(found)
                    result.found[found.verdict] += 1
                result.visited += 1
                if on_progress is not None:
                    on_progress(result)
        finally:
            scratch_folders.remove(config.config_path, scratch)
        result.packs = len({a.pack_id for a in archives})
        save(
            config.config_path,
            Record(
                folder_id=library.id,
                library_path=str(library.path),
                looked_at=look_records.stamp(),
                archives=tuple(archives),
                not_archives=result.not_archives,
                unreadable=result.unreadable,
            ),
        )
        result.finished = True
        return result
    finally:
        conn.close()


def _look_at(
    row: sqlite3.Row,
    named: bool,
    pack_dir: Path,
    holdings: _Holdings,
    scratch: Path,
    result: Looked,
    sets: dict[Path, set[str]],
) -> Archive | None:
    relative = row["relative_path"]
    path = pack_dir / relative
    try:
        kind = _kind_by_bytes(path, row["size_bytes"])
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.gone += 1
        else:
            access_problems.report(path, exc, doing="read")
            result.unreadable += 1
        return None
    if kind is None:
        if named:
            result.not_archives += 1
            logger.info("%s in pack %d is named like an archive and is not one", relative, row["pack_id"])
        return None
    base = (row["pack_id"], relative, kind, row["size_bytes"], row["mtime_ns"])
    if one_of_a_set(pack_dir, relative, kind, sets):
        return Archive(*base, Verdict.KEPT, why="it is one part of a set")
    read = _read(path, kind, row["pack_id"], holdings, scratch)
    if read is None:
        if needs_password(path, kind):
            return Archive(*base, Verdict.KEPT, why="it needs a password")
        logger.info("%s in pack %d does not open", relative, row["pack_id"])
        return Archive(*base, Verdict.BROKEN, why="it does not open: it is cut short or damaged")
    if kind == "zip" and needs_password(path, kind):
        return Archive(*base, Verdict.KEPT, why="it needs a password")
    return judge(*base, read)


# --- the list the page shows --------------------------------------------------------


@dataclass(frozen=True)
class Listed:
    """An archive as the page lists it."""

    archive: Archive
    pack: str
    #: Its holders' names, as (pack id, name, how many).
    holders: tuple[tuple[int, str, int], ...] = ()
    #: An archive that does not open: its pack goes with it.
    pack_goes: bool = False
    #: Why its pack stays, when it does not open.
    stays: str = ""

    @property
    def held_line(self) -> str:
        """Where a copy's files are: *All 4 files are in "Lord of the
        Ridge"*, or in this pack, or both."""
        a = self.archive
        held = a.files - a.new_files
        if not a.files:
            return "It holds no file"
        if not held:
            return "None of its files is in the library"
        places = []
        if a.in_pack:
            places.append("this pack")
        places.extend(f"“{name}”" for _pid, name, _n in self.holders[:3])
        if len(self.holders) > 3:
            places.append(f"{len(self.holders) - 3:,} other packs")
        where = places[0] if len(places) == 1 else ", ".join(places[:-1]) + " and " + places[-1]
        if held == a.files:
            lead = "Its one file is" if held == 1 else f"All {held:,} files are"
        else:
            lead = f"{held:,} of its {a.files:,} files {'is' if held == 1 else 'are'}"
        return f"{lead} in {where}"


@dataclass(frozen=True)
class Listing:
    library_id: int
    record: Record | None
    archives: tuple[Listed, ...]
    #: Archives the look found that have changed or gone since.
    changed: int = 0

    def of(self, verdict: Verdict) -> list[Listed]:
        return [a for a in self.archives if a.archive.verdict is verdict]

    @property
    def copies(self) -> list[Listed]:
        return self.of(Verdict.COPY)

    @property
    def to_open(self) -> list[Listed]:
        return self.of(Verdict.OPEN)

    @property
    def broken(self) -> list[Listed]:
        return self.of(Verdict.BROKEN)

    @property
    def kept(self) -> list[Listed]:
        return self.of(Verdict.KEPT)

    @property
    def to_do(self) -> list[Listed]:
        """What the action takes (execution/archives_action.py): the copies,
        what is to open, and the packs holding nothing but an archive that
        does not open."""
        return [*self.copies, *self.to_open, *(a for a in self.broken if a.pack_goes)]

    @property
    def packs(self) -> int:
        return len({a.archive.pack_id for a in self.to_do})

    @property
    def size_bytes(self) -> int:
        return sum(a.archive.size_bytes for a in self.to_do)

    @property
    def fingerprint(self) -> str:
        """What the action is held to: the record, and what is listed."""
        lines = [f"{a.archive.pack_id}\0{a.archive.path}\0{a.archive.verdict}\0{a.pack_goes}" for a in self.archives]
        return look_records.fingerprint(self.record.looked_at if self.record else None, lines)


def _why_pack_stays(conn: sqlite3.Connection, pack_id: int, broken: set[str]) -> str:
    """Why a pack holding an archive that does not open is not deleted with
    it, or "": it holds a model, or something else a pack holding no model
    is kept for - the Junk step's test. What a person did to it never keeps
    it: its marks, tags and chosen cover go with it."""
    if conn.execute("SELECT 1 FROM models WHERE pack_id = ? LIMIT 1", (pack_id,)).fetchone():
        return "its pack holds models"
    files = [
        (r[0], r[1])
        for r in conn.execute("SELECT relative_path, size_bytes FROM pack_files WHERE pack_id = ?", (pack_id,))
        if r[0] not in broken
    ]
    if junk.holds_a_print_file(p for p, _s in files):
        return "its pack holds a print file"
    others = junk.keeps_it(files)
    if others:
        return "its pack holds " + ", ".join(e if e == "no extension" else f"{e} files" for e in others)
    return ""


def listing(conn: sqlite3.Connection, library: library_folders.LibraryFolder, record: Record | None) -> Listing:
    """What the page shows, and what the action is held to: the record's
    archives still as the look found them, in packs still there."""
    if record is None:
        return Listing(library.id, None, ())
    names = {
        row["id"]: row["display_name"]
        for row in conn.execute(
            "SELECT id, display_name FROM packs WHERE folder_id = ? AND missing_since IS NULL", (library.id,)
        )
    }
    broken_in: dict[int, set[str]] = {}
    for a in record.archives:
        if a.verdict is Verdict.BROKEN:
            broken_in.setdefault(a.pack_id, set()).add(a.path)
    listed: list[Listed] = []
    changed = 0
    for a in record.archives:
        if a.pack_id not in names:
            changed += 1
            continue
        now = conn.execute(
            "SELECT size_bytes, mtime_ns FROM pack_files WHERE pack_id = ? AND relative_path = ?",
            (a.pack_id, a.path),
        ).fetchone()
        if now is None or (now["size_bytes"], now["mtime_ns"]) != (a.size_bytes, a.mtime_ns):
            changed += 1
            continue
        holders = tuple((pid, names.get(pid, f"pack {pid}"), n) for pid, n in a.holders)
        stays = ""
        goes = False
        if a.verdict is Verdict.BROKEN:
            stays = _why_pack_stays(conn, a.pack_id, broken_in[a.pack_id])
            goes = not stays
        listed.append(Listed(a, names[a.pack_id], holders, goes, stays))
    listed.sort(key=lambda x: (x.pack.casefold(), x.archive.pack_id, x.archive.path))
    return Listing(library.id, record, tuple(listed), changed)
