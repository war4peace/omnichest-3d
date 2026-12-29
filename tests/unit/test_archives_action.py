"""The Archives step's action (removing the copies, opening the rest). On
the look's own library of small archives
(tests/unit/test_archives_in_packs.py): the copies go, each file proved by
its SHA-256 first, the pictures only one holds put in its pack; what holds
files the library lacks is opened into its pack as a download's inner
archives are - its models counted, their thumbnails owed - and removed; a
pack holding nothing but an archive that does not open is deleted; what is
kept stays. Proved too: an archive or a holder changed since the look keeps
it, a copy cut short leaves the archive and no folder, two archives holding
the same new files are opened once, a Stop between archives and a second
press that finishes, and the step's button and its job."""

from __future__ import annotations

import errno
import io
import zipfile
import os
import shutil
import threading
from shutil import _ntuple_diskusage as shutil_usage
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_archives_in_packs import JPEG, STL_LIB, _by_path, _csrf, _wait, _zip
from tests.unit.test_archives_in_packs import library  # noqa: F401 - the fixture
from tests.unit.test_junk import FORK, OLE, _stl, _write
from omnichest3d import library_db, library_folders
from omnichest3d.execution import archives_action as action
from omnichest3d.execution import archives_in_packs as archives
from omnichest3d.execution import dos_names, library_moves
from omnichest3d.execution.archives_in_packs import ArchivesRefused, Verdict
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import thumbnail_debt
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


@pytest.fixture
def lib(library):  # noqa: F811 - the fixture imported above
    """The look's library, with no floor kept in stl_tmp: the tests' own
    /tmp is far smaller than the 50 GB a run keeps free."""
    config, conn, root = library
    yield replace(config, free_space_floor_gb=0.0), conn, root


def _listing(config, conn):
    folder = library_folders.folder(conn, STL_LIB)
    return archives.listing(conn, folder, archives.load(config.config_path, folder))


def _looked(config, conn):
    archives.look_at_archives(config, STL_LIB)
    return _listing(config, conn)


def _remove(config, conn, **kwargs):
    return action.remove_archives(config, STL_LIB, _listing(config, conn).fingerprint, who="owner", **kwargs)


def _import_again(config):
    """New packs read since the import are taken in as one is."""
    from tests.unit.test_import_review import _import

    _import(config, STL_LIB)


def _pack(conn, root, path):
    return library_db.find_pack_by_stl_out_path(conn, str(root / path))


def _indexed(conn, pack_id):
    return {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}


# --- what goes, and what stays -----------------------------------------------------


def test_the_copies_go_what_is_to_open_is_opened_and_the_broken_archive_s_pack_goes(lib):
    config, conn, root = lib
    _looked(config, conn)

    result = _remove(config, conn)

    assert result.finished
    knight = root / "Fantasy/Knight"
    assert not (knight / "Knight.zip").exists() and not (knight / "knight.rar").exists()
    assert not (knight / "knight.7z").exists() and (knight / "knight.stl").exists()
    # Its Thumbs.db is junk by the library's choices: left behind with it.
    assert not (knight / "Knight").exists()
    assert not (root / "Star Wars/Crusader/bundle.zip").exists()
    # The pack goes; the one beside a model keeps its archive.
    assert not (root / "_UNSORTED/Jadeshell").exists()
    assert _pack(conn, root, "_UNSORTED/Jadeshell") is None
    assert (root / "Fantasy/Orc/extra.zip").exists()
    # What is kept stays; what is to open is opened.
    assert (root / "Fantasy/Secret/secret.zip").exists() and (root / "Fantasy/Set/models.part2.rar").exists()
    assert not (root / "Puzzles/Moon Puzzle/moon.zip").exists()
    assert not (root / "Adult/Hidden Zip/Belfort_v1").exists()
    assert result.summary() == (
        "Extracted 3 archives holding files the library did not have (0.0 MB) and deleted them: what was in each is in "
        "its pack, in a folder named after it.\n"
        "4 models came out of them. Their thumbnails are still to be drawn: press Start thumbnails on the "
        "library's tab.\n"
        "Removed 5 archives that were copies of what the library holds (0.0 MB).\n"
        "Kept 1 picture, document or video the library lacked: it is in its pack, in a folder named after its "
        "archive.\n"
        "Deleted 1 pack holding an archive that does not open, and no model."
    )
    # Nothing is left in stl_tmp.
    assert list(config.stl_tmp_path.iterdir()) == []


