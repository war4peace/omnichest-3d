"""The archives inside a library's packs (the look). Real cases in small: a
zip that is a copy of its own pack, one whose files another pack holds with a
channel's `frame.jpg` beside them, one holding models the library lacks, a zip
inside a zip, a RAR and a 7z, one cut short in a pack holding nothing else and
in one holding a model, one needing a password, one part of a set, a Mac's
Finder data named `.zip`, and a zip whose name lost its extension. The look
opens nothing."""

from __future__ import annotations

import io
import os
import subprocess
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_cleanup_frame import frame
from tests.unit.test_import_review import _import
from tests.unit.test_junk import FORK, OLE, _stl, _write
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import archives_in_packs as archives
from omnichest3d.execution.archives_in_packs import Verdict
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import cleanup
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB = 1
JPEG = b"\xff\xd8\xff\xe0 frame"


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _tool_archive(tmp_path, tool: list[str], name: str, entries: dict[str, bytes]) -> bytes:
    """An archive made by `tool` (7z, rar) from `entries`, as bytes."""
    source = tmp_path / f"source-{name}"
    for relative, data in entries.items():
        _write(source / relative, data)
    out = tmp_path / name
    subprocess.run([*tool, str(out), *sorted(entries)], cwd=source, check=True, capture_output=True)
    return out.read_bytes()


def _rar_volumes(tmp_path, name: str) -> list[bytes]:
    """The volumes of a real RAR5 set, in order: one incompressible file
    split at 20 KB, so it runs on from one volume into the next."""
    source = tmp_path / f"source-{name}"
    _write(source / "big.stl", os.urandom(50_000))
    out = tmp_path / f"volumes-{name}"
    out.mkdir()
    subprocess.run(
        ["rar", "a", "-ma5", "-m0", "-v20k", "-idq", str(out / f"{name}.rar"), "big.stl"],
        cwd=source,
        check=True,
        capture_output=True,
    )
    return [p.read_bytes() for p in sorted(out.glob(f"{name}.part*.rar"))]


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    # A copy of its own pack, junk beside it.
    _write(root / "Fantasy/Knight/knight.stl", _stl(1))
    _write(root / "Fantasy/Knight/Knight.zip", _zip({"Knight/knight.stl": _stl(1), "Knight/Thumbs.db": OLE}))
    # A Mac's Finder data named like an archive: no archive.
    _write(root / "Fantasy/Knight/_Knight.zip", FORK)
    # A copy of another pack, a channel's frame beside it.
    _write(root / "Fantasy/Lord of the Ridge/gormund.stl", _stl(2))
    _write(root / "Fantasy/Gormund/Gormund.zip", _zip({"Gormund/gormund.stl": _stl(2), "Gormund/frame.jpg": JPEG}))
    _write(root / "Fantasy/Gormund/photo.jpg", b"\xff\xd8\xff\xe0 a photo of Gormund")
    # Models the library lacks.
    _write(root / "Puzzles/Moon Puzzle/moon.zip", _zip({"piece1.stl": _stl(10), "piece2.stl": _stl(11)}))
    _write(root / "Puzzles/Moon Puzzle/cover.jpg", b"\xff\xd8\xff\xe0 the moon")
    # A zip inside a zip, its content in the pack.
    _write(root / "Star Wars/Crusader/crusader.stl", _stl(4))
    _write(root / "Star Wars/Crusader/bundle.zip", _zip({"Bundle/inner.zip": _zip({"crusader.stl": _stl(4)})}))
    # A small `_name` is junk only once its bytes say so: content here.
    _write(root / "Fantasy/Bases/base.stl", _stl(5))
    _write(root / "Fantasy/Bases/bases.zip", _zip({"_Base.stl": _stl(12)}))
    # Cut short: in a pack holding nothing else, and in one holding a model.
    cut = _zip({"jade.stl": _stl(13)})[:-30]
    _write(root / "_UNSORTED/Jadeshell/jade.zip", cut)
    _write(root / "Fantasy/Orc/orc.stl", _stl(6))
    _write(root / "Fantasy/Orc/extra.zip", cut)
    # A zip whose name lost its extension (one library's Belfort_v1).
    _write(root / "Adult/Hidden Zip/Belfort_v1", _zip({"Belfort/a.stl": _stl(9)}))
    # A RAR and a 7z, both copies of the knight.
    rar = _tool_archive(tmp_path, ["rar", "a", "-idq"], "knight.rar", {"knight.stl": _stl(1)})
    _write(root / "Fantasy/Knight/knight.rar", rar)
    seven = _tool_archive(tmp_path, ["7z", "a", "-bd"], "knight.7z", {"knight.stl": _stl(1)})
    _write(root / "Fantasy/Knight/knight.7z", seven)
    # One needing a password, and one part of a set.
    secret = _tool_archive(tmp_path, ["7z", "a", "-bd", "-tzip", "-psecret"], "secret.zip", {"s.stl": _stl(14)})
    _write(root / "Fantasy/Secret/secret.zip", secret)
    _write(root / "Fantasy/Secret/secret.stl", _stl(15))
    _write(root / "Fantasy/Set/models.part2.rar", _rar_volumes(tmp_path, "models")[1])
    _write(root / "Fantasy/Set/set.stl", _stl(16))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, root
    conn.close()


