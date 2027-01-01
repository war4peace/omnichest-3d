"""Junk in a library.

Junk is what Windows leaves, a Mac's files that lost their dot,
unfinished downloads and backups; web shortcuts and packs holding no
model are options each library chooses. One library's cases are here in
small: a `_Base_1.stl` that is a Mac's Finder data counted as a model, a
`desktop.ini` in UTF-16, a zip without its extension in a pack holding
no model, a folder of renders inside a pack with models - never touched."""

from __future__ import annotations

import errno
import io
import logging
import os
import struct
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_folder_moves import refuse_unlink_of
from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import content_index, junk
from omnichest3d.execution.junk import JunkKind, JunkRefused, Modelless
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

STL_LIB = 1
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 56
FINDER = b"\x00\x00\x00\x01Bud1" + b"\0" * 40
FORK = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        " + b"\0" * 64
DESKTOP_INI = "[.ShellClassInfo]\r\nIconResource=C:\\icon.ico,0\r\n".encode("utf-16")


def _stl(seed: int) -> bytes:
    return b"header".ljust(80, b"\0") + struct.pack("<I", 1) + bytes((seed + i) % 251 for i in range(50))


def _zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("Belfort/a.stl", _stl(9))
    return buffer.getvalue()


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    knight = root / "Fantasy/Knight"
    _write(knight / "knight.stl", _stl(1))
    _write(knight / "Thumbs.db", OLE)
    _write(knight / "desktop.ini", DESKTOP_INI)
    _write(knight / "parts/DS_Store", FINDER)
    _write(knight / "parts/_Base_1.stl", FORK)
    _write(knight / "parts/_notes.txt", b"print at 0.05")
    _write(knight / "readme.url", b"[InternetShortcut]\r\nURL=https://www.thingiverse.com/thing:1\r\n")
    _write(knight / "knight.blend1", b"BLENDER-v300" + b"\0" * 20)
    _write(knight / "download.crdownload", b"half a file")
    _write(knight / "~$notes.docx", b"lock")
    _write(knight / "old/Thumbs.db", b"not a thumbnail database")
    _write(root / "Games/Arcade/arcade.stl", _stl(2))
    _write(root / "Games/Arcade/renders/1.jpg", b"\xff\xd8\xff\xe0 render")
    pictures = root / "Adult/Pictures Only"
    _write(pictures / "1.jpg", b"\xff\xd8\xff\xe0 one")
    _write(pictures / "2.png", b"\x89PNG\r\n\x1a\n two")
    _write(pictures / "notes.txt", b"from the vendor")
    _write(pictures / "desktop.ini", DESKTOP_INI)
    _write(root / "Adult/Hidden Zip/Belfort_v1", _zip())
    _write(root / "Adult/Hidden Zip/cover.jpg", b"\xff\xd8\xff\xe0 cover")
    # A DAZ figure's data, which its `.duf` loads: no model by itself.
    _write(root / "Adult/DAZ/hair.dsf", b'{"file_version": "0.6.0.0"}')
    _write(root / "Adult/DAZ/promo.jpg", b"\xff\xd8\xff\xe0 promo")
    _write(root / "Adult/Marked/1.jpg", b"\xff\xd8\xff\xe0 marked")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _pack(conn, root, relative):
    return library_db.find_pack_by_stl_out_path(conn, str(root / relative))


def _library(conn):
    return library_folders.folder(conn, STL_LIB)


# --- what is junk ---


@pytest.mark.parametrize(
    ("name", "size", "kind"),
    [
        ("Thumbs.db", 9_000, JunkKind.WINDOWS),
        ("DESKTOP.INI", 100, JunkKind.WINDOWS),
        ("DS_Store", 6_148, JunkKind.MAC),
        ("_DS_Store", 6_148, JunkKind.MAC),
        ("_Base_1.stl", 4_096, JunkKind.MAC),
        ("~$notes.docx", 162, JunkKind.UNFINISHED),
        ("model.stl.crdownload", 10_000_000, JunkKind.UNFINISHED),
        ("x.part", 10, JunkKind.UNFINISHED),
        ("x.tmp", 10, JunkKind.UNFINISHED),
        ("ship.blend1", 10, JunkKind.BACKUPS),
        ("ship.blend12", 10, JunkKind.BACKUPS),
        ("Printinfo.url", 113, JunkKind.SHORTCUTS),
        ("Model.lnk", 900, JunkKind.SHORTCUTS),
        ("Belma.MTL", 300, JunkKind.MATERIALS),
    ],
)
def test_a_name_says_what_to_look_at(name, size, kind):
    assert junk.kind_of(name, size) is kind


@pytest.mark.parametrize(
    "name",
    ["ship.blend", "Base_1.stl", "part1.rar", "model.stl", "desktop.ini.bak"],
)
def test_other_names_are_not_looked_at(name):
    assert junk.kind_of(name, 10) is None


def test_a_large_file_starting_with_an_underscore_is_not_looked_at():
    assert junk.kind_of("_Base_1.stl", junk.MAC_FORK_LIMIT + 1) is None


@pytest.mark.parametrize(
    ("name", "kind", "head", "is_junk"),
    [
        ("Thumbs.db", JunkKind.WINDOWS, OLE, True),
        ("Thumbs.db", JunkKind.WINDOWS, b"not a database", False),
        ("desktop.ini", JunkKind.WINDOWS, DESKTOP_INI, True),
        ("desktop.ini", JunkKind.WINDOWS, b"[.ShellClassInfo]\nIconFile=x", True),
        ("desktop.ini", JunkKind.WINDOWS, b"nozzle=0.4", False),
        # Holding nothing is junk too - but only when the whole file was
        # read.
        ("desktop.ini", JunkKind.WINDOWS, b"", True),
        ("desktop.ini", JunkKind.WINDOWS, b"\xff\xfe", True),
        ("desktop.ini", JunkKind.WINDOWS, b"\xef\xbb\xbf", True),
        ("desktop.ini", JunkKind.WINDOWS, " \r\n".encode("utf-16"), True),
        ("desktop.ini", JunkKind.WINDOWS, b" \t\r\n", True),
        ("desktop.ini", JunkKind.WINDOWS, b" " * junk.HEAD_BYTES, False),
        ("desktop.ini", JunkKind.WINDOWS, b"\x00\x00", False),
        ("DS_Store", JunkKind.MAC, FINDER, True),
        ("_Base_1.stl", JunkKind.MAC, FORK, True),
        ("_Base_1.stl", JunkKind.MAC, _stl(3), False),
        ("x.blend1", JunkKind.BACKUPS, b"BLENDER-v300", True),
        ("x.blend1", JunkKind.BACKUPS, b"\x28\xb5\x2f\xfd zstd", True),
        ("x.blend1", JunkKind.BACKUPS, b"something", False),
        ("a.url", JunkKind.SHORTCUTS, b"\xef\xbb\xbf[InternetShortcut]\r\nURL=x", True),
        ("a.url", JunkKind.SHORTCUTS, b"https://x", False),
        ("a.lnk", JunkKind.SHORTCUTS, b"L\x00\x00\x00\x01\x14\x02\x00", True),
        ("a.part", JunkKind.UNFINISHED, b"anything at all", True),
    ],
)
def test_the_content_says_what_goes(name, kind, head, is_junk):
    assert junk.confirmed(name, kind, head) is is_junk


# --- the options ---


def test_a_library_nobody_has_set_keeps_its_shortcuts_and_lists_its_packs(library):
    _config_, conn, folder, _root = library

    assert junk.kinds_of(folder) == set(junk.DEFAULT_KINDS) and JunkKind.SHORTCUTS not in junk.kinds_of(folder)
    assert junk.modelless_of(folder) is Modelless.REVIEW
    assert folder.junk_rules is None and folder.modelless_packs is None


def test_a_switch_saves_only_its_own_kind(library):
    _config_, conn, folder, _root = library

    junk.switch_kind(conn, folder, JunkKind.SHORTCUTS, True)
    junk.switch_kind(conn, _library(conn), JunkKind.BACKUPS, False)

    assert junk.kinds_of(_library(conn)) == {
        JunkKind.WINDOWS, JunkKind.MAC, JunkKind.PROGRAMS, JunkKind.UNFINISHED, JunkKind.SHORTCUTS,
        JunkKind.MATERIALS, JunkKind.EMPTY_FOLDERS,
    }


