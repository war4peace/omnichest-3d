"""A run a restart cut off: the server takes back what it half-made.

**Why, and when**. Each download is deleted from stl_dl as soon as its
pack is made, so a finished run leaves nothing to take back. What is left
is a run that never finished: a restart, a crash or a power cut stopped
it part-way, with a unit half-made and its download still in stl_dl. Run…
and a database Restore are refused while one waits, since a run started
over half-made packs could give one pack two folders. So the server
tidies it: at its next start (webui/resume.py), and again at each press
of Run… while something is left (runner._tidy_a_cut_off_run), which
starts the run only once it is done. A run is cut off when it is
unfinished and no process is making it any more (run_state.cut_off).

**Folder-level, not a reversed journal replay.** Each unit's whole
destination folder is removed once, rather than each mkdir/extract/
compact step being undone in turn. Nothing under `stl_tmp` is
irreplaceable - it is re-derivable by extracting the source again - so
the two reach the same end state, and one of them has far less to get
wrong.

**What to remove is read from the JOURNAL, not from `meta.units`.**
`meta.json` is written once, at the end of the batch, so a run killed
mid-way has an empty unit list; the journal is fsync'd after every
operation. Found for real: a run killed after 600 s left `meta.json` with
0 units and a journal with 39 real `mkdir` entries. Three kinds of entry
are read, and the destination's TYPE decides how it goes: `mkdir` and
`move` are directories and are rmtree'd, and a `copy` is a single file in
a folder SHARED between units and runs - a file added to a pack, under
the hidden name it has until it is whole and under its own - so it is
unlinked: `shutil.rmtree` on a file is a silent no-op, which would have
made "reverted" a false claim for each.

**A unit whose source is already gone is never taken back.** That is the
protection the whole module turns on: `stl_out` holds the only copy of an
accepted unit, so removing it would destroy it. The answer is per-unit
and comes from both directions - what `meta.units` knows, and what the
journal's `delete` entries record for units a crash never let it learn.

**The rest of such a download goes too**. The run wrote its files down
before it deleted the first, when the library held what was in all of
them. Cut off between two, it left the other volumes of a set that had
lost its first, which no Prepare can make anything of. They are deleted
here, each only while it is the very file the run wrote down, and only
while the pack it made stands.

**The pack in hand is read, when the run had filed it**. A run reads a
pack into the content index after it has deleted the download, and a
download added to a pack has that pack's rows brought up to date then
too. Cut off between the two, the pack stayed unread, and a download
holding the same files passed for a new one. It is read here
(_read_what_it_filed): one pack at most, the one the run's meta does not
have as accepted yet while its journal has its deletion.

**The filesystem content goes first, and the database row only once it is
proven gone**, the order Delete Pack keeps. This used to be the other way
round, argued from an interrupt: a stray folder with no row is caught by
the next pre-check's collision check, while a row with nothing behind it
looks ALREADY_IN_LIBRARY. But an interrupt heals either way - a tidy-up
that did not reach its end leaves the run unfinished, and the next one
finds the row or the folder that is left. What the old order could not
survive was a removal that FAILED: rmtree(ignore_errors=True) left the
folder, with no row, for reconcile to adopt as a new pack, the unit was
still called reverted, and the run was marked done with, so nothing could
finish the job. Now a unit whose content is not all gone keeps its row,
re-synced to what is left the way Delete Pack's is, and is reported with
the reason; the run stays unfinished, and the next try finishes it once
that is fixed.

**Only a row the run made is taken back**. A unit's row is the one this
run recorded for it (library_db.find_pack_a_run_made), never the one its
unit_id finds: that is the sha1 of a download's file names, and a later
download of the same name carries the id of the pack the earlier one
made. A download whose files went into a pack that was there already
(runner._add_to_pack) has no row of its own, so its copies go and the
pack keeps its row, with everything a person put on it.

**A unit whose pack folder was moved since the run is left alone**: its
row, carried by a reading to where the folder is now, is no longer at the
path the journal moved it into. Nothing of it is touched - whatever is at
the journaled path now is not the run's - and it is reported, without
holding the run back from being tidied: somebody moved it on purpose, so
it is theirs.

**The run's own folder goes last**: every pack folder and joined archive
of a run is made in a folder of the run's own in stl_tmp, which its meta
names. Once every unit is taken back, its `_scratch` goes, where an
archive the run was joining may be, which no journal entry names yet, and
then the folder. Anything else in it keeps it, named in the log. A run of
an old version has none: it made its packs at the top of stl_tmp, and its
journal names each.

"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from omnichest3d import access_problems, deletions, library_db, library_folders, locked_leftovers, scratch_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution.journal import JournalWriter, read_journal
from omnichest3d.execution.reconcile import refresh_pack
from omnichest3d.execution.run_state import (
    RunMeta,
    cut_off,
    now_iso,
    read_current_run_pointer,
    read_run_meta,
    write_run_meta,
)
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import ensure_within, pack_folder_within_library

logger = logging.getLogger(__name__)


@dataclass
class TidyResult:
    run_id: str
    #: When the run started, as run_state writes it.
    started_at: str
    # display names of units taken back (stl_out/stl_tmp content
    # removed); their downloads are still in stl_dl.
    taken_back: list[str] = field(default_factory=list)
    # display names of units left alone because they were already
    # accepted (source gone from stl_dl): finished packs.
    kept: list[str] = field(default_factory=list)
    # (display name, why) for units whose content could not all be
    # removed: still in the library, and the run left unfinished, so the
    # next try finishes them.
    left: list[tuple[str, str]] = field(default_factory=list)
    # (display name, where it is) for units whose pack folder was moved since
    # the run - by hand, and carried by a reading, or by the tool: left where
    # it is, with its row: what a user moved is theirs, not the run's to take
    # back.
    moved: list[tuple[str, str]] = field(default_factory=list)
    # (display name, how many files) for downloads of which the run had
    # deleted a part, and the tidy-up the rest.
    rest_deleted: list[tuple[str, int]] = field(default_factory=list)
    # (display name, why) for those whose rest could not be deleted: for
    # the admin to delete, and nothing the run waits for.
    rest_stays: list[tuple[str, str]] = field(default_factory=list)
    # A sentence for each pack set it was building (RunMeta.pack_sets).
    pack_sets: list[str] = field(default_factory=list)

    def lines(self, *, stopped: bool = False) -> list[str]:
        """What the job panel, a refused Run… and the log say about this
        tidy-up. One place, so they cannot tell different stories."""
        run = the_run(self.started_at)
        if self.left:
            count = len(self.left)
            lines = [
                f"{run[0].upper()}{run[1:]} is not tidied up yet: {count} "
                f"{'download' if count == 1 else 'downloads'} could not be taken back. Fix what "
                "stopped it and press Run…, which tries again first:"
            ]
            lines.extend(f"  - {name}: {why}" for name, why in self.left)
        elif stopped:
            lines = [f"Tidying up {run} was stopped. Run… carries on with it."]
        else:
            lines = [f"{run[0].upper()}{run[1:]} is tidied up."]
        if self.taken_back:
            count = len(self.taken_back)
            lines.append(
                f"What it had half-made of {count} {'download' if count == 1 else 'downloads'} was taken back. "
                f"{'It is' if count == 1 else 'They are'} still in the download folder, for the next Prepare:"
            )
            lines.extend(f"  - {name}" for name in self.taken_back)
        if self.kept:
            count = len(self.kept)
            lines.append(
                f"The {'pack' if count == 1 else f'{count} packs'} it finished "
                f"{'stays' if count == 1 else 'stay'} in the library."
            )
        if self.rest_deleted:
            lines.append("What was left in the download folder of a download it was deleting is deleted:")
            lines.extend(f"  - {name}: {n} {'file' if n == 1 else 'files'}" for name, n in self.rest_deleted)
        if self.rest_stays:
            lines.append("What is left in the download folder of a download it was deleting could not be deleted:")
            lines.extend(f"  - {name}: {why}" for name, why in self.rest_stays)
        lines.extend(self.pack_sets)
        if self.moved:
            count = len(self.moved)
            lines.append(
                f"{count} {'pack was' if count == 1 else 'packs were'} moved since, so "
                f"{'it was' if count == 1 else 'they were'} left where {'it is' if count == 1 else 'they are'}:"
            )
            lines.extend(f"  - {name}: at {where}" for name, where in self.moved)
        if not (self.left or stopped or self.taken_back or self.kept or self.moved or self.rest_deleted):
            lines.append("It had made nothing yet.")
        return lines


class TidyProgress(Protocol):
    """Optional live-progress callback, same shape as
    planning.dryrun.DryRunProgress - the Import page shows the same
    count and per-item log for the tidy-up as it does for Prepare and
    Run, so a long one never looks stuck either."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def unit_started(self, index: int, total: int, name: str) -> None: ...
    def unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float, taken_back: bool) -> None: ...


