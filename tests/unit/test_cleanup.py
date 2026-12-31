"""A library's clean-up as steps: where a step stands, worked out from its
record and the library's `library_cleanup` row (schema 64); a step's look
starting by itself, but the Extensions step's; a skip kept until the next
look; each step's line; where a step's forms return to; the wizard, its
bar and Skip this step. Each step's own page is drawn through the routes
its check always had (tests/unit/test_junk.py and its siblings)."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import logging
import threading
from types import SimpleNamespace

import pytest

from tests.unit import test_junk
from tests.unit.test_cleanup_frame import frame
from tests.unit.test_junk import STL_LIB, _csrf, _wait
from omnichest3d import library_db
from omnichest3d.execution.library_import import stages_from_json
from omnichest3d.library_db.cleanup import CleanupMarks
from omnichest3d.webui import cleanup, times_ago
from omnichest3d.webui.cleanup import (
    ACTING,
    DONE,
    LOOKING,
    NOT_LOOKED,
    SKIPPED,
    STEP,
    STEPS,
    TO_DO,
    back_of,
    bar_of,
    earlier_action,
    finished_line,
    first_open,
    own_job_ended_short,
    state_of,
)
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.pipeline_jobs import JobState

library = test_junk.library
client = test_junk.client

JUNK = STEP["junk"]
LOOKED = "2026-11-02T10:00:00+00:00"
BEFORE, AFTER = "2026-11-02T09:00:00+00:00", "2026-11-02T11:00:00+00:00"


def _job(action, status="running", folder_id=1):
    return JobState(action=action, status=status, started_at=BEFORE, payload=ForLibrary(folder_id, "stl_lib"))


# --- the steps and their states -------------------------------------------


def test_the_eight_steps_in_order():
    """The archives first; the duplicates two steps under one look."""
    assert [step.key for step in STEPS] == [
        "archives",
        "extensions",
        "junk",
        "macos",
        "compaction",
        "duplicates",
        "pairs",
        "windows_names",
    ]
    assert [step.key for step in STEPS if not step.looks_by_itself] == ["extensions"]
    assert STEP["duplicates"].look == STEP["pairs"].look


# --- a step's jobs, named by its declaration ---


def test_every_job_of_a_step_is_named_in_its_declarations_words_wherever_it_is_named():
    """The progress control and the second press's notice say what the
    step's declaration says, so a step cannot be missing from either."""
    from omnichest3d.webui.activity import KINDS
    from omnichest3d.webui.admin_common import IMPORT_SLOT_BUSY

    named = 0
    for step in STEPS:
        for action, words in step.jobs():
            kind = KINDS[action]
            assert (kind.label, kind.words, kind.where) == (step.label, words.doing, words.where), action
            assert IMPORT_SLOT_BUSY[action] == words.busy, action
            named += 1
    # Fifteen jobs: two per step, the Windows names step's renames made in
    # the request, and the Duplicates steps' look shared - their removals
    # each its own.
    assert named == 15 and len({action for step in STEPS for action, _ in step.jobs()}) == 14


def test_every_job_of_the_import_slot_has_its_second_press_sentence():
    """The corrupted-files check had none, and a second press while it
    ran said a library was being imported."""
    from omnichest3d.webui.activity import KINDS
    from omnichest3d.webui.admin_common import IMPORT_SLOT_BUSY

    other_slots = {
        "precheck",
        "run",
        "tidy",
        "thumbnail_backfill",
        "reconcile",
        "cover_backfill",
        "print_archive_scan",
        "print_archive_update",
        "database_copy",
        "category_renaming",
        "category_merging",
        "library_look",
        "library_checks",
        "library_changes",
        "pack_moving",
    }
    assert set(KINDS) - other_slots == set(IMPORT_SLOT_BUSY)


@pytest.mark.parametrize(
    "action, key",
    [
        ("duplicates_looking", "duplicates"),
        ("duplicates_removing", "duplicates"),
        ("duplicate_pairs_removing", "pairs"),
        ("windows_names_looking", "windows_names"),
        ("models_checking", None),
    ],
)
def test_a_job_is_its_steps_by_its_action(action, key):
    """The pairs' removal too, which was the copies' action told apart by
    its payload's `pairs`."""
    job = JobState(action=action, status="running", started_at=BEFORE)

    step = cleanup.step_of(job)

    assert (step.key if step else None) == key
    if step is not None:
        assert step.words_of(job) is (step.looking if action == step.look else step.acting)


def test_the_two_duplicates_steps_tell_their_removals_apart():
    copies = JobState(
        action="duplicates_removing", status="running", started_at=BEFORE, payload=ForLibrary(1, "stl_lib")
    )
    pairs = JobState(
        action="duplicate_pairs_removing", status="running", started_at=BEFORE, payload=ForLibrary(1, "stl_lib")
    )
    assert STEP["duplicates"].owns(copies) and not STEP["duplicates"].owns(pairs)
    assert STEP["pairs"].owns(pairs) and not STEP["pairs"].owns(copies)
    # Their one look is both steps'.
    assert STEP["duplicates"].owns(_job("duplicates_looking")) and STEP["pairs"].owns(_job("duplicates_looking"))
    assert state_of(STEP["pairs"], folder_id=1, looked_at=LOOKED, to_do="x", marks={}, job=copies).state == TO_DO


@pytest.mark.parametrize(
    "looked_at, to_do, marks, job, state",
    [
        (None, None, {}, None, NOT_LOOKED),
        (LOOKED, None, {}, None, DONE),
        (LOOKED, "75 junk files", {}, None, TO_DO),
        (LOOKED, "75 junk files", {"junk": CleanupMarks(skipped_at=AFTER)}, None, SKIPPED),
        # A newer look has something new to say: the skip is undone.
        (LOOKED, "75 junk files", {"junk": CleanupMarks(skipped_at=BEFORE)}, None, TO_DO),
        # An earlier step acted after the look: it is looked at again.
        (LOOKED, None, {"extensions": CleanupMarks(acted_at=AFTER)}, None, NOT_LOOKED),
        (LOOKED, None, {"extensions": CleanupMarks(acted_at=BEFORE)}, None, DONE),
        # A later step's action says nothing about this one.
        (LOOKED, None, {"duplicates": CleanupMarks(acted_at=AFTER)}, None, DONE),
        (LOOKED, "x", {}, _job("junk_looking"), LOOKING),
        (LOOKED, "x", {}, _job("junk_removing"), ACTING),
        # Another library's junk, or another job: not this step's.
        (LOOKED, "x", {}, _job("junk_looking", folder_id=2), TO_DO),
        (LOOKED, "x", {}, _job("duplicates_looking"), TO_DO),
    ],
)
def test_where_a_step_stands(looked_at, to_do, marks, job, state):
    assert state_of(JUNK, folder_id=1, looked_at=looked_at, to_do=to_do, marks=marks, job=job).state == state


