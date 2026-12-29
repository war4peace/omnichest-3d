"""When a library's full look and its clean-up checks are due
(omnichest3d/schedules.py, library_db/schedules.py)."""

import time
from datetime import datetime, timedelta, timezone

import pytest

from omnichest3d import library_db, schedules
from omnichest3d.library_db import LibrarySchedule


@pytest.fixture
def conn(tmp_path):
    connection = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _library(conn, path="/libraries/one"):
    return library_db.add_library_folder(conn, path, path.rsplit("/", 1)[-1], library_db.ORIGIN_PAGE)


def test_a_library_starts_with_the_default_values():
    """Weekly, Sunday at 02:00. Every night at 03:00."""
    assert schedules.look_words(LibrarySchedule()) == "weekly, on Sunday at 02:00"
    assert schedules.checks_words(LibrarySchedule()) == "every night at 03:00"


@pytest.mark.parametrize(
    ("choices", "now", "came"),
    [
        # 2026-12-20 is a Sunday.
        ({}, "2026-12-20 01:59", "2026-12-13 02:00"),
        ({}, "2026-12-20 02:00", "2026-12-20 02:00"),
        ({}, "2026-12-26 23:59", "2026-12-20 02:00"),
        ({"look_weekday": 0, "look_hour": 23}, "2026-12-20 12:00", "2026-12-14 23:00"),
        ({"look_every": "daily", "look_hour": 5}, "2026-12-20 05:00", "2026-12-20 05:00"),
        ({"look_every": "daily", "look_hour": 5}, "2027-01-01 04:59", "2026-12-31 05:00"),
        ({"look_every": "monthly"}, "2026-12-01 02:00", "2026-12-01 02:00"),
        ({"look_every": "monthly", "look_monthday": 28}, "2027-03-01 00:00", "2027-02-28 02:00"),
        ({"look_every": "monthly", "look_monthday": 15}, "2027-01-15 01:00", "2026-12-15 02:00"),
        ({"look_every": "never"}, "2026-12-20 02:00", None),
    ],
)
def test_the_last_time_the_looks_hour_came(choices, now, came):
    found = schedules.last_look_hour(LibrarySchedule(**choices), datetime.fromisoformat(now))
    assert found == (None if came is None else datetime.fromisoformat(came))


@pytest.mark.parametrize(
    ("choices", "now", "came"),
    [
        ({}, "2026-12-20 03:00", "2026-12-20 03:00"),
        ({}, "2026-12-20 02:59", "2026-12-19 03:00"),
        ({"checks_hour": 0}, "2027-01-01 00:00", "2027-01-01 00:00"),
        ({"checks_every": "never"}, "2026-12-20 03:00", None),
    ],
)
def test_the_last_time_the_checks_hour_came(choices, now, came):
    found = schedules.last_checks_hour(LibrarySchedule(**choices), datetime.fromisoformat(now))
    assert found == (None if came is None else datetime.fromisoformat(came))


