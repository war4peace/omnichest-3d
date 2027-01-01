"""What a restore leaves for an admin to do, and what it leaves for the
thumbnails.

A backup names folders as the installation it came from had them. On
another machine a library or a print folder may be at another path, and
no backup holds a printer's API key. So the first start after a restore
looks at each (`look`), and keeps a note of what it did not find. The
page *After the restore* (webui/routes_after_restore.py) shows the note
until nothing of it is left or an admin closes the page.

**A library that is not there is set aside**, as one an admin sets aside
is: it stays on the Libraries page with its packs, tags and marks, and
its path brings it back, now or a year later. One whose folder is at its
old path again when the server next starts comes back by itself while
the note is kept: the container was missing a mapping, and has it now.
Only a library that OMNICHEST_STL_OUT_PATH names is not set aside, since
library_folders.sync would bring it straight back: the page says that the
variable or the mapping has to change.

**The note is of one restore.** `begin` writes it into the restored
database before anything else opens it, over the note a backup may hold
of a restore of its own day.

**The new path is looked for** (`_Search`) in the folders the container
maps and in the folders in them: the one where most of a sample of the
packs, or of the prints, is. The page fills it in, and an admin uses it
or types another.

**The thumbnails of a *Library only* backup** come back shrunk from the
large pictures or drawn again, as chosen at the restore. That takes
hours, and a library may join days later, so the choice is kept for each
library until its turn has come (`thumbnails_owed`): after a restart in
the middle, and for a library that was not there at first.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from omnichest3d import library_db, library_folders, print_folders, share_address
from omnichest3d.config import Config

logger = logging.getLogger(__name__)

#: Where the note is kept (library_db.get_meta), and the thumbnails'.
NOTE = "after_restore"
THUMBNAILS = "thumbnails_after_restore"

#: How the thumbnails come back (database_restore says the same words).
SHRINK, DRAW = "shrink", "draw"

#: How many packs or prints a folder is asked for, spread over all of them.
_SAMPLE = 40
#: The most folders looked into in one mapped folder: a library's own
#: categories are among them, and no library is one of a thousand.
_MOST_FOLDERS = 300
#: How long the page may look for the new paths. A share that answers
#: slowly leaves a box empty, never the page unanswered.
_SEARCH_SECONDS = 5.0


# --- the note ---


def _read(conn: sqlite3.Connection, key: str) -> dict | None:
    kept = library_db.get_meta(conn, key)
    return json.loads(kept) if kept else None


def _write(conn: sqlite3.Connection, key: str, note: dict) -> None:
    library_db.set_meta(conn, key, json.dumps(note))


def begin(conn: sqlite3.Connection, thumbnails: str | None, *, name: str, taken: str | None) -> None:
    """The restored database's own note, made as it is put in place
    (database_restore.apply_pending) and finished by `look`, so that a
    start stopped in between is made good by the next. `name` and `taken`
    are what the page calls the backup by. `thumbnails` is how they come
    back, SHRINK or DRAW, or None for a backup that has them, whose own
    note of thumbnails still owed stays."""
    libraries = library_folders.folders(conn)
    _write(
        conn,
        NOTE,
        {
            "new": True,
            "name": name,
            "taken": taken,
            "libraries": [{"id": one.id, "path": str(one.path)} for one in libraries if one.set_aside_at is None],
        },
    )
    if thumbnails is not None:
        _write(conn, THUMBNAILS, {"how": thumbnails, "libraries": [one.id for one in libraries]})


def look(conn: sqlite3.Connection, config: Config) -> None:
    """At each start, once every library was looked at
    (library_folders.look_at_every_library): the first after a restore
    finds what is left to do; a later one brings back the libraries that
    are at their old path again."""
    note = _read(conn, NOTE)
    if note is None:
        return
    if note.pop("new", False):
        _first_look(conn, config, note)
    else:
        _bring_back(conn, note)


def _first_look(conn: sqlite3.Connection, config: Config, note: dict) -> None:
    by_variable = {str(path) for path in config.library_paths}
    missing, not_there = [], []
    for was in note["libraries"]:
        library = library_folders.folder(conn, was["id"])
        if library is None:
            continue
        if library.set_aside_at is not None:  # by sync: the variable names it no longer
            missing.append(was)
        elif str(library.path) in by_variable:
            if library.unavailable_since is not None:
                missing.append(was)
        elif library.unavailable_since is not None or not _packs_there(conn, library):
            missing.append(was)
            not_there.append(library)
    if not_there:
        library_db.set_library_folders_aside(conn, [library.id for library in not_there])
        for library in not_there:
            logger.warning("the library %s is not at %s and is set aside", library.label, library.path)
    note["libraries"] = missing
    note["print_folders"] = [
        {"path": str(folder), "now": None}
        for folder in print_folders.named(config, conn)
        if not print_folders.is_there(conn, folder)
    ]
    note["printers"] = [printer["id"] for printer in library_db.list_printers(conn) if _needs_its_key(printer)]
    if note["libraries"] or note["print_folders"] or note["printers"]:
        _write(conn, NOTE, note)
    else:
        library_db.forget_meta(conn, NOTE)


def _bring_back(conn: sqlite3.Connection, note: dict) -> None:
    for was in note["libraries"]:
        library = library_folders.folder(conn, was["id"])
        if library is None or library.set_aside_at is None or str(library.path) != was["path"]:
            continue
        if library.path.is_dir() and _packs_there(conn, library):
            library_db.bring_library_folders_back(conn, [library.id])
            library = library_folders.folder(conn, library.id)
            library_folders.remember(conn, library, library_folders.state(conn, library))
            logger.info("the library %s is at %s again and is back", library.label, library.path)


def _packs_there(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> bool:
    """Whether any pack of the library is in its folder: another share may
    be mapped at the old path. One that holds no pack has none to miss."""
    packs = library_folders.below(library.path, library_db.pack_paths_in_library_folder(conn, library.id))
    return not packs or library_folders.holds_one_of(library.path, packs)


def _needs_its_key(printer: sqlite3.Row) -> bool:
    return printer["status"] == library_db.IN_USE and library_db.moonraker_key_left_out(printer)


def print_folder_moved(conn: sqlite3.Connection, old: str, new: Path) -> None:
    note = _read(conn, NOTE)
    if note is None:
        return
    for was in note.get("print_folders", []):
        if was["path"] == old:
            was["now"] = str(new)
    _write(conn, NOTE, note)


def close(conn: sqlite3.Connection) -> None:
    library_db.forget_meta(conn, NOTE)


# --- what is left of it ---


@dataclass(frozen=True)
class Library:
    id: int
    label: str
    packs: int
    old: str
    #: Where it is now, or None while it is not there.
    now: str | None
    suggested: str = ""
    #: OMNICHEST_STL_OUT_PATH names its old path, so no path is set here.
    by_variable: bool = False


@dataclass(frozen=True)
class PrintFolder:
    #: Its place in the note, from 1, which the page's addresses name it by.
    number: int
    prints: int
    old: str
    now: str | None
    suggested: str = ""


@dataclass(frozen=True)
class Printer:
    id: int
    name: str
    done: bool


@dataclass(frozen=True)
class Left:
    #: The backup: its name, and when it was made, when it says.
    name: str
    taken: str | None
    libraries: list[Library]
    print_folders: list[PrintFolder]
    printers: list[Printer]

    @property
    def anything(self) -> bool:
        return (
            any(one.now is None for one in self.libraries)
            or any(one.now is None for one in self.print_folders)
            or any(not one.done for one in self.printers)
        )


def left(conn: sqlite3.Connection, config: Config, *, suggest: bool = False) -> Left | None:
    """What the note names, each done or not: None when there is no note.
    What was removed since, a library, a print folder or a printer, is not
    listed. `suggest` looks for the new paths, which reads the shares."""
    note = _read(conn, NOTE)
    if note is None or note.get("new"):
        return None
    search = _Search(conn, config) if suggest else None
    libraries = []
    for was in note["libraries"]:
        library = library_folders.folder(conn, was["id"])
        if library is None or library.forgotten_at is not None:
            continue
        aside = library.set_aside_at is not None
        by_variable = (
            not aside
            and library.origin == library_db.ORIGIN_ENVIRONMENT
            and str(library.path) == was["path"]
            and library.unavailable_since is not None
        )
        libraries.append(
            Library(
                id=library.id,
                label=library.label,
                packs=library_db.pack_count_in_library_folder(conn, library.id),
                old=was["path"],
                now=None if aside or by_variable else str(library.path),
                suggested=search.for_library(library) if search is not None and aside else "",
                by_variable=by_variable,
            )
        )
    named = {str(folder) for folder in print_folders.named(config, conn)}
    folders = []
    for number, was in enumerate(note["print_folders"], start=1):
        now = was["now"]
        if now is None and was["path"] in named and print_folders.is_there(conn, Path(was["path"])):
            now = was["path"]
        if (now or was["path"]) not in named:
            continue
        prints = library_db.print_paths_under(conn, now or was["path"])
        folders.append(
            PrintFolder(
                number=number,
                prints=len(prints),
                old=was["path"],
                now=now,
                suggested=search.for_prints(Path(was["path"]), prints) if search is not None and now is None else "",
            )
        )
    by_id = {printer["id"]: printer for printer in library_db.list_printers(conn)}
    printers = [
        Printer(id=one, name=by_id[one]["name"], done=not library_db.moonraker_key_left_out(by_id[one]))
        for one in note["printers"]
        if one in by_id and by_id[one]["status"] == library_db.IN_USE
    ]
    return Left(
        name=note["name"], taken=note["taken"], libraries=libraries, print_folders=folders, printers=printers
    )


def anything_left(conn: sqlite3.Connection, config: Config) -> bool:
    now = left(conn, config)
    return now is not None and now.anything


def is_open(conn: sqlite3.Connection, config: Config) -> bool:
    """Whether an admin who signs in is shown the page. With nothing left
    to do the note goes, and the page with it."""
    now = left(conn, config)
    if now is None:
        return False
    if not now.anything:
        close(conn)
        return False
    return True


# --- the new paths ---


class _Search:
    """The folders a library or a print folder may be at now, listed once
    for one page."""

    def __init__(self, conn: sqlite3.Connection, config: Config) -> None:
        self._conn, self._config = conn, config
        self._until = time.monotonic() + _SEARCH_SECONDS

    @cached_property
    def _mapped(self) -> list[Path]:
        folders = [Path(point) for point in share_address.mapped_folders()]
        return [one for folder in folders for one in (folder, *_folders_in(folder))]

    def _near(self, old: Path) -> Iterator[Path]:
        """Its old path, what is beside it, and what is mapped."""
        yield old
        above = old.parent
        while not above.is_dir() and above != above.parent:
            above = above.parent
        if above != above.parent:
            yield from _folders_in(above)
        yield from self._mapped

    def _found(self, old: Path, wanted: list[str], free) -> str:
        sample = _spread(wanted)
        best, most = "", len(sample) // 2
        seen: set[Path] = set()
        for folder in self._near(old):
            if time.monotonic() > self._until:
                break
            if folder in seen:
                continue
            seen.add(folder)
            there = _how_many(folder, sample)
            if there > most and free(folder):
                best, most = str(folder), there
        return best

    def for_library(self, library: library_folders.LibraryFolder) -> str:
        packs = library_folders.below(
            library.path, library_db.pack_paths_in_library_folder(self._conn, library.id)
        )

        def free(folder: Path) -> bool:
            try:
                library_folders.new_place(self._conn, self._config, library, str(folder))
            except library_folders.LibraryRefused:
                return False
            return True

        return self._found(library.path, packs, free)

    def for_prints(self, old: Path, prints: list[str]) -> str:
        def free(folder: Path) -> bool:
            try:
                print_folders.checked(self._conn, self._config, str(folder), moving=old)
            except print_folders.PrintFolderRefused:
                return False
            return True

        return self._found(old, library_folders.below(old, prints), free)


def _folders_in(folder: Path) -> list[Path]:
    found = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                found.append(folder / entry.name)
                if len(found) == _MOST_FOLDERS:
                    break
    except OSError:
        return found
    return sorted(found)


def _spread(paths: Sequence[str]) -> list[str]:
    if len(paths) <= _SAMPLE:
        return list(paths)
    return [paths[n * len(paths) // _SAMPLE] for n in range(_SAMPLE)]


def _how_many(folder: Path, sample: list[str]) -> int:
    """How many of `sample` are in `folder`: none, without asking for each,
    when the first few are not."""
    if not library_folders.holds_one_of(folder, sample):
        return 0
    return sum(os.path.lexists(folder / path) for path in sample)


# --- the thumbnails ---


def thumbnails_owed(conn: sqlite3.Connection) -> tuple[str | None, set[int]]:
    """How the thumbnails come back after a restore, and the libraries
    whose turn has not come; None and none when nothing is owed."""
    note = _read(conn, THUMBNAILS)
    return (note["how"], set(note["libraries"])) if note else (None, set())


def thumbnails_back(conn: sqlite3.Connection, folder_id: int) -> None:
    """The library's turn has come: all its large pictures were shrunk, or
    its drawing began. The last one, and those removed since, end it."""
    how, owed = thumbnails_owed(conn)
    if folder_id not in owed:
        return
    still = sorted(owed & {one.id for one in library_folders.folders(conn)} - {folder_id})
    if still:
        _write(conn, THUMBNAILS, {"how": how, "libraries": still})
    else:
        library_db.forget_meta(conn, THUMBNAILS)


def thumbnails_can_start(conn: sqlite3.Connection) -> bool:
    """Whether a library whose thumbnails a restore still owes is there,
    and an admin has not paused them."""
    _how, owed = thumbnails_owed(conn)
    return bool(owed) and any(
        one.id in owed and one.unavailable_since is None for one in library_folders.to_render(conn)
    )
