"""Packs and folders another pack holds.

Across packs the admin picks and the page proposes - the standalone pack
stays and the copy inside the bundle goes, unless the other one holds
prints, marks or a chosen cover. One library's cases are here in small:
*Complete Big Batch* filed twice, *Plinth* and *Plinth 2*, *Superhen
Bust* inside *DC*, *Flash* spread through it, *Aunt May* inside a pack
that is itself plus a picture, `Aeromodelos` held by *Pack aviones*,
`Vault` in *Code2 - January* and in *Code2*, a sorted folder whose only
other copy is in an `_UNSORTED` bundle - and what is never a pair: two
packs sharing a picture, a 600 KB `bases` folder."""

from __future__ import annotations

import dataclasses
import html
import json
import os

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_duplicates import _csrf, _stl, _wait, _write
from tests.unit.test_folder_moves import refuse_unlink_of
from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import duplicate_pairs, duplicates
from omnichest3d.execution.duplicate_pairs import FIRST, NEITHER, SECOND, Kind, Pair, PairsRefused, Side
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB = 1


def _small(seed: int) -> bytes:
    """A 10 KB model, its bytes its own."""
    return _stl(seed, triangles=200)


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    files = {
        # Identical packs: the one in _UNSORTED goes.
        "Star Wars/Complete Big Batch/bb1.stl": _small(10),
        "Star Wars/Complete Big Batch/bb2.stl": _small(11),
        "_UNSORTED/Big Batch/bb1.stl": _small(10),
        "_UNSORTED/Big Batch/bb2.stl": _small(11),
        # Identical, one named as the other's copy.
        "Fantasy/Plinth/p.stl": _small(12),
        "Fantasy/Plinth 2/p.stl": _small(12),
        # A pack inside a bigger one, its copy one folder of it; and one
        # spread through it.
        "Heroes/Superhen Bust/s1.stl": _small(13),
        "Heroes/Superhen Bust/s2.stl": _small(14),
        "Heroes/DC/Superhen Bust/s1.stl": _small(13),
        "Heroes/DC/Superhen Bust/s2.stl": _small(14),
        "Heroes/DC/Batman/b.stl": _small(15),
        "Heroes/DC/Misc1/f1.stl": _small(16),
        "Heroes/DC/Misc1/x.stl": _small(17),
        "Heroes/DC/Misc2/f2.stl": _small(18),
        "Heroes/Flash/f1.stl": _small(16),
        "Heroes/Flash/f2.stl": _small(18),
        # A pack identical to one that is itself and a picture.
        "Chibi/Aunt May/am.stl": _small(19),
        "Chibi/3DXM Aunt May/am.stl": _small(19),
        "Chibi/3DXM Aunt May/promo.jpg": b"\xff\xd8\xff\xe0 aunt may",
        # A top-level folder another pack holds, spread through it.
        "Vehicles/RC/Aeromodelos/a1.stl": _stl(20),
        "Vehicles/RC/Aeromodelos/a2.stl": _stl(21),
        "Vehicles/RC/Other/o.stl": _small(22),
        "Vehicles/Pack aviones/x/a1.stl": _stl(20),
        "Vehicles/Pack aviones/y/a2.stl": _stl(21),
        "Vehicles/Pack aviones/z.stl": _small(23),
        # A folder in two packs: the bigger pack's copy goes.
        "Fantasy/Code2 - January/Vault/v1.stl": _stl(24),
        "Fantasy/Code2 - January/Vault/v2.stl": _stl(25),
        "Fantasy/Code2 - January/Other/c.stl": _small(26),
        "Fantasy/Code2/Jan/Vault/v1.stl": _stl(24),
        "Fantasy/Code2/Jan/Vault/v2.stl": _stl(25),
        "Fantasy/Code2/Feb/f.stl": _small(27),
        "Fantasy/Code2/Mar/m.stl": _small(28),
        # Never a pair: a shared picture, a small shared folder.
        "Art/Pictures A/shared.jpg": b"\xff\xd8\xff\xe0 shared",
        "Art/Pictures B/shared.jpg": b"\xff\xd8\xff\xe0 shared",
        "Art/Pictures B/b.stl": _small(29),
        "Bases/Madox/bases/b.stl": _small(30),
        "Bases/Madox/other.stl": _small(31),
        "Bases/Madox Dec/bases/b.stl": _small(30),
        "Bases/Madox Dec/d.stl": _small(32),
        # A sorted folder whose only other copy is in an _UNSORTED bundle.
        "Chibi/Funko/baby grout/g1.stl": _stl(33),
        "Chibi/Funko/baby grout/g2.stl": _stl(34),
        "Chibi/Funko/other.stl": _small(35),
        "_UNSORTED/Gnomes Chibis/q/g1.stl": _stl(33),
        "_UNSORTED/Gnomes Chibis/r/g2.stl": _stl(34),
        "_UNSORTED/Gnomes Chibis/s.stl": _small(36),
    }
    for relative, data in files.items():
        _write(root / relative, data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _id(conn, root, relative) -> int:
    return library_db.find_pack_by_stl_out_path(conn, str(root / relative))["id"]


def _named(conn):
    names = {row[0]: row[1] for row in conn.execute("SELECT id, display_name FROM packs")}

    def said(side: Side) -> str:
        return names[side.pack_id] + (f"/{side.folder}" if side.folder else "")

    return said


def _find(config, conn):
    from omnichest3d.execution import copies

    folder = library_folders.folder(conn, STL_LIB)
    return duplicate_pairs.find_pairs(conn, STL_LIB, copies.ProvesNothing(config, conn, folder).of)


def _proposals(config, conn) -> set[tuple[str, str, str, str]]:
    """(kind, the side that goes or "-", the other side, ...) per pair."""
    said = _named(conn)
    out = set()
    for pair in _find(config, conn):
        going = pair.side(pair.proposal)
        out.add((pair.kind.value, said(going) if going else "-", said(pair.first), said(pair.second)))
    return out


def _look(config, conn):
    looked = duplicates.look_for_duplicates(config, STL_LIB)
    assert looked.finished
    folder = library_folders.folder(conn, STL_LIB)
    return duplicate_pairs.listing(conn, folder, duplicate_pairs.load(config.config_path, folder))


def _pick_every_folder(config, conn, pack_id):
    """An admin picks each folder of a selection to go, of which the page
    proposes none, and the look is made again."""
    left = [p.pair for p in _look(config, conn).pairs if p.pair.why == duplicate_pairs.SELECTION]
    assert left and all(pair.proposal == NEITHER for pair in left)
    for pair in left:
        for which in (FIRST, SECOND):
            if pair.side(which).pack_id == pack_id and pair.side(which).folder:
                duplicate_pairs.choose(conn, STL_LIB, pair, which, None)
    return _look(config, conn)


# --- what the page proposes -----------------------------------------------------------


def test_each_kind_of_pair_is_found_with_its_proposal(library):
    config, conn, _folder, _root = library

    found = _proposals(config, conn)

    going = {(kind, goes) for kind, goes, _a, _b in found}
    assert ("same", "Big Batch") in going  # the one in _UNSORTED
    assert ("same", "Plinth 2") in going  # named as the other's copy
    assert ("inside", "DC/Superhen Bust") in going  # the copy inside the bundle
    # The other is itself and a picture: identical over what is not a
    # picture, and the one holding its picture stays.
    assert ("same", "Aunt May") in going
    assert ("folder", "RC/Aeromodelos") in going
    assert ("folder", "Code2/Jan") in going  # the bigger pack's copy, its wrapper with it
    # Flash is spread through DC: nothing proposed.
    assert ("inside", "-", "Flash", "DC") in found
    # The sorted folder whose only other copy is in an _UNSORTED bundle.
    assert ("folder", "-", "Funko/baby grout", "Gnomes Chibis") in found


def test_what_is_never_a_pair(library):
    config, conn, _folder, _root = library

    sides = {side for _kind, _goes, a, b in _proposals(config, conn) for side in (a, b)}

    # Two packs sharing a picture hold no model in common; a 10 KB
    # `bases` folder saves nothing worth its name.
    assert not {s for s in sides if s.startswith(("Pictures", "Madox"))}


def test_what_a_person_did_keeps_its_side(library):
    config, conn, _folder, root = library
    unsorted = _id(conn, root, "_UNSORTED/Big Batch")
    admin = library_db.add_user(conn, "owner", "admin")
    with conn:
        conn.execute(
            "INSERT INTO user_marks (user_id, kind, pack_id, created_at) VALUES (?, 'favorite', ?, 'now')",
            (admin, unsorted),
        )

    found = _proposals(config, conn)

    assert ("same", "Complete Big Batch", "Big Batch", "Complete Big Batch") in found


def _big_batch(conn, root) -> tuple[int, int]:
    """(the Big Batch filed in _UNSORTED, which goes; the one that stays)."""
    return _id(conn, root, "_UNSORTED/Big Batch"), _id(conn, root, "Star Wars/Complete Big Batch")


def _model(conn, pack_id: int, relative: str) -> int:
    return conn.execute(
        "SELECT id FROM models WHERE pack_id = ? AND relative_path = ?", (pack_id, relative)
    ).fetchone()[0]


def _tagged(conn, pack_id: int) -> None:
    """A tag on the pack: what a person did, so that when the other side
    holds some too, the order after it says which goes."""
    library_db.add_tag_to_packs(conn, [pack_id], "kept", user_id=None)


def _pair_of(config, conn, ids: set[int]) -> Pair:
    (pair,) = [p for p in _find(config, conn) if {p.first.pack_id, p.second.pack_id} == ids]
    return pair


def test_two_identical_tagged_packs_still_get_a_proposal(library):
    # Two identical packs, each carrying its own tags - the pack that
    # stays inherits all of them.
    config, conn, _folder, root = library
    going, staying = _big_batch(conn, root)
    admin = library_db.add_user(conn, "owner", "admin")
    clone = library_db.add_tag_to_packs(conn, [going], "clone wars", user_id=admin)[0]
    squad = library_db.add_tag_to_packs(conn, [staying], "squad", user_id=admin)[0]

    pair = _pair_of(config, conn, {going, staying})

    assert pair.side(pair.proposal).pack_id == going
    assert pair.why == "the side that goes is filed in _UNSORTED"
    assert pair.first.did == pair.second.did == "a tag"

    listing = _look(config, conn)
    duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert library_db.get_pack(conn, going) is None
    tags = {row[0] for row in conn.execute("SELECT tag_id FROM pack_tags WHERE pack_id = ?", (staying,))}
    assert tags == {clone, squad}


def test_a_printed_status_a_printer_and_a_turn_go_to_the_twin_model(library):
    config, conn, _folder, root = library
    going, staying = _big_batch(conn, root)
    printer = library_db.add_printer(conn, "Prusa", "fdm")
    turned, twin = _model(conn, going, "bb1.stl"), _model(conn, staying, "bb1.stl")
    library_db.set_model_printed_status(conn, turned, "successful", printer_id=printer)
    library_db.set_model_orientation(conn, turned, "1,0,0,0,0,-1,0,1,0")
    library_db.record_thumbnail(conn, twin, b"drawn upright")
    job = conn.execute(
        "INSERT INTO print_jobs (path, size_bytes, modified_at, read_at) VALUES ('/prints/bb1.gcode', 1, 'x', 'x')"
    ).lastrowid
    link = conn.execute(
        "INSERT INTO print_job_objects (print_job_id, name, model_id, pack_id, link_state, confirmed_at) "
        "VALUES (?, 'bb1', ?, ?, 'confirmed', 'then')",
        (job, turned, going),
    ).lastrowid
    conn.commit()
    _tagged(conn, staying)

    pair = _pair_of(config, conn, {going, staying})
    assert pair.side(pair.proposal).pack_id == going and pair.side(pair.proposal).removable
    listing = _look(config, conn)
    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert not removed.kept and library_db.get_pack(conn, going) is None
    row = conn.execute(
        "SELECT printed_status, printer_id, orientation, preview_stale FROM models WHERE id = ?", (twin,)
    ).fetchone()
    assert tuple(row) == ("successful", printer, "1,0,0,0,0,-1,0,1,0", 1)
    # Drawn upright, it is drawn again turned.
    assert library_db.get_thumbnail_data(conn, twin) is None
    assert tuple(
        conn.execute("SELECT model_id, pack_id, link_state FROM print_job_objects WHERE id = ?", (link,)).fetchone()
    ) == (twin, staying, "confirmed")


def test_two_different_turns_keep_the_pair_from_being_proposed(library):
    config, conn, _folder, root = library
    going, staying = _big_batch(conn, root)
    library_db.set_model_orientation(conn, _model(conn, going, "bb1.stl"), "1,0,0,0,0,-1,0,1,0")
    library_db.set_model_orientation(conn, _model(conn, staying, "bb1.stl"), "1,0,0,0,0,1,0,-1,0")

    pair = _pair_of(config, conn, {going, staying})

    assert pair.proposal == NEITHER
    assert pair.why == "the same model holds a different turn on each side"
    assert not pair.first.removable and not pair.second.removable


def test_a_value_only_one_side_holds_passes_and_a_chosen_cover_keeps_its_side(library):
    config, conn, _folder, root = library
    going, staying = _big_batch(conn, root)
    # The same printed status on both: nothing to give, nothing in the way.
    library_db.set_model_printed_status(conn, _model(conn, going, "bb2.stl"), "failed")
    library_db.set_model_printed_status(conn, _model(conn, staying, "bb2.stl"), "failed")
    assert _pair_of(config, conn, {going, staying}).side(FIRST).removable
    # A cover an admin chose in the one that would go: the other goes.
    library_db.set_pack_cover(conn, going, "bb1.stl", "admin", "sha")

    pair = _pair_of(config, conn, {going, staying})

    assert pair.side(pair.proposal).pack_id == staying
    going_side = pair.first if pair.first.pack_id == going else pair.second
    assert going_side.stays == "deleting it would lose this pack's chosen cover"


# --- a pair never loses both sides ------------------------------------------------------


def _side(pack_id, folder="", size=10):
    return Side(pack_id, folder, 1, size, 1)


def _name(side: Side) -> str:
    return f"{side.pack_id}/{side.folder}"


def test_a_side_whose_files_rest_on_what_goes_first_is_held_back():
    # Pack 2's folder `big` goes first, proved by pack 1; pack 3 would be
    # proved by `big` of pack 2 - so it stays this time.
    first = Pair(Kind.FOLDER, _side(2, "big", 100), _side(1, "", 500), FIRST, "", first_rests_on=("",))
    second = Pair(Kind.FOLDER, _side(3, "small", 50), _side(2, "", 900), FIRST, "", first_rests_on=("big",))
    third = Pair(Kind.FOLDER, _side(4, "other", 40), _side(2, "", 900), FIRST, "", first_rests_on=("elsewhere",))

    settled = duplicate_pairs._settle([(first, FIRST, False), (second, FIRST, False), (third, FIRST, False)], _name)

    assert [s.held for s in settled] == ["", "2/ loses 2/big first", ""]
    assert [s.order for s in settled] == [0, 1, 2]


def test_a_side_two_pairs_take_goes_once():
    same = Pair(Kind.SAME, _side(1), _side(2), SECOND, "")
    inside = Pair(Kind.INSIDE, _side(2), _side(3, "copy"), FIRST, "")

    settled = duplicate_pairs._settle([(same, SECOND, False), (inside, FIRST, False)], _name)

    went, stayed = sorted(settled, key=lambda each: each.going is None)
    assert went.going is not None and went.going.pack_id == 2
    assert stayed.going is None and stayed.held.startswith("it goes already, as the copy of ")


def test_a_side_inside_one_going_goes_with_it():
    whole = Pair(Kind.SAME, _side(1, "", 10), _side(2, "", 10), SECOND, "")
    part = Pair(Kind.INSIDE, _side(5, "", 5), _side(2, "inner", 5), SECOND, "")

    settled = duplicate_pairs._settle([(whole, SECOND, False), (part, SECOND, False)], _name)

    assert settled[1].held == "it goes with 2/"


# --- the admin's choices --------------------------------------------------------------


def test_a_choice_is_kept_for_its_pair_through_a_new_look(library):
    config, conn, folder, root = library
    listing = _look(config, conn)
    plinth = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and p.first.name.startswith("Plinth"))
    keep = FIRST if plinth.going is plinth.pair.second else SECOND

    duplicate_pairs.choose(conn, STL_LIB, plinth.pair, keep, None)
    again = _look(config, conn)

    chosen = next(p for p in again.pairs if p.pair.key == plinth.pair.key)
    assert chosen.settled.chosen and chosen.settled.goes == keep
    assert chosen.pack(chosen.going).name == "Plinth"


