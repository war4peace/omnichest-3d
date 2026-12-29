"""*Merge…* on the Categories page: the tick boxes, what its pop-up says
and warns about, *Rename…* to a name that exists, and the job. The merge
itself is test_merge_categories.py's, and what a rename's job shares with
it is test_webui_rename_category.py's; that ticking and typing work in a
browser is tests/browser/test_merge_categories.py's.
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

from tests.unit.test_webui_categories import _ids, _pack, _post, _read
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import merge_categories
from omnichest3d.planning import pack_categories
from omnichest3d.webui import activity, category_popup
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
    """Lamps in the second, Lanterns in the first, and Light in both with a
    pack called as one of each."""
    second = tmp_path / "Second"
    library_folders.add(conn, config, str(second), user_id=None)
    first = Path(config.stl_out_path)
    _pack(second, "Lamps", "Desk", {"a.stl": 200})
    _pack(first, "Lanterns", "Sun", {"a.stl": 100})
    _pack(first, "Lanterns", "Moon", {"a.stl": 100})
    _pack(first, "Light", "Sun", {"a.stl": 300})
    _pack(second, "Light", "Star", {"a.stl": 400})
    _pack(first, "_UNSORTED", "Loose", {"a.stl": 500})
    _read(config)


def _state(client):
    return client.app.state


def _text(html):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _popup(client, names, new=None, what="merge"):
    params = {"name": names, **({} if new is None else {"new": new})}
    return client.get(f"/admin/categories/{what}", params=params, headers=POPUP).text


def _fields(html) -> dict:
    """What the pop-up's form would send, as a browser gathers it."""
    data: dict[str, list[str]] = {}
    for tag in re.findall(r"<input[^>]*>", html):
        given = {name: unescape(value) for name, value in re.findall(r'([\w-]+)="([^"]*)"', tag)}
        if "name" not in given or (given.get("type") == "checkbox" and not re.search(r"\schecked", tag)):
            continue
        data.setdefault(given["name"], []).append(given.get("value", ""))
    return data


def _check(client, names, new, **more):
    data = {**_fields(_popup(client, names)), "new": new, **more}
    answer = client.post("/admin/categories/check", data=data)
    assert answer.status_code == 200
    return answer.text


@pytest.mark.parametrize("names", [["Lanterns"], ["Lanterns", "Light"]], ids=["Rename…", "Merge…"])
@pytest.mark.parametrize(
    ("typed", "said"),
    [
        (".war", "A category name cannot start with a dot."),
        ("a/b", "The category name cannot contain a slash."),
        ("_img_", "“_img_” is a name the tool reserves."),
    ],
)
def test_a_refused_name_is_answered_with_a_sentence(client, two_libraries, names, typed, said):
    """It was the clause written to follow *Could not move:*."""
    assert f">{said}<" in " ".join(_check(client, names, typed).split()).replace("> ", ">").replace(" <", "<")


def _press(client, names, new, what="merge", **more):
    data = {**_fields(_popup(client, names, new, what)), **more}
    return client.post(f"/admin/categories/{what}", data=data, headers=POPUP, follow_redirects=False)


def _ended(client, seconds=10):
    runner = _state(client).category_jobs
    end = time.monotonic() + seconds
    while runner.current is None or runner.current.status == "running":
        assert time.monotonic() < end, "it never ended"
        time.sleep(0.01)
    return runner.current


def _where(conn) -> set[str]:
    return {"/".join(row[0].split("/")[-3:]) for row in conn.execute("SELECT stl_out_path FROM packs")}


# --- the page ---


def test_every_category_has_a_tick_box_with_its_packs(client, two_libraries):
    for show in ("packs", "space"):
        page = client.get(f"/admin/categories?show={show}").text
        boxes = re.findall(r'name="name" value="([^"]*)" form="category-ticks" data-packs="(\d+)"', page)
        assert boxes == [("Lamps", "1"), ("Lanterns", "2"), ("Light", "2"), ("_UNSORTED", "1")]


# --- the pop-up ---


