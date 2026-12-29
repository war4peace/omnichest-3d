"""The import wizard.

Admin -> Import -> Add a library walks a library's five steps on one page, each
opening when the one before it is done: the path, reading and its review, the
index, its pack names (tested in test_pack_names_step.py), the thumbnails. The
thumbnails can be skipped, so that the admin first looks through the library or
moves packs around: until the admin answers the last step, the thumbnails are
held, so an index left running overnight does not start a week of rendering.
The step is read from what the import recorded, so leaving the page - or
restarting the server - and coming back finds it where it was."""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_import_review import _import, _latest, _login, _packs
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d import library_db, library_folders
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.admin_common import back_to_import
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

STL_LIB, MODELS, OTHER = 1, 2, 3


@pytest.fixture
def config(tmp_path):
    """stl_lib holds Cat/Elf, adopted and imported long ago. Models, from
    the variable too, holds two categories on disk and nothing in the
    database; Other, a share no library names yet, holds one."""
    config = _config(tmp_path)
    _packs(tmp_path / "stl_lib", {"Cat": ["Elf"]})
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _packs(tmp_path / "Models", {"Cat": ["Dragon", "Wyvern"], "Dog": ["Hound"]}, cubes=2)
    _packs(tmp_path / "Other", {"Bird": ["Owl", "Crow"]})
    return config


def _client(config) -> TestClient:
    conn = _conn(config)
    try:
        if library_db.get_user_by_display_name(conn, "owner") is None:
            admin = library_db.add_user(conn, "owner", "admin")
            library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    finally:
        conn.close()
    client = TestClient(create_app(config))
    client.__enter__()
    client.config = config
    _login(client, "owner")
    return client


@pytest.fixture
def client(config):
    client = _client(config)
    yield client
    client.__exit__(None, None, None)


def _states(page: str) -> dict[int, str]:
    """Each step's state: open, done or closed."""
    return {
        int(number): state
        for state, number in re.findall(r'class="wizard-step wizard-step-(\w+)" id="wizard-step-(\d)"', page)
    }


def _step(page: str, number: int) -> str:
    """One step's <li>, whitespace folded."""
    start = page.index(f'id="wizard-step-{number}"')
    end = page.find('<li class="wizard-step', start + 1)
    return " ".join(page[start : end if end > 0 else None].split())


def _post(client, url: str, **data):
    data["csrf_token"] = _csrf(client.get("/admin/libraries").text)
    return client.post(url, data=data, follow_redirects=False)


def _add(client, path) -> int:
    r = _post(client, "/admin/libraries/add", path=str(path))
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def _read(client, folder_id: int):
    r = _post(client, "/admin/libraries", folder_id=folder_id, back=f"/admin/libraries/add/{folder_id}")
    _wait(client.app.state.import_jobs, timeout=30)
    return r


def _index(client, folder_id: int):
    r = _post(client, f"/admin/libraries/{folder_id}/review/index", back=f"/admin/libraries/add/{folder_id}")
    _wait(client.app.state.import_jobs, timeout=30)
    return r


def _skip_names(client, folder_id: int):
    """The Pack names step answered with Skip, the thumbnails next."""
    return _post(client, f"/admin/libraries/{folder_id}/names/skip", back=f"/admin/libraries/add/{folder_id}")


def _held(config, folder_id: int) -> library_folders.LibraryFolder:
    conn = _conn(config)
    try:
        return library_folders.folder(conn, folder_id)
    finally:
        conn.close()


# --- each step opens only after the one before it ---


