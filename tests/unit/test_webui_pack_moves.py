"""*Move to library…*, its press, the page of a move and its rows in the
activity panel (webui/routes_pack_moves.py, webui/move_popup.py,
webui/activity.py). What a plan holds: test_plan_move.py. The line of moves:
test_pack_mover.py. The pop-up in a browser: tests/browser/test_move_to_library.py."""

from __future__ import annotations

import html
import re
import shutil
import threading
from dataclasses import replace
from functools import partialmethod

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.execution import category_folders, category_moves, move_room, new_folders, plan_move
from omnichest3d.execution.move_room import Storage
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import activity, move_popup, routes_admin_jobs
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.deps import get_config
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_move_packs import ONE, TWO, Tool
from tests.unit.test_pack_mover import Server, _until, held  # noqa: F401
from tests.unit.test_resume import _csrf, _login_as_admin

HTMX = {"HX-Request": "true"}


@pytest.fixture
def tool(tmp_path):
    tool = Tool(tmp_path)
    tool.dragon, tool.orc, tool.elf = tool.packs = [
        _pack(tool.one, "Fantasy", name) for name in ("Dragon", "Orc", "Elf")
    ]
    tool.vase = _pack(tool.two, "Household", "Vase")
    tool.read()
    return tool


@pytest.fixture
def server(tool, held):  # noqa: F811
    server = Server(tool)
    with TestClient(server.app) as client:
        _login_as_admin(client)
        server.client = client
        server.held = held
        yield server
        held.go.set()


def _text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _value(markup: str, name: str) -> str:
    return html.unescape(re.search(rf'name="{name}" value="([^"]*)"', markup).group(1))


class Popup:
    """The pop-up as a browser sends it: what it was drawn with, and what
    is typed over it."""

    def __init__(self, server: Server, *folders, back: str = "/packs?q=dragon", categories: tuple = ()) -> None:
        self.server, self.client = server, server.client
        self.ids = [server.tool.pack(folder)["id"] for folder in folders]
        asked = {"name": categories, "show": "files"} if categories else {"ids": self.ids, "back": back}
        self.html = self.client.get("/admin/packs/library", params=asked, headers=HTMX).text
        self.fields = {"name": categories} if categories else {"ids": self.ids, "back": back}
        if categories:
            self.fields["back"] = _value(self.html, "back")
        if "<form" in self.html:
            self.fields |= {"csrf_token": _csrf(self.html), "check": _value(self.html, "check")}
        self._drawn()
        if 'hx-trigger="load, ' in self.html:
            # It opens at once, and asks for its check as it opens.
            opened = self.html
            assert "<h4>" not in opened and re.search(r'<button type="submit" disabled>Move</button>', opened)
            says = self.choose(drawn=False, afresh="1")
            del self.fields["afresh"]
            self.html = opened[: opened.index('<div id="pack-move-says">')] + says + "</form>"
            self._drawn()

    def _drawn(self) -> None:
        named = re.findall(r'name="named" value="([^"]+)"', self.html)
        typed = [html.unescape(one) for one in re.findall(r'name="new_name" value="([^"]*)"', self.html)]
        proposed = [html.unescape(one) for one in re.findall(r'name="proposed" value="([^"]*)"', self.html)]
        take = [one for one in named if re.search(rf'name="take" value="{one}"[^>]* checked', self.html)]
        chosen = re.search(r'<option value="(\d+)" selected>', self.html)
        self.fields |= {"named": named, "new_name": typed, "proposed": proposed, "take": take}
        self.fields |= {name: _value(self.html, name) for name in ("seen", "seen_for") if f'name="{name}"' in self.html}
        if chosen:
            self.fields["to"] = chosen.group(1)
        self.fields["offered"] = re.findall(r'name="offered" value="(\d+)"', self.html)
        self.fields["library"] = re.findall(r'name="library" value="(\d+)"[^>]* checked', self.html)

    def choose(self, *, drawn: bool = True, **fields) -> str:
        self.fields |= fields
        self.html = self.client.post("/admin/packs/library/check", data=self.fields, headers=HTMX).text
        if drawn:
            self._drawn()
        return self.html

    def press(self, **fields):
        answer = self.client.post(
            "/admin/packs/library", data=self.fields | fields, headers=HTMX, follow_redirects=False
        )
        self.html = answer.text
        return answer


def _moves(server: Server) -> list:
    return library_db.pack_moves_in_line(server.tool.conn)


def _panel(server: Server) -> str:
    return server.client.get("/activity/panel").text


# --- the pop-up ---


