"""Downloads the operator has said a run may delete although nothing in
them could be proven: the "Delete in the run" box on an *Already in
library* row.

WHICH DOWNLOADS. Only one kind asks. A download CONTAINED in a pack is
deleted by a run on its own, once every file is proven by SHA-256, and
needs nobody's say-so. The kind that cannot be proven is the very archive
a pack was made from - byte for byte, by `packs.source_hash` - whose
files are not all in that pack any more, or cannot be listed at all
(planning/dryrun.py). It is a repeat, so it is skipped; nothing about it
was proven file by file, so a run never deletes it by itself. Ticking the
box is the operator's approval, and the run then deletes it without a
proof, journaled like every other deletion a run makes.

WHAT AN APPROVAL IS. The pack it was given against, keyed by `unit_id`
(discovery/models._unit_id). The pack id is part of the approval, as it
is part of an overlap choice (planning/overlap_choices.py): "delete it,
it is the archive Dragon was made from" says nothing about a download
the next pre-check matches with another pack, or with none, so an
approval made against another pack than the one the match now names is
not applied and the box is unticked again.

Stored beside the other choice files, for the reasons they give: nothing
about a download has been accepted yet, a decision made in the browser is
one `omnichest3d run` in a terminal also honours, and it survives a
restart. A run forgets the entry once the download is gone.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "delete_choices.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, as in
#: the files beside it.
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
        # A truncated or hand-mangled file must not take a pre-check down
        # with it. Losing it costs only approvals, which default to "keep".
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("approved") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    ordered = sorted(entries, key=lambda e: (str(e.get("source_name", "")).lower(), str(e.get("unit_id", ""))))
    choice_files.write(path_for(config_path), {"version": VERSION, "approved": ordered})


def load(config_path: Path) -> dict[str, int]:
    """unit_id -> the pack the approval was given against. An entry that
    names no pack is dropped with a warning: this is on the read path of
    every pre-check and every run, and a deletion is the last thing to
    apply on a guess."""
    approved: dict[str, int] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        pack_id = entry.get("pack_id")
        if not isinstance(unit_id, str) or not unit_id:
            continue
        if not isinstance(pack_id, int) or isinstance(pack_id, bool):
            logger.warning("ignoring deletion approval %r for unit %s", entry, unit_id)
            continue
        approved[unit_id] = pack_id
    return approved


@choice_files.serialized
def approve(config_path: Path, *, unit_id: str, pack_id: int, pack_name: str, source_name: str) -> None:
    """Record that a run may delete `unit_id`, the archive `pack_id` was
    made from. `pack_name` and `source_name` are there so a person who
    opens the file can read it."""
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append(
        {
            "unit_id": unit_id,
            "pack_id": pack_id,
            "pack_name": pack_name,
            "source_name": source_name,
            "approved_at": _now_iso(),
        }
    )
    _write(config_path, entries)


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take the approval back. True when there was one."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went. Used for the
    downloads a run or Delete now has deleted."""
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