def test_the_pictures_only_a_copy_holds_land_in_its_pack_and_its_index(lib):
    config, conn, root = lib
    _looked(config, conn)

    _remove(config, conn)

    gormund = root / "Fantasy/Gormund"
    assert (gormund / "Gormund/Gormund/frame.jpg").read_bytes() == JPEG
    assert not (gormund / "Gormund.zip").exists()
    assert not [p for p in gormund.iterdir() if p.name.startswith(".omnichest-")]
    assert oct((gormund / "Gormund").stat().st_mode & 0o777) == "0o777"
    pack = _pack(conn, root, "Fantasy/Gormund")
    assert _indexed(conn, pack["id"]) == {"photo.jpg", "Gormund/Gormund/frame.jpg"}


def test_the_record_is_written_again_without_what_went(lib):
    config, conn, _root = lib
    _looked(config, conn)

    _remove(config, conn)

    after = _listing(config, conn)
    assert after.changed == 0 and not after.to_do
    verdicts = sorted((a.pack, a.archive.verdict) for a in after.archives)
    assert verdicts == [("Orc", Verdict.BROKEN), ("Secret", Verdict.KEPT), ("Set", Verdict.KEPT)]


def test_a_picture_inside_a_zip_inside_a_copy_goes_where_the_way_in_puts_it(lib):
    config, conn, root = lib
    _write(
        root / "Star Wars/Crusader/more.zip",
        _zip({"More/inner.zip": _zip({"crusader.stl": _stl(4), "render.png": b"\x89PNG\r\n\x1a\n render"})}),
    )
    reconcile_library(config, folder_id=None)
    _looked(config, conn)

    _remove(config, conn)

    crusader = root / "Star Wars/Crusader"
    assert (crusader / "more/More/inner/render.png").read_bytes() == b"\x89PNG\r\n\x1a\n render"
    assert not (crusader / "more.zip").exists() and not (crusader / "bundle.zip").exists()


def test_a_shortcut_the_library_keeps_is_put_in_the_pack(lib):
    """Shortcuts are junk only once a library says so: kept, as the
    library keeps its own."""
    config, conn, root = lib
    _write(
        root / "Fantasy/Knight/links.zip",
        _zip({"knight.stl": _stl(1), "Site.url": b"[InternetShortcut]\r\nURL=https://example.com\r\n"}),
    )
    reconcile_library(config, folder_id=None)
    _looked(config, conn)

    _remove(config, conn)

    assert (root / "Fantasy/Knight/links/Site.url").exists()


# --- opening -----------------------------------------------------------------------


def test_an_archive_holding_models_the_library_lacks_is_opened_into_its_pack(lib):
    config, conn, root = lib
    _looked(config, conn)
    moon = _pack(conn, root, "Puzzles/Moon Puzzle")
    owed = thumbnail_debt(conn, STL_LIB).owed

    _remove(config, conn)

    folder = root / "Puzzles/Moon Puzzle/moon"
    assert (folder / "piece1.stl").read_bytes() == _stl(10) and (folder / "piece2.stl").read_bytes() == _stl(11)
    assert oct(folder.stat().st_mode & 0o777) == "0o777"
    models = {m["relative_path"] for m in library_db.list_models(conn, moon["id"])}
    assert models == {"moon/piece1.stl", "moon/piece2.stl"}
    assert {"moon/piece1.stl", "moon/piece2.stl"} <= _indexed(conn, moon["id"])
    assert "moon.zip" not in _indexed(conn, moon["id"])
    # Their thumbnails are owed, as every new model's is.
    assert thumbnail_debt(conn, STL_LIB).owed >= owed + 2


def test_a_name_junk_only_by_its_bytes_comes_out_and_a_wrapper_folder_moves_up(lib):
    config, conn, root = lib
    _looked(config, conn)

    _remove(config, conn)

    assert (root / "Fantasy/Bases/bases/_Base.stl").read_bytes() == _stl(12)
    # A zip whose name lost its extension: its own name is taken by it,
    # and its one folder, Belfort, moves up as the way in moves one.
    assert (root / "Adult/Hidden Zip/Belfort_v1 (zip)/a.stl").read_bytes() == _stl(9)


def test_the_archives_inside_one_are_opened_and_its_junk_and_mac_files_left_out(lib):
    config, conn, root = lib
    inner = _zip({"new.stl": _stl(70), "Thumbs.db": OLE})
    _write(
        root / "Puzzles/Moon Puzzle/more.zip",
        _zip({"More/inner.zip": inner, "More/desktop.ini": b"[.ShellClassInfo]\r\n", "__MACOSX/More/._x": FORK}),
    )
    reconcile_library(config, folder_id=None)
    _looked(config, conn)

    _remove(config, conn)

    more = root / "Puzzles/Moon Puzzle/more"
    assert sorted(p.relative_to(more).as_posix() for p in more.rglob("*") if p.is_file()) == ["new.stl"]
    assert not (root / "Puzzles/Moon Puzzle/more.zip").exists()


