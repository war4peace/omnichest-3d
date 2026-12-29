"""Reading the print archive: what was printed, on what, at what cost.

The print archive (architecture.md, "The print archive"). Walks the roots in
`config.print_archive_paths`, reads every `.gcode` with rendering/gcode_metadata.py and every
`.pwmx` with rendering/pwmx_metadata.py, and stores what it finds through library_db's
`print_jobs` tables.

TWO EXTENSIONS, ONE TABLE. A sliced FDM job and a sliced resin job are
the same kind of thing - a plate that was run on a machine, at a cost,
at a time - and they differ in what they can say about themselves rather
than in what they are. The reader is chosen by suffix and everything
after it is common; `print_jobs.technology` records which one answered.

It reads no run's state: a run hands it the print files of the packs it
filed, and the scan looks over every root. Safe to run at any time, safe to interrupt, safe to
run twice: each job commits on its own, so a re-run picks up where it
stopped.

WHERE IT LOOKS, WHEN NOBODY SAID. `config.print_archive_roots` falls back to **`stl_out`
itself**: plenty of people keep a pack's `.gcode` in the pack, beside the STL it came from,
and a feature that ignores those because a second variable was never set looks broken rather
than unconfigured. On one library that default finds 4,320 jobs, and **4,317 of them are
inside a pack** - which is the strongest link to a library model there is and needs no name
matching at all. The walk it costs is 15 s over a million files, which is what reconcile
already does routinely.

Roots may therefore overlap, and naming `stl_out` explicitly alongside a
folder inside it is ordinary rather than a mistake - find_print_jobs
de-duplicates.

READ-ONLY, AND NOT INCIDENTALLY. The real archive is mounted read-only
and this component is built on that: nothing is written beside a job
file, no `_img_` preview, no sidecar. Everything learned lives in the
database.

THE RE-READ KEY IS (size, mtime). An unchanged file is never opened,
which is what makes a second pass 0.7 s against the first pass's 20 s on
the real 527-file archive. Both halves matter: a re-slice of the same
plate with one setting changed very often lands on the same byte count,
and a copied archive very often lands on the same mtime.

WHAT IT DOES NOT DO: create printers.

A `.gcode` names the printer PROFILE it was sliced for, and that is recorded - but it is a
fact about a past print, not an inventory of hardware. A printer named in an old file may have
been sold years ago, or built for someone else. **A print archive is a history, and history
includes machines that are gone or were never yours.** So `print_jobs.printer_id` is left NULL
by this scanner, `printer_profile`/`printer_model` record what the file said, and connecting
the two is a separate feature with a user in it.

That is the same rule the object linking already follows for a different
reason (`Base.stl` matches 1,272 packs): this tool records what the file
says and refuses to invent what it means.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from omnichest3d import access_problems, library_db, library_folders, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.rendering import encode
from omnichest3d.rendering.gcode3mf_metadata import Gcode3mfFormatError, read_gcode3mf_metadata
from omnichest3d.rendering.gcode_metadata import read_gcode_metadata
from omnichest3d.rendering.pwmx_metadata import PwmxFormatError, read_pwmx_metadata
from omnichest3d.execution import print_colours, print_links, print_runs
from omnichest3d.rendering.result import describe_exception

logger = logging.getLogger(__name__)

#: What counts as a print job, and what reads it. Only the bare
#: extension, which is what leaves PrusaSlicer's atomic-write leftovers
#: alone: the real archive holds three `.gcode.tmp0`/`.tmp1` files, and
#: they are a half-finished copy of a job that is already indexed under
#: its proper name.
#:
#: `.chitubox` and the archive's one `.cbddlp` are deliberately absent.
#: A `.chitubox` is a project, not a print job: the part of it that can
#: be read is its mesh, supports and picture, not a job's settings. A
#: `.cbddlp` is a different container that happens to sit in the same
#: folder - one file, against a reader that would have nothing to be
#: checked against.
#:
#: `.gcode.3mf`, Bambu's sliced plate, by its whole ending, since its
#: suffix alone is a project's.
_READERS = {
    ".gcode": read_gcode_metadata,
    ".pwmx": read_pwmx_metadata,
    ".gcode.3mf": read_gcode3mf_metadata,
}
PRINT_JOB_SUFFIXES = tuple(_READERS)


def _reader_for(path: Path):
    name = path.name.lower()
    return next(reader for suffix, reader in _READERS.items() if name.endswith(suffix))


@dataclass
class PrintArchiveResult:
    found: int = 0
    read: int = 0
    unchanged: int = 0
    previews: int = 0
    removed: int = 0
    unreadable: dict[str, str] = field(default_factory=dict)
    #: Roots named in the config that are not there. Reported rather
    #: than raised: an unplugged share should not make the button fail,
    #: and it must not look like an empty archive either - see
    #: scan_print_archive for what that distinction protects.
    missing_roots: tuple[str, ...] = ()
    #: Libraries left out of the default roots because they are not there
    #: (library_folders.state), one line each: their jobs are unknown,
    #: not gone, and the delete reaches only the roots walked.
    libraries_not_scanned: tuple[str, ...] = ()
    #: Folders under a root that could not be listed. Their jobs are
    #: unknown, not gone, so none of them is removed - the rule
    #: execution/pack_scan.py applies to models.
    unlistable: tuple[str, ...] = ()
    #: Every root this pass walked, including the `stl_out` default -
    #: so a summary saying "nothing found" can name where it looked
    #: rather than leaving a person to guess.
    roots: tuple[str, ...] = ()
    #: What the linking pass that follows the reads made of them.
    links: print_links.LinkResult = field(default_factory=lambda: print_links.LinkResult())
    #: Recorded prints that found their file in this pass, having been
    #: read from their printer before it was in the archive.
    prints_found: int = 0
    #: What saved prints gave their projects' colours (print_colours).
    colours: print_colours.GivenResult = field(default_factory=lambda: print_colours.GivenResult())

    @property
    def unreadable_count(self) -> int:
        return len(self.unreadable)


class PrintArchiveProgress(Protocol):
    """The same four callbacks execution.thumbnailing.ThumbnailProgress
    and execution.covers.CoverProgress publish, so the WebUI's job panel
    adapter is the existing shape rather than a new one. A "unit" here is
    one job file."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def unit_started(self, index: int, total: int, name: str) -> None: ...
    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, rendered: bool, skipped_as: str
    ) -> None: ...


