"""Importing a library (execution/library_import.py): seven stages in
order, resumable, and the rule that pre-check and Run wait for the content
index."""

import threading

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.library_import import (
    ImportTracker,
    intake_refusal,
    run_library_import,
    stages_from_json,
    stages_to_json,
)
from omnichest3d.pace import TIME_LEFT_BASIS


@pytest.fixture(autouse=True)
def no_review(monkeypatch):
    """These are the stages' tests, run straight through. A library's first
    reading stops for the admin's review after discovery, and that has tests
    of its own in test_import_review.py."""
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(config):
    connection = library_db.connect(config.config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _library(config, *names):
    """Pack folders on disk and nothing in the database: a library as it
    was kept before the tool."""
    for name in names:
        pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / name
        pack.mkdir(parents=True)
        (pack / f"{name}.stl").write_bytes(f"solid {name}".encode() * 20)


def _import(config, tracker=None, cancel=None, started=None):
    started = started if started is not None else []

    def start_thumbnails():
        started.append(True)
        return import_mod.THUMBNAILS_STARTED

    return run_library_import(
        config, tracker or ImportTracker(), cancel=cancel, start_thumbnails=start_thumbnails
    )


def _latest(conn):
    row = library_db.latest_import(conn)
    return row, {s.key: s for s in stages_from_json(row["stages"])}


# --- the stages ---


def test_an_import_adopts_indexes_and_hands_thumbnails_off(config, conn):
    _library(config, "Dragon", "Wyvern")
    started = []

    summary = _import(config, started=started)

    row, stages = _latest(conn)
    assert row["status"] == "finished" and row["index_finished_at"] is not None
    assert [stages[k].status for k in ("discover", "index", "covers", "thumbnails")] == [
        "done", "done", "done", "background"
    ]
    assert conn.execute("SELECT COUNT(*) FROM packs WHERE files_indexed_at IS NOT NULL").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM pack_files").fetchone()[0] == 2
    assert started == [True]
    assert stages["discover"].lines[0] == "Found 2 pack folders, all new: 2 packs added, with 2 models."
    assert stages["index"].lines[0].startswith("Read all 2 packs, none indexed yet: 2 files, ")
    # The library as the import left it, which the page measures today's by.
    assert dict(stages["covers"].counts) == {
        "made": 0, "tried": 0, "packs": 2, "files": 2, "with_cover": 0, "with_picture": 0
    }
    assert stages["covers"].lines[0] == (
        "None of the 2 packs had a cover from a picture of their own: they show a model's thumbnail instead."
    )
    assert import_mod.library_at_finish(stages.values()) == (2, 2)
    # The thumbnails it started have a line of their own in the task list.
    assert summary == "Library added: 2 packs with 2 models."


def test_the_stages_run_in_order_and_thumbnails_come_last(config, monkeypatch):
    """Eight stages, and the library is let go as the three after Covers begin, never
    before Covers is done. Pack names is a library's added with one press that asked for
    it, and runs for no other."""
    order = []
    for key in ("discover", "index", "names", "covers", "prints", "checks", "corrupted", "colours"):
        monkeypatch.setattr(import_mod, f"_{key}", lambda *a, key=key: order.append(key) or [])

    def start_thumbnails():
        order.append("thumbnails")
        return import_mod.THUMBNAILS_STARTED

    run_library_import(
        config, ImportTracker(), start_thumbnails=start_thumbnails, let_go=lambda: order.append("let go")
    )

    assert order == [
        "discover", "index", "covers",
        "let go", "prints", "let go", "checks", "let go", "corrupted", "let go", "colours",
        "thumbnails",
    ]
    assert [key for key, _title in import_mod.STAGES] == [
        "discover", "index", "cleanup", "names", "covers", "prints", "checks", "corrupted", "colours", "thumbnails"
    ]
    assert dict(import_mod.STAGES)["checks"] == "Clean-up checks"


GCODE = b"; generated by PrusaSlicer\nG1 X1\n"


def test_a_library_in_the_print_archive_has_its_print_files_read_once(config, conn):
    """Every library is, with OMNICHEST_PRINT_ARCHIVE_PATHS unset: the print
    files the index holds in its packs are read, and read again only once they
    change."""
    _library(config, "Dragon")
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "plate.gcode").write_bytes(GCODE)

    _import(config)

    _row, stages = _latest(conn)
    prints = stages["prints"]
    assert (prints.status, prints.completed, prints.total) == ("done", 1, 1)
    assert prints.lines[0] == "Read 1 print job of 1 found (0 unchanged, 0 with a preview)."
    assert conn.execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0] == 1

    tracker = ImportTracker()
    summary = _import(config, tracker=tracker)

    _row, stages = _latest(conn)
    assert stages["prints"].lines[0] == "Read 0 print jobs of 1 found (1 unchanged, 0 with a preview)."
    # The stage's log, the file it went through.
    assert tracker.log("prints") == (("Reading plate.gcode",), 1)
    assert summary == "Library refreshed. Found 1 pack folder, unchanged."


