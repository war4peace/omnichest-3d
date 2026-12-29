"""Which files are one set of volumes: proposed by their names, and kept
only when the files themselves do not say otherwise.

discovery/multipart.py groups files on their names alone, and a name is
a claim, not a fact. `Dragon.part1.rar` and `Dragon.part2.rar`, each a
whole archive of its own, were one set to it: the first was extracted,
unrar exited 0 without ever needing the second, and both were deleted,
the second's files with them. Nothing was said. The same went for a
whole `--001.rar` with a `--002.rar`, a `--001.7z` with a `--002.7z`, a
`.7z.001` with a `.7z.002`, a whole `x.rar` beside the author's own
`x.r00`, and a whole `x.zip` beside an `x.z01`.

So every set the names propose is put to its own files, here, and every
caller that groups volumes asks this one module: the download folder's
scanner (discovery/scanner.py), the extraction of archives inside a
download (execution/nested_archives.py, which Process archives goes
through as well), and the Archives step's look
(execution/archives_in_packs.one_of_a_set). The set stands unless one of
its files denies it:

- **RAR** (`.partN.rar`; `x.rar` with `x.r00`, `x.r01`). Every file's
  main header says it is a volume; a `.partN.rar`'s RAR5 volume number
  is the N its name gives; every file before the last says, in its end
  header, that another volume follows it; and each volume runs on into
  the next, as each lists itself (rar_volume_chain.broken_boundary). The
  last tells two sets of one name apart, which the rest cannot: a
  download manager saves the second file of a name as `Mix.part1
  (1).rar`, file by file, so two posts arriving together can leave
  `Mix.part1.rar` from one and `Mix.part2.rar` from the other, each
  numbered as its name says.
- **A spanned zip** (`x.z01` ... `x.zip`). The `.zip`'s
  end-of-central-directory record is on a disk above 0, and no `.zNN`
  is numbered past it.
- **Numbered pieces** (`x--001.zip`; `x.7z.001`). The first piece is not
  a whole archive by itself. A lone `.001` is not asked: 7-Zip writes
  one alone for an archive smaller than a volume, and only as a set of
  one is it read at all.

A file that gives no answer - cut short, still arriving, its headers
encrypted, not the format at all - says nothing against its set. No
answer is never "no" (discovery/rar_volume_header.py), so such a set
stands as it did, and the pre-check reads its files again for whether
they have finished arriving (planning/completeness.py).

A set its files deny is no set: each file is then what it would be
without the others, an archive of its own or a loose file. Why is kept
on each of its files (`SourceFile.apart`), for the pre-check to say of a
volume left alone by it.
"""

from __future__ import annotations

import dataclasses
import logging
import struct
import zlib
from pathlib import Path

from omnichest3d import file_head
from omnichest3d.discovery.models import ArchiveConvention, MultipartGroup, SourceFile
from omnichest3d.discovery.multipart import group_and_verify
from omnichest3d.discovery.rar_volume_chain import broken_boundary
from omnichest3d.discovery.rar_volume_header import is_rar, probe_rar_end, probe_rar_volume
from omnichest3d.discovery.zip_end import read_zip_end
from omnichest3d.execution.archive_tools import (
    list_archive_contents,
    list_rar_contents,
    list_rar_volume_entries,
    list_zip_contents,
)

logger = logging.getLogger(__name__)

Groups = dict[tuple[ArchiveConvention, str], MultipartGroup]

_RAR_CONVENTIONS = (ArchiveConvention.PART_N_RAR, ArchiveConvention.CLASSIC_RNN)

# 7-Zip's start header: the signature, two version bytes, the CRC32 of
# the next 20 bytes, then where the archive's closing header lies after
# these 32 bytes, and how long it is. A whole archive holds both.
_SEVEN_Z_SIGNATURE = b"7z\xbc\xaf\x27\x1c"
_SEVEN_Z_START_HEADER = 32
_ZIP_SIGNATURE = b"PK\x03\x04"


def group(files: list[SourceFile]) -> tuple[Groups, set[str]]:
    """The sets of volumes among `files`, keyed as group_and_verify keys
    them, and the names of every file in one. A set its own files deny
    is left out, its files with it, and each of them in `files` then says
    why (`SourceFile.apart`)."""
    groups, consumed = group_and_verify(files)
    for key, found in list(groups.items()):
        if denied(found, files):
            del groups[key]
            consumed.difference_update(part.name for part in found.parts)
    return groups, consumed


def denied(found: MultipartGroup, files: list[SourceFile]) -> bool:
    """Whether the set's own files deny it (`denial`); each of them in
    `files` is then replaced by itself saying why."""
    why = denial(found)
    if not why:
        return False
    names = {part.name for part in found.parts}
    logger.info("%s are not one set of volumes: %s", ", ".join(sorted(names)), why)
    files[:] = [dataclasses.replace(f, apart=why) if f.name in names else f for f in files]
    return True


