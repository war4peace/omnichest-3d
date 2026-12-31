"""What is running, worked out once for every reader.

`snapshot` reads the eight job slots and the import tracker - objects in
memory, each swapped whole, so a read costs nothing and needs no lock -
and says, for each task running, what it is in words, its library, how
far it has got and how long the rest takes at its pace; for each slot
whose last job is over, how it ended; and which tasks are paused. Three
readers draw it: every page's top bar (an admin's and a viewer's), the
admin's panel, and the Windows helper's `GET /api/helper/v1/activity`.

The paused tasks are the one part the database holds - a library's
paused import, a library's paused thumbnails, the moves of packs to
another library that are paused, wait or are over - and with them each
library's label. They are read by `LibraryGlance`, a row per library at
most every thirty seconds and at once after a Pause or a Resume, so the
bar costs a page no query.

Kept free of the routes, so this module can be imported by the templates
that every route imports: a job's library is its own (`JobState.library`),
and the facts one job has are asked of its payload's class in
webui/job_payloads.py, which imports nothing of the WebUI's.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from omnichest3d import library_db, library_folders, pace
from omnichest3d.database_copies import DATABASE_COPY_ACTION
from omnichest3d.execution.library_changes import CHANGES_ACTION
from omnichest3d.execution.library_import import IMPORT_ACTION, PAUSED, RUNNING
from omnichest3d.execution.library_look import LOOK_ACTION
from omnichest3d.execution.night_checks import CHECKS_ACTION
from omnichest3d.report.render import format_duration_in_words
from omnichest3d.webui import cleanup, import_tabs, tool_warnings
from omnichest3d.webui.job_payloads import (
    CategoryMerge,
    CategoryRename,
    Forgetting,
    MovingPacks,
    Refreshing,
    ThumbnailPass,
    ThumbnailPasses,
)

logger = logging.getLogger(__name__)

#: Each slot by the name the Stop route knows it, and where the app keeps
#: it (webui/app.py).
SLOTS = (
    ("pipeline", "pipeline_jobs"),
    ("thumbnails", "thumbnail_backfill_jobs"),
    ("import", "import_jobs"),
    ("categories", "category_jobs"),
    ("print-archive", "print_archive_jobs"),
    ("database", "database_jobs"),
    ("looks", "look_jobs"),
    ("moves", "move_jobs"),
)

#: The slot nothing waits for: a look gives way (webui/library_looks.py).
LOOKS = "looks"

#: The slot of packs moved to another library (webui/pack_mover.py), and its
#: job. A move can last for days, so nothing that needs a quiet moment waits
#: for its end: the exchange of a pack does the waiting.
MOVES = "moves"
MOVE_ACTION = "pack_moving"

#: A category's new name, and several made one, in a slot of their own:
#: the pipeline's keeps Prepare's list, and the import's jobs are each one
#: library's.
CATEGORY_RENAME_ACTION = "category_renaming"
CATEGORY_MERGE_ACTION = "category_merging"

#: The bar shows this many tasks, and counts the rest as +N.
SHOWN = 3
#: How often the bar asks again: while something runs, and while nothing
#: does.
POLL_RUNNING, POLL_IDLE = 3, 30
#: How much of a finished job's result the panel quotes; its page has the rest.
#: A finished thumbnail backfill is quoted a line per library instead.
FINISHED_LINES = 4
#: Where a finished thumbnail backfill's report is: each library's tab
#: draws what it did there, behind its Thumbnails stage's (i)
#: (webui/stage_lines.py), and this opens the first library's.
THUMBNAIL_REPORT_PAGE = "/admin/libraries?library={id}"
#: A task's numbers before it has counted what there is to do: the first
#: of its details in the helper's tray.
COUNTING = "Counting what there is to do"


@dataclass(frozen=True)
class Kind:
    """One kind of job, as the three readers name it.

    `words` is the task in the panel, and `where` follows it when the
    task has a library: *Looking for junk* + * in Models*. `plain` is
    all a viewer reads: no library, no number."""

    label: str
    words: str
    plain: str
    page: str = "/admin/import"
    where: str = ""
    #: What it counts, *packs*; None for items of no one kind, "" for a
    #: job that counts nothing.
    unit: str | None = None
    #: Its button says Pause: the job is kept and goes on when resumed.
    pauses: bool = False


_LOOKED_OVER = "a library being checked"
_TIDIED = "a library being tidied"

#: Every job a route starts, by its action. tests/unit/test_activity.py
#: fails on an action a route starts that is not here.
KINDS: dict[str, Kind] = {
    # Each on its tab of the Import page (webui/import_tabs.py).
    "precheck": Kind("Prepare", "Preparing the downloads", "downloads being prepared", page=import_tabs.PREPARE),
    "run": Kind("Run", "Filing the downloads", "new packs being filed", page=import_tabs.RUN),
    "tidy": Kind("Tidy-up", "Tidying up the cut-off run", "the cut-off run being tidied up", page=import_tabs.RUN),
    "thumbnail_backfill": Kind(
        "Thumbnails",
        "Drawing thumbnails",
        "thumbnails being drawn",
        page="/admin/libraries?library={id}",
        where=" in {library}",
        unit="models",
        pauses=True,
    ),
    # On the Prints page.
    "print_archive_scan": Kind(
        "Print archive", "Reading the print archive", "the print archive being read", page="/prints"
    ),
    # A run's print files, read in the scan's slot.
    "print_archive_update": Kind(
        "Print archive",
        "Reading the print files of new packs",
        "the print files of new packs being read",
        page="/prints",
    ),
    DATABASE_COPY_ACTION: Kind(
        "Database backup", "Backing up the database", "the database being backed up", page="/admin/database", unit=""
    ),
    IMPORT_ACTION: Kind(
        "Adding",
        "Adding",
        "a library being added",
        page="/admin/libraries?library={id}",
        where=" {library}",
        unit="packs",
        pauses=True,
    ),
    "library_forgetting": Kind(
        "Forget", "Forgetting", _TIDIED, page="/admin/libraries?library={id}", where=" {library}", unit="packs"
    ),
    "gone_packs_forgetting": Kind(
        "Missing packs",
        "Forgetting the missing packs",
        _TIDIED,
        page="/admin/libraries/{id}/gone",
        where=" from {library}",
        unit="packs",
    ),
    "pack_renaming": Kind(
        "Rename", "Renaming packs", _TIDIED, page="/admin/libraries/{id}/names", where=" in {library}", unit="packs"
    ),
    # On the Categories page.
    CATEGORY_RENAME_ACTION: Kind(
        "Category",
        "Renaming a category",
        "a category being renamed",
        page="/admin/categories",
        unit="packs",
    ),
    CATEGORY_MERGE_ACTION: Kind(
        "Category",
        "Merging categories",
        "categories being merged",
        page="/admin/categories",
        unit="packs",
    ),
    # From the line, which goes on after a restart (webui/pack_mover.py).
    MOVE_ACTION: Kind(
        "Move", "Moving packs to another library", "packs being moved to another library", unit="packs", pauses=True
    ),
    # By themselves in a Docker install: after a start of the server
    # (webui/library_looks.py), and at their hours (webui/library_hours.py).
    LOOK_ACTION: Kind(
        "Full look",
        "Looking for changes",
        _LOOKED_OVER,
        page="/admin/libraries?library={id}",
        where=" in {library}",
        unit="packs",
    ),
    # And what changed in a library that is watched
    # (webui/library_watching.py).
    CHANGES_ACTION: Kind(
        "Changes",
        "Reading changes",
        "changes in a library being read",
        page="/admin/libraries?library={id}",
        where=" in {library}",
        unit="packs",
    ),
    CHECKS_ACTION: Kind(
        "Clean-up checks",
        "Running the clean-up checks",
        _LOOKED_OVER,
        page="/admin/libraries?library={id}",
        where=" in {library}",
        unit="checks",
    ),
    "models_checking": Kind(
        "Check", "Checking the models", _LOOKED_OVER, page="/admin/libraries?library={id}", where=" in {library}"
    ),
}


def _step_kinds() -> dict[str, Kind]:
    """Each clean-up step's look and action, in its declaration's words
    (webui/cleanup.py): a look checks the library over, an action tidies it.
    The two Duplicates steps share their jobs, so their rows."""
    kinds: dict[str, Kind] = {}
    for step in cleanup.STEPS:
        for action, words in step.jobs():
            plain = _LOOKED_OVER if action == step.look else _TIDIED
            kinds.setdefault(action, Kind(step.label, words.doing, plain, page=step.page, where=words.where))
    return kinds


KINDS.update(_step_kinds())


#: The same import, of a library added before: its refresh, *Refreshing
#: Models*.
REFRESHING = replace(KINDS[IMPORT_ACTION], label="Refreshing", words="Refreshing", plain="a library being refreshed")


def kind_of(slot: str, action: str) -> Kind:
    """A job's kind; one this table does not name is shown by its slot,
    never left out."""
    return KINDS.get(action) or Kind(slot.capitalize(), f"A job in the {slot} slot", "something being done")


def _kind(slot: str, job) -> Kind:
    """`job`'s kind, a library's refresh told from its first adding."""
    return REFRESHING if isinstance(job.payload, Refreshing) else kind_of(slot, job.action)


def _words(kind: Kind, library: str | None, payload: Any = None) -> str:
    if isinstance(payload, Forgetting) and payload.again and library:
        return f"Clearing “{library}” to read it again"
    if isinstance(payload, CategoryRename | CategoryMerge | MovingPacks):
        return payload.words
    return kind.words + (kind.where.format(library=f"“{library}”") if library and kind.where else "")


def words_of(slot: str, job) -> str:
    """What `job` does, as its row in the panel begins, its library left
    out: for a sentence about it (admin_common._busy_notice)."""
    return _words(_kind(slot, job), None, job.payload)


def move_words(packs: int, to: str) -> str:
    """*Moving 10 packs to “Models”*."""
    return f"Moving {'1 pack' if packs == 1 else f'{packs:,} packs'} to “{to}”"


def move_page(move_id: int) -> str:
    """The page of a move of packs to another library."""
    return f"/admin/packs/moves/{move_id}"


def _page(kind: Kind, folder_id: int | None, job) -> str:
    if isinstance(job.payload, MovingPacks):
        return move_page(job.payload.move_id)
    if "{id}" in kind.page:
        if folder_id is None:
            return "/admin/libraries"
        # A clean-up step's job goes to its step in Clean up this
        # library: the pairs' removal to the pairs' step.
        step = cleanup.step_of(job)
        return cleanup.wizard_url(folder_id, step.key) if step is not None else kind.page.format(id=folder_id)
    return kind.page


@dataclass(frozen=True)
class Task:
    """One task running."""

    slot: str
    kind: str
    label: str
    words: str
    plain: str
    library: str | None
    folder_id: int | None
    done: int | None
    total: int | None
    unit: str | None
    seconds_left: float | None
    page: str
    pauses: bool
    stopping: bool
    started_at: str
    #: How long the work its time left is taken over has gone on, for
    #: the words after it (pace.left_words); None where nothing says.
    paced_seconds: float | None = None
    #: Its share done where that is not its numbers': of packs moved to
    #: another library, by their size, since one can be a thousand times
    #: another.
    part: float | None = None
    #: The move of packs that it is, which has a Stop beside its Pause, and
    #: ends at once: the copy in hand is removed.
    move_id: int | None = None
    #: What it waits for, in the words that its own words end with.
    waits_for: str | None = None

    @property
    def left_words(self) -> str:
        """What follows its time left: *left*, and how it was worked out
        once it has gone on for half an hour (pace.left_words)."""
        return pace.left_words(self.paced_seconds)

    @property
    def share(self) -> float | None:
        """Its share done, 0 to 1; None while its total is not known."""
        if self.part is not None:
            return min(1.0, max(0.0, self.part))
        if not self.total or self.done is None:
            return None
        return min(1.0, max(0.0, self.done / self.total))

    @property
    def percent(self) -> str:
        """*25%*, or *…* while its total is not known. Never 100% before
        the last one is done."""
        share = self.share
        if share is None:
            return "…"
        whole = int(share * 100)
        return f"{99 if whole == 100 and self.done < self.total else whole}%"

    @property
    def numbers(self) -> str | None:
        """*6,812 of 11,231 packs*, or None while there is no total."""
        if not self.total or self.done is None:
            return None
        return f"{self.done:,} of {self.total:,}" + (f" {self.unit}" if self.unit else "")

    @property
    def time_left(self) -> str | None:
        """*2 hours, 10 minutes*, or None while saying it would be a guess -
        and once it is stopping, when it is not going on at all."""
        if self.seconds_left is None or self.stopping:
            return None
        return format_duration_in_words(self.seconds_left)

    @property
    def stopping_words(self) -> str | None:
        """*Pausing after the current one*, or None while it goes on."""
        if not self.stopping:
            return None
        doing = "Pausing" if self.pauses else "Stopping"
        return doing if self.move_id is not None else f"{doing} after the current one"

    @property
    def tray_line(self) -> str:
        """Its line in the helper's tray: *Drawing thumbnails in
        “Models”: 61%*, its words alone while its total is not known."""
        return self.words if self.share is None else f"{self.words}: {self.percent}"

    @property
    def tray_details(self) -> tuple[str, ...]:
        """What its line's submenu says in the tray: its numbers, its time
        left and what pace that is, and that it is stopping - the panel's
        words, a line each."""
        details = [self.numbers or COUNTING]
        if self.time_left:
            details.append(f"{self.time_left} {self.left_words}")
        if self.stopping_words:
            details.append(self.stopping_words)
        return tuple(details)

    @property
    def glance(self) -> str:
        """Its line in the tray's tooltip, short, so that three fit in the 127
        characters Windows gives one: *Thumbnails · Models 61%*."""
        return self.label if self.share is None else f"{self.label} {self.percent}"

    @property
    def plain_line(self) -> str:
        """A viewer's line in the tray: the plain phrase a viewer's bar
        shows, and its percentage - *Thumbnails being drawn: 61%*."""
        phrase = self.plain[:1].upper() + self.plain[1:]
        return phrase if self.share is None else f"{phrase}: {self.percent}"

    @property
    def stop_url(self) -> str:
        """Where its button posts. A library's thumbnails pause that
        library alone; the backfill goes on to the next."""
        if self.slot == "thumbnails" and self.folder_id is not None:
            return f"/admin/libraries/{self.folder_id}/thumbnails/hold"
        if self.move_id is not None:
            return f"{move_page(self.move_id)}/pause"
        return f"/admin/jobs/{self.slot}/cancel"

    @property
    def end_url(self) -> str | None:
        """Where the Stop beside its Pause posts, for a task that has
        both."""
        return f"{move_page(self.move_id)}/stop" if self.move_id is not None else None


@dataclass(frozen=True)
class Paused:
    """A task paused, waiting for Resume."""

    kind: str
    words: str
    library: str
    folder_id: int
    since: str | None
    resume_url: str
    #: Why the tool paused it, in a sentence; "" where an admin did.
    why: str = ""
    #: The move of packs that it is, which has a page, and a Stop beside its
    #: Resume.
    move_id: int | None = None

    @property
    def page(self) -> str | None:
        return move_page(self.move_id) if self.move_id is not None else None

    @property
    def end_url(self) -> str | None:
        return f"{move_page(self.move_id)}/stop" if self.move_id is not None else None


@dataclass(frozen=True)
class Finished:
    """A slot's last job, over."""

    slot: str
    kind: str
    words: str
    #: "finished", "stopped" or "failed".
    outcome: str
    at: str | None
    lines: tuple[str, ...]
    page: str
    #: Which job of the slot it was: when it started. *Dismiss* sends it
    #: back, so a press never hides a job that ended after the panel was
    #: drawn (`dismiss`).
    started_at: str = ""
    folder_id: int | None = None

    @property
    def tray_line(self) -> str:
        """Its line in the helper's tray: *Drawing thumbnails in “Models”
        failed*. The tray shows a failed one alone, as long as the bar's
        dot is red."""
        return f"{self.words} {self.outcome}"


