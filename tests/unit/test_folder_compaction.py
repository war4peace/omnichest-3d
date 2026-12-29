"""Folders one level too deep, compacted.

JDownloader2 extracted one library's archives into the right folder and
then added a level: a picture, `photo_2021-10-06_13-33-16.jpg`, beside one
subfolder repeating the path. A folder whose files are all pictures and
which holds one subfolder gets the subfolder's contents moved up beside
them."""

from __future__ import annotations

import errno
import io
import json
import os
import re
from pathlib import Path
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.unit.test_import_review import _import, _write_cube_stl
from tests.unit.test_library_walks import _config, _conn
from tests.unit.test_print_archive import _job
from omnichest3d.execution.print_archive import scan_print_archive
from omnichest3d import library_db, library_folders
from omnichest3d.execution import folder_compaction as compaction_mod
from omnichest3d.execution.folder_compaction import (
    IDENTICAL,
    RENAMED,
    Clash,
    CompactionRefused,
    Listing,
    compact,
    compactions,
    look_for_compactions,
    name_for_the_one_coming_up,
)
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.report.render import format_size_short
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

STL_LIB = 1
TWIN = "#02_Opal_Miniatures_Twin_Mountains_Pre_&_Unsupported"
REPEAT = "Miniatures and Terrain_Opal Miniatures_#02 Opal Miniatures Twin Mountains Pre & Unsupported"


