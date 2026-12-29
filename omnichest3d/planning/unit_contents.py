"""What a download holds, file by file - the incoming half of comparing a
download with the library by content (the library half is
execution/content_index.py).

**An archive is read from its own header, never extracted.** Every zip, 7z
and RAR header records each file's size and CRC32, and the pre-check was
already listing every archive (planning/completeness.py,
planning/freespace.py) and throwing the CRC away. `archive_listing` is the
one place that decides how each kind of download is listed; freespace's
size estimate uses it too.

**Loose files and folders are read**, CRC32 and SHA-256 in one pass, the
same way the library's own files are.

**Cached per download, but never on a folder's own timestamp.** A download
whose sources are its files - an archive, a multi-volume set, a group of
loose files - is keyed on those files' (path, size, mtime_ns), the rule
source_hash_cache follows. A folder's own size and mtime do not move when
a file inside it is edited, so a folder is walked every time and only a
file whose own size or mtime moved is read again.

What a download holds is left out here exactly where intake would leave it
out: macOS metadata (stripped on extraction) and symlinks in a folder
(dropped). A file that could not be read is kept, with no checksum at all
- so it can never count as found.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, library_db
from omnichest3d.discovery.models import ArchiveConvention, IntakeKind, IntakeUnit, SourceFile
from omnichest3d.execution.archive_tools import (
    ArchiveEntry,
    list_7z_contents,
    list_archive_contents,
    list_rar_multivolume_contents,
)
from omnichest3d.execution.content_index import hash_file
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.planning.library_match import content_fingerprint

logger = logging.getLogger(__name__)


def archive_listing(unit: IntakeUnit) -> tuple[list[ArchiveEntry] | None, Path | None, str]:
    """(entries, the archive a nested entry would be extracted from, the
    ext to extract it with) for a unit backed by an archive; (None, None,
    "") for anything else, or an archive that cannot be listed.

    A DASH_DASH_NNN group is a raw byte split, not the format's own
    multi-volume mechanism: listing it would need the same scratch-file
    concatenation extraction does, a real write during a pre-check, so it
    is not listed.
    """
    if unit.kind is IntakeKind.SINGLE_ARCHIVE:
        archive_path, ext = unit.sources[0].path, unit.sources[0].ext
        return list_archive_contents(archive_path, ext), archive_path, ext
    if unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP and unit.multipart is not None:
        archive_path = unit.multipart.parts[0].path
        conv = unit.multipart.convention
        if conv in (ArchiveConvention.PART_N_RAR, ArchiveConvention.CLASSIC_RNN):
            # Every volume's own listing, unioned: part 1's `unrar lt` only
            # reports the files whose header lives in part 1 (88 of 274 on
            # a real 9-volume set) - see list_rar_multivolume_contents.
            return list_rar_multivolume_contents([p.path for p in unit.multipart.parts]), archive_path, "rar"
        if conv is ArchiveConvention.SEVEN_Z_NATIVE:
            return list_7z_contents(archive_path), archive_path, "7z"
        if conv is ArchiveConvention.SPLIT_ZIP:
            # "7z", not "zip": this ext is what a nested entry is extracted
            # with, and unzip cannot read a spanned set at all. A set whose
            # final volume is gone still enumerates in full, which is why it
            # is processed rather than parked.
            return list_7z_contents(archive_path, tolerate_missing_volume=True), archive_path, "7z"
    return None, None, ""


@dataclass(frozen=True)
class ContentEntry:
    relative_path: str
    size_bytes: int
    # From the archive header, or read from the file. None: not known.
    crc32: int | None
    # Only for a file that was read; an archive header has none.
    sha256: bytes | None


@dataclass(frozen=True)
class UnitContents:
    """What a download holds. `entries` is what becomes the pack;
    `sidecars` are the pictures and clips beside an archive that the run
    copies in with it, kept apart because they arrive by a different
    route."""

    entries: tuple[ContentEntry, ...]
    sidecars: tuple[ContentEntry, ...]


# --- the cache -------------------------------------------------------------
#
# One JSON document per download: the fingerprint it was made under, and
# each file with the (size, mtime_ns) it was read at. Stored in
# `source_contents` (schema 33).


def _encode(entries: list[tuple[ContentEntry, int | None]]) -> list[list]:
    return [
        [e.relative_path, e.size_bytes, mtime, e.crc32, e.sha256.hex() if e.sha256 is not None else None]
        for e, mtime in entries
    ]


def _decode(rows: list[list]) -> dict[str, tuple[ContentEntry, int | None]]:
    return {
        path: (ContentEntry(path, size, crc, bytes.fromhex(sha) if sha is not None else None), mtime)
        for path, size, mtime, crc, sha in rows
    }


def _load(conn: sqlite3.Connection | None, unit_id: str) -> dict | None:
    if conn is None:
        return None
    document = library_db.get_source_contents(conn, unit_id)
    return json.loads(document) if document is not None else None


# --- reading files -----------------------------------------------------------


def _read_files(
    files: list[tuple[str, Path]],
    cached: dict[str, tuple[ContentEntry, int | None]],
    tally: access_problems.Tally,
) -> list[tuple[ContentEntry, int | None]]:
    """(relative path, real path) in, entries with the mtime each was read
    at out. A file whose size and mtime match the cached entry is not read
    again."""
    out: list[tuple[ContentEntry, int | None]] = []
    for relative_path, path in files:
        try:
            st = os.stat(path)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                tally.add(path, exc, doing="look at")
            continue
        known = cached.get(relative_path)
        if known is not None and known[1] == st.st_mtime_ns and known[0].size_bytes == st.st_size:
            out.append(known)
            continue
        try:
            crc, digest, read = hash_file(path)
            after = os.stat(path)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                tally.add(path, exc, doing="read")
                out.append((ContentEntry(relative_path, st.st_size, None, None), None))
            continue
        if read != st.st_size or (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            # Still being written: its checksum describes neither version,
            # so it is known only by its size, and read again next time.
            out.append((ContentEntry(relative_path, after.st_size, None, None), None))
            continue
        out.append((ContentEntry(relative_path, st.st_size, crc, digest), st.st_mtime_ns))
    return out


def folder_files(folder: Path, tally: access_problems.Tally) -> list[tuple[str, Path]]:
    """(relative path, real path) for every file a folder download brings
    in: macOS metadata and symlinks left out, as intake leaves them out."""
    files: list[tuple[str, Path]] = []

    def unlisted(exc: OSError) -> None:
        if not access_problems.is_absent(exc):
            tally.add(exc.filename or folder, exc, doing="list")

    for dirpath, _dirnames, filenames in os.walk(folder, onerror=unlisted):
        for name in filenames:
            path = Path(dirpath) / name
            relative_path = path.relative_to(folder).as_posix()
            if is_macos_metadata_path(relative_path) or path.is_symlink():
                continue
            files.append((relative_path, path))
    return files


def _sidecar_files(unit: IntakeUnit) -> list[tuple[str, Path]]:
    return [(s.file.name, s.file.path) for s in (*unit.cover_images, *unit.cover_videos)]


# --- the one entry point -------------------------------------------------------


def unit_contents(
    unit: IntakeUnit,
    conn: sqlite3.Connection | None = None,
    *,
    tally: access_problems.Tally | None = None,
) -> UnitContents | None:
    """What `unit` holds, or None when that cannot be known: an orphan, a
    raw byte-split set, or an archive whose listing failed (encrypted,
    damaged, a volume missing). A failed listing is not cached, so the
    next pre-check asks again."""
    tally = tally if tally is not None else access_problems.Tally()
    cached_doc = _load(conn, unit.unit_id)
    cached_entries = _decode(cached_doc["entries"]) if cached_doc else {}
    cached_sidecars = _decode(cached_doc["sidecars"]) if cached_doc else {}

    if unit.kind in (IntakeKind.SINGLE_ARCHIVE, IntakeKind.MULTIPART_ARCHIVE_GROUP):
        fingerprint = content_fingerprint(unit)
        if cached_doc is not None and cached_doc.get("fingerprint") == fingerprint:
            entries = list(cached_entries.values())
        else:
            listing, _, _ = archive_listing(unit)
            if listing is None:
                return None
            entries = [
                (ContentEntry(e.relative_path, e.size_bytes, e.crc32, None), None)
                for e in listing
                if not is_macos_metadata_path(e.relative_path)
            ]
    elif unit.kind is IntakeKind.LOOSE_FILE_GROUP:
        fingerprint = content_fingerprint(unit)
        entries = _read_files([(s.name, s.path) for s in unit.sources], cached_entries, tally)
    elif unit.kind in (IntakeKind.LOOSE_DIRECTORY, IntakeKind.DUPLICATE_PAIR):
        # A DUPLICATE_PAIR's folder is what goes into the pack, and is
        # always its first source (execution/signatures.hash_source).
        fingerprint = None
        folder: SourceFile = unit.sources[0]
        entries = _read_files(folder_files(folder.path, tally), cached_entries, tally)
    else:
        return None

    sidecars = _read_files(_sidecar_files(unit), cached_sidecars, tally)
    document = {"fingerprint": fingerprint, "entries": _encode(entries), "sidecars": _encode(sidecars)}
    if conn is not None and document != cached_doc:
        # Only when something changed: a pre-check over an unchanged
        # download writes nothing.
        library_db.put_source_contents(conn, unit.unit_id, json.dumps(document, separators=(",", ":")))
    return UnitContents(
        entries=tuple(sorted((e for e, _ in entries), key=lambda e: e.relative_path)),
        sidecars=tuple(sorted((e for e, _ in sidecars), key=lambda e: e.relative_path)),
    )


def held_paths(unit: IntakeUnit, conn: sqlite3.Connection | None = None) -> list[str] | None:
    """The relative path of every file `unit` brings in, for a question
    about its names alone: the print technology its files say it has.
    None when that cannot be known, as for `unit_contents`.

    With a database this is `unit_contents`, which the content verdict
    has just read, so an archive is a cache hit and a folder's files are
    only looked at again, not read. Without one nothing is cached, and
    hashing every file of a folder to learn its names would be the whole
    cost of a pre-check: an archive's listing, a folder walked and a
    group of files' own names say the same names for nothing."""
    if conn is not None:
        contents = unit_contents(unit, conn)
        return None if contents is None else [entry.relative_path for entry in contents.entries]
    if unit.kind in (IntakeKind.SINGLE_ARCHIVE, IntakeKind.MULTIPART_ARCHIVE_GROUP):
        listing, _, _ = archive_listing(unit)
        if listing is None:
            return None
        return [entry.relative_path for entry in listing if not is_macos_metadata_path(entry.relative_path)]
    if unit.kind is IntakeKind.LOOSE_FILE_GROUP:
        return [source.name for source in unit.sources]
    if unit.kind in (IntakeKind.LOOSE_DIRECTORY, IntakeKind.DUPLICATE_PAIR):
        return [relative_path for relative_path, _ in folder_files(unit.sources[0].path, access_problems.Tally())]
    return None
