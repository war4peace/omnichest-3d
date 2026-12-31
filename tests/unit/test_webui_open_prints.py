"""Open folder on a print: what a helper is told of the print folders,
where the button is, the request, and what the Computers page says. The
fixtures are the relay's own (test_webui_relay.py)."""

import dataclasses
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_relay import (  # noqa: F401 - fixtures among them
    API,
    HOME,
    HTMX,
    _helper,
    _login_as,
    _pair,
    _request_id,
    _result,
    _status,
    _token,
    _wait,
    offered,
    short_waits,
)
from omnichest3d import library_db, library_folders, share_address
from omnichest3d.config import Config
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata
from omnichest3d.webui import client_folders
from omnichest3d.webui.app import create_app

KINDS = ["open", "identify", "open_folder", "open_models", "show_file", "open_downloads", "show_print"]
NEW = {"version": "0.1.7", "platform": "windows", "kinds": KINDS}
BEFORE = {"version": "0.1.7", "platform": "windows", "kinds": KINDS[:-1]}


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config", "Prints"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        print_archive_paths=(tmp_path / "Prints",),
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config), client=(HOME, 50000)) as c:
        yield c


@pytest.fixture
def conn(config, client):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


def _print(conn, path: Path, modified="2026-09-07T10:00:00+00:00") -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b";gcode")
    job_id = library_db.upsert_print_job(
        conn, path=str(path), size_bytes=6, modified_at=modified, metadata=PrintJobMetadata()
    )
    conn.commit()
    return job_id


@pytest.fixture
def family(client, conn, config):
    """An account that is no admin's, with a computer whose helper is new
    and has the print folder, and a print in it."""
    user_id = _login_as(client, conn, "family", role="viewer")
    _, key = _pair(client, conn, user_id)
    state = {"helper": NEW, "prints": [{"root": str(config.print_archive_paths[0])}]}
    _wait(client, key, config, **state)
    job_id = _print(conn, config.print_archive_paths[0] / "FDM" / "Vases" / "rose.gcode")
    return {"user_id": user_id, "key": key, "state": state, "job": job_id}


def _press(client, job_id, headers=HTMX):
    return client.post(f"/prints/{job_id}/open-folder", data={"csrf_token": _token(client)}, headers=headers)


# --- what a helper is told ---------------------------------------------------


def test_every_accounts_computer_is_told_of_the_print_folders(client, conn, config, family):
    root = str(config.print_archive_paths[0])
    bearer = {"Authorization": f"Bearer {family['key']}"}
    helper = _helper(client)
    told = [{"root": root, "label": "Prints", "share": None}]

    assert helper.get(f"{API}/whoami", headers=bearer).json()["server"]["prints"] == told
    assert _wait(client, family["key"], config).json()["prints"] == told
    asked = helper.get(f"{API}/prints/samples", params={"root": root}, headers=bearer)
    assert asked.json() == {"root": root, "samples": [["FDM", "Vases", "rose.gcode"]]}
    for other in (str(config.stl_out_path), str(config.stl_dl_path), "/etc"):
        assert helper.get(f"{API}/prints/samples", params={"root": other}, headers=bearer).status_code == 404
    assert helper.get(f"{API}/prints/samples", params={"root": root}).status_code == 401


def test_a_print_folder_a_library_holds_is_reached_through_the_library(conn, config, tmp_path):
    """So a helper is not asked to find it, nor one inside another."""
    library, prints = config.stl_out_path, tmp_path / "Prints"
    named = (prints, library / "Sliced", prints / "Old", library, tmp_path / "stl_dl", tmp_path / "More", prints)
    several = dataclasses.replace(config, print_archive_paths=named)

    assert client_folders.print_roots(conn, several) == [prints, tmp_path / "More"]
    assert client_folders.print_roots(conn, dataclasses.replace(config, print_archive_paths=())) == []
    for file, found in (
        (prints / "Old" / "a.gcode", (prints, True)),
        (library / "Sliced" / "a.gcode", (library, False)),
        (tmp_path / "Elsewhere" / "a.gcode", (None, True)),
    ):
        assert client_folders.holding(conn, several, file) == found
    # A library set aside is one no helper has a folder for.
    conn.execute("UPDATE library_folders SET set_aside_at = '2026-01-01'")
    assert client_folders.print_roots(conn, several) == [prints, library, tmp_path / "More"]
    assert client_folders.holding(conn, several, library / "Sliced" / "a.gcode") == (library, True)


def test_a_library_inside_a_print_folder_keeps_its_files(conn, config, tmp_path):
    wide = dataclasses.replace(config, print_archive_paths=(tmp_path,))
    assert client_folders.print_roots(conn, wide) == [tmp_path]
    assert client_folders.holding(conn, wide, config.stl_out_path / "a.gcode") == (config.stl_out_path, False)
    assert client_folders.holding(conn, wide, tmp_path / "a.gcode") == (tmp_path, True)