def test_a_library_outside_the_print_archive_reads_no_print_file(config, conn, tmp_path):
    """A vendor's ready-sliced file in a library the print archive does not
    hold is not a print: the stage is done with nothing read, and the page
    leaves it out."""
    _library(config, "Airplanes")
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Airplanes" / "plane.gcode").write_bytes(GCODE)
    elsewhere = Config(**{**config.__dict__, "print_archive_paths": (tmp_path / "Prints",)})

    _import(elsewhere)

    _row, stages = _latest(conn)
    assert (stages["prints"].status, stages["prints"].lines, stages["prints"].total) == ("done", (), None)
    assert conn.execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0] == 0


def test_a_library_a_named_folder_holds_or_that_holds_one_is_part_of_the_print_archive(config, tmp_path):
    from omnichest3d.execution.print_archive import holds_prints

    library = tmp_path / "share" / "Models"
    named = Config(**{**config.__dict__, "print_archive_paths": (tmp_path / "share",)})
    inside = Config(**{**config.__dict__, "print_archive_paths": (library / "Prints",)})
    beside = Config(**{**config.__dict__, "print_archive_paths": (tmp_path / "share" / "Prints",)})

    assert holds_prints(config, library)
    assert holds_prints(named, library) and holds_prints(inside, library)
    assert not holds_prints(beside, library)


def _checks(order, stop=None, tracker=None):
    def look(name, found, *, stops=False):
        def run(cancel, walked):
            order.append(name)
            if stops:
                tracker.pause_requested = True  # what the Pause route sets before it cancels
                stop.set()
                return []
            return found

        return run

    return (
        import_mod.CleanupCheck("Checking the archives", look("archives", ["Archives: nothing to do."])),
        import_mod.CleanupCheck(
            "Checking for duplicates",
            look("duplicates", ["Copies inside a pack: nothing to do.", "Packs another pack holds: nothing to do."],
                 stops=stop is not None),
            steps=2,
        ),
        import_mod.CleanupCheck("Checking for names Windows cannot open", look("names", ["Names: nothing to do."])),
    )


def test_the_clean_up_checks_run_in_order_and_count_the_steps(config, conn):
    """Items counts the steps checked, the Duplicates steps' shared look
    as two, and the line names the look in hand."""
    _library(config, "Dragon")
    order = []
    tracker = ImportTracker()

    run_library_import(
        config, tracker, start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, checks=_checks(order)
    )

    _row, stages = _latest(conn)
    checks = stages["checks"]
    assert order == ["archives", "duplicates", "names"]
    assert (checks.status, checks.completed, checks.total) == ("done", 4, 4)
    assert checks.lines == (
        "Archives: nothing to do.",
        "Copies inside a pack: nothing to do.",
        "Packs another pack holds: nothing to do.",
        "Names: nothing to do.",
    )
    assert tracker.log("checks") == (
        ("Checking the archives", "Checking for duplicates", "Checking for names Windows cannot open"),
        3,
    )