def _modified_at(stat: os.stat_result) -> str:
    """The file's mtime, formatted exactly as library_db._now_iso does so
    the two sort and compare against each other without conversion."""
    return datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()


def find_print_jobs(roots: tuple[Path, ...]) -> tuple[list[Path], tuple[str, ...], tuple[str, ...]]:
    """Every job file under every root, the roots that are not there, and
    the folders under them that could not be listed.

    **De-duplicated**, because roots are allowed to overlap: the default
    root is `stl_out` itself, so naming a folder inside the library
    alongside it is an ordinary thing to do rather than a mistake, and
    the same file found twice would be counted twice and read twice.
    Compared as path strings rather than through `resolve()`, which
    would stat every component of every path - 15 s of walk turning into
    minutes, to catch a symlinked root nobody has.

    Sorted, so a run's log reads the same way twice and a person watching
    the panel can find their place. A root that does not exist is
    reported, not raised - see the result type.

    **A folder the walk cannot list is recorded, not skipped**. `os.walk`
    drops one in silence by default, and the prune that follows would
    then read every job under it as deleted - taking the links a user
    confirmed with them, which a re-scan cannot bring back. A folder that
    vanished mid-walk is absent, not unlistable, as there.
    """
    found: dict[str, Path] = {}
    missing: list[str] = []
    unlistable: list[str] = []
    tally = access_problems.Tally()

    def unlisted(exc: OSError) -> None:
        if access_problems.is_absent(exc):
            return
        folder = exc.filename or ""
        tally.add(folder, exc, doing="list")
        unlistable.append(str(folder))

    for root in roots:
        if not root.is_dir():
            missing.append(str(root))
            continue
        for dirpath, _dirnames, filenames in os.walk(root, onerror=unlisted):
            base = Path(dirpath)
            for name in filenames:
                if name.lower().endswith(PRINT_JOB_SUFFIXES):
                    path = base / name
                    found.setdefault(str(path), path)
    tally.log_summary("the print archive")
    return [found[key] for key in sorted(found)], tuple(missing), tuple(dict.fromkeys(unlistable))


