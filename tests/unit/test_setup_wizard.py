# ruff: noqa: F811 - the fixture `config` is named again as an argument
"""The setup wizard (webui/routes_setup.py): each step saved as it is
left, the step reached kept over a restart, canceled, finished, and opened
again from Settings."""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_add_library_wizard import _fields, _saved, untidy  # noqa: F401 - a fixture
from tests.unit.test_import_wizard import _post, config  # noqa: F401 - a fixture
from tests.unit.test_library_writers import _conn
from tests.unit.test_new_libraries import _library
from tests.unit.test_webui_import import _wait
from omnichest3d import library_db, settings, share_address
from omnichest3d.webui import library_looks, routes_setup
from omnichest3d.webui.app import create_app

OWNER = {"display_name": "owner", "password": "testpass123"}
STEPS = ["theme", "users", "folders", "covers", "names", "cleanup", "backups", "library"]


@pytest.fixture
def fresh(config):
    with TestClient(create_app(config)) as client:
        client.config = config
        yield client


@pytest.fixture
def client(fresh):
    r = _post(fresh, "/setup", **OWNER, confirm_password=OWNER["password"])
    assert r.headers["location"] == "/setup/theme"
    return fresh


def _user(config, name: str = "owner"):
    conn = _conn(config)
    try:
        return library_db.get_user_by_display_name(conn, name)
    finally:
        conn.close()


def _to(client, step: str) -> None:
    """Next, from the theme to `step`, with nothing changed."""
    for at, to in zip(STEPS, STEPS[1:], strict=False):
        if at == step:
            return
        r = _post(client, f"/setup/{at}", go=to)
        assert r.headers["location"] == f"/setup/{to}", r.text


def _where(client) -> str:
    return client.get("/", follow_redirects=False).headers["location"]


# --- the way through ---


def test_the_wizard_is_gone_through_with_next_alone(client, untidy):
    for at, to in zip(STEPS, STEPS[1:], strict=False):
        page = client.get(f"/setup/{at}")
        assert page.status_code == 200
        # What the browser sends of the page as it stands, on Next.
        sent: dict[str, list[str]] = {}
        for name, value in _fields(page.text, f'<form method="post" action="/setup/{at}"'):
            sent.setdefault(name, []).append(value)
        sent["go"] = [to]
        assert client.post(f"/setup/{at}", data=sent, follow_redirects=False).headers["location"] == f"/setup/{to}"
        assert _where(client) == f"/setup/{to}"

    # Nothing changed, so nothing is written down as a choice.
    assert _saved(client.config) == {}
    r = _post(client, "/setup/library/add", path=str(untidy))
    library = _library(client.config, untidy)
    assert r.headers["location"] == f"/admin/libraries?library={library.id}"
    assert _user(client.config)["setup_step"] is None
    assert _where(client) == "/packs"
    _wait(client.app.state.import_jobs)


def test_a_step_not_reached_leads_to_the_one_that_is(client):
    assert client.get("/setup/backups", follow_redirects=False).headers["location"] == "/setup/theme"
    assert _post(client, "/setup/theme", go="backups").status_code == 404
    assert _post(client, "/setup/theme", go="account").status_code == 404
    assert client.get("/setup/account").status_code == 404
    assert client.get("/setup/nonsense").status_code == 404


def test_going_back_keeps_the_step_reached(client):
    _to(client, "covers")
    assert _post(client, "/setup/covers", go="theme").headers["location"] == "/setup/theme"
    assert _where(client) == "/setup/covers"
    assert _post(client, "/setup/theme", go="covers").headers["location"] == "/setup/covers"


def test_the_step_reached_outlives_a_restart_and_a_login_leads_there(client):
    _to(client, "folders")
    with TestClient(create_app(client.config)) as again:
        r = _post(again, "/login", **OWNER, next="/computers")
        assert r.headers["location"] == "/"
        assert _where(again) == "/setup/folders"


def test_the_top_bar_is_not_there_while_setting_up(client):
    assert 'class="site-menu"' not in client.get("/setup/theme").text
    assert 'class="site-menu"' in client.get("/packs").text


def test_an_install_with_accounts_never_opens_it(config):
    conn = _conn(config)
    library_db.add_user(conn, "old", role="admin")
    conn.close()
    assert _user(config, "old")["setup_step"] is None


# --- canceled, and opened again ---


def test_canceling_keeps_the_finished_steps(client):
    _to(client, "covers")
    _post(client, "/setup/covers", go="names", thumbnails="off", video="off")
    asked = client.get("/setup/cancel?step=names")
    assert "Finished steps are saved." in asked.text and 'href="/setup/names"' in asked.text

    assert _post(client, "/setup/cancel").headers["location"] == "/admin/libraries/add"

    assert _where(client) == "/packs"
    assert _saved(client.config) == {"new_library_thumbnails": "off", "prefer_video_cover": "off"}