def test_a_step_skipped_before_it_was_looked_at_stays_skipped_until_it_is():
    """A step with no look: Skip passes it over, and its
    look, when it comes, opens it again."""
    skipped = {"junk": CleanupMarks(skipped_at=AFTER)}
    never = state_of(JUNK, folder_id=1, looked_at=None, to_do=None, marks=skipped)
    assert never.state == SKIPPED and never.look_due and never.settled
    looked = state_of(JUNK, folder_id=1, looked_at="2026-11-02T12:00:00+00:00", to_do="x", marks=skipped)
    assert looked.state == TO_DO and not looked.look_due
    # Made old by an earlier step, and skipped since: skipped.
    stale = {"extensions": CleanupMarks(acted_at=AFTER), "junk": CleanupMarks(skipped_at="2026-11-02T12:00:00+00:00")}
    assert state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks=stale).state == SKIPPED


#: The clock the lines below are read at: 38 days after LOOKED.
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def clock(monkeypatch):
    """The server's clock, set to NOW: a time ago is read from it."""
    monkeypatch.setattr(times_ago, "now", lambda: NOW)
    return NOW


def _line(state) -> str:
    """A step's line in the stepper, as the template draws it, its tags left out."""
    from omnichest3d.webui.templating import templates

    macro = templates.env.get_template("_check_dates.html").module.line
    return re.sub(r"<[^>]+>", "", str(macro(state)))


def test_each_state_s_line_in_the_stepper(clock):
    """What a check found is said as of its last successful check, never
    as the library's state now; each moment a time ago, joined when the
    two read the same."""
    ran = {"junk": CleanupMarks(acted_at=AFTER, ran_at=AFTER)}
    to_do = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="75 junk files", marks={})
    assert _line(to_do) == "Checked: 38 days ago. It found 75 junk files."
    done = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks=ran)
    assert _line(done) == "Checked and run: 38 days ago."
    ran_later = {"junk": CleanupMarks(acted_at="2026-12-09T10:00:00+00:00", ran_at="2026-12-09T10:00:00+00:00")}
    done = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks=ran_later)
    assert _line(done) == "Checked: 38 days ago · Run: 1 day ago."
    skipped = state_of(
        JUNK, folder_id=1, looked_at=LOOKED, to_do="75 junk files", marks={"junk": CleanupMarks(skipped_at=AFTER)}
    )
    assert _line(skipped) == "Checked: 38 days ago. Skipped. It found 75 junk files."
    unread = state_of(
        STEP["extensions"], folder_id=1, looked_at=None, to_do=None, marks={}, note="913,510 files still to be read"
    )
    assert _line(unread) == "Not yet checked: 913,510 files still to be read."
    looking = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={}, job=_job("junk_looking"))
    assert _line(looking) == "Checking…"


def test_a_check_made_old_names_the_latest_run_that_made_it_so(clock):
    """*before the library changed* said nothing of what changed. A check
    older than a later run of a step above it names that run, the latest
    only, joined or not."""
    stale = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={"extensions": CleanupMarks(AFTER)})
    assert stale.made_old_by == "Extensions and dates"
    assert _line(stale) == "Checked: 38 days ago, before Extensions and dates ran."
    both = {
        "archives": CleanupMarks(acted_at="2026-11-02T12:00:00+00:00"),
        "extensions": CleanupMarks(acted_at=AFTER),
        "junk": CleanupMarks(acted_at=AFTER, ran_at=AFTER),
    }
    joined = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks=both)
    assert joined.made_old_by == "Archives"
    assert _line(joined) == "Checked and run: 38 days ago, before Archives ran."
    # A run of a step below it makes it no older.
    below = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks={"compaction": CleanupMarks(AFTER)})
    assert below.made_old_by is None and not below.stale


def test_checked_and_run_shows_both_moments_under_the_pointer(clock):
    """Pointing at the words shows the date and time; *Checked and run*
    shows both, in UTC until the page's script writes them in the
    account's date format."""
    from omnichest3d.webui.templating import templates

    macro = templates.env.get_template("_check_dates.html").module.dates
    ran = {"junk": CleanupMarks(acted_at=AFTER, ran_at=AFTER)}
    joined = str(macro(state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks=ran)))
    # Each on a line of its own: a browser's own format has a comma in it.
    assert joined == (
        f'Checked and run: <time datetime="{LOOKED}" data-ago title="Checked: 2026-11-02 10:00 UTC\nRun: '
        f'2026-11-02 11:00 UTC" data-title-label="Checked: " data-also="{AFTER}" data-also-label="\nRun: ">'
        "38 days ago</time>"
    )
    alone = str(macro(state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={})))
    assert alone == f'Checked: <time datetime="{LOOKED}" data-ago title="2026-11-02 10:00 UTC">38 days ago</time>'


def test_an_earlier_run_never_makes_the_extensions_step_old(clock):
    """The Extensions row must not say *before the library changed* once
    Process archives has run, while its page says every file was read. Its
    list is the index's own, which read the new files' extensions as it
    hashed them: up to date, done."""
    archives_ran = {"archives": CleanupMarks(acted_at=AFTER, ran_at=AFTER)}
    done = state_of(STEP["extensions"], folder_id=1, looked_at=LOOKED, to_do=None, marks=archives_ran)
    assert done.state == DONE and not done.stale and not done.look_due
    ran = {**archives_ran, "extensions": CleanupMarks(acted_at=BEFORE, ran_at=BEFORE)}
    done = state_of(STEP["extensions"], folder_id=1, looked_at=LOOKED, to_do=None, marks=ran)
    assert _line(done) == "Up to date: every file has been read for its extension · Run: 38 days ago."
    # Its list is the library now: said in the present.
    renames = state_of(STEP["extensions"], folder_id=1, looked_at=LOOKED, to_do="63 files", marks=archives_ran)
    assert renames.state == TO_DO and _line(renames).endswith("for its extension. 63 files.")
    # The steps after it are made old by the same run, as before.
    junk = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks=archives_ran)
    assert junk.stale and junk.look_due


def test_a_look_an_earlier_action_made_old_is_due_and_says_so():
    step = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={"extensions": CleanupMarks(AFTER)})
    assert step.look_due and step.stale and step.looked_at == LOOKED
    fresh = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={})
    assert not fresh.look_due and fresh.line == "x"


