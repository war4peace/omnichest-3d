"""Are these `.rar` files, together, one complete RAR set - volume 1 to N,
nothing missing, nothing twice, each running on into the next?

WHY IT IS ASKED. `discovery/scanner.py` can only group volumes whose NAMES
say which set they are in: a convention (`Pack.part1.rar`), or the same
shape written loosely (`Pack_part1.rar`, the header-confirmed pass). A
download manager that saves two files of one name writes the second as
`Name (2).rar`, and a Telegram channel that posts a set's volumes under
one name produces exactly that. So `Ironwood_Studio_The_Keep.rar` and
`Ironwood_Studio_The_Keep (2).rar` may be volume 1 and volume 2 by their
own headers, and neither name has a `partN` in it. The same pack set name
typed on both rows would say that they belong together without anything
checking that they do.

WHAT IS ASKED, AND WHY EACH. The name, or the pack set, only proposes a
set; everything that decides it is read from the files:

1. **Every file's own header says it is a RAR5 volume**, and which one
   (`probe_rar_volume`). RAR4 records no volume number, so a RAR4 set
   cannot be ordered from its files and is never joined here.
2. **The numbers are exactly 1 to N**, none twice. Two copies of volume 1
   is a download fetched twice, not a set, and a gap is a volume that has
   not arrived - either way there is no one answer to join.
3. **Every boundary is continuous.** A file whose data runs past the end
   of volume k is listed there marked as continuing, and at the start of
   volume k+1 marked as continued, under the same name, size and time
   (`list_rar_volume_entries`). Checked both ways: a volume that ends
   mid-file must be followed by one that starts in that file, and one that
   ends cleanly by one that starts cleanly. This is what tells two sets'
   volumes apart when their numbers happen to fit together - the
   strongest statement the files make about each other without
   decompressing anything.
4. **The first volume starts cleanly and the last ends cleanly.** A last
   volume that ends mid-file says another volume follows, which is not
   here.

Listing each volume costs one `unrar lt` apiece, and is asked only of
`.rar` files whose header already says they are a volume and that no name
convention has placed - a handful at most, and nothing a clean backlog
pays for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from omnichest3d.discovery.models import SourceFile
from omnichest3d.discovery.rar_volume_header import probe_rar_volume
from omnichest3d.execution.archive_tools import RarVolumeEntry, list_rar_volume_entries

#: What a download manager adds to a file whose name is already taken:
#: " (2)", "(2)" - Chrome, Firefox and Telegram Desktop between them.
_DOWNLOAD_SUFFIX = re.compile(r"^(?P<base>.+?)\s?\((?P<n>\d{1,3})\)$")


def without_download_suffix(stem: str) -> str:
    """`Name (2)` -> `Name`; anything else unchanged."""
    m = _DOWNLOAD_SUFFIX.match(stem)
    return m.group("base").rstrip() if m else stem


@dataclass(frozen=True)
class VolumeChain:
    """A complete set, in volume order."""

    parts: tuple[SourceFile, ...]
    #: The files that run from one volume into the next, one per
    #: boundary a file crosses - named in the pre-check's note, because
    #: they are the evidence.
    spanning: tuple[str, ...]


@dataclass(frozen=True)
class NotAChain:
    """Why not, in words - for logs and tests."""

    why: str


def broken_boundary(
    before: SourceFile, held: list[RarVolumeEntry], after: SourceFile, next_held: list[RarVolumeEntry]
) -> str:
    """Why `after` is not the volume that follows `before`, from what each
    lists (`held`, `next_held`), or "" when it runs on from it: rule 3
    above, asked of the sets that names alone join as well
    (discovery/volume_sets.py)."""
    last, first = held[-1], next_held[0]
    if last.continues != first.continued:
        return f"“{after.name}” does not continue “{before.name}”."
    if last.continues and (last.name, last.size_bytes, last.mtime) != (first.name, first.size_bytes, first.mtime):
        return f"“{before.name}” ends inside the file “{last.name}”, and “{after.name}” starts inside “{first.name}”."
    return ""


def verify_chain(files: list[SourceFile]) -> VolumeChain | NotAChain:
    if len(files) < 2:
        return NotAChain("a set needs two volumes or more")
    numbered: dict[int, SourceFile] = {}
    for f in files:
        info = probe_rar_volume(f.path)
        if info is None or info.generation != 5 or not info.is_volume or info.volume_number is None:
            return NotAChain(f"{f.name} is not a numbered RAR5 volume")
        if info.volume_number in numbered:
            return NotAChain(f"{numbered[info.volume_number].name} and {f.name} are both volume {info.volume_number}")
        numbered[info.volume_number] = f
    numbers = sorted(numbered)
    if numbers != list(range(1, len(numbers) + 1)):
        missing = sorted(set(range(1, numbers[-1] + 1)) - set(numbers))
        return NotAChain(f"volume {missing[0]} is not here")
    parts = [numbered[n] for n in numbers]

    listings = []
    for part in parts:
        entries = list_rar_volume_entries(part.path)
        if not entries:
            return NotAChain(f"{part.name} could not be listed to its end")
        listings.append(entries)
    if listings[0][0].continued:
        return NotAChain(f"{parts[0].name} starts part-way through a file")
    if listings[-1][-1].continues:
        return NotAChain(f"{parts[-1].name} ends part-way through a file, so a volume after it is not here")

    spanning: list[str] = []
    for k in range(len(parts) - 1):
        why = broken_boundary(parts[k], listings[k], parts[k + 1], listings[k + 1])
        if why:
            return NotAChain(why)
        if listings[k][-1].continues:
            spanning.append(listings[k][-1].name.rsplit("/", 1)[-1])
    return VolumeChain(parts=tuple(parts), spanning=tuple(dict.fromkeys(spanning)))
