"""What the operator chose for a download that overlaps a pack: "Add the
new files to <pack>", or "Import it as its own pack". Nothing happens to
an overlapping download until one is chosen.

WHAT A CHOICE IS. A word and the pack it was made against, keyed by
`unit_id` (discovery/models._unit_id), which is the only identifier a
download carries from one scan to the next. The pack id is part of the
choice and not decoration: "add it to Dragon" says nothing about a pack
the next pre-check finds holds more of it, so a choice made against
another pack than the one the verdict now names is not applied, and the
row asks again.

Stored beside `pack_name_overrides.json`, `pack_sets.json`,
`pack_tags.json` and `pack_categories.json`, for the reasons those files
give: nothing about a download has been accepted yet, a decision made in
the browser is one `omnichest3d run` in a terminal also honours, and it
survives a restart. A run forgets the entry once the download is gone.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "overlap_choices.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, as in
#: the files beside it.
VERSION = 1

#: Its new files go into the pack it overlaps; it becomes no pack itself.
ADD = "add"
#: It becomes a pack of its own, like a download with nothing in common.
IMPORT = "import"
CHOICES = (ADD, IMPORT)


@dataclass(frozen=True)
class OverlapChoice:
    choice: str
    #: The pack the choice was made against.
    pack_id: int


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
        # A truncated or hand-mangled file must not take a pre-check down
        # with it: the worst it can cost is the choices in it, and the
        # next one rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    path = path_for(config_path)
    ordered = sorted(entries, key=lambda e: (str(e.get("source_name", "")).lower(), str(e.get("unit_id", ""))))
    payload = {"version": VERSION, "choices": ordered}
    choice_files.write(path, payload)


def load(config_path: Path) -> dict[str, OverlapChoice]:
    """unit_id -> the choice made for it. An entry that is not one of the
    two choices, or names no pack, is dropped with a warning: this is on
    the read path of every pre-check and every run."""
    chosen: dict[str, OverlapChoice] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        choice = entry.get("choice")
        pack_id = entry.get("pack_id")
        if not isinstance(unit_id, str) or not unit_id:
            continue
        if choice not in CHOICES or not isinstance(pack_id, int) or isinstance(pack_id, bool):
            logger.warning("ignoring overlap choice %r for unit %s", entry, unit_id)
            continue
        chosen[unit_id] = OverlapChoice(choice=choice, pack_id=pack_id)
    return chosen


@choice_files.serialized
def set_choice(
    config_path: Path, *, unit_id: str, choice: str, pack_id: int, pack_name: str, source_name: str
) -> None:
    """Record `choice` for `unit_id`, made against the pack `pack_id`.

    `pack_name` and `source_name` are not used for anything: they are
    there so a person who opens the file can read it."""
    if choice not in CHOICES:
        raise ValueError(f"not an overlap choice: {choice!r}")
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append(
        {
            "unit_id": unit_id,
            "choice": choice,
            "pack_id": pack_id,
            "pack_name": pack_name,
            "source_name": source_name,
            "set_at": _now_iso(),
        }
    )
    _write(config_path, entries)


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take the choice back, so the row asks again. True when there was
    one."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went. Used by a finished
    run for the downloads it has deleted."""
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