def test_the_last_earlier_action_is_the_latest_of_the_steps_before():
    marks = {
        "extensions": CleanupMarks(acted_at="2026-11-02T08:00:00+00:00"),
        "junk": CleanupMarks(acted_at="2026-11-02T09:30:00.5+00:00"),
        "duplicates": CleanupMarks(acted_at=AFTER),
    }
    assert earlier_action(marks, "extensions") is None
    assert earlier_action(marks, "junk") == cleanup.Action("2026-11-02T08:00:00+00:00", STEP["extensions"])
    assert earlier_action(marks, "duplicates") == cleanup.Action("2026-11-02T09:30:00.5+00:00", JUNK)


def test_its_own_job_failed_or_stopped_keeps_its_look_from_starting_again():
    assert own_job_ended_short(JUNK, 1, _job("junk_looking", status="failed"))
    assert own_job_ended_short(JUNK, 1, _job("junk_removing", status="cancelled"))
    assert not own_job_ended_short(JUNK, 1, _job("junk_looking", status="succeeded"))
    assert not own_job_ended_short(JUNK, 2, _job("junk_looking", status="failed"))
    assert not own_job_ended_short(JUNK, 1, None)


# --- schema 64 ------------------------------------------------------------------


def test_schema_64_keeps_when_a_step_acted_and_was_skipped(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    conn.execute("DROP TABLE library_cleanup")
    conn.execute("PRAGMA user_version = 63")
    conn.commit()
    library_db.initialize_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 64
    conn.execute(
        "INSERT INTO library_folders (id, path, label, origin, added_at) VALUES (1, '/x', 'x', 'page', ?)", (BEFORE,)
    )
    conn.commit()

    assert library_db.cleanup_marks(conn, 1) == {}
    library_db.mark_cleanup_skipped(conn, 1, "junk")
    assert library_db.cleanup_marks(conn, 1)["junk"].skipped_at is not None
    # An action is no skip.
    library_db.mark_cleanup_acted(conn, 1, "junk", at=AFTER)
    assert library_db.cleanup_marks(conn, 1)["junk"] == CleanupMarks(acted_at=AFTER, skipped_at=None)
    conn.close()


# --- the Junk step on its page ----------------------------------------------


def _page(client):
    """The Junk step, in Clean up this library: it has no page of its
    own."""
    return " ".join(client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=junk").text.split())


def check_row(text: str, key: str, folder_id: int = STL_LIB) -> str:
    """A check's row on the library's tab, after its name and its (i)."""
    return text.split(f'id="check-about-{folder_id}-{key}"', 1)[1].split("</td>", 1)[1].split("</tr>", 1)[0]


AUTO = f'hx-post="/admin/libraries/{STL_LIB}/junk/look" hx-trigger="load"'


def test_opening_the_step_starts_nothing_its_page_starts_the_look(client):
    """The look is a POST the page sends once loaded, never the GET: a
    browser fetching the page ahead of a click starts nothing."""
    page = _page(client)
    assert AUTO in page
    assert client.app.state.import_jobs.current is None


def test_its_look_waits_for_the_slot_and_the_step_polls_until_then(client):
    release = threading.Event()
    held = client.app.state.import_jobs.start(
        "duplicates_looking", lambda cancel: (release.wait(10), "")[1], payload=ForLibrary(STL_LIB, "stl_lib")
    )
    assert held
    try:
        page = _page(client)
        assert AUTO not in page
        assert "The check starts once this is done:" in page
        # Its poll keeps it in the wizard.
        back = cleanup.quoted(f"/admin/libraries/{STL_LIB}/cleanup?step=junk")
        assert f'hx-get="/admin/libraries/{STL_LIB}/junk/body?back={back}" hx-trigger="every 3s"' in page
    finally:
        release.set()
        _wait(client.app.state.import_jobs)
    assert AUTO in _page(client)


def test_a_look_that_failed_waits_for_look_again(client, monkeypatch):
    from omnichest3d.execution import junk as junk_mod

    def broken(*args, **kwargs):
        raise OSError("the share went away")

    monkeypatch.setattr(junk_mod, "look_for_junk", broken)
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(_page(client))})
    assert _wait(client.app.state.import_jobs).status == "failed"
    page = _page(client)
    assert AUTO not in page and "The check failed: the share went away" in page
    assert ">Check</button>" in page


def test_an_earlier_steps_action_makes_its_look_old_and_it_starts_again(client, library):
    _config_, conn, folder, _root = library
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(_page(client))})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    assert AUTO not in _page(client)

    library_db.mark_cleanup_acted(conn, folder.id, "extensions")
    page = _page(client)
    assert AUTO in page and "</time>, before Extensions and dates ran." in page


def test_remove_them_records_that_the_junk_step_acted(client, library):
    _config_, conn, folder, _root = library
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(_page(client))})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    page = client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=junk").text
    fingerprint = page.split('name="fingerprint" value="', 1)[1].split('"', 1)[0]
    assert "junk" not in library_db.cleanup_marks(conn, folder.id)

    client.post(f"/admin/libraries/{STL_LIB}/junk/remove", data={"csrf_token": _csrf(page), "fingerprint": fingerprint})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    assert library_db.cleanup_marks(conn, folder.id)["junk"].acted_at is not None


def test_the_step_draws_its_look_as_it_goes(client):
    release = threading.Event()
    jobs = client.app.state.import_jobs
    from omnichest3d.webui.pipeline_jobs import ProgressSnapshot

    def look(cancel):
        jobs.update_progress(
            ProgressSnapshot(log_lines=(), total=40, completed=10, so_far="3 junk files found so far")
        )
        release.wait(10)
        return "Looked."

    assert jobs.start("junk_looking", look, payload=ForLibrary(STL_LIB, "stl_lib"))
    try:
        for _ in range(100):
            if jobs.current.progress is not None:
                break
            threading.Event().wait(0.02)
        body = " ".join(client.get(f"/admin/libraries/{STL_LIB}/junk/body").text.split())
        assert body.startswith('<div id="junk" data-redraw="changed" hx-get=') and frame("junk").match(body)
        # The Prepare tab's line, with what it has found so far after
        # its bar, and no log to open.
        assert '<div class="pipeline-lines">' in body and "progress-bar" not in body
        assert '<span class="pipeline-state">Checking for junk…</span>' in body
        assert "Items: 10/40 " in body and '<span class="items-bar-fill" style="width: 25%">' in body
        assert '<span class="pipeline-after">3 junk files found so far</span>' in body
        assert "Remove them" not in body and AUTO not in body
    finally:
        release.set()
        _wait(jobs)


