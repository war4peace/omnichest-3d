"""Recursively extracts archives found nested inside an already-extracted
unit's destination folder (architecture.md "Archive intake" - an archive
containing archives, e.g. SV3D - Yola Sculpture.rar's 4 inner .zip
variants). Confirmed against real downloads: 25 of ~193 top-level
archives contain at least one nested archive - today's one-level-only
extraction (execution/dispatch.py) left all of that content compressed
and unbrowsable. Each nested archive gets its own named subfolder, never
flattened into its siblings - real nested clusters are often
mutually-exclusive variants (e.g. "Non Supported" vs "One Piece" of the
same model), not accidental double-zipping - then the inner archive file
itself is removed once its content is safely extracted.

**A set of volumes inside is one archive**: the volumes in one folder are
grouped by the rules a download's are (discovery/volume_sets.py), and a
set is extracted once, as a download's set is (dispatch.extract_unit),
into a folder named after the set, then every volume of it removed. Taken
for an archive of its own, `….part1.rar` extracts, unrar following it
into part 2 by itself, and part 2 is then extracted alone and refused -
"You need to start extraction from a previous volume" - which fails the
download. A set is grouped only when one of its files is an archive by
its extension, so a lone `name.001` in a pack is left as it always was; a
set missing a volume fails the download, naming what is missing, and so
does one that does not extract whole - its volumes are not removed for a
set only part opened.

**Only a set its files agree to**. Grouped on names alone,
`Dragon.part1.rar` and `Dragon.part2.rar`, each a whole archive of its
own, were one set: the first was opened, unrar never needed the second,
and both were removed, the second's files unread. Now files whose headers
or ends deny the set are archives of their own, each opened into its own
folder.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from omnichest3d import scratch_folders
from omnichest3d.constants import ARCHIVE_EXTS, EXTRACTION_TIMEOUT_SECONDS, MAX_NESTED_ARCHIVE_DEPTH
from omnichest3d.discovery import volume_sets
from omnichest3d.discovery.models import IntakeKind, IntakeUnit, MultipartGroup, SourceFile
from omnichest3d.execution.compaction import compact_destination
from omnichest3d.execution.dispatch import (
    ExecutionOp,
    UnitExecutionResult,
    _extract_by_ext,
    drop_symlinks,
    extract_unit,
    make_tree_writable,
)
from omnichest3d.macos_metadata import strip_macos_metadata

logger = logging.getLogger(__name__)


def _ext_of(path: Path) -> str:
    return path.suffix.lstrip(".").lower()


def _target_subfolder(archive_path: Path, stem: str | None = None) -> Path:
    """Same dir, named after the archive's own stem - disambiguated with
    the extension (then a counter) if a sibling archive already claims
    that stem, e.g. Foo.zip and Foo.rar sitting side by side. A set of
    volumes passes its own name as `stem`: `Foo`, not `Foo.part1`.
    """
    stem = stem if stem is not None else archive_path.stem
    stem_dir = archive_path.parent / stem
    if not stem_dir.exists():
        return stem_dir
    ext = _ext_of(archive_path)
    candidate = archive_path.parent / f"{stem} ({ext})"
    n = 2
    while candidate.exists():
        candidate = archive_path.parent / f"{stem} ({ext}) ({n})"
        n += 1
    return candidate


def _sets_in(folder: Path) -> tuple[list[MultipartGroup], set[str]]:
    """The sets of volumes among `folder`'s files, by the rules a
    download's are grouped on, and the names of every file in one. Only
    a set with an archive by its extension among its files counts (the
    module docstring)."""
    files = [
        SourceFile(name=p.name, path=p, size_bytes=p.stat().st_size, ext=_ext_of(p))
        for p in sorted(folder.iterdir())
        if p.is_file() and not p.is_symlink()
    ]
    groups, _consumed = volume_sets.group(files)
    sets = [g for g in groups.values() if any(part.ext in ARCHIVE_EXTS for part in g.parts)]
    return sets, {part.name for g in sets for part in g.parts}


def _set_stem(group: MultipartGroup) -> str:
    """The folder a set opens into: its own name, without the archive's
    extension a DASH_DASH_NNN base carries (`Foo.zip` from
    `Foo--001.zip`)."""
    base = group.base_name
    head, dot, ext = base.rpartition(".")
    return head if dot and ext.lower() in ARCHIVE_EXTS else base


def _open_set(group: MultipartGroup, timeout_seconds: float) -> tuple[Path, UnitExecutionResult]:
    """One set extracted whole, as a download's set is. Its scratch - a
    numbered split is joined into one file first - is a folder of its
    own beside the tree, removed after."""
    first = group.parts[0].path
    target_dir = _target_subfolder(first, _set_stem(group))
    target_dir.mkdir(parents=True, exist_ok=True)
    unit = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name=group.base_name,
        sources=group.parts,
        multipart=group,
        total_size_bytes=sum(part.size_bytes for part in group.parts),
    )
    scratch = Path(tempfile.mkdtemp(prefix=".omnichest-nested-", dir=first.parent))
    try:
        return target_dir, extract_unit(unit, target_dir, scratch, timeout_seconds)
    finally:
        # An archive can keep its folders read-only. Beside the tree, so
        # whatever tidies the tree after a restart takes it too.
        scratch_folders.remove_tree(scratch)


def extract_nested_archives(
    dest_dir: Path, timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS
) -> UnitExecutionResult:
    """Repeatedly scans dest_dir (any depth) for archive files and
    extracts each into its own subfolder, compacting that subfolder and
    removing the inner archive afterward, until none remain or
    MAX_NESTED_ARCHIVE_DEPTH rounds are exhausted (a defensive circuit
    breaker - real data never nests past 1 level).

    `timeout_seconds` is the containing unit's budget, applied per inner
    archive. Safe as a bound because an inner archive is by definition
    smaller than the container it came out of.
    """
    ops: list[ExecutionOp] = []

    for _round in range(MAX_NESTED_ARCHIVE_DEPTH):
        found = sorted(p for p in dest_dir.rglob("*") if p.is_file() and _ext_of(p) in ARCHIVE_EXTS)
        if not found:
            return UnitExecutionResult(success=True, operations=ops)

        # Each folder's sets first, then the archives in none.
        work: list[tuple[Path, MultipartGroup | None]] = []
        in_a_set: set[Path] = set()
        for folder in sorted({p.parent for p in found}):
            sets, _names = _sets_in(folder)
            for group in sets:
                work.append((group.parts[0].path, group))
                in_a_set.update(part.path for part in group.parts)
        work += [(p, None) for p in found if p not in in_a_set]

        for archive_path, group in work:
            if group is not None and not group.is_complete:
                missing = ", ".join(str(n) for n in group.missing_numbers)
                detail = (
                    f"a set of volumes inside the download, {group.base_name}, is missing volume(s) {missing}"
                )
                return UnitExecutionResult(success=False, operations=ops, error_detail=detail)
            if group is not None:
                target_dir, opened = _open_set(group, timeout_seconds)
                ops.extend(opened.operations)
                if not opened.success or opened.missing_files:
                    reason = opened.error_detail or f"{len(opened.missing_files)} file(s) of it could not be extracted"
                    detail = f"a set of volumes inside the download, {group.base_name}, did not open: {reason}"
                    return UnitExecutionResult(
                        success=False, operations=ops, error_detail=detail[:700], timed_out=opened.timed_out
                    )
            else:
                ext = _ext_of(archive_path)
                target_dir = _target_subfolder(archive_path)
                target_dir.mkdir(parents=True, exist_ok=True)

                result = _extract_by_ext(ext, archive_path, target_dir, timeout_seconds)
                detail = f"warning (exit {result.exit_code}): {result.stderr.strip()[:300]}" if result.warning else None
                ops.append(ExecutionOp("extract", archive_path, target_dir, detail=detail))
                if not result.success:
                    detail = f"nested {ext} extraction failed (exit {result.exit_code}): {result.stderr.strip()[:500]}"
                    return UnitExecutionResult(
                        success=False, operations=ops, error_detail=detail, timed_out=result.timed_out
                    )

            make_tree_writable(target_dir)
            # The same sweep the runner gives the outer tree, and for the
            # same reason - an inner archive's links land after the
            # runner's sweep has run, and the next round's scan below
            # would follow one to an "archive".
            links = drop_symlinks(target_dir)
            if links:
                logger.warning(
                    "%s: removed %d symbolic link(s) it carried in - a model pack has no use for one",
                    archive_path.name,
                    links,
                )
                ops.append(ExecutionOp("cleanup", target_dir, None, detail=f"{links} symbolic link(s) removed"))
            # An inner archive can be Finder-made too, and its own
            # __MACOSX would otherwise block this compaction the same way
            # it blocks the top-level one, then be picked up as an
            # archive by the next round's scan.
            strip_macos_metadata(target_dir)
            for step in compact_destination(target_dir):
                ops.append(ExecutionOp("compact", step.collapsed_dir, step.into))

            for volume in [part.path for part in group.parts] if group is not None else [archive_path]:
                volume.unlink()
                ops.append(ExecutionOp("cleanup", volume, None, detail="nested archive removed after extraction"))

    return UnitExecutionResult(
        success=False,
        operations=ops,
        error_detail=f"nested archive depth exceeded {MAX_NESTED_ARCHIVE_DEPTH} rounds",
    )
