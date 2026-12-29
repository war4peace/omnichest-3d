"""Append-only change journal: one JSON object per line, one file per
run, under <config_path>/runs/<run_id>.journal.jsonl. fsync'd after every
write so a crash immediately after doesn't lose the entry.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

# "delete" records the removal of a unit's stl_dl source. Unlike every
# other op here it is not reversible and is never replayed backwards -
# execution/cut_off_run.py reads it purely as the marker that a unit is
# past its point of no return, so its stl_out content is the only
# remaining copy and must be kept rather than taken back
# (architecture.md, "Change journal and stopped runs").
#
# "to_delete" names each file of a unit, with its size and time, before the
# first of them is deleted: the library holds what was in them, proven,
# from then on, so the tidy-up of a run cut off between two deletions
# deletes the rest.
#
# "merge" records a run building one pack out of several archives the
# operator grouped at the pre-check (planning/pack_sets.py). The tidy-up
# of a cut-off run passes over it - it takes back only what "mkdir",
# "move" and "copy" made, and "delete" is the marker not to - and every
# pack that went into it is already past its point of no return anyway.
# It is here so a crash investigation can see the pack was formed and
# when.
# "relabel" records a file renamed to the extension its own bytes call
# for (execution/mislabeled.py), or a file or folder whose name was not
# UTF-8 renamed to its reading in a DOS code page
# (execution/dos_names.py). The tidy-up passes over it as it does over
# "compact": both happen inside stl_tmp before the move, so what it takes
# back is either the whole moved pack or nothing, and there is no
# half-state a per-step reversal would be needed for. It is here so a
# crash investigation can see which files were renamed and to what.
_VALID_OPS = {
    "mkdir", "extract", "copy", "concat", "compact", "relabel", "move", "cleanup", "to_delete", "delete",
    "merge",
}


def _runs_dir(config_path: Path) -> Path:
    d = config_path / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def journal_path(config_path: Path, run_id: str) -> Path:
    return _runs_dir(config_path) / f"{run_id}.journal.jsonl"


class JournalWriter:
    def __init__(self, config_path: Path, run_id: str):
        self.run_id = run_id
        self.config_path = config_path
        self.path = journal_path(config_path, run_id)
        self._fh = open(self.path, "a", encoding="utf-8")

    def append(
        self,
        unit_id: str,
        display_name: str,
        op: str,
        source: Path | None,
        destination: Path | None,
        detail: str | None = None,
    ) -> None:
        if op not in _VALID_OPS:
            raise ValueError(f"unknown journal op {op!r}, expected one of {_VALID_OPS}")
        entry = {
            "run_id": self.run_id,
            "unit_id": unit_id,
            "display_name": display_name,
            "op": op,
            "source": str(source) if source is not None else None,
            "destination": str(destination) if destination is not None else None,
            "detail": detail,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._fh.write(json.dumps(entry) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> "JournalWriter":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def read_journal(config_path: Path, run_id: str) -> list[dict]:
    path = journal_path(config_path, run_id)
    if not path.is_file():
        return []
    entries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries
