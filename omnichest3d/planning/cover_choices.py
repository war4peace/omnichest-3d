"""Which pack a picture the scan could not place belongs to, said by the
operator in the pre-check: the "Cover of…" choice on the picture's row.

WHAT A CHOICE IS. Two unit_ids: the picture's - the ORPHAN unit the scan
made of it - and the download it belongs with. Keyed by `unit_id`
(discovery/models._unit_id) because that is the only identifier either
carries from one scan to the next. The next scan attaches the picture to
that download exactly as it attaches a picture that arrived beside it
under its own name (discovery/scanner.py), so the run copies it into the
pack after compaction and deletes its source, like any other - nothing
about the run is new. The pack's name, category and set are the
download's own: a picture is a passenger, which is the whole difference
from putting it in a pack set.

Stored beside `pack_name_overrides.json` and the other choice files, for
the reasons they give: nothing has been accepted yet, a decision made in
the browser is one `omnichest3d run` in a terminal also honours, and it
survives a restart. A run forgets the entry once the download it names
is gone - the picture went with it.

A CHOICE TO LEAVE IT. A picture told only by its bytes whose name fits
one download is put with it by the scan, its box set to it, and the
admin can take that back. Taken back, the picture is left in the
download folder, and the entry says so - its target the empty id - so
the next scan does not put it there again. An empty target names no
download, so nothing forgets it but the picture itself leaving the
download folder.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "cover_choices.json"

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
        # with it: the worst it can cost is the choices in it, and the
        # next one rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get("covers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write(config_path: Path, entries: list[dict]) -> None:
    path = path_for(config_path)
    ordered = sorted(entries, key=lambda e: (str(e.get("source_name", "")).lower(), str(e.get("unit_id", ""))))
    payload = {"version": VERSION, "covers": ordered}
    choice_files.write(path, payload)


def load(config_path: Path) -> dict[str, str]:
    """The picture's unit_id -> the unit_id of the download it belongs
    with, or "" for a picture to leave in the download folder (`leave`).
    An entry missing either is dropped: this is on the read path of
    every pre-check and every run."""
    chosen: dict[str, str] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        target = entry.get("target_unit_id")
        left = entry.get("left") is True and target == ""
        if not isinstance(unit_id, str) or not unit_id or not isinstance(target, str) or not (target or left):
            logger.warning("ignoring cover choice %r", entry)
            continue
        chosen[unit_id] = target
    return chosen


@choice_files.serialized
def set_for(config_path: Path, *, unit_id: str, target_unit_id: str, source_name: str, target_name: str) -> None:
    """Record that the picture `unit_id` belongs with the download
    `target_unit_id`.

    `source_name` and `target_name` are not used for anything: they are
    there so a person who opens the file can read it."""
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append(
        {
            "unit_id": unit_id,
            "target_unit_id": target_unit_id,
            "source_name": source_name,
            "target_name": target_name,
            "set_at": _now_iso(),
        }
    )
    _write(config_path, entries)


@choice_files.serialized
def leave(config_path: Path, *, unit_id: str, source_name: str) -> None:
    """Record that the picture `unit_id` stays in the download folder,
    with no download: what its box says once a choice, or the scan's
    match, is taken back."""
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append({"unit_id": unit_id, "target_unit_id": "", "left": True, "source_name": source_name,
                    "set_at": _now_iso()})
    _write(config_path, entries)


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take the choice back: the picture is unplaced again. True when
    there was one."""
    entries = _read(config_path)
    kept = [entry for entry in entries if entry.get("unit_id") != unit_id]
    if len(kept) == len(entries):
        return False
    _write(config_path, kept)
    return True


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop every choice naming one of these units, as the picture or as
    the download it went with, and return how many went. Used by a
    finished run: a download it processed took its placed pictures into
    the pack and deleted them."""
    doomed = set(unit_ids)
    if not doomed:
        return 0
    entries = _read(config_path)
    kept = [
        entry
        for entry in entries
        if entry.get("unit_id") not in doomed and entry.get("target_unit_id") not in doomed
    ]
    if len(kept) == len(entries):
        return 0
    _write(config_path, kept)
    return len(entries) - len(kept)


def unit_ids(config_path: Path) -> set[str]:
    """Every picture and every download this file names, as `forget`
    matches them: a pre-check forgets each choice naming one it no
    longer finds in stl_dl (planning/spent_choices.forget_gone)."""
    return {
        entry[key]
        for entry in _read(config_path)
        for key in ("unit_id", "target_unit_id")
        # Not a picture's empty target (`leave`), which names no download.
        if isinstance(entry.get(key), str) and entry[key]
    }
