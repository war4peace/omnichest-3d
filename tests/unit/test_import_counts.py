"""The Libraries page's counts, in one vocabulary and accounted for.

*"Imported 10/9/2026. 12,847 packs, all indexed: 1,005,827 files."
Then: "11787 pack folder(s): 11787 adopted (729685 model(s))." ... "8672
cover(s) rendered across 8672 pack(s)." When someone looks at this page's
information it generates confusion. The file count increases, but it's
not clear why. The pack count decreases, but it's also not clear why. The
cover count displays a number, but doesn't say what is wrong with the
rest of the packs."* The two live imports' stored lines are here as they
are in the database, read back into counts and drawn in today's words;
today's counts sit beside them with what changed since."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tests.unit.test_import_tabs import STL_LIB, _packs, _page, client  # noqa: F401 - the fixture
from tests.unit.test_library_writers import _conn
from omnichest3d import library_db
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.library_import import (
    StageState,
    covers_line,
    discover_line,
    index_line,
    library_at_finish,
    shown_lines,
    since_line,
)
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import times_ago

# A library's first reading, as stored.
MODELS_STAGES = [
    StageState(
        "discover", status="done", total=11787, lines=("11787 pack folder(s): 11787 adopted (729685 model(s)).",)
    ),
    StageState(
        "index",
        status="done",
        total=11787,
        lines=("11787 pack(s) indexed: 1006118 file(s) read, 14.40 TB at 149.02 MB/s; 0 unchanged, not read again.",),
    ),
    StageState("covers", status="done", total=8672, lines=("8672 cover(s) rendered across 8672 pack(s).",)),
    StageState(
        "thumbnails",
        status="background",
        lines=("Thumbnails are held for this library: start them here when it is ready.",),
    ),
]
# An import of a library whose every pack is known, none indexed yet.
STL_LIB_STAGES = [
    StageState("discover", status="done", lines=("334 pack folder(s): 0 adopted, 0 re-synced, 334 unchanged.",)),
    StageState(
        "index",
        status="done",
        lines=("334 pack(s) indexed: 22937 file(s) read, 487.97 GB at 151.99 MB/s; 0 unchanged, not read again.",),
    ),
    StageState("covers", status="done", lines=("Nothing was waiting to be rendered.",)),
]


def _shown(stages):
    return {stage.key: shown_lines(stage, stages)[0] for stage in stages if stage.key != "thumbnails"}


def test_a_large_import_reads_as_counts_that_add_up():
    assert _shown(MODELS_STAGES) == {
        "discover": "Found 11,787 pack folders, all new: 11,787 packs added, with 729,685 models.",
        "index": "Read all 11,787 packs, none indexed yet: 1,006,118 files, 14.40 TB at 149.02 MB/s.",
        # Every pack accounted for: a first reading made every cover there is.
        "covers": "8,672 of the 11,787 packs had a cover from a picture of their own. "
        "The other 3,115 had none, and show a model's thumbnail instead.",
    }
    assert library_at_finish(MODELS_STAGES) == (11787, 1006118)


def test_today_s_counts_say_what_changed_since_the_import():
    """1,062 folders moved out of their packs, two packs gone, 291 files
    fewer."""
    since = since_line(library_at_finish(MODELS_STAGES), 12847, 1005827, {"split": 1062})

    assert since == "1,060 more packs (1,062 split off from other packs by folder moves, 2 removed) and 291 fewer files"


def test_stl_lib_s_import_reads_as_counts_that_add_up():
    assert _shown(STL_LIB_STAGES) == {
        "discover": "Found 334 pack folders, all unchanged.",
        "index": "Read all 334 packs, none indexed yet: 22,937 files, 487.97 GB at 151.99 MB/s.",
        "covers": "No cover was waiting to be made: every picture chosen for one was drawn already.",
    }
    since = since_line(library_at_finish(STL_LIB_STAGES), 393, 28916, {"run": 76, "merge": 3})

    assert since == "59 more packs (76 filed by runs, 3 made by merging packs, 20 removed) and 5,979 more files"


@pytest.mark.parametrize(
    ("then", "packs", "files", "added", "said"),
    [
        ((10, 100), 10, 100, {}, None),
        ((10, 100), 10, 100, {"run": 2}, "as many packs (2 filed by runs, 2 removed)"),
        ((10, 100), 9, 90, {}, "1 fewer pack (1 removed) and 10 fewer files"),
        ((10, 100), 11, 100, {}, "1 more pack (1 from another library)"),
        ((10, None), 12, 120, {"reconcile": 2}, "2 more packs (2 found on the share by a reading)"),
        ((None, None), 12, 120, {"run": 2}, None),
    ],
)
def test_the_change_since_is_counted_and_what_is_left_over_is_gone(then, packs, files, added, said):
    assert since_line(then, packs, files, added) == said


@pytest.mark.parametrize(
    ("counts", "said"),
    [
        (
            {"made": 3, "packs": 10, "with_cover": 7, "with_picture": 9, "files": 0},
            "7 of the 10 packs had a cover from a picture of their own, 3 of them made by this import. "
            "The other 3 show a model's thumbnail instead: 1 had no picture of their own, and 2 had one "
            "that could not be drawn.",
        ),
        (
            {"made": 0, "packs": 4, "with_cover": 4, "with_picture": 4},
            "All 4 packs had a cover from a picture of their own.",
        ),
        (
            {"made": 1, "packs": 1, "with_cover": 1, "with_picture": 1},
            "Its pack had a cover from a picture of its own.",
        ),
        (
            {"made": 0, "packs": 1, "with_cover": 0, "with_picture": 0},
            "Its pack had no cover from a picture of its own: it shows a model's thumbnail instead.",
        ),
        ({"made": 0, "packs": 0, "with_cover": 0, "with_picture": 0}, "No pack to make a cover for."),
        ({"made": 5, "tried": 6}, "Made 5 covers, each from a picture in its pack."),
    ],
)
def test_the_covers_line_accounts_for_every_pack(counts, said):
    assert covers_line(counts) == said


@pytest.mark.parametrize(
    ("counts", "said"),
    [
        (
            {"packs": 5, "files_read": 412, "files_unchanged": 0, "bytes_read": 3 * 1024**3, "seconds": 20,
             "library_packs": 334},
            "Read the 5 packs not indexed yet: 412 files, 3.22 GB at 161.06 MB/s. The other 329 were indexed already.",
        ),
        (
            {"packs": 2, "files_read": 9, "files_unchanged": 1, "size": "1.00 KB", "speed": "1.00 KB/s",
             "library_packs": 3},
            "Read the 2 packs not indexed yet: 9 files, 1.00 KB at 1.00 KB/s. The other one was indexed already. "
            "1 file had been read before and had not changed, so it was not read again.",
        ),
        ({"packs": 0, "files_read": 0, "library_packs": 7}, "Every pack was indexed already: nothing to read."),
    ],
)
def test_the_index_line_says_what_an_import_made_again_read(counts, said):
    assert index_line(counts) == said


def test_the_discovery_line_names_each_count_that_is_not_0():
    counts = {"found": 100, "adopted": 5, "adopted_models": 312, "moved": 2, "resynced": 10, "unchanged": 83}

    assert discover_line(counts) == (
        "Found 100 pack folders: 5 new (added, with 312 models), 2 moved by hand, 10 changed (read again), "
        "83 unchanged."
    )
    assert discover_line({"found": 1, "adopted": 1, "adopted_models": 1}) == (
        "Found 1 pack folder, new: 1 pack added, with 1 model."
    )


def test_a_failed_stage_keeps_its_error():
    stage = StageState("covers", status=import_mod.FAILED, lines=("OSError: gone",), counts=(("made", 1),))

    assert shown_lines(stage) == ["OSError: gone"]


def test_an_old_covers_failure_line_reads_in_today_s_words():
    stage = StageState(
        "covers",
        status="done",
        lines=("2 cover(s) rendered across 3 pack(s).", "1 pack(s) produced nothing: 1 unreadable."),
    )

    assert shown_lines(stage) == ["Made 2 covers, each from a picture in its pack.", "Not drawn: 1 unreadable."]


def _refreshed(conn) -> None:
    """stl_lib's import made again, as a refresh after it."""
    columns = [row[1] for row in conn.execute("PRAGMA table_info(library_imports)") if row[1] != "id"]
    listed = ", ".join(columns)
    conn.execute(
        f"INSERT INTO library_imports ({listed}) SELECT {listed} FROM library_imports WHERE folder_id = ?", (STL_LIB,)
    )