def test_a_choice_that_is_the_proposal_keeps_no_row(library):
    config, conn, _folder, _root = library
    listing = _look(config, conn)
    pair = listing.pairs[0].pair

    duplicate_pairs.choose(conn, STL_LIB, pair, NEITHER, None)
    duplicate_pairs.choose(conn, STL_LIB, pair, pair.proposal, None)

    assert duplicate_pairs.choices(conn, STL_LIB) == {}


def test_a_choice_for_a_pair_no_longer_found_is_dropped(library):
    config, conn, _folder, root = library
    listing = _look(config, conn)
    plinth = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and p.first.name.startswith("Plinth"))
    duplicate_pairs.choose(conn, STL_LIB, plinth.pair, NEITHER, None)
    # Plinth 2 gains a model of its own: the two are no longer a pair.
    _write(root / "Fantasy/Plinth 2/extra.stl", _small(99))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)

    _look(config, conn)

    assert plinth.pair.key not in duplicate_pairs.choices(conn, STL_LIB)


def test_a_side_that_never_goes_cannot_be_chosen(library):
    config, conn, _folder, _root = library
    listing = _look(config, conn)
    flash = next(p for p in listing.pairs if p.first.name == "Flash")

    with pytest.raises(ValueError):
        duplicate_pairs.choose(conn, STL_LIB, flash.pair, SECOND, None)


# --- the removal ----------------------------------------------------------------------


def test_the_removal_takes_what_the_page_shows_going_and_nothing_else(library):
    config, conn, _folder, root = library
    listing = _look(config, conn)
    big_batch = _id(conn, root, "_UNSORTED/Big Batch")

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and not removed.kept and not removed.failed
    assert not (root / "_UNSORTED/Big Batch").exists() and library_db.get_pack(conn, big_batch) is None
    assert (root / "Star Wars/Complete Big Batch/bb1.stl").exists()
    assert not (root / "Fantasy/Plinth 2").exists() and (root / "Fantasy/Plinth/p.stl").exists()
    assert not (root / "Heroes/DC/Superhen Bust").exists() and (root / "Heroes/Superhen Bust/s1.stl").exists()
    assert (root / "Heroes/DC/Batman/b.stl").exists() and (root / "Heroes/Flash/f1.stl").exists()
    assert not (root / "Chibi/Aunt May").exists() and (root / "Chibi/3DXM Aunt May/am.stl").exists()
    assert not (root / "Vehicles/RC/Aeromodelos").exists() and (root / "Vehicles/RC/Other/o.stl").exists()
    assert (root / "Vehicles/Pack aviones/x/a1.stl").exists()
    assert not (root / "Fantasy/Code2/Jan").exists() and (root / "Fantasy/Code2 - January/Vault/v1.stl").exists()
    assert (root / "Chibi/Funko/baby grout/g1.stl").exists()
    assert removed.packs == 3 and removed.folders == 3
    dc = _id(conn, root, "Heroes/DC")
    assert not conn.execute(
        "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path LIKE 'Superhen Bust/%'", (dc,)
    ).fetchone()
    # The list after it holds what stayed, and a folder that went is not
    # in it: its pack is still in the library.
    after = duplicate_pairs.listing(conn, _folder, duplicate_pairs.load(config.config_path, _folder))
    assert after.removing == [] and "Superhen Bust" not in {p.going.folder for p in after.pairs if p.going}
    assert not any(side.folder == "Superhen Bust" for p in after.pairs for side in (p.pair.first, p.pair.second))