def test_each_step_opens_only_after_the_one_before_it(client, tmp_path):
    # The path is chosen and checked on Add a library, before the wizard
    # (tests/unit/test_add_library.py).
    first = client.get("/admin/libraries/add").text
    assert _states(first) == {} and ">Check</button>" in first and "Read it" not in first

    other = _add(client, tmp_path / "Other")
    added = client.get(f"/admin/libraries/add/{other}").text
    assert other == OTHER
    assert _states(added) == {1: "done", 2: "open", 3: "closed", 4: "closed", 5: "closed"}
    assert f"<strong>Other</strong> <code class=\"import-library-path\">{tmp_path / 'Other'}</code>, writable." in (
        _step(added, 1)
    )
    assert ">Read it</button>" in _step(added, 2)

    r = _read(client, other)
    read = client.get(f"/admin/libraries/add/{other}").text
    assert r.headers["location"] == f"/admin/libraries/add/{other}"
    assert _states(read) == {1: "done", 2: "open", 3: "closed", 4: "closed", 5: "closed"}
    assert "<h4>Library pre-check</h4>" in _step(read, 2) and ">Start Indexing</button>" in _step(read, 2)
    assert (
        'title="This action cancels the library pre-check. The library is removed from the tool. '
        'Your data will not be touched.">Cancel</a>'
    ) in " ".join(_step(read, 2).split())
    assert "OMNICHEST_STL_OUT_PATH" not in _step(read, 2)
    assert 'name="back" value="/admin/libraries/add/3"' in _step(read, 2)

    r = _index(client, other)
    indexed = client.get(f"/admin/libraries/add/{other}").text
    assert r.headers["location"] == f"/admin/libraries/add/{other}"
    assert _states(indexed) == {1: "done", 2: "done", 3: "done", 4: "open", 5: "closed"}
    assert "You said it is the right library" not in _step(indexed, 2)  #
    assert ">Skip</button>" in _step(indexed, 4)

    r = _skip_names(client, other)
    named = client.get(f"/admin/libraries/add/{other}").text
    assert r.headers["location"] == f"/admin/libraries/add/{other}"
    assert _states(named) == {1: "done", 2: "done", 3: "done", 4: "done", 5: "open"}
    assert "<strong>2 models pending</strong>, paused until you choose." in _step(named, 5)
    assert ">Start them now</button>" in _step(named, 5) and ">Skip this step</button>" in _step(named, 5)
    assert "Until then, new packs added to this library get no thumbnails either." in _step(named, 5)

    r = _post(client, f"/admin/libraries/{other}/thumbnails/hold", back=f"/admin/libraries/add/{other}")
    answered = client.get(f"/admin/libraries/add/{other}").text
    assert r.headers["location"] == f"/admin/libraries/add/{other}"
    assert _states(answered) == {1: "done", 2: "done", 3: "done", 4: "done", 5: "done"}
    assert "“Other” is in." in " ".join(answered.split())
    # No word beside a step's title: its own lines say how it ended.
    assert "wizard-step-word" not in _step(answered, 5)
    # Its Thumbnails stage draws the Prepare tab's line.
    assert '<span class="pipeline-state">Paused.</span>' in _step(answered, 5)
    assert '<span class="pipeline-items">2 models pending.</span>' in _step(answered, 5)
    assert ">Start them now</button>" in _step(answered, 5)
    assert _latest(client.config, other)["thumbnails_answered_by"] is not None
    assert _held(client.config, other).thumbnails_held_at is not None


def _about(step: str) -> str:
    """What a step does, in the mark after its title, and its mark."""
    head = step.split("</h3>")[0]
    mark = head[head.index('class="help-mark"') :].split("</button>")[0][-1]
    return head[head.index('<span class="help-text"') :] + mark


def test_a_closed_step_says_what_it_will_do_and_offers_nothing(client, tmp_path):
    """What each step does is in an (i) after its title, whatever its
    state. Its body says nothing until it opens."""
    page = client.get(f"/admin/libraries/add/{MODELS}").text

    assert "Reading lists every pack folder in it" in _about(_step(page, 2)) and _about(_step(page, 2))[-1] == "i"
    assert "Reads every file's contents" in _about(_step(page, 3)) and _about(_step(page, 3))[-1] == "i"
    assert "pack folders can be renamed by the rules that name new downloads" in _about(_step(page, 4))
    assert "Paused until you choose" in _about(_step(page, 5))
    assert "The larger the library is, the longer rendering takes." in _about(_step(page, 5))
    assert "help-mark" not in _step(page, 1)
    for number in (3, 4, 5):
        assert "<form" not in _step(page, number)
        assert _step(page, number).split('<div class="wizard-step-body">')[1].split("</div>")[0].strip() == ""
    head = " ".join(page.split("<h2>")[1].split("</h2>")[0].split())
    assert head.startswith("Add a library: Models <span class=\"help\">") and "Five steps, each opening when" in head


def test_the_wizard_s_steps_name_no_durations(client):
    """No guessed durations on a page. Step 2 said "minutes, where the
    index takes hours" - a guess about someone else's library, written
    the day before the rule."""
    page = client.get(f"/admin/libraries/add/{MODELS}").text

    for number in (1, 2, 3, 4, 5):
        visible = re.sub(r"<script.*?</script>", " ", _step(page, number), flags=re.S)
        text = " ".join(re.sub(r"<[^>]+>", " ", visible).split())
        assert not re.search(r"\b(seconds?|minutes?|hours?|days?|weeks?|about a)\b", text, re.I), (number, text)