def test_the_pop_up_says_what_goes_where_and_the_press_moves_it(server):
    popup = Popup(server, server.tool.dragon, server.tool.orc)
    said = _text(popup.html)
    assert said.startswith("Move 2 packs to another library")
    # The only library they can go to is chosen, and what it would mean said.
    assert popup.fields["to"] == str(server.tool.ids[TWO])
    assert f"{ONE} / Fantasy {TWO} / Fantasy" in said and "New category folder Fantasy" in said
    assert "Move 2 packs Cancel" in said and "The tool keeps" not in said

    answer = popup.press()
    assert (answer.status_code, answer.headers["location"]) == (303, "/packs?q=dragon&selection=clear")
    (move,) = _moves(server)
    server.held.go.set()
    _until(lambda: server.is_over(move.id))
    assert (server.tool.two / "Fantasy" / "Dragon").is_dir() and not server.tool.orc.exists()
    server.tool.reads_as_it_is()


def test_the_category_for_all_the_packs_is_a_list_and_a_box(server):
    popup = Popup(server, server.tool.dragon)
    assert "The pack keeps its category" in popup.html and "_UNSORTED" not in popup.html
    assert f"{TWO} / Household" in _text(popup.choose(category="Household"))
    assert f"{TWO} / Beasts" in _text(popup.choose(new_category=" Beasts "))
    said = popup.choose(new_category="a/b")
    assert '<p class="error">The category name cannot contain a slash.</p>' in said
    # What was refused is said again at a press, and moves nothing.
    assert "cannot contain a slash" in popup.press().text and _moves(server) == []

    popup.choose(new_category="Beasts")
    server.held.go.set()
    popup.press()
    _until(lambda: (server.tool.two / "Beasts" / "Dragon").is_dir())


def test_a_taken_name_is_typed_over_or_its_pack_left_out(server):
    tool = server.tool
    there = [_pack(tool.two, "Fantasy", name) for name in ("Dragon", "Orc")]
    (there[1] / "more.stl").write_bytes(b"solid more")
    tool.read()
    dragon, orc = tool.pack(tool.dragon)["id"], tool.pack(tool.orc)["id"]
    popup = Popup(server, *tool.packs)
    assert dict(zip(popup.fields["named"], popup.fields["new_name"], strict=True)) == {
        str(dragon): f"Dragon ({ONE})", str(orc): f"Orc ({ONE})",
    }
    said = _text(popup.html)
    assert f"“{TWO}” already has packs with these names." in said
    assert said.count("The same files") == 1 and said.count("Different files") == 1

    named = popup.fields["named"]
    # A name typed stays as another category is chosen, and one that the tool
    # proposed is proposed again: there it is not taken.
    popup.choose(new_name=["Red Dragon" if one == str(dragon) else f"Orc ({ONE})" for one in named], take=[str(dragon)])
    assert popup.fields["take"] == [str(dragon)] and "2 packs" in popup.html
    popup.choose(new_category="Beasts", afresh="1")
    assert popup.fields["named"] == [] and "Move 3 packs" in popup.html
    popup = Popup(server, *tool.packs)
    names = ["Red Dragon" if one == str(dragon) else "" for one in popup.fields["named"]]
    said = popup.choose(new_name=names)
    assert "Orc: The pack name cannot be empty." in said and "disabled" in said
    assert popup.press().status_code == 200 and _moves(server) == []

    popup.fields["take"] = [str(dragon)]
    popup.choose()
    server.held.go.set()
    assert popup.press().status_code == 303
    _until(lambda: (tool.two / "Fantasy" / "Elf").is_dir())
    assert (tool.two / "Fantasy" / "Red Dragon").is_dir() and tool.orc.is_dir()


def test_what_the_pop_up_has_not_said_is_said_before_anything_moves(server):
    popup = Popup(server, server.tool.dragon, server.tool.orc)
    _pack(server.tool.two, "Fantasy", "Orc")
    answer = popup.press()
    assert answer.status_code == 200 and _moves(server) == []
    assert "Something changed since this opened." in answer.text and f"Orc ({ONE})" in answer.text
    popup._drawn()
    assert popup.press().status_code == 303

    # Pressed before it had answered for the category chosen last: said, and
    # nothing has changed.
    popup = Popup(server, server.tool.elf)
    answer = popup.press(category="Household")
    assert answer.status_code == 200 and "Something changed" not in answer.text
    assert f"{TWO} / Household" in _text(answer.text)


