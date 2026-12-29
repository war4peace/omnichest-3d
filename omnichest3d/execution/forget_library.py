"""Forgetting a library: every row it holds taken out of the database, and
nothing taken off its share - for an admin who imported the wrong path, or
who is about to rework the share by hand and import it again.

A job in the import's slot, holding that library's lock, so it is one at
a time with imports. Its imports go first, with the moment it was
forgotten (library_db.mark_library_folder_forgotten), and then its packs,
a short transaction at a time (library_db.forget_next_packs): pages and
other writers wait milliseconds, never the minutes one transaction over a
million rows would hold the lock for. Each step is timed, and the next
one's size is set from it - measured, not guessed.

The checkpoint is its own, and apart. SQLite copies the write-ahead log
back into the database on whichever connection's commit first finds it
over a thousand pages, inside that COMMIT: measured on a library of 1.2
million files, a step whose statements took 0.04 s took 3.1 s to commit.
So the job turns that off on its own connection and checkpoints after each
step itself, PASSIVE, which blocks no writer: the time a step holds the
write lock is what sizes the next one, and what the summary calls the
longest transaction, and the checkpoints are counted apart.

A Stop or a restart cuts it off part-way, leaving the library forgotten
with fewer packs. Nothing resumes it by itself: forgetting is a person's
choice, and pressing it again finishes it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from omnichest3d import library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import look_records
from omnichest3d.execution.cut_off_run import packs_the_tidy_up_would_take

logger = logging.getLogger(__name__)

#: The job slot's action name, which the Libraries page tells a forget from
#: an import by.
FORGET_ACTION = "library_forgetting"

#: How long one step's transaction should hold the write lock, and the
#: bounds its size is kept within, in models and index rows. The first
#: step is a guess the second corrects.
TARGET_STEP_SECONDS = 0.1
FIRST_BUDGET = 2_000
MIN_BUDGET = 100
MAX_BUDGET = 50_000


class ForgetRefused(ValueError):
    """A library that may not be forgotten now, with the sentence why."""


def forget_refusal(
    conn, config: Config, library: library_folders.LibraryFolder | None, *, again: bool = False
) -> str | None:
    """Why `library` may not be forgotten now, or None. The default
    library is where a new pack goes, so another is chosen first, as
    Remove asks. And a library a cut-off run filed packs into while its
    tidy-up may still take them back: it finds them by their rows
    (cut_off_run.packs_the_tidy_up_would_take). The library
    lock - an import, a reconcile, a mover - is the job's own refusal.

    `again`: a first reading forgotten to be read again (the review's
    Refresh, after a cleanup on the share while the library waited for
    its review). Only a reading in review is; and the default library
    may be, since nothing can be filed into it while it waits (the gate
    is closed) and it is read again at once."""
    if library is None:
        return "There is no such library."
    if again:
        latest = library_db.latest_import(conn, library.id)
        if latest is None or latest["status"] != "review":
            return f"“{library.label}” is not waiting for its review: only a first reading is read again this way."
    default = library_folders.default_folder(conn, config)
    if not again and default is not None and default.id == library.id:
        return f"“{library.label}” is the default library: choose another one on the Settings page first."
    waiting = packs_the_tidy_up_would_take(config, conn, library.id)
    if waiting:
        count = len(waiting)
        return (
            f"A run a restart cut off half-made {count} pack{'' if count == 1 else 's'} in “{library.label}”, "
            f"which the tidy-up finds by {'its' if count == 1 else 'their'} row{'' if count == 1 else 's'}: "
            f"{', '.join(waiting[:3])}{', …' if count > 3 else ''}. "
            "The Import page's Run tab says what is left: forget the library once it is tidied up."
        )
    return None


@dataclass
class ForgetResult:
    folder_id: int
    label: str
    #: Packs in the library when the forget began.
    total: int = 0
    packs: int = 0
    models: int = 0
    files: int = 0
    imports: int = 0
    steps: int = 0
    #: The longest a step held the write lock.
    longest_seconds: float = 0.0
    #: The checkpoints after the steps, which hold no lock a writer waits on.
    checkpoint_seconds: float = 0.0
    longest_checkpoint_seconds: float = 0.0
    seconds: float = 0.0
    #: Packs still in the library when it stopped: 0 unless cut off.
    left: int = 0
    #: Taken off the list of libraries too: the review's "Wrong library" of
    #: one added on the page.
    removed: bool = False

    def summary(self) -> str:
        if self.left:
            return (
                f"Forgetting “{self.label}” stopped after {self.packs:,} of {self.total:,} packs: "
                f"{self.left:,} {'is' if self.left == 1 else 'are'} still in the database. "
                "Forget it again to finish. Nothing on the share was touched."
            )
        after = (
            "it is off the list of libraries" if self.removed else "import it again to bring it back"
        )
        return (
            f"Forgot “{self.label}”: {self.packs:,} pack{'' if self.packs == 1 else 's'}, "
            f"{self.models:,} model{'' if self.models == 1 else 's'} and {self.files:,} indexed "
            f"file{'' if self.files == 1 else 's'} are out of the database, with their marks, tags, covers "
            f"and thumbnails, and {self.imports} import{'' if self.imports == 1 else 's'}. "
            f"Nothing on the share was touched; {after}.\n"
            f"{self.steps:,} transaction{'' if self.steps == 1 else 's'} in {self.seconds:.1f} s, "
            f"the longest {self.longest_seconds:.2f} s; checkpoints {self.checkpoint_seconds:.1f} s in all."
        )


def next_budget(budget: int, step: library_db.ForgetStep) -> int:
    """The next step's size, from how long this one held the lock: its
    rate times TARGET_STEP_SECONDS, never more than double or less than
    half of this one, and within MIN_BUDGET and MAX_BUDGET."""
    if step.seconds <= 0:
        ideal = budget * 2
    else:
        ideal = max(1, step.rows) * TARGET_STEP_SECONDS / step.seconds
    return int(max(MIN_BUDGET, min(MAX_BUDGET, budget * 2, max(budget / 2, ideal))))


def forget_library(
    config: Config,
    folder_id: int,
    *,
    user_id: int | None = None,
    cancel: threading.Event | None = None,
    on_progress: Callable[[ForgetResult], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    remove: bool = False,
    again: bool = False,
) -> ForgetResult:
    """Forget library `folder_id`, or finish forgetting it. Refused with
    ForgetRefused, before anything goes, by forget_refusal's rules - asked
    again here, on the worker's own connection, since the page that offered
    the button was drawn a while ago. With `remove`, a library added on the
    page is taken off the list once nothing of it is left - the review's
    "Wrong library", since its path was the mistake; one from
    OMNICHEST_STL_OUT_PATH stays listed. `on_progress` is handed the result
    so far after every step."""
    started = clock()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        refusal = forget_refusal(conn, config, library, again=again)
        if refusal is not None:
            raise ForgetRefused(refusal)
        result = ForgetResult(folder_id, library.label, total=library_db.pack_count_in_library_folder(conn, folder_id))
        logger.info("forgetting the library %s (%s): %d pack(s)", library.label, library.path, result.total)
        result.imports = library_db.mark_library_folder_forgotten(conn, folder_id, user_id)
        if on_progress is not None:
            on_progress(result)
        # This connection's own, closed below: see the module docstring.
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        budget = FIRST_BUDGET
        while not is_cancelled(cancel):
            step = library_db.forget_next_packs(conn, folder_id, budget)
            if step is None:
                break
            result.steps += 1
            result.packs += step.packs
            result.models += step.models
            result.files += step.files
            result.longest_seconds = max(result.longest_seconds, step.seconds)
            budget = next_budget(budget, step)
            checkpoint_started = clock()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            checkpoint = clock() - checkpoint_started
            result.checkpoint_seconds += checkpoint
            result.longest_checkpoint_seconds = max(result.longest_checkpoint_seconds, checkpoint)
            if on_progress is not None:
                on_progress(result)
        result.left = library_db.pack_count_in_library_folder(conn, folder_id)
        if not result.left:
            # What every look found in it goes with its packs: what a Mac
            # left, its junk, archives, copies and pairs, folders one
            # level too deep and names Windows cannot open, and when its
            # extensions were looked at - every kind look_records lists.
            look_records.forget_every(config.config_path, folder_id)
        if remove and not result.left and library.origin == library_db.ORIGIN_PAGE:
            try:
                library_folders.remove(conn, config, library_folders.folder(conn, folder_id))
                result.removed = True
            except library_folders.LibraryRefused as exc:
                logger.warning("forgot the library %s but did not remove it: %s", library.label, exc)
        result.seconds = clock() - started
        logger.info(
            "%s the library %s: %d pack(s), %d model(s), %d indexed file(s), added %d time(s), in %d transaction(s), "
            "the longest %.3f s; checkpoints %.1f s, the longest %.3f s; %.1f s in all%s",
            "stopped forgetting" if result.left else "forgot",
            library.label, result.packs, result.models, result.files, result.imports, result.steps,
            result.longest_seconds, result.checkpoint_seconds, result.longest_checkpoint_seconds, result.seconds,
            f"; {result.left} pack(s) left" if result.left else "",
        )
        return result
    finally:
        conn.close()