def _picture(path, size=(4, 4), color=(200, 30, 30), kind="PNG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buffer.getvalue())
    return buffer.getvalue()


def _stl(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_cube_stl(path)


@pytest.fixture
def library(tmp_path):
    """One pack for each case one library holds."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    # JDownloader's extra level, with a model's preview beside it.
    epic = root / "Fantasy/Opal Miniatures"
    _picture(epic / TWIN / "photo_2021-10-06_13-33-16.jpg", kind="JPEG")
    _stl(epic / TWIN / REPEAT / "010 - Ancient Twin-Dragon/$Twin Badger - Arm Right.stl")
    _picture(epic / TWIN / REPEAT / "010 - Ancient Twin-Dragon/_img_/$Twin Badger - Arm Right.jpg", kind="JPEG")
    _stl(epic / TWIN / REPEAT / "011 - Twin Dragon Base/$Base.stl")
    _stl(epic / "Other Set/base.stl")
    # The pack's own folder: three pictures and one folder.
    girl = root / "Adult/Girl 11"
    for name in ("1.jpg", "2.jpg", "3.jpg"):
        _picture(girl / name, kind="JPEG")
    _stl(girl / "Yarla Noor Automata/body.stl")
    # The same picture in the subfolder: its copy goes.
    bleach = root / "Anime/Bleach"
    same = _picture(bleach / "Kanemori/1.jpg", kind="JPEG")
    (bleach / "Kanemori/Anime_Bleach_Kanemori").mkdir(parents=True)
    (bleach / "Kanemori/Anime_Bleach_Kanemori/1.jpg").write_bytes(same)
    _stl(bleach / "Kanemori/Anime_Bleach_Kanemori/kanemori.stl")
    # A different picture: larger by pixels though fewer bytes...
    jean = root / "Sorix3D/Jean Grey"
    _picture(jean / "1.png", size=(40, 30), kind="BMP")
    _picture(jean / "SORIX - Jean Grey/1.png", size=(40, 40))
    # ...and the same size in pixels, decided by bytes.
    _picture(jean / "2.png", size=(10, 10), color=(1, 1, 1))
    _picture(jean / "SORIX - Jean Grey/2.png", size=(10, 10), kind="BMP")
    _stl(jean / "SORIX - Jean Grey/jean.stl")
    # A `_large` name taken too: numbered.
    rhino = root / "Marvel/Rhino"
    _picture(rhino / "1.jpg", size=(8, 8), kind="JPEG")
    _picture(rhino / "rhino marvel sorix/1.jpg", size=(16, 16), kind="JPEG")
    _picture(rhino / "rhino marvel sorix/Marvel_Rhino_rhino marvel sorix/1.jpg", size=(32, 32), kind="JPEG")
    _picture(rhino / "rhino marvel sorix/Marvel_Rhino_rhino marvel sorix/3.jpg", kind="JPEG")
    _stl(rhino / "rhino marvel sorix/Marvel_Rhino_rhino marvel sorix/rhino.stl")
    # A chain: the folder matches again once its subfolder has moved.
    chain = root / "Movies/Chain"
    _picture(chain / "cover.webp", kind="WEBP")
    _stl(chain / "Level 1/Level 2/deep.stl")
    # A subfolder holding a folder of its own name, and a Mac's leftovers.
    morado = root / "Anime/Morado"
    _picture(morado / "1.jpg", kind="JPEG")
    (morado / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1" + b"\x00" * 40)
    _stl(morado / "morado $$special stl$$/morado $$special stl$$/morado.stl")
    _stl(morado / "morado $$special stl$$/morado $$special stl$$/base/base.stl")
    (morado / "morado $$special stl$$/notes.txt").write_bytes(b"print at 0.05")
    # A pack's own folder holding one folder and nothing else (the same
    # evening: 538 such folders in one library).
    wrapped = root / "Cosplay/Wrapped"
    _stl(wrapped / "Wrapped Inner/STL/a.stl")
    _stl(wrapped / "Wrapped Inner/STL/b.stl")
    (wrapped / "Wrapped Inner/readme.pdf").write_bytes(b"%PDF-1.4")
    # A DAZ Studio figure: left as it is - its content gives every
    # folder an icon beside it, the rule's own shape, and the content
    # folder sits beside a promo picture.
    figure = root / "_UNSORTED/Yolandra"
    _picture(figure / "promo.jpg", kind="JPEG")
    _picture(figure / "Content/People/Yolandra.png")
    (figure / "Content/People/Yolandra").mkdir(parents=True)
    (figure / "Content/People/Yolandra/Yolandra.duf").write_bytes(b"DUF")
    _picture(figure / "Content/Runtime/geometries/preview.jpg", kind="JPEG")
    _stl(figure / "Content/Runtime/geometries/Body/body.stl")
    (figure / "Content/data").mkdir(parents=True)
    (figure / "Content/data/yolandra.dsf").write_bytes(b"DSF")
    # Not the rule's: a picture beside a model and a folder, and a
    # picture beside two folders.
    _picture(root / "Games/Mixed/m.jpg", kind="JPEG")
    _stl(root / "Games/Mixed/top.stl")
    _stl(root / "Games/Mixed/parts/p.stl")
    _picture(root / "Games/Two/t.jpg", kind="JPEG")
    _stl(root / "Games/Two/a/a.stl")
    _stl(root / "Games/Two/b/b.stl")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _moves(listing):
    return [(m.pack, m.folder, m.subfolder) for m in listing.moves]


def _models(conn):
    return {row[0]: row[1] for row in conn.execute("SELECT id, relative_path FROM models")}


def _files(root, pack):
    return sorted(
        p.relative_to(root / pack).as_posix() for p in (root / pack).rglob("*") if p.is_file()
    )


def _pack_id(conn, pack):
    return conn.execute("SELECT id FROM packs WHERE stl_out_path LIKE ?", (f"%/{pack}",)).fetchone()[0]


# --- the rule ---


@pytest.mark.parametrize(
    "name,larger,taken,expected",
    [
        ("1.jpg", True, set(), "1_large.jpg"),
        ("1.jpg", False, set(), "1_small.jpg"),
        ("1.jpg", True, {"1_large.jpg"}, "1_large_2.jpg"),
        ("1.jpg", True, {"1_large.jpg", "1_large_2.jpg"}, "1_large_3.jpg"),
        ("Cover.Final.PNG", True, set(), "Cover.Final_large.PNG"),
        ("noext", False, set(), "noext_small"),
    ],
)
def test_the_one_coming_up_gets_large_or_small_and_a_number_when_that_is_taken(name, larger, taken, expected):
    assert name_for_the_one_coming_up(name, larger, set(taken)) == expected


def test_the_list_names_every_move_in_the_order_it_is_made(library):
    _config_, conn, folder, _root = library

    listing = compactions(conn, folder)

    assert _moves(listing) == [
        ("_UNSORTED/Yolandra", "Content/People", "Yolandra"),
        ("_UNSORTED/Yolandra", "Content/Runtime/geometries", "Body"),
        ("_UNSORTED/Yolandra", "Content/Runtime", "geometries"),
        ("_UNSORTED/Yolandra", "", "Content"),
        ("Adult/Girl 11", "", "Yarla Noor Automata"),
        ("Anime/Bleach", "Kanemori", "Anime_Bleach_Kanemori"),
        # The pack's own folder then holds one folder and nothing else.
        ("Anime/Bleach", "", "Kanemori"),
        ("Anime/Morado", "", "morado $$special stl$$"),
        ("Cosplay/Wrapped", "", "Wrapped Inner"),
        ("Fantasy/Opal Miniatures", TWIN, REPEAT),
        ("Marvel/Rhino", "rhino marvel sorix", "Marvel_Rhino_rhino marvel sorix"),
        ("Marvel/Rhino", "", "rhino marvel sorix"),
        ("Movies/Chain", "Level 1", "Level 2"),
        ("Movies/Chain", "", "Level 1"),
        ("Sorix3D/Jean Grey", "", "SORIX - Jean Grey"),
    ]
    rows = {(m.pack, m.subfolder): m for m in listing.moves}
    epic = rows[("Fantasy/Opal Miniatures", REPEAT)]
    assert (epic.repeats, epic.pictures, epic.models, epic.again) == (True, 1, 2, False)
    assert rows[("Anime/Bleach", "Anime_Bleach_Kanemori")].repeats is True
    assert rows[("Sorix3D/Jean Grey", "SORIX - Jean Grey")].repeats is True
    assert rows[("Adult/Girl 11", "Yarla Noor Automata")].repeats is False
    assert rows[("Adult/Girl 11", "Yarla Noor Automata")].pictures == 3
    # A folder holding one folder and nothing else is compacted first, so
    # the one above it needs one move, not two.
    assert rows[("Movies/Chain", "Level 2")].pictures == 0
    assert not any(m.again for m in listing.moves)
    wrapped = rows[("Cosplay/Wrapped", "Wrapped Inner")]
    assert (wrapped.pictures, wrapped.models, wrapped.repeats) == (0, 2, True)
    # A model moved by a folder and then by its parent: each move carries
    # it, and the total counts it once.
    assert [(m.models, m.first_moved) for m in listing.moves if m.pack == "Marvel/Rhino"] == [(1, 1), (1, 0)]
    assert {m.kept for m in listing.moves if m.pack == "_UNSORTED/Yolandra"} == {
        "it is inside a DAZ Studio or Poser figure's content, whose files are found by their paths"
    }
    assert (listing.folders, listing.packs, listing.models) == (11, 8, 11)


def test_each_name_the_folder_already_holds_is_listed_with_what_happens_to_it(library):
    _config_, conn, folder, _root = library

    clashes = {(m.pack, c.name): c for m, c in compactions(conn, folder).clashes}

    assert clashes[("Anime/Bleach", "1.jpg")].outcome == IDENTICAL
    assert clashes[("Anime/Bleach", "1.jpg")].describe() == (
        "the same picture as “1.jpg”: the copy in the subfolder is deleted"
    )
    jean = clashes[("Sorix3D/Jean Grey", "1.png")]
    assert jean.outcome == RENAMED and jean.listed
    assert jean.describe() == (
        "a different picture from “1.png”: it comes up with _large or _small added to its name, whichever it is"
    )
    assert {c.outcome for (pack, _name), c in clashes.items() if pack == "Marvel/Rhino"} == {RENAMED}


def test_the_list_reads_nothing_from_the_share(library, monkeypatch):
    """The pixels of 176 clashing pictures took 72 seconds over NFS while
    the share was busy: the list decides from the database alone."""
    _config_, conn, folder, _root = library
    monkeypatch.setattr(compaction_mod, "picture_pixels", lambda path: pytest.fail(f"read {path}"))

    compactions(conn, folder)


# --- the run ---


def _look(config):
    """The library looked at for folders one level too deep: the list the
    page draws and the run is held to."""
    looked = look_for_compactions(config, STL_LIB)
    assert looked.finished, looked.summary()
    return looked.listing


def _run(config, conn, folder, **kwargs):
    return compact(config, STL_LIB, _look(config).fingerprint, who="owner", **kwargs)


def test_compacting_moves_each_subfolder_up_and_every_model_keeps_its_id(library):
    config, conn, folder, root = library
    before = _models(conn)

    result = _run(config, conn, folder)

    assert result.finished and not result.kept, result.summary()
    assert _files(root, "Fantasy/Opal Miniatures") == [
        f"{TWIN}/010 - Ancient Twin-Dragon/$Twin Badger - Arm Right.stl",
        f"{TWIN}/010 - Ancient Twin-Dragon/_img_/$Twin Badger - Arm Right.jpg",
        f"{TWIN}/011 - Twin Dragon Base/$Base.stl",
        f"{TWIN}/photo_2021-10-06_13-33-16.jpg",
        "Other Set/base.stl",
    ]
    assert _files(root, "Adult/Girl 11") == ["1.jpg", "2.jpg", "3.jpg", "body.stl"]
    assert _files(root, "Movies/Chain") == ["cover.webp", "deep.stl"]
    after = _models(conn)
    assert set(after) == set(before)
    assert sorted(after.values()) == sorted(
        [
            f"{TWIN}/010 - Ancient Twin-Dragon/$Twin Badger - Arm Right.stl",
            f"{TWIN}/011 - Twin Dragon Base/$Base.stl",
            "Other Set/base.stl",
            "body.stl",
            "kanemori.stl",
            "jean.stl",
            "rhino.stl",
            "deep.stl",
            "morado $$special stl$$/morado.stl",
            "morado $$special stl$$/base/base.stl",
            "STL/a.stl",
            "STL/b.stl",
            "Content/Runtime/geometries/Body/body.stl",
            # The file a person opens in DAZ Studio: a model.
            "Content/People/Yolandra/Yolandra.duf",
            "top.stl",
            "parts/p.stl",
            "a/a.stl",
            "b/b.stl",
        ]
    )
    indexed = {row[0] for row in conn.execute("SELECT relative_path FROM pack_files")}
    assert f"{TWIN}/010 - Ancient Twin-Dragon/$Twin Badger - Arm Right.stl" in indexed
    assert not any(REPEAT in path for path in indexed)
    # The search finds a model where it is now.
    assert conn.execute("SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH '\"deep\"'").fetchone()[0] == 1
    assert _files(root, "Cosplay/Wrapped") == ["STL/a.stl", "STL/b.stl", "readme.pdf"]
    assert "Compacted 11 folders in 8 packs, moving 11 models up." in result.summary()
    # Nothing is left to compact but the figure.
    assert {m.pack for m in compactions(conn, folder).moves} == {"_UNSORTED/Yolandra"}


def test_the_same_picture_is_deleted_from_the_subfolder_and_the_folder_keeps_its_own(library, caplog):
    config, conn, folder, root = library
    pack = _pack_id(conn, "Anime/Bleach")
    size_before = conn.execute("SELECT size_bytes FROM packs WHERE id = ?", (pack,)).fetchone()[0]
    own = os.lstat(root / "Anime/Bleach/Kanemori/1.jpg")

    with caplog.at_level("INFO", logger="omnichest3d.deletions"):
        result = _run(config, conn, folder)

    assert _files(root, "Anime/Bleach") == ["1.jpg", "kanemori.stl"]
    assert os.lstat(root / "Anime/Bleach/1.jpg").st_ino == own.st_ino
    assert result.deleted == ["Anime/Bleach/Kanemori/Anime_Bleach_Kanemori/1.jpg"]
    rows = {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack,))}
    assert rows == {"1.jpg", "kanemori.stl"}
    size_after = conn.execute("SELECT size_bytes FROM packs WHERE id = ?", (pack,)).fetchone()[0]
    assert size_after == size_before - own.st_size
    assert "deleted" in caplog.text and "the same as" in caplog.text
    assert "Deleted 1 picture the same as the one already in the folder above." in result.summary()


def test_a_different_picture_comes_up_as_large_or_small_by_pixels_then_bytes(library):
    config, conn, folder, root = library

    result = _run(config, conn, folder)

    # 1.png: 40x40 coming up against 40x30, though fewer bytes - larger.
    # 2.png: both 10x10, the BMP coming up has more bytes - larger too.
    assert _files(root, "Sorix3D/Jean Grey") == ["1.png", "1_large.png", "2.png", "2_large.png", "jean.stl"]
    with Image.open(root / "Sorix3D/Jean Grey/1_large.png") as image:
        assert image.size == (40, 40)
    assert ("Sorix3D/Jean Grey/SORIX - Jean Grey/1.png", "1_large.png") in result.renamed


def test_a_taken_name_is_numbered(library):
    """Rhino: the inner 1.jpg is larger than the middle one, which is
    larger than the outer, so `1_large.jpg` is taken by the time the
    middle one comes up."""
    config, conn, folder, root = library

    _run(config, conn, folder)

    assert _files(root, "Marvel/Rhino") == ["1.jpg", "1_large.jpg", "1_large_2.jpg", "3.jpg", "rhino.stl"]
    with Image.open(root / "Marvel/Rhino/1_large.jpg") as image:
        assert image.size == (32, 32)
    with Image.open(root / "Marvel/Rhino/1_large_2.jpg") as image:
        assert image.size == (16, 16)


def test_a_subfolder_holding_a_folder_of_its_own_name_steps_aside_first(library):
    config, conn, folder, root = library

    result = _run(config, conn, folder)

    assert _files(root, "Anime/Morado") == [
        ".DS_Store",
        "1.jpg",
        "morado $$special stl$$/base/base.stl",
        "morado $$special stl$$/morado.stl",
        "notes.txt",
    ]
    assert not any("compacting" in p for p in _files(root, "Anime/Morado"))
    assert not result.kept


def test_a_daz_figure_is_left_as_it_is(library):
    config, conn, folder, root = library

    _run(config, conn, folder)

    assert _files(root, "_UNSORTED/Yolandra") == [
        "Content/People/Yolandra.png",
        "Content/People/Yolandra/Yolandra.duf",
        "Content/Runtime/geometries/Body/body.stl",
        "Content/Runtime/geometries/preview.jpg",
        "Content/data/yolandra.dsf",
        "promo.jpg",
    ]


def test_folders_the_rule_does_not_take_are_untouched(library):
    config, conn, folder, root = library

    _run(config, conn, folder)

    assert _files(root, "Games/Mixed") == ["m.jpg", "parts/p.stl", "top.stl"]
    assert _files(root, "Games/Two") == ["a/a.stl", "b/b.stl", "t.jpg"]


def test_two_previews_folders_become_one(library):
    config, conn, folder, root = library
    epic = root / "Fantasy/Opal Miniatures" / TWIN
    _picture(epic / "_img_/old render.jpg", kind="JPEG")
    (epic / REPEAT / "_img_").mkdir()
    _picture(epic / REPEAT / "_img_/new render.jpg", kind="JPEG")

    listing = _look(config)
    result = compact(config, STL_LIB, listing.fingerprint, who="owner")

    assert not result.kept, result.summary()
    assert sorted(p.name for p in (epic / "_img_").iterdir()) == ["new render.jpg", "old render.jpg"]
    assert not (epic / REPEAT).exists()


def test_two_previews_folders_holding_one_name_leave_the_folder_as_it_is(library):
    config, conn, folder, root = library
    epic = root / "Fantasy/Opal Miniatures" / TWIN
    _picture(epic / "_img_/render.jpg", kind="JPEG")
    _picture(epic / REPEAT / "_img_/render.jpg", kind="JPEG")

    result = _run(config, conn, folder)

    assert (epic / REPEAT / "_img_/render.jpg").is_file()
    assert result.kept == [
        (f"Fantasy/Opal Miniatures/{TWIN}/{REPEAT}", "both previews folders hold “render.jpg”")
    ]


def test_a_folder_changed_on_the_share_since_the_list_is_left_as_it_is(library):
    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    _stl(root / "Adult/Girl 11/added since.stl")
    os.rename(root / "Movies/Chain/Level 1", root / "Movies/Chain/Renamed")

    result = compact(config, STL_LIB, fingerprint, who="owner")

    kept = dict(result.kept)
    assert kept["Adult/Girl 11/Yarla Noor Automata"] == "the folder no longer holds only pictures beside its subfolder"
    assert kept["Movies/Chain/Level 1"] == "“Level 1” is no longer there"
    assert (root / "Adult/Girl 11/Yarla Noor Automata/body.stl").is_file()
    assert dict(result.kept)["Movies/Chain/Level 1/Level 2"].startswith("no such file or directory")
    assert "Left 3 folders as they were" in result.summary()


def test_a_folder_holding_nothing_or_only_a_mac_s_leftovers_does_not_count(library):
    """The database sees neither, and one library holds folders whose
    real files never arrived, only their `._` forks. A folder with a
    file the last reading did not list does count, and says so."""
    from tests.unit.mac_files import finder_state, fork

    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    girl = root / "Adult/Girl 11"
    (girl / "photos").mkdir()
    (girl / "photos/._a.jpg").write_bytes(fork())
    (girl / "photos/.DS_Store").write_bytes(finder_state())
    (girl / "empty/inside").mkdir(parents=True)
    _stl(root / "Movies/Chain/extra/not read yet.stl")

    result = compact(config, STL_LIB, fingerprint, who="owner")

    assert (girl / "body.stl").is_file() and (girl / "photos/._a.jpg").is_file() and (girl / "empty").is_dir()
    assert dict(result.kept)["Movies/Chain/Level 1"] == (
        "the folder also holds “extra”, with files the last reading of the library did not list"
    )


def test_what_a_mac_left_in_both_places_is_deleted_from_the_subfolder_once_confirmed(library, caplog):
    """A `.DS_Store` sits at every level a Mac opened, so a folder and its
    subfolder often both hold one: the subfolder's goes, once its content
    says it is what its name says, and two `__MACOSX` folders become one.
    A `.DS_Store` that is someone's notes leaves the folder as it is."""
    from tests.unit.mac_files import finder_state, fork

    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    girl = root / "Adult/Girl 11"
    (girl / ".DS_Store").write_bytes(finder_state())
    (girl / "Yarla Noor Automata/.DS_Store").write_bytes(finder_state())
    (girl / "__MACOSX").mkdir()
    (girl / "__MACOSX/._1.jpg").write_bytes(fork())
    (girl / "Yarla Noor Automata/__MACOSX").mkdir()
    (girl / "Yarla Noor Automata/__MACOSX/._body.stl").write_bytes(fork())
    chain = root / "Movies/Chain"
    (chain / ".DS_Store").write_bytes(finder_state())
    (chain / "Level 1/Level 2/.DS_Store").write_bytes(b"remember: print the base at 0.05")

    with caplog.at_level("INFO", logger="omnichest3d.deletions"):
        result = compact(config, STL_LIB, fingerprint, who="owner")

    assert _files(root, "Adult/Girl 11") == [
        ".DS_Store", "1.jpg", "2.jpg", "3.jpg", "__MACOSX/._1.jpg", "__MACOSX/._body.stl", "body.stl"
    ]
    assert result.mac_leftovers == 1 and "what a Mac leaves behind" in caplog.text
    assert dict(result.kept)["Movies/Chain/Level 1"] == (
        "“.DS_Store” is in both the folder and its subfolder, and is not what its name says"
    )
    assert (chain / "Level 1/.DS_Store").read_bytes().startswith(b"remember")
    assert "Deleted 1 file a Mac left behind in a subfolder whose folder held its own." in result.summary()


def test_a_name_the_database_still_lists_in_the_folder_is_not_moved_onto(library):
    """A row for a picture no longer on the share: the list counts it as
    the folder's, the share does not, and the run would land on it."""
    config, conn, folder, root = library
    pack = _pack_id(conn, "Sorix3D/Jean Grey")
    conn.execute(
        "INSERT INTO pack_files (pack_id, relative_path, size_bytes, mtime_ns, crc32, sha256) "
        "VALUES (?, '1_large.png', 1, 0, 0, x'00')",
        (pack,),
    )
    conn.commit()

    result = _run(config, conn, folder)

    assert dict(result.kept)["Sorix3D/Jean Grey/SORIX - Jean Grey"] == (
        "the database still lists “1_large.png” in the folder; the next reading of the library sees what is there"
    )
    assert (root / "Sorix3D/Jean Grey/SORIX - Jean Grey/1.png").is_file()


def test_a_move_the_rows_refuse_is_put_back_on_the_share(library, monkeypatch):
    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint

    def refuse(*_args, **_kwargs):
        raise sqlite3.IntegrityError("the database said no")

    monkeypatch.setattr(compaction_mod.library_db, "move_up_in_pack", refuse)

    # Every folder is left as it is, and the run finishes: one refusal no
    # longer ends it.
    result = compact(config, STL_LIB, fingerprint, who="owner")

    assert result.finished and result.moved == 0 and len(result.kept) == 11
    assert _files(root, "Adult/Girl 11") == ["1.jpg", "2.jpg", "3.jpg", "Yarla Noor Automata/body.stl"]
    assert _files(root, "Movies/Chain") == ["Level 1/Level 2/deep.stl", "cover.webp"]


class _CutOff(BaseException):
    """A kill or a restart: nothing in the run catches it."""


def _cut_off_in(monkeypatch, pack_id, *, renames=None, inside=""):
    """The next run cut off in `pack_id`'s move: after `renames` renames on
    the share of what is in `inside`, or, with None, after all of them and
    before its rows."""
    if renames is None:
        made = compaction_mod.library_db.move_up_in_pack

        def rows(conn, moving, *args, **kwargs):
            if moving == pack_id:
                raise _CutOff
            return made(conn, moving, *args, **kwargs)

        monkeypatch.setattr(compaction_mod.library_db, "move_up_in_pack", rows)
        return
    rename, done = os.rename, []

    def counted(source, target):
        if inside in str(source):
            if len(done) == renames:
                raise _CutOff
            done.append(source)
        rename(source, target)

    monkeypatch.setattr(compaction_mod.os, "rename", counted)


def _paths_not_on_disk(conn, root):
    gone = []
    for table in ("models", "pack_files"):
        for pack, relative in conn.execute(
            f"SELECT p.stl_out_path, t.relative_path FROM {table} t JOIN packs p ON p.id = t.pack_id"
        ):
            if not (Path(pack) / relative).exists():
                gone.append(f"{table}: {relative}")
    return gone


def _cut_and_press_again(config, conn, folder, monkeypatch, pack_id, **cut):
    _cut_off_in(monkeypatch, pack_id, **cut)
    with pytest.raises(_CutOff):
        _run(config, conn, folder)
    monkeypatch.undo()
    return _run(config, conn, folder)


@pytest.mark.parametrize("renames", [None, 1], ids=["after every rename", "after the first rename"])
def test_a_move_cut_off_before_its_rows_is_finished_by_the_next_press(library, monkeypatch, renames):
    """A restart between a move's renames on the share and its rows left the
    rows placing the items in the subfolder: the next press listed the move
    again and refused it - "the folder also holds “STL”, with files the last
    reading of the library did not list" - its own half-made result. It is
    finished now: the rest moved up, the pack read again, every model
    keeping its id."""
    config, conn, folder, root = library
    pack_id = _pack_id(conn, "Cosplay/Wrapped")
    before = {i: p for i, p in _models(conn).items() if p.startswith("Wrapped Inner/")}

    result = _cut_and_press_again(
        config, conn, folder, monkeypatch, pack_id, renames=renames, inside="Cosplay/Wrapped/Wrapped Inner/"
    )

    assert result.finished and not result.kept, result.summary()
    assert result.finished_late == ["Cosplay/Wrapped/Wrapped Inner"]
    assert "1 folder had been moved up in part before this run, by one cut off half-way or by hand" in result.summary()
    assert _files(root, "Cosplay/Wrapped") == ["STL/a.stl", "STL/b.stl", "readme.pdf"]
    assert not (root / "Cosplay/Wrapped/Wrapped Inner").exists()
    after = _models(conn)
    assert {i: after[i] for i in before} == {i: p.removeprefix("Wrapped Inner/") for i, p in before.items()}
    assert _paths_not_on_disk(conn, root) == []
    assert not compactions(conn, folder).to_move or {m.pack for m in compactions(conn, folder).moves} == {
        "_UNSORTED/Yolandra"
    }


def test_a_move_cut_off_after_its_subfolder_stepped_aside_is_finished(library, monkeypatch):
    """The subfolder holding a folder of its own name steps aside as
    “… (compacting)” first: a run cut off after that leaves it there, and
    the inner folder up already under the subfolder's name."""
    config, conn, folder, root = library
    pack_id = _pack_id(conn, "Anime/Morado")
    morado = "morado $$special stl$$"

    result = _cut_and_press_again(config, conn, folder, monkeypatch, pack_id)

    assert result.finished_late == [f"Anime/Morado/{morado}"], result.summary()
    assert _files(root, "Anime/Morado") == [
        ".DS_Store", "1.jpg", f"{morado}/base/base.stl", f"{morado}/morado.stl", "notes.txt"
    ]
    assert not (root / f"Anime/Morado/{morado} (compacting)").exists()
    assert _paths_not_on_disk(conn, root) == []


def test_a_move_cut_off_after_a_picture_came_up_renamed_is_settled_by_reading_its_pack(library, monkeypatch):
    """The rows still name the picture by the name it had: written as for
    any move, they would hold the folder's own name twice, so the database
    refuses them and the pack's reading alone brings them in line."""
    config, conn, folder, root = library
    pack_id = _pack_id(conn, "Sorix3D/Jean Grey")
    jean = next(i for i, p in _models(conn).items() if p.endswith("jean.stl"))

    result = _cut_and_press_again(config, conn, folder, monkeypatch, pack_id)

    assert result.finished_late == ["Sorix3D/Jean Grey/SORIX - Jean Grey"], result.summary()
    assert _models(conn)[jean] == "jean.stl"
    assert sorted(_files(root, "Sorix3D/Jean Grey")) == ["1.png", "1_large.png", "2.png", "2_large.png", "jean.stl"]
    indexed = {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}
    assert {"1.png", "1_large.png", "2.png", "2_large.png", "jean.stl"} <= indexed
    assert _paths_not_on_disk(conn, root) == []


def test_a_list_that_is_not_the_one_the_page_showed_is_refused(library):
    """The page showed one look's list; another look has replaced it."""
    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    _picture(root / "Games/Mixed/parts/q.jpg", kind="JPEG")
    os.unlink(root / "Games/Mixed/top.stl")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _look(config)

    with pytest.raises(CompactionRefused, match="changed since the page was drawn"):
        compact(config, STL_LIB, fingerprint, who="owner")

    assert (root / "Adult/Girl 11/Yarla Noor Automata/body.stl").is_file()


def test_nothing_is_compacted_before_a_look(library):
    config, _conn, _folder, root = library

    with pytest.raises(CompactionRefused, match="press Check first"):
        compact(config, STL_LIB, "", who="owner")

    assert (root / "Adult/Girl 11/Yarla Noor Automata/body.stl").is_file()


def test_the_moves_made_leave_the_record_and_pressing_again_makes_the_rest(library):
    """A stopped run leaves the list holding what it did not make: the
    page lists that, and Compact them again makes it, with no new look."""
    config, conn, folder, root = library
    listing = _look(config)
    cancel = threading.Event()

    first = compact(
        config, STL_LIB, listing.fingerprint, who="owner", cancel=cancel, on_progress=lambda _r: cancel.set()
    )

    left = compaction_mod.listing_of(compaction_mod.load(config.config_path, folder))
    assert not first.finished and len(left.to_move) == len(listing.to_move) - first.moved
    assert left.looked_at == listing.looked_at
    second = compact(config, STL_LIB, left.fingerprint, who="owner")
    assert second.finished and first.moved + second.moved == 11
    after = compaction_mod.listing_of(compaction_mod.load(config.config_path, folder))
    assert not after.to_move and len(after.kept) == 4


def test_a_read_only_library_is_refused_before_anything_moves(library, monkeypatch):
    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    monkeypatch.setattr(
        library_folders, "state", lambda conn, library: library_folders.FolderState(read_only=True, unavailable=False)
    )

    with pytest.raises(CompactionRefused, match=r"^“stl_lib” is read-only .*, so nothing in it can be compacted\.$"):
        compact(config, STL_LIB, fingerprint, who="owner")

    assert (root / "Adult/Girl 11/Yarla Noor Automata/body.stl").is_file()


def test_a_stop_finishes_the_pack_it_is_on_and_compacting_again_does_the_rest(library):
    import threading

    config, conn, folder, root = library
    cancel = threading.Event()

    def stop_after_the_first(result):
        cancel.set()

    first = _run(config, conn, folder, cancel=cancel, on_progress=stop_after_the_first)

    assert not first.finished and first.visited == 1
    assert f"Stopped after 1 of {first.total}; Compact them again finishes it." in first.summary()
    assert compactions(conn, folder).folders == 10
    second = _run(config, conn, folder)
    assert second.finished and len(first.folders) + len(second.folders) == 11


def test_a_second_copy_the_share_showed_in_the_subfolder_is_deleted_or_kept(library, monkeypatch):
    """A share that keeps one path on two disks shows the other disk's
    copy once the first has moved."""
    from tests.unit.test_share_copies import SecondDisk

    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    disk = SecondDisk(monkeypatch)
    disk.hold(root / "Adult/Girl 11/Yarla Noor Automata/body.stl")
    disk.hold(root / "Movies/Chain/Level 1/Level 2/deep.stl", data=b"another deep", mtime_ns=6_000_000_000)

    result = compact(config, STL_LIB, fingerprint, who="owner")

    assert not (root / "Adult/Girl 11/Yarla Noor Automata").exists()
    assert result.left_behind == ["Movies/Chain/Level 1/Level 2/deep.stl"]
    assert "The share still showed 1 file in a subfolder afterward" in result.summary()


def test_an_undo_never_overwrites_a_name_the_share_shows_again(library, monkeypatch, caplog):
    """The rows refuse a move, and the share shows another disk's copy
    under the name the moved file is to go back to. The undo leaves that
    copy as it is and says so, rather than write over it."""
    from tests.unit.test_share_copies import SecondDisk

    config, conn, folder, root = library
    fingerprint = _look(config).fingerprint
    girl = _pack_id(conn, "Adult/Girl 11")
    real = compaction_mod.library_db.move_up_in_pack

    def refuse(conn, pack_id, *args, **kwargs):
        if pack_id == girl:
            raise sqlite3.IntegrityError("the database said no")
        return real(conn, pack_id, *args, **kwargs)

    monkeypatch.setattr(compaction_mod.library_db, "move_up_in_pack", refuse)
    held = root / "Adult/Girl 11/Yarla Noor Automata/body.stl"
    moved = held.read_bytes()
    SecondDisk(monkeypatch).hold(held, data=b"another disk's body", mtime_ns=6_000_000_000)

    with caplog.at_level("WARNING", logger="omnichest3d.execution.folder_compaction"):
        result = compact(config, STL_LIB, fingerprint, who="owner")

    why = "its rows could not take the new paths, so everything was put back"
    assert ("Adult/Girl 11/Yarla Noor Automata", why) in result.kept
    assert held.read_bytes() == b"another disk's body"
    assert (root / "Adult/Girl 11/body.stl").read_bytes() == moved
    assert any(
        r.getMessage() == f"compacting: could not put {root / 'Adult/Girl 11/body.stl'} back as {held}: "
        "the name is there again"
        for r in caplog.records
    )
    paths = {r[0] for r in conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (girl,))}
    assert paths == {"Yarla Noor Automata/body.stl"}


@pytest.mark.parametrize(
    "pack,refused,files",
    [
        ("Anime/Bleach", "Kanemori/Anime_Bleach_Kanemori/1.jpg",
         ["1.jpg", "Anime_Bleach_Kanemori/1.jpg", "kanemori.stl"]),
        ("Adult/Girl 11", "Yarla Noor Automata/.DS_Store",
         [".DS_Store", "1.jpg", "2.jpg", "3.jpg", "Yarla Noor Automata/.DS_Store", "body.stl"]),
    ],
)
def test_a_copy_the_share_will_not_delete_is_kept_and_said_once(library, monkeypatch, caplog, pack, refused, files):
    """The folder moved up, and the copy of a picture its folder holds -
    or a Mac's `.DS_Store` beside its own - would not go: kept, with the
    share's reason, on a line of its own - not a folder left as it was,
    nor a second copy the share showed - and its row with it. A refused
    `.DS_Store` used to be said nowhere."""
    from tests.unit.mac_files import finder_state

    config, conn, folder, root = library
    (root / "Adult/Girl 11/.DS_Store").write_bytes(finder_state())
    (root / "Adult/Girl 11/Yarla Noor Automata/.DS_Store").write_bytes(finder_state())
    copy = root / pack / refused
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.fsdecode(path) == str(copy):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)

    with caplog.at_level("INFO", logger="omnichest3d.deletions"):
        result = _run(config, conn, folder)

    assert _files(root, pack) == files
    [(where, why)] = result.not_deleted
    assert where == f"{pack}/{refused}" and why.startswith("permission denied"), why
    assert result.kept == [] and result.left_behind == []
    assert result.deleted == ([] if pack == "Anime/Bleach" else ["Anime/Bleach/Kanemori/Anime_Bleach_Kanemori/1.jpg"])
    pack_id = _pack_id(conn, pack)
    rows = {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}
    assert rows == {path for path in files if not path.endswith(".DS_Store")}
    summary = result.summary()
    assert (
        f"Kept 1 file the folder above already holds, which the share would not delete: {pack}/{refused}: {why}."
    ) in summary
    assert "Left 1 folder" not in summary and "The share still showed" not in summary
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith(f"owner is deleting {copy}: while compacting, ") for m in messages)
    assert any(m.startswith(f"owner could not delete {copy}: permission denied") for m in messages), messages