def test_the_pop_up_opens_before_the_libraries_are_asked(server, monkeypatch):
    monkeypatch.setattr(plan_move, "plan_move", lambda *how, **more: pytest.fail("asked"))
    page = server.client.get(
        "/admin/packs/library", params={"ids": [server.tool.pack(server.tool.dragon)["id"]]}, headers=HTMX
    ).text
    # The boxes are there to choose from, and it asks for the rest itself.
    assert 'name="category"' in page and 'hx-trigger="load, input delay:250ms"' in page
    assert "None of the packs" not in page and '<button type="submit" disabled>' in page


def test_the_pop_up_can_ask_how_far_its_check_is(server, monkeypatch):
    client, checks = server.client, server.app.state.move_checks
    popup = Popup(server, server.tool.dragon, server.tool.orc)
    address = f"/admin/packs/library/checking/{popup.fields['check']}"
    assert address in popup.html
    # Nothing is being checked now.
    assert client.get(address).status_code == 204

    said = []
    real = plan_move._Planner._on_disk

    def on_disk(self, row):
        said.append(client.get(address))
        return real(self, row)

    monkeypatch.setattr(plan_move, "_AT_ONCE", 1)
    monkeypatch.setattr(plan_move._Planner, "_on_disk", on_disk)
    popup.choose()
    assert said[0].json() == {"words": "Checking packs: 0/2", "percent": 0}
    # The press asks again, and says so too.
    said.clear()
    assert popup.press().status_code == 303 and said[0].json()["words"] == "Checking packs: 0/2"
    assert client.get(address).status_code == 204 and checks._current == {}


def test_a_check_ends_when_the_pop_up_asks_for_something_else(server, monkeypatch):
    popup = Popup(server, server.tool.dragon, server.tool.orc)
    checks, mark = server.app.state.move_checks, popup.fields["check"]
    real = plan_move._Planner._on_disk

    def on_disk(self, row):
        # As the next choice does, while this one is being answered.
        checks._current[mark] = (object(), None)
        return real(self, row)

    monkeypatch.setattr(plan_move._Planner, "_on_disk", on_disk)
    answer = server.client.post("/admin/packs/library/check", data=popup.fields, headers=HTMX)
    assert answer.status_code == 204
    # The newer check is left alone, and nothing but a check is ended: what
    # was pressed is done.
    assert mark in checks._current
    assert popup.press().status_code == 303 and len(_moves(server)) == 1


def test_packs_that_cannot_go_are_listed_with_the_reason(server):
    tool = server.tool
    unfiled = _pack(tool.one, "_UNSORTED", "Unfiled")
    tool.read()
    said = _text(Popup(server, unfiled, tool.dragon).html)
    assert "1 pack does not move Pack Reason Unfiled The pack has no category. Choose a category for the move, " in said
    assert "Move 1 pack Cancel" in said
    assert "Each pack keeps its category" in said and "Choose a category </option>" not in said


def test_a_pack_without_a_category_goes_to_the_one_chosen(server):
    tool = server.tool
    unfiled = _pack(tool.one, "_UNSORTED", "Unfiled")
    tool.read()
    popup = Popup(server, unfiled)
    # It has no category to keep.
    assert "keeps its category" not in popup.html and ">Choose a category</option>" in popup.html
    assert "None of the packs can be moved now." in popup.html and "disabled" in popup.html
    assert popup.press().status_code == 200 and _moves(server) == []

    said = _text(popup.choose(new_category="Star Dust", afresh="1"))
    assert f"Unfiled {ONE} / _UNSORTED {TWO} / Star Dust" in said and "not move" not in said
    server.held.go.set()
    assert popup.press().status_code == 303
    _until(lambda: (tool.two / "Star Dust" / "Unfiled").is_dir())


def test_packs_that_do_not_fit_are_refused_with_how_much_is_missing(server, monkeypatch):
    # 50 GiB, in the unit of the other figures, or they do not add up.
    server.app.dependency_overrides[get_config] = lambda: replace(server.tool.config, free_space_floor_gb=50.0)
    storages = {server.tool.one: Storage(10**14, 10**13), server.tool.two: Storage(10**13, 125 * 10**8)}
    monkeypatch.setattr(
        move_room.room, "__kwdefaults__", {"measure": storages.get, "one_disk": lambda one, other: False}
    )
    popup = Popup(server, server.tool.dragon)
    said = _text(popup.html)
    assert f"Free space in “{TWO}” 12.5 GB" in said
    assert f"Not enough free space in “{TWO}”: 41.2 GB more is needed. The tool keeps 53.7 GB free" in said
    assert "disabled" in popup.html
    assert popup.press().status_code == 200 and _moves(server) == []


