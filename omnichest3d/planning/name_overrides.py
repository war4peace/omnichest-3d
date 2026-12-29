"""Pack names the operator typed into the pre-check, kept until a run
uses them.

The pre-check is the first time a person sees what a pack is going to be
called - beside the archive it came from, with the notes saying what the
naming chain stripped to get there - and it is the last moment before
that name becomes a folder. Renaming afterwards is a folder move plus a
database row update in the same operation (execution/renaming.py);
renaming here is a string in a file.

Keyed by `unit_id` (discovery/models._unit_id - the sha1 of a unit's
sorted source filenames), because that is the only identifier a unit
carries from one scan to the next. Deliberately a file beside
`marketing_strings.json` rather than a row in the library database: the
library holds packs that exist, and none of these do yet. It also means
a name typed in the browser is the name `python -m omnichest3d run` in a
terminal gives the pack, and that it survives a restart of the server.

The run consumes them: execution/runner.py forgets an override once the
unit it names has been processed, because the archive it applied to has
been deleted. An override for a unit the run skipped stays, since that
unit is still sitting in stl_dl waiting for whatever blocked it.

Nothing here trusts the file. Every name is put back through
`refuse_bad_component` on the way in AND on the way out, so a
hand-edited JSON file cannot introduce a name that a legal edit in the
WebUI could not have produced - the file is one `"name": "../.."` away
from a path that leaves the share otherwise.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from omnichest3d.execution.library_moves import refuse_bad_component
from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "pack_name_overrides.json"

#: Bumped only if the on-disk shape changes. Read but not enforced - an
#: unknown version still loads, since every entry is validated
#: individually anyway and refusing the whole file would silently drop
#: names a person typed.
VERSION = 1


class NameRefused(Exception):
    """A name the pre-check will not accept, with the reason in the
    message. Always shown to the person who typed it, so the message is
    UI text and reads like one."""


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def clean(name: str) -> str:
    """The one definition of a legal hand-typed pack name, shared with
    every other place the library lets someone name a folder
    (execution/library_moves.refuse_bad_component). A pre-check name and
    a rename name are the same kind of thing, and two definitions of
    "legal" would eventually disagree."""
    return refuse_bad_component(name, what="pack name", refuse=NameRefused)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read(config_path: Path) -> list[dict]:
    path = path_for(config_path)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A truncated or hand-mangled file must not take a pre-check
        # down with it: the worst it can cost is the names in it, and
        # the next edit rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("overrides") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    path = path_for(config_path)
    ordered = sorted(entries, key=lambda e: (str(e.get("source_name", "")).lower(), str(e.get("unit_id", ""))))
    payload = {"version": VERSION, "overrides": ordered}
    choice_files.write(path, payload)


def load(config_path: Path) -> dict[str, str]:
    """unit_id -> the folder name to use instead of the one the naming
    chain produces. Entries that are not a legal folder name are dropped
    with a warning rather than raising: this is on the read path of every
    pre-check and every run."""
    names: dict[str, str] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        name = entry.get("name")
        if not isinstance(unit_id, str) or not isinstance(name, str) or not unit_id:
            continue
        try:
            names[unit_id] = clean(name)
        except NameRefused as exc:
            logger.warning("ignoring hand-set pack name %r for unit %s: %s", name, unit_id, exc)
    return names


@choice_files.serialized
def set_name(config_path: Path, *, unit_id: str, name: str, source_name: str) -> str:
    """Record `name` for `unit_id` and return it cleaned. Raises
    NameRefused for a name the library would not accept.

    `source_name` is not used for anything - it is there so a person who
    opens the file sees which archive each sha1 belongs to."""
    cleaned = clean(name)
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append({"unit_id": unit_id, "name": cleaned, "source_name": source_name, "set_at": _now_iso()})
    _write(config_path, entries)
    return cleaned


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Drop this unit's override, putting the automatic name back in
    force. True when there was one to drop."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went. Used by a finished
    run for the units it processed."""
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
