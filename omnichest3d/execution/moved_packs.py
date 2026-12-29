"""Recognising a pack folder moved or renamed outside the tool.

Reconcile finds a pack by its folder's path. A folder moved or renamed in
a file manager was therefore two events to it: a row whose path is gone,
reported *missing on disk*, and a brand-new pack at the new path, read,
indexed and rendered again with nothing of what the old row held - its
tags, marks, cover, printed statuses. At one library one category moved
by hand is 1,821 packs, 6.92 TB to index again and three and a half days
of thumbnails.

**A moved pack is recognised by its model files**, each one's path inside
the pack and its size, which a move or a rename of the pack folder never
changes. Never by anything else in the pack: the `_img_` previews the
thumbnail backfill writes into it are not models, and
`packs.dest_manifest_hash`, which counts them, is not refreshed when they
are written: of 60 packs measured, only 4 still matched it, while the
model files of all 60 matched.

**Only once its old folder is gone**, and absent is the only gone: a
folder that cannot be looked at, or one in a library that is not there,
is not. A new folder whose files match a pack still in its place is a
copy, adopted as before.

**One to one, or not at all.** 68 file lists of one library are shared by
two or more packs, 144 packs in all. A new folder and a gone pack with
the same files pair when they are the only two; with more on either side,
the ones with equal folder names pair, and what is left pairs only if it
is one and one. Anything else is reported - *could be any of* - and left
as before.

**An exact match is carried in any library**: a pack moved from one share
to another, which a file manager makes as a copy and a delete, is carried
when its model files are exactly the same.

**A near match only inside one library**: a pack moved and changed on the
way - a file added or deleted, its inside rearranged - is compared by its
model files' NAMES and sizes, wherever in the pack they are. It is
carried when at least NEAR_MATCH of them are the same, counted against
the larger of the two packs, and when it is the only gone pack that near
and no other folder is that near it. Counted against the larger, so a
pack merged into a folder ten times its size is not carried there, and
neither is a folder that kept a fifth of a pack.

**A folder moved out of a pack is carried too**: a new folder whose model
files are exactly those under one top-level folder of a pack the walk
found - its paths inside that folder, and their sizes - when that folder
is no longer in the pack. Its rows go with it as Move to category moves
them (library_db.move_folder_out), so each model keeps its id and
everything a person set on it, and the new pack keeps the pack's tags.
Exact, and one to one, or not at all: a folder near one and not the same,
or one of several alike, is adopted as before and said. Only out of a
pack still there; a pack whose own folder went is the whole-pack
search's. **From any depth**: the folder is looked for wherever in a pack
it was, by one of its files - its size on the content index's index, then
its path - not among the packs' top-level folders alone.

**A folder moved into another pack is carried too** (FolderInFinder): a
new folder inside a pack - one under which the pack has no row - whose
model files are exactly those of a folder no longer in another pack the
walk found. Its rows move to where it is now
(library_db.move_folder_into). The two packs are read in whatever order
the walk has them, so a pack's rows under a folder gone from it are held,
not deleted, until the whole walk has been seen: then those no other pack
took are deleted, as before.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections import Counter
from collections.abc import Callable, Container, Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from omnichest3d import access_problems, library_db, library_folders
from omnichest3d.execution.pack_scan import PackScan

#: A pack's model files, as (path inside the pack, size).
ModelFiles = frozenset[tuple[str, int]]

#: A model file as a near match counts it: its name and its size,
#: wherever in the pack it is.
Names = Counter[tuple[str, int]]

#: How much of two packs' model files must be the same for a folder to be
#: a gone pack moved and changed on the way. Moves made by hand in a real
#: library agree with it.
NEAR_MATCH = 0.8

#: A folder at least this near a gone pack, and not near enough, is set
#: aside and reported - what it was near, and how near - rather than
#: adopted without a word.
NEAR_REPORTED = 0.5


def model_files(scan: PackScan) -> ModelFiles:
    """A walked folder's model files, as library_db.pack_model_files gives
    a recorded pack's."""
    return frozenset((relative_path, size) for relative_path, _ext, size in scan.model_rows)


def names_of(files: Iterable[tuple[str, int]]) -> Names:
    return Counter((PurePosixPath(path).name, size) for path, size in files)


