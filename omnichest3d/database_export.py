"""The database as it is now, straight to the admin's computer: Export.

A kept copy's Download needs the copy made first, in the backup folder, and
one with its pictures may not fit: with a large library it needs several GB
there, beside what must stay free for the jobs. This writes nothing on the
server. Each database file's pages are read through SQLite (`sqlite_dbpage`)
inside ONE read transaction over both, so what is sent is the database as it
was at one moment, the commits still in the WAL included, and a write made
while it is sent is not in it. Page 1 goes out saying the file is no longer in
WAL mode, as a copy VACUUM INTO writes says, so the file opens by itself, with
no `-wal` beside it. The page SQLite keeps for its locks, a gigabyte in, is
sent as the zeros it holds, so every page lands where it was.

**Without the printers' Moonraker keys**: the pages that hold one are sent
with it blanked (key_free_pages.py).

**Otherwise a plain copy, as `cp` of a stopped server makes one**: the library
keeps the `store_id` it shares with the pictures and its `thumbnails_through`,
and has no `backup_taken_at`. Restored with its pictures, the two are a pair.
Restored alone, beside thumbnails drawn since, step (f) of library_db's
_reconcile_image_store drops those, as it does for any plain copy, and the
restore confirmation counts them the same way. The search index goes with it,
which a kept copy leaves out: 746 MB instead of 450 for a library of 900,000
files.

**The read transaction is held for as long as the download takes**, and
while it is, the WAL cannot start over, so whatever is written meanwhile
makes it longer. A download still open after EXPORT_SECONDS is ended by
closing its connection, so one left stalled cannot fill the disk.
"""

from __future__ import annotations

import logging
import threading
import weakref
import zipfile
from collections.abc import Iterator
from datetime import datetime

from omnichest3d import key_free_pages, library_db
from omnichest3d.config import Config
from omnichest3d.database_copies import LIBRARY_FILE, PICTURES_FILE, copy_name

logger = logging.getLogger(__name__)

#: Pages sent as one piece: 1 MB at SQLite's 4 KB page.
_PAGES = 256

#: How long a download may hold its read transaction open: a library and
#: its pictures, 7.4 GB for a library of 900,000 files, at a megabyte a
#: second.
EXPORT_SECONDS = 2 * 3600

#: Bytes 18 and 19 of a database file: 2 in WAL mode, 1 otherwise.
_FORMAT_BYTES = slice(18, 20)


class ExportEnded(Exception):
    """The download was ended before it was all sent."""