def test_schema_52_gives_every_library_the_defaults(tmp_path):
    config = _config(tmp_path, "stl_lib")
    conn = _conn(config)
    conn.execute("ALTER TABLE library_folders DROP COLUMN junk_rules")
    conn.execute("ALTER TABLE library_folders DROP COLUMN modelless_packs")
    conn.execute("PRAGMA user_version = 51")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 52
    library_folders.sync(conn, config)
    row = conn.execute("SELECT junk_rules, modelless_packs FROM library_folders").fetchone()
    assert tuple(row) == (None, None)


# --- the look ---


def test_the_look_keeps_what_is_junk_and_names_what_only_looks_like_it(library):
    config, conn, folder, root = library

    looked = junk.look_for_junk(config, STL_LIB)

    assert looked.finished
    record = junk.load(config.config_path, folder)
    found = {(f.path, f.kind) for f in record.files if f.pack_id == _pack(conn, root, "Fantasy/Knight")["id"]}
    assert found == {
        ("Thumbs.db", JunkKind.WINDOWS),
        ("desktop.ini", JunkKind.WINDOWS),
        ("parts/DS_Store", JunkKind.MAC),
        ("parts/_Base_1.stl", JunkKind.MAC),
        ("readme.url", JunkKind.SHORTCUTS),
        ("knight.blend1", JunkKind.BACKUPS),
        ("download.crdownload", JunkKind.UNFINISHED),
        ("~$notes.docx", JunkKind.UNFINISHED),
    }
    assert [(path, kind) for _pack_id, path, kind in record.not_junk] == [("old/Thumbs.db", JunkKind.WINDOWS)]
    assert "_notes.txt" not in str(record)
    # The shortcut is found, and is not called junk: a library keeps its
    # shortcuts until an admin switches them on.
    assert looked.kept == {JunkKind.SHORTCUTS} and looked.found[JunkKind.SHORTCUTS] == 1
    junk_files = sum(looked.found.values()) - 1
    assert looked.summary() == (
        f"Checked {looked.total:,} files whose names look like junk: {junk_files:,} are junk, "
        f"1 is a web shortcut, which this library keeps, and the other {looked.total - junk_files - 1:,} are not "
        "and stay."
    )


def test_a_kind_switched_on_is_junk_in_the_next_looks_summary(library):
    config, conn, folder, _root = library
    junk.switch_kind(conn, folder, JunkKind.SHORTCUTS, True)
    conn.commit()

    looked = junk.look_for_junk(config, STL_LIB)

    assert looked.kept == frozenset()
    assert "keeps" not in looked.summary()


def test_a_stopped_look_keeps_the_record_before_it(library):
    config, _conn_, folder, _root = library
    junk.look_for_junk(config, STL_LIB)
    before = junk.load(config.config_path, folder)
    cancel = threading.Event()
    cancel.set()

    looked = junk.look_for_junk(config, STL_LIB, cancel=cancel)

    assert not looked.finished and junk.load(config.config_path, folder) == before


# --- the list ---


def test_the_list_takes_the_switched_on_kinds_and_lists_the_packs_holding_no_model(library):
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)

    listing = junk.listing(conn, folder, junk.load(config.config_path, folder))

    kinds = {f.kind for f in listing.files}
    assert JunkKind.SHORTCUTS not in kinds and len(listing.files) == 8
    counts = {c.kind: (c.on, c.files) for c in listing.counts}
    assert counts[JunkKind.SHORTCUTS] == (False, 1) and counts[JunkKind.WINDOWS] == (True, 3)
    assert [p.pack for p in listing.packs] == ["DAZ", "Hidden Zip", "Marked", "Pictures Only"]
    assert listing.going == [] and listing.modelless_total == 4
    # A pack listed to look at says what its other files are ("2 other
    # files" named neither `F16.IGS` nor `F16.SLDPRT`).
    holds = {p.pack: p.holds for p in listing.packs}
    assert holds["DAZ"].endswith("1 other file: .dsf")
    assert holds["Hidden Zip"].endswith("1 other file: no extension")


def test_a_pack_of_bambu_plates_is_not_one_holding_no_model(library):
    """Its plates are print files, which a slicer opens."""
    config, conn, folder, root = library
    _write(root / "Games/Plates/Mask_plate_1.gcode.3mf", _zip())
    _write(root / "Games/Plates/front.jpg", b"\xff\xd8\xff\xe0 front")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    junk.look_for_junk(config, STL_LIB)
    plates = _pack(conn, root, "Games/Plates")
    assert library_db.list_models(conn, plates["id"]) == []

    listing = junk.listing(conn, folder, junk.load(config.config_path, folder))

    assert [p.pack for p in listing.packs] == ["DAZ", "Hidden Zip", "Marked", "Pictures Only"]


def test_a_packs_line_names_its_other_files_the_commonest_first():
    # A label printer's .lbx is a document, a program a program, and what
    # Orynt3D leaves junk: tests/unit/test_junk_programs.py.
    files = [("a.dsf", 1), ("b.dsf", 1), ("print.gcode", 1), ("F16.IGS", 1), ("F16.SLDPRT", 1),
             ("frame.f3d", 1), ("readme.pdf", 1), ("belma.mtl", 1)]

    holds, others = junk.what_it_holds(files)

    # A material file in a pack holding no model is a leftover: junk.
    assert holds == "1 document, 1 junk file, 6 other files: .dsf, .gcode, .igs, .sldprt and 1 more"
    assert others == [".dsf", ".gcode", ".igs", ".sldprt"]
    assert junk.what_it_holds([("a.gcode", 1), ("b.igs", 1)])[0] == "2 other files: .gcode, .igs"


def test_delete_them_takes_only_packs_of_pictures_documents_and_junk(library):
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    junk.look_for_junk(config, STL_LIB)

    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))

    assert [p.pack for p in listing.going] == ["Marked", "Pictures Only"]
    assert listing.going[1].holds == "2 pictures, 1 document, 1 junk file"
    assert {p.pack: p.why for p in listing.looking} == {
        "DAZ": "it holds .dsf files",
        "Hidden Zip": "it holds a file with no extension",
    }
    # The pack that goes takes its own junk with it.
    assert all(f.pack_id not in {p.pack_id for p in listing.going} for f in listing.files)


def test_what_a_person_did_to_a_pack_holding_no_model_does_not_keep_it(library):
    """An empty pack is not kept, tagged or a favorite or not. A mark, a
    tag and a cover chosen by hand go with the pack; what it holds is
    what keeps one (DAZ, Hidden Zip)."""
    config, conn, folder, root = library
    marked = _pack(conn, root, "Adult/Marked")["id"]
    user = library_db.add_user(conn, "viewer", "viewer")
    library_db.add_mark(conn, user, "favorite", pack_id=marked)
    library_db.add_mark(conn, user, "wishlist", pack_id=marked)
    library_db.add_tag_to_packs(conn, [marked], "Terrain", user_id=user)
    library_db.set_pack_cover(conn, marked, "1.jpg", "admin", "sha")
    conn.commit()
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    junk.look_for_junk(config, STL_LIB)

    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))

    assert {p.pack: (p.goes, p.why) for p in listing.packs if p.pack_id == marked} == {"Marked": (True, "")}
    assert [p.pack for p in listing.looking] == ["DAZ", "Hidden Zip"]

    result = _remove(config, conn, folder)

    assert "Marked" in result.packs_deleted, result.summary()
    assert not (root / "Adult/Marked").exists() and library_db.get_pack(conn, marked) is None
    for table in ("user_marks", "pack_tags", "pack_covers"):
        assert conn.execute(f"SELECT 1 FROM {table} WHERE pack_id = ?", (marked,)).fetchone() is None, table


# --- the removal ---


def _remove(config, conn, folder, **kwargs):
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    return junk.remove_junk(config, STL_LIB, listing.fingerprint, who="owner", **kwargs)


