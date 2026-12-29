"""Dispatches a PLANNED intake unit to real extraction/copy, by kind and
(for archives) by ArchiveConvention. Reports the operations it performed
so the caller (execution/runner.py) can journal each one — this module
itself never writes to the journal, keeping journaling centralized where
the run id lives.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import library_permissions
from omnichest3d.discovery.models import ArchiveConvention, IntakeKind, IntakeUnit, SourceFile
from omnichest3d.discovery.rar_volume_header import is_rar
from omnichest3d.constants import EXTRACTION_TIMEOUT_SECONDS, MODEL_EXTS
from omnichest3d.copying import copy_file, copy_tree
from omnichest3d.execution.archive_tools import (
    a_volume_is_missing,
    MISSING_ABSENT,
    MISSING_CHECKSUM,
    UNRAR_CHECKSUM_FAILED,
    ArchiveEntry,
    ExtractResult,
    MissingFile,
    checksum_failures,
    damaged_zip_members,
    extract_7z,
    extract_rar,
    extract_zip,
    list_7z_contents,
    list_archive_contents,
    list_rar_contents,
    list_rar_multivolume_contents,
    list_rar_volume_entries,
)
from omnichest3d.execution import volume_links
from omnichest3d.execution.concat import concatenate_parts


@dataclass(frozen=True)
class ExecutionOp:
    op: str  # mkdir | extract | copy | concat | cleanup
    source: Path | None
    destination: Path | None
    detail: str | None = None


@dataclass
class UnitExecutionResult:
    success: bool
    operations: list[ExecutionOp] = field(default_factory=list)
    error_detail: str = ""
    # Carried out of here rather than left for the caller to recover by
    # pattern-matching error_detail: the runner turns a failure into an
    # attention reason, and a timeout earns a different one from a
    # corrupt archive.
    timed_out: bool = False
    # A file that runs from one volume of a RAR set into the next did not
    # come out whole: the volumes are not of one set. The runner gives it
    # its own reason.
    volumes_apart: bool = False
    # Non-empty means this unit extracted PARTIALLY: success is True, the
    # pack is real, and these are the files the archive promised and did
    # not deliver. See _reconcile_partial below.
    missing_files: tuple[MissingFile, ...] = ()


def _extract_by_ext(
    ext: str, archive_path: Path, dest_dir: Path, timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS
) -> ExtractResult:
    if ext == "zip":
        return extract_zip(archive_path, dest_dir, timeout_seconds)
    if ext == "rar":
        return extract_rar(archive_path, dest_dir, timeout_seconds)
    if ext == "7z":
        return extract_7z(archive_path, dest_dir, timeout_seconds)
    raise ValueError(f"no extractor for extension {ext!r}")


def is_reassembled_rar_split(unit: IntakeUnit) -> bool:
    """Is this a `name.001`/`.002` set whose payload is a RAR?

    Public, and the ONE place the question is asked. Two things turn on
    it and they must not be able to disagree: this module reassembles
    such a set and gives it to `unrar` instead of `7z`, and
    planning/freespace.py has to price both the RAR expansion ratio and
    the scratch copy that reassembly makes. A run that reassembled a set
    the guard had not left room for would run stl_tmp out of space
    halfway through the extraction.
    """
    return (
        unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
        and unit.multipart is not None
        and unit.multipart.convention is ArchiveConvention.SEVEN_Z_NATIVE
        and bool(unit.multipart.parts)
        and is_rar(unit.multipart.parts[0].path)
    )


def _extract_reassembled_rar(
    unit: IntakeUnit,
    dest_dir: Path,
    scratch_root: Path,
    timeout_seconds: int,
    ops: list[ExecutionOp],
) -> UnitExecutionResult:
    """A `.001`/`.002` numbered split whose payload is a RAR.

    **This 7-Zip cannot extract RAR at all.** It carries the Rar and
    Rar5 format handlers, so it lists one perfectly well, but `7z i`
    shows no RAR codec among its decoders - so every compressed entry
    comes back "Unsupported Method" and the exit code is 2. Found the
    hard way on a real 2.3 GB pack: `Jan Snow 1-10.zip and render
    image.rar.001/.002`, an ordinary solid RAR4 (UNP_VER 29, method
    0x35), failed all 112 of its entries under 7z while `unrar t` on the
    same bytes reported All OK. Listing had worked throughout, which is
    why nothing upstream caught it - the pre-check asks whether the
    archive can be READ.

    unrar cannot open a `.001`, so the parts are reassembled first, the
    same way DASH_DASH_NNN's are. Once concatenated the result is an
    ordinary single .rar and is treated as one, partial accept included:
    a wrong reassembly cannot pass quietly here the way it can in a zip,
    because RAR carries a CRC per file and unrar checks every one.
    """
    assert unit.multipart is not None
    try:
        scratch_path = concatenate_parts(unit.multipart.parts, unit.multipart.base_name, scratch_root)
    except (OSError, ValueError) as e:
        return UnitExecutionResult(success=False, operations=ops, error_detail=f"concat failed: {e}")
    ops.append(
        ExecutionOp("concat", None, scratch_path, detail=f"{len(unit.multipart.parts)} parts reassembled")
    )
    try:
        result = extract_rar(scratch_path, dest_dir, timeout_seconds)
        ops.append(_extract_op(scratch_path, dest_dir, result))
        # Read while the file is still there - the listing is the
        # reassembled archive's own, so it cannot be taken afterwards.
        expected = None if result.success else list_rar_contents(scratch_path)
    finally:
        scratch_path.unlink(missing_ok=True)
    ops.append(ExecutionOp("cleanup", scratch_path, None, detail="scratch concat file removed"))
    if not result.success:
        partial = _reconcile_partial(ops, "rar", result, dest_dir, expected)
        return partial if partial is not None else _fail(ops, "rar", result)
    return UnitExecutionResult(success=True, operations=ops)


def _fail(ops: list[ExecutionOp], ext: str, result: ExtractResult) -> UnitExecutionResult:
    detail = f"{ext} extraction failed (exit {result.exit_code}): {result.stderr.strip()[:500]}"
    return UnitExecutionResult(success=False, operations=ops, error_detail=detail, timed_out=result.timed_out)


def _refuse_without_a_volume(ops: list[ExecutionOp], ext: str, result: ExtractResult) -> UnitExecutionResult:
    """The tool said a volume of the set is not there. That is not damage
    - the bytes were never here - so it is never read as a partial
    extraction, which would file what the volumes present hold and delete
    them. The sources stay, and the next run finds the set whole or still
    waiting."""
    return UnitExecutionResult(
        success=False,
        operations=ops,
        error_detail=(
            f"{ext} extraction failed (exit {result.exit_code}): {result.stderr.strip()[:500]}. "
            "A volume of this set is not here, so nothing is kept from it and the downloads stay in stl_dl"
        ),
        timed_out=result.timed_out,
    )


def _failed_across_a_boundary(parts: tuple[SourceFile, ...], dest_dir: Path) -> str:
    """The file that runs from one volume into the next and did not come
    out, or "". Asked after unrar said a checksum failed (exit 3): it
    deletes the file that failed, so that is one not on disk. A wrong
    password, a full disk and a missing volume have codes of their own."""
    for part in parts:
        for entry in list_rar_volume_entries(part.path) or []:
            if (entry.continued or entry.continues) and not (dest_dir / entry.name).is_file():
                return entry.name
    return ""


def _refuse_volumes_apart(ops: list[ExecutionOp], crossing: str) -> UnitExecutionResult:
    """A set that failed on the file crossing from one volume into the
    next. Two sets saved under one name fail just there, when nothing
    their volumes list tells them apart: the error says that the set is
    wrong, not that an archive is damaged. So it is never read as a
    partial extraction, which would file what came out and delete a
    volume of each set."""
    name = crossing.rsplit("/", 1)[-1]
    return UnitExecutionResult(
        success=False,
        operations=ops,
        error_detail=(
            f"{name} runs from one volume into the next and did not come out whole, so these volumes "
            "do not belong together. No pack was made, and every volume stays in the download folder"
        ),
        volumes_apart=True,
    )


def _reconcile_partial(
    ops: list[ExecutionOp],
    ext: str,
    result: ExtractResult,
    dest_dir: Path,
    expected: list[ArchiveEntry] | None,
    archive: Path | None = None,
) -> UnitExecutionResult | None:
    """A failed extraction, re-read as a PARTIAL one where the tools can
    name exactly what they could not produce. None means "cannot", and
    the caller then fails the unit exactly as it always did.

    **The whole rejected unit was the problem.** The real
    `Monster Madness Vol 7` holds 244 files / 6.1 GB, of which 2 files /
    34.4 MB are corrupt - 0.55% of the bytes - and both of those are
    `.lys` slicer projects whose intact `.stl` originals sit in the same
    archive. `unrar` extracted the other 242 files perfectly well; the
    runner deleted all of it. A large apple with a small blemish does not
    go in the bin.

    Intent is reconciled against reality from two directions, because the
    three tools behave differently and both behaviours are measured:

    - **absent**: in the listing, not on disk. `unrar` DELETES a member
      that fails its checksum, so this is the only way to see it.
    - **checksum**: reported damaged AND still on disk. `unzip` and
      `7z` leave the member behind at its full recorded length, full of
      garbage - a size check cannot tell it from a good file - so these
      are deleted here. Left alone they would become `models` rows and
      get thumbnails rendered from noise. For a zip the answer comes from
      re-reading the members rather than from the tool's output, because
      unzip's commonest damage message names no file at all.

    Three refusals keep this conservative, and each one falls back to
    today's behaviour rather than to a guess:

    - a **timeout** is never partial. Extraction was cut off at an
      arbitrary point, so "what is missing" would be "whatever came after
      the clock ran out", which is not a fact about the archive.
    - **no listing, no partial.** Without the expected set there is
      nothing to reconcile against.
    - **naming nothing means knowing nothing.** If neither direction
      produces a file, the tool failed for some reason we cannot
      describe, and a pack nobody can characterise is worse than no pack.

    Finally, at least one MODEL must survive: a pack of images and
    READMEs whose meshes all failed is not a pack.
    """
    if result.timed_out or expected is None:
        return None

    on_disk = {path.relative_to(dest_dir).as_posix() for path in dest_dir.rglob("*") if path.is_file()}

    sizes = {_as_extracted(entry.relative_path, ext, on_disk): entry.size_bytes for entry in expected}

    missing = [
        MissingFile(name, sizes[name], MISSING_ABSENT) for name in sorted(set(sizes) - on_disk)
    ]
    # The names do not line up with what came out, so this listing
    # describes something other than this extraction and reconciling
    # against it would be fiction. The fourth refusal, and the one that
    # catches a translation nobody has thought of yet.
    if sizes and on_disk and len(missing) == len(sizes):
        return None

    verified = (
        [_as_extracted(name, ext, on_disk) for name in damaged_zip_members(archive)]
        if ext == "zip" and archive is not None
        else ()
    )
    for relative in checksum_failures(result, ext, dest_dir, verified):
        (dest_dir / relative).unlink(missing_ok=True)
        ops.append(ExecutionOp("cleanup", None, dest_dir / relative, detail="failed its checksum"))
        missing.append(MissingFile(relative, sizes.get(relative, 0), MISSING_CHECKSUM))

    if not missing:
        return None

    survivors = on_disk - {entry.relative_path for entry in missing}
    if not any(name.rsplit(".", 1)[-1].lower() in MODEL_EXTS for name in survivors):
        return None

    return UnitExecutionResult(
        success=True,
        operations=ops,
        missing_files=tuple(sorted(missing, key=lambda entry: entry.relative_path)),
    )


def _as_extracted(name: str, ext: str, on_disk: set[str]) -> str:
    r"""One member's name as it will be ON DISK after extraction.

    A zip made on Windows can store `Pack\a.stl`, and `unzip` writes it
    as `Pack/a.stl` - it translates the separator when the zip says it
    came from DOS/Windows. `list_zip_contents` returns the literal name,
    because `extract_single_entry` needs the literal name to ask
    `zipfile` for that member, so the translation belongs here, where
    intent is compared with what really happened.

    Without it NOTHING matched: every listed file, the intact ones
    included, was recorded `absent`, and the member that failed its
    checksum was not found, so it was neither deleted nor reported - it
    became a `models` row full of noise, which is the exact outcome
    deletion exists to prevent.

    Only for zip, and only when the literal name is not already on disk:
    a Unix-flagged zip may legitimately contain a backslash IN a file
    name, and that file is on disk under the name it was listed with.
    """
    if ext == "zip" and "\\" in name and name not in on_disk:
        return name.replace("\\", "/")
    return name


def _extract_op(source: Path, destination: Path, result: ExtractResult) -> ExecutionOp:
    detail = f"warning (exit {result.exit_code}): {result.stderr.strip()[:300]}" if result.warning else None
    return ExecutionOp("extract", source, destination, detail=detail)


def make_tree_writable(root: Path) -> None:
    """Extracted content can carry restrictive Unix permissions baked
    into the archive: a "Color" folder extracted at 0o555 (read+execute
    only, no write for anyone, not even the account that made it) in a
    downloaded pack, which made compaction's later move of it raise a
    real PermissionError and fail the whole unit
    (execution/compaction.py's move falls back to copy+rmtree(src) for
    what looks like a same-filesystem move - a quirk of Unraid's user
    shares - and rmtree can't unlink files out of a write-less
    directory). This app has no reason to preserve arbitrary stored
    permission bits from an archive, so right after extraction, before
    compaction or categorization ever touch the content, the tree gets
    the library's own modes (library_permissions: folders 0o777, files
    0o666). That is what the content must end up with in stl_out anyway
    (architecture.md, "Library permissions").

    Symlinks are skipped. This pass used to `chmod` through them, and
    `unzip -o` writes an archive's links verbatim - so a crafted pack
    could point one at any file on the host. drop_symlinks, called right
    after this, then removes them.

    Best-effort: a chmod failure here is logged, not raised, since a
    real unresolvable permission problem will surface on its own at the
    point that actually needs it, with a clearer error than this
    defensive pass could give.
    """
    library_permissions.apply_tree(root)


def drop_symlinks(root: Path) -> int:
    """Unlinks every symbolic link under `root` - to a file or to a
    directory, pointing inside the tree or out of it, dangling or not -
    and returns how many there were.

    `unzip -o` writes an archive's links verbatim and `7z x` writes
    absolute ones, and whatever handles the tree next follows them: the
    cross-share copy into stl_out dereferenced a link into a regular file
    holding its target's bytes (the appdata database, in the review's
    repro), and a linked `_img_/<stem>.jpg` had the thumbnailer write its
    JPEG over the target. A model pack has no use for a link, so none
    survives intake - not only the escaping ones: a dangling in-pack link
    fails the copy, and an in-pack one would be materialised as a
    duplicate file anyway.

    Called after make_tree_writable, which gives every directory the
    write bit an unlink needs, and before anything else walks the tree.
    `os.walk` does not descend into a linked directory, so nothing
    outside `root` is ever listed, let alone touched. `root` itself is
    the unit's own freshly made folder, never a link.
    """
    removed = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        linked_dirs = set()
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            if path.is_symlink():
                path.unlink()
                removed += 1
                linked_dirs.add(name)
        # A link to a directory is listed among the directories. Once it
        # is gone there is nothing to descend into.
        dirnames[:] = [name for name in dirnames if name not in linked_dirs]
    return removed


def extract_unit(
    unit: IntakeUnit,
    dest_dir: Path,
    scratch_root: Path,
    timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS,
) -> UnitExecutionResult:
    """`timeout_seconds` is the whole unit's budget, applied to each
    archive-tool call it makes. The runner sizes it from the unit's
    expected output; the default keeps the flat behaviour for callers
    that do not care.
    """
    ops: list[ExecutionOp] = []

    if unit.kind is IntakeKind.SINGLE_ARCHIVE:
        src = unit.sources[0]
        result = _extract_by_ext(src.ext, src.path, dest_dir, timeout_seconds)
        ops.append(_extract_op(src.path, dest_dir, result))
        if not result.success:
            partial = _reconcile_partial(
                ops, src.ext, result, dest_dir, list_archive_contents(src.path, src.ext), src.path
            )
            return partial if partial is not None else _fail(ops, src.ext, result)
        return UnitExecutionResult(success=True, operations=ops)

    if unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP:
        assert unit.multipart is not None
        conv = unit.multipart.convention

        if conv in (ArchiveConvention.PART_N_RAR, ArchiveConvention.CLASSIC_RNN):
            first = unit.multipart.parts[0].path
            # Through links when the volumes' own names do not lead unrar
            # from one to the next. The op records the real first volume
            # either way.
            with volume_links.for_unrar(unit, first) as opened:
                result = extract_rar(opened, dest_dir, timeout_seconds)
            ops.append(_extract_op(first, dest_dir, result))
            if not result.success and a_volume_is_missing(result):
                return _refuse_without_a_volume(ops, "rar", result)
            if result.exit_code == UNRAR_CHECKSUM_FAILED:
                crossing = _failed_across_a_boundary(unit.multipart.parts, dest_dir)
                if crossing:
                    return _refuse_volumes_apart(ops, crossing)
            if not result.success and unit.multipart.needs_volume_links:
                # NO PARTIAL ACCEPT for a set the tool joined itself, for
                # DASH_DASH_NNN's reason below: its volumes were put together
                # on their headers' word, so a file that fails in it more
                # likely says the join was wrong than that a member of a
                # sound archive was damaged - and a partial accept deletes
                # the sources. The headers were checked, boundary by
                # boundary (discovery/rar_volume_chain.py); this is the
                # backstop behind them.
                return UnitExecutionResult(
                    success=False,
                    operations=ops,
                    error_detail=(
                        f"rar extraction failed (exit {result.exit_code}): {result.stderr.strip()[:500]}. "
                        "These volumes were joined by their own headers, so nothing is kept from a set "
                        "that does not extract whole, and the downloads stay in stl_dl"
                    ),
                    timed_out=result.timed_out,
                )
            if not result.success:
                # The UNION of every volume's listing, not part 1's: a rar
                # volume lists only the files whose header lives in it
                # (list_rar_multivolume_contents documents the real
                # measurement). Against the real Vol 7 the union is 244
                # entries where part 1 alone reports 172, and using part 1
                # would have reported 72 phantom "missing" files.
                expected = list_rar_multivolume_contents([part.path for part in unit.multipart.parts])
                partial = _reconcile_partial(ops, "rar", result, dest_dir, expected)
                return partial if partial is not None else _fail(ops, "rar", result)
            return UnitExecutionResult(success=True, operations=ops)

        if conv is ArchiveConvention.SEVEN_Z_NATIVE:
            first = unit.multipart.parts[0].path
            # `name.001`/`.002` is a NUMBERING, not a format. 7-Zip's own
            # multi-volume sets and a raw byte split of somebody else's
            # archive are the same shape on disk, and only the payload
            # tells them apart - so the first part's signature decides
            # which binary gets the set, not the filename.
            if is_reassembled_rar_split(unit):
                return _extract_reassembled_rar(unit, dest_dir, scratch_root, timeout_seconds, ops)
            result = extract_7z(first, dest_dir, timeout_seconds)
            ops.append(_extract_op(first, dest_dir, result))
            if not result.success and a_volume_is_missing(result):
                return _refuse_without_a_volume(ops, "7z", result)
            if not result.success:
                # Volume 1 alone is enough here, unlike rar - a 7z split
                # archive's central directory is fully readable from it
                # (confirmed by test_estimate_exact_for_real_multipart_seven_z).
                partial = _reconcile_partial(ops, "7z", result, dest_dir, list_7z_contents(first))
                return partial if partial is not None else _fail(ops, "7z", result)
            return UnitExecutionResult(success=True, operations=ops)

        if conv is ArchiveConvention.SPLIT_ZIP:
            # 7-Zip, not unzip: a PKZIP spanned set is exactly what unzip
            # cannot follow, and 7-Zip locates the sibling volumes itself
            # from whichever one it is opened at. parts[0] is the `.zip`
            # when the set is whole (sentinel 0, the volume carrying the
            # central directory) and the `.z01` when it is not - both
            # measured to work, on a real 4 GB set off the library share
            # and on a synthetic one built with `zip -s`.
            first = unit.multipart.parts[0].path
            result = extract_7z(first, dest_dir, timeout_seconds)
            ops.append(_extract_op(first, dest_dir, result))
            if (
                not result.success
                and a_volume_is_missing(result)
                and not unit.multipart.only_the_final_volume_is_missing
            ):
                # 7-Zip says `Missing volume` for the headless set too, and
                # that one is the deliberate partial; for any other volume
                # the words mean what they say.
                return _refuse_without_a_volume(ops, "7z", result)
            if not result.success:
                # The expected list comes from 7-Zip too, which enumerates
                # the whole set even with the final volume missing (201
                # entries from the real headless set). Reconciled as "7z"
                # rather than "zip" for the same reason it is extracted
                # with 7z: the error lines being parsed are 7-Zip's, and
                # the zip-specific re-read path uses Python's zipfile,
                # which cannot open a spanned archive at all.
                expected = list_7z_contents(first, tolerate_missing_volume=True)
                partial = _reconcile_partial(ops, "7z", result, dest_dir, expected)
                return partial if partial is not None else _fail(ops, "7z", result)
            return UnitExecutionResult(success=True, operations=ops)

        if conv is ArchiveConvention.DASH_DASH_NNN:
            try:
                scratch_path = concatenate_parts(unit.multipart.parts, unit.multipart.base_name, scratch_root)
            except (OSError, ValueError) as e:
                return UnitExecutionResult(success=False, operations=ops, error_detail=f"concat failed: {e}")
            ops.append(
                ExecutionOp("concat", None, scratch_path, detail=f"{len(unit.multipart.parts)} parts reassembled")
            )
            ext = scratch_path.suffix.lstrip(".").lower()
            try:
                result = _extract_by_ext(ext, scratch_path, dest_dir, timeout_seconds)
            finally:
                scratch_path.unlink(missing_ok=True)
            ops.append(_extract_op(scratch_path, dest_dir, result))
            ops.append(ExecutionOp("cleanup", scratch_path, None, detail="scratch concat file removed"))
            if not result.success or result.warning:
                # NO PARTIAL ACCEPT HERE, deliberately - the branches
                # above offer one and this one must not. A warning on a
                # concatenation means the REASSEMBLY was wrong, not that
                # a member of a sound archive was damaged, so "extract
                # what you can" would be extracting from a file we built
                # incorrectly ourselves.
                #
                # DASH_DASH_NNN specifically requires a clean exit 0, not
                # just "success" (exit 0 or 1) - unlike a real archive's
                # own warnings (e.g. backslash path separators, both
                # confirmed harmless against real downloads), ANY warning
                # on a raw byte-concat we just built ourselves is suspect.
                # Real bug found: discovery/volume_sets.py's check before
                # grouping already catches the known case (two
                # independently-valid archives coincidentally named
                # "name--NNN.ext"), and this is the backstop behind it - a
                # warning here (e.g. "extra bytes ... attempting to
                # process anyway") means the tool silently discarded real
                # content rather than genuinely reassembling one archive,
                # and treating that as success would repeat the exact
                # data-loss this was found investigating. Only a zip's
                # backstop: two whole RARs or 7z archives joined so
                # extract as the first alone, exit 0 and no warning.
                detail = (
                    f"reassembled {ext} extraction was not clean (exit {result.exit_code}): "
                    f"{result.stderr.strip()[:500]}. A genuine raw byte-split must extract "
                    "without warnings; this group needs manual review, not a silent accept"
                )
                return UnitExecutionResult(
                    success=False, operations=ops, error_detail=detail, timed_out=result.timed_out
                )
            return UnitExecutionResult(success=True, operations=ops)

        raise RuntimeError(f"unhandled ArchiveConvention {conv!r} for unit {unit.display_name!r}")

    if unit.kind in (IntakeKind.LOOSE_FILE_GROUP, IntakeKind.LOOSE_DIRECTORY):
        # LOOSE_DIRECTORY's single source is itself a directory, so this
        # copies it as dest_dir/<name>/... — a redundant single-child
        # wrapper identical to what an archive with a self-named wrapper
        # folder would produce. Left as-is deliberately: compact_destination
        # (called by the runner right after this) collapses it the same
        # way it collapses any other redundant wrapper, so there's no need
        # for a special case here.
        for src in unit.sources:
            dst = dest_dir / src.name
            if src.is_dir:
                copy_tree(src.path, dst)
            else:
                copy_file(src.path, dst)
            ops.append(ExecutionOp("copy", src.path, dst))
        return UnitExecutionResult(success=True, operations=ops)

    if unit.kind is IntakeKind.DUPLICATE_PAIR:
        # Only reached when dry-run's verify_duplicate_pair confirmed the
        # archive's content is a subset of (or identical to) the folder's -
        # the folder is the pack's real content. The archive source
        # (unit.sources[1:]) is deliberately NOT copied - it's left
        # untouched in stl_dl, same as any other source archive (eligible
        # for the existing optional accept-time source deletion).
        dir_source = unit.sources[0]
        dst = dest_dir / dir_source.name
        copy_tree(dir_source.path, dst)
        ops.append(ExecutionOp("copy", dir_source.path, dst))
        return UnitExecutionResult(success=True, operations=ops)

    raise RuntimeError(
        f"extract_unit called for unreachable kind {unit.kind!r} (unit {unit.display_name!r}). "
        "ORPHAN units must never reach execution, they are always NEEDS_ATTENTION "
        "at dry-run time"
    )
