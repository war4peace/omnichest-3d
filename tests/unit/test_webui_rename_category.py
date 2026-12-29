"""*Rename…* on the Categories page: what its pop-up says, the job, what
runs beside it and what does not, and what Prepare's list says after it.
The rename itself is test_rename_category.py's; that the pop-up answers as
it is typed in, and that the buttons grey out, is
tests/browser/test_categories.py's.
"""

import json
import os
import re
import threading
import time
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_categories import _csrf, _ids, _pack, _post, _read
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import rename_category
from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult
from omnichest3d.planning import pack_categories
from omnichest3d.webui import activity, greyed, routes_admin_jobs
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app

POPUP = {"HX-Request": "true"}


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "First", "Second", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "First",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _post(c, "/setup", display_name="owner", password="testpass123", confirm_password="testpass123")
        yield c


@pytest.fixture
def conn(client, config):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


@pytest.fixture
def two_libraries(config, conn, tmp_path):
    """Lamps in both, spelt two ways, and Toys in the first alone."""
    second = tmp_path / "Second"
    library_folders.add(conn, config, str(second), user_id=None)
    _pack(config.stl_out_path, "Lamps", "Desk", {"a.stl": 200})
    _pack(config.stl_out_path, "Toys", "Robot", {"a.stl": 100})
    _pack(config.stl_out_path, "Toys", "Car", {"a.stl": 100})
    _pack(second, "lamps", "Lantern", {"a.stl": 500})
    _read(config)


def _state(client):
    return client.app.state


def _popup(client, name, **more):
    return client.get("/admin/categories/rename", params={"name": name, **more}, headers=POPUP).text


def _text(html):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _check(client, name, typed):
    """What it says under the box as the name is typed, down to the
    button."""
    token = _csrf(client.get("/admin/categories").text)
    answer = client.post("/admin/categories/check", data={"csrf_token": token, "name": name, "new": typed})
    assert answer.status_code == 200
    return _text(answer.text).removesuffix(" Cancel").removesuffix("Rename").strip()


def _press(client, name, new, seen=None, headers=None):
    html = _popup(client, name)
    if seen is None:
        seen = re.search(r'name="seen" value="([^"]*)"', html).group(1)
    return client.post(
        "/admin/categories/rename",
        data={"csrf_token": _csrf(html), "name": name, "new": new, "seen": seen},
        headers=headers or POPUP,
        follow_redirects=False,
    )


def _until(what, seconds=10):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.01)


def _ended(client):
    runner = _state(client).category_jobs
    _until(lambda: runner.current is not None and runner.current.status != "running")
    return runner.current


@pytest.fixture
def held_up(monkeypatch):
    """A rename that waits, once it has begun, until it is let go."""
    began, go = threading.Event(), threading.Event()
    really = rename_category.rename

    def waits(*args, **kwargs):
        began.set()
        assert go.wait(10)
        return really(*args, **kwargs)

    monkeypatch.setattr(rename_category, "rename", waits)
    yield began, go
    go.set()


# --- the pop-up ---


def test_every_category_but_unsorted_has_rename(client, two_libraries):
    page = client.get("/admin/categories?show=space&sort=-total").text
    links = [unescape(link) for link in re.findall(r'href="(/admin/categories/rename[^"]*)"', page)]
    assert sorted(links) == [
        "/admin/categories/rename?name=Lamps&show=space&sort=-total",
        "/admin/categories/rename?name=Toys&show=space&sort=-total",
    ]


def test_the_popup_says_what_moves_where(client, two_libraries):
    assert "Rename “Lamps”" in _popup(client, "Lamps")
    assert _check(client, "Lamps", "Lighting") == (
        "2 packs move to “Lighting”: 1 in “First” and 1 in “Second”. Each stays in its own library."
    )
    assert _check(client, "Toys", "Games") == "2 packs move to “Games”, in “First”."