def test_the_removal_takes_the_junk_and_the_packs_and_nothing_else(library):
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    junk.look_for_junk(config, STL_LIB)
    knight = _pack(conn, root, "Fantasy/Knight")
    assert "parts/_Base_1.stl" in {m["relative_path"] for m in library_db.list_models(conn, knight["id"])}

    result = _remove(config, conn, folder)

    assert result.finished and not result.kept, result.summary()
    for gone in ("Thumbs.db", "desktop.ini", "parts/DS_Store", "parts/_Base_1.stl", "knight.blend1",
                 "download.crdownload", "~$notes.docx"):
        assert not (root / "Fantasy/Knight" / gone).exists(), gone
    for stays in ("knight.stl", "parts/_notes.txt", "readme.url", "old/Thumbs.db"):
        assert (root / "Fantasy/Knight" / stays).exists(), stays
    assert {m["relative_path"] for m in library_db.list_models(conn, knight["id"])} == {"knight.stl"}
    assert not conn.execute(
        "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path = 'Thumbs.db'", (knight["id"],)
    ).fetchone()
    assert not (root / "Adult/Pictures Only").exists() and _pack(conn, root, "Adult/Pictures Only") is None
    assert not (root / "Adult/Marked").exists()
    for stays in ("Adult/Hidden Zip/Belfort_v1", "Adult/DAZ/hair.dsf", "Games/Arcade/renders/1.jpg"):
        assert (root / stays).exists(), stays
    assert result.summary().startswith("Removed 7 junk files")
    assert "1 of them counted as models" in result.summary()
    assert "Deleted 2 packs holding no model." in result.summary()


def test_an_old_page_is_refused_and_nothing_goes(library):
    config, _conn_, _folder, root = library
    junk.look_for_junk(config, STL_LIB)

    with pytest.raises(JunkRefused, match="changed since the page was drawn"):
        junk.remove_junk(config, STL_LIB, "an old page", who="owner")
    assert (root / "Fantasy/Knight/Thumbs.db").exists()


def test_nothing_is_removed_before_a_look(library):
    config, _conn_, _folder, _root = library

    with pytest.raises(JunkRefused, match="press Check first"):
        junk.remove_junk(config, STL_LIB, "", who="owner")


def test_a_file_changed_since_the_look_stays_and_is_said(library):
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)
    listing = junk.listing(conn, folder, junk.load(config.config_path, folder))
    os.utime(root / "Fantasy/Knight/Thumbs.db", ns=(1, 1))

    result = junk.remove_junk(config, STL_LIB, listing.fingerprint, who="owner")

    assert ("Knight/Thumbs.db", "it changed since it was looked at") in result.kept
    assert (root / "Fantasy/Knight/Thumbs.db").exists()


def test_a_counted_model_someone_printed_stays(library):
    config, conn, folder, root = library
    knight = _pack(conn, root, "Fantasy/Knight")
    fork = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, knight["id"])}["parts/_Base_1.stl"]
    library_db.set_model_printed_status(conn, fork, "successful")
    junk.look_for_junk(config, STL_LIB)

    result = _remove(config, conn, folder)

    assert ("Knight/parts/_Base_1.stl", "deleting it would lose a printed status") in result.kept
    assert (root / "Fantasy/Knight/parts/_Base_1.stl").exists()


def test_a_pack_that_gained_a_file_since_it_was_read_stays(library):
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    junk.look_for_junk(config, STL_LIB)
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    _write(root / "Adult/Pictures Only/new.stl", _stl(5))

    result = junk.remove_junk(config, STL_LIB, listing.fingerprint, who="owner")

    assert ("Pictures Only", "it holds “new.stl”, put in since it was indexed") in result.kept
    assert (root / "Adult/Pictures Only/1.jpg").exists()


def _index_rows(conn, pack_id) -> set[str]:
    return {row[0] for row in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}


def test_a_junk_file_the_share_will_not_delete_is_kept_and_said(library):
    """Kept with the share's reason, its index row with it, and the
    pack's other junk still goes."""
    config, conn, folder, root = library
    knight = _pack(conn, root, "Fantasy/Knight")
    junk.look_for_junk(config, STL_LIB)
    with pytest.MonkeyPatch.context() as monkeypatch:
        refuse_unlink_of(monkeypatch, "Thumbs.db")
        result = _remove(config, conn, folder)

    ((where, why),) = result.kept
    assert where == "Knight/Thumbs.db" and why.startswith("it could not be removed: permission denied"), why
    assert (root / "Fantasy/Knight/Thumbs.db").exists() and "Thumbs.db" in _index_rows(conn, knight["id"])
    assert not (root / "Fantasy/Knight/desktop.ini").exists() and "desktop.ini" not in _index_rows(conn, knight["id"])
    assert result.summary().startswith("Removed 7 junk files (0.0 MB) from 2 packs")
    assert "Left as they were (1): Knight/Thumbs.db: it could not be removed: permission denied" in result.summary()


def test_a_junk_file_the_share_will_not_delete_is_said_in_the_log(library, caplog):
    """The page said it, the deletions log did not."""
    config, conn, folder, root = library
    knight = _pack(conn, root, "Fantasy/Knight")
    junk.look_for_junk(config, STL_LIB)
    with pytest.MonkeyPatch.context() as monkeypatch, caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        refuse_unlink_of(monkeypatch, "Thumbs.db")
        _remove(config, conn, folder)

    named = f"the pack “Knight” (pack {knight['id']}, {root / 'Fantasy/Knight'})"
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if named in r.getMessage()]
    assert lines[0][0] == "INFO" and lines[0][1].startswith("owner is deleting ")
    assert " junk files from " in lines[0][1]
    [(level, message)] = [line for line in lines if line[0] == "WARNING"]
    assert message.startswith("owner deleted ") and ", all but 1: Thumbs.db: permission denied" in message


def test_each_junk_file_is_named_in_the_log_before_it_goes(library, caplog):
    """The line before said "7 junk files" and their kinds, and nothing
    named the files."""
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        _remove(config, conn, folder)

    lines = [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"]
    going = "owner is deleting 7 junk files from the pack “Knight”"
    [before] = [i for i, line in enumerate(lines) if line.startswith(going)]
    named = sorted(lines[before + 1 : before + 8])
    assert named == sorted(
        f"owner is deleting {gone} from Knight"
        for gone in ("Thumbs.db", "desktop.ini", "parts/DS_Store", "parts/_Base_1.stl", "knight.blend1",
                     "download.crdownload", "~$notes.docx")
    )
    assert lines[before + 8].startswith("owner deleted 7 junk files from the pack “Knight”")


def test_a_junk_file_that_cannot_be_read_is_kept_with_why(library, monkeypatch):
    """Looked at again before it goes: a file the share will not open is
    kept with the reason, not taken for gone."""
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)
    unreadable = root / "Fantasy/Knight/desktop.ini"
    real = junk._read_head

    def read_head(path):
        if path == unreadable:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real(path)

    monkeypatch.setattr(junk, "_read_head", read_head)

    result = _remove(config, conn, folder)

    ((where, why),) = result.kept
    assert where == "Knight/desktop.ini" and why.startswith("input/output error (file, mode "), why
    assert unreadable.exists() and not (root / "Fantasy/Knight/Thumbs.db").exists()


def test_a_pack_holding_no_model_whose_folder_will_not_go_is_named_and_stays(library, monkeypatch):
    """Deleted as Delete pack deletes one, and stopped as it stops: named
    with why, its row brought in line with what is left."""
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    pictures = _pack(conn, root, "Adult/Pictures Only")
    junk.look_for_junk(config, STL_LIB)
    refuse_unlink_of(monkeypatch, "2.png")

    result = _remove(config, conn, folder)

    ((where, why),) = result.failed
    assert where == "Pictures Only" and "permission denied" in why, why
    assert [p.name for p in (root / "Adult/Pictures Only").iterdir()] == ["2.png"]
    assert library_db.get_pack(conn, pictures["id"]) is not None
    assert _index_rows(conn, pictures["id"]) == {"2.png"}
    assert result.packs_deleted == ["Marked"]
    assert "Not deleted (1): Pictures Only: " in result.summary()


def test_a_stop_between_packs_leaves_the_rest_for_another_press(library):
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    junk.look_for_junk(config, STL_LIB)
    cancel = threading.Event()

    result = _remove(config, conn, folder, cancel=cancel, on_progress=lambda _result: cancel.set())

    assert not result.finished and "Remove them again finishes it." in result.summary()
    assert (root / "Adult/Pictures Only").exists()
    _remove(config, conn, folder)
    assert not (root / "Adult/Pictures Only").exists()


