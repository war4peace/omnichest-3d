"""A library's growth: the totals saved once a day, the months worked
out from them, the bars they are drawn as, and the section on the
statistics page. What the pointer does is
tests/browser/test_library_statistics.py's."""

from __future__ import annotations

import re
import threading
from datetime import date
from itertools import pairwise

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_statistics import MB, _pack, _post
from tests.unit.test_library_walks import _config
from omnichest3d import database_copies, library_db, library_folders
from omnichest3d.library_db import statistics
from omnichest3d.library_db.statistics import FILE_KINDS, IMAGES, MODELS, Total
from omnichest3d.webui import library_statistics as page_of
from omnichest3d.webui import library_totals
from omnichest3d.webui.app import create_app
from omnichest3d.webui.charts import HEIGHT, MonthOf, Part, change_by_month
from omnichest3d.webui.library_totals import LibraryTotals


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def conn(config):
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    library_folders.sync(conn, config)
    yield conn
    conn.close()


def _indexed_once(conn) -> None:
    import_id = library_db.start_import(conn, "[]", None, 1)
    library_db.save_import(conn, import_id, "[]", status="finished", index_finished=True)


def _files(conn) -> list[tuple[str, int]]:
    """Each month saved, the start first, with how many files it ended with."""
    saved = statistics.saved_totals(conn, 1)
    return [(end.month, sum(end.kinds.values(), Total()).count) for end in (saved.start, *saved.months)]


def _statistics(conn, today: date):
    return page_of.library_statistics(conn, library_folders.folder(conn, 1), today)


# --- what is saved ---


def test_the_first_totals_are_what_every_later_change_counts_from(conn, config):
    _pack(conn, config, "Dragon", {"a.stl": 10, "b.jpg": 3})

    statistics.save_totals(conn, 1, date(2026, 1, 9))

    saved = statistics.saved_totals(conn, 1)
    assert saved.start.month == "2025-12" and [end.month for end in saved.months] == ["2026-01"]
    assert saved.start.kinds == saved.months[0].kinds == {
        **dict.fromkeys(FILE_KINDS, Total()), MODELS: Total(1, 10), IMAGES: Total(1, 3),
    }


def test_a_month_is_written_over_until_the_first_look_after_it(conn, config):
    statistics.save_totals(conn, 1, date(2026, 10, 9))
    _pack(conn, config, "One", {"a.stl": 10})
    statistics.save_totals(conn, 1, date(2026, 10, 10))
    assert _files(conn) == [("2026-09", 0), ("2026-10", 1)]

    # Filed on 31 October after that day's look: November's first finds it.
    _pack(conn, config, "Two", {"b.stl": 10})
    statistics.save_totals(conn, 1, date(2026, 11, 1))
    assert _files(conn) == [("2026-09", 0), ("2026-10", 2), ("2026-11", 2)]

    # And October is over.
    _pack(conn, config, "Three", {"c.stl": 10})
    statistics.save_totals(conn, 1, date(2026, 11, 2))
    assert _files(conn) == [("2026-09", 0), ("2026-10", 2), ("2026-11", 3)]


def test_months_the_server_was_off_changed_nothing(conn, config):
    statistics.save_totals(conn, 1, date(2026, 11, 20))
    _pack(conn, config, "One", {"a.stl": 10})

    statistics.save_totals(conn, 1, date(2027, 2, 3))

    assert _files(conn) == [("2026-10", 0), ("2026-11", 1), ("2026-12", 1), ("2027-01", 1), ("2027-02", 1)]


def _looks(conn, config, *looks: date) -> list[tuple[str, int]]:
    """A pack more before each look; the months saved after the last."""
    for look in looks:
        _pack(conn, config, f"Pack {len(library_db.list_packs(conn))}", {"a.stl": 10})
        statistics.save_totals(conn, 1, look)
    return _files(conn)