def test_a_pack_gives_its_tags_and_marks_before_it_goes(library):
    config, conn, _folder, root = library
    going, holder = _id(conn, root, "_UNSORTED/Big Batch"), _id(conn, root, "Star Wars/Complete Big Batch")
    admin = library_db.add_user(conn, "owner", "admin")
    tag = library_db.get_or_create_tag(conn, "clone wars", user_id=admin)
    model = conn.execute(
        "SELECT id FROM models WHERE pack_id = ? AND relative_path = 'bb2.stl'", (going,)
    ).fetchone()[0]
    with conn:
        conn.execute("INSERT INTO pack_tags (pack_id, tag_id, created_by, created_at) VALUES (?, ?, ?, 'then')",
                     (going, tag, admin))
        conn.execute("INSERT INTO user_marks (user_id, kind, model_id, created_at) VALUES (?, 'wishlist', ?, 'then')",
                     (admin, model))
    # A mark keeps its side when only one has one: the other is the copy
    # now, so the mark is moved by a choice.
    listing = _look(config, conn)
    pair = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and "Big Batch" in p.first.name)
    which = FIRST if pair.pair.first.pack_id == going else SECOND
    duplicate_pairs.choose(conn, STL_LIB, pair.pair, which, admin)
    listing = duplicate_pairs.listing(conn, library_folders.folder(conn, STL_LIB),
                                      duplicate_pairs.load(config.config_path, library_folders.folder(conn, STL_LIB)))

    duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert library_db.get_pack(conn, going) is None
    assert conn.execute("SELECT 1 FROM pack_tags WHERE pack_id = ? AND tag_id = ?", (holder, tag)).fetchone()
    marked = conn.execute(
        "SELECT m.relative_path FROM user_marks u JOIN models m ON m.id = u.model_id WHERE u.user_id = ?", (admin,)
    ).fetchall()
    assert [row[0] for row in marked] == ["bb2.stl"]
    assert conn.execute("SELECT pack_id FROM models WHERE relative_path = 'bb2.stl' AND id = ("
                        "SELECT model_id FROM user_marks WHERE user_id = ?)", (admin,)).fetchone()[0] == holder


def test_a_side_changed_since_its_index_stays(library):
    config, conn, _folder, root = library
    listing = _look(config, conn)
    (root / "_UNSORTED/Big Batch/bb1.stl").write_bytes(_small(10) + b"more")

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert ("Big Batch", "a file in it changed since it was indexed") in removed.kept
    assert (root / "_UNSORTED/Big Batch/bb1.stl").exists()



def test_a_folder_side_whose_one_file_cannot_go_is_half_deleted_and_named(library, monkeypatch):
    """copies.remove_folder's failed branch through this page: the folder
    named with the share's reason, its pack read again so its rows say
    what is left, the pack holding its files untouched, and the other
    sides still removed."""
    config, conn, _folder, root = library
    listing = _look(config, conn)
    dc = _id(conn, root, "Heroes/DC")
    refuse_unlink_of(monkeypatch, "s2.stl")

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and not removed.kept
    ((where, why),) = removed.failed
    assert where == "DC/Superhen Bust" and why.startswith("could not be deleted: s2.stl: permission denied")
    assert sorted(path.name for path in (root / "Heroes/DC/Superhen Bust").iterdir()) == ["s2.stl"]
    for table in ("models", "pack_files"):
        rows = conn.execute(
            f"SELECT relative_path FROM {table} WHERE pack_id = ? AND relative_path LIKE 'Superhen Bust/%'", (dc,)
        ).fetchall()
        assert [row[0] for row in rows] == ["Superhen Bust/s2.stl"], table
    assert (root / "Heroes/Superhen Bust/s1.stl").exists() and (root / "Heroes/Superhen Bust/s2.stl").exists()
    assert removed.packs == 3 and removed.folders == 2
    assert not (root / "Vehicles/RC/Aeromodelos").exists()

def _given(conn, pack_id, tag) -> tuple[bool, bool]:
    """Whether `pack_id` holds the tag and a pack favourite."""
    return (
        conn.execute("SELECT 1 FROM pack_tags WHERE pack_id = ? AND tag_id = ?", (pack_id, tag)).fetchone()
        is not None,
        conn.execute("SELECT 1 FROM user_marks WHERE pack_id = ? AND kind = 'favorite'", (pack_id,)).fetchone()
        is not None,
    )


def _favourite(conn, pack_id) -> None:
    admin = conn.execute("SELECT id FROM users WHERE display_name = 'owner'").fetchone()[0]
    with conn:
        conn.execute(
            "INSERT INTO user_marks (user_id, kind, pack_id, created_at) VALUES (?, 'favorite', ?, 'then')",
            (admin, pack_id),
        )


def test_a_pack_whose_delete_stops_keeps_its_tags_and_marks_and_gives_none(library, monkeypatch, caplog):
    """The tags and marks were given before the delete, so one the share
    stopped part-way left them on both packs - a gift for a removal that
    had not happened. They pass once the folder is gone; stopped, the
    pack keeps them alone, and the page says why it is still there."""
    config, conn, _folder, root = library
    going, holder = _id(conn, root, "_UNSORTED/Big Batch"), _id(conn, root, "Star Wars/Complete Big Batch")
    tag = _tag(conn, going)
    _favourite(conn, going)
    # Its tag and mark would keep it: the admin picks it to go.
    listing = _look(config, conn)
    pair = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and "Big Batch" in p.first.name)
    admin = conn.execute("SELECT id FROM users WHERE display_name = 'owner'").fetchone()[0]
    duplicate_pairs.choose(conn, STL_LIB, pair.pair, FIRST if pair.pair.first.pack_id == going else SECOND, admin)
    folder = library_folders.folder(conn, STL_LIB)
    listing = duplicate_pairs.listing(conn, folder, duplicate_pairs.load(config.config_path, folder))
    assert any(p.going.pack_id == going and not p.going.folder for p in listing.removing)
    refuse_unlink_of(monkeypatch, "bb2.stl")

    with caplog.at_level("INFO", logger="omnichest3d.deletions"):
        removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    ((where, why),) = removed.failed
    assert where == "Big Batch" and "permission denied" in why
    assert sorted(path.name for path in (root / "_UNSORTED/Big Batch").iterdir()) == ["bb2.stl"]
    assert library_db.get_pack(conn, going) is not None
    assert _given(conn, going, tag) == (True, True)
    assert _given(conn, holder, tag) == (False, False)
    assert not any(" gave " in r.getMessage() for r in caplog.records)
    # The other sides still go.
    assert not (root / "Fantasy/Plinth 2").exists() and removed.packs == 2


def test_a_pack_whose_last_folder_stops_its_delete_gives_its_tags_and_marks_to_none(tmp_path, monkeypatch):
    """The same for a pack going whole with its last folder: the packs
    holding its folders get nothing while it is still there."""
    config, conn, root = _library_of(tmp_path, {
        "D/Diorama/a/a1.stl": _stl(20), "D/Diorama/a/a2.stl": _stl(21),
        "D/Diorama/b/b1.stl": _stl(22), "D/Diorama/b/b2.stl": _stl(23),
        "D/Heroes/x/a1.stl": _stl(20), "D/Heroes/y/a2.stl": _stl(21), "D/Heroes/h.stl": _small(24),
        "D/Villains/x/b1.stl": _stl(22), "D/Villains/y/b2.stl": _stl(23), "D/Villains/v.stl": _small(25),
    })
    diorama, heroes, villains = (_id(conn, root, f"D/{n}") for n in ("Diorama", "Heroes", "Villains"))
    tag = _tag(conn, diorama)
    _favourite(conn, diorama)
    listing = _pick_every_folder(config, conn, diorama)
    (last,) = [p for p in listing.removing if p.settled.whole_after]
    refuse_unlink_of(monkeypatch, f"{last.going.folder}2.stl")

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    ((where, why),) = removed.failed
    assert where == f"Diorama/{last.going.folder}" and "permission denied" in why
    assert library_db.get_pack(conn, diorama) is not None
    assert _given(conn, diorama, tag) == (True, True)
    assert _given(conn, heroes, tag) == _given(conn, villains, tag) == (False, False)
    conn.close()


def test_a_side_given_another_value_than_its_twin_since_the_look_stays(library):
    config, conn, _folder, root = library
    listing = _look(config, conn)
    copy, plinth = _id(conn, root, "Fantasy/Plinth 2"), _id(conn, root, "Fantasy/Plinth")
    library_db.set_model_printed_status(conn, _model(conn, copy, "p.stl"), "successful")
    library_db.set_model_printed_status(conn, _model(conn, plinth, "p.stl"), "failed")

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert ("Plinth 2", "the same model holds a different printed status on each side") in removed.kept
    assert (root / "Fantasy/Plinth 2/p.stl").exists()


def _gcode_in_both(config, conn, root) -> None:
    for pack in ("_UNSORTED/Big Batch", "Star Wars/Complete Big Batch"):
        _write(root / pack / "bb.gcode", b"; generated by PrusaSlicer\nG1 X1\n")
    reconcile_library(config, folder_id=None)
    # Each test records the prints it needs. A reading reads a library's print
    # files only while it is part of the print archive: here it is not.
    _import(dataclasses.replace(config, print_archive_paths=(root.parent / "prints",)), STL_LIB)


def _recorded(conn, path) -> int:
    job = conn.execute(
        "INSERT INTO print_jobs (path, size_bytes, modified_at, read_at) VALUES (?, 1, 'x', 'x')", (str(path),)
    ).lastrowid
    conn.commit()
    return job


def test_a_print_recorded_in_the_side_that_goes_moves_to_the_copy_of_its_file(library):
    config, conn, _folder, root = library
    _gcode_in_both(config, conn, root)
    going, staying = _big_batch(conn, root)
    job = _recorded(conn, root / "_UNSORTED/Big Batch/bb.gcode")
    _tagged(conn, staying)
    listing = _look(config, conn)

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert not removed.kept and library_db.get_pack(conn, going) is None
    path = conn.execute("SELECT path FROM print_jobs WHERE id = ?", (job,)).fetchone()[0]
    assert path == str(root / "Star Wars/Complete Big Batch/bb.gcode")