def supported() -> bool:
    """Whether this server's SQLite reads a database page by page. It is
    built in where SQLite is built with SQLITE_ENABLE_DBPAGE_VTAB, as the
    distributions' are."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("SELECT 1 FROM sqlite_dbpage LIMIT 0")
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def sizes(config: Config) -> tuple[int, int]:
    """(the library, the pictures) in bytes, as an export would send them
    now."""
    conn = library_db.connect(config.database_path)
    try:
        return _bytes(conn, "main"), _bytes(conn, library_db.IMAGES_SCHEMA)
    finally:
        conn.close()


def _bytes(conn, schema: str) -> int:
    return conn.execute(f"PRAGMA {schema}.page_count").fetchone()[0] * conn.execute(
        f"PRAGMA {schema}.page_size"
    ).fetchone()[0]


class Export:
    """One download: the moment is taken when it is made, and `chunks()`
    sends it. Its connection is closed when the last chunk has gone, when
    the download is given up, or after EXPORT_SECONDS."""

    def __init__(self, config: Config, *, with_pictures: bool) -> None:
        self.with_pictures = with_pictures
        when = datetime.now()
        self.when = when
        self.name = f"{copy_name(when)}.{'zip' if with_pictures else 'db'}"
        self._schemas = ["main"] + ([library_db.IMAGES_SCHEMA] if with_pictures else [])
        self._lock = threading.Lock()
        self._ended = False
        self._cursor = None
        self._conn = library_db.connect(config.database_path)
        try:
            # One read transaction over both files, begun on each at once:
            # SQLite takes a file's snapshot when the transaction first
            # reads it.
            self._conn.execute("BEGIN")
            for schema in self._schemas:
                self._conn.execute(f"SELECT COUNT(*) FROM {schema}.sqlite_master").fetchone()
            self.bytes = {schema: _bytes(self._conn, schema) for schema in self._schemas}
            self._in_place = {"main": key_free_pages.pages_without_keys(self._conn)}
        except BaseException:
            self._end()
            raise
        # By a weak reference, so a download given up before its first
        # chunk - its generator never started, so never closed - lets the
        # snapshot go as soon as nothing holds it (__del__).
        alive = weakref.ref(self)

        def expire() -> None:
            export = alive()
            if export is not None:
                export._expire()

        self._seconds = EXPORT_SECONDS
        self._timer = threading.Timer(self._seconds, expire)
        self._timer.daemon = True
        self._timer.start()

    def __del__(self) -> None:
        try:
            self._end()
        except Exception:  # noqa: BLE001 - nothing to tell at collection
            pass

    @property
    def length(self) -> int | None:
        """The download's length, known ahead for a `.db` alone."""
        return None if self.with_pictures else self.bytes["main"]

    def chunks(self) -> Iterator[bytes]:
        try:
            if self.with_pictures:
                yield from self._zip()
            else:
                yield from self._pages("main")
        finally:
            self._end()

    def _pages(self, schema: str) -> Iterator[bytes]:
        with self._lock:
            self._check()
            self._cursor = self._conn.execute(
                "SELECT pgno, data FROM sqlite_dbpage(?) ORDER BY pgno", (schema,)
            )
        in_place = self._in_place.get(schema, {})
        first = True
        while True:
            with self._lock:
                self._check()
                rows = self._cursor.fetchmany(_PAGES)
            if not rows:
                return
            data = b"".join(in_place.get(number, page) for number, page in rows)
            if first:
                head = bytearray(data)
                head[_FORMAT_BYTES] = b"\x01\x01"
                data = bytes(head)
                first = False
            yield data

    def _zip(self) -> Iterator[bytes]:
        """Both files, stored as they are, as a kept copy's Download sends
        a copy with its pictures. ZIP64, since the pictures are more than
        4 GB at the target scale."""
        sink = _Sink()
        stamp = self.when.timetuple()[:6]
        with zipfile.ZipFile(sink, mode="w", compression=zipfile.ZIP_STORED) as zf:
            for schema, arcname in (("main", LIBRARY_FILE), (library_db.IMAGES_SCHEMA, PICTURES_FILE)):
                with zf.open(zipfile.ZipInfo(arcname, stamp), mode="w", force_zip64=True) as entry:
                    for data in self._pages(schema):
                        entry.write(data)
                        yield from sink.take()
                yield from sink.take()
        yield from sink.take()

    def _check(self) -> None:
        if self._ended:
            raise ExportEnded(f"the download of {self.name} was ended, still open after {self._seconds} s")

    def _expire(self) -> None:
        logger.warning("ending the download of %s, still open after %s s", self.name, self._seconds)
        self._end()

    def _end(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is None:  # __init__ stopped before there was anything
            return
        with lock:
            if self._ended:
                return
            self._ended = True
            timer = getattr(self, "_timer", None)
            if timer is not None:
                timer.cancel()
            try:
                if self._cursor is not None:
                    self._cursor.close()
                self._conn.rollback()
            finally:
                self._conn.close()


class _Sink:
    """Where zipfile writes: kept until the generator sends it on. No
    tell and no seek, so zipfile writes each entry's sizes after it."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> list[bytes]:
        """What was written since, as one chunk, or none."""
        out = b"".join(self._parts)
        self._parts.clear()
        return [out] if out else []
