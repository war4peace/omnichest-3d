"""The content index: what every file in every pack actually holds
(architecture.md "Content signatures").

Until this existed, the one thing the tool knew about a pack's content was
the SHA-256 of the archive it was made from - and a pack that reconcile
adopted, or that a merge made, had not even that. So a download could only
ever be recognised as "already in the library" if it was byte for byte the
same archive file, and never at all against 195 of production's 334 packs.
This records, per file: its size, its mtime, its CRC32 and its SHA-256.

**CRC32 and SHA-256, from one read.** CRC32 because every zip, 7z and RAR
header already carries one per file (5,659 of 5,673 files across 217 real
archives; the rest were empty folder markers and split-RAR fragments), so
an incoming archive can be compared with the library without being
extracted. SHA-256 because a CRC32 match is only likely: 66% of the
reference library's models share their exact size with another, and a
download is only ever deleted on proof. Reading is the whole cost - both
hashes together run at ~1.6 GB/s on one core here, several times what the
array delivers.

**What is indexed:** every file under the pack except
- macOS metadata (macos_metadata.py), which is not content;
- symlinks, because a hash taken through one records content that is not
  in the pack (the same reason intake drops them);
- the tool's own `_img_` previews. An image an ARCHIVE carried into
  `_img_` is content, and pack_original_images says which those are.
  For a pack with no such rows - one reconcile adopted - every `_img_`
  file is left out, which can only ever make a later match weaker, never
  wrongly stronger.

**Written from three places**, all through index_pack: by a run, for each
pack it accepts (execution/runner.py); by reconcile, keeping an indexed
pack current as its files change (execution/reconcile.py); and
library-wide by index_library, for every pack no pass has finished - the
packs reconcile adopted and the ones older than this. And one file at a
time through index_new_files, by a run that copies a file into a pack
after its pass (the pack-set cover). Nothing here ever changes the disk.

**A file is read again only if its size or mtime changed**, so a second
pass over an unchanged library reads nothing but the walk, and a stopped
pass resumes where it stopped: rows are committed as it goes, and the
pack is only marked indexed once the whole of it has been passed over.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import threading
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import access_problems, content_kinds, library_db, library_folders, previews_folder
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import moved_packs
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.execution.pack_scan import PackScan, scan_pack
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.priority import background_priority

logger = logging.getLogger(__name__)

#: One read's size. The same bounded chunk execution/signatures.py streams
#: multi-GB archives with.
READ_CHUNK_BYTES = 4 * 1024 * 1024

#: Rows are committed every this many files or bytes, whichever comes
#: first, so a pack of 23,000 files (one real Star Wars pack) is not one
#: transaction, and a stop loses at most this much work.
_BATCH_FILES = 256
_BATCH_BYTES = 1024**3


def is_indexed_content(relative_path: str, original_images: set[str]) -> bool:
    """Whether a file belongs in the index - see the module docstring."""
    return not is_macos_metadata_path(relative_path) and not previews_folder.is_tool_picture(
        relative_path, original_images
    )


class _Hashed(tuple):
    """hash_file's (crc, sha256, bytes read), which every caller unpacks as
    three, carrying the file's first content_kinds.HEAD_BYTES as `head`:
    what the index records of what the bytes are (schema 56) costs no read
    of its own."""

    head: bytes | None = None


class _LetGo(Exception):
    """Something waits for the library the file being read is in."""


def hash_file(path: Path, *, wanted: threading.Event | None = None) -> tuple[int, bytes, int]:
    """CRC32, SHA-256 and the number of bytes read, in one pass - and,
    as `.head`, the first bytes (_Hashed). Raises _LetGo between two
    chunks once `wanted` is set."""
    crc = 0
    digest = hashlib.sha256()
    read = 0
    head = b""
    with open(path, "rb") as fh:
        while chunk := fh.read(READ_CHUNK_BYTES):
            if not read:
                head = chunk[: content_kinds.HEAD_BYTES]
            digest.update(chunk)
            crc = zlib.crc32(chunk, crc)
            read += len(chunk)
            if wanted is not None and wanted.is_set():
                raise _LetGo
    hashed = _Hashed((crc, digest.digest(), read))
    hashed.head = head
    return hashed


def _read_as_seen(
    full: Path, size_bytes: int, mtime_ns: int, wanted: threading.Event | None = None
) -> tuple[int, bytes, int, bool, str | None]:
    """hash_file, plus whether the file is still the one that was seen,
    and what its bytes say against its name: (crc, sha256, bytes read,
    moved, content_ext). A file whose size or mtime moved while it was
    being read has a hash that describes neither version, so the callers
    record nothing for it. Raises OSError as hash_file does."""
    hashed = hash_file(full) if wanted is None else hash_file(full, wanted=wanted)
    crc, digest, read = hashed
    after = os.lstat(full)
    moved = read != size_bytes or (after.st_size, after.st_mtime_ns) != (size_bytes, mtime_ns)
    head = getattr(hashed, "head", None)
    return crc, digest, read, moved, None if head is None else content_kinds.content_ext(full.name, head, read, full)


@dataclass
class PackIndexResult:
    hashed: int = 0
    unchanged: int = 0
    removed: int = 0
    # Rows of files moved inside the pack, kept and not read again.
    moved: int = 0
    unreadable: int = 0
    changed_while_reading: int = 0
    bytes_read: int = 0
    # The pass reached the end of the pack and marked it indexed. False
    # when it was stopped, or the pack folder itself could not be listed.
    finished: bool = False
    # It was let go of part-way, since something else waits for the
    # library: what it read is kept, and it goes on when called again.
    gave_way: bool = False


def index_pack(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: Path,
    *,
    scan: PackScan | None = None,
    tally: access_problems.Tally | None = None,
    cancel: threading.Event | None = None,
    on_bytes: Callable[[int], None] | None = None,
    wanted: threading.Event | None = None,
    known: Mapping[str, library_db.IndexedFile] | None = None,
) -> PackIndexResult:
    """Bring one pack's rows in line with its folder.

    `known` is what the caller read of the files itself, as it copied them
    (execution/move_packs.py): a file that is still as it says is not read
    a second time.

    `wanted` is a look's (execution/giving_way.py): set while something
    waits for the library, it ends the pack's reading at once, inside a
    file too, where `cancel` finishes the file in hand.

    `scan` is a walk the caller has already made (reconcile has); without
    one, the pack is walked here. Rows for files the walk could not look at
    are kept - could not look is not gone (architecture.md, "Library
    permissions").

    A file whose size or mtime moved while it was being read is not
    recorded: its hash would describe neither version. The next pass reads
    it again.

    A file moved inside the pack keeps its row, and is not read again: a row
    whose file is gone and a new file of the same name, size and
    modification time - which `mv` keeps - are one file, when that name,
    size and time is one file's on each side (moved_packs.moved_inside).

    A picture beside a `.duf` that is new, changed, moved or gone has that
    model drawn again (daz_pictures): the picture is what is drawn of it,
    and nothing about the `.duf` itself has changed. Let go before the rows
    are written, so that a pass stopped between the two sees the change
    again. Not on a pack's first pass, when every file is new to the index.
    """
    tally = tally if tally is not None else access_problems.Tally()
    scan = scan if scan is not None else scan_pack(pack_dir, tally)
    result = PackIndexResult()
    if scan.absent or "." in scan.unlistable_dirs:
        # Nothing was seen, so nothing can be said - and marking it indexed
        # would claim a pass that never happened.
        return result

    originals = library_db.pack_original_images(conn, pack_id)
    stamps = library_db.pack_file_stamps(conn, pack_id)
    indexed = {
        f.relative_path: f
        for f in scan.files
        if not f.is_symlink and is_indexed_content(f.relative_path, originals)
    }
    stale = [path for path in stamps if path not in indexed and not scan.is_unknown(path)]
    if library_db.get_pack(conn, pack_id)["files_indexed_at"] is not None:
        changed = {
            path for path, f in indexed.items() if stamps.get(path) != library_db.stamp_of(f.size_bytes, f.mtime_ns)
        }
        library_db.redraw_daz_models(conn, pack_id, changed.union(stale))
    moved = moved_packs.moved_inside(
        stamps,
        {path: library_db.stamp_of(f.size_bytes, f.mtime_ns) for path, f in indexed.items()},
        stale,
        [path for path in indexed if path not in stamps],
    )
    if moved:
        result.moved = library_db.move_pack_files(conn, pack_id, moved)
        for old, new in moved:
            stamps[new] = stamps.pop(old)
        gone = {old for old, _ in moved}
        stale = [path for path in stale if path not in gone]

    batch: list[library_db.IndexedFile] = []
    batch_bytes = 0

    def flush() -> None:
        nonlocal batch, batch_bytes
        if batch:
            library_db.write_pack_files(conn, pack_id, batch)
            batch, batch_bytes = [], 0

    def left_off() -> PackIndexResult:
        """Stopped before the pack's end: what was read is kept."""
        flush()
        if stale:
            result.removed += library_db.forget_pack_files(conn, pack_id, stale)
        result.gave_way = not is_cancelled(cancel)
        return result

    for path in sorted(indexed):
        if is_cancelled(cancel) or is_cancelled(wanted):
            return left_off()
        seen = indexed[path]
        if stamps.get(path) == library_db.stamp_of(seen.size_bytes, seen.mtime_ns):
            result.unchanged += 1
            continue
        told = known.get(path) if known is not None else None
        if told is not None and (told.size_bytes, told.mtime_ns) == (seen.size_bytes, seen.mtime_ns):
            batch.append(told)
            result.hashed += 1
            continue
        full = pack_dir / path
        try:
            crc, digest, read, moved, ext = _read_as_seen(full, seen.size_bytes, seen.mtime_ns, wanted)
        except _LetGo:
            return left_off()
        except OSError as exc:
            if path in stamps:
                stale.append(path)
            if not access_problems.is_absent(exc):
                result.unreadable += 1
                tally.add(full, exc, doing="read")
            continue
        result.bytes_read += read
        if on_bytes is not None:
            on_bytes(read)
        if moved:
            result.changed_while_reading += 1
            if path in stamps:
                stale.append(path)
            continue
        batch.append(library_db.IndexedFile(path, seen.size_bytes, seen.mtime_ns, crc, digest, ext))
        batch_bytes += read
        result.hashed += 1
        if len(batch) >= _BATCH_FILES or batch_bytes >= _BATCH_BYTES:
            flush()

    if access_problems.out_of_reach(pack_dir):
        # The share went while the pack was read: what was not seen is not
        # known, so the pack is read again (execution/share_watch.py).
        return left_off()
    flush()
    if stale:
        result.removed += library_db.forget_pack_files(conn, pack_id, stale)
    library_db.mark_pack_indexed(conn, pack_id)
    result.finished = True
    return result


def current_rows(conn: sqlite3.Connection, pack_id: int, scan: PackScan) -> list[library_db.IndexedFile]:
    """The pack's index rows whose file the walk `scan` found at the size
    and mtime the row was read at: the rows that still say what their file
    holds. A row older than its file is left out. The walk's dates are
    compared as the rows keep them (library_db.stamp_of)."""
    on_disk = {
        f.relative_path: library_db.stamp_of(f.size_bytes, f.mtime_ns)
        for f in scan.files
        if not f.is_symlink
    }
    return [
        row
        for row in library_db.pack_files(conn, pack_id)
        if on_disk.get(row.relative_path) == (row.size_bytes, row.mtime_ns)
    ]


def index_new_files(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: Path,
    relative_paths: list[str],
    *,
    tally: access_problems.Tally | None = None,
) -> PackIndexResult:
    """Record files just written into a pack, without walking the rest.

    For a writer that puts a file into a pack AFTER the pack's pass - the
    pack-set cover a run copies in once the set is built. Until the next
    reconcile such a file was in the folder and not in the index: the
    pack's size on disk was short by it, and a later download holding the
    same picture could not be recognised as already in the library.
    Walking the whole pack again for one file would cost a run too much.

    Same rules as index_pack: macOS metadata, symlinks and the tool's own
    `_img_` renders are not content, and a file that moved while it was
    read is not recorded. Never marks the pack indexed - one file is not
    a pass over the pack - and never removes a row.
    """
    tally = tally if tally is not None else access_problems.Tally()
    originals = library_db.pack_original_images(conn, pack_id)
    result = PackIndexResult()
    batch: list[library_db.IndexedFile] = []
    for path in relative_paths:
        if not is_indexed_content(path, originals):
            continue
        full = pack_dir / path
        try:
            seen = os.lstat(full)
            if stat.S_ISLNK(seen.st_mode):
                continue
            crc, digest, read, moved, ext = _read_as_seen(full, seen.st_size, seen.st_mtime_ns)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                result.unreadable += 1
                tally.add(full, exc, doing="read")
            continue
        result.bytes_read += read
        if moved:
            result.changed_while_reading += 1
            continue
        batch.append(library_db.IndexedFile(path, seen.st_size, seen.st_mtime_ns, crc, digest, ext))
        result.hashed += 1
    if batch:
        library_db.write_pack_files(conn, pack_id, batch)
    return result


class IndexProgress:
    """Optional observer for index_library - the shape the reconcile and
    thumbnail jobs report through, so the library import can put a bar
    on it. Every method is optional."""

    def scan_finished(self, total_packs: int) -> None: ...
    def pack_started(self, index: int, total: int, name: str) -> None: ...
    def bytes_read(self, count: int) -> None: ...
    def pack_finished(self, index: int, total: int, name: str, result: PackIndexResult) -> None: ...


@dataclass
class LibraryIndexResult:
    packs_indexed: int = 0
    files_hashed: int = 0
    files_unchanged: int = 0
    rows_removed: int = 0
    unreadable: int = 0
    changed_while_reading: int = 0
    bytes_read: int = 0
    elapsed_seconds: float = 0.0
    stopped: bool = False
    skipped: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    access: access_problems.Tally = field(default_factory=access_problems.Tally)


def index_in_turns(
    conn: sqlite3.Connection,
    pack: sqlite3.Row,
    way: Way,
    listed: int | None = None,
    *,
    tally: access_problems.Tally,
    cancel: threading.Event | None,
    on_bytes: Callable[[int], None] | None = None,
) -> PackIndexResult | None:
    """index_pack for one pack of a pass, in as many turns of the library
    as it takes: one, for all but a look. Once something else has had the
    library since the packs not indexed yet were `listed`, the pack is
    asked for again: None when it is gone, or indexed already. `listed` is
    None for a pack whose changed files are read, indexed before or not.
    What each turn read adds up."""
    done = PackIndexResult()
    while True:
        with way.turn() as mine:
            if not mine:
                return done
            if listed is None or way.changed_since(listed):
                pack = library_db.get_pack(conn, pack["id"])
                if pack is None or (listed is not None and pack["files_indexed_at"] is not None):
                    return None
            part = index_pack(
                conn,
                pack["id"],
                Path(pack["stl_out_path"]),
                tally=tally,
                cancel=cancel,
                on_bytes=on_bytes,
                wanted=None if way is ALONE else way.wanted,
            )
        # Each turn passes over what the ones before it read.
        part.hashed += done.hashed
        part.unchanged = max(part.unchanged - done.hashed, 0)
        part.removed += done.removed
        part.bytes_read += done.bytes_read
        part.changed_while_reading += done.changed_while_reading
        done = part
        if not part.gave_way:
            return part


@background_priority()
def index_library(
    config: Config,
    on_progress: IndexProgress | None = None,
    *,
    every_pack: bool = False,
    cancel: threading.Event | None = None,
    folder_id: int | None = None,
    way: Way = ALONE,
) -> LibraryIndexResult:
    """Index every pack no pass has finished yet - or, with `every_pack`,
    every pack, reading only the files that changed - in every library, or
    in the one `folder_id` names.

    A pack whose folder is not there is skipped and said so; the row is
    reconcile's business, not this pass's. One pack failing never stops
    the pass. **A library that is not there stops it before it starts**
    (library_folders.LibraryUnavailable): read pack by pack, every pack of
    an unmounted share would be skipped and the pass would finish, which
    is the one thing it must not do - a finished index opens intake.

    `way`: a look's, which lets go of the library between two packs, and
    within one that something waits for (execution/giving_way.py). That
    pack is gone on with at the next turn, where it is by then.
    """
    result = LibraryIndexResult()
    started = time.monotonic()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
        listed = way.mark()
        packs = library_db.packs_to_index(conn, every_pack=every_pack, folder_id=folder_id)
        # Each library the list reaches into, asked once whether it is
        # there, and resolved once for the containment check below.
        roots: dict[int, Path] = {}
        for library_id in sorted({pack["folder_id"] for pack in packs if pack["folder_id"] is not None}):
            library = library_folders.folder(conn, library_id)
            found = library_folders.state(conn, library)
            library_folders.remember(conn, library, found)
            if found.unavailable:
                raise library_folders.LibraryUnavailable(f"{library.label}: {found.why}")
            roots[library_id] = library.path.resolve()
        total = len(packs)
        if on_progress is not None:
            on_progress.scan_finished(total)
        for index, pack in enumerate(packs):
            if is_cancelled(cancel):
                break
            name = pack["display_name"]
            pack_dir = Path(pack["stl_out_path"])
            if on_progress is not None:
                on_progress.pack_started(index, total, name)
            root = roots.get(pack["folder_id"])
            if root is None or root not in pack_dir.resolve().parents:
                result.skipped.append(f"{name} (outside its library)")
                continue
            if not pack_dir.is_dir():
                result.skipped.append(f"{name} (not on disk at {pack_dir})")
                continue
            try:
                outcome = index_in_turns(
                    conn,
                    pack,
                    way,
                    listed,
                    tally=result.access,
                    cancel=cancel,
                    on_bytes=on_progress.bytes_read if on_progress is not None else None,
                )
            except Exception as e:  # noqa: BLE001 - one pack's failure must not abort the pass
                logger.exception("content index failed for pack %s", pack_dir)
                result.failures.append(f"{name}: {e}")
                continue
            if outcome is None:
                # Gone, or indexed, by what had the library meanwhile.
                if on_progress is not None:
                    on_progress.pack_finished(index, total, name, PackIndexResult())
                continue
            result.files_hashed += outcome.hashed
            result.files_unchanged += outcome.unchanged
            result.rows_removed += outcome.removed
            result.unreadable += outcome.unreadable
            result.changed_while_reading += outcome.changed_while_reading
            result.bytes_read += outcome.bytes_read
            if outcome.finished:
                result.packs_indexed += 1
            elif is_cancelled(cancel):
                # Cut off by a Pause or a Restart: not finished, so not
                # counted, or a paused import's stage reads one more than
                # the packs it has indexed. The next leg reads it again.
                break
            else:
                result.skipped.append(f"{name} (the pack folder could not be listed)")
            if on_progress is not None:
                on_progress.pack_finished(index, total, name, outcome)
        result.stopped = is_cancelled(cancel)
    finally:
        conn.close()
    result.elapsed_seconds = time.monotonic() - started
    result.access.log_summary("the library")
    return result