@dataclass(frozen=True)
class Ready:
    """A library added with one press whose packs can be browsed now: a
    line kept in the database until an admin dismisses it, so a restart or
    the slot's next job does not take it away."""

    folder_id: int
    library: str
    packs: int
    models: int
    at: str

    @property
    def notice(self) -> str:
        """What a helper's notification says."""
        if not self.packs:
            return f"“{self.library}” is ready. The library is empty."
        packs = f"{self.packs:,} pack{'' if self.packs == 1 else 's'}"
        return f"“{self.library}” is ready: {packs}, {self.models:,} model{'' if self.models == 1 else 's'}."


@dataclass(frozen=True)
class Waiting:
    """A library in the line to be added (webui/library_line.py)."""

    folder_id: int
    library: str

    @property
    def words(self) -> str:
        return f"“{self.library}” waits to be added"

    @property
    def page(self) -> str:
        return f"/admin/libraries?library={self.folder_id}"

    @property
    def leave_url(self) -> str:
        return f"/admin/libraries/{self.folder_id}/line/leave"


@dataclass(frozen=True)
class WaitingMove:
    """A move of packs in the line of moves (webui/pack_mover.py)."""

    move_id: int
    words: str

    @property
    def page(self) -> str:
        return move_page(self.move_id)

    @property
    def leave_url(self) -> str:
        return f"{move_page(self.move_id)}/stop"