def scan_print_archive(
    config: Config,
    on_progress: PrintArchiveProgress | None = None,
    *,
    cancel: threading.Event | None = None,
) -> PrintArchiveResult:
    """Read every job under the configured roots and store what it says.

    Single-threaded, like the cover backfill and unlike the model one.
    Two reads and a base64 decode per file is 28 ms against the real
    archive - 15 s for all 527 - where a mesh render is ~37 s and needed
    a process pool.

    **A pass only deletes what it looked at, and only if it looked.**
    Dropping the jobs a walk did not see is how a moved or deleted file
    stops being reported, and it is wrong in four ordinary situations:
    an unplugged share, a mount point that mounted nothing, a pass a
    person stopped half way (all three handled by _may_prune), and an
    archive root that has been RE-POINTED - where the old root's jobs are
    not gone, they are simply nobody's business anymore. The last one is
    why the delete is scoped to the roots this pass actually walked.
    """
    result = PrintArchiveResult()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        # The print folders as the Settings page holds them (print_folders).
        config = settings.apply(config, conn)
        roots = _roots(conn, config, result)
        jobs, result.missing_roots, result.unlistable = find_print_jobs(roots)
        result.roots = tuple(str(root) for root in roots)
        result.found = len(jobs)

        if on_progress is not None:
            on_progress.scan_started()
            on_progress.scan_finished(result.found)
        _read_all(conn, jobs, result, on_progress, cancel)

        if _may_prune(result, cancel):
            result.removed = library_db.delete_print_jobs_outside(
                conn, [str(path) for path in jobs], result.roots, unknown_under=result.unlistable
            )
    finally:
        conn.close()

    # After the reads and outside their connection, because it opens its
    # own: linking is a separate pass that has to be re-runnable on its
    # own (the library moves without the archive moving), and running it
    # here is only what makes one button do the whole job.
    _link(config, result, cancel)
    return result


def _link(config: Config, result: PrintArchiveResult, cancel: threading.Event | None) -> None:
    """What the files read are linked to: the models on their plates, and
    the printers' recorded prints of them. A printer's history is read when
    the printer is seen, so the archive's own change is what finds an older
    print its file."""
    result.links = print_links.link_print_job_objects(config, cancel=cancel)
    result.prints_found = print_runs.link_print_runs(config)
    result.colours = print_colours.give_to_projects(config, cancel=cancel)


