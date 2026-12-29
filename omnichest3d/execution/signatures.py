"""Content signatures recorded for an accepted unit's source and
destination (architecture.md, "Content signatures" section), so a later
dry run can tell a genuine destination-name collision apart from "this
exact source was already accepted before" (planning/collision.py).

Two different signature shapes, deliberately:
- hash_source: full-byte sha256 of the raw source archive file(s), in
  declared/part order, for kinds backed by a single file or an ordered
  multipart set (SINGLE_ARCHIVE, MULTIPART_ARCHIVE_GROUP) - cheap to
  stream, and a real content signature, not just a manifest.
- manifest_hash: sha256 over sorted (relative_path, size_bytes) tuples of
  a directory tree - used as hash_source's fallback for kinds with no
  single archive to stream (DUPLICATE_PAIR, LOOSE_DIRECTORY), and as the
  only signature ever computed for a destination (some real packs are
  multi-GB; full-content hashing every accepted pack's final stl_out tree
  isn't worth the cost). Same (relative_path, size) primitive already
  used, unpersisted, by planning/duplicate_verification.py's
  verify_duplicate_pair - this is that idea, persisted.

Accepted asymmetry: a source and a destination signature are never
compared directly against each other - only source-to-source (a
candidate unit's freshly computed hash_source against a previously
recorded packs.source_hash, in planning/collision.py) or, in principle,
destination-to-destination. hash_source and manifest_hash are not
interchangeable for the same content.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

from omnichest3d.discovery.models import IntakeKind, IntakeUnit

_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB - streaming-safe for multi-GB archives


def _hash_entries(entries: list[tuple[str, int]]) -> str:
    """The name's own bytes: for a UTF-8 name, its UTF-8; for one that is
    not, the bytes on disk, which a strict encode refused - so a download
    holding one ended its pre-check."""
    h = hashlib.sha256()
    for rel_path, size_bytes in sorted(entries):
        h.update(rel_path.encode("utf-8", "surrogateescape"))
        h.update(b"\x00")
        h.update(str(size_bytes).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def manifest_hash_from_entries(entries: Iterable[tuple[str, int]]) -> str:
    """manifest_hash's hashing half, split out so a caller that already
    walked the tree for its own reasons doesn't have to walk it a second
    time just to get the same number.

    For execution/reconcile.py, which makes exactly one os.walk per pack
    and feeds every consumer from it (model enumeration, resin detection,
    and this) rather than the three independent rglob passes that doing
    it the obvious way would cost - real NFS round trips, ~5 stat() calls
    per file across a 13.6K-file library. Routing both this and
    manifest_hash below through the same _hash_entries is what guarantees
    the two produce byte-identical output; a second hasher written "the
    same way" would not.

    Entries are (relative_path_as_posix, size_bytes) - the caller is
    responsible for that shape, including using as_posix() rather than
    str(), since the hash is order-independent (sorted here) but not
    separator-independent."""
    return _hash_entries(list(entries))


def manifest_hash(root: Path) -> str:
    """sha256 over sorted (relative_path, size_bytes) tuples of every file
    under root. Zero content reads - just stat calls."""
    return manifest_hash_from_entries(
        (p.relative_to(root).as_posix(), p.stat().st_size) for p in root.rglob("*") if p.is_file()
    )


def _hash_files_concatenated(paths: list[Path]) -> str:
    """Streams each file's real bytes, in the given order, into one
    sha256 - bounded 4 MiB read chunks, safe for multi-GB files."""
    h = hashlib.sha256()
    for path in paths:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(_CHUNK_SIZE), b""):
                h.update(chunk)
    return h.hexdigest()


def hash_source(unit: IntakeUnit) -> str:
    """The recorded source signature for an intake unit, per kind:
    - SINGLE_ARCHIVE / MULTIPART_ARCHIVE_GROUP: full-byte sha256 of the
      archive file(s), in declared/part order (unit.sources is already
      that order).
    - DUPLICATE_PAIR / LOOSE_DIRECTORY: no single archive file to stream
      - manifest_hash of the directory side instead (unit.sources[0] -
      scanner.py's construction order guarantees the dir is always first
      for DUPLICATE_PAIR, same convention duplicate_verification.py
      relies on). Matches what actually gets copied into the pack.
    - Anything else (LOOSE_FILE_GROUP: a flat list of loose files with no
      common directory root): manifest hash over the sources' own
      (name, size) pairs directly - same algorithm, no directory walk
      needed since there's nothing to walk.

    Never called for ORPHAN units - orphans stay in stl_dl, never
    accepted into the library, so they never need a recorded signature.
    """
    if unit.kind in (IntakeKind.SINGLE_ARCHIVE, IntakeKind.MULTIPART_ARCHIVE_GROUP):
        return _hash_files_concatenated([s.path for s in unit.sources])
    if unit.kind in (IntakeKind.DUPLICATE_PAIR, IntakeKind.LOOSE_DIRECTORY):
        return manifest_hash(unit.sources[0].path)
    return _hash_entries([(s.name, s.size_bytes) for s in unit.sources])