def waiting(config: Config) -> RunMeta | None:
    """The run a restart cut off, while it waits to be tidied: the current
    run, unfinished, with no process making it any more."""
    run_id = read_current_run_pointer(config.config_path)
    meta = read_run_meta(config.config_path, run_id) if run_id is not None else None
    return meta if meta is not None and cut_off(meta) else None


def the_run(started_at: str) -> str:
    """The run by when it started, which is the time a person can place
    it by: the time it ended is not always known."""
    return f"the unfinished run of {started_at[:10]} at {started_at[11:16]} UTC"


def what_ended(meta: RunMeta) -> str:
    """What ended an unfinished run, in a clause for the log: the error
    it wrote down, or else a stop of the server, the only other way a
    run is left unfinished."""
    if meta.failed is None:
        return "which a stop of the server cut off"
    at = f" at {meta.failed_at[11:16]} UTC" if meta.failed_at else ""
    return f"which stopped on an error{at}: {meta.failed}"


def waiting_lines(config: Config) -> list[str]:
    """What the Run tab says of a run that waits to be tidied up, when
    the pipeline slot holds no job that says it: what the last try could
    not take back, and why; nothing when no run waits."""
    meta = waiting(config)
    if meta is None:
        return []
    if meta.not_taken_back:
        left = [(name, why) for name, why in meta.not_taken_back]
        return TidyResult(run_id=meta.run_id, started_at=meta.started_at, left=left).lines()
    run = the_run(meta.started_at)
    return [f"{run[0].upper()}{run[1:]} is not tidied up yet. Run… tidies it up first."]