# --- the page ---


# --- prints ---


def _confirm_the_print(conn, model_path, pack):
    """The one job a scan recorded, its object linked to the model by a
    person: (job id, model id)."""
    job = conn.execute("SELECT id FROM print_jobs").fetchone()[0]
    model = conn.execute("SELECT id FROM models WHERE relative_path = ?", (model_path,)).fetchone()[0]
    conn.execute(
        "UPDATE print_job_objects SET model_id = ?, pack_id = ?, link_state = 'confirmed', confirmed_at = 'x' "
        "WHERE print_job_id = ?",
        (model, _pack_id(conn, pack), job),
    )
    conn.commit()
    return job, model


def test_a_print_recorded_in_the_subfolder_follows_it(library):
    """`print_archive_paths` defaults to the libraries, so a `.gcode` in a
    pack is a print job. Its row follows the move: left at the old path,
    the next scan dropped it as a job whose file is gone - with the link a
    person confirmed - and recorded the file again as a new job."""
    config, conn, folder, root = library
    pack = root / "Cosplay/Wrapped"
    _job(pack / "Wrapped Inner/Prints", "wrapped.gcode", objects=("a.stl",))
    scan_print_archive(config)
    job, model = _confirm_the_print(conn, "Wrapped Inner/STL/a.stl", "Cosplay/Wrapped")

    result = _run(config, conn, folder)

    assert result.finished and not result.kept, result.summary()
    moved = pack / "Prints/wrapped.gcode"
    assert moved.is_file()
    assert conn.execute("SELECT path FROM print_jobs WHERE id = ?", (job,)).fetchone()[0] == str(moved)
    scan_print_archive(config)
    assert [tuple(row) for row in conn.execute("SELECT id, path FROM print_jobs")] == [(job, str(moved))]
    link = conn.execute("SELECT model_id, link_state FROM print_job_objects WHERE print_job_id = ?", (job,))
    assert tuple(link.fetchone()) == (model, "confirmed")


