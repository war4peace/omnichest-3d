"""Files dated in the future: the Extensions and dates step lists them
from the content index and sets each to the newest date its pack already
has, its folders dated ahead with it, and the index keeps the date it is
set to.

Live: 1,985 files and a folder in 7 packs, 1,845 of them in Models'
*Automatons and Northern Knights*, dated 2029 to 2106; *Karate Kit*'s
four files all dated 2097-12-31; 37 dated 6666. Every one belongs to
another user than the tool's, so the share gives them today's date. Here
in small."""

from __future__ import annotations

import errno
import io
import os
import struct
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import future_dates, lost_extensions, wrong_extensions
from omnichest3d.execution.cleanup import cleanup_library
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB = 1
KID = "Movies and TV/Karate Kit"
TMNT = "Movies and TV/TMNT"


def _at(*when) -> float:
    return datetime(*when, tzinfo=timezone.utc).timestamp()


AHEAD = _at(2097, 12, 31)
FURTHER = _at(2106, 10, 21)
NEWEST = _at(2021, 5, 4, 12)
OLDER = _at(2019, 3, 1)
FOLDER_TOUCHED = _at(2024, 8, 1)


def _stl(seed: int) -> bytes:
    body = bytes((seed + i) % 251 for i in range(100))
    return b"exported".ljust(80, b"\0") + struct.pack("<I", 2) + body


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


def _write(path, data: bytes, when: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (when, when))


def _date(path, when: float) -> None:
    os.utime(path, (when, when))


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    kid = root / KID
    _write(kid / "Miyagi.stl", _stl(1), NEWEST)
    _write(kid / "bonsai/tree.stl", _stl(2), AHEAD)
    _write(kid / "bonsai/pot.stl", _stl(3), OLDER)
    # A folder touched after every file in it: its date is when it was
    # last changed, not how old the pack is.
    _write(kid / "extras/readme.txt", b"wax on", OLDER)
    _date(kid / "extras", FOLDER_TOUCHED)
    _date(kid / "bonsai", AHEAD)
    _date(kid, AHEAD)
    tmnt = root / TMNT
    _write(tmnt / "Leo.stl", _stl(4), AHEAD)
    _write(tmnt / "Raph.stl", _stl(5), FURTHER)
    # Within the day's tolerance: the clocks of two machines.
    _write(root / "Holiday/Bauble/bauble.stl", _stl(6), time.time() + 3600)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _listed(conn, folder):
    return [(d.pack, d.relative_path, d.dated[:10], d.set_to[:10]) for d in future_dates.listed(conn, folder).found]


def _accepted(conn, name: str) -> str:
    return conn.execute("SELECT accepted_at FROM packs WHERE display_name = ?", (name,)).fetchone()[0]


def _fingerprint(conn, folder) -> str:
    return wrong_extensions.fingerprint_of(
        lost_extensions.lost_extensions(conn, folder),
        wrong_extensions.listed(conn, folder),
        future_dates.listed(conn, folder),
    )


def _button(conn, folder) -> str:
    return wrong_extensions.button_of(
        lost_extensions.lost_extensions(conn, folder),
        wrong_extensions.listed(conn, folder),
        future_dates.listed(conn, folder),
    )


def _indexed(conn, root, pack: str, relative_path: str) -> bool:
    size, mtime = conn.execute(
        "SELECT f.size_bytes, f.mtime_ns FROM pack_files f JOIN packs p ON p.id = f.pack_id "
        "WHERE p.display_name = ? AND f.relative_path = ?",
        (pack.rsplit("/", 1)[-1], relative_path),
    ).fetchone()
    return library_db.as_indexed(os.lstat(root / pack / relative_path), size, mtime)


# --- the list --------------------------------------------------------------------------


def test_the_index_lists_each_file_dated_ahead_with_the_newest_date_of_its_pack(library):
    _config_, conn, folder, _root = library
    # Its own folder dated ahead: reconcile took the moment it adopted it.
    tmnt_came = _accepted(conn, "TMNT")[:10]

    assert _listed(conn, folder) == [
        # The newest of its pack's files, not the folder touched since.
        ("Karate Kit", "bonsai/tree.stl", "2097-12-31", "2021-05-04"),
        # Every file of the pack ahead: the day it came into the library.
        ("TMNT", "Leo.stl", "2097-12-31", tmnt_came),
        ("TMNT", "Raph.stl", "2106-10-21", tmnt_came),
    ]