def tidy(
    config: Config,
    on_progress: TidyProgress | None = None,
    *,
    cancel: threading.Event | None = None,
) -> TidyResult | None:
    """Takes back what the cut-off run half-made, and marks it finished
    once nothing is left; None when no run waits. `cancel` stops between
    units. The one thing it must NOT do is mark the run finished - see
    the bottom of this function."""
    meta = waiting(config)
    if meta is None:
        return None
    if on_progress is not None:
        on_progress.scan_started()

    order, per_unit, protected_ids = _journaled_units(config, meta.run_id, meta)
    # What the run finished with, as its meta says: it is written after
    # each unit, once that unit's pack is read.
    finished_with = {unit.unit_id for unit in meta.units if unit.outcome == "accepted"}

    total = len(order)
    if on_progress is not None:
        on_progress.scan_finished(total)

    # Only opened if a db already exists - a fresh install whose very
    # first run was cut off, before library_db has ever been created,
    # must stay DB-free rather than creating one just to find nothing in
    # it (same pattern as planning/dryrun.py's own read).
    conn = None
    if library_db.db_path(config.database_path).exists():
        conn = library_db.connect(config.database_path)
        library_db.initialize_schema(conn)

    result = TidyResult(run_id=meta.run_id, started_at=meta.started_at, pack_sets=list(meta.pack_sets))
    where = _Where(conn, config)
    try:
        for index, unit_id in enumerate(order):
            # Top of the loop, before this unit's folders and packs row
            # are touched: a unit is taken back as one step (content
            # first, then the row - see this module's docstring for why
            # that order) and a cancel must land between two of them,
            # never inside one.
            if is_cancelled(cancel):
                break
            display_name, destinations = per_unit[unit_id]
            if on_progress is not None:
                on_progress.unit_started(index, total, display_name)
            unit_start = time.monotonic()

            pack = library_db.find_pack_a_run_made(conn, meta.run_id, unit_id) if conn is not None else None
            taken_back = False
            if unit_id in protected_ids:
                if unit_id not in finished_with and conn is not None:
                    _read_what_it_filed(conn, config, display_name, destinations, pack, where)
                result.kept.append(display_name)
            elif _moved_since_the_run(pack, destinations):
                # Nothing of it is touched: what is at its journaled path
                # now is not the run's.
                result.moved.append((display_name, pack["stl_out_path"]))
            else:
                # Each path checked against where it may be before it is
                # touched: one that may not be removed is a reason the unit is
                # left.
                left = [
                    why
                    for dest, op in destinations.items()
                    if (why := where.refusal(dest, op) or _remove(dest, config.config_path)) is not None
                ]
                if left:
                    if pack is not None:
                        _resync_what_is_left(conn, config, pack)
                    why = left[0] if len(left) == 1 else f"{left[0]} (and {len(left) - 1} more)"
                    result.left.append((display_name, why))
                else:
                    if pack is not None:
                        library_db.delete_pack(conn, pack["id"])
                    result.taken_back.append(display_name)
                    taken_back = True

            if on_progress is not None:
                on_progress.unit_finished(index, total, display_name, time.monotonic() - unit_start, taken_back)
        _delete_the_rest(config, conn, meta.run_id, per_unit, result, cancel)
    finally:
        if conn is not None:
            conn.close()

    # NOT marked finished when the tidy-up was stopped part-way, and this
    # is the one place cancelling it is more than "do less": a finished
    # run is never looked at again, so the units nobody got to would keep
    # their half-made content in stl_out, their packs rows, and their
    # downloads in stl_dl for a second run to make a second pack of. Left
    # unfinished, the next try picks up exactly where this stopped -
    # every unit already taken back has no destination left to remove and
    # no packs row to find, so trying again is free. The same holds, for
    # the same reason, when a unit's content would not all go.
    if not is_cancelled(cancel) and not result.left:
        _clear_its_folder(config, meta)
        meta.status = "completed"
        meta.completed_at = meta.tidied_at = now_iso()
        meta.not_taken_back = []
        write_run_meta(config.config_path, meta)
    elif result.left or meta.not_taken_back:
        # Kept for the Run tab, which names what is left while the run
        # waits, whatever job the pipeline slot holds by then. A stopped
        # try that left nothing behind clears it.
        meta.not_taken_back = [[name, why] for name, why in result.left]
        write_run_meta(config.config_path, meta)
    result.taken_back = sorted(set(result.taken_back))
    result.kept = sorted(set(result.kept))
    return result