def print_files_in_packs(config: Config, folders: Iterable[Path]) -> tuple[list[Path], tuple[str, ...]]:
    """The print files in these pack folders that are the print archive's,
    and the folders under them that could not be listed: what a run reads
    of the packs it filed.

    The print archive's are those under one of the print folders
    (print_folders), or, with none listed, those in a library the scan
    walks. A vendor's ready-sliced file in a library outside the print
    archive is not a print: one library held 2,138, such as the 532 of an
    airplanes bundle, and none was one. A folder that is not there is
    passed over: a pack built into a pack set has moved into the set's
    folder, which is walked."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        config = settings.apply(config, conn)
        if config.print_archive_paths:
            roots = config.print_archive_roots
        else:
            walkable, _not_walked = library_folders.to_walk(conn, config, writes=False)
            roots = tuple(library.path for library, _ in walkable)
    finally:
        conn.close()
    files, _gone, unlistable = find_print_jobs(tuple(dict.fromkeys(folders)))
    return [path for path in files if any(path.is_relative_to(root) for root in roots)], unlistable


def holds_prints(config: Config, library_path: Path) -> bool:
    """Whether a library is part of the print archive: every library is
    when no print folder is listed, and otherwise one that a print folder
    holds, or that holds one. A refresh reads its print files only then,
    as a run does. The print folders are those the Settings page holds
    (print_folders)."""
    config = settings.applied(config)
    if not config.print_archive_paths:
        return True
    return any(
        library_path.is_relative_to(root) or root.is_relative_to(library_path) for root in config.print_archive_roots
    )


def library_print_files(config: Config, conn: sqlite3.Connection, folder_id: int) -> list[Path]:
    """The print files in a library's packs that are the print archive's,
    as the content index holds them: what a refresh's Print files stage
    reads. From the index, not a walk: the refresh has just read the
    library, and a walk of a library of a million files would read it a
    second time."""
    files = [Path(path) for path in library_db.print_file_paths(conn, folder_id, PRINT_JOB_SUFFIXES)]
    config = settings.apply(config, conn)
    if not config.print_archive_paths:
        return files
    roots = config.print_archive_roots
    return [path for path in files if any(path.is_relative_to(root) for root in roots)]


def read_print_files(
    config: Config,
    files: list[Path],
    *,
    unlistable: tuple[str, ...] = (),
    on_progress: PrintArchiveProgress | None = None,
    cancel: threading.Event | None = None,
) -> PrintArchiveResult:
    """Read these print files, and only these, as the scan reads each, then
    link the plates as the scan does: a run's reading of the print files
    it filed (print_files_in_packs). The record of any other file is left
    as it is, so nothing is removed: a file not on the list is not known
    to be gone. `unlistable` is what finding them could not list, said
    under the job's line as the scan's is."""
    result = PrintArchiveResult(found=len(files), unlistable=unlistable)
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        if on_progress is not None:
            on_progress.scan_started()
            on_progress.scan_finished(result.found)
        _read_all(conn, files, result, on_progress, cancel)
    finally:
        conn.close()
    _link(config, result, cancel)
    return result


def _read_all(
    conn: sqlite3.Connection,
    jobs: list[Path],
    result: PrintArchiveResult,
    on_progress: PrintArchiveProgress | None,
    cancel: threading.Event | None,
) -> None:
    for index, path in enumerate(jobs):
        # At the top, like the cover backfill's: one job is ~28 ms,
        # so there is no finished work to protect by checking at the
        # bottom, and "do not start another one" is the clearer read
        # (cancellation.py explains the two shapes).
        if is_cancelled(cancel):
            logger.info(
                "print archive reading stopped on request after %d of %d job(s)",
                result.read + result.unchanged,
                result.found,
            )
            break
        _read_one(conn, path, index, result, on_progress)


def _read_one(
    conn: sqlite3.Connection,
    path: Path,
    index: int,
    result: PrintArchiveResult,
    on_progress: PrintArchiveProgress | None,
) -> None:
    """One job file, and never an exception: a print archive is walked in
    bulk and one bad file must not end the pass - the same resilience
    rule execution/thumbnailing.py applies per model."""
    name = path.name
    if on_progress is not None:
        on_progress.unit_started(index, result.found, name)
    start = time.monotonic()

    def finished(rendered: bool, outcome: str) -> None:
        if on_progress is not None:
            on_progress.unit_finished(index, result.found, name, time.monotonic() - start, rendered, outcome)

    try:
        stat = path.stat()
        modified_at = _modified_at(stat)
        if library_db.print_job_is_current(conn, str(path), stat.st_size, modified_at):
            result.unchanged += 1
            finished(False, "unchanged")
            return
        metadata = _reader_for(path)(path)
    except (OSError, PwmxFormatError, Gcode3mfFormatError) as e:
        # OSError, and the one refusal a reader is allowed to make. The
        # gcode reader is total - a text file that says nothing is still
        # a file somebody may have written by hand - but a `.pwmx` whose
        # magic is wrong is not a resin job at all, and reporting it as
        # unreadable is the honest answer rather than storing an empty
        # row for it. Anything else getting this far is a defect in a
        # reader rather than a bad file, and swallowing that would hide
        # it across a whole archive.
        result.unreadable[str(path)] = describe_exception(e)
        logger.warning("could not read print job %s: %s", path, describe_exception(e))
        finished(False, "unreadable")
        return

    job_id = library_db.upsert_print_job(
        conn, path=str(path), size_bytes=stat.st_size, modified_at=modified_at, metadata=metadata
    )
    result.read += 1
    picture = None
    if metadata.preview is not None:
        try:
            picture = encode.thumbnail_bytes(metadata.preview)
        except (OSError, ValueError) as e:
            # Decoded, but not one WebP can hold, such as a picture too
            # wide for it. The job is stored as one with no picture, so
            # no scan stops at this file, nor reads it again.
            logger.warning("the picture in %s cannot be kept: %s", path, describe_exception(e))
    library_db.record_print_job_preview(conn, job_id, picture)
    if picture is not None:
        result.previews += 1
    finished(True, "")


def _roots(conn, config: Config, result: PrintArchiveResult) -> tuple[Path, ...]:
    """What this pass walks. The print folders, as listed (print_folders).
    With none, the libraries - every one that is there. An unmounted library
    is an empty folder, and walked beside one that is mounted it would read
    as every job in it deleted: _may_prune's "found nothing" guard sees the
    other library's jobs, and would let the delete through."""
    if config.print_archive_paths:
        return config.print_archive_roots
    walkable, result.libraries_not_scanned = library_folders.to_walk(conn, config)
    return tuple(library.path for library, _ in walkable)


