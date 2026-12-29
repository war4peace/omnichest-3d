"""Files whose extension is wrong, in a library.

19,547 of one library's `.stl` models are PNG pictures, and its
1,034,743 index rows were all read before the index could tell. The look
reads them once, keeping what it read when stopped. The live cases are
here in small: Thingiverse preview pictures named `.stl` in an `images`
folder, a zip named `.url`, and a Lychee scene that is a zip by its own
format."""

from __future__ import annotations

import io
import os
import shutil
import struct
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import content_kinds, deletions, library_db, library_folders
from omnichest3d.execution import future_dates, wrong_extensions
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB = 1
BTTF = "Movies and TV/Back To The Forest"


def _png(size=(8, 8)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 40, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _stl(seed: int, triangles: int = 2) -> bytes:
    body = bytes((seed + i) % 251 for i in range(50 * triangles))
    return b"exported".ljust(80, b"\0") + struct.pack("<I", triangles) + body


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def library(tmp_path):
    """Read as one library was: every row's content_ext unknown."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    bttf = root / BTTF
    _write(bttf / "DoLerano.stl", _stl(1))
    _write(bttf / "images/card_preview_DoLerano.stl", _png())
    _write(bttf / "images/tiny_preview_DoLerano.stl", _png((4, 4)))
    _write(bttf / "images/card_preview_DoLerano.png", _png((6, 6)))
    _write(bttf / "notes.wav", b"RIFF\0\0\0\0WAVE")
    bauble = root / "Holiday/Deluxe Moon Bauble"
    _write(bauble / "bauble.stl", _stl(2))
    _write(bauble / "Deluxe Moon Bauble - Hob3D Patreon Members Depot.url", _zip({"Badger yellow parts.stl": _stl(3)}))
    _write(bauble / "scene.lys", _zip({"scene.bin": b"x"}))
    _write(bauble / "readme.txt", b"print at 0.05 mm")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    with conn:
        conn.execute("UPDATE pack_files SET content_ext = NULL")
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _exts(conn) -> dict[str, str | None]:
    return {
        f"{name}/{path}": ext
        for name, path, ext in conn.execute(
            "SELECT p.display_name, f.relative_path, f.content_ext FROM pack_files f JOIN packs p ON p.id = f.pack_id"
        )
    }


# --- the look ---


def test_the_look_reads_what_the_index_read_before_it_could_tell(library):
    config, conn, folder, _root = library
    assert wrong_extensions.to_read(conn, folder) == 9 and wrong_extensions.found(conn, folder) == 0

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert result.finished and (result.total, result.visited, result.wrong) == (9, 9, 3)
    assert result.summary() == "Checked 9 files: 3 have the wrong extension."
    assert _exts(conn) == {
        "Back To The Forest/DoLerano.stl": "",
        "Back To The Forest/images/card_preview_DoLerano.stl": "png",
        "Back To The Forest/images/tiny_preview_DoLerano.stl": "png",
        "Back To The Forest/images/card_preview_DoLerano.png": "",
        "Back To The Forest/notes.wav": "",
        "Deluxe Moon Bauble/bauble.stl": "",
        "Deluxe Moon Bauble/Deluxe Moon Bauble - Hob3D Patreon Members Depot.url": "zip",
        "Deluxe Moon Bauble/scene.lys": "",
        "Deluxe Moon Bauble/readme.txt": "",
    }
    assert wrong_extensions.to_read(conn, folder) == 0 and wrong_extensions.found(conn, folder) == 3


def test_a_file_the_rule_never_asks_about_is_answered_unread(library, monkeypatch):
    config, conn, _folder, _root = library
    read: list[str] = []
    real = content_kinds.read_head
    monkeypatch.setattr(content_kinds, "read_head", lambda path: read.append(path.name) or real(path))

    wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert "notes.wav" not in read and len(read) == 8
    assert _exts(conn)["Back To The Forest/notes.wav"] == ""


def test_a_second_look_reads_nothing_already_read(library, monkeypatch):
    config, _conn_, _folder, _root = library
    wrong_extensions.look_for_wrong_extensions(config, STL_LIB)
    read: list[str] = []
    monkeypatch.setattr(content_kinds, "read_head", lambda path: read.append(path.name) or b"")

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert read == [] and result.summary() == "Every file in this library had been checked already."


def test_a_stop_keeps_what_it_read_and_the_next_press_reads_the_rest(library, monkeypatch):
    config, conn, folder, _root = library
    cancel = threading.Event()
    real = content_kinds.read_head
    reads = []

    def stop_after_three(path):
        reads.append(path)
        if len(reads) == 3:
            cancel.set()
        return real(path)

    monkeypatch.setattr(content_kinds, "read_head", stop_after_three)
    stopped = wrong_extensions.look_for_wrong_extensions(config, STL_LIB, cancel=cancel)

    assert not stopped.finished and 0 < stopped.visited < 9
    assert stopped.summary() == (
        f"Stopped after {stopped.visited} of 9 files; what it read is kept, and Check reads the rest."
    )
    assert wrong_extensions.to_read(conn, folder) == 9 - stopped.visited
    monkeypatch.setattr(content_kinds, "read_head", real)

    again = wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert again.finished and again.total == 9 - stopped.visited
    assert wrong_extensions.to_read(conn, folder) == 0 and wrong_extensions.found(conn, folder) == 3


def test_a_file_changed_or_gone_since_the_index_read_it_is_left_for_the_index(library):
    config, conn, folder, root = library
    changed = root / BTTF / "images/card_preview_DoLerano.stl"
    later = changed.stat().st_mtime_ns + 10**9
    changed.write_bytes(_stl(9))
    os.utime(changed, ns=(later, later))
    (root / "Holiday/Deluxe Moon Bauble/readme.txt").unlink()

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert (result.changed, result.gone, result.wrong) == (1, 1, 2)
    assert result.summary() == (
        "Checked 9 files: 2 have the wrong extension.\n"
        "1 file had changed since the library was read, and will be checked when it is read again.\n"
        "1 file was no longer there."
    )
    exts = _exts(conn)
    assert exts["Back To The Forest/images/card_preview_DoLerano.stl"] is None
    assert exts["Deluxe Moon Bauble/readme.txt"] is None
    assert wrong_extensions.to_read(conn, folder) == 2


def _changed(root):
    """A model saved again on the share after the index read it: bigger,
    and later."""
    changed = root / BTTF / "DoLerano.stl"
    later = changed.stat().st_mtime_ns + 10**9
    changed.write_bytes(_stl(9, triangles=5))
    os.utime(changed, ns=(later, later))
    return changed


def _held(by=None):
    """The lock's shape (library_lock.held_by): None when it is yours."""
    from contextlib import contextmanager

    taken = []

    @contextmanager
    def hold():
        taken.append(True)
        yield by

    return hold, taken


def test_a_file_changed_since_the_index_read_it_has_its_pack_read_again(library):
    """stl_lib's 3MF, saved again three hours after the index read it,
    was skipped at every press, and the step said *1 file still to be
    read* for good. Its pack is read again under the library's lock,
    which settles the row."""
    config, conn, folder, root = library
    changed = _changed(root)
    hold, taken = _held()

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB, hold=hold)

    assert taken == [True] and result.finished
    assert (result.changed, result.read_again, result.changed_left) == (1, 1, 0)
    assert result.summary() == (
        "Checked 9 files: 3 have the wrong extension.\n"
        "1 file had changed since the library was read, so its pack was read again."
    )
    assert _exts(conn)["Back To The Forest/DoLerano.stl"] == ""
    assert wrong_extensions.to_read(conn, folder) == 0
    # The pack is as its folder is now: the model's new size.
    size = conn.execute("SELECT size_bytes FROM models WHERE relative_path = 'DoLerano.stl'").fetchone()[0]
    assert size == changed.stat().st_size


