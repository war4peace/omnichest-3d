"""The frame every clean-up step is served through (webui/cleanup_frame.py,
webui/routes_cleanup.py): each rule of "a step" tested once, for every step,
on a library of its own.

A rule for "a step" is tested here on every step, so that no step is missed."""

from __future__ import annotations

import html
import os
import re
import struct

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_import_review import _import, _login
from tests.unit.test_library_walks import _config, _conn
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import cleanup, cleanup_steps
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.cleanup_steps import PAGES
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.pipeline_jobs import JobState
from tests.said import said_by

STL_LIB = 1
STARTED = "2026-11-08T10:00:00+00:00"


def _stl(seed: int) -> bytes:
    record = struct.pack("<12fH", 0, 0, 1, float(seed), 0, 0, seed + 1.0, 0, 0, float(seed), 1, 0, 0)
    return b"header".ljust(80, b"\0") + struct.pack("<I", 1) + record


@pytest.fixture
def client(tmp_path):
    """A library of two packs, read and imported, and an admin."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    for relative, data in {
        "Fantasy/Knight/knight.stl": _stl(1),
        "Fantasy/Knight/shield.stl": _stl(2),
        "Games/Arcade/cabinet.stl": _stl(3),
    }.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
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


def _page(key: str) -> str:
    """The address the step's routes sit under: its old page's."""
    return cleanup.page_of(cleanup.STEP[key], STL_LIB)


def _wizard(key: str) -> str:
    """Where the step is drawn: its place in Clean up this library."""
    return cleanup.wizard_url(STL_LIB, key)


def _poll(key: str) -> str:
    """The step's poll, drawn in the wizard."""
    return f'hx-get="{_page(key)}/body?back={cleanup.quoted(_wizard(key))}" hx-trigger="every 3s"'


def _act(key: str) -> str:
    return PAGES[key].act_url().format(id=STL_LIB)


def _marks(client) -> dict:
    conn = _conn(client.config)
    try:
        return library_db.cleanup_marks(conn, STL_LIB)
    finally:
        conn.close()


STEP_KEYS = list(PAGES)


def test_every_step_has_its_page_in_the_steps_order():
    """A step declared and not given a page stops the program as it
    starts (cleanup_steps/__init__.py); so does one out of order."""
    assert list(PAGES) == [step.key for step in cleanup.STEPS]
    assert all(page.step is cleanup.STEP[key] for key, page in PAGES.items())
    assert cleanup_steps.PAGES is PAGES


def frame(step_id: str) -> re.Pattern:
    """A step's element, as webui/polling.polled writes it: its id, the
    redraw's marker, its poll while it has one, then its class."""
    return re.compile(rf'<div id="{step_id}" data-redraw="changed"[^>]* class="cleanup-step">')


@pytest.mark.parametrize("key", STEP_KEYS)
def test_every_step_draws_its_frame_in_its_body_and_the_wizard_where_its_old_page_leads(client, key):
    """A step has no page of its own: its old address leads to its place
    in Clean up this library."""
    step_id = key.replace("_", "-")

    page = client.get(_page(key), follow_redirects=False)
    body = client.get(f"{_page(key)}/body")
    wizard = client.get(_wizard(key))

    assert page.status_code == 303 and page.headers["location"] == _wizard(key)
    assert body.status_code == 200 and frame(step_id).match(body.text.lstrip())
    assert wizard.status_code == 200 and frame(step_id).search(wizard.text)
    assert 'class="cleanup-bar"' in wizard.text and 'class="cleanup-bar"' in body.text


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_look_runs_in_the_import_slot_and_returns_where_it_was_pressed(client, key):
    wizard = cleanup.wizard_url(STL_LIB, key)

    r = client.post(
        cleanup.look_url(cleanup.STEP[key], STL_LIB),
        data={"csrf_token": _csrf(client.get(wizard).text), "back": wizard},
        follow_redirects=False,
    )

    assert r.status_code == 303 and r.headers["location"] == wizard
    job = _wait(client.app.state.import_jobs)
    assert job.action == cleanup.STEP[key].look and job.status == "succeeded", job.error
    assert job.payload.folder_id == STL_LIB and cleanup.STEP[key].owns(job)


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_look_while_the_slot_is_taken_starts_nothing_and_says_so_where_it_was_pressed(client, key):
    page = client.get(_wizard(key)).text
    busy = JobState(
        action="library_forgetting", status="running", started_at=STARTED, payload=ForLibrary(9, "another")
    )
    client.app.state.import_jobs.current = busy

    r = client.post(
        cleanup.look_url(cleanup.STEP[key], STL_LIB),
        data={"csrf_token": _csrf(page), "back": _wizard(key)},
        follow_redirects=False,
    )

    assert r.status_code == 303 and r.headers["location"] == _wizard(key) and said_by(r) == {"busy": "import"}
    assert client.app.state.import_jobs.current is busy