def test_a_file_dated_past_what_the_index_keeps_is_listed_and_set_back(library, client):
    """One library held files dated 6666: the index keeps the latest
    date it can, so the file is still dated in the future."""
    config, conn, folder, root = library
    _write(root / KID / "far.stl", _stl(7), 0)
    os.utime(root / KID / "far.stl", ns=(148_204_965_966 * 10**9,) * 2)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)

    assert ("Karate Kit", "far.stl", "2262-04-11", "2021-05-04") in _listed(conn, folder)
    page = _text(client.get(f"/admin/libraries/{STL_LIB}/extensions"))
    assert "<td><code>far.stl</code></td> <td>After 2262</td>" in page

    wrong_extensions.correct_them(config, STL_LIB, _fingerprint(conn, folder), who="owner")

    assert os.lstat(root / KID / "far.stl").st_mtime == NEWEST and _indexed(conn, root, KID, "far.stl")


def test_a_pack_marked_gone_is_left_out(library):
    _config_, conn, folder, _root = library
    with conn:
        conn.execute("UPDATE packs SET missing_since = '2026-11-22T00:00:00+00:00' WHERE display_name = 'TMNT'")

    assert [row[0] for row in _listed(conn, folder)] == ["Karate Kit"]


def test_the_list_is_read_through_its_own_index_from_schema_75(library):
    _config_, conn, folder, _root = library
    with conn:
        conn.execute("DROP INDEX idx_pack_files_mtime")
        conn.execute("PRAGMA user_version = 74")
    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM pack_files WHERE mtime_ns > ?", (future_dates.cutoff_ns(),)
    ).fetchall()
    assert any("idx_pack_files_mtime" in row[-1] for row in plan)
    assert len(_listed(conn, folder)) == 3


# --- the press --------------------------------------------------------------------------


def test_the_press_sets_them_back_and_the_index_keeps_the_dates(library):
    config, conn, folder, root = library
    tmnt_came = _accepted(conn, "TMNT")
    assert _button(conn, folder) == "Correct the dates"

    result = wrong_extensions.correct_them(config, STL_LIB, _fingerprint(conn, folder), who="owner")

    assert result.finished and not result.kept
    assert result.summary() == "Set 3 files and 2 folders dated in the future to the newest date already in their pack."
    assert os.lstat(root / KID / "bonsai/tree.stl").st_mtime == NEWEST
    assert os.lstat(root / KID / "bonsai").st_mtime == NEWEST and os.lstat(root / KID).st_mtime == NEWEST
    assert os.lstat(root / KID / "extras").st_mtime == FOLDER_TOUCHED
    leo = datetime.fromtimestamp(os.lstat(root / TMNT / "Leo.stl").st_mtime, tz=timezone.utc)
    assert leo == datetime.fromisoformat(tmnt_came)
    # A file of the index whose date moved without its row would be read
    # whole again, or refused by every removal as changed.
    assert all(
        _indexed(conn, root, pack, path)
        for pack, path in ((KID, "bonsai/tree.stl"), (TMNT, "Leo.stl"), (TMNT, "Raph.stl"))
    )
    # Its own folder was dated ahead: the pack came into the library the
    # day it now says.
    assert _accepted(conn, "Karate Kit") == future_dates.said(int(NEWEST * 1e9))
    assert _listed(conn, folder) == []


def _owned_by_another(monkeypatch, *below):
    """The share as live's is: it squashes the tool's user, so a chosen
    date is refused for a file or folder another owns - EPERM - while
    today's date, which write access allows, is not."""
    real = os.utime

    def utime(path, times=None, *, ns=None, follow_symlinks=True):
        if (ns is not None or times is not None) and any(str(path).startswith(str(b)) for b in below):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        if ns is not None:
            return real(path, ns=ns, follow_symlinks=follow_symlinks)
        return real(path, times, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "utime", utime)


