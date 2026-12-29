"""Every monitored printer in one line each, for the helper's tray menu
(architecture.md, "Live status" and "The tray menu"), and the words the Printers page and that menu share.

The Printers page asks a printer only while somebody has the page open.
A helper's tray never closes, so the limits the page gets from being
closed are made here instead:

- ONE READING IS SHARED. Each printer has a lock, and a reading is kept
  for SHARED_FOR seconds, so any number of helpers cost one poll per
  printer in that time, never one each. The Pi Zero being polled is the
  one running the print.
- A PRINTER THAT GOT NOTHING USABLE IS LEFT ALONE FOR BACKED_OFF_FOR,
  like the page's panel: switched off, or answering wrongly (a key it now
  wants). Otherwise a printer that is off costs a 3 s timeout on every
  helper poll, all day.
- PRINTERS ARE ASKED TOGETHER, on threads of their own (ASKED_AT_ONCE), and an answer is not held up
  for the slow ones: `looks` waits as long as its caller says and gives the last look of a printer
  still being asked, or none. A printer that is off costs its timeout on one of those threads, never
  in front of the printers beside it: the Printers page asks for all its cards in one request, a
  hundred of them or three.
- NOTHING IS STORED. A reading lives in this process's memory for
  seconds, and a restart loses nothing worth keeping - the same rule as
  the page ("nothing the panel reads is written to the database"). Each
  fresh one is also shown to `on_reading`, which reads a printer's print
  history when it sees the printer come on or finish a print
  (webui/printer_history.py).

It reads through omnichest3d/moonraker.py and nothing else, so the path allow-list that exists
because a GET stopped a printer covers this too; the helper never talks to a printer itself ("The
decisions so far", 14).

A PRINT UNDER WAY IS NAMED FOR THE TRAY'S TOOLTIP TOO: `printing`, which puts the blue dot on the
helper's icon, and `glance`, "V-Core 3 500 · 43% · ETA {eta}", whose `{eta}` the helper fills with
`eta`, the finish in UTC, in the computer's own clock - the server keeps UTC, and the person reading
it may not. The ETA is reckoned as Home Assistant's Moonraker integration and Mainsail reckon it
(job_fraction, time_left), from the slicer's estimates in the file's header, read once a print
(moonraker.fetch_file_estimate).

A LINE OPENS THE PRINTER'S OWN FRONT PAGE, `web_url`, which is where
Mainsail or Fluidd lives: the stored address is the one a person opens
Mainsail at (architecture.md, "Reading a printer"). Only ever its root -
scheme, host and port, then `/` - because a plain GET to a path such as
/printer/emergency_stop stops the printer, and an address stored with a
path on it must not turn a click into that. The helper checks the same
thing again before it opens anything.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_for
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from omnichest3d import library_db, moonraker

logger = logging.getLogger(__name__)

#: Seconds one reading of a printer that answered is reused for. The page
#: polls every 5 s; a reading this old is as fresh as a panel's.
SHARED_FOR = 5.0

#: Seconds a printer that got nothing usable is left alone for - the
#: page's 60 s back-off, for the same reasons.
BACKED_OFF_FOR = 60.0

#: When a helper should ask again, in seconds, sent with every answer so
#: the server sets the pace and a change needs no helper update. Ten, not
#: the page's five: a tray menu is opened now and then, not watched, and
#: this runs for as long as the computer is on.
HELPER_POLL_SECONDS = 10

#: The same with no printer to report: a printer added later still shows
#: up within five minutes, and nothing is asked every ten seconds for an
#: empty list.
IDLE_POLL_SECONDS = 300

#: The most printers asked at one moment. A hundred that are off are asked
#: in four rounds of their 3 s timeout, behind whatever the page shows.
ASKED_AT_ONCE = 32

#: Seconds a look stands in for the next one while its printer is asked
#: again: longer than the back-off, so a printer that is off stays Off on
#: the page and is not "Asking…" once a minute, and short enough that a
#: page opened an hour later does not start with that hour's print.
LAST_LOOK_FOR = 2 * BACKED_OFF_FOR

#: How long an answer waits for the printers it asks, in seconds. The
#: cards: an answering printer takes 0.05 s to 0.24 s, and the next poll
#: brings the rest. One printer by itself, and the tray's menu: past the
#: 3 s a printer that is off costs, so the first answer is a whole one.
CARDS_WAIT = 1.0
WHOLE_WAIT = 4.0

#: print_stats.state in words. `complete` is "Finished" rather than
#: "Completed" on purpose: it describes the FILE, and the part is not
#: ours to judge.
STATE_WORDS = {
    "standby": "Idle",
    "printing": "Printing",
    "paused": "Paused",
    "complete": "Finished",
    "cancelled": "Canceled",
    "error": "Stopped with an error",
}

#: klippy_state, other than `ready`, as "Klipper is ...".
KLIPPY_WORDS = {
    "shutdown": "shut down",
    "error": "in an error state",
    "startup": "starting up",
    "disconnected": "not connected to Moonraker",
}

#: print_stats states in which a print is under way, so its progress means
#: something.
ACTIVE_STATES = frozenset({"printing", "paused"})


def state_words(state: str | None) -> str:
    """print_stats.state as the page and the menu show it."""
    return STATE_WORDS.get(state or "", (state or "unknown").capitalize())


def klippy_words(klippy_state: str) -> str:
    return KLIPPY_WORDS.get(klippy_state, klippy_state)


def why_not_monitored(printer: sqlite3.Row) -> str | None:
    """Why a printer has no live status, or None when it has one."""
    if printer["status"] != library_db.IN_USE:
        return "Retired. It is not contacted."
    if not printer["moonraker_url"]:
        return "No Moonraker address."
    if not printer["monitoring_enabled"]:
        return "Live status is off."
    return None


def summarize(status: moonraker.PrinterStatus) -> str:
    """One poll in one line: "Printing 83% · nozzle 215/215 °C · bed 60/60 °C".

    With Klipper anything but `ready` the print is not described at all,
    for the page's reason: print_stats then reports `standby`, which would
    read as a healthy idle printer. A heater shows its target only while
    it has one; an object the printer lacks (no heated bed) is left out.
    """
    if status.klippy_state != "ready":
        return f"Klipper is {klippy_words(status.klippy_state)}"
    words = state_words(status.state)
    if status.state in ACTIVE_STATES and status.progress is not None:
        words += f" {status.progress * 100:.0f}%"
    parts = [words]
    for label, heater in (("nozzle", status.extruder), ("bed", status.bed)):
        if heater is None or heater[0] is None:
            continue
        temperature, target = heater
        if target:
            parts.append(f"{label} {temperature:.0f}/{target:.0f} °C")
        else:
            parts.append(f"{label} {temperature:.0f} °C")
    return " · ".join(parts)


#: Where the tray's line names a print's finish: the helper puts the time
#: there, in the computer's own clock, as HH:mm on the day and DD-MMM,
#: HH:mm after it.
ETA_PLACEHOLDER = "{eta}"


def job_fraction(status: moonraker.PrinterStatus, estimate: moonraker.FileEstimate | None) -> float:
    """How far through its job a print is, as Home Assistant's Moonraker
    integration reckons it, "inline with Mainsail estimate" (its
    calculate_pct_job): the average of the slicer's progress and the
    filament used against the file's total - the first where the file
    has an estimated time, the second where it has a filament total - or
    the progress alone where it has neither. The progress is the
    slicer's own (display_status, from its M73 lines) where there is
    one, the file's otherwise."""
    progress = status.display_progress if status.display_progress is not None else status.progress
    progress = progress or 0.0
    parts: list[float] = []
    if estimate is not None and estimate.estimated_time:
        parts.append(progress)
    if estimate is not None and estimate.filament_total and status.filament_used is not None:
        parts.append(status.filament_used / estimate.filament_total)
    return sum(parts) / len(parts) if parts else progress


