"""Proving that the library already holds every file of a download, before
a run deletes it.

The pre-check's verdict is a CRC32 match (planning/content_verdict.py),
which is enough to report and never enough to delete on: thousands of
library files share a size, so a matching CRC32 is likely, not proven.
This is the proof, and it has two halves.

**The download, by SHA-256.** An archive is decompressed once, streaming,
and every file hashed as it goes past - nothing is written anywhere.
`7z x -so` and `unrar p` write every file to one stream, one after
another in the order their listing gives them, so the listing's sizes cut
the stream back into files, and each file's CRC32 is checked against the
one its header records: a stream that ever came out in another order
fails that check and proves nothing. Measured before this was built on a
solid 7z, a zip, a single RAR and the real three-volume Marmots Factory
set: every file, in listing order, every CRC32 its own. Loose files and a
folder's files are read directly; so are the pictures beside an archive,
which are deleted with it.

**The library, as it is now.** Every file's hash must be in the pack's
content index, in a row made from the file exactly as it is on disk: the
same size and the same `mtime_ns`. A row can be older than its file - one
edited by hand since the last reconcile - and a stale row proves nothing,
so the pack is re-read first (execution/content_index.py reads only the
files whose size or mtime moved) and only rows its walk agrees with are
trusted.

One file that cannot be proven either way and nothing is deleted: the
download stays where it is, and the next pre-check judges it again from
the index this refreshed.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import subprocess
import threading
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems
from omnichest3d.discovery.models import IntakeKind, IntakeUnit
from omnichest3d.execution import content_index, volume_links
from omnichest3d.execution.archive_tools import (
    NO_PASSWORD_7Z,
    NO_PASSWORD_UNRAR,
    SEVEN_Z_BIN,
    UNRAR_BIN,
    ArchiveEntry,
    list_archive_contents,
    tool_environment,
)
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.planning.unit_contents import archive_listing, folder_files

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Proof:
    proven: bool
    #: Files confirmed by SHA-256 before the answer was reached.
    files: int = 0
    #: When not proven: the first thing that could not be, in words.
    why: str = ""


class _NotProven(Exception):
    pass


def _stream_command(archive: Path, ext: str) -> list[str]:
    if ext == "rar":
        return [UNRAR_BIN, "p", "-inul", NO_PASSWORD_UNRAR, "--", str(archive)]
    # zip and 7z alike, and a spanned zip too - 7-Zip reads all three.
    return [SEVEN_Z_BIN, "x", "-so", NO_PASSWORD_7Z, "--", str(archive)]


def _stream_archive(
    archive: Path, ext: str, listing: list[ArchiveEntry], timeout_seconds: float
) -> Iterator[tuple[str, bytes]]:
    """(path inside the archive, SHA-256) for every file with content, in
    the listing's order, from one decompression that writes nothing."""
    # The tools' own locale, as archive_tools._run gives them: only file
    # contents come out of here, but one rule for every archive tool is
    # the one nobody has to remember.
    proc = subprocess.Popen(
        _stream_command(archive, ext),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=tool_environment(),
    )
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        proc.kill()

    watchdog = threading.Timer(timeout_seconds, kill)
    watchdog.start()
    try:
        for entry in listing:
            digest = hashlib.sha256()
            crc = 0
            remaining = entry.size_bytes
            while remaining:
                chunk = proc.stdout.read(min(content_index.READ_CHUNK_BYTES, remaining))
                if not chunk:
                    if timed_out.is_set():
                        raise _NotProven(f"reading {archive.name} ran out of time")
                    raise _NotProven(f"{entry.relative_path} came out of the archive short")
                digest.update(chunk)
                crc = zlib.crc32(chunk, crc)
                remaining -= len(chunk)
            if entry.crc32 is not None and crc != entry.crc32:
                raise _NotProven(f"{entry.relative_path} does not match the checksum its own archive records")
            if entry.size_bytes and not is_macos_metadata_path(entry.relative_path):
                yield entry.relative_path, digest.digest()
        if proc.stdout.read(1):
            raise _NotProven(f"{archive.name} gave out more than it lists")
        if proc.wait() != 0:
            raise _NotProven(f"{archive.name} could not be read to the end")
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()