def test_a_subfolder_holding_one_of_its_own_name_with_a_name_in_both_moves_up(tmp_path):
    """`Cosplay/Wolf Vest` held `Wolf Vest/forarm left.stl` and `Wolf
    Vest/Wolf Vest/forarm left.stl`. Moving the subfolder up gave the
    inner file's rows the outer one's path while that row was still
    there; SQLite checks each row's UNIQUE as it goes, so the rows were
    refused, the files put back, and the run ended 3,578 moves in. A
    print job in the same place would have replaced the other's. Every
    row now lands where its file does."""
    config = _config(tmp_path, "stl_lib")
    pack = tmp_path / "stl_lib/Cosplay/Wolf Vest"
    _picture(pack / "photo5037328337458014282.jpg", kind="JPEG")
    for name in ("forarm left.stl", "chest.stl", "Wolf Vest/forarm left.stl"):
        _stl(pack / "Wolf Vest" / name)
    _job(pack / "Wolf Vest", "vest.gcode", objects=("chest.stl",))
    _job(pack / "Wolf Vest/Wolf Vest", "vest.gcode", objects=("forarm left.stl",))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    scan_print_archive(config)
    conn = _conn(config)
    try:
        ids = {path: model for model, path in _models(conn).items()}
        jobs = {path: job for job, path in conn.execute("SELECT id, path FROM print_jobs")}

        result = compact(config, STL_LIB, _look(config).fingerprint, who="owner")

        assert result.finished and not result.kept, result.summary()
        assert _files(tmp_path / "stl_lib", "Cosplay/Wolf Vest") == [
            "Wolf Vest/forarm left.stl",
            "Wolf Vest/vest.gcode",
            "chest.stl",
            "forarm left.stl",
            "photo5037328337458014282.jpg",
            "vest.gcode",
        ]
        assert _models(conn) == {
            ids["Wolf Vest/forarm left.stl"]: "forarm left.stl",
            ids["Wolf Vest/chest.stl"]: "chest.stl",
            ids["Wolf Vest/Wolf Vest/forarm left.stl"]: "Wolf Vest/forarm left.stl",
        }
        pack_id = _pack_id(conn, "Cosplay/Wolf Vest")
        indexed = {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}
        assert indexed == set(_files(tmp_path / "stl_lib", "Cosplay/Wolf Vest"))
        assert dict(conn.execute("SELECT id, path FROM print_jobs").fetchall()) == {
            jobs[str(pack / "Wolf Vest/vest.gcode")]: str(pack / "vest.gcode"),
            jobs[str(pack / "Wolf Vest/Wolf Vest/vest.gcode")]: str(pack / "Wolf Vest/vest.gcode"),
        }
        assert conn.execute("SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH '\"forarm\"'").fetchone()[0] == 2
    finally:
        conn.close()