def time_left(status: moonraker.PrinterStatus, estimate: moonraker.FileEstimate | None) -> float | None:
    """Seconds until a print finishes, as the integration's calculate_eta
    has it: the time printed so far over the fraction done, less the time
    printed. None unless it is printing, has printed, and is part way: a
    paused print has no ETA, and none is guessed at 0%."""
    if status.klippy_state != "ready" or status.state != "printing":
        return None
    elapsed = status.print_seconds
    if not elapsed or elapsed <= 0:
        return None
    fraction = job_fraction(status, estimate)
    if fraction <= 0 or fraction >= 1:
        return None
    return elapsed / fraction - elapsed


def finish_at(now: datetime, seconds_left: float) -> datetime:
    """When it finishes, to the nearest minute, as the integration rounds."""
    return (now + timedelta(seconds=seconds_left + 30)).replace(second=0, microsecond=0)


def tray_glance(name: str, status: moonraker.PrinterStatus | None, *, with_eta: bool) -> str | None:
    """A print under way as the tray's tooltip names it: "V-Core 3 500 ·
    43% · ETA {eta}", or "V-Core 3 500 · paused at 43%". None for a
    printer with no print under way. The percentage is the one the
    menu's line and the Printers page show."""
    if status is None or status.klippy_state != "ready" or status.state not in ACTIVE_STATES:
        return None
    percent = f"{status.progress * 100:.0f}%" if status.progress is not None else ""
    if status.state == "paused":
        return f"{name} · paused at {percent}" if percent else f"{name} · paused"
    words = f"{name} · {percent or 'printing'}"
    if with_eta:
        words += f" · ETA {ETA_PLACEHOLDER}"
    return words