def test_a_print_recorded_on_each_side_keeps_the_side_only_for_what_a_person_linked(library):
    # The print archive reads a library's print files on its own: both
    # copies recorded say the same of the same bytes, and the one that
    # goes is left for the archive's next reading to forget.
    config, conn, _folder, root = library
    _gcode_in_both(config, conn, root)
    going, staying = _big_batch(conn, root)
    job = _recorded(conn, root / "_UNSORTED/Big Batch/bb.gcode")
    _recorded(conn, root / "Star Wars/Complete Big Batch/bb.gcode")
    pair = _pair_of(config, conn, {going, staying})
    assert pair.side(FIRST).removable and pair.side(SECOND).removable
    # A person confirmed which model the one that goes printed.
    conn.execute(
        "INSERT INTO print_job_objects (print_job_id, name, model_id, pack_id, link_state, confirmed_at) "
        "VALUES (?, 'bb1', ?, ?, 'confirmed', 'then')",
        (job, _model(conn, going, "bb1.stl"), going),
    )
    conn.commit()

    pair = _pair_of(config, conn, {going, staying})

    going_side = pair.first if pair.first.pack_id == going else pair.second
    assert going_side.stays == "a print of the same file is recorded on each side"


def test_an_old_page_and_no_look_are_refused(library):
    config, conn, _folder, _root = library
    with pytest.raises(PairsRefused, match="press Check first"):
        duplicate_pairs.remove_pairs(config, STL_LIB, "", who="owner")
    _look(config, conn)
    with pytest.raises(PairsRefused, match="look at the list again"):
        duplicate_pairs.remove_pairs(config, STL_LIB, "an old page", who="owner")


def test_a_pack_removed_takes_its_choices_with_it(library):
    config, conn, _folder, root = library
    listing = _look(config, conn)
    plinth = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and p.first.name.startswith("Plinth"))
    duplicate_pairs.choose(conn, STL_LIB, plinth.pair, NEITHER, None)

    library_db.delete_pack(conn, _id(conn, root, "Fantasy/Plinth 2"))

    assert duplicate_pairs.choices(conn, STL_LIB) == {}


def test_forgetting_a_library_forgets_its_pairs(library):
    config, conn, folder, _root = library
    _look(config, conn)

    duplicates.forget(config.config_path, STL_LIB)

    assert duplicate_pairs.load(config.config_path, folder) is None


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


def test_every_picture_on_the_duplicates_page_carries_the_moment_it_was_drawn(client, library):
    """The admin pages' pictures were addressed bare - live, 512 of the
    Duplicates page's 1,508 - so a cover chosen again showed as it was
    for the browser's week, on the page where an admin decides which
    copy goes by its picture."""
    from tests.unit.test_webui_pack_cover import draw_every_picture, drawn_pictures

    _config_, conn, _folder, root = library
    aunt_may = _id(conn, root, "Chibi/3DXM Aunt May")
    draw_every_picture(conn, [aunt_may])
    drawn = "".join(ch for ch in library_db.get_pack_cover_generated_at(conn, aunt_may) if ch.isdigit())
    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)

    seen = {
        show: drawn_pictures(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show={show}").text)
        for show in ("copies", "same", "inside", "folders")
    }

    every = [url for urls in seen.values() for url in urls]
    assert seen["same"] and seen["inside"] and seen["folders"], seen
    assert [url for url in every if "?v=" not in url] == []
    assert f"/packs/{aunt_may}/cover?v={drawn}" in seen["same"]
    thumbnails = [url for url in every if url.startswith("/thumbnails/")]
    assert thumbnails and all(url.endswith("?v=202610251011120000") for url in thumbnails)


def test_each_pair_tabs_list_is_drawn_open_under_the_button(client, library, monkeypatch):
    """The pairs are a step of their own, each tab's list drawn open under the
    button, its page headed by its range."""
    from omnichest3d.webui.cleanup_steps import duplicates as duplicates_step

    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)

    for show in ("same", "inside", "folders"):
        page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show={show}").text.split())
        assert "<details" not in page.split("<main", 1)[1], show
        assert 'class="duplicates-tabs"' in page
        button = page.index(">Remove identical, nested and folder-based duplicates</button>")
        assert button < page.index('class="duplicates-tabs"') < page.index(f'id="duplicates-pairs-{show}"')
    # A pair tab's address from before the steps were two still opens it,
    # in Clean up this library.
    old = client.get(f"/admin/libraries/{STL_LIB}/duplicates?show=inside", follow_redirects=False)
    assert old.status_code == 303
    assert old.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=pairs&show=inside"

    monkeypatch.setattr(duplicates_step, "_PAIRS_PER_PAGE", 1)
    one = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    total = int(one.split("<h3>Pairs 1–1 of ", 1)[1].split("<", 1)[0])
    assert total > 1
    second = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same&page=2").text
    assert f"<h3>Pairs 2–2 of {total}</h3>" in second and ">Previous</a>" in second


def test_the_page_says_what_a_person_did_passes_to_the_pack_that_stays(client, library):
    _config_, conn, _folder, root = library
    going, staying = _big_batch(conn, root)
    library_db.add_tag_to_packs(conn, [going], "clone wars", user_id=None)
    _tagged(conn, staying)
    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)

    flat = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text.split())

    assert "Added by users: a tag. What users added passes to “Complete Big Batch” when this copy is deleted." in flat
    assert "What users added to the side that goes passes to the other side; a chosen cover keeps its side." in flat
    assert "Proposed because the side that goes is filed in _UNSORTED." in flat


def test_the_page_says_a_print_linked_to_the_pack_passes_to_the_pack_that_stays(client, library):
    """A print a person linked to the pack alone was let go with it, and
    the page said nothing."""
    _config_, conn, _folder, root = library
    going, staying = _big_batch(conn, root)
    job = _recorded(conn, "/prints/plate.gcode")
    conn.execute(
        "INSERT INTO print_job_objects (print_job_id, name, pack_id, link_state, confirmed_at) "
        "VALUES (?, 'whole', ?, 'unique', 'then')",
        (job, going),
    )
    conn.commit()
    _tagged(conn, staying)
    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)

    flat = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text.split())

    assert "Added by users: a print. What users added passes to “Complete Big Batch” when this copy is deleted." in flat


def test_the_page_lists_the_pairs_saves_a_pick_and_removes_what_it_shows(client, library):
    _config_, conn, _folder, root = library
    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)

    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    flat = " ".join(page.split())
    assert "Identical packs <span class=\"meta\">3 go</span>" in flat
    assert "Proposed because the side that goes is filed in _UNSORTED." in flat
    assert "Proposed because the name of the side that goes marks it as a copy of the other." in flat
    key = page.split('name="pair" value="', 1)[1].split('"', 1)[0]
    key = html.unescape(key)

    picked = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/choose",
        data={"csrf_token": _csrf(page), "pair": key, "goes": "", "show": "same", "page": "1"},
        headers={"hx-request": "true"},
    )
    assert picked.status_code == 200
    assert "Your pick." in picked.text and 'id="duplicates-pairs-summary" hx-swap-oob="true"' in picked.text
    assert 'id="duplicates-tabs" aria-label="Duplicates" hx-swap-oob="true"' in picked.text

    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    fingerprint = page.split('name="fingerprint" value="', 1)[1].split('"', 1)[0]
    client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/remove-pairs",
        data={"csrf_token": _csrf(page), "fingerprint": fingerprint},
    )
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    # The pair picked to keep both kept both - the largest, listed first;
    # the rest went.
    assert (root / "Star Wars/Complete Big Batch").exists() and (root / "_UNSORTED/Big Batch").exists()
    assert not (root / "Fantasy/Plinth 2").exists() and not (root / "Heroes/DC/Superhen Bust").exists()


def test_a_pick_saves_without_javascript_too(client, library):
    config, conn, _folder, _root = library
    _look(config, conn)
    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    key = html.unescape(page.split('name="pair" value="', 1)[1].split('"', 1)[0])

    saved = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/choose",
        data={"csrf_token": _csrf(page), "pair": key, "goes": "", "show": "same", "page": "1"},
        follow_redirects=False,
    )

    assert saved.status_code == 303 and saved.headers["location"].endswith("?step=pairs&show=same")
    assert list(duplicate_pairs.choices(conn, STL_LIB).values()) in (["neither"], [])


