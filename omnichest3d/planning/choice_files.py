"""What the pre-check's choice files share: `pack_name_overrides.json`,
`pack_sets.json`, `pack_tags.json`, `pack_categories.json`,
`pack_libraries.json`, `pack_technologies.json`, `overlap_choices.json`,
`cover_choices.json` and `delete_choices.json` are each read, changed and
written back whole by the box that edits them, and `volumes_apart.json`
by a run.

**Two saves of one box can arrive together.** A box posts itself on
`change` and on `submit`, and pressing Enter fires both; htmx drops the
first on the browser's side, but the server has usually started it. If
both wrote the same `<file>.json.partial` and renamed it into place, the
second rename would find nothing to move - a 500, and a cell that never
comes back. And two edits of one file read at the same moment would each
write back what it read, so one of them would be lost.

So every change is made under one lock, and every write goes through a
temporary file of its own. One lock for all ten files, because a save
holds it for one small read and one small write, and nothing is gained
by letting two of them interleave.
"""

from __future__ import annotations

import functools
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

#: Held for the whole of a read-change-write, so a save never writes back
#: a file another save changed after it was read. Re-entrant: `clear` is
#: `forget` in every one of the modules.
LOCK = threading.RLock()

F = TypeVar("F", bound=Callable)


def serialized(function: F) -> F:
    """Run `function` - one that reads a choice file and writes it back -
    holding LOCK."""

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with LOCK:
            return function(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def write(path: Path, payload: dict, *, indent: int | None = 2, ensure_ascii: bool = False) -> None:
    """Write `payload` to `path` whole, through a temporary file this
    writer alone uses and then renames into place, so a reader - a CLI
    pre-check in another terminal - never sees half a file, and two
    writers never move each other's.

    Indented and UTF-8 by default: the choice files are read by people. A
    look's record is written compact and ASCII-escaped instead
    (look_records.save): it can be large, and can name a file whose name
    is not UTF-8, which only an escape writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.partial")
    partial.write_text(json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii) + "\n", encoding="utf-8")
    partial.replace(path)