def test_a_library_held_elsewhere_leaves_the_changed_files_and_says_why(library):
    config, conn, folder, root = library
    _changed(root)
    hold, taken = _held("a run")

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB, hold=hold)

    assert taken == [True] and result.finished and result.read_again == 0
    assert result.summary().splitlines()[1] == (
        "1 file had changed since the library was read. Its pack could not be read again "
        "while a run held the library: press Check again once it is done."
    )
    assert wrong_extensions.to_read(conn, folder) == 1
    # Pressed again once the library is free, it is settled.
    hold, _taken = _held()
    again = wrong_extensions.look_for_wrong_extensions(config, STL_LIB, hold=hold)
    assert (again.total, again.read_again) == (1, 1) and wrong_extensions.to_read(conn, folder) == 0


def test_the_library_is_held_for_one_pack_at_a_time(library):
    """What waits for it waits for one pack; what takes it in between
    leaves the rest, and the step says how many."""
    from contextlib import contextmanager

    config, conn, folder, root = library
    _changed(root)
    other = next(p for p in sorted(root.rglob("*.stl")) if "Back To The Forest" not in str(p))
    other.write_bytes(other.read_bytes() + b"more")
    asked = []

    @contextmanager
    def hold():
        asked.append(1)
        yield None if len(asked) == 1 else "a pack rename"

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB, hold=hold)

    assert len(asked) == 2 and result.finished and result.read_again == 1
    assert result.summary().splitlines()[1] == (
        "2 files had changed since the library was read. 1 of their 2 packs was read again, and the rest could not "
        "be while a pack rename held the library: press Check again once it is done."
    )
    assert wrong_extensions.to_read(conn, folder) == 1


