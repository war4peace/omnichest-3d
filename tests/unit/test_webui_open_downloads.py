"""The Import page's Open download folder: what an admin's helper is told
of the folder, the button, the request, and what the Computers page says of it.
The fixtures are the relay's own (test_webui_relay.py)."""

import os
import shutil
from pathlib import Path

import pytest

from tests.unit.test_webui_relay import (  # noqa: F401 - fixtures among them
    API,
    HTMX,
    _helper,
    _login_as,
    _pair,
    _request_id,
    _result,
    _status,
    _token,
    _wait,
    client,
    config,
    conn,
    short_waits,
)
from omnichest3d import library_folders, share_address
from omnichest3d.webui import client_folders

KINDS = ["open", "identify", "open_folder", "open_models", "show_file", "open_downloads"]
NEW = {"version": "0.1.7", "platform": "windows", "kinds": KINDS}
BEFORE = {"version": "0.1.6", "platform": "windows", "kinds": KINDS[:-1]}


def _press(client, headers=HTMX):  # noqa: F811
    return client.post("/admin/import/downloads/open", data={"csrf_token": _token(client)}, headers=headers)


@pytest.fixture
def admin(client, conn, config):  # noqa: F811
    """An admin with one computer, its helper new and running with a
    folder for the library and for the download folder."""
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    state = {"helper": NEW, "downloads": {"root": str(config.stl_dl_path)}}
    _wait(client, key, config, **state)
    return {"user_id": user_id, "computer_id": computer_id, "key": key, "state": state}


# --- what a helper is told ---------------------------------------------------


def test_only_an_admins_computer_is_told_of_the_download_folder(client, conn, config, admin):  # noqa: F811
    (config.stl_dl_path / "Avro Tool Box.zip").write_bytes(b"PK")
    family = _login_as(client, conn, "family", role="viewer")
    _, viewers = _pair(client, conn, family, name="Kids PC")
    told = {"root": str(config.stl_dl_path), "share": None}
    for key, downloads, status in ((admin["key"], told, 200), (viewers, None, 403)):
        bearer = {"Authorization": f"Bearer {key}"}
        helper = _helper(client)
        assert helper.get(f"{API}/whoami", headers=bearer).json()["server"]["downloads"] == downloads
        assert _wait(client, key, config).json()["downloads"] == downloads
        asked = helper.get(f"{API}/downloads/samples", headers=bearer)
        assert asked.status_code == status
        assert ("Avro" in asked.text) == (downloads is not None)
    assert _helper(client).get(f"{API}/downloads/samples").status_code == 401


def test_the_files_to_find_it_by_are_names_every_computer_shares(tmp_path):
    """Oldest first, since a download still arriving is renamed at its end;
    plain letters before any accent; and never a name Windows cannot hold,
    which Samba shows it under another."""
    names = ["new.zip", "old.rar", "A folder", "áccent.zip", "why?.zip", ".hidden", "dot.", "space ", "a:b.stl"]
    for at, name in enumerate(names):
        path = tmp_path / name
        path.mkdir() if name == "A folder" else path.write_bytes(b"")
        os.utime(path, (1000 - at, 1000 - at))
    assert client_folders.download_samples(tmp_path) == [["A folder"], ["old.rar"], ["new.zip"], ["áccent.zip"]]
    assert client_folders.download_samples(tmp_path, limit=2) == [["A folder"], ["old.rar"]]
    assert client_folders.download_samples(tmp_path / "gone") == []


def test_in_a_container_the_folders_share_is_on_the_server_the_helper_reached(
    client, conn, config, admin, monkeypatch, tmp_path  # noqa: F811
):
    """A folder mapped from an Unraid share names the share in its mount's
    root, and no server; the server is the one the helper asked."""
    table = tmp_path / "mountinfo"
    table.write_text(f"40 1 0:40 /stl_dl {config.stl_dl_path} rw - fuse.shfs shfs rw\n")
    monkeypatch.setattr(share_address, "_MOUNTINFO", table)
    bearer = {"Authorization": f"Bearer {admin['key']}"}
    told = {"root": str(config.stl_dl_path), "share": "smb://testserver/stl_dl"}
    assert _helper(client).get(f"{API}/whoami", headers=bearer).json()["server"]["downloads"] == told
    assert _wait(client, admin["key"], config).json()["downloads"] == told


MOUNTS = """\
30 25 0:49 / /mnt/models rw - nfs4 192.0.2.10:/mnt/user/Software rw
31 25 0:50 / /mnt/dl rw - nfs4 192.0.2.10:/mnt/user/stl_dl rw
32 25 0:51 / /mnt/local rw - ext4 /dev/sda1 rw
33 25 0:52 / /mnt/nas rw - cifs //nas/Downloads rw
"""


@pytest.mark.parametrize(
    ("folder", "typed", "share"),
    [
        # The name the admin typed for a library on the same server.
        ("/mnt/dl", "smb://tower/Software", "smb://tower/stl_dl"),
        # No library has an address: the server's as the mount has it.
        ("/mnt/dl", None, "smb://192.0.2.10/stl_dl"),
        # Another server's name says nothing of this one.
        ("/mnt/nas", "smb://tower/Software", "smb://nas/Downloads"),
        # A disk of the server's own, or a container's folder.
        ("/mnt/local/dl", "smb://tower/Software", None),
    ],
)
def test_its_share_is_worked_out_from_the_servers_own_mount(monkeypatch, conn, tmp_path, folder, typed, share):  # noqa: F811
    """Nothing to set."""
    table = tmp_path / "mountinfo"
    table.write_text(MOUNTS)
    monkeypatch.setattr(share_address, "_MOUNTINFO", table)
    conn.execute("UPDATE library_folders SET path = '/mnt/models', share_address = ?", (typed,))
    conn.commit()
    assert len(library_folders.folders(conn)) == 1
    assert client_folders.share(conn, Path(folder)) == share


