"""Files a filesystem keeps for a handle still open after its name was deleted,
and the folders a delete had to leave because of them.

**What they are.** Delete a file that something still has open - a slicer
reading it over SMB, Plex, a container - and the file cannot go yet. Unraid's
user shares are FUSE (`shfs`), and libfuse renames it to
`.fuse_hiddenXXXXXXXXXXXXXXXX`; an NFS client renames it to `.nfsXXXX…`. Either
goes by itself when the last handle closes. Neither can be removed before that:
unlinking one only hides it again under a new name (one outlived 400 s of
tries). So they are left to go by themselves. The tool's own copies make none
(omnichest3d/copying.py); something outside the tool still can.

**What the tool does with them.** Never deletes one, never counts one as
content, and never takes a folder holding nothing else for a pack or a
download. A delete whose only leftovers are these is a delete done
(deletions.Removal.done); its folder is remembered here, in
`locked_leftovers.json`, and removed by sweep() once they have gone - at
the start of every run, every reading of a library, and every server
start. Without that, the empty folder left behind would be adopted by
the next reading as a pack with no models, under the deleted pack's
name.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from pathlib import Path

from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

#: libfuse's `.fuse_hidden` + 16 hex digits, and the NFS client's `.nfs`
#: + its hex digits.
_LOCKED_NAME = re.compile(r"\.(?:fuse_hidden|nfs)[0-9A-Fa-f]{6,}")

FILE_NAME = "locked_leftovers.json"


def is_locked_leftover(name: str) -> bool:
    """Whether a file's name is one a filesystem gives a file it keeps for
    a handle still open after the file was deleted."""
    return _LOCKED_NAME.fullmatch(name) is not None


def files_below(folder: Path) -> tuple[list[str], list[str]]:
    """(other files, locked leftovers) below `folder`, by their paths inside
    it. Stops at the first other file when that is all a caller asks -
    see holds_only_locked_leftovers."""
    others: list[str] = []
    locked: list[str] = []

    def walk(current: Path) -> None:
        try:
            entries = list(os.scandir(current))
        except OSError:
            return
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            path = Path(entry.path)
            if stat.S_ISDIR(st.st_mode):
                walk(path)
            elif is_locked_leftover(entry.name):
                locked.append(path.relative_to(folder).as_posix())
            else:
                others.append(path.relative_to(folder).as_posix())

    walk(folder)
    return others, locked


def holds_only_locked_leftovers(folder: Path) -> bool:
    """A folder with at least one locked leftover below it and no other
    file: what a delete leaves while something holds a file open."""
    others, locked = files_below(folder)
    return bool(locked) and not others


def _path(config_path: Path) -> Path:
    return config_path / FILE_NAME


def _load(config_path: Path) -> list[str]:
    try:
        return [str(name) for name in json.loads(_path(config_path).read_text(encoding="utf-8")).get("folders", [])]
    except FileNotFoundError:
        return []
    except Exception:  # noqa: BLE001 - a damaged record is not worth stopping a delete for
        logger.exception("could not read %s; starting it again", _path(config_path))
        return []


@choice_files.serialized
def remember(config_path: Path, folder: Path) -> None:
    """A folder a delete left because of locked leftovers in it, to be
    removed once they have gone."""
    folders = _load(config_path)
    if str(folder) not in folders:
        folders.append(str(folder))
        choice_files.write(_path(config_path), {"folders": folders})
    logger.info("%s keeps files still open elsewhere; it goes once they close", folder)


def _remove_empty(folder: Path) -> None:
    """Every folder below `folder`, and `folder`, removed bottom-up when
    empty. A locked leftover is never touched, so a folder holding one
    stays."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            _remove_empty(Path(entry.path))
    try:
        os.rmdir(folder)
    except OSError:
        pass


@choice_files.serialized
def sweep(config_path: Path) -> list[Path]:
    """Each remembered folder removed if its locked leftovers have gone,
    and forgotten once it is gone; one that has been given another file
    meanwhile is not the delete's anymore, and is forgotten untouched.
    Never raises. The folders removed."""
    try:
        folders = _load(config_path)
        if not folders:
            return []
        kept: list[str] = []
        removed: list[Path] = []
        for name in folders:
            folder = Path(name)
            if not os.path.lexists(folder):
                continue
            others, _locked = files_below(folder)
            if others:
                logger.info("%s holds files again; not removing it", folder)
                continue
            _remove_empty(folder)
            if os.path.lexists(folder):
                kept.append(name)
            else:
                removed.append(folder)
                logger.info("removed %s now that the files held open in it have closed", folder)
        if kept != folders:
            choice_files.write(_path(config_path), {"folders": kept})
        return removed
    except Exception:  # noqa: BLE001 - a run or a reading must not stop for a tidy
        logger.exception("could not sweep the folders left by locked files")
        return []