def test_no_lock_means_no_reading_and_the_old_words(library):
    """Without a lock to hold - not the WebUI's job - nothing is read again."""
    config, conn, folder, root = library
    _changed(root)

    result = wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert result.read_again == 0 and wrong_extensions.to_read(conn, folder) == 1
    assert "and will be checked when it is read again." in result.summary()


def test_check_on_the_page_reads_the_changed_pack_again_under_the_lock(client, library):
    """The step's Check holds the library's lock for the reading again:
    the step has nothing left to read once it ends."""
    config, conn, folder, root = library
    _changed(root)
    page = client.get(f"/admin/libraries/{STL_LIB}/extensions").text

    client.post(f"/admin/libraries/{STL_LIB}/extensions/look", data={"csrf_token": _csrf(page)})
    job = _wait(client.app.state.import_jobs)

    assert job.status == "succeeded", job.error
    assert "so its pack was read again." in job.summary
    assert wrong_extensions.to_read(conn, folder) == 0
    assert client.app.state.library_lock.take("a test", STL_LIB) is None  # released


def test_a_row_a_pass_wrote_in_between_keeps_the_passs_answer(library, monkeypatch):
    """Held to the row as it was read: the index's own answer wins."""
    config, conn, _folder, _root = library
    real = content_kinds.read_head

    def index_writes_first(path):
        if path.name == "card_preview_DoLerano.stl":
            with conn:
                conn.execute(
                    "UPDATE pack_files SET content_ext = 'jpg' WHERE relative_path = 'images/card_preview_DoLerano.stl'"
                )
        return real(path)

    monkeypatch.setattr(content_kinds, "read_head", index_writes_first)
    wrong_extensions.look_for_wrong_extensions(config, STL_LIB)

    assert _exts(conn)["Back To The Forest/images/card_preview_DoLerano.stl"] == "jpg"


def test_a_library_that_is_not_there_is_refused(library):
    config, _conn_, _folder, root = library
    shutil.move(root, root.with_name("elsewhere"))

    with pytest.raises(wrong_extensions.LookRefused, match="is not there"):
        wrong_extensions.look_for_wrong_extensions(config, STL_LIB)


# --- the page ---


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