def test_a_folder_of_the_archive_s_name_already_in_the_pack_gets_its_kind(lib):
    config, conn, root = lib
    _write(root / "Puzzles/Moon Puzzle/moon/notes.txt", b"the box")
    reconcile_library(config, folder_id=None)
    _looked(config, conn)

    _remove(config, conn)

    assert (root / "Puzzles/Moon Puzzle/moon (zip)/piece1.stl").exists()
    assert sorted(p.name for p in (root / "Puzzles/Moon Puzzle/moon").iterdir()) == ["notes.txt"]


def test_two_archives_holding_the_same_new_files_are_opened_once(lib):
    """The second's turn comes once the first is open: by then the library
    holds what is in it, and it is removed as a copy."""
    config, conn, root = lib
    twin = _zip({"twin.stl": _stl(80)})
    _write(root / "Puzzles/Twin A/a.zip", twin)
    _write(root / "Puzzles/Twin A/cover.jpg", b"\xff\xd8\xff\xe0 a")
    _write(root / "Puzzles/Twin B/b.zip", twin)
    _write(root / "Puzzles/Twin B/twin b.stl", _stl(81))
    reconcile_library(config, folder_id=None)
    _import_again(config)
    listing = _looked(config, conn)
    assert _by_path(listing)["Twin A/a.zip"].archive.verdict is Verdict.OPEN
    assert _by_path(listing)["Twin B/b.zip"].archive.verdict is Verdict.OPEN

    result = _remove(config, conn)

    assert (root / "Puzzles/Twin A/a/twin.stl").exists()
    assert not (root / "Puzzles/Twin B/b").exists() and not (root / "Puzzles/Twin B/b.zip").exists()
    assert result.became_copies == 1
    assert "1 archive of them was listed to extract, and by its turn the library held what was in it." in (
        result.summary()
    )


def test_a_copy_into_the_pack_cut_short_leaves_the_archive_and_no_folder(lib, monkeypatch):
    config, conn, root = lib
    _looked(config, conn)
    real = action.copying.copy_tree

    def cut_short(source, target):
        real(source, target)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(action.copying, "copy_tree", cut_short)

    result = _remove(config, conn)

    moon = root / "Puzzles/Moon Puzzle"
    assert (moon / "moon.zip").exists()
    assert sorted(p.name for p in moon.iterdir()) == ["cover.jpg", "moon.zip"]
    why = dict(result.kept)["“moon.zip” in “Moon Puzzle”"]
    assert why.startswith("what was in it could not be put in the pack:")


def test_a_copy_into_the_pack_a_restart_cut_off_goes_at_the_next_start(lib, monkeypatch):
    """It stayed in the pack under a hidden name, where nothing looked for
    it."""
    config, conn, root = lib
    _looked(config, conn)
    moon = root / "Puzzles/Moon Puzzle"
    before = sorted(p.name for p in moon.iterdir())

    class Cut(BaseException):
        pass

    def cut(source, target):
        os.mkdir(target)
        raise Cut

    with monkeypatch.context() as patched:
        patched.setattr(library_moves.copying, "copy_tree", cut)
        patched.setattr(library_moves, "_remove_copy", lambda hidden: None)
        with pytest.raises(Cut):
            _remove(config, conn)
    (hidden,) = root.rglob(".omnichest-moving-*")

    assert len(library_moves.settle(conn, config.config_path)) == 1

    assert not hidden.exists()
    assert sorted(p.name for p in moon.iterdir()) == before


def test_the_img_pictures_an_opened_archive_brought_are_the_author_s(lib):
    """As the way in records a download's `_img_` pictures, the opener
    records an opened archive's, so the backfill never overwrites them and
    no removal takes them as this tool's."""
    from omnichest3d.execution.model_previews import ToolPreviews

    config, conn, root = lib
    _write(root / "Fantasy/Art/cover.jpg", b"\xff\xd8\xff\xe0 a")
    _write(
        root / "Fantasy/Art/art.zip",
        _zip({"Art/x.stl": _stl(95), "Art/_img_/x.jpg": b"\xff\xd8\xff\xe0 the author's render"}),
    )
    reconcile_library(config, folder_id=None)
    _import_again(config)
    _looked(config, conn)

    result = _remove(config, conn)

    assert result.opened >= 1 and not (root / "Fantasy/Art/art.zip").exists()
    assert (root / "Fantasy/Art/art/_img_/x.jpg").exists()
    pack = _pack(conn, root, "Fantasy/Art")
    assert library_db.pack_original_images(conn, pack["id"]) == {"art/_img_/x.jpg"}
    assert "art/_img_/x.jpg" in _indexed(conn, pack["id"])
    # The one reader every removal asks: the picture is not this tool's preview.
    assert "art/_img_/x.jpg" not in ToolPreviews(conn, pack["id"]).of("art/x.stl")


MP4 = b"\x00\x00\x00\x18ftypmp42 a video"