def _read_file(label: str, path: Path) -> tuple[str, bytes] | None:
    """(label, SHA-256), or None for an empty file."""
    try:
        size = path.stat().st_size
        _crc, digest, read = content_index.hash_file(path)
    except OSError as exc:
        raise _NotProven(f"{label} could not be read ({exc.strerror or exc})") from exc
    if read != size:
        raise _NotProven(f"{label} changed while it was being read")
    return (label, digest) if read else None


def _every_file(unit: IntakeUnit, timeout_seconds: float) -> Iterator[tuple[str, bytes]]:
    """Every file a download holds - what would become the pack, and the
    pictures beside it - as (label, SHA-256)."""
    tally = access_problems.Tally()
    if unit.kind in (IntakeKind.SINGLE_ARCHIVE, IntakeKind.MULTIPART_ARCHIVE_GROUP):
        listing, archive, ext = archive_listing(unit)
        if listing is None:
            raise _NotProven("the files of its archive could not be listed")
        # A set whose names unrar cannot follow is read through links
        # (execution/volume_links.py).
        with volume_links.for_unrar(unit, archive) as opened:
            yield from _stream_archive(opened, ext, listing, timeout_seconds)
    elif unit.kind is IntakeKind.LOOSE_FILE_GROUP:
        for source in unit.sources:
            if (found := _read_file(source.name, source.path)) is not None:
                yield found
    elif unit.kind in (IntakeKind.LOOSE_DIRECTORY, IntakeKind.DUPLICATE_PAIR):
        folder = unit.sources[0]
        files = folder_files(folder.path, tally)
        if tally.count:
            raise _NotProven(f"part of {folder.name} could not be looked at")
        for relative_path, path in files:
            if (found := _read_file(relative_path, path)) is not None:
                yield found
        # A duplicate pair's archive is deleted with its folder, so it is
        # proven too, not assumed to match (verify_duplicate_pair compared
        # names and sizes only).
        for archive in unit.sources[1:]:
            listing = list_archive_contents(archive.path, archive.ext)
            if listing is None:
                raise _NotProven(f"{archive.name} could not be listed")
            yield from _stream_archive(archive.path, archive.ext, listing, timeout_seconds)
    else:
        raise _NotProven(f"a {unit.kind.value.replace('_', ' ')} is never deleted as a duplicate")
    for sidecar in (*unit.cover_images, *unit.cover_videos):
        if (found := _read_file(sidecar.file.name, sidecar.file.path)) is not None:
            yield found


def _trusted_hashes(conn: sqlite3.Connection, pack_id: int, pack_dir: Path) -> set[bytes]:
    """The SHA-256 of every file the pack holds right now: its index,
    re-read where it has fallen behind, and only the rows whose file the
    walk found at the size and mtime the row was made from."""
    tally = access_problems.Tally()
    scan = scan_pack(pack_dir, tally)
    if "." in scan.unlistable_dirs:
        raise _NotProven(f"the pack {pack_dir.name} could not be listed")
    content_index.index_pack(conn, pack_id, pack_dir, scan=scan, tally=tally)
    return {row.sha256 for row in content_index.current_rows(conn, pack_id, scan)}


def prove_contained(
    conn: sqlite3.Connection,
    unit: IntakeUnit,
    pack_id: int,
    pack_dir: Path,
    *,
    timeout_seconds: float,
) -> Proof:
    """Whether every file of `unit` is in the pack, byte for byte. Reads
    the download once and the pack's changed files; writes nothing but
    the pack's index rows."""
    confirmed = 0
    try:
        held = _trusted_hashes(conn, pack_id, pack_dir)
        for label, digest in _every_file(unit, timeout_seconds):
            if digest not in held:
                return Proof(False, confirmed, f"{label} is not in the pack byte for byte")
            confirmed += 1
    except _NotProven as exc:
        return Proof(False, confirmed, str(exc))
    if not confirmed:
        return Proof(False, 0, "it holds nothing to compare")
    return Proof(True, confirmed)