def _looked(config, conn):
    result = archives.look_at_archives(config, STL_LIB)
    folder = library_folders.folder(conn, STL_LIB)
    return result, archives.listing(conn, folder, archives.load(config.config_path, folder))


def _by_path(listing):
    return {f"{a.pack}/{a.archive.path}": a for a in listing.archives}


# --- what each archive is ---------------------------------------------------------


def test_the_look_tells_each_archive_what_it_is(library):
    config, conn, _root = library

    result, listing = _looked(config, conn)

    assert result.finished
    verdicts = {path: a.archive.verdict for path, a in _by_path(listing).items()}
    assert verdicts == {
        "Knight/Knight.zip": Verdict.COPY,
        "Knight/knight.rar": Verdict.COPY,
        "Knight/knight.7z": Verdict.COPY,
        "Gormund/Gormund.zip": Verdict.COPY,
        "Crusader/bundle.zip": Verdict.COPY,
        "Moon Puzzle/moon.zip": Verdict.OPEN,
        "Bases/bases.zip": Verdict.OPEN,
        "Hidden Zip/Belfort_v1": Verdict.OPEN,
        "Jadeshell/jade.zip": Verdict.BROKEN,
        "Orc/extra.zip": Verdict.BROKEN,
        "Secret/secret.zip": Verdict.KEPT,
        "Set/models.part2.rar": Verdict.KEPT,
    }
    # The Finder data named like a zip is no archive, and is said once.
    assert result.not_archives == 1
    assert result.summary() == (
        "Checked 12 archives in 10 packs: 5 are copies of what the library holds, 3 hold files the library "
        "does not have, 2 do not open, and 2 are kept as they are. 1 file named like an archive is not one."
    )


def test_a_copy_says_where_its_files_are_and_what_the_library_lacks(library):
    config, conn, _root = library
    _result, listing = _looked(config, conn)
    found = _by_path(listing)

    knight = found["Knight/Knight.zip"]
    assert knight.held_line == "1 of its 2 files is in this pack"
    assert knight.archive.new_words == "1 junk file"
    gormund = found["Gormund/Gormund.zip"]
    assert gormund.held_line == "1 of its 2 files is in “Lord of the Ridge”"
    assert gormund.archive.new_words == "1 picture" and gormund.archive.new_named == ("Gormund/frame.jpg",)
    # The nested zip was pulled out and read: its file is the pack's.
    crusader = found["Crusader/bundle.zip"]
    assert crusader.archive.files == 1 and crusader.archive.in_pack == 1
    assert crusader.held_line == "Its one file is in this pack"


def test_what_is_to_open_counts_the_models_the_library_lacks(library):
    config, conn, _root = library
    _result, listing = _looked(config, conn)
    moon = _by_path(listing)["Moon Puzzle/moon.zip"].archive

    assert (moon.files, moon.models, moon.new_files, moon.new_models) == (2, 2, 2, 2)
    assert _by_path(listing)["Moon Puzzle/moon.zip"].held_line == "None of its files is in the library"
    assert _by_path(listing)["Bases/bases.zip"].archive.new_models == 1