def test_a_name_being_typed_is_refused_as_it_stands(client, two_libraries):
    assert _check(client, "Lamps", "_unsorted") == "“_UNSORTED” is for packs without a category. Type another name."
    # Nothing to say about the old name, nor about an emptied box.
    assert _check(client, "Toys", "Toys ") == ""
    assert _check(client, "Toys", " ") == ""


def test_one_name_for_two_spellings_moves_only_the_other(client, two_libraries):
    assert _check(client, "Lamps", "Lamps") == "1 pack moves to “Lamps”, in “Second”."


def test_the_popup_says_that_hidden_wins(client, conn, two_libraries):
    library_db.set_category_hidden(conn, "Toys", hidden=True)
    assert "“Toys” is hidden, so “Games” will be hidden from viewers too." in _check(client, "Toys", "Games")


def test_the_popup_names_what_is_not_read_yet_and_what_waits(client, config, two_libraries):
    _pack(config.stl_out_path, "Toys", "Yo-yo", {"a.stl": 10})
    pack_categories.set_for(config.config_path, unit_id="one", category="Toys", source_name="Train.zip")
    said = _text(_popup(client, "Toys"))
    assert (
        "Not in the library yet This folder moves too. Checked, it becomes a pack. "
        "Unchecked, it waits for the next Refresh library." in said
    )
    assert "Yo-yo in “First”" in said
    assert "On the Import page This loses its category. Choose a new one there before you press Run. Train.zip" in said


def test_rename_is_greyed_when_nothing_can_be_written(client, two_libraries, monkeypatch):
    monkeypatch.setattr(rename_category.os, "access", lambda _path, _mode: False)
    html = _popup(client, "Toys")
    assert "“First” cannot be written now, so its 2 packs stay in “Toys”." in _text(html)
    assert re.search(r'<button type="submit" data-needs-alone disabled', html)


def test_without_javascript_it_is_a_page(client, two_libraries):
    page = client.get("/admin/categories/rename?name=Toys").text
    assert "<h2>Rename “Toys”</h2>" in page
    assert 'class="site-header' in page


def test_unsorted_cannot_be_renamed(client, two_libraries):
    assert "keeps its name" in _popup(client, "_UNSORTED")


def test_a_viewer_is_refused(client, two_libraries):
    with TestClient(client.app) as someone:
        for url in ("/admin/categories/rename?name=Toys", "/admin/categories/job"):
            assert someone.get(url, follow_redirects=False).status_code in (303, 401, 403)


# --- Rename pressed ---


def test_it_renames_and_the_page_says_so(client, config, conn, two_libraries):
    ids = _ids(conn)
    answer = _press(client, "Lamps", "Lighting")
    assert (answer.status_code, answer.headers["location"]) == (303, "/admin/categories")
    job = _ended(client)
    assert (job.status, job.summary) == ("succeeded", "Renamed “Lamps” to “Lighting”: 2 packs moved.")
    page = client.get("/admin/categories").text
    assert "Renamed “Lamps” to “Lighting”: 2 packs moved." in _text(page)
    assert ">Lighting</a>" in page and ">Lamps</a>" not in page
    assert (Path(config.stl_out_path) / "Lighting" / "Desk" / "a.stl").is_file()
    assert _ids(conn) == ids
    assert _state(client).library_lock.in_use is None
    # The page that was polling loads itself again, once.
    assert client.get("/admin/categories/job").headers["HX-Refresh"] == "true"


def test_a_name_it_cannot_have_draws_the_popup_again(client, two_libraries):
    answer = _press(client, "Lamps", "_unsorted")
    assert answer.status_code == 200
    assert "“_UNSORTED” is for packs without a category. Type another name." in _text(answer.text)
    assert 'value="_unsorted"' in answer.text
    assert "“Toys” is its name now. Type another name." in _text(_press(client, "Toys", "Toys").text)
    assert _state(client).category_jobs.current is None
    assert _state(client).library_lock.in_use is None


