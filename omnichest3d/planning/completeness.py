"""Has this download finished arriving?

The pipeline reads whatever is sitting in stl_dl at the moment it scans, and
until this module existed it never asked whether the writing had stopped. A
run then extracted a half-downloaded archive, recorded the files that had
arrived as a pack, and deleted the source the download manager was still
writing to.

**Completeness is a fact about the file's contents, never about the clock**.
The obvious design - treat a file as finished once it has been quiet for N
seconds - was proposed and rejected against how downloads actually arrive
here: Telegram, on a free account, queues large archives last-in-first-out,
so it starts one file, puts it on hold the moment another is queued, and
works down a queue that has run to 200+ files. A 2 GB archive can sit
unchanged, and incomplete, for 30+ minutes. Any window short enough to be
useful would call every one of those finished.

So every check below reads the file's own end marker, and the clock is
used for one thing only: deciding which of two messages the operator
gets (see planning/dryrun.py's growth probe). Both keep the source.

What each format offers, and what that costs:

- **zip and 7z keep their directory at the END of the file**, so a
  truncated one cannot be listed at all. The existing list functions
  already return None for it; this module just asks them.
- **rar reads forward from the start**, so a truncated one lists the
  headers that arrived and warns on stderr. That warning became a hard
  failure in execution/archive_tools.py's _refuse_if_truncated, which
  is what makes asking here meaningful. RAR5's end-of-archive header is
  mandatory, so this is exact there; RAR4 leaves it optional, and the
  growth probe is what covers that residue.
- **A binary STL declares its own length**: 80 header bytes, a 4-byte
  triangle count, then exactly 50 bytes per triangle. Nothing else in
  this project can state a file's expected size from its first 84
  bytes, and a partial download essentially never lands on it. It is
  asked first, because a binary STL's header may begin with "solid".
- **An ASCII STL ends with `endsolid`**, and **.3mf is a zip**.
- **A volume set says where it ends**. A `.partN.rar` set whose LAST volume
  has not arrived lists and extracts from its first volume without a word of
  complaint until `unrar x` cannot find the volume - and the run read that
  as damage, filed what was there as a partial pack and deleted the volumes
  present. Every RAR5 volume's end header says whether another follows
  (discovery/rar_volume_header .probe_rar_end), and a RAR5 volume without
  one was cut before its end; a spanned zip's `.zip` records in its own
  end-of-central-directory how many `.zNN` volumes precede it and, in the
  central directory, where every member's data lies across them - so a
  `.zNN` that is absent or cut short is read off the `.zip` alone.

**Accepted gap**: the authoring and slicer formats - `.blend`, `.fbx`,
`.ztl`, `.lys`, `.chitubox`, `.obj`, `.step` - carry no end marker this tool
can read, so a stalled half-downloaded one still looks finished. Closing it
would need the clock as a safety, which is the thing being rejected above.
It is rare in practice: loose-file groups are 4 of 262 real packs and STL
dominates them.
"""

from __future__ import annotations

import logging
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

from omnichest3d.constants import MODEL_EXTS
from omnichest3d.discovery.models import ArchiveConvention, IntakeKind, IntakeUnit, MultipartGroup, SourceFile
from omnichest3d.discovery.rar_volume_header import RarEnd, probe_rar_end
from omnichest3d.discovery.zip_end import read_zip_end
from omnichest3d.execution.archive_tools import (
    list_7z_contents,
    list_archive_contents,
    list_rar_contents,
    needs_password,
    tool_for_ext,
    tool_is_installed,
)

logger = logging.getLogger(__name__)

#: Suffixes a downloader writes while it is still working, so the file
#: says what it is without anything having to be opened. Kept as a
#: separate signal from the content checks below because these files are
#: not archives at all - they are classified ORPHAN, and the row then
#: says the download is still arriving rather than that the tool can't
#: use it. A run leaves an orphan where it is.
IN_PROGRESS_SUFFIXES = (".part", ".crdownload", ".!qb", ".tmp", ".partial", ".download")