def test_rows_refused_put_the_files_back_and_the_run_goes_on(library, monkeypatch):
    """One refusal ended one library's run with a raw error, the 4,892
    moves after it never looked at. The folder is left as it is, saying
    why, and the run goes on; the move stays on the list, so pressing
    again tries it again."""
    config, conn, folder, root = library
    real = library_db.move_up_in_pack

    def refused(conn_, pack_id, subfolder, folder_, **kwargs):
        if subfolder == "Yarla Noor Automata":
            raise sqlite3.IntegrityError("UNIQUE constraint failed: pack_files.pack_id, pack_files.relative_path")
        return real(conn_, pack_id, subfolder, folder_, **kwargs)

    monkeypatch.setattr(library_db, "move_up_in_pack", refused)
    result = _run(config, conn, folder)

    assert result.finished
    assert result.kept == [
        ("Adult/Girl 11/Yarla Noor Automata", "its rows could not take the new paths, so everything was put back")
    ]
    assert _files(root, "Adult/Girl 11") == ["1.jpg", "2.jpg", "3.jpg", "Yarla Noor Automata/body.stl"]
    assert "Yarla Noor Automata/body.stl" in _models(conn).values()
    assert "Compacted 10 folders in 7 packs, moving 10 models up." in result.summary()
    assert _files(root, "Movies/Chain") == ["cover.webp", "deep.stl"]
    left = compaction_mod.listing_of(compaction_mod.load(config.config_path, folder)).to_move
    assert [(m.pack, m.subfolder) for m in left] == [("Adult/Girl 11", "Yarla Noor Automata")]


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