def test_a_pack_holding_nothing_but_an_archive_that_does_not_open_goes(library):
    """One beside a model stays."""
    config, conn, _root = library
    _result, listing = _looked(config, conn)
    found = _by_path(listing)

    assert found["Jadeshell/jade.zip"].pack_goes and not found["Jadeshell/jade.zip"].stays
    assert not found["Orc/extra.zip"].pack_goes and found["Orc/extra.zip"].stays == "its pack holds models"
    assert found["Jadeshell/jade.zip"].archive.why == "it does not open: it is cut short or damaged"
    assert found["Secret/secret.zip"].archive.why == "it needs a password"
    assert found["Set/models.part2.rar"].archive.why == "it is one part of a set"


def test_what_a_person_did_to_the_pack_does_not_keep_it_with_its_archive(library):
    """A pack holding no model is not kept for its marks, its tags or a
    cover chosen by hand; they go with it, the list saying so
    (deletion_macros.with_it)."""
    config, conn, root = library
    jade = library_db.find_pack_by_stl_out_path(conn, str(root / "_UNSORTED/Jadeshell"))
    user = library_db.add_user(conn, "viewer", "viewer")
    library_db.add_mark(conn, user, "favorite", pack_id=jade["id"])
    library_db.add_tag_to_packs(conn, [jade["id"]], "Terrain", user_id=user)
    library_db.set_pack_cover(conn, jade["id"], "jade.zip", "admin", "sha")
    conn.commit()

    _result, listing = _looked(config, conn)

    found = _by_path(listing)["Jadeshell/jade.zip"]
    assert found.pack_goes and found.stays == ""


def test_the_step_s_line_and_the_list_the_action_is_held_to(library):
    config, conn, _root = library
    _result, listing = _looked(config, conn)

    assert cleanup.archives_line(listing) == "9 archives in 7 packs: 5 copies, 3 to extract and 1 that does not open"
    assert [a.pack for a in listing.to_do].count("Knight") == 3
    assert listing.size_bytes == sum(a.archive.size_bytes for a in listing.to_do)
    assert len(listing.fingerprint) == 40  # look_records.fingerprint, every listing's one digest


def test_no_archive_is_opened_and_nothing_is_left_in_stl_tmp(library):
    config, conn, root = library
    before = sorted(p.relative_to(root) for p in root.rglob("*"))

    _looked(config, conn)

    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before
    assert list(config.stl_tmp_path.iterdir()) == []


# --- the record ---------------------------------------------------------------------


def test_the_record_is_kept_and_read_back_whole(library):
    config, conn, _root = library
    _looked(config, conn)
    folder = library_folders.folder(conn, STL_LIB)
    record = archives.load(config.config_path, folder)

    archives.save(config.config_path, record)

    assert archives.load(config.config_path, folder) == record
    archives.forget(config.config_path, STL_LIB)
    assert archives.load(config.config_path, folder) is None


def test_an_archive_changed_since_the_look_is_left_out_and_counted(library):
    config, conn, root = library
    _result, before = _looked(config, conn)
    with conn:
        conn.execute("UPDATE pack_files SET mtime_ns = mtime_ns + 1 WHERE relative_path = 'moon.zip'")
    folder = library_folders.folder(conn, STL_LIB)

    after = archives.listing(conn, folder, archives.load(config.config_path, folder))

    assert after.changed == 1 and len(after.archives) == len(before.archives) - 1
    assert after.fingerprint != before.fingerprint


def test_a_stopped_look_keeps_the_record_before_it(library):
    import threading

    config, conn, _root = library
    _looked(config, conn)
    folder = library_folders.folder(conn, STL_LIB)
    kept = archives.load(config.config_path, folder)
    cancel = threading.Event()
    cancel.set()

    result = archives.look_at_archives(config, STL_LIB, cancel=cancel)

    assert not result.finished and result.summary().startswith("Stopped after 0 of 13 files")
    assert archives.load(config.config_path, folder) == kept


# --- the step's page ----------------------------------------------------------------


@pytest.fixture
def client(library):
    config, conn, _root = library
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    with TestClient(create_app(config)) as test_client:
        page = test_client.get("/login").text
        test_client.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(page)})
        yield test_client


