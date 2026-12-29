"""Import: a copy uploaded from the admin's computer.

The file is the request's body, its CSRF token in a header, read into
the backup folder as it arrives; a `.db` or a `.zip` of a pair, checked
as any copy is, refused and removed when it does not pass; then the same
Restore confirmation, with Discard; restored, it is kept as *Imported*.
"""

from __future__ import annotations

import io
import logging
import os
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import appdata, database_copies, database_restore, database_uploads, library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import restart, routes_admin_database
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


@pytest.fixture
def config(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon")
    reconcile_library(config)
    return config


@pytest.fixture
def client(config, monkeypatch):
    monkeypatch.setattr(restart, "schedule_restart", lambda **kwargs: None)
    with TestClient(create_app(config)) as c:
        _login_as_admin(c)
        yield c


def _token(client) -> str:
    return _csrf(client.get("/admin/database").text)


def _upload(client, body: bytes, name="backup.db", token=None):
    headers = {"X-File-Name": name}
    if token is not False:
        headers["X-CSRF-Token"] = token or _token(client)
    return client.post("/admin/database/import", content=body, headers=headers)


def _uploads(config) -> list[str]:
    if not config.backup_path.exists():
        return []
    return sorted(p.name for p in config.backup_path.iterdir() if "upload" in p.name)


def _a_copy(config, *, with_pictures=False):
    """A copy's bytes, as the admin downloaded it earlier, and the copy
    itself taken out of the backup folder."""
    made = database_copies.make_copy(config, with_pictures=with_pictures, made_by="by-hand")
    if not with_pictures:
        body = made.library_file.read_bytes()
    else:
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as zf:
            zf.write(made.library_file, "omnichest3d.db")
            zf.write(made.pictures_file, "thumbnails.db")
        body = raw.getvalue()
    import shutil

    shutil.rmtree(made.path) if made.path.is_dir() else made.path.unlink()
    return body


def test_an_uploaded_copy_opens_its_restore_and_is_kept_as_imported_when_restored(client, config):
    body = _a_copy(config)

    r = _upload(client, body, name="my backup.db")

    assert r.status_code == 200, r.text
    url = r.json()["restore"]
    page = client.get(url).text
    assert "my backup.db: library only, imported." in page
    assert "Discard the upload" in page
    restored = client.post(url, data={"thumbnails": "draw", "csrf_token": _csrf(page)})
    assert "The server is starting again on the backup" in restored.text
    imported = [copy for copy in database_copies.kept_copies(config) if copy.made_by == "imported"]
    assert len(imported) == 1 and imported[0].library_file.read_bytes() != b""
    assert _uploads(config) == []
    assert (config.database_path / database_restore.PENDING).is_file()


def test_a_zip_of_a_copy_with_its_pictures_is_a_pair(client, config):
    r = _upload(client, _a_copy(config, with_pictures=True), name="backup.zip")

    assert r.status_code == 200, r.text
    assert "The backup includes the thumbnails." in client.get(r.json()["restore"]).text


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (b"just some text", "The file is neither a database nor a zip of one."),
        (None, "A zip must hold omnichest3d.db"),
        (b"SQLite format 3\x00" + b"\0" * 200, "The file cannot be read"),
    ],
)
def test_a_file_that_is_no_copy_is_refused_and_removed(client, config, body, said):
    if body is None:  # a zip with something else in it
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as zf:
            zf.writestr("omnichest3d.db", b"SQLite format 3\x00")
            zf.writestr("../evil.sh", b"rm -rf /")
        body = raw.getvalue()

    r = _upload(client, body)

    assert r.status_code == 400
    assert said in r.json()["refused"]
    assert _uploads(config) == []
    assert not (config.backup_path.parent / "evil.sh").exists()


def test_another_program_s_database_is_refused(client, config, tmp_path):
    import sqlite3

    theirs = tmp_path / "plex.db"
    conn = sqlite3.connect(theirs)
    conn.execute("CREATE TABLE library (x)")
    conn.close()

    r = _upload(client, theirs.read_bytes())

    assert (r.status_code, r.json()["refused"]) == (400, "This is not a backup of an OmniChest 3D database.")


def test_without_the_header_token_nothing_is_written(client, config):
    missing = _upload(client, _a_copy(config), token=False)
    wrong = _upload(client, b"SQLite format 3\x00", token="not-the-token")

    assert (missing.status_code, wrong.status_code) == (403, 403)
    assert _uploads(config) == []


def test_a_file_that_would_not_fit_is_refused_before_it_is_read(client, config, monkeypatch):
    monkeypatch.setattr(database_copies, "free_in", lambda _path: 1000)

    r = _upload(client, b"SQLite format 3\x00" + b"\0" * 5000)

    assert r.status_code == 413 and r.json()["refused"].startswith("Not enough room in the backup folder")
    assert _uploads(config) == []


def test_a_zip_that_would_not_fit_unpacked_is_refused_before_a_byte_is_written(client, config, monkeypatch):
    """The room asked before the upload is read is twice its own size; a
    deflated database unpacks to many times that."""
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("omnichest3d.db", b"SQLite format 3\x00" + b"\0" * 4_999_984)
    body = raw.getvalue()
    free = appdata.DATA_FLOOR_MIN_BYTES + 3 * len(body)
    monkeypatch.setattr(database_copies, "free_in", lambda _path: free)
    written = []
    monkeypatch.setattr(database_uploads.shutil, "copyfileobj", lambda *args, **kwargs: written.append(args))

    r = _upload(client, body, name="backup.zip")

    assert (r.status_code, r.json()["refused"]) == (
        400,
        "Not enough room in the backup folder to unpack the zip: it holds 5 MB, and "
        f"{appdata.size_said(free)} is free there.",
    )
    assert written == []
    assert _uploads(config) == []