def test_the_tab_says_compacting_while_the_librarys_folders_compact(client, library, monkeypatch):
    """The Libraries page's tab learnt every job of the import's slot but
    this one, so a library whose folders were being compacted was drawn
    *Imported*, in the done colour, while the panel under it said
    *Compacting folders: running*."""
    import threading

    from omnichest3d.execution.folder_compaction import Compacted
    from omnichest3d.webui.cleanup_steps import compaction as compaction_step

    entered, release = threading.Event(), threading.Event()

    def held(config, folder_id, fingerprint, **kwargs):
        entered.set()
        release.wait(10)
        return Compacted()

    monkeypatch.setattr(compaction_step, "compact", held)
    _look(library[0])
    page = client.get(f"/admin/libraries/{STL_LIB}/compaction").text
    try:
        client.post(
            f"/admin/libraries/{STL_LIB}/compaction",
            data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(page)},
            follow_redirects=False,
        )
        assert entered.wait(10)
        drawn = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    finally:
        release.set()
        _wait(client.app.state.import_jobs)

    start = drawn.index('<nav class="import-tabs"')
    tabs = drawn[start : drawn.index("</nav>", start)]
    assert 'class="import-tab import-tab-working is-selected"' in tabs
    assert "Compacting folders" in tabs and "Imported" not in tabs
    # Its row draws the run.
    row = drawn.split(f'id="check-about-{STL_LIB}-compaction"', 1)[1].split("</td>", 1)[1]
    assert "Working…" in row.split("</tr>", 1)[0]


def test_the_page_draws_from_the_last_look(client, library, monkeypatch):
    """Working the list out read every model and index row of the library
    - five and a half seconds at a library of 1.2 million files - on
    every open of the page. A look does it now, in the import's slot, and
    keeps it; the page draws from that and works nothing out."""
    from omnichest3d.execution import folder_compaction

    first = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())
    assert "Not yet checked." in first
    assert ">Check</button>" in first and "Compact them" not in first
    # Its look starts by itself once the page has loaded.
    assert f'hx-post="/admin/libraries/{STL_LIB}/compaction/look" hx-trigger="load"' in first

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/compaction/look", data={"csrf_token": _csrf(first)}, follow_redirects=False
    )

    assert looked.status_code == 303
    assert looked.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=compaction"
    assert _wait(client.app.state.import_jobs).status == "succeeded"
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page and "11 folders in 8 packs" in import_page
    step = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())
    assert (
        "Found 11 folders to compact in 8 packs, with 11 models below them. "
        "4 are left as they are: the log says why."
    ) in step
    # The page works nothing out from the database now.
    def never(*_args, **_kwargs):
        raise AssertionError("the page worked the list out")

    monkeypatch.setattr(folder_compaction, "_tree", never)
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())
    assert "<p>11 folders in 8 packs, with 11 models below them.</p>" in page
    assert "Checked: <time datetime=" in page and ">Refresh</button>" in page