@dataclass(frozen=True)
class Nearness:
    """How near two packs' model files are: how many are the same by name
    and size, of the larger pack's count."""

    same: int
    of: int

    @property
    def share(self) -> float:
        return self.same / self.of if self.of else 0.0

    def __str__(self) -> str:
        return f"{self.same} of {self.of} model files the same"


def nearness(names: Names, other: Names) -> Nearness:
    same = sum(min(count, other[key]) for key, count in names.items() if key in other)
    return Nearness(same, max(sum(names.values()), sum(other.values())))


def moved_inside(
    before: Mapping[str, Hashable], after: Mapping[str, Hashable], gone: Iterable[str], new: Iterable[str]
) -> list[tuple[str, str]]:
    """Files moved inside one pack, as (old path, new path): a path
    `gone` and a path `new` with the same name and the same
    `before`/`after` value - a size, or a size and a modification time.
    Only when that name and value is one file's in the whole of `before`
    and one file's in the whole of `after`: with two of them, which one
    moved is a guess, and none is made."""

    def key(path: str, values: Mapping[str, Hashable]) -> tuple[str, Hashable]:
        return PurePosixPath(path).name, values[path]

    once_before = {k for k, n in Counter(key(p, before) for p in before).items() if n == 1}
    once_after = {k for k, n in Counter(key(p, after) for p in after).items() if n == 1}
    gone_by_key = {key(p, before): p for p in gone if key(p, before) in once_before}
    return sorted(
        (gone_by_key[key(p, after)], p) for p in new if key(p, after) in once_after and key(p, after) in gone_by_key
    )


@dataclass
class NewFolder:
    """A pack folder the walk found with no row at its path, and with the
    model files of a recorded pack that was not where the walk looked, or
    of one near enough: set aside until the walk is done, and then carried
    or adopted."""

    library: library_folders.LibraryFolder
    pack_dir: Path
    relative_path: str
    scan: PackScan
    #: Its walk, for the progress line it is finished with.
    seconds: float
    files: ModelFiles = field(init=False)
    names: Names = field(init=False)

    def __post_init__(self) -> None:
        self.files = model_files(self.scan)
        self.names = names_of(self.files)


@dataclass(frozen=True)
class Settled:
    """A folder set aside, and what it is: the gone pack it was moved
    from, or None to be adopted; and how near, for a near match."""

    folder: NewFolder
    gone: sqlite3.Row | None
    near: Nearness | None = None


@dataclass
class Pairing:
    """What the folders set aside are, in the order the walk found them;
    and a line for each that could be more than one, or was near a gone
    pack and not near enough."""

    settled: list[Settled]
    unclear: list[str]


