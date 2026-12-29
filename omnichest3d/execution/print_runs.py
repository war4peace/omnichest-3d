"""Reading what each printer says it actually ran.

architecture.md, "Reading a history". The print archive
(execution/print_archive.py) records what was SLICED: a sliced file may
never have run on any printer. Moonraker keeps the other record - every job
a printer started, when, for how long, and how it ended - and this puts it
beside the archive, one `print_runs` row per run.

TWO HALVES, AND ONLY THE FIRST NEEDS A PRINTER.

  1. **Fetch.** A printer in use with an address is asked for its whole
     history, and each run is inserted or refreshed. A printer that is off
     is a normal answer, reported and skipped: a printer off for a whole day
     answers everything the next time.
  2. **Link.** Every run a person has not answered is matched to a
     `print_jobs` row, from the database alone. So it covers the runs of
     printers that are off or retired too.

WHO READS. The server reads one printer (`read_printer_history`) when it
sees it come on or finish a print (webui/printer_history.py), and links its
runs where it brought new ones. The command line reads them all
(`import_print_runs`). And a file scanned into the print archive after its
run was read is linked by the scan, which ends with `link_print_runs`.

HOW A RUN FINDS ITS FILE. Moonraker names a job relative to its own gcodes
folder (`Jobs/A Customer/vest.gcode`), and a user may upload into a mirror
of the archive's layout - but the archive's configured root is `Prints`, and
the files are under `Prints/FDM/`. So "the same relative path" is a
**suffix**: a `print_jobs.path` ending in `/` + the remote path. Then,
failing that, the basename. Each stage accepts exactly one candidate and
nothing else; two is `ambiguous`, as in execution/print_links.py and for its
reason - a run attached to the wrong file would be confidently, invisibly
wrong. Measured on two real printers: 99.2% of the runs of one link, and
75.2% of the other's, whose history reaches back thirteen months further
than the archive does.

EXACT CASE, unlike print_links.py, which lower-cases object names because
a slicer and a vendor spell the same file differently. These are paths one
person uploaded to one case-sensitive share, and folding case gained
**zero** links on either printer while inviting false ones.

WHAT THIS NEVER WRITES. `print_jobs.printer_id`: *sliced for* and *ran on*
are different facts - a 350 mm vase sliced for someone else's 400 mm
machine was started on a 180 mm printer and cancelled 42 seconds later -
and one column cannot hold both. `models.printed_status`: `completed` means
the file reached its last line, not that the part came out. Both stay a
person's.

THE WHOLE HISTORY, EVERY TIME. See moonraker.fetch_history for why `since`
is not used; the short version is that it is exclusive, so it would never
re-fetch a print that was running at the last import. Fetching everything
is 2.2 s for both printers, and writing only what changed keeps a pass over
an unchanged history from writing a run.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from omnichest3d import library_db, moonraker
from omnichest3d.config import Config

logger = logging.getLogger(__name__)

#: What a run keeps of Moonraker's parsed slicer header (architecture.md,
#: "Print runs" - every run gets one). Facts about the PRINT;
#: not the thumbnail list (paths on a Pi that may be gone), not byte
#: offsets, not the per-upload uuid. 344 bytes a run, 382 KB for all 1,138.
SNAPSHOT_FIELDS = (
    "slicer",
    "slicer_version",
    "estimated_time",
    "filament_total",
    "filament_weight_total",
    "filament_type",
    "filament_name",
    "nozzle_diameter",
    "layer_height",
    "first_layer_height",
    "object_height",
    "first_layer_extr_temp",
    "first_layer_bed_temp",
)

#: How many ambiguous files are worth naming in a summary line.
_MAX_NAMED_AMBIGUOUS = 3


@dataclass
class PrinterOutcome:
    name: str
    read: int = 0
    new: int = 0
    changed: int = 0
    #: Jobs missing a start, a file, an id or a status. None of the 1,138
    #: real ones were, but one malformed row must not abort a history.
    skipped: int = 0
    #: Why it did not answer - the normal case for a printer that is off.
    unreachable: str | None = None
    #: Why an answer could not be used.
    error: str | None = None

    @property
    def trouble(self) -> str:
        """Why its history was not read, or "" when it was."""
        return self.error or self.unreachable or ""


@dataclass
class ImportResult:
    printers: list[PrinterOutcome] = field(default_factory=list)
    considered: int = 0
    by_path: int = 0
    by_name: int = 0
    ambiguous: int = 0
    unmatched: int = 0
    #: Distinct archive files the linked runs landed on.
    files: int = 0
    #: Runs this pass gave a file they did not have.
    found: int = 0
    #: remote path -> how many archive files could be it.
    ambiguous_paths: dict[str, int] = field(default_factory=dict)

    @property
    def linked(self) -> int:
        return self.by_path + self.by_name


def import_print_runs(config: Config) -> ImportResult:
    """Fetch the history of every printer in use, then relink every run:
    the command line's.

    Safe to run at any time and any number of times: the fetch writes only
    new and changed runs, and the linking pass writes only links that moved.
    """
    result = ImportResult()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        for printer in library_db.list_importable_printers(conn):
            result.printers.append(_import_printer(conn, printer))
        _link_runs(conn, result)
    finally:
        conn.close()
    return result


def read_printer_history(config: Config, printer_id: int) -> PrinterOutcome | None:
    """One printer's history, read now, and its runs linked where it
    brought new ones: the running server's, whose schema is there. None,
    with nothing asked, for a printer that was deleted, retired or left
    without an address since somebody decided to read it."""
    conn = library_db.connect(config.database_path)
    try:
        printer = library_db.get_printer(conn, printer_id)
        if printer is None or printer["status"] != library_db.IN_USE or not printer["moonraker_url"]:
            return None
        outcome = _import_printer(conn, printer)
        if outcome.new:
            _link_runs(conn, ImportResult(), printer_id)
        return outcome
    finally:
        conn.close()


def link_print_runs(config: Config) -> int:
    """Every run matched to its file again, the print archive having
    changed. Returns how many found one they did not have."""
    result = ImportResult()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        _link_runs(conn, result)
    finally:
        conn.close()
    return result.found


def _import_printer(conn: sqlite3.Connection, printer: sqlite3.Row) -> PrinterOutcome:
    outcome = PrinterOutcome(printer["name"])
    url, key = printer["moonraker_url"], printer["moonraker_key"]
    try:
        info = moonraker.fetch_server_info(url, api_key=key)
        if "history" not in (info.get("components") or []):
            outcome.error = "its Moonraker does not have the history component enabled"
            return outcome
        jobs = moonraker.fetch_history(url, api_key=key)
    except moonraker.MoonrakerUnreachable as e:
        outcome.unreachable = str(e)
        logger.info("print history: %s is not reachable - %s", printer["name"], e)
        return outcome
    except moonraker.MoonrakerError as e:
        outcome.error = str(e)
        logger.warning("print history: %s answered, but %s", printer["name"], e)
        return outcome

    library_db.mark_printer_seen(conn, printer["id"])
    stored = library_db.print_run_facts(conn, printer["id"])
    pending: list[library_db.PrintRun] = []
    for job in jobs:
        run = _to_run(job)
        if run is None:
            outcome.skipped += 1
            continue
        outcome.read += 1
        before = stored.get((run.moonraker_job_id, run.started_at))
        if before is None:
            outcome.new += 1
        elif before != tuple(getattr(run, f) for f in library_db.PRINT_RUN_FACTS):
            outcome.changed += 1
        else:
            continue
        pending.append(run)
    if pending:
        library_db.write_print_runs(conn, printer["id"], pending)
    logger.info(
        "print history: %s - %d read, %d new, %d changed",
        printer["name"],
        outcome.read,
        outcome.new,
        outcome.changed,
    )
    return outcome


def _to_run(job: dict[str, Any]) -> library_db.PrintRun | None:
    """One Moonraker history job as a PrintRun, or None if it lacks what a
    run is identified by."""
    job_id, filename, status = job.get("job_id"), job.get("filename"), job.get("status")
    started_at = _iso(job.get("start_time"))
    if not (isinstance(job_id, str) and isinstance(filename, str) and isinstance(status, str) and started_at):
        return None
    return library_db.PrintRun(
        moonraker_job_id=job_id,
        started_at=started_at,
        remote_path=filename,
        status=status,
        # Null on three of the 1,138 real runs: jobs that died within a
        # quarter of a second and were never finalised.
        ended_at=_iso(job.get("end_time")),
        print_seconds=_number(job.get("print_duration")),
        filament_mm=_number(job.get("filament_used")),
        metadata_json=_snapshot(job.get("metadata")),
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso(timestamp: Any) -> str | None:
    """Moonraker's unix float as the UTC ISO text every other time in this
    database is. Deterministic for the same float, which the three-column
    key relies on: the same job fetched again must produce the same key."""
    seconds = _number(timestamp)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _snapshot(metadata: Any) -> str | None:
    if not isinstance(metadata, dict):
        return None
    kept = {name: metadata[name] for name in SNAPSHOT_FIELDS if name in metadata}
    return json.dumps(kept, sort_keys=True, separators=(",", ":")) if kept else None


# --- linking ---------------------------------------------------------------


@dataclass(frozen=True)
class Match:
    """What a remote path turned out to be. `how` is "path" or "name" for
    a link, None otherwise; `candidates` is how many archive files it
    could have been, for saying so."""

    print_job_id: int | None
    link_state: str
    how: str | None = None
    candidates: int = 0


def index_print_jobs(rows: Iterable[sqlite3.Row]) -> dict[str, list[sqlite3.Row]]:
    """`print_jobs` rows (id, path) by basename - the shape match_print_job
    reads. One pass over the archive for a whole import."""
    by_basename: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_basename[row["path"].rsplit("/", 1)[-1]].append(row)
    return by_basename


def match_print_job(remote_path: str, by_basename: dict[str, list[sqlite3.Row]]) -> Match:
    """The one print-archive file a printer's remote path is, or why there
    is not one - see the module docstring for the two stages.

    The one definition of the join. Every run is linked through it, and
    the Printers page resolves the file on the bed through it, so the
    two cannot disagree about what a file is.
    """
    candidates = by_basename.get(remote_path.rsplit("/", 1)[-1], [])
    if not candidates:
        return Match(None, library_db.UNMATCHED_LINK)
    tail = f"/{remote_path}"
    by_path = [row for row in candidates if row["path"].endswith(tail)]
    if len(by_path) == 1:
        return Match(by_path[0]["id"], library_db.UNIQUE_LINK, "path", 1)
    if not by_path and len(candidates) == 1:
        return Match(candidates[0]["id"], library_db.UNIQUE_LINK, "name", 1)
    return Match(None, "ambiguous", None, len(by_path or candidates))


def _link_runs(conn: sqlite3.Connection, result: ImportResult, printer_id: int | None = None) -> None:
    """One printer's runs, or every printer's."""
    runs = library_db.list_relinkable_print_runs(conn, printer_id)
    result.considered = len(runs)
    by_basename = index_print_jobs(library_db.list_fdm_print_job_paths(conn))

    changes: list[tuple[int, int | None, str]] = []
    files: set[int] = set()
    for run in runs:
        match = match_print_job(run["remote_path"], by_basename)
        if match.how == "path":
            result.by_path += 1
        elif match.how == "name":
            result.by_name += 1
        elif match.link_state == "ambiguous":
            result.ambiguous += 1
            result.ambiguous_paths[run["remote_path"]] = match.candidates
        else:
            result.unmatched += 1
        if match.print_job_id is not None:
            files.add(match.print_job_id)
        if (match.print_job_id, match.link_state) != (run["print_job_id"], run["link_state"]):
            changes.append((run["id"], match.print_job_id, match.link_state))
            result.found += match.print_job_id is not None and run["print_job_id"] is None
    result.files = len(files)
    if changes:
        library_db.set_print_run_links(conn, changes)


#: A run's `status` in words, for every page that shows one. What a printer
#: records is whether a file ran to its last line, not whether the part came
#: out - so "completed" is the word, never "succeeded". `in_progress` is only
#: ever a job with no end recorded: the newest one may really be running,
#: and the two older real ones never finished.
_OUTCOMES = {
    "completed": "completed",
    "cancelled": "canceled",
    "klippy_shutdown": "Klipper shut down",
    "error": "error",
    "interrupted": "interrupted",
    "in_progress": "no end recorded",
}


def describe_outcome(status: str) -> str:
    """A status nobody has seen yet still reads as words - `status` has no
    CHECK precisely because a second printer produced a sixth value."""
    return _OUTCOMES.get(status, status.replace("_", " "))


_NO_PRINTER = "No printer in use has a Moonraker address, so there was nothing to fetch."
_NO_RUNS = "No print runs are recorded yet."


def describe_result(result: ImportResult) -> list[str]:
    """The import summary, as lines."""
    if not result.printers:
        lines = [_NO_PRINTER]
    else:
        lines = [describe_printer(outcome) for outcome in result.printers]
    if not result.considered:
        lines.append(_NO_RUNS)
        return lines
    run_word = "run" if result.considered == 1 else "runs"
    lines.append(
        f"Linked {result.linked} of {result.considered} {run_word} to {result.files} print-archive "
        f"file{'' if result.files == 1 else 's'} ({result.by_path} by path, {result.by_name} by name)."
    )
    if result.ambiguous:
        named = sorted(result.ambiguous_paths.items(), key=lambda item: -item[1])
        worst = ", ".join(f"{path} ({count} files)" for path, count in named[:_MAX_NAMED_AMBIGUOUS])
        more = len(named) - _MAX_NAMED_AMBIGUOUS
        lines.append(
            f"{result.ambiguous} could be several archive files and were left unlinked: "
            f"{worst}{f', and {more} more' if more > 0 else ''}."
        )
    if result.unmatched:
        lines.append(
            f"{result.unmatched} ran a file the print archive does not hold - a calibration print, "
            "or one printed before the archive reaches back. They are kept, with what the printer "
            "recorded about them."
        )
    return lines


def describe_printer(outcome: PrinterOutcome) -> str:
    """One printer's line: what it gave, or why it gave nothing."""
    if outcome.unreachable:
        return f"{outcome.name}: not reachable, so skipped - its recorded runs are kept. ({outcome.unreachable})"
    if outcome.error:
        return f"{outcome.name}: answered, but {outcome.error}."
    line = f"{outcome.name}: {outcome.read} run{'' if outcome.read == 1 else 's'} read"
    if outcome.new or outcome.changed:
        line += f", {outcome.new} new, {outcome.changed} updated."
    else:
        line += ", nothing new."
    if outcome.skipped:
        line += f" {outcome.skipped} were missing an id, file, start or status and were skipped."
    return line