def test_the_page_lists_them_and_the_button_compacts_what_it_listed(client, library):
    _config_, _conn_, _folder, root = library
    _look(library[0])

    page = client.get(f"/admin/libraries/{STL_LIB}/compaction")

    assert page.status_code == 200
    text = " ".join(page.text.split())
    assert "<p>11 folders in 8 packs, with 11 models below them.</p>" in text
    assert "Pictures with a name the folder already holds (5)" in text
    assert "the same picture as “1.jpg”: the copy in the subfolder is deleted" in text
    # The folders left as they are, one line; the log says why.
    assert "4 folders are left as they are. The log says why." in text
    assert "It is inside a DAZ Studio or Poser figure&#39;s content" not in text
    assert f"/{TWIN.replace('&', '&amp;')}/{REPEAT.replace('&', '&amp;')}</code>" in text

    done = client.post(
        f"/admin/libraries/{STL_LIB}/compaction",
        data={"csrf_token": _csrf(page.text), "fingerprint": _fingerprint(page.text)},
        follow_redirects=False,
    )

    assert done.status_code == 303 and done.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=compaction"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    assert (root / "Adult/Girl 11/body.stl").is_file()
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page
    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())
    assert "Compacted 11 folders in 8 packs, moving 11 models up." in after
    assert "Compact them" not in after and "4 folders are left as they are." in after


def test_every_finding_is_drawn_open_under_the_button(client, library):
    """Nothing folds; Compact them sits above the folders it moves."""
    _look(library[0])

    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())

    assert "<details" not in page.split("<main", 1)[1]
    assert page.index(">Compact them</button>") < page.index('id="compaction-repeating"')
    assert page.index('id="compaction-others"') < page.index('id="compaction-clashes"')
    assert ">Refresh</button>" in page and 'id="compaction-kept"' not in page


_ROW = re.compile(
    r'<tr> <td><a href="/packs/\d+"><code>([^<]*)</code></a></td> <td><code>([^<]*)</code></td> '
    r'<td class="num">([^<]*)</td> <td class="num">([^<]*)</td> </tr>'
)


def _rows(page: str) -> list[tuple[str, str, str, str]]:
    return _ROW.findall(" ".join(page.split()))


def test_a_move_is_listed_by_its_path_now_and_the_folder_its_files_end_in(client, library):
    """The tables named a move by its pack, its folder and its subfolder,
    so the path the share holds had to be put together from three columns,
    and they said neither where its files end up - 1,235 of the 8,470 moves
    in one library end higher than the folder they move into
    - nor how much it carries. Each path starts with the library's name."""
    config, _conn_, _folder, root = library
    _look(config)

    page = client.get(f"/admin/libraries/{STL_LIB}/compaction").text

    text = " ".join(page.split())
    assert (
        '<th>Current pack path</th><th>Pack path after compacting</th><th class="num">Models</th>'
        '<th class="num">Size</th>'
    ) in text
    assert "Subfolder moved up" not in text and "Refresh to see the sizes." not in text
    assert (
        "Or that sit beside a picture, <code>photo_…jpg</code>: an archive extraction process which added an "
        "extra path depth level."
    ) in text
    assert "Telegram" not in text

    def size(*paths):
        return format_size_short(sum((root / path).stat().st_size for path in paths))

    rows = _rows(page)
    assert len(rows) == 11
    deep = "Movies/Chain/Level 1/Level 2/deep.stl"
    kanemori = "Anime/Bleach/Kanemori/Anime_Bleach_Kanemori/kanemori.stl"
    for row in [
        ("stl_lib/Adult/Girl 11/Yarla Noor Automata", "stl_lib/Adult/Girl 11", "1",
         size("Adult/Girl 11/Yarla Noor Automata/body.stl")),
        # A chain: Level 2's files go into Level 1, which then moves up too,
        # so both end in the pack's own folder.
        ("stl_lib/Movies/Chain/Level 1/Level 2", "stl_lib/Movies/Chain", "1", size(deep)),
        ("stl_lib/Movies/Chain/Level 1", "stl_lib/Movies/Chain", "1", size(deep)),
        # The subfolder's copy of 1.jpg is deleted, not moved: not counted.
        ("stl_lib/Anime/Bleach/Kanemori/Anime_Bleach_Kanemori", "stl_lib/Anime/Bleach", "1",
         size(kanemori)),
        ("stl_lib/Anime/Bleach/Kanemori", "stl_lib/Anime/Bleach", "1",
         size(kanemori, "Anime/Bleach/Kanemori/1.jpg")),
        ("stl_lib/Marvel/Rhino/rhino marvel sorix/Marvel_Rhino_rhino marvel sorix",
         "stl_lib/Marvel/Rhino", "1",
         size(*(f"Marvel/Rhino/rhino marvel sorix/Marvel_Rhino_rhino marvel sorix/{name}"
                for name in ("1.jpg", "3.jpg", "rhino.stl")))),
    ]:
        assert row in rows, (row, rows)


_PATH_ROW = re.compile(r'<tr> <td><a href="/packs/\d+"><code>([^<]*)</code></a></td> <td>([^<]*)</td> </tr>')


def _section(page: str, section: str) -> str:
    start = page.index(f'id="{section}"')
    return page[start : page.index("</section>", start)]


def test_the_other_two_tables_name_each_by_its_path_now(client, library, caplog):
    """The clashing pictures and the folders left as they are named a pack, a
    folder and a subfolder apart too. Paths take `/`, as on every other page. The
    folders left as they are are the look's log lines now."""
    with caplog.at_level("INFO", logger="omnichest3d.execution.folder_compaction"):
        _look(library[0])

    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())

    assert "\\" not in page
    clashes = _section(page, "compaction-clashes")
    assert "<th>Current pack path</th><th>What happens</th>" in clashes
    assert (
        "stl_lib/Anime/Bleach/Kanemori/Anime_Bleach_Kanemori/1.jpg",
        "the same picture as “1.jpg”: the copy in the subfolder is deleted",
    ) in _PATH_ROW.findall(clashes)
    assert len(_PATH_ROW.findall(clashes)) == 5
    kept = [r.getMessage() for r in caplog.records if "is left as it is" in r.getMessage()]
    assert [line.split(": ", 1)[1].split(" is left as it is", 1)[0] for line in kept] == [
        "_UNSORTED/Yolandra/Content/People/Yolandra",
        "_UNSORTED/Yolandra/Content/Runtime/geometries/Body",
        "_UNSORTED/Yolandra/Content/Runtime/geometries",
        "_UNSORTED/Yolandra/Content",
    ]
    assert all("DAZ Studio or Poser" in line or line.rsplit(": ", 1)[1] for line in kept)
    assert "Pack</th>" not in page and "<th>Folder</th>" not in page


def test_a_clashing_picture_brought_up_by_an_earlier_move_is_named_where_it_is_now(client, library):
    """`Pack/S/T/a.jpg` comes up into `S` when `T` moves, and then clashes
    with the pack's own `a.jpg` when `S` moves: the share holds it at
    `S/T/a.jpg` until the run, not at `S/a.jpg`."""
    config, _conn_, folder, _root = library
    root = compaction_mod._Folder()
    root.files["a.jpg"] = compaction_mod._File(10, False, "a.jpg", b"ours")
    s = root.subs["S"] = compaction_mod._Folder("S")
    s.files["b.jpg"] = compaction_mod._File(5, False, "S/b.jpg", b"b")
    t = s.subs["T"] = compaction_mod._Folder("S/T")
    t.files["a.jpg"] = compaction_mod._File(20, False, "S/T/a.jpg", b"theirs")
    t.files["m.stl"] = compaction_mod._File(684, True, "S/T/m.stl")
    moves = []
    compaction_mod._plan(root, "", "Pack", 7, "Movies/Pack", Path("/nonexistent"), False, moves, set(), in_figure=False)

    assert [(m.folder, m.subfolder, [(c.name, c.outcome, c.present) for c in m.clashes]) for m in moves] == [
        ("S", "T", []),
        ("", "S", [("a.jpg", RENAMED, "S/T/a.jpg")]),
    ]
    compaction_mod.save(
        config.config_path, compaction_mod.Record(STL_LIB, str(folder.path), "2026-10-27T07:00:00+00:00", tuple(moves))
    )
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/compaction").text.split())

    assert [where for where, _ in _PATH_ROW.findall(_section(page, "compaction-clashes"))] == [
        "stl_lib/Movies/Pack/S/T/a.jpg"
    ]


