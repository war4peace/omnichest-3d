"""Each library walked and imported on its own: reconcile, the index, cleanup, the
print archive and the thumbnail previews per library; an absent library never read
as an emptied one; the vendor-logo rule and a pack kept in two libraries; one
import per library, one at a time; the intake gate naming the library; and the
library lock's scope."""

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_covers import _jpeg
from tests.unit.test_print_archive import _job
from tests.unit.test_webui_import import _csrf, _login_as_admin, _wait
from tests.unit.mac_files import finder_state
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.cleanup import cleanup_library
from omnichest3d.execution.content_index import index_library
from omnichest3d.execution.library_import import ImportTracker, intake_refusal, run_library_import
from omnichest3d.execution.print_archive import scan_print_archive
from omnichest3d.execution.reconcile import _adopted_unit_id, reconcile_library
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app
from omnichest3d.webui.library_lock import LibraryLock
from tests.said import said_by


def _config(tmp_path, *libraries: str) -> Config:
    paths = [tmp_path / name for name in (libraries or ("stl_lib", "Models"))]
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
        (pack / file_name).write_bytes(data)
    return pack


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _packs(config) -> dict[str, tuple[str, int]]:
    conn = _conn(config)
    try:
        return {row["stl_out_path"]: (row["unit_id"], row["folder_id"]) for row in library_db.list_packs(conn)}
    finally:
        conn.close()


def _unmount(library: Path) -> None:
    """What an unmounted share looks like: its mount point, empty."""
    library.rename(library.with_name(library.name + "-elsewhere"))
    library.mkdir()


# --- reconcile ---


def test_the_same_pack_path_in_two_libraries_is_adopted_twice_under_two_ids(tmp_path):
    config = _config(tmp_path)
    first = _pack(tmp_path / "stl_lib", "Music", "Slash")
    second = _pack(tmp_path / "Models", "Music", "Slash")

    result = reconcile_library(config)

    assert sorted(result.adopted) == ["Slash", "Slash"] and result.conflicts == []
    assert _packs(config) == {
        str(first): (_adopted_unit_id("Music/Slash", 1), 1),
        str(second): (_adopted_unit_id("Music/Slash", 2), 2),
    }


def test_an_unavailable_library_is_not_walked_and_none_of_its_packs_is_missing(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "Here")
    _pack(tmp_path / "Models", "Cat", "There")
    reconcile_library(config)
    _unmount(tmp_path / "Models")

    result = reconcile_library(config)

    assert result.missing_on_disk == []
    assert len(result.unavailable) == 1 and result.unavailable[0].startswith("Models:")
    assert "the library holds 1 pack. " in result.unavailable[0]
    assert len(_packs(config)) == 2  # reported, never deleted - and not even reported
    conn = _conn(config)
    try:
        assert library_folders.folder(conn, 2).unavailable_since is not None
    finally:
        conn.close()


def test_a_pack_gone_from_an_available_library_is_still_reported(tmp_path):
    config = _config(tmp_path)
    gone = _pack(tmp_path / "Models", "Cat", "Gone")
    reconcile_library(config)
    (gone / "Gone.stl").unlink()
    gone.rmdir()

    result = reconcile_library(config)

    assert result.unavailable == [] and len(result.missing_on_disk) == 1


def test_one_library_can_be_reconciled_alone(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "First")
    _pack(tmp_path / "Models", "Cat", "Second")

    result = reconcile_library(config, folder_id=2)

    assert result.adopted == ["Second"]


# --- the vendor-logo rule, and a pack kept in two libraries ---


def test_a_pack_kept_in_two_libraries_keeps_its_cover(tmp_path):
    """Two packs with the same models are one pack in two places: the
    picture they share is theirs, not a vendor's logo."""
    config = _config(tmp_path)
    cover = _jpeg(tmp_path / "cover.jpg").read_bytes()
    for library in ("stl_lib", "Models"):
        pack = _pack(tmp_path / library, "Animals", "Boat Trailer", {"wheel.stl": b"solid wheel"})
        (pack / "cover.jpg").write_bytes(cover)

    result = reconcile_library(config)

    assert result.covers_swept == 0
    conn = _conn(config)
    try:
        assert conn.execute("SELECT COUNT(*) FROM pack_covers").fetchone()[0] == 2
    finally:
        conn.close()