@dataclass(frozen=True)
class Activity:
    tasks: tuple[Task, ...] = ()
    paused: tuple[Paused, ...] = ()
    finished: tuple[Finished, ...] = ()
    ready: tuple[Ready, ...] = ()
    waiting: tuple[Waiting | WaitingMove, ...] = ()
    #: What holds every library alone, and what holds or reads any of
    #: them (LibraryLock.alone, in_use): why the bar greys out what it
    #: greys out (webui/greyed.py).
    alone: str | None = None
    in_use: str | None = None
    #: The mark of what moves to another library have changed in the lists
    #: so far (pack_mover.MovedPacks), for a page drawn before.
    packs_moved: str = ""

    @property
    def shown(self) -> tuple[Task, ...]:
        return self.tasks[:SHOWN]

    @property
    def more(self) -> int:
        return max(0, len(self.tasks) - SHOWN)

    @property
    def dot(self) -> str | None:
        """The control's dot: "failed" while a slot's last job failed -
        until that slot runs again, or the line is dismissed - else
        "paused" while a task is paused, else None. Nothing for a task
        that finished."""
        if any(one.outcome == "failed" for one in self.finished):
            return "failed"
        return "paused" if self.paused else None

    @property
    def poll(self) -> int:
        return POLL_RUNNING if self.tasks else POLL_IDLE