def _wait(runner, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def _text(response) -> str:
    return " ".join(response.text.split())


def test_the_page_offers_the_look_and_the_import_page_draws_it(client, library):
    page = client.get(f"/admin/libraries/{STL_LIB}/extensions")

    text = _text(page)
    assert "9 files in this library have not been read for their extension yet." in text
    assert ">Check</button>" in text and "found so far" not in text
    # The one look that waits for its button.
    assert 'hx-trigger="load"' not in text

    started = client.post(
        f"/admin/libraries/{STL_LIB}/extensions/look", data={"csrf_token": _csrf(page.text)}, follow_redirects=False
    )

    assert started.status_code == 303
    assert started.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=extensions"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    import_page = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page
    assert "3 files with the wrong extension, in 2 packs" in import_page
    after = _text(client.get(f"/admin/libraries/{STL_LIB}/extensions"))
    assert "Checked 9 files: 3 have the wrong extension." in after
    assert "<p>3 files with the wrong extension, in 2 packs.</p>" in after
    assert "3 files with the wrong extension are counted as models now." not in after
    assert "2 files with the wrong extension are counted as models now." in after
    assert "not been read" not in after and ">Check</button>" not in after
    assert "Every file in this library has been read for its extension." in after


def test_a_library_with_nothing_to_look_at_and_nothing_found_says_so(client, library):
    _config_, conn, _folder, _root = library
    with conn:
        conn.execute("UPDATE pack_files SET content_ext = ''")

    text = _text(client.get(f"/admin/libraries/{STL_LIB}/extensions"))

    assert "No file in this library is without its extension, has the wrong one, or is dated in the future." in text


def test_a_second_press_while_the_slot_is_busy_says_what_it_is_doing(client, library, monkeypatch):
    release = threading.Event()
    real = wrong_extensions.look_for_wrong_extensions

    def slow(*args, **kwargs):
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(wrong_extensions, "look_for_wrong_extensions", slow)
    page = client.get(f"/admin/libraries/{STL_LIB}/extensions").text
    client.post(f"/admin/libraries/{STL_LIB}/extensions/look", data={"csrf_token": _csrf(page)})
    try:
        tab = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
        again = client.post(
            f"/admin/libraries/{STL_LIB}/extensions/look", data={"csrf_token": _csrf(page)}, follow_redirects=True
        )
        assert "Checking extensions" in tab
        notice = "A library&#39;s files are being checked for the wrong extension: wait for it to finish"
        assert notice in _text(again)
    finally:
        release.set()
        _wait(client.app.state.import_jobs)


# --- the list, and the press ---


def _looked(config):
    wrong_extensions.look_for_wrong_extensions(config, STL_LIB)


def _lists(conn, folder):
    from omnichest3d.execution import lost_extensions

    lost = lost_extensions.lost_extensions(conn, folder)
    wrong = wrong_extensions.listed(conn, folder)
    return lost, wrong, wrong_extensions.fingerprint_of(lost, wrong, future_dates.listed(conn, folder))


def test_the_list_names_each_file_with_the_extension_its_bytes_call_for(library):
    config, conn, folder, _root = library
    _looked(config)

    wrong = wrong_extensions.listed(conn, folder)

    assert [(w.pack, w.old, w.new_name, w.what) for w in wrong.found] == [
        ("Back To The Forest", "images/card_preview_DoLerano.stl", "card_preview_DoLerano (2).png", "a PNG picture"),
        ("Back To The Forest", "images/tiny_preview_DoLerano.stl", "tiny_preview_DoLerano.png", "a PNG picture"),
        (
            "Deluxe Moon Bauble",
            "Deluxe Moon Bauble - Hob3D Patreon Members Depot.url",
            "Deluxe Moon Bauble - Hob3D Patreon Members Depot.zip",
            "a zip archive",
        ),
    ]
    assert (wrong.packs, wrong.models) == (2, 2)


def test_an_archive_wearing_a_models_name_is_listed_to_become_one(library):
    """Any file type which is actually another file type is renamed."""
    config, conn, folder, root = library
    _write(root / BTTF / "bundle.stl", _zip({"a.stl": _stl(4)}))
    reconcile_library(config, folder_id=None)
    _looked(config)

    assert _exts(conn)["Back To The Forest/bundle.stl"] == "zip"
    wrong = {w.old: (w.new_name, w.what) for w in wrong_extensions.listed(conn, folder).found}
    assert wrong["bundle.stl"] == ("bundle.zip", "a zip archive")


def test_the_press_renames_them_and_a_picture_stops_being_a_model(library):
    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert result.finished and not result.kept, result.summary()
    assert result.summary() == (
        "Changed the extension of 3 files to what they hold, 2 of them no longer counted as models."
    )
    images = root / BTTF / "images"
    assert sorted(p.name for p in images.iterdir() if p.is_file()) == [
        "card_preview_DoLerano (2).png",
        "card_preview_DoLerano.png",
        "tiny_preview_DoLerano.png",
    ]
    assert (root / "Holiday/Deluxe Moon Bauble/Deluxe Moon Bauble - Hob3D Patreon Members Depot.zip").is_file()
    models = sorted(row[0] for row in conn.execute("SELECT relative_path FROM models"))
    assert models == ["DoLerano.stl", "bauble.stl", "scene.lys"]
    exts = _exts(conn)
    assert exts["Back To The Forest/images/card_preview_DoLerano (2).png"] == ""
    assert "Back To The Forest/images/card_preview_DoLerano.stl" not in exts
    assert wrong_extensions.found(conn, folder) == 0 and wrong_extensions.listed(conn, folder).found == ()


def test_a_model_someone_did_something_to_keeps_its_name(library):
    config, conn, folder, root = library
    _looked(config)
    with conn:
        conn.execute(
            "UPDATE models SET printed_status = 'successful' WHERE relative_path = 'images/tiny_preview_DoLerano.stl'"
        )
    _lost, _wrong, fingerprint = _lists(conn, folder)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert result.kept == [
        ("Back To The Forest/images/tiny_preview_DoLerano.stl", "renaming it would lose a printed status")
    ]
    assert (root / BTTF / "images/tiny_preview_DoLerano.stl").exists()
    assert len(result.changed) == 2 and result.no_longer_models == 1


def test_a_model_named_as_another_model_format_keeps_its_row_under_its_new_name(library):
    """Every file with a wrong extension is renamed, except pictures, which
    programs open whatever their extension. A pack can hold STLs named
    `.3mf`, which no 3MF reader opens. Renamed, the model keeps its id and
    what a person did to it, and what the 3MF reader said of it is
    forgotten."""
    config, conn, folder, root = library
    pack = root / "Holiday/Deluxe Moon Bauble"
    _write(pack / "Shrike2.3mf", _stl(5))
    reconcile_library(config, folder_id=None)
    (model_id,) = conn.execute("SELECT id FROM models WHERE relative_path = 'Shrike2.3mf'").fetchone()
    when = "2026-11-10T15:00:00+00:00"
    with conn:
        conn.execute("UPDATE models SET printed_status = 'successful' WHERE id = ?", (model_id,))
        conn.execute(
            "INSERT INTO thumbnail_failures (model_id, reason, detail, attempted_at) "
            "VALUES (?, 'unreadable', 'BadZipFile: File is not a zip file', ?)",
            (model_id, when),
        )
        conn.execute(
            "INSERT INTO model_checks (model_id, kind, detail, checked_at) VALUES (?, 'damaged', 'not a zip', ?)",
            (model_id, when),
        )
        conn.execute("UPDATE pack_files SET content_ext = NULL")
    _looked(config)
    _lost, wrong, fingerprint = _lists(conn, folder)
    shrike = [w for w in wrong.found if w.old == "Shrike2.3mf"]
    assert [(w.new_name, w.what, w.is_model) for w in shrike] == [("Shrike2.stl", "an STL model", False)]
    assert wrong.models == 2

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert not result.kept, result.summary()
    assert result.no_longer_models == 2
    assert not (pack / "Shrike2.3mf").exists() and (pack / "Shrike2.stl").read_bytes() == _stl(5)
    row = conn.execute("SELECT relative_path, ext, printed_status FROM models WHERE id = ?", (model_id,)).fetchone()
    assert tuple(row) == ("Shrike2.stl", "stl", "successful")
    for table in ("thumbnail_failures", "model_checks"):
        assert not conn.execute(f"SELECT 1 FROM {table} WHERE model_id = ?", (model_id,)).fetchone()
    assert _exts(conn)["Deluxe Moon Bauble/Shrike2.stl"] == ""


def test_a_model_renamed_as_another_model_format_keeps_its_thumbnail(library):
    """Drawn from the same bytes, the picture is still the model's."""
    config, conn, folder, root = library
    _write(root / "Holiday/Deluxe Moon Bauble/Ki-Adi-Mundi.obj", _stl(6))
    reconcile_library(config, folder_id=None)
    (model_id,) = conn.execute("SELECT id FROM models WHERE relative_path = 'Ki-Adi-Mundi.obj'").fetchone()
    library_db.record_thumbnail(conn, model_id, b"RIFF-webp")
    with conn:
        conn.execute("UPDATE pack_files SET content_ext = NULL")
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)

    wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    row = conn.execute("SELECT relative_path, ext FROM models WHERE id = ?", (model_id,)).fetchone()
    assert tuple(row) == ("Ki-Adi-Mundi.stl", "stl")
    assert library_db.get_thumbnail_data(conn, model_id) == b"RIFF-webp"