def _clear_its_folder(config: Config, meta: RunMeta) -> None:
    """The run's own folder in stl_tmp, once every unit is taken back: its
    `_scratch`, then the folder (scratch_folders.clear). A meta is a file
    on disk, so a folder it names that is not strictly inside stl_tmp is
    refused, and left."""
    if not meta.work_folder:
        return
    folder = Path(meta.work_folder)
    try:
        ensure_within(folder, config.stl_tmp_path, action="clear", root_label="stl_tmp")
    except RuntimeError as exc:
        logger.warning("left the run's folder %s: %s", folder, exc)
        return
    scratch_folders.clear(folder, [folder / scratch_folders.RUN_SCRATCH_NAME])


def _read_what_it_filed(
    conn, config: Config, display_name: str, destinations: dict[Path, str], pack, where: _Where
) -> None:
    """The pack of a unit the run was cut off at once its download was
    deleted, brought up to date with its folder: `pack`, which the run
    made, or the pack the unit's files were copied into, found by where
    they went. In the second case the folder the download was unpacked in
    goes too, which the run had not come to: the pack holds all of it, or
    no file of the download would have been deleted.

    Never a reason to leave the run untidied: the pack is whole, and the
    next refresh of its library reads what this could not."""
    unpacked: list[Path] = []
    if pack is None:
        pack = _joined_pack(conn, destinations)
        # Never a folder of a library, whatever a journal says.
        unpacked = [
            dest for dest, op in destinations.items() if op == "mkdir" and config.stl_tmp_path in dest.parents
        ]
    if pack is None:
        return
    folder = Path(pack["stl_out_path"])
    try:
        os.lstat(folder)
        refresh_pack(conn, pack["id"], folder, load_with_override(config.config_path))
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("could not read %s, which the run had filed; the next refresh of its library will", folder)
        return
    logger.info("read %s, which the run had filed and not read yet", folder)
    for dest in unpacked:
        why = where.refusal(dest, "mkdir") or _remove(dest, config.config_path)
        if why is not None:
            logger.warning("left what %s was unpacked in: %s", display_name, why)


def _joined_pack(conn, destinations: dict[Path, str]):
    """The pack a unit's files were copied into, or None for a unit that
    joined none."""
    folders = {parent for dest, op in destinations.items() if op == "copy" for parent in dest.parents}
    for folder in sorted(folders, key=lambda path: len(path.parts), reverse=True):
        pack = library_db.find_pack_by_stl_out_path(conn, str(folder))
        if pack is not None:
            return pack
    return None


