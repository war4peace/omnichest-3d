"""Copies inside a pack.

Inside one pack, whole-folder copies go - exact twins, renamed twins, a
folder repeating everything beside it - and single repeated files stay.
One library's cases are here in small: `Anime_Nomiro/holder` beside
`holder`, `Glider152/Glider152`, a `Wrapper - HQ` holding nothing but
its copy, and the shapes that are no copy at all - an SLA variant's
walls beside the FDM variant's, a shared 3 KB base, folders of empty
files, a Mac's 4 KB leftovers."""

from __future__ import annotations

import hashlib
import struct
import threading
import time

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_folder_moves import refuse_unlink_of
from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import copies, duplicates, folder_moves, junk
from omnichest3d.execution.duplicates import Copy, DuplicatesRefused, Shape, find_in_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

STL_LIB = 1
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 56


def _stl(seed: int, triangles: int = 12_000) -> bytes:
    """A binary STL of 600 KB, its bytes its own."""
    body = bytes((seed * 7 + i) % 251 for i in range(50)) * triangles
    return b"model".ljust(80, b"\0") + struct.pack("<I", triangles) + body


def _rows(files: dict[str, bytes]) -> list[tuple[str, int, bytes]]:
    return [(path, len(data), hashlib.sha256(data).digest()) for path, data in files.items()]


def _find(files: dict[str, bytes], *, did=None, ignore=None, keeps=None) -> list[Copy]:
    models = {path for path in files if path.endswith(".stl")}
    return find_in_pack(
        _rows(files),
        ignore or (lambda path, size: size == 0),
        did or (lambda folder: ""),
        models,
        keeps,
    )


def _going(found: list[Copy]) -> list[tuple[str, str, Shape]]:
    return [(c.folder, c.copy_of, c.shape) for c in found if c.goes]


# --- what is a copy -------------------------------------------------------------------


def test_an_exact_twin_goes_and_the_shallower_stays():
    a, b = _stl(1), _stl(2)
    found = _find(
        {
            "Anime_Nomiro/holder/a.stl": a,
            "Anime_Nomiro/holder/b.stl": b,
            "Anime_Nomiro/other/c.stl": _stl(3),
            "holder/a.stl": a,
            "holder/b.stl": b,
        }
    )
    assert _going(found) == [("Anime_Nomiro/holder", "holder", Shape.TWIN)]
    (copy,) = found
    assert (copy.files, copy.models, copy.size_bytes) == (2, 2, len(a) + len(b))


def test_a_renamed_twin_goes():
    a, b = _stl(1), _stl(2)
    found = _find({"Kroga Kado/x.stl": a, "Kroga Kado/y.stl": b, "Kodo files/k1.stl": a, "Kodo files/k2.stl": b})
    # The same depth and length: the first by name stays.
    assert _going(found) == [("Kroga Kado", "Kodo files", Shape.RENAMED)]


def test_a_folder_repeating_everything_beside_it_goes():
    a, b = _stl(1), _stl(2)
    found = _find({"a.stl": a, "b.stl": b, "Glider152/a.stl": a, "Glider152/b.stl": b})
    assert _going(found) == [("Glider152", "", Shape.REPEAT)]


def test_a_nested_repeat_goes_too():
    a = _stl(1)
    found = _find({"Planes/Glider/a.stl": a, "Planes/Glider/Glider/a.stl": a, "Planes/other.stl": _stl(2)})
    assert _going(found) == [("Planes/Glider/Glider", "Planes/Glider", Shape.REPEAT)]


def test_of_three_twins_two_go_and_one_stays():
    a, b = _stl(1), _stl(2)
    files = {}
    for folder in ("one", "Copies/two", "Copies/Deeper/three"):
        files[f"{folder}/a.stl"], files[f"{folder}/b.stl"] = a, b
    found = _find(files)
    # `Copies/Deeper` holds nothing but `three`, and goes with it.
    assert sorted(_going(found)) == [
        ("Copies/Deeper", "one", Shape.TWIN),
        ("Copies/two", "one", Shape.TWIN),
    ]


def test_a_pair_never_loses_both_sides():
    # Twins inside twins: the bigger pair is chosen, and the smaller one
    # inside the copy goes with it rather than as a pair of its own.
    a, b, c = _stl(1), _stl(2), _stl(3)
    found = _find(
        {
            "Set/inner/a.stl": a,
            "Set/inner/b.stl": b,
            "Set/c.stl": c,
            "Set copy/inner/a.stl": a,
            "Set copy/inner/b.stl": b,
            "Set copy/c.stl": c,
        }
    )
    assert _going(found) == [("Set copy", "Set", Shape.TWIN)]


def test_single_files_repeated_stay():
    base = _stl(9)
    found = _find({"Left/arm.stl": _stl(1), "Left/base.stl": base, "Right/arm.stl": _stl(2), "Right/base.stl": base})
    assert found == []


