"""What other programs leave, and packs holding only videos, programs,
documents and pictures. A pack holding only videos, programs and documents is
junk; Sound Forge's `.sfk` and Orynt3D's `config.orynt3d` are junk in every
pack, and a label printer's `.lbx` is a document. An archive still keeps a
pack holding no model: what is in it is not known. Real cases, in small."""

from __future__ import annotations

import json

import pytest

from tests.unit import test_junk_at_intake as intake
from tests.unit.test_import_review import _import
from tests.unit.test_junk import _stl, _write, _zip
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import junk
from omnichest3d.execution.junk import JunkKind
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_db import schema
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import deleted_as_holding_no_model

cfg = intake.cfg

STL_LIB = 1
JPEG = b"\xff\xd8\xff\xe0 picture"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\0" * 40
SFK = b"SFPK\x01\x00\x00\x00@\x00\x00\x00" + b"\0" * 32
ORYNT3D = json.dumps({"version": 4, "scancfg": {"fileMode": 0}, "modelmeta": {"tags": []}}).encode()
LBX = b"PK\x03\x04 a P-touch label"


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    # Packs holding no model, as Models' Junk step listed them.
    _write(root / "Horror/Leatherfoot/Help.mp4", MP4)
    _write(root / "Comics/Venom Pago/Venom.mp4", MP4)
    _write(root / "Comics/Venom Pago/Venom (HQ).jpg", JPEG)
    _write(root / "Comics/Venom Pago/Venom (Description).txt", b"impresso em 3D")
    _write(root / "Software/Simplify 3D Crack/Interface.dll", b"MZ\x90\x00")
    _write(root / "Software/Simplify 3D Crack/readme.txt", b"copy it over")
    _write(root / "Fantasy/Kingdoms of Hell/Generator/Generator.exe", b"MZ\x90\x00")
    _write(root / "Fantasy/Kingdoms of Hell/ScatterBlocks/Well/README.txt", b"28mm")
    _write(root / "Fantasy/Kingdoms of Hell/photo.jpg", JPEG)
    _write(root / "Movies/TARDIS labels v2/door.lbx", LBX)
    _write(root / "Movies/TARDIS labels v2/door.jpg", JPEG)
    _write(root / "Games/Jinx/Video2.mp4.sfk", SFK)
    _write(root / "Fantasy/Loot Rewards/config.orynt3d", ORYNT3D)
    _write(root / "Fantasy/Gormund/Gormund.zip", _zip())
    # A pack with models: its program and video stay, the leftovers go.
    adventurer = root / "Fantasy/Adventurer"
    _write(adventurer / "hero.stl", _stl(1))
    _write(adventurer / "config.orynt3d", ORYNT3D)
    _write(adventurer / "Files/config.orynt3d", ORYNT3D)
    _write(adventurer / "turntable.mp4", MP4)
    _write(adventurer / "FlashPrint_3.27.0_x64.exe", b"MZ\x90\x00")
    _write(adventurer / "images/Video2.mp4.sfk", SFK)
    # Named like a leftover, and not one: it stays.
    _write(adventurer / "notes.sfk", b"not a peak file")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    yield config, conn, root
    conn.close()


def _listing(config, conn):
    folder = library_folders.folder(conn, STL_LIB)
    return junk.listing(conn, folder, junk.load(config.config_path, folder))


# --- what is what -------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Video2.mp4.sfk", "config.orynt3d", "CONFIG.ORYNT3D"])
def test_what_other_programs_leave_is_looked_at(name):
    assert junk.kind_of(name, 100) is JunkKind.PROGRAMS


@pytest.mark.parametrize(
    ("name", "head", "is_junk"),
    [
        ("Video2.mp4.sfk", SFK, True),
        ("notes.sfk", b"not a peak file", False),
        ("config.orynt3d", ORYNT3D, True),
        ("config.orynt3d", b"\xef\xbb\xbf  " + ORYNT3D, True),
        ("config.orynt3d", b"a model, maybe", False),
        ("config.orynt3d", b"{\x00\x00", False),
    ],
)
def test_their_content_says_what_goes(name, head, is_junk):
    assert junk.confirmed(name, JunkKind.PROGRAMS, head) is is_junk


def test_they_are_on_by_default_and_named_as_the_others_are():
    assert JunkKind.PROGRAMS in junk.DEFAULT_KINDS
    assert junk.KIND_LABELS[JunkKind.PROGRAMS] == "Program leftovers"
    assert "—" not in junk.KIND_HELP[JunkKind.PROGRAMS]
    for table in (junk.KIND_FILES, junk.KIND_SHORT, junk.KIND_WORD):
        assert JunkKind.PROGRAMS in table