def _mac_only(config, conn, root):
    """A pack whose every model is a Mac's fork - as 1,176 live files were
    - read and indexed like the rest."""
    for name in ("_Arm.stl", "_Leg.stl"):
        _write(root / "Fantasy/Mac Only" / name, FORK)
    reconcile_library(config, folder_id=None)
    content_index.index_library(config, folder_id=STL_LIB)
    pack = _pack(conn, root, "Fantasy/Mac Only")
    assert len(library_db.list_models(conn, pack["id"])) == 2 and pack["files_indexed_at"]
    return pack


def test_a_pack_the_removal_emptied_goes_at_the_next_press(library):
    """Its forks went, their index rows with them, and the list read "no
    row" as "not read yet": the pack was listed for a look for ever, over
    an empty folder. Read and found empty, it goes as a pack of pictures
    does."""
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    _mac_only(config, conn, root)
    junk.look_for_junk(config, STL_LIB)

    first = _remove(config, conn, folder)

    assert not (root / "Fantasy/Mac Only/_Arm.stl").exists()
    assert "“Mac Only” holds nothing now, and is listed with the packs holding no model." in first.summary()
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    emptied = next(p for p in listing.packs if p.pack == "Mac Only")
    assert (emptied.goes, emptied.holds, emptied.why) == (True, "no files, or only what a Mac leaves behind", "")

    second = _remove(config, conn, folder)

    assert second.packs_deleted == ["Mac Only"], second.summary()
    assert not (root / "Fantasy/Mac Only").exists() and _pack(conn, root, "Fantasy/Mac Only") is None


def test_a_pack_no_pass_has_read_is_still_listed_for_a_look(library):
    """No row and never read: what it holds is not known, so it is not
    deleted on the strength of an empty list."""
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    _write(root / "Adult/Unread/1.jpg", b"\xff\xd8\xff\xe0 unread")
    reconcile_library(config, folder_id=None)
    junk.look_for_junk(config, STL_LIB)

    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))

    unread = next(p for p in listing.packs if p.pack == "Unread")
    assert (unread.goes, unread.why) == (False, "it holds nothing the index has read")


def test_a_library_keeping_its_packs_holding_no_model_says_the_emptied_one_is_kept(library):
    config, conn, folder, root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "keep")
    _mac_only(config, conn, root)
    junk.look_for_junk(config, STL_LIB)

    result = _remove(config, conn, folder)

    assert "“Mac Only” holds nothing now. This library keeps packs holding no model." in result.summary()
    assert (root / "Fantasy/Mac Only").is_dir() and _pack(conn, root, "Fantasy/Mac Only") is not None


def test_forgetting_a_library_forgets_its_look(library):
    config, _conn_, folder, _root = library
    junk.look_for_junk(config, STL_LIB)

    junk.forget(config.config_path, STL_LIB)

    assert junk.load(config.config_path, folder) is None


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


def _fingerprint(html):
    return html.split('name="fingerprint" value="', 1)[1].split('"', 1)[0]


def _wait(runner, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def test_the_page_looks_then_lists_then_removes_what_it_listed(client, library):
    _config_, _conn_, _folder, root = library

    first = " ".join(client.get(f"/admin/libraries/{STL_LIB}/junk").text.split())
    assert "Not yet checked." in first
    # Its look starts by itself, by the page once loaded.
    assert f'hx-post="/admin/libraries/{STL_LIB}/junk/look" hx-trigger="load"' in first
    assert "Remove them" not in first

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(first)}, follow_redirects=False
    )
    assert looked.status_code == 303 and looked.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=junk"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page and "8 junk files in 2 packs" in import_page

    page = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    text = " ".join(page.split())
    assert "<p>8 junk files in 2 packs:" in text
    # Named like junk and not: one line, the log naming each.
    assert "1 file named like junk is something else, and stays. The log names each." in text
    assert "old/Thumbs.db" not in text

    switched = client.post(
        f"/admin/libraries/{STL_LIB}/junk/modelless",
        data={"csrf_token": _csrf(page), "choice": "delete"},
        headers={"HX-Request": "true"},
    )
    body = " ".join(switched.text.split())
    assert switched.status_code == 200 and body.startswith('<div id="junk"')
    assert "Packs that go (2)" in body and "Packs to review (2)" in body
    assert "<p>7 junk files in 1 pack, and 2 packs holding no model:" in body

    done = client.post(
        f"/admin/libraries/{STL_LIB}/junk/remove",
        data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(switched.text)},
        follow_redirects=False,
    )
    assert done.status_code == 303 and done.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=junk"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    assert not (root / "Fantasy/Knight/Thumbs.db").exists() and not (root / "Adult/Pictures Only").exists()
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page
    # The step draws the removal's own result, and has nothing left to do.
    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/junk").text.split())
    assert '<section class="cleanup-result" role="status"> <p>Removed 7 junk files' in after
    assert "Nothing here is junk by this library's choices." in after and "Remove them" not in after


def test_nothing_on_the_step_is_folded_and_its_button_is_above_what_it_takes(client, library):
    """No folds; what goes is drawn open under Remove them, so a long list
    pushes nothing that matters down; the packs to look at are links,
    without pictures."""
    _config_, conn, folder, _root = library
    first = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(first)})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    library_db.set_library_folder_modelless_packs(conn, folder.id, Modelless.DELETE.value)
    conn.commit()

    page = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    body = page[page.index('<div id="junk"'):]
    assert "<details" not in body
    button = body.index(">Remove them</button>")
    assert button < body.index("<h3>Packs that go (2)</h3>") < body.index("<h3>Junk files")
    looking = body[body.index('id="junk-looking"'):]
    assert "<img" not in looking.split("</section>")[0]
    assert "Named like junk" not in body


def _rows(html, table_id):
    section = html.split(f'id="{table_id}"', 1)[1].split("</table>", 1)[0]
    return section.split("<tbody>", 1)[1].split("<tr")[1:]


def test_every_row_names_its_pack_and_each_kind_its_short_name(client, library):
    """A pack's name was drawn on its first row only, gone from sight as its
    rows scrolled by; it is on every row, with its link. Each switch has a
    short name, and what it covers shows while the pointer is over it
    (Blender backups and Empty folders need none); a row's kind is its
    switch's."""
    _config_, conn, _folder, root = library
    first = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(first)})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    knight = _pack(conn, root, "Fantasy/Knight")["id"]

    page = client.get(f"/admin/libraries/{STL_LIB}/junk").text

    rows = _rows(page, "junk-file-list")
    assert len(rows) == 8
    assert all('<td><a href="/packs/' in row for row in rows)
    assert sum(f'<a href="/packs/{knight}">Knight</a>' in row for row in rows) == 7
    switches = " ".join(page.split("What counts as junk here", 1)[1].split("</section>", 1)[0].split())
    for kind, label, tip in [
        ("windows", "Windows leftovers", "Thumbs.db, desktop.ini"),
        ("mac", "Mac leftovers", "DS_Store, Finder data"),
        ("unfinished", "Partial files",
         "Unfinished downloads and temporary files: .crdownload, .part, .tmp, ~$name, "
         "and a preview this tool left half-written"),
        ("backups", "Blender backups", None),
        ("shortcuts", "Web shortcuts: .url, .lnk", None),
        ("materials", "Unused materials", "An OBJ model&#39;s material file that no model uses: .mtl"),
        ("empty_folders", "Empty folders", None),
    ]:
        switch = switches.split(f'name="kind" value="{kind}"', 1)[1].split("</label>", 1)[0]
        opening = switch.split('<span class="setting-switch"', 1)[1].split(">", 1)[0]
        assert opening == (f' title="{tip}"' if tip else ""), kind
        assert switch.endswith(f'<label for="junk-kind-{kind}">{label}'), kind
    kinds = {row.split('<td class="junk-table-kind">', 1)[1].split("<", 1)[0] for row in rows}
    assert kinds == {"Windows leftover", "Mac leftover", "Partial file", "Blender backup"}


def test_a_switch_drawn_disabled_says_what_it_covers_and_why(client, library):
    """While Remove them runs the switch's pop-up names the kind's files
    first, then why it cannot change."""
    from omnichest3d.webui import library_lock

    lock = client.app.state.library_lock
    assert lock.take(library_lock.JUNK, STL_LIB) is None
    try:
        page = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    finally:
        lock.release(library_lock.JUNK, STL_LIB)

    why = "Remove them is running: no option can change until it has finished."
    windows = page.split('name="kind" value="windows"', 1)[1].split("</label>", 1)[0]
    assert f'title="Thumbs.db, desktop.ini\n{why}"' in windows
    backups = page.split('name="kind" value="backups"', 1)[1].split("</label>", 1)[0]
    assert f'<span class="setting-switch" title="{why}">' in backups