def test_an_archive_that_is_a_copy_but_for_a_video_or_a_program_is_a_copy(tmp_path):
    """The "not content" kinds are beside_copies' too, one definition
    (junk.video_or_program)."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _write(root / "Fantasy/Knight/knight.stl", _stl(1))
    video = b"\x00\x00\x00\x18ftypmp42 a video"
    _write(root / "Fantasy/Knight/Knight.zip", _zip({"Knight/knight.stl": _stl(1), "Knight/turntable.mp4": video}))
    _write(root / "Fantasy/Orc/orc.stl", _stl(2))
    _write(root / "Fantasy/Orc/Orc.zip", _zip({"Orc/orc.stl": _stl(2), "Orc/setup.exe": b"MZ program"}))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)

    _result, listing = _looked(config, conn)

    by_path = _by_path(listing)
    assert by_path["Knight/Knight.zip"].archive.verdict is Verdict.COPY
    assert by_path["Orc/Orc.zip"].archive.verdict is Verdict.COPY
    assert archives.beside_copies("turntable.mp4", 10) and archives.beside_copies("setup.exe", 10)
    conn.close()


#: The first bytes of a RAR4 archive whose main header says it is a
#: volume (MHD_VOLUME). RAR 7 writes no RAR4, so the old-style set's
#: first volume is made by hand: its header is all the look asks.
_RAR4_VOLUME = b"Rar!\x1a\x07\x00" + b"\x00\x00\x73" + (0x0001).to_bytes(2, "little") + b"\x0d\x00" + b"\0" * 64


def _spanned_zip(tmp_path, folder, name: str) -> None:
    """A real spanned set in `folder`: `name.z01` ... and `name.zip`."""
    source = tmp_path / f"source-{name}"
    _write(source / f"{name}.stl", os.urandom(150_000))
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["zip", "-q", "-0", "-s", "64k", str(folder / f"{name}.zip"), f"{name}.stl"],
        cwd=source,
        check=True,
        capture_output=True,
    )


def _byte_split(blob: bytes) -> tuple[bytes, bytes]:
    return blob[: len(blob) // 2], blob[len(blob) // 2 :]


def test_the_first_volume_of_a_set_is_kept_whatever_the_set_s_shape(tmp_path):
    """Acting on `x.rar` beside `x.r00`, or `x.zip` beside `x.z01`, would
    delete the first volume and leave the rest; a `.7z.001` is one volume
    too, and so is the first piece of a `--001.zip` split. Every shape
    intake knows is kept."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _write(root / "Fantasy/Old/old.rar", _RAR4_VOLUME)
    _write(root / "Fantasy/Old/old.r00", b"the rest of the set")
    _write(root / "Fantasy/Old/old.stl", _stl(21))
    _spanned_zip(tmp_path, root / "Fantasy/Span", "span")
    _write(root / "Fantasy/Span/span.stl", _stl(22))
    _write(root / "Fantasy/Seven/seven.7z.001", b"7z\xbc\xaf\x27\x1c" + b"\0" * 64)
    _write(root / "Fantasy/Seven/seven.stl", _stl(23))
    first, rest = _byte_split(_zip({"dash.stl": os.urandom(30_000)}))
    _write(root / "Fantasy/Dash/dash--001.zip", first)
    _write(root / "Fantasy/Dash/dash--002.zip", rest)
    _write(root / "Fantasy/Dash/dash.stl", _stl(24))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)

    _result, listing = _looked(config, conn)

    found = _by_path(listing)
    for path in ("Old/old.rar", "Dash/dash--001.zip"):
        assert found[path].archive.verdict is Verdict.KEPT and found[path].archive.why == "it is one part of a set"
    # A spanned set's `.zip` and a `.7z.001` of nothing do not begin as
    # archives do, so the look may not list them at all; either way
    # neither is touched.
    for path in ("Span/span.zip", "Seven/seven.7z.001"):
        assert path not in found or found[path].archive.verdict is Verdict.KEPT
    assert archives.one_of_a_set(root / "Fantasy/Span", "span.zip", "zip")
    assert archives.one_of_a_set(root / "Fantasy/Seven", "seven.7z.001", "7z")
    assert archives.one_of_a_set(root / "Fantasy/Old", "old.r01", "rar")
    conn.close()


