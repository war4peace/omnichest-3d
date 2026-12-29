"""The libraries of a Docker install watched for changes, as the server
does it and as the pages show it (webui/library_watching.py and
webui/library_changes.py), on real folders, with a quiet of a fraction of
a second."""

import errno
import logging
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import partial

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_looks import Held, _login, config, libraries  # noqa: F401 - fixtures
from omnichest3d import inotify, library_db, library_folders, settings, share_address
from omnichest3d.execution import library_changes, library_look
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.library_watch import Watcher
from omnichest3d.webui import app as app_module
from omnichest3d.webui import library_looks, library_watching
from omnichest3d.webui.library_watching import LibraryWatching


def until(what, within=15.0):
    deadline = time.monotonic() + within
    while True:
        answer = what()
        if answer:
            return answer
        assert time.monotonic() < deadline, "it never came"
        time.sleep(0.02)


class Server:
    """The server of a Docker install, and the two libraries it has."""

    def __init__(self, client, config, libraries, caplog):  # noqa: F811
        self.client, self.config, self.caplog = client, config, caplog
        self.one, self.two = libraries
        self.state = client.app.state
        self.watching = self.state.library_watching
        self.watcher = self.watching.watcher
        self.conn = library_db.connect(config.database_path)
        self.token = _login(client)

    def pack(self, path):
        return library_db.find_pack_by_stl_out_path(self.conn, str(path))

    def is_watched(self, library):
        return self.watcher.is_whole(library.id) and not self.busy()

    def busy(self):
        job = self.state.look_jobs.current
        return job is not None and job.status == "running"

    def icon(self, library):
        """(its colour, its words, whether a line goes through it)"""
        html = self.client.get(f"/admin/libraries/{library.id}/watching").text
        words = re.search(r'class="watch-words"[^>]*>(.*?)</span>', html, re.S).group(1)
        return (
            re.search(r'class="watch watch-(\w+)"', html).group(1),
            re.sub(r"<[^>]+>", "", words).strip(),
            "watch-cut" in html,
        )

    def switch(self, library, on):
        return self.client.post(
            f"/admin/libraries/{library.id}/settings/watch",
            data={"csrf_token": self.token, **({"watched": "on"} if on else {})}, headers={"hx-request": "true"},
        )

    def said(self):
        found = [record.getMessage() for record in self.caplog.records]
        lines = [line.removeprefix("Monitoring: ") for line in found if "Monitoring" in line]
        self.caplog.clear()
        return lines