def test_the_choice_for_packs_holding_no_model_is_said_with_the_choice(client, library):
    """Headed by a count, the choice read as empty. The count stays on the
    list of the packs; under Keep them, where none is listed, the step
    says how many are kept."""
    _config_, conn, folder, _root = library
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/junk").text.split())
    assert "<span>Packs holding no model:</span>" in page and "<h3>Packs to review (4)</h3>" in page
    assert 'value="review" checked' in page and "This library keeps" not in page

    library_db.set_library_folder_modelless_packs(conn, folder.id, Modelless.KEEP.value)
    conn.commit()
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/junk").text.split())

    assert 'value="keep" checked' in page and "Packs to review" not in page
    assert "This library keeps its 4 packs holding no model." in page


def test_every_picture_on_the_junk_page_carries_the_moment_it_was_drawn(client, library):
    """A picture addressed bare would show a cover chosen again as it was
    for the browser's week. The packs that go are pictured (the packs to
    look at are links): each by its cover, the moment it was drawn in the
    address."""
    from tests.unit.test_webui_pack_cover import _PNG, drawn_pictures

    _config_, conn, _folder, root = library
    covered = [_pack(conn, root, relative)["id"] for relative in ("Adult/Pictures Only", "Adult/Marked")]
    for pack_id in covered:
        # Drawn by the reading: the picture a pack that goes is drawn by.
        library_db.set_pack_cover(conn, pack_id, "1.jpg", "first_image", "sha")
        library_db.record_pack_cover_thumbnail(conn, pack_id, _PNG)
    first = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    client.post(f"/admin/libraries/{STL_LIB}/junk/look", data={"csrf_token": _csrf(first)})
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    library_db.set_library_folder_modelless_packs(conn, _folder.id, Modelless.DELETE.value)
    conn.commit()

    urls = drawn_pictures(client.get(f"/admin/libraries/{STL_LIB}/junk").text)

    for pack_id in covered:
        drawn = "".join(ch for ch in library_db.get_pack_cover_generated_at(conn, pack_id) if ch.isdigit())
        assert f"/packs/{pack_id}/cover?v={drawn}" in urls
    assert [url for url in urls if "?v=" not in url] == []


def test_a_junk_switch_is_refused_while_its_removal_runs(client, library):
    """A running action disables its own settings. Remove them removes by
    the kinds and the option for packs holding no model as they were when
    it started, so a switch saved meanwhile was shown saved and not done.
    The options are drawn disabled while it runs, and a switch posted
    anyway is not saved: the body comes back as it was, saying so."""
    from omnichest3d.webui import library_lock

    _config_, conn, _folder, _root = library
    lock = client.app.state.library_lock
    assert lock.take(library_lock.JUNK, STL_LIB) is None
    try:
        page = client.get(f"/admin/libraries/{STL_LIB}/junk").text
        assert 'id="junk-kind-windows" name="value" value="on" checked disabled>' in page
        assert 'name="choice" value="delete" disabled>' in page
        kind = client.post(
            f"/admin/libraries/{STL_LIB}/junk/kind",
            data={"csrf_token": _csrf(page), "kind": "windows", "value": "off"},
            headers={"HX-Request": "true"},
        )
        modelless = client.post(
            f"/admin/libraries/{STL_LIB}/junk/modelless",
            data={"csrf_token": _csrf(page), "choice": "delete"},
            headers={"HX-Request": "true"},
        )
    finally:
        lock.release(library_lock.JUNK, STL_LIB)

    said = "Not saved. Remove them is running: no option can change until it has finished."
    for answer in (kind, modelless):
        assert answer.status_code == 200 and said in answer.text
    assert 'id="junk-kind-windows" name="value" value="on" checked disabled>' in kind.text
    library = _library(conn)
    assert JunkKind.WINDOWS in junk.kinds_of(library) and junk.modelless_of(library) is Modelless.REVIEW
    # Once it has finished, the same switch saves.
    page = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    assert "disabled" not in page.split("Packs holding no model", 1)[0].split("What counts as junk here", 1)[1]
    client.post(
        f"/admin/libraries/{STL_LIB}/junk/kind",
        data={"csrf_token": _csrf(page), "kind": "windows", "value": "off"},
        headers={"HX-Request": "true"},
    )
    assert JunkKind.WINDOWS not in junk.kinds_of(_library(conn))


def test_remove_waits_for_a_look(client, library):
    # Packs holding no model come from the database, so the page lists
    # them before any look - and the removal, which needs one, is not
    # offered until there is one.
    _config_, conn, folder, _root = library
    library_db.set_library_folder_modelless_packs(conn, folder.id, Modelless.DELETE.value)

    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/junk").text.split())

    assert "Remove them" not in page and "Packs that go" not in page
    assert "Not yet checked." in page and 'hx-trigger="load"' in page


def test_a_switch_saves_without_javascript_too(client, library):
    _config_, conn, _folder, _root = library
    page = client.get(f"/admin/libraries/{STL_LIB}/junk").text

    r = client.post(
        f"/admin/libraries/{STL_LIB}/junk/kind",
        data={"csrf_token": _csrf(page), "kind": "shortcuts", "value": ["off", "on"]},
        follow_redirects=False,
    )

    assert r.status_code == 303 and r.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=junk"
    assert JunkKind.SHORTCUTS in junk.kinds_of(_library(conn))


def test_the_import_page_links_to_it(client):
    page = client.get(f"/admin/libraries?library={STL_LIB}").text

    # A row of its own on the library's tab: its name, with its (i).
    assert '<th scope="row">Junk</th>' in page and '<td class="import-check-about"><span class="help">' in page


def test_the_library_lock_held_elsewhere_removes_nothing(client, library):
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)
    page = client.get(f"/admin/libraries/{STL_LIB}/junk").text
    client.app.state.library_lock.take("a library import", STL_LIB)

    done = client.post(
        f"/admin/libraries/{STL_LIB}/junk/remove",
        data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(page)},
        follow_redirects=False,
    )

    assert done.status_code == 303 and said_by(done).get("busy") == "library"
    assert (root / "Fantasy/Knight/Thumbs.db").exists()