@dataclass(frozen=True)
class Completeness:
    """Whether a unit's sources have finished arriving.

    `detail` names the file and what was wrong with it, and is shown to
    the operator - a report that says only "incomplete" for a batch of
    twelve leaves them opening archives by hand.
    """

    complete: bool
    detail: str = ""
    # The archive was never read, because the program that reads it is
    # not installed. A different thing to tell the operator, and a
    # different thing to do about it.
    tool_missing: bool = False
    # The archive was never read because it is encrypted. Also not a
    # fact about how much of it arrived, and also not something the
    # operator can fix by waiting.
    password_protected: bool = False

    @property
    def incomplete(self) -> bool:
        return not self.complete


_COMPLETE = Completeness(complete=True)


def _incomplete(path: Path, what: str) -> Completeness:
    return Completeness(complete=False, detail=f"“{path.name}” {what}.")


def _uninstalled(path: Path, ext: str) -> Completeness | None:
    """The answer for "the program that reads this is not installed", or
    None when it is installed and the archive itself is the problem.

    Without this, a missing `unrar` made every RAR in stl_dl a download
    that "stops early" - safe, since nothing is deleted, but it sends
    the operator after the wrong problem, and an image without Debian's
    non-free `unrar` is the likeliest first mistake.
    """
    tool = tool_for_ext(ext)
    if tool is None or tool_is_installed(tool):
        return None
    return Completeness(
        complete=False,
        detail=f"“{path.name}” needs the program {tool}, which is not installed.",
        tool_missing=True,
    )


def _encrypted(path: Path, ext: str) -> Completeness | None:
    """The answer for "this archive wants a password", or None when it
    does not want one and is simply unreadable.

    Asked only after a listing has already failed, for the same reason
    _uninstalled is asked there: the generic message is "ends too
    early", which for an encrypted archive sends the operator looking
    for a volume that was never missing.
    """
    if not needs_password(path, ext):
        return None
    return Completeness(
        complete=False,
        detail=f"“{path.name}” asks for a password.",
        password_protected=True,
    )


def _stl_is_whole(path: Path, size: int) -> bool:
    """Whole exactly when the STL reader reads it whole
    (stl_thumbnail.reads_whole): two readers of the same bytes disagreed,
    and this one's answer kept a download out of the library for good.
    The binary length rule is still asked before the text one -
    SolidWorks and other exporters write a binary STL whose 80-byte
    header is `solid <part name>` - and a binary STL may now hold more
    whole records than it counts, or a writer's newline after them.
    Imported here, not above: the reader brings the renderer, which
    nothing else in the planning needs."""
    from omnichest3d.rendering.stl_thumbnail import reads_whole

    return reads_whole(path)


def _model_file_is_whole(path: Path, ext: str, size: int) -> Completeness:
    """One loose model file, checked where its format allows it.

    Anything not covered returns complete - see the accepted gap in the
    module docstring. Silence here is deliberate: a format with no end
    marker is not evidence of a problem.
    """
    try:
        if ext == "stl":
            return _COMPLETE if _stl_is_whole(path, size) else _incomplete(path, "ends too early")
        if ext == "3mf":
            with zipfile.ZipFile(path):
                return _COMPLETE
    except (OSError, zipfile.BadZipFile, struct.error, ValueError):
        return _incomplete(path, "cannot be read")
    return _COMPLETE


def _archive_is_listable(path: Path, ext: str) -> Completeness:
    entries = list_archive_contents(path, ext)
    if entries is None:
        return (
            _uninstalled(path, ext)
            or _encrypted(path, ext)
            or _incomplete(path, "ends too early")
        )
    return _COMPLETE


# A central directory entry. A spanned set (`.z01` ... `.zNN`, `.zip`)
# numbers its volumes from 0: `.z01` is disk 0 and the `.zip` is disk N,
# which is what the end-of-central-directory record's "number of this
# disk" says (discovery/zip_end.py).
_CENTRAL_ENTRY_SIGNATURE = b"PK\x01\x02"
_ZIP64_EXTRA_ID = 0x0001
# A local file header is 30 fixed bytes, then the name, then an extra
# area whose length is written only in that local header - on another
# volume - so the directory gives a LOWER bound on what a member
# occupies: header, name and compressed data. A data descriptor after the
# data is likewise unknowable from here. Both only make a real set
# longer than this bound, never shorter.
_LOCAL_HEADER_BYTES = 30