@dataclass(frozen=True)
class _Glanced:
    labels: dict[int, str]
    paused: tuple[Paused, ...]
    ready: tuple[Ready, ...] = ()
    waiting: tuple[Waiting, ...] = ()
    moves: tuple[WaitingMove, ...] = ()
    #: The moves that are over, until an admin dismisses each: with several in
    #: the line, a slot's last job would tell of the last one alone.
    moved: tuple[Finished, ...] = ()


class LibraryGlance:
    """Each library's label and its paused tasks, read from the database
    at most every TTL seconds, and at once after `forget()` - which every
    route that pauses or resumes calls - so the bar costs a page no
    query. A read that fails keeps what was read before."""

    TTL = 30.0

    def __init__(self, database_path: Path | None, clock=time.monotonic) -> None:
        self._database_path = database_path
        self._clock = clock
        self._lock = threading.Lock()
        self._read_at: float | None = None
        self._glanced = _Glanced({}, ())

    def forget(self) -> None:
        with self._lock:
            self._read_at = None

    def read(self) -> _Glanced:
        with self._lock:
            now = self._clock()
            if self._read_at is not None and now - self._read_at < self.TTL:
                return self._glanced
            if self._database_path is None:
                return self._glanced
            try:
                conn = library_db.connect(self._database_path)
                try:
                    self._glanced = _glance(conn)
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001 - a bar must not fail a page
                logger.exception("could not read the libraries for the progress control")
            self._read_at = now
            return self._glanced