def test_a_running_job_s_row_on_the_libraries_tab_is_the_prepare_tab_s_line(client):
    """A check's row said *Checking… 25%*, and the Corrupted files row its
    sentence and a percentage. Each draws the line every job draws. What a
    check has found so far is said in its step; the Corrupted files row
    has no step, and says its own."""
    from omnichest3d.webui.pipeline_jobs import JobState, ProgressSnapshot

    def row(action, tally, after):
        client.app.state.import_jobs.current = JobState(
            action=action,
            status="running",
            started_at=LOOKED,
            payload=ForLibrary(STL_LIB, "stl_lib"),
            progress=ProgressSnapshot(log_lines=(), total=40, completed=10, so_far=tally),
        )
        tab = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
        return tab.split(f'id="check-about-{STL_LIB}-{after}"', 1)[1].split("</tr>", 1)[0]

    line = '<div class="pipeline-lines"><span class="pipeline-line"><span class="pipeline-state">{}</span></span>'
    looking = row("junk_looking", "3 junk files found so far", "junk")
    assert line.format("Checking…") in looking and "Items: 10/40 " in looking
    assert 'style="width: 25%"' in looking and "so far" not in looking and "<button" not in looking.split("</td>", 1)[1]
    acting = row("junk_removing", "3 files removed so far", "junk")
    assert line.format("Working…") in acting and "Items: 10/40 " in acting
    models = row("models_checking", "2 corrupted so far", "corrupted")
    assert line.format("Checking the models drawn before files were checked…") in models
    assert "Models: 10/40 " in models and '<span class="pipeline-after">2 corrupted so far</span>' in models


def test_the_look_names_in_the_log_each_file_named_like_junk_and_not(client, caplog):
    with caplog.at_level(logging.INFO, logger="omnichest3d.execution.junk"):
        client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(_page(client))})
        assert _wait(client.app.state.import_jobs).status == "succeeded"
    assert any(
        "old/Thumbs.db in pack" in r.getMessage() and "is not: it stays" in r.getMessage() for r in caplog.records
    )


def test_cleanup_acted_writes_on_a_connection_of_its_own(library):
    config, conn, folder, _root = library
    cleanup.acted(config.config_path, folder.id, "duplicates", finished=True)
    assert library_db.cleanup_marks(conn, folder.id)["duplicates"].acted_at is not None


def test_only_a_run_that_reached_its_end_is_the_last_successful_one(library):
    """A stopped or failed run changed the library - the later steps'
    looks are old - but leaves the last successful run where it was."""
    config, conn, folder, _root = library
    library_db.mark_cleanup_acted(conn, folder.id, "junk", at="2026-11-02T10:00:00+00:00", finished=True)
    library_db.mark_cleanup_acted(conn, folder.id, "junk", at="2026-11-03T10:00:00+00:00")

    marks = library_db.cleanup_marks(conn, folder.id)["junk"]

    assert marks.acted_at == "2026-11-03T10:00:00+00:00"
    assert marks.ran_at == "2026-11-02T10:00:00+00:00"
    library_db.mark_cleanup_acted(conn, folder.id, "junk", at="2026-11-04T10:00:00+00:00", finished=True)
    assert library_db.cleanup_marks(conn, folder.id)["junk"].ran_at == "2026-11-04T10:00:00+00:00"


def test_schema_68_counts_the_runs_recorded_before_it_as_finished(tmp_path):
    """Nothing says that those did not finish."""
    config = tmp_path / "config"
    config.mkdir()
    conn = library_db.connect(config)
    library_db.initialize_schema(conn)
    with conn:
        conn.execute(
            "INSERT INTO library_folders (id, path, label, origin, added_at) VALUES (1, '/x', 'x', 'page', ?)",
            (BEFORE,),
        )
        conn.execute(
            "INSERT INTO library_cleanup (folder_id, step, acted_at) VALUES (1, 'extensions', '2026-11-03T21:50:38')"
        )
        conn.execute("UPDATE library_cleanup SET ran_at = NULL")
        conn.execute("PRAGMA user_version = 67")
    conn.close()

    conn = library_db.connect(config)
    library_db.initialize_schema(conn)

    assert library_db.cleanup_marks(conn, 1)["extensions"].ran_at == "2026-11-03T21:50:38"
    conn.close()


# --- each step's line ----------------------------------------------------


def _ns(**kwargs):
    return SimpleNamespace(**kwargs)


def test_each_step_s_line_says_what_its_action_takes():
    found = [_ns(pack_id=1), _ns(pack_id=2)]
    lost = _ns(to_rename=found, to_remove=[_ns(pack_id=3)])
    wrong = _ns(to_rename=[_ns(pack_id=2)] * 3, to_remove=[])
    none, undated = _ns(to_rename=[], to_remove=[]), _ns(found=[])
    dated = _ns(found=[_ns(pack_id=4)] * 1948)
    assert cleanup.extensions_line(lost, wrong, undated) == (
        "2 files without an extension and 3 with the wrong one, and 1 copy to remove, in 3 packs"
    )
    assert cleanup.extensions_line(none, wrong, undated) == "3 files with the wrong extension, in 1 pack"
    assert cleanup.extensions_line(none, none, undated) is None
    # The dates: *files* said once, after the first count.
    assert cleanup.extensions_line(lost, wrong, dated) == (
        "2 files without an extension, 3 with the wrong one and 1,948 dated in the future, "
        "and 1 copy to remove, in 4 packs"
    )
    assert cleanup.extensions_line(none, wrong, dated) == (
        "3 files with the wrong extension and 1,948 dated in the future, in 2 packs"
    )
    assert cleanup.extensions_line(none, none, _ns(found=[_ns(pack_id=4)])) == (
        "1 file dated in the future, in 1 pack"
    )

    mac = _ns(empty=False, files=7, packs=[1, 2, 3], outside=[1, 2], size=2048)
    assert cleanup.macos_line(mac) == "7 files in 3 packs, and 2 entries where no pack is: 2 KB"
    assert cleanup.macos_line(_ns(empty=True)) is None and cleanup.macos_line(None) is None

    assert cleanup.compaction_line(_ns(to_move=[1], folders=12, packs=10, models=1)) == (
        "12 folders in 10 packs, with 1 model below them"
    )
    assert cleanup.compaction_line(_ns(to_move=[1], folders=1, packs=1, models=1)) == (
        "1 folder in 1 pack, with 1 model below it"
    )
    assert cleanup.copies_line(_ns(folders=51, removing=[1] * 15, size_bytes=2048)) == "51 folders in 15 packs: 2 KB"
    assert cleanup.copies_line(_ns(folders=0, removing=[], size_bytes=0)) is None
    both = _ns(removing=[1, 2], packs=1, folders=1, size_bytes=0)
    assert cleanup.pairs_line(both) == "1 pack and 1 folder to remove: 0 B"
    names = _ns(to_rename=[_ns(pack_id=1), _ns(pack_id=1), _ns(pack_id=4)])
    assert cleanup.windows_line(names) == "3 names in 2 packs"


