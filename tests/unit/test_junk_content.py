"""What a file named like junk holds decides what it is.

Four `desktop.ini` files there held nothing but a UTF-16 byte-order mark,
and were kept as not what their name says: one holding nothing is junk.
Three `_Guardians of the Garden Ravager Grout ….url` were a shortcut's
Finder data, its dot lost, and were kept as shortcuts that were not ones:
a Mac's Finder data is a Mac's whatever its extension says. And the
look's summary counted 7,947 junk and 8 not of 10,603, and said nothing
of the other 2,648: it says what became of every file now."""

from __future__ import annotations

import pytest

from tests.unit.test_import_review import _import
from collections import Counter

from tests.unit.test_junk import FORK, _remove, _stl, _write
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import junk
from omnichest3d.execution.junk import JunkKind, Looked
from omnichest3d.execution.reconcile import reconcile_library

STL_LIB = 1
HOUSE = "Buildings/Fishers House"
GROUT = "Marvel/Grout"
FORK_URL = "_Guardians of the Garden Ravager Grout 3D Model - Gambrel 3D Printer Files.url"
SHORTCUT = b"[InternetShortcut]\r\nURL=https://www.patreon.com/x\r\n"


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    house = root / HOUSE
    _write(house / "house.stl", _stl(1))
    # As one library's four are: a UTF-16 mark and nothing after.
    _write(house / "FH Base/desktop.ini", b"\xff\xfe")
    _write(house / "FH Floor/desktop.ini", b"")
    _write(house / "FH Roof/desktop.ini", "\r\n".encode("utf-16"))
    _write(house / "FH Walls/desktop.ini", b"nozzle=0.4")
    # White space past what is read proves nothing about the rest.
    _write(house / "FH Long/desktop.ini", b" " * junk.HEAD_BYTES + b"[.ShellClassInfo]\r\n")
    grout = root / GROUT
    _write(grout / "grout.stl", _stl(2))
    _write(grout / FORK_URL, FORK)
    _write(grout / "sub" / FORK_URL, FORK)
    # Beside a model, so the index alone kept it before.
    _write(grout / "_grout.mtl", FORK)
    _write(grout / "_download.tmp", FORK)
    # A real shortcut under `_name` stays a shortcut, kept while the
    # library keeps its shortcuts; one that is neither stays, named.
    _write(grout / "_Patreon.url", SHORTCUT)
    _write(grout / "_notes.url", b"https://www.patreon.com/x")
    # What the summary used to leave out: a `_name` that is no Mac's, and
    # a material file in a folder of its own that an OBJ names.
    _write(grout / "_Description.txt", b"from the vendor")
    _write(grout / "grout.obj", b"mtllib grout_skin.mtl\no grout\nv 0 0 0\n")
    _write(grout / "MTL/grout_skin.mtl", b"newmtl bark\nKd 0.4 0.3 0.2\n")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _found(config, conn, folder, root, pack):
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(root / pack))["id"]
    record = junk.load(config.config_path, folder)
    return (
        {(f.path, f.kind) for f in record.files if f.pack_id == pack_id},
        {(path, kind) for p, path, kind in record.not_junk if p == pack_id},
    )


# --- a desktop.ini holding nothing ---


def test_a_desktop_ini_holding_nothing_is_windows_junk(library):
    config, conn, folder, root = library

    junk.look_for_junk(config, STL_LIB)

    files, not_junk = _found(config, conn, folder, root, HOUSE)
    assert files == {
        ("FH Base/desktop.ini", JunkKind.WINDOWS),
        ("FH Floor/desktop.ini", JunkKind.WINDOWS),
        ("FH Roof/desktop.ini", JunkKind.WINDOWS),
    }
    assert not_junk == {("FH Walls/desktop.ini", JunkKind.WINDOWS), ("FH Long/desktop.ini", JunkKind.WINDOWS)}

    result = _remove(config, conn, folder)

    assert result.finished and not result.kept, result.summary()
    for gone in ("FH Base", "FH Floor", "FH Roof"):
        assert not (root / HOUSE / gone / "desktop.ini").exists(), gone
    for stays in ("FH Walls", "FH Long"):
        assert (root / HOUSE / stays / "desktop.ini").exists(), stays
    assert (root / HOUSE / "house.stl").exists()
    pack = library_db.find_pack_by_stl_out_path(conn, str(root / HOUSE))
    assert {m["relative_path"] for m in library_db.list_models(conn, pack["id"])} == {"house.stl"}