def test_a_wrapper_holding_nothing_but_the_copy_goes_with_it():
    a, b = _stl(1), _stl(2)
    found = _find(
        {
            "Angelwing/Anime_Digimon_Angelwing/a.stl": a,
            "Angelwing/Anime_Digimon_Angelwing/b.stl": b,
            "Angelwing/promo.jpg": b"\xff\xd8\xff promo",
            "Angelwing - HQ/Anime_Digimon_Angelwing - HQ/a.stl": a,
            "Angelwing - HQ/Anime_Digimon_Angelwing - HQ/b.stl": b,
        }
    )
    assert _going(found) == [("Angelwing - HQ", "Angelwing/Anime_Digimon_Angelwing", Shape.TWIN)]


# --- what is no copy -----------------------------------------------------------------


def test_a_variants_part_is_no_copy():
    # The SLA and FDM walls: Damaged is the same in both, Intact is not -
    # taking SLA's Damaged would leave the SLA walls without it.
    damaged = _stl(1)
    found = _find(
        {
            "SLA/Unsupported/Wall/Damaged/d.stl": damaged,
            "SLA/Unsupported/Wall/Intact/i.stl": _stl(2),
            "FDM/Wall/Damaged/d.stl": damaged,
            "FDM/Wall/Intact/i.stl": _stl(3),
        }
    )
    assert _going(found) == []


def test_a_variant_seen_further_up_is_no_copy():
    # The whole wall is the same in both versions; the next wall is not.
    wall = _stl(1)
    found = _find(
        {
            "SLA/Unsupported/Building/Wall_C/Destroyed/d.stl": wall,
            "FDM/Building/Wall_C/Destroyed/d.stl": wall,
            "SLA/Unsupported/Building/Wall_D/Destroyed/d.stl": _stl(2),
            "FDM/Building/Wall_D/Destroyed/d.stl": _stl(3),
        }
    )
    assert _going(found) == []


def test_two_planes_sharing_a_stand_keep_it():
    stand = _stl(1)
    found = _find(
        {
            "013-Spitfire/static_stand/stand.stl": stand,
            "013-Spitfire/STL_3d_files/wing.stl": _stl(2),
            "014-BF109/static_stand/stand.stl": stand,
            "014-BF109/STL_3d_files/wing.stl": _stl(3),
        }
    )
    assert _going(found) == []


def test_left_and_right_holding_the_same_bytes_stay():
    # One part printed twice: Toy Forge's arms, a folder at a time.
    upper, lower = _stl(1), _stl(2)
    found = _find(
        {
            "Arms/left_arm/left_upper.stl": upper,
            "Arms/left_arm/left_lower.stl": lower,
            "Arms/right_arm/right_upper.stl": upper,
            "Arms/right_arm/right_lower.stl": lower,
        }
    )
    assert _going(found) == []


def test_a_twin_holding_no_model_stays():
    picture = bytes(range(256)) * 8_000
    found = _find({"Model/images/1.jpg": picture, "images/1.jpg": picture, "Model/m.stl": _stl(1)})
    assert _going(found) == []


def test_a_small_twin_stays():
    base = _stl(1, triangles=60)  # 3 KB: a mech's base, alone in its folder
    found = _find({"Mechs/Archangel/base.stl": base, "Mechs/Shrike/base.stl": base})
    assert _going(found) == []


def test_empty_files_prove_nothing():
    found = _find({"Hips/hip1.stl": b"", "Hips/hip2.stl": b"", "Pyro/p1.stl": b"", "Pyro/p2.stl": b""})
    assert found == []


def test_junk_proves_nothing_either_way():
    a, b = _stl(1), _stl(2)
    files = {
        "holder/a.stl": a,
        "holder/b.stl": b,
        "holder copy/a.stl": a,
        "holder copy/b.stl": b,
        "holder copy/Thumbs.db": OLE,
    }
    kinds = frozenset(junk.DEFAULT_KINDS)
    found = _find(files, ignore=lambda path, size: junk.proves_nothing(path.rsplit("/", 1)[-1], size, kinds))
    assert _going(found) == [("holder copy", "holder", Shape.TWIN)]
    assert found[0].files == 3  # the Thumbs.db goes with its folder


def test_a_macs_leftovers_the_look_confirmed_prove_nothing():
    fork = b"\x00\x05\x16\x07" + b"\0" * 4092
    files = {"Mek/Hips/_hip1.stl": fork, "Mek/Hips/_hip2.stl": fork, "Pyro/_p1.stl": fork, "Pyro/_p2.stl": fork}
    confirmed = set(files)
    assert _find(files, ignore=lambda path, size: path in confirmed) == []


# --- what a person did ---------------------------------------------------------------


def test_the_copy_holding_what_a_person_did_stays():
    a, b = _stl(1), _stl(2)
    found = _find(
        {"holder/a.stl": a, "holder/b.stl": b, "Deep/holder/a.stl": a, "Deep/holder/b.stl": b},
        did=lambda folder: "a printed status" if "Deep/holder/".startswith(folder + "/") else "",
    )
    assert _going(found) == [("holder", "Deep/holder", Shape.TWIN)]


