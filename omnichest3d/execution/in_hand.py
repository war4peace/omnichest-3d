"""What is being done on the shares, written down before it begins, so
that the next start can finish it: a copy to another disk, or into a pack
(library_moves.in_hand), and a merge of packs (merge.apply_merge).

A file for each, in a folder of the config folder, so that two never wait
for or write over one another, with the process that makes it: one that
is still being made is its own process's to finish. A category's rename
and merge keep theirs in a file apiece (category_folders.write_down):
each is one job at a time, and the server's alone.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from collections.abc import Iterator
from pathlib import Path

from omnichest3d.execution.run_state import an_omnichest3d_process, process_started
from omnichest3d.planning import choice_files

logger = logging.getLogger(__name__)


def write_down(config_path: Path, folder: str, entry: dict) -> Path:
    """`entry` in a file of its own below `folder`, and where: to be
    removed once it is done."""
    record = config_path / folder / f"{secrets.token_hex(6)}.json"
    # Escaped, since a name need not be UTF-8.
    pid = os.getpid()
    choice_files.write(record, {**entry, "pid": pid, "started": process_started(pid)}, ensure_ascii=True)
    return record


def cut_off(config_path: Path, folder: str, holds: dict[str, type | tuple[type, ...]]) -> Iterator[tuple[Path, dict]]:
    """Each entry below `folder` that no process is making anymore, with
    what it `holds`, and its file. For a start, before anything begins: an
    entry of this very process is one a Restart cut off, which keeps the
    number. A file that cannot be read is no reason for the server not to
    start."""
    for record in sorted((config_path / folder).glob("*.json")):
        try:
            entry = json.loads(record.read_text(encoding="utf-8"))
            if not all(isinstance(entry.get(key, ...), kind) for key, kind in {**holds, "pid": int}.items()):
                raise ValueError("it is not one of these")
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("ignoring unreadable %s: %s", record, exc)
            continue
        started = entry.get("started")
        if entry["pid"] == os.getpid() or not an_omnichest3d_process(
            entry["pid"], started if isinstance(started, int) else None
        ):
            yield record, entry