def test_it_opens_with_every_tag_ticked_and_nothing_to_press(client, two_libraries):
    html = _popup(client, ["Lanterns", "Lamps", "_UNSORTED"])
    assert "Merge 3 categories Into" in _text(html)
    assert "Lamps 1 Lamps Lanterns 2 Lanterns _UNSORTED 1" in _text(html)
    assert _fields(html)["tag"] == ["Lamps", "Lanterns"]
    assert re.search(r"<button [^>]*>Merge</button>", html)
    assert '<option value="Light">' in html and '<option value="_UNSORTED">' not in html


def test_it_says_what_moves_where(client, two_libraries):
    assert (
        "3 packs move to “Illumination”: 2 in “First” and 1 in “Second”. Each stays in its own library. "
        "The old folders are removed once they are empty. A merge cannot be undone."
    ) in _text(_check(client, ["Lamps", "Lanterns"], "Illumination"))
    assert (
        "3 packs move to “Illumination”, in “First”. The old folder is removed once it is empty. "
        "“_UNSORTED” stays, for packs without a category. A merge cannot be undone."
    ) in _text(_check(client, ["_UNSORTED", "Lanterns"], "Illumination"))


def test_unsorted_alone_can_be_merged(client, two_libraries):
    html = _popup(client, ["_UNSORTED"], "Illumination")
    assert "Merge “_UNSORTED”" in _text(html)
    assert "The old folder" not in html and 'type="checkbox"' not in html
    assert ">Merge 1 pack</button>" in html


def test_an_empty_unsorted_has_nothing_to_merge(client, conn, two_libraries):
    _press(client, ["_UNSORTED"], "Toys")
    _ended(client)
    html = _popup(client, ["_UNSORTED"], "Light")
    assert "No packs are in it." in html
    assert re.search(r'<button type="submit" data-needs-alone disabled', html)


def test_a_category_that_exists_is_warned_about_first(client, two_libraries):
    said = _text(_check(client, ["Lamps", "Lanterns"], "light"))
    assert "“Light” already exists. These 3 packs will join its 2 packs." in said
    assert "1 pack gets a longer name Another pack there already has its name. Sun → Sun (Lanterns)" in said
    assert "Merge 3 packs" in said


def test_one_of_those_ticked_keeps_its_packs_and_has_no_tag(client, two_libraries):
    html = _check(client, ["Lamps", "Light"], "Light")
    assert "Light 2 Its packs stay where they are" in _text(html)
    assert _fields(html)["tag"] == ["Lamps"]
    assert "This pack will join its 2 packs." in _text(html)


def test_a_box_unticked_stays_so_whatever_is_typed(client, two_libraries):
    html = _check(client, ["Lamps", "Lanterns"], "Illum", offered=["Lamps", "Lanterns"], tag=["Lanterns"])
    assert _fields(html)["tag"] == ["Lanterns"]
    # While it is the one merged into it has no box, and then has it back.
    html = _check(client, ["Lamps", "Lanterns"], "Lamps", offered=_fields(html)["offered"], tag=["Lanterns"])
    assert "Its packs stay where they are" in html
    html = _check(client, ["Lamps", "Lanterns"], "Illum", offered=_fields(html)["offered"], tag=["Lanterns"])
    assert _fields(html)["tag"] == ["Lanterns"]


@pytest.mark.parametrize("typed, said", [
    ("_UNSORTED", "“_UNSORTED” is for packs without a category. Type another name."),
    ("a/b", "The category name cannot contain a slash."),
])
def test_a_name_it_cannot_have_is_refused_and_the_boxes_stay(client, two_libraries, typed, said):
    html = _check(client, ["Lamps", "Lanterns"], typed)
    assert said in _text(html)
    assert _fields(html)["tag"] == ["Lamps", "Lanterns"]
    # Nothing to say about a box emptied to type in.
    assert "error" not in _check(client, ["Lamps", "Lanterns"], " ")


def test_it_says_that_hidden_wins(client, conn, two_libraries):
    library_db.set_category_hidden(conn, "Lamps", hidden=True)
    hidden = "“Lamps” is hidden, so “Light” will be hidden from viewers too."
    assert hidden in _text(_check(client, ["Lamps", "Lanterns"], "Light"))
    library_db.set_category_hidden(conn, "Light", hidden=True)
    assert "will be hidden" not in _check(client, ["Lamps", "Lanterns"], "Light")