@dataclass(frozen=True)
class _SpannedZipLayout:
    """Where the `.zip` volume says the rest of its set lies."""

    this_disk: int  # how many `.zNN` volumes precede the `.zip`
    # (disk, offset of the local header on it, least bytes the member
    # occupies from there), sorted by position.
    members: tuple[tuple[int, int, int], ...]
    directory: tuple[int, int]  # (disk, offset) where the central directory starts

    def volume_cut_short(self, sizes: dict[int, int]) -> tuple[int, int] | None:
        """The range of disks one of which is shorter than the directory
        says it must be, or None when every member fits. `sizes` is each
        disk's length on disk, every disk 0..this_disk present.

        A member's local header starting at or past its volume's end
        names that volume. Otherwise, between one member's header and the
        next's - or the central directory's - the bytes across the
        volumes must at least hold the member; when they do not, the
        shortfall is in the volume the member starts on or one wholly
        between, never in the one the next member starts on, whose
        contribution is the directory's own number.
        """
        points = list(self.members) + [(self.directory[0], self.directory[1], 0)]
        for (disk, offset, least), (next_disk, next_offset, _) in zip(points, points[1:], strict=False):
            if offset >= sizes[disk]:
                return (disk, disk)
            if next_disk == disk:
                continue
            span = (sizes[disk] - offset) + sum(sizes[d] for d in range(disk + 1, next_disk)) + next_offset
            if span < least:
                return (disk, next_disk - 1)
        return None


def _read_spanned_zip_layout(head: Path) -> _SpannedZipLayout | None:
    """Read the `.zip` volume's own records: the end-of-central-directory
    (discovery/zip_end.py), then the central directory it points at.
    None means no answer - unreadable, no record, a directory that starts
    on another volume, a shape this does not parse - and the caller then
    keeps the listing's word.
    """
    end = read_zip_end(head)
    if end is None or end.directory_disk != end.this_disk:
        return None
    try:
        with head.open("rb") as handle:
            handle.seek(end.directory_offset)
            directory = handle.read(end.directory_size)
    except OSError:
        return None
    if len(directory) != end.directory_size:
        return None

    members: list[tuple[int, int, int]] = []
    at = 0
    try:
        for _ in range(end.entries):
            if directory[at : at + 4] != _CENTRAL_ENTRY_SIGNATURE:
                return None
            # Layout after the 4-byte signature: version made by (2),
            # version needed (2), flags (2), method (2), time (2), date
            # (2), crc (4); then at +20 compressed size (4), uncompressed
            # size (4), name length (2), extra length (2), comment length
            # (2), disk number start (2), internal attributes (2),
            # external attributes (4), local header offset (4) at +42.
            compressed, uncompressed, name_len, extra_len, comment_len, disk, offset = struct.unpack_from(
                "<IIHHHH6xI", directory, at + 20
            )
            extra = directory[at + 46 + name_len : at + 46 + name_len + extra_len]
            if 0xFFFFFFFF in (compressed, uncompressed, offset) or disk == 0xFFFF:
                wide = _zip64_fields(extra, uncompressed, compressed, offset, disk)
                if wide is None:
                    return None
                compressed, offset, disk = wide
            members.append((disk, offset, _LOCAL_HEADER_BYTES + name_len + compressed))
            at += 46 + name_len + extra_len + comment_len
    except struct.error:
        return None
    return _SpannedZipLayout(
        this_disk=end.this_disk,
        members=tuple(sorted(members)),
        directory=(end.directory_disk, end.directory_offset),
    )


def _zip64_fields(
    extra: bytes, uncompressed: int, compressed: int, offset: int, disk: int
) -> tuple[int, int, int] | None:
    """The zip64 extra field carries, in this order and each only when
    the 32-bit field it replaces is all ones: uncompressed size (8),
    compressed size (8), local header offset (8), disk number start (4).
    None when the field is absent or shorter than the overflows need."""
    at = 0
    while at + 4 <= len(extra):
        field_id, length = struct.unpack_from("<HH", extra, at)
        body = extra[at + 4 : at + 4 + length]
        if field_id != _ZIP64_EXTRA_ID:
            at += 4 + length
            continue
        cursor = 0
        try:
            if uncompressed == 0xFFFFFFFF:
                cursor += 8
            if compressed == 0xFFFFFFFF:
                compressed = struct.unpack_from("<Q", body, cursor)[0]
                cursor += 8
            if offset == 0xFFFFFFFF:
                offset = struct.unpack_from("<Q", body, cursor)[0]
                cursor += 8
            if disk == 0xFFFF:
                disk = struct.unpack_from("<I", body, cursor)[0]
        except struct.error:
            return None
        return compressed, offset, disk
    return None