def test_a_library_that_changed_since_the_popup_opened_is_said_first(client, two_libraries, tmp_path, monkeypatch):
    """Asked when it opens, and again at the press."""
    seen = re.search(r'name="seen" value="([^"]*)"', _popup(client, "Lamps")).group(1)
    really = os.access
    monkeypatch.setattr(
        rename_category.os, "access", lambda path, mode: Path(path) != tmp_path / "Second" and really(path, mode)
    )
    answer = _press(client, "Lamps", "Lighting", seen=seen)
    said = _text(answer.text)
    assert "Something changed since this opened. Look again, then press Rename." in said
    assert "“Second” cannot be written now, so its 1 pack stays in “Lamps”." in said
    assert _state(client).category_jobs.current is None

    assert _press(client, "Lamps", "Lighting").status_code == 303
    assert "stays in “Lamps”" in _ended(client).summary


# --- alone ---


def test_nothing_that_reads_or_changes_a_library_starts_beside_it(client, conn, two_libraries, held_up):
    began, go = held_up
    _press(client, "Lamps", "Lighting")
    assert began.wait(10)
    state, robot = _state(client), _ids(conn)["Robot"]
    refused = {
        "/admin/import/precheck": {},
        "/admin/import/run": {},
        "/admin/print-archive/scan": {},
        "/admin/libraries": {},
        f"/packs/{robot}/rename": {"new_name": "Rob"},
        "/admin/packs/category": {"ids": robot, "category": "Games"},
        f"/packs/{robot}/delete": {},
        "/admin/categories/hidden": {"name": "Toys"},
    }
    for url, data in refused.items():
        _post(client, url, **data)
    for slot in ("pipeline_jobs", "import_jobs", "print_archive_jobs"):
        assert getattr(state, slot).current is None, slot
    assert "Robot" in _ids(conn)
    assert library_db.list_hidden_categories(conn) == []
    # Nor a second one.
    assert _press(client, "Toys", "Games").status_code == 303
    page = _text(client.get("/admin/categories").text)
    assert "Renaming “Lamps” to “Lighting”" in page
    go.set()
    assert _ended(client).status == "succeeded"
    assert state.library_lock.in_use is None


@pytest.mark.parametrize("busy", ["holds", "reads"])
def test_it_does_not_start_beside_them(client, two_libraries, busy):
    lock = _state(client).library_lock
    if busy == "holds":
        lock.take(lib_lock.RUN)
    else:
        lock.start_reading("a pre-check")
    answer = _press(client, "Lamps", "Lighting")
    assert answer.status_code == 303
    assert _state(client).category_jobs.current is None
    page = client.get("/admin/categories", headers={"sec-fetch-mode": "navigate"}).text
    assert (lib_lock.RUN if busy == "holds" else "a pre-check") in _text(page)


def test_the_top_bar_carries_the_reason_while_it_runs(client, two_libraries, held_up):
    began, go = held_up
    reason = lib_lock.not_while(lib_lock.CATEGORY_RENAME)
    assert "data-held" not in client.get("/activity").text
    _press(client, "Lamps", "Lighting")
    assert began.wait(10)
    bar = client.get("/activity").text
    assert f'data-held="{reason}"' in bar
    assert f'data-in-use="{reason}"' in bar
    assert "Renaming “Lamps” to “Lighting”" in unescape(bar)
    go.set()
    _ended(client)
    assert "data-held" not in client.get("/activity").text


def test_what_it_greys_out_is_on_the_pages(client, config, conn, two_libraries):
    """Each is named by where it leads, so an address that changes takes
    its button out of the list without a word."""
    package = Path(greyed.__file__).parent
    written = "".join(path.read_text() for path in (package / "templates").rglob("*.html"))
    written += (package.parent / "report" / "render.py").read_text()
    for selector in greyed.WHILE_HELD:
        for part in re.findall(r'"(/[^"]+|/[a-z-]+\??)"', selector):
            if part.startswith("/packs/") and part != "/packs/rename/queue":
                part = "/packs/{{ pack.id }}"
            assert part in written, selector