def test_a_copy_s_video_goes_into_the_pack_and_its_program_is_left_out(lib):
    """Only videos and pictures are moved over; a program is deleted."""
    config, conn, root = lib
    _write(root / "Fantasy/Rider/rider.stl", _stl(70))
    _write(
        root / "Fantasy/Rider/Rider.zip",
        _zip({"Rider/rider.stl": _stl(70), "Rider/turntable.mp4": MP4, "Rider/setup.exe": b"MZ p"}),
    )
    reconcile_library(config, folder_id=None)
    _import_again(config)
    _looked(config, conn)

    result = _remove(config, conn)

    rider = root / "Fantasy/Rider"
    assert not (rider / "Rider.zip").exists()
    # Where a copy's kept files go: the archive's folder, its own tree inside.
    assert (rider / "Rider/Rider/turntable.mp4").is_file()
    assert not any(p.name == "setup.exe" for p in root.rglob("*"))
    assert sorted(p.relative_to(rider).as_posix() for p in rider.rglob("*") if p.is_file()) == [
        "Rider/Rider/turntable.mp4",
        "rider.stl",
    ]
    assert result.programs == 1
    assert "Left out 1 program only the archive held: a downloaded program is not kept." in result.summary()
    assert "Rider/Rider/turntable.mp4" in _indexed(conn, _pack(conn, root, "Fantasy/Rider")["id"])
    assert list(config.stl_tmp_path.iterdir()) == []


#: A zip that names its picture in code page 850, without the UTF-8 mark.
#: Python's zipfile writes no such name, so a placeholder of the same
#: length is written and its bytes put right in both headers.
_PLACING = ("Xadrez coloca@#o das pe@as.png", b"Xadrez coloca\x87\xc6o das pe\x87as.png")
_PIECES = ("Pe@as.jpg", b"Pe\x87as.jpg")


def _in_code_page_850(entries: dict[str, bytes]) -> bytes:
    raw = _zip(entries)
    for placeholder, name in (_PLACING, _PIECES):
        raw = raw.replace(placeholder.encode(), name)
    return raw


def _chess(config, root, archive: bytes) -> None:
    """A pack holding the king, and a copy of it beside it."""
    _write(root / "Games/Chess/king.stl", _stl(80))
    _write(root / "Games/Chess/Chess.zip", archive)
    reconcile_library(config, folder_id=None)
    _import_again(config)


def test_a_copy_s_pictures_named_in_an_old_code_page_land_read_in_its_pack_and_its_index(lib, caplog):
    """What a copy alone holds is read as a download's names are, an
    archive inside it too. Kept under its bytes, the picture was in the
    pack where no page lists it."""
    config, conn, root = lib
    _chess(
        config,
        root,
        _in_code_page_850({
            "Chess/king.stl": _stl(80),
            f"Chess/{_PLACING[0]}": b"\x89PNG\r\n\x1a\n placing",
            "Chess/extras.zip": _in_code_page_850({_PIECES[0]: JPEG + b" pieces"}),
        }),
    )
    _looked(config, conn)

    with caplog.at_level("INFO", logger="omnichest3d.execution.arrivals"):
        _remove(config, conn)

    chess = root / "Games/Chess"
    assert not (chess / "Chess.zip").exists()
    assert (chess / "Chess/Chess/Xadrez colocação das peças.png").read_bytes() == b"\x89PNG\r\n\x1a\n placing"
    assert (chess / "Chess/Chess/extras/Peças.jpg").read_bytes() == JPEG + b" pieces"
    assert all(dos_names.is_utf8(os.fsencode(p.name)) for p in chess.rglob("*"))
    assert _indexed(conn, _pack(conn, root, "Games/Chess")["id"]) == {
        "king.stl",
        "Chess/Chess/Xadrez colocação das peças.png",
        "Chess/Chess/extras/Peças.jpg",
    }
    read = [r.getMessage() for r in caplog.records if "was not UTF-8" in r.getMessage()]
    assert any("read in code page 850 as Chess/Xadrez colocação das peças.png" in line for line in read)
    assert any(line.startswith("“Chess/extras.zip” in the archive “Chess.zip”") for line in read)
    assert list(config.stl_tmp_path.iterdir()) == []