def test_a_viewer_cannot_reach_the_pairs(library):
    config, conn, _folder, _root = library
    viewer = library_db.add_user(conn, "viewer", "viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "viewer", "password": "testpass123", "csrf_token": _csrf(page)})
        assert c.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").status_code in (303, 403)
        chose = c.post(f"/admin/libraries/{STL_LIB}/duplicates/choose", data={"csrf_token": "x", "pair": "[]"})
        assert chose.status_code in (303, 403)


# --- a pack is never emptied folder by folder -------------------


def _library_of(tmp_path, files: dict[str, bytes]):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    for relative, data in files.items():
        _write(root / relative, data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    return config, _conn(config), root


def _tag(conn, pack_id, name="kept"):
    admin = conn.execute("SELECT id FROM users WHERE display_name = 'owner'").fetchone()
    admin = admin[0] if admin else library_db.add_user(conn, "owner", "admin")
    tag = library_db.get_or_create_tag(conn, name, user_id=admin)
    with conn:
        conn.execute(
            "INSERT INTO pack_tags (pack_id, tag_id, created_by, created_at) VALUES (?, ?, ?, 'then')",
            (pack_id, tag, admin),
        )
    return tag


def _hollow(conn) -> list[str]:
    """Packs left holding files and no model."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT display_name FROM packs p WHERE NOT EXISTS (SELECT 1 FROM models m WHERE m.pack_id = p.id) "
            "AND EXISTS (SELECT 1 FROM pack_files f WHERE f.pack_id = p.id)"
        )
    ]


def test_a_pack_that_is_one_folder_and_a_picture_is_a_pack_inside_a_bigger_one(tmp_path):
    """One library's 369: a pack whose models are all in one folder, with
    the vendor's picture at its root, was a FOLDER pair - the folder
    proposed to go, the pack left a row over its picture. It is the pack:
    its copy one folder of the bigger pack goes, and a copy spread through
    the bigger pack is no proposal at all."""
    config, conn, root = _library_of(tmp_path, {
        "Heroes/Bust/Bust/b1.stl": _stl(1),
        "Heroes/Bust/Bust/b2.stl": _stl(2),
        "Heroes/Bust/promo.jpg": b"\xff\xd8\xff\xe0 the vendor's own",
        "Heroes/Bundle/Bust/b1.stl": _stl(1),
        "Heroes/Bundle/Bust/b2.stl": _stl(2),
        "Heroes/Bundle/Other/o.stl": _small(3),
        "Cars/Car/Car/c1.stl": _stl(4),
        "Cars/Car/Car/c2.stl": _stl(5),
        "Cars/Car/promo.jpg": b"\xff\xd8\xff\xe0 another vendor",
        "Cars/Garage/x/c1.stl": _stl(4),
        "Cars/Garage/y/c2.stl": _stl(5),
        "Cars/Garage/z.stl": _small(6),
    })

    found = _proposals(config, conn)

    assert ("inside", "Bundle/Bust", "Bust", "Bundle/Bust") in found
    assert ("inside", "-", "Car", "Garage") in found
    assert not {f for f in found if f[0] == "folder"}
    listing = _look(config, conn)
    duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")
    assert (root / "Heroes/Bust/Bust/b1.stl").exists() and (root / "Heroes/Bust/promo.jpg").exists()
    assert not (root / "Heroes/Bundle/Bust").exists() and (root / "Heroes/Bundle/Other/o.stl").exists()
    assert (root / "Cars/Car/Car/c1.stl").exists() and _hollow(conn) == []
    conn.close()


def test_a_pack_that_goes_moves_its_own_pictures_to_the_one_that_stays(library):
    """Picked to go, the pack holding a picture no other pack holds goes
    whole - the other holds every model of it - and the picture moves to
    the other, into a folder named after it, its row with it."""
    config, conn, _folder, root = library
    listing = _look(config, conn)
    may = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and "Aunt May" in p.first.name)
    with_picture = next(s for s in (may.pair.first, may.pair.second) if s.alone)
    assert with_picture.alone == "1 picture"
    duplicate_pairs.choose(conn, STL_LIB, may.pair, FIRST if with_picture is may.pair.first else SECOND, None)
    listing = _look(config, conn)

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert not removed.failed and not [k for k in removed.kept if "Aunt May" in k[0]]
    assert not (root / "Chibi/3DXM Aunt May").exists() and (root / "Chibi/Aunt May/am.stl").exists()
    moved = root / "Chibi/Aunt May/3DXM Aunt May/promo.jpg"
    assert moved.read_bytes() == b"\xff\xd8\xff\xe0 aunt may"
    may = _id(conn, root, "Chibi/Aunt May")
    assert conn.execute(
        "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path = '3DXM Aunt May/promo.jpg'", (may,)
    ).fetchone()


def test_two_pairs_never_empty_a_pack_between_them(tmp_path):
    """Three packs, each two folders of another's: proposed Y/x, Z/y and
    Z/z, the removal left Z a row over an empty folder. Z goes whole with
    its last folder now, its tag given to both packs that held its
    folders, and every model is still in the library once."""
    x, y, z = (_stl(10), _stl(11)), (_stl(12), _stl(13)), (_stl(14), _stl(15))
    config, conn, root = _library_of(tmp_path, {
        "S/X/x/1.stl": x[0], "S/X/x/2.stl": x[1], "S/X/y/1.stl": y[0], "S/X/y/2.stl": y[1],
        "S/Y/x/1.stl": x[0], "S/Y/x/2.stl": x[1], "S/Y/z/1.stl": z[0], "S/Y/z/2.stl": z[1],
        "S/Z/y/1.stl": y[0], "S/Z/y/2.stl": y[1], "S/Z/z/1.stl": z[0], "S/Z/z/2.stl": z[1],
    })
    packs = {name: _id(conn, root, f"S/{name}") for name in "XYZ"}
    tags = {name: _tag(conn, pack_id, f"tag {name}") for name, pack_id in packs.items()}
    # Z is a selection made from the other two: nothing of it is proposed.
    assert packs["Z"] not in {p.going.pack_id for p in _look(config, conn).removing}
    listing = _pick_every_folder(config, conn, packs["Z"])
    (whole,) = [p for p in listing.removing if p.settled.whole_after]
    emptied = whole.going.pack_id
    holders = set(whole.settled.whole_after)
    assert emptied not in holders and len(holders) == 2
    assert whole.settled.whole.startswith(f"With it, “{whole.pack(whole.going).name}” goes whole")
    assert listing.packs == 1

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and not removed.failed and removed.packs == 1, removed.kept
    assert library_db.get_pack(conn, emptied) is None and _hollow(conn) == []
    name = next(n for n, pack_id in packs.items() if pack_id == emptied)
    assert not (root / f"S/{name}").exists()
    for holder in holders:
        assert conn.execute(
            "SELECT 1 FROM pack_tags WHERE pack_id = ? AND tag_id = ?", (holder, tags[name])
        ).fetchone()
    on_disk = {p.read_bytes() for p in (root / "S").rglob("*.stl")}
    assert on_disk == {*x, *y, *z}
    conn.close()


def test_a_pack_held_across_several_goes_whole_and_gives_to_each(tmp_path):
    """A pack whose folders are each held by a different pack - *CB
    Thanos vs Vingadores Diorama*, eleven of them - is deleted whole, its
    tags and marks copied to every pack that held one of its folders, and
    its picture goes with it."""
    config, conn, root = _library_of(tmp_path, {
        "D/Diorama/a/a1.stl": _stl(20), "D/Diorama/a/a2.stl": _stl(21),
        "D/Diorama/b/b1.stl": _stl(22), "D/Diorama/b/b2.stl": _stl(23),
        "D/Diorama/promo.jpg": b"\xff\xd8\xff\xe0 diorama",
        "D/Heroes/x/a1.stl": _stl(20), "D/Heroes/y/a2.stl": _stl(21), "D/Heroes/h.stl": _small(24),
        "D/Villains/x/b1.stl": _stl(22), "D/Villains/y/b2.stl": _stl(23), "D/Villains/v.stl": _small(25),
    })
    diorama, heroes, villains = (_id(conn, root, f"D/{n}") for n in ("Diorama", "Heroes", "Villains"))
    tag = _tag(conn, diorama)
    admin = conn.execute("SELECT id FROM users WHERE display_name = 'owner'").fetchone()[0]
    with conn:
        conn.execute(
            "INSERT INTO user_marks (user_id, kind, pack_id, created_at) VALUES (?, 'favorite', ?, 'then')",
            (admin, diorama),
        )
    listing = _pick_every_folder(config, conn, diorama)
    (last,) = [p for p in listing.removing if p.settled.whole_after]
    assert set(last.settled.whole_after) == {heroes, villains}
    assert last.settled.whole == (
        "With it, “Diorama” goes whole: no model of it is left. Its tags and marks are given to “Heroes” and "
        "“Villains”, and its 1 picture moves to “Heroes”, in a folder “Diorama”"
    )

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.packs == 1 and removed.folders == 2 and not removed.kept and not removed.failed
    assert not (root / "D/Diorama").exists() and library_db.get_pack(conn, diorama) is None
    for holder in (heroes, villains):
        assert conn.execute("SELECT 1 FROM pack_tags WHERE pack_id = ? AND tag_id = ?", (holder, tag)).fetchone()
        assert conn.execute("SELECT 1 FROM user_marks WHERE pack_id = ? AND kind = 'favorite'", (holder,)).fetchone()
    assert (root / "D/Heroes/x/a1.stl").exists() and (root / "D/Villains/y/b2.stl").exists()
    assert (root / "D/Heroes/Diorama/promo.jpg").read_bytes() == b"\xff\xd8\xff\xe0 diorama"
    conn.close()


def test_a_pack_whose_copies_would_leave_more_than_pictures_keeps_its_last_folder(tmp_path):
    """What is left of a pack whose folders go must be only pictures and
    documents, as for a pack holding no model: an archive no other pack
    holds keeps the pack's last folder, and the page says why."""
    config, conn, root = _library_of(tmp_path, {
        "D/Diorama/a/a1.stl": _stl(20), "D/Diorama/a/a2.stl": _stl(21),
        "D/Diorama/b/b1.stl": _stl(22), "D/Diorama/b/b2.stl": _stl(23),
        "D/Diorama/sources.zip": b"PK\x03\x04 an archive only this pack has",
        "D/Heroes/x/a1.stl": _stl(20), "D/Heroes/y/a2.stl": _stl(21), "D/Heroes/h.stl": _small(24),
        "D/Villains/x/b1.stl": _stl(22), "D/Villains/y/b2.stl": _stl(23), "D/Villains/v.stl": _small(25),
    })
    listing = _pick_every_folder(config, conn, _id(conn, root, "D/Diorama"))
    held = [p for p in listing.pairs if p.settled.held.startswith("it would leave “Diorama” with no model")]
    assert len(held) == 1 and not [p for p in listing.pairs if p.settled.whole_after]
    assert held[0].settled.held.endswith("what is left of it is not only pictures and documents: 1 other file: .zip")

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.folders == 1 and not removed.packs
    assert (root / "D/Diorama/sources.zip").exists() and _hollow(conn) == []
    conn.close()


def test_the_copies_of_its_folders_in_packs_of_their_own_empty_no_bundle(tmp_path):
    """A pack inside a bigger one stays and its copy there goes: two such
    packs used to empty the bundle between them. The bundle goes whole
    with its last copy, its tags given to both."""
    config, conn, root = _library_of(tmp_path, {
        "H/Batman/b1.stl": _stl(30), "H/Batman/b2.stl": _stl(31),
        "H/Robin/r1.stl": _stl(32), "H/Robin/r2.stl": _stl(33),
        "H/Duo/Batman/b1.stl": _stl(30), "H/Duo/Batman/b2.stl": _stl(31),
        "H/Duo/Robin/r1.stl": _stl(32), "H/Duo/Robin/r2.stl": _stl(33),
        "H/Duo/cover.png": b"\x89PNG duo",
    })
    duo = _id(conn, root, "H/Duo")
    tag = _tag(conn, duo)
    listing = _pick_every_folder(config, conn, duo)

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.packs == 1 and library_db.get_pack(conn, duo) is None and not (root / "H/Duo").exists()
    for name in ("Batman", "Robin"):
        holder = _id(conn, root, f"H/{name}")
        assert conn.execute("SELECT 1 FROM pack_tags WHERE pack_id = ? AND tag_id = ?", (holder, tag)).fetchone()
    assert (root / "H/Batman/b1.stl").exists() and (root / "H/Robin/r2.stl").exists() and _hollow(conn) == []
    conn.close()


def test_a_look_made_before_the_pairs_were_found_over_models_is_looked_for_again(library):
    """A record of an old version proposed emptying packs folder by
    folder: it is read as no look, and the page asks for another."""
    import json

    config, conn, folder, _root = library
    _look(config, conn)
    path = config.config_path / "duplicates" / f"{STL_LIB}-pairs.json"
    doc = json.loads(path.read_text())
    del doc["version"]
    path.write_text(json.dumps(doc))

    assert duplicate_pairs.load(config.config_path, folder) is None


def test_the_page_says_what_goes_with_a_pack(client, library):
    """Show before delete: the picture only one pack holds, and a pack
    that goes whole with the last of its folders, are on the page."""
    config, conn, _folder, root = library
    _look(config, conn)

    same = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text.split())
    assert "Only this pack holds its 1 picture." in same
    may = next(p for p in _look(config, conn).pairs if p.pair.kind is Kind.SAME and "Aunt May" in p.first.name)
    duplicate_pairs.choose(conn, STL_LIB, may.pair, FIRST if may.pair.first.alone else SECOND, None)
    same = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text.split())
    assert ("Only this pack holds its 1 picture: it moves to “Aunt May”, in a folder “3DXM Aunt May”, "
            "when this pack goes.") in same

    for name, data in {"a/a1.stl": _stl(40), "a/a2.stl": _stl(41), "b/b1.stl": _stl(42), "b/b2.stl": _stl(43),
                       "promo.jpg": b"\xff\xd8\xff\xe0 diorama"}.items():
        _write(root / "D/Diorama" / name, data)
    for holder, (one, two) in {"Heroes": (40, 41), "Villains": (42, 43)}.items():
        _write(root / f"D/{holder}/x/{one}.stl", _stl(one))
        _write(root / f"D/{holder}/y/{two}.stl", _stl(two))
        _write(root / f"D/{holder}/own.stl", _small(one + 100))
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _look(config, conn)
    page = f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=folders"
    shown = " ".join(client.get(page).text.split())
    assert "Nothing proposed: the pack is a selection made from several packs" in shown
    _pick_every_folder(config, conn, _id(conn, root, "D/Diorama"))

    folders = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=folders").text.split())
    assert ("With it, “Diorama” goes whole: no model of it is left. Its tags and marks are given to “Heroes” "
            "and “Villains”, and its 1 picture moves to “Heroes”, in a folder “Diorama”.") in folders


