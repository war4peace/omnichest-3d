"""Spoolman's heartbeat, and the copy of what it last answered.

**The heartbeat** is a thread started and stopped with the server, shaped
like webui/daily_backup.py. It asks Spoolman's `/api/v1/health` when the
server starts and every 30 s after, all the time an address is set. It is
told the address in force (`follow`) rather than reading it: by the server
as it starts - Admin -> Settings' Spoolman address, else
`OMNICHEST_SPOOLMAN_URL` - and by Admin -> Settings whenever an admin
changes it, so a changed address takes effect at the next check and the
thread never opens the database. It is the one place that knows whether
Spoolman answers; later features ask it (`answering`, `stopped_at`) rather
than finding out for themselves.

**Two missed checks in a row**, a minute, count Spoolman as not answering.
Then the tool's warnings list (webui/tool_warnings.py) gets Spoolman's,
*Spoolman has not answered since 14:02.*, from the first of the two, and
the server log one line; when Spoolman answers again the warning goes and
the log gets one more. A single miss says nothing anywhere. A changed
address starts afresh: what was counted against the last one, its warning
and its copy go at once.

**The copy** is the last full read of Spoolman, kept with its time and its
address, and nothing else: in memory, so a restart drops it. A page reads
through `read`: it asks Spoolman and keeps the answer, or, when the read
fails, has the copy instead. While the heartbeat counts Spoolman as not
answering it does not ask at all, so the page shows the copy at once
rather than waiting out the 3 s timeout. A copy read from another address
is never shown.

**Dismissed**, its warning comes back once Spoolman answered and stopped
again, or a read needs Spoolman and gets no answer: a page's through
`read`, or a saved print's colours (execution/print_colours.py). The
checks alone do not bring it back.

Spoolman's warning links to the Filaments page, which says the same and
shows the copy.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from omnichest3d import needed, settings, spoolman
from omnichest3d.webui.tool_warnings import ToolWarning, Warnings

logger = logging.getLogger(__name__)

EVERY = 30.0
#: Missed checks in a row that count Spoolman as not answering.
MISSES = 2
HEALTH = f"{spoolman.API}/health"
KEY = needed.SPOOLMAN
#: Spoolman's warning's page.
PAGE = "/filaments"
WORDS = "Spoolman has not answered since"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def address_in_force(config, conn) -> str:
    """The Spoolman address in force: the one saved on Admin -> Settings,
    an empty one included, else `OMNICHEST_SPOOLMAN_URL`'s; "" for none."""
    return settings.current(settings.SPOOLMAN_URL, config, conn).value


@dataclass(frozen=True)
class Kept:
    """A read of Spoolman, as the copy keeps it."""

    address: str
    value: Any
    #: When it was read, in UTC.
    read_at: datetime


@dataclass(frozen=True)
class Reading:
    """What a read through the copy gives a page: this read's answer
    (`fresh`), else the copy, else nothing, with why it is not fresh."""

    kept: Kept | None
    fresh: bool
    problem: spoolman.SpoolmanError | None = None


class SpoolmanWatch:
    """The heartbeat, what it has found, and the copy."""

    def __init__(
        self,
        warnings: Warnings,
        *,
        every: float = EVERY,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._warnings = warnings
        self._every = every
        self._clock = clock
        self._lock = threading.Lock()
        #: The address what follows is about.
        self._address = ""
        self._misses = 0
        #: The first of the misses in a row.
        self._missed_at: datetime | None = None
        self._problem: spoolman.SpoolmanError | None = None
        self._kept: Kept | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- the thread ---------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="spoolman-heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            try:
                self.check()
            except Exception:  # noqa: BLE001 - never the server's
                logger.exception("Spoolman could not be checked")
            if self._stop.wait(self._every):
                return

    def check(self) -> None:
        """One check: whether Spoolman answers at the address followed."""
        with self._lock:
            address = self._address
        if not address:
            return
        try:
            spoolman.get(address, HEALTH)
        except spoolman.SpoolmanError as exc:
            self._missed(address, exc)
        else:
            self._answered(address)

    def follow(self, address: str) -> None:
        """The address in force from now on, "" for none. A changed one
        starts afresh."""
        with self._lock:
            if address == self._address:
                return
            # The first one followed, at the start, changes nothing.
            changed = bool(self._address)
            self._address = address
            self._misses = 0
            self._missed_at = None
            self._problem = None
            if self._kept is not None and self._kept.address != address:
                self._kept = None
        if changed or not address:
            self._warnings.take(KEY)

    def _missed(self, address: str, problem: spoolman.SpoolmanError) -> None:
        now = self._clock()
        with self._lock:
            if address != self._address:
                return  # changed while it was asked: the next check's
            self._misses += 1
            if self._missed_at is None:
                self._missed_at = now
            self._problem = problem
            since = self._missed_at
            raised = self._misses == MISSES
        if raised:
            self._warnings.put(ToolWarning(KEY, WORDS, PAGE, since=since.isoformat(timespec="seconds")))
            logger.warning(
                "Spoolman at %s has not answered since %s: %s",
                address,
                since.astimezone().strftime("%H:%M:%S"),
                problem,
            )

    def _answered(self, address: str) -> None:
        with self._lock:
            if address != self._address:
                return
            was_down = self._misses >= MISSES
            since = self._missed_at
            self._misses = 0
            self._missed_at = None
            self._problem = None
        # Always: one dismissed before a restart may have been mended since.
        self._warnings.take(KEY)
        if was_down:
            logger.info(
                "Spoolman at %s answers again; it had not answered since %s",
                address,
                since.astimezone().strftime("%H:%M:%S") if since else "the check before",
            )

    # --- what it has found --------------------------------------------------

    def stopped_at(self, address: str) -> datetime | None:
        """When Spoolman at `address` stopped answering, in UTC, while the
        heartbeat counts it as not answering; else None. An address the
        heartbeat has not checked yet counts as answering."""
        with self._lock:
            if address != self._address or self._misses < MISSES:
                return None
            return self._missed_at

    def answering(self, address: str) -> bool:
        return self.stopped_at(address) is None

    @property
    def address(self) -> str:
        """The address followed, "" for none: the one in force, which the
        Filaments page and its menu item read rather than the database."""
        with self._lock:
            return self._address

    def last_answered(self, address: str) -> bool:
        """Whether Spoolman at `address` answered the last check, or has
        not been checked yet: no miss since its last answer. The
        Filaments page's line says *Spoolman answers again.* only then,
        not while one miss has yet to become two."""
        with self._lock:
            return address == self._address and self._misses == 0

    # --- the copy -----------------------------------------------------------

    def keep(self, address: str, value: Any) -> Kept:
        kept = Kept(address, value, self._clock())
        with self._lock:
            self._kept = kept
        return kept

    def kept(self, address: str) -> Kept | None:
        """The copy, when it was read from `address`."""
        with self._lock:
            kept = self._kept
        return kept if kept is not None and kept.address == address else None

    def read(self, address: str, reader: Callable[[str], Any]) -> Reading:
        """`reader(address)`'s answer, kept as the copy; or, when
        Spoolman is counted as not answering, or this read fails, the
        copy, and why."""
        with self._lock:
            down = address == self._address and self._misses >= MISSES
            problem = self._problem
        if down:
            self._warnings.needed(KEY)
            return Reading(self.kept(address), fresh=False, problem=problem)
        try:
            value = reader(address)
        except spoolman.SpoolmanError as exc:
            self._warnings.needed(KEY)
            return Reading(self.kept(address), fresh=False, problem=exc)
        return Reading(self.keep(address, value), fresh=True)