def test_a_packs_line_names_its_videos_and_programs():
    files = [("Venom.mp4", 1), ("intro.MPG", 1), ("Interface.dll", 1), ("setup.exe", 1), ("door.lbx", 1),
             ("readme.txt", 1), ("1.jpg", 1), ("config.orynt3d", 1), ("Gormund.zip", 1), ("Gormund2.zip", 1)]

    holds, others = junk.what_it_holds(files)

    assert holds == "1 picture, 2 documents, 2 videos, 2 programs, 1 junk file, 2 other files: .zip"
    # What is neither a picture, a document nor junk, as the packs another
    # pack holds ask it: a video there is not moved, so it still counts.
    assert others == [".zip", ".mp4", ".mpg", ".dll"]
    # What keeps a pack holding no model: only the archive.
    assert junk.keeps_it(files) == [".zip"]
    assert junk.keeps_it([("a.mp4", 1), ("b.bat", 1), ("c.msi", 1), ("d.cmd", 1), ("e.lbx", 1)]) == []
    assert junk.keeps_it([("Belfort_v1", 1)]) == ["no extension"]


# --- the Junk page and its removal --------------------------------------------------


def test_delete_them_takes_the_packs_of_videos_programs_and_labels_and_lists_the_archive(library):
    config, conn, _root = library
    junk.look_for_junk(config, STL_LIB)

    listing = _listing(config, conn)

    assert {p.pack: p.holds for p in listing.going} == {
        "Jinx": "1 junk file",
        "Kingdoms of Hell": "1 picture, 1 document, 1 program",
        "Leatherfoot": "1 video",
        "Loot Rewards": "1 junk file",
        "Simplify 3D Crack": "1 document, 1 program",
        "TARDIS labels v2": "1 picture, 1 document",
        "Venom Pago": "1 picture, 1 document, 1 video",
    }
    assert {p.pack: p.why for p in listing.looking} == {"Gormund": "it holds .zip files"}
    # In the pack with models, the leftovers only.
    adventurer = {f.path: f.kind for f in listing.files}
    assert adventurer == {
        "config.orynt3d": JunkKind.PROGRAMS,
        "Files/config.orynt3d": JunkKind.PROGRAMS,
        "images/Video2.mp4.sfk": JunkKind.PROGRAMS,
    }


def test_the_removal_takes_them_and_leaves_the_pack_with_models_its_program_and_video(library):
    config, conn, root = library
    junk.look_for_junk(config, STL_LIB)

    result = junk.remove_junk(config, STL_LIB, _listing(config, conn).fingerprint, who="owner")

    assert result.finished and not result.kept and not result.failed, result.summary()
    assert sorted(result.packs_deleted) == [
        "Jinx", "Kingdoms of Hell", "Leatherfoot", "Loot Rewards", "Simplify 3D Crack", "TARDIS labels v2",
        "Venom Pago",
    ]
    assert (root / "Fantasy/Gormund/Gormund.zip").exists()
    adventurer = root / "Fantasy/Adventurer"
    assert sorted(p.relative_to(adventurer).as_posix() for p in adventurer.rglob("*") if p.is_file()) == [
        "FlashPrint_3.27.0_x64.exe", "hero.stl", "notes.sfk", "turntable.mp4",
    ]


def test_a_pack_given_something_else_since_it_was_listed_is_kept(library):
    config, conn, root = library
    junk.look_for_junk(config, STL_LIB)
    fingerprint = _listing(config, conn).fingerprint
    _write(root / "Horror/Leatherfoot/Leatherfoot.zip", _zip())

    result = junk.remove_junk(config, STL_LIB, fingerprint, who="owner")

    assert ("Leatherfoot", "it holds “Leatherfoot.zip”, put in since it was indexed") in result.kept
    assert (root / "Horror/Leatherfoot/Help.mp4").exists()


# --- on the way in ------------------------------------------------------------------


def test_a_download_of_a_video_and_a_picture_is_deleted_without_being_imported(cfg):
    intake._modelless(cfg, "delete")
    intake._download(cfg, "Batmobile.zip", {"Batmobile/Batmobile.mp4": MP4, "Batmobile/1.jpg": JPEG})
    intake._download(cfg, "Gormund.zip", {"Gormund/Gormund.rar": b"Rar!\x1a\x07\x00", "Gormund/1.jpg": JPEG})

    report = run_dry_run(cfg)

    assert deleted_as_holding_no_model(intake._plan(report, "Batmobile"))
    assert not deleted_as_holding_no_model(intake._plan(report, "Gormund"))


# --- schema 67 ----------------------------------------------------------------------


def test_schema_67_switches_them_on_where_a_library_chose_its_kinds(library):
    _config_, conn, _root = library
    with conn:
        conn.execute("UPDATE library_folders SET junk_rules = '[\"windows\"]' WHERE id = ?", (STL_LIB,))
    conn.execute("PRAGMA user_version = 66")

    schema.initialize_schema(conn)

    assert junk.kinds_of(library_folders.folder(conn, STL_LIB)) == {JunkKind.WINDOWS, JunkKind.PROGRAMS}
    # Once: a library that switches them off afterwards keeps them off.
    junk.switch_kind(conn, library_folders.folder(conn, STL_LIB), JunkKind.PROGRAMS, False)
    schema.initialize_schema(conn)
    assert junk.kinds_of(library_folders.folder(conn, STL_LIB)) == {JunkKind.WINDOWS}
