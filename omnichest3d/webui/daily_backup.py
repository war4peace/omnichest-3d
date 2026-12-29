"""The daily copy of the database, at an hour the admin sets, 04:00 by
default.

A thread started and stopped with the server, shaped like
webui/names_ahead.py: it wakes every minute, reads Admin -> Database's
two settings again - so a change needs no restart - and, once a day at
or after the hour on this server's clock, makes the copy as a job in the
`database` slot, as Back up now does (routes_admin_database.copy_job). A
server that was down at the hour makes it when it is next up that day.

**Once a day, whatever comes of it.** The day it was tried is written before
it starts, so a copy refused for room is not tried again every minute,
filling the log; the next is tomorrow's, or *Try again*
(`DailyBackup.try_again`), which makes the day's copy at once, in both
places, and leaves the hour's own to its hour. A copy of the library alone
is made whatever else runs - `VACUUM INTO` reads a consistent copy beside
any writer - while one with its pictures waits until nothing else runs, as
Back up now's does, but for an hour at most, the job's parts together
(WAIT). Past it, a part that still waits is recorded as not made, with what
was running, and the job ends: waiting on would hold the `database` slot,
and every day's copy after with it, for as long as a job of days runs.

**None is made when nothing changed**. The job first compares what the
database holds now with the digest the newest copy of the same parts carries
(database_copies.unchanged_copy); when they match it writes nothing and says
so. A sign-in, or a helper checking in, is no change. Back up now, and the
copy made before a restore, are always made: someone asked for them.

**And one in the external folder, right after**, when Admin -> Database's
*Also copy to the external folder* is on and a folder is set: in the same
job, at the same hour, holding the library alone or with its pictures by a
switch of its own. Each part looks for itself whether anything changed since
the newest copy in its own folder, and records what came of it under its own
keys (`external_backup_*`); the copy here failing does not stop the external
one, and an external folder that is not working is a failure recorded, not a
copy quietly left out.

**What came of it is kept in the library's `meta`**: the last copy made
(`daily_backup_done`, its moment and name), the last day nothing had changed
since a copy (`daily_backup_unchanged`, its moment and that copy's name) and
the last failure (`daily_backup_failed`, its moment and why), for the page
and for the top bar's warning (webui/warning_watch.py) - a backup failing in
silence is worse than none, because it is believed (architecture.md,
"Appdata retention"). A day with nothing changed counts as a copy made: a
quiet week is not an overdue one. So does a copy made since by *Back up now*
in the same place, holding at least what the daily one does
(`made_by_hand`).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from omnichest3d import database_copies, library_db, settings
from omnichest3d.config import Config
from omnichest3d.database_copies import DATABASE_COPY_ACTION, EXTERNAL, HERE, CopyRefused

logger = logging.getLogger(__name__)

EVERY = 60.0
#: Without a copy for this long, the top bar warns of it.
OVERDUE = timedelta(days=2)
#: The most the daily job waits, its parts together, for other jobs to
#: end before a copy with the pictures, in seconds. The first thumbnails
#: of a large library can take days.
WAIT = 3600.0

_TRIED = "daily_backup_tried"
_DONE = "daily_backup_done"
_UNCHANGED = "daily_backup_unchanged"
_FAILED = "daily_backup_failed"


@dataclass(frozen=True)
class _Keys:
    done: str
    unchanged: str
    failed: str
    #: The last copy Back up now made: when, and what it holds.
    by_hand: str


#: Where each place's daily copy records what came of it.
_KEYS = {
    HERE: _Keys(_DONE, _UNCHANGED, _FAILED, "daily_backup_by_hand"),
    EXTERNAL: _Keys(
        "external_backup_done", "external_backup_unchanged", "external_backup_failed", "external_backup_by_hand"
    ),
}
_LIBRARY, _WITH_PICTURES = "library", "pictures"
_THERE = {HERE: "", EXTERNAL: " in the external folder"}


@dataclass(frozen=True)
class DailyStatus:
    """What came of the daily copy, as the pages say it."""

    hour: int
    pictures: bool
    #: The last copy made: when (ISO, UTC) and its name.
    done_at: str | None = None
    done_name: str | None = None
    #: The last day nothing had changed since a copy, when it is newer
    #: than the last copy made: when, and that copy's name.
    unchanged_at: str | None = None
    unchanged_name: str | None = None
    #: When Back up now last made a copy holding as much as the daily one.
    by_hand_at: str | None = None
    #: The last failure, when it is newer than all of them.
    failed_at: str | None = None
    failed_why: str | None = None
    #: Its own switch: the external copy's (*Also copy to the external
    #: folder*), and a folder set; always on for the copy here.
    switched_on: bool = True

    @property
    def on(self) -> bool:
        return self.switched_on and self.hour != settings.BACKUP_OFF

    def overdue(self, now: datetime | None = None) -> bool:
        """Whether the top bar should warn of it: on, and the last try
        failed, or the last copy is older than OVERDUE. Never before the
        first copy has had its day."""
        if not self.on:
            return False
        if self.failed_at is not None:
            return True
        last = self.unchanged_at or self.done_at
        if last is None:
            return False
        last = max(last, self.by_hand_at or last)
        return (now or datetime.now(timezone.utc)) - datetime.fromisoformat(last) > OVERDUE


def status(conn) -> DailyStatus:
    """What came of the daily copy here."""
    return _status(conn, HERE, pictures=settings.saved_or_default(conn, settings.DAILY_COPY_PICTURES))


def external_status(conn, config: Config) -> DailyStatus | None:
    """What came of the daily copy in the external folder; None where no
    folder is set."""
    if config.external_backup_folder is None:
        return None
    return _status(
        conn,
        EXTERNAL,
        pictures=settings.saved_or_default(conn, settings.EXTERNAL_DAILY_PICTURES),
        switched_on=settings.saved_or_default(conn, settings.EXTERNAL_DAILY),
    )


def _status(conn, place: str, *, pictures: bool, switched_on: bool = True) -> DailyStatus:
    keys = _KEYS[place]
    hour = settings.saved_or_default(conn, settings.DATABASE_BACKUP_HOUR)
    done = _split(library_db.get_meta(conn, keys.done))
    unchanged = _split(library_db.get_meta(conn, keys.unchanged))
    failed = _split(library_db.get_meta(conn, keys.failed))
    if unchanged[0] is not None and done[0] is not None and unchanged[0] <= done[0]:
        unchanged = (None, None)
    by_hand_at, holds = _split(library_db.get_meta(conn, keys.by_hand))
    if pictures and holds != _WITH_PICTURES:
        by_hand_at = None
    last = max(unchanged[0] or done[0] or "", by_hand_at or "")
    if failed[0] is not None and failed[0] <= last:
        failed = (None, None)
    return DailyStatus(
        hour=hour,
        pictures=pictures,
        done_at=done[0],
        done_name=done[1],
        unchanged_at=unchanged[0],
        unchanged_name=unchanged[1],
        by_hand_at=by_hand_at,
        failed_at=failed[0],
        failed_why=failed[1],
        switched_on=switched_on,
    )


def made_by_hand(config: Config, place: str, *, with_pictures: bool) -> None:
    """Back up now made a copy in `place`."""
    conn = library_db.connect(config.database_path)
    try:
        holds = _WITH_PICTURES if with_pictures else _LIBRARY
        library_db.set_meta(conn, _KEYS[place].by_hand, f"{_now_utc()}|{holds}")
    finally:
        conn.close()


def _split(value: str | None) -> tuple[str | None, str | None]:
    if not value or "|" not in value:
        return None, None
    when, _, what = value.partition("|")
    return when, what


def _now_utc() -> str:
    """To the microsecond: a copy made in the second a failure was
    recorded must still read as after it."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class DailyBackup:
    """The thread. `copy` makes one copy and returns its summary, given
    whether to include the pictures, the job's stop signal, the place,
    and the `time.monotonic()` past which a copy with the pictures waits
    no longer; the app hands it routes_admin_database.copy_job."""

    def __init__(
        self,
        config: Config,
        jobs,
        copy: Callable[[bool, threading.Event, str, float], str],
        *,
        every: float = EVERY,
        clock: Callable[[], datetime] = datetime.now,
        wait: float = WAIT,
        recorded: Callable[[], None] = lambda: None,
    ) -> None:
        self._config = config
        self._jobs = jobs
        self._copy = copy
        self._every = every
        self._clock = clock
        self._wait = wait
        #: Told each time something is recorded: the top bar's warnings.
        self._recorded = recorded
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="daily-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def look(self) -> bool:
        """One look: whether it started today's copy."""
        now = self._clock()
        conn = library_db.connect(self._config.database_path)
        try:
            library_db.initialize_schema(conn)
            hour = settings.saved_or_default(conn, settings.DATABASE_BACKUP_HOUR)
            pictures, external = self._holds(conn)
            today = now.date().isoformat()
            if hour == settings.BACKUP_OFF or now.hour < hour or library_db.get_meta(conn, _TRIED) == today:
                return False
            current = self._jobs.current
            if current is not None and current.status == "running":
                return False  # Back up now's, most likely: the next minute
            library_db.set_meta(conn, _TRIED, today)
        finally:
            conn.close()
        started = self._jobs.start(DATABASE_COPY_ACTION, lambda cancel: self._made(pictures, cancel, external))
        if not started:
            if self._jobs.closed:
                self._forget_the_try()  # a restart is coming: the next server tries
                return False
            self._could_not_start(self._jobs.short_of_room() or "the backup could not start", external)
            return False
        logger.info("the daily backup of the database has started (%s)", "with pictures" if pictures else "the library")
        return True

    def try_again(self) -> str | None:
        """Make the daily copy now, in both places: why it did not start,
        or None. The day's own try is left as it was, so one tried again
        before the hour is still made at the hour."""
        current = self._jobs.current
        if current is not None and current.status == "running":
            return "A backup is already being made."
        conn = library_db.connect(self._config.database_path)
        try:
            hour = settings.saved_or_default(conn, settings.DATABASE_BACKUP_HOUR)
            pictures, external = self._holds(conn)
        finally:
            conn.close()
        if hour == settings.BACKUP_OFF:
            return "The daily backup is switched off."
        if self._jobs.start(DATABASE_COPY_ACTION, lambda cancel: self._made(pictures, cancel, external)):
            logger.info(
                "the daily backup of the database is tried again (%s)", "with pictures" if pictures else "the library"
            )
            return None
        why = self._jobs.short_of_room()
        if self._jobs.closed or why is None:
            return "A backup is already being made, or the server is about to restart."
        self._could_not_start(why, external)
        return why

    def _holds(self, conn) -> tuple[bool, bool | None]:
        """Whether the copy here holds the pictures, and the external
        one, None where none is made."""
        external = None
        if self._config.external_backup_folder is not None and settings.saved_or_default(conn, settings.EXTERNAL_DAILY):
            external = settings.saved_or_default(conn, settings.EXTERNAL_DAILY_PICTURES)
        return settings.saved_or_default(conn, settings.DAILY_COPY_PICTURES), external

    def _could_not_start(self, why: str, external: bool | None) -> None:
        self._record(_FAILED, why)
        if external is not None:
            self._record(_KEYS[EXTERNAL].failed, why)

    def _made(self, pictures: bool, cancel: threading.Event, external: bool | None = None) -> str:
        """The job: the copy here, then, when switched on, the one in the
        external folder (`external` saying whether it holds the
        pictures). One failing does not stop the other; the job fails
        when either did, saying why first - the page puts "The copy was
        not made:" before it - and then what was made."""
        wait_until = time.monotonic() + self._wait
        made: list[str] = []
        failures: list[str] = []
        parts = [(HERE, pictures)] + ([(EXTERNAL, external)] if external is not None else [])
        for place, with_pictures in parts:
            if cancel.is_set():
                break
            try:
                made.append(self._one(place, with_pictures, cancel, wait_until))
            except Exception as exc:  # noqa: BLE001 - recorded, said, and the next part still made
                if len(parts) == 1:
                    raise
                # Each reason names its folder already ("the external folder").
                failures.append(str(exc))
        if failures:
            raise CopyRefused(" ".join(failures + made))
        return " ".join(made)

    def _one(self, place: str, pictures: bool, cancel: threading.Event, wait_until: float) -> str:
        keys = _KEYS[place]
        if place == EXTERNAL:
            external = database_copies.external_state(self._config)
            if external is None or not external.ok:
                why = f"The external folder is not working: {external.why if external else 'none is set'}"
                self._record(keys.failed, why)
                raise CopyRefused(why)
        try:
            same = database_copies.unchanged_copy(self._config, with_pictures=pictures, place=place)
        except (sqlite3.Error, OSError):
            # Not knowing is no reason to go without a copy.
            logger.exception("could not tell whether the database changed since its newest backup")
            same = None
        if same is not None:
            if place == EXTERNAL:
                # The share may fill on a day no copy goes there; a copy
                # made says so itself (make_copy).
                database_copies.warn_if_external_room_is_short(self._config)
            self._record(keys.unchanged, same.name)
            logger.info(
                "the daily backup of the database%s was not made: nothing changed since %s", _THERE[place], same.name
            )
            return f"Nothing changed since {same.name}{_THERE[place]}: no backup was made."
        try:
            summary = self._copy(pictures, cancel, place, wait_until)
        except Exception as exc:
            self._record(keys.failed, str(exc))
            raise
        if cancel.is_set():
            self._record(keys.failed, summary)
        else:
            name = summary.removeprefix("Made ").split(",", 1)[0].removesuffix(_THERE[EXTERNAL])
            self._record(keys.done, name)
        return summary

    def _record(self, key: str, what: str) -> None:
        conn = library_db.connect(self._config.database_path)
        try:
            library_db.set_meta(conn, key, f"{_now_utc()}|{what}")
        finally:
            conn.close()
        if key in (_FAILED, _KEYS[EXTERNAL].failed):
            there = _THERE[EXTERNAL] if key != _FAILED else ""
            logger.warning("the daily backup of the database%s was not made: %s", there, what)
        self._recorded()

    def _forget_the_try(self) -> None:
        conn = library_db.connect(self._config.database_path)
        try:
            with conn:
                conn.execute("DELETE FROM main.meta WHERE key = ?", (_TRIED,))
        finally:
            conn.close()

    def _run(self) -> None:
        while not self._stop.wait(self._every):
            try:
                self.look()
            except Exception:
                logger.exception("the daily backup of the database could not be looked at")