def _aunt_may_goes(config, conn):
    """3DXM Aunt May picked to go: the one holding the picture."""
    may = next(p for p in _look(config, conn).pairs if p.pair.kind is Kind.SAME and "Aunt May" in p.first.name)
    duplicate_pairs.choose(conn, STL_LIB, may.pair, FIRST if may.first.name == "3DXM Aunt May" else SECOND, None)
    return _look(config, conn)


def test_a_picture_moved_over_takes_a_free_name_beside_one_already_there(library):
    config, conn, _folder, root = library
    _write(root / "Chibi/Aunt May/3DXM Aunt May/promo.jpg", b"\xff\xd8\xff\xe0 the other's own")
    reconcile_library(config, folder_id=None)
    listing = _aunt_may_goes(config, conn)

    duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    folder = root / "Chibi/Aunt May/3DXM Aunt May"
    assert (folder / "promo.jpg").read_bytes() == b"\xff\xd8\xff\xe0 the other's own"
    assert (folder / "promo 2.jpg").read_bytes() == b"\xff\xd8\xff\xe0 aunt may"


def test_a_move_over_that_fails_puts_back_what_moved_and_keeps_the_pack(library, monkeypatch):
    config, conn, _folder, root = library
    _write(root / "Chibi/3DXM Aunt May/renders/back/back.png", b"\x89PNG the back")
    reconcile_library(config, folder_id=None)
    listing = _aunt_may_goes(config, conn)
    from omnichest3d.execution import library_moves

    real, calls = library_moves.move, []

    def second_fails(source, target, config_path):
        calls.append(source)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", second_fails)
    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    (kept,) = [why for where, why in removed.kept if "Aunt May" in where]
    assert kept.startswith("its pictures and documents could not be moved to “Aunt May”")
    assert (root / "Chibi/3DXM Aunt May/promo.jpg").exists()
    assert (root / "Chibi/3DXM Aunt May/renders/back/back.png").exists()
    assert not (root / "Chibi/Aunt May/3DXM Aunt May").exists()
    assert library_db.get_pack(conn, _id(conn, root, "Chibi/3DXM Aunt May")) is not None


# --- nothing is picked while Remove them runs -------------------


def test_a_pick_is_refused_while_the_removal_runs(client, library):
    """With Remove them running, the page must not offer the radios and
    save *Both stay* while the removal deletes the side anyway. The
    choices are drawn disabled, and one posted anyway is not saved: the
    pair comes back as it was, saying why."""
    from omnichest3d.webui import library_lock

    config, conn, _folder, _root = library
    _look(config, conn)
    lock = client.app.state.library_lock
    assert lock.take(library_lock.DUPLICATES, STL_LIB) is None
    try:
        page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
        radios = page.count('type="radio" name="goes"')
        assert radios and page.count(" disabled>") >= radios
        key = html.unescape(page.split('name="pair" value="', 1)[1].split('"', 1)[0])

        refused = client.post(
            f"/admin/libraries/{STL_LIB}/duplicates/choose",
            data={"csrf_token": _csrf(page), "pair": key, "goes": "", "show": "same", "page": "1"},
            headers={"hx-request": "true"},
        )
    finally:
        lock.release(library_lock.DUPLICATES, STL_LIB)

    assert refused.status_code == 200
    from omnichest3d.webui.cleanup_steps.duplicates import DUPLICATES_REMOVING

    assert DUPLICATES_REMOVING == "Duplicates are being removed: nothing can be picked until the removal has finished."
    assert f"Not saved. {DUPLICATES_REMOVING}" in refused.text
    assert duplicate_pairs.choices(conn, STL_LIB) == {}
    again = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    assert " disabled>" not in again


def test_a_pick_made_before_the_removal_is_what_it_removes(client, library):
    """The other half of the rule: the removal reads the picks saved before
    it was pressed, as the page showed them."""
    config, conn, _folder, root = library
    listing = _look(config, conn)
    plinth = next(p for p in listing.pairs if p.pair.kind is Kind.SAME and p.first.name.startswith("Plinth"))
    duplicate_pairs.choose(conn, STL_LIB, plinth.pair, NEITHER, None)
    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    fingerprint = page.split('name="fingerprint" value="', 1)[1].split('"', 1)[0]

    client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/remove-pairs",
        data={"csrf_token": _csrf(page), "fingerprint": fingerprint},
    )
    assert _wait(client.app.state.import_jobs).status == "succeeded"

    assert (root / "Fantasy/Plinth 2/p.stl").exists() and not (root / "_UNSORTED/Big Batch").exists()


# --- internal duplicates --------------------------------------


def _coven(config, root) -> None:
    """Models' Grainharvest Coven in small: the pack on its own holds the
    second base once, its copy inside the bundle holds it twice - as the
    second and as the third - and so counts one model more. Beside them a
    pack filed twice, the copy in _UNSORTED holding its one model twice."""
    for relative, data in {
        "Fantasy/Coven/Hag/01_base.stl": _small(50),
        "Fantasy/Coven/Hag/02_base.stl": _small(51),
        "Games/AVG/Coven/Hag/01_base.stl": _small(50),
        "Games/AVG/Coven/Hag/02_base.stl": _small(51),
        "Games/AVG/Coven/Hag/03_base.stl": _small(51),
        "Games/AVG/Mandragora/m.stl": _small(52),
        "Fantasy/Wasp/w.stl": _small(53),
        "_UNSORTED/Wasp/w.stl": _small(53),
        "_UNSORTED/Wasp/w copy.stl": _small(53),
        "_UNSORTED/Wasp/empty.txt": b"",
        "_UNSORTED/Wasp/empty too.txt": b"",
    }.items():
        _write(root / relative, data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)


def test_each_side_counts_the_files_it_holds_twice(library):
    """Pack 3498, 65 models, stayed while its copy in pack 5627, 66
    models, went - the copy holds one base twice. Each side counts its
    files holding another's bytes, empty files aside, for a whole pack
    and for a folder of one."""
    config, conn, _folder, root = library
    _coven(config, root)
    said = _named(conn)

    pairs = {(said(p.first), said(p.second)): p for p in _find(config, conn)}

    coven = pairs[("Coven", "AVG/Coven")]
    assert coven.kind is Kind.INSIDE and coven.proposal == SECOND
    assert (coven.first.models, coven.second.models) == (2, 3)
    assert (coven.first.repeats, coven.second.repeats) == (0, 1) and coven.has_repeats
    wasp = next(p for key, p in pairs.items() if set(key) == {"Wasp"})
    going = wasp.side(wasp.proposal)
    assert wasp.kind is Kind.SAME and going.files == 4 and going.repeats == 1
    assert wasp.other(wasp.proposal).repeats == 0
    superhen = pairs[("Superhen Bust", "DC/Superhen Bust")]
    assert (superhen.first.repeats, superhen.second.repeats) == (0, 0) and not superhen.has_repeats