class MoveFinder:
    """One reading's search for moved packs. `walked` is every pack folder
    the walk found, as stored; `libraries` the libraries it walked, which
    are there."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        walked: set[str],
        libraries: list[library_folders.LibraryFolder],
    ) -> None:
        self._conn = conn
        self._walked = walked
        self._walked_libraries = {library.id for library in libraries}
        self._there: dict[int, bool] = {library.id: True for library in libraries}
        self._totals: dict[tuple[int, int], list[int]] | None = None
        self._unfound: list[sqlite3.Row] = []
        self._files: dict[int, ModelFiles] = {}
        self._gone_rows: dict[int, sqlite3.Row | None] = {}
        # (library id, name and size) -> the gone packs of that library
        # holding a model file of that name and size; and each one's names.
        self._near_index: dict[tuple[int, tuple[str, int]], list[int]] | None = None
        self._near_names: dict[int, Names] = {}
        self._set_aside: list[NewFolder] = []

    def ask_again(self) -> None:
        """Forget what the database and the share said: something else has
        had the library since (execution/giving_way.py)."""
        self._there = dict.fromkeys(self._walked_libraries, True)
        self._totals = None
        self._unfound = []
        self._files = {}
        self._gone_rows = {}
        self._near_index = None
        self._near_names = {}

    def still_so(self, settled: Settled) -> bool:
        """Whether a folder set aside is still one to settle as it was
        paired, once something else has had the library: there, with no row
        at its path, and the pack it is still recorded where it was, and
        gone from there."""
        path = str(settled.folder.pack_dir)
        if not settled.folder.pack_dir.is_dir() or library_db.find_pack_by_stl_out_path(self._conn, path) is not None:
            return False
        if settled.gone is None:
            return True
        now = self._look_for(settled.gone["id"])
        return now is not None and now["stl_out_path"] == settled.gone["stl_out_path"]

    def _recorded(self) -> dict[tuple[int, int], list[int]]:
        """The packs not found by this walk, by their model count and
        bytes: read once, at the first folder with no row, so a reading
        that finds none asks nothing."""
        if self._totals is None:
            self._totals = {}
            for row in library_db.model_file_totals(self._conn):
                if row["stl_out_path"] not in self._walked:
                    self._unfound.append(row)
                    self._totals.setdefault((row["model_count"], row["model_bytes"]), []).append(row["id"])
        return self._totals

    def _near_candidates(self) -> dict[tuple[int, tuple[str, int]], list[int]]:
        """The gone packs of the libraries walked, indexed by their model
        files' names and sizes: built once, at the first folder with no
        row, from the packs the walk did not find."""
        if self._near_index is None:
            self._recorded()
            self._near_index = {}
            for row in self._unfound:
                if row["folder_id"] not in self._walked_libraries or self._gone(row["id"]) is None:
                    continue
                names = self._near_names[row["id"]] = names_of(self._files_of(row["id"]))
                for key in names:
                    self._near_index.setdefault((row["folder_id"], key), []).append(row["id"])
        return self._near_index

    def _nearest(self, folder_id: int, names: Names) -> list[tuple[int, Nearness]]:
        """The gone packs of a library that share a model file with
        `names`, each with how near it is."""
        index = self._near_candidates()
        same: Counter[int] = Counter()
        for key, count in names.items():
            for pack_id in index.get((folder_id, key), ()):
                same[pack_id] += min(count, self._near_names[pack_id][key])
        total = sum(names.values())
        return [
            (pack_id, Nearness(count, max(total, sum(self._near_names[pack_id].values()))))
            for pack_id, count in same.items()
        ]

    def could_be_moved(self, scan: PackScan, library: library_folders.LibraryFolder) -> bool:
        """Whether a folder with no row has the model count and bytes of a
        pack the walk did not find, or is at least NEAR_REPORTED of a gone
        pack of its own library. Never for a walk that missed part of the
        folder - its model files are not all known - nor for one with no
        models, which has nothing to be matched by."""
        if not scan.complete or not scan.model_rows:
            return False
        totals = (len(scan.model_rows), sum(size for _path, _ext, size in scan.model_rows))
        if totals in self._recorded():
            return True
        names = names_of(model_files(scan))
        return any(near.share >= NEAR_REPORTED for _, near in self._nearest(library.id, names))

    def set_aside(self, folder: NewFolder) -> None:
        self._set_aside.append(folder)

    def pair(self) -> Pairing:
        """Exact matches first, in any library; then near ones, each
        inside its library, among what is left."""
        groups: dict[ModelFiles, tuple[list[sqlite3.Row], list[NewFolder]]] = {}
        for folder in self._set_aside:
            group = groups.get(folder.files)
            if group is None:
                totals = (len(folder.files), sum(size for _path, size in folder.files))
                gone = [
                    row
                    for pack_id in self._recorded().get(totals, ())
                    if self._files_of(pack_id) == folder.files and (row := self._gone(pack_id)) is not None
                ]
                group = groups[folder.files] = (gone, [])
            group[1].append(folder)

        carried: dict[int, Settled] = {}
        unclear: list[str] = []
        # Both sides of an exact match left unclear: the same folders and
        # packs would be as unclear near.
        undecided: set[int] = set()
        for gone, new in groups.values():
            pairs, left_gone, left_new = _one_to_one(gone, new)
            carried.update((id(folder), Settled(folder, row)) for row, folder in pairs)
            if left_gone and left_new:
                olds = ", ".join(self._shown_pack(row) for row in left_gone)
                unclear.extend(f"{self.shown(folder)} could be any of: {olds}" for folder in left_new)
                undecided.update(id(folder) for folder in left_new)
                undecided.update(row["id"] for row in left_gone)

        taken = {settled.gone["id"] for settled in carried.values()} | undecided
        near = self._near_pairs(
            [f for f in self._set_aside if id(f) not in carried and id(f) not in undecided], taken, unclear
        )
        carried.update(near)
        return Pairing([carried.get(id(folder), Settled(folder, None)) for folder in self._set_aside], unclear)

    def _near_pairs(self, folders: list[NewFolder], taken: set[int], unclear: list[str]) -> dict[int, Settled]:
        """The near matches among what the exact ones left: a folder whose
        one candidate at NEAR_MATCH has no other folder at NEAR_MATCH of
        it. Every other folder at least NEAR_REPORTED of a gone pack is
        said, with how near."""
        nearest = {
            id(folder): sorted(
                ((pack_id, near) for pack_id, near in self._nearest(folder.library.id, folder.names)
                 if pack_id not in taken),
                key=lambda candidate: (-candidate[1].share, candidate[0]),
            )
            for folder in folders
        }
        claims: dict[int, list[NewFolder]] = {}
        for folder in folders:
            for pack_id, near in nearest[id(folder)]:
                if near.share >= NEAR_MATCH:
                    claims.setdefault(pack_id, []).append(folder)

        pairs: dict[int, Settled] = {}
        for folder in folders:
            candidates = nearest[id(folder)]
            close = [(pack_id, near) for pack_id, near in candidates if near.share >= NEAR_MATCH]
            if len(close) == 1 and len(claims[close[0][0]]) == 1:
                pack_id, near = close[0]
                pairs[id(folder)] = Settled(folder, self._gone(pack_id), near)
            elif len(close) > 1:
                olds = ", ".join(f"{self._shown_id(pack_id)} ({near})" for pack_id, near in close)
                unclear.append(f"{self.shown(folder)} could be any of: {olds}")
            elif close:
                pack_id, near = close[0]
                others = ", ".join(self.shown(other) for other in claims[pack_id] if other is not folder)
                unclear.append(f"{self.shown(folder)} could be {self._shown_id(pack_id)} ({near}), as could {others}")
            elif candidates and candidates[0][1].share >= NEAR_REPORTED:
                pack_id, near = candidates[0]
                unclear.append(
                    f"{self.shown(folder)} is near {self._shown_id(pack_id)} ({near}), "
                    f"under the {NEAR_MATCH:.0%} a move needs"
                )
        return pairs

    def shown(self, folder: NewFolder) -> str:
        """A folder set aside, as library_folders.shown_path shows a pack."""
        return library_folders.shown_path(
            self._conn, {"stl_out_path": str(folder.pack_dir), "folder_id": folder.library.id or None}
        )

    def _shown_pack(self, row: sqlite3.Row) -> str:
        return library_folders.shown_path(self._conn, row)

    def _shown_id(self, pack_id: int) -> str:
        return self._shown_pack(self._gone(pack_id))

    def _files_of(self, pack_id: int) -> ModelFiles:
        if pack_id not in self._files:
            self._files[pack_id] = library_db.pack_model_files(self._conn, pack_id)
        return self._files[pack_id]

    def _gone(self, pack_id: int) -> sqlite3.Row | None:
        """The pack's row, if its folder is gone: absent, in a library that
        is there. A pack in no library has no library to ask, and is not."""
        if pack_id not in self._gone_rows:
            self._gone_rows[pack_id] = self._look_for(pack_id)
        return self._gone_rows[pack_id]

    def _look_for(self, pack_id: int) -> sqlite3.Row | None:
        row = library_db.get_pack(self._conn, pack_id)
        if row is None or row["folder_id"] is None or not self._library_there(row["folder_id"]):
            return None
        try:
            os.lstat(row["stl_out_path"])
        except OSError as exc:
            # Anything but absence is not gone; the missing-on-disk check
            # after the walk logs it with its reason.
            return row if access_problems.is_absent(exc) else None
        return None

    def _library_there(self, folder_id: int) -> bool:
        """Whether a library is there (library_folders.state): an unmounted
        share is an empty folder, where every pack would lstat absent."""
        if folder_id not in self._there:
            library = library_folders.folder(self._conn, folder_id)
            self._there[folder_id] = library is not None and not library_folders.state(self._conn, library).unavailable
        return self._there[folder_id]


def _one_to_one(
    gone: list[sqlite3.Row], new: list[NewFolder]
) -> tuple[list[tuple[sqlite3.Row, NewFolder]], list[sqlite3.Row], list[NewFolder]]:
    """The pairs one file list makes, and what is left on each side: one
    and one pair; with more, equal folder names pair, each name once on
    both sides, and what is left pairs if it is one and one."""
    return _pair_by_name(gone, new, lambda row: Path(row["stl_out_path"]).name)


def _pair_by_name(olds: list, new: list[NewFolder], name_of: Callable[[Any], str]) -> tuple[list, list, list]:
    """_one_to_one for anything with a name: `name_of` gives an old one's."""
    if len(olds) == 1 and len(new) == 1:
        return [(olds[0], new[0])], [], []
    old_names = Counter(name_of(old) for old in olds)
    new_names = Counter(folder.pack_dir.name for folder in new)
    pairs = [
        (next(old for old in olds if name_of(old) == folder.pack_dir.name), folder)
        for folder in new
        if new_names[folder.pack_dir.name] == 1 and old_names[folder.pack_dir.name] == 1
    ]
    paired_olds = {id(old) for old, _ in pairs}
    paired_folders = {id(folder) for _, folder in pairs}
    left_olds = [old for old in olds if id(old) not in paired_olds]
    left_new = [folder for folder in new if id(folder) not in paired_folders]
    if len(left_olds) == 1 and len(left_new) == 1:
        return [*pairs, (left_olds[0], left_new[0])], [], []
    return pairs, left_olds, left_new