def test_the_same_bytes_beside_it_under_its_new_name_is_removed(library):
    config, conn, folder, root = library
    _write(root / BTTF / "images/large_display_DoLerano.stl", _png((3, 3)))
    _write(root / BTTF / "images/large_display_DoLerano.png", _png((3, 3)))
    reconcile_library(config, folder_id=None)
    _looked(config)
    _lost, wrong, fingerprint = _lists(conn, folder)
    assert [(w.old, w.copy_of) for w in wrong.to_remove] == [
        ("images/large_display_DoLerano.stl", "large_display_DoLerano.png")
    ]

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert not (root / BTTF / "images/large_display_DoLerano.stl").exists()
    assert (root / BTTF / "images/large_display_DoLerano.png").exists()
    assert result.removed == [("Back To The Forest/images/large_display_DoLerano.stl", "large_display_DoLerano.png")]
    assert result.no_longer_models == 3
    models = {row[0] for row in conn.execute("SELECT relative_path FROM models")}
    assert "images/large_display_DoLerano.stl" not in models


def test_a_file_changed_or_a_name_taken_since_the_page_is_kept_and_said(library):
    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)
    changed = root / BTTF / "images/tiny_preview_DoLerano.stl"
    later = changed.stat().st_mtime_ns + 10**9
    changed.write_bytes(_png((5, 5)))
    os.utime(changed, ns=(later, later))
    _write(root / BTTF / "images/card_preview_DoLerano (2).png", b"arrived since")

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert sorted(result.kept) == [
        (
            "Back To The Forest/images/card_preview_DoLerano.stl",
            "a file called “card_preview_DoLerano (2).png” is already there",
        ),
        ("Back To The Forest/images/tiny_preview_DoLerano.stl", "it changed since the page was drawn"),
    ]
    assert (root / BTTF / "images/card_preview_DoLerano (2).png").read_bytes() == b"arrived since"