def test_the_page_counts_internal_duplicates_under_both_sides_when_either_holds_any(client, library):
    config, conn, _folder, root = library
    _coven(config, root)
    _look(config, conn)

    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=inside").text
    rows = [" ".join(html.unescape(row).split()) for row in page.split('<section class="duplicates-pair-row"')[1:]]

    coven = next(row for row in rows if ">AVG</a>" in row and "<code>Coven</code>" in row)
    # The pack on its own first, holding the base once; its copy after.
    assert coven.count("Internal duplicates:") == 2
    assert coven.index("Internal duplicates: 0") < coven.index("Internal duplicates: 1")
    superhen = next(row for row in rows if "<code>Superhen Bust</code>" in row)
    assert "Internal duplicates" not in superhen
    assert "Refresh to see internal duplicates." not in page


def test_a_look_made_before_sides_counted_their_repeats_keeps_its_picks_and_asks_for_another(client, library):
    """A record of an old version has no count: it still loads, a pick
    made on it kept, and the page asks for a new look rather than say a
    side holds nothing twice."""
    import json

    config, conn, folder, root = library
    _coven(config, root)
    listing = _look(config, conn)
    coven = next(p for p in listing.pairs if p.pair.kind is Kind.INSIDE and p.first.name == "Coven")
    duplicate_pairs.choose(conn, STL_LIB, coven.pair, NEITHER, None)
    path = config.config_path / "duplicates" / f"{STL_LIB}-pairs.json"
    doc = json.loads(path.read_text())
    for pair in doc["pairs"]:
        del pair[1][-1], pair[2][-1]
    path.write_text(json.dumps(doc))

    record = duplicate_pairs.load(config.config_path, folder)
    assert record is not None and {side.repeats for p in record.pairs for side in (p.first, p.second)} == {None}
    again = duplicate_pairs.listing(conn, folder, record)
    kept = next(p for p in again.pairs if p.pair.key == coven.pair.key)
    assert kept.settled.chosen and kept.going is None
    inside = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=inside").text.split())
    assert "Refresh to see internal duplicates." in inside and "Internal duplicates:" not in inside
    copies = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates").text.split())
    assert "Refresh to see internal duplicates." not in copies


# --- a side another pair removes is drawn going ----------------


def _armies(config, root) -> None:
    """Models' Armies of the Swamp in small: Tobler holds the pack as its
    folder `Armies`, which goes, proved by the pack; each folder of the
    pack is paired with its copy inside that folder, the bigger pack's
    copy proposed to go - and taken by the removal of `Armies`."""
    for relative, data in {
        "Fantasy/Armies/Shabtis/s1.stl": _stl(60),
        "Fantasy/Armies/Shabtis/s2.stl": _stl(61),
        "Fantasy/Armies/Colossus/c1.stl": _stl(62),
        "Fantasy/Armies/Colossus/c2.stl": _stl(63),
        "Fantasy/Armies/Own/o.stl": _small(64),
        "Fantasy/Tobler/Armies/Shabtis/s1.stl": _stl(60),
        "Fantasy/Tobler/Armies/Shabtis/s2.stl": _stl(61),
        "Fantasy/Tobler/Armies/Colossus/c1.stl": _stl(62),
        "Fantasy/Tobler/Armies/Colossus/c2.stl": _stl(63),
        "Fantasy/Tobler/Other/x.stl": _small(65),
        "Fantasy/Tobler/More/y.stl": _small(66),
    }.items():
        _write(root / relative, data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)


def _figures(page: str, pair: Pair) -> tuple[list[str], str]:
    """A pair's two sides as the page draws them, and the line under them."""
    from omnichest3d.webui.cleanup_steps.duplicates import pair_dom_id

    row = page.split(f'id="{pair_dom_id(pair)}"', 1)[1].split("</section>", 1)[0]
    row = " ".join(html.unescape(row).split())
    return row.split("<figure ")[1:], row.split('class="duplicates-pair-why"', 1)[1]


def test_a_side_another_pairs_removal_takes_is_drawn_going_on_its_own_pair_too(client, library):
    """Pack 3562 and pack 5061 - none of the two surrounded by a red
    square, while the copy goes with the folder holding it, and the page
    said It stays this time: it goes with."""
    config, conn, _folder, root = library
    _armies(config, root)
    listing = _look(config, conn)
    shabtis = next(p for p in listing.pairs if p.pair.first.folder == "Shabtis")
    assert shabtis.going is None and shabtis.settled.held == "it goes with “Armies” of “Tobler”"
    said = "It goes with “Armies” of “Tobler”, which another pair removes."

    def drawn() -> tuple[list[str], str]:
        return _figures(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=folders").text, shabtis.pair)

    (pack, copy), why = drawn()
    assert pack.startswith('class="is-staying"') and copy.startswith('class="is-going"') and said in copy
    assert "stays this time" not in why

    # Picked the other way, the pack's folder stays - named, since the red
    # side is the other one - and the copy goes all the same.
    duplicate_pairs.choose(conn, STL_LIB, shabtis.pair, FIRST, None)
    (pack, copy), why = drawn()
    assert pack.startswith('class="is-staying"') and copy.startswith('class="is-going"') and said in copy
    assert "“Shabtis” of “Armies” stays this time: “Armies” of “Tobler” goes first." in why

    duplicate_pairs.choose(conn, STL_LIB, shabtis.pair, NEITHER, None)
    (pack, copy), why = drawn()
    assert pack.startswith('class="is-staying"') and copy.startswith('class="is-going"') and said in copy
    assert "stays this time" not in why


def test_keeping_the_folder_that_holds_a_copy_redraws_the_copy_s_own_pair(client, library):
    """The copy's pair keeps both: only what takes its copy changes when
    the folder holding it is kept, and the pick redraws it all the same."""
    config, conn, _folder, root = library
    _armies(config, root)
    listing = _look(config, conn)
    holding = next(p for p in listing.pairs if p.pair.first.folder == "Armies")
    shabtis = next(p for p in listing.pairs if p.pair.first.folder == "Shabtis")
    duplicate_pairs.choose(conn, STL_LIB, shabtis.pair, NEITHER, None)
    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=folders").text
    assert _figures(page, shabtis.pair)[0][1].startswith('class="is-going"')

    picked = client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/choose",
        data={"csrf_token": _csrf(page), "pair": holding.pair.key, "goes": "", "show": "folders", "page": "1"},
        headers={"hx-request": "true"},
    ).text

    from omnichest3d.webui.cleanup_steps.duplicates import pair_dom_id

    assert f'id="{pair_dom_id(shabtis.pair)}" hx-swap-oob="true"' in picked
    (pack, copy), why = _figures(picked, shabtis.pair)
    # Nothing takes the copy now: both stay, as its pair was picked.
    assert pack.startswith('class="is-staying"') and copy.startswith('class="is-staying"')
    assert "another pair removes" not in copy and "Your pick." in why


def test_what_takes_a_side_another_pair_removes_is_said():
    names = {1: "One", 2: "Two", 3: "Three", 5: "Five", 7: "Seven", 8: "Eight", 9: "Nine"}
    name = duplicate_pairs.side_name(names)
    whole = Pair(Kind.SAME, _side(1, "", 10), _side(2, "", 10), SECOND, "")
    part = Pair(Kind.INSIDE, _side(5, "", 5), _side(2, "inner", 5), SECOND, "")
    twice = Pair(Kind.INSIDE, _side(2, "", 9), _side(3, "copy", 9), FIRST, "")
    last = Pair(Kind.FOLDER, _side(7, "last", 8), _side(8, "", 50), FIRST, "")
    pack = Pair(Kind.SAME, _side(7, "", 8), _side(9, "", 8), NEITHER, "")
    beside = Pair(Kind.FOLDER, _side(7, "pictures", 1), _side(9, "", 8), NEITHER, "")
    pairs = [whole, part, twice, last, pack, beside]
    settled = duplicate_pairs._settle(
        [(pair, pair.proposal, False) for pair in pairs], name, {7: duplicate_pairs.PackLeft(models=1)}
    )
    named = {i: duplicate_pairs.PackNamed(i, n, "", f"/x/{n}") for i, n in names.items()}
    listed = [duplicate_pairs.PairListed(s, named[s.pair.first.pack_id], named[s.pair.second.pack_id]) for s in settled]

    along = {each.pair.key: (each.first_along, each.second_along) for each in duplicate_pairs._along(listed, name)}

    taken = "another pair removes “last” of “Seven”, the last of its models"
    assert [along[pair.key] for pair in pairs] == [
        ("", ""),
        ("", "It goes with “Two”, which another pair removes"),
        ("Another pair removes it, as the copy of “One”", ""),
        ("", ""),
        (f"It goes whole when {taken}", ""),
        (f"It goes with “Seven”, which goes whole when {taken}", ""),
    ]


def test_the_pairs_remove_them_names_the_three_tabs_it_takes_from(client, library):
    """The page has four tabs, and the pairs' Remove them said it
    removes what the three tabs show going. The first tab has its own."""
    config, conn, _folder, root = library
    for relative, data in {"Twice/one/t1.stl": _stl(70), "Twice/one/t2.stl": _stl(71),
                           "Twice/two/t1.stl": _stl(70), "Twice/two/t2.stl": _stl(71)}.items():
        _write(root / "Fantasy" / relative, data)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _look(config, conn)
    names = "Identical packs, Packs inside a bigger one and Folders another pack holds"

    for show in ("same", "inside", "folders"):
        page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show={show}").text.split())
        assert f"to remove under {names}:" in page
        assert f'title="Removes every pack and folder that {names} show going, and nothing else,' in page
        assert "three tabs" not in page
    copies = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    assert 'title="Removes the folders marked “goes” below, and nothing else,' in copies


# --- each button by its name ------------------------------------