# --- a folder gone from a pack, at any depth ---


class GoneFolders:
    """One reading's search for a folder, at any depth of a pack the walk
    found, that is no longer there and whose model files are exactly some
    folder's found elsewhere. Shared by the search for folders moved out
    of a pack and the search for folders moved into another, so each
    folder is looked at on disk once."""

    def __init__(self, conn: sqlite3.Connection, walked: Container[str]) -> None:
        self._conn = conn
        self._walked = walked
        self._packs: dict[int, sqlite3.Row | None] = {}
        self._absent: dict[tuple[int, str], bool] = {}
        self._files: dict[tuple[int, str], ModelFiles] = {}

    def ask_again(self) -> None:
        """As MoveFinder.ask_again."""
        self._packs, self._absent, self._files = {}, {}, {}

    def still_absent(self, pack_id: int, folder: str) -> bool:
        """Whether `folder` is absent from the pack where the pack is now,
        looked at afresh: what is deleted for a folder's going is deleted
        long after it was first found gone."""
        pack = library_db.get_pack(self._conn, pack_id)
        if pack is None:
            return False
        self._absent.pop((pack_id, folder), None)
        return self.absent(pack, folder)

    def pack(self, pack_id: int) -> sqlite3.Row | None:
        """A pack the walk found, or None."""
        if pack_id not in self._packs:
            row = library_db.get_pack(self._conn, pack_id)
            self._packs[pack_id] = row if row is not None and row["stl_out_path"] in self._walked else None
        return self._packs[pack_id]

    def absent(self, pack: sqlite3.Row, folder: str) -> bool:
        """Whether `folder` is no longer in `pack`: absent, and absent is the
        only gone - one that cannot be looked at is not."""
        key = (pack["id"], folder)
        if key not in self._absent:
            try:
                os.lstat(Path(pack["stl_out_path"]) / folder)
                self._absent[key] = False
            except OSError as exc:
                self._absent[key] = access_problems.is_absent(exc)
        return self._absent[key]

    def files_of(self, pack_id: int, folder: str) -> ModelFiles:
        key = (pack_id, folder)
        if key not in self._files:
            self._files[key] = library_db.folder_model_files(self._conn, pack_id, folder)
        return self._files[key]

    def holding(self, files: ModelFiles, *, besides: int | None = None) -> list[FolderOut]:
        """Every folder gone from a pack the walk found - not `besides` -
        whose model files are exactly `files`: found by the largest of them,
        its size and its path inside the folder."""
        if not files:
            return []
        tail, size = max(files, key=lambda file: (file[1], file[0]))
        found = []
        for pack_id, path in library_db.model_paths_ending(self._conn, size, tail):
            folder = path[: -len(tail) - 1]
            pack = self.pack(pack_id) if pack_id != besides else None
            if pack is not None and folder and self.absent(pack, folder) and self.files_of(pack_id, folder) == files:
                found.append(FolderOut(pack, folder))
        return found