def test_the_files_to_find_it_by_are_there_and_named_alike_everywhere(conn, config, tmp_path):
    root = config.print_archive_paths[0]
    for at, name in enumerate(["new.gcode", "old.gcode", "róse.gcode", "why?.gcode", "Dot./a.gcode", "gone.gcode"]):
        _print(conn, root / name, modified=f"2026-09-{20 - at:02d}T10:00:00+00:00")
    _print(conn, tmp_path / "Prints 2" / "other.gcode")
    (root / "gone.gcode").unlink()

    assert client_folders.print_samples(conn, root) == [["old.gcode"], ["new.gcode"], ["róse.gcode"]]
    assert client_folders.print_samples(conn, root, limit=1) == [["old.gcode"]]


def test_two_print_folders_of_one_name_go_by_their_paths(tmp_path, config, monkeypatch):
    table = tmp_path / "mountinfo"
    table.write_text("30 25 0:49 / /mnt/a rw - nfs4 192.0.2.10:/mnt/user/Software rw\n")
    monkeypatch.setattr(share_address, "_MOUNTINFO", table)
    roots = (Path("/mnt/a/Prints"), Path("/mnt/b/Prints"), Path("/mnt/b/Resin"))
    with TestClient(create_app(dataclasses.replace(config, print_archive_paths=roots)), client=(HOME, 50000)) as c:
        conn = library_db.connect(config.config_path)
        _, key = _pair(c, conn, _login_as(c, conn))
        told = _wait(c, key, config).json()["prints"]
        conn.close()
    assert [(one["label"], one["share"]) for one in told] == [
        ("/mnt/a/Prints", "smb://192.0.2.10/Software"), ("/mnt/b/Prints", None), ("Resin", None),
    ]


# --- the button --------------------------------------------------------------


def _printer_with(conn, job_id) -> int:
    """A printer that printed the file, and one nothing has the file of."""
    printer_id = library_db.add_printer(conn, "V-Core", "fdm")
    library_db.write_print_runs(
        conn,
        printer_id,
        [
            library_db.PrintRun(f"00000{n}", f"2026-09-0{n}T10:00:00+00:00", name, "completed", None, 60.0, None, None)
            for n, name in ((1, "Vases/rose.gcode"), (2, "cube.gcode"))
        ],
    )
    run = conn.execute("SELECT id FROM print_runs WHERE remote_path = 'Vases/rose.gcode'").fetchone()
    library_db.set_print_run_links(conn, [(run["id"], job_id, library_db.UNIQUE_LINK)])
    return printer_id


def test_a_print_has_the_button_once_the_account_has_a_computer(client, conn, config, family):
    """On the print's page and on its line of a printer's prints. One whose
    file is not in the print archive has none."""
    printer_id = _printer_with(conn, family["job"])
    for path in (f"/prints/{family['job']}", f"/printers/{printer_id}"):
        page = client.get(path).text
        assert page.count("Open folder</button>") == 1, path
        assert page.count(f'hx-post="/prints/{family["job"]}/open-folder"') == 1, path
    rows = client.get(f"/printers/{printer_id}/prints?shown=2", headers=HTMX).text
    assert rows.count("Open folder</button>") == 1 and rows.count('class="print-opened"') == 1

    _login_as(client, conn, "guest", role="viewer")
    for path in (f"/prints/{family['job']}", f"/printers/{printer_id}"):
        assert "Open folder" not in client.get(path).text


def test_the_file_is_shown_end_to_end(client, conn, config, family):
    queued = _press(client, family["job"])
    assert "Waiting for DESKTOP-PC&#39;s helper" in queued.text
    request_id = _request_id(queued.text)
    (job,) = _wait(client, family["key"], config, **family["state"]).json()["requests"]

    assert (job["id"], job["kind"], job["library_root"]) == (
        request_id, "show_print", str(config.print_archive_paths[0])
    )
    assert job["path"] == ["FDM", "Vases", "rose.gcode"]
    assert job["print"] == {"id": family["job"], "name": "rose.gcode"}
    assert "slicer" not in job
    _result(client, family["key"], request_id)
    done = _status(client, request_id).text
    assert "Opened the folder of rose.gcode on DESKTOP-PC." in done and "open-status-ok" in done


def test_a_print_kept_in_a_pack_goes_by_its_library(client, conn, config, family):
    job_id = _print(conn, config.stl_out_path / "Vases" / "Rose" / "rose.gcode")
    state = {"helper": NEW, "libraries": [{"root": str(config.stl_out_path)}]}
    _wait(client, family["key"], config, **state)

    _press(client, job_id)
    (job,) = _wait(client, family["key"], config, **state).json()["requests"]
    assert (job["library_root"], job["path"]) == (str(config.stl_out_path), ["Vases", "Rose", "rose.gcode"])

    _wait(client, family["key"], config, helper=NEW, libraries=[])
    assert "DESKTOP-PC&#39;s helper has no folder set for this library." in _press(client, job_id).text