def test_the_extensions_step_was_looked_at_when_its_read_or_the_index_last_finished(library):
    config, conn, folder, _root = library
    indexed = library_db.latest_import(conn, folder.id)["index_finished_at"]
    assert cleanup.extensions_looked_at(conn, config.config_path, folder) == indexed

    from omnichest3d.execution import wrong_extensions

    wrong_extensions.save_looked(config.config_path, folder)
    later = wrong_extensions.looked_at(config.config_path, folder)
    assert later > indexed and cleanup.extensions_looked_at(conn, config.config_path, folder) == later
    wrong_extensions.forget(config.config_path, folder.id)
    assert wrong_extensions.looked_at(config.config_path, folder) is None


# --- where the wizard opens, where a step's forms return, the bar -------------------


def _states(**states):
    return [
        state_of(
            step,
            folder_id=1,
            looked_at=LOOKED,
            to_do="x" if states.get(step.key) in (TO_DO, SKIPPED) else None,
            marks={step.key: CleanupMarks(skipped_at=AFTER)} if states.get(step.key) == SKIPPED else {},
        )
        for step in STEPS
    ]


def test_the_wizard_opens_at_the_first_step_neither_done_nor_skipped():
    assert first_open(_states()) is None
    assert first_open(_states(junk=TO_DO, pairs=TO_DO)) == "junk"
    assert first_open(_states(junk=SKIPPED, pairs=TO_DO)) == "pairs"
    # Next and Skip: the first after the step; then any before it.
    assert first_open(_states(junk=TO_DO, pairs=TO_DO), after="junk") == "pairs"
    assert first_open(_states(junk=TO_DO), after="pairs") == "junk"


def test_the_closing_line_counts_the_steps_done_and_skipped():
    """Both counts while both are some; All steps done or All steps
    skipped when the other is none."""
    assert finished_line(_states()) == "All steps done."
    assert finished_line(_states(**{step.key: SKIPPED for step in STEPS})) == "All steps skipped."
    assert finished_line(_states(junk=SKIPPED)) == "7 steps done, 1 step skipped."
    every_but_one = {step.key: SKIPPED for step in STEPS[1:]}
    assert finished_line(_states(**every_but_one)) == "1 step done, 7 steps skipped."


def test_a_step_s_forms_return_to_its_place_in_the_wizard_and_nowhere_else():
    """Its own page is gone: an address that names it is elsewhere, as
    any other is."""
    wizard = "/admin/libraries/1/cleanup?step=junk"
    assert back_of(wizard, 1, "junk") == wizard
    for elsewhere in (
        "",
        "/admin/libraries/1/junk",
        "/admin/libraries/2/cleanup?step=junk",
        "/admin/libraries/1/cleanup?step=macos",
        "https://example.com/admin/libraries/1/junk",
        "/admin/libraries/1/junk?x=1",
        "/admin/libraries/1/cleanup?step=junk\n",
    ):
        assert back_of(elsewhere, 1, "junk") == wizard, elsewhere
    # The pairs' tab and page are kept on the way back.
    for place in (
        "/admin/libraries/1/cleanup?step=pairs&show=inside&page=3",
        "/admin/libraries/1/cleanup?step=pairs&show=folders",
    ):
        assert back_of(place, 1, "pairs") == place
    for elsewhere in (
        "/admin/libraries/1/cleanup?step=pairs&show=evil",
        "/admin/libraries/1/duplicates/pairs?show=inside&page=3",
    ):
        assert back_of(elsewhere, 1, "pairs") == "/admin/libraries/1/cleanup?step=pairs", elsewhere


def test_the_bar_offers_skip_while_there_is_something_to_do_and_next_once_settled():
    to_do = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={})
    assert bar_of(to_do, 1, running=False) == cleanup.Bar("/admin/libraries/1/cleanup?step=extensions", True, None)
    done = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks={})
    assert bar_of(done, 1, running=False).next == "/admin/libraries/1/cleanup?after=junk"
    assert bar_of(done, 1, running=True) == cleanup.Bar("/admin/libraries/1/cleanup?step=extensions", False, None)
    first = state_of(STEP["archives"], folder_id=1, looked_at=None, to_do=None, marks={})
    assert bar_of(first, 1, running=False) == cleanup.Bar(None, True, None)
    second = state_of(STEP["extensions"], folder_id=1, looked_at=None, to_do=None, marks={})
    assert bar_of(second, 1, running=False).back == "/admin/libraries/1/cleanup?step=archives"


# --- Clean up this library ----------------------------------------------------------


def _text(response):
    return " ".join(response.text.split())


def test_the_wizard_draws_every_step_and_opens_the_first_not_settled(client):
    page = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup"))

    assert "<h2>Clean up “stl_lib”</h2>" in page
    for step in STEPS[1:]:
        assert f'<a href="/admin/libraries/{STL_LIB}/cleanup?step={step.key}">{step.title}</a>' in page, step.key
    # The archives come first and have not been looked at: the wizard
    # opens there, its body and its bar, its look starting by itself.
    assert 'aria-current="step"' in page and frame("archives").search(page)
    assert 'class="cleanup-bar"' in page and ">Skip this step</button>" in page
    assert 'name="back" value="/admin/libraries/1/cleanup?step=archives"' in page
    assert f'hx-post="/admin/libraries/{STL_LIB}/archives/look" hx-trigger="load"' in page
    # Every other step is a link that opens it, with its one line.
    assert f'<a href="/admin/libraries/{STL_LIB}/cleanup?step=junk">Junk</a>' in page
    assert "Not yet checked." in page


