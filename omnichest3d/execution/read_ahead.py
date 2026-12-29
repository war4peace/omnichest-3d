"""Pack folders read several at once, and handed back in order.

A walk of a library asked one folder at a time waits for the share at
every folder, and the share answers several at once faster: on Models
over NFS, 16 packs at once took 23 to 27 s for 150 packs where one at a
time took 57, and on Unraid itself about a third of the time. So the
folders are read ahead, and the walk's one thread takes each in its turn
and does the database's work, as it always did.

**In a process of its own.** Python runs one thread at a time, and a
thread reading folders the server remembers hardly waits for the share:
16 of them in the server made a page that takes 8.5 ms take 332. In a
process beside it they cost the pages nothing, and read as fast. One is
started for a walk and ended with it. It only looks: it opens no
database, and what it could not access comes back with its answer, for
the walk to log.

**In order, and the same.** An answer is what the work gives when it is
called here, so a walk finds what it found one at a time. A short list,
and 1 at once, are read here, with no process. So is the rest of a list
whose process dies, killed for memory or by a Restart.
"""

from __future__ import annotations

import logging
import multiprocessing
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Generic, TypeVar

from omnichest3d.priority import background_priority

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: A list shorter than this is read in the walk's own thread: starting the
#: process takes about as long as reading a few packs.
WORTH_A_PROCESS = 32

#: How many are asked for ahead of the one the walk takes next, for each
#: one read at once: enough that a reader finds its next one waiting.
AHEAD = 2


class ReadAhead(Generic[T]):
    """`work(*item)` for each of `items`, `at_once` at a time. The walk
    asks for them in order, `answer(0)`, `answer(1)`, and so on, and each
    is given, or raises, what the work did.

    `work` is a module's own function and an item its arguments, both sent
    to the other process. A context manager: what is still being read when
    the walk ends is dropped."""

    def __init__(self, work: Callable[..., T], items: Sequence[tuple], at_once: int) -> None:
        self._work = work
        self._items = items
        self._at_once = at_once
        self._process: multiprocessing.process.BaseProcess | None = None
        self._asks = self._answers = None
        #: The number of the next one to ask for.
        self._next = 0
        #: Those asked for before `ask_again` are dropped as they come in.
        self._round = 0
        self._here: dict[int, tuple[bool, object]] = {}

    def __enter__(self) -> ReadAhead[T]:
        if self._at_once > 1 and len(self._items) >= WORTH_A_PROCESS:
            self._start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._end()

    def _start(self) -> None:
        context = multiprocessing.get_context("spawn")
        theirs, self._asks = context.Pipe(duplex=False)
        self._answers, back = context.Pipe(duplex=False)
        self._process = context.Process(
            target=_read, args=(self._work, self._at_once, theirs, back), name="read-ahead", daemon=True
        )
        self._process.start()
        # Their ends are theirs alone, so that either side sees the other go.
        theirs.close()
        back.close()

    def _end(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        self._asks.close()
        self._answers.close()
        process.terminate()
        process.join()
        self._here.clear()

    def ask_again(self) -> None:
        """Drop what was read ahead and not taken yet, and read it again:
        something else has changed the library since."""
        self._round += 1
        self._here.clear()
        self._next = 0

    def answer(self, number: int) -> T:
        """What the work gives for item `number`: waited for, or done here
        where there is no process."""
        if self._process is not None:
            try:
                well, what = self._read_there(number)
            except (EOFError, OSError):
                logger.warning(
                    "the process reading pack folders ahead has ended; the rest are read one at a time"
                )
                self._end()
            else:
                if well:
                    return what
                raise what
        return self._work(*self._items[number])

    def _read_there(self, number: int) -> tuple[bool, object]:
        """What the process gave for item `number`: whether the work went
        well, and its answer or its error. EOFError or OSError when the
        process is gone."""
        # After ask_again, from the one in hand on.
        self._next = max(self._next, number)
        while number not in self._here:
            while self._next < min(len(self._items), number + self._at_once * AHEAD):
                self._asks.send((self._round, self._next, self._items[self._next]))
                self._next += 1
            answered_in, which, well, what = self._answers.recv()
            if answered_in == self._round:
                self._here[which] = (well, what)
        return self._here.pop(number)


def _read(work: Callable, at_once: int, asks, answers) -> None:
    """The process: reads what it is asked for, `at_once` at a time, until
    the walk closes its end."""
    sending = threading.Lock()

    def one(round_: int, number: int, item: tuple) -> None:
        try:
            well, what = True, work(*item)
        except OSError as exc:
            well, what = False, exc
        except Exception as exc:  # noqa: BLE001 - the walk's to raise, for this one alone
            # Said, not sent: not every exception can be made again there.
            well, what = False, RuntimeError(f"{type(exc).__name__}: {exc}")
        try:
            with sending:
                answers.send((round_, number, well, what))
        except OSError:
            pass  # the walk has ended

    with background_priority(), ThreadPoolExecutor(at_once) as readers:
        while True:
            try:
                asked = asks.recv()
            except (EOFError, OSError):
                # Whatever is still being read is for nobody.
                readers.shutdown(wait=False, cancel_futures=True)
                return
            readers.submit(one, *asked)