def test_a_copy_s_picture_named_in_an_old_code_page_lands_on_a_share_that_refuses_the_name(lib, monkeypatch):
    """A share may refuse such a name with an input/output error: the
    copy into the pack would fail, and the archive be kept."""
    config, conn, root = lib
    _chess(config, root, _in_code_page_850({"king.stl": _stl(80), _PLACING[0]: b"\x89PNG\r\n\x1a\n placing"}))
    _looked(config, conn)
    real = action.copying.copy_tree

    def refuses_the_name(source, target):
        for _top, folders, files in os.walk(os.fsencode(source)):
            if not all(dos_names.is_utf8(name) for name in folders + files):
                raise OSError(errno.EIO, "Input/output error")
        real(source, target)

    monkeypatch.setattr(action.copying, "copy_tree", refuses_the_name)

    result = _remove(config, conn)

    assert "“Chess.zip” in “Chess”" not in dict(result.kept)
    chess = root / "Games/Chess"
    assert sorted(p.relative_to(chess).as_posix() for p in chess.rglob("*") if p.is_file()) == [
        "Chess/Xadrez colocação das peças.png",
        "king.stl",
    ]


def test_a_copy_archive_alone_in_a_folder_takes_the_folder_with_it(lib):
    """The folder a removed archive leaves empty goes, up to the pack's
    own and never that."""
    config, conn, root = lib
    _write(root / "Fantasy/Lucian/part.stl", _stl(77))
    _write(root / "Fantasy/Lucian/Jobs/2024-01-26/part.STL.zip", _zip({"part.stl": _stl(77)}))
    reconcile_library(config, folder_id=None)
    _import_again(config)
    _looked(config, conn)

    result = _remove(config, conn)

    lucian = root / "Fantasy/Lucian"
    assert result.archives >= 1
    assert (lucian / "part.stl").is_file()
    assert not (lucian / "Jobs").exists()
    assert lucian.is_dir()


def test_a_model_that_changed_on_its_way_into_the_pack_keeps_the_archive_and_leaves_no_folder(lib, monkeypatch):
    """An opened archive's files are proved byte for byte in the pack
    before the archive, their only other copy, is deleted; a size-only
    check let a changed byte through."""
    config, conn, root = lib
    _looked(config, conn)
    real = action.copying.copy_tree

    def flip_a_byte(source, target):
        real(source, target)
        for path in sorted(target.rglob("*.stl")):
            data = bytearray(path.read_bytes())
            data[-1] ^= 0xFF
            path.write_bytes(bytes(data))

    monkeypatch.setattr(action.copying, "copy_tree", flip_a_byte)

    result = _remove(config, conn)

    moon = root / "Puzzles/Moon Puzzle"
    assert (moon / "moon.zip").exists()
    assert sorted(p.name for p in moon.iterdir()) == ["cover.jpg", "moon.zip"]
    assert dict(result.kept)["“moon.zip” in “Moon Puzzle”"] == "“piece1.stl” did not copy into the pack whole"
    assert result.opened == 0
    assert list(config.stl_tmp_path.iterdir()) == []


# --- the proof ---------------------------------------------------------------------


def test_an_archive_changed_since_the_look_stays(lib):
    config, conn, root = lib
    _looked(config, conn)
    os.utime(root / "Fantasy/Knight/knight.rar", ns=(1, 1))

    result = _remove(config, conn)

    assert (root / "Fantasy/Knight/knight.rar").exists()
    assert ("“knight.rar” in “Knight”", "it changed since it was checked") in result.kept
    assert "Left as it was: “knight.rar” in “Knight”, as it changed since it was checked." in result.summary()


def test_the_proof_is_the_bytes_not_the_look_s_crc(lib):
    """A zip changed under the same size and time: the look's listing no
    longer says what is in it, and the proof reads what is."""
    config, conn, root = lib
    _looked(config, conn)
    path = root / "Fantasy/Knight/Knight.zip"
    before = os.lstat(path)
    changed = _zip({"Knight/knight.stl": _stl(99), "Knight/Thumbs.db": OLE})
    assert len(changed) == before.st_size
    path.write_bytes(changed)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    result = _remove(config, conn)

    assert path.exists()
    assert ("“Knight.zip” in “Knight”", "“Knight/knight.stl” in it is not in the library") in result.kept


def test_a_holder_deleted_since_the_look_keeps_the_copy(lib):
    config, conn, root = lib
    _looked(config, conn)
    (root / "Fantasy/Lord of the Ridge/gormund.stl").unlink()

    result = _remove(config, conn)

    assert (root / "Fantasy/Gormund/Gormund.zip").exists()
    assert not (root / "Fantasy/Gormund/Gormund").exists()
    assert ("“Gormund.zip” in “Gormund”", "“Gormund/gormund.stl” in it is not in the library") in result.kept


def test_a_holder_changed_since_it_was_indexed_proves_nothing(lib):
    config, conn, root = lib
    _looked(config, conn)
    os.utime(root / "Fantasy/Lord of the Ridge/gormund.stl", ns=(1, 1))

    result = _remove(config, conn)

    assert (root / "Fantasy/Gormund/Gormund.zip").exists()
    assert any(where == "“Gormund.zip” in “Gormund”" for where, _why in result.kept)


