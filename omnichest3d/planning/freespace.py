"""Free-space guard (architecture.md "Free space guard").

Two shares, two models, and the difference between them is where a
unit's bytes end up. stl_tmp holds one unit's extraction at a time and
is emptied again the moment that unit moves out, so each unit is checked
independently against stl_tmp's headroom. stl_out is the permanent
library, so every accepted unit's bytes stay there for good and the
batch's own running total is subtracted as it goes. Both apply the same
Unraid-enforced floor. A unit that does not fit is skipped and is NOT
added to the running total — "process sequentially, skip what doesn't
fit", from architecture.md.

The expensive part of a pre-check is estimate_extracted_size's
exact-sizing path (_exact_extracted_size, below) - genuine archive
extraction (real zipfile.extract/unrar/7z calls) to measure nested-archive
content. Two things keep it rare: (1) planning/dryrun.py does not even
call SequentialFreeSpaceGuard.check for a unit that's already going to
be skipped for an unrelated reason (a collision, an already-in-library
match) - the estimate would never be used. (2) The exact result, when
the real computation DOES run and succeed, is cached in library_db's
source_hash_cache table (same (unit_id, fingerprint) row
planning/library_match.py's hash cache already maintains, same
content_fingerprint function) - a later pre-check over unchanged content
reuses the cached byte count instead of re-extracting anything. Both
together mean a real pre-check over a mostly-unchanged library should
approach the cost of the scan/stat work alone, not the extraction work.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from omnichest3d import library_db, scratch_folders
from omnichest3d.constants import (
    ARCHIVE_EXTS,
    DEFAULT_EXPANSION_RATIO,
    EXPANSION_RATIOS,
    MAX_NESTED_ARCHIVE_DEPTH,
    MAX_NESTED_ENTRY_EXACT_SIZE_BYTES,
)
from omnichest3d.discovery.models import ArchiveConvention, IntakeKind, IntakeUnit
from omnichest3d.execution.archive_tools import (
    ArchiveEntry,
    extract_single_entry,
    list_archive_contents,
)
from omnichest3d.execution import volume_links
from omnichest3d.execution.dispatch import is_reassembled_rar_split
from omnichest3d.planning.library_match import content_fingerprint
from omnichest3d.planning.unit_contents import archive_listing
from omnichest3d.report.models import SpaceEstimate

_MULTIPART_CONVENTION_EXT = {
    ArchiveConvention.PART_N_RAR: "rar",
    ArchiveConvention.CLASSIC_RNN: "rar",
    ArchiveConvention.SEVEN_Z_NATIVE: "7z",
    # A spanned set really is a zip, so the zip expansion ratio is the
    # right fallback - even though the tool that opens it is 7-Zip. The
    # two answer different questions: this one is "how much does this
    # FORMAT expand", the one in _exact_extracted_size is "which binary
    # can read this file".
    ArchiveConvention.SPLIT_ZIP: "zip",
}


def _archive_ext_for(unit: IntakeUnit) -> str | None:
    """Returns the archive extension used to look up an expansion ratio,
    or None if this unit isn't an archive being extracted at all (loose
    files/folders are just moved, not extracted — no expansion).
    """
    if unit.kind is IntakeKind.SINGLE_ARCHIVE:
        return unit.sources[0].ext
    if unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP and unit.multipart is not None:
        conv = unit.multipart.convention
        if conv is ArchiveConvention.DASH_DASH_NNN:
            return unit.sources[0].ext
        if is_reassembled_rar_split(unit):
            # A `.001` split of a RAR, which the run reassembles and
            # gives to unrar (execution/dispatch.py). It expands like the
            # rar it is, not like the 7z its numbering resembles.
            return "rar"
        return _MULTIPART_CONVENTION_EXT.get(conv)
    return None


def _ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _sum_entries_recursive(
    entries: list[ArchiveEntry],
    source_archive: Path,
    ext: str,
    scratch_root: Path,
    depth: int,
    config_path: Path | None = None,
) -> int | None:
    """Sums entry sizes, recursing into any entry that is itself an
    archive (architecture.md "Archive intake" - a real, non-rare corner
    case: 25 of ~193 top-level archives in stl_dl contain at least one
    nested archive). A nested entry can't be listed in place - unrar/7z
    need a real file - so it's pulled out via extract_single_entry into
    a scratch subfolder under scratch_root (stl_tmp), listed, summed,
    then deleted immediately. This is dry run's one deliberate, scoped
    exception to zero-write: bounded to a single entry at a time,
    cleaned up right after use, and only paid by units that actually
    contain nested archives. Returns None (never raises) on any
    failure anywhere in the recursion - corrupt nested archive,
    MAX_NESTED_ARCHIVE_DEPTH exceeded, or a nested entry over
    MAX_NESTED_ENTRY_EXACT_SIZE_BYTES (real data: a handful of huge
    nested entries - 28 of 97, totaling 36.4 of 42.7 GB - otherwise
    dominate dry-run wall-clock time; this trades exactness for the
    rare huge case to keep dry run fast for the common one) - so the
    caller can fall back the *whole* unit to the ratio-based guess
    rather than mixing an exact partial sum with a guessed one.
    """
    if depth > MAX_NESTED_ARCHIVE_DEPTH:
        return None
    total = 0
    for entry in entries:
        inner_ext = _ext_of(entry.relative_path)
        if inner_ext not in ARCHIVE_EXTS:
            total += entry.size_bytes
            continue
        if entry.size_bytes > MAX_NESTED_ENTRY_EXACT_SIZE_BYTES:
            return None
        # Written down for the next start, should a restart leave it, and
        # removed folders and all, though the archive keeps them
        # read-only.
        scratch_dir = scratch_folders.make(config_path, scratch_root, ".dryrun-nested-")
        try:
            nested_path = extract_single_entry(source_archive, ext, entry.relative_path, scratch_dir)
            if nested_path is None:
                return None
            nested_entries = list_archive_contents(nested_path, inner_ext)
            if nested_entries is None:
                return None
            nested_total = _sum_entries_recursive(
                nested_entries, nested_path, inner_ext, scratch_root, depth + 1, config_path
            )
            if nested_total is None:
                return None
            total += nested_total
        finally:
            scratch_folders.remove(config_path, scratch_dir)
    return total


def _exact_extracted_size(unit: IntakeUnit, scratch_root: Path, config_path: Path | None = None) -> int | None:
    """Real uncompressed size, summed from a zero-write archive-content
    listing (omnichest3d.execution.archive_tools - the same listing
    code built for duplicate-pair verification; every entry's
    size_bytes is confirmed uncompressed, not packed/compressed size),
    recursing into any nested archive entries (see
    _sum_entries_recursive). None when not attempted/possible - a kind
    with nothing to list, a DASH_DASH_NNN group (a raw byte-split, not
    the archive format's own multi-volume mechanism - listing it needs
    the same scratch-file concat extraction does, which would cost a
    real write during a dry run), or a corrupt/unlistable archive
    (including a corrupt/too-deeply-nested inner archive). Never
    raises; the caller falls back to the ratio-based guess, same "safe
    fallback" contract as duplicate_verification.verify_duplicate_pair.
    """
    # How each kind of download is listed is decided in one place,
    # planning/unit_contents.archive_listing, which the content comparison
    # reads the same listings through.
    entries, archive_path, ext = archive_listing(unit)
    if entries is None or archive_path is None:
        return None
    # A nested entry is pulled out by unrar, which has to be able to
    # follow the set's volumes to reach it (execution/volume_links.py).
    with volume_links.for_unrar(unit, archive_path) as opened:
        return _sum_entries_recursive(entries, opened, ext, scratch_root, 0, config_path)


def estimate_extracted_size(
    unit: IntakeUnit,
    scratch_root: Path,
    conn: sqlite3.Connection | None = None,
    config_path: Path | None = None,
) -> tuple[int, float, bool]:
    """Returns (compressed_size_bytes, expansion_ratio_used, is_exact).

    Prefers the real uncompressed size from _exact_extracted_size(); an
    exact result is expressed as a ratio too (exact / compressed) so
    the downstream formula (compressed_size * ratio * safety_margin)
    needs no changes at all - is_exact only tells the report which
    numbers are real vs. a guess. scratch_root (stl_tmp) is used only
    when the unit contains a nested archive (see _sum_entries_recursive)
    - the one case exact sizing needs a small, immediately-cleaned-up
    real write.

    When `conn` is given (same optional library_db connection
    planning/library_match.py's hash cache already uses - None for a
    from-scratch install with no db yet), the real exact-size computation
    is skipped entirely on a cache hit, and a freshly-computed exact
    result is cached for next time - see this module's own docstring and
    library_db.py's
    get_cached_exact_extracted_bytes/upsert_cached_exact_extracted_bytes.

    Falls back to the measured per-format expansion ratio when exact
    sizing isn't available. For DASH_DASH_NNN units, that fallback
    ratio is inflated by +1.0x: execution (omnichest3d.execution.concat)
    reassembles the split parts into a scratch copy before dispatching
    to the real archive tool, so for a brief window the transient
    scratch file (1x compressed size) sits alongside the extracted
    output (ratio x compressed size) at the same time — a real,
    measurable peak-usage gap the plain ratio doesn't otherwise cover.
    """
    compressed = unit.total_size_bytes

    fingerprint = content_fingerprint(unit) if conn is not None else None
    if fingerprint is not None:
        cached = library_db.get_cached_exact_extracted_bytes(conn, unit.unit_id, fingerprint)
        if cached is not None:
            return compressed, (cached / compressed if compressed else 1.0), True

    exact = _exact_extracted_size(unit, scratch_root, config_path)
    if exact is not None:
        if fingerprint is not None:
            library_db.upsert_cached_exact_extracted_bytes(conn, unit.unit_id, fingerprint, exact)
        return compressed, (exact / compressed if compressed else 1.0), True

    ext = _archive_ext_for(unit)
    if ext is None:
        # No expansion happens for a non-archive kind - total_size_bytes
        # already IS the final size, not a guess, EXCEPT DUPLICATE_PAIR:
        # there it's the redundant archive's compressed size standing in
        # for the real (unmeasured here) folder content - a proxy, not
        # a number verified against what's actually on disk.
        is_exact = unit.kind is not IntakeKind.DUPLICATE_PAIR
        return compressed, 1.0, is_exact
    ratio = EXPANSION_RATIOS.get(ext, DEFAULT_EXPANSION_RATIO)
    if (
        unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
        and unit.multipart is not None
        and unit.multipart.convention is ArchiveConvention.DASH_DASH_NNN
    ) or is_reassembled_rar_split(unit):
        # Both of these are reassembled into a scratch copy before they
        # are extracted, so stl_tmp holds the whole archive AGAIN
        # alongside what comes out of it. +1.0 is that second copy: the
        # parts' own compressed size, which is what `compressed` already
        # is.
        ratio += 1.0
    return compressed, ratio, False


class SequentialFreeSpaceGuard:
    """Checks each unit against BOTH shares it will occupy: stl_tmp
    independently, stl_out cumulatively.

    **stl_tmp, independently.** Real bug found against real downloads: an
    earlier version of this guard summed every unit's estimated extracted
    size into a running total and compared THAT to a single fixed
    headroom, flagging 14 real units "Insufficient free space" even though
    none of them individually came close to exceeding stl_tmp's real ~241
    GB headroom (307.93 GB was the batch's summed total). That cumulative
    model was only ever correct because stl_tmp and stl_out used to share
    one physical pool (see architecture.md's "Runtime constraints"). Per
    the already-decided sequential processing order (extract -> normalize
    -> move to stl_out, one unit at a time), stl_tmp's scratch space for a
    finished unit is freed before the next unit's extraction begins, so
    the only question that matters per unit is whether THAT unit's own
    peak transient usage fits.

    **stl_out, cumulatively**. The same repointing that made stl_tmp's
    model per-unit gave stl_out no floor at all: this guard read
    disk_usage(stl_tmp_root) and nothing else, so the share every accepted
    unit lands on permanently was unchecked from the day the two stopped
    sharing a pool. And there the cumulative model is the correct one, for
    exactly the reason it was correct for the shared pool - a unit that
    has been moved into stl_out has not given its bytes back, so a batch
    of 200 one-gigabyte units really does need 200 GB, not one. Checking
    it per-unit would pass every one of them into a share with 100 GB left
    and hit ENOSPC part-way through, which is the failure
    execution/categorize.py's staging now contains rather than one it can
    prevent.

    **Per library**. Each new pack lands in one library, which is its own
    share, so the running total is kept per library and each library's
    headroom is read the first time a unit is headed for it - never for a
    library no unit in the batch goes to. Two libraries that are two
    shares of one array are counted as two: nothing on an NFS mount says
    they share a disk.
    """

    def __init__(
        self,
        stl_tmp_root: Path,
        floor_gb: float,
        safety_margin: float,
        conn: sqlite3.Connection | None = None,
        config_path: Path | None = None,
    ):
        #: Where the scratch of a nested archive is written down
        #: (scratch_folders).
        self._config_path = config_path
        self._floor_bytes = int(floor_gb * (1024**3))
        self._headroom_bytes = max(0, shutil.disk_usage(stl_tmp_root).free - self._floor_bytes)
        # Each library's is read once, like stl_tmp's, and drawn down by
        # check() rather than re-read per unit: a pre-check makes no
        # writes, so the live figure would not move anyway, and a batch
        # has to be measured against what it will collectively consume.
        self._library_headroom_bytes: dict[str, int] = {}
        self._library_committed_bytes: dict[str, int] = {}
        self._safety_margin = safety_margin
        self._stl_tmp_root = stl_tmp_root
        # The same optional connection planning/dryrun.py already has on
        # hand for the hash cache - lets estimate_extracted_size
        # skip/cache the expensive exact-sizing step (see this module's
        # own docstring).
        self._conn = conn

    def _headroom_of(self, library) -> int:
        """`library`'s headroom above the floor, read the first time it is
        asked for. A share that cannot be asked has none: a unit headed
        for it is held for space, which is what it would run out of."""
        key = str(library.path)
        if key not in self._library_headroom_bytes:
            try:
                free = shutil.disk_usage(library.path).free
            except OSError:
                free = 0
            self._library_headroom_bytes[key] = max(0, free - self._floor_bytes)
        return self._library_headroom_bytes[key]

    def check(self, unit: IntakeUnit, library) -> SpaceEstimate:
        """`library` is where the unit lands - anything with a `label` and
        a `path`: a LibraryOption, a LibraryPlace."""
        compressed_size, ratio, is_exact = estimate_extracted_size(
            unit, self._stl_tmp_root, self._conn, self._config_path
        )
        # The cover sidecars are added AFTER the ratio, not before it. They are copied into
        # the destination, not extracted, so multiplying them by an archive's expansion
        # ratio would overstate them - and in the direction that matters: the smallest real
        # unit in the backlog is a 44 kB zip with a 95 kB jpg beside it, where the image is
        # larger than the archive. Excluded from total_size_bytes for the same reason
        # (discovery/models.py). EVERY sidecar, not one of each: the runner copies all of
        # them, so the estimate has to cover all of them. Videos are the larger by an order
        # of magnitude - one batch's seven run 1.0 to 5.1 MB against a 65-280 kB image.
        cover_bytes = sum(
            sidecar.file.size_bytes
            for sidecar in (*unit.cover_images, *unit.cover_videos)
        )
        estimated = int(compressed_size * ratio * self._safety_margin) + cover_bytes
        # One estimate, two comparisons. The number is the same for both
        # shares because it already is what the unit occupies once
        # extracted: stl_tmp holds exactly that while the unit is being
        # normalized, and stl_out holds exactly that once it is moved.
        key = str(library.path)
        stl_out_headroom = max(0, self._headroom_of(library) - self._library_committed_bytes.get(key, 0))
        short: list[str] = []
        if estimated > self._headroom_bytes:
            short.append("stl_tmp")
        if estimated > stl_out_headroom:
            short.append("stl_out")
        if not short:
            # Only a unit that is actually going to be processed claims
            # its library's space; a skipped one never lands there.
            self._library_committed_bytes[key] = self._library_committed_bytes.get(key, 0) + estimated
        return SpaceEstimate(
            compressed_size_bytes=compressed_size,
            expansion_ratio_used=ratio,
            estimated_extracted_bytes=estimated,
            headroom_bytes=self._headroom_bytes,
            sufficient=not short,
            is_exact=is_exact,
            stl_out_headroom_bytes=stl_out_headroom,
            short_shares=tuple(short),
            library_label=library.label,
        )
