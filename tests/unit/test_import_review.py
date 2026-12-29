"""The review after a library's first reading.

A library's first import - begun while it holds no packs - stops after
discovery and waits for the admin to say it is the right library, since
the path may be wrong, asked before a day of indexing. Nothing resumes
past it, the intake gate stays closed, viewers see none of it, its
thumbnails wait, and nothing but its own import walks it. *Start
Indexing* goes on with the same import; *Cancel* forgets it, and takes a
library added on the page off the list."""

from __future__ import annotations

import json
import re
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_thumbnailing import _write_cube_stl
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d import library_db, library_folders
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.report.render import format_size_short
from omnichest3d.execution import import_review
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

STL_LIB, MODELS = 1, 2


def _packs(root, layout: dict[str, list[str]], cubes: int = 1) -> None:
    """Category -> pack names, each pack holding `cubes` real cubes."""
    for category, names in layout.items():
        for name in names:
            pack = root / category / name
            pack.mkdir(parents=True)
            for n in range(cubes):
                _write_cube_stl(pack / f"cube{n}.stl")


def _import(config, folder_id: int):
    return import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=folder_id
    )


def _summary(config, folder_id: int) -> import_review.ReviewSummary:
    conn = _conn(config)
    try:
        return import_review.summary(
            conn, library_folders.folder(conn, folder_id), library_db.latest_import(conn, folder_id)
        )
    finally:
        conn.close()


def _latest(config, folder_id: int) -> sqlite3.Row:
    conn = _conn(config)
    try:
        return library_db.latest_import(conn, folder_id)
    finally:
        conn.close()


@pytest.fixture
def config(tmp_path):
    """stl_lib holds Cat/Elf, adopted and imported long ago; Models holds
    two categories on disk and nothing in the database, and a loose file
    where a category belongs."""
    config = _config(tmp_path)
    _packs(tmp_path / "stl_lib", {"Cat": ["Elf"]})
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _packs(tmp_path / "Models", {"Cat": ["Dragon", "Wyvern"], "Dog": ["Hound"]}, cubes=2)
    (tmp_path / "Models" / "notes.txt").write_text("not a category")
    return config


@pytest.fixture
def in_review(config):
    _import(config, MODELS)
    return config


# --- a first reading stops, a second does not ---


def test_a_first_reading_stops_after_discovery_and_waits_for_review(config):
    summary = _import(config, MODELS)

    latest = _latest(config, MODELS)
    stages = {s.key: s for s in import_mod.stages_from_json(latest["stages"])}
    assert latest["status"] == "review" and latest["review_wanted"] == 1 and latest["reviewed_at"] is None
    assert [stages[k].status for k in ("discover", "index", "covers", "thumbnails")] == [
        "done", "pending", "pending", "pending"
    ]
    assert stages["discover"].skipped_count == 1 and stages["discover"].skipped == (
        "notes.txt (category level: not a directory)",
    )
    assert summary.startswith("Read 3 pack folders. Nothing is indexed until you say this is the right library")
    conn = _conn(config)
    try:
        assert library_db.count_unindexed_packs(conn, MODELS) == 3
        assert library_folders.folder(conn, MODELS).in_review
        assert not library_folders.folder(conn, STL_LIB).in_review
    finally:
        conn.close()


def test_import_again_of_a_library_already_read_runs_straight_through(config):
    _import(config, STL_LIB)

    latest = _latest(config, STL_LIB)
    assert latest["status"] == "finished" and latest["review_wanted"] == 0


def test_an_import_started_over_an_unanswered_review_is_refused(in_review):
    with pytest.raises(import_mod.ImportAwaitsReview, match="waits for your review"):
        _import(in_review, MODELS)

    assert _latest(in_review, MODELS)["status"] == "review"


def test_an_answered_review_goes_on_from_the_index_and_discovery_is_not_done_again(in_review, monkeypatch):
    conn = _conn(in_review)
    try:
        assert library_db.review_import(conn, _latest(in_review, MODELS)["id"], None)
    finally:
        conn.close()
    walked = []
    real = import_mod._discover
    monkeypatch.setattr(import_mod, "_discover", lambda *a: walked.append(1) or real(*a))

    _import(in_review, MODELS)

    latest = _latest(in_review, MODELS)
    assert latest["status"] == "finished" and latest["index_finished_at"] is not None
    assert latest["reviewed_at"] is not None
    assert walked == []
    conn = _conn(in_review)
    try:
        assert library_db.count_unindexed_packs(conn, MODELS) == 0
        assert not library_folders.folder(conn, MODELS).in_review
    finally:
        conn.close()


