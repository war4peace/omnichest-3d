# ruff: noqa: F811 - the fixtures of test_import_wizard.py are named again as arguments
"""Adding a library with one press.

A library is added in a single step, and works by itself until it is
ready. The folder is checked from its names before the press
(execution/folder_check.py), so the reading stops for no review; viewers
see the library once its covers are chosen; and *ready* stays in the task
list until an admin dismisses it. Step by step stays as it was
(test_import_wizard.py)."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from dataclasses import replace
from urllib.parse import quote

import pytest

from tests.unit.test_import_review import _import, _latest, _login, _packs
from tests.unit.test_import_wizard import MODELS, OTHER, STL_LIB, _client, _post
from tests.unit.test_import_wizard import client, config  # noqa: F401 - fixtures
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_webui_import import _wait
from omnichest3d import library_db, library_folders
from omnichest3d.execution import folder_check, reconcile
from omnichest3d.execution import library_import as import_mod
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.auth import hash_password


def _text(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>", " ", html, flags=re.S)).split())


def _page(client, path) -> str:
    return client.get(f"/admin/libraries/add?path={quote(str(path))}").text


def _files(root, *paths: str):
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(b"x")
    return root


def _add_all(client, path):
    r = _post(client, "/admin/libraries/add/all", path=str(path))
    if r.status_code == 303:
        _wait(client.app.state.import_jobs, timeout=30)
    return r


def _one_press(config, folder_id: int, **kwargs) -> str:
    return import_mod.run_library_import(
        config,
        import_mod.ImportTracker(),
        start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED,
        folder_id=folder_id,
        unattended=True,
        **kwargs,
    )


def _seen_by_viewers(config) -> set[str]:
    conn = _conn(config)
    try:
        return {
            row[0]
            for row in conn.execute(f"SELECT display_name FROM packs p WHERE {library_db.visible_to_viewers_sql('p')}")
        }
    finally:
        conn.close()


# --- the folder, from its names ---


def test_a_library_is_told_by_its_categories_and_packs(tmp_path):
    root = _files(tmp_path / "L", "Vases/Dragon Vase/vase.stl", "Vases/Tall/a.stl", "Toys/Boat/b.stl", "Toys/list.txt")
    _files(root, "notes.txt", ".Trash-1000/x.stl", "Vases/.DS_Store")

    found = folder_check.check(root)

    assert found.categories == (("Toys", 1), ("Vases", 2)) and found.packs == 3
    assert (found.outside, sorted(found.outside_shown)) == (2, ["Toys/list.txt", "notes.txt"])
    assert found.can_add and not (found.unsorted or found.too_deep or found.empty or found.partial)


@pytest.mark.parametrize(
    ("paths", "unsorted"),
    [
        (["Dragon Vase/vase.stl", "Gears/gear.stl", "Gears/files/x.stl"], True),
        (["Dragon Vase/vase.zip"], True),  # archives would be left out just the same
        (["vase.stl", "gear.3mf"], True),
        (["Vases/Tall/a.stl", "Vases/stray.stl", "Toys/Boat/b.stl", "Lamps/Moon/m.stl"], False),
        (["Vases/Tall/a.stl", "Vases/readme.txt"], False),
        (["readme.txt"], False),
    ],
)
def test_a_folder_not_sorted_is_told_from_a_stray_file(tmp_path, paths, unsorted):
    assert folder_check.check(_files(tmp_path / "L", *paths)).unsorted is unsorted


def test_a_path_one_level_too_deep_is_told_and_may_still_be_added(tmp_path):
    root = tmp_path / "L"
    for n in range(12):
        _files(root, f"Pack {n}/files/model.stl")

    found = folder_check.check(root)

    assert found.too_deep and found.can_add and found.small_categories == 12


def test_an_empty_folder_and_one_a_mac_opened_are_empty(tmp_path):
    (tmp_path / "L").mkdir()
    assert folder_check.check(tmp_path / "L").empty
    assert folder_check.check(_files(tmp_path / "L", ".DS_Store")).empty


def test_names_that_are_no_text_are_said_and_break_nothing(tmp_path):
    root = _files(tmp_path / "L", "Vases/Tall/a.stl", "Vases/with\rreturn/a.stl")
    os.mkdir(os.fsencode(root) + b"/Caf\xe9")

    found = folder_check.check(root)

    assert found.categories == (("Vases", 2),) and found.unreadable == ("Caf\\xe9",)


def test_a_check_that_takes_too_long_stops_and_says_so(tmp_path):
    root = _files(tmp_path / "L", *(f"Cat {n}/Pack/a.stl" for n in range(9)))
    ticks = iter(range(0, 1000, 3))

    found = folder_check.check(root, clock=lambda: float(next(ticks)))

    assert found.partial and 0 < found.packs < 9


def test_the_check_finds_the_packs_the_reading_does(tmp_path):
    root = _files(tmp_path / "L", "A/P1/a.stl", "A/P2/a.stl", "A/_img_/a.png", "B/_orphaned_2026/a.stl", "B/P3/a.stl")
    packs, _notes = reconcile.walk_pack_dirs(root)

    assert folder_check.check(root).packs == len(packs)


# --- the page ---


def test_the_page_says_what_the_folder_holds_and_changes_nothing(client, tmp_path):
    _files(tmp_path / "Other", "Bird/list.txt")
    page = _page(client, tmp_path / "Other")
    text = _text(page)

    assert "1 category, 2 packs. This looks like a library." in text
    assert "1 file is outside any pack and will not be part of the library" in text and "Bird/list.txt" in text
    assert "Clean-up: off, nothing is changed." in text and "Naming rules: no pack is renamed." in text
    assert ">Add library</button>" in page and ">Step by step…</button>" in page
    conn = _conn(client.config)
    try:
        assert len(library_folders.folders(conn)) == 2
    finally:
        conn.close()


def test_a_folder_not_sorted_cannot_be_added_with_one_press(client, tmp_path):
    root = _files(tmp_path / "3D stuff", "Dragon Vase/vase.stl", "Desk Gears/gear1.stl")
    page = _page(client, root)

    text = _text(page)
    assert "This folder is not sorted into categories and packs. 2 of the 2 folders in this folder hold models" in text
    assert f"If this folder is a category of a larger library, choose the folder above: {tmp_path} ." in text
    assert "3D stuff\n  Desk Gears\n    gear1.stl" in page
    assert 'disabled>Add library</button>' in page and "<h3>What will happen</h3>" not in page
    # Nor by a post that skips the page.
    assert _add_all(client, root).status_code == 200 and _latest(client.config, OTHER) is None


def test_a_folder_with_stray_files_and_no_packs_reads_as_one(client, tmp_path):
    """A folder of downloads: nine pictures, no folder."""
    text = _text(_page(client, _files(tmp_path / "Out", "a.png", "notes.txt")))

    assert "There are no packs in this folder." in text
    assert "2 files are outside any pack" in text and "0 categories" not in text
    assert "What will happen Clean" not in text


def test_a_refused_folder_keeps_what_was_typed(client, tmp_path):
    page = _page(client, tmp_path / "nowhere")

    assert f"There is no folder at {tmp_path / 'nowhere'}" in page and 'aria-invalid="true"' in page
    assert "Add library</button>" not in page
    assert "is already the library “stl_lib”" in _page(client, tmp_path / "stl_lib")


def test_browse_leads_to_the_check(client, tmp_path):
    r = _post(client, "/admin/libraries/add/check", path=str(tmp_path / "a b&c"))

    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/libraries/add?path={quote(str(tmp_path), safe='')}%2Fa+b%26c"


def test_a_read_only_share_says_so(client, tmp_path, monkeypatch):
    monkeypatch.setattr(library_folders, "is_read_only", lambda path: True)

    text = _text(_page(client, tmp_path / "Other"))
    assert "This share is read-only. The library can be browsed and searched." in text


# --- one press, to ready ---


def test_one_press_adds_the_library_and_stops_for_nothing(client, tmp_path):
    r = _add_all(client, tmp_path / "Other")

    assert r.headers["location"] == f"/admin/libraries?library={OTHER}"
    latest = _latest(client.config, OTHER)
    assert (latest["status"], latest["unattended"], latest["review_wanted"]) == ("finished", 1, 0)
    assert latest["ready_at"] and latest["index_finished_at"] and latest["ready_at"] <= latest["finished_at"]
    tab = _text(client.get(f"/admin/libraries?library={OTHER}").text)
    assert "✓ “Other” is ready 2 packs with 2 models." in tab and "Being added step by step" not in tab
    assert "Thumbnails are paused" not in tab
    assert {"Owl", "Crow"} <= _seen_by_viewers(client.config)


def test_its_tab_never_shows_a_count_from_before_the_reading(client, tmp_path):
    """The page polls while the thumbnails go on, and keeps its counts
    for a while then: *0 packs* stood under *is ready*."""
    release, started = threading.Event(), threading.Event()
    jobs = client.app.state.thumbnail_backfill_jobs
    jobs.start("thumbnail_backfill", lambda cancel: (started.set(), release.wait(20)) and "")
    started.wait(5)
    try:
        client.get(f"/admin/libraries?library={MODELS}")
        _add_all(client, tmp_path / "Models")
        tab = _text(client.get(f"/admin/libraries?library={MODELS}").text)
    finally:
        release.set()
        _wait(jobs)

    assert "Today: 3 packs , all indexed" in tab


def test_a_library_listed_and_never_read_is_added_the_same_way(client, tmp_path):
    assert ">Add library</button>" in _page(client, tmp_path / "Models")

    r = _add_all(client, tmp_path / "Models")

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    assert _latest(client.config, MODELS)["ready_at"]


def test_the_library_that_downloads_go_to_says_so(client, tmp_path):
    """The default one, or the first one of an empty list. A second library
    said it too, while its downloads went to the default one."""
    root = tmp_path / "New"
    root.mkdir()
    _add_all(client, root)
    conn = _conn(client.config)
    try:
        library_folders.choose_default(conn, client.config, OTHER, user_id=None)
        assert library_folders.takes_downloads(conn, client.config, library_folders.folder(conn, OTHER))
        assert not library_folders.takes_downloads(conn, client.config, None)
    finally:
        conn.close()
    tab = _text(client.get(f"/admin/libraries?library={OTHER}").text)
    assert "The library is empty. Packs you download will be filed here." in tab


def test_the_first_library_takes_the_downloads(tmp_path):
    config = replace(_config(tmp_path), stl_out_path=None, other_library_paths=())
    conn = _conn(config)
    try:
        assert library_folders.takes_downloads(conn, config, None)
    finally:
        conn.close()


def test_an_empty_folder_is_added_and_its_first_packs_need_no_review(client, tmp_path):
    root = tmp_path / "New"
    root.mkdir()
    # Downloads go on to the default library.
    said = _text(_page(client, root))
    assert "This folder is empty." in said and "will be filed here" not in said

    _add_all(client, root)
    tab = _text(client.get(f"/admin/libraries?library={OTHER}").text)
    _packs(root, {"Cat": ["Later"]})
    _import(client.config, OTHER)

    assert "“New” is ready The library is empty." in tab and "will be filed here" not in tab
    assert _latest(client.config, OTHER)["status"] == "finished" and "Later" in _seen_by_viewers(client.config)


def test_ready_stays_in_the_task_list_until_dismissed_and_through_a_restart(client, tmp_path):
    _add_all(client, tmp_path / "Other")
    panel = _text(client.get("/activity/panel").text)
    again = _client(client.config)
    try:
        after = _text(again.get("/activity/panel").text)
        r = _post(again, f"/admin/libraries/{OTHER}/ready/dismiss", back="/activity/panel")
        dismissed = _text(again.get("/activity/panel").text)
        tab = _text(again.get(f"/admin/libraries?library={OTHER}").text)
    finally:
        again.__exit__(None, None, None)

    assert "“Other” is ready" in panel and "2 packs, 2 models" in panel
    # Said once: not as the adding's finished line too.
    assert "Adding a library" not in panel and "Finished" not in panel
    assert "“Other” is ready" in after
    assert r.headers["location"] == "/activity/panel"
    assert "is ready" not in dismissed and "is ready" not in tab


def test_nothing_is_added_while_a_run_holds_every_library(client, tmp_path):
    """Anything else is waited for in the line
    (test_adding_unattended.py)."""
    release, jobs, lock = threading.Event(), client.app.state.pipeline_jobs, client.app.state.library_lock
    assert lock.take(lib_lock.RUN) is None
    jobs.start("run", lambda cancel: release.wait(10) and "")
    try:
        r = _post(client, "/admin/libraries/add/all", path=str(tmp_path / "Other"))
    finally:
        release.set()
        _wait(jobs)
        lock.release(lib_lock.RUN)

    assert r.status_code == 200 and 'class="job-busy"' in r.text
    conn = _conn(client.config)
    try:
        assert len(library_folders.folders(conn)) == 2 and not library_db.adding_line(conn)
    finally:
        conn.close()


# --- before it is ready ---


@pytest.fixture
def stopped_in_covers(config, monkeypatch):
    """Models, added with one press, whose adding failed at its covers."""
    real = import_mod._covers

    def fails(*args, **kwargs):
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(import_mod, "_covers", fails)
    with pytest.raises(RuntimeError):
        _one_press(config, MODELS)
    monkeypatch.setattr(import_mod, "_covers", real)
    return config


def test_viewers_see_none_of_it_until_it_is_ready(stopped_in_covers):
    config = stopped_in_covers
    assert _latest(config, MODELS)["status"] == "failed" and _seen_by_viewers(config) == {"Elf"}
    conn = _conn(config)
    try:
        assert library_db.library_folders_not_ready(conn) == {MODELS} and not library_db.libraries_ready(conn)
        viewer = library_db.add_user(conn, "guest", "viewer")
        library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
        pack = conn.execute("SELECT id FROM packs WHERE display_name = 'Dragon'").fetchone()[0]
    finally:
        conn.close()
    client = _client(config)
    try:
        marked = client.get(f"/packs/{pack}").text
        listed = client.get("/packs").text
        client.cookies.clear()
        _login(client, "guest")
        assert client.get(f"/packs/{pack}").status_code == 404 and "Dragon" not in client.get("/packs").text
    finally:
        client.__exit__(None, None, None)
    assert ">being added</span>" in marked and ">being added</span>" in listed


def test_its_thumbnails_wait_until_it_is_ready(stopped_in_covers):
    conn = _conn(stopped_in_covers)
    try:
        waits = f"SELECT {library_db.common.thumbnails_wait_sql('f')} FROM library_folders f WHERE id = ?"
        before = conn.execute(waits, (MODELS,)).fetchone()[0]
        _one_press(stopped_in_covers, MODELS)
        after = conn.execute(waits, (MODELS,)).fetchone()[0]
    finally:
        conn.close()

    assert (before, after) == (1, 0)


def test_resumed_by_any_button_it_goes_on_to_ready(stopped_in_covers):
    """Resume, and a server's start, say nothing of how it was begun."""
    started = _latest(stopped_in_covers, MODELS)
    _import(stopped_in_covers, MODELS)
    ended = _latest(stopped_in_covers, MODELS)

    assert ended["id"] == started["id"] and ended["status"] == "finished" and ended["ready_at"]
    assert {"Dragon", "Wyvern", "Hound"} <= _seen_by_viewers(stopped_in_covers)


