"""Opening the two database files, and copying the first of them.

`connect` is what every caller starts from: one connection, WAL, a busy
timeout, foreign keys on, and `thumbnails.db` ATTACHed as `images`.
`backup_to` is the other direction, and deliberately copies `main`
alone.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
from pathlib import Path



from omnichest3d.library_db.common import IMAGES_SCHEMA, _now_iso, logger


def db_path(database_path: Path) -> Path:
    """The library file in the database folder: `Config.database_path`,
    the config folder unless OMNICHEST_DATABASE_PATH names another."""
    return database_path / "omnichest3d.db"


def images_db_path(database_path: Path) -> Path:
    return database_path / "thumbnails.db"


def connect(database_path: Path) -> sqlite3.Connection:
    """check_same_thread=False is load-bearing here, not a convenience.
    FastAPI runs a sync generator dependency's __enter__/__exit__
    (webui/deps.py's get_db) on one anyio worker thread, and dispatches
    each dependent sync callable - require_user, and the route function
    itself - through a SEPARATE run_in_threadpool call, free to land on a
    different worker. That reassignment produced 28 real HTTP 500s (51
    sqlite3.ProgrammingError tracebacks in server.log) on
    /thumbnails/{model_id} and /packs/{id}/preview/{id}, and never once in
    the test suite, where TestClient serializes requests.

    The flag permits SEQUENTIAL cross-thread use, not concurrent use, and
    sequential is all that happens here: FastAPI resolves one request's
    dependencies one after another, and get_db opens a fresh connection
    per request, so no connection is ever touched by two threads at the
    same time. The background jobs (execution/runner.py, thumbnailing.py,
    reconcile.py) each open and use their own connection on a single
    daemon thread, and are unaffected either way.

    WAL and the busy timeout are the other half. The default is
    rollback-journal with sqlite3's 5-second timeout, and the failure that
    produces is NOT the one to expect: measured against a copy of
    the real database, readers were never blocked (969 queries, 0 errors)
    - the victim is a second WRITER. On this app that is an ordinary
    click: a login writes a session row, a favourite writes a mark, a
    printed-status toggle writes a model row. Any of them can be the write
    that takes `database is locked` while the pipeline holds the lock, and
    that surfaces as HTTP 500.

    Order matters. busy_timeout goes FIRST because switching a database
    to WAL itself needs a brief exclusive lock, so doing it the other way
    round can fail the switch when the server is already running.

    The result is checked because this PRAGMA does not raise when it
    cannot take - it returns the mode still in effect. The one way that
    happens is a filesystem without working shared-memory locking, i.e.
    appdata mapped onto a network share. That is not hypothetical here:
    stl_out and stl_dl are already NFS mounts, so it is one config line
    away, and WAL on NFS risks corruption rather than merely being slow.

    synchronous is deliberately left at its FULL default: NORMAL
    measured identically (0.01 ms/commit) on this database, and the
    commits it would put at risk on power loss are exactly the ones that
    authorize deleting a source archive - see record_accepted_unit and
    execution/runner.py's delete-after-record ordering."""
    database_path.mkdir(parents=True, exist_ok=True)
    # IMMEDIATE, so the BEGIN sqlite3 puts in front of a transaction's first
    # write takes the write lock on BOTH files then, where the busy timeout
    # applies. Begun DEFERRED, as before, a transaction whose first statement
    # writes thumbnails.db while reading main - deleting a pack, recording a
    # thumbnail - later has to turn that read of main into a write, and SQLite
    # refuses that at once, without waiting, whenever another connection holds
    # main's write lock. With one library's import running beside writers on
    # another, that is routine. No transaction here is held across slow I/O
    # (reconcile and the content index read first and write after), so taking
    # both locks up front costs a wait of milliseconds. Opened by URI, so a
    # copy's `VACUUM INTO` can name its file with `vfs=unix-none`
    # (unlocked_uri) whether or not this server's SQLite was built to read
    # every name as one.
    conn = sqlite3.connect(
        db_path(database_path).absolute().as_uri(),
        uri=True,
        check_same_thread=False,
        timeout=30.0,
        isolation_level="IMMEDIATE",
    )
    conn.execute("PRAGMA busy_timeout = 30000")
    journal_mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if journal_mode != "wal":
        logger.warning(
            "could not switch %s to WAL journal mode (still %r) - concurrent writes will "
            "fail with 'database is locked' instead of waiting. The usual cause is appdata "
            "living on a network share, which SQLite's WAL cannot lock safely; move it to "
            "local storage.",
            db_path(database_path),
            journal_mode,
        )
    conn.execute("PRAGMA foreign_keys = ON")
    # The rendered-bytes store, attached to every connection rather than
    # opened separately, so a query can join across the two and a delete
    # in one can accompany a delete in the other inside a single
    # transaction. WAL is set on it as well: the mode is per database
    # file, not per connection, and the thumbnail backfill writing while
    # the WebUI reads is exactly the contention the main file's WAL
    # exists for.
    conn.execute(f"ATTACH DATABASE ? AS {IMAGES_SCHEMA}", (str(images_db_path(database_path)),))
    conn.execute(f"PRAGMA {IMAGES_SCHEMA}.journal_mode = WAL")
    conn.row_factory = sqlite3.Row
    return conn


def unlocked_uri(path: Path) -> str:
    """A copy being written, named so SQLite takes no file locks on it (its
    `unix-none` VFS). A copy needs none - it is written under a name
    nothing else opens, and renamed when whole - and an SMB share does not
    take SQLite's locks: `VACUUM INTO` one stops with "database is locked"
    on such a share, and writes the same copy whole without them. Only for
    a file no other connection opens: never the live database."""
    return f"{Path(path).absolute().as_uri()}?vfs=unix-none"


def open_unlocked(path: Path) -> sqlite3.Connection:
    """A connection to a copy being written, taking no file locks
    (unlocked_uri), keeping no journal and syncing nothing: a copy cut
    off half-way is a `.partial` thrown away, never one to roll back, and
    it is synced whole once written (sync_file). With a journal, emptying
    the search index of a copy on a share took 9.7 s and the VACUUM after
    it 28.4 s, each page written twice over the network; without, 0.1 s
    and 6.5 s."""
    conn = sqlite3.connect(unlocked_uri(path), uri=True)
    conn.execute("PRAGMA journal_mode = OFF")
    conn.execute("PRAGMA synchronous = OFF")
    return conn


def sync_file(path: Path) -> None:
    """What was written to a copy, on the disk or the share before it is
    named whole: SQLite syncs no `VACUUM INTO` output itself, nor a file
    written with synchronous off."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup_to(conn: sqlite3.Connection, dest: Path) -> Path:
    """Writes a single consistent copy of the live database to `dest`.

    Exists because WAL (see connect) quietly breaks the obvious backup:
    once commits can sit in the -wal sidecar until a checkpoint, `cp
    omnichest3d.db` copies a file that is missing the most recent work -
    silently, with no error and a plausible-looking result. This project's
    own appdata holds a hand-made backup-before-reconcile copy taken
    exactly that way, so the habit being broken is a real one.

    VACUUM INTO is the right primitive rather than shutil.copy or
    sqlite3's backup API: it reads through the live connection, so the
    WAL contents are included and the server does not have to stop, and
    it writes ONE file - no -wal or -shm alongside it to lose track of.
    It refuses to overwrite, which is the behaviour a backup command
    wants, so an existing destination is rejected up front with a clear
    message instead of sqlite3's.

    **`main` only, deliberately**. `VACUUM INTO` takes the main database
    and not the attached one, which is the whole point of there being two:
    what this copies is users, marks, packs, models and the run history -
    the part that cannot be regenerated - while `thumbnails.db` can be
    rebuilt by a backfill from the files themselves. At the target library
    that is a few hundred MB against ~6 GB, on every backup.

    **And the search index is emptied out of the copy**, which is the same
    argument reaching the same place by a different road. `models_fts` is
    derived entirely from `models.relative_path` and is 155 MB against the
    164 MB of real library it indexes - it would DOUBLE every backup, with
    nothing in it that the 22-second rebuild cannot reproduce. It cannot
    live in `thumbnails.db` where it belongs, because SQLite resolves an
    external-content table's content in the FTS table's own database and
    forbids a trigger from naming a qualified one; so it is dropped from
    the copy afterwards instead. A restored database rebuilds it on its
    first open - see _ensure_search_index_is_built, which asks the state
    and not the schema version precisely so this case answers itself.

    **And the copy holds no session**. The database keeps a hash of each
    session's cookie, never the cookie (users.session_key), and a restore
    signs everyone out (database_restore.apply_pending), so a copy has no
    use for the rows: `sessions` is emptied in it as it is stamped
    (_stamp_backup), and a copy on a share or in a browser's Downloads
    says nothing of who was signed in.

    **Nor a printer's Moonraker key**, with which anyone could stop the
    machine. The copy says that there was one
    (printers.moonraker_key_left_out), so that a printer restored without
    it asks for it."""
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"refusing to overwrite an existing file: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # VACUUM cannot run inside a transaction; sqlite3 opens one implicitly
    # for DML only, so this is already outside one - but commit anyway, so
    # a caller that left a write pending gets it INCLUDED rather than an
    # opaque "cannot VACUUM from within a transaction".
    conn.commit()
    # Before the copy, not after: a thumbnail made while it runs then
    # counts as newer than the backup, and a restore drops it and renders
    # it again - the harmless direction to be wrong in.
    taken = _now_iso()
    # Without file locks: on a share they are not taken (unlocked_uri).
    conn.execute("VACUUM INTO ?", (unlocked_uri(dest),))
    if not dest.is_file():  # the name read as a plain one, never expected
        raise sqlite3.OperationalError(f"the backup was not written where it was asked to be: {dest}")
    _stamp_backup(dest, taken)
    _empty_the_search_index(dest)
    sync_file(dest)
    return dest


def _stamp_backup(dest: Path, taken: str) -> None:
    """Give the copy a store_id of its own and the moment it was taken,
    so that restoring it beside a newer `thumbnails.db` is recognised on
    the first open and the thumbnails made since are dropped
    (_reconcile_image_store). Not best-effort, as the search-index tidy
    below is: a backup without its stamp restores into the case where
    every thumbnail has to be dropped.

    The sessions go in the same transaction, and neither is best-effort.
    `secure_delete` writes zeros over what a delete frees, the table's
    rows and its index's both, so nothing of them is left in the file's
    free pages for the VACUUM below to remove, a VACUUM which is
    best-effort and skipped for a database with no search index. Set
    here, since a build of SQLite may have it off by default, and since
    `db backup` copies a database as old as it is, whose sessions may
    still hold the cookies themselves. The printers' Moonraker keys go
    the same way: blank, not NULL, which is a printer that needs none."""
    copy = open_unlocked(dest)
    try:
        copy.execute("PRAGMA secure_delete = ON")
        has_sessions = copy.execute(
            "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions')"
        ).fetchone()[0]
        with copy:
            copy.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('store_id', ?)", (secrets.token_hex(16),))
            copy.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('backup_taken_at', ?)", (taken,))
            if has_sessions:  # a database older than accounts has none
                copy.execute("DELETE FROM sessions")
            if any(row[1] == "moonraker_key" for row in copy.execute("PRAGMA table_info(printers)")):
                copy.execute("UPDATE printers SET moonraker_key = '' WHERE moonraker_key IS NOT NULL")
    finally:
        copy.close()


def _empty_the_search_index(dest: Path) -> None:
    """Takes `models_fts` out of a freshly-written backup, on the COPY and
    never on the live database.

    `delete-all` rather than DROP: it is FTS5's own command for emptying
    an external-content index, it leaves the table and its three triggers
    in place, and it needs no access to the content table. Dropping the
    table would mean the restored database had a schema the code no
    longer creates for it - `CREATE VIRTUAL TABLE IF NOT EXISTS` would
    put it back, but the triggers referencing it would have been running
    against nothing in between.

    Then VACUUM, because emptying a table frees its pages inside the file
    and does not shrink it - without this the whole point (the backup
    stays the size it was) would be true of what the file holds and false
    of what `ls` says.

    Best-effort by design. A backup that was written is worth more than a
    backup that was written and then failed to be tidied, so a failure
    here is logged and the (larger, entirely valid) copy is kept.
    """
    try:
        copy = open_unlocked(dest)
        try:
            has_index = copy.execute(
                "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'models_fts')"
            ).fetchone()[0]
            if not has_index:
                # A database from before schema 20, which `db backup`
                # reaches on purpose: it deliberately does not migrate
                # (see cli.py), so a backup taken before the first
                # migrated start finds no index. Nothing to empty, and
                # nothing worth saying about it.
                return
            copy.execute("INSERT INTO models_fts(models_fts) VALUES ('delete-all')")
            copy.commit()
            copy.execute("VACUUM")
        finally:
            copy.close()
    except sqlite3.Error:
        logger.warning(
            "could not empty the search index in %s; the backup is complete and valid, "
            "just larger than it needed to be",
            dest,
            exc_info=True,
        )
