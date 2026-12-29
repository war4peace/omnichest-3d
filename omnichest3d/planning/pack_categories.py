"""Categories the operator chose in the pre-check, kept until a run files
the pack there.

WHY THIS EXISTS. Before it, every pack this tool accepted was filed in `_UNSORTED`,
and sorting it out afterwards is a second pass over work the operator has already done
once - they knew it was a dragon when they looked at its picture in the pre-check.
Measured: 227 of the 334 packs in one library sat in `_UNSORTED`, and so did 3,157 of
the 11,768 in another, which was filed by hand over years.

A category is a PLACE (architecture.md, "Categorization"),
so choosing one here changes where a folder is CREATED - which is strictly
easier than changing it afterwards. There is no move, no rollback, no
library lock and no partial-failure page, because the pack does not
exist yet. `packs.category` is a read model of `stl_out_path`
(library_db.packs.record_accepted_unit derives it with
category_of_pack_path), so nothing has to carry the choice to the
database either: it goes into the destination path, and the row reads it
back off the path.

Keyed by `unit_id` and stored beside `pack_name_overrides.json` and
`pack_sets.json`, for the reasons those files give: the library holds
packs that exist and none of these do yet, a choice made in the browser is
one `omnichest3d run` in a terminal also honours, and it survives a
restart of the server. The run forgets an entry once the archive it
named has been consumed; a unit the run skipped keeps its entry.

**A category can go, renamed or merged on the Categories page, while a choice naming
it waits here.** The choice is cleared, not moved to the new name: the entry loses its
`category`, so every reader files the pack in `_UNSORTED`, and keeps what it `was` and
what that is `now`, which its row says until a category is chosen.

`_UNSORTED` is never stored. It is the default, so choosing it is
un-choosing - the same rule name_overrides applies to a typed name that
matches the automatic one - and an entry that said `_UNSORTED` would be a
decision nobody remembers making, outliving the reason for it.

**A category is a folder, so it is validated as one.**
`library_moves.refuse_bad_component` is the rule, on the way in and again
on the way out - the one `execution/recategorize.py` validates a typed
category with, which is what stops a pack being filed into `_img_` or a
dot-prefixed folder that reconcile would skip for ever. This file is one
`"category": "../.."` away from a path that leaves the share otherwise.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.library_moves import refuse_bad_component
from omnichest3d.paths import category_key
from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "pack_categories.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, same
#: as planning/pack_sets.py: an unknown version still loads, since every
#: entry is validated individually anyway.
VERSION = 1


class CategoryRefused(Exception):
    """A category the pre-check will not accept, with the reason in the
    message. Always shown to the person who typed it, so the message is
    UI text and reads like one."""


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def clean(name: str) -> str:
    """The one validation, applied on the way in and again on the way
    out. Raises CategoryRefused."""
    return refuse_bad_component(name, what="category name", refuse=CategoryRefused)


def canonical(name: str, known: Iterable[str]) -> str:
    """The spelling an existing category already has, when `name` is that
    category typed in another case.

    `packs.category` is case-sensitive and so is the filesystem, so
    `fantasy` beside an existing `Fantasy` would be a second folder and a
    second category - nobody wants both, and nothing downstream would
    ever merge them. The combobox offers the existing spellings, so this
    only matters for a name typed rather than picked, which is exactly
    the case that gets the case wrong.

    `known` is what the combobox offers (library_db.list_categories), so
    a match is always against a category the operator could have seen.
    """
    wanted = name.casefold()
    return next((existing for existing in known if existing.casefold() == wanted), name)


def is_default(name: str | None) -> bool:
    """Whether this is the category a unit gets without anybody choosing
    - `_UNSORTED`, in any case, or nothing at all."""
    return not name or name.casefold() == UNSORTED_CATEGORY_NAME.casefold()


def renamed(entries: list[dict], *, old: str, new: str) -> list[dict]:
    """`entries` - this file's, or a pack set's categories, which have the
    same three keys - changed in place for the category `old`, which is
    `new` now: a choice naming it is cleared and says so. Returns the
    entries cleared.

    An entry cleared before follows the name on, and is a choice again
    once its category has its old name back. One naming `new` takes its
    spelling, as a name typed on the row would (canonical), and so does
    every choice when only the letter case of `old` changed."""
    cleared = []
    gone = category_key(old) != category_key(new)
    for entry in entries:
        category, was, now = (str(entry.get(key) or "") for key in ("category", "was", "now"))
        if gone and category and category_key(category) == category_key(old):
            del entry["category"]
            entry.update(was=category, now=new)
            cleared.append(entry)
        elif category and category.casefold() == new.casefold():
            entry["category"] = new
        elif was and category_key(now) == category_key(old):
            entry["now"] = new
            if was == new:
                del entry["was"], entry["now"]
                entry["category"] = new
    return cleared


def note(entry: dict) -> str | None:
    """What the row of a cleared choice says, or None for any other
    entry."""
    was, now = entry.get("was"), entry.get("now")
    if entry.get("category") or not isinstance(was, str) or not isinstance(now, str):
        return None
    return f"“{was}” is now “{now}”. Choose a category."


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
        # next edit rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("categories") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    path = path_for(config_path)
    ordered = sorted(
        entries,
        key=lambda e: (str(e.get("category", "")).lower(), str(e.get("source_name", "")).lower()),
    )
    payload = {"version": VERSION, "categories": ordered}
    choice_files.write(path, payload)


def load(config_path: Path) -> dict[str, str]:
    """unit_id -> the category this unit is to be filed in.

    An entry that is not a legal folder name is dropped with a warning
    rather than raising: this is on the read path of every pre-check and
    every run, and one bad line in a hand-edited file must not cost the
    other units their choices. An entry saying `_UNSORTED` is dropped
    silently - it is the default, and meaning it is the same as not
    saying it."""
    chosen: dict[str, str] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        category = entry.get("category")
        if not isinstance(unit_id, str) or not unit_id or not isinstance(category, str):
            continue
        try:
            cleaned = clean(category)
        except CategoryRefused as exc:
            logger.warning("ignoring category %r for unit %s: %s", category, unit_id, exc)
            continue
        if not is_default(cleaned):
            chosen[unit_id] = cleaned
    return chosen


def notes(config_path: Path) -> dict[str, str]:
    """unit_id -> what its row says about the category it had."""
    return {
        entry["unit_id"]: said
        for entry in _read(config_path)
        if isinstance(entry.get("unit_id"), str) and (said := note(entry)) is not None
    }


@choice_files.serialized
def category_renamed(config_path: Path, *, old: str, new: str) -> list[str]:
    """Clear every choice naming the category `old`, now `new`, and return
    the downloads' names, as the Import page shows them."""
    entries = _read(config_path)
    if not entries:
        return []
    cleared = renamed(entries, old=old, new=new)
    _write(config_path, entries)
    return [str(entry.get("source_name") or entry.get("unit_id")) for entry in cleared]


def choosing(config_path: Path, category: str) -> list[str]:
    """The downloads whose choice names `category`, as category_renamed
    would clear them."""
    return [
        str(entry.get("source_name") or entry.get("unit_id"))
        for entry in _read(config_path)
        if isinstance(entry.get("category"), str) and category_key(entry["category"]) == category_key(category)
    ]


@choice_files.serialized
def set_for(config_path: Path, *, unit_id: str, category: str, source_name: str) -> str:
    """Record where `unit_id` is to be filed, and return the category in
    force afterwards - `_UNSORTED` when the choice was the default (or
    empty), which clears any earlier entry rather than storing one.

    Raises CategoryRefused for a name the library would not accept as a
    folder. `source_name` is not used for anything: it is there so a
    person who opens the file sees which archive each sha1 belongs to."""
    if is_default(category.strip()):
        clear(config_path, unit_id)
        return UNSORTED_CATEGORY_NAME
    cleaned = clean(category)
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append(
        {"unit_id": unit_id, "category": cleaned, "source_name": source_name, "set_at": _now_iso()}
    )
    _write(config_path, entries)
    return cleaned


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Put this unit back in `_UNSORTED`. True when it had been elsewhere."""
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
