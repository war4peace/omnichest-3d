"""What adding a library does by itself: the choices under *New libraries*
in Settings. One set.

They are read once, as a library is added, and kept with it: the import
records its clean-up steps and whether it renames, and the library its
naming rules, what becomes of its packs with no model, its monitoring and
a hold on its thumbnails. So a change in Settings reaches
only the libraries added after it, and an adding resumed after a restart
does what it was started to do."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from omnichest3d import library_db, settings
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.naming.sanitize import NameRule


#: The clean-up steps as Settings and an adding name them. Identical packs
#: is part of the page's *Packs another pack holds*: the part that needs
#: no answer.
CLEANUP_TITLES = {
    "archives": "Archives",
    "extensions": "Extensions and dates",
    "junk": "Junk",
    "macos": "Mac leftovers",
    "compaction": "Redundant path length",
    "duplicates": "Copies inside a pack",
    "pairs": "Identical packs",
    "windows_names": "Names Windows cannot open",
}


@dataclass(frozen=True)
class Choices:
    draw_thumbnails: bool = True
    rename_packs: bool = False
    rules: frozenset[NameRule] = frozenset(NameRule)
    monitored: bool = True
    #: The clean-up steps, by their keys.
    cleanup: tuple[str, ...] = ()
    modelless: str = "review"

    @property
    def cleanup_said(self) -> str:
        """The steps, in words: *Junk, Mac leftovers*."""
        return ", ".join(CLEANUP_TITLES[key] for key in self.cleanup)


def choices(conn: sqlite3.Connection) -> Choices:
    return Choices(
        draw_thumbnails=settings.saved_or_default(conn, settings.NEW_LIBRARY_THUMBNAILS),
        rename_packs=settings.saved_or_default(conn, settings.NEW_LIBRARY_RENAME),
        rules=frozenset(settings.saved_or_default(conn, settings.NEW_LIBRARY_RULES)),
        monitored=settings.saved_or_default(conn, settings.NEW_LIBRARY_MONITORED),
        cleanup=settings.saved_or_default(conn, settings.NEW_LIBRARY_CLEANUP),
        modelless=settings.saved_or_default(conn, settings.NEW_LIBRARY_MODELLESS),
    )


def give(conn: sqlite3.Connection, library: LibraryFolder, chosen: Choices) -> None:
    """`library`'s own naming rules and monitoring start as chosen, whichever
    way it is added. One read before - set aside, now back - keeps its own."""
    if library_db.an_import_has_finished(conn, library.id):
        return
    library_db.set_library_folder_name_rules(
        conn, library.id, None if chosen.rules == frozenset(NameRule) else sorted(rule.value for rule in chosen.rules)
    )
    if "junk" in chosen.cleanup:
        library_db.set_library_folder_modelless_packs(conn, library.id, chosen.modelless)
    library_db.choose_library_watched(conn, library.id, chosen.monitored)