# --- the path ---


def test_a_refused_path_shows_its_message_and_keeps_what_was_typed(client, tmp_path):
    nowhere = tmp_path / "nowhere"
    inside = tmp_path / "stl_lib" / "Cat"

    missing = _post(client, "/admin/libraries/add", path=str(nowhere))
    nested = _post(client, "/admin/libraries/add", path=str(inside))

    assert missing.status_code == 200
    page = " ".join(missing.text.split())
    assert f"There is no folder at {nowhere} inside the container" in page
    assert f'value="{nowhere}"' in page and 'aria-invalid="true"' in page
    assert f"{inside} is inside the library “stl_lib”" in " ".join(nested.text.split())
    assert f'value="{inside}"' in nested.text
    conn = _conn(client.config)
    try:
        assert len(library_folders.folders(conn)) == 2
    finally:
        conn.close()


def test_the_settings_page_adds_no_library(client):
    """What is a library's own is on the Libraries page."""
    settings = " ".join(client.get("/admin/settings").text.split())

    assert "/admin/libraries/add" not in settings and "Forget this library" not in settings
    assert client.post("/admin/settings/libraries/add", data={"path": "/x"}).status_code in (404, 405)


def test_the_import_page_has_the_way_in(client):
    page = client.get("/admin/libraries").text

    assert '<a class="button import-tabs-add" href="/admin/libraries/add">Add a library</a>' in page


# --- a variable's library enters at step 2 ---


def test_a_variables_library_enters_at_reading(client, tmp_path):
    wizard = client.get(f"/admin/libraries/add/{MODELS}").text
    section = " ".join(client.get("/admin/libraries").text.split())
    section = section[section.index(f'id="import-library-{MODELS}"') :]

    assert _states(wizard) == {1: "done", 2: "open", 3: "closed", 4: "closed", 5: "closed"}
    assert "Named in <code>OMNICHEST_STL_OUT_PATH</code>." in _step(wizard, 1)
    assert "Being added step by step: step 2 of 5, reading." in section
    assert ">Read it</button>" in _step(wizard, 2)
    # The tab leads to both ways to add it, its path filled in.
    path = quote(str(tmp_path / "Models"), safe="")
    assert f'<a class="button" href="/admin/libraries/add?path={path}">Add library…</a>' in section

    r = _read(client, MODELS)

    assert r.headers["location"] == f"/admin/libraries/add/{MODELS}"
    assert "<h4>Library pre-check</h4>" in client.get(f"/admin/libraries/add/{MODELS}").text


def test_a_library_not_coming_in_by_a_first_reading_has_no_wizard(client):
    imported = client.get(f"/admin/libraries/add/{STL_LIB}", follow_redirects=False)

    assert imported.status_code == 303
    assert imported.headers["location"] == f"/admin/libraries?library={STL_LIB}"
    assert "Being added step by step" not in _section_of(client, STL_LIB)
    assert client.get("/admin/libraries/add/99").status_code == 404


def _section_of(client, folder_id: int) -> str:
    # The library's own tab (the Libraries page's tabs): the page draws
    # one library's panel at a time.
    page = " ".join(client.get(f"/admin/libraries?library={folder_id}").text.split())
    return page[page.index(f'id="import-library-{folder_id}"') :]


# --- leaving and coming back ---


def test_leaving_and_coming_back_shows_the_step_reached(config, tmp_path):
    client = _client(config)
    try:
        other = _add(client, tmp_path / "Other")
        _read(client, other)
    finally:
        client.__exit__(None, None, None)

    # A restart: the page is drawn from what the import recorded.
    client = _client(config)
    try:
        back = client.get(f"/admin/libraries/add/{other}").text
        assert _states(back) == {1: "done", 2: "open", 3: "closed", 4: "closed", 5: "closed"}
        assert "<h4>Library pre-check</h4>" in back
        assert "step 2 of 5, reading" in _section_of(client, other)
        _index(client, other)
    finally:
        client.__exit__(None, None, None)

    client = _client(config)
    try:
        back = client.get(f"/admin/libraries/add/{other}").text
        assert _states(back) == {1: "done", 2: "done", 3: "done", 4: "open", 5: "closed"}
        assert "step 4 of 5, pack names." in _section_of(client, other)
        _skip_names(client, other)
    finally:
        client.__exit__(None, None, None)

    client = _client(config)
    try:
        back = client.get(f"/admin/libraries/add/{other}").text
        assert _states(back) == {1: "done", 2: "done", 3: "done", 4: "done", 5: "open"}
        assert "step 5 of 5, thumbnails: they wait for your answer" in _section_of(client, other)
        _post(client, f"/admin/libraries/{other}/thumbnails/start", back=f"/admin/libraries/add/{other}")
        assert "Being added step by step" not in _section_of(client, other)
        assert _states(client.get(f"/admin/libraries/add/{other}").text)[5] == "done"
    finally:
        client.__exit__(None, None, None)


