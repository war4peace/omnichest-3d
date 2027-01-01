"""The database's copies: made, listed, sized and found again.

A copy holds the library alone, `omnichest3d-<date>-<time>.db`, or the
library and its pictures, a folder of that name holding `omnichest3d.db`
and `thumbnails.db` - the shape the prune rule already counts as one
copy (appdata.database_copies). The library is copied by
`library_db.backup_to`, `VACUUM INTO` through the live connection, so the
server keeps running; the pictures by `VACUUM images INTO`, given the
library copy's `store_id`, so the pair is recognised as one when it is
restored (library_db/schema.py, _reconcile_image_store).

**A copy is written under a name ending `.partial`, and renamed when it
is whole.** A server stopped half-way leaves a file that opens fine and
holds half the pictures; under its final name the prune rule would
count it the newest copy and remove a whole one for it. The next copy
removes what such a stop left (only this tool's own names).

**Where it goes is Config.backup_path**, and how many are kept is Admin
-> Database's *Daily copies kept*, pruned after each copy as `db
backup` prunes (appdata.prune_copies). How each was made is written into
its own `meta` (`copy_made_by`), so the page can say *Daily*, *By hand*,
*Before a restore* or *Imported*; one made otherwise is *Other*.

**And what it holds is written there too, as a digest of its content**
(`content_digest`, and `pictures_digest` for a pair), so the daily copy
can tell that the database holds just what the newest copy holds and make
none: "There's no point in having multiple identical backups of the same
thing." The digest is of what the database holds, not of its bytes, which
a copy lays out anew; and not of what says nothing about the library - who
is signed in, when a helper was last seen, a copy's own stamps.

**A second place, off the server's disk: the external folder**
(Config.external_backup_folder, `OMNICHEST_EXTERNAL_BACKUP_PATH`). Copies
there are made, listed and pruned as these are, by the rule of a folder
the admin named - only this tool's own are listed or removed - keeping
*External daily copies kept*. The tool never makes the folder, and checks
it before every copy there (external_state): there, on another mount than
the database, clear of every folder of the tool's own, and written to and
read back. **Every write to a copy takes no file locks**
(library_db.unlocked_uri): an SMB share does not take SQLite's, and a copy
needs none.

No WebUI here: the page and the daily backup are webui/'s, and call this.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from omnichest3d import appdata, library_db
from omnichest3d.config import Config

logger = logging.getLogger(__name__)

#: How a copy was made, as its `meta` says and the page shows it.
MADE_BY = {
    "daily": "Daily",
    "by-hand": "By hand",
    "before-restore": "Before a restore",
    "imported": "Imported",
}
#: A copy this tool did not write, or wrote before this was recorded.
OTHER = "Other"

#: Who the deletions log names for what a copy being made removes: the
#: half of it a stop left, or an earlier copy's.
_MAKING = {
    "daily": "the daily backup",
    "by-hand": "Back up now",
    "before-restore": "the backup before a restore",
    "imported": "the import",
}

#: The job a copy is, in the `database` slot and the activity bar.
DATABASE_COPY_ACTION = "database_copy"

#: Why no other job starts while a copy with pictures is being made: the
#: two files are copied one after the other, and a job between them could
#: file a model with an id the pictures' copy already gave another.
PICTURES_COPY_HOLD = (
    "A backup of the database with its pictures is being made: this can start once it is done."
)

LIBRARY_FILE = "omnichest3d.db"
PICTURES_FILE = "thumbnails.db"
_PARTIAL = ".partial"
_MADE_BY_KEY = "copy_made_by"

#: A copy's digests of its content, in its library file's `meta`.
CONTENT_DIGEST = "content_digest"
PICTURES_DIGEST = "pictures_digest"

#: Where a copy is: the backup folder, or the external folder.
HERE = "here"
EXTERNAL = "external"
PLACES = (HERE, EXTERNAL)
_WHERE_SAID = {HERE: "Internal", EXTERNAL: "External"}
FOLDER_SAID = {HERE: "the backup folder", EXTERNAL: "the external folder"}


def folder_of(config: Config, place: str) -> Path | None:
    """The folder a place's copies are in; None for an external folder
    not set."""
    return config.backup_path if place == HERE else config.external_backup_folder


def _ours_only(config: Config, place: str) -> bool:
    """Whether only this tool's own copies are listed and removed there:
    always in the external folder, which is the admin's."""
    return place == EXTERNAL or not config.backup_folder_is_ours