# --- folders moved out of a pack ---


@dataclass(frozen=True)
class FolderOut:
    """A folder of a pack the walk found, at any depth, no longer in it:
    where a folder moved by hand is carried from. `host` is the pack's
    row: its id, path and library."""

    host: sqlite3.Row
    folder: str

    @property
    def key(self) -> tuple[int, str]:
        return self.host["id"], self.folder


@dataclass(frozen=True)
class CarriedOut:
    """A folder set aside, and the folder it was moved out of - or None,
    to be adopted."""

    folder: NewFolder
    out: FolderOut | None


class FolderOutFinder:
    """One reading's search for folders moved out of a pack by hand.
    `walked` is every pack folder the walk found, as stored: only a pack
    still there is one a folder moved out of."""

    def __init__(self, conn: sqlite3.Connection, walked: set[str], gone: GoneFolders | None = None) -> None:
        self._conn = conn
        self._walked = walked
        self.gone = gone if gone is not None else GoneFolders(conn, walked)
        self._totals: dict[tuple[int, int], list[sqlite3.Row]] | None = None
        self._by_name: dict[str, list[sqlite3.Row]] = {}
        self._absent: dict[tuple[int, str], bool] = {}
        self._files: dict[tuple[int, str], ModelFiles] = {}
        self._set_aside: list[tuple[NewFolder, list[FolderOut]]] = []
        self._leaving: dict[int, set[str]] = {}

    def ask_again(self) -> None:
        """As MoveFinder.ask_again; `gone` is asked on its own."""
        self._totals = None
        self._by_name, self._absent, self._files = {}, {}, {}

    def still_so(self, carried: CarriedOut) -> bool:
        """As MoveFinder.still_so, for a folder moved out of a pack: the
        folder there with no row, and the one it left still gone from its
        pack, with the same models recorded under it."""
        folder, out = carried.folder, carried.out
        if not folder.pack_dir.is_dir():
            return False
        if library_db.find_pack_by_stl_out_path(self._conn, str(folder.pack_dir)) is not None:
            return False
        if out is None:
            return True
        host = library_db.get_pack(self._conn, out.host["id"])
        return (
            host is not None
            and host["stl_out_path"] == out.host["stl_out_path"]
            and self.gone.still_absent(host["id"], out.folder)
            and library_db.folder_model_files(self._conn, host["id"], out.folder) == folder.files
        )

    def _recorded(self) -> dict[tuple[int, int], list[sqlite3.Row]]:
        """The model-holding top-level folders of the packs the walk found,
        by model count and bytes, and by name: read once, at the first new
        folder holding models, so a reading that finds none asks nothing."""
        if self._totals is None:
            self._totals = {}
            for row in library_db.model_folder_totals(self._conn):
                if row["stl_out_path"] in self._walked:
                    self._totals.setdefault((row["model_count"], row["model_bytes"]), []).append(row)
                    self._by_name.setdefault(row["folder"], []).append(row)
        return self._totals

    def _gone_from(self, row: sqlite3.Row) -> bool:
        """Whether the folder is no longer in its pack: absent, and absent
        is the only gone - one that cannot be looked at is not."""
        key = (row["id"], row["folder"])
        if key not in self._absent:
            try:
                os.lstat(Path(row["stl_out_path"]) / row["folder"])
                self._absent[key] = False
            except OSError as exc:
                self._absent[key] = access_problems.is_absent(exc)
        return self._absent[key]

    def _files_of(self, row: sqlite3.Row) -> ModelFiles:
        key = (row["id"], row["folder"])
        if key not in self._files:
            self._files[key] = library_db.folder_model_files(self._conn, row["id"], row["folder"])
        return self._files[key]

    def candidates(self, scan: PackScan) -> list[FolderOut]:
        """The folders gone from a pack the walk found, at any depth, whose
        model files are exactly a new folder's. Never for a walk that missed
        part of the folder, nor for one with no models."""
        if not scan.complete or not scan.model_rows:
            return []
        return self.gone.holding(model_files(scan))

    def set_aside(self, folder: NewFolder, outs: list[FolderOut]) -> None:
        self._set_aside.append((folder, outs))

    def near(self, folder: NewFolder) -> str | None:
        """For a new folder adopted: a folder of its name gone from a pack
        the walk found, and at least NEAR_REPORTED the same - said, since a
        folder moved out is carried only when it is exactly the same."""
        if not folder.scan.complete or not folder.files:
            return None
        self._recorded()
        for row in self._by_name.get(folder.pack_dir.name, ()):
            if not self._gone_from(row):
                continue
            near = nearness(folder.names, names_of(self._files_of(row)))
            if near.share >= NEAR_REPORTED:
                return (
                    f"{self.shown(folder)} is near {self.shown_out(FolderOut(row, row['folder']))}, a folder "
                    f"missing from its pack ({near}): one moved out of a pack is carried only when all are the same"
                )
        return None

    def pair(self) -> tuple[list[CarriedOut], list[str]]:
        """The folders set aside, each with the folder it was moved out
        of, one to one: alike folders and alike gone ones pair by name,
        as whole packs do. What could be more than one is adopted, and
        said. Those set aside later are another call's."""
        aside, self._set_aside = self._set_aside, []
        groups: dict[ModelFiles, tuple[list[FolderOut], list[NewFolder]]] = {}
        for folder, outs in aside:
            groups.setdefault(folder.files, (outs, []))[1].append(folder)
        carried: dict[int, FolderOut] = {}
        unclear: list[str] = []
        for outs, new in groups.values():
            pairs, left_outs, left_new = _pair_by_name(outs, new, lambda out: PurePosixPath(out.folder).name)
            carried.update((id(folder), out) for out, folder in pairs)
            if left_outs and left_new:
                olds = ", ".join(self.shown_out(out) for out in left_outs)
                unclear.extend(f"{self.shown(folder)} could be any of: {olds}" for folder in left_new)
        for out in carried.values():
            self._leaving.setdefault(out.host["id"], set()).add(out.folder)
        return [CarriedOut(folder, carried.get(id(folder))) for folder, _outs in aside], unclear

    def leaving(self, pack_id: int) -> frozenset[str]:
        """The folders of a pack carried away this reading, at any depth:
        what its resync is not to call vanished in a dry run, which carries
        nothing."""
        return frozenset(self._leaving.get(pack_id, ()))

    def shown(self, folder: NewFolder) -> str:
        return library_folders.shown_path(
            self._conn, {"stl_out_path": str(folder.pack_dir), "folder_id": folder.library.id or None}
        )

    def shown_out(self, out: FolderOut) -> str:
        return library_folders.shown_path(
            self._conn,
            {"stl_out_path": f"{out.host['stl_out_path']}/{out.folder}", "folder_id": out.host["folder_id"]},
        )