# --- the thumbnails ---


def test_the_thumbnails_wait_and_go_on(client, two_libraries, held_up):
    began, go = held_up
    gate = _state(client).thumbnail_backfill_jobs.gate
    assert gate.enter(threading.Event())
    _press(client, "Lamps", "Lighting")
    _until(gate.closing.is_set)
    # The pass in hand ends first.
    assert not began.wait(0.2)
    gate.leave()
    assert began.wait(10)
    passed = []
    waiting = threading.Thread(target=lambda: passed.append(gate.enter(threading.Event())))
    waiting.start()
    time.sleep(0.3)
    assert passed == []
    go.set()
    waiting.join(10)
    assert passed == [True]
    gate.leave()
    assert _ended(client).status == "succeeded"


def test_the_backfill_ends_its_pass_and_goes_on_with_the_library(client, config, two_libraries, monkeypatch):
    """The job itself, its drawing replaced: told to stop by the gate, it
    waits, and draws the same library again from its list of paths as
    they are by then."""
    jobs, passes, told = _state(client).thumbnail_backfill_jobs, [], []

    def draw(_config, *, on_progress, cancel, folder_id, attempted):
        passes.append(folder_id)
        if len(passes) == 1:
            _until(cancel.is_set)
            told.append(True)
        return ThumbnailBackfillResult()

    monkeypatch.setattr(routes_admin_jobs, "generate_missing_thumbnails", draw)
    backfill = routes_admin_jobs._run_thumbnail_backfill
    assert jobs.start("thumbnail_backfill", lambda cancel: backfill(config, jobs, cancel))
    _until(lambda: passes)
    _press(client, "Lamps", "Lighting")
    assert _ended(client).status == "succeeded"
    assert told == [True]
    _until(lambda: jobs.current.status != "running")
    assert jobs.current.status == "succeeded"
    assert len(passes) == 3 and passes[0] == passes[1] != passes[2]


def test_stop_while_the_thumbnails_finish_renames_nothing(client, config, two_libraries):
    gate = _state(client).thumbnail_backfill_jobs.gate
    assert gate.enter(threading.Event())
    _press(client, "Lamps", "Lighting")
    _until(gate.closing.is_set)
    _post(client, "/admin/jobs/categories/cancel")
    job = _ended(client)
    assert (job.status, job.summary) == ("cancelled", "Stopped before “Lamps” was renamed.")
    assert (Path(config.stl_out_path) / "Lamps").is_dir()
    assert gate.closed_for is None
    assert _state(client).library_lock.in_use is None
    assert "Stopped before “Lamps” was renamed." in _text(client.get("/admin/categories").text)


# --- what it says when it fails ---


def test_one_that_fails_gives_the_libraries_back(client, two_libraries, monkeypatch):
    def breaks(*_args, **_kwargs):
        raise RuntimeError("no such luck")

    monkeypatch.setattr(rename_category, "rename", breaks)
    _press(client, "Lamps", "Lighting")
    assert _ended(client).status == "failed"
    assert _state(client).library_lock.in_use is None
    assert _state(client).thumbnail_backfill_jobs.gate.closed_for is None
    said = _text(client.get("/admin/categories").text)
    assert "Renaming “Lamps” to “Lighting” failed." in said


# --- Prepare's list ---


def _prepare(client):
    _post(client, "/admin/import/precheck")
    jobs = _state(client).pipeline_jobs
    _until(lambda: jobs.current is not None and jobs.current.status != "running")
    assert jobs.current.status == "succeeded", jobs.current.error
    return jobs.current.payload