def test_a_picture_that_will_not_open_keeps_its_name(library):
    config, conn, folder, root = library
    _write(root / BTTF / "images/broken.stl", b"\x89PNG\r\n\x1a\n" + b"\0" * 200)
    reconcile_library(config, folder_id=None)
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    why = "it starts like a PNG picture but will not open as one"
    assert ("Back To The Forest/images/broken.stl", why) in result.kept
    assert (root / BTTF / "images/broken.stl").exists()


def test_an_old_page_is_refused_and_nothing_is_renamed(library):
    from omnichest3d.execution.lost_extensions import AddRefused

    config, conn, folder, root = library
    _looked(config)

    with pytest.raises(AddRefused, match="has changed since the page was drawn"):
        wrong_extensions.correct_them(config, STL_LIB, "an old page", who="owner")
    assert (root / BTTF / "images/tiny_preview_DoLerano.stl").exists()


def test_each_list_is_drawn_open_under_the_button(client, library):
    """Nothing folds; the one button sits above both lists."""
    config, _conn_, _folder, root = library
    _write(root / BTTF / "images/MEGAMON", _stl(7))  # one without an extension too
    reconcile_library(config, folder_id=None)
    _looked(config)

    page = client.get(f"/admin/libraries/{STL_LIB}/extensions").text

    assert "<details" not in page.split("<main", 1)[1]
    assert "<h3>Files without an extension (1)</h3>" in page and "<h3>Files with the wrong extension (3)</h3>" in page
    button = page.index(">Rename them</button>")
    assert button < page.index('id="extensions-lost"') < page.index('id="extensions-wrong"')