@dataclass(frozen=True)
class KeptCopy:
    """One copy in the backup folder, as the page lists it."""

    #: Its name in the backup folder, which is how a page names it.
    name: str
    path: Path
    #: When it was taken, in seconds since the epoch.
    taken: float
    size_bytes: int
    library_file: Path
    pictures_file: Path | None
    #: A key of MADE_BY, or None for one made otherwise.
    made_by: str | None
    #: HERE or EXTERNAL.
    place: str = HERE
    #: Whether it is a copy of this database, the only copies counted
    #: against the number kept and compared with by the daily copy; one
    #: of another database is listed for Restore... as such.
    of_this_database: bool = True

    @property
    def with_pictures(self) -> bool:
        return self.pictures_file is not None

    @property
    def where_said(self) -> str:
        return _WHERE_SAID[self.place]

    @property
    def made_by_said(self) -> str:
        return MADE_BY.get(self.made_by or "", OTHER)

    @property
    def made_how(self) -> str:
        """How it was made, as the end of a sentence."""
        how = {
            "daily": "made daily",
            "by-hand": "made by hand",
            "before-restore": "made before a restore",
            "imported": "imported",
        }.get(self.made_by or "", "made some other way")
        return how if self.of_this_database else f"{how}, from another database"

    @property
    def holds_said(self) -> str:
        return "Library and pictures" if self.with_pictures else "Library only"

    @property
    def download_name(self) -> str:
        """What a browser saves it as: the file, or a zip of the folder."""
        return self.name if self.path.is_file() else f"{self.name}.zip"


def kept_copies(config: Config, place: str = HERE) -> list[KeptCopy]:
    """Every copy in a place's folder, newest first, by the rule its
    folder takes (appdata.database_copies); none for an external folder
    not set."""
    folder = folder_of(config, place)
    if folder is None:
        return []
    copies, _others = appdata.database_copies(folder, ours_only=_ours_only(config, place))
    ours = appdata.live_database_id(config.database_path) if copies else None
    kept = []
    for copy in copies:
        library, pictures = _files_of(copy.path)
        if library is None:
            continue
        kept.append(
            KeptCopy(
                name=copy.path.name,
                path=copy.path,
                taken=copy.taken,
                size_bytes=copy.size_bytes,
                library_file=library,
                pictures_file=pictures,
                made_by=_read_meta(library, _MADE_BY_KEY),
                place=place,
                of_this_database=appdata.of_database(copy, ours),
            )
        )
    return kept


def copy_named(config: Config, name: str, place: str = HERE) -> KeptCopy | None:
    """The kept copy of this name in that place, or None. Only ever one
    the listing found, so a name from a request cannot reach outside the
    folder."""
    return next((copy for copy in kept_copies(config, place) if copy.name == name), None)


