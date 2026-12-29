"""An OBJ's material file no model uses, as junk - and every model a
program opens, as a model.

Any item that is a model is no junk, no matter which program opens it. An
.mtl file with no model file next to it is a leftover, and is junk. Two
libraries' cases are here in small: a pack of pictures and one
`belma.mtl`; a pack keeping its materials in an `MTL/` folder of their
own, named by the OBJ beside it on its `mtllib` line - one of them named
by none; a material file beside an STL; one whose pack holds an archive;
and the F-16 pack, an IGES and a SolidWorks part beside two documents."""

from __future__ import annotations

import pytest

from tests.unit.test_import_review import _import
from tests.unit.test_junk import _stl, _write, _zip
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import junk
from omnichest3d.execution.junk import JunkKind
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_db import schema

STL_LIB = 1
MTL = b"# Blender MTL File: 'None'\nnewmtl grey\nKd 0.5 0.5 0.5\n"
JPEG = b"\xff\xd8\xff\xe0 cover"


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _write(root / "Anime/Belma/belma.mtl", MTL)
    _write(root / "Anime/Belma/cover.jpg", JPEG)
    bulwark = root / "Anime/Bulwark"
    _write(bulwark / "Femto/femto.obj", b"# exported\nmtllib behelit.mtl\no femto\nv 0 0 0\n")
    _write(bulwark / "MTL/behelit.mtl", MTL)
    _write(bulwark / "MTL/ARMDX.mtl", MTL)
    _write(bulwark / "MTL/not a material.mtl", b"\x00\x01\x02 binary")
    _write(root / "Anime/Owl/Sculpt.stl", _stl(1))
    _write(root / "Anime/Owl/Sculpt.mtl", MTL)
    _write(root / "Anime/Zipped/model.zip", _zip())
    _write(root / "Anime/Zipped/materials/model.mtl", MTL)
    _write(root / "Vehicles/F16/F16.IGS", b"IGES" + b" " * 76 + b"S      1\n")
    _write(root / "Vehicles/F16/F16.SLDPRT", b"\xd0\xcf\x11\xe0 solidworks")
    _write(root / "Vehicles/F16/readme.txt", b"from the vendor")
    _write(root / "Vehicles/F16/license.pdf", b"%PDF-1.4")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    yield config, conn, library_folders.folder(conn, STL_LIB), root
    conn.close()


def _pack(conn, root, relative):
    return library_db.find_pack_by_stl_out_path(conn, str(root / relative))


def _listing(config, conn):
    library = library_folders.folder(conn, STL_LIB)
    return junk.listing(conn, library, junk.load(config.config_path, library))


# --- models whatever opens them ---


def test_a_pack_holding_a_cad_model_holds_a_model(library):
    config, conn, _folder, root = library
    f16 = _pack(conn, root, "Vehicles/F16")

    assert {m["relative_path"] for m in library_db.list_models(conn, f16["id"])} == {"F16.IGS", "F16.SLDPRT"}
    junk.look_for_junk(config, STL_LIB)
    assert "F16" not in {p.pack for p in _listing(config, conn).packs}


def test_a_kind_the_code_counts_anew_gives_the_index_its_rows_at_the_next_start(library):
    """Schema 54: the kinds the rows were made for are kept, and a kind
    added to MODEL_EXTS gets a row for every file of it the index has
    read, without the pack being read again - as the next reading would
    have added it."""
    _config_, conn, _folder, root = library
    f16 = _pack(conn, root, "Vehicles/F16")
    with conn:
        conn.execute("DELETE FROM models WHERE pack_id = ?", (f16["id"],))
        conn.execute("DELETE FROM model_kinds WHERE ext IN ('igs', 'sldprt')")

    schema.initialize_schema(conn)

    rows = conn.execute("SELECT relative_path, ext, size_bytes FROM models WHERE pack_id = ?", (f16["id"],)).fetchall()
    assert sorted(tuple(r) for r in rows) == [("F16.IGS", "igs", 89), ("F16.SLDPRT", "sldprt", 15)]
    assert {r[0] for r in conn.execute("SELECT ext FROM model_kinds")} >= {"igs", "sldprt"}
    # Found by search, as a reading's row is: the trigger keeps the index.
    assert conn.execute("SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH 'F16'").fetchone()[0] == 2


