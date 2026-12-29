"""The converted-mesh cache for the 3D viewer.

Every non-STL model the viewer draws is converted once and kept as
binary STL under `<config_path>/mesh-cache/`, so opening it a second time
costs a file read rather than another VTK/assimp parse. The file's name
carries the source's identity - `{model_id}-{st_mtime_ns}-{st_size}-full
-m{MESH_EXPORT_VERSION}.stl` - so a re-imported source, or a bumped
converter version, misses and rebuilds rather than serving a stale mesh.

Pruning follows appdata.py's rule for anything this tool deletes: it
removes only what it can positively identify as its own - a name that
matches that exact pattern, or the temporary name a build writes under,
`.<that name>.<32 hex>.tmp`, once an hour old - and leaves everything
else in the folder untouched. "Delete a directory under appdata" is not
a power this should have.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import stat
import time
from pathlib import Path
from uuid import uuid4

from starlette.responses import FileResponse

from omnichest3d.webui.mesh_export import MESH_EXPORT_VERSION

logger = logging.getLogger(__name__)

_CACHE_DIR_NAME = "mesh-cache"

#: A cache file's name, and nothing else. model_id, mtime-ns and size are
#: all integers; the version is too, and the `kind` segment (lowercase
#: letters and digits) is the mesh's flavour - "full" for the
#: orientation-agnostic mesh the viewer draws, or an "up<code>" token for
#: the baked-upright download (routes_library.py). prune_mesh_cache
#: removes only files whose whole name matches this, so a stray file
#: dropped in the folder survives.
_NAME_RE = re.compile(r"\d+-\d+-\d+-[0-9a-z]+-m\d+\.stl")

#: The temporary name get_or_build writes a mesh under before renaming it
#: into place, and nothing else. Its `finally` removes it when the build
#: fails; a server killed meanwhile, by a restart or the out-of-memory
#: killer, leaves it, and the leading dot keeps it out of _NAME_RE.
_TEMPORARY_RE = re.compile(rf"\.{_NAME_RE.pattern}\.[0-9a-f]{{32}}\.tmp")

#: How old a temporary file must be before the prune takes it for one a
#: killed server left. A conversion runs out of time long before: 120 s
#: plus 1 s per 2 MB of mesh, about 10 minutes at the viewer's 1 GB limit.
TEMPORARY_LEFT_AFTER_SECONDS = 3600


def cache_dir(config_path: Path) -> Path:
    return config_path / _CACHE_DIR_NAME


def cache_name(model_id: int, st_mtime_ns: int, st_size: int, kind: str = "full") -> str:
    return f"{model_id}-{st_mtime_ns}-{st_size}-{kind}-m{MESH_EXPORT_VERSION}.stl"


def cache_path(
    config_path: Path, model_id: int, st_mtime_ns: int, st_size: int, kind: str = "full"
) -> Path:
    return cache_dir(config_path) / cache_name(model_id, st_mtime_ns, st_size, kind)


def is_kept(config_path: Path, model_id: int, stat_result: os.stat_result, kind: str = "full") -> bool:
    """Whether get_or_build would hand back a mesh it holds, building
    nothing: such a model needs none of a conversion's memory."""
    return cache_path(config_path, model_id, stat_result.st_mtime_ns, stat_result.st_size, kind).exists()