def packs_in(copy: KeptCopy) -> int | None:
    """How many packs a copy holds, read without writing a byte; None for
    one that cannot be read."""
    try:
        conn = sqlite3.connect(f"{copy.library_file.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            return conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def delete(config: Config, copy: KeptCopy, who: str) -> str | None:
    """A kept copy deleted from Admin -> Database, as `who` pressed
    *Delete this copy*, through the deletions log (appdata.delete_copy):
    None once it is gone, or a sentence saying why it is not.

    Only the daily copies count against the number kept, so a copy made
    by hand, before a restore or imported stays until an admin deletes
    it here."""
    folder = folder_of(config, copy.place)
    found = []
    if folder is not None:
        found, _others = appdata.database_copies(folder, ours_only=_ours_only(config, copy.place))
    listed = next((each for each in found if each.path == copy.path), None)
    if listed is None:
        return "The backup is no longer there."
    problem = appdata.delete_copy(listed, who=who, kind=copy.made_by_said.lower(), why="Delete this backup")
    return None if problem is None else f"The backup could not be deleted: {problem}."


def _files_of(path: Path) -> tuple[Path | None, Path | None]:
    if path.is_file():
        return path, None
    library = path / LIBRARY_FILE
    pictures = path / PICTURES_FILE
    if library.is_file():
        return library, pictures if pictures.is_file() else None
    # A folder of database files under other names: its first is the copy.
    databases = sorted(p for p in path.iterdir() if p.is_file() and not p.name.endswith(("-wal", "-shm")))
    return (databases[0] if databases else None), None


def _read_meta(path: Path, key: str) -> str | None:
    """A value from a copy's `meta`, read without writing a byte."""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
        return row[0] if row else None
    except sqlite3.Error:
        return None


# --- how big, and whether it fits --------------------------------------------


def expected_size(config: Config, *, with_pictures: bool) -> int:
    """About how big a copy made now would be. The library part from the
    newest copy's library file - smaller than the live file, since a copy
    leaves out the search index - or else the live file's used pages;
    the pictures from their live file's used pages."""
    copies = kept_copies(config)
    if copies:
        library = copies[0].library_file.stat().st_size
    else:
        library = _used_bytes(config, "main")
    return library + (_used_bytes(config, library_db.IMAGES_SCHEMA) if with_pictures else 0)


def _used_bytes(config: Config, schema: str) -> int:
    if not library_db.db_path(config.database_path).exists():
        return 0
    conn = library_db.connect(config.database_path)
    try:
        page_size = conn.execute(f"PRAGMA {schema}.page_size").fetchone()[0]
        pages = conn.execute(f"PRAGMA {schema}.page_count").fetchone()[0]
        free = conn.execute(f"PRAGMA {schema}.freelist_count").fetchone()[0]
        return (pages - free) * page_size
    finally:
        conn.close()


@dataclass(frozen=True)
class Room:
    size: int
    free: int
    #: What must stay free there after the copy.
    floor: int
    #: Where, as a sentence names it.
    folder_said: str = FOLDER_SAID[HERE]

    @property
    def fits(self) -> bool:
        return self.free - self.size >= self.floor

    def said(self) -> str:
        return f"About {appdata.size_said(self.size)}"

    def refusal(self) -> str | None:
        if self.fits:
            return None
        return (
            f"Not enough room: this backup needs about {appdata.size_said(self.size)}, and {self.folder_said} has "
            f"{appdata.size_said(self.free)} free, {appdata.size_said(self.floor)} of which must stay free."
        )


def room_for_a_copy(config: Config, *, with_pictures: bool, place: str = HERE) -> Room:
    """Whether a copy fits in a place's folder. What must stay free
    there is the job floor (appdata.data_disk) when the folder is on the
    database's own disk - a copy must never be what stops every job -
    and appdata.DATA_FLOOR_MIN_BYTES anywhere else. The external folder
    is measured where it is, never above it: it is never made."""
    target = folder_of(config, place)
    if target is None:
        raise CopyRefused("No external folder is set: OMNICHEST_EXTERNAL_BACKUP_PATH is empty.")
    folder = existing_folder(target) if place == HERE else target
    free = free_in(folder)
    database = existing_folder(config.database_path)
    same_disk = os.stat(folder).st_dev == os.stat(database).st_dev
    floor = appdata.data_disk(config.database_path).floor if same_disk else appdata.DATA_FLOOR_MIN_BYTES
    return Room(
        size=expected_size(config, with_pictures=with_pictures),
        free=free,
        floor=floor,
        folder_said=FOLDER_SAID[place],
    )


def existing_folder(path: Path) -> Path:
    """The folder itself, or the nearest one above it that exists: a
    backup folder not made yet is measured where it will be made."""
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def free_in(path: Path) -> int:
    """The free space where `path` is, or will be made."""
    return shutil.disk_usage(existing_folder(path)).free


# --- making one ----------------------------------------------------------------


class CopyRefused(Exception):
    """Why no copy was made: a sentence for the page."""


def copy_name(when: datetime | None = None) -> str:
    return f"{appdata.COPY_PREFIX}{(when or datetime.now()).strftime('%Y%m%d-%H%M%S')}"


def make_copy(
    config: Config,
    *,
    with_pictures: bool,
    made_by: str,
    cancel: threading.Event | None = None,
    place: str = HERE,
) -> KeptCopy:
    """A copy of the database in a place's folder, the older ones pruned
    to the number kept there. Refused (CopyRefused) when it does not fit,
    or the external folder is not working; `cancel` is looked at between
    the library and the pictures."""
    if made_by not in MADE_BY:
        raise ValueError(f"unknown way of making a backup: {made_by!r}")
    if place == EXTERNAL:
        state = external_state(config)
        if state is None:
            raise CopyRefused("No external folder is set: OMNICHEST_EXTERNAL_BACKUP_PATH is empty.")
        if not state.ok:
            raise CopyRefused(f"The external folder is not working: {state.why}")
    room = room_for_a_copy(config, with_pictures=with_pictures, place=place)
    refused = room.refusal()
    if refused is not None:
        raise CopyRefused(refused)
    folder = folder_of(config, place)
    if place == HERE:
        folder.mkdir(parents=True, exist_ok=True)
    _remove_partials(folder, config.config_path, _MAKING[made_by])
    name = _free_name(folder, copy_name(), with_pictures)
    final = folder / (name if with_pictures else f"{name}.db")
    partial = final.with_name(final.name + _PARTIAL)
    try:
        library_file = (partial / LIBRARY_FILE) if with_pictures else partial
        conn = library_db.connect(config.database_path)
        try:
            library_db.backup_to(conn, library_file)
            _write_meta(library_file, _MADE_BY_KEY, made_by)
            if with_pictures:
                if cancel is not None and cancel.is_set():
                    raise CopyRefused("Stopped before the pictures were copied: no backup was kept.")
                pictures_file = partial / PICTURES_FILE
                conn.execute(f"VACUUM {library_db.IMAGES_SCHEMA} INTO ?", (library_db.unlocked_uri(pictures_file),))
                # The pair is one when restored: the library copy's own id.
                _write_meta(pictures_file, "store_id", _read_meta(library_file, "store_id") or "")
        finally:
            conn.close()
        # Read from the copy itself, so it is exact for what it holds.
        _write_meta(library_file, CONTENT_DIGEST, file_digest(library_file))
        if with_pictures:
            _write_meta(library_file, PICTURES_DIGEST, file_digest(pictures_file))
            library_db.sync_file(pictures_file)
        # On the disk or the share before it is named whole.
        library_db.sync_file(library_file)
        os.replace(partial, final)
    except BaseException as exc:
        _remove_unfinished(partial, config.config_path, _MAKING[made_by], str(exc) or type(exc).__name__)
        raise
    logger.info(
        "made a database backup %s (%s, %s), %s",
        final,
        MADE_BY[made_by].lower(),
        "with pictures" if with_pictures else "the library only",
        appdata.size_said(_total(final)),
    )
    if place == HERE:
        appdata.prune_copies(config, written=final)
    else:
        appdata.prune_database_copies(
            folder,
            external_copies_kept(config),
            written=final,
            ours_only=True,
            who="External daily backups kept",
            database_id=appdata.live_database_id(config.database_path),
        )
        warn_if_external_room_is_short(config)
    made = copy_named(config, final.name, place)
    if made is None:  # pruned at once, or unreadable: never expected
        raise CopyRefused(f"The backup {final.name} was made but cannot be found in {FOLDER_SAID[place]}.")
    return made


@dataclass(frozen=True)
class KeptRoom:
    """Whether the external folder has room for every copy it keeps (a
    warning says when the free space drops under what the kept copies
    take)."""

    kept: int
    #: About how big each is: a copy as the daily one makes it now.
    each: int
    with_pictures: bool
    free: int

    @property
    def needed(self) -> int:
        return self.kept * self.each

    @property
    def short(self) -> bool:
        return self.free < self.needed

    def said(self) -> str:
        holds = "with the pictures" if self.with_pictures else "of the library alone"
        need, free = appdata.size_said(self.needed), appdata.size_said(self.free)
        return f"{self.kept} backups {holds} take about {need}, and the external folder has {free} free."


def external_kept_room(config: Config, state: ExternalState | None = None) -> KeptRoom | None:
    """The room the copies kept in the external folder would take, as
    the daily external copy makes them; None where the folder is not set
    or not working."""
    from omnichest3d import settings

    state = state or external_state(config)
    if state is None or not state.ok:
        return None
    conn = library_db.connect(config.database_path)
    try:
        kept = settings.saved_or_default(conn, settings.EXTERNAL_COPIES_KEPT)
        with_pictures = settings.saved_or_default(conn, settings.EXTERNAL_DAILY_PICTURES)
    finally:
        conn.close()
    return KeptRoom(
        kept=kept, each=expected_size(config, with_pictures=with_pictures), with_pictures=with_pictures,
        free=state.free,
    )


def warn_if_external_room_is_short(config: Config) -> KeptRoom | None:
    """A warning in the log when the external folder has less room than
    its copies kept would take, said each time a copy goes there or the
    daily one finds nothing changed: about once a day."""
    room = external_kept_room(config)
    if room is not None and room.short:
        logger.warning(
            "the external folder %s has %s free, less than the %d backups it keeps would take: about %s, %s each "
            "(%s)",
            config.external_backup_folder,
            appdata.size_said(room.free),
            room.kept,
            appdata.size_said(room.needed),
            appdata.size_said(room.each),
            "with the pictures" if room.with_pictures else "the library alone",
        )
    return room


def external_copies_kept(config: Config) -> int:
    """How many copies the external folder keeps, as Admin -> Database
    says."""
    from omnichest3d import settings

    conn = library_db.connect(config.database_path)
    try:
        return settings.saved_or_default(conn, settings.EXTERNAL_COPIES_KEPT)
    except sqlite3.Error:
        return settings.EXTERNAL_COPIES_KEPT.default
    finally:
        conn.close()


def _free_name(folder: Path, name: str, with_pictures: bool) -> str:
    candidate, n = name, 2
    while (folder / (candidate if with_pictures else f"{candidate}.db")).exists():
        candidate, n = f"{name}-{n}", n + 1
    return candidate


def _write_meta(path: Path, key: str, value: str) -> None:
    """A note in a copy being written, or an upload, never the live
    database: without file locks (library_db.unlocked_uri)."""
    conn = library_db.open_unlocked(path)
    try:
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
    finally:
        conn.close()


def _remove_partials(folder: Path, config_path: Path, who: str) -> None:
    """What a copy stopped half-way left, or an upload never restored
    (database_uploads): only this tool's own names, and none written to
    in the last few minutes - an upload may be arriving."""
    import time

    for entry in folder.iterdir():
        if entry.name.startswith(appdata.COPY_PREFIX) and entry.name.endswith(_PARTIAL):
            age = time.time() - _newest_mtime(entry)
            if age < _STILL_WRITTEN_SECONDS:
                continue
            _remove_unfinished(entry, config_path, who, f"never finished, last written {round(age / 60)} minutes ago")


#: A partial written to more recently than this is left alone.
_STILL_WRITTEN_SECONDS = 300


def _newest_mtime(path: Path) -> float:
    try:
        if path.is_dir():
            return max([path.stat().st_mtime, *(p.stat().st_mtime for p in path.iterdir())])
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _remove_unfinished(path: Path, config_path: Path, who: str, why: str) -> None:
    """A copy or an upload that was never finished, deleted through the
    deletions log as every deletion is (deletions.deleting): a line
    before naming it and its size, each file in a folder named, and a
    line after. A failure is said there and never raised: what is left
    is removed by the next copy."""
    from omnichest3d import deletions

    if not os.path.lexists(path):
        return
    upload = path.name.startswith(f"{appdata.COPY_PREFIX}upload-")
    try:
        size = appdata.size_said(_total(path))
    except OSError:
        size = "its size unread"
    what = f"the unfinished {'upload' if upload else 'database backup'} {path} ({size})"
    with deletions.deleting(who, path.parent, str(path.parent), what, why, config_path=config_path) as going:
        if path.is_dir() and not path.is_symlink():
            going.tree(path.name)
        else:
            going.file(path.name)


def _total(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.iterdir() if p.is_file())


# --- whether anything changed since a copy ---------------

#: What a database's `meta` says about its copies, not about the library:
#: a copy's own stamps and digests, what the daily copy recorded,
#: the warnings an admin dismissed, and when a change in each watched
#: library was last read, which is in the packs' own rows.
_NOT_CONTENT_KEYS = frozenset(
    {"store_id", "backup_taken_at", _MADE_BY_KEY, CONTENT_DIGEST, PICTURES_DIGEST, library_db.DATABASE_ID,
     library_db.WARNINGS_DISMISSED}
)
_NOT_CONTENT_KEY_PREFIXES = ("daily_backup_", "external_backup_", library_db.CHANGE_READ_PREFIX)
#: Who is signed in: a copy holds no session and a restore signs
#: everyone out, so the live database's sessions are no change.
_NOT_CONTENT_TABLES = frozenset({"sessions"})
#: When a computer's helper was last seen, shown on the Computers page alone;
#: pairing one, or naming it, is a change. And a printer's key, which a
#: copy leaves out.
_NOT_CONTENT_COLUMNS = {
    "client_computers": frozenset({"last_seen_at", "last_seen_ip"}),
    "printers": frozenset({"moonraker_key"}),
    # When each library's look and checks last took their turn, which
    # they do every night whether anything changed or not.
    "library_schedules": frozenset({"look_from", "checks_from", "checked_state", "checked_at"}),
}
#: A look through a library, recorded as a refresh nobody started
#: (library_db.record_look): what it found is in the packs' own rows, and
#: one that found nothing is no change.
_NOT_CONTENT_ROWS = {"library_imports": "status = 'finished' AND started_by IS NULL"}
#: The search index, which a copy leaves out (library_db.backup_to).
_SEARCH_INDEX = "models_fts"
_MOD = 1 << 256


def content_digest(conn: sqlite3.Connection, schema: str = "main") -> str:
    """A digest of what one database file holds: its schema, and each
    table's rows as an order-free sum of their SHA-256s, since a copy may
    lay rows out, and number those without an INTEGER PRIMARY KEY, anew.
    Run inside one read transaction for a live database, so it is of one
    moment. Two files whose digests match hold the same library, or the
    same pictures, whatever their bytes."""
    total = hashlib.sha256()
    objects = conn.execute(
        f"SELECT type, name, tbl_name, sql FROM {schema}.sqlite_master ORDER BY type, name"
    ).fetchall()
    for kind, name, table, sql in objects:
        if not name.startswith("sqlite_"):  # SQLite's own: autoindexes, statistics
            total.update(_encoded((kind, name, table, sql)))
    for kind, name, _table, sql in objects:
        if (
            kind != "table"
            or name.startswith(("sqlite_", _SEARCH_INDEX))
            or name in _NOT_CONTENT_TABLES
            or (sql or "").upper().startswith("CREATE VIRTUAL")
        ):
            continue
        left_out = _NOT_CONTENT_COLUMNS.get(name, frozenset())
        columns = [row[1] for row in conn.execute(f'PRAGMA {schema}.table_info("{name}")') if row[1] not in left_out]
        selected = ", ".join(f'"{column}"' for column in columns)
        is_meta = name == "meta" and columns[:1] == ["key"]
        summed = count = 0
        kept = f" WHERE NOT ({_NOT_CONTENT_ROWS[name]})" if name in _NOT_CONTENT_ROWS else ""
        for row in conn.execute(f'SELECT {selected} FROM {schema}."{name}"{kept}'):
            if is_meta and (row[0] in _NOT_CONTENT_KEYS or str(row[0]).startswith(_NOT_CONTENT_KEY_PREFIXES)):
                continue
            summed = (summed + int.from_bytes(hashlib.sha256(_encoded(row)).digest(), "big")) % _MOD
            count += 1
        total.update(f"{name}|{count}|{summed:064x}".encode())
    return total.hexdigest()


def _encoded(row: tuple) -> bytes:
    """A row as bytes that tell its values and their types apart."""
    parts = []
    for value in row:
        if value is None:
            parts.append(b"\x00")
        elif type(value) is bytes:
            parts.append(b"\x01%d:" % len(value) + value)
        elif type(value) is str:
            data = value.encode("utf-8", "surrogatepass")
            parts.append(b"\x02%d:" % len(data) + data)
        else:
            parts.append(b"\x03" + repr(value).encode() + b";")
    return b"".join(parts)


def file_digest(path: Path) -> str:
    """content_digest of a copy's file, read without writing a byte."""
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        return content_digest(conn)
    finally:
        conn.close()


def live_digests(config: Config, *, with_pictures: bool) -> tuple[str, str | None]:
    """content_digest of the database as it is now: the library, and the
    pictures when asked, both from one moment."""
    conn = library_db.connect(config.database_path)
    try:
        conn.execute("BEGIN")
        try:
            library = content_digest(conn, "main")
            pictures = content_digest(conn, library_db.IMAGES_SCHEMA) if with_pictures else None
        finally:
            conn.rollback()
        return library, pictures
    finally:
        conn.close()


def unchanged_copy(config: Config, *, with_pictures: bool, place: str = HERE) -> KeptCopy | None:
    """The newest copy of this database in that place holding the same
    parts, when the database holds just what it holds - then a daily copy
    would be another of the same - or None. A copy with no digest, made
    before they were written or made elsewhere, never matches, and a copy
    of another database is not looked at: another server writing to the
    same folder last must not stand for this one's copy."""
    same = [
        copy for copy in kept_copies(config, place) if copy.with_pictures == with_pictures and copy.of_this_database
    ]
    if not same:
        return None
    newest = same[0]
    library = _read_meta(newest.library_file, CONTENT_DIGEST)
    pictures = _read_meta(newest.library_file, PICTURES_DIGEST) if with_pictures else None
    if library is None or (with_pictures and pictures is None):
        return None
    now = live_digests(config, with_pictures=with_pictures)
    return newest if now == (library, pictures) else None


# --- the external folder, and whether it works ---


@dataclass(frozen=True)
class ExternalState:
    """The external folder as the page says it: where, and why it is not
    working, or how much room it has."""

    path: Path
    #: Why no copy can go there now, as a sentence; None when one can.
    why: str | None
    free: int | None = None

    @property
    def ok(self) -> bool:
        return self.why is None


def external_state(config: Config) -> ExternalState | None:
    """Whether the external folder works, tested now; None when none is
    set. It works when it is there - the tool never makes it - on another
    mount than the database, clear of every folder of the tool's own and
    of the libraries, and a file written there reads back."""
    folder = config.external_backup_folder
    if folder is None:
        return None
    why = _external_refusal(config, folder)
    free = None
    if why is None:
        try:
            free = free_in(folder)
        except OSError as exc:
            why = f"Its free space cannot be read: {exc.strerror or exc}."
    return ExternalState(path=folder, why=why, free=free)


def _external_refusal(config: Config, folder: Path) -> str | None:
    from omnichest3d import library_folders

    try:
        if not folder.exists():
            return "The folder does not exist, and the tool never makes it: is the share mounted?"
        if not folder.is_dir():
            return "It is a file, not a folder."
        same_mount = mount_of(folder) == mount_of(existing_folder(config.database_path))
    except OSError as exc:
        return f"It cannot be read: {exc.strerror or exc}."
    if same_mount:
        # An unmounted share leaves its mount point an empty folder on the
        # system disk, which is where the database is too.
        return (
            "It is on the same disk as the database, so a backup there would be lost with it: "
            "is the share mounted?"
        )
    theirs = [
        ("the database's folder", config.database_path),
        ("the backup folder", config.backup_path),
        ("the tool's own config folder", config.config_path),
        ("stl_dl, where downloads arrive", config.stl_dl_path),
        ("stl_tmp, the scratch space", config.stl_tmp_path),
        *((f"the library {path}", path) for path in config.library_paths),
    ]
    for said, other in theirs:
        overlap = library_folders._overlap(folder, Path(other))
        if overlap:
            return f"It {'is inside' if overlap == 'inside' else 'holds'} {said}."
    return _written_and_read_back(folder)


def _written_and_read_back(folder: Path) -> str | None:
    probe = folder / f".omnichest3d-probe-{os.getpid()}-{threading.get_ident()}"
    data = os.urandom(64)
    try:
        with open(probe, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if probe.read_bytes() != data:
            return "A file written there did not read back the same."
    except OSError as exc:
        return f"It cannot be written: {exc.strerror or exc}."
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
    return None


_MOUNTINFO = Path("/proc/self/mountinfo")


def mount_of(path: Path) -> str:
    """The mount point `path` lies under - the longest one listed in
    /proc/self/mountinfo that holds it - or, where that cannot be read,
    its device number. A bind mount of the same filesystem, as a
    container's mapped folders are, is a mount of its own here, where
    the device number would say they were one."""
    real = os.path.realpath(path)
    try:
        lines = _MOUNTINFO.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return f"device {os.stat(real).st_dev}"
    best = ""
    for line in lines:
        fields = line.split(" ")
        if len(fields) < 5:
            continue
        point = _unescaped(fields[4])
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and len(point) > len(best):
            best = point
    return best or "/"


def _unescaped(field: str) -> str:
    """A mountinfo path, whose space, tab, newline and backslash are
    written as octal escapes."""
    import re

    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), field)