def test_a_library_that_cannot_be_written_is_not_offered_and_said(server, monkeypatch):
    shutil.move(server.tool.two, server.tool.two.with_name("elsewhere"))
    server.tool.two.mkdir()
    popup = Popup(server, server.tool.dragon)
    assert "There is no other library that packs can be moved to." in popup.html
    assert "<select" not in popup.html and f"“{TWO}”" in _text(popup.html)


def test_without_javascript_it_is_a_page(server):
    page = server.client.get("/admin/packs/library", params={"ids": [server.tool.pack(server.tool.dragon)["id"]]}).text
    assert "<h2>Move 1 pack to another library</h2>" in page and "Move 1 pack</button>" in page
    empty = server.client.get("/admin/packs/library").text
    assert "Select one or more packs" in _text(empty)
    gone = server.client.get("/admin/packs/library", params={"ids": [99_999]}).text
    assert "1 of the pack you selected is no longer in the library" in _text(gone)


def test_the_button_is_there_with_two_libraries_and_not_with_one(server, tmp_path):
    pack_id = server.tool.pack(server.tool.dragon)["id"]
    assert 'formaction="/admin/packs/library"' in server.client.get("/packs").text
    page = server.client.get(f"/packs/{pack_id}").text
    assert f"/admin/packs/library?ids={pack_id}&amp;back=/packs/{pack_id}" in page

    popup = Popup(server, server.tool.dragon, back=f"/packs/{pack_id}")
    assert popup.press().headers["location"] == f"/packs/{pack_id}"
    page = server.client.get(f"/packs/{pack_id}").text
    assert f"The pack will be moved to “{TWO}”." in html.unescape(page)


def test_one_library_has_no_button(tmp_path):
    config = _config(tmp_path, ONE)
    _pack(tmp_path / ONE, "Fantasy", "Dragon")
    reconcile_library(config)
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        listing, page = client.get("/packs").text, client.get("/packs/1").text
    assert "Dragon" in listing and "/admin/packs/library" not in listing
    assert "Dragon" in page and "/admin/packs/library" not in page


# --- the page of a move, and the panel ---


def test_a_move_has_a_page_with_its_packs_and_its_buttons(server):
    tool, client = server.tool, server.client
    move_id = server.ask(*tool.packs)
    _until(lambda: server.held.asked)
    page = client.get(f"/admin/packs/moves/{move_id}").text
    said = _text(page)
    assert f"Moving 3 packs to “{TWO}”" in said and "Copying “Dragon”" in said and "Packs: 0/3" in said
    assert "Being moved 1" in said and "Waiting 2" in said and "hx-get" in page

    csrf = _csrf(page)
    client.post(f"/admin/packs/moves/{move_id}/pause", data={"csrf_token": csrf})
    _until(lambda: server.jobs.current.status != "running")
    said = _text(client.get(f"/admin/packs/moves/{move_id}", headers=HTMX).text)
    assert said.startswith("This move is paused.") and "Resume Stop" in said and "Waiting 3" in said

    # Its files are nowhere when its turn comes: it stays, with the reason.
    shutil.rmtree(tool.dragon)
    server.held.go.set()
    client.post(f"/admin/packs/moves/{move_id}/resume", data={"csrf_token": csrf})
    _until(lambda: server.is_over(move_id))
    page = client.get(f"/admin/packs/moves/{move_id}", headers=HTMX).text
    said = _text(page)
    assert said.startswith("This move finished") and "Moved 2 of 3 packs." in said
    assert "Not moved 1" in said and "Moved 2" in said and "hx-get" not in page and "<button" not in page
    assert client.get("/admin/packs/moves/99").status_code == 404


def test_a_stopped_move_lists_the_packs_that_waited_as_not_moved(server):
    move_id = server.ask(*server.tool.packs)
    _until(lambda: server.held.asked)
    csrf = _csrf(_panel(server))
    answer = server.client.post(
        f"/admin/packs/moves/{move_id}/stop", data={"csrf_token": csrf, "back": "/activity/panel"},
        follow_redirects=False,
    )
    assert answer.headers["location"] == "/activity/panel"
    _until(lambda: server.jobs.current.status != "running")
    said = _text(server.client.get(f"/admin/packs/moves/{move_id}", headers=HTMX).text)
    assert said.startswith("This move was stopped") and "Not moved 3" in said
    assert said.count("The move was stopped.") == 3