def test_settings_opens_it_again_with_every_step_to_go_to(client):
    _post(client, "/setup/cancel")
    assert 'href="/setup/theme"' in client.get("/admin/settings").text
    page = client.get("/setup/backups").text
    assert 'class="site-menu"' in page and "Close the wizard" in page and "Cancel configuration" not in page
    assert _post(client, "/setup/backups", go="theme").status_code == 303
    assert _where(client) == "/packs"


def test_a_viewer_has_no_wizard(client):
    _to(client, "users")
    _post(client, "/setup/users", go="folders", display_name="Kid", password="testpass123", role="viewer")
    client.cookies.delete("omnichest_session")
    _post(client, "/login", display_name="Kid", password="testpass123")
    assert _where(client) == "/packs"
    assert client.get("/setup/theme").status_code == 403
    token = {"csrf_token": client.cookies["omnichest_csrf"]}
    assert client.post("/setup/cancel", data=token).status_code == 403


# --- what each step saves ---


def test_the_theme_is_the_accounts(client):
    _post(client, "/setup/theme", go="users", theme="dark")
    assert _user(client.config)["theme"] == "dark"
    assert 'data-theme="dark"' in client.get("/setup/users").text
    assert _post(client, "/setup/theme", go="users", theme="nonsense").status_code == 400


def test_accounts_are_added_and_taken_off(client):
    _to(client, "users")
    kid = {"display_name": "Kid", "password": "testpass123", "role": "viewer"}
    assert _post(client, "/setup/users", go="users", **kid).headers["location"] == "/setup/users"
    page = client.get("/setup/users").text
    made = _user(client.config, "Kid")
    assert f"/setup/users/{made['id']}/remove" in page and made["role"] == "viewer"

    # One typed is added by Next too, and one refused holds Next up.
    assert _post(client, "/setup/users", go="folders", **kid).status_code == 400
    assert "An account named “Kid” already exists." in _post(client, "/setup/users", go="users", **kid).text
    short = _post(client, "/setup/users", go="folders", display_name="Ann", password="x", role="admin")
    assert short.status_code == 400 and 'value="Ann"' in short.text
    assert 'value="admin" selected' in short.text
    # But not Back.
    back = _post(client, "/setup/users", go="theme", display_name="Ann", password="x")
    assert back.headers["location"] == "/setup/theme" and _user(client.config, "Ann") is None

    _post(client, f"/setup/users/{made['id']}/remove")
    assert _user(client.config, "Kid") is None
    # A press sent twice, and the admin's own account.
    assert _post(client, f"/setup/users/{made['id']}/remove").status_code == 303
    assert _post(client, f"/setup/users/{_user(client.config)['id']}/remove").status_code == 400


def test_an_account_in_use_is_not_removed_here(client):
    _to(client, "users")
    _post(client, "/setup/users", go="users", display_name="Kid", password="testpass123")
    made = _user(client.config, "Kid")["id"]
    conn = _conn(client.config)
    library_db.create_session(conn, "a-token", made, "2999-01-01T00:00:00+00:00")
    conn.close()
    assert f"/setup/users/{made}/remove" not in client.get("/setup/users").text
    assert _post(client, f"/setup/users/{made}/remove").status_code == 400
    assert _user(client.config, "Kid") is not None


def test_new_libraries_choices_go_into_settings(client):
    _to(client, "names")
    _post(client, "/setup/names", go="cleanup", rename="on", rules="underscores")
    _post(client, "/setup/cleanup", go="backups", cleanup="junk", modelless="keep")
    assert _saved(client.config) == {
        "new_library_rename": "on",
        "new_library_rules": "underscores",
        "new_library_cleanup": "junk",
        "new_library_modelless": "keep",
    }
    assert _post(client, "/setup/names", go="cleanup", rules="nonsense").status_code == 400


def test_the_backups_are_saved(client):
    _to(client, "backups")
    refused = _post(client, "/setup/backups", go="library", daily="on", hour="05:00", kept="many")
    assert refused.status_code == 400 and 'value="many"' in refused.text
    _post(client, "/setup/backups", go="library", daily="off", hour="06:00", kept="9")
    conn = _conn(client.config)
    try:
        assert settings.saved_or_default(conn, settings.DATABASE_BACKUP_HOUR) == settings.BACKUP_OFF
        assert settings.value_when_on(settings.DATABASE_BACKUP_HOUR, client.config, conn) == 6
        assert settings.saved_or_default(conn, settings.DATABASE_COPIES_KEPT) == 9
    finally:
        conn.close()
    page = client.get("/setup/backups").text
    assert '<option value="06:00" selected>' in page
    assert "no <i>External backups</i> folder is set (step 4)" in page


