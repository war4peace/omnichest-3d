"""Logging configuration: one format for everything, and a file that stops
growing.

TWO PROBLEMS, ONE SHAPE. The app's own lines have always carried a
timestamp; uvicorn's access lines carried none at all, because
`uvicorn.run` installs its own `dictConfig` by default and its access
formatter prints only a level and the request. 11,500 of `server.log`'s
15,927 lines could not answer "when did this happen" - which is how the
review that found this had to date old HTTP 500s by their position
relative to neighbouring app lines. And nothing rotated the file, because
nothing in the process owned it: the server was launched by hand with
`> server.log 2>&1`, so the file was an inherited fd and the shell was
its only author.

Both are fixed from the same place. `omnichest3d.cli` passes
`log_config=None` to uvicorn, which makes it skip logging configuration
entirely and only set levels - so `uvicorn.error` and `uvicorn.access`
propagate to the root handlers installed here and come out in the same
format as everything else. The cost is uvicorn's colours and the ` OK`
after the status code; the gain is that every line has a time and is
inside the rotation.

WHY THE FILE REPLACES stderr RATHER THAN JOINING IT. With both, a server
still launched with a shell redirect writes every line twice - once into
the rotating file and once into an unrotated one - and nothing is
actually bounded. So `OMNICHEST_LOG_FILE` means "this file is the log", and the
launch command redirects the streams to a small `server.stderr.log` that
then only ever receives output which bypasses logging entirely: an
interpreter-level traceback, or anything a C library prints.

DEFAULT UNSET, i.e. stderr only. That is the right default for the
container this eventually ships as - the runtime collects stdout, and a
file inside the container is a file nobody reads - and it keeps
`omnichest3d serve` in a terminal behaving as it always has.
"""

from __future__ import annotations

import copy
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from omnichest3d import access_problems

#: 10 MB x 5. Sized against the real thing: the live `server.log` reached
#: 15,927 lines in nine days, which is well under one megabyte, so five
#: files is months of history and the ceiling is 50 MB on a volume that
#: also holds a 100 MB thumbnail database.
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUPS = 5

_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


#: Loggers written under another name. `uvicorn.error` is uvicorn's logger
#: for everything but its access lines, after gunicorn's "error log versus
#: access log", and says "Application startup complete." at INFO: an
#: "error" in a line that is not one. The level is what says error.
WRITTEN_NAMES = {"uvicorn.error": "uvicorn"}


class _Writable(logging.Formatter):
    """Every line as it can be written: a name that is not UTF-8 with each
    such byte as `\\xNN` (access_problems.shown). Without it the log file,
    opened as UTF-8, could not write the line at all, and dropped it - the
    deletions log's line before a delete among them. And its logger under
    the name written for it."""

    def format(self, record: logging.LogRecord) -> str:
        written = WRITTEN_NAMES.get(record.name)
        if written is not None:
            # A copy: the record is every other handler's too.
            record = copy.copy(record)
            record.name = written
        return access_problems.shown(super().format(record))


def configure_logging(
    level: str = "INFO",
    log_file: Path | None = None,
    *,
    also_stderr: bool = False,
    max_bytes: int = LOG_FILE_MAX_BYTES,
    backups: int = LOG_FILE_BACKUPS,
) -> None:
    """Install the handler this process logs through, and with `also_stderr` a
    second one on the console beside the log file (OMNICHEST_LOG_TO_STDERR: a
    container's Docker log and the Logs page's file hold the same lines).

    `force=True` because this is an entry point and may be called twice
    in one process - a second `basicConfig` is otherwise a silent no-op,
    which would leave an `OMNICHEST_LOG_FILE` set later in the run pointing at a
    handler that was never installed.

    A log file that cannot be opened is reported and then ignored: a
    server that will not start because it could not open its log is a
    worse outcome than a server logging to stderr.
    """
    handler: logging.Handler
    if log_file is None:
        handler = logging.StreamHandler()
    else:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                log_file, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
            )
        except OSError as exc:
            handler = logging.StreamHandler()
            handler.setFormatter(_Writable(_FORMAT))
            logging.basicConfig(level=_level_of(level), handlers=[handler], force=True)
            logging.getLogger(__name__).error("could not open the log file %s (%s); logging to stderr", log_file, exc)
            return
    handler.setFormatter(_Writable(_FORMAT))
    handlers: list[logging.Handler] = [handler]
    if also_stderr and log_file is not None:
        console = logging.StreamHandler()
        console.setFormatter(_Writable(_FORMAT))
        handlers.append(console)
    logging.basicConfig(level=_level_of(level), handlers=handlers, force=True)


def _level_of(level: str) -> int:
    return getattr(logging, level.upper(), logging.INFO)


def flush_log_handlers() -> None:
    """Push every buffered line out of the root handlers.

    Called before `os.execv` (webui/restart.py). Python's own buffers do
    not survive an exec, and the line that says a restart is happening is
    written immediately before one - so without this it is the one line
    guaranteed to be missing from the log of a restart. Deliberately not
    `logging.shutdown()`, which also CLOSES the handlers: an execv that
    fails leaves this process running, and it must still be able to log.
    """
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except (ValueError, OSError):
            pass