def test_on_the_way_in_a_desktop_ini_holding_nothing_goes(tmp_path):
    _write(tmp_path / "Base/desktop.ini", b"\xff\xfe")
    _write(tmp_path / "Walls/desktop.ini", b"nozzle=0.4")
    _write(tmp_path / "house.stl", _stl(1))

    swept = junk.sweep_tree(tmp_path, frozenset(junk.DEFAULT_KINDS))

    assert swept.removed == {JunkKind.WINDOWS: 1}
    assert swept.kept == [("Walls/desktop.ini", JunkKind.WINDOWS)]
    assert not (tmp_path / "Base").exists() and (tmp_path / "Walls/desktop.ini").exists()


# --- a Mac's Finder data under any extension ---


@pytest.mark.parametrize(
    ("name", "kind", "size", "head", "proven"),
    [
        (FORK_URL, JunkKind.SHORTCUTS, len(FORK), FORK, JunkKind.MAC),
        ("_grout.mtl", JunkKind.MATERIALS, len(FORK), FORK, JunkKind.MAC),
        ("_download.tmp", JunkKind.UNFINISHED, len(FORK), FORK, JunkKind.MAC),
        ("_x.blend1", JunkKind.BACKUPS, len(FORK), FORK, JunkKind.MAC),
        ("_Patreon.url", JunkKind.SHORTCUTS, len(SHORTCUT), SHORTCUT, JunkKind.SHORTCUTS),
        ("_notes.url", JunkKind.SHORTCUTS, 25, b"https://www.patreon.com/x", None),
        # No underscore, or too large to be one: the extension decides.
        ("Guardians.url", JunkKind.SHORTCUTS, len(FORK), FORK, None),
        ("_big.url", JunkKind.SHORTCUTS, junk.MAC_FORK_LIMIT + 1, FORK, None),
        ("_Base_1.stl", JunkKind.MAC, len(FORK), FORK, JunkKind.MAC),
    ],
)
def test_a_macs_finder_data_is_a_macs_whatever_its_extension_says(name, kind, size, head, proven):
    assert junk.proven_kind(name, kind, size, head) is proven


def test_the_look_lists_a_macs_finder_data_as_a_macs(library):
    config, conn, folder, root = library

    junk.look_for_junk(config, STL_LIB)

    files, not_junk = _found(config, conn, folder, root, GROUT)
    assert files == {
        (FORK_URL, JunkKind.MAC),
        (f"sub/{FORK_URL}", JunkKind.MAC),
        ("_grout.mtl", JunkKind.MAC),
        ("_download.tmp", JunkKind.MAC),
        ("_Patreon.url", JunkKind.SHORTCUTS),
    }
    assert not_junk == {("_notes.url", JunkKind.SHORTCUTS)}


def test_the_removal_takes_a_macs_finder_data_and_keeps_the_shortcuts(library):
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)

    result = _remove(config, conn, folder)

    assert result.finished and not result.kept, result.summary()
    assert result.files[JunkKind.MAC] == 4
    for gone in (FORK_URL, f"sub/{FORK_URL}", "_grout.mtl", "_download.tmp"):
        assert not (root / GROUT / gone).exists(), gone
    for stays in ("grout.stl", "_Patreon.url", "_notes.url"):
        assert (root / GROUT / stays).exists(), stays


def test_on_the_way_in_a_macs_finder_data_goes_whatever_its_extension_says(tmp_path):
    _write(tmp_path / "grout.stl", _stl(2))
    _write(tmp_path / FORK_URL, FORK)
    _write(tmp_path / "_grout.mtl", FORK)
    _write(tmp_path / "_download.tmp", FORK)
    _write(tmp_path / "_Patreon.url", SHORTCUT)
    _write(tmp_path / "_notes.url", b"https://www.patreon.com/x")

    # Shortcuts are off for a library nobody has set.
    swept = junk.sweep_tree(tmp_path, frozenset(junk.DEFAULT_KINDS))

    assert swept.removed == {JunkKind.MAC: 3}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["_Patreon.url", "_notes.url", "grout.stl"]
    # Neither is said as not what its name says: shortcuts are not looked for.
    assert swept.kept == []


def test_a_macs_finder_data_stays_on_the_way_in_when_the_library_keeps_a_macs_files(tmp_path):
    _write(tmp_path / FORK_URL, FORK)
    kinds = frozenset(junk.DEFAULT_KINDS) - {JunkKind.MAC} | {JunkKind.SHORTCUTS}

    swept = junk.sweep_tree(tmp_path, kinds)

    assert swept.empty and (tmp_path / FORK_URL).exists()


# --- the summary ---


