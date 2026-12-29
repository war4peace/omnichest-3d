"""How long ago a moment was, as the Libraries page says it.

*just now* under a minute; then minutes up to 59, hours up to 23 and
days up to 59; then months; years from two years on. The server writes
the words, from its own clock and the stamp's, so the reader's clock
cannot make a check run in the future. Pointing at them shows the date
and time: base.html's script writes it in the account's date format and
the reader's time zone; without JavaScript the title stays in UTC, and
says so.
"""

from __future__ import annotations

from datetime import datetime, timezone

from markupsafe import Markup, escape


def now() -> datetime:
    """The server's clock, in UTC; tests set it."""
    return datetime.now(timezone.utc)


def moment(iso: str | None) -> datetime | None:
    """`iso` as a moment, None when it is not one. A time written without
    its zone is UTC, as every stamp the tool writes is."""
    if not iso:
        return None
    try:
        at = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _counted(count: int, unit: str) -> str:
    return f"{count} {unit}{'' if count == 1 else 's'} ago"


def words(iso: str | None, at: datetime | None = None) -> str:
    """How long before `at` (now, unless given) `iso` was: *just now*,
    *1 minute ago*, *5 hours ago*, *38 days ago*, *4 months ago*, *2 years
    ago*. "" for no moment. A moment ahead of the clock is *just now*."""
    then = moment(iso)
    if then is None:
        return ""
    seconds = max(0, int(((at or now()) - then).total_seconds()))
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if minutes < 1:
        return "just now"
    if hours < 1:
        return _counted(minutes, "minute")
    if days < 1:
        return _counted(hours, "hour")
    if days < 60:
        return _counted(days, "day")
    # A month is 30 days: 60 days are 2 months, and the months stop at 23,
    # so 24 months read *2 years ago*.
    if days < 730:
        return _counted(min(days // 30, 23), "month")
    return _counted(days // 365, "year")


def _utc(then: datetime) -> str:
    return then.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def ago(iso: str | None, *, label: str = "", also: str | None = None, also_label: str = "") -> Markup:
    """The words in a `<time>`, its title the date and time: `label`
    before it, and, for two moments said as one (*Checked and run*),
    `also_label` and the second. "" for no moment."""
    then = moment(iso)
    if then is None:
        return Markup("")
    second = moment(also)
    title = label + _utc(then) + (also_label + _utc(second) if second is not None else "")
    extra = ""
    if label:
        extra += f' data-title-label="{escape(label)}"'
    if second is not None:
        extra += f' data-also="{escape(also)}" data-also-label="{escape(also_label)}"'
    return Markup(
        f'<time datetime="{escape(iso)}" data-ago title="{escape(title)}"{extra}>{escape(words(iso))}</time>'
    )