# --- the button --------------------------------------------------------------


def test_the_prepare_tab_has_one_button_for_the_folder(client, conn, config):  # noqa: F811
    """One folder, one button, on the tab that lists what is in it, once a
    computer is paired."""
    user_id = _login_as(client, conn)
    assert "Open download folder" not in client.get("/admin/import/prepare").text
    _pair(client, conn, user_id)
    page = client.get("/admin/import/prepare").text
    assert page.count("Open download folder</button>") == 1
    assert page.count('hx-post="/admin/import/downloads/open"') == 1
    button = page.index("Open download folder")
    assert page.index('id="pipeline-actions"') < button < page.index('id="downloads-status"')
    assert "Open download folder" not in client.get("/admin/import/run").text
    # The job panel's redraw draws the tab's button again, and not this one.
    assert "Open download folder" not in client.get("/admin/import/prepare", headers=HTMX).text


def test_the_folder_is_opened_end_to_end(client, config, admin):  # noqa: F811
    queued = _press(client)
    assert "Waiting for DESKTOP-PC&#39;s helper" in queued.text
    request_id = _request_id(queued.text)
    (job,) = _wait(client, admin["key"], config, **admin["state"]).json()["requests"]
    assert (job["id"], job["kind"], job["library_root"]) == (request_id, "open_downloads", str(config.stl_dl_path))
    # The folder and nothing in it: no path, no file, no program.
    assert set(job) == {"id", "kind", "library_root", "requested_by", "requested_at"}
    assert _result(client, admin["key"], request_id).status_code == 204
    done = _status(client, request_id).text
    assert "Opened the download folder in Explorer on DESKTOP-PC." in done and "open-status-ok" in done


def test_each_failure_has_its_sentence(client, config, admin):  # noqa: F811
    for error, reason in (
        ("not_mapped", "its helper has not found it"),
        ("not_found", "the folder is not where its helper looked"),
        ("share_closed", "the share it is on is not open there, and its helper offers to open it"),
        ("launch_failed", "Explorer did not open it"),
    ):
        request_id = _request_id(_press(client).text)
        _wait(client, admin["key"], config, **admin["state"])
        _result(client, admin["key"], request_id, ok=False, error=error, detail="why")
        assert f"DESKTOP-PC could not open the download folder: {reason}." in _status(client, request_id).text


def test_what_cannot_be_opened_is_said_and_not_queued(client, conn, config, admin):  # noqa: F811
    key, state = admin["key"], admin["state"]
    for helper, downloads, said in (
        (BEFORE, None, "DESKTOP-PC&#39;s helper cannot do this yet. Is it up to date?"),
        (NEW, None, "DESKTOP-PC&#39;s helper has not found the download folder. Choose it in the helper&#39;s menu"),
        (NEW, {"root": "/mnt/elsewhere"}, "DESKTOP-PC&#39;s helper has not found the download folder."),
        (NEW, {"root": None}, "DESKTOP-PC&#39;s helper has not found the download folder."),
    ):
        _wait(client, key, config, helper=helper, downloads=downloads)
        refused = _press(client).text
        assert said in refused and "open-status-failed" in refused
    assert _wait(client, key, config, **state).json()["requests"] == []
    shutil.rmtree(config.stl_dl_path)
    assert "The download folder is missing on the server, so there is nothing to open." in _press(client).text
    assert _wait(client, key, config, **state).json()["requests"] == []


def test_only_an_admin_opens_it(client, conn, config, admin):  # noqa: F811
    family = _login_as(client, conn, "family", role="viewer")
    _, key = _pair(client, conn, family, name="Kids PC")
    _wait(client, key, config, **admin["state"])
    assert _press(client).status_code == 403
    assert _wait(client, key, config, **admin["state"]).json()["requests"] == []


def test_it_works_without_javascript(client, config, admin):  # noqa: F811
    page = _press(client, headers={})
    assert "Waiting for DESKTOP-PC&#39;s helper" in page.text and 'href="/admin/import/prepare"' in page.text


# --- The Computers page ---------------------------------------------------------


def test_my_computers_says_whether_an_admins_helper_found_it(client, conn, config, admin, tmp_path):  # noqa: F811
    key, state = admin["key"], admin["state"]
    assert "Download folder" not in client.get("/computers").text
    _wait(client, key, config, helper=NEW)
    assert "Download folder not found" in client.get("/computers").text
    # One from before it can only be updated, which its line already says.
    _wait(client, key, config, helper=BEFORE)
    assert "Download folder not found" not in client.get("/computers").text
    # Among several libraries it has a line of its own.
    models = tmp_path / "Models"
    models.mkdir()
    library_folders.add(conn, config, str(models), user_id=admin["user_id"])
    _wait(client, key, config, **state)
    assert "<li>Download folder:" in client.get("/computers").text
    # A viewer's helper is told of none, so nothing is missing from it.
    family = _login_as(client, conn, "family", role="viewer")
    _, viewers = _pair(client, conn, family, name="Kids PC")
    _wait(client, viewers, config, helper=NEW)
    assert "Download folder" not in client.get("/computers").text