@pytest.fixture
def bucharest(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Bucharest")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_the_hour_is_the_servers_and_the_database_keeps_utc(bucharest):
    """02:00 in Bucharest is midnight in UTC, in winter."""
    hour = datetime(2026, 12, 20, 2)
    assert schedules.is_after(hour, "2026-12-19T23:59:59+00:00")
    assert not schedules.is_after(hour, "2026-12-20T00:00:00+00:00")
    assert not schedules.is_after(None, "2026-12-19T00:00:00+00:00")


def test_the_nights_the_clocks_change_have_one_turn_each(bucharest):
    """On 2027-03-28 there is no 03:00 to 03:59, and there are two: the hour
    is used once, and not lost."""
    daily = LibrarySchedule(look_every="daily", look_hour=3)
    for first, night in ((datetime(2027, 3, 27, 22, tzinfo=timezone.utc), "2027-03-28"),
                         (datetime(2026, 10, 24, 22, tzinfo=timezone.utc), "2026-10-25")):
        since, taken = first.isoformat(), []
        for minute in range(0, 9 * 60, 10):
            moment = first + timedelta(minutes=minute)
            local = moment.astimezone().replace(tzinfo=None)
            if schedules.is_after(schedules.last_look_hour(daily, local), since):
                taken.append(local)
                since = moment.isoformat()
        assert [t.date().isoformat() for t in taken] == [night]


# --- what the database keeps ---


def test_each_library_gets_its_schedule_once_counted_from_then(conn):
    one = _library(conn)
    assert library_db.library_schedule(conn, one) == LibrarySchedule()
    before = datetime.now(timezone.utc)
    library_db.give_libraries_a_schedule(conn)
    given = library_db.library_schedule(conn, one)
    assert datetime.fromisoformat(given.look_from) >= before and given.look_from == given.checks_from
    changes = conn.total_changes
    library_db.give_libraries_a_schedule(conn)
    assert conn.total_changes == changes
    two = _library(conn, "/libraries/two")
    library_db.give_libraries_a_schedule(conn)
    assert library_db.library_schedule(conn, one) == given
    assert library_db.library_schedule(conn, two).look_from > given.look_from


def test_a_choice_changes_its_own_line_and_counts_from_now(conn):
    one, two = _library(conn), _library(conn, "/libraries/two")
    library_db.choose_library_look(conn, one, every="monthly", hour=23, monthday=28)
    first = library_db.library_schedule(conn, one)
    assert (first.look_every, first.look_hour, first.look_monthday, first.look_weekday) == ("monthly", 23, 28, 6)
    library_db.choose_library_look(conn, one, every="never")
    library_db.choose_library_checks(conn, one, every="nightly", hour=0)
    now = library_db.library_schedule(conn, one)
    # What the line did not show is kept for when it shows it again.
    assert (now.look_every, now.look_hour, now.look_monthday, now.checks_hour) == ("never", 23, 28, 0)
    assert now.look_from > first.look_from and now.checks_from > first.checks_from
    other = library_db.library_schedule(conn, two)
    assert (other.look_every, other.checks_hour) == ("weekly", 3)


def test_a_library_removed_takes_its_schedule_along(conn):
    one = _library(conn)
    library_db.give_libraries_a_schedule(conn)
    library_db.delete_library_folder(conn, one)
    assert conn.execute("SELECT COUNT(*) FROM library_schedules").fetchone()[0] == 0


def test_what_a_library_holds_is_told_by_its_packs_its_files_and_its_junk_choices(conn):
    one, two = _library(conn), _library(conn, "/libraries/two")
    with conn:
        for folder_id, name in ((one, "a"), (one, "b"), (two, "c")):
            conn.execute(
                "INSERT INTO packs (unit_id, display_name, kind, stl_out_path, source_names, run_id, accepted_at, "
                "folder_id) VALUES (?, ?, 'single', ?, '[]', 'r', '2026-12-20', ?)",
                (name, name, f"/l/{name}", folder_id),
            )
    ids = [row[0] for row in conn.execute("SELECT id FROM packs ORDER BY id")]

    def put(pack_id, name, size=1, date=1):
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO pack_files (pack_id, relative_path, size_bytes, mtime_ns, crc32, sha256) "
                "VALUES (?, ?, ?, ?, 0, x'00')", (pack_id, name, size, date)
            )

    put(ids[0], "a.stl")
    held = library_db.library_held(conn, one)
    assert library_db.library_held(conn, one) == held
    put(ids[2], "another library's.stl")
    with conn:
        conn.execute("UPDATE packs SET display_name = 'renamed in the database', accepted_at = 'later'")
        conn.execute("UPDATE pack_files SET content_ext = 'stl'")  # what a check itself writes
    assert library_db.library_held(conn, one) == held

    seen = {held}
    for change in (
        lambda: put(ids[0], "b.stl"),
        lambda: put(ids[0], "b.stl", size=2),
        lambda: put(ids[0], "b.stl", size=2, date=2),
        lambda: conn.execute("DELETE FROM pack_files WHERE relative_path = 'b.stl' AND pack_id = ?", (ids[0],))
        and conn.execute("UPDATE pack_files SET pack_id = ? WHERE pack_id = ?", (ids[1], ids[0])),
        lambda: conn.execute("UPDATE packs SET missing_since = '2026-12-20' WHERE id = ?", (ids[1],)),
        lambda: conn.execute("UPDATE packs SET stl_out_path = '/l/moved' WHERE id = ?", (ids[1],)),
        lambda: library_db.set_library_folder_modelless_packs(conn, one, "delete"),
        lambda: library_db.switch_library_folder_junk_kind(conn, one, "macos", False, ["macos", "empty"]),
    ):
        change()
        conn.commit()
        now = library_db.library_held(conn, one)
        assert now not in seen
        seen.add(now)


def test_a_database_of_before_gets_the_table(tmp_path):
    conn = library_db.connect(tmp_path / "old")
    library_db.initialize_schema(conn)
    folder_id = _library(conn)
    conn.execute("DROP TABLE library_schedules")
    conn.execute("PRAGMA user_version = 93")
    conn.commit()
    library_db.initialize_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 94
    library_db.give_libraries_a_schedule(conn)
    assert library_db.library_schedule(conn, folder_id).look_every == "weekly"
    conn.close()


def test_a_look_that_found_nothing_is_no_change_for_the_daily_copy(conn):
    """A copy that would be the same as the last is not made, and a look
    or a night with nothing changed leaves nothing new."""
    from omnichest3d.database_copies import content_digest

    one = _library(conn)
    refreshed = library_db.start_import(conn, "[]", None, one)
    library_db.save_import(conn, refreshed, "[]", status="finished")
    library_db.give_libraries_a_schedule(conn)
    before = content_digest(conn)
    assert library_db.record_look(conn, one, "[]", "2026-12-20T00:00:00+00:00", after=refreshed)
    library_db.take_library_look(conn, one)
    library_db.take_library_checks(conn, one)
    library_db.record_library_checked(conn, one, "digest")
    assert content_digest(conn) == before
    library_db.choose_library_checks(conn, one, every="never")
    after = content_digest(conn)
    assert after != before
    paused = library_db.start_import(conn, "[]", None, one)
    library_db.save_import(conn, paused, "[]", status="paused")
    assert content_digest(conn) != after
