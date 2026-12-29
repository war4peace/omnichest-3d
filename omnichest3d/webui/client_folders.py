"""The server's folders that are no library, as a user's own computer opens
them (architecture.md, "The helper relay"): the download folder, for the
Import page's *Open download folder*, and the print folders, for a print's
*Open folder*.

A helper knows a folder of its own for each library, and finds it by a
few of the library's pack folders. It finds these the same way, by a few
of the files in them, and needs two things from here: which files to look
for, and the share the folder is on, for a desktop that can open a closed
one. What waits in the download folder is the Import page's, so only an
admin's helper is told of it; the print files are on the Prints page,
which every account sees (webui/routes_helper_api.py)."""

from __future__ import annotations

import heapq
import logging
import os
import sqlite3
from pathlib import Path

from omnichest3d import library_db, library_folders, print_folders, share_address
from omnichest3d.config import Config

logger = logging.getLogger(__name__)

# As many as a library's (routes_helper_api.LIBRARY_SAMPLES).
SAMPLES = 8

# What Windows cannot hold in a name. Samba gives such a file another
# name there, so a helper on Windows would not find it.
_NOT_ON_WINDOWS = set('<>:"/\\|?*')


def _the_same_everywhere(name: str) -> bool:
    """Whether every computer sees this file under this name."""
    return (
        not name.startswith(".")
        and not name.endswith((".", " "))
        and not any(ch in _NOT_ON_WINDOWS or ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)
    )


def share(conn: sqlite3.Connection, folder: Path, *, host: str | None = None) -> str | None:
    """The share a folder is on, smb://server/share, or None where this
    server's own mount does not say (worked out, with nothing to set).
    Its server goes by the name an admin typed for a library on the same
    one, since that is the name the computers know it by: 192.0.2.10 in
    the mount table, tower on the desktops. In a container, a folder
    mapped from an Unraid user share is on `host`, the name the helper
    reached the tool by (share_address.suggested)."""
    own = share_address.suggested(folder, host=host)
    if own is None:
        return None
    for library in library_folders.folders(conn):
        if library.set_aside_at is not None or library.share_address is None:
            continue
        mounted = share_address.suggested(library.path, host=host)
        if mounted is not None and share_address.server_of(mounted) == share_address.server_of(own):
            return share_address.on_server(own, share_address.server_of(library.share_address))
    return own


# --- the download folder ------------------------------------------------


def download_samples(folder: Path, limit: int = SAMPLES) -> list[list[str]]:
    """A few of the files and folders at the top of the download folder,
    each as the one path segment it is. Plain English letters first, since
    an accent can be written two ways and a share keeps one; then the
    oldest, since a download still arriving gets its real name at its end.
    None when the folder cannot be read: the helper looks again later."""
    waiting = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not _the_same_everywhere(entry.name):
                    continue
                try:
                    age = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue  # gone since it was listed
                waiting.append((not entry.name.isascii(), age, entry.name))
    except OSError as exc:
        logger.warning("the download folder could not be listed for a helper: %s", exc)
        return []
    return [[name] for _, _, name in heapq.nsmallest(limit, waiting)]


# --- the print folders --------------------------------------------------


#: How many print files are looked at for the few a helper is given: past
#: these the folder's record is too old to find it by, and each is a look
#: at the share.
_LOOKED_AT = 200


def _libraries(conn: sqlite3.Connection) -> list[Path]:
    """The libraries a helper has folders for."""
    return [library.path for library in library_folders.folders(conn) if library.set_aside_at is None]


def print_roots(conn: sqlite3.Connection, config: Config) -> list[Path]:
    """The print folders (print_folders) that a helper has to find for
    itself: not one inside a library, whose files it reaches through the
    library, nor one inside another of them. None where no folder is
    listed, when the prints are the libraries' own."""
    named = list(dict.fromkeys(print_folders.named(config, conn)))
    held = [*_libraries(conn), config.stl_dl_path]
    return [
        root
        for root in named
        if not any(root.is_relative_to(folder) for folder in held)
        and not any(root != other and root.is_relative_to(other) for other in named)
    ]


def holding(conn: sqlite3.Connection, config: Config, file: Path) -> tuple[Path | None, bool]:
    """The folder a helper reaches a print file through, and whether it is
    a print folder: the library the file is in, the innermost if one
    library holds another, or else its print folder. None for a file in
    neither, as one found under a folder since taken out of the setting."""
    libraries = [library for library in _libraries(conn) if file.is_relative_to(library)]
    if libraries:
        return max(libraries, key=lambda library: len(library.parts)), False
    return next((root for root in print_roots(conn, config) if file.is_relative_to(root)), None), True


def print_samples(conn: sqlite3.Connection, root: Path, limit: int = SAMPLES) -> list[list[str]]:
    """A few of the print files under a print folder, as path segments
    under it: those the last scan recorded that are still there, since a
    helper takes the folder only when it finds every one."""
    samples: list[list[str]] = []
    for path in library_db.print_job_paths_under(conn, root, limit=_LOOKED_AT):
        segments = Path(path).relative_to(root).parts
        if all(_the_same_everywhere(name) for name in segments) and os.path.isfile(path):
            samples.append(list(segments))
            if len(samples) == limit:
                break
    return samples