def _glance(conn) -> _Glanced:
    labels: dict[int, str] = {}
    paused: list[Paused] = []
    for library in library_folders.folders(conn):
        labels[library.id] = library.label
        if library.set_aside_at is not None or library.forgotten_at is not None:
            continue
        latest = library_db.latest_import(conn, library.id)
        if latest is not None and latest["status"] == PAUSED:
            doing = "Refreshing" if library_db.an_import_has_finished(conn, library.id) else "Adding"
            paused.append(
                Paused(
                    IMPORT_ACTION,
                    f"{doing} “{library.label}” is paused",
                    library.label,
                    library.id,
                    latest["finished_at"] or latest["started_at"],
                    "/admin/libraries",
                )
            )
        if library.thumbnails_held_at is not None and latest is not None:
            paused.append(
                Paused(
                    "thumbnail_backfill",
                    f"Thumbnails in “{library.label}” are paused",
                    library.label,
                    library.id,
                    library.thumbnails_held_at,
                    f"/admin/libraries/{library.id}/thumbnails/start",
                )
            )
    ready = tuple(
        Ready(row["folder_id"], row["label"], row["packs"], row["models"], row["ready_at"])
        for row in library_db.libraries_ready(conn)
    )
    waiting = tuple(Waiting(one.folder_id, labels[one.folder_id]) for one in library_db.adding_line(conn))
    moves: list[WaitingMove] = []
    for move in library_db.pack_moves_in_line(conn):
        to = labels[move.to_folder_id]
        words = move_words(library_db.move_counts(conn, move.id).packs, to)
        if move.state != library_db.MOVE_PAUSED:
            moves.append(WaitingMove(move.id, words))
            continue
        paused.append(
            Paused(
                MOVE_ACTION,
                f"{words} is paused",
                to,
                move.to_folder_id,
                None,
                f"{move_page(move.id)}/resume",
                why=move.paused_for,
                move_id=move.id,
            )
        )
    moved = tuple(_finished_move(conn, move, labels) for move in library_db.results_of_moves(conn))
    return _Glanced(labels, tuple(paused), ready, waiting, tuple(moves), moved)


def _finished_move(conn, move: library_db.PackMove, labels: dict[int, str]) -> Finished:
    """A move that is over, as a slot's last job is listed."""
    counts = library_db.move_counts(conn, move.id)
    lines = [moved_words(counts)]
    if counts.packs > counts.moved:
        left = counts.packs - counts.moved
        lines.append(f"{left:,} {'pack was' if left == 1 else 'packs were'} not moved. The page of the move says why.")
    if counts.noted:
        lines.append(
            f"The old {'folder of 1 pack' if counts.noted == 1 else f'folders of {counts.noted:,} packs'} "
            "could not be deleted completely. The page of the move names the files."
        )
    return Finished(
        slot=MOVES,
        kind=MOVE_ACTION,
        words=move_words(counts.packs, labels[move.to_folder_id]),
        outcome="stopped" if move.state == library_db.MOVE_STOPPED else "finished",
        at=move.ended_at,
        lines=tuple(lines),
        page=move_page(move.id),
        # What Dismiss sends back; a job sends when it started.
        started_at=str(move.id),
    )


def moved_words(counts: library_db.MoveCounts) -> str:
    """*Moved 3 of 10 packs.*"""
    return f"Moved {counts.moved:,} of {counts.packs:,} {'pack' if counts.packs == 1 else 'packs'}."