def test_a_date_the_share_lets_only_the_owner_choose_is_set_to_today(library, monkeypatch):
    config, conn, folder, root = library
    came = _accepted(conn, "Karate Kit")
    fingerprint = _fingerprint(conn, folder)
    _owned_by_another(monkeypatch, root / TMNT, root / KID)
    started = time.time()

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert result.finished and not result.kept
    assert result.dates.today == 5
    assert result.summary() == (
        "Set 3 files and 2 folders dated in the future to today: the share lets only their owner choose another date."
    )
    for path in (TMNT + "/Leo.stl", KID + "/bonsai/tree.stl", KID):
        assert started - 1 <= os.lstat(root / path).st_mtime <= time.time() + 1, path
    assert _indexed(conn, root, TMNT, "Leo.stl") and _indexed(conn, root, KID, "bonsai/tree.stl")
    # Its own folder given today's date: the pack keeps the moment it was
    # adopted at, nearer the truth than today.
    assert _accepted(conn, "Karate Kit") == came
    assert _listed(conn, folder) == []


def test_some_given_the_chosen_date_and_some_today_are_said_apart(library, monkeypatch):
    config, conn, folder, root = library
    fingerprint = _fingerprint(conn, folder)
    _owned_by_another(monkeypatch, root / TMNT)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert result.summary() == (
        "Set 3 files and 2 folders dated in the future: 3 to the newest date already in their pack, and 2 to today, "
        "since the share lets only their owner choose another date."
    )
    assert os.lstat(root / KID / "bonsai/tree.stl").st_mtime == NEWEST


def test_a_file_changed_since_the_page_was_drawn_keeps_its_date(library):
    config, conn, folder, root = library
    fingerprint = _fingerprint(conn, folder)
    _date(root / TMNT / "Leo.stl", _at(2052, 8, 12))

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert "Left 1 file as it was: TMNT/Leo.stl: it changed since the page was drawn." in result.summary()
    assert os.lstat(root / TMNT / "Leo.stl").st_mtime == _at(2052, 8, 12)
    assert len(result.dates.files) == 2


def test_a_list_changed_since_the_page_was_drawn_is_refused(library):
    config, _conn_, _folder, root = library

    with pytest.raises(lost_extensions.AddRefused, match="The library has changed since the page was drawn"):
        wrong_extensions.correct_them(config, STL_LIB, "an old page", who="owner")

    assert os.lstat(root / KID / "bonsai/tree.stl").st_mtime == AHEAD


def test_a_file_dated_ahead_with_the_wrong_extension_gets_both(library):
    config, conn, folder, root = library
    _write(root / TMNT / "poster.stl", _png(), AHEAD)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    assert [(w.old, w.new_name) for w in wrong_extensions.listed(conn, folder).found] == [("poster.stl", "poster.png")]
    assert _button(conn, folder) == "Correct them"

    result = wrong_extensions.correct_them(config, STL_LIB, _fingerprint(conn, folder), who="owner")

    assert not result.kept, result.summary()
    assert result.changed == [("TMNT/poster.stl", "poster.png")]
    assert not (root / TMNT / "poster.stl").exists()
    assert os.lstat(root / TMNT / "poster.png").st_mtime == os.lstat(root / TMNT / "Leo.stl").st_mtime


def test_a_stop_between_packs_keeps_what_was_done(library):
    config, conn, folder, root = library
    cancel = __import__("threading").Event()
    seen: list[int] = []

    def progress(result):
        seen.append(result.visited)
        if result.visited == 1:
            cancel.set()

    result = wrong_extensions.correct_them(
        config, STL_LIB, _fingerprint(conn, folder), who="owner", cancel=cancel, on_progress=progress
    )

    assert not result.finished
    assert "Stopped after 1 of 3; Correct the dates again finishes it." in result.summary()
    assert os.lstat(root / KID / "bonsai/tree.stl").st_mtime == NEWEST
    assert os.lstat(root / TMNT / "Leo.stl").st_mtime == AHEAD


# --- the page ---------------------------------------------------------------------------


@pytest.fixture
def client(library):
    config, conn, _folder, _root = library
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(page)})
        yield c


def _csrf(html):
    return html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def _text(response) -> str:
    return " ".join(response.text.split())