def test_the_panel_lists_the_line_and_keeps_each_result_until_it_is_dismissed(server):
    tool = server.tool
    first, second, third = server.ask(tool.dragon), server.ask(tool.orc), server.ask(tool.elf)
    _until(lambda: server.held.asked)
    said = _text(_panel(server))
    assert said.startswith(f"Running Moving 1 pack to “{TWO}”") and said.count("Pause") == 1
    assert "Waiting" in said and said.count(f"Moving 1 pack to “{TWO}”") == 3

    # Remove takes a move out of the line, and leaves no result.
    csrf = _csrf(_panel(server))
    server.client.post(f"/admin/packs/moves/{third}/stop", data={"csrf_token": csrf, "back": "/activity/panel"})
    server.held.go.set()
    _until(lambda: server.is_over(second))
    said = _text(_panel(server))
    assert said.count("Moved 1 of 1 pack.") == 2 and "Waiting" not in said and tool.elf.is_dir()

    server.client.post(
        "/activity/dismiss", data={"csrf_token": csrf, "job": f"moves {first}"}, headers=HTMX
    )
    assert _text(_panel(server)).count("Moved 1 of 1 pack.") == 1

    # The next start still has the other result.
    with TestClient(create_app(tool.config)) as client:
        client.cookies = server.client.cookies
        assert _text(client.get("/activity/panel").text).count("Moved 1 of 1 pack.") == 1


def test_a_move_paused_by_the_tool_says_why_in_the_panel(server):
    move_id = server.ask(server.tool.dragon)
    _until(lambda: server.held.asked)
    server.mover.pause(server.tool.conn, move_id)
    _until(lambda: server.jobs.current.status != "running")
    library_db.resume_pack_move(server.tool.conn, move_id)
    library_db.pause_pack_move(server.tool.conn, move_id, "Not enough free space in “Models”: 3 GB more is needed.")
    activity.forget_glance(server.app.state)
    said = _text(_panel(server))
    assert "is paused Resume Stop" in said and "3 GB more is needed." in said


def test_only_an_admin_moves_packs(server):
    conn = server.tool.conn
    viewer = library_db.add_user(conn, "viewer", "viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    move_id = server.ask(server.tool.dragon)
    client = server.client
    client.cookies.clear()
    csrf = _csrf(client.get("/login").text)
    client.post("/login", data={"display_name": "viewer", "password": "testpass123", "csrf_token": csrf})
    assert "/admin/packs/library" not in client.get("/packs").text
    csrf = _csrf(client.get("/packs").text)
    for path in ("/admin/packs/library", "/admin/packs/library/checking/x", f"/admin/packs/moves/{move_id}"):
        assert client.get(path).status_code == 403
    for path in ("library", "library/check", *(f"moves/{move_id}/{what}" for what in ("pause", "resume", "stop"))):
        assert client.post(f"/admin/packs/{path}", data={"csrf_token": csrf}).status_code == 403
    assert server.state(move_id) in (library_db.MOVE_RUNNING, library_db.MOVE_WAITING)


def test_a_press_is_refused_while_a_category_is_renamed(server):
    popup = Popup(server, server.tool.dragon)
    lock = server.app.state.library_lock
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) is None
    answer = popup.press()
    assert answer.status_code == 200 and "Nothing was changed" in answer.text and _moves(server) == []
    lock.release(lib_lock.CATEGORY_RENAME)
    assert popup.press().status_code == 303


# --- in the database ---


def test_a_move_to_a_category_goes_to_it_under_its_new_name(tool):
    move_id, other = tool.ask(tool.dragon, category="Beasts"), tool.ask(tool.orc)
    category_folders.clear_choices(tool.conn, tool.config, "Beasts", "Creatures")
    assert library_db.pack_move(tool.conn, move_id).category == "Creatures"
    assert library_db.pack_move(tool.conn, other).category is None


def test_a_database_of_schema_104_gets_the_column_and_keeps_its_moves(tool):
    move_id = tool.ask(tool.dragon)
    tool.conn.execute("ALTER TABLE pack_moves DROP COLUMN dismissed_at")
    tool.conn.execute("PRAGMA user_version = 104")
    tool.conn.commit()
    library_db.initialize_schema(tool.conn)
    assert tool.conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 105
    assert [move.id for move in library_db.pack_moves_in_line(tool.conn)] == [move_id]
    library_db.end_pack_move(tool.conn, move_id, library_db.MOVE_STOPPED)
    # It never began, so there is no result to list.
    assert library_db.results_of_moves(tool.conn) == []


