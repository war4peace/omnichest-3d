"""The Libraries page's tabs.

Each library is a tab, the one that needs the admin first; the page draws one
library's import at a time, and a finished one folded to a line per stage."""

from __future__ import annotations

import html

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_import_review import _import, _login, _packs
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d import library_db
from omnichest3d.execution.model_checks import CHECK_ACTION
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import cleanup
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.pipeline_jobs import JobState
from tests.said import visit

STL_LIB, MODELS = 1, 2


@pytest.fixture
def client(tmp_path):
    """stl_lib imported long ago; Models read for the first time, so in
    review."""
    config = _config(tmp_path)
    _packs(tmp_path / "stl_lib", {"Cat": ["Elf"]})
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _packs(tmp_path / "Models", {"Cat": ["Dragon", "Wyvern"]})
    _import(config, MODELS)
    conn = _conn(config)
    try:
        admin = library_db.add_user(conn, "owner", "admin")
        library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    finally:
        conn.close()
    with TestClient(create_app(config)) as c:
        c.config = config
        _login(c, "owner")
        yield c


def _page(client, query: str = "") -> str:
    return " ".join(client.get(f"/admin/libraries{query}").text.split())


def _tabs(page: str) -> str:
    return page[page.index('<nav class="import-tabs"') : page.index("</nav>", page.index('<nav class="import-tabs"'))]


def test_the_library_that_needs_you_is_the_first_tab_and_shown(client):
    page = _page(client)
    tabs = _tabs(page)

    assert tabs.index(">Models<") < tabs.index(">stl_lib<")
    assert (
        '<a class="import-tab import-tab-needs is-selected" href="/admin/libraries?library=2" aria-current="page">'
        in tabs
    )
    assert "Waits for your review" in tabs
    assert '<a class="import-tab import-tab-done" href="/admin/libraries?library=1">' in tabs
    # When it was added, a time ago, the date and time under the
    # pointer.
    assert "Added <time datetime=" in tabs and 'data-ago title="' in tabs and ">just now</time>" in tabs
    assert 'id="import-library-2"' in page and 'id="import-library-1"' not in page
    assert "<h4>Library pre-check</h4>" in page


def test_a_tab_is_an_address_and_shows_its_library_alone(client):
    page = _page(client, f"?library={STL_LIB}")

    assert (
        'class="import-tab import-tab-done is-selected" href="/admin/libraries?library=1" aria-current="page"' in page
    )
    assert 'id="import-library-1"' in page and 'id="import-library-2"' not in page
    assert "<h4>Library pre-check</h4>" not in page
    # Still told why Prepare and Run wait, whichever tab is shown.
    assert "Prepare and Run are currently disabled: “Models” waits for its review" in page


def test_an_unknown_library_shows_the_first_tab(client):
    page = _page(client, "?library=99")

    assert 'href="/admin/libraries?library=2" aria-current="page"' in page


def test_a_finished_import_says_today_and_not_its_own_lines(client):
    """Today's counts and what changed since; the import's stages are
    not drawn, and nothing on the tab folds."""
    page = _page(client, f"?library={STL_LIB}")
    panel = page[page.index('id="import-library-1"') :]

    assert "Today: <strong>1 pack</strong>, all indexed, holding 1 file." in panel
    assert "Added <time" not in panel and "<dl" not in panel
    for title in ("Discover and adopt packs", "Content index", "Covers"):
        assert title not in panel
    assert "Found 1 pack folder, unchanged." not in panel
    assert "<details" not in panel
    assert "<strong>Import</strong>:" not in panel
    assert 'class="secondary">Refresh library</button>' in panel


def test_the_poll_keeps_to_the_tab_shown(client, monkeypatch):
    from omnichest3d.execution import library_import as import_mod

    threading = __import__("threading")
    entered, release = threading.Event(), threading.Event()

    def held_index(config, tracker, cancel, conn):
        entered.set()
        return release.wait(10) and []

    monkeypatch.setattr(import_mod, "_index", held_index)
    try:
        client.post(
            f"/admin/libraries/{MODELS}/review/index",
            data={"csrf_token": _csrf(client.get("/admin/libraries").text)},
            follow_redirects=False,
        )
        # The import runs on its own thread: under a full parallel run the
        # page could be read before the stage started, the tab still saying
        # "Imported". The stage is marked running before its work is called.
        assert entered.wait(10)
        shown = _page(client, f"?library={STL_LIB}")
        status = " ".join(client.get(f"/admin/libraries/status?library={STL_LIB}").text.split())
    finally:
        release.set()
        _wait(client.app.state.import_jobs, timeout=30)

    assert 'hx-get="/admin/libraries/status?library=1"' in shown
    assert 'id="import-library-1"' in status and 'id="import-library-2"' not in status
    assert "Adding: content index" in _tabs(status)


def test_a_button_comes_back_to_its_librarys_tab(client):
    r = client.post(
        f"/admin/libraries/{STL_LIB}/thumbnails/hold",
        data={"csrf_token": _csrf(client.get("/admin/libraries").text)},
        follow_redirects=False,
    )

    assert r.headers["location"] == f"/admin/libraries?library={STL_LIB}"


# --- what the tab and a greyed button say while a job runs ---


def _running(client, action, payload):
    client.app.state.import_jobs.current = JobState(
        action=action, status="running", started_at="2026-11-08T10:00:00+00:00", payload=payload
    )


