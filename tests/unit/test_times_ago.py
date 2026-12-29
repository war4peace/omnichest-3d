"""How long ago a moment was, as the Libraries page says it: *just now*
under a minute; then minutes up to 59, hours up to 23 and days up to 59;
then months; years from two years on."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from omnichest3d.webui import times_ago
from omnichest3d.webui.times_ago import ago, words

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def _before(**gone) -> str:
    return (NOW - timedelta(**gone)).isoformat()


@pytest.mark.parametrize(
    ("gone", "said"),
    [
        ({"seconds": 0}, "just now"),
        ({"seconds": 59}, "just now"),
        ({"seconds": 60}, "1 minute ago"),
        ({"minutes": 2}, "2 minutes ago"),
        ({"minutes": 59, "seconds": 59}, "59 minutes ago"),
        ({"hours": 1}, "1 hour ago"),
        ({"hours": 23, "minutes": 59}, "23 hours ago"),
        ({"days": 1}, "1 day ago"),
        ({"days": 38}, "38 days ago"),
        ({"days": 59, "hours": 23}, "59 days ago"),
        ({"days": 60}, "2 months ago"),
        ({"days": 364}, "12 months ago"),
        ({"days": 729}, "23 months ago"),
        ({"days": 730}, "2 years ago"),
        ({"days": 3 * 365}, "3 years ago"),
    ],
)
def test_each_count_goes_as_far_as_its_unit(gone, said):
    assert words(_before(**gone), NOW) == said


def test_a_moment_ahead_of_the_clock_is_just_now_and_no_moment_says_nothing():
    """The server's clock against its own stamps: a stamp a second ahead,
    written by another process, never reads *in 1 second*."""
    assert words((NOW + timedelta(seconds=30)).isoformat(), NOW) == "just now"
    assert words(None, NOW) == "" and words("", NOW) == "" and words("not a date", NOW) == ""
    # A stamp written without its zone is UTC.
    assert words("2026-12-11T11:00:00", NOW) == "1 hour ago"


def test_a_time_ago_carries_its_moment_and_says_it_under_the_pointer(monkeypatch):
    """The words are the server's; the title is the date and time, in UTC
    until the page's script writes it in the account's format."""
    monkeypatch.setattr(times_ago, "now", lambda: NOW)
    at = "2026-12-08T09:05:30+00:00"
    assert str(ago(at)) == f'<time datetime="{at}" data-ago title="2026-12-08 09:05 UTC">3 days ago</time>'
    assert str(ago(None)) == "" and str(ago("")) == ""
    # A moment in another zone is said in UTC.
    assert 'title="2026-12-08 07:05 UTC"' in str(ago("2026-12-08T09:05:30+02:00"))


def test_two_moments_said_as_one_carry_both(monkeypatch):
    monkeypatch.setattr(times_ago, "now", lambda: NOW)
    drawn = str(ago(_before(days=3), label="Checked ", also=_before(days=3, hours=-1), also_label=", run "))
    assert 'title="Checked 2026-12-08 12:00 UTC, run 2026-12-08 13:00 UTC"' in drawn
    assert 'data-title-label="Checked "' in drawn and 'data-also-label=", run "' in drawn
    assert drawn.endswith(">3 days ago</time>")


def test_the_page_s_script_keeps_the_words_and_writes_the_title():
    """base.html's script rewrites every other `<time datetime>`; a time ago
    keeps the server's words, and is shown at once, not hidden until the
    script runs."""
    root = Path(__file__).resolve().parents[2] / "omnichest3d" / "webui"
    script = (root / "templates" / "base.html").read_text(encoding="utf-8")
    assert "el.hasAttribute('data-ago')" in script and "el.title = (el.getAttribute('data-title-label')" in script
    css = (root / "static" / "style.css").read_text(encoding="utf-8")
    assert "time[data-ago] {\n  visibility: visible;\n}" in css
    assert css.index("time[data-ago] {") > css.index("time[datetime] {\n  visibility: hidden;")


def test_no_date_on_the_libraries_tab_is_written_as_a_date():
    """Every date on the Libraries page reads as a time ago: the tab's
    *Refreshed* or *Added*, *added* after the path, *Thumbnails are
    paused*, the Clean-up rows, the lists of what was skipped and of the
    models with no thumbnail, and Clean up this library's dates."""
    templates = Path(__file__).resolve().parents[2] / "omnichest3d" / "webui" / "templates"
    for name in (
        "partials/import_status.html",
        "partials/import_checks.html",
        "_check_dates.html",
        "_cleanup.html",
        "admin/import_cleanup.html",
        "admin/thumbnails_skipped.html",
        "admin/import_skipped.html",
    ):
        assert "<time " not in (templates / name).read_text(encoding="utf-8"), name