def test_a_pause_in_a_check_ends_the_stage_and_resume_checks_again(config, conn):
    """A stopped look keeps nothing, so the stage starts over."""
    _library(config, "Dragon")
    order = []
    stop = threading.Event()
    tracker = ImportTracker()

    summary = run_library_import(
        config,
        tracker,
        cancel=stop,
        start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED,
        checks=_checks(order, stop, tracker),
    )

    row, stages = _latest(conn)
    assert order == ["archives", "duplicates"]
    assert row["status"] == "paused" and stages["checks"].status == "paused"
    assert stages["corrupted"].status == "pending"
    assert summary.startswith("Adding paused.")

    order.clear()
    run_library_import(
        config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, checks=_checks(order)
    )

    row, stages = _latest(conn)
    assert order == ["archives", "duplicates", "names"]
    assert row["status"] == "finished" and stages["checks"].completed == 4


def test_the_corrupted_files_stage_counts_the_models_it_reads(config, conn, monkeypatch):
    """Items counts the models read, each into the stage's log."""
    from omnichest3d.execution import model_checks

    def check(config, folder_id, *, cancel=None, on_progress=None):
        result = model_checks.Checked(total=2)
        on_progress(result)
        for path in ("Dragon/body.stl", "Dragon/wing.stl"):
            result.visited += 1
            result.last = path
            on_progress(result)
        result.finished = True
        return result

    monkeypatch.setattr(model_checks, "check_drawn_models", check)
    _library(config, "Dragon")
    tracker = ImportTracker()

    _import(config, tracker=tracker)

    _row, stages = _latest(conn)
    corrupted = stages["corrupted"]
    assert (corrupted.status, corrupted.completed, corrupted.total) == ("done", 2, 2)
    assert corrupted.lines == ("Checked 2 models.", "None of them is corrupted.")
    assert tracker.log("corrupted") == (("Checking Dragon/body.stl", "Checking Dragon/wing.stl"), 2)


def test_a_refresh_says_refreshing_where_a_first_adding_says_adding(config, conn, monkeypatch):
    """A library added before is refreshed."""
    _library(config, "Dragon")
    assert _import(config) == "Library added: 1 pack with 1 model."
    stop = threading.Event()

    class PauseInTheIndex(import_mod._IndexProgress):
        def scan_finished(self, total_packs):
            super().scan_finished(total_packs)
            self._t.pause_requested = True
            stop.set()

    monkeypatch.setattr(import_mod, "_IndexProgress", PauseInTheIndex)
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "tail.stl").write_bytes(b"solid tail" * 20)

    summary = _import(config, cancel=stop)

    assert summary.startswith("Refreshing paused.")
    refusal = intake_refusal(conn)
    assert refusal.startswith("Refreshing ") and "is paused before its Content index stage finished" in refusal


def test_a_paused_import_is_resumed_from_the_stage_it_paused_in(config, conn, monkeypatch):
    """Discovery is not done again, and no file the index already read is
    read again."""
    _library(config, "A", "B", "C")
    stop = threading.Event()

    class PauseAfterTheFirstPack(import_mod._IndexProgress):
        def pack_finished(self, index, total, name, result):
            super().pack_finished(index, total, name, result)
            self._t.pause_requested = True  # what the Pause route sets before it cancels
            stop.set()

    monkeypatch.setattr(import_mod, "_IndexProgress", PauseAfterTheFirstPack)
    summary = _import(config, cancel=stop)

    row, stages = _latest(conn)
    assert row["status"] == "paused" and row["index_finished_at"] is None
    assert row["stopped_reason"] == "paused by an admin"
    assert (stages["discover"].status, stages["index"].status) == ("done", "paused")
    assert "paused" in summary

    discovered, reads = [], []
    real_discover, real_hash = import_mod._discover, content_index.hash_file
    monkeypatch.setattr(import_mod, "_discover", lambda *a: discovered.append(1) or real_discover(*a))
    monkeypatch.setattr(content_index, "hash_file", lambda p: reads.append(p.name) or real_hash(p))
    _import(config)

    row, stages = _latest(conn)
    assert row["status"] == "finished"
    assert discovered == []
    assert sorted(reads) == ["B.stl", "C.stl"]
    assert library_db.latest_import(conn)["id"] == row["id"]  # the same import, continued