def _may_prune(result: PrintArchiveResult, cancel: threading.Event | None) -> bool:
    """Whether this pass has seen enough of the archive to be allowed to
    delete what it did not find.

    Three ways it has not, and all three are ordinary rather than
    exotic: a root that is not mounted, a walk that found nothing at all,
    and a pass a person stopped half way. Each of them produces exactly
    the same evidence as "every job was deleted", and acting on that
    would empty the table for a share that is merely unplugged.
    """
    return bool(result.found) and not result.missing_roots and not is_cancelled(cancel)


def describe_result(result: PrintArchiveResult) -> list[str]:
    """The scan summary, as lines - shared by the CLI and the WebUI job
    panel so the two cannot drift into describing the same pass
    differently. Its counts first, then what needs a person
    (describe_attention)."""
    job_word = "job" if result.read == 1 else "jobs"
    lines = [
        f"Read {result.read} print {job_word} of {result.found} found"
        f" ({result.unchanged} unchanged, {result.previews} with a preview)."
    ]
    if result.removed:
        gone_word = "job" if result.removed == 1 else "jobs"
        lines.append(f"{result.removed} {gone_word} whose file is missing were removed.")
    if result.unreadable:
        bad_word = "file" if result.unreadable_count == 1 else "files"
        lines.append(f"{result.unreadable_count} {bad_word} could not be read.")
    lines.extend(print_links.describe_result(result.links))
    if result.prints_found:
        one = result.prints_found == 1
        lines.append(f"Linked {result.prints_found} recorded print{' to its file' if one else 's to their files'}.")
    lines.extend(print_colours.describe_result(result.colours))
    lines.extend(describe_attention(result))
    return lines


def describe_attention(result: PrintArchiveResult) -> list[str]:
    """What of a scan needs a person, as lines: where it could not look,
    and where it looked and found nothing. The Prints page shows these
    under the scan's line, and its counts behind the line's (i)."""
    lines = []
    if result.missing_roots:
        lines.append("Not scanned, and nothing was removed because of it: " + ", ".join(result.missing_roots))
    if result.libraries_not_scanned:
        lines.append(
            "Libraries not scanned, and nothing in them removed: " + "; ".join(result.libraries_not_scanned)
        )
    if result.unlistable:
        folder_word = "folder" if len(result.unlistable) == 1 else "folders"
        lines.append(
            f"{len(result.unlistable)} {folder_word} could not be listed; the jobs in them were kept: "
            + ", ".join(result.unlistable)
        )
    if not result.found and not result.missing_roots and result.roots:
        # Name where it looked. There is always somewhere - unset means the
        # library itself - so "nothing found" is a fact about a place
        # rather than a missing setting, and a person who keeps their jobs
        # elsewhere needs to be told which knob moves it. A reading of a
        # list of files, a refresh's or a run's, looked in no place, and
        # its first line has said it found none (it said "under .").
        lines.append(
            "No " + " or ".join(PRINT_JOB_SUFFIXES) + " files under " + ", ".join(result.roots) + "."
        )
        lines.append(
            "If your sliced jobs live somewhere else, add their folder to the print folders "
            "on Admin → Settings, under Printers."
        )
    return lines