@pytest.fixture
def docker(config, libraries, monkeypatch, caplog):  # noqa: F811
    """A server started in a container: yields what starts it."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    monkeypatch.setattr(
        app_module, "LibraryWatching",
        lambda state, config: LibraryWatching(
            state, config, watcher=Watcher(quiet=0.3, moved=0.1), every=0.02, tries_every=0.2
        ),
    )
    running = []

    def start():
        client = TestClient(app_module.create_app(config))
        client.__enter__()
        server = Server(client, config, libraries, caplog)
        running.append(server)
        return server

    yield start
    for server in running:
        server.conn.close()
        server.client.__exit__(None, None, None)


@pytest.fixture
def server(docker):
    server = docker()
    until(lambda: server.is_watched(server.one) and server.is_watched(server.two))
    server.said()
    return server


def _begins_nothing(server, monkeypatch):
    """No look begins a library's watching from here on. Under the lock
    the watching decides in: its own thread may be deciding right now, and
    would still begin one."""
    with server.state.look_starts:
        monkeypatch.setattr(server.watching, "_to_begin", lambda: [])


# --- what it does ---


def test_the_look_after_a_start_begins_the_watching(docker):
    server = docker()
    until(lambda: server.is_watched(server.one) and server.is_watched(server.two))

    said = server.said()
    assert "“one” is monitored, in 5 folders" in said
    assert "“two” is monitored, in 5 folders" in said
    colour, words, crossed_out = server.icon(server.one)
    assert (colour, crossed_out) == ("on", False)
    assert re.fullmatch(r"Monitored since \S+\. No change yet\.", words)


def test_a_pack_that_changes_is_read_by_itself(server):
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")

    until(lambda: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)
    until(lambda: not server.busy())

    assert server.said() == ["in “one”, “Cat/one 0” was read again: 1 file new"]
    job = server.state.look_jobs.current
    assert (job.action, job.summary) == ("library_changes", "“one”: 1 pack changed.")
    assert server.icon(server.one)[1] == "Monitored. Last change read just now."
    assert "No change yet" in server.icon(server.two)[1]


def test_the_last_change_read_is_remembered_across_a_restart(config, libraries, docker):  # noqa: F811
    """The tab must not say *No change yet* after a restart, when
    changes were read before it."""
    conn = library_db.connect(config.database_path)
    two_days_ago = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    library_db.set_meta(conn, f"{library_db.CHANGE_READ_PREFIX}{libraries[0].id}", two_days_ago)
    conn.close()

    server = docker()
    until(lambda: server.is_watched(server.one) and server.is_watched(server.two))

    assert server.icon(server.one)[1] == "Monitored. Last change read 2 days ago."
    assert "No change yet" in server.icon(server.two)[1]


def test_packs_come_move_and_go_by_themselves(server):
    cat = server.one.path / "Cat"
    first = server.pack(cat / "one 0")["id"]
    (cat / "new").mkdir()
    (cat / "new" / "a.stl").write_bytes(b"a")
    (cat / "one 0").rename(cat / "renamed")
    shutil.rmtree(cat / "one 1")

    until(
        lambda: server.pack(cat / "new") and server.pack(cat / "renamed")
        and server.pack(cat / "one 1")["missing_since"]
    )

    assert server.pack(cat / "renamed")["id"] == first
    until(lambda: not server.busy())
    said = server.said()
    for line in (
        "in “one”, “Cat/one 0” is now “Cat/renamed”",
        "in “one”, “Cat/new” is a new pack, with 1 file",
        "in “one”, the folder of “Cat/one 1” is missing from the share",
    ):
        assert line in said


def test_a_pack_moved_to_another_library_is_followed(server):
    first = server.pack(server.one.path / "Cat" / "one 0")["id"]
    (server.one.path / "Cat" / "one 0").rename(server.two.path / "Cat" / "one 0")

    moved = until(lambda: server.pack(server.two.path / "Cat" / "one 0"))

    assert (moved["id"], moved["folder_id"]) == (first, server.two.id)


def test_what_the_tool_did_itself_starts_no_reading(server, monkeypatch):
    """A pack renamed and one deleted by the tool: the rows say so already."""
    started = []
    monkeypatch.setattr(library_changes, "read_changes", lambda *a, **k: started.append(k) or 1 / 0)
    cat = server.one.path / "Cat"
    with server.state.library_lock.held_by("a pack rename", server.one.id):
        (cat / "one 0").rename(cat / "renamed")
        library_db.carry_pack(server.conn, server.pack(cat / "one 0")["id"], str(cat / "renamed"), adopted_unit_id="x")
        shutil.rmtree(cat / "one 1")
        library_db.delete_pack(server.conn, server.pack(cat / "one 1")["id"])
        shutil.rmtree(cat / "one 2")
        library_db.record_missing_packs(server.conn, [server.pack(cat / "one 2")["id"]], ())
    assert server.watcher.caught_up()
    time.sleep(0.6)

    assert started == [] and not server.watcher._moves and not server.watcher._gone


def test_a_pack_the_tool_has_forgotten_is_new_where_it_was_moved(server):
    old = server.one.path / "Cat" / "one 0"
    library_db.delete_pack(server.conn, server.pack(old)["id"])
    old.rename(server.one.path / "Cat" / "renamed")

    until(lambda: server.pack(server.one.path / "Cat" / "renamed"))


def test_a_pack_forgotten_as_its_reading_begins_is_new_where_it_was_moved(server, monkeypatch):
    monkeypatch.setattr(server.watching, "_less_what_is_known", lambda conn, taken: taken)
    old = server.one.path / "Cat" / "one 0"
    library_db.delete_pack(server.conn, server.pack(old)["id"])
    old.rename(server.one.path / "Cat" / "renamed")

    until(lambda: server.pack(server.one.path / "Cat" / "renamed"))


def test_a_reading_waits_for_a_press_that_came_as_it_began(server, monkeypatch):
    reached, go = threading.Event(), threading.Event()
    really = library_changes.read_changes

    def held(*args, **given):
        reached.set()
        assert go.wait(10)
        return really(*args, **given)

    monkeypatch.setattr(library_changes, "read_changes", held)
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")
    assert reached.wait(10)
    lock = server.state.library_lock
    assert lock.take("a pack merge", server.one.id) is None
    go.set()
    time.sleep(0.4)

    assert len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 1 and server.busy()
    lock.release("a pack merge", server.one.id)
    until(lambda: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)


def test_what_could_not_be_started_is_read_later(server, monkeypatch):
    refused = []
    really = library_watching.library_changes.start

    def start(state, config, noticed):  # noqa: F811
        if not refused:
            refused.append(noticed)
            return False
        return really(state, config, noticed)

    monkeypatch.setattr(library_watching.library_changes, "start", start)
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")

    until(lambda: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)
    assert refused


def test_a_press_goes_first_and_what_changed_is_read_after(server):
    pack = server.one.path / "Cat" / "one 0"
    lock = server.state.library_lock
    assert lock.take("a pack merge", server.one.id) is None
    (pack / "tail.stl").write_bytes(b"tail")
    (server.two.path / "Cat" / "two 0" / "tail.stl").write_bytes(b"tail")

    until(lambda: len(library_db.list_models(server.conn, server.pack(server.two.path / "Cat/two 0")["id"])) == 2)
    assert len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 1
    lock.release("a pack merge", server.one.id)

    until(lambda: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)


def test_what_changes_while_a_look_goes_on_is_read_after_it(docker, monkeypatch):
    held = Held(monkeypatch)
    server = docker()
    assert held.reached.wait(10)
    colour, words, _ = server.icon(server.one)
    assert colour == "busy"
    assert re.fullmatch(
        r"Looking for what changed while the tool was off(: \d+%)?\. Changes made now are read too\.", words
    )
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")
    held.go.set()

    until(lambda: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)


def test_a_reading_stopped_is_read_later(server, monkeypatch):
    reached, go = threading.Event(), threading.Event()
    really = library_changes._mark_gone

    def held(*args):
        reached.set()
        assert go.wait(10)
        return really(*args)

    monkeypatch.setattr(library_changes, "_mark_gone", held)
    (server.one.path / "Cat" / "one 0" / "tail.stl").write_bytes(b"tail")
    shutil.rmtree(server.one.path / "Cat" / "one 1")
    assert reached.wait(10)
    server.state.look_jobs.cancel()
    monkeypatch.setattr(library_changes, "_mark_gone", really)
    go.set()

    until(lambda: server.pack(server.one.path / "Cat" / "one 1")["missing_since"])


def test_stopped_in_one_library_the_other_is_read_later(server, monkeypatch):
    reached, go, stopped = threading.Event(), threading.Event(), []
    really = library_changes.read_changes

    def held(config, library, **given):  # noqa: F811
        if not stopped:
            stopped.append(library.label)
            reached.set()
            assert go.wait(10)
        return really(config, library, **given)

    monkeypatch.setattr(library_changes, "read_changes", held)
    packs = [server.one.path / "Cat" / "one 0", server.two.path / "Cat" / "two 0"]
    # Both due at once: nothing starts while the lock of the start is held.
    with server.state.look_starts:
        for pack in packs:
            (pack / "tail.stl").write_bytes(b"tail")
        assert server.watcher.caught_up()
        time.sleep(0.5)
    assert reached.wait(10)
    server.state.look_jobs.cancel()
    go.set()

    for pack in packs:
        until(lambda pack=pack: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)


def test_a_library_found_not_there_is_looked_through_once_it_is(server, monkeypatch):
    """No notice said so: a share can be refused and its folder stay."""
    really = library_changes.read_changes
    refused = []

    def read(config, library, **given):  # noqa: F811
        if not refused:
            refused.append(library.label)
            raise library_folders.LibraryUnavailable("its share did not answer")
        return really(config, library, **given)

    monkeypatch.setattr(library_changes, "read_changes", read)
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")

    until(lambda: "what changed in “one” could not be read: its share did not answer" in "\n".join(server.said()))
    until(lambda: len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2)


def test_a_reading_that_fails_is_followed_by_a_look(server, monkeypatch):
    really = library_changes.read_changes
    monkeypatch.setattr(library_changes, "read_changes", lambda *a, **k: 1 / 0)
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")

    until(lambda: not server.watcher.is_whole(server.one.id))
    monkeypatch.setattr(library_changes, "read_changes", really)
    until(lambda: server.is_watched(server.one))

    assert len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2
    assert "looking through “one” for what changed while it was not monitored" in server.said()


# --- the switch ---


def test_switched_off_it_is_watched_no_more_and_switched_on_it_is_looked_through(server):
    for library in (server.one, server.two):
        page = server.client.get(f"/admin/libraries/{library.id}/settings").text
        assert page.count('name="watched" value="on" checked') == 1
    answer = server.switch(server.one, False)

    assert answer.text.count("<form") == 1 and 'value="on" checked' not in answer.text
    assert server.icon(server.one) == ("off", "Not monitored: switched off in Library settings.", True)
    assert not library_db.library_schedule(server.conn, server.one.id).watched
    assert server.watcher.folders(server.one.id) == 0 and server.watcher.is_whole(server.two.id)
    pack = server.one.path / "Cat" / "one 0"
    (pack / "tail.stl").write_bytes(b"tail")
    time.sleep(0.7)
    assert len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 1

    server.said()
    assert 'value="on" checked' in server.switch(server.one, True).text
    until(lambda: server.is_watched(server.one))
    assert len(library_db.list_models(server.conn, server.pack(pack)["id"])) == 2
    said = server.said()
    assert said[:2] == [
        "switched on for “one”",
        "looking through “one” for what changed while it was not monitored",
    ]


def test_switched_on_it_does_not_wait_for_the_minute(server):
    server.switch(server.one, False)
    server.watching._tries_every = 600.0
    server.watching._next_try = time.monotonic() + 600

    server.switch(server.one, True)

    until(lambda: server.is_watched(server.one))


def test_a_library_is_not_watched_since_the_first_of_its_faults(server, monkeypatch):
    moments = iter(f"2026-12-20T1{n}:00:00+00:00" for n in range(9))
    monkeypatch.setattr(library_watching, "_now_iso", lambda: next(moments))
    _begins_nothing(server, monkeypatch)

    server.watching.ended(server.one.id, "the first")
    server.watching.ended(server.one.id, "the second")

    assert server.icon(server.one)[1] == "Not monitored since 2026-12-20T10:00:00+00:00: the second."


def test_a_library_switched_off_is_still_looked_through_after_a_start(docker, libraries, config):  # noqa: F811
    conn = library_db.connect(config.database_path)
    library_db.choose_library_watched(conn, libraries[0].id, False)
    conn.close()
    server = docker()
    until(lambda: server.is_watched(server.two))

    assert not server.watcher.is_whole(server.one.id)
    assert any(line.startswith("“one”: 3 packs, nothing had changed.") for line in server.said())


def test_saved_without_script_the_line_comes_back_to_itself(server):
    answer = server.client.post(
        f"/admin/libraries/{server.one.id}/settings/watch", data={"csrf_token": server.token}, follow_redirects=False
    )
    assert answer.status_code == 303
    assert answer.headers["location"] == f"/admin/libraries/{server.one.id}/settings#library-{server.one.id}-watch"


# --- a library that is not watched ---


def test_a_library_on_another_computer_says_so_in_place_of_the_switch(docker, libraries, monkeypatch):  # noqa: F811
    away = libraries[0].path
    monkeypatch.setattr(share_address, "on_another_computer", lambda path, mountinfo=None: path == away)
    server = docker()
    until(lambda: server.is_watched(server.two))

    words = "Not monitored: this library is on another machine, which cannot report changes."
    assert server.icon(server.one) == ("off", words, True)
    line = re.search(
        rf'<form class="library-line library-hours" id="library-{server.one.id}-watch".*?</form>',
        server.client.get(f"/admin/libraries/{server.one.id}/settings").text, re.S,
    ).group(0)
    assert "checkbox" not in line and line.count(words) == 2
    assert not server.watcher.is_whole(server.one.id)


def test_too_few_watches_allowed(docker, monkeypatch, libraries):  # noqa: F811
    placed, allowed = [], [8]
    really = inotify.Inotify.add

    def add(self, folder, *, itself=False):
        if len(placed) >= allowed[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        placed.append(folder)
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    monkeypatch.setattr(inotify, "watches_allowed", lambda: allowed[0])
    server = docker()
    until(lambda: server.is_watched(server.one) and not server.busy() and server.watcher.too_few(server.two.id))

    colour, words, crossed_out = server.icon(server.two)
    assert (colour, crossed_out) == ("fault", True)
    assert re.fullmatch(
        r"Not monitored since \S+: this server allows 8 monitored folders, and this library needs 5\.", words
    )
    assert "“two” is not monitored: it has 5 folders, and this server allows 8 to be monitored" in server.said()
    # Not looked through again for nothing, and again once there are more.
    time.sleep(0.6)
    assert server.said() == []
    allowed[0] = 100
    until(lambda: server.is_watched(server.two))


def test_a_look_an_admin_stopped_is_not_begun_again_by_itself(docker, monkeypatch):
    held = Held(monkeypatch, "_discover")
    server = docker()
    assert held.reached.wait(10)
    server.state.look_jobs.cancel()
    held.go.set()
    until(lambda: not server.busy())

    for library in (server.one, server.two):
        colour, words, _ = server.icon(library)
        assert colour == "fault" and words.endswith(": the first look through the library was stopped.")
    time.sleep(0.5)
    assert not server.busy() and not server.watcher.whole()

    server.switch(server.one, False)
    server.switch(server.one, True)
    until(lambda: server.is_watched(server.one))
    assert not server.watcher.is_whole(server.two.id)


def test_a_library_taken_away_is_watched_again_once_it_is_back(server):
    path = server.one.path
    path.rename(path.parent / "away")
    path.mkdir()
    until(lambda: server.icon(server.one)[0] == "fault")
    assert re.fullmatch(r"Not monitored since \S+: the library is not there\.", server.icon(server.one)[1])
    assert all(pack["missing_since"] is None for pack in library_db.list_packs(server.conn))

    path.rmdir()
    (path.parent / "away").rename(path)
    until(lambda: server.is_watched(server.one))


def test_while_a_library_is_refreshed_it_is_not_begun(server):
    with server.conn:
        server.conn.execute(
            "UPDATE library_imports SET status = 'paused' WHERE id = (SELECT MAX(id) FROM library_imports "
            "WHERE folder_id = ?)", (server.one.id,),
        )
    server.watching.ended(server.one.id, "a test")
    time.sleep(0.5)

    assert server.icon(server.one) == (
        "off", "Not monitored yet: monitoring begins once the library is refreshed.", True
    )
    with server.conn:
        server.conn.execute("UPDATE library_imports SET status = 'finished' WHERE folder_id = ?", (server.one.id,))
    until(lambda: server.is_watched(server.one))


def test_a_library_whose_questions_wait_is_watched_once_they_are_answered(server):
    """Add a library asks about the names and the thumbnails after the first
    reading, and a look would take the names for settled."""
    with server.conn:
        server.conn.execute(
            "UPDATE library_imports SET review_wanted = 1, names_answered_at = NULL WHERE folder_id = ?",
            (server.one.id,),
        )
    server.watching.ended(server.one.id, "a test")
    time.sleep(0.5)

    assert server.icon(server.one) == ("off", "Not monitored yet: Add a library waits for an answer.", True)
    with server.conn:
        server.conn.execute("UPDATE library_imports SET review_wanted = 0 WHERE folder_id = ?", (server.one.id,))
    until(lambda: server.is_watched(server.one))


def test_a_library_set_aside_is_let_go(server):
    library_db.set_library_folders_aside(server.conn, [server.one.id])

    until(lambda: server.one.id not in server.watcher.known())
    assert library_watching.watched_of(
        server.state, server.conn, library_folders.folder(server.conn, server.one.id)
    ) is None


def test_no_more_instances_allowed(docker, monkeypatch):
    refused = [True]
    really = Watcher.start

    def start(self):
        if refused[0]:
            raise OSError(errno.EMFILE, "Too many open files")
        really(self)

    monkeypatch.setattr(Watcher, "start", start)
    server = docker()
    until(lambda: server.state.look_jobs.current is not None and not server.busy())
    colour, words, crossed_out = server.icon(server.one)
    assert (colour, crossed_out) == ("fault", True)
    assert re.fullmatch(
        r"Not monitored since \S+: the server allows no more programs to monitor folders "
        r"\(fs\.inotify\.max_user_instances\)\.",
        words,
    )

    time.sleep(0.5)  # tried again, more than once
    assert server.icon(server.one)[1] == words

    refused[0] = False
    until(lambda: server.is_watched(server.one) and server.is_watched(server.two))


def test_the_watching_ends_with_the_server(config, libraries, monkeypatch):  # noqa: F811
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    with TestClient(app_module.create_app(config)) as client:
        watcher = client.app.state.library_watching.watcher
        assert watcher.listening

    assert not watcher.listening and not any(thread.is_alive() for thread in watcher._threads)


# --- when the watching fails ---


def _warnings(server):
    server.watching.warn()
    return {warning.key: warning for warning in server.state.tool_warnings.listed()}


def test_a_library_not_watched_is_warned_of_after_the_minutes_set(server, monkeypatch):
    _begins_nothing(server, monkeypatch)
    server.watching.ended(server.one.id, "a test")
    assert _warnings(server) == {}
    answer = server.client.post(
        "/admin/settings/watch-warning", data={"csrf_token": server.token, "value": "2"},
        headers={"hx-request": "true"},
    )
    assert "not monitored, after (minutes):" in answer.text and 'value="2"' in answer.text
    then = (datetime.now(timezone.utc) - timedelta(minutes=1, seconds=50)).isoformat()
    server.watching._why[server.one.id] = ("a test", then)
    assert _warnings(server) == {}

    then = (datetime.now(timezone.utc) - timedelta(minutes=2, seconds=1)).isoformat()
    server.watching._why[server.one.id] = ("a test", then)

    warning = _warnings(server)[f"library_watch:{server.one.id}"]
    assert (warning.words, warning.since, warning.page) == (
        "“one” has not been monitored since", then, f"/admin/libraries?library={server.one.id}"
    )
    assert not warning.notify and len(_warnings(server)) == 1
    # Nor while a look through it begins the watching again.
    looking = "Looking for changes: 40%. Changes made now are read too."
    with monkeypatch.context() as during:
        during.setattr(server.watching, "_looking", lambda library_id: looking)
        assert _warnings(server) == {}
    server.switch(server.one, False)
    assert _warnings(server) == {}


def test_the_minutes_are_a_whole_number_from_one_to_a_day():
    assert settings.parse_minutes(" 10 ") == 10 and settings.parse_minutes("1440") == 1440
    for wrong in ("0", "1441", "ten", "1.5"):
        with pytest.raises(settings.SettingRefused):
            settings.parse_minutes(wrong)


def test_a_library_whose_changes_were_lost_is_looked_through_once_they_stop(server):
    server.watcher._handle(inotify.Notice(-1, inotify.OVERFLOW, 0, ""), server.watcher._clock())

    assert server.watcher.is_lost(server.one.id) and server.watcher.is_lost(server.two.id)
    until(lambda: server.icon(server.one)[0] == "fault")
    assert server.icon(server.one)[1].endswith(
        ": too many changes came at once. The tool looks through it once they stop."
    )
    until(lambda: server.is_watched(server.one) and server.is_watched(server.two))
    said = server.said()
    assert said[0].startswith("more changes came at once than the server keeps, and some were lost")
    assert "looking through “one” for what changed while it was not monitored" in said


def test_changes_lost_while_a_look_reads_are_said_and_looked_for_again(docker, monkeypatch):
    held = Held(monkeypatch, "_discover")
    server = docker()
    assert held.reached.wait(10)
    server.watcher._handle(inotify.Notice(-1, inotify.OVERFLOW, 0, ""), server.watcher._clock())
    held.go.set()

    until(lambda: server.icon(server.one)[0] == "fault")
    assert server.icon(server.one)[1].endswith("The tool looks through it once they stop.")
    until(lambda: server.is_watched(server.one) and server.is_watched(server.two))


def _looking_at(server) -> int | None:
    """The library a running look is going through now, read once. A look
    names its library only once its turn comes (library_looks._one): it is
    running with none at its start and after its last."""
    job = server.state.look_jobs.current
    if job is None or job.status != "running" or job.payload is None:
        return None
    return job.payload.folder_id


def test_a_library_still_changing_is_not_looked_through_yet(server):
    server.watcher._handle(inotify.Notice(-1, inotify.OVERFLOW, 0, ""), server.watcher._clock())
    pack = server.one.path / "Cat" / "one 0"
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        (pack / "busy.stl").write_bytes(b"busy")
        time.sleep(0.05)
        assert _looking_at(server) != server.one.id

    until(lambda: server.is_watched(server.one))


def test_too_few_watched_folders_is_said_on_settings_and_warned_of_at_once(docker, monkeypatch):
    allowed = [8]
    really = inotify.Inotify.add
    placed = []

    def add(self, folder, *, itself=False):
        if len(placed) >= allowed[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        placed.append(folder)
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    monkeypatch.setattr(inotify, "watches_allowed", lambda: allowed[0])
    server = docker()
    until(lambda: not server.busy() and server.watcher.too_few(server.two.id))
    # Put by the watching itself, within its minute.
    key = f"library_watch:{server.two.id}"
    until(lambda: key in {one.key for one in server.state.tool_warnings.listed()})

    warning = _warnings(server)[key]
    assert warning.words == "“two” is not monitored: this server allows 8 monitored folders, and it needs 5"
    assert warning.page == f"/admin/libraries/{server.two.id}/settings#library-{server.two.id}-watch"
    assert warning.since is None
    line = re.search(
        rf'<form class="library-line library-hours" id="library-{server.two.id}-watch".*?</form>',
        server.client.get(f"/admin/libraries/{server.two.id}/settings").text, re.S,
    ).group(0)
    assert "Raise fs.inotify.max_user_watches on the server. The tool then tries again within a minute." in line

    allowed[0] = 100
    until(lambda: server.is_watched(server.two))
    assert _warnings(server) == {}


def test_watched_without_a_break_since_a_look_that_finished(server):
    since = server.watcher.since(server.one.id)
    assert server.watching.continuous(server.conn, server.one) == since

    with server.conn:
        server.conn.execute(
            "DELETE FROM library_imports WHERE folder_id = ? AND started_at >= ?", (server.one.id, since)
        )
    assert server.watching.continuous(server.conn, server.two) is not None
    assert server.watching.continuous(server.conn, server.one) is None


def test_a_break_in_the_watching_ends_it(server, monkeypatch):
    _begins_nothing(server, monkeypatch)
    server.watching.ended(server.one.id, "a test")

    assert server.watching.continuous(server.conn, server.one) is None


def test_the_full_looks_help_says_when_it_is_skipped(server):
    line = re.search(
        rf'<form class="library-line library-hours" id="library-{server.one.id}-look".*?</form>',
        server.client.get(f"/admin/libraries/{server.one.id}/settings").text, re.S,
    ).group(0)
    assert "Skipped if the library has been monitored without a break since its last look" in line
    assert "instead of the share. Refresh library finds it." in line


# --- elsewhere, and on the pages ---


def test_an_install_that_is_no_container_shows_nothing_of_it(config, libraries):  # noqa: F811
    with TestClient(app_module.create_app(config)) as client:
        _login(client)
        assert client.app.state.library_watching is None
        own = f"/admin/libraries/{libraries[0].id}"
        for page in (f"{own}/settings", "/admin/libraries", f"{own}/watching"):
            assert "watch-mark" not in client.get(page).text
        assert "setting-watch-warning" not in client.get("/admin/settings").text
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin/settings").text).group(1)
        answer = client.post(f"/admin/libraries/{libraries[0].id}/settings/watch", data={"csrf_token": token})
        assert answer.status_code == 404


def test_the_icon_is_beside_the_open_librarys_path_and_in_its_settings(server):
    page = server.client.get(f"/admin/libraries?library={server.two.id}").text
    assert re.search(
        rf'id="library-{server.two.id}-watching".*?</span>\s*</span>\s*<code class="import-library-path">', page, re.S
    )
    assert page.count("watch-mark") == 1
    # The pop-up opens over the tab: its icon has ids of its own, and asks for them.
    page = server.client.get(f"/admin/libraries/{server.two.id}/settings").text
    assert page.count("watch-mark") == 1 and f'id="library-{server.two.id}-settings-watching"' in page
    again = server.client.get(f"/admin/libraries/{server.two.id}/watching?at=settings").text
    assert f'id="library-{server.two.id}-settings-watching"' in again


def test_the_top_bar_says_what_is_read(server, monkeypatch):
    reached, go = threading.Event(), threading.Event()
    really = library_changes.read_changes

    def held(config, library, **given):  # noqa: F811
        tracker = given["tracker"]
        tracker.begin(None, [import_mod.StageState("discover")], library.id)
        tracker.start_stage("discover")
        tracker.count("discover", 3, 12)
        reached.set()
        assert go.wait(10)
        return really(config, library, **given)

    monkeypatch.setattr(library_changes, "read_changes", held)
    (server.one.path / "Cat" / "one 0" / "tail.stl").write_bytes(b"tail")
    assert reached.wait(10)
    from omnichest3d.webui import activity

    task = activity.snapshot(server.state).tasks[0]
    assert (task.words, task.numbers) == ("Reading changes in “one”", "3 of 12 packs")
    go.set()
    until(lambda: not server.busy())


def test_a_viewer_gets_no_icon(server):
    with TestClient(server.client.app, follow_redirects=False) as stranger:
        assert stranger.get(f"/admin/libraries/{server.one.id}/watching").status_code == 303


def test_why_each_look_is_made_is_in_the_log():
    assert library_look.AFTER_A_START != library_look.TO_WATCH_IT != library_look.AT_ITS_HOUR
    assert isinstance(partial(LibraryWatching), partial)


@pytest.mark.parametrize(
    ("fstype", "source", "away"),
    [
        ("fuse.shfs", "shfs", False), ("xfs", "/dev/md1p1", False), ("btrfs", "/dev/sdb1", False),
        ("nfs4", "tower:/mnt/user/stl", True), ("cifs", "//tower/stl", True), ("fuse.sshfs", "me@there:/", True),
        ("virtiofs", "stl", True), ("9p", "stl", True),
    ],
)
def test_which_libraries_are_on_another_computer(fstype, source, away):
    mounts = (
        "1 0 0:1 / / rw - overlay overlay rw\n"
        f"2 1 0:2 /stl /libraries/stl rw - {fstype} {source} rw\n"
    )
    assert share_address.on_another_computer("/libraries/stl", mounts) is away
    assert share_address.on_another_computer("/libraries/other", mounts) is False


# --- a dismissed warning ---


def test_a_dismissed_library_comes_back_when_a_change_was_missed(server, monkeypatch):
    _begins_nothing(server, monkeypatch)
    key = f"library_watch:{server.one.id}"
    then = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

    def ended():
        server.watching.ended(server.one.id, "a test")
        server.watching._why[server.one.id] = ("a test", then)

    ended()
    assert key in _warnings(server)
    assert server.state.tool_warnings.dismiss(key, "")
    # Not while a look goes through it, nor for trying again.
    with monkeypatch.context() as during:
        during.setattr(server.watching, "_looking", lambda library_id: "Looking for changes.")
        assert _warnings(server) == {}
    assert _warnings(server) == {}

    tracker = import_mod.ImportTracker()
    conn = library_db.connect(server.config.database_path)
    try:
        def discover():
            tracker.begin(None, [import_mod.StageState("discover")], server.one.id)
            import_mod._discover(server.config, tracker, threading.Event(), conn)

        discover()
        assert _warnings(server) == {}  # nothing had changed
        pack = server.one.path / "Cat" / "missed"
        pack.mkdir()
        (pack / "missed.stl").write_bytes(b"solid missed\nendsolid missed\n")
        discover()
    finally:
        conn.close()
    assert key in _warnings(server)

    # Watched no more by choice, it is over, and its dismissal with it.
    server.state.tool_warnings.dismiss(key, "")
    server.switch(server.one, False)
    assert _warnings(server) == {} and key not in server.state.tool_warnings._dismissed
