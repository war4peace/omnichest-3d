"""What lives in the appdata volume, and what removes it again.

`<config_path>/` holds four kinds of thing: the two databases (unless
OMNICHEST_DATABASE_PATH puts them in a folder of their own), the
marketing-string and name-override files, one pair of run files per run,
and whatever earlier designs left behind. Only the first two are managed
by anything. After a year the rest was 31 run files, a `thumbnails/`
directory of PNGs from a design retired at schema 8, and 301
`source_hash_cache` rows for archives that no longer exist. None of it is
a defect and all of it is what an appdata volume looks like unless
something says otherwise.

This is that something. It runs at startup (webui/app.py's lifespan,
beside delete_expired_sessions, for the same reason: there is never a
hurry, and it costs one directory listing on a path already in hand) and
it is deliberately not a schema step - initialize_schema takes a
connection and knows nothing about config_path, and two of these three
cleanups are about files rather than rows.

WHAT IT WILL NOT DO. It never touches the databases, the pointer file, or
anything it does not recognise. `remove_retired_thumbnail_folder` refuses
a `thumbnails/` directory holding anything other than the exact
`<digits>.png` shape schema 8 wrote, because "delete a directory under
appdata" is not a power this module should have in general - it is
allowed to remove one specific artifact it can positively identify.

Of the database copies in `backups/` beside the database, the newest are kept
- as many as Admin -> Database says, 3 unless changed - and the older ones
go, with what SQLite keeps beside them. Only what is positively a copy: a
database file, or a folder holding nothing but database files. Anything else
in `backups/` is left and named in the log, and nothing outside it is a copy.
Where the admin names a backup folder of their own (OMNICHEST_BACKUP_PATH),
it may hold anything, so there a copy is only one this tool wrote: named
`omnichest3d-...` and stamped by `library_db.backup_to`.

And the disk itself: `data_disk` says how much is free where the databases
live, against a floor - the two databases' own size, never under 2 GB, so a
migration or a backup always has room. A job does not start under it
(webui/pipeline_jobs.py); one running is never stopped.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from omnichest3d.config import BACKUPS_FOLDER_NAME, Config
from omnichest3d.execution.run_state import read_current_run_pointer

logger = logging.getLogger(__name__)

#: How many runs keep their meta + journal pair. A run's files are ~55 KB
#: together, so this is not about space - it is about `runs/` staying a
#: directory a person can read. Fifty is roughly a year of this library's
#: real rate (31 files in the first year) and several months of a busy
#: one, and the pair the current-run pointer names is kept regardless of
#: where it falls in the order.
RUN_FILES_KEPT = 50

#: The file-per-model thumbnail store retired at schema 8, when
#: thumbnails moved into the database as BLOBs. Every file it ever wrote
#: was named after a model id.
_RETIRED_THUMBNAIL_DIR = "thumbnails"
_RETIRED_THUMBNAIL_FILE = re.compile(r"^\d+\.png$")


def _run_ids(runs_dir: Path) -> list[str]:
    """Every run that has a meta file, oldest first.

    Sorted by NAME, which is chronological because a run id is
    `run-<UTC timestamp>-<hex>` (execution/runner.py's _new_run_id).
    Deliberately not by mtime: a meta file is rewritten when the run
    finishes and again when a cut-off one is tidied up, so mtime orders
    runs by when they were last touched, not by when they ran.
    """
    return sorted(p.name.removesuffix(".meta.json") for p in runs_dir.glob("*.meta.json"))


def prune_run_files(config_path: Path, keep: int = RUN_FILES_KEPT) -> int:
    """Delete all but the newest `keep` run pairs. Returns how many files
    it removed.

    The pair the current-run pointer names is never removed, wherever it
    falls: that is the run the next start tidies up if it was cut off
    (execution/cut_off_run.py), and deleting it would leave a pointer at
    nothing. `current.json` itself is not a run file and is
    never a candidate - it has no `.meta.json` name.

    A journal with no meta file is left alone rather than treated as an
    orphan to sweep. Nothing writes that combination today, and guessing
    at the intent of a file this did not create is how a cleanup becomes
    a bug report.
    """
    runs_dir = config_path / "runs"
    if not runs_dir.is_dir():
        return 0
    run_ids = _run_ids(runs_dir)
    if len(run_ids) <= keep:
        return 0
    current = read_current_run_pointer(config_path)
    doomed = [run_id for run_id in run_ids[: len(run_ids) - keep] if run_id != current]

    removed = 0
    for run_id in doomed:
        for path in (runs_dir / f"{run_id}.meta.json", runs_dir / f"{run_id}.journal.jsonl"):
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                logger.exception("could not prune run file %s", path)
    if removed:
        logger.info("pruned %d run file(s) for %d run(s), keeping the newest %d", removed, len(doomed), keep)
    return removed


def remove_retired_thumbnail_folder(config_path: Path) -> bool:
    """Remove `<config_path>/thumbnails/`, the file-per-model store
    retired at schema 8, and say whether it did.

    Only if every entry in it is a `<digits>.png` file. That check is the
    whole safety argument: it identifies the directory as the artifact
    this function is allowed to delete, rather than trusting a name. A
    directory of that name holding anything else belongs to somebody
    else, is left exactly where it is, and is logged once so it can be
    looked at.
    """
    folder = config_path / _RETIRED_THUMBNAIL_DIR
    if not folder.is_dir():
        return False
    entries = list(folder.iterdir())
    unexpected = [e.name for e in entries if not (e.is_file() and _RETIRED_THUMBNAIL_FILE.match(e.name))]
    if unexpected:
        logger.warning(
            "%s holds %d entry/entries this does not recognize (%s...) - leaving it alone",
            folder,
            len(unexpected),
            ", ".join(sorted(unexpected)[:3]),
        )
        return False
    try:
        shutil.rmtree(folder)
    except OSError:
        logger.exception("could not remove the retired thumbnail folder %s", folder)
        return False
    logger.info("removed the retired thumbnail folder %s (%d file(s) from schema 8)", folder, len(entries))
    return True


# --- the database copies ---

#: Where the copies are kept, beside the database unless OMNICHEST_BACKUP_PATH
#: says otherwise (Config.backup_path): where the hand-made ones went, and
#: where a `db backup` written into it joins them.
BACKUPS_FOLDER = BACKUPS_FOLDER_NAME
#: How every copy this tool names begins, and so the only copies removed
#: from a backup folder the admin named (database_copies, `ours_only`).
COPY_PREFIX = "omnichest3d-"
_SQLITE_HEADER = b"SQLite format 3\x00"
#: What SQLite keeps beside a database file in WAL mode.
_SIDECARS = ("-wal", "-shm")


@dataclass(frozen=True)
class DatabaseCopy:
    #: The file, or the folder holding a pair (`omnichest3d.db` and
    #: `thumbnails.db`, as the earliest copies were taken).
    path: Path
    #: When it was taken, in seconds since the epoch: the moment
    #: `library_db.backup_to` stamped in it, or else its newest file's
    #: modification time.
    taken: float
    size_bytes: int
    #: Every file that goes with it: its sidecars, a folder's every file.
    files: tuple[Path, ...]
    #: Which database it is a copy of (library_db.DATABASE_ID), or None
    #: for one made before copies said.
    database_id: str | None = None


@dataclass
class PrunedCopies:
    kept: int = 0
    removed: list[DatabaseCopy] = field(default_factory=list)
    #: What is in `backups/` and is not a copy: left, by name.
    not_copies: list[str] = field(default_factory=list)

    @property
    def removed_bytes(self) -> int:
        return sum(copy.size_bytes for copy in self.removed)


def _is_database(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def _stamped(path: Path) -> float | None:
    """The moment backup_to stamped in a copy, read without writing a
    byte - `immutable` asks SQLite to take no lock and make no sidecar -
    or None for a copy with no stamp, or none it can read."""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'backup_taken_at'").fetchone()
        finally:
            conn.close()
        return datetime.fromisoformat(row[0]).timestamp() if row else None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def _copy_of(entry: Path, databases: list[Path], sidecars: list[Path]) -> DatabaseCopy:
    files = databases + sidecars
    stamps = [stamp for stamp in (_stamped(db) for db in databases) if stamp is not None]
    # By the database files' own times, never a sidecar's: SQLite touches
    # those whenever the copy is opened.
    taken = max(stamps) if stamps else max(os.lstat(db).st_mtime for db in databases)
    size = sum(os.lstat(f).st_size for f in files)
    database_id = next((said for said in (_database_id_of(db) for db in databases) if said is not None), None)
    return DatabaseCopy(path=entry, taken=taken, size_bytes=size, files=tuple(files), database_id=database_id)


def database_copies(folder: Path, *, ours_only: bool = False) -> tuple[list[DatabaseCopy], list[str]]:
    """The copies in the backup folder `folder`, newest first, and the
    names of what else is there. A copy is a database file - its `-wal`
    and `-shm` with it - or a folder holding database files and their
    sidecars and nothing else. A link is never followed, and is not a
    copy.

    `ours_only` for a folder the admin named (Config.backup_folder_is_ours
    false), which may hold another program's databases: there a copy is
    also named COPY_PREFIX... and stamped by backup_to, and anything else
    is somebody else's."""
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return [], []
    names = {entry.name for entry in entries}
    copies: list[DatabaseCopy] = []
    others: list[str] = []
    for entry in entries:
        if entry.name.startswith(COPY_PREFIX) and entry.name.endswith(".partial"):
            # One being written (database_copies.make_copy), or one a stop
            # left half-made, which the next copy removes: no copy yet.
            continue
        try:
            mode = os.lstat(entry).st_mode
            if entry.name.endswith(_SIDECARS) and entry.name[:-4] in names and stat.S_ISREG(mode):
                if _is_database(entry.with_name(entry.name[:-4])):
                    continue  # goes with its database
                others.append(entry.name)
            elif stat.S_ISREG(mode) and _is_database(entry):
                sidecars = [entry.with_name(entry.name + s) for s in _SIDECARS if entry.name + s in names]
                copies.append(_copy_of(entry, [entry], sidecars))
            elif stat.S_ISDIR(mode):
                inside = sorted(entry.iterdir())
                inner = {f.name for f in inside}
                databases = [f for f in inside if stat.S_ISREG(os.lstat(f).st_mode) and _is_database(f)]
                held = {f.name for f in databases}
                sidecars = [f for f in inside if f.name.endswith(_SIDECARS) and f.name[:-4] in held]
                if databases and len(databases) + len(sidecars) == len(inner):
                    copies.append(_copy_of(entry, databases, sidecars))
                else:
                    others.append(entry.name)
            else:
                others.append(entry.name)
        except OSError:
            others.append(entry.name)
    if ours_only:
        theirs = [copy for copy in copies if not _ours(copy)]
        copies = [copy for copy in copies if _ours(copy)]
        others = sorted(others + [copy.path.name for copy in theirs])
    copies.sort(key=lambda copy: (copy.taken, copy.path.name), reverse=True)
    return copies, others


def _ours(copy: DatabaseCopy) -> bool:
    """A copy this tool wrote: its name, and in one of its database files
    backup_to's stamp or the note of how it was made - which an exported
    database brought back by Import carries, with no stamp
    (database_export). Either alone could be a coincidence."""
    if not copy.path.name.startswith(COPY_PREFIX):
        return False
    return any(
        _stamped(path) is not None or _made_here(path)
        for path in copy.files
        if not path.name.endswith(_SIDECARS)
    )


def _made_here(path: Path) -> bool:
    return _copy_made_by(path) is not None


#: How a daily copy says it was made (database_copies.MADE_BY): the one
#: kind *Daily copies kept* counts.
DAILY = "daily"


def made_by(copy: DatabaseCopy) -> str | None:
    """How a copy says it was made, in its library file's `meta`
    (database_copies.MADE_BY's keys); None for one that does not say."""
    for path in copy.files:
        if not path.name.endswith(_SIDECARS) and (said := _copy_made_by(path)) is not None:
            return said
    return None


def _copy_made_by(path: Path) -> str | None:
    """`copy_made_by` in one database file, read without writing a byte."""
    return _meta_of(path, "copy_made_by")


def _database_id_of(path: Path) -> str | None:
    """Which database one database file is a copy of, read without
    writing a byte."""
    from omnichest3d.library_db import DATABASE_ID

    return _meta_of(path, DATABASE_ID)


def _meta_of(path: Path, key: str) -> str | None:
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def of_database(copy: DatabaseCopy, database_id: str | None) -> bool:
    """Whether a copy is of the database `database_id` names, the only
    copies that database counts and prunes. A copy made before copies
    said which they were of is counted, as every copy was; so is every
    copy when the database's own id is not known."""
    return database_id is None or copy.database_id is None or copy.database_id == database_id


def prune_database_copies(
    folder: Path,
    kept: int,
    *,
    written: Path | None = None,
    ours_only: bool = False,
    who: str = "Daily backups kept",
    database_id: str | None = None,
) -> PrunedCopies:
    """Every daily copy in the backup folder `folder` but the newest `kept`
    removed, with what goes with it - never fewer than one kept, whatever
    is asked. Each is named in the log as it goes, and so is what is in
    `backups/` and is not a copy; in a folder the admin named
    (`ours_only`), the rest is theirs and goes unremarked.

    **Only the daily copies count, and only they go**. A copy made *Before
    a restore*, *By hand* or *Imported*, and one that does not say how it
    was made - `db backup`'s, or one made before the tool wrote it down -
    stays until an admin deletes it from Admin -> Database, which lists
    each with its size. Counted by time alone, the copy *Before a restore*,
    the only way back from a restore gone wrong, went with the third daily
    copy after it, and so did two copies made by hand before a migration.

    `written` is a copy just written: kept and counted first, whatever the
    times say - a clock set wrong, then or since, must not make the copy
    just taken the one removed.

    **Only the copies of this database count, and only they go**
    (`database_id`). A server set up again, or a second server, pointed at
    a folder holding another's copies counted them against its own number:
    it removed one of the other's on each day it made one, and the other
    did the same. A copy of another database stays, listed for Restore...
    as such, until an admin deletes it.

    Each goes through the deletions log (delete_copy), as `who`: the
    setting whose number it keeps, or the admin who lowered it."""
    kept = max(1, kept)
    copies, others = database_copies(folder, ours_only=ours_only)
    daily = [copy for copy in copies if made_by(copy) == DAILY and of_database(copy, database_id)]
    if written is not None:
        daily.sort(key=lambda copy: copy.path.resolve() not in (written.resolve(), written.resolve().parent))
    result = PrunedCopies(kept=min(kept, len(daily)), not_copies=others)
    if others and not ours_only:
        logger.info(
            "%s holds %d item(s) that are not database backups, left as they are: %s",
            folder, len(others), ", ".join(others[:10]),
        )
    theirs = [copy.path.name for copy in copies if not of_database(copy, database_id)]
    if theirs:
        logger.info(
            "%s holds %d backup(s) of another database, left as they are: %s",
            folder, len(theirs), ", ".join(theirs[:10]),
        )
    for copy in daily[kept:]:
        why = "only the newest daily backup is kept" if kept == 1 else f"only the newest {kept} daily backups are kept"
        if delete_copy(copy, who=who, kind="daily", why=why) is None:
            result.removed.append(copy)
    if result.removed:
        logger.info(
            "removed %d database backup(s), %.1f GB, from %s; kept the newest %d daily",
            len(result.removed), result.removed_bytes / 1e9, folder, result.kept,
        )
    return result


def delete_copy(copy: DatabaseCopy, *, who: str, kind: str, why: str) -> str | None:
    """A database copy deleted through the deletions log, as every
    deletion is (deletions.deleting): a line before, naming the copy, its
    kind, its size and when it was taken, each file named when it holds
    more than one, and a line after. A copy that is a folder goes with
    its last file. None once every file of it is gone, or what is still
    there and why.

    The prune said "removed the database copy" under this module's own
    logger after the files were gone, so a search of the Logs page for
    the deletions log, which exists so that every deletion is found,
    never found it; in the external folder these are files on the admin's
    own share."""
    from omnichest3d import deletions

    folder = copy.path.parent
    taken = datetime.fromtimestamp(copy.taken).astimezone().isoformat(timespec="minutes")
    what = f"the database backup {copy.path} ({kind}, {size_said(copy.size_bytes)}, taken {taken})"
    relatives = [path.relative_to(folder).as_posix() for path in copy.files]
    with deletions.deleting(who, folder, str(folder), what, why) as going:
        if len(relatives) > 1:
            going.naming(relatives)
        removals = [going.file(relative) for relative in relatives]
    problems = [
        f"{relative}: {removal.describe()}"
        for relative, removal in zip(relatives, removals, strict=True)
        if not removal.done
    ]
    if not problems and os.path.lexists(copy.path):
        problems.append(f"{copy.path.name}: it is still there")
    return problems[0] if problems else None


def prune_copies(config: Config, *, written: Path | None = None) -> PrunedCopies:
    """The copies in this configuration's backup folder pruned to the
    number Admin -> Database keeps, by the rule its folder takes."""
    return prune_database_copies(
        config.backup_path,
        copies_kept(config.database_path),
        written=written,
        ours_only=not config.backup_folder_is_ours,
        database_id=live_database_id(config.database_path),
    )


def live_database_id(database_path: Path) -> str | None:
    """The id of the database in `database_path` (library_db.DATABASE_ID),
    or None for a library with no database yet, or one that will not
    say."""
    from omnichest3d import library_db

    if not library_db.db_path(database_path).exists():
        return None
    try:
        conn = library_db.connect(database_path)
    except sqlite3.Error:
        return None
    try:
        return library_db.get_meta(conn, library_db.DATABASE_ID)
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def copies_kept(database_path: Path) -> int:
    """How many copies Admin -> Database keeps, read from the database in
    `database_path` - or the default, for a library with no database
    yet, or one that will not say."""
    from omnichest3d import library_db, settings

    if not library_db.db_path(database_path).exists():
        return settings.DATABASE_COPIES_KEPT.default
    try:
        conn = library_db.connect(database_path)
    except sqlite3.Error:
        return settings.DATABASE_COPIES_KEPT.default
    try:
        return settings.saved_or_default(conn, settings.DATABASE_COPIES_KEPT)
    except sqlite3.Error:
        return settings.DATABASE_COPIES_KEPT.default
    finally:
        conn.close()


# --- the disk the databases live on ---

#: The least a new job starts with free where the databases live: their
#: own size, and never under this.
DATA_FLOOR_MIN_BYTES = 2 * 10**9


def _gb(num_bytes: int) -> str:
    return f"{num_bytes / 1e9:.1f} GB"


def size_said(num_bytes: int) -> str:
    """A size as the copies' pages say it: TB or GB to a tenth, or whole
    MB, never under one."""
    if num_bytes >= 10**12:
        return f"{num_bytes / 1e12:.1f} TB"
    if num_bytes >= 10**9:
        return f"{num_bytes / 1e9:.1f} GB"
    return f"{max(1, round(num_bytes / 1e6))} MB"


@dataclass(frozen=True)
class DataDisk:
    free: int
    floor: int

    @property
    def short(self) -> bool:
        return self.free < self.floor

    def refusal(self) -> str | None:
        """Why a new job does not start, or None when it may."""
        if not self.short:
            return None
        return (
            f"Only {_gb(self.free)} is free where the database lives, and a job needs {_gb(self.floor)} there "
            "to start: free some space there first."
        )


def data_disk(database_path: Path) -> DataDisk:
    """The free space where the databases live - the folder
    `database_path` - and the floor under which no job starts: the two
    databases and their sidecars together, at least DATA_FLOOR_MIN_BYTES."""
    from omnichest3d import library_db

    databases = 0
    for db in (library_db.db_path(database_path), library_db.images_db_path(database_path)):
        for path in (db, db.with_name(db.name + "-wal")):
            try:
                databases += os.stat(path).st_size
            except OSError:
                pass
    return DataDisk(free=shutil.disk_usage(database_path).free, floor=max(DATA_FLOOR_MIN_BYTES, databases))


def room_for_a_job(database_path: Path) -> str | None:
    """A job slot's question before it starts anything: why not, or None.
    A disk that cannot be read is no reason to refuse."""
    try:
        return data_disk(database_path).refusal()
    except OSError:
        return None


def database_left_behind(config: Config) -> str | None:
    """Why the program must not start, or None: OMNICHEST_DATABASE_PATH names a
    folder that holds no database, while the config folder holds the one used
    until now.

    Every `library_db.connect` makes what it does not find, so a server started
    so served two new, empty files: no account and no pack, the sign-in page of
    a tool that knew nothing, and not a line in the log. One edit of the Unraid
    template without the move does it, or a host folder mistyped. A new
    installation, with a database in neither place, starts as before, and so
    does one whose files were moved. A folder that cannot be read is no answer:
    `connect` says what is wrong with it. A folder with a restore pending is
    the database's, though a start stopped during the swap left it without the
    file: the next start finishes the swap."""
    from omnichest3d import database_restore, library_db

    named = config.database_folder
    if named is None:
        return None
    try:
        if (
            library_db.db_path(named).exists()
            or (named / database_restore.PENDING).exists()
            or not library_db.db_path(config.config_path).exists()
        ):
            return None
    except OSError:
        return None
    return (
        f"OMNICHEST_DATABASE_PATH names {named}, which holds no database, and {config.config_path} holds one. "
        "Move omnichest3d.db and thumbnails.db there with the server stopped, or unset OMNICHEST_DATABASE_PATH. "
        "Nothing was done."
    )


def tidy_appdata(config: Config) -> None:
    """Everything above, in one call, for the one caller that has a
    Config in hand. Never raises: an appdata tidy that can stop a server
    from starting is a worse problem than the mess it cleans up."""
    try:
        prune_run_files(config.config_path)
        remove_retired_thumbnail_folder(config.config_path)
        prune_copies(config)
        # Folders a delete left for files still open elsewhere, whose
        # handles a restart may well have closed.
        from omnichest3d import locked_leftovers

        locked_leftovers.sweep(config.config_path)
        # The scratch folders a stop of the tool left under stl_tmp, those
        # this install wrote down.
        from omnichest3d import scratch_folders

        scratch_folders.sweep(config.config_path)
        # What a restore left beside the database when a start stopped
        # before removing it, now that the database in place has opened.
        from omnichest3d import database_restore

        database_restore.remove_leftovers(config)
        # The 3D viewer's converted-mesh cache (webui/mesh_cache.py).
        # Imported here, not at module scope, so appdata stays free of the
        # webui package it is a layer below. Every serve prunes too; this
        # is the catch-up for a cap lowered while the server was down.
        from omnichest3d.webui.mesh_cache import prune_mesh_cache

        prune_mesh_cache(config.config_path, config.viewer_cache_bytes)
        # Said once at startup, after the copies have gone: under it, no
        # job starts until there is room.
        disk = data_disk(config.database_path)
        if disk.short:
            logger.warning(
                "only %s is free where the database lives (%s): no job starts until %s is",
                _gb(disk.free), config.database_path, _gb(disk.floor),
            )
    except Exception:  # noqa: BLE001 - startup must survive anything here
        logger.exception("appdata tidy failed; continuing")
