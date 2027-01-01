"""Putting a copy of the database back.

**A copy is checked before anything changes**: an SQLite file, whole
(`PRAGMA quick_check`), this tool's (its `meta` holds a `store_id`), no
newer than this code's schema, and with its pictures a pair of one
`store_id`.

**The swap happens at startup.** The server keeps one connection open
for its whole life, and every request opens its own, so a file replaced
under a running server would be read half old and half new. Restore
puts a copy of the copy's files beside the database (`restore-staged/`:
copied, never linked, since SQLite writes a database in place and a link
would make the kept copy the live database; and so that pruning the
backup folder cannot take the copy away first), makes a copy of the
database as it is now (*Before a restore*), writes
`restore-pending.json`, and restarts. Before the new process opens
anything (webui/app.py's lifespan), `apply_pending` moves the current
files and their `-wal` and `-shm` aside and puts the copy's in their
place; the schema migrates it, and its new `store_id` drops the
thumbnails made after it (library_db/schema.py, _reconcile_image_store).
If it does not open, the old files come back and the page says why.

**A start stopped during the swap is taken up by the next**: a power cut or
a kill between two renames. The note names the folder the old files go to
before the first one moves, and says so before the old files start coming
back, so the next start finishes what the last began: a staged file still
there goes in, one gone is in already. The note goes once the database in
place opens or the old files are back, and only then the folders beside it,
through the deletions log; ones a start stopped before removing go at the
next start, once the database opens (`remove_leftovers`).

**A copy with its pictures is undone with the pictures too**. Restoring one
deletes the pictures as they were, so *Before a restore* holds them as well
when they fit beside the copy staged, and the confirmation says when they do
not. Pictures put in place say so (library_db.mark_pictures_restored):
restored beside them, a copy of the library taken before that moment,
*Before a restore* of the library alone among them, has every thumbnail made
again, since the pictures were drawn for another library's ids.

**What a restore forgets**: the pre-check's choices, which name packs by
ids the copy may give others, and the current-run pointer, since the
last run may be one the copy never knew.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from omnichest3d import after_restore, appdata, copying, database_copies, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import draw_estimate, picture_thumbnails
from omnichest3d.execution.run_state import pointer_path
from omnichest3d.library_db.schema import _SCHEMA_VERSION
from omnichest3d.planning.spent_choices import CHOICE_FILES

logger = logging.getLogger(__name__)

PENDING = "restore-pending.json"
#: The note being rewritten (_write_note), until it takes the note's name.
_PENDING_PART = PENDING + ".part"
STAGED = "restore-staged"
#: The folder a swap moves the files it replaces into, the moment it
#: began after it: `restore-replaced-20261207-193500`.
REPLACED = "restore-replaced-"
_SIDECARS = ("", "-wal", "-shm")
_HEADER = b"SQLite format 3\x00"

#: How the thumbnails a restore leaves missing come back.
SHRINK = after_restore.SHRINK
DRAW = after_restore.DRAW


class RestoreRefused(Exception):
    """Why a copy is not restored: a sentence for the page."""


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)


def check_copy(library: Path, pictures: Path | None = None, *, thorough: bool = True) -> str | None:
    """Why this copy cannot be restored, or None when it can.

    `thorough` reads every page (`PRAGMA quick_check`). The confirmation
    leaves that to Restore itself, which runs it on the files once they
    are beside the database (stage): read from a share, a copy of 7 GB
    with its pictures took 299 s to check, in pages read out of order over
    the network, before the pop-up could open."""
    for path in (library, pictures):
        if path is None:
            continue
        try:
            with open(path, "rb") as fh:
                if fh.read(len(_HEADER)) != _HEADER:
                    return f"{path.name} is not a database."
            if not thorough:
                continue
            conn = _open_ro(path)
            try:
                if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    return f"{path.name} is damaged."
            finally:
                conn.close()
        except (OSError, sqlite3.Error) as exc:
            return f"{path.name} cannot be read: {exc}."
    conn = _open_ro(library)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        store_id = _meta(conn, "store_id")
    except sqlite3.DatabaseError as exc:
        return f"{library.name} cannot be read: {exc}."
    finally:
        conn.close()
    if store_id is None:
        return "This is not a backup of an OmniChest 3D database."
    if version > _SCHEMA_VERSION:
        return "This backup was made by a newer version of OmniChest 3D, which this one cannot read."
    if pictures is not None:
        conn = _open_ro(pictures)
        try:
            theirs = _meta(conn, "store_id")
        except sqlite3.DatabaseError as exc:
            return f"{pictures.name} cannot be read: {exc}."
        finally:
            conn.close()
        if theirs != store_id:
            return "Its pictures were not copied with its library, so the two are not a pair."
    return None


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    """What the copy's `meta` holds under `key`; None when it has none, or
    no such table. A damaged page raises: it says nothing of what the copy
    is."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