def test_a_first_reading_paused_in_discovery_still_stops_for_review(config, monkeypatch):
    cancel = threading.Event()
    tracker = import_mod.ImportTracker()
    real = import_mod._discover

    def stop(*a):
        # What the Pause route does, once the import has begun.
        tracker.pause_requested = True
        cancel.set()
        return real(*a)

    monkeypatch.setattr(import_mod, "_discover", stop)
    import_mod.run_library_import(
        config, tracker, cancel=cancel, start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=MODELS
    )
    assert _latest(config, MODELS)["status"] == "paused"
    monkeypatch.setattr(import_mod, "_discover", real)

    _import(config, MODELS)  # Resume: the packs are there now, and it is still the first reading

    assert _latest(config, MODELS)["status"] == "review"


# --- the gate, a restart, the backfill, the other passes ---


def test_the_gate_stays_closed_with_its_sentence(in_review):
    conn = _conn(in_review)
    try:
        refusal = import_mod.intake_refusal(conn)
    finally:
        conn.close()

    assert refusal == "“Models” waits for its review: say whether it is the right library on the Libraries page."


def test_a_restart_leaves_it_in_review(in_review):
    with TestClient(create_app(in_review)) as client:
        job = client.app.state.import_jobs.current

    assert job is None
    assert _latest(in_review, MODELS)["status"] == "review"


def test_its_thumbnails_wait_and_nothing_is_written_into_it(in_review, tmp_path):
    generate_missing_thumbnails(in_review)

    conn = _conn(in_review)
    try:
        rendered = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT p.folder_id, COUNT(t.model_id) FROM models m JOIN packs p ON p.id = m.pack_id "
                "LEFT JOIN images.thumbnails t ON t.model_id = m.id GROUP BY p.folder_id"
            )
        }
        missing = library_db.count_models_missing_thumbnails(conn, ("stl",))
    finally:
        conn.close()
    assert rendered == {STL_LIB: 1, MODELS: 0}
    assert missing == 0  # the six waiting are not counted as left to render
    assert not list((tmp_path / "Models").rglob(IMG_FOLDER_NAME))


def test_every_pass_over_the_libraries_leaves_it_alone(in_review):
    result = reconcile_library(in_review)

    assert result.unavailable == ["Models: waits for its review on the Libraries page"]
    assert result.missing_on_disk == []


# --- the summary ---


def test_the_summary_counts_what_discovery_found(in_review):
    conn = _conn(in_review)
    try:
        library = library_folders.folder(conn, MODELS)
        latest = library_db.latest_import(conn, MODELS)
        summary = import_review.summary(conn, library, latest)
        again = import_review.summary(conn, library, latest)
    finally:
        conn.close()

    assert (summary.packs, summary.models, len(summary.categories)) == (3, 6, 2)
    assert summary.model_bytes > 0 and summary.took is not None
    assert [(category, packs, models) for category, packs, models, _ in summary.categories] == [
        ("Cat", 2, 4),
        ("Dog", 1, 2),
    ]
    # Each category's size is its models', and the line above the table
    # is their sum.
    assert all(size > 0 for *_, size in summary.categories)
    assert sum(size for *_, size in summary.categories) == summary.model_bytes
    assert summary.held_elsewhere == {"Cat": ["stl_lib"]}
    assert summary.skipped_count == 1 and summary.skipped == ("notes.txt (category level: not a directory)",)
    assert sorted(summary.sample) == [("Dragon", "Cat/Dragon"), ("Hound", "Dog/Hound"), ("Wyvern", "Cat/Wyvern")]
    assert again.sample == summary.sample  # the same packs on every poll
    assert summary.subpath_hint is None


def test_the_summary_lists_every_category_the_largest_first(tmp_path, monkeypatch):
    """Every category, in a scroll box."""
    config = _config(tmp_path)
    _packs(tmp_path / "Models", {f"C{n:02}": [f"P{n}a", f"P{n}b", f"P{n}c"][: 1 + n % 3] for n in range(40)})
    monkeypatch.setattr(import_review, "SAMPLE_SIZE", 4)
    _import(config, MODELS)
    summary = _summary(config, MODELS)

    assert len(summary.categories) == 40
    assert [packs for _, packs, _, _ in summary.categories] == [3] * 13 + [2] * 13 + [1] * 14
    assert summary.packs == 3 * 13 + 2 * 13 + 14
    assert len(summary.sample) == 4