@pytest.fixture
def reading_that_waits(monkeypatch):
    """A reading that blocks until released - long enough to be paused."""
    release, entered = threading.Event(), threading.Event()

    def slow_discover(config, tracker, cancel, conn):
        entered.set()
        while not release.is_set() and not cancel.is_set():
            time.sleep(0.01)
        return []

    monkeypatch.setattr(import_mod, "_discover", slow_discover)
    yield entered, release
    release.set()


def test_pause_and_resume_come_back_to_the_wizard(client, reading_that_waits):
    entered, release = reading_that_waits
    _post(client, "/admin/libraries", folder_id=MODELS, back=f"/admin/libraries/add/{MODELS}")
    assert entered.wait(5)
    running = client.get(f"/admin/libraries/add/{MODELS}").text
    assert 'hx-get="/admin/libraries/add/2/status"' in running  # polled while it reads
    assert ">Pause</button>" in _step(running, 2)
    assert f'name="back" value="/admin/libraries/add/{MODELS}"' in _step(running, 2)

    paused = _post(client, "/admin/jobs/import/cancel", back=f"/admin/libraries/add/{MODELS}")
    _wait(client.app.state.import_jobs)
    page = client.get(f"/admin/libraries/add/{MODELS}").text

    assert paused.headers["location"] == f"/admin/libraries/add/{MODELS}"
    assert _states(page)[2] == "open" and ">Resume</button>" in _step(page, 2)
    assert "Paused by an admin: Resume carries on from where it stopped." in _step(page, 2)
    assert 'hx-get="/admin/libraries/add/2/status"' not in page

    release.set()
    resumed = _post(client, "/admin/libraries", folder_id=MODELS, back=f"/admin/libraries/add/{MODELS}")
    _wait(client.app.state.import_jobs)
    assert resumed.headers["location"] == f"/admin/libraries/add/{MODELS}"


def test_a_start_the_slot_refuses_says_so_on_the_wizard(client, reading_that_waits):
    entered, _release = reading_that_waits
    other = _add(client, client.config.stl_out_path.parent / "Other")
    _post(client, "/admin/libraries", folder_id=MODELS)
    assert entered.wait(5)

    waiting = client.get(f"/admin/libraries/add/{other}").text
    refused = _post(client, "/admin/libraries", folder_id=other, back=f"/admin/libraries/add/{other}")
    # Another can be added meanwhile: the reading holds its own library
    # alone.
    blocked = _post(client, "/admin/libraries/add", path=str(client.config.stl_out_path.parent / "Elsewhere"))

    assert 'hx-get="/admin/libraries/add/3/status"' in waiting  # polled until the slot frees
    assert "Waiting: “Models” is being added</button>" in _step(waiting, 2)
    assert refused.headers["location"] == f"/admin/libraries/add/{other}" and said_by(refused) == {"busy": "import"}
    notice = client.get(refused.headers["location"]).text
    assert 'class="job-busy"' in notice
    assert "There is no folder at" in blocked.text and "being walked or moved" not in blocked.text


def test_a_return_address_is_only_ever_a_wizard_page():
    assert back_to_import("/admin/libraries/add/3") == "/admin/libraries/add/3"
    for forged in ("", "/packs", "//evil.example/admin/libraries/add/3", "/admin/libraries/add/3x",
                   "/admin/libraries/add/3?x=1", "https://evil.example/admin/libraries/add/3"):
        assert back_to_import(forged, "/admin/libraries") == "/admin/libraries"


# --- the thumbnails: held until answered ---


def test_a_first_reading_holds_the_thumbnails_until_answered(client):
    _read(client, MODELS)
    held = _held(client.config, MODELS)
    assert held.thumbnails_held_at is not None and held.thumbnails_held_by is not None

    _index(client, MODELS)
    _skip_names(client, MODELS)

    # Nothing was handed to the backfill: the stage says held, and its
    # slot never ran.
    assert client.app.state.thumbnail_backfill_jobs.current is None
    page = client.get(f"/admin/libraries/add/{MODELS}").text
    assert _states(page)[5] == "open" and "models pending</strong>, paused until you choose." in _step(page, 5)
    assert _latest(client.config, MODELS)["thumbnails_answered_at"] is None