def test_a_step_asked_for_opens_and_its_look_returns_to_the_wizard(client):
    page = client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=junk").text
    flat = " ".join(page.split())
    back = f"/admin/libraries/{STL_LIB}/cleanup?step=junk"
    # Its look starts by itself here too, and draws the step back from the
    # wizard's page, the bar with it.
    assert AUTO in flat and 'hx-target="#junk" hx-select="#junk"' in flat

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(page), "back": back}, follow_redirects=False
    )
    assert looked.status_code == 303 and looked.headers["location"] == back
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    after = _text(client.get(back))
    assert "Remove them</button>" in after and 'class="cleanup-bar"' in after
    # Its poll keeps it in the wizard.
    body = _text(client.get(f"/admin/libraries/{STL_LIB}/junk/body?back={cleanup.quoted(back)}"))
    assert frame("junk").match(body) and 'class="cleanup-bar"' in body
    # Elsewhere, its place in the wizard all the same.
    other = client.post(
        f"/admin/libraries/{STL_LIB}/junk/look",
        data={"csrf_token": _csrf(page), "back": "https://example.com/"},
        follow_redirects=False,
    )
    _wait(client.app.state.import_jobs)
    assert other.headers["location"] == back


def test_skip_keeps_the_skip_and_opens_the_next_step(client, library):
    _config_, conn, folder, _root = library
    library_db.mark_cleanup_skipped(conn, folder.id, "archives")
    page = client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=extensions").text

    skipped = client.post(
        f"/admin/libraries/{STL_LIB}/cleanup/skip",
        data={"csrf_token": _csrf(page), "step": "extensions"},
        follow_redirects=False,
    )

    assert (
        skipped.status_code == 303
        and skipped.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?after=extensions"
    )
    assert library_db.cleanup_marks(conn, folder.id)["extensions"].skipped_at is not None
    onward = client.get(skipped.headers["location"], follow_redirects=False)
    assert onward.status_code == 303 and onward.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=junk"
    # The wizard opens past it now, and its line says it was skipped.
    wizard = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup"))
    assert frame("junk").search(wizard)
    # Its list is the index's own, said in the present.
    assert "Up to date: every file has been read for its extension. Skipped. " in wizard
    assert (
        client.post(
            f"/admin/libraries/{STL_LIB}/cleanup/skip", data={"csrf_token": _csrf(page), "step": "nonsense"}
        ).status_code
        == 400
    )


def test_skip_is_refused_while_the_step_s_own_job_runs(client, library):
    _config_, conn, folder, _root = library
    release = threading.Event()
    jobs = client.app.state.import_jobs

    def look(cancel):
        release.wait(10)
        return "Looked."

    page = client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=junk").text
    assert jobs.start("junk_looking", look, payload=ForLibrary(STL_LIB, "stl_lib"))
    try:
        for _ in range(100):
            if jobs.current.payload is not None:
                break
            threading.Event().wait(0.02)
        stayed = client.post(
            f"/admin/libraries/{STL_LIB}/cleanup/skip",
            data={"csrf_token": _csrf(page), "step": "junk"},
            follow_redirects=False,
        )
        assert stayed.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=junk"
        assert "junk" not in library_db.cleanup_marks(conn, folder.id)
        # While it runs the bar has Back only.
        body = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=junk"))
        assert ">Back</a>" in body and "Skip this step" not in body and ">Next</a>" not in body
    finally:
        release.set()
        _wait(jobs)


def test_every_step_settled_says_so(client, library):
    _config_, conn, folder, _root = library
    for step in STEPS:
        library_db.mark_cleanup_skipped(conn, folder.id, step.key)

    page = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup"))

    # Skipped or not, the Extensions step has nothing to do here: every
    # file has been read for its extension, so it is done.
    assert '<p class="cleanup-finished" role="status">1 step done, 7 steps skipped.</p>' in page
    assert 'aria-current="step"' not in page


def test_every_step_settled_says_how_many_were_done_and_how_many_skipped(client, monkeypatch):
    """The closing line tells done from skipped."""
    mixed = _states(archives=SKIPPED, junk=SKIPPED, macos=SKIPPED, pairs=SKIPPED)
    monkeypatch.setattr(cleanup, "step_states", lambda *args: mixed)

    page = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup"))

    assert '<p class="cleanup-finished" role="status">4 steps done, 4 steps skipped.</p>' in page
    # A step asked for is open, and the closing line waits.
    asked = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=junk"))
    assert "cleanup-finished" not in asked


def test_the_extensions_step_never_starts_its_look_by_itself(client, library):
    """The one read, made once, waits for its button."""
    _config_, conn, folder, _root = library
    library_db.mark_cleanup_skipped(conn, folder.id, "archives")
    with conn:
        conn.execute("UPDATE pack_files SET content_ext = NULL")

    page = _text(client.get(f"/admin/libraries/{STL_LIB}/extensions"))

    assert "have not been read for their extension yet." in page and ">Check</button>" in page
    assert 'hx-trigger="load"' not in page and 'hx-trigger="every 3s"' not in page
    # The wizard opens there, the step waiting for its button, and its
    # line says what is left to read once another step is open.
    wizard = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup"))
    assert frame("extensions").search(wizard) and 'hx-trigger="load"' not in wizard
    other = _text(client.get(f"/admin/libraries/{STL_LIB}/cleanup?step=macos"))
    assert "Not yet checked: " in other and "files still to be read." in other


def test_the_import_page_offers_the_wizard(client):
    page = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
    assert f'<a class="button" href="/admin/libraries/{STL_LIB}/cleanup"' in page
    # What it does, on hover.
    assert (
        'title="Goes through the checks above one at a time, in order. Each shows what it found, '
        'and nothing changes until you press its button.">Clean up this library</a>'
    ) in page


def test_the_wizard_is_greyed_while_a_check_runs(client):
    """On Models, with its Extensions check at 10%, every row's button was
    greyed but Clean up this library was not. Now it waits as they do,
    saying what for, and opens again once the job ends."""
    release = threading.Event()
    jobs = client.app.state.import_jobs
    assert jobs.start(
        "duplicates_looking", lambda cancel: (release.wait(10), "")[1], payload=ForLibrary(STL_LIB, "stl_lib")
    )
    tab = f"/admin/libraries?library={STL_LIB}"
    try:
        page = _text(client.get(tab))
        assert f'href="/admin/libraries/{STL_LIB}/cleanup"' not in page
        waiting = page.split('<p class="import-cleanup">', 1)[1].split("</p>", 1)[0]
        assert waiting.startswith('<span class="button" aria-disabled="true" title="Waiting: ')
        assert waiting.endswith(">Clean up this library</span>")
        # The same words as the rows' buttons beside it.
        row_wait = page.split('disabled title="', 1)[1].split('"', 1)[0]
        assert f'title="{row_wait}"' in waiting
    finally:
        release.set()
        _wait(jobs)
    assert f'<a class="button" href="/admin/libraries/{STL_LIB}/cleanup"' in _text(client.get(tab))