def test_a_look_with_the_clock_ahead_changes_nothing_once_it_is_right(conn, config):
    """Nothing was written until the real date reached the month it had
    been: four years, here."""
    before = (date(2026, 11, 20), date(2026, 12, 10))
    after = (date(2026, 12, 14), date(2027, 1, 2), date(2027, 2, 2), date(2027, 3, 2))
    _looks(conn, config, *before)

    statistics.save_totals(conn, 1, date(2030, 1, 5))
    assert _files(conn)[-1] == ("2030-01", 2)

    # As the same looks save it with no such day between them.
    assert _looks(conn, config, *after) == [
        ("2026-10", 1), ("2026-11", 2), ("2026-12", 4), ("2027-01", 5), ("2027-02", 6), ("2027-03", 6),
    ]
    assert _statistics(conn, date(2027, 3, 2)).growth_line == "March so far: no change"


def test_a_clock_set_back_writes_over_no_month(conn, config, caplog):
    saved = _looks(conn, config, date(2026, 10, 9), date(2026, 11, 9), date(2026, 12, 9))
    _pack(conn, config, "More", {"a.stl": 10})

    statistics.save_totals(conn, 1, date(2026, 10, 20))
    assert _files(conn) == saved
    assert "the server's clock is behind, or was ahead" in caplog.text


def test_a_clock_set_back_before_the_counting_keeps_its_start(conn, config):
    """A host with no clock of its own starts in 1970. Here the library
    has not changed since the counting started, so its months are equal."""
    statistics.save_totals(conn, 1, date(2026, 12, 9))
    started, saved = statistics.saved_totals(conn, 1).started_at, _files(conn)

    statistics.save_totals(conn, 1, date(1970, 1, 1))

    assert (statistics.saved_totals(conn, 1).started_at, _files(conn)) == (started, saved)


def test_a_library_forgotten_starts_counting_again(conn, config):
    _pack(conn, config, "One", {"a.stl": 10})
    statistics.save_totals(conn, 1, date(2026, 10, 9))

    library_db.mark_library_folder_forgotten(conn, 1, None)

    assert statistics.saved_totals(conn, 1) is None
    statistics.save_totals(conn, 1, date(2026, 12, 12))
    assert _files(conn) == [("2026-11", 1), ("2026-12", 1)]


def test_totals_saved_again_unchanged_are_no_change_to_the_database(conn, config):
    """Or the daily copy, which is skipped when nothing changed, never
    would be."""
    _pack(conn, config, "One", {"a.stl": 10})
    statistics.save_totals(conn, 1, date(2026, 12, 12))
    before = database_copies.content_digest(conn)

    statistics.save_totals(conn, 1, date(2026, 12, 13))

    assert database_copies.content_digest(conn) == before


# --- when ---


def test_counting_starts_when_the_first_index_finishes_and_is_once_a_day(conn, config):
    day = [date(2026, 12, 12)]
    totals = LibraryTotals(config, today=lambda: day[0])
    _pack(conn, config, "One", {"a.stl": 10})
    library_db.start_import(conn, "[]", None, 1)
    assert totals.look() == [] and statistics.saved_totals(conn, 1) is None

    _indexed_once(conn)
    assert totals.look() == [1]  # the same day: it does not wait for the next
    _pack(conn, config, "Two", {"b.stl": 10})
    assert totals.look() == [] and _files(conn)[-1] == ("2026-12", 1)

    day[0] = date(2026, 12, 13)
    assert totals.look() == [1] and _files(conn)[-1] == ("2026-12", 2)