# --- what restoring it would do ---------------------------------------------------


@dataclass(frozen=True)
class Counts:
    packs: int
    models: int
    users: int
    libraries: int


@dataclass(frozen=True)
class Summary:
    taken: str | None
    with_pictures: bool
    copy: Counts
    now: Counts
    #: Packs in the library now that the copy does not have.
    only_now: int
    #: Models of the copy left without a thumbnail, and the two ways back;
    #: None for a copy with its pictures.
    need_thumbnails: int | None = None
    shrink_seconds: float | None = None
    draw: draw_estimate.DrawEstimate | None = None
    #: For a copy with its pictures: whether the copy made first,
    #: *Before a restore*, holds the pictures as they are now too.
    before_with_pictures: bool | None = None


def _taken(library: Path) -> str | None:
    """When a copy was made; None for an Export, which does not say. The
    first opening of a restored database forgets it."""
    copy = _open_ro(library)
    try:
        return _meta(copy, "backup_taken_at")
    finally:
        copy.close()


def _counts(conn: sqlite3.Connection) -> Counts:
    def one(table: str) -> int:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    # A copy from before a library was a row of its own has no such table.
    libraries = one("library_folders") if _has_table(conn, "library_folders") else 0
    return Counts(one("packs"), one("models"), one("users"), libraries)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _libraries(live: sqlite3.Connection, copy: sqlite3.Connection) -> list[library_folders.LibraryFolder]:
    """The libraries the copy's packs may be in: this database's, or, for a
    database that has no pack yet, the copy's own, whose folders are
    usually at the same paths here."""
    ours = library_folders.folders(live)
    if live.execute("SELECT 1 FROM packs LIMIT 1").fetchone() is not None:
        return ours
    try:
        return ours + library_folders.folders(copy)
    except (sqlite3.Error, IndexError):
        return ours  # a copy from before its libraries' rows held all that is read of them


#: What the estimates read of a copy's models, and what a copy made
#: before a column existed stands in for it.
_OPTIONAL = {"preview_stale": "0", "preview_owed": "0", "preview_by_name": "0", "draw_seconds": "NULL"}


def _copy_models(copy: sqlite3.Connection) -> list[sqlite3.Row]:
    columns = {row[1] for row in copy.execute("PRAGMA table_info(models)")}
    optional = ", ".join(
        f"m.{name}" if name in columns else f"{missing} AS {name}" for name, missing in _OPTIONAL.items()
    )
    return copy.execute(
        f"SELECT m.id, m.pack_id, m.relative_path, m.ext, m.size_bytes, {optional}, p.stl_out_path "
        "FROM models m JOIN packs p ON p.id = m.pack_id"
    ).fetchall()