def under_any(path: str, folders: Iterable[str]) -> bool:
    """Whether `path` is one of `folders` or inside one."""
    return any(path == folder or path.startswith(folder + "/") for folder in folders)


# --- folders moved into another pack ---


class PacksThere:
    """What "the walk found" means to a reading of one pack: every pack
    whose folder is there now, asked of the share only for the few packs
    a search names."""

    def __contains__(self, path: object) -> bool:
        try:
            return stat.S_ISDIR(os.lstat(str(path)).st_mode)
        except OSError:
            return False


def one_pack_finder(conn: sqlite3.Connection, *, holding: bool) -> FolderInFinder:
    """The search for folders moved into another pack, for a reading of
    one pack on its own. It carries a folder new inside the pack from the
    pack it left; `holding`, it also holds the pack's rows under a folder
    gone from it in place of deleting them - one pack cannot know where
    its folder went, and the next reading of the library carries them or
    lets them go. Read again and the Extensions check's read-again hold:
    what changed, a user changed by hand. refresh_pack does not: it runs
    after the tool itself took files out of the pack, whose rows go as
    they always did. Its `finish` is never called."""
    return FolderInFinder(conn, GoneFolders(conn, PacksThere()), holding=holding)


@dataclass(frozen=True)
class Held:
    """A pack's model rows under a folder gone from it, held until the walk
    is whole: a later pack's resync may find the folder inside it."""

    pack_id: int
    folder: str
    paths: tuple[str, ...]


