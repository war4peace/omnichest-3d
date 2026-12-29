"""Tags the operator typed into the pre-check, kept until a run puts them
on the pack they belong to.

WHY THIS EXISTS. A tag is the one thing about a pack that disk cannot re-derive
and nobody else will ever supply. The machinery to attach one shipped and works:
open the pack, type the name, it saves itself. It does not get used, because it
asks for a second visit to a second page, about a pack whose contents the
operator last saw when it was still an archive.

The pre-check is where they DID see it: the archive's name, the picture that
arrived beside it, and the folder it is about to become, all on one row. What is
not asked there is seldom done later: **3,157 of the 11,768 packs of one library
sat in `_UNSORTED`**.

WHAT A CHOICE IS. A list of names against a unit_id, and nothing else.
No ids: the tag row does not exist yet either, and `add_tag_to_packs`
takes a NAME and mints the tag if nobody has. A file a person can read
and correct, keyed by `unit_id` (discovery/models._unit_id - the sha1 of
a unit's sorted source filenames), because that is the only identifier a
unit carries from one scan to the next.

Stored beside `pack_name_overrides.json` and `pack_sets.json`, for the
reasons those files give: the library holds packs that exist and none of
these do yet, a decision made in the browser is one `omnichest3d run` in
a terminal also honours, and it survives a restart of the server.

The run consumes them: execution/runner.py writes the tags onto the pack
it has just recorded and then forgets the entry, because the archive it
applied to has been deleted. An entry for a unit the run skipped stays,
since that unit is still sitting in stl_dl waiting for whatever blocked
it.

**A tag is never a path**, which is the whole difference from the two
files beside it. `pack_name_overrides.json` and `pack_sets.json` hold
folder names and are validated with `refuse_bad_component` on the way in
AND on the way out, because either is one `"../.."` away from a path
that leaves the share. Nothing here becomes a directory, so the rule
that applies is the vocabulary's own: `library_db.tags.normalize_tag_name`,
the same function the pack page and the dock normalise through. Two
normalisers that disagree is how a vocabulary grows four spellings of
one word, so this module has none of its own.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from omnichest3d.library_db.tags import TagRefused, normalize_tag_name
from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "pack_tags.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, same
#: as planning/pack_sets.py: an unknown version still loads, since every
#: entry is validated individually anyway and refusing the whole file
#: would silently drop decisions a person made.
VERSION = 1

#: The most tags one unit may carry out of the pre-check.
#:
#: There is no such cap on a pack in the library, deliberately - a tag
#: costs a row and the design says "any number" (architecture.md,
#: "Categorization"). This one is not about the data model:
#: the cell is a row in a table, and a unit wearing forty chips is a row
#: that is taller than the screen. A person who genuinely wants more can
#: add them on the pack page once it exists, which is the surface that
#: was built for it.
MAX_TAGS_PER_UNIT = 12


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def clean(name: str) -> str:
    """The one validation, applied on the way in and again on the way
    out. Raises TagRefused with text a person should read.

    Both ends, like every other file in this folder: a hand-edited JSON
    file must not be able to introduce a name that a legal edit in the
    WebUI could not have produced."""
    return normalize_tag_name(name)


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
        # with it: the worst it can cost is the decisions in it, and the
        # next edit rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("tags") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    path = path_for(config_path)
    ordered = sorted(entries, key=lambda e: str(e.get("source_name", "")).lower())
    payload = {"version": VERSION, "tags": ordered}
    choice_files.write(path, payload)


def load(config_path: Path) -> dict[str, list[str]]:
    """unit_id -> the tag names this unit is to be given, in the order
    they were typed.

    A name the vocabulary would not accept is dropped with a warning
    rather than raising: this is on the read path of every pre-check and
    every run, and one bad line in a hand-edited file must not cost the
    other units their tags. Duplicates within a unit are collapsed
    case-insensitively, because `tags.name` is COLLATE NOCASE and
    `Dragon` and `dragon` are one tag in the database - keeping both
    here would show two chips that become one row.
    """
    chosen: dict[str, list[str]] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        names = entry.get("names")
        if not isinstance(unit_id, str) or not unit_id or not isinstance(names, list):
            continue
        kept: list[str] = []
        seen: set[str] = set()
        for name in names:
            if not isinstance(name, str):
                continue
            try:
                cleaned = clean(name)
            except TagRefused as exc:
                logger.warning("ignoring tag %r for unit %s: %s", name, unit_id, exc)
                continue
            if cleaned.casefold() in seen:
                continue
            seen.add(cleaned.casefold())
            kept.append(cleaned)
        if kept:
            chosen[unit_id] = kept[:MAX_TAGS_PER_UNIT]
    return chosen


@choice_files.serialized
def add(config_path: Path, *, unit_id: str, name: str, source_name: str) -> str:
    """Give this unit one more tag, and return the name cleaned.

    Adding one it already carries is not an error and not a second chip -
    it is a no-op, the same way `add_tag_to_packs` is idempotent per
    pack. `source_name` is not used for anything: it is there so a person
    who opens the file sees which archive each sha1 belongs to.
    """
    cleaned = clean(name)
    current = load(config_path).get(unit_id, [])
    if cleaned.casefold() in {existing.casefold() for existing in current}:
        return cleaned
    if len(current) >= MAX_TAGS_PER_UNIT:
        raise TagRefused(
            f"an item can carry {MAX_TAGS_PER_UNIT} tags here. "
            "Add the rest on the pack's own page once it exists"
        )
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append(
        {
            "unit_id": unit_id,
            "names": [*current, cleaned],
            "source_name": source_name,
            "set_at": _now_iso(),
        }
    )
    _write(config_path, entries)
    return cleaned


@choice_files.serialized
def remove(config_path: Path, unit_id: str, name: str) -> bool:
    """Take one tag off this unit. True when there was one to take.

    Matched case-insensitively for the reason `load` collapses on the
    same rule: the database treats `Dragon` and `dragon` as one tag, so a
    remove that only matched exactly would leave a chip nothing could
    get rid of.
    """
    current = load(config_path).get(unit_id, [])
    wanted = (name or "").casefold()
    kept = [existing for existing in current if existing.casefold() != wanted]
    if len(kept) == len(current):
        return False
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    if kept:
        source_name = next(
            (
                str(entry.get("source_name", ""))
                for entry in _read(config_path)
                if entry.get("unit_id") == unit_id
            ),
            "",
        )
        entries.append(
            {
                "unit_id": unit_id,
                "names": kept,
                "source_name": source_name,
                "set_at": _now_iso(),
            }
        )
    _write(config_path, entries)
    return True


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take every tag off this unit. True when there were any."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several units' entries at once and return how many went.
    Used by a finished run for the units it processed, whose archives it
    has deleted."""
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
