"""Packs moved or renamed by hand keep their rows (execution/moved_packs.py):
recognised by their model files once their old folder is gone, one to one, in
any library."""

import os
import shutil
import threading
from pathlib import Path

from tests.unit.test_print_archive import _job
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import content_index, moved_packs
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.library_import import ImportTracker, run_library_import
from omnichest3d.execution.print_archive import scan_print_archive
from omnichest3d.execution.reconcile import ReconcileOutcome, _adopted_unit_id, reconcile_library
from omnichest3d.execution.signatures import manifest_hash


def _print_job_at(conn, path: str):
    """The print job of the file at `path`, or None."""
    return conn.execute("SELECT * FROM print_jobs WHERE path = ?", (path,)).fetchone()


def _config(tmp_path, *libraries: str) -> Config:
    paths = [tmp_path / name for name in (libraries or ("stl_lib",))]
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=paths[0],
        other_library_paths=tuple(paths[1:]),
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _pack(library: Path, category: str, name: str, models: dict[str, bytes] | None = None) -> Path:
    pack = library / category / name
    pack.mkdir(parents=True)
    for file_name, data in (models or {f"{name}.stl": b"solid " + name.encode()}).items():
        (pack / file_name).parent.mkdir(parents=True, exist_ok=True)
        (pack / file_name).write_bytes(data)
    return pack


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _row(config, path: Path):
    conn = _conn(config)
    try:
        return library_db.find_pack_by_stl_out_path(conn, str(path))
    finally:
        conn.close()


def _move(old: Path, new: Path) -> Path:
    new.parent.mkdir(parents=True, exist_ok=True)
    old.rename(new)
    return new


def test_a_pack_renamed_and_one_moved_to_another_category_keep_their_rows(tmp_path):
    """Everything that keys on the pack's or its models' ids stays: its
    models, thumbnails, tags, marks, cover and added date. The category
    and the name are the folder's now."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    renamed = _pack(library, "Cat", "Old Name", {"a.stl": b"a" * 10, "parts/b.obj": b"b" * 20, "cover.jpg": b"j"})
    moved = _pack(library, "Cat", "Wanderer")
    reconcile_library(config)
    conn = _conn(config)
    try:
        before = {path: library_db.find_pack_by_stl_out_path(conn, str(path)) for path in (renamed, moved)}
        pack_id = before[renamed]["id"]
        models = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
        library_db.record_thumbnail(conn, models["a.stl"], b"png-bytes")
        user_id = library_db.add_user(conn, "owner", role="admin")
        library_db.add_mark(conn, user_id, "favorite", model_id=models["parts/b.obj"])
        library_db.add_mark(conn, user_id, "wishlist", pack_id=pack_id)
        library_db.add_tag_to_packs(conn, [pack_id], "dragons", user_id=user_id)
        library_db.set_pack_cover(conn, pack_id, "cover.jpg", "admin", "sha1")
    finally:
        conn.close()

    new_name = _move(renamed, library / "Cat" / "New Name")
    other = _move(moved, library / "Other" / "Wanderer")
    result = reconcile_library(config)

    assert sorted(result.moved) == ["Cat/Old Name -> Cat/New Name", "Cat/Wanderer -> Other/Wanderer"]
    assert (result.adopted, result.missing_on_disk, result.moves_unclear) == ([], [], [])
    conn = _conn(config)
    try:
        after = library_db.get_pack(conn, pack_id)
        assert (after["stl_out_path"], after["display_name"], after["category"]) == (str(new_name), "New Name", "Cat")
        assert after["accepted_at"] == before[renamed]["accepted_at"]
        assert {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)} == models
        assert library_db.get_thumbnail_data(conn, models["a.stl"]) == b"png-bytes"
        assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE user_id = ?", (user_id,)).fetchone()[0] == 2
        assert [tag["name"] for tag in library_db.tags_for_pack(conn, pack_id, user_id=user_id)] == ["dragons"]
        assert library_db.get_pack_cover(conn, pack_id)["source"] == "admin"
        wanderer = library_db.get_pack(conn, before[moved]["id"])
        assert (wanderer["stl_out_path"], wanderer["category"]) == (str(other), "Other")
        assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 2
    finally:
        conn.close()


def test_a_pack_whose_previews_were_written_after_it_was_read_is_still_carried(tmp_path):
    """The `_img_` previews are not model files: its stored manifest hash
    no longer matches, its model files do."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Rendered")
    reconcile_library(config)
    pack_id = _row(config, pack)["id"]
    (pack / IMG_FOLDER_NAME).mkdir()
    (pack / IMG_FOLDER_NAME / "Rendered.jpg").write_bytes(b"jpeg")

    reconcile_library(config)
    assert _row(config, pack)["dest_manifest_hash"] != manifest_hash(pack)
    moved_to = _move(pack, library / "Cat" / "Rendered, moved")
    result = reconcile_library(config)

    assert result.moved == ["Cat/Rendered -> Cat/Rendered, moved"]
    assert _row(config, moved_to)["id"] == pack_id