def test_a_viewer_cannot_reach_it(library):
    config, conn, _folder, _root = library
    viewer = library_db.add_user(conn, "family", "viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "family", "password": "testpass123", "csrf_token": _csrf(page)})

        assert c.get(f"/admin/libraries/{STL_LIB}/junk", follow_redirects=False).status_code in (303, 403)
        for action, data in (("kind", {"kind": "mac"}), ("modelless", {"choice": "delete"}), ("look", {}),
                             ("remove", {"fingerprint": "x"})):
            r = c.post(f"/admin/libraries/{STL_LIB}/junk/{action}", data={"csrf_token": "x", **data},
                       follow_redirects=False)
            assert r.status_code in (303, 403), action


# --- empty folders ---


def _index(conn, root, relative):
    pack = _pack(conn, root, relative)
    content_index.index_pack(conn, pack["id"], root / relative)
    return pack


def test_the_removal_takes_the_folders_it_empties_up_to_the_pack(library):
    """A `Textures/` holding one material file no model uses, a `Scans/`
    holding a `Thumbs.db` and a `Deep/` holding a `desktop.ini`. The
    removal must not take the files and leave the empty folders."""
    config, conn, folder, root = library
    knight = root / "Fantasy/Knight"
    _write(knight / "Textures/wood.mtl", b"newmtl wood\nKd 0.5 0.3 0.1\n")
    _write(knight / "Scans/Thumbs.db", OLE)
    _write(knight / "Scans/Deep/desktop.ini", DESKTOP_INI)
    _index(conn, root, "Fantasy/Knight")
    junk.look_for_junk(config, STL_LIB)

    result = _remove(config, conn, folder)

    for gone in ("Textures", "Scans"):
        assert not (knight / gone).exists(), gone
    assert (knight / "knight.stl").is_file() and (knight / "parts/_notes.txt").is_file()
    assert (knight / "old/Thumbs.db").is_file()  # not a thumbnail database: it stays, and its folder
    assert "Removed 3 empty folders." in result.summary()


def test_the_look_finds_the_empty_folders_already_there_and_the_removal_takes_them(library):
    config, conn, folder, root = library
    (root / "Fantasy/Knight/Empty/Deeper").mkdir(parents=True)
    (root / "Games/Arcade/blank").mkdir()
    (root / "Games/Arcade/renders/old").mkdir()

    looked = junk.look_for_junk(config, STL_LIB)

    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    assert {(listing.names[f.pack_id], f.path) for f in listing.empty_folders} == {
        ("Knight", "Empty"), ("Arcade", "blank"), ("Arcade", "renders/old"),
    }
    count = next(c for c in listing.counts if c.kind is JunkKind.EMPTY_FOLDERS)
    assert (count.on, count.files, count.packs) == (True, 3, 2)
    assert looked.summary().endswith(" It found 3 empty folders.")

    result = _remove(config, conn, folder)

    for gone in ("Fantasy/Knight/Empty", "Games/Arcade/blank", "Games/Arcade/renders/old"):
        assert not (root / gone).exists(), gone
    assert (root / "Games/Arcade/renders/1.jpg").is_file() and (root / "Games/Arcade").is_dir()
    assert "Removed 3 empty folders." in result.summary()


def test_an_empty_folder_given_a_file_since_is_kept(library, caplog):
    """Walked again before it goes: a file put in since the look keeps it,
    whether or not the index has read the file - and the deletions log
    says so."""
    config, conn, folder, root = library
    (root / "Fantasy/Knight/Empty/Deeper").mkdir(parents=True)
    (root / "Games/Arcade/blank").mkdir()
    junk.look_for_junk(config, STL_LIB)
    _write(root / "Fantasy/Knight/Empty/Deeper/new.stl", _stl(7))
    _write(root / "Games/Arcade/blank/read.stl", _stl(8))
    _index(conn, root, "Games/Arcade")

    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    assert [f.path for f in listing.empty_folders] == ["Empty"]
    assert listing.changed == 1  # the one the index has read a file in
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config, conn, folder)

    assert (root / "Fantasy/Knight/Empty/Deeper/new.stl").is_file()
    assert (root / "Games/Arcade/blank/read.stl").is_file()
    assert ("Knight/Empty", "it holds something now") in result.kept
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(
        m.startswith("owner could not delete 1 empty folder from the pack “Knight”")
        and m.endswith(": Empty: it holds something now")
        for m in warned
    ), warned


def test_a_recorded_empty_folder_that_is_a_file_now_is_kept_and_said(library):
    """junk._still_empty's *it is not a folder now*."""
    config, conn, folder, root = library
    (root / "Fantasy/Knight/Empty").mkdir()
    junk.look_for_junk(config, STL_LIB)
    (root / "Fantasy/Knight/Empty").rmdir()
    _write(root / "Fantasy/Knight/Empty", b"a file under the folder's name")

    result = _remove(config, conn, folder)

    assert (root / "Fantasy/Knight/Empty").is_file()
    assert ("Knight/Empty", "it is not a folder now") in result.kept


def test_a_library_that_keeps_empty_folders_keeps_them(library):
    config, conn, folder, root = library
    (root / "Fantasy/Knight/Empty").mkdir()
    junk.switch_kind(conn, folder, JunkKind.EMPTY_FOLDERS, False)

    looked = junk.look_for_junk(config, STL_LIB)
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    _remove(config, conn, folder)

    assert looked.summary().endswith(" It found 1 empty folder, which this library keeps.")
    assert not listing.empty_folders
    assert (root / "Fantasy/Knight/Empty").is_dir()


def _said_removed(caplog) -> list[str]:
    """The empty folders the deletions log names as going: one deletion
    per pack, its line before naming each."""
    said = []
    for r in caplog.records:
        head, _, names = r.getMessage().partition(": ")
        if " is deleting " in head and " empty folder" in head:
            said.extend(names.split(", "))
    return said


def _recorded(config, folder) -> set[tuple[int, str]]:
    return {(f.pack_id, f.path) for f in junk.load(config.config_path, folder).files}


def test_the_page_lists_nothing_the_removal_took_and_a_second_press_removes_nothing(library, caplog):
    """After a removal the page must not go on listing the empty folders
    above Remove them - an empty folder has no row to lose - nor count
    the files as changed or gone since, and a second press must not log
    each folder removed a second time."""
    config, conn, folder, root = library
    (root / "Fantasy/Knight/Empty/Deeper").mkdir(parents=True)
    (root / "Games/Arcade/blank").mkdir()
    junk.look_for_junk(config, STL_LIB)
    knight = _pack(conn, root, "Fantasy/Knight")
    os.utime(root / "Fantasy/Knight/desktop.ini", ns=(1, 1))  # changed since the look: it stays

    first = _remove(config, conn, folder)

    assert "Removed 2 empty folders." in first.summary()
    assert ("Knight/desktop.ini", "it changed since it was looked at") in first.kept
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    assert listing.empty_folders == []
    assert [f.path for f in listing.junk_files] == ["desktop.ini"]  # what the removal kept
    assert listing.changed == 0
    recorded = _recorded(config, folder)
    assert (knight["id"], "desktop.ini") in recorded and (knight["id"], "readme.url") in recorded  # a kind kept
    assert (knight["id"], "Thumbs.db") not in recorded and (knight["id"], "Empty") not in recorded

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        second = _remove(config, conn, folder)

    assert _said_removed(caplog) == []
    assert second.summary().startswith("Nothing was removed.\n"), second.summary()
    assert "Gone already" not in second.summary()


def test_a_recorded_file_or_empty_folder_gone_already_is_not_said_removed(library, caplog):
    config, conn, folder, root = library
    (root / "Games/Arcade/blank").mkdir()
    (root / "Games/Arcade/still").mkdir()
    junk.look_for_junk(config, STL_LIB)
    (root / "Games/Arcade/blank").rmdir()  # by hand, after the look
    (root / "Fantasy/Knight/Thumbs.db").unlink()

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config, conn, folder)

    assert [m for m in _said_removed(caplog) if "blank" in m] == []
    assert len(_said_removed(caplog)) == 1  # "still", which was there
    assert "Removed 1 empty folder." in result.summary()
    assert "Already missing, so not removed: 1 junk file and 1 empty folder." in result.summary()
    arcade, knight = _pack(conn, root, "Games/Arcade"), _pack(conn, root, "Fantasy/Knight")
    recorded = _recorded(config, folder)
    assert (arcade["id"], "blank") not in recorded and (knight["id"], "Thumbs.db") not in recorded


def test_a_stopped_removal_leaves_the_record_without_what_it_took(library):
    config, conn, folder, root = library
    (root / "Games/Arcade/blank").mkdir()  # Arcade's pack is the first the removal takes
    junk.look_for_junk(config, STL_LIB)
    cancel = threading.Event()

    result = _remove(config, conn, folder, cancel=cancel, on_progress=lambda _result: cancel.set())

    assert not result.finished and not (root / "Games/Arcade/blank").exists()
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    left = {(listing.names[f.pack_id], f.path) for f in listing.files}
    assert ("Arcade", "blank") not in left and ("Knight", "Thumbs.db") in left
    assert listing.changed == 0


def test_a_look_taken_since_the_removal_began_keeps_its_own_record(library):
    config, _conn_, folder, _root = library
    junk.look_for_junk(config, STL_LIB)
    old = junk.load(config.config_path, folder)
    junk.look_for_junk(config, STL_LIB)
    newer = junk.load(config.config_path, folder)
    assert newer.looked_at != old.looked_at

    junk._record_without(config.config_path, folder, old, {(f.pack_id, f.path, f.kind) for f in old.files})

    assert junk.load(config.config_path, folder).files == newer.files


def test_what_counts_as_an_empty_folder(tmp_path):
    pack = tmp_path / "Pack"
    (pack / "a/b/c").mkdir(parents=True)
    (pack / "d/e").mkdir(parents=True)
    (pack / "d/f.txt").write_bytes(b"x")
    (pack / "g").mkdir()
    (pack / "g/link").symlink_to(pack / "a")
    (pack / "h/_img_").mkdir(parents=True)

    assert [folder for folder, _ in junk.empty_folders(pack)] == ["a", "d/e", "h"]
    assert junk.empty_folders(pack / "a/b/c") == []  # never the pack's own folder


