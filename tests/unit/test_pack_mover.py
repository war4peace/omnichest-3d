"""The line of moves of packs to another library, in the running server
(webui/pack_mover.py): one move after another, a Pause, a Stop and a Resume,
what a stop of the server leaves for the next start, and what is refused
while a pack is copied. The move itself: test_move_packs.py."""

from __future__ import annotations

import html
import threading
import time

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _pack
from tests.unit.test_move_packs import ONE, TWO, Tool, _files
from tests.unit.test_resume import _csrf, _login_as_admin
from omnichest3d import copying, library_db, share_address
from omnichest3d.webui import activity, pack_mover
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app


def _until(what, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.01)


class Held:
    """Copies that wait, each until it is let through or stopped."""

    def __init__(self, monkeypatch) -> None:
        self.asked: list[str] = []
        self.go = threading.Event()
        real = copying.copy_hashed

        def copy(source, target, *, cancel=None, **how):
            self.asked.append(source.name)
            while not self.go.wait(0.01):
                if cancel is not None and cancel.is_set():
                    raise copying.CopyStopped
            return real(source, target, cancel=cancel, **how)

        monkeypatch.setattr(copying, "copy_hashed", copy)


@pytest.fixture
def held(monkeypatch):
    monkeypatch.setattr(share_address, "one_mount", lambda one, other: False)
    monkeypatch.setattr(pack_mover, "EVERY", 0.05)
    return Held(monkeypatch)


@pytest.fixture
def tool(tmp_path):
    tool = Tool(tmp_path)
    tool.packs = [_pack(tool.one, "Fantasy", name) for name in ("Dragon", "Orc", "Elf")]
    tool.read()
    return tool


class Server:
    def __init__(self, tool: Tool) -> None:
        self.tool, self.app = tool, create_app(tool.config)
        self.app.state.pack_mover._every = 0.05
        self.mover, self.jobs = self.app.state.pack_mover, self.app.state.move_jobs

    def ask(self, *folders, **how) -> int:
        packs = [(self.tool.pack(folder)["id"], None) for folder in folders]
        return self.mover.ask(self.tool.conn, packs, self.tool.ids[TWO], **how)

    def state(self, move_id: int) -> str:
        return library_db.pack_move(self.tool.conn, move_id).state

    def is_over(self, move_id: int) -> bool:
        return self.state(move_id) == library_db.MOVE_FINISHED and self.jobs.current.status != "running"


def test_moves_go_one_after_another_by_themselves(tool, held):
    server = Server(tool)
    with TestClient(server.app):
        first, second = server.ask(tool.packs[0]), server.ask(tool.packs[1], tool.packs[2])
        _until(lambda: held.asked)
        assert held.asked == ["Dragon.stl"] and server.state(second) == library_db.MOVE_WAITING
        held.go.set()
        _until(lambda: server.is_over(second))
        assert server.state(first) == library_db.MOVE_FINISHED
        assert server.jobs.current.summary == "Moved 2 of 2 packs."
    assert sorted(p.name for p in (tool.two / "Fantasy").iterdir()) == ["Dragon", "Elf", "Orc"]
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_a_paused_move_keeps_its_place_and_goes_on_with_resume(tool, held):
    server = Server(tool)
    with TestClient(server.app):
        first, second = server.ask(*tool.packs[:2]), server.ask(tool.packs[2])
        _until(lambda: held.asked)
        assert server.mover.pause(tool.conn, first)
        _until(lambda: server.jobs.current.status != "running")
        held.go.set()
        time.sleep(0.3)
        assert (server.state(first), server.state(second)) == (library_db.MOVE_PAUSED, library_db.MOVE_WAITING)
        assert held.asked == ["Dragon.stl"] and not (tool.two / "Fantasy").exists()
        tool.nothing_left_over()

        assert server.mover.resume(tool.conn, first) and not server.mover.resume(tool.conn, first)
        _until(lambda: server.is_over(second))
    assert [state for state, _ in tool.outcome(first)] == [library_db.PACK_MOVED] * 2