def test_a_whole_category_renamed_carries_every_pack_in_it(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    for name in ("Dragon", "Elf", "Orc"):
        _pack(library, "Fantasy", name)
    reconcile_library(config)
    ids = {name: _row(config, library / "Fantasy" / name)["id"] for name in ("Dragon", "Elf", "Orc")}

    (library / "Fantasy").rename(library / "Fantasy RPG")
    result = reconcile_library(config)

    assert len(result.moved) == 3 and result.adopted == [] and result.missing_on_disk == []
    for name, pack_id in ids.items():
        row = _row(config, library / "Fantasy RPG" / name)
        assert (row["id"], row["category"]) == (pack_id, "Fantasy RPG")


def test_a_copy_is_adopted_as_new_and_the_original_keeps_its_row(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Original")
    reconcile_library(config)
    original = _row(config, pack)

    shutil.copytree(pack, library / "Other" / "Copy")
    result = reconcile_library(config)

    assert result.moved == [] and result.adopted == ["Copy"]
    assert dict(_row(config, pack)) == dict(original)


def test_an_old_folder_that_cannot_be_looked_at_is_not_gone(tmp_path, monkeypatch):
    """Unreadable is not gone: nothing is carried, and the new folder is
    adopted as today."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Hidden")
    reconcile_library(config)
    _move(pack, library / "Other" / "Hidden")
    real_lstat = os.lstat

    def refused(path, *args, **kwargs):
        if str(path) == str(pack):
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(moved_packs.os, "lstat", refused)
    result = reconcile_library(config)

    assert result.moved == [] and result.adopted == ["Hidden"]


def test_a_pack_in_a_library_that_is_not_there_is_not_gone(tmp_path):
    """An unmounted share is an empty folder, where every pack would lstat
    absent: a copy of one of its packs elsewhere is not a move."""
    config = _config(tmp_path, "stl_lib", "Models")
    pack = _pack(tmp_path / "Models", "Cat", "Away")
    reconcile_library(config)
    shutil.copytree(pack, tmp_path / "stl_lib" / "Cat" / "Away")
    pack_id = _row(config, pack)["id"]
    (tmp_path / "Models").rename(tmp_path / "Models-elsewhere")
    (tmp_path / "Models").mkdir()

    result = reconcile_library(config, folder_id=1)

    assert result.moved == [] and result.adopted == ["Away"]
    assert _row(config, pack)["id"] == pack_id


def test_two_identical_packs_one_moved_is_carried(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    same = {"twin.stl": b"same bytes"}
    first = _pack(library, "Cat", "Twin A", same)
    second = _pack(library, "Cat", "Twin B", same)
    reconcile_library(config)
    first_id = _row(config, first)["id"]

    moved_to = _move(first, library / "Other" / "Twin A, moved")
    result = reconcile_library(config)

    assert result.moved == ["Cat/Twin A -> Other/Twin A, moved"]
    assert _row(config, moved_to)["id"] == first_id
    assert _row(config, second) is not None


def test_two_identical_packs_both_moved_pair_by_name(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    same = {"twin.stl": b"same bytes"}
    ids = dict.fromkeys(("Twin A", "Twin B"))
    for name in ids:
        _pack(library, "Cat", name, same)
    reconcile_library(config)
    for name in ids:
        ids[name] = _row(config, library / "Cat" / name)["id"]

    for name in ids:
        _move(library / "Cat" / name, library / "Other" / name)
    result = reconcile_library(config)

    assert sorted(result.moved) == ["Cat/Twin A -> Other/Twin A", "Cat/Twin B -> Other/Twin B"]
    for name, pack_id in ids.items():
        assert _row(config, library / "Other" / name)["id"] == pack_id


def test_two_identical_packs_both_renamed_are_reported_and_carried_neither(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    same = {"twin.stl": b"same bytes"}
    for name in ("Twin A", "Twin B"):
        _pack(library, "Cat", name, same)
    reconcile_library(config)

    _move(library / "Cat" / "Twin A", library / "Cat" / "Left")
    _move(library / "Cat" / "Twin B", library / "Cat" / "Right")
    result = reconcile_library(config)

    assert result.moved == [] and sorted(result.adopted) == ["Left", "Right"]
    assert sorted(result.moves_unclear) == [
        "Cat/Left could be any of: Cat/Twin A, Cat/Twin B",
        "Cat/Right could be any of: Cat/Twin A, Cat/Twin B",
    ]
    assert len(result.missing_on_disk) == 2


def test_a_pack_moved_to_another_library_by_a_copy_and_a_delete_is_carried(tmp_path):
    """In any library, on an exact match."""
    config = _config(tmp_path, "stl_lib", "Models")
    pack = _pack(tmp_path / "stl_lib", "Cat", "Traveller")
    _pack(tmp_path / "stl_lib", "Cat", "Stays")
    reconcile_library(config)
    pack_id = _row(config, pack)["id"]

    shutil.copytree(pack, tmp_path / "Models" / "Cat" / "Traveller")
    shutil.rmtree(pack)
    conn = _conn(config)
    try:
        models = library_folders.folder_at(conn, tmp_path / "Models")
    finally:
        conn.close()
    result = reconcile_library(config, folder_id=models.id)

    assert result.moved == ["stl_lib: Cat/Traveller -> Models: Cat/Traveller"]
    row = _row(config, tmp_path / "Models" / "Cat" / "Traveller")
    assert (row["id"], row["folder_id"]) == (pack_id, models.id)
    assert row["unit_id"] == _adopted_unit_id("Cat/Traveller", models.id)


def test_a_carried_pack_is_not_read_again_and_owes_no_thumbnail(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Indexed", {"a.stl": b"a" * 50, "b.stl": b"b" * 60})
    reconcile_library(config)
    conn = _conn(config)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack))["id"]
        content_index.index_library(config)
        for model in library_db.list_models(conn, pack_id):
            library_db.record_thumbnail(conn, model["id"], b"png")
    finally:
        conn.close()

    _move(pack, library / "Other" / "Indexed")
    result = reconcile_library(config)

    assert result.moved == ["Cat/Indexed -> Other/Indexed"]
    assert (result.index_files_read, result.index_rows_removed) == (0, 0)
    assert content_index.index_library(config).packs_indexed == 0
    conn = _conn(config)
    try:
        assert library_db.get_pack(conn, pack_id)["files_indexed_at"] is not None
        assert len(library_db.pack_files(conn, pack_id)) == 2
        assert library_db.list_models_missing_thumbnails(conn, ("stl",)) == []
    finally:
        conn.close()


def test_a_print_job_recorded_inside_the_pack_follows_it(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Printed")
    _job(pack, "plate.gcode")
    reconcile_library(config)
    scan_print_archive(config)
    conn = _conn(config)
    try:
        job_id = _print_job_at(conn, str(pack / "plate.gcode"))["id"]
    finally:
        conn.close()

    moved_to = _move(pack, library / "Other" / "Printed")
    reconcile_library(config)

    conn = _conn(config)
    try:
        assert _print_job_at(conn, str(moved_to / "plate.gcode"))["id"] == job_id
        assert _print_job_at(conn, str(pack / "plate.gcode")) is None
    finally:
        conn.close()


def test_a_dry_run_carries_nothing_and_says_what_it_would(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Pending")
    reconcile_library(config)
    before = dict(_row(config, pack))

    _move(pack, library / "Cat" / "Pending, renamed")
    result = reconcile_library(config, dry_run=True)

    assert result.moved == ["Cat/Pending -> Cat/Pending, renamed"]
    assert (result.adopted, result.missing_on_disk) == ([], [])
    assert dict(_row(config, pack)) == before


def test_a_new_pack_at_a_carried_pack_s_old_path_is_adopted(tmp_path):
    """An adopted row's unit_id is derived from its path, and goes with
    it: kept, the old path's id would refuse the next pack there."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Taken")
    reconcile_library(config)
    _move(pack, library / "Cat" / "Taken, kept")
    reconcile_library(config)

    _pack(library, "Cat", "Taken", {"other.stl": b"different"})
    result = reconcile_library(config)

    assert result.conflicts == [] and result.adopted == ["Taken"]


def test_a_folder_set_aside_is_finished_after_the_walk(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    _pack(library, "Cat", "Stays")
    pack = _pack(library, "Cat", "Moves")
    reconcile_library(config)
    _move(pack, library / "Cat" / "A Moved")
    calls = []

    class Progress:
        def scan_started(self):
            pass

        def scan_finished(self, total):
            pass

        def unit_started(self, index, total, name):
            calls.append(("started", index, name))

        def unit_finished(self, index, total, name, seconds, outcome):
            calls.append(("finished", index, name, outcome))

    reconcile_library(config, on_progress=Progress())

    assert calls == [
        ("started", 0, "A Moved"),
        ("started", 0, "Stays"),
        ("finished", 0, "Stays", ReconcileOutcome.UNCHANGED.value),
        ("started", 1, "A Moved"),
        ("finished", 1, "A Moved", ReconcileOutcome.MOVED.value),
    ]


def test_a_cancelled_pass_leaves_the_folders_set_aside_for_the_next(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Moves")
    _pack(library, "Cat", "Stays")
    reconcile_library(config)
    moved_to = _move(pack, library / "Cat" / "A Moved")
    cancel = threading.Event()

    class StopAtTheEnd:
        def scan_started(self):
            pass

        def scan_finished(self, total):
            pass

        def unit_started(self, index, total, name):
            pass

        def unit_finished(self, index, total, name, seconds, outcome):
            cancel.set()

    first = reconcile_library(config, on_progress=StopAtTheEnd(), cancel=cancel)

    assert (first.moved, first.adopted) == ([], [])
    assert _row(config, moved_to) is None
    assert reconcile_library(config).moved == ["Cat/Moves -> Cat/A Moved"]


def test_an_import_s_discovery_says_what_it_carried(tmp_path, monkeypatch):
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Imported")

    def start_thumbnails():
        return import_mod.THUMBNAILS_STARTED

    run_library_import(config, ImportTracker(), start_thumbnails=start_thumbnails)
    _move(pack, library / "Cat" / "Imported, renamed")
    run_library_import(config, ImportTracker(), start_thumbnails=start_thumbnails)

    conn = _conn(config)
    try:
        stages = {s.key: s for s in import_mod.stages_from_json(library_db.latest_import(conn)["stages"])}
    finally:
        conn.close()
    assert stages["discover"].lines[0] == "Found 1 pack folder: 1 moved by hand."
    assert stages["discover"].lines[1] == "1 moved by hand and carried: Cat/Imported -> Cat/Imported, renamed"
    assert stages["index"].lines[0] == "Every pack was indexed already: nothing to read."


def test_a_move_inside_one_of_several_libraries_names_the_library_once(tmp_path):
    config = _config(tmp_path, "stl_lib", "Models")
    pack = _pack(tmp_path / "Models", "Cat", "Before")
    _pack(tmp_path / "stl_lib", "Cat", "Elsewhere")
    reconcile_library(config)

    _move(pack, tmp_path / "Models" / "Cat" / "After")

    assert reconcile_library(config).moved == ["Models: Cat/Before -> Cat/After"]


# --- Near matches, and files moved inside a pack ---


def _models_of(count: int, prefix: str = "part") -> dict[str, bytes]:
    return {f"{prefix} {index:02d}.stl": b"m" * (100 + index) for index in range(count)}


def _model_ids(config, pack_id: int) -> dict[str, int]:
    conn = _conn(config)
    try:
        return {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
    finally:
        conn.close()


def test_a_pack_moved_with_a_file_added_and_one_deleted_is_carried(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Changed", _models_of(10))
    reconcile_library(config)
    pack_id = _row(config, pack)["id"]
    before = _model_ids(config, pack_id)
    conn = _conn(config)
    try:
        library_db.record_thumbnail(conn, before["part 01.stl"], b"png")
    finally:
        conn.close()

    moved_to = _move(pack, library / "Other" / "Changed, tidied")
    (moved_to / "part 09.stl").unlink()
    (moved_to / "extra.stl").write_bytes(b"new model")
    result = reconcile_library(config)

    assert result.moved == ["Cat/Changed -> Other/Changed, tidied, 9 of 10 model files the same"]
    assert (result.adopted, result.resynced, result.missing_on_disk) == ([], [], [])
    assert (result.models_added, result.models_removed) == (1, 1)
    after = _model_ids(config, pack_id)
    assert {path: after[path] for path in before if path != "part 09.stl"} == {
        path: model_id for path, model_id in before.items() if path != "part 09.stl"
    }
    assert "extra.stl" in after and "part 09.stl" not in after
    conn = _conn(config)
    try:
        assert library_db.get_thumbnail_data(conn, before["part 01.stl"]) == b"png"
    finally:
        conn.close()


def test_a_flattened_wrapper_folder_keeps_every_model_s_row_and_thumbnail(tmp_path):
    """The cleanup component's measured case (execution/cleanup.py): a
    wrapper folder flattened by hand used to cost every model in it its
    row and its thumbnail. And the index reads none of them again."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Wrapped", {f"Wrapped/{name}": data for name, data in _models_of(5).items()})
    reconcile_library(config)
    content_index.index_library(config)
    pack_id = _row(config, pack)["id"]
    before = _model_ids(config, pack_id)
    conn = _conn(config)
    try:
        for model_id in before.values():
            library_db.record_thumbnail(conn, model_id, b"png")
    finally:
        conn.close()

    for child in (pack / "Wrapped").iterdir():
        child.rename(pack / child.name)
    (pack / "Wrapped").rmdir()
    result = reconcile_library(config)

    assert result.resynced == ["Wrapped"] and result.models_moved == 5
    assert (result.models_added, result.models_removed) == (0, 0)
    assert _model_ids(config, pack_id) == {path.removeprefix("Wrapped/"): model_id for path, model_id in before.items()}
    assert (result.index_files_read, result.index_rows_moved, result.index_rows_removed) == (0, 5, 0)
    conn = _conn(config)
    try:
        assert all(library_db.get_thumbnail_data(conn, model_id) == b"png" for model_id in before.values())
        assert {f.relative_path for f in library_db.pack_files(conn, pack_id)} == set(_models_of(5))
        found, _total = library_db.search_packs(conn, model_terms=["%part 03.stl"])
    finally:
        conn.close()
    assert [row["id"] for row in found] == [pack_id]


def test_a_pack_moved_and_flattened_is_carried_and_keeps_its_models(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Nested", {f"inner/{name}": data for name, data in _models_of(6).items()})
    reconcile_library(config)
    pack_id = _row(config, pack)["id"]
    before = _model_ids(config, pack_id)

    moved_to = _move(pack, library / "Other" / "Nested")
    for child in (moved_to / "inner").iterdir():
        child.rename(moved_to / child.name)
    result = reconcile_library(config)

    assert result.moved == ["Cat/Nested -> Other/Nested, 6 of 6 model files the same"]
    assert result.models_moved == 6
    assert sorted(_model_ids(config, pack_id).values()) == sorted(before.values())


def test_a_pack_under_the_threshold_is_adopted_and_said(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Halved", _models_of(10))
    reconcile_library(config)

    moved_to = _move(pack, library / "Other" / "Halved")
    for index in range(4):
        (moved_to / f"part {index:02d}.stl").unlink()
    result = reconcile_library(config)

    assert result.moved == [] and result.adopted == ["Halved"]
    assert result.moves_unclear == [
        "Other/Halved is near Cat/Halved (6 of 10 model files the same), under the 80% a move needs"
    ]
    assert len(result.missing_on_disk) == 1


def test_a_folder_near_two_gone_packs_is_adopted_and_said(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    shared = _models_of(9)
    _pack(library, "Cat", "First", {**shared, "first.stl": b"one"})
    _pack(library, "Cat", "Second", {**shared, "second.stl": b"two!"})
    reconcile_library(config)

    shutil.rmtree(library / "Cat" / "First")
    shutil.rmtree(library / "Cat" / "Second")
    _pack(library, "Other", "Which", shared)
    result = reconcile_library(config)

    assert result.moved == [] and result.adopted == ["Which"]
    assert result.moves_unclear == [
        "Other/Which could be any of: Cat/First (9 of 10 model files the same), "
        "Cat/Second (9 of 10 model files the same)"
    ]


def test_two_folders_near_one_gone_pack_are_adopted_and_said(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Split", _models_of(10))
    reconcile_library(config)

    shutil.copytree(pack, library / "Other" / "Left")
    _move(pack, library / "Other" / "Right")
    (library / "Other" / "Left" / "part 00.stl").unlink()
    (library / "Other" / "Right" / "part 01.stl").unlink()
    result = reconcile_library(config)

    assert result.moved == [] and sorted(result.adopted) == ["Left", "Right"]
    assert sorted(result.moves_unclear) == [
        "Other/Left could be Cat/Split (9 of 10 model files the same), as could Other/Right",
        "Other/Right could be Cat/Split (9 of 10 model files the same), as could Other/Left",
    ]


def test_a_pack_merged_into_a_much_larger_folder_is_not_carried_there(tmp_path):
    """Counted against the larger pack: 5 of a gone pack's 5 models in a
    folder of 25 is a fifth of that folder."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Small", _models_of(5))
    reconcile_library(config)

    shutil.rmtree(pack)
    _pack(library, "Cat", "Big", {**_models_of(5), **_models_of(20, prefix="other")})
    result = reconcile_library(config)

    assert result.moved == [] and result.adopted == ["Big"] and result.moves_unclear == []


def test_a_pack_moved_and_changed_to_another_library_is_a_new_pack_there(tmp_path):
    """Across libraries, an exact match only."""
    config = _config(tmp_path, "stl_lib", "Models")
    pack = _pack(tmp_path / "stl_lib", "Cat", "Traveller", _models_of(10))
    _pack(tmp_path / "stl_lib", "Cat", "Stays")
    reconcile_library(config)

    shutil.copytree(pack, tmp_path / "Models" / "Cat" / "Traveller")
    shutil.rmtree(pack)
    (tmp_path / "Models" / "Cat" / "Traveller" / "extra.stl").write_bytes(b"added on the way")
    result = reconcile_library(config)

    assert result.moved == [] and result.adopted == ["Traveller"]
    assert len(result.missing_on_disk) == 1


def test_two_files_of_one_name_and_size_one_moved_is_no_guess(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Pairs", {"left/part.stl": b"same", "right/part.stl": b"same", "base.stl": b"b"})
    reconcile_library(config)
    pack_id = _row(config, pack)["id"]
    before = _model_ids(config, pack_id)

    (pack / "middle").mkdir()
    (pack / "left" / "part.stl").rename(pack / "middle" / "part.stl")
    result = reconcile_library(config)

    assert result.models_moved == 0 and (result.models_added, result.models_removed) == (1, 1)
    after = _model_ids(config, pack_id)
    assert after["right/part.stl"] == before["right/part.stl"]
    assert after["middle/part.stl"] not in before.values()


def test_a_dry_run_says_what_it_would_carry_near_and_writes_nothing(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    pack = _pack(library, "Cat", "Pending", _models_of(10))
    reconcile_library(config)
    before = dict(_row(config, pack))

    moved_to = _move(pack, library / "Other" / "Pending")
    (moved_to / "extra.stl").write_bytes(b"new")
    result = reconcile_library(config, dry_run=True)

    assert result.moved == ["Cat/Pending -> Other/Pending, 10 of 11 model files the same"]
    assert result.models_added == 1 and result.adopted == []
    assert dict(_row(config, pack)) == before


def test_moved_inside_pairs_only_what_is_one_file_on_each_side():
    before = {"a/x.stl": 5, "b/y.stl": 7, "c/y.stl": 7, "d/z.stl": 9}
    after = {"x.stl": 5, "e/y.stl": 7, "c/y.stl": 7, "d/z.stl": 9}

    assert moved_packs.moved_inside(before, after, ["a/x.stl", "b/y.stl"], ["x.stl", "e/y.stl"]) == [
        ("a/x.stl", "x.stl")
    ]


def test_an_import_s_discovery_says_how_many_models_moved_inside_their_pack(tmp_path, monkeypatch):
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
    config = _config(tmp_path)
    inner = {f"inner/{name}": data for name, data in _models_of(3).items()}
    pack = _pack(tmp_path / "stl_lib", "Cat", "Wrapped", inner)

    def start_thumbnails():
        return import_mod.THUMBNAILS_STARTED

    run_library_import(config, ImportTracker(), start_thumbnails=start_thumbnails)
    for child in (pack / "inner").iterdir():
        child.rename(pack / child.name)
    run_library_import(config, ImportTracker(), start_thumbnails=start_thumbnails)

    conn = _conn(config)
    try:
        stages = {s.key: s for s in import_mod.stages_from_json(library_db.latest_import(conn)["stages"])}
    finally:
        conn.close()
    assert stages["discover"].lines[:2] == (
        "Found 1 pack folder: 1 changed (read again).",
        "3 model file(s) moved inside their pack kept their rows.",
    )


# --- folders moved out of a pack by hand ---

import pytest  # noqa: E402

PROPS = {
    "Sword/sword.stl": b"solid sword" * 3,
    "Sword/parts/hilt.stl": b"solid hilt" * 5,
    "Shield/shield.stl": b"solid shield" * 7,
    "cover.jpg": b"\xff\xd8\xff\xe0 props",
}


def _props_with_what_a_person_did(config, library):
    """Cosplay/Props, read and indexed, with another pack recorded after it
    - so an id freed by a delete is not handed straight back, which would
    read as the rows being carried - and on its `sword.stl` everything a
    person sets: a thumbnail, a mark, a printed status and a turn; on the
    pack a tag an admin put there, which a viewer hid."""
    host = _pack(library, "Cosplay", "Props", PROPS)
    _pack(library, "Misc", "Other", {"a.stl": b"other a", "b.stl": b"other b", "c.stl": b"other c"})
    reconcile_library(config)
    content_index.index_library(config)
    conn = _conn(config)
    try:
        host_id = library_db.find_pack_by_stl_out_path(conn, str(host))["id"]
        models = _model_ids(config, host_id)
        sword = models["Sword/sword.stl"]
        library_db.record_thumbnail(conn, sword, b"png")
        admin = library_db.add_user(conn, "owner", "admin")
        viewer = library_db.add_user(conn, "viewer", "viewer")
        library_db.add_mark(conn, viewer, "favorite", model_id=sword)
        library_db.set_model_printed_status(conn, sword, "successful")
        library_db.set_model_orientation(conn, sword, "1,0,0,0,0,-1,0,1,0")
        tag, _ = library_db.add_tag_to_packs(conn, [host_id], "cosplay", user_id=admin)
        library_db.hide_tag_for_user(conn, viewer, [host_id], tag)
        tagged_at = conn.execute("SELECT created_at FROM pack_tags WHERE pack_id = ?", (host_id,)).fetchone()[0]
    finally:
        conn.close()
    return host, host_id, models, {"admin": admin, "viewer": viewer, "tag": tag, "tagged_at": tagged_at}


@pytest.mark.parametrize("category", ["Armory", "Zoo"])
def test_a_folder_moved_out_of_a_pack_by_hand_keeps_its_models(tmp_path, category):
    """Each model keeps its id and with it everything a person set on it;
    the new pack keeps the pack's tags, each as it was put there; the
    index is not read again. Wherever the walk finds the folder - before
    the pack it left or after it."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, person = _props_with_what_a_person_did(config, library)
    sword = models["Sword/sword.stl"]

    moved = _move(host / "Sword", library / category / "Sword")
    result = reconcile_library(config)

    assert result.folders_carried == [f"Cosplay/Props/Sword -> {category}/Sword"]
    assert (result.adopted, result.missing_on_disk, result.moves_unclear) == ([], [], [])
    assert (result.index_files_read, result.models_removed) == (0, 0)
    conn = _conn(config)
    try:
        new = library_db.find_pack_by_stl_out_path(conn, str(moved))
        assert new["kind"] == "split" and new["category"] == category
        assert _model_ids(config, new["id"]) == {
            "sword.stl": sword, "parts/hilt.stl": models["Sword/parts/hilt.stl"]
        }
        assert set(_model_ids(config, host_id)) == {"Shield/shield.stl"}
        assert library_db.get_thumbnail_data(conn, sword) == b"png"
        row = conn.execute("SELECT printed_status, orientation FROM models WHERE id = ?", (sword,)).fetchone()
        assert tuple(row) == ("successful", "1,0,0,0,0,-1,0,1,0")
        assert conn.execute("SELECT kind FROM user_marks WHERE model_id = ?", (sword,)).fetchone()[0] == "favorite"
        tags = conn.execute("SELECT tag_id, created_by, created_at FROM pack_tags WHERE pack_id = ?", (new["id"],))
        assert [tuple(t) for t in tags] == [(person["tag"], person["admin"], person["tagged_at"])]
        hidden = conn.execute("SELECT user_id FROM pack_tag_hidden WHERE pack_id = ?", (new["id"],)).fetchall()
        assert [h[0] for h in hidden] == [person["viewer"]]
        assert sorted(f.relative_path for f in library_db.pack_files(conn, new["id"])) == [
            "parts/hilt.stl", "sword.stl"
        ]
        assert not any(f.relative_path.startswith("Sword/") for f in library_db.pack_files(conn, host_id))
        assert new["files_indexed_at"] is not None
    finally:
        conn.close()
    assert reconcile_library(config).folders_carried == []


def test_a_dry_run_says_what_it_would_carry_out_and_writes_nothing(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _props_with_what_a_person_did(config, library)
    moved = _move(host / "Sword", library / "Guns" / "Sword")

    result = reconcile_library(config, dry_run=True)

    assert result.folders_carried == ["Cosplay/Props/Sword -> Guns/Sword"]
    assert (result.adopted, result.models_removed) == ([], 0)
    assert _row(config, moved) is None
    assert _model_ids(config, host_id) == models


def test_a_folder_moved_out_and_changed_on_the_way_is_adopted_and_said(tmp_path):
    """Exact, or not at all: one file fewer is a new pack, as before - and
    the reading says what it was near."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host = _pack(library, "Cosplay", "Props", {
        "Sword/a.stl": b"solid a", "Sword/b.stl": b"solid bb", "Sword/c.stl": b"solid ccc", "Shield/s.stl": b"s",
    })
    reconcile_library(config)
    moved = _move(host / "Sword", library / "Guns" / "Sword")
    (moved / "c.stl").unlink()

    result = reconcile_library(config)

    assert result.folders_carried == [] and result.adopted == ["Sword"]
    assert result.moves_unclear == [
        "Guns/Sword is near Cosplay/Props/Sword, a folder missing from its pack (2 of 3 model files the same): "
        "one moved out of a pack is carried only when all are the same"
    ]


def test_a_folder_copied_out_of_a_pack_is_a_new_pack_and_the_pack_keeps_its_own(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _props_with_what_a_person_did(config, library)
    copy = library / "Guns" / "Sword"
    shutil.copytree(host / "Sword", copy)

    result = reconcile_library(config)

    assert result.folders_carried == [] and result.adopted == ["Sword"]
    assert _model_ids(config, host_id) == models


def test_a_folder_moved_out_twice_over_is_adopted_twice_and_said(tmp_path):
    """Moved out and copied on the way: two new folders alike, one folder
    gone - which one moved is a guess, and none is made."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _props_with_what_a_person_did(config, library)
    shutil.copytree(host / "Sword", library / "Blades" / "Sword")
    _move(host / "Sword", library / "Guns" / "Sword")

    result = reconcile_library(config)

    assert result.folders_carried == [] and sorted(result.adopted) == ["Sword", "Sword"]
    assert sorted(result.moves_unclear) == [
        "Blades/Sword could be any of: Cosplay/Props/Sword",
        "Guns/Sword could be any of: Cosplay/Props/Sword",
    ]


def test_two_folders_moved_out_of_one_pack_are_each_carried_and_say_so_at_an_import(tmp_path, monkeypatch):
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host = _pack(library, "Cosplay", "Props", PROPS)

    def start_thumbnails():
        return import_mod.THUMBNAILS_STARTED

    run_library_import(config, ImportTracker(), start_thumbnails=start_thumbnails)
    _move(host / "Sword", library / "Guns" / "Sword")
    _move(host / "Shield", library / "Armor" / "Shield")
    run_library_import(config, ImportTracker(), start_thumbnails=start_thumbnails)

    conn = _conn(config)
    try:
        stages = {s.key: s for s in import_mod.stages_from_json(library_db.latest_import(conn)["stages"])}
        host_row = library_db.find_pack_by_stl_out_path(conn, str(host))
        assert library_db.list_models(conn, host_row["id"]) == []
    finally:
        conn.close()
    assert stages["discover"].lines[0] == "Found 3 pack folders: 2 moved out of a pack by hand, 1 unchanged."
    assert stages["discover"].lines[1] == (
        "2 moved out of a pack by hand and carried: Cosplay/Props/Shield -> Armor/Shield; "
        "Cosplay/Props/Sword -> Guns/Sword"
    )


# --- folders moved into another pack, and out of one from any depth ---


def _with_rack(config, library):
    """Props as the helper makes it, and a pack in a category the walk
    reads before Cosplay - so a folder moved there is found before the
    pack it left is read, as well as after."""
    host, host_id, models, person = _props_with_what_a_person_did(config, library)
    _pack(library, "Armory", "Rack", {"rack.stl": b"solid rack"})
    reconcile_library(config)
    content_index.index_library(config)
    return host, host_id, models, person


def _kept_everything(config, sword):
    conn = _conn(config)
    try:
        assert library_db.get_thumbnail_data(conn, sword) == b"png"
        row = conn.execute("SELECT printed_status, orientation FROM models WHERE id = ?", (sword,)).fetchone()
        assert tuple(row) == ("successful", "1,0,0,0,0,-1,0,1,0")
        assert conn.execute("SELECT kind FROM user_marks WHERE model_id = ?", (sword,)).fetchone()[0] == "favorite"
    finally:
        conn.close()


@pytest.mark.parametrize(("category", "name"), [("Misc", "Other"), ("Armory", "Rack")])
def test_a_folder_moved_by_hand_into_another_pack_keeps_its_models(tmp_path, category, name):
    """Cosplay/Props/Sword moved by hand into Misc/Other. Its rows were
    deleted with the host's resync and made again in Other's - new ids, the
    thumbnail, mark, printed status and turn gone
    - and the reading said nothing. Read after the pack it left, and
    before it."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _with_rack(config, library)
    sword = models["Sword/sword.stl"]
    target = _row(config, library / category / name)

    _move(host / "Sword", library / category / name / "Sword")
    result = reconcile_library(config)

    assert result.folders_carried_in == [f"Cosplay/Props/Sword -> {category}/{name}/Sword"]
    assert (result.adopted, result.moves_unclear, result.folders_carried) == ([], [], [])
    assert (result.models_added, result.models_removed) == (0, 0)
    ids = _model_ids(config, target["id"])
    assert ids["Sword/sword.stl"] == sword and ids["Sword/parts/hilt.stl"] == models["Sword/parts/hilt.stl"]
    assert set(_model_ids(config, host_id)) == {"Shield/shield.stl"}
    _kept_everything(config, sword)
    conn = _conn(config)
    try:
        indexed = {f.relative_path for f in library_db.pack_files(conn, target["id"])}
        assert {"Sword/sword.stl", "Sword/parts/hilt.stl"} <= indexed
        assert not any(f.relative_path.startswith("Sword/") for f in library_db.pack_files(conn, host_id))
        assert not conn.execute("SELECT 1 FROM pack_tags WHERE pack_id = ?", (target["id"],)).fetchone()
    finally:
        conn.close()
    again = reconcile_library(config)
    assert (again.folders_carried_in, again.models_added, again.models_removed) == ([], 0, 0)


def test_a_folder_moved_into_a_folder_made_for_it_in_another_pack_is_carried(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _with_rack(config, library)

    _move(host / "Sword", library / "Misc" / "Other" / "Weapons" / "Blades" / "Sword")
    result = reconcile_library(config)

    assert result.folders_carried_in == ["Cosplay/Props/Sword -> Misc/Other/Weapons/Blades/Sword"]
    other = _row(config, library / "Misc" / "Other")
    assert _model_ids(config, other["id"])["Weapons/Blades/Sword/sword.stl"] == models["Sword/sword.stl"]


def test_a_folder_moved_out_of_a_pack_from_any_depth_keeps_its_models(tmp_path):
    """Folders of a pack which become packs of their own - from anywhere
    inside the pack, not only its top level."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _props_with_what_a_person_did(config, library)

    moved = _move(host / "Sword" / "parts", library / "Armory" / "parts")
    result = reconcile_library(config)

    assert result.folders_carried == ["Cosplay/Props/Sword/parts -> Armory/parts"]
    assert (result.adopted, result.models_removed, result.folders_carried_in) == ([], 0, [])
    new = _row(config, moved)
    assert _model_ids(config, new["id"]) == {"hilt.stl": models["Sword/parts/hilt.stl"]}
    assert set(_model_ids(config, host_id)) == {"Sword/sword.stl", "Shield/shield.stl"}


def test_a_folder_deleted_from_a_pack_still_loses_its_rows_once_the_walk_is_whole(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, _models, _person = _props_with_what_a_person_did(config, library)

    for path in sorted((host / "Sword").rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (host / "Sword").rmdir()
    result = reconcile_library(config)

    assert result.models_removed == 2 and result.folders_carried_in == []
    assert set(_model_ids(config, host_id)) == {"Shield/shield.stl"}


def test_a_folder_the_rows_refuse_to_carry_is_said_and_read_as_new(tmp_path, monkeypatch):
    """FolderInFinder.carry_in's PackConflictError branch - the rows
    refuse the move, the reading says *was not carried* and reads the
    folder as new rows rather than losing it."""
    from omnichest3d import library_db as library_db_mod

    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _with_rack(config, library)

    def refuse(*_args, **_kwargs):
        raise library_db_mod.PackConflictError("a row already sits where it would go")

    monkeypatch.setattr(library_db_mod, "move_folder_into", refuse)
    _move(host / "Sword", library / "Misc" / "Other" / "Sword")
    result = reconcile_library(config)

    assert result.folders_carried_in == []
    assert any("Other/Sword was not carried: a row already sits where it would go" in u for u in result.moves_unclear)
    other = _row(config, library / "Misc" / "Other")
    assert "Sword/sword.stl" in _model_ids(config, other["id"])
    assert _model_ids(config, other["id"])["Sword/sword.stl"] != models["Sword/sword.stl"]


def test_a_folder_moved_into_a_pack_that_could_be_two_is_said_and_not_carried(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    twin = {"Sword/sword.stl": b"solid twin" * 4}
    a = _pack(library, "Cosplay", "A", {**twin, "a.stl": b"solid a"})
    b = _pack(library, "Cosplay", "B", {**twin, "b.stl": b"solid b"})
    _pack(library, "Misc", "Other", {"o.stl": b"solid o"})
    reconcile_library(config)
    content_index.index_library(config)

    _move(a / "Sword", library / "Misc" / "Other" / "Sword")
    for path in (b / "Sword" / "sword.stl", b / "Sword"):
        path.unlink() if path.is_file() else path.rmdir()
    result = reconcile_library(config)

    assert result.folders_carried_in == []
    assert any("Other/Sword could be any of" in line for line in result.moves_unclear)
    assert result.models_added == 1 and result.models_removed == 2


def test_a_dry_run_says_what_it_would_carry_in_and_writes_nothing(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _props_with_what_a_person_did(config, library)
    _move(host / "Sword", library / "Misc" / "Other" / "Sword")

    result = reconcile_library(config, dry_run=True)

    assert result.folders_carried_in == ["Cosplay/Props/Sword -> Misc/Other/Sword"]
    assert (result.models_added, result.models_removed) == (0, 0)
    assert _model_ids(config, host_id) == models


def test_a_folder_that_cannot_be_looked_at_is_not_carried_out(tmp_path, monkeypatch):
    """Absent is the only gone. A folder of a pack the share will not let
    be looked at may be there still, so a new pack with its files is a
    copy, adopted, and the pack keeps its rows - as the whole-pack search
    treats a pack folder it cannot look at."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    host, host_id, models, _person = _props_with_what_a_person_did(config, library)
    moved = _move(host / "Sword", library / "Armory" / "Sword")
    real = moved_packs.os.lstat

    def refused(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(host / "Sword"):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(moved_packs.os, "lstat", refused)
    result = reconcile_library(config)
    monkeypatch.undo()

    assert result.folders_carried == []
    assert result.adopted == ["Sword"]
    new = _row(config, moved)
    assert new is not None and models["Sword/sword.stl"] not in _model_ids(config, new["id"]).values()


# --- out of a hidden category ---


def _hide(config, *categories):
    conn = _conn(config)
    for name in categories:
        library_db.set_category_hidden(conn, name, hidden=True)
    conn.close()


def _seen(config) -> tuple[dict[str, int], list[str], list[str]]:
    """Each pack's own mark, the packs a viewer sees, and the hidden
    categories."""
    conn = _conn(config)
    try:
        packs = library_db.list_packs(conn)
        return (
            {f"{p['category']}/{p['display_name']}": p["hidden"] for p in packs},
            [p["display_name"] for p in packs if library_db.get_visible_pack(conn, p["id"], include_hidden=False)],
            library_db.list_hidden_categories(conn),
        )
    finally:
        conn.close()


def test_a_hidden_category_s_folder_renamed_whole_is_a_hidden_category(tmp_path):
    """By hand on the share, or read against a copy of the database from
    before its rename: what comes next into it is hidden too, and showing
    it shows its packs."""
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    for name in ("Nude", "Lace"):
        _pack(library, "Adult", name)
    _pack(library, "Fantasy", "Dragon")
    reconcile_library(config)
    _hide(config, "Adult")

    (library / "Adult").rename(library / "Mature")
    reconcile_library(config)

    assert _seen(config) == ({"Mature/Lace": 0, "Mature/Nude": 0, "Fantasy/Dragon": 0}, ["Dragon"], ["Mature"])


def test_one_pack_moved_out_of_a_hidden_category_by_hand_stays_hidden_alone(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    nude = _pack(library, "Adult", "Nude")
    lace = _pack(library, "Adult", "Lace")
    _pack(library, "Fantasy", "Dragon")
    reconcile_library(config)
    _hide(config, "Adult")

    _move(nude, library / "Fantasy" / "Nude")
    # `_UNSORTED` takes every later import without a category, so one
    # pack there does not hide it.
    _move(lace, library / "_UNSORTED" / "Lace")
    reconcile_library(config)

    assert _seen(config) == (
        {"Fantasy/Dragon": 0, "Fantasy/Nude": 1, "_UNSORTED/Lace": 1}, ["Dragon"], ["Adult"]
    )


def test_two_hidden_categories_put_in_one_folder_by_hand_keep_their_packs_hidden(tmp_path):
    config = _config(tmp_path)
    library = tmp_path / "stl_lib"
    nude = _pack(library, "Adult", "Nude")
    gift = _pack(library, "Surprises", "Gift")
    reconcile_library(config)
    _hide(config, "Adult", "Surprises")

    _move(nude, library / "Mixed" / "Nude")
    _move(gift, library / "Mixed" / "Gift")
    reconcile_library(config)

    assert _seen(config) == ({"Mixed/Gift": 1, "Mixed/Nude": 1}, [], ["Adult", "Surprises"])