def _spanned_zip_is_whole(group: MultipartGroup) -> Completeness:
    """Whether every `.zNN` volume the `.zip` says it has is here and as
    long as the directory says.

    The headless case - no `.zip` at all - never gets here: it is the one
    incompleteness planned on purpose, and `_multipart_is_listable`
    returns before asking.
    """
    by_number = dict(zip(group.part_numbers, group.parts, strict=True))
    head = by_number.get(0)
    if head is None:
        return _COMPLETE
    layout = _read_spanned_zip_layout(head.path)
    if layout is None:
        return _COMPLETE
    stem = head.name[: -len(".zip")] if head.name.lower().endswith(".zip") else head.name
    for number in range(1, layout.this_disk + 1):
        if number not in by_number:
            return _incomplete(
                head.path, f"needs “{stem}.z{number:02d}”, which has not arrived"
            )
    sizes = {disk: by_number[disk + 1].size_bytes for disk in range(layout.this_disk)}
    sizes[layout.this_disk] = head.size_bytes
    short = layout.volume_cut_short(sizes)
    if short is not None:
        first, last = short
        names = (
            f"“{stem}.z{first + 1:02d}”"
            if first == last
            else f"“{stem}.z{first + 1:02d}” to “{stem}.z{last + 1:02d}”"
        )
        short_one = "and one of these" if first < last else "which"
        return _incomplete(head.path, f"needs {names}, {short_one} ends too early")
    return _COMPLETE


def _rar_volume_cut_short(parts: tuple[SourceFile, ...], last_end: RarEnd | None) -> Path | None:
    """The first volume of a RAR5 set that ends without its end header.

    Telegram's queue finishes the last-queued file first, so "part4
    whole, part2 half-written" is a real shape of a set still arriving,
    and the first volume lists it without a word: unrar steps over the
    data a cut volume is missing. Every RAR5 volume ends with an end
    header - mandatory there - so once one volume of the set answers as
    RAR5, a volume that gives no answer was cut before its end. A RAR4
    set, whose end block is optional, keeps the listing's word, and so
    does a set none of whose volumes answers (encrypted headers). One
    64 KB read per volume.
    """
    ends = [(part.path, probe_rar_end(part.path)) for part in parts[:-1]]
    ends.append((parts[-1].path, last_end))
    if not any(end is not None and end.generation == 5 for _, end in ends):
        return None
    return next((path for path, end in ends if end is None), None)