def _utc_words(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def web_address(moonraker_url: str) -> str | None:
    """The printer's front page: the stored address cut back to scheme,
    host and port, with `/` for its path. Never a path, a query or a user
    name and password - see the module docstring. None when there is no
    such page to offer."""
    try:
        parts = urllib.parse.urlsplit(moonraker_url)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parts.scheme}://{netloc}/"


@dataclass(frozen=True)
class Reading:
    """What one poll of one printer got.

    The WHOLE answer, not a summary of it. The Printers page needs the
    `PrinterStatus` - the file on the bed, how far along, what Klipper
    says - and the tray menu needs a line of words; both used to fetch
    separately, so a printer was asked once per open tab AND once per
    helper, with two back-offs that knew nothing about each other.
    `summarize` stays a pure formatter over this.
    """

    status: moonraker.PrinterStatus | None = None
    #: Nothing answered at all: switched off, unplugged, wrong address.
    unreachable: bool = False
    #: It answered, and not usefully - an HTTP status, or a key it now
    #: wants. The page shows the reason; the menu only says something is
    #: wrong.
    error: str = ""

    @property
    def online(self) -> bool:
        """Whether anything answered. An error is still an answer."""
        return not self.unreachable

    @property
    def summary(self) -> str:
        """The tray menu's line."""
        if self.unreachable:
            return "Offline"
        if self.status is None:
            return "Answered, but not usefully"
        return summarize(self.status)

    @property
    def keep_for(self) -> float:
        """How long this reading may be reused. A printer that got
        nothing usable is left alone for a minute, for the same reason
        the page's panel backs off."""
        return SHARED_FOR if self.status is not None else BACKED_OFF_FOR


@dataclass(frozen=True)
class Look:
    """A reading of one printer, and the slicer's estimate of the file it
    is printing, if it is."""

    reading: Reading
    estimate: moonraker.FileEstimate | None = None

    @property
    def seconds_left(self) -> float | None:
        return time_left(self.reading.status, self.estimate) if self.reading.status is not None else None


def _read(printer: dict) -> Reading:
    """One printer, asked now."""
    try:
        return Reading(status=moonraker.fetch_status(printer["url"], api_key=printer["key"]))
    except moonraker.MoonrakerUnreachable:
        return Reading(unreachable=True)
    except moonraker.MoonrakerError as e:
        return Reading(error=str(e))
    except Exception:
        # One answer holds every card, so a printer nobody foresaw costs
        # its own card and not the page. Logged once a back-off.
        logger.exception("reading the printer %s failed", printer["name"])
        return Reading(error="Its answer could not be read")