def test_a_stage_that_fails_fails_the_import_and_continue_retries_it(config, conn, monkeypatch):
    _library(config, "A")

    def broken(*args):
        raise OSError("the share went away")

    monkeypatch.setattr(import_mod, "_covers", broken)
    with pytest.raises(OSError):
        _import(config)

    row, stages = _latest(conn)
    assert row["status"] == "failed" and "Covers failed" in row["stopped_reason"]
    assert stages["covers"].status == "failed"
    assert row["index_finished_at"] is not None  # the index finished before it

    monkeypatch.undo()
    _import(config)
    assert library_db.latest_import(conn)["status"] == "finished"


def test_a_cancel_with_no_pause_leaves_the_import_running_for_the_next_start(config, conn, monkeypatch):
    """What Restart sends: the row still says running, with the stage it was
    in, so the server resumes it when it starts again."""
    _library(config, "A", "B")
    stop = threading.Event()

    class StopAfterTheFirstPack(import_mod._IndexProgress):
        def pack_finished(self, index, total, name, result):
            super().pack_finished(index, total, name, result)
            stop.set()

    monkeypatch.setattr(import_mod, "_IndexProgress", StopAfterTheFirstPack)
    summary = _import(config, cancel=stop)

    row, stages = _latest(conn)
    assert (row["status"], row["stopped_reason"]) == ("running", None)
    assert stages["index"].status == "running"
    assert "resumes when the server is back" in summary

    monkeypatch.undo()
    _import(config)
    assert library_db.latest_import(conn)["status"] == "finished"
    assert library_db.latest_import(conn)["id"] == row["id"]


def test_pause_is_recorded_at_once_and_only_for_a_running_import(conn):
    """Before the worker reaches its item boundary: a server killed in
    between finds it paused, and leaves it alone."""
    import_id = library_db.start_import(conn, "[]", None)

    assert library_db.pause_import(conn, import_id) is True
    assert library_db.latest_import(conn)["status"] == "paused"
    assert library_db.pause_import(conn, import_id) is False


def test_a_timed_save_after_pause_was_pressed_writes_paused_not_running(config, conn, monkeypatch):
    """The last item can run past a minute; its timed save must not write
    running back over the admin's pause."""
    _library(config, "A", "B")
    clock = _Clock()
    stop = threading.Event()
    seen = []

    class PauseThenAMinute(import_mod._IndexProgress):
        def pack_started(self, index, total, name):
            super().pack_started(index, total, name)
            self._t.pause_requested = True
            library_db.pause_import(conn, self._t.import_id)
            clock.now += 61

        def bytes_read(self, count):
            super().bytes_read(count)  # a timed save, a minute after the last
            seen.append(library_db.latest_import(conn)["status"])
            stop.set()

    monkeypatch.setattr(import_mod, "_IndexProgress", PauseThenAMinute)
    _import(config, tracker=ImportTracker(clock=clock), cancel=stop)

    assert seen and set(seen) == {"paused"}
    assert library_db.latest_import(conn)["status"] == "paused"


def test_the_hand_off_respects_paused_thumbnails(config, conn):
    _library(config, "A")

    summary = run_library_import(
        config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED
    )

    _row, stages = _latest(conn)
    assert "Thumbnails are paused" in stages["thumbnails"].lines[0]
    assert summary.splitlines() == [
        "Library added: 1 pack with 1 model.",
        "Thumbnails are paused, and will be drawn once they are resumed.",
    ]


def test_the_hand_off_says_when_there_was_no_room_for_thumbnails(config, conn):
    """Not "already running" - none started, for want of room where the
    database lives."""
    _library(config, "A")

    summary = run_library_import(config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_NO_ROOM)

    _row, stages = _latest(conn)
    assert stages["thumbnails"].lines[0] == (
        "The thumbnails did not start: there is not enough free space where the database lives. "
        "Free some space there, then start them here."
    )
    assert summary.splitlines() == [
        "Library added: 1 pack with 1 model.",
        "Thumbnails did not start, because there is not enough free space where the database lives.",
    ]


