"""A backup restored on the first page, in place of a new admin account
(webui/routes_first_restore.py): what the page lists, what it asks, the
restore across a restart, and that none of it answers once an account
exists.
"""

from __future__ import annotations

import dataclasses
import io
import re
import shutil
import sqlite3
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import database_copies, database_restore, library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui import restart, route_audit, routes_admin_database, routes_first_restore
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import SESSION_COOKIE_NAME

OWNER = {"display_name": "owner", "password": "testpass123"}


@pytest.fixture
def old(tmp_path):
    """The installation the backups come from: one account, one pack, its
    model drawn, so that its large picture is in the library."""
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    generate_missing_thumbnails(config)
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
    return config


@pytest.fixture
def new(tmp_path, old):
    """An empty installation that reaches the same libraries and the same
    backup folder."""
    folder = tmp_path / "new"
    folder.mkdir()
    return dataclasses.replace(old, config_path=folder, backup_folder=old.backup_path)


@pytest.fixture
def restarts(monkeypatch):
    """The restart a restore asks for, caught instead of done."""
    asked = []
    monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: asked.append(kwargs))
    return asked


@pytest.fixture
def client(new, restarts):
    with TestClient(create_app(new)) as c:
        yield c


def _copy(config, *, with_pictures=False, place=database_copies.HERE):
    return database_copies.make_copy(config, with_pictures=with_pictures, made_by="by-hand", place=place)


