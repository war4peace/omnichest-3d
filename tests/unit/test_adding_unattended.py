# ruff: noqa: F811 - the fixtures of test_import_wizard.py are named again as arguments
"""Adding a library with nobody at the screen: a share that goes away is
waited for and nothing in it is taken for deleted
(execution/share_watch.py), a second library waits in line
(webui/library_line.py), an adding that stops is a warning with *Resume*,
and a library that is ready is told by the helpers."""

from __future__ import annotations

import errno
import html
import re
import threading
import time

import pytest

from tests.unit.test_add_library import _add_all, _one_press, _text
from tests.unit.test_cleaning import ALL, _add, _changes, _files, _played, _write, untidy  # noqa: F401 - a fixture
from tests.unit.test_import_review import _import, _latest, _packs
from tests.unit.test_import_wizard import MODELS, OTHER, STL_LIB, _client, client, config  # noqa: F401 - fixtures
from tests.unit.test_library_writers import _conn
from tests.unit.test_webui_import import _wait
from omnichest3d import access_problems, change_list, library_db, library_folders
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution import share_watch
from omnichest3d.webui.job_payloads import ForLibrary


@pytest.fixture(autouse=True)
def _soon(monkeypatch):
    monkeypatch.setattr(share_watch, "LOOK_EVERY", 0.0)
    monkeypatch.setattr(share_watch, "ASK_AGAIN_EVERY", 0.02)


