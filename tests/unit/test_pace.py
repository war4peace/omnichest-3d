"""A job's pace over its last half hour (omnichest3d/pace.py)."""

from __future__ import annotations

import pytest

from omnichest3d.pace import LEAST_ITEMS, TIME_LEFT_BASIS, WINDOW_SECONDS, RecentPace


def test_before_half_an_hour_the_pace_is_the_whole_jobs():
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    pace.count(100.0, 50)

    assert pace.seconds_per_unit(100.0, 50) == 2.0
    assert pace.seconds_left(100.0, 50, 150) == 200.0


def test_the_start_counts_too():
    """From when the job began, not its first count: what comes before
    the first item is time the rest pays as well."""
    pace = RecentPace(0.0, 0)

    assert pace.seconds_per_unit(40.0, 4) == 10.0


def test_large_models_drawn_alone_after_the_rest_are_said_within_half_an_hour():
    """Models, in small: two hours at one a second, four at a time, then
    the large models one at a time at one every 20 s. The average since
    the start says about 1.3 s each; the last half hour says 20."""
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    for second in range(1, 7201):
        pace.count(float(second), second)
    now, done = 7200.0, 7200
    for _ in range(120):  # forty minutes of large models
        now += 20.0
        done += 1
        pace.count(now, done)

    assert pace.seconds_per_unit(now, done) == pytest.approx(20.0)
    assert pace.seconds_left(now, done, done + 1000) == pytest.approx(20_000.0)


def test_half_an_hour_in_the_large_models_is_not_yet_all_theirs():
    """Ten minutes into them, the half hour holds twenty minutes of the
    fast ones: it says between the two, and comes to the large models'
    pace as the half hour passes."""
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    for second in range(1, 7201):
        pace.count(float(second), second)
    now, done = 7200.0, 7200
    for _ in range(30):  # ten minutes of large models
        now += 20.0
        done += 1
        pace.count(now, done)

    per_unit = pace.seconds_per_unit(now, done)
    assert 1.0 < per_unit < 20.0
    assert per_unit == pytest.approx(WINDOW_SECONDS / (1200 + 30), rel=0.01)


def test_items_slower_than_the_window_reach_back_to_the_last_ten():
    """A model that takes forty minutes to draw: no half hour holds ten
    of them, so the pace is the time the last ten took."""
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    for item in range(1, 13):
        pace.count(2400.0 * item, item)

    assert pace.seconds_per_unit(2400.0 * 12, 12) == pytest.approx(2400.0)


def test_a_stall_is_in_the_pace():
    """An hour with nothing finished, then one: the half hour holds the
    hour without any, and the time left says so."""
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    for second in range(1, 601):
        pace.count(float(second), second)
    pace.count(4200.0, 601)

    assert pace.seconds_per_unit(4200.0, 601) > 100.0


def test_a_count_that_goes_back_starts_again():
    pace = RecentPace(0.0, 0)
    pace.count(100.0, 100)
    pace.count(200.0, 10)

    assert pace.seconds_per_unit(300.0, 60) == 2.0


def test_nothing_finished_says_nothing():
    pace = RecentPace(0.0, 0)

    assert pace.seconds_per_unit(100.0, 0) is None
    assert pace.span(0.0, 5) is None  # no time gone
    pace.count(10.0, 10)
    assert pace.seconds_left(10.0, 10, 10) is None  # nothing left


def test_a_fast_count_keeps_a_half_hours_samples_at_most():
    """The Extensions step's look counts thousands of files a minute:
    one sample a second, and none older than the window needs."""
    pace = RecentPace(0.0, 0, least=LEAST_ITEMS)
    done = 0
    for tenth in range(1, 36_001):  # an hour, a count every tenth of a second
        done += 7
        pace.count(tenth / 10, done)

    assert len(pace._samples) <= WINDOW_SECONDS + 2
    assert pace.seconds_per_unit(3600.0, done) == pytest.approx(1 / 70, rel=0.01)


def test_a_time_left_says_how_far_back_its_pace_looks():
    """It used to say *left at this pace*, which did not say what the
    pace was taken over."""
    assert WINDOW_SECONDS == 30 * 60
    assert TIME_LEFT_BASIS == "left based on the last 30 minutes of work"
