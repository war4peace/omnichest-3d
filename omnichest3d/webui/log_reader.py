"""Reads the log file back for the WebUI's Logs page
(architecture.md, "Logging").

The logs are read in the web interface, so that an admin needs no SSH session
and `less`.

THREE THINGS ABOUT THE REAL FILE DECIDED THIS MODULE'S SHAPE, and all
three were measured against the live `server.log` (1.4 MB, 18,010 lines)
rather than assumed:

1. **It is 91% noise.** 1,735 of its 1,907 modern-format entries are
   `uvicorn.access`, nearly all of them the job panel polling its own
   status every three seconds. A viewer that shows them by default shows
   nothing else, so `include_http` is off unless asked for. The lines
   stay in the FILE - the decision is what to render, not what to
   record, because an access log nobody can suppress is still the thing
   you want when a request 500s.

2. **Not every line is an entry.** Real tracebacks are in there, spread
   over dozens of lines that belong to the entry above them. So a line
   that does not start an entry is folded into the one that does, and
   arrives as `extra_lines` rather than as thirty mystery rows.

3. **Two formats live in the same file.** An old log also holds
   uvicorn's own `INFO:     Application startup complete.`, with no
   timestamp at all. Those lines are entries in
   their own right, not traceback continuations: they carry a level and
   a message and only lack a time. Treating them as continuations would
   glue the whole legacy half of the file onto one row.

READ BACKWARDS, because the only page anyone opens first is the newest
one, and the ceiling here is 10 MB x 5 (logging_setup.py). Scanning 50 MB
forwards to show the last 200 lines is work with no reader.

Deliberately free of FastAPI and sqlite3, like webui/pipeline_jobs.py -
this is file parsing and it is testable as file parsing.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from omnichest3d.logging_setup import WRITTEN_NAMES

#: The one format logging_setup.py writes:
#: "2026-09-09 15:02:14,334 INFO     omnichest3d.execution.thumbnailing: ..."
_ENTRY = re.compile(
    r"^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"(?P<level>[A-Z]+) +"
    r"(?P<logger>[\w.]+): "
    r"(?P<message>.*)$"
)

#: Uvicorn's own formatter, in an old log: a padded level, a colon, then
#: the message, with no time and no logger name.
_LEGACY = re.compile(r"^(?P<level>CRITICAL|ERROR|WARNING|INFO|DEBUG|TRACE): {2,}(?P<message>.*)$")

#: An access line from either formatter, by its shape rather than by its
#: logger - the legacy ones have no logger to go on.
_REQUEST = re.compile(r'^\S+:\d+ - "\w+ ')

_LEVEL_ORDER = {"DEBUG": 10, "TRACE": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}

#: A level this module cannot read is ranked as INFO rather than dropped
#: or promoted: the default view keeps it, and only somebody who has
#: deliberately narrowed to WARNING+ stops seeing it. Silently hiding a
#: line because its level was unparseable is the one behaviour a log
#: viewer must not have.
_UNKNOWN_LEVEL_RANK = _LEVEL_ORDER["INFO"]

#: How many entries a single request will look at before giving up. A
#: filter that matches nothing otherwise walks all 50 MB, and the page
#: says out loud when it stopped early rather than implying the file
#: holds nothing more.
MAX_SCAN = 200_000

_CHUNK = 256 * 1024


@dataclass(frozen=True)
class LogEntry:
    """One log record: its first line, plus whatever unparseable lines
    followed it (a traceback, a wrapped message).

    `timestamp` and `logger` are "" for a legacy uvicorn line, which had
    neither. The template renders what is there rather than inventing a
    time for it.
    """

    timestamp: str
    level: str
    logger: str
    message: str
    extra_lines: tuple[str, ...] = ()

    @property
    def is_http(self) -> bool:
        return self.logger == "uvicorn.access" or bool(_REQUEST.match(self.message))

    @property
    def rank(self) -> int:
        return _LEVEL_ORDER.get(self.level, _UNKNOWN_LEVEL_RANK)

    @property
    def short_logger(self) -> str:
        """"execution.thumbnailing", not "omnichest3d.execution.
        thumbnailing" - the prefix is on every line this tool writes and
        so distinguishes nothing. Anything else (uvicorn.access) is left
        whole, since there the prefix is the only thing that says the
        line is not ours.

        With one rename: `uvicorn.error` is shown as `uvicorn`, as the
        log itself has it (logging_setup.WRITTEN_NAMES says why). This
        is for the lines written before: their `logger` and the search
        keep what the file says.
        """
        if self.logger.startswith("omnichest3d."):
            return self.logger[len("omnichest3d.") :]
        return WRITTEN_NAMES.get(self.logger, self.logger)

    @property
    def time_only(self) -> str:
        """"15:02:14" - the date is a separate column on the page, and
        repeating it on every row of a busy minute reads as noise."""
        return self.timestamp[11:19]

    @property
    def date_only(self) -> str:
        return self.timestamp[:10]

    def matches(self, *, min_rank: int, include_http: bool, query: str) -> bool:
        if not include_http and self.is_http:
            return False
        if self.rank < min_rank:
            return False
        if query and query not in self.searchable:
            return False
        return True

    @property
    def searchable(self) -> str:
        """Lower-cased, and it includes the traceback: an operator
        hunting "MemoryError" is looking for the line that says it, which
        is nearly always inside the extra lines rather than in the
        message that introduces them."""
        return "\n".join((self.timestamp, self.logger, self.message, *self.extra_lines)).lower()


@dataclass(frozen=True)
class LogPage:
    entries: tuple[LogEntry, ...]
    #: Whether a further page of matches exists behind this one.
    has_older: bool
    #: Files actually opened, newest first - shown so a page that finds
    #: little says whether it was looking at one file or six.
    files_read: tuple[Path, ...]
    #: Entries examined to build this page, and whether MAX_SCAN cut the
    #: search short.
    scanned: int
    truncated: bool


def rotated_paths(log_file: Path) -> tuple[Path, ...]:
    """`server.log`, `server.log.1`, ... - newest first, and only the
    ones that exist.

    Discovered rather than assumed to be five: LOG_FILE_BACKUPS is a
    parameter of configure_logging, and a file left behind by an older
    setting is still readable history.
    """
    found = [log_file] if log_file.exists() else []
    backups: list[tuple[int, Path]] = []
    for sibling in log_file.parent.glob(f"{log_file.name}.*"):
        suffix = sibling.name[len(log_file.name) + 1 :]
        if suffix.isdigit():
            backups.append((int(suffix), sibling))
    return tuple(found + [path for _n, path in sorted(backups)])


def parse_line(line: str) -> LogEntry | None:
    """A LogEntry when this line STARTS a record, None when it continues
    the one above it."""
    match = _ENTRY.match(line)
    if match is not None:
        return LogEntry(
            timestamp=match["time"],
            level=match["level"],
            logger=match["logger"],
            message=match["message"],
        )
    legacy = _LEGACY.match(line)
    if legacy is not None:
        return LogEntry(timestamp="", level=legacy["level"], logger="", message=legacy["message"])
    return None


def _lines_backwards(path: Path, chunk_size: int = _CHUNK):
    """The file's lines, last to first, without reading it all in.

    Each block is prepended to whatever partial line the block after it
    started with, so a record split across a chunk boundary is joined
    rather than torn - the boundary is a byte offset and knows nothing
    about lines.
    """
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        remaining = handle.tell()
        first_block = True
        tail = b""
        while remaining > 0:
            step = min(chunk_size, remaining)
            remaining -= step
            handle.seek(remaining)
            block = handle.read(step) + tail
            if first_block:
                # A file ending in a newline would otherwise yield one
                # empty line before its real last one.
                block = block[:-1] if block.endswith(b"\n") else block
                first_block = False
            parts = block.split(b"\n")
            # parts[0] is only complete once the block BEFORE this one
            # has been read, so it is carried rather than yielded.
            tail = parts.pop(0)
            for part in reversed(parts):
                yield part.decode("utf-8", errors="replace")
        yield tail.decode("utf-8", errors="replace")


def _entries_backwards(path: Path, chunk_size: int = _CHUNK):
    """Newest entry first, each carrying the unparseable lines that
    followed it in the file.

    Continuations arrive BEFORE their header when reading this way, so
    they are held until the header turns up - which also means a
    traceback at the very top of a file, whose header is in the previous
    rotated file, is emitted as a headerless entry rather than dropped.

    `chunk_size` is a parameter only so a test can drive the block
    boundary through the middle of a line, which is the case the joining
    in _lines_backwards exists for and the one a default-sized block
    would never hit.
    """
    pending: list[str] = []
    for line in _lines_backwards(path, chunk_size):
        entry = parse_line(line)
        if entry is None:
            pending.append(line)
            continue
        yield LogEntry(
            timestamp=entry.timestamp,
            level=entry.level,
            logger=entry.logger,
            message=entry.message,
            extra_lines=tuple(reversed(pending)),
        )
        pending = []
    leftover = [line for line in reversed(pending) if line.strip()]
    if leftover:
        yield LogEntry(timestamp="", level="", logger="", message=leftover[0], extra_lines=tuple(leftover[1:]))


def read_entries(
    paths: tuple[Path, ...],
    *,
    limit: int = 200,
    skip: int = 0,
    min_level: str = "INFO",
    include_http: bool = False,
    query: str = "",
) -> LogPage:
    """The newest `limit` entries matching the filters, skipping `skip`
    of them - which is how "older" pages back through the file.

    Re-scanning from the newest entry for every page is deliberate. The
    alternative is a byte-offset cursor, and an offset into a file that
    a RotatingFileHandler can renumber under the reader is a cursor that
    silently means something else after a rollover. The scan stops the
    moment it has skip+limit+1 matches, so the common pages are cheap
    and only a deep one pays.
    """
    min_rank = _LEVEL_ORDER.get(min_level.upper(), _LEVEL_ORDER["INFO"])
    query = query.strip().lower()
    wanted = skip + limit + 1
    matched: list[LogEntry] = []
    scanned = 0
    files_read: list[Path] = []
    truncated = False

    for path in paths:
        if len(matched) >= wanted or truncated:
            break
        files_read.append(path)
        for entry in _entries_backwards(path):
            scanned += 1
            if entry.matches(min_rank=min_rank, include_http=include_http, query=query):
                matched.append(entry)
                if len(matched) >= wanted:
                    break
            if scanned >= MAX_SCAN:
                truncated = True
                break

    return LogPage(
        entries=tuple(matched[skip : skip + limit]),
        has_older=len(matched) > skip + limit,
        files_read=tuple(files_read),
        scanned=scanned,
        truncated=truncated,
    )
