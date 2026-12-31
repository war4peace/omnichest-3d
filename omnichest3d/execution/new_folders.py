"""Folders on a share that are no pack to the tool yet, made packs on
their own: those ticked in the pop-up that renamed or merged their
category (architecture.md, "The Categories page").

Each is read as *Refresh library* reads one, by the same code. The
library is walked, and of what is new only these are taken
(reconcile.reconcile_library's `only`), so a pack or a folder moved here
by hand is recognised and keeps what a person gave it. Then each is
indexed and given its cover as a pack's *Read again* does
(reconcile.read_pack_again), and its print files are read. The caller
hands the thumbnails on.

Nothing is written down: a folder a restart left unread is a folder the
tool has not read yet, as it was.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import library_db, library_folders, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import print_archive, reconcile
from omnichest3d.execution.category_folders import listed
from omnichest3d.naming.marketing_strings import load_with_override

logger = logging.getLogger(__name__)

LATER = "Refresh library on the Libraries page"


@dataclass(frozen=True)
class NewFolder:
    """A folder to make a pack, where it is now."""

    folder_id: int
    path: Path
    #: Its old category's name, kept as a tag.
    tag: str | None = None
    #: Its name is one the pop-up gave it, so the naming rules leave it.
    longer: bool = False


@dataclass(frozen=True)
class InLibrary:
    """The folders added to one library."""

    folder_id: int
    label: str
    #: Each pack's id and name.
    packs: tuple[tuple[int, str], ...]
    #: What was said of their thumbnails.
    drawing: str = ""

    def line(self) -> str:
        return f"Added {named([name for _id, name in self.packs])} to “{self.label}”. {self.drawing}".rstrip()


@dataclass(frozen=True)
class Added:
    libraries: tuple[InLibrary, ...] = ()
    #: A sentence for each thing that did not go as asked.
    notes: tuple[str, ...] = ()

    def lines(self) -> list[str]:
        return [*(one.line() for one in self.libraries), *self.notes]


def named(names: Sequence[str], what: str = "pack") -> str:
    """The names, or how many past four."""
    return listed([f"“{name}”" for name in names]) if len(names) <= 4 else f"{len(names):,} {what}s"


def add(
    conn: sqlite3.Connection,
    config: Config,
    folders: Sequence[NewFolder],
    *,
    user_id: int | None = None,
    cancel: threading.Event | None = None,
    reached: int = 0,
    total: int = 0,
    on_progress: Callable[[int, int], None] | None = None,
    adopted: Callable[[], None] = lambda: None,
) -> Added:
    """Make each of `folders` a pack. The caller holds its library, and
    has `reached` so much of its own `total`, these included. `cancel`
    stops at once, within a folder too: one read in part is a pack
    already, and the library's next reading reads the rest. `adopted` is
    called once those of a library are packs, before their files are read."""
    if not folders:
        return Added()
    marketing_db = load_with_override(config.config_path)
    prefer_video = settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
    by_library: dict[int, list[NewFolder]] = defaultdict(list)
    for folder in folders:
        by_library[folder.folder_id].append(folder)

    libraries: list[InLibrary] = []
    failed: list[str] = []
    unread: list[str] = []
    in_part: list[str] = []
    done: list[Path] = []
    for folder_id, here in by_library.items():
        _read(config, folder_id, here, cancel)
        adopted()
        packs: list[tuple[int, str]] = []
        for folder in here:
            pack = library_db.find_pack_by_stl_out_path(conn, str(folder.path))
            if pack is None:
                (unread if is_cancelled(cancel) else failed).append(folder.path.name)
                continue
            packs.append((pack["id"], folder.path.name))
            done.append(folder.path)
            try:
                if folder.longer:
                    library_db.choose_pack_name(conn, pack["id"], folder.path.name)
                if folder.tag is not None:
                    library_db.add_tag_to_packs(conn, [pack["id"]], folder.tag, user_id=user_id)
                reading = reconcile.read_pack_again(
                    conn, pack["id"], marketing_db, prefer_video=prefer_video, cancel=cancel
                )
                if reading.cut_short:
                    in_part.append(folder.path.name)
                logger.info("added %s: %s", folder.path, reading.summary())
            except Exception:  # noqa: BLE001 - it is a pack, and the library's next reading reads the rest
                logger.exception("could not read all of %s", folder.path)
                in_part.append(folder.path.name)
            reached += 1
            if on_progress is not None:
                on_progress(reached, total)
        if packs:
            library = library_folders.folder(conn, folder_id)
            libraries.append(InLibrary(folder_id, library.label if library is not None else "", tuple(packs)))
    read_prints(config, done, cancel)

    notes: list[str] = []
    if failed:
        notes.append(f"{named(failed, 'folder')} could not be added. The Logs page says why.")
    if unread:
        one = len(unread) == 1
        notes.append(
            f"{named(unread, 'folder')} {'is' if one else 'are'} not in the library yet. "
            f"{LATER} adds {'it' if one else 'them'}."
        )
    if in_part:
        notes.append(f"Not all of {named(in_part)} was read. {LATER} reads the rest.")
    return Added(tuple(libraries), tuple(notes))


def _read(config: Config, folder_id: int, folders: Sequence[NewFolder], cancel: threading.Event | None) -> None:
    """The folders' rows, from a walk of their library. What it says of
    them goes to the log."""
    if is_cancelled(cancel):
        return
    try:
        result = reconcile.reconcile_library(
            config, cancel=cancel, folder_id=folder_id, only={str(folder.path) for folder in folders}
        )
    except Exception:  # noqa: BLE001 - the packs have moved, whatever this does
        logger.exception("could not read the folders not in library %s yet", folder_id)
        return
    for line in (*result.failures, *result.conflicts, *result.skipped, *result.unavailable, *result.moves_unclear):
        logger.warning("adding folders to the library: %s", line)


def read_prints(config: Config, folders: Sequence[Path], cancel: threading.Event | None) -> None:
    """Their print files, as a refresh reads those of its library."""
    if not folders or is_cancelled(cancel):
        return
    try:
        files, unlistable = print_archive.print_files_in_packs(config, folders)
        if files:
            print_archive.read_print_files(config, files, unlistable=unlistable, cancel=cancel)
    except Exception:  # noqa: BLE001 - the print archive's next scan reads them
        logger.exception("could not read the print files of the folders added")
