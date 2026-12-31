"""What a move of packs to another library would do, worked out before anything
moves: which packs go where, which need another name there, which stay and why,
and whether the library has room for them.

The pop-up of *Move to library…* shows it, and asks again when it is pressed.
The mover (execution/move_packs.py) looks at each pack again at its turn, which
can be days later, and says the same of what changed: the sentences are its.

A name is taken by a pack in the other library, by a folder there that the tool
has not read yet, by a pack that a move in the line brings there, and by another
pack of the selection. Such a pack is offered a name with its library added,
*Dragon Vase (Models)*, which can be typed over, or can be left out.

Where whole categories move (execution/category_moves.py), so do the folders in
them that are no packs yet. A plan treats such a folder as a pack that has no
number: the move makes it a pack before it moves the first one.

The shares can take seconds to list one category's folder for the first time,
and are asked about every pack, so a plan tells who waits for it how far it is
(`Step`).
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_moves, move_packs, move_room
from omnichest3d.execution.category_folders import fold, is_folder
from omnichest3d.library_db import FolderToRead
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.naming.windows import WINDOWS_FORBIDDEN_CHARACTERS

#: How many packs or categories the share is asked about at once: each question
#: is a round trip on a network share.
_AT_ONCE = 16

_One = TypeVar("_One")
_Answer = TypeVar("_Answer")

MoveRefused = library_moves.MoveRefused

#: What a pack is called in a plan and in the pop-up's form: its number, or for
#: a folder that is no pack yet a word made of its path.
Key = int | str


@dataclass(frozen=True)
class Step:
    """How far a plan is."""

    #: What it looks at, and the same in words for one alone, which has no
    #: count to show.
    looks_at: str
    alone: str
    done: int
    total: int

    @property
    def words(self) -> str:
        return self.alone if self.total == 1 else f"{self.looks_at}: {self.done:,}/{self.total:,}"

    @property
    def percent(self) -> int | None:
        return None if self.total == 1 else 100 * self.done // self.total


#: Told of each step. One that raises ends the plan there.
Report = Callable[[Step], None]


def each(
    report: Report, them: Sequence[_One], ask: Callable[[_One], _Answer], looks_at: str, alone: str
) -> list[_Answer]:
    """What the share answers of each, many asked at once. Once a report
    raises, nothing more is asked."""
    answers: list[_Answer] = []
    pool = ThreadPoolExecutor(_AT_ONCE, thread_name_prefix="move-plan")
    try:
        if them:
            report(Step(looks_at, alone, 0, len(them)))
        for answer in pool.map(ask, them):
            answers.append(answer)
            report(Step(looks_at, alone, len(answers), len(them)))
    finally:
        pool.shutdown(cancel_futures=True)
    return answers


@dataclass(frozen=True)
class UnreadFolder:
    """A folder of a category that is no pack to the tool yet."""

    folder_id: int
    path: Path

    @property
    def key(self) -> str:
        """A word for it that a form can carry, whatever is in its name."""
        return "folder-" + hashlib.sha256(os.fsencode(self.path)).hexdigest()[:16]


@dataclass(frozen=True)
class _Pack:
    """What a plan has to know of a pack, or of a folder that is none yet
    (`pack_id` None)."""

    key: Key
    pack_id: int | None
    #: As its page shows it; the folder's own name is that of `path`.
    shown: str
    path: Path
    folder_id: int | None
    category: str | None

    @property
    def name(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class Going:
    """A pack that moves, or a folder that is no pack yet (`pack_id` None)."""

    key: Key
    pack_id: int | None
    path: Path
    name: str
    from_folder_id: int
    library: str
    from_category: str
    #: Its category's folder in the other library, as that library spells it.
    category: str
    #: Its name there.
    new_name: str
    size_bytes: int


@dataclass(frozen=True)
class Clash:
    """A pack whose name is taken where it goes, and the box that says what
    becomes of it."""

    key: Key
    name: str
    library: str
    category: str
    #: What its box holds, and what the tool proposed for it.
    typed: str
    proposed: str
    left_out: bool = False
    #: Whether it holds the same files as the pack that has its name; None
    #: where the tool has not read the files of one of them.
    same_files: bool | None = None
    #: Why it cannot have the name in the box, in a sentence.
    refused: str | None = None


@dataclass(frozen=True)
class Stays:
    key: Key
    name: str
    library: str
    why: str


@dataclass(frozen=True)
class Plan:
    to: LibraryFolder
    #: The category chosen for all the packs; None where each keeps its own.
    category: str | None
    going: tuple[Going, ...]
    clashes: tuple[Clash, ...]
    stays: tuple[Stays, ...]
    #: The category folders that the move makes.
    new_categories: tuple[str, ...]
    room: move_room.Room
    #: How many moves are in the line ahead of it.
    ahead: int

    @property
    def size_bytes(self) -> int:
        return sum(pack.size_bytes for pack in self.going)

    @property
    def refused_names(self) -> tuple[Clash, ...]:
        return tuple(clash for clash in self.clashes if clash.refused and not clash.left_out)

    @property
    def can_go(self) -> bool:
        return bool(self.going) and not self.refused_names and not self.room.missing

    @property
    def packs(self) -> list[tuple[int, str | None]]:
        """What the move is asked for with: each pack, and its new name if it
        gets one."""
        return [
            (pack.pack_id, pack.new_name if pack.new_name != pack.name else None)
            for pack in self.going
            if pack.pack_id is not None
        ]

    @property
    def to_read(self) -> list[FolderToRead]:
        """And each folder that is no pack yet."""
        return [
            FolderToRead(
                path=str(pack.path),
                from_folder_id=pack.from_folder_id,
                from_category=pack.from_category,
                new_name=pack.new_name if pack.new_name != pack.name else None,
                size_bytes=pack.size_bytes,
            )
            for pack in self.going
            if pack.pack_id is None
        ]


def destinations(conn: sqlite3.Connection) -> tuple[list[LibraryFolder], list[str]]:
    """The libraries that packs can be moved to, by their labels, and a
    sentence for each other one that is in use. One that is set aside is in
    use by nobody."""
    usable, refusals = [], []
    for library in sorted(library_folders.folders(conn), key=lambda one: one.label.casefold()):
        if library.set_aside_at is not None or library.forgotten_at is not None:
            continue
        refused = move_packs.cannot_take(conn, library)
        if refused is None:
            usable.append(library)
        else:
            refusals.append(refused)
    return usable, refusals


def several_libraries(conn: sqlite3.Connection) -> bool:
    """Whether there is another library to move a pack to: what the button
    is there for."""
    return sum(library.set_aside_at is None for library in library_folders.folders(conn)) > 1


def plan_move(
    conn: sqlite3.Connection,
    config: Config,
    pack_ids: Collection[int],
    to: LibraryFolder,
    *,
    category: str | None = None,
    folders: Sequence[UnreadFolder] = (),
    names: Mapping[Key, str] | None = None,
    left_out: Collection[Key] = (),
    report: Report = lambda step: None,
) -> Plan:
    """`folders` are those that are no packs yet. `names` are those typed for
    packs whose names are taken; `left_out` are the packs whose box is
    unchecked. Raises MoveRefused, with a sentence, where the library or the
    category cannot be had."""
    refused = move_packs.cannot_take(conn, to)
    if refused is not None:
        raise MoveRefused(refused)
    if category is not None:
        category = library_moves.refuse_bad_component(category, what="category name")
        library_moves.refuse_unsorted(category)
    try:
        return _Planner(conn, config, to, category, names or {}, left_out, report).plan(pack_ids, folders)
    except OSError as exc:
        raise MoveRefused(f"“{to.label}” cannot be read: {exc.strerror}.") from exc


class _Planner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        to: LibraryFolder,
        category: str | None,
        names: Mapping[Key, str],
        left_out: Collection[Key],
        report: Report,
    ) -> None:
        self._conn = conn
        self._config = config
        self._to = to
        self._category = category
        self._names = names
        self._left_out = frozenset(left_out)
        self._report = report
        self._libraries = {library.id: library for library in library_folders.folders(conn)}
        #: Why nothing in a library can be moved, asked once for each.
        self._refusals: dict[int, str | None] = {}
        self._there = os.listdir(to.path)
        #: The folder of each category in the other library, what is in it on
        #: the disk, and the names that are taken there, folded, with the pack
        #: that has one.
        self._folders: dict[str, Path] = {}
        self._listed: dict[Path, list[str]] = {}
        self._taken: dict[Path, dict[str, int | None]] = {}
        self._in_line = library_db.packs_in_line(conn)

    def plan(self, pack_ids: Collection[int], folders: Sequence[UnreadFolder]) -> Plan:
        rows = library_db.selected_pack_rows(self._conn, list(pack_ids))
        sizes: dict[Key, int] = {**library_db.sizes_of_packs(self._conn, [row["id"] for row in rows])}
        them = [
            _Pack(
                row["id"], row["id"], row["display_name"], Path(row["stl_out_path"]), row["folder_id"], row["category"]
            )
            for row in rows
        ]
        them += [
            _Pack(one.key, None, one.path.name, one.path, one.folder_id, one.path.parent.name) for one in folders
        ]
        waiting: dict[Key | None, int] = {pack.pack_id: pack.to_folder_id for pack in self._in_line}
        waiting |= {pack.to_read: pack.to_folder_id for pack in self._in_line if pack.to_read is not None}
        stays: list[Stays] = []
        may_go: list[_Pack] = []
        for pack in them:
            why = self._stays(pack, waiting)
            if why is None:
                may_go.append(pack)
            else:
                stays.append(Stays(pack.key, pack.shown, self._label(pack), why))
        on_disk = each(self._report, may_go, self._on_disk, "Checking packs", "Checking the pack…")
        self._list(dict.fromkeys(self._target(pack) for pack, why in zip(may_go, on_disk, strict=True) if not why))
        going: list[Going] = []
        clashes: list[Clash] = []
        named: list[_Pack] = []
        unread = [pack for pack, why in zip(may_go, on_disk, strict=True) if why is None and pack.pack_id is None]
        measured = each(
            self._report,
            unread,
            lambda pack: _size_on_disk(pack.path),
            "Checking folders that are not in the library yet",
            "Checking the folder…",
        )
        sizes |= {pack.key: size for pack, size in zip(unread, measured, strict=True)}
        for pack, why in zip(may_go, on_disk, strict=True):
            if why is not None:
                stays.append(Stays(pack.key, pack.shown, self._label(pack), why))
                continue
            folder = self._target(pack)
            taken = self._names_in(folder)
            if fold(pack.name) in taken:
                named.append(pack)
                continue
            taken[fold(pack.name)] = pack.pack_id
            going.append(self._going(pack, folder, pack.name, sizes))
        # Once every pack that keeps its name has it: a name typed for one of
        # these then never takes another's, and no box comes or goes with it.
        for done, pack in enumerate(named):
            self._report(Step("Comparing packs with the same name", "Comparing the packs…", done, len(named)))
            folder = self._target(pack)
            clash = self._clash(pack, folder)
            clashes.append(clash)
            if not clash.left_out and not clash.refused:
                self._names_in(folder)[fold(clash.typed)] = pack.pack_id
                going.append(self._going(pack, folder, clash.typed, sizes))
        going.sort(key=lambda pack: pack.name.casefold())
        new = sorted({pack.category for pack in going if pack.category not in self._there}, key=str.casefold)
        return Plan(
            to=self._to,
            category=self._category,
            going=tuple(going),
            clashes=tuple(clashes),
            stays=tuple(sorted(stays, key=lambda one: (one.why, one.name.casefold()))),
            new_categories=tuple(new),
            room=self._room([(pack.from_folder_id, pack.size_bytes) for pack in going]),
            ahead=len(library_db.pack_moves_in_line(self._conn)),
        )

    def _list(self, folders: Collection[Path]) -> None:
        """What is in the categories that the packs go to. The first look at a
        folder of thousands of packs takes seconds on a network share."""
        there = [folder for folder in folders if folder.name in self._there]
        alone = f"Checking the category “{there[0].name}” in “{self._to.label}”…" if there else ""
        names = each(self._report, there, os.listdir, f"Checking categories in “{self._to.label}”", alone)
        self._listed = dict(zip(there, names, strict=True))

    def _label(self, pack: _Pack) -> str:
        library = self._libraries.get(pack.folder_id)
        return library.label if library is not None else ""

    # --- which packs stay ---

    def _stays(self, pack: _Pack, waiting: Mapping[Key | None, int]) -> str | None:
        """Why a pack stays, by what the database knows."""
        origin = self._libraries.get(pack.folder_id)
        if origin is None:
            return "The pack is in no library."
        if origin.id == self._to.id:
            return f"The pack is in “{self._to.label}” already."
        in_line = waiting.get(str(pack.path) if pack.pack_id is None else pack.pack_id)
        if in_line is not None:
            return f"Another move takes the pack to “{self._libraries[in_line].label}” already."
        if origin.id not in self._refusals:
            self._refusals[origin.id] = move_packs.cannot_give(self._conn, origin)
        if self._refusals[origin.id] is not None:
            return self._refusals[origin.id]
        if self._category is None and move_packs.has_no_category(pack.category):
            return move_packs.NO_CATEGORY
        return None

    def _on_disk(self, pack: _Pack) -> str | None:
        """Why a pack stays, by what the share says. The folders inside the
        pack are asked about at its turn."""
        if not is_folder(pack.path):
            return move_packs.NOT_ON_DISK
        return move_packs.cannot_delete(self._libraries[pack.folder_id], pack.path)

    # --- where a pack goes, and under which name ---

    def _target(self, pack: _Pack) -> Path:
        """The category's folder that it goes to."""
        return self._folder(self._category or pack.category)

    def _going(self, pack: _Pack, folder: Path, new_name: str, sizes: Mapping[Key, int]) -> Going:
        return Going(
            key=pack.key,
            pack_id=pack.pack_id,
            path=pack.path,
            name=pack.name,
            from_folder_id=pack.folder_id,
            library=self._label(pack),
            from_category=pack.category,
            category=folder.name,
            new_name=new_name,
            size_bytes=sizes[pack.key],
        )

    def _clash(self, pack: _Pack, folder: Path) -> Clash:
        taken = self._names_in(folder)
        proposed = _proposal(pack.name, self._label(pack), taken)
        typed = self._names.get(pack.key, proposed)
        refused = None
        try:
            typed = library_moves.refuse_bad_component(typed, what="pack name")
        except MoveRefused as why:
            said = str(why)
            refused = said[:1].upper() + said[1:] + "."
        else:
            if fold(typed) in taken:
                refused = move_packs.name_taken(self._to, folder.name, typed)
        return Clash(
            key=pack.key,
            name=pack.name,
            library=self._label(pack),
            category=folder.name,
            typed=typed,
            proposed=proposed,
            left_out=pack.key in self._left_out,
            same_files=self._same_files(pack.pack_id, taken[fold(pack.name)]),
            refused=refused,
        )

    def _folder(self, category: str) -> Path:
        if category not in self._folders:
            self._folders[category] = move_packs.category_folder(self._to.path, category, self._there)
        return self._folders[category]

    def _names_in(self, folder: Path) -> dict[str, int | None]:
        if folder not in self._taken:
            taken: dict[str, int | None] = {fold(name): None for name in self._listed.get(folder, ())}
            for pack in self._in_line:
                if pack.to_folder_id == self._to.id and pack.category and self._folder(pack.category) == folder:
                    taken[fold(pack.name)] = pack.pack_id
            for name, pack_id in library_db.packs_below(self._conn, str(folder)).items():
                taken[fold(name)] = pack_id
            self._taken[folder] = taken
        return self._taken[folder]

    def _same_files(self, pack_id: int | None, other_id: int | None) -> bool | None:
        if pack_id is None or other_id is None:
            return None
        one, other = (sorted(f.sha256 for f in library_db.pack_files(self._conn, i)) for i in (pack_id, other_id))
        return one == other if one and other else None

    # --- the room for them ---

    def _room(self, sizes: Sequence[move_room.Size]) -> move_room.Room:
        ahead = [
            (move.to_folder_id, library_db.sizes_to_move(self._conn, move.id))
            for move in library_db.pack_moves_in_line(self._conn)
        ]
        paths = {library.id: library.path for library in self._libraries.values()}
        return move_room.room(self._config, paths, self._to.id, sizes, ahead)


def _size_on_disk(folder: Path) -> int:
    """How large a folder that is no pack yet is. What cannot be asked counts
    as nothing here, and is found at the folder's turn."""
    size = 0
    for base, _folders, names in os.walk(folder):
        for name in names:
            try:
                size += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return size


def _proposal(name: str, label: str, taken: Collection[str]) -> str:
    """*Dragon Vase (Models)*, or *Dragon Vase (Models 2)* where that is
    taken too. A library's label can hold what a folder's name cannot."""
    label = "".join("-" if c == "/" or c in WINDOWS_FORBIDDEN_CHARACTERS else c for c in label).strip() or "2"
    number = 1
    while True:
        added = f" ({label})" if number == 1 else f" ({label} {number})"
        room = library_moves.MAX_COMPONENT_BYTES - len(added.encode())
        proposed = name.encode()[: max(room, 1)].decode(errors="ignore").rstrip() + added
        if fold(proposed) not in taken:
            return proposed
        number += 1
