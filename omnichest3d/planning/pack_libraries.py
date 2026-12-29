"""Libraries the operator chose in the pre-check, kept until a run files
the pack there.

A rule (planning/library_choice.py) says which library the pre-check's
Library cell starts on: the one that holds the pack's category, or the
default when none or several do. The cell offers every writable library,
whether or not the category is in it, and a different pick is kept here.

The same shape, locking and forgetting as `pack_categories.json`, for
the reasons that file gives: nothing has been accepted yet, a choice made
in the browser is one `omnichest3d run` in a terminal also honours, and
the run forgets an entry once the archive it named has been consumed.

**The default is never stored.** Choosing the library the rule would pick
anyway is un-choosing, as `_UNSORTED` is for a category: an entry saying
so would outlive the reason for it once the default changes.

**A choice is a library id**, the `library_folders` row's: a label can be
renamed, and a path re-pointed, and either would leave a choice naming
nothing.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterable
from datetime import datetime, timezone
from pathlib import Path

from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "pack_libraries.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, as
#: in pack_categories.py.
VERSION = 1


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read(config_path: Path) -> list[dict]:
    path = path_for(config_path)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # As pack_categories: a mangled file costs the choices in it, and
        # the next edit rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("libraries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    ordered = sorted(entries, key=lambda e: (str(e.get("library", "")), str(e.get("source_name", "")).lower()))
    choice_files.write(path_for(config_path), {"version": VERSION, "libraries": ordered})


def library_id(value) -> int | None:
    """A library id as the file or a form carries it, or None for
    anything that is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value) or None
    return None


def load(config_path: Path, known: Collection[int] | None = None) -> dict[str, int]:
    """unit_id -> the library this unit's pack is to be filed in.

    `known` is the libraries still in the collection - not set aside. A
    choice naming one that is gone or set aside is dropped here: there
    is nothing left to file into, and the rule's own answer stands."""
    chosen: dict[str, int] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        library = library_id(entry.get("library"))
        if not isinstance(unit_id, str) or not unit_id or library is None:
            continue
        if known is not None and library not in known:
            continue
        chosen[unit_id] = library
    return chosen


@choice_files.serialized
def set_for(config_path: Path, *, unit_id: str, library: int | None, source_name: str) -> None:
    """Record which library `unit_id`'s pack is to be filed in, or take
    the choice back with None - which is what choosing the default is.

    `source_name` is not used for anything: it is there so a person who
    opens the file sees which archive each sha1 belongs to."""
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    if library is not None:
        entries.append({"unit_id": unit_id, "library": library, "source_name": source_name, "set_at": _now_iso()})
    _write(config_path, entries)


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take this unit's choice back. True when it had one."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went. Used by a finished
    run for the units it processed, whose archives it has deleted."""
    doomed = set(unit_ids)
    if not doomed:
        return 0
    entries = _read(config_path)
    kept = [entry for entry in entries if entry.get("unit_id") not in doomed]
    if len(kept) == len(entries):
        return 0
    _write(config_path, kept)
    return len(entries) - len(kept)


def unit_ids(config_path: Path) -> set[str]:
    """Every download this file holds an entry for, the ones `load`
    would drop too: a pre-check forgets each one it no longer finds in
    stl_dl (planning/spent_choices.forget_gone)."""
    return {entry["unit_id"] for entry in _read(config_path) if isinstance(entry.get("unit_id"), str)}