def _seconds_since(moment: str | None) -> float | None:
    if not moment:
        return None
    try:
        return max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(moment)).total_seconds())
    except (ValueError, TypeError):
        return None


def _seconds_until(moment: str | None) -> float | None:
    if not moment:
        return None
    try:
        left = (datetime.fromisoformat(moment) - datetime.now(timezone.utc)).total_seconds()
    except ValueError:
        return None
    return max(0.0, left)


def _library(job, labels: dict[int, str]) -> tuple[int | None, str | None]:
    """The library `job` is for, and its name: the one it has now (the
    libraries' labels, read every thirty seconds), or the one it had when
    the job started, for a library no longer listed (a forget that
    removed it)."""
    library = job.library
    if library is None:
        return None, None
    return library.folder_id, labels.get(library.folder_id, library.label)


#: What an import's stage counts, where it is not packs: the stages after
#: Covers, Colours its `.3mf` files.
STAGE_UNITS = {"prints": "print files", "checks": "checks", "corrupted": "models", "colours": ".3mf files"}


#: The jobs that go through a library's stages, and where the app keeps
#: how far each is.
_TRACKERS = {
    IMPORT_ACTION: "import_tracker",
    LOOK_ACTION: "look_tracker",
    CHECKS_ACTION: "look_tracker",
    CHANGES_ACTION: "look_tracker",
}


def _task(slot: str, job, state, labels: dict[int, str]) -> Task:
    kind = _kind(slot, job)
    folder_id, library = _library(job, labels)
    words = _words(kind, library, job.payload)
    done = total = None
    seconds = paced = None
    unit = kind.unit
    tracker = getattr(state, _TRACKERS.get(job.action, ""), None)
    if tracker is not None:
        stage = next((one for one in tracker.stages() if one.status == RUNNING), None)
        if stage is not None:
            # A look's first stage is what the look is for, and the only
            # one of the checks, and of the changes, says what their words
            # say.
            if job.action == IMPORT_ACTION or (job.action == LOOK_ACTION and stage.key != "discover"):
                words = f"{words}: {stage.title.lower()}"
            total, done = stage.total, stage.completed
            seconds = tracker.seconds_left(stage.key)
            paced = tracker.ran_seconds(stage.key)
            unit = STAGE_UNITS.get(stage.key, unit)
    elif job.progress is not None and job.progress.total:
        total, done = job.progress.total, job.progress.completed
        seconds = _seconds_until(job.progress.finishes_at)
        # The job's own estimate is taken from its start.
        paced = _seconds_since(job.started_at)
        if seconds is None and not job.progress.own_time_left:
            seconds = job.seconds_left()
            paced = job.paced_seconds()
    move = job.payload if isinstance(job.payload, MovingPacks) else None
    part = None
    if move is not None:
        # The job counts bytes, which its share and its time left are of; its
        # numbers are the packs.
        part = done / total if total and done is not None else 0.0
        done, total = move.progress.settled, move.progress.packs
    return Task(
        slot=slot,
        kind=job.action,
        label=kind.label + (f" · {library}" if library else ""),
        words=words,
        plain=kind.plain,
        library=library,
        folder_id=folder_id,
        done=done,
        total=total or None,
        unit=unit,
        seconds_left=seconds,
        page=_page(kind, folder_id, job),
        pauses=kind.pauses and not (move is not None and move.ending.is_set()),
        # A library's Pause stops its thumbnails' pass, not the job: the
        # job's cancel stays clear, and the card went on saying Running
        # with its Pause and its time left.
        stopping=job.cancel_requested or (isinstance(job.payload, ThumbnailPass) and job.payload.pausing),
        started_at=job.started_at,
        paced_seconds=paced,
        part=part,
        move_id=move.move_id if move is not None else None,
    )


def _finished(slot: str, job, labels: dict[int, str]) -> Finished:
    kind = _kind(slot, job)
    folder_id, library = _library(job, labels)
    if job.status == "failed":
        outcome, text = "failed", job.error or ""
    else:
        outcome, text = ("stopped" if job.status == "cancelled" else "finished"), job.summary or ""
    # A pre-check's and a run's result is a report drawn as a page: its
    # page has it, and quoting its markup would say nothing.
    lines = () if text.lstrip().startswith("<") else tuple(line for line in text.splitlines() if line.strip())
    page = _page(kind, folder_id, job)
    if isinstance(job.payload, ThumbnailPasses) and job.status != "failed" and lines:
        # The backfill reports library by library, the first one's in full
        # before the next, so the first one's lines would be all the panel
        # quotes. So a line per library, and the link opens the tab of the
        # first library it drew.
        lines = (lines[0], *(" ".join(filter(None, (one.said, one.took))) for one in job.payload.passes))
        first = next((one.folder_id for one in job.payload.passes if one.folder_id is not None), None)
        page = THUMBNAIL_REPORT_PAGE.format(id=first) if first is not None else "/admin/libraries"
    else:
        lines = lines[:FINISHED_LINES]
    return Finished(
        slot=slot,
        kind=job.action,
        words=_words(kind, library, job.payload),
        outcome=outcome,
        at=job.finished_at,
        lines=lines,
        page=page,
        started_at=job.started_at,
        folder_id=folder_id,
    )