def test_schema_54_starts_an_old_database_at_the_sixteen_kinds_and_admits_the_rest(library):
    _config_, conn, _folder, root = library
    f16 = _pack(conn, root, "Vehicles/F16")
    with conn:
        conn.execute("DELETE FROM models WHERE pack_id = ?", (f16["id"],))
        conn.execute("DROP TABLE model_kinds")
        conn.execute("UPDATE library_folders SET junk_rules = '[\"windows\"]'")
    conn.execute("PRAGMA user_version = 53")

    schema.initialize_schema(conn)

    assert {r[0] for r in conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (f16["id"],))} == {
        "F16.IGS",
        "F16.SLDPRT",
    }
    # A library that chose its kinds has the new one switched on - and
    # schema 67's, what other programs leave.
    assert junk.kinds_of(library_folders.folder(conn, STL_LIB)) == {
        JunkKind.WINDOWS, JunkKind.MATERIALS, JunkKind.PROGRAMS,
    }


# --- a resin slicer's project makes its pack resin ---


def _resin_library(tmp_path):
    """Four packs as schema 54 met them: three holding a resin slicer's
    project of a kind the code had just begun to count - one of them
    set FDM by hand - and one holding a `.lys`, counted all along."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _write(root / "Military/British Infantry/infantry.lyt", b"lychee scene")
    _write(root / "Military/British Infantry/infantry.stl", _stl(1))
    _write(root / "Games/Wolfsburger/wolf.form", b"preform job")
    _write(root / "Games/Fdm By Hand/part.form", b"preform job")
    _write(root / "Games/Fdm By Hand/part.stl", _stl(2))
    _write(root / "Anime/Cleared/scene.lys", b"lychee scene")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    ids = {
        name: _pack(conn, root, relative)["id"]
        for name, relative in (
            ("infantry", "Military/British Infantry"),
            ("wolfsburger", "Games/Wolfsburger"),
            ("fdm", "Games/Fdm By Hand"),
            ("cleared", "Anime/Cleared"),
        )
    }
    with conn:
        conn.execute("UPDATE packs SET print_technology = NULL")
        conn.execute("UPDATE packs SET print_technology = 'fdm' WHERE id = ?", (ids["fdm"],))
    return config, conn, ids


def _technology(conn, ids):
    return {name: conn.execute("SELECT print_technology FROM packs WHERE id = ?", (i,)).fetchone()[0]
            for name, i in ids.items()}


def test_model_kinds_sync_marks_a_pack_resin_when_a_resin_kind_is_added(tmp_path, caplog):
    """The sync gave `.lyt`, `.form` and `.fw3d` files their models rows
    and left their packs' technology unset, where a reading marks a pack
    holding one resin: four packs were offered FDM slicers for Lychee
    scenes."""
    import logging

    _config_, conn, ids = _resin_library(tmp_path)
    with conn:
        conn.execute("DELETE FROM models WHERE ext IN ('lyt', 'form')")
        conn.execute("DELETE FROM model_kinds WHERE ext IN ('lyt', 'form')")

    with caplog.at_level(logging.INFO):
        schema.initialize_schema(conn)

    assert conn.execute("SELECT COUNT(*) FROM models WHERE ext IN ('lyt', 'form')").fetchone()[0] == 3
    assert _technology(conn, ids) == {"infantry": "resin", "wolfsburger": "resin", "fdm": "fdm", "cleared": None}
    assert any(
        "3 files the index had read are models now, and 2 packs holding a resin slicer's project resin"
        in r.getMessage()
        for r in caplog.records
    )
    conn.close()


def test_schema_55_marks_the_packs_schema_54_left_unmarked(tmp_path):
    """A database whose sync ran at schema 54 gets the marking once, for
    the kinds that sync added. A technology set stays; a `.lys` pack's
    unset one stays unset - it was a reading's to mark, and was left so
    (architecture.md: "never re-clobbered")."""
    _config_, conn, ids = _resin_library(tmp_path)
    conn.execute("PRAGMA user_version = 54")

    schema.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == schema._SCHEMA_VERSION >= 55
    assert _technology(conn, ids) == {"infantry": "resin", "wolfsburger": "resin", "fdm": "fdm", "cleared": None}
    # Once: a technology cleared afterwards is not set again at the next start.
    with conn:
        conn.execute("UPDATE packs SET print_technology = NULL WHERE id = ?", (ids["wolfsburger"],))
    schema.initialize_schema(conn)
    assert _technology(conn, ids)["wolfsburger"] is None
    conn.close()


# --- print files ---


@pytest.mark.parametrize("modelless", ["delete", "review", "keep"])
def test_a_pack_holding_a_print_file_is_not_one_holding_no_model(library, modelless):
    """Sliced files are not junk where a pack holds only them."""
    config, conn, _folder, root = library
    _write(root / "Prints/Vase/vase_0.2mm.gcode", b"; generated by PrusaSlicer\nG28\n")
    _write(root / "Prints/Lich/lich.3wn", b"3DPSNKG23WTW00001")
    _write(root / "Prints/Lich/lich.jpg", JPEG)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, modelless)
    junk.look_for_junk(config, STL_LIB)

    listing = _listing(config, conn)

    assert not {"Vase", "Lich"} & {p.pack for p in listing.packs}
    # Belma and Zipped still hold no model, under every option.
    assert listing.modelless_total == 2
    assert junk.holds_a_print_file(["a/b/PRINT.GCODE"]) and not junk.holds_a_print_file(["a/notes.txt"])


# --- material files ---


def test_mtllib_names_reads_a_name_with_spaces_and_several_names():
    head = b"# x\nmtllib Kneeling monk for OBJ.mtl\nmtllib a.mtl b.mtl\n  mtllib ..\\MTL\\Deep.MTL\no x\n"

    assert junk.mtllib_names(head) >= {"kneeling monk for obj.mtl", "a.mtl", "b.mtl", "deep.mtl"}


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16-le", "utf-16-be"])
def test_an_obj_starting_with_a_byte_order_mark_names_its_material_file(tmp_path, encoding):
    """An OBJ a Windows editor saved begins with a byte-order mark, so
    its first line - where exporters put `mtllib` - named nothing, and
    its material file was removed as one no model uses: from the library
    by the Junk page, and from a download on the way in."""
    bom = "\ufeff" if encoding != "utf-8-sig" else ""
    obj = f"{bom}mtllib mats/behelit.mtl\no femto\nv 0 0 0\n".encode(encoding)
    assert junk.mtllib_names(obj) == {"behelit.mtl"}

    download = tmp_path / "download"
    _write(download / "Femto/femto.obj", obj)
    _write(download / "Femto/mats/behelit.mtl", MTL)
    assert junk.sweep_tree(download, frozenset(junk.DEFAULT_KINDS)).empty
    assert (download / "Femto/mats/behelit.mtl").exists()

    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _write(root / "Anime/Femto/femto.obj", obj)
    _write(root / "Anime/Femto/mats/behelit.mtl", MTL)
    _write(root / "Anime/Femto/mats/stray.mtl", MTL)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    try:
        looked = junk.look_for_junk(config, STL_LIB)
        record = junk.load(config.config_path, library_folders.folder(conn, STL_LIB))
        assert [f.path for f in record.files if f.kind is JunkKind.MATERIALS] == ["mats/stray.mtl"]
        assert looked.found[JunkKind.MATERIALS] == 1
    finally:
        conn.close()


def test_a_material_file_is_told_by_its_content():
    assert junk.confirmed("a.mtl", JunkKind.MATERIALS, MTL)
    assert junk.confirmed("a.mtl", JunkKind.MATERIALS, b"# Material Count: 0\n")
    assert junk.confirmed("a.mtl", JunkKind.MATERIALS, b"")
    assert not junk.confirmed("a.mtl", JunkKind.MATERIALS, b"\x00\x01\x02 binary")
    # Only what is around it makes one junk: never by its name alone.
    assert not junk.proves_nothing("a.mtl", 100, frozenset(junk.DEFAULT_KINDS))


def test_the_look_finds_only_the_material_files_no_model_uses(library):
    config, conn, _folder, _root = library

    looked = junk.look_for_junk(config, STL_LIB)

    record = junk.load(config.config_path, library_folders.folder(conn, STL_LIB))
    names = {p["id"]: p["display_name"] for p in conn.execute("SELECT id, display_name FROM packs")}
    found = {(names[f.pack_id], f.path) for f in record.files if f.kind is JunkKind.MATERIALS}
    assert found == {("Belma", "belma.mtl"), ("Bulwark", "MTL/ARMDX.mtl")}
    not_junk = {(names[pack_id], path, kind) for pack_id, path, kind in record.not_junk}
    assert ("Bulwark", "MTL/not a material.mtl", JunkKind.MATERIALS) in not_junk
    assert looked.found[JunkKind.MATERIALS] == 2


def test_a_pack_holding_only_pictures_and_a_material_file_holds_junk(library):
    config, conn, _folder, _root = library
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    junk.look_for_junk(config, STL_LIB)

    listing = _listing(config, conn)

    belma = next(p for p in listing.packs if p.pack == "Belma")
    assert belma.holds == "1 picture, 1 junk file" and belma.goes
    zipped = next(p for p in listing.packs if p.pack == "Zipped")
    assert not zipped.goes and zipped.why == "it holds .zip files"


def test_the_removal_takes_what_the_look_found_and_looks_at_the_pack_again(library):
    config, conn, folder, root = library
    junk.look_for_junk(config, STL_LIB)
    listing = _listing(config, conn)
    bulwark = root / "Anime/Bulwark"
    # An OBJ naming ARMDX arrived since the look: it is used now.
    _write(bulwark / "Armor/armor.obj", b"mtllib ../MTL/ARMDX.mtl\no armor\n")

    result = junk.remove_junk(config, STL_LIB, listing.fingerprint, who="owner")

    assert ("Bulwark/MTL/ARMDX.mtl", "an OBJ in its pack names it") in result.kept
    assert not (root / "Anime/Belma/belma.mtl").exists()
    for stays in ("MTL/ARMDX.mtl", "MTL/behelit.mtl", "MTL/not a material.mtl"):
        assert (bulwark / stays).exists(), stays
    assert (root / "Anime/Owl/Sculpt.mtl").exists() and (root / "Anime/Zipped/materials/model.mtl").exists()


def test_on_the_way_in_a_material_file_goes_only_when_nothing_could_use_it(tmp_path):
    root = tmp_path / "download"
    _write(root / "Femto/femto.obj", b"mtllib femto.mtl\n")
    _write(root / "MTL/femto.mtl", MTL)
    _write(root / "MTL/stray.mtl", MTL)
    _write(root / "Owl/Sculpt.stl", _stl(1))
    _write(root / "Owl/Sculpt.mtl", MTL)

    swept = junk.sweep_tree(root, frozenset(junk.DEFAULT_KINDS))

    assert swept.removed == {JunkKind.MATERIALS: 1}
    assert not (root / "MTL/stray.mtl").exists()
    assert (root / "MTL/femto.mtl").exists() and (root / "Owl/Sculpt.mtl").exists()


def test_on_the_way_in_an_archive_keeps_every_material_file(tmp_path):
    """Before the inner archives are opened, the OBJ that uses a material
    file may still be inside one."""
    root = tmp_path / "download"
    _write(root / "inner/models.zip", _zip())
    _write(root / "MTL/stray.mtl", MTL)

    swept = junk.sweep_tree(root, frozenset(junk.DEFAULT_KINDS))

    assert swept.empty and (root / "MTL/stray.mtl").exists()