def test_each_removal_names_its_own_button_to_finish_it():
    """A stopped removal names the button that finishes it."""
    from omnichest3d.execution.duplicates import Removed as CopiesRemoved

    assert CopiesRemoved(total=5, visited=2).summary().endswith("Press Remove duplicate copies again to finish.")
    assert duplicate_pairs.Removed(total=5, visited=2).summary().endswith(
        "Press Remove identical, nested and folder-based duplicates again to finish."
    )


def test_the_pairs_removal_running_shows_in_its_own_row_and_its_task_opens_its_step(client, library, monkeypatch):
    """The button a stopped removal's rest is removed by has one name
    everywhere: the pairs' row says it is working, the copies' row does
    not, and the progress control's task opens the pairs' step, where that
    button is."""
    import threading

    from omnichest3d.webui.cleanup_steps import duplicates as duplicates_step

    config, conn, _folder, _root = library
    _look(config, conn)
    started, release = threading.Event(), threading.Event()

    def held(*_args, **_kwargs):
        started.set()
        release.wait(10)
        return duplicate_pairs.Removed(finished=True)

    monkeypatch.setattr(duplicates_step.pairs_mod, "remove_pairs", held)
    page = client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text
    fingerprint = page.split('name="fingerprint" value="', 1)[1].split('"', 1)[0]
    client.post(
        f"/admin/libraries/{STL_LIB}/duplicates/remove-pairs",
        data={"csrf_token": _csrf(page), "fingerprint": fingerprint},
    )
    try:
        assert started.wait(10)
        status = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
        panel = client.get("/activity/panel").text
    finally:
        release.set()
    _wait(client.app.state.import_jobs)

    def row(title):
        return status.split(f">{title}</th>", 1)[1].split("</tr>", 1)[0]

    assert "Working…" in row("Packs another pack holds") and "Working…" not in row("Copies inside a pack")
    assert f'href="/admin/libraries/{STL_LIB}/cleanup?step=pairs"' in panel


# --- round after round ----------------------------------------
#
# One press takes what a look after it would find. Without that, on one
# library's index a press took 2,557 sides, and the look after it found
# 211 more, then 27, 4 and 2.


def _rounds(tmp_path):
    """`P` inside the bigger `Q`, and its folder `T` spread through `R`:
    while `Q` holds `P` whole, `P`'s folders are set against no pack, so
    `T` is found only once `Q`'s copy of `P` has gone - the 50 of Models'
    211 that were folders of a pack held whole."""
    return _library_of(tmp_path, {
        "S/P/T/t1.stl": _stl(1), "S/P/T/t2.stl": _stl(2), "S/P/U/u1.stl": _stl(3), "S/P/U/u2.stl": _stl(4),
        "S/Q/Pcopy/T/t1.stl": _stl(1), "S/Q/Pcopy/T/t2.stl": _stl(2),
        "S/Q/Pcopy/U/u1.stl": _stl(3), "S/Q/Pcopy/U/u2.stl": _stl(4),
        "S/Q/other/o.stl": _small(5),
        "S/R/t1.stl": _stl(1), "S/R/t2.stl": _stl(2), "S/R/r/r.stl": _small(6),
    })


def _going(listing) -> list[tuple[int, str, str]]:
    return [(p.pair.round, p.pair.kind.value, p.name(p.going)) for p in listing.removing]


def test_a_pair_found_only_once_another_has_gone_is_listed_after_it(tmp_path):
    config, conn, root = _rounds(tmp_path)

    looked = duplicates.look_for_duplicates(config, STL_LIB)
    listing = _look(config, conn)

    assert _going(listing) == [(1, "inside", "“Pcopy” of “Q”"), (2, "folder", "“T” of “P”")]
    assert looked.later == 1 and "1 of them is a pair only once others are deleted." in looked.summary()
    record = duplicate_pairs.load(config.config_path, library_folders.folder(conn, STL_LIB))
    assert record.in_rounds and len(record.basis) == 1
    conn.close()


def test_one_press_removes_every_round_and_a_look_after_it_finds_none(tmp_path):
    config, conn, root = _rounds(tmp_path)
    listing = _look(config, conn)

    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    assert removed.finished and removed.folders == 2 and not removed.kept and not removed.failed
    assert not (root / "S/Q/Pcopy").exists() and not (root / "S/P/T").exists()
    assert (root / "S/P/U/u1.stl").exists() and (root / "S/R/t1.stl").exists() and (root / "S/Q/other/o.stl").exists()
    assert _look(config, conn).removing == []
    conn.close()


def test_a_pick_that_changes_an_earlier_round_leaves_the_later_waiting(tmp_path):
    config, conn, root = _rounds(tmp_path)
    listing = _look(config, conn)
    inside = next(p for p in listing.pairs if p.pair.kind is Kind.INSIDE)
    folder = library_folders.folder(conn, STL_LIB)

    duplicate_pairs.choose(conn, STL_LIB, inside.pair, NEITHER, None)
    listing = duplicate_pairs.listing(conn, folder, duplicate_pairs.load(config.config_path, folder))

    (later,) = [p for p in listing.pairs if p.later]
    assert later.waits and later.going is None and listing.removing == []
    assert later.settled.held == duplicate_pairs.WAITS
    duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")
    assert (root / "S/P/T/t1.stl").exists() and (root / "S/Q/Pcopy/T/t1.stl").exists()
    # The pick taken back, the later round is the look's again.
    duplicate_pairs.choose(conn, STL_LIB, inside.pair, inside.pair.proposal, None)
    listing = duplicate_pairs.listing(conn, folder, duplicate_pairs.load(config.config_path, folder))
    assert _going(listing) == [(1, "inside", "“Pcopy” of “Q”"), (2, "folder", "“T” of “P”")]
    conn.close()


def test_a_pack_whose_models_go_across_rounds_goes_whole_with_the_last():
    # Pack 1's folder `f` goes in the first round, `g` in the second: `g`
    # takes the last of its models, and the pack with it.
    first = Pair(Kind.FOLDER, Side(1, "f", 2, 900, 2), _side(2, "", 900), FIRST, "")
    later = Pair(Kind.FOLDER, Side(1, "g", 2, 10, 2), _side(3, "", 10), FIRST, "", round=2)
    bigger = Pair(Kind.SAME, _side(4, "", 5000), _side(5, "", 5000), FIRST, "", round=2)
    packs = {1: duplicate_pairs.PackLeft(models=4)}

    settled = duplicate_pairs._settle(
        [(later, FIRST, False), (bigger, FIRST, False), (first, FIRST, False)], _name, packs
    )

    # Round by round, the largest first in each.
    assert [s.order for s in settled] == [2, 1, 0]
    assert settled[0].whole_after == (2, 3) and not settled[2].whole_after


def test_a_look_made_before_the_rounds_keeps_its_pairs_and_asks_for_another(client, library):
    config, conn, folder, _root = library
    first = client.get(f"/admin/libraries/{STL_LIB}/duplicates").text
    client.post(f"/admin/libraries/{STL_LIB}/duplicates/look", data={"csrf_token": _csrf(first)})
    _wait(client.app.state.import_jobs)
    path = config.config_path / "duplicates" / f"{STL_LIB}-pairs.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["basis"]
    doc["pairs"] = [each[:7] for each in doc["pairs"]]
    path.write_text(json.dumps(doc), encoding="utf-8")

    record = duplicate_pairs.load(config.config_path, folder)
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=same").text.split())

    assert record is not None and not record.in_rounds and {p.round for p in record.pairs} == {1}
    assert "Refresh to see the pairs that only appear once these are deleted." in page
    copies_tab = " ".join(client.get(f"/admin/libraries/{STL_LIB}/duplicates").text.split())
    assert "only appear once these are deleted" not in copies_tab


def test_the_page_says_a_pair_is_one_once_the_removals_before_it_are_done(tmp_path):
    config, conn, root = _rounds(tmp_path)
    _look(config, conn)
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        login = c.get("/login").text
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(login)})
        folders = " ".join(c.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=folders").text.split())
        inside = " ".join(c.get(f"/admin/libraries/{STL_LIB}/duplicates/pairs?show=inside").text.split())

    said = "These two are a pair once the removals before them are done."
    assert said in folders and said not in inside
    assert "<strong>1 folder" not in folders and "to remove under" in folders
    conn.close()


# --- the branches that had no test ---


def test_a_file_beside_the_last_folder_the_share_will_not_look_at_keeps_the_pack(library, monkeypatch):
    """What goes with a pack whose last folder goes must be what the page
    said: a file beside it the share will not let be looked at is not
    known to be unchanged, and the pack stays."""
    config, conn, _folder, root = library
    listing = _look(config, conn)
    refused_name = "bb1.stl"
    real = os.lstat

    def refused(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == refused_name:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(duplicate_pairs.os, "lstat", refused)
    removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")
    monkeypatch.undo()

    assert ("Big Batch", "a file in it could not be looked at") in removed.kept
    assert (root / "_UNSORTED/Big Batch/bb1.stl").exists()


def test_a_put_back_that_fails_is_logged_and_the_pack_kept(library, monkeypatch, caplog):
    """A move over that fails puts back what moved; when the put-back fails
    too, the file is named in the log, and the pack is kept and said."""
    import logging

    config, conn, _folder, root = library
    _write(root / "Chibi/3DXM Aunt May/renders/back/back.png", b"\x89PNG the back")
    reconcile_library(config, folder_id=None)
    listing = _aunt_may_goes(config, conn)
    from omnichest3d.execution import library_moves

    real, calls = library_moves.move, []

    def second_and_back_fail(source, target, config_path):
        calls.append(source)
        if len(calls) >= 2:
            raise OSError(28, "No space left on device")
        real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", second_and_back_fail)
    with caplog.at_level(logging.ERROR, logger="omnichest3d.execution.duplicate_pairs"):
        removed = duplicate_pairs.remove_pairs(config, STL_LIB, listing.fingerprint, who="owner")

    (kept,) = [why for where, why in removed.kept if "Aunt May" in where]
    assert kept.startswith("its pictures and documents could not be moved to “Aunt May”")
    assert any(r.getMessage().startswith("could not put ") for r in caplog.records)
    assert library_db.get_pack(conn, _id(conn, root, "Chibi/3DXM Aunt May")) is not None