def _dismissed(state, slot: str, job) -> bool:
    """Whether an admin dismissed this job's line (`dismiss`)."""
    return getattr(state, "dismissed_jobs", {}).get(slot) == job.started_at


def dismiss(state, slot: str, started_at: str) -> None:
    """Take a finished job's line out of the panel for every admin, and
    with a failed one the red dot and the helpers' line. Only that job's:
    the slot's next is listed as any is, and a press on a line drawn
    before it hides nothing. The job stays its slot's last, so its page
    keeps its report. In memory, as the finished jobs are: a restart
    forgets both."""
    job = getattr(getattr(state, dict(SLOTS).get(slot, ""), None), "current", None)
    if job is not None and job.status != "running" and job.started_at == started_at:
        state.dismissed_jobs[slot] = started_at


def snapshot(state, glance: bool = True) -> Activity:
    """What is running now, from `state` - the app's state, holding the
    slots, the import tracker and the LibraryGlance. A slot that is not
    there is passed over, so a reader built before one exists draws the
    rest. `glance=False` leaves the paused tasks out and reads nothing
    from the database at all (a library is then named only by its job)."""
    glancer = getattr(state, "library_glance", None)
    glanced = glancer.read() if glance and glancer is not None else _Glanced({}, ())
    tasks: list[Task] = []
    finished: list[Finished] = []
    for slot, attribute in SLOTS:
        runner = getattr(state, attribute, None)
        job = getattr(runner, "current", None)
        if job is None:
            continue
        if job.status == "running":
            task = _task(slot, job, state, glanced.labels)
            gate = getattr(runner, "gate", None)
            waits_for = gate.closed_for if gate is not None else None
            # A look, for whatever has its library.
            waits_for = waits_for or getattr(job.payload, "waits_for", None)
            if job.action == IMPORT_ACTION and getattr(state.import_tracker, "share_away", ""):
                waits_for = "the folder of the library is not there"
            if waits_for is not None:
                task = replace(
                    task, words=f"{task.words} waits: {waits_for}", seconds_left=None, waits_for=waits_for
                )
            tasks.append(task)
        # A move that is over is the glance's, and one that ended with an
        # error is paused, with the error.
        elif slot != MOVES and not _dismissed(state, slot, job):
            finished.append(_finished(slot, job, glanced.labels))
    moving = {one.move_id for one in tasks if one.move_id is not None}
    finished.extend(one for one in glanced.moved if one.page not in {task.page for task in tasks})
    tasks.sort(key=lambda one: one.started_at)
    finished.sort(key=lambda one: one.at or "", reverse=True)
    # A library's thumbnails being drawn are not paused, whatever the
    # glance read before its Resume.
    drawing = {one.folder_id for one in tasks if one.slot == "thumbnails"}
    importing = {one.folder_id for one in tasks if one.kind == IMPORT_ACTION}
    paused = tuple(
        one
        for one in glanced.paused
        if not (one.kind == "thumbnail_backfill" and one.folder_id in drawing)
        and not (one.kind == IMPORT_ACTION and one.folder_id in importing)
        and not (one.move_id is not None and one.move_id in moving)
    )
    # Its adding's own line, finished, would say the same thing twice.
    ready = {one.folder_id for one in glanced.ready}
    finished = [
        one
        for one in finished
        if not (one.kind == IMPORT_ACTION and one.outcome == "finished" and one.folder_id in ready)
    ]
    lock = getattr(state, "library_lock", None)
    return Activity(
        tuple(tasks),
        paused,
        tuple(finished),
        ready=glanced.ready,
        # Its own adding, and a move, may have begun since the glance.
        waiting=(
            *(one for one in glanced.waiting if one.folder_id not in importing),
            *(one for one in glanced.moves if one.move_id not in moving),
        ),
        alone=lock.alone if lock is not None else None,
        in_use=lock.in_use if lock is not None else None,
        packs_moved=mover.moved.mark if (mover := getattr(state, "pack_mover", None)) is not None else "",
    )


