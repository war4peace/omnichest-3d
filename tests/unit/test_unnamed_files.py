"""A file or folder whose name is not UTF-8: the reading leaves it out and
names it, the pack around it is read, and nothing the tool deletes takes
it unshown.

Such a name comes from a program using an older character set - an old
Windows zip tool, Windows-1252, GBK, Shift-JIS - and reaches Python with
each byte that is not UTF-8 as a lone surrogate. Every one here is made
as bytes, as the share would hold it.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from tests.unit.test_junk import FORK, OLE, _stl
from tests.unit.test_library_walks import _config, _conn
from tests.unit.test_runner_library_content import _choose, _files, _result
from tests.unit.test_runner_library_content import _pack as _library_pack
from tests.unit.test_runner_library_content import cfg  # noqa: F401 - the fixture, for the run's test
from omnichest3d import access_problems, deletions, library_db, library_folders
from omnichest3d.execution import folder_compaction, import_review, junk, macos_leftovers, pack_deletion
from omnichest3d.execution import pack_file_deletion as pfd
from omnichest3d.execution.import_review import SkipKind
from omnichest3d.execution.reconcile import SKIP_UNNAMED, reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.logging_setup import configure_logging, flush_log_handlers
from omnichest3d.planning import overlap_choices
from omnichest3d.report.models import RealUnitOutcome

STL_LIB = 1
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\0" * 32


def _write(root: Path, relative: bytes, data: bytes) -> None:
    path = os.fsencode(root) + b"/" + relative
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _exists(root: Path, relative: bytes) -> bool:
    return os.path.lexists(os.fsencode(root) + b"/" + relative)


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    # The item's own case: a model and a Mac's fork named so, and a folder
    # named so holding a model, beside a model that is fine.
    _write(root, b"Fantasy/Dragon/dragon.stl", _stl(1))
    _write(root, b"Fantasy/Dragon/\xff.stl", _stl(2))
    _write(root, b"Fantasy/Dragon/._\xff.stl", FORK)
    _write(root, b"Fantasy/Dragon/\xc1\xfa/inner.stl", _stl(3))
    return config, root


def _read(config):
    result = reconcile_library(config, folder_id=None)
    conn = _conn(config)
    return result, conn


def _pack(conn, root, relative):
    return library_db.find_pack_by_stl_out_path(conn, str(root / relative))


def test_such_a_name_is_written_with_its_bytes():
    cafe, dragon = os.fsdecode(b"Caf\xe9.stl"), os.fsdecode(b"\xc1\xfa.stl")

    assert not access_problems.nameable(cafe) and access_problems.nameable("Café.stl")
    assert access_problems.shown(cafe) == "Caf\\xe9.stl"
    assert access_problems.shown(dragon) == "\\xc1\\xfa.stl"
    assert access_problems.shown("Café.stl") == "Café.stl"


def test_the_pack_is_read_and_such_a_name_left_out_and_named(library, caplog):
    """The item's Verification: before, the manifest hash raised and the
    pack was never adopted."""
    config, root = library

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        result, conn = _read(config)

    dragon = _pack(conn, root, "Fantasy/Dragon")
    assert dragon is not None and not result.failures
    assert [m["relative_path"] for m in library_db.list_models(conn, dragon["id"])] == ["dragon.stl"]
    # A walk that left a file out attests to a subset: no manifest hash.
    assert dragon["dest_manifest_hash"] is None
    for shown in ("Dragon/\\xff.stl", "Dragon/._\\xff.stl", "Dragon/\\xc1\\xfa"):
        assert f"{shown}: its name is not UTF-8" in caplog.text
    assert result.access.summary("the library") == (
        "3 item(s) in the library have a name that is not UTF-8 and were left out; each is in the log. "
        "Renamed, each is read like any other."
    )


def test_a_pack_or_category_folder_so_named_is_skipped_and_says_what_to_do(library):
    config, root = library
    _write(root, b"Fantasy/Caf\xe9 Pack/a.stl", _stl(4))
    _write(root, b"\x83h\x83\x89/Some Pack/b.stl", _stl(5))

    result, _conn_ = _read(config)

    assert result.skip_kinds == {SKIP_UNNAMED: 2}
    assert sorted(result.skipped) == [
        "Fantasy/Caf\\xe9 Pack (its name is not UTF-8)",
        "\\x83h\\x83\\x89 (category level: its name is not UTF-8)",
    ]
    words: SkipKind = import_review.SKIP_KINDS[SKIP_UNNAMED]
    assert words.counted(2) == "2 folders whose names are not UTF-8"
    assert "Rename the folder, and Refresh library takes it in." in words.why


def test_a_log_line_naming_such_a_file_is_written(tmp_path):
    """The log file is UTF-8: the line was dropped, and Python printed an
    error in its place - the deletions log's line before a delete too."""
    root = logging.getLogger()
    saved = list(root.handlers), root.level
    try:
        configure_logging("INFO", tmp_path / "server.log")
        logging.getLogger("omnichest3d.deletions").warning("deleting %s", os.fsdecode(b"Caf\xe9.stl"))
        flush_log_handlers()
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers, root.level = saved
    assert "deleting Caf\\xe9.stl" in (tmp_path / "server.log").read_text()