def _multipart_is_listable(unit: IntakeUnit) -> Completeness:
    """The same call execution/dispatch.py's extract_unit would make.

    Asking the volume the extractor is pointed at, rather than every
    volume, is what keeps this cheap - and it is the volume whose
    listing the partial-extraction path would have trusted.
    """
    assert unit.multipart is not None
    if not unit.multipart.parts:
        # Nothing to ask. Reachable only for a malformed group, and a
        # crash here would take down the whole pre-check rather than one
        # unit - found by a test whose own fixture built one.
        return _COMPLETE
    conv = unit.multipart.convention
    first = unit.multipart.parts[0].path

    if conv in (ArchiveConvention.PART_N_RAR, ArchiveConvention.CLASSIC_RNN):
        if list_rar_contents(first) is None:
            return (
                _uninstalled(first, "rar")
                or _encrypted(first, "rar")
                or _incomplete(first, "belongs to a set with a volume that ends too early")
            )
        # The first volume lists whether or not the last one is here:
        # unrar reads forward and complains only when it gets there. The
        # last volume PRESENT says in its own end header whether another
        # follows it.
        last = unit.multipart.parts[-1].path
        end = probe_rar_end(last)
        if end is not None and not end.is_last_volume:
            return _incomplete(last, "is not the last volume of its set, and the next volume has not arrived")
        cut = _rar_volume_cut_short(unit.multipart.parts, end)
        if cut is not None:
            return _incomplete(first, f"belongs to a set with “{cut.name}”, which ends too early")
        return _COMPLETE
    if conv is ArchiveConvention.SEVEN_Z_NATIVE:
        if list_7z_contents(first) is not None:
            return _COMPLETE
        return (
            _uninstalled(first, "7z")
            or _encrypted(first, "7z")
            or _incomplete(first, "belongs to a set with a volume that ends too early")
        )
    if unit.multipart.only_the_final_volume_is_missing:
        # A spanned zip that lost its final `.zip` volume is a KNOWN,
        # deliberate partial - planning/dryrun.py plans it on purpose and
        # the run lands it as a partial extraction (architecture.md,
        # "Partial extraction"). Asking whether it
        # has a readable end would re-park the one incompleteness the
        # tool decided to process anyway, so it is not asked.
        return _COMPLETE

    if conv is ArchiveConvention.SPLIT_ZIP:
        # tolerate_missing_volume for the same reason the extractor
        # passes it: a spanned set whose final `.zip` is gone is a
        # DELIBERATE partial, already planned as one, and must not be
        # re-reported here as an unfinished download.
        if list_7z_contents(first, tolerate_missing_volume=True) is None:
            return _incomplete(first, "belongs to a set with a volume that ends too early")
        # 7-Zip lists the set from the `.zip` alone, which is also why it
        # listed a set whose last `.zNN` was absent or half-written: the
        # names cannot show a missing LAST data volume, and the directory
        # names every file whether its bytes are here or not. The `.zip`
        # itself says how many volumes precede it and where every member
        # lies across them.
        return _spanned_zip_is_whole(unit.multipart)
    # DASH_DASH_NNN is deliberately not checked. Its first part IS a
    # truncated fragment by definition - that is exactly what
    # discovery/volume_sets.py relies on to tell a real byte-split from
    # two coincidentally-named archives - so
    # "cannot be listed" is its normal state and says nothing. A member
    # still arriving makes the concatenation fail its clean-exit-0
    # requirement, so such a unit already fails safely with its sources
    # intact.
    return _COMPLETE


def _named_as_in_progress(unit: IntakeUnit) -> Completeness:
    for source in unit.sources:
        if source.name.lower().endswith(IN_PROGRESS_SUFFIXES):
            return _incomplete(source.path, "is a file that a browser or a download program has not finished")
    return _COMPLETE


def check_unit_is_complete(unit: IntakeUnit) -> Completeness:
    """Whether every source this unit would consume has finished arriving.

    Called from planning/dryrun.py BEFORE the destination is resolved,
    so a flagged unit costs neither the full-archive hash that
    already-in-library matching does nor the real extraction that exact
    sizing does. That ordering is what keeps a 200-file download queue
    cheap to pre-check.

    What is NOT checked, by decision: a LOOSE_DIRECTORY, the folder half of a DUPLICATE_PAIR, a
    unit's cover image or video, and an ORPHAN arriving under its final name. A run deletes the
    first three's sources just as it deletes an archive, so they are not exempt because they are
    safe - they rest on the operator's word instead; an orphan it leaves in stl_dl. The WebUI's Run
    cannot be pressed without ticking "every download into stl_dl has finished"
    (routes_admin_jobs.confirm_run), and content checks for folders, covers and orphans are more
    machinery than the risk is worth. The checks here stay because they cost nothing and still
    catch the archive whose confirmation turned out to be wrong.
    """
    named = _named_as_in_progress(unit)
    if named.incomplete:
        return named

    if unit.kind is IntakeKind.SINGLE_ARCHIVE:
        source = unit.sources[0]
        return _archive_is_listable(source.path, source.ext)

    if unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP and unit.multipart is not None:
        return _multipart_is_listable(unit)

    if unit.kind is IntakeKind.DUPLICATE_PAIR:
        # The folder half is already on disk; only the archive beside it
        # can still be arriving.
        for source in unit.sources:
            if source.is_dir or source.ext not in ("zip", "rar", "7z"):
                continue
            verdict = _archive_is_listable(source.path, source.ext)
            if verdict.incomplete:
                return verdict
        return _COMPLETE

    if unit.kind is IntakeKind.LOOSE_FILE_GROUP:
        for source in unit.sources:
            if source.ext not in MODEL_EXTS:
                continue
            verdict = _model_file_is_whole(source.path, source.ext, source.size_bytes)
            if verdict.incomplete:
                return verdict
        return _COMPLETE

    return _COMPLETE
