"""The file of a print, for a page that hands it over or shows its folder:
a print's *Download* (webui/routes_prints.py) and its *Open folder*
(webui/routes_open.py).

The path is the one the last scan recorded. What a page does with the file
starts here, so both answer alike when the file is missing, is a link that
leads out of its folder, or is in no folder the tool reads anymore.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import library_folders
from omnichest3d.config import Config
from omnichest3d.paths import ensure_within
from omnichest3d.webui import client_folders, file_checks


class PrintFileRefused(Exception):
    """A print whose file cannot be handed over, with the sentence that says
    why and the HTTP status of a page that has nothing else to say."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class PrintFile:
    """A print's file, and the folder it is in: a library, or a print folder."""

    path: Path
    root: Path
    in_print_folder: bool


def find(conn: sqlite3.Connection, config: Config, job: sqlite3.Row, *, to: str) -> PrintFile:
    """The file of a print, known to be readable, or PrintFileRefused. `to` is
    what the reader asked for, as the sentence about a missing file says it."""
    recorded = Path(job["path"])
    root, in_print_folder = client_folders.holding(conn, config, recorded)
    if root is None or not in_print_folder:
        # A file on a share that is not there is not missing: only out of reach.
        libraries = [one for one in library_folders.folders(conn) if recorded.is_relative_to(one.path)]
        library = max(libraries, key=lambda one: len(one.path.parts), default=None)
        away = library_folders.away_refusal(conn, library, f"there is nothing to {to}")
        if away is not None:
            raise PrintFileRefused(404, away)
    if root is None:
        raise PrintFileRefused(404, "This print's file is in no library and no print folder.")
    try:
        # Resolved, as a model's file is: a link out of the folder is refused.
        path = ensure_within(recorded, root, action="read", root_label="the print folder")
    except RuntimeError, OSError:
        raise PrintFileRefused(404, "This print's file is not inside its folder on the server.") from None
    _, unreadable = file_checks.readable_file(path)
    if unreadable is None:
        return PrintFile(path, root, in_print_folder)
    if unreadable.status == 404:
        raise PrintFileRefused(404, f"This print's file is missing on the server, so there is nothing to {to}.")
    raise PrintFileRefused(unreadable.status, unreadable.message)
