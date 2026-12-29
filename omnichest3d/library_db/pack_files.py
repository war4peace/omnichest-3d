"""Both halves of comparing by content: what every file in a pack holds
(`pack_files`, schema 32, filled only by execution/content_index.py), and
what a download in stl_dl holds (`source_contents`, schema 33, written
only by planning/unit_contents.py). Each writer says what goes in and
why.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterable
from dataclasses import dataclass

from omnichest3d.library_db.common import _delete_units_not_in, _now_iso, keep_pack_size, logger


@dataclass(frozen=True)
class IndexedFile:
    relative_path: str
    size_bytes: int
    mtime_ns: int
    crc32: int
    sha256: bytes
    #: What its bytes call for when they contradict its name, "" when they
    #: do not, None when not known (schema 56; content_kinds.content_ext).
    content_ext: str | None = None


#: The dates SQLite's 64-bit INTEGER can hold, in nanoseconds: 1677 to 2262.
_EARLIEST_NS, _LATEST_NS = -(2**63), 2**63 - 1


def _stored_mtime_ns(mtime_ns: int) -> int:
    """A file's `st_mtime_ns` as `pack_files` keeps it: itself, for every
    date SQLite's 64-bit INTEGER can hold - up to the year 2262 - and a
    later one as the latest it can, an earlier one as the earliest. One
    library held files dated 6666, and storing one as it is raised
    OverflowError, which left its whole pack unindexed on every pass.

    Held at the end of the range, not wrapped into it: a wrapped 6666
    would be any date at all, and the Extensions and dates step, which
    lists the rows dated in the future, could not tell it from a true
    one. The column is otherwise only compared for equality - is this the
    file a row was read from? - and an unchanged file is held at the same
    value every time. Private, so that nothing compares a date with a row
    but through `as_indexed` and `stamp_of`: a comparison of the raw
    `st_mtime_ns` would call a file dated 6666 changed, and refuse it for
    ever."""
    return min(max(mtime_ns, _EARLIEST_NS), _LATEST_NS)


def stamp_of(size_bytes: int, mtime_ns: int) -> tuple[int, int]:
    """A file's size and modification time as a `pack_files` row keeps
    them: what a walk's entry is compared with a row's
    `(size_bytes, mtime_ns)` as (content_index.index_pack's "unchanged"
    and moved-inside checks, content_index.current_rows)."""
    return size_bytes, _stored_mtime_ns(mtime_ns)


def as_indexed(found: os.stat_result, size_bytes: int, mtime_ns: int) -> bool:
    """Whether the file `found` - an `lstat` of it - is still the one the
    content index read: a regular file, of `size_bytes`, whose
    modification time as `pack_files` keeps it is `mtime_ns`. The two
    numbers are a row's, or a look's record's copy of a row's.

    What every removal asks before it takes a file (a removal takes a
    file only as the index read it), and every proof that a file still
    holds the bytes its row names. A symlink or a folder standing where
    an indexed file was is never as indexed: the index leaves symlinks
    out, and has no row for a folder."""
    return stat.S_ISREG(found.st_mode) and stamp_of(found.st_size, found.st_mtime_ns) == (size_bytes, mtime_ns)


def pack_file_stamps(conn: sqlite3.Connection, pack_id: int) -> dict[str, tuple[int, int]]:
    """relative_path -> (size, mtime_ns) for every row of one pack: what a
    pass compares its walk with, to know which files it need not read
    again."""
    return {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            "SELECT relative_path, size_bytes, mtime_ns FROM pack_files WHERE pack_id = ?", (pack_id,)
        )
    }


def pack_file_paths(conn: sqlite3.Connection, pack_id: int) -> list[str]:
    """Every file of one pack, as its path relative to the pack: what the
    cover picker chooses among, without walking a folder that can hold
    tens of thousands of files on the share."""
    return [row[0] for row in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))]


def pack_files(conn: sqlite3.Connection, pack_id: int) -> list[IndexedFile]:
    return [
        IndexedFile(row[0], row[1], row[2], row[3], bytes(row[4]), row[5])
        for row in conn.execute(
            "SELECT relative_path, size_bytes, mtime_ns, crc32, sha256, content_ext FROM pack_files "
            "WHERE pack_id = ? ORDER BY relative_path",
            (pack_id,),
        )
    ]


def write_pack_files(conn: sqlite3.Connection, pack_id: int, files: Iterable[IndexedFile]) -> None:
    """Upserts, in one short transaction. The reading happened before it:
    a write lock is never held across a hash. A file's `content_ext` is
    what the writer read of it, None when it read nothing that says
    (schema 56)."""
    with conn:
        conn.executemany(
            """
            INSERT INTO pack_files (pack_id, relative_path, size_bytes, mtime_ns, crc32, sha256, content_ext)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (pack_id, relative_path) DO UPDATE SET
                size_bytes = excluded.size_bytes,
                mtime_ns = excluded.mtime_ns,
                crc32 = excluded.crc32,
                sha256 = excluded.sha256,
                content_ext = excluded.content_ext
            """,
            [
                (pack_id, f.relative_path, f.size_bytes, _stored_mtime_ns(f.mtime_ns), f.crc32, f.sha256, f.content_ext)
                for f in files
            ],
        )
        keep_pack_size(conn, pack_id)


def move_pack_files(conn: sqlite3.Connection, pack_id: int, moves: Iterable[tuple[str, str]]) -> int:
    """Files moved inside their pack, (old path, new path) each: their rows'
    paths rewritten, so what they hold is not read again. The caller has made
    sure no row holds a new path."""
    with conn:
        moved = conn.executemany(
            "UPDATE pack_files SET relative_path = ? WHERE pack_id = ? AND relative_path = ?",
            [(new, pack_id, old) for old, new in moves],
        ).rowcount
        # A move changes no size. Re-summed all the same, so that every
        # writer of the table keeps the size and none has to be argued
        # an exception (keep_pack_size).
        keep_pack_size(conn, pack_id)
        return moved


def set_content_ext(conn: sqlite3.Connection, pack_id: int, relative_path: str, content_ext: str) -> None:
    """What one file's bytes say against its name, known without a read:
    a rename that named the file by its content agrees with it (schema
    56; lost_extensions, wrong_extensions)."""
    with conn:
        conn.execute(
            "UPDATE pack_files SET content_ext = ? WHERE pack_id = ? AND relative_path = ?",
            (content_ext, pack_id, relative_path),
        )
        # Changes no size. Re-summed all the same, as move_pack_files does,
        # so no writer of the table has to be argued an exception.
        keep_pack_size(conn, pack_id)


def set_indexed_mtime(
    conn: sqlite3.Connection, pack_id: int, relative_path: str, size_bytes: int, was_ns: int, now_ns: int
) -> bool:
    """One file's modification time changed by the tool itself, its bytes
    untouched: the Extensions and dates step setting a date in the future
    back (execution/future_dates.py). Written only over the row the file
    was read as - `size_bytes` and `was_ns` as the row keeps them - so a
    pass that read the file again in between wins. Without it every later
    pass would take the file for a changed one, and refuse it or read it
    whole again. True when the row was the one."""
    with conn:
        changed = conn.execute(
            "UPDATE pack_files SET mtime_ns = ? WHERE pack_id = ? AND relative_path = ? "
            "AND size_bytes = ? AND mtime_ns = ?",
            (_stored_mtime_ns(now_ns), pack_id, relative_path, size_bytes, was_ns),
        ).rowcount
        # Changes no size. Re-summed all the same, as set_content_ext does.
        keep_pack_size(conn, pack_id)
    return bool(changed)


def dated_after(conn: sqlite3.Connection, folder_id: int, cutoff_ns: int) -> list[sqlite3.Row]:
    """Every file of library `folder_id`'s packs - a pack marked gone left
    out - whose modification time, as the index keeps it, is after
    `cutoff_ns`: through idx_pack_files_mtime (schema 75), since the
    Libraries page asks on every draw, where a scan of the table was a
    quarter of a second on live."""
    return conn.execute(
        "SELECT f.pack_id, f.relative_path, f.size_bytes, f.mtime_ns "
        "FROM pack_files f INDEXED BY idx_pack_files_mtime JOIN packs p ON p.id = f.pack_id "
        "WHERE f.mtime_ns > ? AND p.folder_id = ? AND p.missing_since IS NULL",
        (_stored_mtime_ns(cutoff_ns), folder_id),
    ).fetchall()


def newest_dated_before(conn: sqlite3.Connection, pack_id: int, cutoff_ns: int) -> int | None:
    """The newest modification time of pack `pack_id`'s files, as the
    index keeps it, that is not after `cutoff_ns`; None when it has none."""
    return conn.execute(
        "SELECT MAX(mtime_ns) FROM pack_files WHERE pack_id = ? AND mtime_ns <= ?",
        (pack_id, _stored_mtime_ns(cutoff_ns)),
    ).fetchone()[0]


def record_content_exts(conn: sqlite3.Connection, pack_id: int, answers: Iterable[tuple[str, str, int, int]]) -> None:
    """What a look read of one pack's files (execution/wrong_extensions.py):
    (content_ext, relative path, size, mtime_ns) each, written only to a
    row still unread at that size and time - a pass that hashed the file
    again in between has written its own answer. In one short
    transaction."""
    with conn:
        conn.executemany(
            "UPDATE pack_files SET content_ext = ? WHERE pack_id = ? AND relative_path = ? "
            "AND size_bytes = ? AND mtime_ns = ? AND content_ext IS NULL",
            [(ext, pack_id, path, size, mtime) for ext, path, size, mtime in answers],
        )
        keep_pack_size(conn, pack_id)


#: A row whose file name has no dot - no extension: the name after the last
#: `/`, the part `rtrim` leaves once every character but `/` is trimmed
#: from the end. Word for word the WHERE of the partial index
#: idx_pack_files_no_ext (schema 62), which a query must repeat to use it.
NAME_WITHOUT_EXTENSION_SQL = (
    "instr(substr(relative_path, length(rtrim(relative_path, replace(relative_path, '/', ''))) + 1), '.') = 0"
)


def files_without_extension(conn: sqlite3.Connection, folder_id: int) -> list[sqlite3.Row]:
    """The content index's rows of a library's packs - not one marked gone
    - whose file name has no extension, through idx_pack_files_no_ext
    alone: what the extensions page lists, without reading the table."""
    return conn.execute(
        "SELECT pack_id, relative_path, size_bytes, mtime_ns, sha256 FROM pack_files INDEXED BY idx_pack_files_no_ext "
        f"WHERE {NAME_WITHOUT_EXTENSION_SQL} AND pack_id IN "
        "(SELECT id FROM packs WHERE folder_id = ? AND missing_since IS NULL)",
        (folder_id,),
    ).fetchall()


def forget_pack_files(conn: sqlite3.Connection, pack_id: int, relative_paths: Iterable[str]) -> int:
    with conn:
        removed = conn.executemany(
            "DELETE FROM pack_files WHERE pack_id = ? AND relative_path = ?",
            [(pack_id, relative_path) for relative_path in relative_paths],
        ).rowcount
        keep_pack_size(conn, pack_id)
        return removed


def mark_pack_indexed(conn: sqlite3.Connection, pack_id: int) -> None:
    """A pass over the pack has finished: from now on its rows are the
    pack, and their sum is its size (common.pack_size_sql)."""
    with conn:
        conn.execute("UPDATE packs SET files_indexed_at = ? WHERE id = ?", (_now_iso(), pack_id))
        keep_pack_size(conn, pack_id)


def packs_to_index(
    conn: sqlite3.Connection, *, every_pack: bool = False, folder_id: int | None = None
) -> list[sqlite3.Row]:
    """The packs a library-wide pass should visit: those no pass has
    finished yet, or with `every_pack` all of them - which still reads
    only the files whose size or mtime changed. Of one library, or of
    all when `folder_id` is None, each with its library's path."""
    conditions = ["1" if every_pack else "p.files_indexed_at IS NULL"]
    params: tuple = ()
    if folder_id is not None:
        conditions.append("p.folder_id = ?")
        params = (folder_id,)
    return conn.execute(
        "SELECT p.id, p.display_name, p.stl_out_path, p.files_indexed_at, p.folder_id, f.path AS library_path "
        "FROM packs p LEFT JOIN library_folders f ON f.id = p.folder_id "
        f"WHERE {' AND '.join(conditions)} ORDER BY p.id",
        params,
    ).fetchall()