def test_when_both_copies_hold_what_a_person_did_one_still_goes():
    # What a person did in it passes to the other: `Deep`, holding
    # nothing but its `holder`, is that copy, and goes.
    a, b = _stl(1), _stl(2)
    found = _find(
        {"holder/a.stl": a, "holder/b.stl": b, "Deep/holder/a.stl": a, "Deep/holder/b.stl": b},
        did=lambda folder: "a mark",
    )
    assert _going(found) == [("Deep", "", Shape.REPEAT)]


def test_a_copy_whose_model_holds_another_value_than_its_twin_stays():
    a, b = _stl(1), _stl(2)
    found = _find(
        {"holder/a.stl": a, "holder/b.stl": b, "Deep/holder/a.stl": a, "Deep/holder/b.stl": b},
        did=lambda folder: "a turn",
        keeps=lambda folder, copy_of: "the same model holds a different turn on each side",
    )
    assert _going(found) == []
    assert {c.kept for c in found} == {"the same model holds a different turn on each side"}


# --- round after round ---------------------------------------
#
# Models: one press removed 869 folders, and the look after it found 41
# more in 8 of the packs it took from - copies the removal had made. The
# three shapes, in small.


def _mortarman(c: bytes, d: bytes) -> dict[str, bytes]:
    """`_Mortarman` holding its files again inside it: Mudskulls, 12730."""
    return {
        "Mortarman/a.stl": c,
        "Mortarman/b.stl": d,
        "_Mortarman/a.stl": c,
        "_Mortarman/b.stl": d,
        "_Mortarman/Mortarman/a.stl": c,
        "_Mortarman/Mortarman/b.stl": d,
    }


def test_a_folder_that_held_its_files_twice_goes_once_the_repeat_has_gone():
    found = _find(_mortarman(_stl(1), _stl(2)))

    assert _going(found) == [
        ("_Mortarman/Mortarman", "_Mortarman", Shape.REPEAT),
        ("_Mortarman", "Mortarman", Shape.TWIN),
    ]
    # Each counts what is left of it at its turn: the page's totals are
    # what goes, nothing counted twice.
    assert [c.files for c in found] == [2, 2]


def _tyranids() -> dict[str, bytes]:
    """`VOD` holding the root's folders again, one of them holding itself
    once more inside: Tyranids, 12458."""
    a, b, l1, l2 = _stl(1), _stl(2), _stl(3), _stl(4)
    return {
        "Carnifex/a.stl": a,
        "Carnifex/b.stl": b,
        "Lictor/l1.stl": l1,
        "Lictor/l2.stl": l2,
        "VOD/Carnifex/a.stl": a,
        "VOD/Carnifex/b.stl": b,
        "VOD/Lictor/l1.stl": l1,
        "VOD/Lictor/l2.stl": l2,
        "VOD/Lictor/Lictor/l1.stl": l1,
        "VOD/Lictor/Lictor/l2.stl": l2,
        "VOD/Own/own.stl": _stl(5),
    }


def test_twins_whose_neighbours_differed_by_a_copy_go_once_it_has_gone():
    # While `VOD/Lictor` holds itself twice it is not `Lictor`, and
    # `VOD/Carnifex` beside it looks like another version's part.
    found = _find(_tyranids())

    assert _going(found) == [
        ("VOD/Lictor/Lictor", "VOD/Lictor", Shape.REPEAT),
        ("VOD/Carnifex", "Carnifex", Shape.TWIN),
        ("VOD/Lictor", "Lictor", Shape.TWIN),
    ]


def test_a_twins_renamed_twin_is_found_once_the_twin_has_gone():
    # Two twins and a third place holding their files under other names:
    # Battlecat, Masters of the Unicorns, 1664.
    a, b = _stl(1), _stl(2)
    found = _find(
        {
            "Diorama/STL/Battlecat/x.stl": a,
            "Diorama/STL/Battlecat/y.stl": b,
            "Diorama/STL/notes.stl": _stl(3),
            "HQ/Battlecat/x.stl": a,
            "HQ/Battlecat/y.stl": b,
            "HQ/other.stl": _stl(4),
            "HEROES Battlecat/p.stl": a,
            "HEROES Battlecat/q.stl": b,
        }
    )

    assert _going(found) == [
        ("Diorama/STL/Battlecat", "HQ/Battlecat", Shape.TWIN),
        ("HQ/Battlecat", "HEROES Battlecat", Shape.RENAMED),
    ]


def test_a_pack_keeps_every_files_bytes_across_the_rounds():
    files = {**_tyranids(), **{f"Mud/{k}": v for k, v in _mortarman(_stl(6), _stl(7)).items()}}
    found = _find(files)

    gone = [c.folder for c in found if c.goes]
    left = {data for path, data in files.items() if not any(path.startswith(g + "/") for g in gone)}
    assert left == set(files.values())