def test_a_look_that_failed_is_made_again(conn, config, monkeypatch):
    totals = LibraryTotals(config, today=lambda: date(2026, 12, 12))
    _indexed_once(conn)
    totals.look()
    tomorrow = LibraryTotals(config, today=lambda: date(2026, 12, 13))
    with monkeypatch.context() as m:
        m.setattr(statistics, "save_totals", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            tomorrow.look()

    assert tomorrow.look() == [1]


def test_the_server_looks_as_it_starts(config, monkeypatch):
    looked = threading.Event()
    monkeypatch.setattr(library_totals.LibraryTotals, "look", lambda self: looked.set())

    with TestClient(create_app(config)):
        assert looked.wait(10)


# --- the bars ---


def _month(month: str, *changes: int, **more) -> MonthOf:
    """A month that changed by so many files of each part."""
    parts = tuple(Part(f"part {i}", change, change * MB, i) for i, change in enumerate(changes, 1))
    return MonthOf(month, parts, count=1000, size=1000 * MB, **more)


def test_what_came_is_stacked_above_zero_and_what_went_below():
    bars = change_by_month([_month("2026-10", 60, -20, 40, -30), _month("2026-11", 0, 0, 0, 0)]).by_count

    assert [line.text for line in bars.lines] == ["−50", "0", "+50", "+100"]
    assert bars.zero == bars.lines[1].y
    first, second, below, under = bars.bars
    assert [bar.colour for bar in bars.bars] == [1, 3, 2, 4]
    # Each from where the one before it ends, two apart, and the last to
    # where its number says: 100 above zero, 50 below.
    assert first.y + first.height == pytest.approx(bars.zero, abs=0.02)
    assert second.y == bars.lines[3].y and second.y + second.height == pytest.approx(first.y - 2, abs=0.02)
    assert below.y == bars.zero and under.y == pytest.approx(below.y + below.height + 2, abs=0.02)
    assert under.y + under.height == pytest.approx(bars.lines[0].y, abs=0.02)
    # The net change stands over the bar, and a month of none says 0.
    assert [(change.text, change.y < second.y) for change in bars.changes] == [("+50", True), ("0", False)]


def test_a_months_number_stands_under_its_bar_when_more_went_than_came():
    bars = change_by_month([_month("2026-10", 10, -60)]).by_count

    (change,) = bars.changes
    assert change.text == "−50"
    assert max(bar.y + bar.height for bar in bars.bars) < change.y < bars.names[0].y - 10 < HEIGHT


def test_few_months_make_wide_bars_and_many_take_their_share():
    few, many = change_by_month([_month("2026-10", 1)] * 3), change_by_month([_month("2026-10", 1)] * 40)

    assert few.by_count.bars[0].width == 150
    assert many.by_count.bars[0].width == pytest.approx(0.6 * many.by_count.columns[0].width, abs=0.02)


@pytest.mark.parametrize("change, scale", [
    # Whole files, however few.
    (1, ["0", "+1"]), (3, ["0", "+1", "+2", "+3"]), (12, ["0", "+5", "+10", "+15"]),
    (12_000, ["0", "+2,500", "+5,000", "+7,500", "+10,000", "+12,500"]),
    (-93_562, ["−100K", "−80K", "−60K", "−40K", "−20K", "0"]),
])
def test_the_scale_goes_in_round_steps(change, scale):
    assert [line.text for line in change_by_month([_month("2026-10", change)]).by_count.lines] == scale


def test_a_chart_by_space_says_its_sizes():
    chart = change_by_month([_month("2026-10", 1700, approximate=True)]).by_space

    assert chart.lines[-1].text == "+2.00 GB" and chart.changes[0].text == "≈ +1.70 GB"
    assert chart.rows[0].total == "1.00 GB"


@pytest.mark.parametrize("months, names, written", [
    (3, ["Nov 2025", "Dec", "Jan 2026"], True),
    (12, ["Nov 2025", "Dec", "Jan 2026", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct"], True),
    (40, ["Jan 2026", "Apr", "Jul", "Oct", "Jan 2027", "Apr", "Jul", "Oct",
          "Jan 2028", "Apr", "Jul", "Oct", "Jan 2029"], False),
    (120, [f"Jan {year}" for year in range(2026, 2036)], False),
])
def test_the_months_are_named_where_there_is_room(months, names, written):
    start = 2025 * 12 + 10
    chart = change_by_month([_month(f"{n // 12}-{n % 12 + 1:02d}", 1) for n in range(start, start + months)]).by_count

    assert [name.text for name in chart.names] == names
    assert all(b.x - a.x >= 46 for a, b in pairwise(chart.names))
    assert bool(chart.changes) is written


def test_numbers_too_long_for_their_months_are_left_to_the_table():
    chart = change_by_month([_month(f"2026-{n:02d}", -1_006_118, approximate=True) for n in range(1, 13)])

    assert chart.by_count.changes == () and chart.by_count.rows[0].change == "≈ −1,006,118"
    assert len(chart.by_space.changes) == 12  # ≈ −1.01 TB


def test_the_table_says_every_month_the_newest_first():
    chart = change_by_month([
        _month("2026-11", 1200, -1, approximate=True), _month("2026-12", 0, -3, so_far=True),
    ]).by_count

    assert [(row.name, row.changes, row.change, row.total) for row in chart.rows] == [
        ("December 2026 so far", ("0", "−3"), "−3", "1,000"),
        ("November 2026", ("+1,200", "−1"), "≈ +1,199", "1,000"),
    ]
    # And a month's place in the chart names its row.
    assert [column.row for column in chart.columns] == [1, 0]


# --- the section ---


def test_the_months_are_the_differences_of_the_totals_and_the_last_is_now(conn, config):
    _pack(conn, config, "One", {"a.stl": 4 * MB, "b.jpg": MB})
    statistics.save_totals(conn, 1, date(2026, 10, 9))
    _pack(conn, config, "Two", {"c.stl": 6 * MB})
    statistics.save_totals(conn, 1, date(2026, 11, 1))
    _pack(conn, config, "Three", {"d.stl": 9 * MB, "e.gcode": MB})

    # Three's files are in no total saved yet.
    stats = _statistics(conn, date(2026, 11, 20))

    assert stats.growth_line == "November so far: +2 files, +10.0 MB"
    assert (stats.growth.start_files, stats.growth.start_size, stats.growth.approximate) == (2, "5.00 MB", False)
    assert [(row.name, row.changes, row.total) for row in stats.growth.chart.by_count.rows] == [
        ("November 2026 so far", ("+1", "0", "+1", "0"), "5"),
        ("October 2026", ("+1", "0", "0", "0"), "3"),
    ]
    assert stats.growth.chart.by_space.rows[1].change == "+6.00 MB"


def test_a_month_not_saved_yet_is_drawn(conn, config):
    """In the minute after a month starts, and where the save failed."""
    statistics.save_totals(conn, 1, date(2026, 11, 30))
    _pack(conn, config, "One", {"a.stl": 10})

    stats = _statistics(conn, date(2026, 12, 1))

    assert stats.growth_line == "December so far: +1 file, +10 bytes"
    assert [row.name for row in stats.growth.chart.by_count.rows] == ["December 2026 so far", "November 2026"]


def test_a_change_from_an_approximate_total_is_approximate(conn, config):
    statistics.save_totals(conn, 1, date(2026, 10, 9))
    _pack(conn, config, "One", {"a.stl": 10})
    statistics.save_totals(conn, 1, date(2026, 12, 12))
    with conn:
        conn.execute("UPDATE library_totals SET approximate = 1 WHERE month = '2026-10'")
    _pack(conn, config, "Two", {"b.stl": 10})

    growth = _statistics(conn, date(2026, 12, 12))

    assert growth.growth.approximate
    assert [row.change for row in growth.growth.chart.by_count.rows] == ["+1", "≈ 0", "≈ +1"]
    # A month counted again at its time is exact.
    statistics.save_totals(conn, 1, date(2026, 12, 12))
    with conn:
        conn.execute("UPDATE library_totals SET approximate = 1 WHERE month = '2026-12'")
    statistics.save_totals(conn, 1, date(2026, 12, 13))
    assert not statistics.saved_totals(conn, 1).months[-1].approximate


def _section(client) -> str:
    page = client.get("/admin/libraries/1/statistics").text
    section = page[page.index('id="stats-growth"'):page.index('id="stats-types"')]
    return " ".join(re.sub(r"<[^>]+>", " ", section).split())


def test_the_page_says_where_counting_started(config):
    with TestClient(create_app(config)) as client:
        _post(client, "/setup", display_name="owner", password="testpass123", confirm_password="testpass123")
        conn = library_db.connect(config.database_path)
        assert "Not counted yet" in _section(client)
        assert "Counting starts when the library’s files have all been read once." in _section(client)

        statistics.save_totals(conn, 1, date.today())
        started = statistics.saved_totals(conn, 1).started_at[:10]
        said = _section(client)
        assert "so far: no change" in said and "As a table" not in said
        assert f"Counted since {started} , from an empty library. Nothing has changed since." in said

        _pack(conn, config, "One", {"a.stl": 10})
        said = _section(client)
        assert "so far: +1 file, +10 bytes" in said and "As a table" in said
        assert "Nothing has changed" not in said and "Approximate" not in said
        library_db.mark_library_folder_forgotten(conn, 1, None)
        statistics.save_totals(conn, 1, date.today())
        assert "from 1 file (10 bytes)." in _section(client)
        conn.close()
