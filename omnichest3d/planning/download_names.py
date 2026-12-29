"""A download whose own name is not UTF-8, renamed in stl_dl to its
reading in a DOS code page before a pre-check or a run scans the folder.

Python reads such a name with a lone surrogate for each byte that is not
UTF-8, and no unit id, row, page or log line can hold it as text: one
`T\\xeate.stl` beside `Knight.stl` stopped every pre-check and every
run, and nothing could be imported until someone found the file and
renamed it by hand. A name inside a download is read in `stl_tmp` on the
way in (execution/dos_names.py); the download's own name is read here,
by the same rule and in the same code pages, with ` (2)` for a name
already taken.

**Renamed, not left out.** The download's row appears under its reading,
with every choice a row has, and a note saying what it was called. So
the pre-check renames it, the one change it makes in `stl_dl`, where
otherwise the tool only deletes.

**Remembered while it is there.** The pre-check that renames a download
is seldom the run that files it, so what each was called is kept in
`download_names_read.json` until the name leaves the top of `stl_dl`.
Every later pre-check's row says it, and the run's report lists it under
*Names read in an old code page*, with the names inside a download. A
batch with no such name reads nothing and writes nothing.

**Where the folder refuses the rename**, the download stays as it is,
and the reason is logged. The scanner passes it over
(access_problems.nameable), and the pre-check lists it under *Attention
required*, saying to rename it. Every other download goes on.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import access_problems
from omnichest3d.execution import dos_names
from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILENAME = "download_names_read.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, as in
#: the choice files.
VERSION = 1


@dataclass(frozen=True)
class Readings:
    #: The name each renamed download has now, at the top of stl_dl ->
    #: (what it was called, each byte that is not UTF-8 as `\\xNN`; the
    #: code page it was read in).
    read: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: Each download the folder would not rename, its name as
    #: access_problems.shown writes it.
    not_read: list[str] = field(default_factory=list)


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def read(stl_dl: Path, config_path: Path) -> Readings:
    """Every file and folder at the top of `stl_dl` whose name is not
    UTF-8, renamed to its reading, with what each renamed download still
    there was called, now or by an earlier pre-check."""
    folder = os.fsencode(stl_dl)
    renamed: dict[str, tuple[str, str]] = {}
    not_read: list[str] = []
    for raw in sorted(os.listdir(folder)):
        if dos_names.is_utf8(raw):
            continue
        was = access_problems.shown(os.fsdecode(raw))
        try:
            done = dos_names.rename(folder, raw)
        except OSError as exc:
            if access_problems.is_absent(exc):
                continue
            not_read.append(was)
            access_problems.logger.warning(
                "cannot rename %s in the download folder, whose name is not UTF-8: %s",
                was,
                access_problems.describe(os.fsdecode(os.path.join(folder, raw)), exc),
            )
            continue
        renamed[done.new.name] = (was, done.code_page)
        logger.info(
            "renamed %s in the download folder to %s: its name was not UTF-8, read in code page %s",
            was,
            done.new.name,
            done.code_page,
        )
    return Readings(_remembered(stl_dl, config_path, renamed), not_read)


def _remembered(
    stl_dl: Path, config_path: Path, renamed: dict[str, tuple[str, str]]
) -> dict[str, tuple[str, str]]:
    """`renamed`, and what an earlier pre-check renamed, for each name
    still at the top of `stl_dl`; the file written back when that
    changes."""
    with choice_files.LOCK:
        kept = _load(config_path)
        if not kept and not renamed:
            return {}
        present = set(os.listdir(stl_dl))
        read = {name: was for name, was in kept.items() if name in present} | renamed
        if read != kept:
            try:
                choice_files.write(
                    path_for(config_path),
                    {
                        "version": VERSION,
                        "read": {
                            name: {"was": was, "code_page": page} for name, (was, page) in sorted(read.items())
                        },
                    },
                )
            except OSError as exc:
                # The note is lost, never the download: its name is read
                # already, and the next pre-check tries the file again.
                logger.warning("could not write %s: %s", path_for(config_path), exc)
    return read


def _load(config_path: Path) -> dict[str, tuple[str, str]]:
    path = path_for(config_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A mangled file costs only the notes, never a pre-check.
        logger.warning("ignoring unreadable %s", path)
        return {}
    entries = data.get("read") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {
        name: (entry["was"], entry["code_page"])
        for name, entry in entries.items()
        if isinstance(entry, dict) and isinstance(entry.get("was"), str) and isinstance(entry.get("code_page"), str)
    }