def test_a_library_already_read_is_refreshed_and_never_hidden(config):
    _one_press(config, STL_LIB)

    latest = _latest(config, STL_LIB)
    assert latest["unattended"] == 0 and latest["ready_at"] is None and "Elf" in _seen_by_viewers(config)


# --- the schema ---


def test_a_database_at_schema_95_gains_the_columns_and_hides_nothing(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        for index in ("not_ready", "ready_shown"):
            conn.execute(f"DROP INDEX idx_library_imports_{index}")
        for column in ("ready_dismissed_at", "ready_at", "unattended"):
            conn.execute(f"ALTER TABLE library_imports DROP COLUMN {column}")
        conn.execute(
            "INSERT INTO library_imports (started_at, status, stages, folder_id) VALUES ('x', 'paused', '[]', 1)"
        )
        conn.execute("PRAGMA user_version = 95")
        conn.commit()
        library_db.initialize_schema(conn)
        row: sqlite3.Row = conn.execute("SELECT * FROM library_imports").fetchone()
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(library_imports)")}
        not_ready = library_db.library_folders_not_ready(conn)
    finally:
        conn.close()

    assert (row["unattended"], row["ready_at"], row["ready_dismissed_at"]) == (0, None, None) and not not_ready
    assert {"idx_library_imports_not_ready", "idx_library_imports_ready_shown"} <= indexes
