"""What a clean-up step's look found, kept for its page and its action:
one envelope for every look's record.

A look writes what it found to `<config>/<folder>/<library id>.json`,
the step's page draws from it, and the step's action is held to it. The
envelope is the same for every look: the library's path when it looked
(a record of a path the library no longer has is no record), the moment
it finished, a version where its kind has one, and the look's own body
beside them. This module owns that envelope and knows nothing about any
body: each look keeps its own `Record`, how it writes the body and how it
reads it back (`decode`).

- **Written whole**, through `choice_files.write` - a temporary file of
  this writer's own, then a rename - under `choice_files.LOCK`, so a
  record read while another is written is the old one or the new one,
  never half of either, and a read-change-write of a record (the
  Duplicates page's left-out boxes) can hold the lock across all three.
  ASCII-escaped, so a name that is not UTF-8 - a lone surrogate, as
  Python reads one - is written and read back.
- **Read once per look**: the Libraries page asks every record on each
  3-second poll, so a record read is kept by its file's identity (inode,
  size, modification time) and parsed again only when the file is
  another one. Every type a record decodes into is frozen, so one kept
  is safe to hand out again.
- **One warning per damaged record**, the first time it is read: a file
  that is there and is not a record of its kind is named, and the page
  asks for a new look.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from omnichest3d.planning import choice_files

if TYPE_CHECKING:
    from omnichest3d.library_folders import LibraryFolder

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class Kind:
    """Where one look's records live, and the shape they must have."""

    #: The folder under the config folder.
    folder: str
    #: After the library's id in the file's name.
    suffix: str = ""
    #: Written into every record, and a record of another version read as
    #: none. Part of the kind, so a save cannot write one load does not ask.
    version: int | None = None
    #: The stamp's name before the record took the envelope's: read, never
    #: written.
    stamp_was: str | None = None

    def path(self, config_path: Path, folder_id: int) -> Path:
        return Path(config_path) / self.folder / f"{folder_id}{self.suffix}.json"


ARCHIVES = Kind("archives")
#: The stamp alone: the Extensions step's lists are the index's own.
EXTENSIONS = Kind("extensions")
JUNK = Kind("junk")
MACOS_LEFTOVERS = Kind("macos_leftovers", stamp_was="read_at")
COMPACTION = Kind("compaction")
COPIES = Kind("duplicates")
#: Beside the copies record. The version is counted up when a look finds
#: or proposes something else than before. A record of an older version is
#: read as no look at all, and the page asks for another.
PAIRS = Kind("duplicates", "-pairs", version=4)
WINDOWS_NAMES = Kind("windows_names")

#: Every look's records: what `forget_every` forgets, and the only kinds
#: `save` writes, so a ninth look is listed here or cannot save.
KINDS = (ARCHIVES, EXTENSIONS, JUNK, MACOS_LEFTOVERS, COMPACTION, COPIES, PAIRS, WINDOWS_NAMES)

_ENVELOPE = frozenset({"library_path", "looked_at", "version"})


def stamp() -> str:
    """The moment a look finished, as its record keeps it: ISO 8601, UTC,
    to the microsecond, so two looks within a second never share one. The
    copies and pairs records share one stamp, so the look makes it and
    hands it to `save`."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def save(
    config_path: Path,
    kind: Kind,
    *,
    folder_id: int,
    library_path: str,
    looked_at: str,
    body: dict[str, Any],
) -> None:
    """The library's record of `kind`, replacing the last: the envelope,
    and the body's keys beside it."""
    if kind not in KINDS:
        raise ValueError(f"{kind} is not in look_records.KINDS, so forget_every would never forget it")
    taken = (_ENVELOPE | {kind.stamp_was}) & body.keys()
    if taken:
        raise ValueError(f"a record's body cannot use the envelope's names: {sorted(taken)}")
    doc: dict[str, Any] = {"library_path": library_path, "looked_at": looked_at}
    if kind.version is not None:
        doc["version"] = kind.version
    doc.update(body)
    path = kind.path(config_path, folder_id)
    with choice_files.LOCK:
        choice_files.write(path, doc, indent=None, ensure_ascii=True)
        _drop(path)


def load(
    config_path: Path,
    kind: Kind,
    library: LibraryFolder,
    decode: Callable[[str, dict[str, Any]], T],
) -> T | None:
    """The library's record of `kind`, as `decode(looked_at, doc)` makes it
    from the record's moment and its whole document; or None - no record,
    one of a path the library no longer has, or one that is not of this
    kind's shape (another version, no moment, or a body `decode` refuses
    with KeyError, TypeError or ValueError)."""
    path = kind.path(config_path, library.id)
    asked = str(library.path)
    try:
        handle = open(path, "rb")  # noqa: SIM115 - read whole below, with its identity
    except OSError:
        return None
    with handle:
        found = os.fstat(handle.fileno())
        identity = (found.st_ino, found.st_size, found.st_mtime_ns)
        with _kept_lock:
            kept = _kept.get(path)
        if kept is not None and kept[0] == identity and kept[1] == asked:
            return kept[2]
        try:
            data = handle.read()
        except OSError:
            return None
    value = _decoded(path, kind, asked, data, decode)
    with _kept_lock:
        _kept[path] = (identity, asked, value)
    return value


def forget(config_path: Path, kind: Kind, folder_id: int) -> None:
    """The library's record of `kind`, gone with the library (forget_library)."""
    path = kind.path(config_path, folder_id)
    with choice_files.LOCK:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        _drop(path)


def forget_every(config_path: Path, folder_id: int) -> None:
    """Every look's record of the library: what goes when its last pack
    does (forget_library)."""
    for kind in KINDS:
        forget(config_path, kind, folder_id)


def fingerprint(looked_at: str | None, lines: Iterable[str]) -> str:
    """What an action is held to: the look's moment, when its list came
    from a look, and each line the page showed - the action makes the list
    again and refuses when the two differ. `looked_at` is None for a list
    that is the index's own, the Extensions step's.

    SHA-1, and not for security: it tells a changed list from the one
    shown, and guards nothing against anyone."""
    digest = hashlib.sha1(usedforsecurity=False)
    if looked_at:
        digest.update(looked_at.encode())
    for line in lines:
        digest.update(line.encode("utf-8", "surrogateescape") + b"\n")
    return digest.hexdigest()


# --- what was read, kept ----------------------------------------------------------------

#: path -> (the file's identity, the library path asked for, what was made of it).
_kept: dict[Path, tuple[tuple[int, int, int], str, Any]] = {}
_kept_lock = threading.Lock()


def _drop(path: Path) -> None:
    with _kept_lock:
        _kept.pop(path, None)


def _decoded(path: Path, kind: Kind, asked: str, data: bytes, decode: Callable[[str, dict[str, Any]], T]) -> T | None:
    try:
        doc = json.loads(data)
    except ValueError:
        logger.warning("the record %s could not be read; the next look writes it again", path)
        return None
    if not isinstance(doc, dict):
        logger.warning("the record %s is not a record; the next look writes it again", path)
        return None
    if doc.get("library_path") != asked:
        return None
    if doc.get("version") != kind.version:
        logger.info("the record %s was written by an older look; the next look writes it again", path)
        return None
    looked_at = doc.get("looked_at", doc.get(kind.stamp_was) if kind.stamp_was else None)
    if not isinstance(looked_at, str):
        logger.warning("the record %s says no moment; the next look writes it again", path)
        return None
    try:
        return decode(looked_at, doc)
    except (KeyError, TypeError, ValueError):
        logger.warning("the record %s could not be read; the next look writes it again", path)
        return None