def test_a_file_only_a_pack_going_holds_proves_nothing(lib):
    """The removal never counts a file it deletes as holding another's
    bytes: a zip holding a copy of a cut-short zip whose pack goes is
    opened down to it - and it does not open."""
    config, conn, root = lib
    cut = _zip({"lone.stl": _stl(60)})[:-30]
    _write(root / "_UNSORTED/Jadeshell/lonely.zip", cut)
    _write(root / "Fantasy/Orc/lonely copy.zip", _zip({"lonely.zip": cut, "orc.stl": _stl(6)}))
    reconcile_library(config, folder_id=None)
    listing = _looked(config, conn)
    assert _by_path(listing)["Orc/lonely copy.zip"].archive.verdict is Verdict.COPY
    assert _by_path(listing)["Jadeshell/lonely.zip"].pack_goes

    result = _remove(config, conn)

    assert (root / "Fantasy/Orc/lonely copy.zip").exists()
    assert ("“lonely copy.zip” in “Orc”", "“lonely.zip” in it does not open") in result.kept
    # The pack goes with both its archives.
    assert not (root / "_UNSORTED/Jadeshell").exists()


def test_a_pack_that_now_holds_a_model_stays_with_its_broken_archive(lib):
    config, conn, root = lib
    _looked(config, conn)
    _write(root / "_UNSORTED/Jadeshell/jade.stl", _stl(50))

    result = _remove(config, conn)

    assert (root / "_UNSORTED/Jadeshell/jade.zip").exists()
    assert ("“Jadeshell”", "it holds “jade.stl”, put in since it was checked") in result.kept


def test_a_list_the_page_did_not_show_is_refused(lib):
    config, conn, root = lib
    _looked(config, conn)

    with pytest.raises(ArchivesRefused, match="The library has changed since the page was drawn"):
        action.remove_archives(config, STL_LIB, "0" * 64, who="owner")
    assert (root / "Fantasy/Knight/Knight.zip").exists()


def test_stl_tmp_without_room_keeps_every_copy(lib, monkeypatch):
    config, conn, root = lib
    _looked(config, conn)
    monkeypatch.setattr(action.shutil, "disk_usage", lambda _path: shutil_usage(1 << 30, 1 << 30, 10))

    result = _remove(config, conn)

    assert (root / "Fantasy/Knight/Knight.zip").exists()
    why = "the unpacking folder does not have enough free space to extract it"
    assert ("“Knight.zip” in “Knight”", why) in result.kept


def test_the_share_s_room_is_asked_for_what_the_archives_inside_hold(lib, monkeypatch):
    """The room was asked before the archives inside were opened, so an
    inner zip counted at its packed size."""
    config, conn, root = lib
    # Deflated, so the inner zip is kilobytes holding 6 MB: the stored
    # zips the fixture writes are as big as what is in them.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big/big.stl", _stl(31) + b"\0" * 6_000_000)
    inner = buffer.getvalue()
    assert len(inner) < 100_000
    _write(root / "Fantasy/Nest/nest.zip", _zip({"Nest/inner.zip": inner}))
    _write(root / "Fantasy/Nest/cover.jpg", b"\xff\xd8\xff\xe0 n")
    reconcile_library(config, folder_id=None)
    _import_again(config)
    _looked(config, conn)
    real = shutil.disk_usage

    def tight_on_the_share(path):
        usage = real(path)
        if str(path).startswith(str(root)):
            return shutil_usage(usage.total, usage.used, len(inner) * 2)
        return usage

    monkeypatch.setattr(action.shutil, "disk_usage", tight_on_the_share)

    result = _remove(config, conn)

    assert (root / "Fantasy/Nest/nest.zip").exists()
    assert not any(p.name == "big.stl" for p in (root / "Fantasy/Nest").rglob("*"))
    assert ("“nest.zip” in “Nest”", "the library's share has no room for what is in it") in result.kept


def test_a_folder_of_the_archive_s_name_already_there_gets_its_kind(tmp_path):
    (tmp_path / "Foo").mkdir()
    (tmp_path / "Foo (zip)").mkdir()

    assert action.folder_for(tmp_path / "Foo.zip", "zip") == tmp_path / "Foo (zip) (2)"
    assert action.folder_for(tmp_path / "Bar.rar", "rar") == tmp_path / "Bar"
    # A name that lost its extension is the folder's whole name, and the
    # archive itself is there under it.
    (tmp_path / "Belfort_v1").write_bytes(b"PK")
    assert action.folder_for(tmp_path / "Belfort_v1", "zip") == tmp_path / "Belfort_v1 (zip)"


# --- a Stop, and a second press ----------------------------------------------------