def test_the_page_lists_them_and_the_one_press_renames_both_lists(client, library, monkeypatch):
    from omnichest3d.webui.cleanup_steps import extensions as extensions_step

    config, _conn_, _folder, root = library
    _write(root / BTTF / "images/MEGAMON", _stl(7))  # one without an extension too
    reconcile_library(config, folder_id=None)
    _looked(config)
    monkeypatch.setattr(extensions_step, "_WRONG_SHOWN_PER_PACK", 1)

    page = client.get(f"/admin/libraries/{STL_LIB}/extensions")

    text = _text(page)
    assert "<p>1 file without an extension and 3 with the wrong one, in 2 packs.</p>" in text
    assert "1 model among the files without an extension." in text
    assert "2 files with the wrong extension are counted as models now." in text
    assert ">Rename them</button>" in text
    assert "Up to 1 files of each pack are named here; the button renames every one counted." in text
    assert "<code>card_preview_DoLerano (2).png</code>" in text and "And 1 more in this pack." in text
    # Every row names its pack, the one saying how many more too.
    wrong = page.text.split('id="extensions-wrong"', 1)[1].split("</table>", 1)[0].split("<tbody>", 1)[1]
    assert all('<td><a href="/packs/' in row for row in wrong.split("<tr")[1:])
    assert '<tr class="extensions-more"><td><a href="/packs/' in wrong
    assert "A zip archive<br><span class=\"meta\">1 file, not in the library.</span>" in text
    import_page = _text(client.get(f"/admin/libraries?library={STL_LIB}"))
    # Its row on the tab.
    row = import_page.split(f'id="check-about-{STL_LIB}-extensions"', 1)[1].split("</td>", 1)[1]
    row = row.split("</tr>")[0]
    assert "1 file without an extension and 3 with the wrong one, in 2 packs" in row and "Review them" in row

    client.post(
        f"/admin/libraries/{STL_LIB}/extensions",
        data={
            "csrf_token": _csrf(page.text),
            "fingerprint": page.text.split('name="fingerprint" value="', 1)[1].split('"', 1)[0],
        },
    )

    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    # The step draws what was done.
    done = _text(client.get(f"/admin/libraries/{STL_LIB}/extensions"))
    assert "Changed the extension of 3 files to what they hold, 2 of them no longer counted as models." in done
    assert "Added an extension to 1 file, now a model." in done
    assert (root / BTTF / "images/MEGAMON.stl").exists() and (root / BTTF / "images/tiny_preview_DoLerano.png").exists()


def test_a_read_only_library_is_refused_before_anything_is_renamed(library, monkeypatch):
    from tests.unit.test_library_writers import _read_only
    from omnichest3d.execution.lost_extensions import AddRefused

    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)
    _read_only(monkeypatch, root)

    with pytest.raises(AddRefused, match="read-only"):
        wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")
    assert (root / BTTF / "images/tiny_preview_DoLerano.stl").exists()


def test_a_rename_the_share_refuses_keeps_that_file_and_the_list_goes_on(library, monkeypatch):
    import errno

    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)
    real = os.rename

    def refuses_tiny(source, target):
        if "tiny_preview" in str(source):
            raise PermissionError(errno.EACCES, "Permission denied", str(source))
        return real(source, target)

    monkeypatch.setattr(wrong_extensions.os, "rename", refuses_tiny)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert result.finished and len(result.changed) == 2
    [(where, why)] = result.kept
    assert where == "Back To The Forest/images/tiny_preview_DoLerano.stl" and why.startswith("it could not be renamed")
    assert "Errno" not in result.summary()
    assert (root / BTTF / "images/tiny_preview_DoLerano.stl").exists()


# --- the branches that had no test ---


def test_a_folder_the_share_will_not_list_keeps_its_files(library, monkeypatch):
    import errno

    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)
    images = root / BTTF / "images"
    real = os.listdir

    def refuses_images(path):
        if os.fspath(path) == os.fspath(images):
            raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
        return real(path)

    monkeypatch.setattr(wrong_extensions.os, "listdir", refuses_images)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert sorted(where for where, _why in result.kept) == [
        "Back To The Forest/images/card_preview_DoLerano.stl",
        "Back To The Forest/images/tiny_preview_DoLerano.stl",
    ]
    assert all("permission denied" in why for _where, why in result.kept)
    assert len(result.changed) == 1  # the Bauble's .url, in a folder the share lists
    assert (images / "tiny_preview_DoLerano.stl").exists()