def test_it_names_what_is_not_read_yet_what_waits_and_what_stays(client, config, two_libraries, monkeypatch):
    first = Path(config.stl_out_path)
    _pack(first, "Lanterns", "New", {"a.stl": 10})
    pack_categories.set_for(config.config_path, unit_id="one", category="Lamps", source_name="Train.zip")
    really = os.access
    monkeypatch.setattr(
        merge_categories.os, "access", lambda path, mode: Path(path) != first / "Lanterns/Moon" and really(path, mode)
    )
    said = _text(_popup(client, ["Lamps", "Lanterns"], "Illumination"))
    assert "1 pack cannot be moved now It stays where it is. Moon in “Lanterns” of “First”" in said
    assert "Not in the library yet This folder moves too." in said and "New in “Lanterns” of “First”" in said
    assert "On the Import page This loses its category. Choose a new one there before you press Run. Train.zip" in said


def test_it_is_greyed_when_nothing_can_be_written(client, two_libraries, monkeypatch):
    monkeypatch.setattr(merge_categories.os, "access", lambda _path, _mode: False)
    html = _popup(client, ["Lamps", "Lanterns"], "Illumination")
    assert "“First” cannot be written now, so its 2 packs stay in “Lanterns”." in _text(html)
    assert re.search(r'<button type="submit" data-needs-alone disabled', html)


def test_fewer_than_two_are_asked_for_more(client, two_libraries):
    assert "Select two or more categories to merge them." in _popup(client, [])


def test_a_category_that_has_gone_is_said(client, two_libraries):
    assert "There is no category “Candles” anymore." in _popup(client, ["Candles", "Lamps"])


def test_without_javascript_it_is_a_page(client, two_libraries):
    page = client.get("/admin/categories/merge?name=Lamps&name=Lanterns").text
    assert "<h2>Merge 2 categories</h2>" in page and 'class="site-header' in page


def test_a_viewer_is_refused(client, two_libraries):
    with TestClient(client.app) as someone:
        for what in ("merge", "check"):
            assert someone.post(f"/admin/categories/{what}", follow_redirects=False).status_code in (303, 401, 403)


# --- a name that exists, typed in Rename… ---


def test_renaming_to_a_name_that_exists_becomes_a_merge(client, conn, two_libraries):
    html = _popup(client, ["Lanterns"], "Light", what="rename")
    assert "Rename “Lanterns” New name “Light” already exists. These 2 packs will join its 2 packs." in _text(html)
    assert _fields(html)["tag"] == ["Lanterns"]
    assert ">Merge 2 packs</button>" in html

    assert _press(client, ["Lanterns"], "Light", what="rename").status_code == 303
    assert _ended(client).summary == (
        "Merged “Lanterns” into “Light”: 2 packs moved, 1 of them with a longer name."
    )
    assert "First/Light/Sun (Lanterns)" in _where(conn)


def test_enter_before_the_warning_was_shown_shows_it(client, two_libraries):
    """The warning is mandatory: the stamp sent is the one for the name
    the pop-up had answered for."""
    before = _fields(_popup(client, ["Lanterns"], what="rename"))
    answer = client.post("/admin/categories/rename", data={**before, "new": "Light"}, headers=POPUP)
    assert "“Light” already exists. These 2 packs will join its 2 packs." in _text(answer.text)
    assert "Something changed" not in answer.text
    assert _state(client).category_jobs.current is None
    assert _state(client).library_lock.in_use is None


# --- Merge pressed ---


def test_it_merges_and_the_page_says_so(client, config, conn, two_libraries):
    ids = _ids(conn)
    answer = _press(client, ["Lamps", "Lanterns"], "Illumination", tag=["Lanterns"])
    assert (answer.status_code, answer.headers["location"]) == (303, "/admin/categories")
    job = _ended(client)
    assert job.status == "succeeded"
    assert job.summary == "Merged “Lamps” and “Lanterns” into “Illumination”: 3 packs moved."
    page = client.get("/admin/categories").text
    assert job.summary in _text(page)
    assert ">Illumination</a>" in page and ">Lamps</a>" not in page
    assert _where(conn) == {
        "Second/Illumination/Desk", "First/Illumination/Sun", "First/Illumination/Moon",
        "First/Light/Sun", "Second/Light/Star", "First/_UNSORTED/Loose",
    }
    assert _ids(conn) == ids
    assert _state(client).library_lock.in_use is None
    tagged = conn.execute(
        "SELECT p.display_name, t.name, u.display_name FROM pack_tags pt JOIN packs p ON p.id = pt.pack_id "
        "JOIN tags t ON t.id = pt.tag_id JOIN users u ON u.id = pt.created_by ORDER BY 1"
    ).fetchall()
    assert [tuple(row) for row in tagged] == [("Moon", "Lanterns", "owner"), ("Sun", "Lanterns", "owner")]