# --- the folders and monitoring ---


@pytest.mark.parametrize("floor_gb, full", [(0.0, False), (1_000_000.0, True)])
def test_the_folders_say_when_nothing_would_be_unpacked(config, floor_gb, full):
    """A folder the tool can write but leaves alone for want of space was
    "Ready" (the proof)."""
    config = dataclasses.replace(config, free_space_floor_gb=floor_gb)
    config.stl_dl_path.mkdir(parents=True, exist_ok=True)
    with TestClient(create_app(config)) as client:
        _post(client, "/setup", **OWNER, confirm_password=OWNER["password"])
        _to(client, "folders")
        page = client.get("/setup/folders").text
    assert ("the tool unpacks archives only if 1073.7 TB stays free" in page) is full
    assert page.count("✓ Ready") == (2 if full else 3)


def test_the_folders_say_what_is_wrong(config, tmp_path):
    config.stl_dl_path.mkdir(parents=True, exist_ok=True)
    assert routes_setup._folder_problem(config.stl_dl_path, made=False) == ""
    missing = tmp_path / "not there"
    assert routes_setup._folder_problem(missing, made=False) == "This folder does not exist"
    assert routes_setup._folder_problem(missing, made=True) == ""


def test_a_folder_that_cannot_be_written_to(config, monkeypatch):
    config.stl_dl_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(routes_setup.os, "access", lambda *a: False)
    assert routes_setup._folder_problem(config.stl_dl_path, made=False) == "The tool cannot write to this folder"
    monkeypatch.setattr(share_address, "inside_no_mapping", lambda path: True)
    assert routes_setup._folder_problem(config.stl_dl_path, made=False).startswith("Not mapped:")


def test_the_mounts_under_libraries_are_found():
    line = "1 0 0:1 / {} rw - ext4 /dev/sda1 rw"
    table = "\n".join(line.format(at) for at in ("/", "/libraries/nas", "/libraries", "/libraries2", "/config"))
    assert share_address.mounted_in("/libraries", table) == ["/libraries", "/libraries/nas"]


@pytest.mark.parametrize("elsewhere, said", [
    (["/libraries/nas"], "Applies only to folders that can be monitored."),
    (["/libraries/nas", "/libraries/here"], "Monitoring is not possible for any of your folders."),
])
def test_monitoring_is_checked_before_it_is_offered(client, monkeypatch, elsewhere, said):
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    monkeypatch.setattr(routes_setup, "_libraries_there", lambda conn: [])
    monkeypatch.setattr(share_address, "mounted_in", lambda folder: ["/libraries/here", "/libraries/nas"])
    monkeypatch.setattr(share_address, "on_another_computer", lambda path, *a: str(path) in elsewhere)
    _to(client, "cleanup")
    assert _post(client, "/setup/cleanup", go="monitoring").status_code == 303
    page = " ".join(client.get("/setup/monitoring").text.split())
    assert said in page and "Cannot be monitored" in page
    assert ('name="monitored" value="on" disabled' in page) == (len(elsewhere) == 2)
    _post(client, "/setup/monitoring", go="backups", monitored="off")
    assert _saved(client.config) == {"new_library_monitored": "off"}


# --- the first library ---


def test_browse_comes_back_to_the_last_step(client, untidy):
    _to(client, "library")
    browsing = client.get("/admin/folders?purpose=first-library").text
    assert 'action="/setup/library/check"' in browsing
    r = _post(client, "/setup/library/check", path=str(untidy))
    page = client.get(r.headers["location"]).text
    assert "2 categories, 3 packs." in page and 'action="/setup/library/add"' in page


def test_a_folder_refused_is_said_on_the_last_step(client, tmp_path):
    _to(client, "library")
    r = _post(client, "/setup/library/add", path=str(tmp_path / "nowhere"))
    assert r.status_code == 200 and "Set up OmniChest 3D" in r.text and 'role="alert"' in r.text
    assert _user(client.config)["setup_step"] == "library"


def test_an_external_folder_that_does_not_work_is_said(config, tmp_path):
    away = dataclasses.replace(config, external_backup_folder=tmp_path / "away")
    with TestClient(create_app(away)) as client:
        _post(client, "/setup", **OWNER, confirm_password=OWNER["password"])
        _to(client, "folders")
        assert "The folder does not exist" in client.get("/setup/folders").text