def test_a_copy_kept_in_one_round_is_said_once():
    a, b = _stl(1), _stl(2)
    files = {"holder/a.stl": a, "holder/b.stl": b, "Deep/holder/a.stl": a, "Deep/holder/b.stl": b}
    files.update(_mortarman(_stl(3), _stl(4)))
    held = ("holder", "Deep")

    found = _find(
        files,
        did=lambda folder: "a turn" if folder.split("/")[0] in held else "",
        keeps=lambda folder, copy_of: "the same model holds a different turn on each side",
    )

    assert [c.folder for c in found if not c.goes] == ["Deep"]
    assert [c.folder for c in found if c.goes] == ["_Mortarman/Mortarman", "_Mortarman"]


def test_a_folder_staying_is_never_taken_nor_what_it_made():
    # The removal's: once `_Mortarman/Mortarman` stays at its turn,
    # `_Mortarman` is no twin of `Mortarman`.
    models = set(_mortarman(b"", b""))
    found = find_in_pack(
        _rows(_mortarman(_stl(1), _stl(2))),
        lambda path, size: size == 0,
        lambda folder: "",
        models,
        None,
        frozenset({"_Mortarman/Mortarman"}),
    )

    assert _going(found) == []


def test_a_copy_whose_place_goes_after_it_ends_where_its_files_stay():
    found = _find(_tyranids())
    listed = duplicates.PackListed(1, "Tyranids", "/x/Tyranids", tuple(found), left_out=False)

    first, carnifex, lictor = listed.going
    assert listed.ending(first) == duplicates.Ending("Lictor", "VOD/Lictor")
    assert listed.ending(carnifex) is None and listed.ending(lictor) is None
    # A pack left out keeps everything: nothing goes after anything.
    assert duplicates.PackListed(1, "Tyranids", "/x", tuple(found), left_out=True).ending(first) is None


# --- a library ------------------------------------------------------------------------


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    a, b = _stl(1), _stl(2)
    nomiro = root / "Anime/Nomiro"
    for folder in ("holder", "Anime_Nomiro/holder"):
        _write(nomiro / folder / "a.stl", a)
        _write(nomiro / folder / "b.stl", b)
    _write(nomiro / "Anime_Nomiro/other/c.stl", _stl(3))
    for folder in ("holder", "Anime_Nomiro/holder"):
        _write(nomiro / folder / "cover.jpg", b"\xff\xd8\xff\xe0 cover")
    glider = root / "Planes/Glider152"
    _write(glider / "c1.stl", _stl(4))
    _write(glider / "c2.stl", _stl(5))
    _write(glider / "Glider152/c1.stl", _stl(4))
    _write(glider / "Glider152/c2.stl", _stl(5))
    _write(glider / "Glider152/Thumbs.db", OLE)
    walls = root / "Terrain/Gothic"
    _write(walls / "SLA/Wall/Damaged/d.stl", _stl(6))
    _write(walls / "SLA/Wall/Intact/i.stl", _stl(7))
    _write(walls / "FDM/Wall/Damaged/d.stl", _stl(6))
    _write(walls / "FDM/Wall/Intact/i.stl", _stl(8))
    _write(root / "Fantasy/Knight/knight.stl", _stl(9))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _pack(conn, root, relative):
    return library_db.find_pack_by_stl_out_path(conn, str(root / relative))


def _look(config, conn):
    looked = duplicates.look_for_duplicates(config, STL_LIB)
    assert looked.finished
    folder = library_folders.folder(conn, STL_LIB)
    return duplicates.listing(conn, folder, duplicates.load(config.config_path, folder))


def test_the_look_finds_the_copies_and_keeps_them(library):
    config, conn, folder, root = library

    looked = duplicates.look_for_duplicates(config, STL_LIB)

    assert (looked.packs, looked.folders) == (2, 2)
    record = duplicates.load(config.config_path, folder)
    listing = duplicates.listing(conn, folder, record)
    assert [(p.pack, [(c.folder, c.copy_of) for c in p.going]) for p in listing.packs] == [
        ("Glider152", [("Glider152", "")]),
        ("Nomiro", [("Anime_Nomiro/holder", "holder")]),
    ]
    assert listing.folders == 2 and listing.models == 4


def test_the_removal_takes_the_copies_and_nothing_else(library):
    config, conn, folder, root = library
    listing = _look(config, conn)
    nomiro = _pack(conn, root, "Anime/Nomiro")
    before = conn.execute("SELECT COUNT(*) FROM models WHERE pack_id = ?", (nomiro["id"],)).fetchone()[0]

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and removed.folders == 2 and removed.models == 4 and not removed.kept
    assert not (root / "Anime/Nomiro/Anime_Nomiro/holder").exists()
    assert (root / "Anime/Nomiro/holder/a.stl").exists() and (root / "Anime/Nomiro/Anime_Nomiro/other/c.stl").exists()
    assert not (root / "Planes/Glider152/Glider152").exists() and (root / "Planes/Glider152/c1.stl").exists()
    assert (root / "Terrain/Gothic/SLA/Wall/Damaged/d.stl").exists()
    after = conn.execute("SELECT COUNT(*) FROM models WHERE pack_id = ?", (nomiro["id"],)).fetchone()[0]
    assert after == before - 2
    assert not conn.execute(
        "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path LIKE 'Anime_Nomiro/holder/%'", (nomiro["id"],)
    ).fetchone()