@pytest.mark.parametrize(
    ("categories", "small", "hinted"),
    [
        (59, 2, False),  # one library at its own root: 3%
        (323, 184, True),  # at its Miniatures category: 57%
        (1168, 677, True),  # at Fantasy: 58%
        (20, 10, False),  # half is not most
        (20, 11, True),
        (9, 9, False),  # too small to have a shape
    ],
)
def test_the_subpath_hint_is_calibrated_on_a_real_share(categories, small, hinted):
    assert (import_review.subpath_hint(categories, small) is not None) is hinted


def test_the_hint_shows_for_a_path_one_level_too_deep_and_not_for_the_root(tmp_path):
    """The library's own folder taken at one of its categories: each pack
    reads as a category, its subfolders as its packs."""
    config = _config(tmp_path)
    for n in range(12):
        pack = tmp_path / "Models" / f"Pack {n}"
        for part in ("Body", "Base")[: 1 + n % 2]:
            (pack / part).mkdir(parents=True)
            _write_cube_stl(pack / part / "cube.stl")
    _import(config, MODELS)
    deep = _summary(config, MODELS)

    assert deep.small_categories == 12 and deep.subpath_hint.startswith(
        "This looks like a folder inside a library rather than a library: 12 of its 12 top-level folders"
    )


# --- the pages ---


@pytest.fixture
def client(in_review):
    conn = _conn(in_review)
    try:
        admin = library_db.add_user(conn, "owner", "admin")
        library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
        viewer = library_db.add_user(conn, "guest", "viewer")
        library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    finally:
        conn.close()
    with TestClient(create_app(in_review)) as c:
        c.config = in_review
        _login(c, "owner")
        yield c


def _login(client, name: str) -> None:
    client.post(
        "/login",
        data={"display_name": name, "password": "testpass123", "csrf_token": _csrf(client.get("/login").text)},
    )


def _section(client, library: int) -> str:
    # The library's own tab (the Libraries page's tabs): the page draws
    # one library's panel at a time.
    page = " ".join(client.get(f"/admin/libraries?library={library}").text.split())
    return page[page.index(f'id="import-library-{library}"') :]


def _pack_id(client, name: str) -> int:
    conn = _conn(client.config)
    try:
        return conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def test_the_import_page_shows_the_review_and_its_two_answers(client):
    models = _section(client, MODELS)

    assert "<h4>Library pre-check</h4>" in models
    assert "Found: <strong>3 packs</strong> with <strong>6 models</strong>" in models
    assert '<th>Category</th><th class="num">Size</th><th class="num">Packs</th><th class="num">Models</th>' in models
    assert '<div class="import-review-categories">' in models
    assert re.search(
        r'<td>Cat</td> <td class="num">\d+ KB</td> <td class="num">2</td> <td class="num">4</td> <td>stl_lib</td>',
        models,
    )
    assert "<h5>Sample pack names</h5>" in models
    assert (
        f'<h5>Skipped: <a href="/admin/libraries/{MODELS}/skipped" target="_blank" rel="noopener" '
        'title="Every skipped entry, with why">1</a></h5>'
    ) in models
    assert "notes.txt (category level: not a directory)" in models
    assert ">Start Indexing</button>" in models and ">Refresh</a>" in models and ">Cancel</a>" in models
    assert "waits for your review" in models  # the index stage's word
    assert "Import Models</button>" not in models and "Resume adding" not in models
    assert "Forget this library…" not in models
    assert "Start Indexing" not in _section(client, STL_LIB)


def test_each_answer_says_what_it_does_in_its_tooltip(client):
    """A tooltip on each button, and no line under them that guesses how
    long indexing takes."""
    models = _section(client, MODELS)

    assert (
        'title="This action indexes your models into the library. The larger the library is, the longer it '
        'takes to complete. This process can be safely paused and resumed.">Start Indexing</button>'
    ) in models
    assert (
        'title="This action will re-read the source path, if you changed the target library structure '
        '(move/rename files and packs, clean up, rename, etc.)">Refresh</a>'
    ) in models
    # Models is named in OMNICHEST_STL_OUT_PATH: Cancel forgets it, and it stays
    # listed, so its tooltip does not say it is removed.
    assert 'title="This action cancels the library pre-check. Your data will not be touched.">Cancel</a>' in models
    assert "This library is named in <code>OMNICHEST_STL_OUT_PATH</code>" in models
    assert "about a day" not in models and "Refresh after" not in models