def test_a_prepared_download_loses_its_category_and_says_so(client, config, two_libraries):
    folder = config.stl_dl_path / "Train"
    folder.mkdir()
    (folder / "train.stl").write_bytes(b"solid x")
    (unit,) = [up.unit for up in _prepare(client).unit_plans]
    _post(client, f"/admin/import/units/{unit.unit_id}/category", category="Toys")
    (plan,) = _state(client).pipeline_jobs.current.payload.unit_plans
    assert plan.destination.category == "Toys"
    before = _state(client).pipeline_jobs.current.payload.rows_moved

    assert "Train" in _text(_popup(client, "Toys"))
    _press(client, "Toys", "Games")
    job = _ended(client)

    report = _state(client).pipeline_jobs.current.payload
    (plan,) = report.unit_plans
    assert plan.destination.category == "_UNSORTED"
    assert plan.category_note == "“Toys” is now “Games”. Choose a category."
    assert report.rows_moved == before + 1
    assert "“Toys” is now “Games”. Choose a category." in unescape(client.get("/admin/import").text)
    assert job.payload.result.cleared == ("Train",)
    assert "Choose a new category for “Train” on the Import page ." in _text(client.get("/admin/categories").text)

    # Choosing one takes the words away.
    _post(client, f"/admin/import/units/{unit.unit_id}/category", category="Games")
    (plan,) = _state(client).pipeline_jobs.current.payload.unit_plans
    assert (plan.destination.category, plan.category_note) == ("Games", "")


def test_a_category_is_not_chosen_while_one_is_renamed(client, config, two_libraries):
    folder = config.stl_dl_path / "Train"
    folder.mkdir()
    (folder / "train.stl").write_bytes(b"solid x")
    (unit,) = [up.unit for up in _prepare(client).unit_plans]
    lock = _state(client).library_lock
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) is None
    page = client.get("/admin/import").text
    answer = client.post(
        f"/admin/import/units/{unit.unit_id}/category",
        data={"csrf_token": _csrf(page), "category": "Toys"},
        headers=POPUP,
    ).text
    assert lib_lock.not_while(lib_lock.CATEGORY_RENAME) in unescape(answer)
    assert pack_categories.load(config.config_path) == {}
    lock.release(lib_lock.CATEGORY_RENAME)


def test_a_turned_model_is_not_drawn_while_one_is_renamed(client, conn, two_libraries):
    pack_id, model_id = conn.execute("SELECT pack_id, id FROM models LIMIT 1").fetchone()
    lock = _state(client).library_lock
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) is None
    answer = _post(client, f"/packs/{pack_id}/models/{model_id}/orientation", orientation="1,0,0,0,0,-1,0,1,0")
    assert answer.status_code == 409
    assert answer.json()["detail"] == lib_lock.not_while(lib_lock.CATEGORY_RENAME)
    assert conn.execute("SELECT orientation FROM models WHERE id = ?", (model_id,)).fetchone()[0] is None
    lock.release(lib_lock.CATEGORY_RENAME)


# --- a restart ---


def test_a_start_finishes_what_the_last_stop_cut_off(client, config, conn, two_libraries):
    root = Path(config.stl_out_path)
    library = next(one for one in library_folders.folders(conn) if one.path == root)
    (root / "Toys").rename(root / "Games")
    entry = {
        "old": "Toys",
        "new": "Games",
        "folder_id": library.id,
        "from": str(root / "Toys"),
        "to": str(root / "Games"),
    }
    (config.config_path / rename_category.FILENAME).write_text(json.dumps({"begun": [entry]}))
    ids = _ids(conn)

    with TestClient(create_app(config)):
        pass

    rows = conn.execute("SELECT category FROM packs WHERE folder_id = ?", (library.id,))
    assert {row["category"] for row in rows} == {"Games", "Lamps"}
    _read(config)
    assert _ids(conn) == ids


def test_its_job_has_a_name_everywhere():
    assert activity.KINDS[activity.CATEGORY_RENAME_ACTION].plain == lib_lock.CATEGORY_RENAME