def test_two_different_packs_sharing_a_picture_still_lose_it(tmp_path):
    config = _config(tmp_path)
    logo = _jpeg(tmp_path / "logo.jpg").read_bytes()
    for library, name in (("stl_lib", "One"), ("Models", "Two")):
        (_pack(tmp_path / library, "Cat", name) / "logo.jpg").write_bytes(logo)

    result = reconcile_library(config)

    assert result.covers_swept == 2


def test_a_library_walked_alone_sweeps_a_logo_another_library_already_has(tmp_path):
    """Walked alone, the second library cannot see the first's candidates:
    the sweep over the rows already written is what catches the logo."""
    config = _config(tmp_path)
    logo = _jpeg(tmp_path / "logo.jpg").read_bytes()
    (_pack(tmp_path / "stl_lib", "Cat", "One") / "logo.jpg").write_bytes(logo)
    reconcile_library(config, folder_id=1)
    (_pack(tmp_path / "Models", "Cat", "Two") / "logo.jpg").write_bytes(logo)

    result = reconcile_library(config, folder_id=2)

    assert result.covers_swept == 2
    conn = _conn(config)
    try:
        assert conn.execute("SELECT COUNT(*) FROM pack_covers").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_library_walked_alone_keeps_the_cover_of_a_pack_the_other_also_has(tmp_path):
    config = _config(tmp_path)
    cover = _jpeg(tmp_path / "cover.jpg").read_bytes()
    first = _pack(tmp_path / "stl_lib", "Cat", "Same", {"part.stl": b"solid part"})
    (first / "cover.jpg").write_bytes(cover)
    reconcile_library(config, folder_id=1)
    second = _pack(tmp_path / "Models", "Cat", "Same", {"part.stl": b"solid part"})
    (second / "cover.jpg").write_bytes(cover)

    reconcile_library(config, folder_id=2)

    conn = _conn(config)
    try:
        assert conn.execute("SELECT COUNT(*) FROM pack_covers").fetchone()[0] == 2
    finally:
        conn.close()


# --- the index, cleanup, the print archive, the previews ---