def test_the_windows_names_renames_are_recorded_as_its_action(client, library):
    _config_, conn, folder, _root = library
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text
    client.post(f"/admin/libraries/{STL_LIB}/windows-names/look", data={"csrf_token": _csrf(page)})
    _wait(client.app.state.import_jobs)

    renamed = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names",
        data={
            "csrf_token": _csrf(page),
            "shown": "[]",
            "back": f"/admin/libraries/{STL_LIB}/cleanup?step=windows_names",
        },
        headers={"HX-Request": "true"},
    )

    assert renamed.status_code == 200 and renamed.text.lstrip().startswith('<div id="windows-names"')
    assert 'class="cleanup-bar"' in renamed.text
    assert library_db.cleanup_marks(conn, folder.id)["windows_names"].acted_at is not None


def test_a_pairs_removal_links_to_its_own_step():
    from omnichest3d.webui import activity

    def removal(action):
        payload = ForLibrary(2, "Models")
        return JobState(action=action, status="running", started_at=BEFORE, payload=payload)

    pairs, copies = removal("duplicate_pairs_removing"), removal("duplicates_removing")
    assert activity._page(activity.kind_of("import", pairs.action), 2, pairs) == "/admin/libraries/2/cleanup?step=pairs"
    assert activity._page(activity.kind_of("import", copies.action), 2, copies) == (
        "/admin/libraries/2/cleanup?step=duplicates"
    )


# --- the checks as rows on the Libraries page --------------------------------


def test_each_row_s_one_button_by_where_its_step_stands():
    """A look from the row; something to do opens the step in Clean up
    this library, since what goes is shown before it goes; nothing while
    it runs."""
    never = state_of(JUNK, folder_id=1, looked_at=None, to_do=None, marks={})
    assert (cleanup.row_of(never, 1).button, cleanup.row_of(never, 1).label) == ("look", "Check")
    assert cleanup.row_of(never, 1).look == "/admin/libraries/1/junk/look"
    done = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do=None, marks={})
    assert (cleanup.row_of(done, 1).button, cleanup.row_of(done, 1).label) == ("look", "Refresh")
    to_do = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={})
    assert (cleanup.row_of(to_do, 1).button, cleanup.row_of(to_do, 1).label) == ("review", "Review them")
    # Refresh beside it: what was found may be days old by the review.
    assert cleanup.row_of(to_do, 1).refresh
    assert cleanup.row_of(to_do, 1).review == "/admin/libraries/1/cleanup?step=junk"
    skipped = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={"junk": CleanupMarks(skipped_at=AFTER)})
    assert cleanup.row_of(skipped, 1).button == "review"
    # Running: how far it has got, and no button - Stop is the progress control's.
    job = _job("junk_looking")
    job.progress = SimpleNamespace(total=40, completed=10)
    looking = state_of(JUNK, folder_id=1, looked_at=LOOKED, to_do="x", marks={}, job=job)
    assert (cleanup.row_of(looking, 1, job).button, cleanup.row_of(looking, 1, job).progress) == ("", job.progress)
    # The two duplicates steps share one look.
    pairs = state_of(STEP["pairs"], folder_id=1, looked_at=None, to_do=None, marks={})
    assert cleanup.row_of(pairs, 1).look == "/admin/libraries/1/duplicates/look"
    # The Extensions step's look reads what the index has not: once every
    # file is read, there is nothing to look at again.
    extensions = STEP["extensions"]
    unread = state_of(extensions, folder_id=1, looked_at=None, to_do=None, marks={}, note="3 files still to be read")
    assert cleanup.row_of(unread, 1).label == "Check"
    read = state_of(extensions, folder_id=1, looked_at=LOOKED, to_do=None, marks={})
    assert cleanup.row_of(read, 1).button == ""
    # Its list is worked out from the index as the tab is drawn: Review
    # them alone.
    renames = state_of(extensions, folder_id=1, looked_at=LOOKED, to_do="63 files", marks={})
    assert cleanup.row_of(renames, 1).button == "review" and not cleanup.row_of(renames, 1).refresh


def test_a_checks_name_is_plain_and_its_i_says_what_it_is(client):
    """The name is no link, and an (i) beside it holds the description the
    check's page opened with, on the tab and after each step's title in
    Clean up this library; Corrupted files has its own."""
    tab = client.get(f"/admin/libraries?library={STL_LIB}").text.split("<h3>Clean-up</h3>", 1)[1]
    wizard = client.get(f"/admin/libraries/{STL_LIB}/cleanup").text

    assert '<th scope="row"><a' not in tab
    own_cell = '<td class="import-check-about"><span class="help"><button type="button" class="help-mark" '
    for number, step in enumerate(STEPS, 1):
        about = f'id="check-about-{STL_LIB}-{step.key}" role="tooltip">{step.about}</span>'
        # The (i) in a column of its own, so that every (i) lines up: the
        # cell after the name, before the line.
        assert f'<th scope="row">{step.title}</th>' in tab and about in tab
        assert tab.count(own_cell + f'aria-label="About {step.title}"') == 1
        assert check_row(tab, step.key).lstrip().startswith('<td class="import-check-line">')
        mark = f'aria-label="About {step.title}" aria-describedby="wizard-step-about-{number}">i</button>'
        assert mark in wizard and f'id="wizard-step-about-{number}" role="tooltip">{step.about}</span>' in wizard
    assert (
        f'id="check-about-{STL_LIB}-corrupted" role="tooltip">Model files that are damaged, cut short, empty or no '
        "model at all. Nothing is removed: each is marked Corrupted, and so is its pack.</span>"
    ) in tab
    assert '<th scope="row">Corrupted files</th>' in tab
    assert own_cell + 'aria-label="About Corrupted files"' in tab


def test_each_steps_description_is_a_sentence_or_more_in_plain_words():
    for step in STEPS:
        assert step.about.endswith(".") and "—" not in step.about and "  " not in step.about, step.key


def test_a_look_started_from_its_row_comes_back_to_the_tab(client):
    tab = f"/admin/libraries?library={STL_LIB}"
    assert back_of(tab, STL_LIB, "macos") == tab and back_of("/admin/libraries?library=2", STL_LIB, "macos") != tab
    page = client.get(tab).text
    flat = " ".join(page.split())
    row = check_row(flat, "junk")
    assert "Not yet checked" in row and ">Check</button>" in row and f'name="back" value="{tab}"' in row

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(page), "back": tab}, follow_redirects=False
    )

    assert looked.headers["location"] == tab
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    after = _text(client.get(tab))
    row = check_row(after, "junk")
    assert "Checked: <time" in row and ">just now</time>" in row and "It found 8 junk files in 2 packs" in row
    assert "Nothing to do" not in after
    assert f'<a class="button" href="/admin/libraries/{STL_LIB}/cleanup?step=junk">Review them</a>' in row
    # Refresh beside it, a check made again from the row, coming back to
    # the tab.
    assert ">Refresh</button>" in row and f'action="/admin/libraries/{STL_LIB}/junk/look"' in row
    assert row.index(">Refresh</button>") < row.index(">Review them</a>")