def test_a_subfolder_left_as_it_is_from_two_sides_is_listed_once():
    """One library's DAZ figures in `Pack/M/M2`: `M` leaves `M2`, the
    figure's content, as it is; the pack's own folder takes `M` up and
    then, its second move, would take `M2` - left as it is again. Both
    name `M/M2` as the share holds it, and it is listed once."""
    root = compaction_mod._Folder()
    m = root.subs["M"] = compaction_mod._Folder("M")
    m2 = m.subs["M2"] = compaction_mod._Folder("M/M2")
    for content in ("People", "Runtime"):
        m2.subs[content] = compaction_mod._Folder(f"M/M2/{content}")
        m2.subs[content].files["figure.duf"] = compaction_mod._File(3, False, f"M/M2/{content}/figure.duf")
    moves = []
    compaction_mod._plan(root, "", "Pack", 7, "Movies/Pack", Path("/nonexistent"), True, moves, set(), in_figure=False)

    assert [(m.folder, m.subfolder, m.again, bool(m.kept), m.now) for m in moves] == [
        ("M", "M2", False, True, "M/M2"),
        ("", "M", False, False, "M"),
        ("", "M2", True, True, "M/M2"),
    ]
    assert [(m.folder, m.now) for m in Listing(1, tuple(moves)).kept] == [("M", "M/M2")]


def test_a_list_looked_at_before_sizes_were_kept_says_to_look_again(client, library):
    """A record of an old version has no sizes, and no present paths: the
    page draws it, with an empty cell for each size."""
    config, _conn_, _folder, _root = library
    _look(config)
    record = config.config_path / "compaction" / f"{STL_LIB}.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    for move in doc["moves"]:
        del move["size_bytes"], move["present"]
    record.write_text(json.dumps(doc), encoding="utf-8")

    page = client.get(f"/admin/libraries/{STL_LIB}/compaction").text

    rows = _rows(page)
    assert len(rows) == 11 and {size for *_, size in rows} == {""}
    assert ("stl_lib/Movies/Chain/Level 1/Level 2", "stl_lib/Movies/Chain", "1", "") in rows
    assert "Refresh to see the sizes." in " ".join(page.split())


def test_a_folder_s_second_move_is_listed_by_where_its_subfolder_is_now(monkeypatch):
    """A folder looked at again after its move can move up a subfolder
    that was a level further down before: `Twice/P/T`, listed as the
    pack's own folder's `T`. The page names it where the share holds it
    now. No real case makes it - what keeps the level below from moving
    keeps the second move too - so the first is held here."""
    root = compaction_mod._Folder()
    p = root.subs["P"] = compaction_mod._Folder("P")
    p.files["p.jpg"] = compaction_mod._File(10, False, "P/p.jpg", b"p")
    t = p.subs["T"] = compaction_mod._Folder("P/T")
    t.files["t.stl"] = compaction_mod._File(684, True)
    real, calls = compaction_mod._clashes, []

    def held_once(node, sub, subfolder, pack_dir):
        calls.append(subfolder)
        if calls == ["T"]:
            return [Clash("t.stl", "t.stl", "", why="held for the test")]
        return real(node, sub, subfolder, pack_dir)

    monkeypatch.setattr(compaction_mod, "_clashes", held_once)
    moves = []
    compaction_mod._plan(
        root, "", "Twice", 7, "Movies/Twice", Path("/nonexistent"), False, moves, set(), in_figure=False
    )

    assert [(m.folder, m.subfolder, m.again, m.kept, m.present, m.size_bytes) for m in moves] == [
        ("P", "T", False, "held for the test", "", None),
        ("", "P", False, "", "", 694),
        ("", "T", True, "", "P/T", 684),
    ]
    assert [(s.now, s.after) for s in Listing(1, tuple(moves)).shown] == [("P", ""), ("P/T", "")]


def test_an_old_page_s_button_is_refused_and_says_why(client, library):
    """A look made since the page was drawn replaced its list."""
    config, _conn_, _folder, root = library
    _look(config)
    page = client.get(f"/admin/libraries/{STL_LIB}/compaction").text
    os.unlink(root / "Games/Mixed/top.stl")
    reconcile_library(config, folder_id=None)
    _look(config)

    client.post(
        f"/admin/libraries/{STL_LIB}/compaction",
        data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(page)},
        follow_redirects=False,
    )

    job = _wait(client.app.state.import_jobs)
    assert job.status == "failed" and "changed since the page was drawn" in job.error
    assert (root / "Adult/Girl 11/Yarla Noor Automata/body.stl").is_file()


def test_the_library_lock_held_elsewhere_compacts_nothing(client, library):
    _config_, _conn_, _folder, root = library
    _look(library[0])
    page = client.get(f"/admin/libraries/{STL_LIB}/compaction").text
    client.app.state.library_lock.take("a library import", STL_LIB)

    done = client.post(
        f"/admin/libraries/{STL_LIB}/compaction",
        data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(page)},
        follow_redirects=False,
    )

    assert done.status_code == 303 and said_by(done).get("busy") == "library"
    assert (root / "Adult/Girl 11/Yarla Noor Automata/body.stl").is_file()


def test_the_import_page_links_to_it(client):
    page = client.get(f"/admin/libraries?library={STL_LIB}").text

    # A row of its own on the library's tab: its name, with its (i).
    assert f'id="check-about-{STL_LIB}-compaction"' in page


def test_a_viewer_cannot_reach_it(library):
    config, conn, _folder, _root = library
    viewer = library_db.add_user(conn, "family", "viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "family", "password": "testpass123", "csrf_token": _csrf(page)})

        assert c.get(f"/admin/libraries/{STL_LIB}/compaction", follow_redirects=False).status_code in (303, 403)
        assert c.post(
            f"/admin/libraries/{STL_LIB}/compaction",
            data={"csrf_token": "x", "fingerprint": "x"},
            follow_redirects=False,
        ).status_code in (303, 403)


def test_a_finished_move_whose_pack_cannot_be_read_again_is_said(library, monkeypatch):
    """A move cut off half-way is finished by the next press and its pack
    read again; when that reading is refused, the move stands - its rows
    may be written - and the summary says the pack was not read again,
    for the next reading of the library to settle."""
    from omnichest3d.execution import reconcile

    config, conn, folder, root = library
    pack_id = _pack_id(conn, "Cosplay/Wrapped")
    _cut_off_in(monkeypatch, pack_id, renames=1, inside="Cosplay/Wrapped/Wrapped Inner/")
    with pytest.raises(_CutOff):
        _run(config, conn, folder)
    monkeypatch.undo()

    def refused(*args, **kwargs):
        raise reconcile.ReadAgainRefused("its library is not there now")

    monkeypatch.setattr(reconcile, "read_pack_again", refused)
    result = _run(config, conn, folder)

    assert result.finished_late == ["Cosplay/Wrapped/Wrapped Inner"]
    assert result.not_read_again == [("Cosplay/Wrapped/Wrapped Inner", "its library is not there now")]
    assert "its library is not there now" in result.summary()
    assert _files(root, "Cosplay/Wrapped") == ["STL/a.stl", "STL/b.stl", "readme.pdf"]