def test_start_them_now_releases_and_renders(client):
    _read(client, MODELS)
    _index(client, MODELS)

    r = _post(client, f"/admin/libraries/{MODELS}/thumbnails/start", back=f"/admin/libraries/add/{MODELS}")
    job = _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    assert r.headers["location"] == f"/admin/libraries/add/{MODELS}"
    assert job.status == "succeeded", job.error
    assert _held(client.config, MODELS).thumbnails_held_at is None
    assert _latest(client.config, MODELS)["thumbnails_answered_at"] is not None
    _skip_names(client, MODELS)
    page = client.get(f"/admin/libraries/add/{MODELS}").text
    assert _states(page)[5] == "done" and ">Start them now</button>" not in page
    assert "wizard-step-word" not in _step(page, 5)


def test_a_started_librarys_stage_never_says_it_is_held(client):
    """The line written at the hand-off said held; once started it is not."""
    _read(client, MODELS)
    _index(client, MODELS)

    _post(client, f"/admin/libraries/{MODELS}/thumbnails/start", back=f"/admin/libraries/add/{MODELS}")

    for page in (client.get(f"/admin/libraries/add/{MODELS}").text, client.get("/admin/libraries").text):
        assert "Thumbnails are held for this library: start them here" not in page
    _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)


def test_a_press_on_the_import_page_answers_too(client):
    _read(client, MODELS)
    _index(client, MODELS)

    r = _post(client, f"/admin/libraries/{MODELS}/thumbnails/hold")

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    assert _latest(client.config, MODELS)["thumbnails_answered_at"] is not None
    # Still asked its pack names, which come first; then it is in.
    assert _states(client.get(f"/admin/libraries/add/{MODELS}").text)[4] == "open"
    _skip_names(client, MODELS)
    assert _states(client.get(f"/admin/libraries/add/{MODELS}").text)[5] == "done"


def test_a_press_before_the_index_finished_answers_nothing(client):
    _read(client, MODELS)

    _post(client, f"/admin/libraries/{MODELS}/thumbnails/start")

    assert _latest(client.config, MODELS)["thumbnails_answered_at"] is None
    assert _held(client.config, MODELS).thumbnails_held_at is None


def test_a_library_released_before_its_index_finished_is_not_asked(client):
    """Whoever released them, there is nothing left to ask: the import
    hands them off as any import does."""
    _read(client, MODELS)
    _post(client, f"/admin/libraries/{MODELS}/thumbnails/start")
    _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    _index(client, MODELS)
    _skip_names(client, MODELS)

    assert _states(client.get(f"/admin/libraries/add/{MODELS}").text)[5] == "done"


def test_a_hold_already_there_keeps_its_moment_and_admin(config):
    conn = _conn(config)
    try:
        library_db.hold_library_folder_thumbnails(conn, MODELS, None)
        before = library_folders.folder(conn, MODELS).thumbnails_held_at
    finally:
        conn.close()
    time.sleep(0.01)

    _import(config, MODELS)

    after = _held(config, MODELS)
    assert (after.thumbnails_held_at, after.thumbnails_held_by) == (before, None)


def test_an_import_that_is_not_a_first_reading_holds_nothing(config):
    _import(config, STL_LIB)

    assert _held(config, STL_LIB).thumbnails_held_at is None


# --- the schema ---


def test_a_database_at_schema_44_gains_the_answer(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        conn.execute("DROP INDEX IF EXISTS idx_library_imports_thumbnails_answered_by")
        conn.execute("ALTER TABLE library_imports DROP COLUMN thumbnails_answered_by")
        conn.execute("ALTER TABLE library_imports DROP COLUMN thumbnails_answered_at")
        conn.execute(
            "INSERT INTO library_imports (id, started_at, status, stages, folder_id) "
            "VALUES (7, 'x', 'finished', '[]', 1)"
        )
        conn.execute("PRAGMA user_version = 44")
        conn.commit()
        library_db.initialize_schema(conn)
        row = conn.execute("SELECT * FROM library_imports").fetchone()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(library_imports)")}
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 45
    assert (row["id"], row["status"], row["thumbnails_answered_at"], row["thumbnails_answered_by"]) == (
        7, "finished", None, None
    )
    assert "idx_library_imports_thumbnails_answered_by" in indexes
