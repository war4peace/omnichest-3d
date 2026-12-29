"""The Libraries page in a browser: what its 3-second poll draws - the
thumbnails' estimated completion in the reader's own time.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_import_review import _packs
from tests.unit.test_library_walks import _config
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.job_payloads import ThumbnailPass
from omnichest3d.webui.routes_admin_jobs import _LiveThumbnailProgress

sync_api = pytest.importorskip("playwright.sync_api")

STL_LIB = 1


@pytest.fixture
def backfill_page(tmp_path):
    """A library whose import handed its thumbnails to the backfill, and
    a backfill part way through a pass - a model every 4 s, 679,432 to
    go - held there until the test ends."""
    config = _config(tmp_path, "stl_lib")
    _packs(tmp_path / "stl_lib", {"Cat": ["Elf"]})
    reconcile_library(config, folder_id=None)
    import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, folder_id=STL_LIB
    )
    app = create_app(config)
    base, stop = _serve(config, app)
    jobs = app.state.thumbnail_backfill_jobs
    release = threading.Event()
    published = threading.Event()

    def part_way(cancel):
        # Rendering this library: one at a time, and only its own tab
        # draws the backfill's progress.
        jobs.attach_payload(ThumbnailPass(STL_LIB, "stl_lib"))
        progress = _LiveThumbnailProgress(jobs)
        ticks = iter([0.0])
        progress._rate._clock = lambda: next(ticks, 31_639 * 4.0)
        progress.scan_finished(711_071, 4)
        progress.unit_finished(31_638, 711_071, "elf.stl", 100, 16.0, True, "")
        published.set()
        release.wait(60)
        return "released"

    jobs.start("thumbnails", part_way)
    published.wait(5)
    yield base, jobs.current.progress.finishes_at
    release.set()
    stop()


def _local(iso: str, zone: str) -> str:
    """What base.html's moment() should write: "November 13th, 06:55
    local time", the year only when it is not this one."""
    moment = datetime.fromisoformat(iso).astimezone(ZoneInfo(zone))
    day = moment.day
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    year = "" if moment.year == datetime.now(ZoneInfo(zone)).year else f" {moment.year}"
    return f"{moment:%B} {day}{suffix}{year}, {moment:%H:%M} local time"


def test_the_estimated_completion_is_shown_in_local_time(browser, backfill_page):
    """The estimate's words: "5 days, 11 hours left based on the last 30
    minutes of work. Estimated completion: October 17th, 03:45 local
    time". The server sends the instant in UTC; this browser is in
    Bucharest."""
    base, finishes_at = backfill_page
    assert finishes_at is not None
    context = browser.new_context(viewport={"width": 1600, "height": 950}, timezone_id="Europe/Bucharest")
    page = context.new_page()
    login(page, base)
    page.goto(f"{base}/admin/libraries?library={STL_LIB}")

    # After the bar, as the Prepare tab's line draws it.
    expected = (
        "31 days, 10 hours left based on the last 30 minutes of work. "
        f"Estimated completion: {_local(finishes_at, 'Europe/Bucharest')}"
    )
    line = page.locator(".import-stage", has_text="Thumbnails").locator(".pipeline-after")
    line.locator("time[data-moment]").wait_for()

    assert line.inner_text() == expected

    # A poll whose estimate moved redraws the date (only what changed is
    # replaced, and an answer the same as what the page shows changes
    # nothing); the new one is written in local time too.
    later = (datetime.fromisoformat(finishes_at) + timedelta(days=1)).isoformat()

    def moved(route):
        answer = route.fetch()
        route.fulfill(response=answer, body=answer.text().replace(finishes_at, later))

    page.route(f"**/admin/libraries/status?library={STL_LIB}", moved)
    page.evaluate('() => { document.querySelector("time[data-moment]").drawnFirst = true; }')
    page.wait_for_function('() => !document.querySelector("time[data-moment]").drawnFirst', timeout=15000)
    zone = "Europe/Bucharest"
    assert line.inner_text() == expected.replace(_local(finishes_at, zone), _local(later, zone))
    assert page.evaluate("[1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 31].map(ordinal)") == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "23rd", "31st",
    ]
    context.close()


def test_a_finish_after_this_year_names_its_year(browser, backfill_page):
    base, _finishes_at = backfill_page
    context = browser.new_context(timezone_id="UTC")
    page = context.new_page()
    login(page, base)
    page.goto(f"{base}/admin/libraries?library={STL_LIB}")
    next_year = datetime.now(UTC).year + 1

    text = page.evaluate(f"moment(new Date('{next_year}-01-02T09:05:00Z'))")

    assert text == f"January 2nd {next_year}, 09:05 local time"
    context.close()