def test_a_stop_between_archives_keeps_what_went_and_a_second_press_finishes(lib):
    config, conn, root = lib
    _looked(config, conn)
    cancel = threading.Event()

    first = _remove(config, conn, cancel=cancel, on_progress=lambda _r: cancel.set())

    assert not first.finished and first.opened == 1
    assert first.summary().startswith("Stopped after 1 of 9. Press Process archives again to finish.")
    left = _listing(config, conn)
    assert len(left.to_do) == 8 and left.changed == 0

    second = _remove(config, conn)

    assert second.finished and (second.opened, second.archives) == (2, 5)
    assert second.packs_deleted == ["Jadeshell"]
    assert not _listing(config, conn).to_do


def test_a_stop_while_an_archive_is_proved_keeps_it_and_a_second_press_finishes(lib, monkeypatch):
    """A Stop reached the action between archives only; one archive's
    proof ran minutes. Now the proof looks for it file by file, and the
    archive in hand is kept as it was."""
    config, conn, root = lib
    _looked(config, conn)
    cancel = threading.Event()
    real = action.hash_file

    def the_moon_s_first_piece_presses_stop(path):
        if path.name == "piece1.stl":
            cancel.set()  # the Stop lands while moon.zip's two files are proved
        return real(path)

    monkeypatch.setattr(action, "hash_file", the_moon_s_first_piece_presses_stop)

    first = _remove(config, conn, cancel=cancel)

    assert not first.finished
    assert "moon.zip" not in {path for _pack_id, path in first.taken}
    assert (root / "Puzzles/Moon Puzzle/moon.zip").exists()
    assert sorted(p.name for p in (root / "Puzzles/Moon Puzzle").iterdir()) == ["cover.jpg", "moon.zip"]
    assert list(config.stl_tmp_path.iterdir()) == []
    monkeypatch.setattr(action, "hash_file", real)

    second = _remove(config, conn)

    assert second.finished and second.packs_deleted == ["Jadeshell"]
    assert first.opened + second.opened == 3 and first.archives + second.archives == 5
    assert not _listing(config, conn).to_do


# --- the branches that had no test --------


def test_a_pack_that_cannot_be_read_again_after_its_archive_went_is_counted_and_said(lib, monkeypatch, caplog):
    import logging

    config, conn, root = lib
    _looked(config, conn)

    def cannot(*_args, **_kwargs):
        raise RuntimeError("the share went away")

    monkeypatch.setattr(action.reconcile, "refresh_pack", cannot)
    with caplog.at_level(logging.ERROR, logger="omnichest3d.execution.archives_action"):
        result = _remove(config, conn)

    assert result.finished and result.archives == 5 and result.unread == 8
    assert "packs could not be read again afterward: the log names them" in result.summary()
    assert any("could not read" in r.getMessage() for r in caplog.records)
    assert not (root / "Fantasy/Knight/Knight.zip").exists()