def test_a_database_of_schema_105_can_move_whole_categories(tool):
    move_id = tool.ask(tool.dragon)
    tool.conn.execute("ALTER TABLE pack_move_packs DROP COLUMN to_read")
    tool.conn.execute("DROP TABLE pack_move_folders")
    tool.conn.execute("PRAGMA user_version = 105")
    tool.conn.commit()
    library_db.initialize_schema(tool.conn)
    assert tool.conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 106
    (pack,) = library_db.packs_of_move(tool.conn, move_id)
    assert pack.to_read is None and library_db.folders_of_move(tool.conn, move_id) == []


def _mark(markup: str, name: str = "data-packs-moved") -> str:
    return re.search(rf'{name}="([^"]*)"', markup).group(1)


def test_a_page_drawn_before_a_move_can_ask_what_has_moved(server):
    """Each page that shows packs carries the mark it was drawn at, and the
    top bar the mark now: the pages compare them (base.html)."""
    client, tool = server.client, server.tool
    dragon = tool.pack(tool.dragon)["id"]
    listed, page = client.get("/packs").text, client.get(f"/packs/{dragon}").text
    before = _mark(listed)
    assert _mark(page) == before == _mark(listed, "data-packs-moved-now")

    server.held.go.set()
    move = server.ask(tool.dragon)
    _until(lambda: server.is_over(move))
    after = _mark(client.get("/activity").text, "data-packs-moved-now")
    assert after != before
    assert client.get("/activity/moved", params={"since": before}).json() == {"mark": after, "packs": [dragon]}
    assert client.get("/activity/moved", params={"since": after}).json() == {"mark": after, "packs": []}
    # Before this start of the server: what moved is not known.
    assert client.get("/activity/moved", params={"since": "0-0"}).json() == {"mark": after, "packs": None}
    assert _mark(client.get("/packs", headers=HTMX).text) == after


def _listed(markup: str) -> list[int]:
    return sorted(int(pack) for pack in re.findall(r'data-pack="(\d+)"', markup))


@pytest.mark.parametrize("paused", [False, True])
def test_a_pack_on_its_way_is_in_no_list_and_no_count(server, paused):
    """From the press on, while its move waits, runs or is paused; then in
    the library that has it."""
    client, tool = server.client, server.tool
    dragon, orc, elf, vase = (tool.pack(folder)["id"] for folder in (*tool.packs, tool.vase))
    assert _listed(client.get("/packs").text) == sorted([dragon, orc, elf, vase])

    move = server.ask(tool.dragon, tool.orc)
    _until(lambda: server.held.asked)
    if paused:
        assert server.mover.pause(tool.conn, move)
    page = client.get("/packs").text
    assert _listed(page) == sorted([elf, vase]) and "Packs (2)" in page
    assert "Fantasy (1)" in page
    assert _listed(client.get("/packs", params={"q": "dragon"}).text) == []
    # Its own page opens.
    assert client.get(f"/packs/{dragon}").status_code == 200

    server.held.go.set()
    if paused:
        assert server.mover.resume(tool.conn, move)
    _until(lambda: server.is_over(move))
    assert _listed(client.get("/packs", params={"q": f"library:{TWO}"}).text) == sorted([dragon, orc, vase])


def test_a_pack_whose_move_is_stopped_is_listed_where_it_was(server):
    client, tool = server.client, server.tool
    move = server.ask(tool.dragon, tool.orc)
    _until(lambda: server.held.asked)
    assert len(_listed(client.get("/packs").text)) == 2
    assert server.mover.end(tool.conn, move)
    assert len(_listed(client.get("/packs", params={"q": f"library:{ONE}"}).text)) == 3


# --- whole categories ---


def test_the_categories_page_offers_the_move_where_there_is_a_library_to_move_to(server):
    page = server.client.get("/admin/categories").text
    assert re.search(r'<button type="submit" id="move-categories" formaction="/admin/packs/library"', page)
    boxes = re.findall(r'<input type="checkbox" name="name"[^>]*>', page)
    # A move waits its turn beside anything, so its boxes stay in use.
    assert boxes and not any("data-needs-alone" in box for box in boxes)

    server.tool.conn.execute("UPDATE library_folders SET set_aside_at = 'now' WHERE id = ?", (server.tool.ids[TWO],))
    server.tool.conn.commit()
    page = server.client.get("/admin/categories").text
    boxes = re.findall(r'<input type="checkbox" name="name"[^>]*>', page)
    assert 'id="move-categories"' not in page and boxes and all("data-needs-alone" in box for box in boxes)