def _until(what, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while not what():
        assert time.time() < deadline, "it did not happen in time"
        time.sleep(0.01)


def _ready(config, folder_id: int) -> None:
    _until(lambda: (_latest(config, folder_id) or {"ready_at": None})["ready_at"])


def _post(client, url: str, **data):
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin/libraries/add").text)[1]
    return client.post(url, data={"csrf_token": token, **data}, follow_redirects=False)


class _Share:
    """A library's folder, unmounted and mounted again: the mount point
    stays, empty, as a share's does."""

    def __init__(self, root) -> None:
        self.root, self.kept = root, root.with_name(root.name + " (kept)")

    def go(self, leave_mount_point: bool = True) -> None:
        self.root.rename(self.kept)
        if leave_mount_point:
            self.root.mkdir()

    def come_back(self) -> None:
        if self.root.exists():
            self.root.rmdir()
        self.kept.rename(self.root)


def _index(config, folder_id: int) -> dict:
    """What the database says of a library, without its row ids."""
    conn = _conn(config)
    try:
        return {
            (row["path"], row["file"]): row["sha256"]
            for row in conn.execute(
                "SELECT p.stl_out_path AS path, pf.relative_path AS file, pf.sha256 AS sha256 FROM packs p "
                "LEFT JOIN pack_files pf ON pf.pack_id = p.id WHERE p.folder_id = ?", (folder_id,)
            )
        }
    finally:
        conn.close()


def _add_with(config, tracker) -> None:
    import_mod.run_library_import(
        config, tracker, start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED,
        folder_id=MODELS, unattended=True, packs_checked=3,
    )


# --- the share that goes away ---


@pytest.mark.parametrize("leave_mount_point", [True, False])
@pytest.mark.parametrize("stage", ["discover", "index", "covers"])
def test_a_share_gone_during_a_stage_is_waited_for(config, tmp_path, monkeypatch, stage, leave_mount_point):
    """The library reads as one whose share never went."""
    share = _Share(tmp_path / "Models")
    real = getattr(import_mod, f"_{stage}")
    runs: list[str] = []
    tracker = import_mod.ImportTracker()
    away: list[str] = []

    def drops(config, tracker, cancel, conn):
        runs.append(stage)
        if len(runs) == 1:
            share.go(leave_mount_point)
        return real(config, tracker, cancel, conn)

    def told():
        if tracker.share_away and not away:
            away.append(tracker.share_away)
            share.come_back()

    monkeypatch.setattr(import_mod, f"_{stage}", drops)
    tracker.told = told
    _add_with(config, tracker)

    latest = _latest(config, MODELS)
    assert (latest["status"], bool(latest["ready_at"]), len(runs), len(away)) == ("finished", True, 2, 1)
    files = _index(config, MODELS)
    assert len({pack for pack, _ in files}) == 3 and all(files.values())
    conn = _conn(config)
    try:
        assert library_folders.folder(conn, MODELS).unavailable_since is None
    finally:
        conn.close()


def test_a_share_gone_before_the_first_look_is_no_empty_library(config, tmp_path):
    """The check found three packs, and the mount point is empty since."""
    share = _Share(tmp_path / "Models")
    share.go()
    tracker = import_mod.ImportTracker()
    said: list[str] = []

    def told():
        if tracker.share_away:
            said.append(tracker.share_away)
            share.come_back()

    tracker.told = told
    _add_with(config, tracker)

    assert said == [f"{share.root} is empty, but the library holds 3 packs. Is the share mounted?"]
    assert len({pack for pack, _ in _index(config, MODELS)}) == 3


def test_a_share_that_drops_in_the_middle_of_a_pack_leaves_no_pack_half_read(config, tmp_path, monkeypatch):
    from omnichest3d.execution import content_index

    share = _Share(tmp_path / "Models")
    real, left = content_index.index_pack, [True]

    def drops(*args, **kwargs):
        if left:
            left.clear()
            share.go()
        return real(*args, **kwargs)

    tracker = import_mod.ImportTracker()
    tracker.told = lambda: share.come_back() if tracker.share_away else None
    monkeypatch.setattr(content_index, "index_pack", drops)
    _add_with(config, tracker)

    files = _index(config, MODELS)
    assert len(files) == 6 and all(files.values())


@pytest.mark.parametrize("at", [1, 2, 4, 7, 10, 13])
def test_a_share_gone_during_the_clean_up_loses_nothing(config, untidy, monkeypatch, at):
    """As its `at`th change is about to be made: the library ends as it
    does when the share stays, and the list says all of it."""
    share, before = _Share(untidy), _files(untidy)
    real, asked = change_list.Recorder.begin, []

    def begin(self, *args):
        change = real(self, *args)
        asked.append(args)
        if len(asked) == at:
            share.go()
        return change

    monkeypatch.setattr(change_list.Recorder, "begin", begin)
    monkeypatch.setattr(import_mod.ImportTracker, "__init__", _coming_back(share, import_mod.ImportTracker.__init__))
    library = _add(config, untidy, ALL)
    after = _files(untidy)

    assert len(asked) >= at and not share.kept.exists()
    assert _latest(config, library)["status"] == "finished"
    played = _played(before, _changes(config, library), after)
    # An archive unpacked and not yet deleted is found, once the share is
    # back, to hold nothing the pack does not: listed as deleted.
    unpacked = {name for name in after if name.startswith("Toys/Zipped/new/")} if at == 1 else set()
    assert played == {name: data for name, data in after.items() if name not in unpacked}
    # What a library cleaned without a drop holds, though a folder may lie
    # one deeper there: the steps ran twice here.
    monkeypatch.undo()
    whole = _write(untidy.with_name("Whole"), before)
    _add(config, whole, ALL)
    assert _held(after) == _held(_files(whole))


def _held(files: dict[str, bytes]) -> list[tuple[str, bytes]]:
    return sorted((name.rsplit("/", 1)[-1], data) for name, data in files.items())


def _coming_back(share: _Share, init):
    """An ImportTracker whose share comes back once it is waited for."""

    def made(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.told = lambda: share.come_back() if self.share_away else None

    return made


def test_nothing_under_a_watched_library_is_gone_while_it_is_away(tmp_path):
    inside = FileNotFoundError(errno.ENOENT, "gone", str(tmp_path / "Lib/a.stl"))
    outside = FileNotFoundError(errno.ENOENT, "gone", str(tmp_path / "Other/a.stl"))
    unnamed = FileNotFoundError(errno.ENOENT, "gone")
    there = [False]

    with access_problems.watching(tmp_path / "Lib", lambda: there[0]):
        assert [access_problems.is_absent(e) for e in (inside, outside, unnamed)] == [False, True, False]
        there[0] = True
        assert access_problems.is_absent(inside)
    there[0] = False
    assert access_problems.is_absent(inside)


def test_a_failure_with_the_share_there_still_stops_the_adding(config, monkeypatch):
    def fails(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(import_mod, "_covers", fails)
    with pytest.raises(OSError):
        _one_press(config, MODELS)

    latest = _latest(config, MODELS)
    assert latest["status"] == "failed" and latest["stopped_at"]


def test_an_import_an_admin_watches_does_not_wait(config, tmp_path):
    _Share(tmp_path / "Models").go(leave_mount_point=False)

    with pytest.raises(library_folders.LibraryUnavailable):
        _import(config, MODELS)


def test_the_page_says_it_waits_and_pause_and_restart_answer(client, tmp_path):
    share = _Share(tmp_path / "Other")
    _packs(tmp_path / "Other", {"Bird": ["Heron"]})
    state = client.app.state
    real = import_mod._index
    began, go_on = threading.Event(), threading.Event()

    def held(*args):
        began.set()
        go_on.wait(10)
        return real(*args)

    import_mod._index = held
    try:
        _post(client, "/admin/libraries/add/all", path=str(share.root))
        assert began.wait(10)
        share.go()
        go_on.set()
        _until(lambda: state.import_tracker.share_away)
    finally:
        import_mod._index = real
    tab = _text(client.get(f"/admin/libraries?library={OTHER}").text)
    panel = _text(client.get("/activity/panel").text)
    _post(client, "/admin/jobs/import/cancel")
    _wait(state.import_jobs)
    paused = _latest(client.config, OTHER)["status"]
    share.come_back()
    _post(client, "/admin/libraries", folder_id=str(OTHER))
    _wait(state.import_jobs)

    assert "The folder of “Other” is not there." in tab and "Waiting for the folder" in tab
    assert "While the tool waits, nothing in the library is counted as deleted." in tab
    assert "waits: the folder of the library is not there" in panel
    assert paused == "paused"
    assert _latest(client.config, OTHER)["status"] == "finished" and len(_index(client.config, OTHER)) == 3


def test_a_server_stopped_while_it_waits_goes_on_waiting_after_the_start(client, tmp_path):
    share = _Share(tmp_path / "Other")
    share.go()
    conn = _conn(client.config)
    try:
        folder = library_folders.add(conn, client.config, str(share.root), user_id=None)
        library_db.join_line(conn, folder.id, None, packs_checked=2)
    finally:
        conn.close()
    assert client.app.state.library_line.look()
    _until(lambda: client.app.state.import_tracker.share_away)
    client.__exit__(None, None, None)
    again = _client(client.config)
    try:
        _until(lambda: again.app.state.import_tracker.share_away)
        share.come_back()
        _wait(again.app.state.import_jobs)
    finally:
        again.__exit__(None, None, None)
        client.__enter__()

    assert _latest(client.config, OTHER)["ready_at"] and len(_index(client.config, OTHER)) == 2


# --- the line ---


@pytest.fixture
def busy(client):
    """A job in the import's slot, until the test lets it end."""
    release = threading.Event()
    client.app.state.import_jobs.start(
        import_mod.IMPORT_ACTION, lambda cancel: release.wait(20) and "", payload=ForLibrary(STL_LIB, "stl_lib")
    )
    yield release
    release.set()
    _wait(client.app.state.import_jobs)


def test_a_second_library_waits_in_line_and_starts_by_itself(client, tmp_path, busy):
    r = _post(client, "/admin/libraries/add/all", path=str(tmp_path / "Other"))
    _post(client, "/admin/libraries/add/all", path=str(tmp_path / "Models"))
    tab = _text(client.get(r.headers["location"]).text)
    second = _text(client.get(f"/admin/libraries?library={MODELS}").text)
    panel = _text(client.get("/activity/panel").text)
    busy.set()
    for folder_id in (OTHER, MODELS):
        _ready(client.config, folder_id)

    assert r.headers["location"] == f"/admin/libraries?library={OTHER}"
    assert "“Other” waits in line. The tool is adding “stl_lib” first." in tab
    assert "The tool then starts adding “Other” by itself." in tab
    assert "Waiting in line" in tab and "Remove from the line" in tab and "has not been imported" not in tab
    assert "“Models” waits in line." in second
    assert "Waiting in line “Other” waits to be added" in panel
    assert _latest(client.config, OTHER)["id"] < _latest(client.config, MODELS)["id"]


def test_the_line_keeps_the_choices_of_the_press_through_a_restart(client, tmp_path, busy):
    from tests.unit.test_new_libraries import _choose

    _choose(client, "new-library-thumbnails", "off")
    _post(client, "/admin/libraries/add/all", path=str(tmp_path / "Other"))
    _choose(client, "new-library-thumbnails", "off", "on")
    busy.set()
    _wait(client.app.state.import_jobs)
    client.__exit__(None, None, None)
    again = _client(client.config)
    try:
        _ready(client.config, OTHER)
    finally:
        again.__exit__(None, None, None)
        client.__enter__()

    conn = _conn(client.config)
    try:
        assert library_folders.folder(conn, OTHER).thumbnails_held_at
    finally:
        conn.close()


def test_a_library_is_taken_out_of_the_line(client, tmp_path, busy):
    _post(client, "/admin/libraries/add/all", path=str(tmp_path / "Other"))
    r = _post(client, f"/admin/libraries/{OTHER}/line/leave")
    tab = _text(client.get(f"/admin/libraries?library={OTHER}").text)
    busy.set()
    _wait(client.app.state.import_jobs)

    assert r.status_code == 303 and "waits in line" not in tab
    assert not client.app.state.library_line.look() and _latest(client.config, OTHER) is None


def test_a_library_set_aside_or_forgotten_leaves_the_line(config):
    conn = _conn(config)
    try:
        for leaves in (
            lambda: library_db.set_library_folders_aside(conn, iter([MODELS])),
            lambda: library_db.mark_library_folder_forgotten(conn, MODELS, None),
        ):
            library_db.join_line(conn, MODELS, None)
            leaves()
            assert conn.execute("SELECT COUNT(*) FROM library_line").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_paused_adding_holds_the_line_and_a_failed_one_does_not(client, tmp_path):
    conn = _conn(client.config)
    try:
        first = library_db.start_import(conn, "[]", None, MODELS, unattended=True)
        library_db.save_import(conn, first, stages_json="[]", status="paused")
        library_folders.add(conn, client.config, str(tmp_path / "Other"), user_id=None)
        library_db.join_line(conn, OTHER, None)
        held = client.app.state.library_line.look()
        tab = _text(client.get(f"/admin/libraries?library={OTHER}").text)
        library_db.save_import(conn, first, stages_json="[]", status="failed", stopped_reason="Covers failed: x")
    finally:
        conn.close()

    assert not held and "Adding “Models” is paused. Resume “Models”:" in tab
    client.app.state.library_line.look()
    _ready(client.config, OTHER)


# --- the warning ---


def test_an_adding_that_stops_is_a_warning_with_resume(client, tmp_path, monkeypatch):
    real = import_mod._covers

    def fails(*args):
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(import_mod, "_covers", fails)
    _add_all(client, tmp_path / "Other")
    monkeypatch.setattr(import_mod, "_covers", real)
    bar = client.get("/activity").text
    warned = html.unescape(re.sub(r"<[^>]+>", "", bar))
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin/libraries/add").text)[1]
    r = client.post(f"/admin/libraries/{OTHER}/resume", data={"csrf_token": token}, headers={"HX-Request": "true"})
    _wait(client.app.state.import_jobs)

    assert "Adding “Other” has stopped: Covers failed: the disk is full" in warned
    assert f"/admin/libraries/{OTHER}/resume" in bar and ">Resume</button>" in bar
    assert r.status_code == 200 and "has stopped" not in html.unescape(r.text)
    assert _latest(client.config, OTHER)["ready_at"]
    # Pressed on a page drawn before: nothing begins again.
    _post(client, f"/admin/libraries/{OTHER}/resume")
    assert not client.app.state.library_line.look()


def test_a_resumed_adding_is_running_before_it_leaves_the_line(client, tmp_path, monkeypatch):
    """The other way round, a page drawn between the two showed the warning
    that Resume had just answered."""
    monkeypatch.setattr(import_mod, "_covers", lambda *args: 1 / 0)
    _add_all(client, tmp_path / "Other")
    monkeypatch.undo()
    stopped = []
    real = library_db.leave_line

    def leaves(conn, folder_id):
        left = real(conn, folder_id)
        stopped.append([row["folder_id"] for row in library_db.addings_left_at(conn, "failed")])
        return left

    monkeypatch.setattr(library_db, "leave_line", leaves)
    _post(client, f"/admin/libraries/{OTHER}/resume")
    _wait(client.app.state.import_jobs)

    assert stopped == [[]]
    assert _latest(client.config, OTHER)["ready_at"]


def test_the_warning_is_there_after_a_restart(client, tmp_path):
    conn = _conn(client.config)
    try:
        failed = library_db.start_import(conn, "[]", None, MODELS, unattended=True)
        library_db.save_import(conn, failed, stages_json="[]", status="failed", stopped_reason="Covers failed: x")
    finally:
        conn.close()
    client.app.state.warning_watch.look_at_the_addings()

    [warning] = [w for w in client.app.state.tool_warnings.listed() if w.key == f"adding:{MODELS}"]
    assert not warning.notify and warning.episode and warning.retry_word == "Resume"


# --- the helpers ---


def test_ready_is_a_notice_for_the_helpers_until_dismissed(client, tmp_path):
    from omnichest3d.webui import activity

    _add_all(client, tmp_path / "Other")
    now = activity.snapshot(client.app.state)
    admin, viewer = activity.as_json(now, admin=True), activity.as_json(now, admin=False)
    _post(client, f"/admin/libraries/{OTHER}/ready/dismiss")
    after = activity.as_json(activity.snapshot(client.app.state), admin=True)

    [notice] = admin["notices"]
    assert notice["line"] == "“Other” is ready: 2 packs, 2 models."
    assert notice["page"] == f"/admin/libraries?library={OTHER}" and notice["key"].startswith(f"ready:{OTHER}:")
    assert viewer["notices"] == [] and after["notices"] == []