@pytest.mark.parametrize("key", STEP_KEYS)
def test_an_action_while_another_holds_the_library_starts_nothing(client, key):
    """The step's lock is taken in the request, before the job: refused,
    the notice says so (or, for an action made in the request, the step
    drawn with the holder's sentence), and the step is not marked acted."""
    page = client.get(_wizard(key)).text
    client.app.state.library_lock.take("a library import", STL_LIB)
    try:
        r = client.post(
            _act(key),
            data={"csrf_token": _csrf(page), "back": _wizard(key), "fingerprint": "x", "shown": "[]"},
            headers={"HX-Request": "true"},
            follow_redirects=False,
        )
    finally:
        client.app.state.library_lock.release("a library import", STL_LIB)

    if PAGES[key].act is not None:
        assert r.status_code == 303 and r.headers["location"] == _wizard(key) and said_by(r) == {"busy": "library"}
        assert client.app.state.import_jobs.current is None
    else:
        assert r.status_code == 200 and "a library import" in r.text
    assert _marks(client).get(key) is None or _marks(client)[key].acted_at is None


@pytest.mark.parametrize("key", STEP_KEYS)
def test_an_action_records_that_it_ran_whether_or_not_it_finished(client, key):
    """`cleanup.acted` in a `finally`: every later step's look is older
    than the action, run to its end or not; its last successful run only
    when it ran to its end. A job held to a list the step never showed
    fails; an action made in the request with nothing to do finishes."""
    page = client.get(_wizard(key)).text

    r = client.post(
        _act(key),
        data={"csrf_token": _csrf(page), "back": _wizard(key), "fingerprint": "not what was shown", "shown": "[]"},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    if PAGES[key].act is not None:
        assert r.status_code == 303 and r.headers["location"] == _wizard(key)
        job = _wait(client.app.state.import_jobs)
        assert job.action in cleanup.STEP[key].acts and job.status == "failed"
        assert cleanup.STEP[key].owns(job)
        marks = _marks(client)[key]
        assert marks.acted_at and marks.ran_at is None
    else:
        assert r.status_code == 200
        marks = _marks(client)[key]
        assert marks.acted_at and marks.ran_at


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_look_drawn_before_its_thread_runs_a_line_is_drawn_running_for_its_library(client, key, monkeypatch):
    """Its library from the press: the payload was attached by the job's own
    thread, and a page drawn before that said the step's check *starts once
    this is done* - its own - and the tab's buttons that another library was
    importing."""
    from tests.unit.test_job_payloads import held_before_their_first_line

    let_go = held_before_their_first_line(monkeypatch)
    step = cleanup.STEP[key]
    page = client.get(_wizard(key)).text
    try:
        client.post(cleanup.look_url(step, STL_LIB), data={"csrf_token": _csrf(page), "back": _wizard(key)})

        body = client.get(f"{_page(key)}/body").text
        tab = html.unescape(client.get(f"/admin/libraries?library={STL_LIB}").text)
    finally:
        let_go.set()
        _wait(client.app.state.import_jobs)

    assert _poll(key) in body and "Items: counting…" in body
    assert "starts once this is done" not in body
    assert step.looking.tab in tab and "another library is importing" not in tab


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_steps_own_running_job_makes_its_body_poll_and_draws_its_progress(client, key):
    step = cleanup.STEP[key]
    payload = ForLibrary(STL_LIB, "stl_lib")
    client.app.state.import_jobs.current = JobState(
        action=step.look, status="running", started_at=STARTED, payload=payload
    )

    body = client.get(f"{_page(key)}/body").text

    assert _poll(key) in body
    assert "Items: counting…" in body


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_job_ending_while_its_step_is_drawn_is_drawn_running(client, key, monkeypatch):
    """The slot's job is read before the step's lists. One that ends
    while they are read is drawn running, the body polling, and the next
    poll draws its result beside the lists as it left them; read after
    them, a removal ending in between was drawn ended beside the list of
    what it had just removed."""
    from dataclasses import replace

    from omnichest3d import library_folders

    step = cleanup.STEP[key]
    payload = ForLibrary(STL_LIB, "stl_lib")
    jobs = client.app.state.import_jobs
    jobs.current = JobState(action=step.look, status="running", started_at=STARTED, payload=payload)
    real_state = library_folders.state

    def ends_meanwhile(conn, library):
        jobs.current = replace(jobs.current, status="succeeded", finished_at=STARTED, summary="It ended meanwhile.")
        return real_state(conn, library)

    monkeypatch.setattr(library_folders, "state", ends_meanwhile)

    body = client.get(f"{_page(key)}/body").text

    assert _poll(key) in body
    assert "It ended meanwhile." not in body


# --- a step says what its button says ---

_STATVFS = os.statvfs


def _read_only(monkeypatch, path) -> None:
    """What a share mounted read-only says to statvfs, the only thing
    library_folders.state asks (test_library_writers.py)."""

    def statvfs(p):
        found = _STATVFS(p)
        if str(p) == str(path):
            return os.statvfs_result((*found[:8], found.f_flag | os.ST_RDONLY, found.f_namemax))
        return found

    monkeypatch.setattr(library_folders.os, "statvfs", statvfs)


def _unmount(client) -> str:
    """The library's share unmounted: its mount point, empty. Its reason."""
    root = client.config.stl_out_path
    root.rename(root.with_name("stl_lib-elsewhere"))
    root.mkdir()
    return f"{root} is empty, but the library holds 2 packs. Is the share mounted?"


def _said(text: str) -> str:
    return " ".join(html.unescape(text).split())


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_refused_action_says_the_sentence_its_page_draws_in_its_place(client, key, monkeypatch):
    """A read-only library: the step draws the library's sentence, in the
    step's word, where its button would be, and the action pressed anyway
    refuses in that sentence word for word, on the page and in the job
    the Logs page shows. Four steps' jobs said *changed* or *cleaned*
    where their pages said *removed*, the Mac files action asked its
    record first, and the pages said "The library's share is mounted
    read-only" without the library's name."""
    _read_only(monkeypatch, client.config.stl_out_path)
    doing = cleanup.STEP[key].doing
    sentence = f"“stl_lib” is read-only (the share is mounted read-only), so nothing in it can be {doing}."

    page = client.get(_wizard(key)).text
    r = client.post(
        _act(key),
        data={"csrf_token": _csrf(page), "back": _wizard(key), "fingerprint": "not what was shown", "shown": "[]"},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    if PAGES[key].act is not None:
        job = _wait(client.app.state.import_jobs)
        assert (job.status, job.error) == ("failed", sentence)
    else:
        assert sentence in _said(r.text)
    # The copies' and the pairs' pages draw a refusal only beside their
    # button, and this library holds nothing for them to remove.
    assert (sentence in _said(page)) is (key not in ("duplicates", "pairs"))
    assert "share is mounted read-only, so" not in _said(page)


@pytest.mark.parametrize("key", STEP_KEYS)
def test_a_library_that_is_not_there_is_said_in_its_sentence_in_the_steps_word(client, key):
    """Its page said the reason alone, with no library and nothing about
    the step; its look's button is hidden, as before. Drawn by its poll:
    the wizard says it of the whole page."""
    why = _unmount(client)

    page = client.get(f"{_page(key)}/body").text

    assert f"“stl_lib” is not there ({why}), so nothing in it can be {cleanup.STEP[key].doing}." in _said(page)
    assert f'action="{cleanup.look_url(cleanup.STEP[key], STL_LIB)}"' not in page


def test_the_wizard_says_a_library_that_is_not_there_of_the_whole_page(client):
    why = _unmount(client)

    wizard = client.get(f"/admin/libraries/{STL_LIB}/cleanup").text

    assert f"“stl_lib” is not there ({why}), so nothing in it can be cleaned up." in _said(wizard)


def test_the_wizard_and_an_action_made_in_the_request_ask_the_share_once(client, monkeypatch):
    """Each read the library's state and then drew the step, which read it
    again."""
    asked: list[str] = []
    real = library_folders.state
    monkeypatch.setattr(
        library_folders, "state", lambda conn, library: asked.append(library.label) or real(conn, library)
    )

    client.get(cleanup.wizard_url(STL_LIB, "archives"))
    by_the_wizard = list(asked)
    page = client.get(_wizard("windows_names")).text
    asked.clear()
    client.post(
        _act("windows_names"),
        data={"csrf_token": _csrf(page), "back": _wizard("windows_names"), "shown": "[]"},
        headers={"HX-Request": "true"},
    )

    assert by_the_wizard == ["stl_lib"] and asked == ["stl_lib"]