def test_a_second_copy_the_share_showed_under_the_old_name_is_deleted_or_kept(library, monkeypatch):
    """A share that keeps one path on two disks shows the second copy once
    the first is renamed. The same file goes; a different one is kept and
    said."""
    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)
    real = os.rename

    def leaves_a_copy(source, target):
        real(source, target)
        if "tiny_preview" in str(source):
            shutil.copy2(target, source)  # the same size and time: the same file
        elif "card_preview" in str(source):
            Path(source).write_bytes(b"another file under the old name")

    monkeypatch.setattr(wrong_extensions.os, "rename", leaves_a_copy)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    images = root / BTTF / "images"
    assert not (images / "tiny_preview_DoLerano.stl").exists()
    assert (images / "card_preview_DoLerano.stl").read_bytes() == b"another file under the old name"
    assert result.left_behind == ["Back To The Forest/images/card_preview_DoLerano.stl"]


def _copy_beside(config, conn, folder, root):
    _write(root / BTTF / "images/large_display_DoLerano.stl", _png((3, 3)))
    _write(root / BTTF / "images/large_display_DoLerano.png", _png((3, 3)))
    reconcile_library(config, folder_id=None)
    _looked(config)
    return _lists(conn, folder)[2]


@pytest.mark.parametrize("why", ["twin gone", "twin changed", "a cover names it", "the share keeps it"])
def test_a_copy_that_changed_or_is_named_by_a_cover_or_print_is_kept(library, monkeypatch, why):
    config, conn, folder, root = library
    fingerprint = _copy_beside(config, conn, folder, root)
    copy = root / BTTF / "images/large_display_DoLerano.stl"
    twin = root / BTTF / "images/large_display_DoLerano.png"
    if why == "twin gone":
        twin.unlink()
    elif why == "twin changed":
        twin.write_bytes(_png((7, 7)))
    elif why == "a cover names it":
        pack_id = conn.execute("SELECT id FROM packs WHERE display_name = 'Back To The Forest'").fetchone()[0]
        library_db.set_pack_cover(conn, pack_id, "images/large_display_DoLerano.stl", "admin", "sha1")
    else:
        monkeypatch.setattr(
            deletions, "remove_file", lambda path: deletions.Removal(problems=[(".", "permission denied")])
        )

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    said = dict(result.kept)["Back To The Forest/images/large_display_DoLerano.stl"]
    assert said == {
        "twin gone": "“large_display_DoLerano.png” beside it is no longer there",
        "twin changed": "it is no longer the same file as “large_display_DoLerano.png” beside it",
        "a cover names it": "a cover or a print names it",
        "the share keeps it": "it could not be removed: permission denied",
    }[why]
    assert copy.exists() and result.removed == []


def test_a_copy_the_share_will_not_delete_is_said_in_the_log(library, monkeypatch, caplog):
    """The line before had no line after."""
    config, conn, folder, root = library
    fingerprint = _copy_beside(config, conn, folder, root)
    copy = root / BTTF / "images/large_display_DoLerano.stl"
    monkeypatch.setattr(deletions, "remove_file", lambda path: deletions.Removal(problems=[(".", "permission denied")]))

    with caplog.at_level("INFO", logger="omnichest3d.deletions"):
        wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    lines = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "omnichest3d.deletions"]
    assert (
        "INFO",
        f"owner is deleting {copy}: the same file as large_display_DoLerano.png beside it, "
        "under the name it would get",
    ) in lines
    assert ("WARNING", f"owner could not delete {copy}: permission denied") in lines


def test_a_pack_renamed_and_not_read_again_is_said(library, monkeypatch):
    config, conn, folder, root = library
    _looked(config)
    _lost, _wrong, fingerprint = _lists(conn, folder)

    def refused(*args, **kwargs):
        raise RuntimeError("its library is not there now")

    monkeypatch.setattr(wrong_extensions.reconcile, "read_pack_again", refused)

    result = wrong_extensions.correct_them(config, STL_LIB, fingerprint, who="owner")

    assert ("Back To The Forest", "renamed, but not read again: its library is not there now") in result.kept
    assert (root / BTTF / "images/tiny_preview_DoLerano.png").exists()