class FolderInFinder:
    """One reading's search for folders moved by hand into another pack.
    A pack's resync asks `hold` which of its vanished rows are under a
    folder gone from it, and `carry_in` whether a folder new inside it
    is one gone from another pack; once the walk is whole, `finish`
    deletes the rows held that no pack took."""

    def __init__(self, conn: sqlite3.Connection, gone: GoneFolders, *, holding: bool = True) -> None:
        self._conn = conn
        self.gone = gone
        self._holds = holding
        self._held: dict[tuple[int, str], Held] = {}
        self._carried: set[tuple[int, str]] = set()
        self.unclear: list[str] = []

    def hold(self, pack: sqlite3.Row, removed: Iterable[str]) -> list[str]:
        """Of a pack's vanished rows, those to delete now; the rest, under a
        folder no longer in the pack - the topmost such - are held. A
        finder that is not `holding` deletes them all now."""
        if not self._holds:
            return list(removed)
        now: list[str] = []
        held: dict[str, list[str]] = {}
        for path in removed:
            folder = self._gone_above(pack, path)
            if folder is None:
                now.append(path)
            else:
                held.setdefault(folder, []).append(path)
        for folder, paths in held.items():
            self._held[(pack["id"], folder)] = Held(pack["id"], folder, tuple(paths))
        return now

    def _gone_above(self, pack: sqlite3.Row, path: str) -> str | None:
        parts = PurePosixPath(path).parts[:-1]
        for depth in range(1, len(parts) + 1):
            folder = "/".join(parts[:depth])
            if self.gone.absent(pack, folder):
                return folder
        return None

    def carry_in(
        self, pack: sqlite3.Row, added: Iterable[str], on_disk: Mapping[str, int], known: Iterable[str], dry_run: bool
    ) -> tuple[set[str], list[tuple[FolderOut, str]]]:
        """Of a pack's new model files, those under a folder new inside it -
        no row under it - whose model files are exactly those of a folder
        gone from another pack the walk found: carried here, with their
        rows, unless this is a dry run. The topmost new folder is tried
        first, then each folder inside it, so a folder moved into a folder
        made for it is found too. Returns the paths carried and, for each
        folder, where it came from and where it is now."""
        folders_known = {str(parent) for path in known for parent in PurePosixPath(path).parents}
        groups: dict[str, list[str]] = {}
        for path in added:
            parts = PurePosixPath(path).parts[:-1]
            for depth in range(1, len(parts) + 1):
                folder = "/".join(parts[:depth])
                if folder not in folders_known:
                    groups.setdefault(folder, []).append(path)
                    break
        carried: set[str] = set()
        moves: list[tuple[FolderOut, str]] = []
        todo = list(groups.items())
        while todo:
            folder, paths = todo.pop()
            files = frozenset((path[len(folder) + 1 :], on_disk[path]) for path in paths)
            outs = [out for out in self._holding(files, pack["id"]) if out.key not in self._carried]
            if len(outs) > 1:
                olds = ", ".join(f"{Path(out.host['stl_out_path']).name}/{out.folder}" for out in outs)
                self.unclear.append(f"{Path(pack['stl_out_path']).name}/{folder} could be any of: {olds}")
                continue
            if not outs:
                inside: dict[str, list[str]] = {}
                for path in paths:
                    rest = PurePosixPath(path[len(folder) + 1 :]).parts
                    if len(rest) > 1:
                        inside.setdefault(f"{folder}/{rest[0]}", []).append(path)
                todo.extend(inside.items())
                continue
            out = outs[0]
            if not dry_run:
                try:
                    library_db.move_folder_into(
                        self._conn, host_id=out.host["id"], folder=out.folder, target_id=pack["id"], under=folder
                    )
                except library_db.PackConflictError as exc:
                    self.unclear.append(f"{Path(pack['stl_out_path']).name}/{folder} was not carried: {exc}")
                    continue
            self._carried.add(out.key)
            carried.update(paths)
            moves.append((out, folder))
        return carried, moves

    def _holding(self, files: ModelFiles, besides: int) -> list[FolderOut]:
        """The gone folders whose model files are `files`: among the rows
        held - a pack read earlier, whose content index has forgotten the
        folder's files already - and through the index for the rest."""
        found = {out.key: out for out in self.gone.holding(files, besides=besides)}
        for (pack_id, folder), _held in self._held.items():
            if pack_id != besides and (pack_id, folder) not in found:
                pack = self.gone.pack(pack_id)
                if pack is not None and self.gone.files_of(pack_id, folder) == files:
                    found[(pack_id, folder)] = FolderOut(pack, folder)
        return list(found.values())

    def finish(self, dry_run: bool) -> int:
        """The rows held that no pack took, deleted now that the walk is
        whole; how many. A folder back in its pack since keeps its rows:
        the walk can have been long, and the folder put back by hand."""
        deleted = 0
        for key, held in self._held.items():
            if key in self._carried or not self.gone.still_absent(held.pack_id, held.folder):
                continue
            if not dry_run:
                for path in held.paths:
                    library_db.delete_model(self._conn, held.pack_id, path)
            deleted += len(held.paths)
        self._held.clear()
        return deleted