def test_each_failure_has_its_sentence(client, config, family):
    for error, reason in (
        ("not_mapped", "its helper has no folder set for the one the print file is in"),
        ("not_found", "the file is not where its helper looked"),
        ("share_closed", "the share it is on is not open there, and its helper offers to open it"),
        ("launch_failed", "Explorer did not open it"),
    ):
        request_id = _request_id(_press(client, family["job"]).text)
        _wait(client, family["key"], config, **family["state"])
        _result(client, family["key"], request_id, ok=False, error=error, detail="why")
        said = _status(client, request_id).text
        assert f"DESKTOP-PC could not open the folder of rose.gcode: {reason}." in said


def test_what_cannot_be_shown_is_said_and_not_queued(client, conn, config, family, tmp_path):
    key, state, root = family["key"], family["state"], config.print_archive_paths[0]
    for helper, prints, said in (
        (BEFORE, None, "DESKTOP-PC&#39;s helper cannot do this yet. Is it up to date?"),
        (NEW, None, "DESKTOP-PC&#39;s helper has not found the print folder. Choose it in the helper&#39;s menu"),
        (NEW, [{"root": "/mnt/elsewhere"}, {"root": None}], "DESKTOP-PC&#39;s helper has not found the print folder."),
    ):
        _wait(client, key, config, helper=helper, prints=prints)
        refused = _press(client, family["job"]).text
        assert said in refused and "open-status-failed" in refused
    _wait(client, key, config, **state)
    (root / "FDM" / "Vases" / "rose.gcode").unlink()
    assert "file is missing on the server, so there is nothing to open." in _press(client, family["job"]).text
    strayed = _print(conn, tmp_path / "Elsewhere" / "a.gcode")
    assert "file is in no library and no print folder." in _press(client, strayed).text
    # A link in the folder to a file outside it is not followed out.
    linked = _print(conn, root / "linked.gcode")
    (root / "linked.gcode").unlink()
    os.symlink(tmp_path / "Elsewhere" / "a.gcode", root / "linked.gcode")
    assert "file is not inside its folder on the server." in _press(client, linked).text
    assert _press(client, 999).status_code == 404
    assert _wait(client, key, config, **state).json()["requests"] == []


def test_another_accounts_computer_is_never_asked(client, conn, config, family):
    _login_as(client, conn, "guest", role="viewer")
    assert "None of your computers has the OmniChest 3D helper running." in _press(client, family["job"]).text
    assert _wait(client, family["key"], config, **family["state"]).json()["requests"] == []


def test_it_works_without_javascript(client, family):
    page = _press(client, family["job"], headers={}).text
    assert "Waiting for DESKTOP-PC&#39;s helper" in page and f'href="/prints/{family["job"]}"' in page


# --- The Computers page ---------------------------------------------------------


def test_my_computers_says_whether_a_helper_found_the_print_folder(client, conn, config, family, tmp_path):
    key, state = family["key"], family["state"]
    assert "Print folder" not in client.get("/computers").text
    _wait(client, key, config, helper=NEW)
    assert "Print folder not found" in client.get("/computers").text
    # One from before it can only be updated, which its line already says.
    _wait(client, key, config, helper=BEFORE)
    assert "Print folder" not in client.get("/computers").text
    # Among several libraries it has a line of its own.
    models = tmp_path / "Models"
    models.mkdir()
    library_folders.add(conn, config, str(models), user_id=family["user_id"])
    _wait(client, key, config, **state)
    page = " ".join(client.get("/computers").text.split())
    assert '<li>Print folder: <span class="meta">folder set</span>' in page


@pytest.mark.parametrize(
    "role, folders, said",
    [
        ("admin", 1, "It finds the download folder and the print folder too, without asking."),
        ("viewer", 2, "It finds the print folders too, without asking."),
        ("viewer", 0, None),
    ],
)
@pytest.mark.usefixtures("offered")
def test_the_steps_say_what_a_helper_finds_by_itself(config, tmp_path, role, folders, said):
    """The steps are drawn only beside a helper this server offers, so the
    test offers one: a clean checkout has none built."""
    roots = tuple(tmp_path / f"Prints {n}" for n in range(folders))
    with TestClient(create_app(dataclasses.replace(config, print_archive_paths=roots)), client=(HOME, 50000)) as c:
        conn = library_db.connect(config.config_path)
        _login_as(c, conn, "someone", role=role)
        page = " ".join(c.get("/computers").text.split())
        conn.close()
    if said is None:
        assert "without asking" not in page
    else:
        assert said in page
