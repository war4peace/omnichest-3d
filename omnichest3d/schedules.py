"""When a library's full look and its clean-up checks are due, by the
server's clock.

A turn is due once its hour has come and nothing has used that hour yet:
"at or after", so one that waits, for another library's look or a server
that was off, is taken later and not lost. Taken, the next is the
schedule's next (library_db.take_library_look)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from omnichest3d.library_db.schedules import DAILY, MONTHLY, NEVER, NIGHTLY, WEEKLY, LibrarySchedule

LOOK_CHOICES = {NEVER: "Never", DAILY: "Daily", WEEKLY: "Weekly", MONTHLY: "Monthly"}
CHECKS_CHOICES = {NEVER: "Never", NIGHTLY: "Every night"}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
#: The days every month has.
MONTHDAYS = range(1, 29)
HOURS = range(24)


def last_look_hour(schedule: LibrarySchedule, now: datetime) -> datetime | None:
    """The last time the full look's hour came, `now` or before it, both by
    the server's clock; None for never."""
    if schedule.look_every == NEVER:
        return None
    hour = now.replace(hour=schedule.look_hour, minute=0, second=0, microsecond=0)
    if schedule.look_every == DAILY:
        return hour if hour <= now else hour - timedelta(days=1)
    if schedule.look_every == WEEKLY:
        hour -= timedelta(days=(now.weekday() - schedule.look_weekday) % 7)
        return hour if hour <= now else hour - timedelta(days=7)
    hour = hour.replace(day=schedule.look_monthday)
    if hour <= now:
        return hour
    return (hour.replace(day=1) - timedelta(days=1)).replace(day=schedule.look_monthday)


def last_checks_hour(schedule: LibrarySchedule, now: datetime) -> datetime | None:
    """As last_look_hour, for the clean-up checks."""
    if schedule.checks_every == NEVER:
        return None
    hour = now.replace(hour=schedule.checks_hour, minute=0, second=0, microsecond=0)
    return hour if hour <= now else hour - timedelta(days=1)


def is_after(hour: datetime | None, since: str | None) -> bool:
    """Whether `hour`, by the server's clock, came after the moment
    `since`, as the database has it (ISO, UTC)."""
    if hour is None or since is None:
        return False
    return hour.astimezone(timezone.utc) > datetime.fromisoformat(since)


def look_words(schedule: LibrarySchedule) -> str:
    """*weekly, on Sunday at 02:00*, for the log."""
    if schedule.look_every == NEVER:
        return "never"
    on = {
        WEEKLY: f", on {WEEKDAYS[schedule.look_weekday]}",
        MONTHLY: f", on day {schedule.look_monthday}",
    }.get(schedule.look_every, "")
    return f"{schedule.look_every}{on} at {schedule.look_hour:02d}:00"


def checks_words(schedule: LibrarySchedule) -> str:
    return "never" if schedule.checks_every == NEVER else f"every night at {schedule.checks_hour:02d}:00"