def test_a_folder_the_copies_left_empty_is_said_as_in_their_own_pack(tmp_path, caplog):
    """The line named the pack holding the copies' files ("from “holder”
    in the same pack"), not the pack the folder was in."""
    import logging

    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    a, b = _stl(1), _stl(2)
    nomiro = root / "Anime/Nomiro"
    for folder in ("holder", "Wrap/copy one", "Wrap/copy two"):
        _write(nomiro / folder / "a.stl", a)
        _write(nomiro / folder / "b.stl", b)
    _write(nomiro / "other/c.stl", _stl(3))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    listing = _look(config, conn)
    assert [(c.folder, c.copy_of) for c in listing.packs[0].going] == [
        ("Wrap/copy one", "holder"),
        ("Wrap/copy two", "holder"),
    ]

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")
    conn.close()

    assert removed.folders == 2 and not (nomiro / "Wrap").exists() and (nomiro / "holder/a.stl").exists()
    [line] = [r.getMessage() for r in caplog.records if "left empty" in r.getMessage()]
    assert line == f"owner deleted the folder Wrap from the pack “Nomiro” (pack 1, {nomiro}), left empty"


def test_the_list_after_a_removal_holds_only_what_stayed(library):
    """After a removal the page must not list every copy again, its
    pictures gone with them. The index no longer holds a removed folder,
    so the list leaves it out."""
    config, conn, folder, root = library
    listing = _look(config, conn)
    copy = root / "Anime/Nomiro/Anime_Nomiro/holder/a.stl"
    copy.write_bytes(_stl(1) + b"more")

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.folders == 1 and [where for where, _why in removed.kept] == ["Nomiro/Anime_Nomiro/holder"]
    after = duplicates.listing(conn, folder, duplicates.load(config.config_path, folder))
    assert [(p.pack, [c.folder for c in p.going]) for p in after.packs] == [("Nomiro", ["Anime_Nomiro/holder"])]
    assert (after.folders, after.models) == (1, 2)


def test_the_list_after_a_whole_removal_is_empty(library):
    config, conn, folder, root = library
    listing = _look(config, conn)

    duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    after = duplicates.listing(conn, folder, duplicates.load(config.config_path, folder))
    assert after.packs == () and after.folders == 0 and after.record is not None


def test_a_pack_left_out_stays_as_it_is(library):
    config, conn, folder, root = library
    _look(config, conn)
    glider = _pack(conn, root, "Planes/Glider152")

    duplicates.leave_out(config.config_path, folder, glider["id"], True)
    listing = duplicates.listing(conn, folder, duplicates.load(config.config_path, folder))
    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.folders == 1
    assert (root / "Planes/Glider152/Glider152").exists()
    assert not (root / "Anime/Nomiro/Anime_Nomiro/holder").exists()


def test_a_pack_left_out_stays_left_out_when_looked_at_again(library):
    config, conn, folder, root = library
    _look(config, conn)
    glider = _pack(conn, root, "Planes/Glider152")
    duplicates.leave_out(config.config_path, folder, glider["id"], True)

    listing = _look(config, conn)

    assert [p.pack for p in listing.packs if p.left_out] == ["Glider152"]


def test_two_packs_left_out_at_once_are_both_kept(library, monkeypatch):
    """Each box posts itself as it is switched, and FastAPI serves each
    post in its own thread: the first switch is held between reading the
    record and writing it back until the second has read it too. Both
    packs stay left out."""
    config, conn, folder, root = library
    _look(config, conn)
    glider = _pack(conn, root, "Planes/Glider152")["id"]
    nomiro = _pack(conn, root, "Anime/Nomiro")["id"]
    first_read, second_read = threading.Event(), threading.Event()
    real = duplicates.load

    def held(config_path, library):
        record = real(config_path, library)
        if threading.current_thread().name == "first":
            first_read.set()
            second_read.wait(timeout=1)
        else:
            second_read.set()
        return record

    monkeypatch.setattr(duplicates, "load", held)
    first = threading.Thread(target=duplicates.leave_out, args=(config.config_path, folder, glider, True), name="first")
    second = threading.Thread(target=duplicates.leave_out, args=(config.config_path, folder, nomiro, True))
    first.start()
    assert first_read.wait(timeout=5)
    second.start()
    first.join(timeout=5)
    second.join(timeout=5)

    assert real(config.config_path, folder).left_out == {glider, nomiro}


def test_a_folder_changed_since_its_index_stays_and_is_named(library):
    config, conn, folder, root = library
    listing = _look(config, conn)
    copy = root / "Anime/Nomiro/Anime_Nomiro/holder/a.stl"
    copy.write_bytes(_stl(1) + b"more")

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.kept == [("Nomiro/Anime_Nomiro/holder", "a file in it changed since it was indexed")]
    assert copy.exists()



