"""What renaming a category and merging several share: which name is which
on a share that Windows reads, what is in a category's folder, and the
choices on the Import page that name a category now gone
(execution/rename_category.py, execution/merge_categories.py;
architecture.md, "The Categories page").
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, library_db
from omnichest3d.config import Config
from omnichest3d.execution import cut_off_run
from omnichest3d.execution.reconcile import packs_in_category
from omnichest3d.paths import category_key
from omnichest3d.planning import choice_files, pack_categories, pack_sets

logger = logging.getLogger(__name__)


class ChangeRefused(Exception):
    """Why a category cannot be given this name, or merged into that one,
    as the pop-up says it."""


@dataclass(frozen=True)
class Unread:
    """A folder of a category that is no pack to the tool yet, where it is
    before anything moves."""

    path: Path
    category: str
    library: str

    @property
    def name(self) -> str:
        return self.path.name


def refuse_after_a_cut_off_run(config: Config) -> None:
    """Its journal names pack folders by their whole path."""
    if cut_off_run.waiting(config) is not None:
        raise ChangeRefused(
            "A run was cut off by a restart and is not tidied up yet. Press Run… on the Import page first."
        )


def fold(name: str) -> str:
    """`name` as a Windows or a Mac computer tells names apart: in any
    case, and an accented letter in either of the two ways it can be
    written."""
    return unicodedata.normalize("NFC", name).casefold()


def alike(one: str, other: str) -> bool:
    return fold(one) == fold(other)


def is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def listed(words: Sequence[str]) -> str:
    """*a*, *a and b*, *a, b and c*."""
    return " and ".join([", ".join(words[:-1]), words[-1]] if len(words) > 1 else words)


def quoted(names: Sequence[str], *, most: int = 4) -> str:
    """The categories by name, or how many they are past `most`."""
    return listed([f"“{name}”" for name in names]) if len(names) <= most else f"{len(names):,} categories"


def its_packs(packs: int) -> str:
    return "its 1 pack stays" if packs == 1 else f"its {packs:,} packs stay"


def folders_not_read_yet(conn: sqlite3.Connection, folder: Path) -> tuple[str, ...]:
    """The pack folders of a category folder that are no pack to the tool
    yet."""
    known = library_db.pack_names_below(conn, str(folder))
    found, _notes = packs_in_category(folder, access_problems.Tally(), but=known)
    return tuple(pack.name for pack in found)


def waiting_for(config: Config, category: str) -> tuple[str, ...]:
    """What waits on the Import page for `category`: downloads, then pack
    sets, by name."""
    return (
        *pack_categories.choosing(config.config_path, category),
        *pack_sets.choosing(config.config_path, category),
    )


def clear_choices(conn: sqlite3.Connection, config: Config, old: str, new: str) -> list[str]:
    """The choices waiting on the Import page that name a category now
    gone; one that a library still has keeps them. A move of packs to
    another library, chosen to go to that category, goes to the new one."""
    if category_key(old) != category_key(new) and library_db.packs_by_library_in_category(conn, old):
        return []
    library_db.moves_follow_category(conn, old, new)
    return [
        *pack_categories.category_renamed(config.config_path, old=old, new=new),
        *pack_sets.category_renamed(config.config_path, old=old, new=new),
    ]


def remove_emptied(folder: Path) -> bool:
    """Remove a category's folder once nothing is in it, and say whether
    it is gone. Asked again while it is still shown: an Unraid share can
    hold it on several disks and show the next one's."""
    while os.path.lexists(folder):
        try:
            folder.rmdir()
        except OSError:
            return False
    return True


def written_down(path: Path, holds: dict[str, type | tuple[type, ...]]) -> list[dict]:
    """What was begun and not finished, as `write_down` left it: each
    entry with what it `holds`. A file that cannot be read is no reason
    for the server not to start."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["begun"]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        entries = None
    if not isinstance(entries, list):
        logger.warning("ignoring unreadable %s", path)
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict) and all(isinstance(entry.get(key, ...), kind) for key, kind in holds.items())
    ]


def write_down(path: Path, entries: list[dict]) -> None:
    if entries:
        # Escaped, since a name need not be UTF-8.
        choice_files.write(path, {"begun": entries}, ensure_ascii=True)
    else:
        path.unlink(missing_ok=True)