def _wait(runner, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def test_the_step_lists_them_and_its_press_sets_them_back(client, library):
    page = client.get(f"/admin/libraries/{STL_LIB}/extensions")

    text = _text(page)
    assert "<h2>Clean up “stl_lib”</h2>" in text
    assert "<p>3 files dated in the future, in 2 packs.</p>" in text
    assert "<h3>Files dated in the future (3)</h3>" in text
    assert (
        '<td><code>bonsai/tree.stl</code></td> '
        '<td><time datetime="2097-12-31T00:00:00+00:00" data-date>2097-12-31</time></td> '
        '<td><time datetime="2021-05-04T12:00:00+00:00" data-date>2021-05-04</time></td>'
    ) in text
    assert 'title="Sets the dates of what is listed below, and nothing else.">Correct the dates</button>' in text
    import_page = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
    row = import_page.split(f'id="check-about-{STL_LIB}-extensions"', 1)[1].split("</td>", 1)[1]
    row = row.split("</tr>")[0]
    assert "3 files dated in the future, in 2 packs" in row and "Review them" in row

    client.post(
        f"/admin/libraries/{STL_LIB}/extensions",
        data={
            "csrf_token": _csrf(page.text),
            "fingerprint": page.text.split('name="fingerprint" value="', 1)[1].split('"', 1)[0],
        },
    )

    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    done = _text(client.get(f"/admin/libraries/{STL_LIB}/extensions"))
    assert "Set 3 files and 2 folders dated in the future to the newest date already in their pack." in done
    assert (
        "No file in this library is without its extension, has the wrong one, or is dated in the future." in done
    )


# --- the terminal's pass ---------------------------------------------------------------


def test_the_cleanup_command_gives_today_where_the_share_refuses_the_date(library, monkeypatch):
    config, conn, _folder, root = library
    _owned_by_another(monkeypatch, root / TMNT)
    started = time.time()

    result = cleanup_library(config, dry_run=False)

    assert {name: stamps.today for name, stamps in result.retimed} == {"Karate Kit": 0, "TMNT": 2}
    assert started - 1 <= os.lstat(root / TMNT / "Leo.stl").st_mtime <= time.time() + 1
    assert _indexed(conn, root, TMNT, "Leo.stl")


def test_today_s_date_is_the_link_s_never_the_file_s_it_points_at(tmp_path, monkeypatch):
    """On a share refusing a chosen date, the fallback set today's date
    on what a link points at, which may be outside the library, and left
    the link dated ahead."""
    outside = tmp_path / "outside.txt"
    _write(outside, b"not the library's", OLDER)
    link = tmp_path / "Pack" / "link.txt"
    link.parent.mkdir()
    link.symlink_to(outside)
    os.utime(link, (AHEAD, AHEAD), follow_symlinks=False)
    _owned_by_another(monkeypatch, tmp_path)
    started = time.time()

    assert future_dates.set_date(link, int(NEWEST * 1e9)) is True

    assert os.lstat(outside).st_mtime == OLDER
    assert started - 1 <= os.lstat(link).st_mtime <= time.time() + 1


def test_the_cleanup_command_leaves_a_link_out(library, monkeypatch, tmp_path):
    """As the step does: a link in a pack, dated ahead, is neither
    counted nor dated, and the file it points at is not touched."""
    config, conn, _folder, root = library
    outside = tmp_path / "outside.txt"
    _write(outside, b"not the library's", OLDER)
    link = root / TMNT / "link.txt"
    link.symlink_to(outside)
    os.utime(link, (AHEAD, AHEAD), follow_symlinks=False)
    _owned_by_another(monkeypatch, root / TMNT)

    result = cleanup_library(config, dry_run=False)

    assert {name: stamps.entries_corrected for name, stamps in result.retimed}["TMNT"] == 2
    assert os.lstat(outside).st_mtime == OLDER
    assert os.lstat(link).st_mtime == AHEAD


def test_the_cleanup_command_takes_the_same_date_and_keeps_the_index_in_step(library):
    config, conn, _folder, root = library
    # A preview the tool drew today: no file of the pack's to the index.
    _write(root / KID / "_img_/Miyagi.jpg", b"\xff\xd8\xff", time.time() - 60)
    _date(root / KID, AHEAD)

    result = cleanup_library(config, dry_run=False)

    assert result.timestamps_corrected == 5
    assert os.lstat(root / KID / "bonsai/tree.stl").st_mtime == NEWEST
    assert os.lstat(root / KID).st_mtime == NEWEST
    assert _indexed(conn, root, KID, "bonsai/tree.stl") and _indexed(conn, root, TMNT, "Leo.stl")
    assert _accepted(conn, "Karate Kit") == datetime.fromtimestamp(NEWEST, tz=timezone.utc).isoformat()
