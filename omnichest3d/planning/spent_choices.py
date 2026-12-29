"""What was typed or chosen for a download, forgotten once the download is
gone: its name, pack set, tags, category, library, technology, overlap choice, the
pictures put with it and the approval to delete it - every one keyed by
the download's `unit_id`, and every one naming a file in stl_dl that is
not there any more. What a run wrote down of a set of volumes it could
not extract (planning/volumes_apart.py) is kept the same way.

Two things delete downloads, a run (execution/runner.py) and Delete now
(webui/held_deletions.py), and both forget through here, so a rule made for one
reaches the other. Delete now forgot only the joined archive's own entries -
neither those typed on its volumes' rows before the scan joined them, which the
run forgot, nor the library chosen for it, which the run forgot too - so a later
file saved under a volume's name came up in a pack set nobody had typed for it.

**A download that goes some other way** - deleted from the share in Windows, say -
is forgotten by the next pre-check that no longer finds it (`forget_gone`). Every
file is keyed by the download's name, so an entry outliving its download was given
to the next download of that name: a `Model.zip` named *Red Dragon* in *Dragons*,
tagged `nsfw` and then deleted by hand, gave all of it to the teapot saved as
`Model.zip` weeks later.

A download that is still there keeps everything, whatever stopped it: it
is waiting for that to be dealt with, and the operator should not have to
type it all again. A set that was held keeps every member's entry, which
is the whole point of holding one.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from pathlib import Path

from omnichest3d.discovery.models import IntakeUnit, unit_id_of_name
from omnichest3d.planning import (
    choice_files,
    cover_choices,
    delete_choices,
    name_overrides,
    overlap_choices,
    pack_categories,
    pack_libraries,
    pack_sets,
    pack_tags,
    pack_technologies,
    volumes_apart,
)

logger = logging.getLogger(__name__)

#: Every choice file, with what its entries are called in the log.
CHOICE_FILES = (
    (name_overrides, "hand-set pack name(s)"),
    (pack_sets, "pack set entr(y/ies)"),
    (pack_tags, "pre-check tag choice(s)"),
    (pack_categories, "pre-check category choice(s)"),
    (pack_libraries, "pre-check library choice(s)"),
    (pack_technologies, "pre-check technology choice(s)"),
    (overlap_choices, "overlap choice(s)"),
    (cover_choices, "picture placement(s)"),
    (delete_choices, "deletion approval(s)"),
    (volumes_apart, "set(s) whose volumes do not belong together"),
)


def spent_ids(unit_id: str, sources: Iterable[str | Path]) -> list[str]:
    """The ids a deleted download's choices may be kept under: its own,
    and - for a download of several files, the volumes of a set the scan
    joined - each file's as a download of its own, which the operator may
    have typed on before the join (pack_sets.as_scanned)."""
    names = [Path(source).name for source in sources]
    return [unit_id, *(unit_id_of_name(name) for name in names)] if len(names) > 1 else [unit_id]


def forget(config_path: Path, unit_ids: Iterable[str]) -> list[tuple[str, int]]:
    """Forget `unit_ids` in every choice file: (what, how many) for each
    file that held any of them."""
    unit_ids = list(unit_ids)
    forgotten = []
    for choices, what in CHOICE_FILES:
        count = choices.forget(config_path, unit_ids)
        if count:
            forgotten.append((what, count))
    return forgotten


def in_use(units: Iterable[IntakeUnit]) -> set[str]:
    """Every id an entry for a download of this scan may be kept under:
    its own, each of its files' (spent_ids), and each picture's or
    video's beside it, which a "Cover of…" choice names as the orphan it
    was before the choice placed it (cover_choices)."""
    ids: set[str] = set()
    for unit in units:
        ids.update(spent_ids(unit.unit_id, (source.path for source in unit.sources)))
        ids.update(unit_id_of_name(sidecar.file.name) for sidecar in (*unit.cover_images, *unit.cover_videos))
    return ids


def forget_gone(config_path: Path, stl_dl: Path, units: list[IntakeUnit]) -> list[tuple[str, int]]:
    """Forget, in every choice file, each entry whose download is not in
    this scan of `stl_dl`, neither a download of it nor a file of one:
    (what, how many) for each file that held any.

    A download folder that holds nothing, on the system disk, forgets
    nothing: that is what a share that is not mounted leaves, its mount
    point an empty folder, and it must never read as every download
    deleted. Once anything is there again, the next pre-check forgets
    what is gone."""
    with choice_files.LOCK:
        held: set[str] = set()
        for choices, _what in CHOICE_FILES:
            held |= choices.unit_ids(config_path)
        gone = held - in_use(units)
        if not gone:
            return []
        if not units and _on_the_system_disk(stl_dl):
            logger.warning(
                "kept what was typed for %d download(s) no longer in %s: it holds nothing, and is on "
                "the system disk, as the mount point of a share that is not mounted is",
                len(gone),
                stl_dl,
            )
            return []
        return forget(config_path, gone)


def _on_the_system_disk(folder: Path) -> bool:
    """Whether `folder` is on the filesystem `/` is on: where the mount
    point of a share that is not mounted is. One that cannot be asked
    counts as on it."""
    try:
        return os.stat(folder).st_dev == os.stat("/").st_dev
    except OSError:
        return True