def test_archives_named_like_a_set_and_each_whole_are_each_an_archive_of_its_own(tmp_path):
    """Names propose a set, the files decide (discovery/volume_sets.py).
    Two whole RARs named `.part1.rar` and `.part2.rar`, a whole `x.rar`
    beside the author's `x.r00`, a whole `x.zip` beside an `x.z01`, and
    two whole zips named `--001` and `--002` are each judged as the
    archive it is, and none is kept as "one part of a set"."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    pieces = {
        "Wyvern/Wyvern.part1.rar": ("rar", {"head.stl": _stl(31)}),
        "Wyvern/Wyvern.part2.rar": ("rar", {"body.stl": _stl(32)}),
        "Old/old.rar": ("rar", {"old.stl": _stl(33)}),
        "Dash/dash--001.zip": ("zip", {"a.stl": _stl(35)}),
        "Dash/dash--002.zip": ("zip", {"b.stl": _stl(36)}),
    }
    for relative, (kind, entries) in pieces.items():
        if kind == "rar":
            name = relative.rsplit("/", 1)[1]
            _write(root / "Fantasy" / relative, _tool_archive(tmp_path, ["rar", "a", "-ma5", "-idq"], name, entries))
        else:
            _write(root / "Fantasy" / relative, _zip(entries))
    _write(root / "Fantasy/Old/old.r00", b"the author's own file")
    _write(root / "Fantasy/Span/span.zip", _zip({"span.stl": _stl(34)}))
    _write(root / "Fantasy/Span/span.z01", b"the author's own file too")
    for n, pack in enumerate(("Wyvern", "Old", "Span", "Dash")):
        _write(root / f"Fantasy/{pack}/base.stl", _stl(40 + n))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)

    _result, listing = _looked(config, conn)

    found = _by_path(listing)
    for path in (*pieces, "Span/span.zip"):
        assert found[path].archive.verdict is Verdict.OPEN, (path, found[path].archive)
    assert not archives.one_of_a_set(root / "Fantasy/Wyvern", "Wyvern.part2.rar", "rar")
    conn.close()


def _csrf(page: str) -> str:
    return page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def _wait(jobs):
    import time

    for _ in range(500):
        if jobs.current is not None and jobs.current.status != "running":
            return jobs.current
        time.sleep(0.02)
    raise AssertionError("the job did not end")


def test_the_page_starts_its_look_and_lists_what_it_found(client):
    page = client.get(f"/admin/libraries/{STL_LIB}/archives").text
    assert f'hx-post="/admin/libraries/{STL_LIB}/archives/look" hx-trigger="load"' in page
    assert "Not yet checked." in page

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/archives/look", data={"csrf_token": _csrf(page)}, follow_redirects=False
    )
    assert looked.status_code == 303
    assert looked.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=archives"
    assert _wait(client.app.state.import_jobs).status == "succeeded"

    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/archives").text.split())
    assert "<h2>Clean up “stl_lib”</h2>" in after
    assert "9 archives in 7 packs: 5 copies, 3 to extract and 1 that does not open:" in after
    assert "Copies of what the library holds (5)" in after and "Archives to extract (3)" in after
    assert "1 of its 2 files is in “Lord of the Ridge”" in after
    assert "Archives that do not open (2)" in after and (
        "Apart from the archive, the pack holds at most pictures, documents, videos, programs or junk. "
        "The whole pack will be deleted."
    ) in after
    assert "Its pack holds models." in after
    assert "Kept as they are (2)" in after and "It needs a password." in after
    assert ">Process archives</button>" in after
    assert "—" not in after
    # The look's own lines, as every step ends on them.
    assert "Checked 12 archives in 10 packs:" in after


def test_the_step_is_first_on_the_tab_and_in_the_wizard(client):
    tab = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    rows = tab.split("<h3>Clean-up</h3>", 1)[1]
    archives = rows.index(f'id="check-about-{STL_LIB}-archives"')
    assert archives < rows.index(f'id="check-about-{STL_LIB}-extensions"')

    wizard = " ".join(client.get(f"/admin/libraries/{STL_LIB}/cleanup").text.split())
    assert frame("archives").search(wizard) and 'aria-current="step"' in wizard