def _delete_the_rest(
    config: Config,
    conn,
    run_id: str,
    per_unit: dict[str, _UnitDestinations],
    result: TidyResult,
    cancel: threading.Event | None,
) -> None:
    """The files left in stl_dl of each download the run had begun to
    delete, deleted, journaled first as the run journals its own."""
    begun: set[str] = set()
    written_down: dict[str, tuple[str, list[tuple[Path, list[int]]]]] = {}
    for entry in read_journal(config.config_path, run_id):
        if entry["op"] == "delete":
            begun.add(entry["unit_id"])
        elif entry["op"] == "to_delete":
            _name, files = written_down.setdefault(entry["unit_id"], (entry["display_name"], []))
            files.append((Path(entry["source"]), json.loads(entry["detail"])))
    if not begun:
        return
    with JournalWriter(config.config_path, run_id) as journal:
        for unit_id, (display_name, files) in written_down.items():
            if unit_id not in begun:
                continue
            if is_cancelled(cancel):
                return
            left = [path for path, about in files if _is_still(path, about)]
            if not left or not _its_pack_stands(conn, run_id, unit_id, per_unit):
                continue
            deleted = 0
            for path in left:
                try:
                    ensure_within(path, config.stl_dl_path, action="delete", root_label="stl_dl root")
                except RuntimeError as exc:
                    result.rest_stays.append((display_name, str(exc)))
                    break
                journal.append(unit_id, display_name, "delete", path, None, detail="left when the run was cut off")
                removal = deletions.remove_file(path)
                if not removal.done:
                    result.rest_stays.append((display_name, removal.describe()))
                    break
                deleted += 1
            if deleted:
                result.rest_deleted.append((display_name, deleted))


def _is_still(path: Path, about: list[int]) -> bool:
    """Whether the file the run wrote down is there, and not another that
    has taken its name since."""
    try:
        now = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(now.st_mode) and [now.st_size, now.st_mtime_ns] == about


def _its_pack_stands(conn, run_id: str, unit_id: str, per_unit: dict[str, _UnitDestinations]) -> bool:
    """Whether the pack the run made of a unit is there. A unit with no
    pack of its own - its files joined one, or were held already - was
    proven before its first file went."""
    _name, destinations = per_unit.get(unit_id, ("", {}))
    if "move" not in destinations.values():
        return True
    pack = library_db.find_pack_a_run_made(conn, run_id, unit_id) if conn is not None else None
    return pack is not None and Path(pack["stl_out_path"]).is_dir()


#: A unit's display name and its destinations, each with the op that made it.
_UnitDestinations = tuple[str, dict[Path, str]]


def _journaled_units(
    config: Config, run_id: str, meta
) -> tuple[list[str], dict[str, _UnitDestinations], dict[str, str]]:
    """The run's units as its journal tells them: their order, each one's
    name and destinations with the op that made each, and the units a
    tidy-up must leave alone - accepted, or whose stl_dl source the run
    deleted.

    Grouped by unit because a successfully categorized unit has both a
    "mkdir" - its now-empty, already-moved-away stl_tmp folder - and a
    "move" destination in stl_out; both belong to the same real unit and
    are reported and taken back together as one progress step, not two.
    A `move` into a library is a pack folder."""
    order: list[str] = []
    per_unit: dict[str, _UnitDestinations] = {}
    # Units whose stl_dl source this run already deleted. Collected in the
    # same pass but kept separate from the destination grouping, so a
    # "delete" entry still counts even for a unit with no destination
    # entry left to take back.
    deleted_source_units: dict[str, str] = {}
    for entry in read_journal(config.config_path, run_id):
        if entry["op"] == "delete":
            deleted_source_units[entry["unit_id"]] = entry["display_name"]
            continue
        if entry["op"] not in ("mkdir", "move", "copy") or entry["destination"] is None:
            continue
        unit_id = entry["unit_id"]
        if unit_id not in per_unit:
            order.append(unit_id)
            per_unit[unit_id] = (entry["display_name"], {})
        per_unit[unit_id][1].setdefault(Path(entry["destination"]), entry["op"])
    # meta.units contributes what it knows; the journal contributes what a
    # crash never let meta.units learn. See this module's docstring for
    # why the journal has to be the authority here.
    accepted_units = {u.unit_id: u.display_name for u in meta.units if u.outcome == "accepted"}
    return order, per_unit, {**accepted_units, **deleted_source_units}


