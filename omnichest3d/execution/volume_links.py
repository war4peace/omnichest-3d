"""What to hand unrar for a RAR set whose own file names it cannot follow.

unrar opens volume 1 and finds volume 2 by counting up the last number in
the name it was handed: `Pack.part1.rar` -> `Pack.part2.rar`, and
`Pack_part1.rar` -> `Pack_part2.rar`, which is why every set the name
conventions group needs nothing here. A set joined on its headers alone
has names that do not count: `Frostcraft_…_Part_2_–_The_Tithe.rar` and
`… (2).rar`. Measured on that real pair, `unrar t` of the file spanning
the two volumes asked for `…_Part_3_–_The_Tithe.rar` - the `2` of `Part_2`
counted up - answered "Cannot find volume", and failed the file's
checksum; through symlinks named `Tithe.part1.rar` and `Tithe.part2.rar`,
the same test was "All OK". unrar counts up the name of the LINK, and
reads through it.

So a group marked `needs_volume_links` is opened through a folder of
symlinks, `volumes.part1.rar` … `volumes.partN.rar` in the group's own
volume order, made in the system's temporary folder - a few bytes, never
on a share - and removed afterwards. Nothing in stl_dl is renamed or
written: the download manager that is still writing a sibling, or will
fetch the set again, finds the names it gave.

Every caller that asks unrar to cross a volume boundary goes through
`for_unrar`: extraction (execution/dispatch.py), the SHA-256 proof
(execution/containment.py) and the free-space estimate's peek into a
nested archive (planning/freespace.py). Listing does not need it - each
volume is listed on its own (archive_tools.list_rar_multivolume_contents).
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from omnichest3d.discovery.models import IntakeUnit


@contextmanager
def for_unrar(unit: IntakeUnit, path: Path) -> Iterator[Path]:
    """`path` - the archive a caller was about to hand unrar - or, when it
    is the first volume of a set whose names unrar cannot follow, the
    first of a set of links that it can. The links last as long as the
    `with`."""
    group = unit.multipart
    if group is None or not group.needs_volume_links or not group.parts or path != group.parts[0].path:
        yield path
        return
    width = len(str(len(group.parts)))
    with tempfile.TemporaryDirectory(prefix="omnichest-volumes-") as folder:
        links = []
        for number, part in enumerate(group.parts, start=1):
            link = Path(folder) / f"volumes.part{number:0{width}d}.rar"
            link.symlink_to(part.path.resolve())
            links.append(link)
        yield links[0]