def test_a_download_brings_no_empty_folder_into_the_library(tmp_path):
    """The sweep on the way in takes the folders a download brings empty
    when the library counts them as junk, and says so in the journal."""
    root = tmp_path / "Pack"
    _write(root / "model.stl", _stl(1))
    (root / "Supports/Left").mkdir(parents=True)
    _write(root / "Old/Thumbs.db", OLE)

    swept = junk.sweep_tree(root, frozenset(junk.DEFAULT_KINDS))

    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == ["model.stl"]
    assert swept.describe() == "1 junk file removed (1 Windows), and 1 folder that held only junk, and 1 empty folder"
    kept = tmp_path / "Kept"
    (kept / "Supports").mkdir(parents=True)
    assert junk.sweep_tree(kept, frozenset(junk.DEFAULT_KINDS) - {JunkKind.EMPTY_FOLDERS}).empty
    assert (kept / "Supports").is_dir()


# --- previews left half-written ---

HOUR_AND_A_BIT = 3_700


def _aged(path, seconds_ago: int) -> None:
    then = time.time() - seconds_ago
    os.utime(path, (then, then))


def _half_written(root, relative, seconds_ago=HOUR_AND_A_BIT, data=b"\xff\xd8\xff\xe0 half a preview"):
    path = root / relative
    _write(path, data)
    _aged(path, seconds_ago)
    return path


@pytest.mark.parametrize(
    ("path", "is_one"),
    [
        ("_img_/.knight.jpg.k2j_h4g5.partial", True),
        ("parts/_img_/.Dragon.stl.jpg.abcdefgh.partial", True),
        ("_img_/Videos/turn.poster.jpg.partial", True),
        ("_img_/turn.poster.jpg.partial", True),
        (".knight.jpg.k2j3h4g5.partial", False),  # not in an `_img_` folder
        ("renders/.knight.jpg.k2j3h4g5.partial", False),
        ("_img_/.knight.jpg.short.partial", False),
        ("_img_/knight.jpg.k2j3h4g5.partial", False),  # a preview's is dot-named
        ("_img_/knight.jpg", False),
        ("_img_/.knight.jpg.k2j3h4g5.partial/x", False),
    ],
)
def test_what_is_a_preview_left_half_written(path, is_one):
    assert junk.half_written_preview(path) is is_one


def test_the_names_the_tool_writes_under_are_the_ones_the_look_knows(tmp_path, monkeypatch):
    """The look knows a half-written preview by its name, which two other
    modules give it: a preview's staging name, and a poster frame's."""
    from omnichest3d import previews_folder
    from omnichest3d.execution import thumbnailing

    img = tmp_path / "Pack/_img_"
    img.mkdir(parents=True)
    staged = []

    def cut_off(src, dst):
        staged.append(os.path.relpath(src, tmp_path / "Pack"))
        raise OSError(errno.EIO, "the power went")

    monkeypatch.setattr(thumbnailing.os, "replace", cut_off)
    with pytest.raises(OSError):
        thumbnailing._write_preview(img / "knight.jpg", b"\xff\xd8\xff\xe0")
    assert len(staged) == 1 and junk.half_written_preview(staged[0]), staged
    assert junk.half_written_preview(previews_folder.poster_of("Videos/turn.mp4") + ".partial")


def test_a_preview_left_half_written_an_hour_ago_is_a_partial_file_and_goes(library, caplog):
    """A power cut left the file for good: nothing but a worker's death
    removed one. A fresh one may be a running backfill's, and stays."""
    config, conn, folder, root = library
    knight = _pack(conn, root, "Fantasy/Knight")
    old = _half_written(root, "Fantasy/Knight/_img_/.knight.jpg.k2j3h4g5.partial")
    poster = _half_written(root, "Games/Arcade/_img_/Videos/turn.poster.jpg.partial")
    fresh = _half_written(root, "Fantasy/Knight/parts/_img_/._Base_1.stl.jpg.abcdefgh.partial", seconds_ago=60)

    looked = junk.look_for_junk(config, STL_LIB)

    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))
    written = [(listing.names[f.pack_id], f.path, f.kind) for f in listing.junk_files if "_img_" in f.path]
    assert written == [
        ("Arcade", "_img_/Videos/turn.poster.jpg.partial", JunkKind.UNFINISHED),
        ("Knight", "_img_/.knight.jpg.k2j3h4g5.partial", JunkKind.UNFINISHED),
    ]
    assert listing.changed == 0
    assert looked.half_written == 2
    assert looked.summary().endswith(" It found 2 previews left half-written.")

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config, conn, folder)

    assert not old.exists() and not poster.exists() and fresh.is_file()
    assert not (root / "Games/Arcade/_img_").exists()  # it held only the leftover
    assert knight["id"] in result.packs_cleaned
    said = [r.getMessage() for r in caplog.records]
    assert any(m.endswith("is deleting _img_/.knight.jpg.k2j3h4g5.partial from Knight") for m in said), said
    assert all("_img_" not in f.path for f in junk.load(config.config_path, folder).files)


def test_a_half_written_preview_changed_since_the_look_stays(library):
    config, conn, folder, root = library
    path = _half_written(root, "Fantasy/Knight/_img_/.knight.jpg.k2j3h4g5.partial")
    junk.look_for_junk(config, STL_LIB)
    path.write_bytes(b"\xff\xd8\xff\xe0 more of it")

    result = _remove(config, conn, folder)

    assert path.is_file()
    assert ("Knight/_img_/.knight.jpg.k2j3h4g5.partial", "it changed since it was looked at") in result.kept


def test_a_library_that_keeps_partial_files_keeps_the_half_written_previews(library):
    config, conn, folder, root = library
    junk.switch_kind(conn, folder, JunkKind.UNFINISHED, False)
    path = _half_written(root, "Fantasy/Knight/_img_/.knight.jpg.k2j3h4g5.partial")

    looked = junk.look_for_junk(config, STL_LIB)
    listing = junk.listing(conn, _library(conn), junk.load(config.config_path, folder))

    assert looked.summary().endswith(
        " It found 1 preview left half-written, which this library keeps as partial files."
    )
    assert all("_img_" not in f.path for f in listing.files)
    count = next(c for c in listing.counts if c.kind is JunkKind.UNFINISHED)
    assert not count.on and count.files == 3  # the download, the `~$` lock file and the preview
    _remove(config, conn, folder)
    assert path.is_file()


def test_a_file_the_index_holds_in_img_is_never_a_half_written_preview(library):
    """An archive can carry an `_img_` in, and what it brought is the
    author's: the index holds it, and the look leaves it be, whatever
    its name."""
    config, conn, folder, root = library
    knight = _pack(conn, root, "Fantasy/Knight")
    path = _half_written(root, "Fantasy/Knight/_img_/.cover.jpg.authors1.partial")
    found = path.stat()
    library_db.write_pack_files(
        conn, knight["id"],
        [library_db.IndexedFile("_img_/.cover.jpg.authors1.partial", found.st_size, found.st_mtime_ns, 0, b"\0" * 32)],
    )

    looked = junk.look_for_junk(config, STL_LIB)

    assert looked.half_written == 0
    assert all("_img_" not in f.path for f in junk.load(config.config_path, folder).files)


# --- a refresh's look takes discovery's walk ---


def _tricky_pack(root):
    """A pack holding every case the two walks must agree on."""
    pack = root / "Pack"
    (pack / "a/b/c").mkdir(parents=True)  # empty, three deep: `a` is named
    (pack / "d/e").mkdir(parents=True)
    _write(pack / "d/f.txt", b"x")  # `d` holds a file, `d/e` is empty
    (pack / "g").mkdir()
    (pack / "g/link").symlink_to(pack / "a")  # a link is something
    (pack / "h/_img_").mkdir(parents=True)
    (pack / "i").mkdir()
    (pack / "i/broken").symlink_to(pack / "nowhere")  # so is a broken one
    _write(pack / "j/.nfs00000000deadbeef0001", b"held open")  # a locked leftover is something
    os.makedirs(os.fsencode(pack / "k") + b"/Caf\xe9")  # a folder named in no UTF-8 is something
    _write(pack / "m/model.stl", _stl(3))
    _half_written(pack, "m/_img_/.model.stl.jpg.abcdefgh.partial")
    _half_written(pack, "m/_img_/turn.poster.jpg.partial", seconds_ago=60)
    (pack / "m/_img_/.linked.jpg.abcdefgh.partial").symlink_to(pack / "m/model.stl")  # never a link
    return pack