@dataclass(frozen=True)
class IndexCoverage:
    packs: int
    indexed_packs: int
    files: int
    bytes: int


def content_index_coverage(conn: sqlite3.Connection, folder_id: int | None = None) -> IndexCoverage:
    """How far the index reaches: of one library, or of all when
    `folder_id` is None."""
    where, params = ("1", ()) if folder_id is None else ("folder_id = ?", (folder_id,))
    packs, indexed = conn.execute(
        f"SELECT COUNT(*), COUNT(files_indexed_at) FROM packs WHERE {where}", params
    ).fetchone()
    if folder_id is None:
        files, total = conn.execute("SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM pack_files").fetchone()
    else:
        files, total = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(f.size_bytes), 0) FROM pack_files f "
            "JOIN packs p ON p.id = f.pack_id WHERE p.folder_id = ?",
            params,
        ).fetchone()
    return IndexCoverage(packs=packs, indexed_packs=indexed, files=files, bytes=total)


def get_source_contents(conn: sqlite3.Connection, unit_id: str) -> str | None:
    """The JSON document planning/unit_contents.py cached for a download,
    or None. The document carries its own fingerprint and per-file mtimes:
    whether it still holds is that module's question, not this one's."""
    row = conn.execute("SELECT document FROM source_contents WHERE unit_id = ?", (unit_id,)).fetchone()
    return row[0] if row else None


def put_source_contents(conn: sqlite3.Connection, unit_id: str, document: str) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO source_contents (unit_id, document, computed_at) VALUES (?, ?, ?)
            ON CONFLICT (unit_id) DO UPDATE SET
                document = excluded.document,
                computed_at = excluded.computed_at
            """,
            (unit_id, document, _now_iso()),
        )


def prune_source_contents(conn: sqlite3.Connection, live_unit_ids: Iterable[str]) -> int:
    """Drop what was read for downloads no longer in `stl_dl`. The same
    rule, and the same caller, as prune_source_hash_cache: only a
    complete, uncancelled pre-check knows which downloads those are."""
    removed = _delete_units_not_in(conn, "source_contents", live_unit_ids)
    if removed:
        logger.info("pruned %d cached download listing(s) no longer in stl_dl", removed)
    return removed
