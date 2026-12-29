"""The scratch folders the tool makes, and their removal.

**What they are.** *Process archives* and its look unpack each archive into a
folder of their own under `stl_tmp` (`.omnichest-archives-`,
`.omnichest-archives-look-`), and a pre-check pulls an archive inside an archive
out into one (`.dryrun-nested-`), to learn its size. Each is removed when the
work is done. A run has a folder of its own too, `omnichest-<run id>`, cleared
at its end by `clear`; it is not written down here, since a pack left in it for
review stays, and a run cut off is tidied up, folder and all, by
execution/cut_off_run.py.

**A removal that cannot fail quietly.** An archive can store its folders
read-only, mode 555, and a file cannot be unlinked from such a folder.
`shutil.rmtree(ignore_errors=True)` then fails without a word and leaves the
whole tree. Root is the one account no mode stops, so it shows only where the
tool runs as another: on an NFS share that turns root into 65534, and in a
container, which runs as 99:100. remove_tree makes each folder in the tree
writable first, as execution/arrivals.py does before it unlinks, and logs what
still stays.

**A restart's leftovers go at the next start.** A restart in the middle of the
work leaves its folder, and nothing else would remove it. So each folder is
written down in the install's own config folder, `scratch_folders.json`, before
it is used, with the process making it, and struck off once it is gone. The
server's start (appdata.tidy_at_start) removes each one whose process is gone.
Two installs can share `stl_tmp`, so a start removes only what its own install
wrote down, never another's by its name. A folder of this very process is left
alone while the process uses it (IN_USE): a Restart is an exec in the same
process, with the same number and start, and a folder it wrote down before is
not in use any more.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

from omnichest3d import access_problems
from omnichest3d.execution.run_state import an_omnichest3d_process, process_started
from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)

FILE_NAME = "scratch_folders.json"

#: The folder in a run's own where it joins an archive that comes in
#: numbered parts, before unpacking it.
RUN_SCRATCH_NAME = "_scratch"

#: The folders this process made and uses now, by their paths.
IN_USE: set[str] = set()
_IN_USE_LOCK = threading.Lock()


def make(config_path: Path | None, parent: Path, prefix: str) -> Path:
    """A new scratch folder in `parent`, written down for the next start to
    remove should a restart leave it. `config_path` None writes nothing
    down: a caller with no install of its own, as a test."""
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=parent, prefix=prefix))
    with _IN_USE_LOCK:
        IN_USE.add(str(folder))
    if config_path is not None:
        _write_down(config_path, folder)
    return folder


def remove(config_path: Path | None, folder: Path) -> bool:
    """A scratch folder `make` gave removed, and struck off once it is gone.
    Whether it is gone. One that stays is left written down, for the next
    start to try again."""
    gone = remove_tree(folder)
    with _IN_USE_LOCK:
        IN_USE.discard(str(folder))
    if gone and config_path is not None:
        _strike_off(config_path, folder)
    return gone


def remove_tree(folder: Path) -> bool:
    """`folder` and everything in it removed, each folder in it made
    writable first; what stays is logged through access_problems, once a
    file. Whether it is gone. Never raises."""
    try:
        _make_writable(folder)

        def failed(_function, path: str, exc: BaseException) -> None:
            if isinstance(exc, OSError) and not access_problems.is_absent(exc):
                access_problems.report(path, exc, doing="delete")

        shutil.rmtree(folder, onexc=failed)
    except Exception:  # noqa: BLE001 - a cleanup never stops the work it follows
        logger.exception("could not remove the scratch folder %s", folder)
    return not os.path.lexists(folder)


def clear(folder: Path, recorded: Iterable[Path]) -> bool:
    """A run's own folder in stl_tmp cleared: each recorded folder in it
    that is still there removed, then the folder itself. Anything else in
    it is not the run's, so it keeps the folder, and the log names it.
    Whether the folder is gone.

    Never raises: a folder that cannot be looked into or removed is logged
    and left, since a clean-up never fails the work it follows."""
    for path in recorded:
        if os.path.lexists(path):
            remove_tree(path)
    try:
        folder.rmdir()
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            access_problems.report(folder, exc, doing="remove")
            return False
    try:
        names = sorted(child.name for child in folder.iterdir())
    except OSError as exc:
        access_problems.report(folder, exc, doing="look into")
        return False
    shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
    logger.info("kept the run's folder %s, which still holds %s", folder, shown)
    return False


def _make_writable(folder: Path) -> None:
    """Each folder in the tree given its owner's read, write and search,
    top down, so each can be listed and emptied. A link is never followed
    nor changed, and a folder another account owns is left as it is: its
    removal then fails, and is logged."""
    pending = [str(folder)]
    while pending:
        current = pending.pop()
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            continue
        if not stat.S_ISDIR(mode):
            continue
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            try:
                os.chmod(current, stat.S_IMODE(mode) | stat.S_IRWXU)
            except OSError:
                pass
        try:
            with os.scandir(current) as entries:
                pending.extend(entry.path for entry in entries if entry.is_dir(follow_symlinks=False))
        except OSError:
            pass


@choice_files.serialized
def sweep(config_path: Path) -> list[Path]:
    """Each folder written down removed when the process that made it is
    gone, and struck off once it is gone. Never raises. The folders
    removed."""
    try:
        written = _load(config_path)
        if not written:
            return []
        kept: list[dict] = []
        removed: list[Path] = []
        for entry in written:
            folder = Path(entry["path"])
            if _in_use(entry):
                kept.append(entry)
            elif not os.path.lexists(folder):
                continue  # gone already, so only struck off
            elif remove_tree(folder):
                removed.append(folder)
            else:
                kept.append(entry)
        if kept != written:
            choice_files.write(_path(config_path), {"folders": kept})
        for folder in removed:
            logger.info("removed the scratch folder %s, which a stop of the tool left", folder)
        return removed
    except Exception:  # noqa: BLE001 - a start must not stop for a tidy
        logger.exception("could not remove the scratch folders a stop of the tool left")
        return []


def _in_use(entry: dict) -> bool:
    """Whether the process that wrote `entry` down still uses its folder:
    another live process of this tool, or this one while it does."""
    pid, started = entry.get("pid"), entry.get("started")
    if pid == os.getpid() and started == process_started(os.getpid()):
        with _IN_USE_LOCK:
            return entry["path"] in IN_USE
    return isinstance(pid, int) and an_omnichest3d_process(pid, started)


def _path(config_path: Path) -> Path:
    return config_path / FILE_NAME


def _load(config_path: Path) -> list[dict]:
    try:
        folders = json.loads(_path(config_path).read_text(encoding="utf-8")).get("folders", [])
    except FileNotFoundError:
        return []
    except Exception:  # noqa: BLE001 - a damaged record is not worth stopping the work for
        logger.exception("could not read %s; starting it again", _path(config_path))
        return []
    return [entry for entry in folders if isinstance(entry, dict) and isinstance(entry.get("path"), str)]


@choice_files.serialized
def _write_down(config_path: Path, folder: Path) -> None:
    try:
        written = _load(config_path)
        written.append({"path": str(folder), "pid": os.getpid(), "started": process_started(os.getpid())})
        choice_files.write(_path(config_path), {"folders": written})
    except Exception:  # noqa: BLE001 - the work goes on; only a restart's leftover would stay
        logger.exception("could not write down the scratch folder %s", folder)


@choice_files.serialized
def _strike_off(config_path: Path, folder: Path) -> None:
    try:
        written = _load(config_path)
        kept = [entry for entry in written if entry["path"] != str(folder)]
        if kept != written:
            choice_files.write(_path(config_path), {"folders": kept})
    except Exception:  # noqa: BLE001 - written down, it is only tried again at the next start
        logger.exception("could not strike off the scratch folder %s", folder)
