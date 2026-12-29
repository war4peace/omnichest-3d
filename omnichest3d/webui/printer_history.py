"""Each printer's print history, read by itself.

WHEN. The server looks at a printer only while a page or a helper asks
(webui/printer_glance.py), and tells this of every fresh look. A history is
read

- when the printer **comes on**: it answers after it was off, for the first
  time since the server started or its address was changed, or after
  nobody had looked at it for a while, when a print may have come and gone
  unseen;
- when it **finishes a print**: one was under way and is not any more, or
  one that is over is not the one that was.

A print still under way is neither, whatever happened to the connection
meanwhile: nothing has ended, and the printer is busy. The end is read at
the look after the one that saw it, because Moonraker writes it down a
moment after Klipper says it.

A HISTORY THAT CANNOT BE READ is not asked for again at every look: every
ten minutes, or when the printer next comes on or finishes a print. Why is
kept, for its page to tell an admin.

WHILE A PRINTER IS READ IT IS NOT CHANGED. Nobody started the reading, so a
change waits for it (`held`), and is refused only when it goes on for longer than
anybody should wait.

What is remembered here is in memory: a restart forgets it, and the first
look after it reads every history again, which writes only what is new.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from omnichest3d.config import Config
from omnichest3d.execution.print_runs import read_printer_history
from omnichest3d.moonraker import PrinterStatus
from omnichest3d.webui.printer_glance import ACTIVE_STATES, Reading

logger = logging.getLogger(__name__)

#: Seconds without an answer after which a printer counts as come on. The
#: pages look every five and a helper every ten, so this is nobody looking.
OUT_OF_SIGHT = 600.0

#: Seconds before a history that could not be read is asked for again.
TRIED_AGAIN_AFTER = 600.0

#: Histories read at one moment. A shop's hundred printers are all first
#: seen together after a restart, and each answer is up to a few megabytes.
READ_AT_ONCE = 4

#: Seconds a change waits for a reading. Two real printers took 0.9 s and 1.3 s.
WAIT_FOR_A_READING = 5.0

#: What a change is told that waited in vain.
WAIT = "Its print history is being read. Try again in a moment."

#: A print that is over, in print_stats' words.
_OVER = frozenset({"complete", "cancelled", "error"})


@dataclass
class _Known:
    """What is remembered of one printer."""

    #: Its address and key: another of either is another printer.
    source: tuple[str, str | None]
    #: Its history is to be read: it came on, or finished a print.
    due: bool = True
    #: The last look that got an answer, and when; `off` when one since
    #: got none.
    status: PrinterStatus | None = None
    at: float = 0.0
    off: bool = False
    #: It is being read, or waits its turn.
    reading: bool = False
    #: Why it could not be read, and the moment it is tried again.
    trouble: str = ""
    not_before: float = 0.0


def _same_print(before: PrinterStatus, now: PrinterStatus) -> bool:
    """Whether the print under way then is under way still."""
    return (
        before.state in ACTIVE_STATES
        and now.state in ACTIVE_STATES
        and before.filename == now.filename
        and (now.print_seconds or 0) >= (before.print_seconds or 0)
    )


def _ended(before: PrinterStatus, now: PrinterStatus) -> bool:
    """Whether a print ended between two looks, neither far apart nor of
    one print under way."""
    if before.state in ACTIVE_STATES:
        return True
    return now.state in _OVER and (now.state, now.filename, now.print_seconds) != (
        before.state, before.filename, before.print_seconds
    )


class PrinterHistories:
    """The histories, each read when its printer is seen to have more of
    one. One per process, on app.state; safe from any thread."""

    def __init__(self, config: Config, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._known: dict[int, _Known] = {}
        self._waiting: deque[int] = deque()
        self._readers = 0
        self._being_read: dict[int, threading.Lock] = {}

    def seen(self, printer: dict, reading: Reading) -> None:
        """One fresh look at a printer (PrinterGlance's `on_reading`). An
        answer that is no use, such as a 401, tells no more of it than
        none does."""
        source, status, now = (printer["url"], printer["key"]), reading.status, self._clock()
        with self._lock:
            known = self._known.get(printer["id"])
            if known is None or known.source != source:
                # A reading of the address before is left to end by itself.
                known = self._known[printer["id"]] = _Known(source)
            if status is None:
                known.off = True
                return
            just_ended = False
            before = known.status
            if before is not None and not _same_print(before, status):
                if known.off or now - known.at > OUT_OF_SIGHT:
                    known.due, known.not_before = True, 0.0
                elif _ended(before, status):
                    known.due, known.not_before, just_ended = True, 0.0, True
            known.status, known.at, known.off = status, now, False
            if known.due and not just_ended and not known.reading and now >= known.not_before:
                known.reading = True
                self._waiting.append(printer["id"])
                if self._readers < READ_AT_ONCE:
                    self._readers += 1
                    # A daemon: a printer that died in the middle of its
                    # answer never holds up the server's stop.
                    threading.Thread(target=self._work, name="printer-history", daemon=True).start()

    def again(self, printer_id: int) -> None:
        """Reads it at the next look that gets an answer, whatever was seen
        before: a retired printer is in use again."""
        with self._lock:
            self._known.pop(printer_id, None)

    def trouble(self, printer_id: int, url: str | None, key: str | None) -> str:
        """Why the history of the printer at that address cannot be read,
        or "". One that is off is no trouble: it is read when it comes on."""
        with self._lock:
            known = self._known.get(printer_id)
            return known.trouble if known is not None and known.source == (url, key) and not known.off else ""

    @contextmanager
    def held(self, printer_ids: Iterable[int], wait: float | None = None) -> Iterator[bool]:
        """Keeps these printers' histories from being read meanwhile, once
        a reading under way has ended. False when one still goes on after
        `wait` seconds: nothing of them is to be changed."""
        until = time.monotonic() + (WAIT_FOR_A_READING if wait is None else wait)
        taken: list[threading.Lock] = []
        try:
            for printer_id in sorted(set(printer_ids)):
                lock = self._lock_of(printer_id)
                if not lock.acquire(timeout=max(0.0, until - time.monotonic())):
                    yield False
                    return
                taken.append(lock)
            yield True
        finally:
            for lock in taken:
                lock.release()

    def _lock_of(self, printer_id: int) -> threading.Lock:
        with self._lock:
            return self._being_read.setdefault(printer_id, threading.Lock())

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._waiting:
                    self._readers -= 1
                    return
                printer_id = self._waiting.popleft()
                known = self._known.get(printer_id)
            self._read(printer_id, known)

    def _read(self, printer_id: int, known: _Known | None) -> None:
        if known is None:  # in use again since, and not looked at yet
            return
        # What ends from here on is another reading's.
        with self._lock:
            known.due = False
        trouble = ""
        try:
            with self._lock_of(printer_id):
                outcome = read_printer_history(self._config, printer_id)
            trouble = outcome.trouble if outcome is not None else ""
        except Exception:
            logger.exception("reading the print history of printer %d failed", printer_id)
            trouble = "the server could not save it, and its log says why"
        with self._lock:
            known.reading, known.trouble = False, trouble
            if trouble:
                known.due, known.not_before = True, self._clock() + TRIED_AGAIN_AFTER