def test_the_pop_up_of_a_category_says_what_moves_and_the_press_moves_it(server):
    tool = server.tool
    _pack(tool.one, "Fantasy", "New")
    popup = Popup(server, categories=("Fantasy",))
    said = _text(popup.html)
    assert said.startswith("Move “Fantasy” to another library")
    assert "The packs in the category move to the other library." in said
    assert "1 folder is not in the library yet." in said
    assert "The tool reads the folder first, then moves the folder as a pack." in said
    assert f"The folder of “Fantasy” will be removed from “{ONE}” when the folder is empty." in said
    assert "New not in the library yet" in said and "Move 4 packs Cancel" in said
    # One library alone gives packs, so there is no box.
    assert popup.fields["offered"] == []

    answer = popup.press()
    assert (answer.status_code, answer.headers["location"]) == (303, "/admin/categories?show=files")
    (move,) = _moves(server)
    # Its packs are in no number of the page that the press returns to.
    rows = re.findall(r'aria-label="Select ([^"]+)"', server.client.get("/admin/categories").text)
    assert rows == ["Household", "_UNSORTED"]
    server.held.go.set()
    _until(lambda: server.is_over(move.id))
    assert not (tool.one / "Fantasy").exists() and (tool.two / "Fantasy" / "New").is_dir()
    page = _text(server.client.get(f"/admin/packs/moves/{move.id}").text)
    assert "Moved 4 of 4 packs." in page
    assert f"Category folders 1 Category Library Folder Fantasy {ONE} Removed, because the folder was empty." in page
    tool.reads_as_it_is()


def test_the_page_of_a_move_says_that_it_reads_folders_first(server, monkeypatch):
    _pack(server.tool.one, "Fantasy", "New")
    reading, go = threading.Event(), threading.Event()
    real = new_folders.add

    def add(*args, **how):
        reading.set()
        assert go.wait(10)
        return real(*args, **how)

    monkeypatch.setattr(new_folders, "add", add)
    Popup(server, categories=("Fantasy",)).press()
    (move,) = _moves(server)
    assert reading.wait(10)
    try:
        page = _text(server.client.get(f"/admin/packs/moves/{move.id}", headers=HTMX).text)
        assert page.startswith("Reading 1 folder that is not in the library yet.")
        # The library is held meanwhile, as a refresh would hold it.
        assert server.app.state.library_lock.holders() == [(lib_lock.MOVED_FOLDERS, server.tool.ids[ONE])]
    finally:
        go.set()
        server.held.go.set()
    _until(lambda: server.is_over(move.id))


def test_a_folder_of_a_move_is_in_no_list_once_it_is_a_pack(server, monkeypatch):
    """Between the reading that makes it a pack and the move's own note of
    that, which comes when all the folders of the library are read."""
    tool = server.tool
    new = _pack(tool.one, "Fantasy", "New")
    read, go = threading.Event(), threading.Event()
    real = library_db.folders_are_packs

    def note(conn, packs):
        if packs:
            read.set()
            assert go.wait(10)
        real(conn, packs)

    monkeypatch.setattr(library_db, "folders_are_packs", note)
    Popup(server, categories=("Fantasy",)).press()
    (move,) = _moves(server)
    assert read.wait(10)
    try:
        assert tool.pack(new) is not None
        assert _listed(server.client.get("/packs").text) == [tool.pack(tool.vase)["id"]]
        page = server.client.get("/admin/categories").text
        assert "Fantasy" not in re.findall(r'aria-label="Select ([^"]+)"', page)
        assert tool.pack(new)["id"] in {pack.pack_id for pack in library_db.packs_in_line(tool.conn)}
    finally:
        go.set()
        server.held.go.set()
    _until(lambda: server.is_over(move.id))
    assert (tool.two / "Fantasy" / "New").is_dir()


def test_new_packs_are_handed_to_the_thumbnails_of_the_library_they_are_in(server, monkeypatch):
    handed = []
    monkeypatch.setattr(
        routes_admin_jobs,
        "hand_a_pack_to_thumbnails",
        lambda config, jobs, folder_id, to_draw: handed.append((folder_id, to_draw)) or "",
    )
    _pack(server.tool.one, "Fantasy", "New", {"a.stl": b"solid a", "b.stl": b"solid b"})
    server.held.go.set()
    Popup(server, categories=("Fantasy",)).press()
    _until(lambda: not _moves(server) and server.mover.progress is None)
    assert handed == [(server.tool.ids[TWO], 2)]