def test_the_index_refuses_to_run_over_a_library_that_is_not_there(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Cat", "There")
    reconcile_library(config)
    _unmount(tmp_path / "Models")

    with pytest.raises(library_folders.LibraryUnavailable, match="Models"):
        index_library(config, folder_id=2)


def test_the_index_reads_each_pack_inside_its_own_library(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "First")
    _pack(tmp_path / "Models", "Cat", "Second")
    reconcile_library(config)

    result = index_library(config)

    assert (result.packs_indexed, result.skipped) == (2, [])


def test_cleanup_leaves_a_read_only_library_alone(tmp_path, monkeypatch):
    config = _config(tmp_path)
    for library in ("stl_lib", "Models"):
        (_pack(tmp_path / library, "Cat", f"In {library}") / ".DS_Store").write_bytes(finder_state())
    reconcile_library(config)
    real = library_folders.state

    def models_read_only(conn, library):
        found = real(conn, library)
        return library_folders.FolderState(read_only=library.label == "Models", unavailable=found.unavailable)

    monkeypatch.setattr(library_folders, "state", models_read_only)

    result = cleanup_library(config, dry_run=False)

    assert result.libraries_not_cleaned == ["Models: read-only"]
    assert not (tmp_path / "stl_lib" / "Cat" / "In stl_lib" / ".DS_Store").exists()
    assert (tmp_path / "Models" / "Cat" / "In Models" / ".DS_Store").exists()


def test_the_print_archive_reads_every_library_that_is_there(tmp_path):
    config = _config(tmp_path)
    _job(tmp_path / "stl_lib" / "Cat" / "One", "one.gcode")
    _job(tmp_path / "Models" / "Cat" / "Two", "two.gcode")

    result = scan_print_archive(config)

    assert result.found == 2 and result.roots == (str(tmp_path / "stl_lib"), str(tmp_path / "Models"))


def test_an_unmounted_library_s_print_jobs_are_not_deleted(tmp_path):
    """The other library's jobs are found, so the "found nothing" guard
    would let the prune through - and every job of the unmounted one,
    walked as an empty folder, would read as deleted."""
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Cat", "Two")
    _job(tmp_path / "stl_lib" / "Cat" / "One", "one.gcode")
    _job(tmp_path / "Models" / "Cat" / "Two", "two.gcode")
    reconcile_library(config)
    scan_print_archive(config)
    _unmount(tmp_path / "Models")

    result = scan_print_archive(config)

    assert result.removed == 0 and result.roots == (str(tmp_path / "stl_lib"),)
    assert result.libraries_not_scanned and result.libraries_not_scanned[0].startswith("Models:")
    conn = _conn(config)
    try:
        assert len(library_db.list_print_jobs(conn)) == 2
    finally:
        conn.close()


def test_a_model_in_the_second_library_gets_its_preview(tmp_path, cube_stl):
    """The preview folder is checked against the model's own library. Checked
    against the first, every `_img_` in another was refused."""
    from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

    config = _config(tmp_path)
    pack = tmp_path / "Models" / "Cat" / "Cube"
    cube_stl(pack / "cube.stl")
    reconcile_library(config)

    result = generate_missing_thumbnails(config)

    assert result.rendered_count == 1
    assert (pack / "_img_" / "cube.jpg").is_file()


# --- one import per library ---


def test_each_library_has_its_own_import_and_the_gate_names_the_one_not_done(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "First")
    _pack(tmp_path / "Models", "Cat", "Second")
    conn = _conn(config)
    library_folders.sync(conn, config)

    run_library_import(config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, folder_id=1)

    try:
        # Its first reading waits for the admin's review, and the gate says
        # so.
        first = library_db.latest_import(conn, 1)
        assert first["status"] == "review"
        assert intake_refusal(conn).startswith("“stl_lib” waits for its review")
        assert library_db.review_import(conn, first["id"], None)
        run_library_import(
            config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, folder_id=1
        )
        assert library_db.latest_import(conn, 1)["status"] == "finished"
        assert library_db.latest_import(conn, 2) is None
        # Library 2's pack is adopted by nothing yet, so it holds no
        # unread pack and nothing closes intake.
        assert intake_refusal(conn) is None
        reconcile_library(config, folder_id=2)
        assert intake_refusal(conn).startswith("“Models” has not been added yet: 1 pack(s)")

        run_library_import(config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, folder_id=2)

        assert library_db.latest_import(conn, 2)["status"] == "finished"
        assert intake_refusal(conn) is None
        assert [row["folder_id"] for row in conn.execute("SELECT folder_id FROM library_imports ORDER BY id")] == [1, 2]
    finally:
        conn.close()


def test_an_import_of_an_unavailable_library_fails_and_keeps_intake_closed(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Cat", "There")
    reconcile_library(config)
    _unmount(tmp_path / "Models")

    with pytest.raises(library_folders.LibraryUnavailable):
        run_library_import(
            config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, folder_id=2
        )

    conn = _conn(config)
    try:
        latest = library_db.latest_import(conn, 2)
        assert latest["status"] == "failed" and "Models" in latest["stopped_reason"]
        assert intake_refusal(conn).startswith("Adding “Models” stopped before its Content index stage")
    finally:
        conn.close()


@pytest.fixture
def importing(tmp_path, monkeypatch):
    """A server over two libraries whose import of the first waits inside
    its first stage until released."""
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "First")
    _pack(tmp_path / "Models", "Cat", "Second")
    entered, release = threading.Event(), threading.Event()

    def discover(config, tracker, cancel, conn):
        entered.set()
        release.wait(10)
        return ["held"]

    monkeypatch.setattr(import_mod, "_discover", discover)
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        yield client, entered, release


def test_one_import_runs_at_a_time_and_the_other_library_says_which(importing):
    client, entered, release = importing
    page = client.get("/admin/libraries").text
    client.post("/admin/libraries", data={"csrf_token": _csrf(page), "folder_id": "1"}, follow_redirects=False)
    assert entered.wait(5)

    page = client.get("/admin/libraries").text
    models = client.get("/admin/libraries?library=2").text
    refused = client.post(
        "/admin/libraries", data={"csrf_token": _csrf(page), "folder_id": "2"}, follow_redirects=False
    )

    try:
        # One tab each: the importing one comes first and is shown; the
        # other says which library holds the slot.
        assert "Waiting: “stl_lib” is being added" in models[models.index('id="import-library-2"') :]
        assert "Adding…" in page[page.index('id="import-library-1"') :]
        assert "Adding: discover and adopt packs" in page
        assert refused.headers["location"] == "/admin/libraries?library=2" and said_by(refused) == {"busy": "import"}
        assert client.app.state.library_lock.holders() == [(lib_lock.IMPORT, 1)]
    finally:
        release.set()
        _wait(client.app.state.import_jobs)


def test_an_unknown_library_cannot_be_imported(importing):
    client, _, release = importing
    release.set()
    page = client.get("/admin/libraries").text

    response = client.post(
        "/admin/libraries", data={"csrf_token": _csrf(page), "folder_id": "9"}, follow_redirects=False
    )

    assert response.status_code == 404


def test_the_second_library_s_interrupted_import_resumes_as_the_second_s(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Cat", "Second")
    conn = _conn(config)
    library_folders.sync(conn, config)
    stages = [import_mod.StageState(key) for key, _ in import_mod.STAGES]
    import_id = library_db.start_import(conn, import_mod.stages_to_json(stages), None, 2)
    conn.close()

    with TestClient(create_app(config)) as client:
        job = _wait(client.app.state.import_jobs)
        _wait(client.app.state.thumbnail_backfill_jobs)

    assert job.status == "succeeded", job.error
    conn = _conn(config)
    try:
        assert (library_db.latest_import(conn, 2)["id"], library_db.latest_import(conn, 2)["status"]) == (
            import_id,
            "finished",
        )
        assert library_db.latest_import(conn, 1) is None
    finally:
        conn.close()


# --- the library lock ---


def test_two_libraries_can_be_held_at_once_and_the_whole_collection_excludes_both():
    lock = LibraryLock()

    assert lock.take(lib_lock.IMPORT, 1) is None
    assert lock.take(lib_lock.MERGE, 2) is None
    assert lock.take(lib_lock.RENAME, 1) == lib_lock.IMPORT
    assert lock.take(lib_lock.RUN) == lib_lock.IMPORT

    lock.release(lib_lock.IMPORT, 1)
    lock.release(lib_lock.MERGE, 2)
    assert lock.take(lib_lock.RUN) is None
    assert lock.take(lib_lock.IMPORT, 2) == lib_lock.RUN
    assert lock.holders() == [(lib_lock.RUN, None)]


def test_a_restart_takes_over_an_import_of_one_library():
    lock = LibraryLock()
    lock.take(lib_lock.IMPORT, 2)

    assert lock.take_over(lib_lock.RESTART, from_holders=(lib_lock.IMPORT,)) is None
    assert lock.holders() == [(lib_lock.RESTART, None)]


def test_the_page_lists_every_library_with_its_own_index(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Cat", "Second")
    reconcile_library(config)

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        page = client.get("/admin/libraries").text
        stl_lib = " ".join(client.get("/admin/libraries?library=1").text.split())
        models = " ".join(client.get("/admin/libraries?library=2").text.split())

    # A tab each, and one library's panel at a time.
    page = " ".join(page.split())
    assert (
        'class="import-tab import-tab-idle is-selected" href="/admin/libraries?library=1" aria-current="page"' in page
    )
    assert 'href="/admin/libraries?library=2"' in page and 'id="import-library-2"' not in page
    stl_lib = stl_lib[stl_lib.index('id="import-library-1"') :]
    models = models[models.index('id="import-library-2"') :]
    assert "The index covers <strong>0</strong> of 0 packs" in stl_lib
    assert "The index covers <strong>0</strong> of 1 pack " in models
    assert "Add library</button>" in models and 'name="folder_id" value="2"' in models
