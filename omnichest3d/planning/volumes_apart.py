"""The sets of volumes a run could not extract because their volumes do
not belong together.

Most such sets never reach a run: two sets saved under one name are told
apart by what each volume lists (discovery/volume_sets.py). This is for
the rest, two sets whose volumes list alike, which only the extraction
tells apart: the file that runs from one volume into the next fails its
checksum (execution/dispatch.py). The run keeps every volume, and writes
the set down here, so the next pre-check lists it under *Attention
required* with the reason, and not as a pack to make again.

WHAT AN ENTRY IS. The download's `unit_id`, what the run said, and the
size and date of each volume as they were
(library_match.content_fingerprint). One volume fetched again makes the
entry say nothing, and the next pre-check plans the set as before.

Nobody typed it, but it is kept and forgotten as what they did type is:
beside the other choice files, gone once the download is
(planning/spent_choices.py).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from omnichest3d.discovery.models import IntakeUnit
from omnichest3d.planning import choice_files
from omnichest3d.planning.library_match import content_fingerprint

logger = logging.getLogger(__name__)

FILENAME = "volumes_apart.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, as in
#: the files beside it.
VERSION = 1


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def _read(config_path: Path) -> list[dict]:
    path = path_for(config_path)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Losing it costs one more try at a set that fails the same way.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("sets") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    ordered = sorted(entries, key=lambda e: (str(e.get("source_name", "")).lower(), str(e.get("unit_id", ""))))
    choice_files.write(path_for(config_path), {"version": VERSION, "sets": ordered})


def load(config_path: Path) -> dict[str, tuple[str, str]]:
    """unit_id -> (its volumes as they were, what the run said)."""
    return {
        entry["unit_id"]: (entry["volumes"], entry["why"])
        for entry in _read(config_path)
        if all(isinstance(entry.get(key), str) and entry[key] for key in ("unit_id", "volumes", "why"))
    }


def why(found: dict[str, tuple[str, str]], unit: IntakeUnit) -> str:
    """What the run said of `unit`, when its volumes are still the ones
    it failed on, or ""."""
    if unit.unit_id not in found:
        return ""
    volumes, said = found[unit.unit_id]
    return said if volumes == content_fingerprint(unit) else ""


@choice_files.serialized
def remember(config_path: Path, unit: IntakeUnit, why: str) -> None:
    """Write down that the run could not extract `unit`, and why."""
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit.unit_id]
    entries.append(
        {
            "unit_id": unit.unit_id,
            "source_name": unit.display_name,
            "volumes": content_fingerprint(unit),
            "why": why,
            "found_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    _write(config_path, entries)


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went."""
    doomed = set(unit_ids)
    entries = _read(config_path) if doomed else []
    kept = [entry for entry in entries if entry.get("unit_id") not in doomed]
    if len(kept) != len(entries):
        _write(config_path, kept)
    return len(entries) - len(kept)


def unit_ids(config_path: Path) -> set[str]:
    """Every download this file holds an entry for
    (planning/spent_choices.forget_gone)."""
    return {entry["unit_id"] for entry in _read(config_path) if isinstance(entry.get("unit_id"), str)}