class PrinterGlance:
    """The shared, short-lived readings every consumer polls through.

    One per process, on app.state, like the relay. Safe from any thread:
    every caller is a sync route on anyio's thread pool.

    Every consumer comes through here: the tray menu's GET
    /api/helper/v1/printers, the Printers page's cards and a printer's own
    page (webui/routes_printers.py). When the page asked by itself, N open
    tabs were N polls of a Pi Zero that is also running the print, and a
    printer that is off parked a request thread for three seconds per tab.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        on_reading: Callable[[dict, Reading], None] | None = None,
    ):
        self._clock = clock
        #: Told of every fresh reading, with the printer it is of.
        self._on_reading = on_reading
        #: The time of day an ETA is counted from.
        self._wall = wall
        self._lock = threading.Lock()
        self._printer_locks: dict[int, threading.Lock] = {}
        # printer id -> ((url, key), expires at, reading). The address
        # and key are part of the entry, so an admin changing either is
        # never answered from a reading of the old one.
        self._readings: dict[int, tuple[tuple[str, str | None], float, Reading]] = {}
        # printer id -> ((url, key, file on the bed), its estimate): asked
        # once a print, since the file does not change under it. None for
        # a file Moonraker has no header for, which is not asked again
        # that print either.
        self._estimates: dict[int, tuple[tuple[str, str | None, str], moonraker.FileEstimate | None]] = {}
        # printer id -> ((url, key), good until, the last look), for a
        # caller that does not wait for the next one; and the one being
        # taken now, so a printer is asked once however many wait for it.
        self._last: dict[int, tuple[tuple[str, str | None], float, Look]] = {}
        self._asking: dict[int, tuple[tuple[str, str | None], Future[Look]]] = {}
        self._pool: ThreadPoolExecutor | None = None

    def looks(self, printers: Iterable[sqlite3.Row], *, wait: float) -> dict[int, Look | None]:
        """A look at each of `printers` that has live status, by its id:
        taken now where the last reading is old, all together, for at most
        `wait` seconds. One still being asked then gives its last look, or
        None when there was none; its answer is there for the next call."""
        watched = [
            {"id": p["id"], "name": p["name"], "url": p["moonraker_url"], "key": p["moonraker_key"]}
            for p in printers
            if why_not_monitored(p) is None
        ]
        asked = {p["id"]: self._ask(p) for p in watched}
        wait_for(asked.values(), timeout=wait)
        looks: dict[int, Look | None] = {}
        for p in watched:
            if asked[p["id"]].done():
                looks[p["id"]] = asked[p["id"]].result()
                continue
            with self._lock:
                source, until, last = self._last.get(p["id"], (None, 0.0, None))
            looks[p["id"]] = last if source == (p["url"], p["key"]) and until > self._clock() else None
        return looks

    def forget_all_but(self, printers: Iterable[sqlite3.Row]) -> None:
        """A printer deleted or switched off takes its readings with it.
        `printers` is every printer there is."""
        watched = {p["id"] for p in printers if why_not_monitored(p) is None}
        with self._lock:
            for kept in (self._readings, self._estimates, self._last):
                for printer_id in set(kept) - watched:
                    del kept[printer_id]

    def close(self) -> None:
        """The server is stopping: nothing waiting to be asked is asked."""
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def _ask(self, printer: dict) -> Future[Look]:
        """The look being taken of this printer, or one begun now."""
        source = (printer["url"], printer["key"])
        with self._lock:
            kept = self._asking.get(printer["id"])
            if kept is not None and kept[0] == source and not kept[1].done():
                return kept[1]
            # A reading still good needs no thread, and so no turn behind
            # the printers that are off.
            reading, last = self._readings.get(printer["id"]), self._last.get(printer["id"])
            if reading is not None and last is not None and reading[0] == last[0] == source:
                if reading[1] > self._clock() and last[2].reading is reading[2]:
                    done: Future[Look] = Future()
                    done.set_result(last[2])
                    return done
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=ASKED_AT_ONCE, thread_name_prefix="printer-glance")
            future = self._pool.submit(self._look, printer)
            self._asking[printer["id"]] = (source, future)
            return future

    def summaries(self, printers: list[sqlite3.Row]) -> list[dict]:
        """One entry per printer with live status, in the order given.
        `printers` is every printer there is."""
        return [entry for _, _, entry in self.watched(printers)]

    def watched(self, printers: list[sqlite3.Row]) -> list[tuple[sqlite3.Row, Look | None, dict]]:
        """Each printer with live status, the look its entry was written
        from, and that entry (summaries)."""
        self.forget_all_but(printers)
        looks = self.looks(printers, wait=WHOLE_WAIT)
        entries = []
        for p in printers:
            if p["id"] not in looks:
                continue
            look = looks[p["id"]]
            reading = look.reading if look is not None else None
            left = look.seconds_left if look is not None else None
            eta = _utc_words(self.finish(left)) if left is not None else None
            glance = tray_glance(p["name"], reading.status if reading else None, with_eta=eta is not None)
            entry = {
                "id": p["id"],
                "name": p["name"],
                "online": reading is not None and reading.online,
                "summary": reading.summary if reading is not None else "Asking…",
                "web_url": web_address(p["moonraker_url"]),
                "printing": glance is not None,
                "glance": glance,
                "eta": eta,
            }
            entries.append((p, look, entry))
        return entries

    def finish(self, seconds_left: float) -> datetime:
        """When a print with that long to go finishes."""
        return finish_at(self._wall(), seconds_left)

    def _look(self, printer: dict) -> Look:
        """One printer's reading, and the estimate of the file it is
        printing, if it is."""
        reading = self._reading(printer)
        look = Look(reading, self._estimate(printer, reading.status))
        with self._lock:
            self._last[printer["id"]] = ((printer["url"], printer["key"]), self._clock() + LAST_LOOK_FOR, look)
        return look

    def _estimate(
        self, printer: dict, status: moonraker.PrinterStatus | None
    ) -> moonraker.FileEstimate | None:
        """The slicer's estimate of the file on the bed: asked once a
        print, then kept, for the reason a reading is shared - the Pi Zero
        being asked is the one running the print. A printer that stopped
        answering is asked again next time; one that answered without a
        header is not, and the ETA counts from the progress alone."""
        if status is None or status.state not in ACTIVE_STATES or not status.filename:
            return None
        source = (printer["url"], printer["key"], status.filename)
        with self._lock_for(printer["id"]):
            with self._lock:
                kept = self._estimates.get(printer["id"])
            if kept is not None and kept[0] == source:
                return kept[1]
            try:
                estimate = moonraker.fetch_file_estimate(printer["url"], status.filename, api_key=printer["key"])
            except moonraker.MoonrakerUnreachable:
                return None
            except moonraker.MoonrakerError:
                estimate = None
            except Exception:  # as in _read: its own card, not the page
                logger.exception("reading the print file of %s failed", printer["name"])
                estimate = None
            with self._lock:
                self._estimates[printer["id"]] = (source, estimate)
            return estimate

    def look(self, printer: sqlite3.Row) -> Look | None:
        """One printer's look, waited for - the printer's own page and its
        (i). None when it has no live status, or is still being asked."""
        return self.looks([printer], wait=WHOLE_WAIT).get(printer["id"])

    def _reading(self, printer: dict) -> Reading:
        source = (printer["url"], printer["key"])
        # One poll of a printer at a time: a second caller asking while
        # the first is being answered waits for that answer and shares it.
        with self._lock_for(printer["id"]):
            with self._lock:
                kept = self._readings.get(printer["id"])
            if kept is not None and kept[0] == source and kept[1] > self._clock():
                return kept[2]
            reading = _read(printer)
            with self._lock:
                self._readings[printer["id"]] = (source, self._clock() + reading.keep_for, reading)
            if self._on_reading is not None:
                self._on_reading(printer, reading)
            return reading

    def _lock_for(self, printer_id: int) -> threading.Lock:
        with self._lock:
            return self._printer_locks.setdefault(printer_id, threading.Lock())
