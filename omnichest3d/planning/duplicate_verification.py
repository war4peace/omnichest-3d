"""Verifies whether a DUPLICATE_PAIR unit's archive side is safe to treat
as redundant - i.e. its content is a subset of (or identical to) the
already-extracted folder sitting next to it, so a human doesn't need to
compare the two by hand (architecture.md, "Archive intake" section).

Deliberately narrow: only filenames + sizes are compared (not full
content hashes) - zero disk writes, fast, and identical logic across
zip/rar/7z via execution/archive_tools.py's listing functions. Only
attempted when the archive side is a single, non-multipart file; a
multipart-group duplicate pair is always left NEEDS_ATTENTION (no real
data has ever shown this case, and verifying it would either need a
scratch-file write just to read combined DASH_DASH_NNN content -
breaking dry run's zero-write guarantee - or real per-convention
"first part" plumbing with nothing to validate it against).
"""

from __future__ import annotations

import os
from pathlib import Path

from omnichest3d.discovery.models import IntakeUnit
from omnichest3d.discovery.multipart import classify_multipart_candidate
from omnichest3d.execution.archive_tools import list_archive_contents


def _walk_folder(root: Path) -> set[tuple[str, int]]:
    entries: set[tuple[str, int]] = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            entries.add((rel, full.stat().st_size))
    return entries


def verify_duplicate_pair(unit: IntakeUnit) -> tuple[str | None, str | None]:
    """Returns (safe_note, unsafe_note) - exactly one is non-None, or
    both are None when verification wasn't attempted/possible at all
    (out of scope, or the archive couldn't be listed).

    safe_note: human-readable confirmation ("... is identical to ..." /
    "... is a subset of ...") - the unit is safe to plan automatically.
    unsafe_note: a short reason verification found real content the
    folder doesn't have, worth surfacing even though the unit still
    needs a human - explains why THIS pair didn't auto-resolve.
    """
    dir_source = unit.sources[0]  # scanner.py's construction order: dir always first
    archive_sources = unit.sources[1:]
    if len(archive_sources) != 1:
        return None, None  # multipart-group duplicate pair: out of scope

    archive = archive_sources[0]
    if classify_multipart_candidate(archive.name) is not None:
        return None, None  # a lone multipart-convention file: out of scope, stay cautious

    entries = list_archive_contents(archive.path, archive.ext)
    if entries is None:
        return None, None  # couldn't list it - can't verify

    archive_set = {(e.relative_path, e.size_bytes) for e in entries}
    folder_set = _walk_folder(Path(dir_source.path))

    if archive_set <= folder_set:
        return "The folder has every file of the archive, so the run uses the folder and deletes both.", None

    missing = len(archive_set - folder_set)
    return None, f"The folder lacks {missing:,} {'file' if missing == 1 else 'files'} of the archive."