def anything_running(state, *, besides: str | None = None) -> str | None:
    """What is running now, by its label, or None when nothing is: every
    slot but `besides`, the library lock's holders (a folder move, a
    pack's delete) and the Delete now queue. What a copy of the database
    with its pictures waits for, and a restore refuses over. Never a look,
    which lets either go first, nor a move of packs, which lets a backup go
    first and is stopped by a restore, as by a restart."""
    for slot, attribute in SLOTS:
        if slot in (besides, LOOKS, MOVES):
            continue
        job = getattr(getattr(state, attribute, None), "current", None)
        if job is not None and job.status == "running":
            return _kind(slot, job).label
    lock = getattr(state, "library_lock", None)
    holders = lock.holders() if lock is not None else []
    if holders:
        return holders[0][0]
    deletions = getattr(state, "download_deletions", None)
    if deletions is not None and deletions.busy:
        return "Delete now"
    return None


def running_stamp(state) -> str:
    """What is running, as a short stamp that changes when a task starts,
    ends, pauses or resumes - not as it goes on - and when one of the
    tool's warnings comes, changes or goes, and when a failed task's line
    is dismissed, which leaves the tray with it.

    The helper's held wait asks it every second, and answers at once when
    it differs from the one the helper last saw (routes_helper_api.wait),
    so the tray notices a task the moment it starts rather than at its
    next ask, 30 seconds apart while nothing runs, and a warning the
    moment the top bar shows it. Read from the slots and the warnings in
    memory, as `snapshot` reads them: no database, no lock but the list's
    own. Opaque to the helper, which only compares it."""
    running = []
    for slot, attribute in SLOTS:
        job = getattr(getattr(state, attribute, None), "current", None)
        if job is not None and job.status == "running":
            running.append(f"{slot}:{job.action}:{job.started_at}")
        elif job is not None and job.status == "failed" and _dismissed(state, slot, job):
            running.append(f"dismissed:{slot}:{job.started_at}")
    warned = tool_warnings.stamp(tool_warnings.of(state).listed())
    if warned:
        # Only with a warning, so the stamp of a server with none is the
        # one a helper from before this was last answered with.
        running.append("warnings:" + warned)
    return hashlib.sha256("|".join(running).encode()).hexdigest()[:16]


def as_json(activity: Activity, *, admin: bool) -> dict:
    """The helper's reading (`GET /api/helper/v1/activity`): the shape `GET
    /api/helper/v1/printers` has, `poll` the seconds until it asks again. A
    viewer's key gets each task's kind, its plain words and its share, and
    nothing paused or finished.

    The server writes every word the tray shows, as it writes the printers'
    lines, so wording changes need no new helper build: a task's `line`, its
    `details` and its `glance` for the tooltip, and a finished job's `line`;
    `page` is the page a line opens, a path on this server.

    `notices` are what a computer is told once, in a notification, with no
    mark on the icon: a library that is ready. Each stays listed until it is
    dismissed here; `key` tells one from another."""
    if not admin:
        return {
            "tasks": [
                {
                    "kind": one.kind,
                    "words": one.plain,
                    "share": _rounded(one.share),
                    "line": one.plain_line,
                    "glance": one.plain_line,
                }
                for one in activity.tasks
            ],
            "paused": [],
            "finished": [],
            "notices": [],
            "poll": activity.poll,
        }
    return {
        "tasks": [
            {
                "kind": one.kind,
                "label": one.label,
                "words": one.words,
                "library": one.library,
                "done": one.done,
                "total": one.total,
                "unit": one.unit,
                "share": _rounded(one.share),
                "time_left": one.time_left,
                "line": one.tray_line,
                "details": list(one.tray_details),
                "glance": one.glance,
                "page": one.page,
            }
            for one in activity.tasks
        ],
        "paused": [
            {"kind": one.kind, "words": one.words, "library": one.library, "since": one.since}
            for one in activity.paused
        ],
        "finished": [
            {
                "kind": one.kind,
                "words": one.words,
                "outcome": one.outcome,
                "at": one.at,
                "lines": list(one.lines),
                "line": one.tray_line,
                "page": one.page,
            }
            for one in activity.finished
        ],
        "notices": [
            {
                "key": f"ready:{one.folder_id}:{one.at}",
                "line": one.notice,
                "page": f"/admin/libraries?library={one.folder_id}",
            }
            for one in activity.ready
        ],
        "poll": activity.poll,
    }


def _rounded(share: float | None) -> float | None:
    return None if share is None else round(share, 3)


def labels(state) -> dict[int, str]:
    """Each library's name, as the progress control has it: read at most
    every thirty seconds, and at once after `changed`. The busy notice
    names a running job's library by it, so a library renamed while its
    job runs is called by its new name there as on its tabs."""
    glance = getattr(state, "library_glance", None)
    return glance.read().labels if glance is not None else {}


def changed(request) -> None:
    """A route paused or resumed something, or renamed a library: the
    bar's dot and the panel read the libraries again at their next draw,
    not in thirty seconds."""
    forget_glance(request.app.state)


def forget_glance(state) -> None:
    glance = getattr(state, "library_glance", None)
    if glance is not None:
        glance.forget()