def test_each_library_that_has_the_category_gets_a_box(tmp_path, held):  # noqa: F811
    tool = Tool(tmp_path)
    tool.config = replace(_config(tmp_path, ONE, TWO, "Archive"), free_space_floor_gb=0.0)
    archive = tmp_path / "Archive"
    _pack(tool.one, "Fantasy", "Dragon")
    _pack(archive, "Fantasy", "Orc")
    _pack(archive, "Beasts", "Boar")
    tool.read()
    server = Server(tool)
    with TestClient(server.app) as client:
        _login_as_admin(client)
        server.client = client
        popup = Popup(server, categories=("Fantasy", "Beasts"))
        said = _text(popup.html)
        assert said.startswith("Move 2 categories to another library") and "Beasts, Fantasy" in said
        # Three libraries to choose from, so none is chosen, and there is nothing to say.
        assert "Move the packs of these libraries" not in said and "to" not in popup.fields
        assert popup.press().status_code == 200 and _moves(server) == []

        said = _text(popup.choose(to=str(tool.ids[TWO])))
        assert "Move the packs of these libraries Archive 2 packs stl_lib 1 pack" in said
        assert "The folders of these categories will be removed from “Archive” and “stl_lib”" in said
        said = _text(popup.choose(library=[str(tool.ids["Archive"])], afresh="1"))
        assert popup.fields["library"] == [str(tool.ids["Archive"])] and len(popup.fields["offered"]) == 2
        assert "Move 2 packs Cancel" in said and "Dragon" not in said
        assert "Check one library or more." in _text(popup.choose(library=[]))
        assert re.search(r"<button type=\"submit\" disabled>", popup.html)

        popup.choose(library=[str(tool.ids["Archive"])])
        assert popup.press().status_code == 303
        (move,) = _moves(server)
        packs = library_db.packs_of_move(tool.conn, move.id)
        assert sorted(pack.name for pack in packs) == ["Boar", "Orc"]
        assert len(library_db.folders_of_move(tool.conn, move.id)) == 2
        held.go.set()


def test_what_changed_in_a_category_since_is_said_before_anything_moves(server):
    popup = Popup(server, categories=("Fantasy",))
    _pack(server.tool.one, "Fantasy", "Came later")
    answer = popup.press()
    assert answer.status_code == 200 and "Something changed since this opened." in answer.text
    assert "Came later" in answer.text and _moves(server) == []
    popup._drawn()
    assert popup.press().status_code == 303


def test_a_category_with_nothing_in_it_says_so(server):
    library_db.set_category_hidden(server.tool.conn, "Ghosts", hidden=True)
    popup = Popup(server, categories=("Ghosts",))
    popup.choose(to=str(server.tool.ids[TWO]))
    assert "There are no packs to move." in _text(popup.html) and popup.press().status_code == 200
    assert _moves(server) == []


def test_a_hidden_category_s_packs_stay_hidden_in_the_category_chosen(server):
    library_db.set_category_hidden(server.tool.conn, "Fantasy", hidden=True)
    _pack(server.tool.one, "Fantasy", "New")
    popup = Popup(server, categories=("Fantasy",))
    assert "These packs stay hidden from viewers." in _text(popup.choose(category="Household"))
    popup.press()
    server.held.go.set()
    _until(lambda: not _moves(server))
    rows = server.tool.conn.execute("SELECT display_name, hidden FROM packs WHERE category = 'Household'").fetchall()
    assert sorted((row["display_name"], row["hidden"]) for row in rows) == [
        ("Dragon", 1), ("Elf", 1), ("New", 1), ("Orc", 1), ("Vase", 0)
    ]


def test_packs_without_a_category_wait_for_the_one_chosen_before_anything_is_checked(server, monkeypatch):
    _pack(server.tool.one, "_UNSORTED", "Loose")
    server.tool.read()
    looks = []
    real = category_moves.look
    monkeypatch.setattr(category_moves, "look", lambda *args: looks.append(1) or real(*args))
    popup = Popup(server, categories=("_UNSORTED",))
    assert "The packs in “_UNSORTED” have no category. Choose a category for the packs." in _text(popup.html)
    assert re.search(r'<button type="submit" disabled>Move</button>', popup.html) and looks == []
    assert popup.press().status_code == 200 and _moves(server) == []
    assert "Move 1 pack Cancel" in _text(popup.choose(category="Household")) and looks == [1]


def test_a_long_list_of_packs_is_cut_and_says_how_many_more(server, monkeypatch):
    monkeypatch.setattr(move_popup.Popup, "__init__", partialmethod(move_popup.Popup.__init__, listed=1))
    said = _text(Popup(server, *server.tool.packs).html)
    assert "And 2 more." in said and "Move 3 packs Cancel" in said