def denial(found: MultipartGroup) -> str:
    """Why the files of a set named like one say they are not one, or ""
    when none of them does."""
    if not found.parts:
        return ""
    if found.convention in _RAR_CONVENTIONS:
        return _rar_denial(found)
    if found.convention is ArchiveConvention.SPLIT_ZIP:
        return _spanned_zip_denial(found)
    if found.convention is ArchiveConvention.DASH_DASH_NNN:
        first = found.parts[0]
        whole = list_archive_contents(first.path, first.ext) is not None
        return _whole_first_piece(first) if whole else ""
    if found.convention is ArchiveConvention.SEVEN_Z_NATIVE and len(found.parts) > 1:
        first = found.parts[0]
        return _whole_first_piece(first) if _whole_by_itself(first.path) else ""
    return ""


def _whole_first_piece(first: SourceFile) -> str:
    return f"“{first.name}” is a whole archive, not the first volume of one."


def _rar_denial(found: MultipartGroup) -> str:
    last = len(found.parts) - 1
    for at, (number, part) in enumerate(zip(found.part_numbers, found.parts, strict=True)):
        info = probe_rar_volume(part.path)
        if info is not None and not info.is_volume:
            return f"“{part.name}” is a whole archive, not a volume of one."
        # RAR4 records no volume number, and RAR5 sets are not written
        # with `.rNN` names, so only a `.partN.rar` has a number to check.
        if (
            found.convention is ArchiveConvention.PART_N_RAR
            and info is not None
            and info.volume_number is not None
            and info.volume_number != number
        ):
            return f"“{part.name}” is volume {info.volume_number} of its archive."
        if at < last:
            end = probe_rar_end(part.path)
            if end is not None and end.is_last_volume:
                return f"“{part.name}” is the last volume of its archive."
    return _boundary_denial(found)


def _boundary_denial(found: MultipartGroup) -> str:
    """Why one volume does not run on into the next, or "" when none says
    so. Only two volumes next to each other are asked, and only when both
    answer: one that does not list, or has no end header, may still be
    arriving, and what it lists last is then not what it ends in."""
    listed: dict[int, list] = {}
    for number, part in zip(found.part_numbers, found.parts, strict=True):
        listed[number] = list_rar_volume_entries(part.path) or []
    numbered = dict(zip(found.part_numbers, found.parts, strict=True))
    for number, part in numbered.items():
        after = numbered.get(number + 1)
        if after is None or not listed[number] or not listed[number + 1] or probe_rar_end(part.path) is None:
            continue
        why = broken_boundary(part, listed[number], after, listed[number + 1])
        if why:
            return why
    return ""


def _spanned_zip_denial(found: MultipartGroup) -> str:
    numbered = dict(zip(found.part_numbers, found.parts, strict=True))
    head = numbered.get(0)
    if head is None:
        # The `.zip` is gone: the one incompleteness the run takes on
        # purpose (architecture.md,
        # "Partial extraction"), and nothing is left to ask.
        return ""
    end = read_zip_end(head.path)
    if end is None:
        return ""
    if end.this_disk == 0:
        return f"“{head.name}” is a whole archive, not the last volume of one."
    past = [part.name for number, part in numbered.items() if number > end.this_disk]
    if past:
        return f"“{past[0]}” does not belong to “{head.name}”."
    return ""


def _whole_by_itself(path: Path) -> bool:
    """Whether a numbered piece, `x.7z.001`, is a whole archive alone.

    Asked of the piece's own bytes, because 7-Zip handed a `.001` opens
    the `.002` beside it by itself: two whole 7z archives named so list
    as one, and extract as the first alone, exit 0. The 7z start header
    says how long the archive is, its CRC32 making that a reading; a zip
    lists from its own end-of-central-directory; and unrar opens a whole
    RAR named `.001` but not the first piece of a split one, which stops
    early. Anything else is no answer, and so not whole."""
    try:
        head = file_head.read_head(path, _SEVEN_Z_START_HEADER)
        if head.startswith(_SEVEN_Z_SIGNATURE) and len(head) == _SEVEN_Z_START_HEADER:
            if zlib.crc32(head[12:32]) != int.from_bytes(head[8:12], "little"):
                return False
            offset, size = struct.unpack_from("<QQ", head, 12)
            return path.stat().st_size >= _SEVEN_Z_START_HEADER + offset + size
    except OSError:
        return False
    if head.startswith(_ZIP_SIGNATURE):
        return list_zip_contents(path) is not None
    if is_rar(path):
        return list_rar_contents(path) is not None
    return False
