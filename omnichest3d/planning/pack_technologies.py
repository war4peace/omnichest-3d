"""The print technology the operator chose in the pre-check's Tech column,
kept until a run puts it on the pack.

The cell starts on what the download's own files say - Resin where one of
them is a resin slicer's project or a name says "supported"
(library_db.detect_resin_signal_from_names), nothing anywhere else - and
**the pack gets what the cell shows**. So a choice is only ever a
difference from what was found, and three values can be one: `resin`,
`fdm`, or `none`, which is a real answer - None chosen over a found Resin
leaves the pack with no technology.

**What was found is never stored.** Choosing it again is taking the
choice back, as choosing the default is for a library: an entry saying
"resin" for a download whose files say resin would outlive the reason
for it.

The same shape, locking and forgetting as `pack_libraries.json`, for the
reasons that file gives: nothing has been accepted yet, a choice made in
the browser is one `omnichest3d run` in a terminal also honours, and the
run forgets an entry once the archive it named has been consumed
(planning/spent_choices.py).

`both` is not offered here or by the dock: it stays in the database,
where a merge of a Resin pack and an FDM pack makes one, and on a
model's own control.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "pack_technologies.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, as
#: in pack_libraries.py.
VERSION = 1

#: What a choice can be, as the file and a form carry it. `none` is a
#: choice of no technology; an absent entry is no choice at all.
CHOICES = ("none", "resin", "fdm")

#: The words the Tech cell and the dock show for each.
LABELS = {"none": "None", "resin": "Resin", "fdm": "FDM"}


class TechnologyRefused(ValueError):
    """A value that is not one of CHOICES. The text is for a person."""


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def clean(value) -> str:
    """One of CHOICES, or TechnologyRefused. Applied on the way in and
    again on the way out, as every choice file does: a hand-edited file
    must not produce a value the cell could not have."""
    if isinstance(value, str) and value.strip().lower() in CHOICES:
        return value.strip().lower()
    raise TechnologyRefused("choose None, Resin or FDM")


def as_column(choice: str | None) -> str | None:
    """A choice as `packs.print_technology` holds it: None for `none`."""
    return None if choice in (None, "none") else choice


def as_choice(technology: str | None) -> str:
    """A `packs.print_technology` value as the cell offers it."""
    return technology if technology in ("resin", "fdm") else "none"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read(config_path: Path) -> list[dict]:
    path = path_for(config_path)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # As pack_libraries: a mangled file costs the choices in it, and
        # the next edit rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("technologies") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    ordered = sorted(entries, key=lambda e: str(e.get("source_name", "")).lower())
    choice_files.write(path_for(config_path), {"version": VERSION, "technologies": ordered})


def load(config_path: Path) -> dict[str, str]:
    """unit_id -> the technology chosen for this unit's pack, one of
    CHOICES. A value that is not one is dropped with a warning: this is
    on the read path of every pre-check and every run."""
    chosen: dict[str, str] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        if not isinstance(unit_id, str) or not unit_id:
            continue
        try:
            chosen[unit_id] = clean(entry.get("technology"))
        except TechnologyRefused:
            logger.warning("ignoring technology %r for unit %s", entry.get("technology"), unit_id)
    return chosen


@choice_files.serialized
def set_for(config_path: Path, *, unit_id: str, technology: str, found: str | None, source_name: str) -> str:
    """Record the technology chosen for `unit_id`'s pack and return it
    cleaned. `found` is what its files say (None or "resin"): choosing
    that is taking the choice back, so nothing is stored.

    `source_name` is not used for anything: it is there so a person who
    opens the file sees which archive each sha1 belongs to."""
    cleaned = clean(technology)
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    if cleaned != as_choice(found):
        entries.append(
            {"unit_id": unit_id, "technology": cleaned, "source_name": source_name, "set_at": _now_iso()}
        )
    _write(config_path, entries)
    return cleaned


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take this unit's choice back. True when it had one."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went. Used by a finished
    run for the units it processed, and by Delete now."""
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