def test_while_an_upload_is_checked_the_server_answers_everyone_else(client, config, monkeypatch):
    """The check reads every page of the copy, 46 s for the live pictures:
    on the event loop, no page, poll or helper was answered meanwhile."""
    checking, release = threading.Event(), threading.Event()
    real_finish = database_uploads.finish

    def finish(folder, *rest):
        checking.set()
        assert release.wait(10)
        real_finish(folder, *rest)

    monkeypatch.setattr(database_uploads, "finish", finish)
    body, token = _a_copy(config), _token(client)
    answers: dict = {}
    upload = threading.Thread(target=lambda: answers.update(upload=_upload(client, body, token=token)))
    upload.start()
    assert checking.wait(10)

    page = threading.Thread(target=lambda: answers.update(page=client.get("/admin/database")))
    page.start()
    page.join(timeout=5)
    answered_meanwhile = not page.is_alive()
    release.set()
    page.join()
    upload.join()

    assert answered_meanwhile
    assert answers["page"].status_code == 200
    assert answers["upload"].status_code == 200, answers["upload"].text


def test_an_upload_written_in_parts_is_the_file_sent(client, config, monkeypatch):
    """Gathered and written a part at a time, off the event loop: the
    copy kept is the file, byte for byte."""
    monkeypatch.setattr(routes_admin_database, "_WRITE_EVERY", 1000)
    body = _a_copy(config)

    r = _upload(client, body)

    assert r.status_code == 200, r.text
    (folder,) = [p for p in config.backup_path.iterdir() if "upload" in p.name]
    assert (folder / "omnichest3d.db").read_bytes() == body


def test_discard_removes_the_upload(client, config):
    url = _upload(client, _a_copy(config)).json()["restore"]
    token = url.split("/")[-2]

    client.post(f"/admin/database/uploads/{token}/discard", data={"csrf_token": _token(client)})

    assert _uploads(config) == []
    assert client.get(url).status_code == 404


def _deletions(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"]


def test_discard_is_in_the_deletions_log_with_who_pressed_it(client, config, caplog):
    """Discard removed the upload with shutil.rmtree and said nothing.
    Now a line before, naming the upload, its file's name and its size,
    and who pressed it; each file it held; and a line after, all where
    the Logs page finds every deletion."""
    url = _upload(client, _a_copy(config), name="Saturday.db").json()["restore"]
    token = url.split("/")[-2]
    (folder,) = [p for p in config.backup_path.iterdir() if "upload" in p.name]

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        client.post(f"/admin/database/uploads/{token}/discard", data={"csrf_token": _token(client)})

    assert _uploads(config) == []
    said = _deletions(caplog)
    assert said[0].startswith(f"owner is deleting the upload {folder} (Saturday.db, ")
    assert said[0].endswith(" MB): Discard the upload")
    files = ("omnichest3d.db", "upload.json")
    assert set(said[1:-1]) == {f"owner is deleting {folder.name}/{name} from backups" for name in files}
    assert said[-1].startswith(f"owner deleted the upload {folder} (Saturday.db, ")


def test_a_refused_upload_is_in_the_deletions_log_with_why(client, config, caplog):
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        r = _upload(client, b"not a database at all", name="notes.txt")

    assert r.status_code == 400 and _uploads(config) == []
    said = _deletions(caplog)
    assert said[0].startswith("owner is deleting the upload ")
    assert said[0].endswith("(notes.txt, 1 MB): refused: The file is neither a database nor a zip of one.")
    assert said[-1].startswith("owner deleted the upload ")


def test_a_copy_stopped_half_way_is_in_the_deletions_log(config, caplog):
    """What a copy stopped half-way left was removed with a line only when
    it failed: now as every deletion, naming who made the copy and why."""
    import threading as _threading

    cancel = _threading.Event()
    cancel.set()
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"), pytest.raises(database_copies.CopyRefused):
        database_copies.make_copy(config, with_pictures=True, made_by="daily", cancel=cancel)

    assert list(config.backup_path.iterdir()) == []
    said = _deletions(caplog)
    going = f"the daily backup is deleting the unfinished database backup {config.backup_path}/omnichest3d-"
    assert said[0].startswith(going)
    assert said[0].endswith(" MB): Stopped before the pictures were copied: no backup was kept.")
    inside = ".partial/omnichest3d.db from backups"
    assert any(m.startswith("the daily backup is deleting omnichest3d-") and m.endswith(inside) for m in said)
    assert said[-1].startswith("the daily backup deleted the unfinished database backup ")


def test_an_upload_left_behind_goes_with_the_next_copy_but_not_one_arriving(client, config):
    url = _upload(client, _a_copy(config)).json()["restore"]
    (left,) = [p for p in config.backup_path.iterdir() if "upload" in p.name]

    database_copies.make_copy(config, with_pictures=False, made_by="by-hand")
    assert left.exists()  # written to a moment ago: it may be arriving still

    old = time.time() - 3600
    for path in [left, *left.iterdir()]:
        os.utime(path, (old, old))
    time.sleep(1.1)
    database_copies.make_copy(config, with_pictures=False, made_by="by-hand")

    assert not left.exists()
    assert client.get(url).status_code == 404


def test_a_viewer_cannot_import(client, config):
    conn = library_db.connect(config.database_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(login.text)})
    token = _csrf(client.get("/packs").text)

    r = client.post(
        "/admin/database/import",
        content=b"SQLite format 3\x00",
        headers={"X-CSRF-Token": token, "X-File-Name": "x.db"},
        follow_redirects=False,
    )

    assert r.status_code in (303, 403)
    assert _uploads(config) == []