def _moved_since_the_run(pack, destinations: dict[Path, str]) -> bool:
    """Whether the row the run made for a unit is no longer at the pack
    folder the run moved it into: its folder was moved since, and its row
    carried. A unit with no pack folder - files added to a pack, and an
    orphan's copy, which an old version's run made - or no row has
    nothing to have moved."""
    folders = {str(dest) for dest, op in destinations.items() if op == "move"}
    return pack is not None and bool(folders) and pack["stl_out_path"] not in folders


def packs_the_tidy_up_would_take(config: Config, conn, folder_id: int) -> list[str]:
    """The packs in library `folder_id` that tidying up the cut-off run
    would take back, by name: its units not accepted and their source not
    deleted, whose row, made by that run, is in that library. The tidy-up
    finds a unit's pack by its row (library_db.find_pack_a_run_made), so
    forgetting the library is refused while this is not empty."""
    meta = waiting(config)
    if meta is None:
        return []
    order, per_unit, protected_ids = _journaled_units(config, meta.run_id, meta)
    names = []
    for unit_id in order:
        if unit_id in protected_ids:
            continue
        pack = library_db.find_pack_a_run_made(conn, meta.run_id, unit_id)
        if pack is None or _moved_since_the_run(pack, per_unit[unit_id][1]):
            continue
        if pack["folder_id"] == folder_id:
            names.append(pack["display_name"])
    return names


class _Where:
    """Whether a tidy-up may remove a journaled path: strictly inside stl_tmp,
    or strictly inside a library that can be written now - and, for a `move`,
    a pack folder in it. A journal is a file on disk, and a path in it that
    names a library's root, a category, or somewhere outside every share is
    refused, never removed. A library that is read-only or not there is
    refused too, with its sentence: an unmounted share's pack folder lstat()s
    as absent, and a tidy-up would have called it gone and deleted its row."""

    def __init__(self, conn, config: Config) -> None:
        self._conn = conn
        self._stl_tmp = config.stl_tmp_path
        self._libraries = library_folders.folders(conn) if conn is not None else []
        if not self._libraries:
            self._libraries = library_folders.unrecorded(config)
        self._refusals: dict[int, str | None] = {}

    def refusal(self, dest: Path, op: str) -> str | None:
        try:
            if str(dest).startswith(str(self._stl_tmp).rstrip("/") + "/"):
                ensure_within(dest, self._stl_tmp, action="take back", root_label="stl_tmp")
                return None
            library = library_folders.containing(self._libraries, dest)
            if library is None:
                return f"{dest}: in neither stl_tmp nor a library, so it is left alone"
            if op == "move":
                pack_folder_within_library(dest, library.path, action="take back")
            else:
                ensure_within(dest, library.path, action="take back", root_label="the library")
        except RuntimeError as exc:
            return f"{dest}: {exc}"
        if self._conn is None or library.id == 0:
            return None
        if library.id not in self._refusals:
            self._refusals[library.id] = library_folders.refusal(self._conn, library, "taken back").sentence
        return self._refusals[library.id]


def _remove(dest: Path, config_path: Path | None = None) -> str | None:
    """Removes one journaled destination: None once it is proven gone,
    else why it is not. A folder goes through deletions.remove_tree; a
    file - an orphan's copy, in a folder shared between units and runs -
    is unlinked. Only absence counts as gone: `is_dir()` and `exists()`
    both answer False for a path the server may not look at."""
    try:
        mode = os.lstat(dest).st_mode
    except OSError as exc:
        if access_problems.is_absent(exc):
            return None  # nothing left to remove - an earlier try, or never there
        return f"{dest}: {access_problems.report(dest, exc, doing='look at')}"
    # Either kind is removed again while the share shows another copy of
    # it, the same size and time. A different file of the same name is
    # not the run's, and stays.
    removal = deletions.remove_tree(dest) if stat.S_ISDIR(mode) else deletions.remove_file(dest)
    if removal.locked and removal.done and config_path is not None:
        # Kept for a handle still open elsewhere.
        locked_leftovers.remember(config_path, dest)
    return None if removal.done else f"{dest}: {removal.describe()}"


def _resync_what_is_left(conn, config: Config, pack) -> None:
    """A unit a tidy-up could not finish keeps its row, brought in line with
    what is left of its folder, as Delete Pack does, for the same reason: a
    model whose file went loses its row, and one that could not be looked at
    keeps it."""
    folder = Path(pack["stl_out_path"])
    try:
        os.lstat(folder)
    except OSError:
        return  # gone, or not to be looked at - either way, nothing to walk
    refresh_pack(conn, pack["id"], folder, load_with_override(config.config_path))
