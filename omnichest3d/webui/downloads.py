"""Streaming zip creation for whole-pack/single-folder downloads
(architecture.md, "Downloads" - decided: pack/model downloads at three
granularities, with on-the-fly zip via
`zipfile` writing into a generator, never buffered fully in memory or
staged to a temp file, since some source archives are multiple GB).

Deliberately kept free of `sqlite3` - same "pure" split already used by
search_query.py - so the file-walking and thread/queue streaming logic
is unit-testable without a DB or a running app.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import zipfile
from collections.abc import Collection, Iterator
from pathlib import Path
from urllib.parse import quote

from omnichest3d import access_problems, previews_folder

logger = logging.getLogger(__name__)

_QUEUE_MAXSIZE = 8

#: How long the producer will wait on a full queue before looking up to
#: see whether the client is still there. It is the worst-case delay
#: between a browser going away and the worker noticing, and it is only
#: ever paid by a download that was abandoned - a live one never waits,
#: because a consumer that is reading keeps making room. Short enough
#: that a burst of cancelled downloads does not pile threads up; long
#: enough not to be a spin loop.
_ABORT_POLL_SECONDS = 0.1

#: How long the generator waits for its worker on the way out. Bounded
#: rather than a plain join(): the promise is that a request cannot leave
#: a thread behind, not that this thread is worth hanging a response on
#: if something has gone wrong inside zipfile.
_ABORT_JOIN_SECONDS = 5.0

#: STORED, not DEFLATED. Deflating a pack does not make the download smaller so
#: much as slower: it caps the stream at the speed one thread can compress, which
#: is well under the LAN this tool is served over.
#:
#: Measured over ten real packs from one library:
#:
#:   median compression   67% of raw    (the item guessed 40-50%; STLs
#:                                       from a slicer-ready pack are
#:                                       less compressible than that,
#:                                       and one pack came out at 99.5%)
#:   median deflate rate  39 MB/s
#:   ZIP_STORED rate      ~2,000 MB/s   (it is a copy)
#:   gigabit LAN          ~118 MB/s
#:
#: So deflate emits about 26 MB/s of compressed bytes where the wire
#: would take 118. On the library's 7.5 GB pack that is 212 s against
#: 63 s - 3.4x slower, to save 29% of bytes the network had room for. A
#: home user downloading a pack to print does not want it smaller, they
#: want it now. It also stops a download from holding a core while the
#: render workers want them.
#:
#: This cannot leave a `.fuse_hidden` artifact on the share: that needs
#: `copy_file_range()` followed by an unlink of a file something still holds
#: open. This worker only ever `read()`s the pack's files through zipfile - it
#: copies nothing and deletes nothing - and the compression setting changes how
#: bytes are packed into the stream, not how the source is read.
#:
#: Deflate would win on a link slower than about 26 MB/s (~210 Mbit),
#: which is not what this is served over.
_COMPRESSION = zipfile.ZIP_STORED


def content_disposition(filename: str, disposition_type: str = "attachment") -> str:
    """Mirrors Starlette's own FileResponse content-disposition logic
    exactly, so every download in this app behaves identically."""
    quoted = quote(filename)
    if quoted != filename:
        return f"{disposition_type}; filename*=utf-8''{quoted}"
    return f'{disposition_type}; filename="{filename}"'


def iter_pack_files(
    root_dir: Path, root_name: str, original_images: Collection[str] = ()
) -> list[tuple[Path, str]]:
    """Walks root_dir recursively, skipping the `_img_` files this tool
    GENERATED and keeping the ones the archive carried in. Returns
    (absolute_path, arcname) pairs, arcname rooted under root_name so
    unzipping doesn't dump loose files into the target directory.

    `original_images` is the pack's own set of archive-carried `_img_`
    paths (library_db.pack_original_images; architecture.md, "Where the
    pictures are"), relative to `root_dir`. Empty - which is every pack
    that never passed through intake - means that `_img_` holds this
    tool's renders and none of it is pack content. Original data beats
    generated data, and a picture the author put in the archive is
    content by that rule, however the folder it sits in is normally used.

    A pack file can be a symlink a downloaded archive carried in;
    `is_file()` follows it, so a crafted `x.stl -> /etc/passwd` would
    otherwise be read and packed into the zip. Each file is resolved and
    one whose target escapes `root_dir` is skipped - the same containment
    rule the single-file routes apply, applied per entry here because a
    zip walks a whole tree."""
    files: list[tuple[Path, str]] = []
    resolved_root = root_dir.resolve()

    def unlisted(exc: OSError) -> None:
        # rglob skipped these without a word, and the zip came out short
        # with nothing anywhere saying so (architecture.md, "Library
        # permissions"). The folder still cannot be zipped; now it is
        # at least in the log, with the reason.
        if not access_problems.is_absent(exc):
            access_problems.report(exc.filename or root_dir, exc, doing="list")

    found = [
        Path(dirpath) / name
        for dirpath, _dirnames, filenames in os.walk(root_dir, onerror=unlisted)
        for name in filenames
    ]
    for path in sorted(found):
        if not path.is_file():
            continue
        try:
            if not path.resolve().is_relative_to(resolved_root):
                continue
        except OSError:
            continue
        relative = path.relative_to(root_dir)
        if previews_folder.is_tool_picture(relative.as_posix(), original_images):
            continue
        arcname = f"{root_name}/{path.relative_to(root_dir)}"
        files.append((path, arcname))
    return files


class _StreamAborted(Exception):
    pass


class ZipCutOff(Exception):
    """A zip download that failed after part of a file had been sent.
    Raised out of `stream_zip`'s generator, so the server closes the
    connection without the response's last chunk and the browser shows
    the download as failed.

    Ending the stream as a finished one is what this replaced, and it was
    worse than a broken archive: closing the `ZipFile` on the way out
    recorded the entry with the bytes it had got, under their own CRC,
    and wrote the central directory. The archive opened and checked
    clean, with that file cut short and every file after it missing."""


def _put_unless_stopped(
    chunk_queue: "queue.Queue", item: object, stop_event: threading.Event
) -> bool:
    """Queues `item`, waiting for room, and gives up if the stream is
    abandoned while waiting. True if it was queued.

    This loop exists for an abandoned download. A plain blocking `put` on
    a full queue parks the worker somewhere nothing can reach it: the
    generator's `finally` sets `stop_event`, but the worker is already
    INSIDE `put`, and the only thing that would wake it is a consumer
    taking a chunk - which is precisely what has stopped happening. The
    thread, its ZipFile and the pack file it had open then live as long
    as the process.

    Checking the event before the put, which is what this used to do, is
    not the same check: it closes the window before the wait and leaves
    the wait itself unguarded. That is why an abort during the first
    eight chunks was clean and every later one leaked, and why nobody
    noticed.
    """
    while not stop_event.is_set():
        try:
            chunk_queue.put(item, timeout=_ABORT_POLL_SECONDS)
            return True
        except queue.Full:
            continue
    return False


class _QueueWriter:
    def __init__(self, chunk_queue: "queue.Queue[bytes]", stop_event: threading.Event):
        self._queue = chunk_queue
        self._stop_event = stop_event
        #: Every byte zipfile has handed over, so the worker can tell
        #: whether a file that failed had begun its entry.
        self.given = 0
        #: Set once the download is to be cut off: what zipfile writes
        #: after that - the central directory, above all - goes nowhere,
        #: so nothing on the wire reads as a finished archive.
        self.dropping = False

    def write(self, data: bytes) -> int:
        if self.dropping:
            return len(data)
        if not _put_unless_stopped(self._queue, data, self._stop_event):
            raise _StreamAborted()
        self.given += len(data)
        return len(data)

    def flush(self) -> None:
        """A no-op, and it has to exist.

        Needed by every download, not only the abandoned ones. This class
        has no `tell`, so zipfile wraps it in its own `_Tellable` shim
        for unseekable streams - and the LAST statement of
        `ZipFile._write_end_record` is `self.fp.flush()`, which that shim
        forwards straight here. Without it, every complete, successful
        download would end by raising `AttributeError: '_QueueWriter'
        object has no attribute 'flush'` out of `ZipFile.close()`, into
        the worker's catch-all, and into `server.log` as "Error while
        streaming zip" with a traceback.

        Nothing was ever lost: the flush is the last line, after the
        central directory and the end-of-archive record are already
        queued, so the archive on the wire was complete and valid the
        whole time. What was lost is the log line's meaning - the one
        message that would say a download really had failed was crying
        wolf on every download that had not.

        Nothing to do here, either. The queue IS the buffer, and every
        `write` above has already put its chunk into it; there is no
        second layer holding bytes back.
        """


def _cut_off(path: Path | None, exc: OSError) -> ZipCutOff:
    """Logs the one line that says which file cut a zip download off, and
    why, and returns what the generator raises."""
    reason = access_problems.describe(path, exc) if path is not None else str(exc)
    logger.warning("cut a zip download off part-way through %s: %s", path, reason)
    return ZipCutOff(f"{path}: {reason}")


def stream_zip(files: list[tuple[Path, str]]) -> Iterator[bytes]:
    """Streams a zip of the given files without buffering the whole
    archive in memory or on disk. A background thread drives
    zipfile.ZipFile's writes into a bounded queue (real backpressure -
    the producer blocks once the consumer falls behind); this generator
    just relays queued chunks to the caller."""
    chunk_queue: "queue.Queue[bytes | object]" = queue.Queue(maxsize=_QUEUE_MAXSIZE)
    stop_event = threading.Event()
    sentinel = object()

    def worker() -> None:
        writer = _QueueWriter(chunk_queue, stop_event)
        end: object = sentinel
        try:
            # strict_timestamps=False: a file dated before 1980, which a
            # zip cannot hold, goes in dated 1980-01-01 rather than
            # raising. A library can hold hundreds of such files, and each
            # would end its pack's zip where it came.
            with zipfile.ZipFile(writer, mode="w", compression=_COMPRESSION, strict_timestamps=False) as zf:
                path: Path | None = None
                try:
                    for path, arcname in files:
                        if stop_event.is_set():
                            break
                        # Opened here first, before zf.write starts an
                        # entry: a file that cannot be opened used to end
                        # the whole stream, and the browser saved a
                        # truncated archive. Skipped and logged instead, so
                        # the zip stays valid (architecture.md, "Library
                        # permissions").
                        error = access_problems.open_error(path)
                        if error is not None:
                            access_problems.report(path, error, doing="read")
                            continue
                        begun = writer.given
                        try:
                            zf.write(path, arcname)
                        except OSError as exc:
                            if writer.given != begun:
                                raise
                            # Gone or refused at its turn, a moment after
                            # the look above: zipfile stats and opens the
                            # file before it writes the entry's header, so
                            # nothing of it was sent, and it is left out
                            # like the file the look caught.
                            access_problems.report(path, exc, doing="read")
                except _StreamAborted:
                    raise
                except OSError as exc:
                    # Part of an entry has gone out and cannot be taken
                    # back. Nothing more is sent - not the rest of the
                    # files, not the central directory the `with` writes
                    # on its way out - and the generator raises.
                    writer.dropping = True
                    end = _cut_off(path, exc)
                except Exception as exc:
                    # The same, for what is not the share's doing - with
                    # its traceback, since it is not known to be harmless.
                    writer.dropping = True
                    logger.exception("cut a zip download off at %s", path)
                    end = ZipCutOff(f"{path}: {exc}")
        except _StreamAborted:
            pass
        except Exception as exc:
            # Closing the archive itself failed, so its end is not whole.
            logger.exception("A zip download failed while its archive was being closed")
            end = ZipCutOff(f"the archive could not be closed: {exc}")
        finally:
            # Through the same guarded put: a consumer that is still
            # reading needs this to know the archive ended, and one that
            # has gone away would park the thread here instead of two
            # lines further up. Its return value is nobody's business -
            # either it was delivered or there is no longer anyone to
            # deliver it to.
            _put_unless_stopped(chunk_queue, end, stop_event)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        while True:
            chunk = chunk_queue.get()
            if chunk is sentinel:
                break
            if isinstance(chunk, ZipCutOff):
                raise chunk
            yield chunk  # type: ignore[misc]
    finally:
        stop_event.set()
        # Bounded, and the reason to wait at all is that "no thread
        # outlives the request" is a much easier guarantee to keep than
        # "no thread outlives the request by more than a moment" - a test
        # can assert the first one. The wait is real only on an abort,
        # and only until the worker's next look at the event.
        thread.join(_ABORT_JOIN_SECONDS)
