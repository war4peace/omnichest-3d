"""Deleting files and a folder from a pack
(execution/pack_file_deletion.py): what goes on disk and in the library,
what stays and why, and what the deletions log says."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

import pytest

from omnichest3d import deletions, library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import content_index
from omnichest3d.execution import pack_file_deletion as pfd
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from tests.unit.test_print_jobs import _store

#: A pack's folder: an STL beside the .lys that shares its stem and so
#: its `_img_` preview, and folders of their own.
FILES = {
    "Roof/Top_supported.stl": b"solid top",
    "Roof/Top_supported.lys": b"lychee scene",
    "Roof/Left_supported.stl": b"solid left",
    "Roof/_img_/Top_supported.jpg": b"jpeg top",
    "Roof/_img_/Left_supported.jpg": b"jpeg left",
    "Walls/Deep/Down/Brick.stl": b"solid brick",
    "Walls/Deep/Down/_img_/Brick.jpg": b"jpeg brick",
    "Walls/Deep/readme.txt": b"read me",
    "Base.stl": b"solid base",
    "_img_/Base.jpg": b"jpeg base",
}


@pytest.fixture
def config(tmp_path) -> Config:
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    library_folders.sync(conn, config)
    yield conn
    conn.close()


@pytest.fixture
def pack(config, conn) -> tuple[dict, Path]:
    dest = Path(config.stl_out_path) / "Fantasy" / "Cask N Play"
    for relative, data in FILES.items():
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(data)
    record = UnitRecord(
        unit_id="unit-cast",
        display_name="Cask N Play",
        kind="single_archive",
        sources=["/stl_dl/cast.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    content_index.index_pack(conn, pack_id, dest)
    return library_db.get_pack(conn, pack_id), dest


def _models(conn, pack_id) -> dict[str, int]:
    return {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}


def _indexed(conn, pack_id) -> set[str]:
    return {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}


def _rows(conn, pack_id, *paths):
    models = _models(conn, pack_id)
    return [models[path] for path in paths]


def _delete(conn, config, pack_row, *paths):
    ids = _rows(conn, pack_row["id"], *paths)
    rows = library_db.list_pack_models_by_id(conn, pack_row["id"], ids)
    return pfd.delete_models(conn, config, pack_row, rows, "owner")


# --- the selected files ------------------------------------------------------


def test_a_ticked_file_goes_from_disk_and_the_library_with_its_preview(conn, config, pack):
    row, dest = pack
    assert "Roof/Left_supported.stl" in _indexed(conn, row["id"])

    result = _delete(conn, config, row, "Roof/Left_supported.stl")

    assert result.deleted == ["Roof/Left_supported.stl"] and result.kept == []
    assert not (dest / "Roof/Left_supported.stl").exists()
    assert not (dest / "Roof/_img_/Left_supported.jpg").exists()
    assert "Roof/Left_supported.stl" not in _models(conn, row["id"])
    assert "Roof/Left_supported.stl" not in _indexed(conn, row["id"])
    # Nothing else.
    for relative in set(FILES) - {"Roof/Left_supported.stl", "Roof/_img_/Left_supported.jpg"}:
        assert (dest / relative).is_file(), relative


def test_a_preview_another_model_draws_too_stays(conn, config, pack):
    """The STL holds no triangles, and the .lys beside it has the same
    stem - so the same `_img_` preview."""
    row, dest = pack

    result = _delete(conn, config, row, "Roof/Top_supported.stl")

    assert result.deleted == ["Roof/Top_supported.stl"]
    assert not (dest / "Roof/Top_supported.stl").exists()
    assert (dest / "Roof/Top_supported.lys").is_file()
    assert (dest / "Roof/_img_/Top_supported.jpg").is_file()


def test_both_of_a_stem_ticked_take_their_preview(conn, config, pack):
    row, dest = pack
    _delete(conn, config, row, "Roof/Top_supported.stl", "Roof/Top_supported.lys")
    assert not (dest / "Roof/_img_/Top_supported.jpg").exists()
    assert (dest / "Roof/_img_/Left_supported.jpg").is_file()


def test_a_preview_the_archive_brought_stays(conn, config, pack):
    row, dest = pack
    library_db.record_pack_original_images(conn, row["id"], ["Roof/_img_/Left_supported.jpg"])
    _delete(conn, config, row, "Roof/Left_supported.stl")
    assert (dest / "Roof/_img_/Left_supported.jpg").is_file()


def test_a_preview_that_is_the_packs_cover_stays(conn, config, pack):
    row, dest = pack
    library_db.set_pack_cover(conn, row["id"], "Roof/_img_/Left_supported.jpg", "admin", "sha1")
    _delete(conn, config, row, "Roof/Left_supported.stl")
    assert (dest / "Roof/_img_/Left_supported.jpg").is_file()


def test_folders_left_empty_go_up_to_the_pack_and_no_further(conn, config, pack):
    row, dest = pack
    result = _delete(conn, config, row, "Walls/Deep/Down/Brick.stl")
    # Down and its _img_ held nothing else; Deep still holds the readme.
    assert not (dest / "Walls/Deep/Down").exists()
    assert (dest / "Walls/Deep/readme.txt").is_file()
    assert sorted(result.emptied) == ["Walls/Deep/Down", "Walls/Deep/Down/_img_"]

    (dest / "Walls/Deep/readme.txt").unlink()
    result = _delete(conn, config, row, "Base.stl")
    # Its _img_ held only Base's preview; the pack's own folder is never
    # removed, nor anything still in it.
    assert result.emptied == ["_img_"]
    assert dest.is_dir() and not (dest / "_img_").exists()


def test_a_file_changed_since_it_was_read_is_kept(conn, config, pack):
    """The pop-up showed the file as the library read it; one replaced
    under the same name since is not the one chosen."""
    row, dest = pack
    (dest / "Roof/Left_supported.stl").write_bytes(b"solid left, but another")

    result = _delete(conn, config, row, "Roof/Left_supported.stl", "Base.stl")

    assert result.deleted == ["Base.stl"]
    assert result.kept == [("Roof/Left_supported.stl", pfd.CHANGED)]
    assert (dest / "Roof/Left_supported.stl").is_file()
    assert "Roof/Left_supported.stl" in _models(conn, row["id"])


def test_a_file_already_gone_loses_its_rows(conn, config, pack):
    row, dest = pack
    (dest / "Base.stl").unlink()
    result = _delete(conn, config, row, "Base.stl")
    assert result.deleted == ["Base.stl"]
    assert "Base.stl" not in _models(conn, row["id"])


def test_every_model_of_the_pack_is_not_deleted_from_here(conn, config, pack):
    row, dest = pack
    with pytest.raises(pfd.NotDeleted, match="Delete the pack instead"):
        _delete(conn, config, row, *_models(conn, row["id"]))
    assert all((dest / relative).is_file() for relative in FILES)


def test_what_a_person_did_goes_with_the_file(conn, config, pack):
    """Said first, on the pop-up, then gone with it."""
    row, _ = pack
    model = _models(conn, row["id"])["Roof/Left_supported.stl"]
    owner = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_mark(conn, owner, "favorite", model_id=model)
    library_db.set_model_printed_status(conn, model, "successful")
    job = _store(conn)
    plate = library_db.list_print_job_objects(conn, job)[0]["id"]
    library_db.set_print_job_object_link(conn, plate, model_id=model, pack_id=row["id"], link_state="unique")

    _delete(conn, config, row, "Roof/Left_supported.stl")

    assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE model_id = ?", (model,)).fetchone()[0] == 0
    assert conn.execute("SELECT model_id FROM print_job_objects WHERE id = ?", (plate,)).fetchone()[0] is None


def test_each_file_is_logged_before_it_goes(conn, config, pack, monkeypatch, caplog):
    row, dest = pack
    seen = []
    real = deletions.remove_file

    def remove_file(path):
        seen.append((Path(path).name, [r.getMessage() for r in caplog.records]))
        return real(path)

    monkeypatch.setattr(deletions, "remove_file", remove_file)
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        _delete(conn, config, row, "Roof/Left_supported.stl")

    # One deletion for the press, its line naming every file, and one for the
    # preview, each said before and after.
    name, before = seen[0]
    assert name == "Left_supported.stl"
    assert any(
        m.startswith("owner is deleting 1 file from the pack “Cask N Play”") and m.endswith(": Roof/Left_supported.stl")
        for m in before
    )
    lines = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("owner deleted 1 file from the pack “Cask N Play”") for m in lines)
    assert any(
        m.startswith("owner is deleting Roof/_img_/Left_supported.jpg from the pack “Cask N Play”")
        and m.endswith(": the preview of Roof/Left_supported.stl")
        for m in lines
    )
    assert any(m.startswith("owner deleted Roof/_img_/Left_supported.jpg from the pack “Cask N Play”") for m in lines)


def test_a_file_that_will_not_go_is_kept_and_said(conn, config, pack, monkeypatch):
    row, dest = pack
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == "Left_supported.stl":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    result = _delete(conn, config, row, "Roof/Left_supported.stl")

    assert result.deleted == []
    assert result.kept[0][0] == "Roof/Left_supported.stl"
    assert result.kept[0][1].startswith("it could not be deleted")
    assert result.refused
    assert "Roof/Left_supported.stl" in _models(conn, row["id"])


# --- a folder --------------------------------------------------------------


def test_a_folder_goes_with_everything_in_it_and_its_rows(conn, config, pack):
    row, dest = pack
    result = pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert result.problem is None and result.models == 1
    assert not (dest / "Walls").exists()  # Walls held only Deep
    assert result.emptied == ["Walls"]
    assert not any(path.startswith("Walls/") for path in _models(conn, row["id"]))
    assert not any(path.startswith("Walls/") for path in _indexed(conn, row["id"]))
    assert (dest / "Roof/Top_supported.stl").is_file() and (dest / "Base.stl").is_file()


def test_a_folder_holding_the_cover_has_another_found(conn, config, pack):
    row, dest = pack
    (dest / "Walls/Deep/cover.jpg").write_bytes(b"jpeg")
    content_index.index_pack(conn, row["id"], dest)  # read since, as a cover is
    library_db.set_pack_cover(conn, row["id"], "Walls/Deep/cover.jpg", "admin", "sha1")
    assert pfd.cover_in(conn, row["id"], "Walls")

    pfd.delete_folder(conn, config, row, "Walls", "owner")

    cover = library_db.get_pack_cover(conn, row["id"])
    assert cover is None or not cover["relative_path"].startswith("Walls/")


@pytest.mark.parametrize("folder", ["../Other", "..", "/etc", "Roof/../..", "Roof/..", "", "Linked"])
def test_a_folder_out_of_the_pack_is_refused(conn, config, pack, folder):
    row, dest = pack
    (dest / "Linked").symlink_to(dest / "Roof")
    with pytest.raises(pfd.NotDeleted, match="not inside the pack"):
        pfd.delete_folder(conn, config, row, folder, "owner")
    assert (dest / "Roof/Top_supported.stl").is_file()


def _on_disk(dest: Path) -> set[str]:
    return {path.relative_to(dest).as_posix() for path in dest.rglob("*")}


@pytest.mark.parametrize(
    ("folder", "said"),
    [
        ("./Walls", pfd.NOT_INSIDE),
        ("Walls//Deep", pfd.NOT_INSIDE),
        ("Walls/./Deep", pfd.NOT_INSIDE),
        ("Walls/Deep/", pfd.NOT_INSIDE),
        ("Walls/\0Deep", pfd.NOT_INSIDE),
        ("_img_", pfd.PREVIEWS),
        ("Roof/_img_", pfd.PREVIEWS),
        ("Walls/Deep/Down/_img_", pfd.PREVIEWS),
        ("__MACOSX", pfd.MAC_LEFT),
        ("Later", pfd.GONE),
    ],
)
def test_a_folder_the_page_would_not_offer_is_refused_with_nothing_gone(conn, config, pack, folder, said):
    """The folder is read as a path on disk and as the prefix its rows
    are under, so a spelling that reaches the one and not the other, a
    previews folder, a Mac's folder, and a folder the library holds
    nothing below are each refused - nothing on disk goes, no row
    changes."""
    row, dest = pack
    (dest / "__MACOSX/Roof").mkdir(parents=True)
    (dest / "__MACOSX/Roof/._Base.stl").write_bytes(b"fork")
    (dest / "Later").mkdir()
    (dest / "Later/new.stl").write_bytes(b"solid new")
    disk, models, indexed = _on_disk(dest), _models(conn, row["id"]), _indexed(conn, row["id"])

    with pytest.raises(pfd.NotDeleted) as refused:
        pfd.delete_folder(conn, config, row, folder, "owner")

    assert str(refused.value) == said
    assert _on_disk(dest) == disk
    assert _models(conn, row["id"]) == models and _indexed(conn, row["id"]) == indexed


def test_what_the_page_offers_a_delete_for(conn, pack):
    row, dest = pack
    (dest / "Later").mkdir()
    assert pfd.offers_folder(conn, row["id"], "Walls/Deep")
    assert pfd.offers_folder(conn, row["id"], "Roof")
    for folder in ("", "./Roof", "Walls//Deep", "Roof/_img_", "__MACOSX", "Later", "Nowhere", "Roo"):
        assert not pfd.offers_folder(conn, row["id"], folder), folder


UNREAD = "“Deep” holds {} the library has not read, or that changed since: press Read again, then delete it."


def _still_there(conn, row, dest, disk, models, indexed):
    assert _on_disk(dest) == disk
    assert _models(conn, row["id"]) == models and _indexed(conn, row["id"]) == indexed


def test_a_folder_holding_a_file_the_library_has_not_read_is_kept(conn, config, pack):
    """The pop-up showed the folder as the library read it, so a model put
    in since keeps the folder, and the page says to read it again."""
    row, dest = pack
    (dest / "Walls/Deep/New").mkdir()
    (dest / "Walls/Deep/New/extra.stl").write_bytes(b"solid extra")
    before = (_on_disk(dest), _models(conn, row["id"]), _indexed(conn, row["id"]))

    with pytest.raises(pfd.NotDeleted) as refused:
        pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert str(refused.value) == UNREAD.format("1 file")
    _still_there(conn, row, dest, *before)


def test_a_folder_holding_a_file_replaced_since_is_kept(conn, config, pack):
    """A file replaced under its name: another size, and another file of
    the same size but another time, are each counted."""
    row, dest = pack
    (dest / "Walls/Deep/Down/Brick.stl").write_bytes(b"solid another brick")
    readme = dest / "Walls/Deep/readme.txt"
    os.utime(readme, ns=(readme.stat().st_atime_ns, readme.stat().st_mtime_ns + 5 * 10**9))
    before = (_on_disk(dest), _models(conn, row["id"]), _indexed(conn, row["id"]))

    with pytest.raises(pfd.NotDeleted) as refused:
        pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert str(refused.value) == UNREAD.format("2 files")
    _still_there(conn, row, dest, *before)


def test_what_the_index_passes_over_or_lost_since_does_not_keep_a_folder(conn, config, pack):
    """The tool's own `_img_` previews and what a Mac left are not in the
    index, so they are not unread; a file gone since is no reason either."""
    row, dest = pack
    (dest / "Walls/Deep/Down/_img_/Other.jpg").write_bytes(b"jpeg the tool drew")
    (dest / "Walls/Deep/._readme.txt").write_bytes(b"\x00\x05\x16\x07fork")
    (dest / "Walls/Deep/readme.txt").unlink()

    result = pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert result.problem is None and result.models == 1
    assert not (dest / "Walls").exists()
    assert not any(path.startswith("Walls/") for path in _indexed(conn, row["id"]))


def test_a_folder_part_of_which_cannot_be_looked_at_is_kept(conn, config, pack, monkeypatch):
    row, dest = pack
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == "readme.txt":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(pfd.NotDeleted, match="^Part of “Deep” could not be looked at, so nothing was deleted: "):
        pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")
    monkeypatch.undo()
    assert (dest / "Walls/Deep/Down/Brick.stl").is_file()


def test_a_pack_the_index_has_not_read_vouches_only_for_its_models(conn, config):
    """No content index: a model file is held to its model row's size, and
    any other file is one the library cannot vouch for."""
    dest = Path(config.stl_out_path) / "Fantasy" / "Unread"
    for relative, data in {"Keep/k.stl": b"solid k", "Go/a.stl": b"solid a", "Go/Sub/b.obj": b"v 0 0 0"}.items():
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(data)
    record = UnitRecord(unit_id="u", display_name="Unread", kind="single_archive", sources=["/x.zip"],
                        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1)
    pack = library_db.get_pack(conn, library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest)))
    assert not pack["files_indexed_at"]

    (dest / "Go/notes.txt").write_bytes(b"notes")
    with pytest.raises(pfd.NotDeleted) as refused:
        pfd.delete_folder(conn, config, pack, "Go", "owner")
    assert str(refused.value).startswith("“Go” holds 1 file the library has not read")
    (dest / "Go/notes.txt").unlink()
    (dest / "Go/a.stl").write_bytes(b"solid a, longer")
    with pytest.raises(pfd.NotDeleted):
        pfd.delete_folder(conn, config, pack, "Go", "owner")
    (dest / "Go/a.stl").write_bytes(b"solid a")

    result = pfd.delete_folder(conn, config, pack, "Go", "owner")
    assert result.problem is None and result.models == 2 and not (dest / "Go").exists()


def test_a_folder_holding_every_model_is_not_deleted_from_here(conn, config, tmp_path):
    dest = Path(config.stl_out_path) / "Fantasy" / "One Folder"
    (dest / "Only").mkdir(parents=True)
    (dest / "Only/a.stl").write_bytes(b"solid a")
    (dest / "cover.jpg").write_bytes(b"jpeg")
    record = UnitRecord(unit_id="u", display_name="One Folder", kind="single_archive", sources=["/x.zip"],
                        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1)
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    with pytest.raises(pfd.NotDeleted, match="every model of the pack"):
        pfd.delete_folder(conn, config, library_db.get_pack(conn, pack_id), "Only", "owner")
    assert (dest / "Only/a.stl").is_file()


def test_a_folder_that_stops_part_way_is_read_again(conn, config, pack, monkeypatch, caplog):
    row, dest = pack
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == "readme.txt":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    with caplog.at_level(logging.WARNING, logger="omnichest3d.deletions"):
        result = pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert result.problem is not None
    assert result.problem.startswith("“Deep” was only partly deleted: readme.txt:")
    assert result.problem.endswith("Delete it again to finish.")
    # Brick.stl went, and the pack was read again to say so.
    assert not (dest / "Walls/Deep/Down/Brick.stl").exists()
    assert "Walls/Deep/Down/Brick.stl" not in _models(conn, row["id"])
    assert any("could not delete the folder Walls/Deep" in r.getMessage() for r in caplog.records)


def test_the_summary_counts_what_goes_and_tells_the_whole_pack_apart(conn, pack):
    row, _ = pack
    models = _models(conn, row["id"])
    owner = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_mark(conn, owner, "favorite", model_id=models["Roof/Top_supported.stl"])
    library_db.add_mark(conn, owner, "favorite", model_id=models["Roof/Left_supported.stl"])
    library_db.set_model_orientation(conn, models["Roof/Left_supported.stl"], "0")
    library_db.set_model_print_technology(conn, models["Roof/Top_supported.stl"], "resin")

    roof = library_db.model_deletion_summary(conn, row["id"], folder="Roof")
    assert (roof["model_count"], roof["favorited_by"], roof["turned"], roof["pack_model_count"]) == (3, 1, 1, 5)
    assert roof["with_technology"] == 1  #
    # The index's files below it, _img_ previews this tool drew left out.
    assert roof["file_count"] == 3
    assert not pfd.every_model(roof)

    picked = library_db.model_deletion_summary(conn, row["id"], model_ids=list(models.values()))
    assert pfd.every_model(picked)
    # An id from another pack, or none, is not counted.
    other = library_db.model_deletion_summary(conn, row["id"], model_ids=[models["Base.stl"], 999999])
    assert other["model_count"] == 1


def test_the_summary_counts_a_print_recorded_in_the_folder(conn, pack):
    """A print file inside a folder about to go is a print job the next
    print scan forgets, with the links a person confirmed. The pop-up
    counted only the jobs linked to its models."""
    row, dest = pack
    (dest / "Walls/Deep/plate.gcode").write_bytes(b"; generated by PrusaSlicer\n")
    _store(conn, path=str(dest / "Walls/Deep/plate.gcode"))
    _store(conn, path=str(dest / "Walls2/other.gcode"))  # in the pack, beside Walls by name only

    walls = library_db.model_deletion_summary(conn, row["id"], folder="Walls")
    roof = library_db.model_deletion_summary(conn, row["id"], folder="Roof")
    ticked = library_db.model_deletion_summary(conn, row["id"], model_ids=list(_models(conn, row["id"]).values()))
    whole = library_db.pack_deletion_summary(conn, [row["id"]])

    assert (walls["prints_inside"], roof["prints_inside"], ticked["prints_inside"]) == (1, 0, 0)
    assert whole["prints_inside"] == 2


# --- the branches that had no test ---


def _refuse(monkeypatch, name: str, call: str = "lstat"):
    """os.<call> refuses `name`, as a share refuses a file it will not let
    be looked at or removed."""
    real = getattr(os, call)

    def refused(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == name:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, call, refused)


def test_a_file_the_share_will_not_look_at_is_kept_and_said(conn, config, pack, monkeypatch):
    row, dest = pack
    _refuse(monkeypatch, "Base.stl")

    result = _delete(conn, config, row, "Base.stl", "Roof/Left_supported.stl")

    assert result.deleted == ["Roof/Left_supported.stl"]
    [(path, why)] = result.kept
    assert path == "Base.stl" and "permission denied" in why
    monkeypatch.undo()
    assert (dest / "Base.stl").is_file() and "Base.stl" in _models(conn, row["id"])


def test_a_ticked_path_that_is_no_file_now_is_kept(conn, config, pack):
    row, dest = pack
    (dest / "Base.stl").unlink()
    (dest / "Base.stl").mkdir()

    result = _delete(conn, config, row, "Base.stl")

    assert result.deleted == [] and result.kept == [("Base.stl", "it is not a file")]
    assert (dest / "Base.stl").is_dir() and "Base.stl" in _models(conn, row["id"])


def test_a_model_row_whose_path_leaves_the_pack_is_kept(conn, config, pack):
    row, dest = pack
    outside = dest.parent / "outside.stl"
    outside.write_bytes(b"solid outside")
    conn.execute("UPDATE models SET relative_path = '../outside.stl' WHERE pack_id = ? AND relative_path = 'Base.stl'",
                 (row["id"],))
    conn.commit()

    result = _delete(conn, config, row, "../outside.stl")

    assert result.deleted == [] and result.kept == [("../outside.stl", "it is not inside the pack")]
    assert outside.is_file()


def test_a_preview_the_share_will_not_delete_is_said(conn, config, pack, monkeypatch):
    """The model went, its rows with it, and the `_img_` preview the share
    kept was only logged - the page said the file was deleted and nothing
    of the picture left behind, which no row would ever list again. Now it
    is kept and said, by its own name."""
    row, dest = pack
    _refuse(monkeypatch, "Brick.jpg", call="unlink")

    result = _delete(conn, config, row, "Walls/Deep/Down/Brick.stl")

    assert result.deleted == ["Walls/Deep/Down/Brick.stl"]
    [(path, why)] = result.kept
    assert path == "Walls/Deep/Down/_img_/Brick.jpg" and why.startswith("it could not be deleted: ")
    assert result.refused
    monkeypatch.undo()
    assert (dest / "Walls/Deep/Down/_img_/Brick.jpg").is_file()


def test_a_folder_the_share_will_not_look_at_is_not_deleted(conn, config, pack, monkeypatch):
    row, dest = pack
    real = os.lstat

    def refused(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(dest / "Walls/Deep"):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", refused)
    with pytest.raises(pfd.NotDeleted, match="permission denied"):
        pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")
    monkeypatch.undo()
    assert (dest / "Walls/Deep/Down/Brick.stl").is_file()


def test_a_folder_that_is_a_file_now_is_not_deleted(conn, config, pack):
    row, dest = pack
    shutil.rmtree(dest / "Walls/Deep")
    (dest / "Walls/Deep").write_bytes(b"a file where the folder was")

    with pytest.raises(pfd.NotDeleted, match="^This is not a folder.$"):
        pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")
    assert (dest / "Walls/Deep").is_file()


def test_a_folder_gone_from_disk_loses_its_rows(conn, config, pack):
    """Gone since the library read it: absence is proof, and its rows go."""
    row, dest = pack
    shutil.rmtree(dest / "Walls/Deep")

    result = pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert result.problem is None and result.models == 1
    assert not any(path.startswith("Walls/Deep/") for path in _models(conn, row["id"]))
    assert not any(path.startswith("Walls/Deep/") for path in _indexed(conn, row["id"]))


def test_a_locked_folder_is_remembered(conn, config, pack, monkeypatch):
    """What a delete leaves while something holds a file open goes by
    itself: the folder is remembered, for the sweep to take."""
    from omnichest3d import locked_leftovers

    row, dest = pack
    monkeypatch.setattr(deletions, "remove_tree", lambda target, **_: deletions.Removal(locked=[".nfs0001"]))

    result = pfd.delete_folder(conn, config, row, "Walls/Deep", "owner")

    assert result.problem is None and result.models == 1
    assert str(dest / "Walls/Deep") in locked_leftovers._load(config.config_path)