def _step_jobs():
    """Each job of a clean-up step once: (step, action)."""
    seen = set()
    for step in cleanup.STEPS:
        for action, _words in step.jobs():
            if action not in seen:
                seen.add(action)
                yield pytest.param(step.key, action, id=f"{step.key}-{action}")


@pytest.mark.parametrize("key, action", list(_step_jobs()))
def test_a_steps_job_is_named_on_its_tab_and_on_the_buttons_it_greys(client, key, action):
    """Its declaration's words: the Mac leftovers look must not say
    *Removing Mac leftovers* on its tab and *Mac leftovers are being
    removed* on every button it greys."""
    step = cleanup.STEP[key]
    looking = action == step.look
    _running(client, action, ForLibrary(STL_LIB, "stl_lib"))
    words = step.looking if looking else step.acting

    page = html.unescape(_page(client, f"?library={STL_LIB}"))

    tab = _tabs(page)
    assert words.tab in tab[tab.index("stl_lib") :]
    assert f"Waiting: {words.waiting.format(library='“stl_lib”')}" in page


def test_the_mac_leftovers_look_is_a_check_on_its_tab():
    """The same, in so many words."""
    words = cleanup.STEP["macos"].looking

    assert (words.tab, words.waiting) == ("Checking for Mac leftovers", "{library} is being checked for Mac leftovers")


def test_a_second_press_while_the_models_are_checked_names_the_check(client):
    """It said *A library is being added*, and the Forget pop-up asked
    to pause an import that was not running."""
    _running(client, CHECK_ACTION, ForLibrary(STL_LIB, "stl_lib"))

    notice = html.unescape(" ".join(visit(client, f"/admin/libraries?library={MODELS}", busy="import").text.split()))
    refusal = html.unescape(" ".join(client.get(f"/admin/libraries/{MODELS}/forget").text.split()))

    assert (
        "A library's models are being checked: wait for it to finish, or press Stop on its panel, on the “stl_lib” tab."
        in notice
    )
    assert "A library's models are being checked: wait for it to finish." in refusal
    assert "being imported" not in notice and "being imported" not in refusal



def test_a_library_renamed_while_its_job_runs_is_called_by_its_new_name_at_once(client):
    """The progress control read the libraries' names every thirty
    seconds, so it kept the old one that long, and the busy notice named
    the tab by the job's payload until the job ended."""
    _running(client, CHECK_ACTION, ForLibrary(STL_LIB, "stl_lib"))
    assert "Checking the models in “stl_lib”" in html.unescape(client.get("/activity").text)
    csrf = _csrf(client.get("/admin/settings").text)

    renamed = client.post(f"/admin/libraries/{STL_LIB}/settings/name", data={"csrf_token": csrf, "label": "Curated"})
    bar = html.unescape(client.get("/activity").text)
    notice = html.unescape(" ".join(visit(client, f"/admin/libraries?library={MODELS}", busy="import").text.split()))

    assert renamed.status_code == 200 and "Not saved" not in renamed.text
    assert "Checking the models in “Curated”" in bar and "stl_lib" not in bar
    assert "press Stop on its panel, on the “Curated” tab." in notice

# --- a job says its library from the press ---


def test_a_second_press_while_another_library_is_imported_names_the_tab_its_pause_is_on(client, monkeypatch):
    """On Models' tab, while stl_lib was imported, it said *"on its
    library's tab"* - not Models'. The import was the one job of the slot
    whose payload named no library."""
    from tests.unit.test_job_payloads import held_before_their_first_line

    let_go = held_before_their_first_line(monkeypatch)
    csrf = _csrf(client.get("/admin/libraries").text)
    try:
        client.post("/admin/libraries", data={"folder_id": str(STL_LIB), "csrf_token": csrf})
        notice = visit(client, f"/admin/libraries?library={MODELS}", busy="import").text
        notice = html.unescape(" ".join(notice.split()))
    finally:
        let_go.set()
        _wait(client.app.state.import_jobs)

    assert (
        "A library is being refreshed: wait for it to finish, or press Pause on its panel, on the “stl_lib” tab."
        in notice
    )


def test_a_job_drawn_before_its_thread_runs_a_line_is_drawn_for_its_library(client, monkeypatch):
    """The check of Models' models, pressed: its tab, the progress control
    and the notice on the other tab say whose it is before its thread has
    run, where they said nothing of a library (a moment shorter than a
    page's answer, seen with the thread held)."""
    from tests.unit.test_job_payloads import held_before_their_first_line

    let_go = held_before_their_first_line(monkeypatch)
    csrf = _csrf(client.get("/admin/libraries").text)
    try:
        client.post(f"/admin/libraries/{MODELS}/corrupted/check", data={"csrf_token": csrf})
        tabs = _tabs(html.unescape(_page(client, f"?library={MODELS}")))
        bar = html.unescape(client.get("/activity").text)
        notice = visit(client, f"/admin/libraries?library={STL_LIB}", busy="import").text
        notice = html.unescape(" ".join(notice.split()))
    finally:
        let_go.set()
        _wait(client.app.state.import_jobs)

    assert "Checking its models" in tabs[tabs.index("Models") :]
    assert "Checking the models in “Models”" in bar
    assert "press Stop on its panel, on the “Models” tab." in notice