def test_what_each_stage_did_is_in_the_log(config, conn, caplog):
    """The task list gives the result only, so what it quoted before is
    kept where nothing is cut."""
    _library(config, "Dragon")
    with caplog.at_level("INFO", logger=import_mod.logger.name):
        _import(config)

    said = [record.getMessage() for record in caplog.records]
    assert "Adding “stl_out”: Discover and adopt packs: Found 1 pack folder, new: 1 pack added, with 1 model." in said
    read = "Adding “stl_out”: Content index: Read its pack, not indexed yet: 1 file, "
    assert any(line.startswith(read) for line in said)


def test_what_could_not_be_read_is_counted_in_the_result(config, conn, monkeypatch):
    _library(config, "Dragon")
    index = import_mod._index

    def one_unread(config, tracker, cancel, conn, *rest):
        lines = index(config, tracker, cancel, conn, *rest)
        conn.execute("UPDATE packs SET files_indexed_at = NULL")
        conn.commit()
        return lines

    monkeypatch.setattr(import_mod, "_index", one_unread)

    assert _import(config).splitlines() == [
        "Library added: 1 pack with 1 model.",
        "1 item could not be read or changed. The log says why.",
    ]


def test_a_stopped_import_from_before_schema_39_becomes_paused(tmp_path):
    """'stopped' meant an admin or a restart stopped it; either way it
    waits for the button. Not 'running', which now means resume me."""
    import sqlite3

    from omnichest3d.library_db import schema

    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY);
        CREATE TABLE library_imports (
            id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL CHECK (status IN ('running', 'stopped', 'finished', 'failed')),
            stopped_reason TEXT,
            index_finished_at TEXT,
            stages TEXT NOT NULL,
            started_by INTEGER REFERENCES users(id) ON DELETE SET NULL
        );
        INSERT INTO library_imports (id, started_at, status, stopped_reason, stages)
            VALUES (7, 'x', 'stopped', 'the server restarted', '[]'), (8, 'y', 'finished', NULL, '[]');
        """
    )

    schema._ensure_imports_can_be_paused(conn)

    rows = conn.execute("SELECT id, status, stopped_reason FROM library_imports ORDER BY id").fetchall()
    assert rows == [(7, "paused", "the server restarted"), (8, "finished", None)]
    conn.execute("INSERT INTO library_imports (started_at, status, stages) VALUES ('z', 'paused', '[]')")
    schema._ensure_imports_can_be_paused(conn)  # idempotent


# --- when pre-check and Run are refused ---


def test_an_empty_library_is_open(conn):
    assert intake_refusal(conn) is None


def test_a_library_never_imported_with_unread_packs_is_closed(config, conn):
    """An older library, adopted before there was an index."""
    _library(config, "A", "B")
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)

    refusal = intake_refusal(conn)
    assert refusal is not None and "2 pack(s) have not been indexed" in refusal


def test_a_library_indexed_without_an_import_is_open(config, conn):
    _library(config, "A")
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)
    content_index.index_library(config)

    assert intake_refusal(conn) is None


def test_it_is_closed_while_the_index_stage_runs_and_open_the_moment_it_finishes(config, conn, monkeypatch):
    _library(config, "A")
    seen = {}

    real_covers = import_mod._covers

    def covers_checks_the_gate(*args):
        seen["during covers"] = intake_refusal(conn)
        return real_covers(*args)

    def index_checks_the_gate(*args):
        seen["during index"] = intake_refusal(conn)
        return real_index(*args)

    real_index = import_mod._index
    monkeypatch.setattr(import_mod, "_index", index_checks_the_gate)
    monkeypatch.setattr(import_mod, "_covers", covers_checks_the_gate)
    _import(config)

    assert "is being processed. Prepare and Run will be enabled again" in seen["during index"]
    assert seen["during covers"] is None


def test_a_paused_import_keeps_it_closed_and_says_why(config, conn):
    library_db.pause_import(conn, library_db.start_import(conn, "[]", None))

    assert "paused" in intake_refusal(conn) and "Resume it" in intake_refusal(conn)


def test_an_import_says_which_model_files_changed_and_will_be_rendered_again(config, conn):
    """A second import's reading finds a model file that changed since
    the first, and says what becomes of it: its thumbnail is drawn
    again."""
    _library(config, "Dragon", "Wyvern")
    _import(config)
    dragon = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "Dragon.stl"
    dragon.write_bytes(dragon.read_bytes() + b" a fixed file")

    _import(config)

    _row, stages = _latest(conn)
    assert "1 model file(s) changed on disk and will be rendered again." in stages["discover"].lines


def test_a_pack_adopted_after_an_import_does_not_close_it_again(config, conn):
    """Found by reconcile later, it is indexed by the next import; intake
    is not held hostage by one folder dropped in by hand."""
    _library(config, "A")
    _import(config)
    _library(config, "Dropped In Later")
    from omnichest3d.execution.reconcile import reconcile_library

    reconcile_library(config)

    assert library_db.count_unindexed_packs(conn) == 1
    assert intake_refusal(conn) is None


# --- what the page reads ---


def test_the_index_stage_says_how_fast_and_how_long_is_left():
    clock = _Clock(100.0)
    tracker = ImportTracker(clock=clock)
    tracker.begin(1, [import_mod.StageState(key) for key, _ in import_mod.STAGES])
    tracker.start_stage("index")
    tracker.update("index", bytes_expected=3 * 1024**3)

    clock.now = 110.0
    tracker.add_bytes("index", 1024**3)

    # 1 GB in 10 s, 2 GB still to read; in the WebUI's 1024-based units.
    # Ten seconds in, its basis is not said.
    assert tracker.stage("index").note == "1.07 GB read at 107.37 MB/s, less than a minute left"



def test_a_stage_s_time_left_and_speed_are_its_last_half_hours():
    """An hour at one pack every 10 s, then forty minutes at one a
    minute - the time left is a minute a pack. And the index's speed is
    the same half hour's as its time left, so the sentence agrees with
    itself."""
    clock = _Clock(0.0)
    tracker = ImportTracker(clock=clock)
    tracker.begin(1, [import_mod.StageState(key) for key, _ in import_mod.STAGES])
    tracker.start_stage("covers")
    for pack in range(1, 361):
        clock.now = 10.0 * pack
        tracker.count("covers", pack, 1000)
    for pack in range(361, 401):
        clock.now = 3600.0 + 60.0 * (pack - 360)
        tracker.count("covers", pack, 1000)

    assert tracker.seconds_left("covers") == pytest.approx(60.0 * 600)

    tracker.start_stage("index")
    began = clock.now
    tracker.update("index", bytes_expected=40 * 1024**3)
    for minute in range(1, 61):  # an hour at 100 MB a minute
        clock.now = began + 60.0 * minute
        tracker.add_bytes("index", 100 * 1024**2)
    for minute in range(61, 101):  # then forty minutes at 10 MB a minute
        clock.now = began + 60.0 * minute
        tracker.add_bytes("index", 10 * 1024**2)

    # The last half hour read 300 MB, 10 MB a minute; 33.75 GB is left.
    assert tracker.stage("index").note == f"6.71 GB read at 0.17 MB/s, 2 days, 9 hours {TIME_LEFT_BASIS}"
    left = 40 * 1024**3 - (6000 + 400) * 1024**2
    assert tracker.seconds_left("index") == pytest.approx(left / (10 * 1024**2) * 60)


# --- the counts survive a restart ---


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _tracker(clock):
    tracker = ImportTracker(clock=clock)
    tracker.begin(1, [import_mod.StageState(key) for key, _ in import_mod.STAGES])
    return tracker


def test_a_running_stage_is_saved_once_a_minute_and_not_more_often():
    clock = _Clock()
    tracker = _tracker(clock)
    saves = []
    tracker.on_save = lambda: (saves.append(tracker.stage("index").completed), tracker.note_saved())
    tracker.start_stage("index")
    tracker.note_saved()  # the boundary save run_library_import makes

    tracker.count("index", 1, 9)
    clock.now += 30
    tracker.count("index", 2, 9)
    clock.now += 31
    tracker.count("index", 3, 9)
    clock.now += 1
    tracker.add_bytes("index", 1024)

    assert saves == [3]


def test_the_counts_reach_the_database_while_the_stage_is_still_running(config, conn, monkeypatch):
    """The work was always in the rows; the bar was not. A restart during a
    day-long index read the stage back from its first moment."""
    _library(config, "A", "B", "C")
    clock = _Clock()
    seen = []

    class AMinuteAPack(import_mod._IndexProgress):
        def pack_finished(self, index, total, name, result):
            clock.now += 61
            super().pack_finished(index, total, name, result)
            _row, stages = _latest(conn)
            seen.append((stages["index"].status, stages["index"].completed, stages["index"].total))

    monkeypatch.setattr(import_mod, "_IndexProgress", AMinuteAPack)
    _import(config, tracker=ImportTracker(clock=clock))

    assert seen == [("running", 1, 3), ("running", 2, 3), ("running", 3, 3)]


def test_a_continued_index_stage_carries_its_counts_on(config, conn, monkeypatch):
    """Its second leg reads only the packs the first did not finish, so
    counting from zero would show 0 of 2 for an index a third done."""
    _library(config, "A", "B", "C")
    stop = threading.Event()

    class StopAfterTheFirstPack(import_mod._IndexProgress):
        def pack_finished(self, index, total, name, result):
            super().pack_finished(index, total, name, result)
            stop.set()

    monkeypatch.setattr(import_mod, "_IndexProgress", StopAfterTheFirstPack)
    _import(config, cancel=stop)
    _row, stages = _latest(conn)
    first_leg_bytes = stages["index"].bytes_done
    assert (stages["index"].completed, stages["index"].total) == (1, 3)

    monkeypatch.undo()
    watched = []

    class Watching(import_mod._IndexProgress):
        def scan_finished(self, total_packs):
            super().scan_finished(total_packs)
            watched.append((self._t.stage("index").completed, self._t.stage("index").total))

    monkeypatch.setattr(import_mod, "_IndexProgress", Watching)
    _import(config)

    _row, stages = _latest(conn)
    assert watched == [(1, 3)]  # where it was, not 0 of 2
    assert (stages["index"].completed, stages["index"].total) == (3, 3)
    assert stages["index"].bytes_done > first_leg_bytes


def test_discovery_starts_its_count_over_because_it_walks_every_folder_again():
    tracker = _tracker(_Clock())
    tracker.start_stage("discover")
    tracker.count("discover", 7, 9)

    tracker.start_stage("discover", carry="discover" in import_mod.CARRIED_STAGES)

    assert tracker.stage("discover").completed == 0


def test_a_continued_stage_states_this_leg_s_speed_not_the_whole_stage_s():
    clock = _Clock(100.0)
    tracker = _tracker(clock)
    tracker.start_stage("index")
    tracker.add_bytes("index", 1024**3)  # the first leg read 1 GB

    tracker.start_stage("index", carry=True)
    tracker.update("index", bytes_expected=2 * 1024**3)  # what this leg sets out to read
    clock.now += 10
    tracker.add_bytes("index", 1024**3)

    # 2 GB read in all; this leg 1 GB in 10 s, and 1 GB of its 2 still to
    # read: ten seconds of this leg, so its basis is not said.
    assert tracker.stage("index").note == "2.15 GB read at 107.37 MB/s, less than a minute left"


def test_a_continued_stage_counts_what_was_really_done_not_what_was_last_saved():
    """Measured on a library of 1.2 million files: killed with 8 packs read
    and 5 saved. Carried as saved, the second leg read 5 + 11,764 = 11,769
    of a stage that had 11,772."""
    tracker = _tracker(_Clock())
    tracker.start_stage("index")
    tracker.count("index", 5, 11_772)  # the last minute's save

    tracker.start_stage("index", carry=True)
    tracker.count("index", 0, 11_764)  # this leg's scan: what is left

    assert (tracker.stage("index").completed, tracker.stage("index").total) == (8, 11_772)
    tracker.count("index", 1, 11_764)
    assert (tracker.stage("index").completed, tracker.stage("index").total) == (9, 11_772)


def test_a_continued_stage_does_not_count_the_pack_it_was_cut_off_in():
    """A leg cut off mid-pack has counted that pack, which is not
    indexed and is read again. Carried as saved, two interruptions would
    make an 11,772-pack stage 11,774 long."""
    tracker = _tracker(_Clock())
    tracker.start_stage("index")
    tracker.count("index", 33, 11_772)  # 32 indexed, the 33rd cut off

    tracker.start_stage("index", carry=True)
    tracker.count("index", 0, 11_740)  # the 33rd is still to read

    assert (tracker.stage("index").completed, tracker.stage("index").total) == (32, 11_772)



def test_a_leg_cut_off_before_its_first_save_leaves_the_stage_s_total():
    """Measured on a library of 1.2 million files: a resumed leg stopped
    inside its first minute had saved only its start, and its start was
    saved with no total. The next leg had nothing to settle from and carried
    the saved count as true - 9, where 20 packs were indexed - so the
    11,772-pack stage read 11,761."""
    tracker = _tracker(_Clock())
    tracker.start_stage("index")
    tracker.count("index", 9, 11_772)

    tracker.start_stage("index", carry=True)
    saved = stages_to_json(tracker.stages())  # all this leg ever saved
    tracker.count("index", 11, 11_763)  # read, never saved

    resumed = ImportTracker(clock=_Clock())
    resumed.begin(1, stages_from_json(saved))
    resumed.start_stage("index", carry=True)
    resumed.count("index", 0, 11_752)

    assert (resumed.stage("index").completed, resumed.stage("index").total) == (20, 11_772)

def test_a_continued_stage_whose_list_grew_counts_from_what_is_left():
    """A pack adopted while the import was paused joins what is left; the
    bar still ends exactly when nothing is."""
    tracker = _tracker(_Clock())
    tracker.start_stage("index")
    tracker.count("index", 5, 10)

    tracker.start_stage("index", carry=True)
    tracker.count("index", 0, 12)

    assert (tracker.stage("index").completed, tracker.stage("index").total) == (0, 12)


def test_with_no_library_at_all_intake_says_to_add_one(config, conn):
    """A fresh container names none: Prepare and Run say to add one,
    rather than filing into nothing, and an import with no library named
    is refused."""
    import dataclasses

    from omnichest3d import library_folders

    bare = dataclasses.replace(config, stl_out_path=None)
    library_folders.sync(conn, bare)

    assert import_mod.intake_refusal(conn, bare) == import_mod.NO_LIBRARY
    with pytest.raises(library_folders.LibraryUnavailable, match="There is no library yet"):
        import_mod.run_library_import(bare, import_mod.ImportTracker(), start_thumbnails=lambda: "")


def test_with_every_library_set_aside_intake_says_to_bring_one_back(config, conn, tmp_path):
    """As a restore on another machine can leave them. "There is no library
    yet. Add one" led to a second library beside the one set aside."""
    import dataclasses

    from omnichest3d import library_db, library_folders

    bare = dataclasses.replace(config, stl_out_path=None)
    (tmp_path / "Miniatures").mkdir()
    library = library_folders.add(conn, bare, str(tmp_path / "Miniatures"), user_id=None)
    library_db.set_library_folders_aside(conn, [library.id])

    assert import_mod.intake_refusal(conn, bare) == import_mod.ALL_SET_ASIDE
    with pytest.raises(library_folders.LibraryUnavailable, match="Every library is set aside"):
        import_mod.run_library_import(bare, import_mod.ImportTracker(), start_thumbnails=lambda: "")