def test_the_page_says_today_s_counts_and_what_changed_since(client, tmp_path, monkeypatch):  # noqa: F811
    """stl_lib imported with one pack, then refreshed; a reading since
    found another, as its run id says. The refresh is dated back, and the
    pack it found with it, so the reading's second is after it. The line
    counts from the last refresh, a time ago."""
    monkeypatch.setattr(times_ago, "now", lambda: datetime(2026, 1, 2, 3, 0, tzinfo=timezone.utc))
    conn = _conn(client.config)
    try:
        with conn:
            _refreshed(conn)
            conn.execute(
                "UPDATE library_imports SET finished_at = '2026-01-01T00:00:00+00:00' WHERE folder_id = ?", (STL_LIB,)
            )
            conn.execute("UPDATE packs SET run_id = 'reconcile-20251231T000000Z' WHERE folder_id = ?", (STL_LIB,))
        _packs(tmp_path / "stl_lib", {"Cat": ["Gnome"]})
        reconcile_library(client.config, folder_id=STL_LIB)
        assert library_db.packs_added_since(conn, STL_LIB, "2026-01-01T00:00:00+00:00") == {"reconcile": 1}
    finally:
        conn.close()

    page = _page(client, f"?library={STL_LIB}")
    panel = page[page.index('id="import-library-1"') :]

    assert "Today: <strong>2 packs</strong>, 1 indexed, holding 1 file." in panel
    assert (
        'Since the last refresh, <time datetime="2026-01-01T00:00:00+00:00" data-ago title="2026-01-01 00:00 UTC">'
        "1 day ago</time>: 1 more pack (1 found on the share by a reading)." in panel
    )
    # The import's own lines are not drawn.
    assert "Imported <time" not in panel and "Found 1 pack folder" not in panel