def test_under_the_review_the_stage_says_nothing_the_review_says(client):
    """Discovery's line naming the skipped entries, and a first reading's
    0 re-synced and 0 unchanged, are not drawn above the review that
    lists them - and Start thumbnails comes after the review, not before
    it."""
    models = _section(client, MODELS)

    assert "Found 3 pack folders, all new: 3 packs added, with 6 models." in models
    assert "re-synced" not in models and "unchanged" not in models
    assert "1 skipped: " not in models and "see which, and why" not in models
    assert models.index("Start thumbnails") > models.index("<h4>Library pre-check</h4>")


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            "11772 pack folder(s): 11772 adopted (729207 model(s)), 0 re-synced, 0 unchanged.",
            "Found 11,772 pack folders, all new: 11,772 packs added, with 729,207 models.",
        ),
        ("121 pack folder(s): 0 adopted, 0 re-synced, 121 unchanged.", "Found 121 pack folders, all unchanged."),
        (
            "100 pack folder(s): 0 adopted, 2 moved by hand, 10 re-synced, 88 unchanged.",
            "Found 100 pack folders: 2 moved by hand, 10 changed (read again), 88 unchanged.",
        ),
        ("0 pack folder(s): 0 adopted, 0 re-synced, 0 unchanged.", "Found no pack folders."),
    ],
)
def test_a_reading_stored_before_reads_in_todays_words(stored, shown):
    """A reading of an old version was stored before discover_line left
    its 0 counts out, and before the stages kept their counts: its line
    is read back into them, and drawn as one made now. Its line naming
    the skipped entries goes too; the lines after it stay."""
    stage = import_mod.StageState(
        "discover",
        lines=(stored, "1048 skipped: a.csv (category level: not a directory) …", "2 conflict: x"),
        skipped_count=1048,
    )

    assert import_mod.shown_lines(stage) == [shown, "2 conflict: x"]


def test_viewers_do_not_see_its_packs_and_admins_see_them_marked(client):
    dragon, elf = _pack_id(client, "Dragon"), _pack_id(client, "Elf")
    admin_list = client.get("/packs").text
    admin_page = client.get(f"/packs/{dragon}").text

    client.post("/logout", data={"csrf_token": _csrf(client.get("/packs").text)})
    _login(client, "guest")
    viewer_list = client.get("/packs").text

    assert "Dragon" in admin_list and "awaiting review" in admin_list
    assert admin_page.count("awaiting review") == 1
    assert "Dragon" not in viewer_list and "Elf" in viewer_list
    assert client.get(f"/packs/{dragon}").status_code == 404
    assert client.get(f"/packs/{elf}").status_code == 200


def test_index_it_goes_on_with_the_same_import(client):
    latest = _latest(client.config, MODELS)
    csrf = _csrf(client.get("/admin/libraries").text)

    r = client.post(f"/admin/libraries/{MODELS}/review/index", data={"csrf_token": csrf}, follow_redirects=False)
    job = _wait(client.app.state.import_jobs, timeout=30)

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    assert job.status == "succeeded"
    after = _latest(client.config, MODELS)
    assert after["id"] == latest["id"] and after["status"] == "finished"
    assert after["reviewed_by"] is not None
    assert "Library pre-check" not in _section(client, MODELS)


def test_index_it_is_refused_while_a_run_is_going_and_answers_nothing(client):
    release = threading.Event()
    client.app.state.pipeline_jobs.start("run", lambda cancel: release.wait(10) and "")
    try:
        csrf = _csrf(client.get("/admin/libraries").text)
        r = client.post(f"/admin/libraries/{MODELS}/review/index", data={"csrf_token": csrf}, follow_redirects=False)
    finally:
        release.set()
        _wait(client.app.state.pipeline_jobs)

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}" and said_by(r) == {"busy": "pipeline"}
    assert _latest(client.config, MODELS)["reviewed_at"] is None


def test_import_pressed_over_a_review_starts_nothing(client):
    csrf = _csrf(client.get("/admin/libraries").text)

    r = client.post("/admin/libraries", data={"csrf_token": csrf, "folder_id": MODELS}, follow_redirects=False)

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    assert client.app.state.import_jobs.current is None