def test_a_stop_forgets_the_packs_that_wait_and_the_next_move_begins(tool, held):
    server = Server(tool)
    with TestClient(server.app):
        first, second = server.ask(*tool.packs[:2]), server.ask(tool.packs[2])
        _until(lambda: held.asked)
        assert server.mover.end(tool.conn, first)
        held.go.set()
        _until(lambda: server.is_over(second))
        assert server.state(first) == library_db.MOVE_STOPPED
    assert [p.name for p in (tool.two / "Fantasy").iterdir()] == ["Elf"]
    assert all(folder.is_dir() for folder in tool.packs[:2])
    tool.nothing_left_over()


@pytest.mark.parametrize("paused", [False, True])
def test_the_next_start_goes_on_with_a_move_unless_it_was_paused(tool, held, paused):
    server = Server(tool)
    with TestClient(server.app):
        move_id = server.ask(*tool.packs)
        _until(lambda: held.asked)
        if paused:
            server.mover.pause(tool.conn, move_id)
    _until(lambda: server.jobs.current.status != "running")
    assert server.state(move_id) == (library_db.MOVE_PAUSED if paused else library_db.MOVE_RUNNING)
    tool.nothing_left_over()

    held.go.set()
    again = Server(tool)
    with TestClient(again.app):
        if paused:
            time.sleep(0.3)
            assert again.jobs.current is None and again.state(move_id) == library_db.MOVE_PAUSED
        else:
            _until(lambda: again.jobs.current is not None and again.is_over(move_id))
            assert len(list((tool.two / "Fantasy").iterdir())) == 3


def test_a_start_settles_the_pack_a_kill_left_in_hand(tool, held):
    """Before anything reads the libraries."""
    held.go.set()
    host = tool.packs[0]
    move_id = tool.ask(host)
    [pack] = library_db.packs_of_move(tool.conn, move_id)
    left = tool.two / "Fantasy" / ".omnichest-moving-abc"
    left.mkdir(parents=True)
    (left / "Dragon.stl").write_bytes(b"solid Dr")
    library_db.begin_step(
        tool.conn, pack.id, library_db.STEP_COPY, from_path=str(host), copy_path=str(left),
        to_path=str(left.with_name("Dragon")), old_path=str(host.with_name(left.name)),
    )
    library_db.pause_pack_move(tool.conn, move_id)
    with TestClient(Server(tool).app):
        pass
    assert not (tool.two / "Fantasy").exists() and _files(host) == {b"Dragon.stl": b"solid Dragon"}
    tool.nothing_left_over()


def test_the_pack_in_hand_is_refused_to_a_rename_and_the_others_are_not(tool, held):
    server = Server(tool)
    with TestClient(server.app, base_url="http://testserver") as client:
        _login_as_admin(client)
        ids = [tool.pack(folder)["id"] for folder in tool.packs]
        move_id = server.ask(tool.packs[0], tool.packs[1])
        _until(lambda: held.asked)

        def rename(pack_id: int, name: str) -> str:
            page = client.get(f"/packs/{pack_id}/rename")
            answer = client.post(
                f"/packs/{pack_id}/rename", data={"new_name": name, "csrf_token": _csrf(page.text)}
            )
            return html.unescape(answer.text)

        assert lib_lock.MOVED_PACK in rename(ids[0], "Wyvern") and tool.packs[0].is_dir()
        # One that waits is renamed, and moves with its new name.
        rename(ids[1], "Better Orc")
        assert (tool.one / "Fantasy" / "Better Orc").is_dir()
        # Something that needs the folders of a library alone is told.
        assert server.app.state.library_lock.take_alone(lib_lock.CATEGORY_RENAME) is not None

        held.go.set()
        _until(lambda: server.is_over(move_id))
        # Free as soon as it has moved.
        rename(ids[0], "Wyvern")
        assert (tool.two / "Fantasy" / "Wyvern").is_dir() and (tool.two / "Fantasy" / "Better Orc").is_dir()


def test_the_packs_moved_since_a_mark_are_told(monkeypatch):
    moved = pack_mover.MovedPacks()
    start = moved.mark
    assert moved.since(start) == (start, [])
    moved.add([7])
    after_one = moved.mark
    moved.add([3, 7])
    assert after_one != start
    assert moved.since(start) == (moved.mark, [3, 7])
    assert moved.since(after_one) == (moved.mark, [3, 7])
    assert moved.since(moved.mark) == (moved.mark, [])

    # Another start's, one not reached yet, and none at all.
    ahead = moved.mark.replace("-3", "-4")
    for unknown in (pack_mover.MovedPacks().mark, ahead, "", "x", start + "x", start.replace("-0", "-" + "9" * 5000)):
        assert moved.since(unknown) == (moved.mark, None), unknown[:20]

    # Too many packs ago.
    monkeypatch.setattr(pack_mover.MovedPacks, "KEPT", 2)
    moved = pack_mover.MovedPacks()
    start = moved.mark
    moved.add([1])
    after_one = moved.mark
    moved.add([2, 3])
    assert moved.since(start) == (moved.mark, None)
    assert moved.since(after_one) == (moved.mark, [2, 3])