def test_the_tab_holds_no_job_panel_no_fold_and_its_buttons_at_the_foot(client):
    page = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
    tab = page.split('id="import-library-1"', 1)[1]

    assert "<details" not in page.split("<main", 1)[1]
    assert "How it works" not in page and "Every line of its last import" not in page
    assert "Prepare and Run are open" not in page and "Checks, best run from the top down" not in tab
    # The rows, in the steps' order, then Clean up this library, then the
    # corrupted files' row; the library's buttons at the foot.
    assert (
        tab.index("<h3>Clean-up</h3>") < tab.index(">Clean up this library</a>") < tab.index("import-checks-corrupted")
    )
    foot = tab[tab.index('class="import-panel-actions import-foot') :]
    for button in ("Refresh library</button>", "Rename packs…</a>", "Forget this library…</a>"):
        assert button in foot, button
    assert "Rename packs…" not in tab[: tab.index("import-foot")]


def test_the_rows_wait_for_a_finished_import(client, library):
    _config_, conn, folder, _root = library
    with conn:
        conn.execute("UPDATE library_imports SET status = 'paused' WHERE folder_id = ?", (folder.id,))

    page = _text(client.get(f"/admin/libraries?library={STL_LIB}"))

    assert "<h3>Clean-up</h3>" not in page and "Clean up this library" not in page


def _read(html: str) -> str:
    """What a reader sees: the page's text and its tooltips, without its
    markup, scripts and the URLs of its forms."""
    import re

    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.S)
    titles = " ".join(re.findall(r'title="([^"]*)"', html))
    return " ".join(re.sub(r"<[^>]+>", " ", html).split()) + " " + titles


def test_no_page_of_the_checks_says_look(client, library):
    """A check is started with *Check* and again with *Refresh*, it is
    *Checking…* while it runs, and one never made is *Not yet checked*;
    *Look* is gone from the tab, every step's page and the wizard - looked
    at before and after a look."""
    import re

    pages = [f"/admin/libraries?library={STL_LIB}", f"/admin/libraries/{STL_LIB}/cleanup"] + [
        f"/admin/libraries/{STL_LIB}/{page}"
        for page in ("extensions", "junk", "macos", "compaction", "duplicates", "duplicates/pairs", "windows-names")
    ]
    looked = re.compile(r"\b[Ll]ook(s|ed|ing)?\b(?! like)")

    def words():
        return {path: looked.findall(_read(client.get(path).text)) for path in pages}

    assert words() == {path: [] for path in pages}
    assert "Not yet checked" in _read(client.get(pages[0]).text)
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(_page(client))})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    assert words() == {path: [] for path in pages}
    tab = _read(client.get(pages[0]).text)
    assert "Checked: " in tab


def test_every_step_is_read_by_the_reading_it_declares(monkeypatch):
    """The Libraries tab and the wizard's stepper read each step through
    a branch of its own, eight of them, which a new step had to
    remember. A step declares its reading, cannot be declared without
    one, and `readings` asks each step's."""
    import dataclasses

    field = next(f for f in dataclasses.fields(cleanup.Step) if f.name == "reading")
    assert field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
    asked = []

    def reading_of(key):
        def reading(conn, config, library):
            asked.append((key, conn, config, library))
            return cleanup.Reading(f"{key} looked", f"{key} to do")

        return reading

    steps = tuple(dataclasses.replace(step, reading=reading_of(step.key)) for step in cleanup.STEPS)
    monkeypatch.setattr(cleanup, "STEPS", steps)

    found = cleanup.readings("conn", "config", "library")

    keys = [step.key for step in steps]
    assert list(found) == keys
    assert found == {key: cleanup.Reading(f"{key} looked", f"{key} to do") for key in keys}
    assert asked == [(key, "conn", "config", "library") for key in keys]


# --- a refresh's Clean-up checks stage ---


def test_a_refresh_looks_for_every_step_in_order_the_duplicates_once(client, library):
    """Items 3/8 counts steps, the Duplicates steps' shared look as two."""
    config, _conn_, folder, _root = library

    checks = cleanup.refresh_checks(
        config, folder, hold=lambda: client.app.state.library_lock.held_by("a pack being read again", folder.id)
    )

    assert [check.doing for check in checks] == [
        "Checking the archives",
        "Checking for files with the wrong extension",
        "Checking for junk",
        "Checking for Mac leftovers",
        "Checking for folders to compact",
        "Checking for duplicates",
        "Checking for names Windows cannot open",
    ]
    assert [check.steps for check in checks] == [1, 1, 1, 1, 1, 2, 1]
    assert sum(check.steps for check in checks) == len(STEPS) == 8


def test_refresh_library_checks_the_library_and_lets_it_go_after_covers(client, library, monkeypatch):
    """Every step looked at, each with its line, and the library free for
    Run, a merge or a step's own action while the checks run: its refresh
    holds it only until Covers is done."""
    config, conn, folder, _root = library
    lock = client.app.state.library_lock
    seen = []
    made = cleanup.refresh_checks

    def watched(config, library_, hold):
        checks = made(config, library_, hold)

        def run(cancel, walked, look=checks[0].run):
            seen.append(lock.holders())
            return look(cancel, walked)

        return (cleanup.CleanupCheck(checks[0].doing, run), *checks[1:])

    monkeypatch.setattr(cleanup, "refresh_checks", watched)
    csrf = _csrf(client.get(f"/admin/libraries?library={STL_LIB}").text)

    client.post("/admin/libraries", data={"folder_id": str(STL_LIB), "csrf_token": csrf})

    assert _wait(client.app.state.import_jobs).status == "succeeded"
    assert seen == [[]]
    stages = {s.key: s for s in stages_from_json(library_db.latest_import(conn, folder.id)["stages"])}
    checks = stages["checks"]
    assert (checks.status, checks.completed, checks.total) == ("done", 8, 8)
    assert [line.split(":", 1)[0] for line in checks.lines] == [step.title for step in STEPS]
    assert "Junk: 8 junk files in 2 packs: 439 B." in checks.lines
    tab = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
    junk = check_row(tab, "junk")
    assert "Checked: <time" in junk