def _said(text: str) -> str:
    """The page's words, without its scripts, styles and tags."""
    text = re.sub(r"<(script|style)\b.*?</\1>", " ", text, flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", text).split())


def _count(config, sql):
    conn = library_db.connect(config.database_path)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _add_account(config) -> None:
    conn = library_db.connect(config.database_path)
    try:
        library_db.add_user(conn, "somebody", role="admin")
    finally:
        conn.close()


def _press(client, address: str, **fields):
    page = client.get(address).text
    return client.post(address, data={"csrf_token": _csrf(page), **fields}, follow_redirects=False)


def _staged(config) -> bool:
    return (config.database_path / database_restore.PENDING).exists()


# --- what the pages show ---


def test_the_first_page_offers_an_account_and_a_backup(client):
    account, backup = client.get("/setup").text, client.get("/restore").text

    for page, open_way in ((account, "/setup"), (backup, "/restore")):
        ways = re.findall(r'class="setup-way" href="([^"]+)"( aria-current="page")?', page)
        assert [address for address, _here in ways] == ["/setup", "/restore"]
        assert [address for address, here in ways if here] == [open_way]
    assert "Admin account" in _said(account)
    assert "Choose a backup. You see what the backup holds before you confirm." in _said(backup)


def test_the_list_says_when_what_how_many_packs_and_how_large(old, client):
    alone = _copy(old)
    time.sleep(1.1)
    _pack(old.stl_out_path, "Fantasy", "Wyvern")
    reconcile_library(old)
    both = _copy(old, with_pictures=True)

    page = client.get("/restore").text

    rows = re.findall(r"<tr>\s*<td><time.*?</tr>", page, flags=re.S)
    assert [re.search(r'href="([^"]+)"', row).group(1) for row in rows] == [
        f"/restore/copies/{both.name}/restore",
        f"/restore/copies/{alone.name}/restore",
    ]
    assert re.search(r"Library and pictures 2 1 MB Restore", _said(rows[0]))
    assert re.search(r"Library only 1 1 MB Restore", _said(rows[1]))
    # No external folder is set, so nothing is said of one.
    assert "External folder" not in page


def test_a_folder_without_backups_is_named_and_a_file_that_is_none_cannot_be_read(new):
    # The tool's own folder, where any database is listed: in a folder that
    # an admin named, only the tool's own are.
    config = dataclasses.replace(new, backup_folder=None)
    with TestClient(create_app(config)) as client:
        assert f"No backups were found in {config.backup_path} ." in _said(client.get("/restore").text)

        config.backup_path.mkdir(parents=True, exist_ok=True)
        sqlite3.connect(config.backup_path / "plex.db").execute("CREATE TABLE library (x)").connection.close()

        assert "Cannot be read" in client.get("/restore").text
        page = client.get("/restore/copies/plex.db/restore").text
    assert "This is not a backup of an OmniChest 3D database." in page
    assert "Restore this backup</button>" not in page and 'href="/restore">Choose another backup' in page


def test_the_external_folder_is_listed_or_why_it_is_not(old, new, restarts, tmp_path, monkeypatch):
    away = tmp_path / "external"
    config = dataclasses.replace(new, external_backup_folder=away)
    with TestClient(create_app(config)) as client:
        said = _said(client.get("/restore").text)
        assert f"The folder {away} is not working: The folder does not exist" in said

        away.mkdir()
        # A share of its own, as test_external_backups has it.
        monkeypatch.setattr(database_copies, "mount_of", lambda path: "share" if path == away else "disk")
        assert f"No backups were found in {away} ." in _said(client.get("/restore").text)

        made = _copy(dataclasses.replace(old, external_backup_folder=away), place=database_copies.EXTERNAL)
        address = f"/restore/external/{made.name}/restore"
        assert f'href="{address}"' in client.get("/restore").text
        assert _press(client, address, thumbnails="shrink").status_code == 200
    assert len(restarts) == 1


def test_the_confirmation_says_what_the_backup_holds(old, client):
    made = _copy(old)

    said = _said(client.get(f"/restore/copies/{made.name}/restore").text)

    assert "Libraries 1 Packs 1 Models 1 Accounts 1" in said
    assert "Sign in with an account and a password from this backup." in said
    assert "The files in your libraries are not touched." in said
    assert "1 model needs a thumbnail" in said
    # The large pictures are where the backup says they are, so the time is
    # measured on them.
    assert "Shrink their large pictures, less than a minute. Much faster than drawing" in said


def test_no_time_is_given_for_pictures_that_are_not_here(old, client):
    made = _copy(old)
    shutil.rmtree(old.stl_out_path / "Fantasy")

    said = _said(client.get(f"/restore/copies/{made.name}/restore").text)

    assert "Shrink their large pictures. Much faster than drawing" in said


def test_a_backup_without_accounts_says_that_one_is_created_after_it(tmp_path, client, new, old):
    conn = library_db.connect(old.database_path)
    with conn:
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM users")
    conn.close()
    made = _copy(old)

    said = _said(client.get(f"/restore/copies/{made.name}/restore").text)

    assert "This backup has no accounts, so you create an admin account after the restart." in said


# --- the whole of it ---


def _signs_in(client) -> bool:
    page = client.get("/login").text
    r = client.post("/login", data={**OWNER, "csrf_token": _csrf(page)}, follow_redirects=False)
    return r.status_code == 303 and SESSION_COOKIE_NAME in client.cookies


@pytest.mark.parametrize("with_pictures", [False, True], ids=["library only", "library and pictures"])
def test_a_backup_restored_brings_its_accounts_and_packs_and_no_new_account(old, new, restarts, with_pictures):
    made = _copy(old, with_pictures=with_pictures)
    with TestClient(create_app(new)) as client:
        r = _press(client, f"/restore/copies/{made.name}/restore", thumbnails="shrink")

        assert r.status_code == 200
        assert "Sign in with an account and a password from the backup." in _said(r.text)
        # The backup's account may be a viewer's, so not to the Import page.
        assert 'window.location.replace("/")' in r.text and "/admin/import" not in r.text
        assert len(restarts) == 1
        # The database held nothing, so no copy of it was made.
        assert [copy.name for copy in database_copies.kept_copies(new)] == [made.name]

    with TestClient(create_app(new)) as client:  # the next start
        assert client.get("/setup", follow_redirects=False).headers["location"] == "/login"
        assert _signs_in(client)
        assert _count(new, "SELECT COUNT(*) FROM packs") == 1
        jobs = client.app.state.thumbnail_backfill_jobs
        deadline = time.monotonic() + 30
        while _count(new, "SELECT COUNT(*) FROM images.thumbnails") == 0 or (
            jobs.current is not None and jobs.current.status == "running"
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
    # Shrunk as chosen, or the backup's own.
    assert _count(new, "SELECT from_picture FROM images.thumbnails") == (0 if with_pictures else 1)


def test_a_backup_that_does_not_open_leaves_the_first_page_which_says_why(old, new, restarts):
    made = _copy(old)
    with TestClient(create_app(new)) as client:
        before = client.get("/setup").headers[restart.START_HEADER]
        _press(client, f"/restore/copies/{made.name}/restore", thumbnails="draw")
    staged = new.database_path / database_restore.STAGED / database_copies.LIBRARY_FILE
    staged.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)

    with TestClient(create_app(new)) as client:
        # The page that waits for the restart asks /login, which sends it
        # here: without the header it waited for good.
        answer = client.get("/login")
        assert answer.url.path == "/setup" and answer.headers[restart.START_HEADER] != before
        for address in ("/setup", "/restore"):
            said = _said(client.get(address).text)
            assert f"The backup {made.name} was not restored: it did not open" in said
        _login_as_admin(client)
        assert client.get("/admin/database").status_code == 200


def test_a_damaged_backup_and_one_of_a_newer_version_are_refused(old, new, client, restarts):
    damaged = _copy(old)
    conn = sqlite3.connect(damaged.library_file)
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    (root,) = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'tested_slicers'").fetchone()
    conn.close()
    data = bytearray(damaged.library_file.read_bytes())
    data[(root - 1) * page_size : (root - 1) * page_size + 64] = b"\xff" * 64
    damaged.library_file.write_bytes(bytes(data))
    time.sleep(1.1)
    newer = _copy(old)
    conn = sqlite3.connect(newer.library_file)
    conn.execute("PRAGMA user_version = 999")
    conn.close()

    r = _press(client, f"/restore/copies/{damaged.name}/restore", thumbnails="draw")
    assert r.status_code == 409 and f"{database_copies.LIBRARY_FILE} is damaged." in _said(r.text)
    said = _said(client.get(f"/restore/copies/{newer.name}/restore").text)
    assert "This backup was made by a newer version of OmniChest 3D" in said

    assert restarts == [] and not _staged(new)
    # Refused, it holds nothing back: the account can be made.
    _login_as_admin(client)
    assert _count(new, "SELECT COUNT(*) FROM users") == 1


def test_a_database_with_packs_and_no_account_is_backed_up_first(old, new, restarts):
    """Packs filed from the command line before anybody opened the page."""
    reconcile_library(new)
    made = _copy(old)

    with TestClient(create_app(new)) as client:
        _press(client, f"/restore/copies/{made.name}/restore", thumbnails="draw")

    assert [copy.made_by for copy in database_copies.kept_copies(new)].count("before-restore") == 1


# --- an account and a restore never both happen ---


def test_none_of_it_answers_once_an_account_exists(old, client, new, restarts):
    made = _copy(old)
    page = client.get(f"/restore/copies/{made.name}/restore").text
    _add_account(new)

    open_routes = [route for route in route_audit.audit(client.app) if route.path.startswith("/restore")]
    assert len(open_routes) == 9
    for route in open_routes:
        address = route.path.replace("{name}", made.name).replace("{token}", "20261231-120000")
        for method in route.methods:
            data = {"csrf_token": _csrf(page), "thumbnails": "draw"} if method == "POST" else None
            headers = {"X-CSRF-Token": _csrf(page)} if route.path == "/restore/import" else {}
            content = b"SQLite format 3\x00" if route.path == "/restore/import" else None
            r = client.request(
                method, address, data=None if content else data, content=content, headers=headers,
                follow_redirects=False,
            )
            if route.path == "/restore/import":
                assert (r.status_code, r.json()["refused"]) == (
                    409, "An admin account exists now. Reload the page to sign in."
                )
            else:
                assert (r.status_code, r.headers["location"]) == (303, "/login"), (method, address)
    assert restarts == [] and not _staged(new)


def test_a_signed_in_user_who_opens_it_ends_on_a_page(client):
    _login_as_admin(client)

    assert client.get("/restore").status_code == 200


def test_an_account_made_while_the_backup_is_staged_stays(old, new, client, restarts, monkeypatch):
    made = _copy(old)
    stage = database_restore.stage

    def slow(config, *args, **kwargs):
        stage(config, *args, **kwargs)
        _add_account(config)

    monkeypatch.setattr(routes_admin_database.database_restore, "stage", slow)

    r = _press(client, f"/restore/copies/{made.name}/restore", thumbnails="draw")

    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert restarts == [] and not _staged(new)
    assert _count(new, "SELECT display_name FROM users") == "somebody"


def test_no_account_is_made_and_no_second_backup_restored_until_the_restart(old, new, client, restarts):
    made = _copy(old)
    address = f"/restore/copies/{made.name}/restore"
    _press(client, address, thumbnails="draw")

    r = _press(client, "/setup", **OWNER, confirm_password=OWNER["password"])
    assert r.status_code == 409 and routes_first_restore.ALREADY in _said(r.text)
    r = _press(client, address, thumbnails="draw")
    assert r.status_code == 409 and routes_first_restore.ALREADY in _said(r.text)
    assert _count(new, "SELECT COUNT(*) FROM users") == 0 and len(restarts) == 1

    # The restart failed, and this server goes on.
    restarts[0]["on_failure"]()

    assert not _staged(new)
    _login_as_admin(client)
    assert _count(new, "SELECT COUNT(*) FROM users") == 1


def test_a_restore_that_breaks_leaves_nothing_staged_and_holds_nothing(old, new, restarts, monkeypatch):
    made = _copy(old)
    monkeypatch.setattr(routes_admin_database, "restart_safely", lambda *_a, **_k: 1 / 0)
    with TestClient(create_app(new), raise_server_exceptions=False) as client:
        assert _press(client, f"/restore/copies/{made.name}/restore", thumbnails="draw").status_code == 500

        assert not _staged(new)
        assert not client.app.state.first_restore.locked()


# --- a file from the user's computer ---


def _upload(client, body: bytes, name="my backup.db", token=None):
    token = token or _csrf(client.get("/setup").text)
    return client.post("/restore/import", content=body, headers={"X-File-Name": name, "X-CSRF-Token": token})


def _taken_away(copy) -> bytes:
    """A copy's bytes as Export gives them, and the copy gone from the
    backup folder."""
    if copy.path.is_file():
        body = copy.path.read_bytes()
        copy.path.unlink()
        return body
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as zf:
        zf.write(copy.library_file, database_copies.LIBRARY_FILE)
        zf.write(copy.pictures_file, database_copies.PICTURES_FILE)
    shutil.rmtree(copy.path)
    return raw.getvalue()


@pytest.mark.parametrize("with_pictures", [False, True], ids=["db", "zip"])
def test_a_file_from_the_user_s_computer_is_restored_and_kept(old, new, client, restarts, with_pictures):
    r = _upload(client, _taken_away(_copy(old, with_pictures=with_pictures)))
    assert r.status_code == 200, r.text
    address = r.json()["restore"]
    assert address.startswith("/restore/uploads/")
    assert "my backup.db, made" in _said(client.get(address).text)

    assert _press(client, address, thumbnails="draw").status_code == 200

    assert _staged(new) and len(restarts) == 1
    assert [copy.made_by for copy in database_copies.kept_copies(new)] == ["imported"]


def test_a_file_that_is_no_backup_is_refused_and_one_discarded_goes(old, new, client):
    r = _upload(client, b"not a database " * 100)
    assert (r.status_code, r.json()["refused"]) == (400, "The file is neither a database nor a zip of one.")

    address = _upload(client, _taken_away(_copy(old))).json()["restore"]
    page = client.get(address).text
    r = client.post(
        address.removesuffix("restore") + "discard", data={"csrf_token": _csrf(page)}, follow_redirects=False
    )
    assert (r.status_code, r.headers["location"]) == (303, "/restore")
    assert [p.name for p in new.backup_path.iterdir()] == []


def test_a_file_without_the_token_is_not_read(client, new):
    assert _upload(client, b"SQLite format 3\x00", token="wrong").status_code == 403