def test_what_changed_since_it_opened_is_said_first(client, config, two_libraries):
    data = _fields(_popup(client, ["Lamps", "Lanterns"], "Light"))
    _pack(Path(config.stl_out_path), "Light", "Moon", {"a.stl": 10})
    answer = client.post("/admin/categories/merge", data=data, headers=POPUP)
    assert "Something changed since this opened. Look again, then press Merge." in _text(answer.text)
    assert "2 packs get a longer name" in _text(answer.text)
    assert _state(client).category_jobs.current is None


def test_while_it_runs_the_page_says_how_far_it_is_and_stop_ends_it(client, conn, two_libraries, monkeypatch):
    began, go = threading.Event(), threading.Event()
    really = merge_categories.library_moves.move

    def waits(source, target, config_path):
        began.set()
        assert go.wait(10)
        really(source, target, config_path)

    monkeypatch.setattr(merge_categories.library_moves, "move", waits)
    _press(client, ["Lamps", "Lanterns"], "Illumination")
    assert began.wait(10)
    page = client.get("/admin/categories").text
    assert "Merging “Lamps” and “Lanterns” into “Illumination”" in _text(page)
    assert "Packs: 0/3" in _text(page)
    bar = client.get("/activity").text
    assert f'data-held="{lib_lock.not_while(lib_lock.CATEGORY_MERGE)}"' in bar
    assert _press(client, ["Lanterns"], "Moons", what="rename").headers["location"] == "/admin/categories"

    _post(client, "/admin/jobs/categories/cancel")
    assert "it stops after the current pack" in client.get("/admin/categories/job").text
    go.set()
    job = _ended(client)
    assert job.summary == "Stopped. 1 of 3 packs moved to “Illumination”. The rest are where they were."
    assert job.summary in _text(client.get("/admin/categories").text)
    assert len([place for place in _where(conn) if "/Illumination/" in place]) == 1


def test_a_prepared_download_loses_its_category_and_the_page_says_which(client, config, two_libraries):
    pack_categories.set_for(config.config_path, unit_id="one", category="Lamps", source_name="Train.zip")
    _press(client, ["Lamps", "Lanterns"], "Illumination")
    _ended(client)
    page = _text(client.get("/admin/categories").text)
    assert "Choose a new category for “Train.zip” on the Import page ." in page
    assert pack_categories.notes(config.config_path) == {"one": "“Lamps” is now “Illumination”. Choose a category."}


def test_a_start_finishes_the_pack_the_last_stop_cut_off(client, config, conn, two_libraries):
    first = Path(config.stl_out_path)
    ids = _ids(conn)
    (first / "Illumination").mkdir()
    (first / "Lanterns/Sun").rename(first / "Illumination/Sun")
    sun = conn.execute("SELECT id FROM packs WHERE stl_out_path = ?", (str(first / "Lanterns/Sun"),)).fetchone()[0]
    entry = {
        "pack": sun, "from": str(first / "Lanterns/Sun"), "to": str(first / "Illumination/Sun"),
        "was": "Lanterns", "longer": None, "tag": None, "user": None,
    }
    (config.config_path / merge_categories.FILENAME).write_text(json.dumps({"begun": [entry]}))

    with TestClient(create_app(config)):
        pass

    assert {"First/Illumination/Sun", "First/Lanterns/Moon"} <= _where(conn)
    _read(config)
    assert _ids(conn) == ids


def test_its_job_has_a_name_everywhere():
    assert activity.KINDS[activity.CATEGORY_MERGE_ACTION].plain == lib_lock.CATEGORY_MERGE


