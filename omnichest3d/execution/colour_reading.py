"""Refresh library's Colours stage: each of a library's `.3mf` models whose
colours are not read, read by rendering/project_colours.py and kept (schema
91).

The thumbnails read a `.3mf`'s colours as they draw it, the way they judge
every file they draw (execution/thumbnailing.py, `_render_task`); this
reads the ones drawn, or tried, before there were colours to read, so the
stage has little to do once a library has been refreshed. A model not
drawn yet is left to the thumbnails, which draw it after the refresh.

The files are read as the Corrupted files stage reads them
(execution/model_checks.py's readers): four at a time, each in a spawn
worker of its own, so the server's own work is never held up behind a
mesh, a Stop reaching every read within half a second, and a worker that
dies or runs past its file's time costing that file alone. What was read
is written as it comes, so a Stop or a restart keeps it, and the next
Refresh reads the rest.

**What is kept.** The reading, whatever it found: colours, one colour, no
slicer project, or a file that could not be made sense of, with why. Not kept,
and read again next time: a file gone or changed since the library was read,
one the share refused, and one whose worker died or ran past its time, which
the readers cannot tell apart. A library that goes away part-way stops the
stage with its sentence, as it stops the Corrupted files stage.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import access_problems, library_db, library_folders, settings
from omnichest3d.config import Config
from omnichest3d.execution import model_checks
from omnichest3d.rendering import project_colours

logger = logging.getLogger(__name__)

#: How many files are read at once: the check's measured best (model_checks.READERS).
READERS = model_checks.READERS

_BATCH = 64
_BATCH_SECONDS = 2.0


class ColoursRefused(RuntimeError):
    """The stage cannot go on: the sentence says why."""


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


@dataclass
class ColoursRead:
    """What the stage did, so far and in the end."""

    total: int = 0
    visited: int = 0
    #: Files whose print uses two colours or more.
    coloured: int = 0
    #: Slicer projects whose print uses one.
    one: int = 0
    #: Files that are no slicer project.
    plain: int = 0
    unreadable: int = 0
    gone: int = 0
    changed: int = 0
    #: Its worker died on it: read again next time.
    lost: int = 0
    finished: bool = False
    refusal: str | None = None
    #: The model last read, by its path in its pack: what the stage's line says.
    last: str | None = None
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        lines = []
        if self.refusal is not None:
            lines.append(
                f"Stopped after {self.visited:,} of {_plural(self.total, '.3mf file', '.3mf files')}: "
                f"{self.refusal} What it read is kept, and the next Refresh reads the rest."
            )
        elif not self.finished:
            lines.append(
                f"Stopped after {self.visited:,} of {_plural(self.total, '.3mf file', '.3mf files')}; "
                "what it read is kept, and the next Refresh reads the rest."
            )
        elif not self.total:
            lines.append("Every .3mf file drawn in this library had its colors read already.")
        else:
            lines.append(f"Read the colors of {_plural(self.total, '.3mf file', '.3mf files')}.")
        if self.visited:
            lines.append(
                f"{_plural(self.coloured, 'print uses', 'prints use')} two colors or more; "
                f"{_plural(self.one, 'uses', 'use')} one; "
                f"{_plural(self.plain, 'is no slicer project', 'are no slicer project')}."
            )
        if self.unreadable:
            lines.append(f"{_plural(self.unreadable, 'file', 'files')} could not be read.")
        if self.changed:
            lines.append(
                f"{_plural(self.changed, 'file', 'files')} had changed since the library was read, "
                "and will be read when it is read again."
            )
        if self.gone:
            lines.append(f"{_plural(self.gone, 'file was', 'files were')} no longer there.")
        if self.lost:
            lines.append(f"{_plural(self.lost, 'file was', 'files were')} not read, and will be next time.")
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


@dataclass(frozen=True)
class _Outcome:
    model_id: int
    size_bytes: int
    #: A ProjectReading to keep, or None for a file not read.
    reading: project_colours.ProjectReading | None = None
    #: Why a file was not read: "gone", "changed", "refused", "lost".
    passed: str | None = None
    path: Path | None = None
    problem: OSError | None = None


def _read_one(config: Config, model, reader) -> _Outcome:
    """One file's colours, or why they were not read. Runs in one of the
    readers' threads (model_checks._Readers), and changes nothing but
    what it returns."""
    path = Path(model["stl_out_path"]) / model["relative_path"]
    try:
        size = os.stat(path).st_size
    except OSError as exc:
        if access_problems.is_absent(exc):
            return _Outcome(model["id"], model["size_bytes"], passed="gone")
        return _Outcome(model["id"], model["size_bytes"], passed="refused", path=path, problem=exc)
    if size != model["size_bytes"]:
        return _Outcome(model["id"], model["size_bytes"], passed="changed")
    found = reader.read(path, "3mf", size)
    if found is None:
        # Killed past its time, or its worker died: model_checks._Reader
        # cannot tell the two apart, so neither is kept as the file's.
        return _Outcome(model["id"], size, passed="lost")
    if isinstance(found, OSError):
        if access_problems.is_absent(found):
            return _Outcome(model["id"], size, passed="gone")
        return _Outcome(model["id"], size, passed="refused", path=path, problem=found)
    return _Outcome(model["id"], size, reading=found)


#: The outcomes after which the library is asked whether it is still there.
_ASK_THE_LIBRARY = ("gone", "refused")


def read_library_colours(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[ColoursRead], None] | None = None,
    in_process: bool = False,
) -> ColoursRead:
    """Read the colours of each of the library's `.3mf` models not read
    yet that the thumbnails have drawn or tried to. Raises ColoursRefused
    when the library cannot be read, at the start or part-way: what was
    read is kept. `in_process` reads in this process, for the tests."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        config = settings.apply(config, conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise ColoursRefused("There is no such library.")
        refusal = library_folders.read_refusal(conn, library)
        if refusal is not None:
            raise ColoursRefused(refusal)
        models = library_db.colours_to_read(conn, folder_id)
        result = ColoursRead(total=len(models))
        if on_progress is not None:
            on_progress(result)
        batch: list[_Outcome] = []
        written_at = time.monotonic()

        def flush() -> None:
            if batch:
                with conn:
                    for outcome in batch:
                        library_db.record_project_colours(conn, outcome.model_id, outcome.size_bytes, outcome.reading)
                batch.clear()

        with model_checks._Readers(in_process, cancel, READERS, project_colours.read_in_worker) as readers:
            for model, outcome in readers.outcomes(config, models, _read_one):
                if result.refusal is not None:
                    continue
                if outcome.passed in _ASK_THE_LIBRARY:
                    refusal = library_folders.read_refusal(conn, library)
                    if refusal is not None:
                        logger.warning("the Colors stage stopped: %s", refusal)
                        result.refusal = refusal
                        readers.halt()
                        continue
                _count(result, outcome)
                result.visited += 1
                result.last = model["relative_path"]
                if outcome.reading is not None:
                    batch.append(outcome)
                    if outcome.reading.outcome == project_colours.UNREADABLE:
                        logger.info(
                            "model %s (%s): colors not read, %s",
                            model["id"],
                            model["relative_path"],
                            outcome.reading.detail,
                        )
                if len(batch) >= _BATCH or time.monotonic() - written_at >= _BATCH_SECONDS:
                    flush()
                    written_at = time.monotonic()
                if on_progress is not None:
                    on_progress(result)
            flush()
            result.finished = not readers.stopped and result.refusal is None
    finally:
        conn.close()
    result.access.log_summary("the library")
    logger.info(
        "read the colors of %d of %d .3mf files: %d use two colors or more, %d one, %d no slicer project",
        result.visited,
        result.total,
        result.coloured,
        result.one,
        result.plain,
    )
    if result.refusal is not None:
        raise ColoursRefused(result.summary())
    return result


def _count(result: ColoursRead, outcome: _Outcome) -> None:
    if outcome.reading is not None:
        kind = outcome.reading.outcome
        if kind == project_colours.COLOURS:
            result.coloured += 1
        elif kind == project_colours.ONE:
            result.one += 1
        elif kind == project_colours.NONE:
            result.plain += 1
        else:
            result.unreadable += 1
    elif outcome.passed == "refused":
        result.access.add(outcome.path, outcome.problem, doing="reading a model file's colors")
    elif outcome.passed == "gone":
        result.gone += 1
    elif outcome.passed == "changed":
        result.changed += 1
    else:
        result.lost += 1