def test_wrong_library_forgets_one_from_the_variable_and_keeps_it_listed(client):
    popup = client.get(f"/admin/libraries/{MODELS}/forget?remove=1", headers={"HX-Request": "true"}).text
    popup = " ".join(popup.split())
    assert "Forget “Models”</button>" in popup and 'name="remove"' not in popup  # from OMNICHEST_STL_OUT_PATH
    csrf = _csrf(client.get("/admin/libraries").text)

    client.post(f"/admin/libraries/{MODELS}/forget", data={"csrf_token": csrf, "remove": "1"})
    _wait(client.app.state.import_jobs)

    conn = _conn(client.config)
    try:
        library = library_folders.folder(conn, MODELS)
        assert library is not None and library.forgotten_at is not None and not library.in_review
        assert library_db.pack_count_in_library_folder(conn, MODELS) == 0
    finally:
        conn.close()


def test_wrong_library_forgets_and_removes_one_added_on_the_page(client, tmp_path):
    third = tmp_path / "Third"
    _packs(third, {"Owl": ["Barn"]})
    conn = _conn(client.config)
    try:
        added = library_folders.add(conn, client.config, str(third), user_id=None)
    finally:
        conn.close()
    _import(client.config, added.id)
    assert _latest(client.config, added.id)["status"] == "review"
    popup = " ".join(
        client.get(f"/admin/libraries/{added.id}/forget?remove=1", headers={"HX-Request": "true"}).text.split()
    )
    assert "<span hidden data-modal-title>Remove library from the tool?</span>" in popup
    assert (
        "<p>This action removes the library from the tool. <strong>Nothing on the share is touched.</strong></p>"
    ) in popup
    assert (
        "Large libraries take time to be removed from the tool. Meanwhile, you can use the tool normally with "
        "other libraries."
    ) in popup
    assert '<button type="submit" class="danger">Confirm library removal</button>' in popup
    for gone in ("stays where it is", "Add a library", "transaction", "forgetting it again"):
        assert gone not in popup, gone
    csrf = _csrf(client.get("/admin/libraries").text)

    client.post(f"/admin/libraries/{added.id}/forget", data={"csrf_token": csrf, "remove": "1"})
    _wait(client.app.state.import_jobs)

    conn = _conn(client.config)
    try:
        assert library_folders.folder(conn, added.id) is None
        assert library_db.latest_import(conn, added.id) is None
    finally:
        conn.close()
    # How it ended is the progress control's: the library has no tab
    # left.
    panel = " ".join(client.get("/activity/panel").text.split())
    assert "Forgot “Third”: 1 pack" in panel and "it is off the list of libraries" in panel
    assert (third / "Owl" / "Barn" / "cube0.stl").is_file()


# --- read it again: the share changed while it waited ---


def _wait_for_reading(client, timeout: float = 30.0):
    """The import the forget's `then` starts, once it has finished - not
    the forget, which finishes first. (Its row can have the forgotten
    import's id: SQLite gives a deleted highest rowid out again.)"""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.app.state.import_jobs.current
        if job is not None and job.action == "library_import" and job.status != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("the library was not read again")


def test_the_review_offers_to_read_it_again_and_says_what_goes(client):
    models = _section(client, MODELS)
    popup = " ".join(
        client.get(f"/admin/libraries/{MODELS}/forget?again=1", headers={"HX-Request": "true"}).text.split()
    )

    assert f'href="/admin/libraries/{MODELS}/forget?again=1" data-fetch-modal="Read “Models” again?"' in models
    assert "<span hidden data-modal-title>Read “Models” again?</span>" in popup
    # What it does, and nothing of how it goes or how long - the first
    # reading's time is no forecast.
    assert (
        "<p> This action re-reads the full current path tree. <strong>Nothing on the share is touched.</strong> "
        "Re-reading will generate a fresh review. </p>"
    ) in popup
    # Read with the CSRF token taken out: a random token holds "1h" now
    # and then, and is no duration.
    words = re.sub(r'name="csrf_token" value="[^"]*"', "", popup)
    for gone in ("about as long", "1h", "transaction", "waits at"):
        assert gone not in words, gone
    assert "<dt>Packs</dt> <dd>3 in 2 categories</dd>" in popup
    assert '<input type="hidden" name="again" value="1">' in popup and ">Read “Models” again</button>" in popup
    assert 'name="remove"' not in popup


