"""The external folder: a second place for the database's copies, off the
server's disk.

`OMNICHEST_EXTERNAL_BACKUP_PATH` names it; empty, nothing of it is shown. Set,
it is tested each time the page opens and before each copy there - it
exists (it is never made), it is on another mount than the database, it
is clear of the tool's own folders, and a file written there reads back
- and its copies are made, listed, downloaded, restored and pruned as
the ones here, keeping a number of their own, touching nothing else in
the folder. Every write to a copy takes no file locks: an SMB share does
not take SQLite's.
"""

from __future__ import annotations

import dataclasses
import html
import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import appdata, database_copies, database_restore, library_db, library_folders, settings
from omnichest3d.config import Config
from omnichest3d.database_copies import EXTERNAL, CopyRefused
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import restart
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


@pytest.fixture
def base(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    return config


@pytest.fixture
def share(tmp_path):
    folder = tmp_path / "Backups" / "omnichest3d"
    folder.mkdir(parents=True)
    return folder


def _apart(monkeypatch, share: Path) -> None:
    """The share a mount of its own, as on a server: here every folder is
    on the one test disk."""
    root = share.resolve()
    monkeypatch.setattr(
        database_copies,
        "mount_of",
        lambda path: "share" if Path(os.path.realpath(path)).is_relative_to(root) else "/",
    )


@pytest.fixture
def config(base, share, monkeypatch):
    _apart(monkeypatch, share)
    return dataclasses.replace(base, external_backup_folder=share)


def _client(config, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: None)
    client = TestClient(create_app(config))
    client.__enter__()
    _login_as_admin(client)
    return client


@pytest.fixture
def client(config, monkeypatch):
    c = _client(config, monkeypatch)
    yield c
    c.__exit__(None, None, None)


def _settled(client):
    jobs = client.app.state.database_jobs
    deadline = time.monotonic() + 30
    while jobs.current is not None and jobs.current.status == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return jobs.current


def _page(client) -> str:
    return html.unescape(" ".join(client.get("/admin/database").text.split()))


def _back_up(client, holds, where="external"):
    page = client.get("/admin/database").text
    r = client.post(
        "/admin/database/backup", data={"holds": holds, "where": where, "csrf_token": _csrf(page)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return _settled(client)


# --- set or not -------------------------------------------------------------------


def test_the_variable_names_it_and_empty_is_none():
    environ = {"OMNICHEST_STL_DL_PATH": "/dl", "OMNICHEST_STL_TMP_PATH": "/tmp/x", "OMNICHEST_STL_OUT_PATH": "/out"}

    assert Config.from_env(environ).external_backup_folder is None
    assert Config.from_env({**environ, "OMNICHEST_EXTERNAL_BACKUP_PATH": " "}).external_backup_folder is None
    named = Config.from_env({**environ, "OMNICHEST_EXTERNAL_BACKUP_PATH": "/backups-ext"})
    assert named.external_backup_folder == Path("/backups-ext")


def test_not_set_the_page_says_so_and_external_is_greyed(base, monkeypatch):
    client = _client(base, monkeypatch)
    try:
        page = _page(client)
    finally:
        client.__exit__(None, None, None)

    assert '<th scope="row">External backups</th><td></td><td>Not set</td>' in page
    # Greyed for both choices, saying why.
    assert page.count('disabled title="No external folder is set.">External</button>') == 2
    assert "External daily backups kept" not in page
    assert database_copies.external_state(base) is None


def test_set_and_working_it_is_said_with_its_room_and_offered(client, config, share):
    page = _page(client)

    assert f"<code>{share}</code></td><td>" in page and "free</td>" in page
    assert 'id="locations">' in page
    assert page.count('name="where" value="external"') == 2
    assert page.count(">External</button>") == 2 and "No external folder is set." not in page
    assert "External daily backups kept" in page
    # The test file it wrote and read back is gone again.
    assert list(share.iterdir()) == []


# --- tested as working ----------------------------------------------------------------


def _unwritable(monkeypatch):
    def refused(_fd):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(os, "fsync", refused)


@pytest.mark.parametrize(
    ("case", "said"),
    [
        ("missing", "The folder does not exist, and the tool never makes it: is the share mounted?"),
        ("same disk", "It is on the same disk as the database, so a backup there would be lost with it"),
        ("inside the database", "It is inside the database's folder."),
        ("unwritable", "It cannot be written: Read-only file system."),
    ],
)
def test_a_folder_that_does_not_work_is_said_and_no_copy_goes_there(base, share, monkeypatch, case, said):
    folder = share
    if case == "missing":
        folder = share / "not-mounted"
    elif case == "inside the database":
        folder = base.database_path / "external"
        folder.mkdir()
    if case != "same disk":
        _apart(monkeypatch, folder)
    config = dataclasses.replace(base, external_backup_folder=folder)
    if case == "unwritable":
        _unwritable(monkeypatch)

    state = database_copies.external_state(config)

    assert not state.ok and state.why.startswith(said)
    with pytest.raises(CopyRefused, match="The external folder is not working"):
        database_copies.make_copy(config, with_pictures=False, made_by="by-hand", place=EXTERNAL)
    if case == "missing":
        assert not folder.exists()  # never made
    client = _client(config, monkeypatch)
    try:
        page = _page(client)
        r = client.post(
            "/admin/database/backup",
            data={"holds": "library", "where": "external", "csrf_token": _csrf(client.get("/admin/database").text)},
        )
    finally:
        client.__exit__(None, None, None)
    assert "<td class=\"error\">Not working: " + said in page
    assert 'id="locations" open>' in page  # folded, it would hide the fault
    assert 'disabled title="The external folder is not working: ' in page
    assert "The external folder is not working" in r.text
    assert database_copies.kept_copies(config, EXTERNAL) == []


def test_the_mount_is_the_longest_one_that_holds_it(tmp_path, monkeypatch):
    info = tmp_path / "mountinfo"
    info.write_text(
        "22 1 252:2 / / rw,relatime shared:1 - ext4 /dev/vda2 rw\n"
        "95 22 0:44 / /mnt/nas rw,relatime shared:50 - tmpfs tmpfs rw\n"
        "96 95 0:45 / /mnt/nas/backups\\040omnichest3d rw,relatime shared:51 - cifs //192.0.2.10/Backups rw\n"
    )
    monkeypatch.setattr(database_copies, "_MOUNTINFO", info)
    monkeypatch.setattr(os.path, "realpath", lambda path: str(path))

    assert database_copies.mount_of(Path("/mnt/nas/backups omnichest3d/a")) == "/mnt/nas/backups omnichest3d"
    assert database_copies.mount_of(Path("/mnt/nas/backups")) == "/mnt/nas"
    assert database_copies.mount_of(Path("/home/me/.local/share/omnichest3d")) == "/"


def test_a_library_may_not_be_the_external_folder(config, share):
    conn = library_db.connect(config.database_path)
    try:
        with pytest.raises(library_folders.LibraryRefused, match="the external folder the database's backups go into"):
            library_folders.checked_path(conn, config, str(share))
    finally:
        conn.close()


# --- copies there -----------------------------------------------------------------------


def test_back_up_now_makes_a_copy_there_and_lists_it(client, config, share):
    job = _back_up(client, "library")

    assert job.status == "succeeded", job.error
    (made,) = database_copies.kept_copies(config, EXTERNAL)
    assert made.path.parent == share and made.made_by_said == "By hand"
    assert job.summary.startswith(f"Made {made.name} in the external folder, library only,")
    assert database_copies.kept_copies(config) == []
    assert database_restore.check_copy(made.library_file) is None
    page = _page(client)
    assert "<th>Where</th>" in page and "<td>External</td>" in page
    assert f'href="/admin/database/external/{made.name}/download"' in page
    assert f'href="/admin/database/external/{made.name}/restore"' in page


def test_a_copy_with_its_pictures_there_is_a_pair(client, config):
    job = _back_up(client, "pictures")

    assert job.status == "succeeded", job.error
    (made,) = database_copies.kept_copies(config, EXTERNAL)
    assert made.with_pictures
    assert database_restore.check_copy(made.library_file, made.pictures_file) is None
    assert database_copies.unchanged_copy(config, with_pictures=True, place=EXTERNAL) == made


def test_only_this_tool_s_copies_are_kept_to_their_own_number(client, config, share):
    (share / "notes.txt").write_text("a user's")
    theirs = share / "omnichest3d-20200101-000000.db"
    other = sqlite3.connect(theirs)
    other.execute("CREATE TABLE t (x)")
    other.close()
    conn = library_db.connect(config.database_path)
    settings.save(conn, settings.EXTERNAL_COPIES_KEPT, "2", user_id=None)
    conn.close()

    assert _back_up(client, "library").status == "succeeded"  # by hand: never counted
    for _ in range(3):
        database_copies.make_copy(config, with_pictures=False, made_by="daily", place=EXTERNAL)
    made = sorted(copy.made_by for copy in database_copies.kept_copies(config, EXTERNAL))
    assert made == ["by-hand", "daily", "daily"]
    page = client.get("/admin/database").text
    client.post("/admin/settings/external-copies", data={"value": "1", "csrf_token": _csrf(page)})

    assert sorted(copy.made_by for copy in database_copies.kept_copies(config, EXTERNAL)) == ["by-hand", "daily"]
    assert (share / "notes.txt").is_file() and theirs.is_file()
    # The copies here keep their own number, untouched.
    assert database_copies.kept_copies(config) == []


def test_an_external_copy_downloads_and_restores(config, monkeypatch):
    made = database_copies.make_copy(config, with_pictures=False, made_by="by-hand", place=EXTERNAL)
    here = database_copies.make_copy(config, with_pictures=False, made_by="by-hand")
    client = _client(config, monkeypatch)
    try:
        body = client.get(f"/admin/database/external/{made.name}/download").content
        assert body == made.path.read_bytes()
        # A name is looked for only among its own folder's copies.
        if here.name != made.name:
            assert client.get(f"/admin/database/external/{here.name}/download").status_code == 404
        assert client.get("/admin/database/external/..%2Fomnichest3d.db/download").status_code == 404

        confirm = client.get(f"/admin/database/external/{made.name}/restore").text
        assert f"{made.name}, in the external folder: library only, made by hand." in confirm
        r = client.post(
            f"/admin/database/external/{made.name}/restore",
            data={"thumbnails": "draw", "csrf_token": _csrf(confirm)},
        )
        assert f"starting again on the backup {made.name}: it puts the backup in place" in r.text
    finally:
        client.__exit__(None, None, None)

    outcome = database_restore.apply_pending(config)

    assert outcome.ok and outcome.name == made.name
    # The copy in the external folder stays as it was.
    assert database_restore.check_copy(made.library_file) is None
    assert made.path.is_file()


def test_a_viewer_reaches_none_of_it(client, config):
    made = database_copies.make_copy(config, with_pictures=False, made_by="by-hand", place=EXTERNAL)
    conn = library_db.connect(config.database_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(login.text)})

    for url in (f"/admin/database/external/{made.name}/download", f"/admin/database/external/{made.name}/restore"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code in (303, 403) and b"SQLite format 3" not in r.content


# --- no locks -----------------------------------------------------------------------------


def test_every_write_to_a_copy_takes_no_file_locks(config, monkeypatch, share):
    """An SMB share does not take SQLite's locks: `VACUUM INTO` stops
    with "database is locked". Every name a copy is written by says
    `vfs=unix-none`; every read of one is `immutable`."""
    opened: list[str] = []
    statements: list[str] = []
    real_connect = sqlite3.connect

    def spied(database, *args, **kwargs):
        opened.append(str(database))
        conn = real_connect(database, *args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", spied)

    database_copies.make_copy(config, with_pictures=True, made_by="by-hand", place=EXTERNAL)

    there = str(share)
    touching = [name for name in opened if there in name]
    assert touching
    assert all("vfs=unix-none" in name or "immutable=1" in name for name in touching), touching
    vacuums = [sql for sql in statements if "INTO" in sql and "VACUUM" in sql]
    assert len(vacuums) == 2 and all("vfs=unix-none" in sql for sql in vacuums), vacuums
    # And no journal: each page of a copy written once, not twice.
    unlocked = [name for name in opened if "vfs=unix-none" in name]
    assert statements.count("PRAGMA journal_mode = OFF") == len(unlocked)
    assert not [path for path in share.rglob("*") if path.name.endswith("-journal")]


def test_a_size_in_terabytes_says_so():
    assert appdata.size_said(8_900_000_000_000) == "8.9 TB"
    assert appdata.size_said(7_100_000_000) == "7.1 GB"


# --- the daily copy there -------------------------------------------------


def _daily_at(client, config, when):
    from omnichest3d.webui.daily_backup import DailyBackup
    from omnichest3d.webui.routes_admin_database import copy_job

    state = client.app.state
    daily = DailyBackup(
        config,
        state.database_jobs,
        lambda pictures, cancel, place, wait_until: copy_job(
            state, config, pictures, cancel, made_by="daily", place=place, wait_until=wait_until
        ),
        clock=lambda: when,
    )
    assert daily.look() is True
    return _settled(client)


def _save(config, setting, text):
    conn = library_db.connect(config.database_path)
    try:
        settings.save(conn, setting, text, user_id=None)
    finally:
        conn.close()


def _external_status(config):
    from omnichest3d.webui.daily_backup import external_status

    conn = library_db.connect(config.database_path)
    try:
        return external_status(conn, config)
    finally:
        conn.close()


def _forget_digest(copy):
    conn = sqlite3.connect(copy.library_file)
    with conn:
        conn.execute("DELETE FROM meta WHERE key = 'content_digest'")
    conn.close()


def test_by_default_the_daily_job_makes_both_copies_the_external_one_with_its_pictures(client, config):
    """On by default where a folder is set, with the pictures."""
    from datetime import datetime

    job = _daily_at(client, config, datetime(2026, 11, 23, 4, 0))

    assert job.status == "succeeded", job.error
    (here,) = database_copies.kept_copies(config)
    (there,) = database_copies.kept_copies(config, EXTERNAL)
    assert (here.made_by_said, there.made_by_said) == ("Daily", "Daily")
    assert (here.with_pictures, there.with_pictures) == (False, True)
    assert job.summary == (
        f"Made {here.name}, library only, {appdata.size_said(here.size_bytes)}. "
        f"Made {there.name} in the external folder, library and pictures, "
        f"{appdata.size_said(there.size_bytes)}."
    )
    said = _external_status(config)
    assert said.done_name == there.name and not said.overdue()
    page = _page(client)
    assert 'id="daily-said-external">Last external daily backup: <time' in page


def test_each_place_looks_for_itself_whether_anything_changed(client, config):
    from datetime import datetime

    _save(config, settings.EXTERNAL_DAILY, "on")
    _daily_at(client, config, datetime(2026, 11, 23, 4, 0))
    (here,) = database_copies.kept_copies(config)
    _forget_digest(here)  # the copy here can no longer be matched; the one there can

    job = _daily_at(client, config, datetime(2026, 11, 24, 4, 0))

    assert job.status == "succeeded", job.error
    assert len(database_copies.kept_copies(config)) == 2
    assert len(database_copies.kept_copies(config, EXTERNAL)) == 1
    assert "in the external folder: no backup was made." in job.summary
    (there,) = database_copies.kept_copies(config, EXTERNAL)
    _forget_digest(there)

    job = _daily_at(client, config, datetime(2026, 11, 25, 4, 0))

    assert len(database_copies.kept_copies(config)) == 2
    assert len(database_copies.kept_copies(config, EXTERNAL)) == 2
    assert job.summary.startswith(f"Nothing changed since {database_copies.kept_copies(config)[0].name}: no backup")
    assert f"Made {database_copies.kept_copies(config, EXTERNAL)[0].name} in the external folder" in job.summary


def test_the_external_copy_holds_the_pictures_by_its_own_switch(client, config):
    from datetime import datetime

    _save(config, settings.EXTERNAL_DAILY_PICTURES, "off")
    _save(config, settings.DAILY_COPY_PICTURES, "on")

    _daily_at(client, config, datetime(2026, 11, 23, 4, 0))

    assert [copy.with_pictures for copy in database_copies.kept_copies(config)] == [True]
    assert [copy.with_pictures for copy in database_copies.kept_copies(config, EXTERNAL)] == [False]


def test_a_folder_not_working_is_a_failure_said_and_the_copy_here_is_still_made(base, share, monkeypatch):
    from datetime import datetime

    config = dataclasses.replace(base, external_backup_folder=share)  # on the database's disk: not working
    _save(config, settings.EXTERNAL_DAILY, "on")
    client = _client(config, monkeypatch)
    try:
        job = _daily_at(client, config, datetime(2026, 11, 23, 4, 0))
        page = _page(client)
        client.app.state.warning_watch.look()
        warned = html.unescape(client.get("/activity").text)
    finally:
        client.__exit__(None, None, None)

    assert job.status == "failed"
    assert job.error.startswith("The external folder is not working: It is on the same disk as the database")
    assert "Made omnichest3d-" in job.error
    assert len(database_copies.kept_copies(config)) == 1
    said = _external_status(config)
    assert said.failed_why.startswith("The external folder is not working") and said.overdue()
    assert "The external daily backup of <time" in page
    assert "The daily backup of the database in the external folder was not made: The external folder is not" in warned


def test_switched_off_none_is_made_there_and_nothing_is_said_of_it(client, config):
    from datetime import datetime

    _save(config, settings.EXTERNAL_DAILY, "off")
    job = _daily_at(client, config, datetime(2026, 11, 23, 4, 0))

    assert job.status == "succeeded" and "external" not in job.summary
    assert database_copies.kept_copies(config, EXTERNAL) == []
    assert not _external_status(config).on
    client.app.state.warning_watch.look()
    assert "in the external folder" not in client.get("/activity").text
    assert "Last external daily" not in _page(client) and "The external daily backup" not in _page(client)


def test_the_daily_rows_of_the_external_copy_show_only_where_a_folder_is_set(client, base, monkeypatch):
    page = _page(client)
    assert "Also back up to the external folder" in page and "Include the pictures in the external backup" in page
    assert "Makes a second backup in the external folder, right after the daily backup." in page
    other = _client(base, monkeypatch)
    try:
        assert "Also back up to the external folder" not in _page(other)
    finally:
        other.__exit__(None, None, None)


# --- room for the copies kept there ------------------------------------------------


def _sized(monkeypatch, *, each, free):
    """Copies of `each` bytes in a folder with `free` left, as on a share
    far larger than these test databases."""
    monkeypatch.setattr(database_copies, "expected_size", lambda config, *, with_pictures: each)
    monkeypatch.setattr(database_copies, "free_in", lambda path: free)


def test_a_copy_there_warns_when_the_copies_kept_would_not_fit(client, config, monkeypatch, caplog):
    _sized(monkeypatch, each=7_100_000_000, free=49_000_000_000)

    with caplog.at_level("WARNING", logger="omnichest3d.database_copies"):
        assert _back_up(client, "library").status == "succeeded"

    (warning,) = [r.getMessage() for r in caplog.records if "less than the" in r.getMessage()]
    assert warning == (
        f"the external folder {config.external_backup_folder} has 49.0 GB free, less than the 7 backups it keeps "
        "would take: about 49.7 GB, 7.1 GB each (with the pictures)"
    )
    page = _page(client)
    assert (
        "Not enough room: 7 backups with the pictures take about 49.7 GB, and the external folder has 49.0 GB free."
        in page
    )


def test_with_room_for_them_nothing_is_said(client, config, monkeypatch, caplog):
    _sized(monkeypatch, each=7_100_000_000, free=9_800_000_000_000)

    with caplog.at_level("WARNING", logger="omnichest3d.database_copies"):
        assert _back_up(client, "library").status == "succeeded"

    assert not [r for r in caplog.records if "less than the" in r.getMessage()]
    assert "Not enough room" not in _page(client)


def test_a_day_with_nothing_changed_still_looks_at_the_room(client, config, monkeypatch, caplog):
    """The share is the user's: it may fill on a day no copy goes there."""
    from datetime import datetime

    _daily_at(client, config, datetime(2026, 11, 23, 4, 0))
    _sized(monkeypatch, each=7_100_000_000, free=20_000_000_000)

    with caplog.at_level("WARNING", logger="omnichest3d.database_copies"):
        job = _daily_at(client, config, datetime(2026, 11, 24, 4, 0))

    assert "in the external folder: no backup was made." in job.summary
    assert [r for r in caplog.records if "less than the 7 backups it keeps" in r.getMessage()]


def test_a_copy_that_does_not_fit_there_is_refused_before_it_starts(client, config, monkeypatch):
    """Looked at before every copy there. The 2 GB that must stay free is the
    whole suite's 0 here (tests/conftest.py, roomy_data_disk)."""
    _sized(monkeypatch, each=7_100_000_000, free=7_000_000_000)

    page = _page(client)
    r = client.post(
        "/admin/database/backup",
        data={"holds": "pictures", "where": "external", "csrf_token": _csrf(client.get("/admin/database").text)},
    )

    said = "Not enough room: this backup needs about 7.1 GB, and the external folder has 7.0 GB free"
    assert f'disabled title="{said}' in page
    assert said in html.unescape(r.text)
    assert database_copies.kept_copies(config, EXTERNAL) == []


# --- two servers, one folder -------------


def _another_server(config, tmp_path) -> Config:
    """A second server pointed at the same external folder, its database
    holding just what this one holds - as a server set up again from an
    Export would - under an id of its own."""
    other = dataclasses.replace(config, config_path=tmp_path / "server-b", database_folder=None)
    other.database_path.mkdir(parents=True)
    for name in (database_copies.LIBRARY_FILE, database_copies.PICTURES_FILE):
        source, copy = sqlite3.connect(config.database_path / name), sqlite3.connect(other.database_path / name)
        source.backup(copy)
        source.close()
        copy.close()
    conn = sqlite3.connect(other.database_path / database_copies.LIBRARY_FILE)
    with conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = ?", ("b" * 32, library_db.DATABASE_ID))
    conn.close()
    return other


def _keep(server, number):
    conn = library_db.connect(server.database_path)
    settings.save(conn, settings.EXTERNAL_COPIES_KEPT, str(number), user_id=None)
    conn.close()


def _daily(server):
    return database_copies.make_copy(server, with_pictures=False, made_by="daily", place=EXTERNAL).name


def test_a_second_server_compares_counts_and_prunes_only_its_own_copies(client, config, share, tmp_path):
    """The second server's first copy removed the first's oldest, it
    found the first's newest the same as its own database, and it listed
    every copy there as its own."""
    other = _another_server(config, tmp_path)
    assert appdata.live_database_id(other.database_path) == "b" * 32
    assert appdata.live_database_id(config.database_path) not in (None, "b" * 32)
    _keep(config, 2)
    _keep(other, 2)
    ours = [_daily(config) for _ in range(2)]

    assert database_copies.unchanged_copy(config, with_pictures=False, place=EXTERNAL) is not None
    assert database_copies.unchanged_copy(other, with_pictures=False, place=EXTERNAL) is None
    theirs = [_daily(other) for _ in range(3)]

    listed = {copy.name: copy.of_this_database for copy in database_copies.kept_copies(config, EXTERNAL)}
    assert {name for name, mine in listed.items() if mine} == set(ours)
    assert len([name for name, mine in listed.items() if not mine]) == 2
    assert {name for name, mine in listed.items() if not mine} < set(theirs)
    there = {copy.name: copy.of_this_database for copy in database_copies.kept_copies(other, EXTERNAL)}
    assert there == {name: not mine for name, mine in listed.items()}

    page = _page(client)
    assert page.count("<td>Daily, from another database</td>") == 2
    assert "was made by another server that uses the same folder" in page
    name = next(name for name, mine in listed.items() if not mine)
    confirm = html.unescape(client.get(f"/admin/database/external/{name}/restore").text)
    assert f"{name}, in the external folder: library only, made daily, from another database." in confirm


def test_a_copy_of_another_database_restored_starts_a_count_of_its_own(config, share, tmp_path):
    """A server set up again restores from the folder: the database put
    back stays this one, so the other's copies are never its own."""
    other = _another_server(config, tmp_path)
    _keep(config, 2)
    _keep(other, 2)
    theirs = [_daily(other) for _ in range(2)]
    ours = appdata.live_database_id(config.database_path)
    copy = database_copies.copy_named(config, theirs[-1], EXTERNAL)
    assert not copy.of_this_database

    database_restore.stage(config, copy.library_file, None, name=copy.name, thumbnails=None)
    outcome = database_restore.apply_pending(config)

    assert outcome.ok and outcome.name == copy.name
    assert appdata.live_database_id(config.database_path) == ours
    for _ in range(3):
        _daily(config)
    listed = database_copies.kept_copies(config, EXTERNAL)
    assert sorted(each.name for each in listed if not each.of_this_database) == sorted(theirs)
    assert len([each for each in listed if each.of_this_database]) == 2