def test_a_copy_whose_one_file_cannot_go_is_half_deleted_and_named(library, monkeypatch):
    """copies.remove_folder's failed branch through this page: the folder
    named with the share's reason, the pack read again so its rows say
    what is left, and the other copy still removed."""
    config, conn, folder, root = library
    listing = _look(config, conn)
    nomiro = _pack(conn, root, "Anime/Nomiro")
    refuse_unlink_of(monkeypatch, "b.stl")

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and removed.kept == []
    ((where, why),) = removed.failed
    assert where == "Nomiro/Anime_Nomiro/holder"
    assert why.startswith("could not be deleted: b.stl: permission denied")
    assert "1 could not be removed; the log says why." in removed.summary()
    copy = root / "Anime/Nomiro/Anime_Nomiro/holder"
    assert sorted(path.name for path in copy.iterdir()) == ["b.stl"]
    models = {row[0] for row in conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (nomiro["id"],))}
    assert models == {"holder/a.stl", "holder/b.stl", "Anime_Nomiro/holder/b.stl", "Anime_Nomiro/other/c.stl"}
    indexed = conn.execute(
        "SELECT relative_path FROM pack_files WHERE pack_id = ? AND relative_path LIKE 'Anime_Nomiro/holder/%'",
        (nomiro["id"],),
    ).fetchall()
    assert [row[0] for row in indexed] == ["Anime_Nomiro/holder/b.stl"]
    assert (root / "Anime/Nomiro/holder/b.stl").exists()
    assert removed.folders == 1 and not (root / "Planes/Glider152/Glider152").exists()

def _printed(conn, pack_id: int, relative: str, status: str) -> None:
    with conn:
        conn.execute(
            "UPDATE models SET printed_status = ? WHERE pack_id = ? AND relative_path = ?", (status, pack_id, relative)
        )


def test_a_folders_printed_status_passes_to_its_twin(library):
    config, conn, folder, root = library
    nomiro = _pack(conn, root, "Anime/Nomiro")
    # Both copies hold what a person did: the shallower stays.
    _printed(conn, nomiro["id"], "Anime_Nomiro/holder/a.stl", "successful")
    _printed(conn, nomiro["id"], "holder/b.stl", "failed")
    listing = _look(config, conn)

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.kept == [] and not (root / "Anime/Nomiro/Anime_Nomiro/holder").exists()
    statuses = dict(
        conn.execute("SELECT relative_path, printed_status FROM models WHERE pack_id = ?", (nomiro["id"],)).fetchall()
    )
    assert (statuses["holder/a.stl"], statuses["holder/b.stl"]) == ("successful", "failed")


def test_a_folder_whose_twin_holds_another_printed_status_stays(library):
    config, conn, folder, root = library
    listing = _look(config, conn)
    nomiro = _pack(conn, root, "Anime/Nomiro")
    _printed(conn, nomiro["id"], "Anime_Nomiro/holder/a.stl", "successful")
    _printed(conn, nomiro["id"], "holder/a.stl", "failed")

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.kept == [
        ("Nomiro/Anime_Nomiro/holder", "the same model holds a different printed status on each side")
    ]
    assert (root / "Anime/Nomiro/Anime_Nomiro/holder").exists()


def test_an_old_page_is_refused(library):
    config, conn, folder, root = library
    _look(config, conn)

    with pytest.raises(DuplicatesRefused, match="look at the list again"):
        duplicates.remove_duplicates(config, STL_LIB, "an old page", who="owner")


def test_nothing_is_removed_before_a_look(library):
    config, _conn_, _folder, _root = library

    with pytest.raises(DuplicatesRefused, match="press Check first"):
        duplicates.remove_duplicates(config, STL_LIB, "", who="owner")


def test_a_cover_that_went_with_a_copy_is_found_again(library):
    config, conn, folder, root = library
    nomiro = _pack(conn, root, "Anime/Nomiro")
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO pack_covers (pack_id, relative_path, source, source_sha1) "
            "VALUES (?, ?, 'first_image', 'x')",
            (nomiro["id"], "Anime_Nomiro/holder/cover.jpg"),
        )
    listing = _look(config, conn)

    duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    cover = library_db.get_pack_cover(conn, nomiro["id"])
    assert cover is not None and cover["relative_path"] == "holder/cover.jpg"


def test_forgetting_a_library_forgets_its_look(library):
    config, conn, folder, _root = library
    _look(config, conn)

    duplicates.forget(config.config_path, STL_LIB)

    assert duplicates.load(config.config_path, folder) is None


# --- Move to category: junk proves nothing there either ---------------------------------


