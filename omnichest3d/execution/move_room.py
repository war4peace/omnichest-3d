"""Whether the packs of a move fit in the library they go to.

Asked before a move begins, and again after each of its packs: the free
space of the library must hold every pack that is left, with the space
that Prepare keeps free (`free_space_floor_gb`) beside them. A share cannot
be filled to its last byte: Unraid refuses a write below a limit of its
own for each.

Three things make a move need less than the size of its packs:

- **One disk**: the packs are renamed, and nothing is copied.
- **One storage**, two shares on the same disks: the old folder of each
  pack is deleted after its copy, so only the largest has to fit. Linux
  does not say so of two network shares. Both then report the same total
  and the same free space, to the byte but for what was written between
  the two questions.
- **The moves ahead in the line**: they take space, and free it where
  their packs were. What a move finds is worked out as if they were over.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import share_address
from omnichest3d.config import Config

#: How far the free space of one storage may differ, asked twice: what
#: other programs write in between.
_WRITTEN_BETWEEN = 1024**3

#: A pack to move: the library it is in, and its size.
Size = tuple[int, int]


@dataclass(frozen=True)
class Storage:
    total: int
    free: int
    #: The filesystem's own number, or 0 where it has none to give, as a
    #: network share.
    fsid: int = 0


@dataclass(frozen=True)
class Room:
    """What a library has, and what the packs need of it."""

    free: int
    needed: int
    kept: int

    @property
    def missing(self) -> int:
        """How much is missing for the packs to fit; 0 when they do. Packs
        that need no space fit in a full library too."""
        return max(0, self.needed + self.kept - self.free) if self.needed else 0


def measured(path: Path) -> Storage:
    """Raises OSError for a library that is not there."""
    found = os.statvfs(path)
    return Storage(found.f_blocks * found.f_frsize, found.f_bavail * found.f_frsize, found.f_fsid)


def one_storage(one: Storage, other: Storage) -> bool:
    if one.fsid and other.fsid and one.fsid != other.fsid:
        return False
    return one.total == other.total and abs(one.free - other.free) <= _WRITTEN_BETWEEN


def reserve(config: Config) -> int:
    return int(config.free_space_floor_gb * 1024**3)


def room(
    config: Config,
    libraries: Mapping[int, Path],
    to_folder_id: int,
    sizes: Sequence[Size],
    ahead: Sequence[tuple[int, Sequence[Size]]] = (),
    *,
    measure: Callable[[Path], Storage] = measured,
    one_disk: Callable[[Path, Path], bool] = share_address.one_mount,
) -> Room:
    """The room for packs of `sizes` in the library `to_folder_id`, once the
    moves `ahead` are over: each the library its packs go to, and their
    sizes. `libraries` is where each library is."""
    storages: list[Storage] = []
    held_by: dict[int, int] = {}
    free: list[int] = []

    def storage_of(folder_id: int) -> int:
        """The number of a library's storage in `free`, which counts down
        and up as packs go in and out."""
        if folder_id not in held_by:
            try:
                found = measure(libraries[folder_id])
            except OSError:
                if folder_id == to_folder_id:
                    raise
                # Not there now: nothing says that it is another's storage.
                found = Storage(-1 - folder_id, 0)
            same = next((n for n, known in enumerate(storages) if one_storage(known, found)), None)
            if same is None:
                same = len(storages)
                storages.append(found)
                free.append(found.free)
            held_by[folder_id] = same
        return held_by[folder_id]

    @functools.cache
    def copied(from_id: int, to_id: int) -> bool:
        """Asked for thousands of packs, and answered by the libraries."""
        return from_id != to_id and not one_disk(libraries[from_id], libraries[to_id])

    for its_library, its_packs in ahead:
        into = storage_of(its_library)
        for from_id, size in its_packs:
            if copied(from_id, its_library) and storage_of(from_id) != into:
                free[into] -= size
                free[storage_of(from_id)] += size

    into = storage_of(to_folder_id)
    from_elsewhere, largest = 0, 0
    for from_id, size in sizes:
        if not copied(from_id, to_folder_id):
            continue
        if storage_of(from_id) == into:
            largest = max(largest, size)
        else:
            from_elsewhere += size
    return Room(free=free[into], needed=from_elsewhere + largest, kept=reserve(config))