def test_read_it_again_reads_the_share_as_it_is_now(client):
    """A cleanup on the share while the reading waited. A pack moved to
    another category is read where it is now, with no row left where it
    was; a loose file put in a folder is a pack."""
    models = client.config.other_library_paths[0]
    (models / "Dog" / "Hound").rename(models / "Cat" / "Hound")
    (models / "Dog").rmdir()
    (models / "Cat" / "Notes").mkdir()
    (models / "notes.txt").rename(models / "Cat" / "Notes" / "notes.txt")

    r = client.post(
        f"/admin/libraries/{MODELS}/forget",
        data={"csrf_token": _csrf(client.get("/admin/libraries").text), "again": "1"},
        follow_redirects=False,
    )
    job = _wait_for_reading(client)
    second = _latest(client.config, MODELS)

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    conn = _conn(client.config)
    try:
        packs = sorted(row[0] for row in conn.execute("SELECT stl_out_path FROM packs WHERE folder_id = ?", (MODELS,)))
        library = library_folders.folder(conn, MODELS)
    finally:
        conn.close()
    assert packs == [str(models / "Cat" / name) for name in ("Dragon", "Hound", "Notes", "Wyvern")]
    assert library is not None and library.forgotten_at is None and library.thumbnails_held_at is not None
    stage = next(s for s in import_mod.stages_from_json(second["stages"]) if s.key == "discover")
    assert job.status == "succeeded" and second["status"] == "review" and second["review_wanted"]
    assert stage.skipped_count == 0
    assert "Library pre-check" in _section(client, MODELS)


def test_read_it_again_is_only_for_a_reading_in_review(client):
    popup = client.get(f"/admin/libraries/{STL_LIB}/forget?again=1", headers={"HX-Request": "true"}).text

    r = client.post(
        f"/admin/libraries/{STL_LIB}/forget",
        data={"csrf_token": _csrf(client.get("/admin/libraries").text), "again": "1"},
        follow_redirects=False,
    )

    assert "“stl_lib” is not waiting for its review: only a first reading is read again this way." in popup
    assert ">Read “stl_lib” again</button>" not in popup
    assert r.headers["location"] == f"/admin/libraries/{STL_LIB}/forget?again=1"
    assert client.app.state.import_jobs.current is None


def test_the_default_library_may_be_read_again(in_review):
    from omnichest3d.execution.forget_library import forget_refusal

    conn = _conn(in_review)
    try:
        settings_mod = __import__("omnichest3d.settings", fromlist=["settings"])
        settings_mod.save(conn, settings_mod.DEFAULT_LIBRARY, str(MODELS), user_id=None)
        library = library_folders.folder(conn, MODELS)
        plain = forget_refusal(conn, in_review, library)
        again = forget_refusal(conn, in_review, library, again=True)
    finally:
        conn.close()

    assert plain == "“Models” is the default library: choose another one on the Settings page first."
    assert again is None


def test_a_precheck_started_meanwhile_leaves_it_at_read_it(client, monkeypatch):
    """An import never runs beside a pre-check: the reading waits for the
    admin's Read it instead of starting on its own."""
    release = threading.Event()
    client.app.state.pipeline_jobs.start("precheck", lambda cancel: release.wait(10) and "")
    try:
        client.post(
            f"/admin/libraries/{MODELS}/forget",
            data={"csrf_token": _csrf(client.get("/admin/libraries").text), "again": "1"},
        )
        job = _wait(client.app.state.import_jobs, timeout=30)
        import time

        time.sleep(0.3)
        current = client.app.state.import_jobs.current
    finally:
        release.set()
        _wait(client.app.state.pipeline_jobs)

    assert job.status == "succeeded" and current.action == "library_forgetting"
    assert _latest(client.config, MODELS) is None
    assert "Read it</button>" in client.get(f"/admin/libraries/add/{MODELS}").text


# --- what the walk skips: every one, with why ---


def test_a_skip_note_says_what_every_report_said_and_knows_its_kind():
    from omnichest3d.execution import reconcile as rc

    notes = {
        rc.SkipNote("notes.txt", "not a directory", category_level=True): (
            "notes.txt (category level: not a directory)", rc.SKIP_FILE_IN_LIBRARY
        ),
        rc.SkipNote("Cat/loose.stl", "not a directory"): ("Cat/loose.stl (not a directory)", rc.SKIP_FILE_IN_CATEGORY),
        rc.SkipNote(".Trash-1000", "dot-prefixed", category_level=True): (
            ".Trash-1000 (category level: dot-prefixed)", rc.SKIP_HIDDEN
        ),
        rc.SkipNote("Cat/_img_", "generated preview folder"): (
            "Cat/_img_ (generated preview folder)", rc.SKIP_PREVIEWS
        ),
        rc.SkipNote("Cat/_orphaned_2026", "orphan dump folder"): (
            "Cat/_orphaned_2026 (orphan dump folder)", rc.SKIP_ORPHANS
        ),
        rc.SkipNote("Cat/link", "symlink"): ("Cat/link (symlink)", rc.SKIP_LINK),
        rc.SkipNote("Cat", "cannot be listed: permission denied (mode 0700)", category_level=True): (
            "Cat (category level: cannot be listed: permission denied (mode 0700))", rc.SKIP_UNREADABLE
        ),
    }

    for note, (line, kind) in notes.items():
        assert (str(note), note.kind) == (line, kind)


