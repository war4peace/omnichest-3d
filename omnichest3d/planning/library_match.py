"""Checks whether an intake unit's content already exists in the library,
by comparing its source signature (execution/signatures.py) against every
accepted pack's recorded source_hash - independent of where either one
lives on disk (architecture.md, "Content signatures").

Unlike planning/collision.py's plain path-existence check, this always
computes the unit's hash (real I/O for archive-backed kinds - see
execution/signatures.py's docstring for the cost tradeoff) and searches
the whole library, not just a single colliding destination path. This is
deliberate: a pack re-downloaded under a *different* filename lands at a
different, non-colliding destination and would never be caught by a
collision-scoped check - the exact gap this module closes.

Real feedback: Pre-check and Run each make their own fully independent
call into this function for every eligible unit - Run always redoes the
whole plan fresh (execution/runner.py's own "belt-and-suspenders"
re-verify), so clicking Run right after Pre-check paid the full-content
hashing cost twice in a row for the exact same, unchanged files. Fixed
with a cache (library_db's source_hash_cache table, keyed by unit_id)
guarded by a (path, size, mtime_ns) fingerprint per source file - cheap
`stat()` calls only, no content read. A fingerprint mismatch (the file
actually changed) is treated as a plain cache miss and re-hashes normally,
same as no entry at all - the same "sure enough" tradeoff make/rsync
already make, accepted here too. No cleanup job: an orphaned row for a
since-deleted source is harmless dead weight, never looked up again once
scan_stl_dl stops rediscovering that unit_id.

content_fingerprint is also imported by planning/freespace.py, whose
expensive step is the exact extracted size, by real archive extraction.
freespace.py caches its own result under the SAME source_hash_cache row,
keyed by this exact same fingerprint value - reusing this one function
(rather than each module computing its own) is what guarantees both caches
agree on "has this unit's content actually changed" without needing to be
kept in sync by hand.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from omnichest3d import library_db
from omnichest3d.discovery.models import IntakeKind, IntakeUnit
from omnichest3d.execution.signatures import hash_source


def content_fingerprint(unit: IntakeUnit) -> str:
    """Cheap (no content read) per-source-file (path, size, mtime_ns)
    triples, in unit.sources' existing order - the same order hash_source
    already relies on for multipart concatenation, so this introduces no
    new ordering requirement. mtime_ns (not the float mtime) avoids
    rounding-equality issues for free, since stat() already returns it.
    Shared by every source_hash_cache-backed cache (this module's own
    source-hash cache, planning/freespace.py's exact-extracted-size
    cache) - the one place "what counts as unchanged" is decided."""
    parts = []
    for s in unit.sources:
        st = s.path.stat()
        parts.append([str(s.path), st.st_size, st.st_mtime_ns])
    return json.dumps(parts)


@dataclass(frozen=True)
class LibraryMatch:
    matched: bool
    # Always populated, even when unmatched, so callers can thread it
    # forward (e.g. onto IntakeUnitPlan.source_hash) and avoid re-hashing
    # the same archive again later in the same run.
    source_hash: str = ""
    pack_id: int | None = None
    pack_name: str = ""
    pack_stl_out_path: str = ""
    pack_accepted_at: str = ""


def is_a_folder_download(unit: IntakeUnit) -> bool:
    """A download whose source is a folder. Its content_fingerprint is the
    folder's own size and mtime, which an edit to a file inside it does not
    move, so nothing keyed on that fingerprint can be trusted to notice the
    edit."""
    return unit.kind in (IntakeKind.LOOSE_DIRECTORY, IntakeKind.DUPLICATE_PAIR)


def check_already_in_library(unit: IntakeUnit, conn: sqlite3.Connection) -> LibraryMatch:
    """A folder download's hash is taken fresh every time rather than
    cached (see is_a_folder_download): for a folder it is a walk of names
    and sizes, never a read, so the cache was saving almost nothing and
    could answer for a folder that had changed."""
    if is_a_folder_download(unit):
        source_hash = hash_source(unit)
    else:
        fingerprint = content_fingerprint(unit)
        source_hash = library_db.get_cached_source_hash(conn, unit.unit_id, fingerprint)
        if source_hash is None:
            source_hash = hash_source(unit)
            library_db.upsert_source_hash_cache(conn, unit.unit_id, fingerprint, source_hash)
    row = library_db.find_pack_by_source_hash(conn, source_hash)
    if row is None:
        return LibraryMatch(matched=False, source_hash=source_hash)
    return LibraryMatch(
        matched=True,
        source_hash=source_hash,
        pack_id=row["id"],
        pack_name=row["display_name"],
        pack_stl_out_path=row["stl_out_path"],
        pack_accepted_at=row["accepted_at"],
    )