# --- nothing deletes it unshown ------------------------------------------------------


def test_a_folder_holding_such_a_name_is_left_whole_unless_it_goes_whole(tmp_path):
    _write(tmp_path, b"pack/a.stl", b"a")
    _write(tmp_path, b"pack/\xe9/b.stl", b"b")

    kept = deletions.remove_tree(tmp_path / "pack")

    assert not kept.gone and kept.problems == [("\\xe9/b.stl", access_problems.NEVER_SHOWN)]
    assert _exists(tmp_path, b"pack/a.stl") and _exists(tmp_path, b"pack/\xe9/b.stl")
    # A download in stl_dl goes as one thing.
    assert deletions.remove_tree(tmp_path / "pack", whole=True).gone


def test_delete_pack_leaves_such_a_pack_and_says_why(library):
    config, root = library
    _result_, conn = _read(config)
    dragon = _pack(conn, root, "Fantasy/Dragon")

    problem = pack_deletion.delete_pack(conn, config, dragon, "owner")

    assert problem is not None and "“Dragon” was not deleted." in problem
    assert "its name is not UTF-8, so no page has shown it: rename it, then try again" in problem
    assert _pack(conn, root, "Fantasy/Dragon") is not None
    assert _exists(root, b"Fantasy/Dragon/\xff.stl") and _exists(root, b"Fantasy/Dragon/dragon.stl")


def test_a_folder_deleted_from_its_pack_s_page_says_why_it_stays(library):
    config, root = library
    _write(root, b"Fantasy/Dragon/parts/a.stl", _stl(6))
    _write(root, b"Fantasy/Dragon/parts/\xe9.stl", _stl(7))
    _result_, conn = _read(config)
    dragon = _pack(conn, root, "Fantasy/Dragon")

    with pytest.raises(pfd.NotDeleted) as refused:
        pfd.delete_folder(conn, config, dragon, "parts", "owner")

    assert str(refused.value) == (
        "“parts” holds “\\xe9.stl”, whose name is not UTF-8, so no page has shown it: "
        "rename it, then delete the folder."
    )
    assert _exists(root, b"Fantasy/Dragon/parts/\xe9.stl") and _exists(root, b"Fantasy/Dragon/parts/a.stl")


