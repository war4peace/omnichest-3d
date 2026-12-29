"""Run metadata and the "current run" pointer, persisted under
<config_path>/runs/. Both are written atomically (temp file + os.replace)
so a crash mid-write never leaves a corrupt/partial file behind.

Run status lifecycle: in_progress -> completed. A run a restart cut off
is completed by the server tidying it (execution/cut_off_run.py), which
records `tidied_at`. `undone` is the status of a run Undo took back,
before Undo went; nothing writes it now.

A run waits for no decision: the library database's writes and the
deletion of the source happen inside execution/runner.py's run_batch, per
unit. Per-unit UnitRecord.outcome (pending | extracted | failed | skipped
| accepted) already fully captures whether an individual unit's source
was deleted, so there is no whole-run "accepted" status.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


def _runs_dir(config_path: Path) -> Path:
    d = config_path / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=str(path.parent), delete=False, encoding="utf-8") as tmp:
        json.dump(data, tmp, indent=2)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


@dataclass
class UnitRecord:
    unit_id: str
    display_name: str
    kind: str
    sources: list[str]
    destination_path: str
    # extracted_partial is "extracted, and the archive could not
    # deliver everything it listed" - a real pack, with its missing
    # files recorded in pack_missing_files (execution/dispatch.py
    # _reconcile_partial). It is a success: the sources are deleted
    # and the pack is in the library, exactly like "extracted".
    outcome: str = "pending"  # pending | extracted | extracted_partial | failed | skipped | accepted
    error_detail: str = ""
    marketing_strings_db_version: int | None = None
    source_hash: str | None = None
    dest_manifest_hash: str | None = None


@dataclass
class RunMeta:
    run_id: str
    status: str  # in_progress | completed | undone (an old version's)
    started_at: str
    completed_at: str | None = None
    undone_at: str | None = None
    units: list[UnitRecord] = field(default_factory=list)
    #: The process making the run: cut_off asks whether it still is.
    #: None in an old version's meta.
    pid: int | None = None
    #: When that process started (process_started), so a later process
    #: given the same number is not taken for it: in a container the
    #: server is always number 1. None in an old version's meta.
    pid_started: int | None = None
    #: When the server tidied the run up after a restart cut it off.
    tidied_at: str | None = None
    #: What the last try at tidying it up could not take back, as
    #: [display name, why]: the Import page's Run tab names them while
    #: the run waits.
    not_taken_back: list[list[str]] = field(default_factory=list)
    #: What became of a pack set the run was building when it was cut
    #: off, in a sentence (merge.settle): the tidy-up says it.
    pack_sets: list[str] = field(default_factory=list)
    #: The error that ended the run, in a line, and when (runner.run_batch):
    #: what the tidy-up says ended it. None for a run a stop of the server
    #: cut off, and in an old version's meta.
    failed: str | None = None
    failed_at: str | None = None
    #: The run's own folder in stl_tmp, which every pack folder and
    #: joined archive of the run is made in. Written down before it is
    #: made, so a tidy-up finds it. None in an old version's meta, whose
    #: packs were made at the top of stl_tmp.
    work_folder: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "RunMeta":
        units = [UnitRecord(**u) for u in data.get("units", [])]
        return cls(
            run_id=data["run_id"],
            status=data["status"],
            started_at=data["started_at"],
            completed_at=data.get("completed_at"),
            undone_at=data.get("undone_at"),
            units=units,
            pid=data.get("pid"),
            pid_started=data.get("pid_started"),
            tidied_at=data.get("tidied_at"),
            not_taken_back=[list(pair) for pair in data.get("not_taken_back", [])],
            pack_sets=list(data.get("pack_sets", [])),
            failed=data.get("failed"),
            failed_at=data.get("failed_at"),
            work_folder=data.get("work_folder"),
        )


#: The runs this process is making now: runner.run_batch adds its own
#: while it runs. A run left unfinished by an exception in this very
#: process is not in it, and is cut off like one a restart stopped.
RUNNING_HERE: set[str] = set()


def cut_off(meta: RunMeta) -> bool:
    """Whether an unfinished run has no process making it anymore: a
    restart, a crash or a power cut stopped it. A run another process is
    making - an `omnichest3d run` beside the server - is not, and
    neither is one this process is making."""
    if meta.status != "in_progress" or meta.run_id in RUNNING_HERE:
        return False
    if meta.pid is None or meta.pid == os.getpid():
        return True
    return not an_omnichest3d_process(meta.pid, meta.pid_started)


def an_omnichest3d_process(pid: int, started: int | None = None) -> bool:
    """Whether `pid` is a live process of this tool - the one that started
    at `started`, when that is known. Its command line is asked too, since
    a number freed by a restart is soon another's; and its start, since in
    a container every start gives out the same low numbers, and the tool
    installed under a folder of its name puts "omnichest3d" in every
    Python's command line there."""
    try:
        if b"omnichest3d" not in Path(f"/proc/{pid}/cmdline").read_bytes():
            return False
    except OSError:
        return False
    return started is None or process_started(pid) == started


def process_started(pid: int) -> int | None:
    """When process `pid` started, in clock ticks since the machine
    booted: /proc/<pid>/stat's 22nd field, which no later process given
    the same number shares, and which a Restart keeps, since it starts
    the program again in the same process. None when it cannot be read."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        # The fields after the name, which may hold spaces and brackets:
        # the state is the 3rd field, so the 22nd is the 20th after it.
        return int(stat[stat.rindex(")") + 2 :].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def meta_path(config_path: Path, run_id: str) -> Path:
    return _runs_dir(config_path) / f"{run_id}.meta.json"


def pointer_path(config_path: Path) -> Path:
    return _runs_dir(config_path) / "current.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_run_meta(config_path: Path, meta: RunMeta) -> None:
    _atomic_write_json(meta_path(config_path, meta.run_id), meta.to_dict())


def read_run_meta(config_path: Path, run_id: str) -> RunMeta | None:
    path = meta_path(config_path, run_id)
    if not path.is_file():
        return None
    return RunMeta.from_dict(json.loads(path.read_text(encoding="utf-8")))


def write_current_run_pointer(config_path: Path, run_id: str) -> None:
    _atomic_write_json(pointer_path(config_path), {"run_id": run_id})


def read_current_run_pointer(config_path: Path) -> str | None:
    path = pointer_path(config_path)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("run_id")