# --- folders not in the library yet ---


@pytest.fixture
def new_folders(config, two_libraries) -> tuple[Path, Path]:
    """One in each of two categories."""
    first = Path(config.stl_out_path)
    _pack(first, "Lanterns", "Lava", {"a.stl": 10})
    _pack(first, "Light", "Torch", {"b.stl": 20})
    return first / "Lanterns" / "Lava", first / "Light" / "Torch"


def test_each_has_a_ticked_box(client, new_folders):
    html = _popup(client, ["Lamps", "Lanterns", "Light"], "Illumination")
    said = _text(html)
    assert (
        "Not in the library yet These folders move too. Checked, they become packs. "
        "Unchecked, they wait for the next Refresh library." in said
    )
    assert "Lava in “Lanterns” of “First” Torch in “Light” of “First”" in said
    fields = _fields(html)
    assert len(fields["add"]) == 2 and fields["folders"] == [",".join(fields["add"])]


def test_a_box_unticked_stays_so_while_the_name_is_typed(client, new_folders):
    """Through a name that lists other folders, and one that lists none."""
    fields = _fields(_popup(client, ["Lanterns", "Light"], "Illumination"))
    lava, torch = fields["add"]
    data = {**fields, "add": [torch]}
    for typed in ("Light", "_UNSORTED", "Illumination"):
        answer = client.post("/admin/categories/check", data={**data, "new": typed})
        assert answer.status_code == 200
        # The answer replaces its part of the form, whose rest stays.
        data = {**data, "add": [], **_fields(answer.text)}
        assert lava not in data["add"]
    assert data["add"] == [torch]


def test_the_ticked_one_becomes_a_pack_and_is_drawn(client, conn, new_folders):
    fields = _fields(_popup(client, ["Lanterns", "Light"], "Illumination"))
    lava, _torch = fields["add"]
    job = _press(client, ["Lanterns", "Light"], "Illumination", add=[lava])
    assert job.status_code == 303
    done = _ended(client)

    assert done.status == "succeeded", done.error
    assert "First/Illumination/Lava" in _where(conn) and "First/Illumination/Torch" not in _where(conn)
    added = done.payload.result.added.libraries[0]
    assert (added.label, [name for _id, name in added.packs]) == ("First", ["Lava"])
    assert "1 thumbnail" in added.drawing
    page = _text(client.get("/admin/categories").text)
    assert f"Added “Lava” to “First”. {added.drawing}" in page


def test_a_rename_offers_them_too(client, conn, config, new_folders):
    html = _popup(client, ["Lanterns"], "Candles", what="rename")
    assert "This folder moves too. Checked, it becomes a pack." in _text(html)
    assert "Lava in “First”" in _text(html)
    assert _press(client, ["Lanterns"], "Candles", what="rename").status_code == 303
    done = _ended(client)
    assert done.payload.stops == "it stops before the next library or folder."
    assert "First/Candles/Lava" in _where(conn)


def test_a_folder_that_came_since_is_shown_first(client, conn, config, new_folders):
    """Pressed from a pop-up that did not name it."""
    data = _fields(_popup(client, ["Lanterns"], "Candles", what="rename"))
    _pack(Path(config.stl_out_path), "Lanterns", "Later", {"c.stl": 5})
    answer = client.post("/admin/categories/rename", data=data, headers=POPUP, follow_redirects=False)
    assert answer.status_code == 200
    assert "Something changed since this opened." in answer.text and "Later" in answer.text
    assert _state(client).category_jobs.current is None
    assert len(_fields(answer.text)["add"]) == 2


def test_more_than_a_form_holds_are_for_refresh_library(client, conn, new_folders, monkeypatch):
    monkeypatch.setattr(category_popup, "MOST_BOXES", 1)
    html = _popup(client, ["Lanterns", "Light"], "Illumination")
    assert "These folders move too. Refresh library on the Libraries page adds them." in _text(html)
    fields = _fields(html)
    assert "add" not in fields and fields["folders"] == [""]
    assert _press(client, ["Lanterns", "Light"], "Illumination").status_code == 303
    assert _ended(client).payload.result.added.libraries == ()
    assert not any(place.endswith(("Lava", "Torch")) for place in _where(conn))
