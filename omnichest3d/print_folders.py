"""The print folders: where the print files are read from.

A list on Admin -> Settings, in its Printers section, saved as the setting
PRINT_FOLDERS, which starts from OMNICHEST_PRINT_ARCHIVE_PATHS as every setting
there starts from its variable. With none listed, the print files are the
libraries' own, as they always were with the variable unset.

The Prints page lists the prints under the folders in force (roots). A
change can take some off it: a folder removed, or the first one added
when until then the libraries were read. What a change takes is said
before it is made (leaving), and goes with it (change): rows that stayed
would be read again by nothing, and a file deleted since would never
leave the page. A person's links to models go with them, and no reading
of the file brings those back, so the pop-up counts them.
"""

from __future__ import annotations

import os
import sqlite3
import zlib
from pathlib import Path

from omnichest3d import library_db, library_folders, settings, share_address
from omnichest3d.config import Config
from omnichest3d.library_db import handover


class PrintFolderRefused(ValueError):
    """A folder the list will not take, with the reason in the message,
    shown under the box it was typed into."""


def named(config: Config, conn: sqlite3.Connection) -> tuple[Path, ...]:
    """The print folders in force: the list as saved on the Settings page,
    or as OMNICHEST_PRINT_ARCHIVE_PATHS gives it until the list is changed."""
    return settings.current(settings.PRINT_FOLDERS, config, conn).value


def roots(config: Config, conn: sqlite3.Connection, folders: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """The folders whose print files are the Prints page's: the print
    folders (`folders`, or those in force), or with none, every library.
    A library set aside counts: its prints wait for it, as its packs do."""
    folders = named(config, conn) if folders is None else folders
    return folders or tuple(library.path for library in library_folders.folders(conn))


def checked(conn: sqlite3.Connection, config: Config, text: str, *, moving: Path | None = None) -> Path:
    """The folder typed or browsed to, normalized, once it can be a print
    folder: there, a folder, listable, in a folder the container maps, and
    neither one of the list nor inside or holding one. PrintFolderRefused
    with the sentence otherwise. `moving` is one of the list whose new path
    this is, so not counted (move)."""
    typed = str(text).strip()
    if not typed:
        raise PrintFolderRefused("Type the folder's path inside the container, such as /prints.")
    if not typed.startswith("/"):
        raise PrintFolderRefused(f"{typed} is not a path inside the container: it starts with /.")
    path = Path(os.path.normpath(typed))
    if path == Path("/"):
        raise PrintFolderRefused("The whole container cannot be a print folder.")
    try:
        if not path.exists():
            raise PrintFolderRefused(
                f"There is no folder at {path} inside the container. Map the folder in the container's "
                "settings first, then add the path it has inside the container."
            )
        if not path.is_dir():
            raise PrintFolderRefused(f"{path} is a file, not a folder.")
        with os.scandir(path) as entries:
            next(entries, None)
    except OSError as e:
        raise PrintFolderRefused(f"{path} cannot be listed: {e.strerror or e}.") from None
    if share_address.inside_no_mapping(path):
        raise PrintFolderRefused(library_folders.NOT_MAPPED.format(path=path))
    for folder in named(config, conn):
        if folder == moving:
            continue
        if path == folder:
            raise PrintFolderRefused(f"{path} is already a print folder.")
        if path.is_relative_to(folder):
            raise PrintFolderRefused(f"{path} is inside the print folder {folder}.")
        if folder.is_relative_to(path):
            raise PrintFolderRefused(f"{path} holds the print folder {folder}.")
    return path


def leaving(conn: sqlite3.Connection, config: Config, folders: tuple[Path, ...]) -> list[sqlite3.Row]:
    """The prints a change to `folders` takes off the Prints page: those
    under none of the folders then in force (roots)."""
    return library_db.print_jobs_outside(conn, [str(root) for root in roots(config, conn, folders)])


def change(conn: sqlite3.Connection, config: Config, folders: tuple[Path, ...], *, user_id: int | None) -> int:
    """Save `folders` as the print folders, and take off the Prints page
    what that leaves out (leaving), which its pop-up has said. Returns how
    many prints went."""
    gone = leaving(conn, config, folders)
    library_db.set_setting(
        conn, settings.PRINT_FOLDERS.key, settings.PRINT_FOLDERS.text(folders), user_id=user_id
    )
    return library_db.delete_print_jobs(conn, [row["id"] for row in gone])


def is_there(conn: sqlite3.Connection, folder: Path) -> bool:
    """Whether a print folder is there, and does not list nothing while
    prints are recorded in it, as a share that is not mounted does."""
    try:
        with os.scandir(folder) as entries:
            if next(entries, None) is not None:
                return True
    except OSError:
        return False
    return not library_db.print_paths_under(conn, str(folder))


def number_of(folder: Path | str) -> int:
    """What an address names a print folder by. Taken from its path, and
    not its place in the list, which another admin may change meanwhile."""
    return zlib.crc32(os.fsencode(folder))


def move(conn: sqlite3.Connection, config: Config, folder: Path, text: str, *, user_id: int | None) -> Path:
    """A print folder of the list at a new path, with its prints, which
    keep their links and history: `folder` is where the list and the
    prints have it. A path with none of its prints is refused, since the
    next reading would take every one of them off the Prints page. Returns
    the new path."""
    folders = named(config, conn)
    if folder not in folders:
        raise PrintFolderRefused(f"{folder} is not a print folder anymore.")
    path = checked(conn, config, text, moving=folder)
    prints = library_folders.below(folder, library_db.print_paths_under(conn, str(folder)))
    if prints and not library_folders.holds_one_of(path, prints):
        raise PrintFolderRefused(f"No print of {folder} is in {path}. The path was not changed.")
    # One transaction: set_setting's commit ends the one prints_follow
    # begins.
    handover.prints_follow(conn, str(folder), str(path))
    library_db.set_setting(
        conn,
        settings.PRINT_FOLDERS.key,
        settings.PRINT_FOLDERS.text(tuple(path if one == folder else one for one in folders)),
        user_id=user_id,
    )
    return path