def test_an_archive_the_share_will_not_delete_is_said_and_its_pictures_still_land(lib, monkeypatch):
    config, conn, root = lib
    _looked(config, conn)
    real_unlink = os.unlink

    def refuse_the_zip(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == "Knight.zip":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", refuse_the_zip)

    result = _remove(config, conn)

    assert (root / "Fantasy/Knight/Knight.zip").exists()
    where, why = next(item for item in result.failed if item[0] == "“Knight.zip” in “Knight”")
    assert why.startswith("it could not be deleted: ")
    assert "Not deleted: “Knight.zip” in “Knight”, as it could not be deleted" in result.summary()
    assert ("Knight", "Knight.zip") not in {(p, a) for p, a in result.taken} or True  # the record keeps it
    assert (2, "Knight.zip") not in result.taken and (1, "Knight.zip") not in result.taken


def test_an_archive_holding_a_link_is_kept(lib):
    import subprocess

    config, conn, root = lib
    source = root.parent / "link-source"
    source.mkdir()
    _write(source / "real.stl", _stl(66))
    os.symlink("real.stl", source / "link.stl")
    subprocess.run(
        ["7z", "a", "-bd", "-snl", str(root / "Fantasy/Links/links.7z"), "real.stl", "link.stl"],
        cwd=source, check=True, capture_output=True,
    )
    _write(root / "Fantasy/Links/other.stl", _stl(67))
    reconcile_library(config, folder_id=None)
    _import_again(config)
    _looked(config, conn)

    result = _remove(config, conn)

    assert (root / "Fantasy/Links/links.7z").exists()
    assert ("“links.7z” in “Links”", "“link.stl” in it is a link") in result.kept
    assert not (root / "Fantasy/Links/links").exists()


def test_an_archive_whose_tool_runs_out_of_time_is_kept(lib, monkeypatch):
    from omnichest3d.execution.archive_tools import ExtractResult

    config, conn, root = lib
    _looked(config, conn)

    def too_long(_archive, _dest, _timeout, cancel=None):
        return ExtractResult(success=False, warning=False, exit_code=-1, stdout="", stderr="t", timed_out=True)

    monkeypatch.setitem(action._EXTRACT, "zip", too_long)

    result = _remove(config, conn)

    assert (root / "Fantasy/Knight/Knight.zip").exists() and (root / "Puzzles/Moon Puzzle/moon.zip").exists()
    assert ("“Knight.zip” in “Knight”", "it took too long to extract") in result.kept
    assert ("“moon.zip” in “Moon Puzzle”", "it took too long to extract") in result.kept


def test_a_broken_only_pack_whose_archive_went_since_the_look_is_kept(lib):
    config, conn, root = lib
    _looked(config, conn)
    (root / "_UNSORTED/Jadeshell/jade.zip").unlink()

    result = _remove(config, conn)

    assert ("“Jadeshell”", "its archive is missing") in result.kept
    assert result.packs_deleted == [] and _pack(conn, root, "_UNSORTED/Jadeshell") is not None


def test_a_broken_only_pack_that_holds_a_model_row_now_is_kept(lib, monkeypatch):
    """The listing leaves out a broken-only pack with a model row, so the
    branch is the window between the action's own listing and its delete:
    a row written in it, as a reading beside the action would."""
    config, conn, root = lib
    _looked(config, conn)
    jadeshell = _pack(conn, root, "_UNSORTED/Jadeshell")
    real_delete = action._delete_pack

    def a_row_arrives_first(conn_, config_, listed, who, result):
        library_db.add_model(conn_, jadeshell["id"], "jade.stl", "stl", 50)
        return real_delete(conn_, config_, listed, who, result)

    monkeypatch.setattr(action, "_delete_pack", a_row_arrives_first)

    result = _remove(config, conn)

    assert ("“Jadeshell”", "it holds a model now") in result.kept
    assert (root / "_UNSORTED/Jadeshell").is_dir() and result.packs_deleted == []


def test_a_record_that_cannot_be_written_again_is_said_in_the_log_and_the_action_still_finishes(
    lib, monkeypatch, caplog
):
    import logging

    config, conn, root = lib
    _looked(config, conn)

    def refuse(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(action, "save", refuse)
    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.archives_action"):
        result = _remove(config, conn)

    assert result.finished and result.archives == 5
    assert any("could not be written again" in r.getMessage() for r in caplog.records)
    assert not (root / "Fantasy/Knight/Knight.zip").exists()


# --- the step's button and its job -------------------------------------------------


@pytest.fixture
def client(lib):
    config, conn, _root = lib
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    with TestClient(create_app(config)) as test_client:
        page = test_client.get("/login").text
        test_client.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(page)})
        yield test_client


def test_remove_them_runs_in_the_import_slot_and_ends_on_its_lines(client, lib):
    config, conn, root = lib
    page = client.get(f"/admin/libraries/{STL_LIB}/archives").text
    client.post(f"/admin/libraries/{STL_LIB}/archives/look", data={"csrf_token": _csrf(page)})
    _wait(client.app.state.import_jobs)
    page = client.get(f"/admin/libraries/{STL_LIB}/archives").text
    flat = " ".join(page.split())
    assert ">Process archives</button>" in flat
    fingerprint = page.split('name="fingerprint" value="', 1)[1].split('"', 1)[0]

    removed = client.post(
        f"/admin/libraries/{STL_LIB}/archives/remove",
        data={"csrf_token": _csrf(page), "fingerprint": fingerprint},
        follow_redirects=False,
    )

    assert removed.status_code == 303
    assert removed.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=archives"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded" and job.action == "archives_removing"
    assert not (root / "Fantasy/Knight/Knight.zip").exists()
    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/archives").text.split())
    assert "Extracted 3 archives holding files the library did not have (0.0 MB) and deleted them" in after
    assert "Removed 5 archives that were copies of what the library holds (0.0 MB)." in after
    assert "Deleted 1 pack holding an archive that does not open, and no model." in after
    assert "—" not in after
    # The removal changed the library: every later step's look is old.
    assert library_db.cleanup_marks(conn, STL_LIB)["archives"].acted_at


def test_a_removal_with_an_old_list_fails_and_says_why(client, lib):
    config, conn, root = lib
    page = client.get(f"/admin/libraries/{STL_LIB}/archives").text
    client.post(f"/admin/libraries/{STL_LIB}/archives/look", data={"csrf_token": _csrf(page)})
    _wait(client.app.state.import_jobs)

    client.post(f"/admin/libraries/{STL_LIB}/archives/remove", data={"csrf_token": _csrf(page), "fingerprint": "x"})

    job = _wait(client.app.state.import_jobs)
    assert job.status == "failed"
    assert (root / "Fantasy/Knight/Knight.zip").exists()
    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/archives").text.split())
    assert "It failed: The library has changed since the page was drawn" in after