def test_a_folder_moved_onto_its_copy_is_deleted_although_it_holds_a_thumbs_db(library):
    config, conn, folder, root = library
    knight = _pack(conn, root, "Fantasy/Knight")
    _write(root / "Fantasy/Knight/Extra/knight.stl", _stl(9))
    _write(root / "Fantasy/Knight/Extra/Thumbs.db", OLE)
    _write(root / "Heroes/Extra/knight.stl", _stl(9))
    reconcile_library(config, folder_id=None)
    from omnichest3d.execution import content_index

    content_index.index_library(config)

    plan = folder_moves.plan_folder_moves(
        conn, config, pack_id=knight["id"], folders=["Extra"], category="Heroes", keep_tags=False
    )

    assert [c.folder for c in plan.copies] == ["Extra"]
    result = folder_moves.apply_folder_moves(conn, config, plan, moved_by=None, who="owner")
    assert result.deleted and not result.unproved and not result.failed
    assert not (root / "Fantasy/Knight/Extra").exists()


@pytest.fixture
def rounds_library(tmp_path):
    """Two packs whose copies come round after round: Mudskulls'
    `_Mortarman` and the Tyranids' `VOD`."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    for path, data in _mortarman(_stl(1), _stl(2)).items():
        _write(root / "Military/Mudskulls" / path, data)
    for path, data in _tyranids().items():
        _write(root / "Xenos/Tyranids" / path, data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def test_one_press_removes_what_a_look_after_it_would_find(rounds_library):
    config, conn, folder, root = rounds_library
    listing = _look(config, conn)
    assert [(p.pack, [c.folder for c in p.going]) for p in listing.packs] == [
        ("Mudskulls", ["_Mortarman/Mortarman", "_Mortarman"]),
        ("Tyranids", ["VOD/Lictor/Lictor", "VOD/Carnifex", "VOD/Lictor"]),
    ]

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and removed.folders == 5 and not removed.kept and not removed.failed
    assert sorted(path.name for path in (root / "Military/Mudskulls").iterdir()) == ["Mortarman"]
    assert sorted(path.name for path in (root / "Xenos/Tyranids/VOD").iterdir()) == ["Own"]
    assert (root / "Xenos/Tyranids/Lictor/l1.stl").exists() and (root / "Xenos/Tyranids/Carnifex/a.stl").exists()
    assert _look(config, conn).packs == ()


def test_a_copy_found_once_another_has_gone_stays_when_that_one_stays(rounds_library):
    config, conn, folder, root = rounds_library
    listing = _look(config, conn)
    changed = root / "Xenos/Tyranids/VOD/Lictor/Lictor/l1.stl"
    changed.write_bytes(_stl(3) + b"more")

    removed = duplicates.remove_duplicates(config, STL_LIB, listing.fingerprint, who="owner")

    waits = "it is a copy only once others before it are deleted, and “VOD/Lictor/Lictor” stayed"
    assert removed.kept == [
        ("Tyranids/VOD/Lictor/Lictor", "a file in it changed since it was indexed"),
        ("Tyranids/VOD/Carnifex", waits),
        ("Tyranids/VOD/Lictor", waits),
    ]
    assert (root / "Xenos/Tyranids/VOD/Carnifex/a.stl").exists() and changed.exists()
    # The other pack's copies go as they would have.
    assert not (root / "Military/Mudskulls/_Mortarman").exists()


def test_the_page_draws_a_copy_beside_where_its_files_stay_in_the_end(rounds_library):
    config, conn, _folder, _root = rounds_library
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    _look(config, conn)
    with TestClient(create_app(config)) as c:
        login = c.get("/login").text
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(login)})
        page = " ".join(c.get(f"/admin/libraries/{STL_LIB}/duplicates").text.split())

    assert "<p>5 folders in 2 packs: " in page
    # `_Mortarman/Mortarman` repeats the files beside it in `_Mortarman`,
    # which goes after it as `Mortarman`'s twin: its files stay there.
    first = page.split("<code>_Mortarman/Mortarman</code>", 1)[1].split('<div class="duplicates-pair">', 1)[0]
    assert "A copy of <code>_Mortarman</code>, which goes too." in first
    assert '<code>Mortarman</code> <span class="why">(stays)</span>' in first
    second = page.split('<code>_Mortarman</code> <span class="why">(goes)</span>', 1)[1]
    second = second.split('<div class="duplicates-pair">', 1)[0]
    assert "which goes too" not in second and '<code>Mortarman</code> <span class="why">(stays)</span>' in second
    lictor = page.split("<code>VOD/Lictor/Lictor</code>", 1)[1].split('<div class="duplicates-pair">', 1)[0]
    assert "A copy of <code>VOD/Lictor</code>, which goes too." in lictor
    assert '<code>Lictor</code> <span class="why">(stays)</span>' in lictor


def test_prove_again_sets_a_folder_against_the_rest_of_its_own_pack(library):
    config, conn, folder, root = library
    nomiro = _pack(conn, root, "Anime/Nomiro")
    pack_dir = root / "Anime/Nomiro"
    (pack_dir / "holder/a.stl").unlink()  # the only other copy of a.stl

    why = copies.prove_again(
        conn, nomiro["id"], "Anime_Nomiro/holder", pack_dir / "Anime_Nomiro/holder", nomiro["id"], pack_dir, "Nomiro"
    )

    assert why == "“Nomiro” changed since it was indexed"


# --- the page -------------------------------------------------------------------------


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


def test_the_copies_are_drawn_open_under_the_button(client, library):
    """The list is drawn open, under the line counting what Remove duplicate
    copies takes and its button."""
    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)

    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates").text.split())

    assert "<details" not in page.split("<main", 1)[1]
    assert "<h3>Packs holding a folder twice (2)</h3>" in page and "<p>2 folders in 2 packs: " in page
    assert page.index(">Remove duplicate copies</button>") < page.index('id="duplicates-copies"')
    # The pairs across packs are the next step's.
    assert "duplicates-tabs" not in page and "Identical packs" not in page


def test_the_page_looks_then_lists_then_removes_what_it_listed(client, library):
    _config_, conn, _folder, root = library

    first = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates").text.split())
    assert "Not yet checked." in first and "Remove duplicate copies" not in first

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)}, follow_redirects=False
    )
    assert looked.status_code == 303
    assert looked.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=duplicates"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page and "2 folders in 2 packs" in import_page
    assert f'id="check-about-{STL_LIB}-duplicates"' in import_page

    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    text = " ".join(page.split())
    assert "<p>2 folders in 2 packs: " in text
    assert "<code>Anime_Nomiro/holder</code> <span class=\"why\">(goes)</span>" in text
    assert "<code>holder</code> <span class=\"why\">(stays)</span>" in text
    assert "The files beside it" in text

    glider = _pack(conn, root, "Planes/Glider152")
    left = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/leave-out",
        data={"csrf_token": _csrf(page), "pack_id": str(glider["id"]), "value": "on"},
        headers={"HX-Request": "true"},
    )
    body = " ".join(left.text.split())
    assert left.status_code == 200 and f'id="duplicates-pack-{glider["id"]}"' in body
    assert 'id="duplicates-summary" hx-swap-oob="true"' in body and "<p>1 folder in 1 pack: " in body

    done = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/remove",
        data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(left.text)},
        follow_redirects=False,
    )
    assert done.status_code == 303 and done.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=duplicates"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    assert not (root / "Anime/Nomiro/Anime_Nomiro/holder").exists()
    assert (root / "Planes/Glider152/Glider152").exists()
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page
    # What went is no longer listed: the pack left out stays, and the row
    # has nothing to remove.
    assert "2 folders in 2 packs" not in import_page and "1 folder in 1 pack" not in import_page
    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates").text.split())
    assert "Removed 1 folder from 1 pack, 2 models among their files." in after
    assert "Anime_Nomiro/holder" not in after and "<code>Glider152</code>" in after


def test_a_box_saves_without_javascript_too(client, library):
    config, conn, folder, root = library
    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(page)})
    _wait(client.app.state.import_jobs)
    glider = _pack(conn, root, "Planes/Glider152")

    saved = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/leave-out",
        data={"csrf_token": _csrf(page), "pack_id": str(glider["id"]), "value": "on"},
        follow_redirects=False,
    )

    assert saved.status_code == 303
    assert duplicates.load(config.config_path, folder).left_out == {glider["id"]}


def test_the_library_lock_held_elsewhere_removes_nothing(client, library):
    config, _conn_, _folder, root = library
    duplicates.look_for_duplicates(config, STL_LIB)
    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.app.state.library_lock.take("a library import", STL_LIB)

    done = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/remove",
        data={"csrf_token": _csrf(page), "fingerprint": _fingerprint(page)},
        follow_redirects=False,
    )

    assert done.status_code == 303 and said_by(done).get("busy") == "library"
    assert (root / "Anime/Nomiro/Anime_Nomiro/holder").exists()


def test_a_viewer_cannot_reach_it(library):
    config, conn, _folder, _root = library
    viewer = library_db.add_user(conn, "viewer", "viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "viewer", "password": "testpass123", "csrf_token": _csrf(page)})
        assert c.get(f"/admin/libraries/{STL_LIB}/duplicates", follow_redirects=False).status_code in (303, 403)


def test_a_leave_out_is_refused_while_the_removal_runs(client, library):
    """A box switched while Remove them runs was saved and passed over
    by the running removal. It is drawn disabled now, and a switch
    posted anyway is not saved."""
    from omnichest3d.webui import library_lock

    config, conn, folder, root = library
    duplicates.look_for_duplicates(config, STL_LIB)
    glider = _pack(conn, root, "Planes/Glider152")
    lock = client.app.state.library_lock
    assert lock.take(library_lock.DUPLICATES, STL_LIB) is None
    try:
        page = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
        assert f'id="duplicates-leave-{glider["id"]}" name="value" value="on" disabled>' in page
        refused = client.post(
            f"/admin/libraries/{STL_LIB}/duplicates/leave-out",
            data={"csrf_token": _csrf(page), "pack_id": str(glider["id"]), "value": "on"},
            headers={"HX-Request": "true"},
        )
    finally:
        lock.release(library_lock.DUPLICATES, STL_LIB)

    assert refused.status_code == 200 and "Not saved. Duplicates are being removed" in refused.text
    assert duplicates.load(config.config_path, folder).left_out == set()