def test_nothing_is_said_of_a_change_when_there_was_none(client):  # noqa: F811
    conn = _conn(client.config)
    try:
        with conn:
            _refreshed(conn)
    finally:
        conn.close()
    panel = _page(client, f"?library={STL_LIB}")

    assert "Today: <strong>1 pack</strong>" in panel and "Since the last refresh" not in panel
    assert "Never refreshed." not in panel


def test_a_library_only_added_says_never_refreshed_alone(client, tmp_path):  # noqa: F811
    """Adding a library is not refreshing it. A library only added says
    *Never refreshed.*, without what changed since it was added: the
    counts begin with its first refresh."""
    conn = _conn(client.config)
    try:
        with conn:
            conn.execute(
                "UPDATE library_imports SET finished_at = '2026-01-01T00:00:00+00:00' WHERE folder_id = ?", (STL_LIB,)
            )
            conn.execute("UPDATE packs SET run_id = 'reconcile-20251231T000000Z' WHERE folder_id = ?", (STL_LIB,))
        _packs(tmp_path / "stl_lib", {"Cat": ["Gnome"]})
        reconcile_library(client.config, folder_id=STL_LIB)
    finally:
        conn.close()
    panel = _page(client, f"?library={STL_LIB}")

    assert '<p class="meta import-since">Never refreshed.</p>' in panel
    assert "1 more pack" not in panel and "Since the last refresh" not in panel
    tab = panel[panel.index('class="import-tabs"') :]
    assert 'Added <time datetime="2026-01-01T00:00:00+00:00" data-ago' in tab