def test_what_changes_in_the_lists_is_told_as_it_happens(tool, held):
    """A pack as it is asked for, as it moves and as it stays: each a change,
    and none of them only at the end of the move."""
    server = Server(tool)
    dragon, orc, elf = (tool.pack(folder)["id"] for folder in tool.packs)

    def told(mark: str) -> list[int]:
        return server.mover.moved.since(mark)[1]

    with TestClient(server.app):
        mark = server.mover.moved.mark
        first = server.ask(*tool.packs)
        assert told(mark) == sorted([dragon, orc, elf])
        mark = server.mover.moved.mark
        _until(lambda: held.asked == ["Dragon.stl"])
        assert told(mark) == []
        held.go.set()
        _until(lambda: server.is_over(first))
        assert told(mark) == sorted([dragon, orc, elf])

        # Back to where they came from; one is stopped in the middle, and one
        # before the move has come to it.
        held.go.clear()
        held.asked.clear()
        packs = [(pack, None) for pack in (dragon, orc)]
        second = server.mover.ask(tool.conn, packs, tool.ids[ONE])
        _until(lambda: held.asked)
        mark = server.mover.moved.mark
        assert server.mover.end(tool.conn, second)
        assert told(mark) == sorted([dragon, orc])


def test_a_pack_that_stays_is_told_of_too(tool, held):
    server = Server(tool)
    orc = tool.pack(tool.packs[1])["id"]
    with TestClient(server.app):
        first = server.ask(*tool.packs[:2])
        _until(lambda: held.asked)
        mark = server.mover.moved.mark
        # Its name is taken by the time its turn comes.
        (tool.two / "Fantasy" / "Orc").mkdir(parents=True)
        held.go.set()
        _until(lambda: server.is_over(first))
    assert [state for state, _ in tool.outcome(first)] == [library_db.PACK_MOVED, library_db.PACK_STAYS]
    assert orc in server.mover.moved.since(mark)[1]


def test_the_panel_says_what_moves_and_its_pause_is_kept(tool, held):
    server = Server(tool)
    with TestClient(server.app) as client:
        _login_as_admin(client)
        move_id = server.ask(*tool.packs)
        _until(lambda: held.asked)
        panel = client.get("/activity/panel")
        assert "Moving 3 packs to “Models”" in panel.text and "Pause" in panel.text
        client.post(f"/admin/jobs/{activity.MOVES}/cancel", data={"csrf_token": _csrf(panel.text)})
        _until(lambda: server.jobs.current.status != "running")
        assert server.state(move_id) == library_db.MOVE_PAUSED


def test_a_move_that_fails_is_paused_and_not_begun_again_every_few_seconds(tool, held, monkeypatch):
    calls = []

    def fails(*args, **how):
        calls.append(1)
        raise RuntimeError("no such luck")

    monkeypatch.setattr(pack_mover.move_packs, "run_move", fails)
    server = Server(tool)
    with TestClient(server.app):
        move_id = server.ask(tool.packs[0])
        _until(lambda: server.state(move_id) == library_db.MOVE_PAUSED)
        time.sleep(0.3)
        assert library_db.pack_move(tool.conn, move_id).paused_for == "The move ended with an error: no such luck."
        assert len(calls) == 1
        assert server.app.state.library_lock.take_alone(lib_lock.CATEGORY_RENAME) is None


def test_nothing_waits_for_a_move_of_packs(tool, held):
    """A backup, a restore and a Restart: a move can last for days."""
    server = Server(tool)
    with TestClient(server.app):
        server.ask(tool.packs[0])
        _until(lambda: held.asked)
        assert not activity.anything_running(server.app.state)
    assert tool.ids[ONE] != tool.ids[TWO]