def test_a_packs_walk_finds_what_the_junk_walk_finds(tmp_path):
    """Discovery's walk of a pack names the same empty folders and
    half-written previews as the Junk look's own walk, so the look can
    take them from it."""
    from omnichest3d.execution.pack_scan import scan_pack

    pack = _tricky_pack(tmp_path)
    half_written: list = []
    failed: list = []
    walked = [folder for folder, _ in junk.empty_folders(pack, failed, half_written)]

    scan = scan_pack(pack)
    seen = junk.walked_of(scan)

    assert walked == ["a", "d/e", "h"]
    assert list(scan.empty_folders) == walked
    assert seen.empty_folders == scan.empty_folders
    assert sorted(seen.half_written) == sorted(half_written)
    assert sorted(path for path, _size, _time in seen.half_written) == [
        "m/_img_/.model.stl.jpg.abcdefgh.partial", "m/_img_/turn.poster.jpg.partial"
    ]
    assert seen.unreadable == len(failed) == 0
    assert junk.walked_of(scan_pack(pack / "d/e")) == junk.Walked()  # most packs: one note for them all


def test_a_folder_neither_walk_can_list_is_not_empty_and_counted_once(tmp_path, monkeypatch):
    """A folder the walk cannot list may hold anything: the folder above it
    is not empty to either walk, and each counts it as unreadable."""
    from omnichest3d.execution.pack_scan import scan_pack

    pack = tmp_path / "Pack"
    (pack / "outer/locked/inner").mkdir(parents=True)
    (pack / "empty").mkdir()
    locked = str(pack / "outer/locked")
    real_scandir = os.scandir

    def scandir(path="."):
        if os.fspath(path) == locked:
            raise PermissionError(errno.EACCES, "Permission denied", locked)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    failed: list = []
    walked = junk.empty_folders(pack, failed)
    seen = junk.walked_of(scan_pack(pack))

    assert [folder for folder, _ in walked] == ["empty"]
    assert seen.empty_folders == ("empty",)
    assert seen.unreadable == len(failed) == 1


def test_a_look_given_the_walk_keeps_the_record_its_own_walk_keeps(library, monkeypatch):
    """The same empty folders, previews and times, without walking a pack
    the walk saw. A pack it did not see - one a Run brought in after - is
    walked as before."""
    from omnichest3d.execution.pack_scan import scan_pack

    config, conn, folder, root = library
    (root / "Fantasy/Knight/Supports/Left").mkdir(parents=True)
    (root / "Games/Arcade/empty").mkdir()
    _half_written(root, "Fantasy/Knight/_img_/.knight.jpg.k2j3h4g5.partial")
    _half_written(root, "Games/Arcade/_img_/Videos/turn.poster.jpg.partial", seconds_ago=60)
    junk.look_for_junk(config, STL_LIB)
    own = junk.load(config.config_path, folder)

    walks = junk.Walks()
    packs = {row["id"]: row["stl_out_path"] for row in conn.execute("SELECT id, stl_out_path FROM packs")}
    for path in packs.values():
        walks.note(Path(path), scan_pack(Path(path)))
    arcade = str(root / "Games/Arcade")
    del walks.packs[arcade]  # not seen by the walk
    walked_again = _watch_the_walk(monkeypatch)

    looked = junk.look_for_junk(config, STL_LIB, walked=walks)
    given = junk.load(config.config_path, folder)

    assert walked_again == [arcade]
    assert sorted(given.files, key=_key) == sorted(own.files, key=_key)
    assert {(f.path, f.kind) for f in given.files if f.kind is JunkKind.EMPTY_FOLDERS or "_img_" in f.path} == {
        ("Supports", JunkKind.EMPTY_FOLDERS),
        ("empty", JunkKind.EMPTY_FOLDERS),
        ("_img_/.knight.jpg.k2j3h4g5.partial", JunkKind.UNFINISHED),
    }
    assert given.unreadable == own.unreadable == 0
    assert looked.walked == looked.packs == len(packs)


def _key(f):
    return (f.pack_id, f.path, f.kind)


def _watch_the_walk(monkeypatch) -> list[str]:
    """The packs the look walks for itself, as they are walked."""
    walked = []
    real = junk.empty_folders

    def watched(pack_dir, *args):
        walked.append(str(pack_dir))
        return real(pack_dir, *args)

    monkeypatch.setattr(junk, "empty_folders", watched)
    return walked


def test_a_preview_is_judged_half_written_by_its_age_when_the_walk_saw_it(library):
    """An hour old at the look, and fifty minutes old when the walk saw
    it: then it may have been a running backfill's, so it is not listed."""
    from omnichest3d.execution.pack_scan import scan_pack

    config, conn, folder, root = library
    _half_written(root, "Fantasy/Knight/_img_/.knight.jpg.k2j3h4g5.partial", seconds_ago=HOUR_AND_A_BIT)
    knight = root / "Fantasy/Knight"
    walks = junk.Walks()
    walks.note(knight, scan_pack(knight))

    walks.started_ns = time.time_ns() - 10 * 60 * 1_000_000_000
    assert junk.look_for_junk(config, STL_LIB, walked=walks).half_written == 0

    walks.started_ns = time.time_ns()
    assert junk.look_for_junk(config, STL_LIB, walked=walks).half_written == 1


def test_a_refresh_walks_no_pack_again_for_its_junk_look(library, monkeypatch):
    """Its Clean-up checks stage takes the empty folders from the Discover
    stage's walk, and says what it found as before; a leg that begins
    after Discover has no walk to take, and its look walks."""
    from omnichest3d.execution import library_import as import_mod
    from omnichest3d.webui import cleanup
    from contextlib import nullcontext


    config, conn, folder, root = library
    (root / "Fantasy/Knight/Supports/Left").mkdir(parents=True)
    walked_again = _watch_the_walk(monkeypatch)
    tracker = import_mod.ImportTracker()

    import_mod.run_library_import(
        config,
        tracker,
        start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED,
        folder_id=STL_LIB,
        checks=cleanup.refresh_checks(config, folder, hold=nullcontext),
    )

    stages = {s.key: s for s in tracker.stages()}
    assert walked_again == []
    assert tracker.walked is None  # dropped once the checks have it
    assert "Supports" in {f.path for f in junk.load(config.config_path, folder).files}
    assert any(line.startswith("Junk: ") and line != "Junk: nothing to do." for line in stages["checks"].lines)

    # The same checks, in a leg with no Discover before them.
    for check in cleanup.refresh_checks(config, folder, hold=nullcontext):
        check.run(None, None)
    packs = conn.execute("SELECT COUNT(*) FROM packs WHERE folder_id = ?", (STL_LIB,)).fetchone()[0]
    assert len(walked_again) == packs


def test_a_refresh_resumed_after_its_discovery_walks_for_its_junk_look(library, monkeypatch):
    """A walk from before a pause is not taken after it: the library may
    have changed in between, so the resumed leg's look walks."""
    from omnichest3d.execution import library_import as import_mod
    from omnichest3d.webui import cleanup
    from contextlib import nullcontext


    config, conn, folder, _root = library
    tracker = import_mod.ImportTracker()
    real_index = import_mod._index

    def paused_index(config, tracker, cancel, conn):
        tracker.pause_requested = True  # what the Pause route sets before it cancels
        cancel.set()
        return []

    monkeypatch.setattr(import_mod, "_index", paused_index)
    import_mod.run_library_import(
        config, tracker, cancel=threading.Event(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED,
        folder_id=STL_LIB, checks=cleanup.refresh_checks(config, folder, hold=nullcontext),
    )
    assert tracker.walked is not None  # the paused leg's walk
    monkeypatch.setattr(import_mod, "_index", real_index)
    walked_again = _watch_the_walk(monkeypatch)

    import_mod.run_library_import(
        config, tracker, start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED,
        folder_id=STL_LIB, checks=cleanup.refresh_checks(config, folder, hold=nullcontext),
    )

    assert {s.key: s.status for s in tracker.stages()}["checks"] == "done"
    packs = conn.execute("SELECT COUNT(*) FROM packs WHERE folder_id = ?", (STL_LIB,)).fetchone()[0]
    assert len(walked_again) == packs