@pytest.fixture
def untidy(config):
    """Models with one of every kind the walk passes over, then read."""
    models = config.other_library_paths[0]
    (models / ".Trash-1000").mkdir()
    (models / "Cat" / "loose (1).stl").write_bytes(b"solid loose")
    (models / "Cat" / "photo.JPG").write_bytes(b"jpg")
    (models / "Dog" / "_img_").mkdir()
    (models / "Dog" / "_orphaned_2026_10_01").mkdir()
    (models / "Dog" / "link").symlink_to(models / "Cat" / "Dragon")
    _import(config, MODELS)
    return config


def test_a_reading_keeps_how_many_of_each_kind_it_skipped(untidy):
    stage = next(s for s in import_mod.stages_from_json(_latest(untidy, MODELS)["stages"]) if s.key == "discover")
    summary = _summary(untidy, MODELS)

    assert stage.skipped_count == 7
    assert stage.skipped_kinds == (
        ("file-in-category", 2), ("file-in-library-folder", 1), ("hidden", 1), ("link", 1), ("orphans", 1),
        ("previews", 1),
    )
    assert summary.skipped_kinds[:2] == ("2 files in a category folder", "1 file in the library's own folder")


def test_a_reading_from_before_the_kinds_were_kept_still_reads(untidy):
    stages = json.loads(_latest(untidy, MODELS)["stages"])
    for stage in stages:
        stage.pop("skipped_kinds", None)

    assert next(s for s in import_mod.stages_from_json(json.dumps(stages)) if s.key == "discover").skipped_kinds == ()


@pytest.fixture
def untidy_client(untidy):
    conn = _conn(untidy)
    try:
        admin = library_db.add_user(conn, "owner", "admin")
        library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
        viewer = library_db.add_user(conn, "guest", "viewer")
        library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    finally:
        conn.close()
    with TestClient(create_app(untidy)) as c:
        c.config = untidy
        _login(c, "owner")
        yield c


def test_the_review_says_each_kind_and_links_the_whole_list(untidy_client):
    models = _section(untidy_client, MODELS)

    assert (
        '<h5>Skipped: <a href="/admin/libraries/2/skipped" target="_blank" rel="noopener" '
        'title="Every skipped entry, with why">7</a></h5>'
    ) in models
    assert "2 files in a category folder; 1 file in the library&#39;s own folder; 1 hidden folder;" in models
    assert "First 7 skipped" not in models  # all seven are listed


def test_a_long_skipped_list_says_it_names_the_first(untidy_client):
    """One library's review named 10 of 1,048: the list says so."""
    conn = _conn(untidy_client.config)
    try:
        latest = library_db.latest_import(conn, MODELS)
        stages = json.loads(latest["stages"])
        discover = next(stage for stage in stages if stage["key"] == "discover")
        discover["skipped"] = discover["skipped"][:3]
        with conn:
            conn.execute("UPDATE library_imports SET stages = ? WHERE id = ?", (json.dumps(stages), latest["id"]))
    finally:
        conn.close()

    models = _section(untidy_client, MODELS)

    assert '<p class="meta">First 3 skipped</p>' in models and "and 4 more." in models


def test_the_list_gives_every_one_by_kind_and_folder_with_why(untidy_client):
    page = " ".join(untidy_client.get(f"/admin/libraries/{MODELS}/skipped").text.split())

    assert "<h2>Skipped in “Models”</h2>" in page
    assert "skipped 7." in page and "the share has changed since" not in page
    for kind in ("file-in-category", "file-in-library-folder", "hidden", "previews", "orphans", "link"):
        assert f'id="skipped-{kind}"' in page
    files = page[page.index('id="skipped-file-in-category"') : page.index('id="skipped-file-in-library-folder"')]
    assert "<h3>2 files in a category folder</h3>" in files and "Only pack folders belong in a category" in files
    assert "By type: 1 .jpg, 1 .stl." in files
    assert "<span>Cat</span>" in files and "<code>loose (1).stl</code>" in files and "<code>photo.JPG</code>" in files
    assert "<span>The library&#39;s own folder</span>" in page and "<code>notes.txt</code>" in page
    assert "<code>_orphaned_2026_10_01</code>" in page and "look through it and file what is wanted" in page
    # A reason the kind does not already say is given beside its entry.
    assert "<code>link</code> <span class=\"meta\">(symlink)</span>" in page