def summary(config: Config, library: Path, pictures: Path | None) -> Summary:
    """What restoring this copy would change, said before anything does."""
    copy = _open_ro(library)
    copy.row_factory = sqlite3.Row
    live = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(live)
        taken = _meta(copy, "backup_taken_at")
        copy_counts, now_counts = _counts(copy), _counts(live)
        copy_paths = {row[0] for row in copy.execute("SELECT stl_out_path FROM packs")}
        only_now = sum(1 for row in live.execute("SELECT stl_out_path FROM packs") if row[0] not in copy_paths)
        if pictures is not None:
            staged = library.stat().st_size + pictures.stat().st_size
            return Summary(
                taken, True, copy_counts, now_counts, only_now, before_with_pictures=_room_for_pictures(config, staged)
            )
        has_seconds = "draw_seconds" in {row[1] for row in copy.execute("PRAGMA table_info(models)")}
        rows = _copy_models(copy)
        kept = _surviving_thumbnails(live, copy)
        # What the restore takes away, not what is missing already: a
        # model with no thumbnail now - failed, held, never drawn - is
        # owed one whatever is restored, and was counted until a live
        # check said 5,948 for a copy two minutes old.
        had = {row[0] for row in live.execute("SELECT model_id FROM images.thumbnails")}
        known = {row[0] for row in live.execute("SELECT id FROM models")}
        renderable = {ext.lower() for ext in picture_thumbnails.RENDERABLE_EXTS}
        missing = [
            row
            for row in rows
            if row["id"] not in kept
            and (row["id"] in had or row["id"] not in known)
            and row["ext"].lower().lstrip(".") in renderable
        ]
        rates = draw_estimate.rates(copy) if has_seconds else draw_estimate.Rates({}, None)
        if not rates.known:
            rates = draw_estimate.rates(live)
        drawn = draw_estimate.estimate(missing, config, rates)
        originals = {}
        for row in missing[:: max(1, len(missing) // 20)][:20]:
            originals[row["pack_id"]] = set(library_db.pack_original_images(live, row["pack_id"]))
        shrink = picture_thumbnails.measured_seconds(missing, originals, _libraries(live, copy))
        return Summary(taken, False, copy_counts, now_counts, only_now, len(missing), shrink, drawn)
    finally:
        copy.close()
        live.close()


def _surviving_thumbnails(live: sqlite3.Connection, copy: sqlite3.Connection) -> set[int]:
    """The models whose thumbnail a restore of the library alone keeps,
    as library_db's _reconcile_image_store decides on the first open:

    - a copy with an id of its own (backup_to's): those made no later
      than it was taken, or none when nothing says when that was, or when
      it was taken before the pictures beside it were restored with a
      library of their own;
    - a plain copy, sharing the pictures' id - a `cp`, or an Export:
      those made no later than the newest it knew of, its
      `thumbnails_through`, or all when it has none;
    - a copy stamped and sharing the id, or pictures with no id: all."""
    every = "SELECT model_id FROM images.thumbnails"
    ours = live.execute("SELECT value FROM images.meta WHERE key = 'store_id'").fetchone()
    theirs, taken = _meta(copy, "store_id"), _meta(copy, "backup_taken_at")
    if ours is None or ours[0] is None:
        return {row[0] for row in live.execute(every)}
    if theirs is not None and theirs == ours[0]:
        through = _meta(copy, "thumbnails_through")
        if taken is not None or through is None:
            return {row[0] for row in live.execute(every)}
        return {row[0] for row in live.execute(f"{every} WHERE generated_at <= ?", (through,))}
    if taken is None:
        return set()
    restored = live.execute("SELECT value FROM images.meta WHERE key = 'restored_at'").fetchone()
    if restored is not None and taken < restored[0]:
        return set()
    return {row[0] for row in live.execute(f"{every} WHERE generated_at <= ?", (taken,))}


def _room_for_pictures(config: Config, staged: int) -> bool:
    """Whether *Before a restore* can hold the pictures too: a copy of
    the database with its pictures, in the backup folder, once `staged`
    bytes of the copy restored are beside the database."""
    room = database_copies.room_for_a_copy(config, with_pictures=True)
    folder = database_copies.existing_folder(database_copies.folder_of(config, database_copies.HERE))
    if os.stat(folder).st_dev != os.stat(database_copies.existing_folder(config.database_path)).st_dev:
        staged = 0
    return room.free - staged - room.size >= room.floor


# --- staging it, and the swap at startup -------------------------------------------


def stage(config: Config, library: Path, pictures: Path | None, *, name: str, thumbnails: str | None) -> None:
    """Everything before the restart: the copy's files beside the
    database, a copy of the database as it is now, and the note the next
    start reads. RestoreRefused when a step cannot be done, with nothing
    left half-done.

    For a copy with its pictures, the copy made first holds the pictures
    too when they fit: the restore deletes them, and going back without
    them would make every thumbnail again. The caller holds every job
    back meanwhile, as for any copy with pictures
    (database_copies.PICTURES_COPY_HOLD)."""
    refused = check_copy(library, pictures, thorough=False) or _room_beside_the_database(
        config, [library] + ([pictures] if pictures is not None else [])
    )
    if refused is not None:
        raise RestoreRefused(refused)
    staged = config.database_path / STAGED
    _remove(staged)
    staged.mkdir(parents=True)
    try:
        _copied(library, staged / database_copies.LIBRARY_FILE)
        if pictures is not None:
            _copied(pictures, staged / database_copies.PICTURES_FILE)
        # Every page read once the files are here, on the database's own
        # disk, not where the copy was kept, which may be a share.
        refused = check_copy(
            staged / database_copies.LIBRARY_FILE,
            staged / database_copies.PICTURES_FILE if pictures is not None else None,
        )
        if refused is not None:
            raise RestoreRefused(refused)
        # The database put back stays this one, whichever it is a copy
        # of: a copy of another server's database starts a count of its
        # own, and never prunes that server's.
        ours = appdata.live_database_id(config.database_path)
        if ours is not None:
            _keep_database_id(staged / database_copies.LIBRARY_FILE, ours)
        _keep_moonraker_keys(config, staged / database_copies.LIBRARY_FILE)
        if not _holds_nothing(config):
            keep_pictures = pictures is not None and _room_for_pictures(config, 0)
            try:
                database_copies.make_copy(config, with_pictures=keep_pictures, made_by="before-restore")
            except database_copies.CopyRefused as refused:
                raise RestoreRefused(
                    f"No backup of the database as it is now could be made first: {refused}"
                ) from None
        note = {
            "name": name,
            "with_pictures": pictures is not None,
            "thumbnails": thumbnails if pictures is None else None,
            "taken": _taken(staged / database_copies.LIBRARY_FILE),
            "staged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        (config.database_path / PENDING).write_text(json.dumps(note), encoding="utf-8")
    except BaseException:
        _remove(staged)
        raise


def _holds_nothing(config: Config) -> bool:
    """Whether the database has no account and no pack: a new installation's,
    restored from the first page (webui/routes_first_restore.py). No copy of
    it is made first, since there is nothing to go back to."""
    conn = library_db.connect(config.database_path)
    try:
        return all(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None for table in ("users", "packs"))
    finally:
        conn.close()


def _keep_database_id(library: Path, database_id: str) -> None:
    """The live database's id written into the library staged. With an
    ordinary connection, on the database's own disk: a plain copy, a `cp`
    of the live file, is still in WAL mode, which a connection without
    locks cannot open. Closed, it leaves no `-wal` or `-shm` beside the
    staged file."""
    conn = sqlite3.connect(library)
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (library_db.DATABASE_ID, database_id)
            )
    finally:
        conn.close()


def _keep_moonraker_keys(config: Config, library: Path) -> None:
    """The live database's Moonraker keys written into the library
    staged, which holds none."""
    live = library_db.connect(config.database_path)
    try:
        printers = library_db.list_printers(live)
    finally:
        live.close()
    conn = sqlite3.connect(library)
    try:
        if any(row[1] == "moonraker_key" for row in conn.execute("PRAGMA table_info(printers)")):
            with conn:
                library_db.keep_moonraker_keys(conn, printers)
    finally:
        conn.close()


def cancel(config: Config) -> None:
    """A restore staged and not to happen after all: a restart that
    failed to exec, which leaves this server running on the old files."""
    (config.database_path / PENDING).unlink(missing_ok=True)
    _remove(config.database_path / STAGED)


@dataclass(frozen=True)
class Outcome:
    ok: bool
    name: str
    why: str = ""


def apply_pending(config: Config) -> Outcome | None:
    """The swap, before anything opens the database. None when no
    restore is pending.

    Everyone is signed out of the restored database: a kept copy holds
    no session, but an old one, or an Export, holds those of its day,
    and a session ended since then, by signing out or a password change,
    would be open again to the browser that still has its cookie."""
    folder = config.database_path
    pending = folder / PENDING
    if not pending.is_file():
        return None
    try:
        note = json.loads(pending.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("the restore note %s cannot be read; nothing was restored", pending)
        pending.unlink(missing_ok=True)
        return None
    staged = folder / STAGED
    files = [database_copies.LIBRARY_FILE] + ([database_copies.PICTURES_FILE] if note.get("with_pictures") else [])
    if "aside" not in note:
        # The first start since the restore was staged: nothing has moved.
        if not all((staged / name).is_file() for name in files):
            pending.unlink(missing_ok=True)
            _remove(staged)
            return _failed(config, note, "its files were not where the restore left them")
        note["aside"] = _aside_name(folder)
        _write_note(pending, note)
    else:
        logger.warning("a start stopped during the restore of %s; this one finishes it", note.get("name"))
    aside = folder / note["aside"]
    aside.mkdir(exist_ok=True)
    if "undo" in note:
        return _put_back(config, note, files)
    if not _swapped(folder, staged, aside, files):
        return _put_back(config, note, files, "its files were not where the restore left them")
    try:
        conn = library_db.connect(folder)
        try:
            library_db.initialize_schema(conn)
            if note.get("with_pictures"):
                library_db.mark_pictures_restored(conn)
            library_db.delete_all_sessions(conn)
            after_restore.begin(conn, note.get("thumbnails"), name=note["name"], taken=note.get("taken"))
            library_db.set_meta(
                conn, "restored_from", f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}|{note['name']}"
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - whatever it is, the old files come back
        logger.exception("the restored backup %s did not open; the database is put back as it was", note.get("name"))
        return _put_back(config, note, files, f"it did not open: {exc}")
    _forget_what_named_the_old_database(config)
    pending.unlink(missing_ok=True)
    _delete_folder(aside, config, what="the database it replaced", why=f"{note['name']} is in place")
    _remove_if_empty(staged)
    logger.warning("restored the database from %s", note["name"])
    return Outcome(ok=True, name=note["name"])


def _aside_name(folder: Path) -> str:
    """The name of a folder of its own for the files a swap replaces,
    named for the moment and made once the note names it: a folder an
    earlier restore left under the same name is never shared, nor one a
    start stopped before its note named it."""
    stamp = f"{REPLACED}{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    for n in itertools.count(1):
        name = stamp if n == 1 else f"{stamp}-{n}"
        if not (folder / name).exists():
            return name
    raise AssertionError("unreachable")


def _write_note(pending: Path, note: dict) -> None:
    """The note rewritten whole or not at all, on disk before the swap
    goes on: a power cut leaves the old note or the new one."""
    part = pending.with_name(_PENDING_PART)
    with open(part, "w", encoding="utf-8") as out:
        out.write(json.dumps(note))
        out.flush()
        os.fsync(out.fileno())
    os.replace(part, pending)


def _swapped(folder: Path, staged: Path, aside: Path, files: list[str]) -> bool:
    """The swap, or what a stopped start left of it: each staged file
    still there goes in, after the files it replaces go aside; one gone
    is in already. False when one is neither, which cannot be finished.

    A file aside already was moved by the start that stopped, so one of
    its name in the database's folder was made since, by something that
    opened the folder in between: it goes, since moving it aside would
    take the old one's place."""
    for name in files:
        if not (staged / name).is_file():
            if (folder / name).is_file():
                continue
            logger.error("the restore's %s is neither staged nor in place", name)
            return False
        for suffix in _SIDECARS:
            current = folder / (name + suffix)
            if not current.exists():
                continue
            if (aside / current.name).exists():
                logger.warning("%s was made after the restore began and is removed; the old one is aside", current)
                current.unlink()
            else:
                os.replace(current, aside / current.name)
        os.replace(staged / name, folder / name)
    return True


def _put_back(config: Config, note: dict, files: list[str], why: str | None = None) -> Outcome:
    """The old files back in place, and the restore said to have failed.
    What comes back, and which of the database folder's files are the
    copy's and go, is written into the note before the first file moves
    (`undo`), and the next start finishes a put-back a stop cut short,
    passing no `why`: once some have moved, the folder no longer tells an
    old file from the copy's of the same name, and an old one removed as
    the copy's would be lost.

    The copy's files are those of a name it was put in for (its staged
    file gone, one in place) that have no old one aside: each old one
    takes the copy's place as it comes back."""
    folder = config.database_path
    staged = folder / STAGED
    aside = folder / note["aside"]
    if why is not None:
        note["undo"] = {
            "why": why,
            "back": sorted(path.name for path in aside.iterdir()),
            "copys": [
                name + suffix
                for name in files
                if not (staged / name).is_file() and (folder / name).is_file()
                for suffix in _SIDECARS
                if (folder / (name + suffix)).exists() and not (aside / (name + suffix)).exists()
            ],
        }
        _write_note(folder / PENDING, note)
    undo = note["undo"]
    for name in undo["copys"]:
        (folder / name).unlink(missing_ok=True)
    for name in undo["back"]:
        if (aside / name).exists():
            os.replace(aside / name, folder / name)
    outcome = _failed(config, note, undo["why"])
    (folder / PENDING).unlink(missing_ok=True)
    _remove_if_empty(aside)
    _remove(staged)
    return outcome


def _failed(config: Config, note: dict, why: str) -> Outcome:
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library_db.set_meta(
            conn,
            "restore_failed",
            f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}|{note.get('name', '?')}|{why}",
        )
    finally:
        conn.close()
    return Outcome(ok=False, name=note.get("name", "?"), why=why)


def _forget_what_named_the_old_database(config: Config) -> None:
    for module, _said in CHOICE_FILES:
        (config.config_path / module.FILENAME).unlink(missing_ok=True)
    pointer_path(config.config_path).unlink(missing_ok=True)


def _copied(source: Path, target: Path) -> None:
    """A copy, never a link: SQLite writes the database in place, so a
    link would make the kept copy the live database the moment it opens -
    found on a scratch server, where the restored copy grew to 571 MB
    and lost its stamp while still listed as a copy."""
    copying.copy_file(source, target)


def _room_beside_the_database(config: Config, files: list[Path]) -> str | None:
    """Whether the copy fits beside the database until the swap, which
    removes the old files: its size, with the 2 GB floor left free."""
    size = sum(path.stat().st_size for path in files)
    free = database_copies.free_in(config.database_path)
    if free - size >= appdata.DATA_FLOOR_MIN_BYTES:
        return None
    return (
        f"Not enough room beside the database to put the backup in place: it needs about "
        f"{appdata.size_said(size)}, and {appdata.size_said(free)} is free there."
    )


def remove_leftovers(config: Config) -> None:
    """The folders a restore leaves beside the database, when a start
    stopped before removing them: the old files a swap moved aside, up to
    both files whole, and a copy staged with no note to put it in. Called
    once the database in place has opened (appdata.tidy_appdata), and
    never while a restore is pending, whose folders the next start needs.
    Each goes through the deletions log."""
    folder = config.database_path
    if (folder / PENDING).exists():
        return
    (folder / _PENDING_PART).unlink(missing_ok=True)
    for aside in sorted(folder.glob(f"{REPLACED}*")):
        _delete_folder(
            aside,
            config,
            what="the database a restore replaced",
            why="a start stopped before deleting it, and the database in place opens",
            who="the server's start",
        )
    _delete_folder(
        folder / STAGED,
        config,
        what="a backup staged to be restored",
        why="no restore is pending",
        who="the server's start",
    )


def _delete_folder(path: Path, config: Config, *, what: str, why: str, who: str = "the restore") -> None:
    """One of the restore's folders beside the database deleted through
    the deletions log, as every deletion is (deletions.deleting), naming
    the files it holds and their size."""
    from omnichest3d import deletions

    if not path.is_dir() or path.is_symlink():
        return
    try:
        held = sorted(p for p in path.rglob("*") if p.is_file())
        size = appdata.size_said(sum(p.stat().st_size for p in held))
        names = ", ".join(p.relative_to(path).as_posix() for p in held) or "nothing"
    except OSError:
        names, size = "its files unread", "its size unread"
    said = f"{what}, {path} ({names}; {size})"
    with deletions.deleting(who, path.parent, str(path.parent), said, why, config_path=config.config_path) as going:
        going.tree(path.name)


def _remove_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)