def test_the_junk_step_keeps_a_pack_whose_only_model_is_so_named(library):
    """The index sees a pack of pictures; the removal walks it again."""
    config, root = library
    _write(root, b"Adult/Pictures Odd/1.jpg", JPEG)
    _write(root, b"Adult/Pictures Odd/Gr\x94\xe1e.stl", _stl(8))
    _read(config)
    from tests.unit.test_import_review import _import

    _import(config, STL_LIB)
    conn = _conn(config)
    library_db.set_library_folder_modelless_packs(conn, STL_LIB, "delete")
    conn.commit()
    junk.look_for_junk(config, STL_LIB)
    folder = library_folders.folder(conn, STL_LIB)
    listing = junk.listing(conn, folder, junk.load(config.config_path, folder))
    assert [p.pack for p in listing.going] == ["Pictures Odd"]

    result = junk.remove_junk(config, STL_LIB, listing.fingerprint, who="owner")

    assert result.kept == [("Pictures Odd", "it holds “Gr\\x94\\xe1e.stl”, whose name is not UTF-8")]
    assert _exists(root, b"Adult/Pictures Odd/Gr\x94\xe1e.stl")


def test_a_folder_beside_one_so_named_is_not_compacted(library):
    """The index sees one subfolder beside nothing: a move to make."""
    config, root = library
    _write(root, b"Fantasy/Twins/holder/body.stl", _stl(9))
    _write(root, b"Fantasy/Twins/Twins\xe9/body.stl", _stl(10))
    _read(config)
    from tests.unit.test_import_review import _import

    _import(config, STL_LIB)
    listing = folder_compaction.look_for_compactions(config, STL_LIB).listing
    assert [m.pack for m in listing.moves] == ["Fantasy/Twins"]

    result = folder_compaction.compact(config, STL_LIB, listing.fingerprint, who="owner")

    assert result.kept == [("Fantasy/Twins/holder", "the folder holds “Twins\\xe9”, whose name is not UTF-8")]
    assert _exists(root, b"Fantasy/Twins/holder/body.stl")


def test_the_mac_step_never_says_a_pack_holding_one_so_named_holds_nothing_else(library):
    config, root = library
    _write(root, b"Fantasy/Mac Odd/._a.stl", FORK)
    _write(root, b"Fantasy/Mac Odd/Gr\x94\xe1e.stl", _stl(11))
    _write(root, b"Fantasy/Mac Only/._a.stl", FORK)
    _write(root, b"Fantasy/Mac Only/.DS_Store", OLE)

    _read(config)

    found = macos_leftovers.load(config.config_path, library_folders.folder(_conn(config), STL_LIB))
    # Dragon's one leftover is named so: left out, it has none to list.
    assert {p.pack: p.nothing_else for p in found.packs} == {"Fantasy/Mac Odd": False, "Fantasy/Mac Only": True}


# --- what copies, carries it ---------------------------------------------------------


def test_a_download_added_to_a_pack_brings_such_a_file_with_it(cfg):  # noqa: F811 - the fixture
    """The copy takes the walk's files, which leave such a name out, and
    the download then goes: the file must not be lost. Its name is read on
    the way in, in a DOS code page - 0xE9 is `Ú` in 850 - so it arrives
    under that name, and the report says so."""
    body, arm, odd = _stl(12), _stl(13), _stl(14)
    pack = _library_pack(cfg, {"body.stl": body})
    _write(cfg.stl_dl_path, b"Dragon v2/body.stl", body)
    _write(cfg.stl_dl_path, b"Dragon v2/arm.stl", arm)
    _write(cfg.stl_dl_path, b"Dragon v2/\xe9.stl", odd)
    _choose(cfg, "Dragon v2", overlap_choices.ADD)

    report = run_batch(cfg)

    result = _result(report, "Dragon v2")
    assert result.outcome is RealUnitOutcome.EXTRACTED and result.added_to == "Dragon"
    assert _files(pack)["Ú.stl"] == odd and _files(pack)["arm.stl"] == arm
    assert not _exists(pack, b"\xe9.stl")
    assert result.names_read == [("\\xe9.stl", "Ú.stl")]
    assert not (cfg.stl_dl_path / "Dragon v2").exists()
