import errno
import html
import logging
import os
import re
import shutil

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.http_cache import versioned
from omnichest3d.execution import content_index
from omnichest3d.execution.pack_scan import scan_pack
from tests.unit.test_print_jobs import _store
from pathlib import Path
from tests.said import said_by


def _config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login_as_admin(client, display_name="owner", password="testpass123"):
    r = client.get("/setup")
    csrf = _extract_csrf(r.text)
    client.post(
        "/setup",
        data={
            "display_name": display_name,
            "password": password,
            "confirm_password": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def _login_as_viewer(client, config, display_name="viewer", password="testpass123"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, display_name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    csrf = _extract_csrf(r.text)
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


def _seed_pack(config, tmp_path, name="doomed pack", category=UNSORTED_CATEGORY_NAME, files=("model.stl",)):
    """Seeds at stl_out/<category>/<pack>, the shape
    planning/destination.py actually writes.

    Not one level flat, at stl_out/<pack>: delete_pack checks the depth,
    so a pack row here looks like a real one.
    """
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    for relative_path in files:
        (dest / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative_path).write_bytes(b"x")
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    conn.close()
    return pack_id, dest


def test_confirm_page_404_for_unknown_pack(client):
    _login_as_admin(client)
    r = client.get("/packs/999999/delete/confirm")
    assert r.status_code == 404


def test_confirm_page_shows_pack_name(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}/delete/confirm")
    assert r.status_code == 200
    assert "doomed pack" in r.text


def test_delete_pack_removes_row_and_folder(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    r = client.get(f"/packs/{pack_id}/delete/confirm")
    csrf = _extract_csrf(r.text)

    resp = client.post(f"/packs/{pack_id}/delete", data={"csrf_token": csrf}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/packs"
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, pack_id) is None
    conn.close()
    assert not dest.exists()


def test_delete_pack_lands_on_the_list_it_is_handed(client, config, tmp_path):
    """The packs with a Corrupted file, a pack opened from them and
    deleted, and the next one is a click away - not the whole library,
    the filter to set again."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}").text)

    resp = client.post(
        f"/packs/{pack_id}/delete",
        data={"csrf_token": csrf, "back": "/packs?q=corrupted%3Ayes"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/packs?q=corrupted%3Ayes"
    assert not dest.exists()


def test_delete_pack_lands_on_no_other_site(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}").text)

    resp = client.post(
        f"/packs/{pack_id}/delete", data={"csrf_token": csrf, "back": "//evil.example/packs"}, follow_redirects=False
    )

    assert resp.headers["location"] == "/packs"


def test_the_confirmation_carries_the_list_to_land_on(client, config, tmp_path):
    """Drawn as the whole library, marked for base.html to point at the
    list the pack page was reached from, as it points "« Back to packs"."""
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    for headers in ({"HX-Request": "true"}, {}):
        page = client.get(f"/packs/{pack_id}/delete/confirm", headers=headers).text
        assert '<input type="hidden" name="back" value="/packs" data-back-to-list>' in page
    assert "input[data-back-to-list]" in client.get(f"/packs/{pack_id}").text


def test_delete_pack_routes_403_for_viewer(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    _login_as_viewer(client, config)

    assert client.get(f"/packs/{pack_id}/delete/confirm").status_code == 403
    assert client.post(f"/packs/{pack_id}/delete", data={"csrf_token": "x"}).status_code == 403


# --- the containment guard ---
#
# Delete Pack rmtree'd whatever path the database handed it, and deleted
# the row BEFORE trying. Both halves matter: without the ordering fix, a
# refusal still leaves the library short a row, and reconcile then
# re-adopts the surviving folder as a brand-new pack with none of its
# marks, printed status or print technology.


def _repoint(config, pack_id, path):
    """Put a path in the row that planning/destination.py would never
    write - a situation that can arise without anyone doing anything
    wrong."""
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE packs SET stl_out_path = ? WHERE id = ?", (str(path), pack_id))
    conn.commit()
    conn.close()


def _try_delete(client, pack_id):
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}").text)
    return client.post(f"/packs/{pack_id}/delete", data={"csrf_token": csrf}, follow_redirects=False)


def _still_there(config, pack_id):
    conn = library_db.connect(config.config_path)
    pack = library_db.get_pack(conn, pack_id)
    conn.close()
    return pack is not None


@pytest.mark.parametrize(
    "relative_to_tmp, what",
    [
        ("stl_out", "the library root itself"),
        (f"stl_out/{UNSORTED_CATEGORY_NAME}", "a category folder - one click, the whole library"),
        ("", "the parent holding every share, which item #3 actually produced"),
        ("stl_dl", "a different share entirely"),
    ],
)
def test_delete_refuses_a_path_that_is_not_a_pack_folder(client, config, tmp_path, relative_to_tmp, what):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    (tmp_path / "stl_dl").mkdir(exist_ok=True)
    target = tmp_path / relative_to_tmp if relative_to_tmp else tmp_path
    _repoint(config, pack_id, target)

    resp = _try_delete(client, pack_id)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/packs/{pack_id}" and "error" in said_by(resp)
    assert target.exists(), f"deleted {what}"
    # The row survives too - that is the ordering half of the fix.
    assert _still_there(config, pack_id)
    assert dest.exists()


def test_the_refusal_is_shown_on_the_pack_page(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    _repoint(config, pack_id, tmp_path / "stl_out")

    page = client.get(_try_delete(client, pack_id).headers["location"])

    assert page.status_code == 200
    assert 'class="error"' in page.text
    assert "refusing to delete" in page.text


def test_delete_refuses_a_symlink_that_points_out_of_the_library(client, config, tmp_path):
    """ensure_within resolves both sides, so what is checked is where the
    path LANDS, not how it is spelled."""
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    outside = tmp_path / "somewhere-else"
    outside.mkdir()
    (outside / "keep.stl").write_bytes(b"x")
    link = tmp_path / "stl_out" / UNSORTED_CATEGORY_NAME / "looks-like-a-pack"
    link.symlink_to(outside, target_is_directory=True)
    _repoint(config, pack_id, link)

    resp = _try_delete(client, pack_id)

    assert resp.headers["location"] == f"/packs/{pack_id}" and "error" in said_by(resp)
    assert (outside / "keep.stl").exists()
    assert _still_there(config, pack_id)


def test_delete_pack_deletes_again_what_the_share_showed_after_the_first(client, config, tmp_path, monkeypatch):
    """A folder of a hundred files deleted from an Unraid share left ten,
    gone only on a second delete."""
    from tests.unit.test_share_copies import SecondDisk

    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("model.stl", "Supported/model.stl"))
    disk = SecondDisk(monkeypatch)
    disk.hold(dest / "model.stl")
    disk.hold(dest / "Supported/model.stl")

    resp = _try_delete(client, pack_id)

    assert "error" not in resp.headers["location"]
    assert not dest.exists()
    assert not _still_there(config, pack_id)


def test_a_removal_that_leaves_the_folder_behind_does_not_delete_the_row(client, config, tmp_path, monkeypatch):
    """The loudest failure against the old code, which deleted the row
    first and passed ignore_errors=True - so a removal that did nothing
    at all was indistinguishable from one that worked."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    monkeypatch.setattr("omnichest3d.deletions.shutil.rmtree", lambda *a, **kw: None)

    resp = _try_delete(client, pack_id)

    assert resp.headers["location"] == f"/packs/{pack_id}" and "error" in said_by(resp)
    assert dest.exists()
    assert _still_there(config, pack_id)
    page = client.get(resp.headers["location"]).text
    assert "still on disk" in page
    assert "nothing was removed" not in page


# --- what the removal proved ---
#
# "Is it gone?" was Path.exists(), which on Python 3.14 is os.path.exists
# and answers False for ANY stat failure - so a folder the tool could not
# look at read as deleted, and its row went with every file still on
# disk. And rmtree(ignore_errors=True) carries on past a failure, so one
# stuck file left the rest deleted while the page said nothing had been
# removed. A pack that is not gone stays, re-synced to what is left, and
# the page says what stopped it.


def _models(config, pack_id):
    conn = library_db.connect(config.config_path)
    try:
        return sorted(row["relative_path"] for row in library_db.list_models(conn, pack_id))
    finally:
        conn.close()


def _indexed(config, pack_id):
    conn = library_db.connect(config.config_path)
    try:
        return sorted(library_db.pack_file_stamps(conn, pack_id))
    finally:
        conn.close()


def _index(config, pack_id, dest):
    conn = library_db.connect(config.config_path)
    try:
        content_index.index_pack(conn, pack_id, dest)
    finally:
        conn.close()


def _denied(path):
    return PermissionError(errno.EACCES, "Permission denied", os.fspath(path))


def test_a_folder_that_cannot_be_looked_at_is_not_read_as_deleted(client, config, tmp_path, monkeypatch, caplog):
    """The shape of a pack under a category folder the server may not
    search: rmtree cannot even start, and stat-ing the folder afterwards
    is refused rather than answered. Refused only once the removal has
    begun, so the containment guard in front of it still resolves."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    refused: set[str] = set()
    real_lstat, real_stat, real_scandir = os.lstat, os.stat, os.scandir

    def lstat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in refused:
            raise _denied(path)
        return real_lstat(path, *args, **kwargs)

    def stat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in refused:
            raise _denied(path)
        return real_stat(path, *args, **kwargs)

    def scandir(path="."):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in refused:
            raise _denied(path)
        return real_scandir(path)

    def rmtree(path, **kwargs):
        refused.add(os.fspath(path))
        if "onexc" in kwargs:
            kwargs["onexc"](os.lstat, os.fspath(path), _denied(path))

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr("omnichest3d.deletions.shutil.rmtree", rmtree)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        resp = _try_delete(client, pack_id)

    message = said_by(resp)["error"]
    assert resp.headers["location"] == f"/packs/{pack_id}" and "error" in said_by(resp)
    assert "was not deleted" in message
    assert "Its folder could not be removed: permission denied" in message
    assert "permission denied" in message
    assert "Tools -> New Permissions" in message
    monkeypatch.undo()
    assert _still_there(config, pack_id)
    assert _models(config, pack_id) == ["model.stl"]
    assert (dest / "model.stl").exists()
    assert any("cannot delete" in record.getMessage() for record in caplog.records)
    assert client.app.state.library_lock.holder is None


def _stuck(monkeypatch, name):
    """Make every unlink of a file called `name` fail as a permission
    refusal - through the real rmtree, which unlinks by name beside a
    directory fd."""
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == name:
            raise _denied(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)


def test_a_partial_removal_keeps_the_pack_with_what_is_left(client, config, tmp_path, monkeypatch, caplog):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("a.stl", "b.stl", "sub/stuck.stl"))
    _index(config, pack_id, dest)
    _stuck(monkeypatch, "stuck.stl")

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        resp = _try_delete(client, pack_id)

    message = said_by(resp)["error"]
    assert resp.headers["location"] == f"/packs/{pack_id}" and "error" in said_by(resp)
    assert "only partly deleted" in message
    # The stuck file, not the two folders it kept from being empty.
    assert "sub/stuck.stl could not be removed: permission denied" in message
    assert "2 models were removed from the library, 1 remains" in message
    assert "nothing was removed" not in message
    assert _still_there(config, pack_id)
    assert _models(config, pack_id) == ["sub/stuck.stl"]
    assert _indexed(config, pack_id) == ["sub/stuck.stl"]
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*")) == ["sub", "sub/stuck.stl"]
    assert any("sub/stuck.stl" in record.getMessage() for record in caplog.records)
    assert client.app.state.library_lock.holder is None


def test_deleting_again_finishes_a_partial_removal(client, config, tmp_path, monkeypatch):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("a.stl", "sub/stuck.stl"))
    _stuck(monkeypatch, "stuck.stl")
    _try_delete(client, pack_id)
    monkeypatch.undo()

    resp = _try_delete(client, pack_id)

    assert resp.headers["location"] == "/packs"
    assert not dest.exists()
    assert not _still_there(config, pack_id)


def test_a_pack_whose_folder_has_already_gone_is_deleted(client, config, tmp_path):
    """The one way to drop the row of a pack reconcile reported as
    vanished - an absent folder is the one answer that is proof."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    shutil.rmtree(dest)

    resp = _try_delete(client, pack_id)

    assert resp.headers["location"] == "/packs"
    assert not _still_there(config, pack_id)


# --- the library lock ---


def test_delete_is_refused_while_the_library_is_being_walked(client, config, tmp_path):
    """The rmtree is the one of the four movers that cannot be rolled
    back, so being refused rather than racing matters most here."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/delete/confirm").text)
    client.app.state.library_lock.take("reconcile")

    r = client.post(f"/packs/{pack_id}/delete", data={"csrf_token": csrf}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == f"/packs/{pack_id}" and "error" in said_by(r)
    assert "reconcile" in said_by(r).get("error", "")
    assert dest.is_dir()
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, pack_id) is not None
    conn.close()


def test_delete_holds_the_library_and_gives_it_back(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/delete/confirm").text)

    client.post(f"/packs/{pack_id}/delete", data={"csrf_token": csrf}, follow_redirects=False)

    assert not dest.exists()
    assert client.app.state.library_lock.holder is None


def test_a_refused_delete_still_gives_the_library_back(client, config, tmp_path):
    """Released in a finally: a containment refusal must not leave the
    library locked for the life of the process."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/delete/confirm").text)
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE packs SET stl_out_path = ? WHERE id = ?", (str(tmp_path / "elsewhere"), pack_id))
    conn.commit()
    conn.close()

    r = client.post(f"/packs/{pack_id}/delete", data={"csrf_token": csrf}, follow_redirects=False)

    assert "not contained under its library" in said_by(r).get("error", "")
    assert dest.is_dir()
    assert client.app.state.library_lock.holder is None


def test_a_rename_is_refused_while_the_library_is_being_walked(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/rename").text)
    client.app.state.library_lock.take("a run")

    r = client.post(
        f"/packs/{pack_id}/rename",
        data={"csrf_token": csrf, "new_name": "renamed pack"},
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert "a run" in said_by(r).get("error", "")
    assert dest.is_dir()
    assert not (dest.parent / "renamed pack").exists()


def test_a_rename_holds_the_library_and_gives_it_back(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/rename").text)

    client.post(
        f"/packs/{pack_id}/rename",
        data={"csrf_token": csrf, "new_name": "renamed pack"},
        follow_redirects=False,
    )

    assert (dest.parent / "renamed pack").is_dir()
    assert client.app.state.library_lock.holder is None


# --- the deletions log (omnichest3d/deletions.py) ---
#
# Every attempt ends with one line in `omnichest3d.deletions`, whatever
# the outcome: one that stopped part-way has still removed files, and a
# refusal is why a pack is still there. A removal writes one as it starts,
# too.

DELETIONS = "omnichest3d.deletions"


def _logged(caplog):
    return [(record.levelname, record.getMessage()) for record in caplog.records if record.name == DELETIONS]


def test_a_delete_is_logged_with_who_and_what(client, config, tmp_path, caplog):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("a.stl", "b.stl"))

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _try_delete(client, pack_id)

    # Each file by its path inside the pack, before any goes.
    assert _logged(caplog) == [
        ("INFO", f"owner is deleting the pack “doomed pack” (pack {pack_id}, {dest}): 2 models"),
        ("INFO", "owner is deleting a.stl from doomed pack"),
        ("INFO", "owner is deleting b.stl from doomed pack"),
        ("INFO", f"owner deleted the pack “doomed pack” (pack {pack_id}, {dest}): 2 models"),
    ]


def test_a_delete_is_logged_before_the_folder_goes(client, config, tmp_path, monkeypatch, caplog):
    """A kill part-way through a large folder still leaves a line saying
    who was removing it."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("a.stl", "b.stl"))
    seen = []
    real_rmtree = shutil.rmtree

    def rmtree(path, **kwargs):
        seen.append(_logged(caplog))
        return real_rmtree(path, **kwargs)

    monkeypatch.setattr("omnichest3d.deletions.shutil.rmtree", rmtree)
    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _try_delete(client, pack_id)

    assert seen == [
        [
            ("INFO", f"owner is deleting the pack “doomed pack” (pack {pack_id}, {dest}): 2 models"),
            ("INFO", "owner is deleting a.stl from doomed pack"),
            ("INFO", "owner is deleting b.stl from doomed pack"),
        ]
    ]
    assert not dest.exists()


def test_a_partial_delete_is_logged_as_a_warning_saying_what_is_left(client, config, tmp_path, monkeypatch, caplog):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("a.stl", "sub/stuck.stl"))
    _stuck(monkeypatch, "stuck.stl")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _try_delete(client, pack_id)

    [(_, deleting), _a, _stuck_one, (level, message)] = _logged(caplog)
    assert deleting == f"owner is deleting the pack “doomed pack” (pack {pack_id}, {dest}): 2 models"
    assert level == "WARNING"
    # What stopped it first, then what the pack holds now.
    assert message.startswith(
        f"owner could not delete the pack “doomed pack” (pack {pack_id}, {dest}): sub/stuck.stl: permission denied"
    )
    assert message.endswith("; 1 model removed, 1 left")


def test_a_refused_delete_is_logged_with_the_reason(client, config, tmp_path, caplog):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    _repoint(config, pack_id, tmp_path / "stl_out")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _try_delete(client, pack_id)
        client.app.state.library_lock.take("reconcile")
        _try_delete(client, pack_id)

    [(first_level, refused), (second_level, busy)] = _logged(caplog)
    assert (first_level, second_level) == ("WARNING", "WARNING")
    assert refused.startswith("owner could not delete the pack “doomed pack”")
    assert "refusing to delete" in refused
    assert busy.endswith("the library was busy (reconcile)")


# --- the confirmation ---
#
# What the delete takes with it, read back before anything goes. The
# pack page opens it in a pop-up (base.html, data-fetch-modal), which
# fetches this route with HX-Request and gets the fragment alone; the
# browser half is tests/browser/test_delete_pack.py.


def _text(page_html: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())


def test_the_confirmation_says_what_the_delete_takes_with_it(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path, name="Dragon Pack", files=("a.stl", "sub/b.stl"))
    conn = library_db.connect(config.config_path)
    first, second = (m["id"] for m in library_db.list_models(conn, pack_id))
    owner = library_db.get_user_id_by_name(conn, "owner")
    kid = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_mark(conn, owner, "favorite", pack_id=pack_id)
    library_db.add_mark(conn, owner, "favorite", model_id=first)  # the same person again
    library_db.add_mark(conn, kid, "favorite", model_id=second)
    library_db.add_mark(conn, kid, "wishlist", pack_id=pack_id)
    for name in ("fantasy", "dragons"):
        library_db.add_tag_to_packs(conn, [pack_id], name, user_id=owner)
    job = _store(conn)
    plate = library_db.list_print_job_objects(conn, job)[0]["id"]
    library_db.set_print_job_object_link(conn, plate, model_id=first, pack_id=pack_id, link_state="unique")
    conn.close()

    page = client.get(f"/packs/{pack_id}/delete/confirm").text
    text = _text(page)

    assert "Delete “Dragon Pack”?" in text
    assert "permanently deletes its folder on disk" in text
    assert f"Folder {UNSORTED_CATEGORY_NAME}/Dragon Pack" in text
    assert "Models 2 (2 B)" in text
    assert "Tags dragons, fantasy" in text
    assert "Marks Favorited by 2 people, wishlisted by 1 person" in text
    assert "Prints 1 print job loses its link to it" in text
    assert f'action="/packs/{pack_id}/delete"' in page
    assert 'name="csrf_token"' in page


def test_the_confirmation_of_a_pack_nobody_touched_says_none(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    text = _text(client.get(f"/packs/{pack_id}/delete/confirm").text)

    assert "Tags none" in text
    assert "Marks none" in text
    assert "Prints none" in text


def test_the_confirmation_says_what_is_set_on_the_packs_models(client, config, tmp_path):
    """As the file and folder pop-ups say it: a printed status, a
    printer and a turn go with the models."""
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path, name="Set Pack", files=("a.stl", "b.stl", "c.stl"))
    conn = library_db.connect(config.config_path)
    first, second, _third = (m["id"] for m in library_db.list_models(conn, pack_id))
    printer = library_db.add_printer(conn, "Bench", "fdm")
    with conn:
        conn.execute("UPDATE models SET printed_status = 'successful' WHERE id IN (?, ?)", (first, second))
        conn.execute(
            "UPDATE models SET printer_id = ?, orientation = '0,-1,0,1,0,0,0,0,1' WHERE id = ?", (printer, first)
        )
    conn.close()

    text = _text(client.get(f"/packs/{pack_id}/delete/confirm").text)

    assert "Marks none Set on its models A printed status on 2, a printer on 1, a turn on 1 Prints none" in text


def test_the_confirmation_shows_the_packs_picture(client, config, tmp_path):
    """Every delete's pop-up shows what goes: Delete pack's, its cover,
    as large as the pop-up allows."""
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path, name="Cover Pack", files=("a.stl", "hero.png"))
    conn = library_db.connect(config.config_path)
    library_db.set_pack_cover(conn, pack_id, "hero.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"png")
    drawn = library_db.get_pack_cover_generated_at(conn, pack_id)
    conn.close()

    fragment = client.get(f"/packs/{pack_id}/delete/confirm", headers={"HX-Request": "true"}).text

    picture = fragment.split('<figure class="delete-picture">', 1)[1].split("</figure>", 1)[0]
    assert f'<img src="{versioned(f"/packs/{pack_id}/cover", drawn)}" alt="Cover Pack">' in picture
    assert fragment.index("delete-picture") < fragment.index("delete-summary")


def test_the_confirmation_of_a_pack_with_no_picture_draws_none(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    fragment = client.get(f"/packs/{pack_id}/delete/confirm", headers={"HX-Request": "true"}).text

    assert "delete-picture" not in fragment and "<img" not in fragment


def test_the_pop_up_is_answered_with_the_fragment_alone(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    fragment = client.get(f"/packs/{pack_id}/delete/confirm", headers={"HX-Request": "true"}).text

    assert "<html" not in fragment.lower()
    assert 'class="delete-summary"' in fragment
    assert f'action="/packs/{pack_id}/delete"' in fragment
    assert "data-modal-dismiss" in fragment  # Cancel closes the pop-up


def test_the_pack_pages_delete_button_opens_the_pop_up(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    page = client.get(f"/packs/{pack_id}").text

    assert f'href="/packs/{pack_id}/delete/confirm"' in page  # still the page without JavaScript
    assert 'data-fetch-modal="Delete “doomed pack”?"' in page


def test_the_confirmation_of_a_pack_whose_folder_went_says_so(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    shutil.rmtree(dest)

    text = _text(client.get(f"/packs/{pack_id}/delete/confirm").text)

    assert "Its folder is already missing from disk, so this only removes the pack from the library." in text