def get_or_build(
    config_path, model_id, stat_result, cap_bytes, build, kind: str = "full", slot=None
) -> Path:
    """The cached binary STL for this source, building it if absent.

    `build(destination)` writes the mesh to the path it is handed and
    returns its triangle count (ignored here). It is called at most once;
    a hit refreshes the file's modification time so the least recently
    viewed mesh is the first the cap evicts.

    `slot` is the converter's ConversionSlot, held across a second look
    at the cache and the build. Two requests for the same uncached model
    used to convert it twice: the second waited for the slot behind the
    first and then built again, although the file it wanted had just
    appeared. Holding the slot for the re-check is what makes the second
    one find it. A hit never waits for it.

    **A mesh larger than the cap is not kept**. Kept, the prune after it
    removed every other entry and then the mesh itself, and the answer
    was a 500 after the conversion's minutes. It stays under its
    temporary name (`passing`), and the caller sends it with
    MeshResponse, which removes it once the answer ends; a server stopped
    meanwhile leaves it to the prune's hourly rule. It is built again
    each time it is asked for. The prune after a mesh kept never takes
    that mesh.
    """
    target = cache_path(
        config_path, model_id, stat_result.st_mtime_ns, stat_result.st_size, kind
    )
    if target.exists():
        _touch(target)
        return target

    with slot.hold() if slot is not None else contextlib.nullcontext():
        if target.exists():
            _touch(target)
            return target
        directory = target.parent
        directory.mkdir(parents=True, exist_ok=True)
        # A unique temp name in the SAME directory, so the rename into place
        # is atomic and two requests for the same uncached model cannot write
        # over each other's half-built file. The leading dot and .tmp suffix
        # keep it clear of _NAME_RE, so a prune racing the build leaves it be.
        tmp = directory / f".{target.name}.{uuid4().hex}.tmp"
        over = False
        try:
            build(tmp)
            size = tmp.stat().st_size
            over = 0 < cap_bytes < size
            if not over:
                os.replace(tmp, target)
        finally:
            if not over:
                tmp.unlink(missing_ok=True)
    if over:
        logger.info(
            "a mesh of %d bytes is over the mesh cache's %d: sent from %s and not kept", size, cap_bytes, tmp.name
        )
        return tmp

    prune_mesh_cache(config_path, cap_bytes, keep=target)
    return target


def passing(path: Path) -> bool:
    """Whether a mesh get_or_build handed back is one only this answer
    uses, over the cap and not kept, rather than the cache's."""
    return _TEMPORARY_RE.fullmatch(path.name) is not None


def discard(path: Path) -> None:
    """A mesh get_or_build handed back and not sent: removed when it is
    not the cache's."""
    if passing(path):
        path.unlink(missing_ok=True)


class MeshResponse(FileResponse):
    """A mesh get_or_build handed back, sent; one not kept (`passing`) is
    removed once the answer ends, sent whole or not. A background task
    would not do: it runs only after a whole answer, and a browser that
    goes away half-way would leave the file."""

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            discard(Path(self.path))


def prune_mesh_cache(config_path: Path, cap_bytes: int, keep: Path | None = None) -> int:
    """Remove cache files, oldest by modification time first, until the
    folder is under `cap_bytes`. Returns how many were removed. `0` (or
    less) means no cap. Only files matching a cache name are ever touched,
    and, cap or none, a build's temporary file an hour old or older, which
    only a server stopped mid-build leaves.

    `keep` is the mesh just built, counted and never removed, whatever the
    clock says of its age: it is the file about to be sent.
    """
    directory = cache_dir(config_path)
    if not directory.is_dir():
        return 0
    _remove_temporary_files_left(directory)
    if cap_bytes <= 0:
        return 0

    entries: list[tuple[float, int, Path]] = []
    total = 0
    for entry in directory.iterdir():
        if not (entry.is_file() and _NAME_RE.fullmatch(entry.name)):
            continue
        try:
            stat_result = entry.stat()
        except OSError:
            continue
        entries.append((stat_result.st_mtime, stat_result.st_size, entry))
        total += stat_result.st_size

    if total <= cap_bytes:
        return 0

    entries.sort()  # oldest modification time first
    removed = 0
    for _mtime, size, entry in entries:
        if total <= cap_bytes:
            break
        if entry == keep:
            continue
        try:
            entry.unlink()
        except OSError:
            continue
        total -= size
        removed += 1
    if removed:
        logger.info("pruned %d mesh-cache file(s) to stay under %d bytes", removed, cap_bytes)
    return removed


def _remove_temporary_files_left(directory: Path) -> int:
    """Remove the temporary files a build left when the server stopped
    under it, an hour old or older; a younger one may be a build still
    writing. Returns how many were removed."""
    before = time.time() - TEMPORARY_LEFT_AFTER_SECONDS
    removed = 0
    freed = 0
    for entry in directory.iterdir():
        if not _TEMPORARY_RE.fullmatch(entry.name):
            continue
        try:
            stat_result = entry.lstat()
            if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_mtime > before:
                continue
            entry.unlink()
        except OSError:
            continue
        removed += 1
        freed += stat_result.st_size
    if removed:
        logger.info(
            "removed %d mesh-cache temporary file(s), %d bytes, left by a conversion the server stopped under",
            removed,
            freed,
        )
    return removed


def _touch(path: Path) -> None:
    try:
        os.utime(path, None)
    except OSError:
        pass