def test_the_list_is_the_share_as_it_is_now(untidy_client):
    (untidy_client.config.other_library_paths[0] / "Cat" / "photo.JPG").unlink()

    page = " ".join(untidy_client.get(f"/admin/libraries/{MODELS}/skipped").text.split())

    assert "<code>photo.JPG</code>" not in page
    assert "skipped 7; the share has changed since." in page


def test_the_list_downloads_as_text(untidy_client):
    r = untidy_client.get(f"/admin/libraries/{MODELS}/skipped.txt")

    assert r.headers["content-disposition"] == 'attachment; filename="skipped-in-Models.txt"'
    lines = r.text.splitlines()
    assert lines[0].startswith(f"# Skipped when “Models” ({untidy_client.config.other_library_paths[0]}) is walked")
    assert "file in a category folder\tCat/loose (1).stl" in lines
    assert "link\tDog/link\tsymlink" in lines
    assert len([line for line in lines if not line.startswith("#")]) == 7


def test_the_stage_links_the_list_after_the_review_too(untidy_client):
    csrf = _csrf(untidy_client.get("/admin/libraries").text)
    untidy_client.post(f"/admin/libraries/{MODELS}/review/index", data={"csrf_token": csrf})
    _wait(untidy_client.app.state.import_jobs, timeout=30)

    models = _section(untidy_client, MODELS)

    assert "Library pre-check" not in models
    # Its one line, once the import's own lines are gone.
    assert (
        "Its last reading skipped 7 items: "
        f'<a href="/admin/libraries/{MODELS}/skipped" target="_blank" rel="noopener">see which, and why</a>.'
    ) in " ".join(models.split())


def test_only_an_admin_sees_the_list(untidy_client):
    untidy_client.post("/logout", data={"csrf_token": _csrf(untidy_client.get("/packs").text)})
    _login(untidy_client, "guest")

    assert untidy_client.get(f"/admin/libraries/{MODELS}/skipped").status_code == 403
    assert untidy_client.get(f"/admin/libraries/{MODELS}/skipped.txt").status_code == 403


# --- the schema ---


def test_a_database_at_schema_43_gains_the_review(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        conn.execute("DROP TABLE library_imports")
        conn.execute(
            "CREATE TABLE library_imports (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, "
            "status TEXT NOT NULL CHECK (status IN ('running', 'paused', 'finished', 'failed')), "
            "stopped_reason TEXT, index_finished_at TEXT, stages TEXT NOT NULL, "
            "started_by INTEGER REFERENCES users(id) ON DELETE SET NULL, "
            "folder_id INTEGER REFERENCES library_folders(id))"
        )
        conn.execute(
            "INSERT INTO library_imports (id, started_at, status, stages, folder_id) "
            "VALUES (7, 'x', 'finished', '[]', 1)"
        )
        conn.execute("PRAGMA user_version = 43")
        conn.commit()
        library_db.initialize_schema(conn)
        row = conn.execute("SELECT * FROM library_imports").fetchone()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.execute("UPDATE library_imports SET status = 'review' WHERE id = 7")
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(library_imports)")}
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 44
    assert (row["id"], row["status"], row["folder_id"], row["review_wanted"], row["reviewed_at"]) == (
        7, "finished", 1, 0, None
    )
    assert {
        "idx_library_imports_folder_id", "idx_library_imports_in_review", "idx_library_imports_started_by"
    } <= indexes


@pytest.mark.parametrize(
    ("num_bytes", "shown"),
    [
        # Sizes, each at the decimals it is worth.
        (1_090_000_000_000, "1.09 TB"),
        (641_300_000_000, "641.3 GB"),
        (814_200_000, "814.2 MB"),
        (659_000, "659 KB"),
        (0, "0 B"),
        (999, "999 B"),
        (1000, "1 KB"),
        # Rounding up to 1,000 of a unit is the next unit's 1.
        (10**9 - 1000, "1.0 GB"),
        (10**6 - 100, "1.0 MB"),
        (2000 * 10**12, "2000.00 TB"),
    ],
)
def test_a_category_size_reads_with_its_unit(num_bytes, shown):
    assert format_size_short(num_bytes) == shown