def test_the_summary_says_what_became_of_every_file_it_looked_at(library):
    config, _conn_, folder, _root = library

    looked = junk.look_for_junk(config, STL_LIB)

    # Fishers House: five desktop.ini, three of them junk. Grout: two
    # copies of the shortcut's Finder data, the material file's and the
    # download's, which are junk; a shortcut, which the library keeps; a
    # `.url` that is not a shortcut, a `_name` that is no Mac's and a
    # material file an OBJ names, which are not junk.
    assert looked.total == 13 and sum(looked.found.values()) == 8 and looked.not_junk == 3
    assert looked.summary() == (
        "Checked 13 files whose names look like junk: 7 are junk, 1 is a web shortcut, which this library keeps,"
        " and the other 5 are not and stay."
    )
    assert len(junk.load(config.config_path, folder).files) == 8


def test_a_file_gone_since_the_index_read_it_is_said(library):
    config, _conn_, _folder, root = library
    (root / HOUSE / "FH Walls/desktop.ini").unlink()

    looked = junk.look_for_junk(config, STL_LIB)

    assert looked.gone == 1
    assert looked.summary() == (
        "Checked 13 files whose names look like junk: 7 are junk, 1 is a web shortcut, which this library keeps,"
        " 4 are not and stay, and 1 was no longer there."
        # The folder the gone file was in holds nothing now.
        " It found 1 empty folder."
    )


@pytest.mark.parametrize(
    ("counts", "said"),
    [
        ({}, "No file's name looks like junk."),
        ({"total": 3, "junk": 3}, "Checked 3 files whose names look like junk: 3 are junk."),
        ({"total": 1, "junk": 1}, "Checked 1 file whose name looks like junk: 1 is junk."),
        ({"total": 12}, "Checked 12 files whose names look like junk: 12 are not junk and stay."),
        ({"total": 1}, "Checked 1 file whose name looks like junk: 1 is not junk and stays."),
        (
            {"total": 2, "junk": 1},
            "Checked 2 files whose names look like junk: 1 is junk, and the other 1 is not and stays.",
        ),
        (
            {"total": 10, "junk": 6, "unreadable": 1},
            "Checked 10 files whose names look like junk: 6 are junk, 3 are not and stay, and 1 could not be read."
            " The log says why it could not be read.",
        ),
        (
            {"total": 2, "unreadable": 2},
            "Checked 2 files whose names look like junk: 2 could not be read."
            " The log says why they could not be read.",
        ),
        (
            {"total": 10_603, "junk": 7_947, "gone": 2, "unreadable": 3},
            "Checked 10,603 files whose names look like junk: 7,947 are junk, 2,651 are not and stay,"
            " 3 could not be read, and 2 were no longer there. The log says why they could not be read.",
        ),
    ],
)
def test_the_summarys_numbers_add_up_to_what_it_looked_at(counts, said):
    looked = Looked(
        total=counts.get("total", 0),
        found=Counter({JunkKind.MAC: counts.get("junk", 0)}),
        unreadable=counts.get("unreadable", 0),
        gone=counts.get("gone", 0),
        finished=True,
    )

    assert looked.summary() == said


@pytest.mark.parametrize(
    ("found", "kept", "said"),
    [
        # Web shortcuts that a library keeps are not counted as junk.
        (
            {JunkKind.SHORTCUTS: 1_143},
            {JunkKind.SHORTCUTS},
            "Checked 3,794 files whose names look like junk: 1,143 are web shortcuts, which this library keeps,"
            " and the other 2,651 are not junk and stay.",
        ),
        (
            {JunkKind.MAC: 7_954, JunkKind.SHORTCUTS: 1_143},
            {JunkKind.SHORTCUTS},
            "Checked 11,748 files whose names look like junk: 7,954 are junk, 1,143 are web shortcuts, which this"
            " library keeps, and the other 2,651 are not and stay.",
        ),
        (
            {JunkKind.BACKUPS: 1},
            {JunkKind.BACKUPS, JunkKind.SHORTCUTS},
            "Checked 2,652 files whose names look like junk: 1 is a Blender backup, which this library keeps, and"
            " the other 2,651 are not junk and stay.",
        ),
        (
            {JunkKind.SHORTCUTS: 1_143, JunkKind.WINDOWS: 7},
            {JunkKind.SHORTCUTS, JunkKind.WINDOWS},
            "Checked 3,801 files whose names look like junk: 1,150 are of kinds this library keeps, and the other"
            " 2,651 are not junk and stay.",
        ),
        (
            {JunkKind.SHORTCUTS: 1_143},
            set(),
            "Checked 3,794 files whose names look like junk: 1,143 are junk, and the other 2,651 are not and stay.",
        ),
    ],
)
def test_a_kind_the_library_keeps_is_not_called_junk(found, kept, said):
    looked = Looked(
        total=sum(found.values()) + 2_651, found=Counter(found), kept=frozenset(kept), finished=True
    )

    assert looked.summary() == said


def test_a_stopped_look_says_how_far_it_got():
    assert Looked(total=10, visited=4).summary() == (
        "Stopped after 4 of 10 files; nothing was kept. Press Refresh to finish."
    )
