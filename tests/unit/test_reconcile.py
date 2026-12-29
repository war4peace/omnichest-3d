import os
import threading
import time

import numpy as np
import pytest
from stl import mesh as stl_mesh

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME, UNSORTED_CATEGORY_NAME
from omnichest3d.execution.pack_scan import scan_pack, see_pack
from omnichest3d.execution.reconcile import ReconcileOutcome, reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.execution.signatures import manifest_hash
from pathlib import Path

from tests.unit.test_thumbnailing import _write_cube_stl


def _config(tmp_path) -> Config:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=cfg_dir,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _conn(cfg: Config):
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    return conn


def _make_pack(cfg: Config, name, files=(("model.stl", b"solid"),), category=UNSORTED_CATEGORY_NAME):
    """Creates a pack folder on disk at the two-level location the
    pipeline really writes to (stl_out/<category>/<pack>)."""
    pack = cfg.stl_out_path / category / name
    pack.mkdir(parents=True)
    for relative_path, data in files:
        target = pack / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return pack


def _record_pack(conn, pack, name):
    """Records a pack the way a real run does, so reconcile sees it as
    already-known rather than adoptable."""
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/pack.zip"],
        destination_path=str(pack),
        outcome="accepted",
        marketing_strings_db_version=1,
        dest_manifest_hash=manifest_hash(pack),
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))


def _packs(conn):
    return {row["stl_out_path"]: row for row in conn.execute("SELECT * FROM packs")}


def _models(conn, pack_id):
    return {row["relative_path"]: row for row in library_db.list_models(conn, pack_id)}


class _RecordingReconcileProgress:
    def __init__(self):
        self.calls: list[tuple] = []

    def scan_started(self):
        self.calls.append(("scan_started",))

    def scan_finished(self, total_units):
        self.calls.append(("scan_finished", total_units))

    def unit_started(self, index, total, name):
        self.calls.append(("unit_started", index, total, name))

    def unit_finished(self, index, total, name, elapsed_seconds, outcome):
        self.calls.append(("unit_finished", index, total, name, outcome))


def test_reconcile_keeps_an_indexed_pack_current_from_its_own_walk(tmp_path):
    """A file changed outside the tool is read again by the next
    reconcile, a deleted one loses its row, and the unchanged one is not
    read at all."""
    import hashlib

    from omnichest3d.execution import content_index

    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Pack", files=(("a.stl", b"old"), ("b.stl", b"same"), ("c.stl", b"doomed")))
    conn = _conn(cfg)
    try:
        pack_id = _record_pack(conn, pack, "Pack")
        content_index.index_pack(conn, pack_id, pack)
        before = (pack / "a.stl").stat().st_mtime_ns
        (pack / "a.stl").write_bytes(b"edited by hand")
        os.utime(pack / "a.stl", ns=(before + 10**9, before + 10**9))
        (pack / "c.stl").unlink()

        result = reconcile_library(cfg)

        rows = {f.relative_path: f for f in library_db.pack_files(conn, pack_id)}
    finally:
        conn.close()
    assert (result.index_files_read, result.index_rows_removed) == (1, 1)
    assert set(rows) == {"a.stl", "b.stl"}
    assert rows["a.stl"].sha256 == hashlib.sha256(b"edited by hand").digest()


def test_an_adopted_pack_is_left_for_the_library_wide_pass(tmp_path):
    """Adopting is minutes for a whole library; reading it is hours. The
    two are separate stages of an import, so reconcile reads nothing of a
    pack it has just adopted."""
    cfg = _config(tmp_path)
    _make_pack(cfg, "Found On Disk")

    reconcile_library(cfg)

    conn = _conn(cfg)
    try:
        pack = conn.execute("SELECT * FROM packs").fetchone()
        count = conn.execute("SELECT COUNT(*) FROM pack_files").fetchone()[0]
    finally:
        conn.close()
    assert pack["files_indexed_at"] is None
    assert count == 0


def test_adopts_a_pack_folder_that_has_no_database_row(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(
        cfg,
        "Dragon Egg",
        files=(("model.stl", b"solid"), ("sub/part.3mf", b"3mf"), ("notes.txt", b"hi")),
    )

    result = reconcile_library(cfg)

    assert result.adopted == ["Dragon Egg"]
    assert result.adopted_models == 2

    conn = _conn(cfg)
    row = _packs(conn)[str(pack)]
    assert row["unit_id"].startswith("adopted-")
    assert row["kind"] == "adopted"
    assert row["source_names"] == "[]"
    assert row["display_name"] == "Dragon Egg"
    assert row["run_id"] == result.run_id
    assert row["run_id"].startswith("reconcile-")
    # The source archive is long gone - there is nothing honest to put here.
    assert row["source_hash"] is None
    # notes.txt is not a model; the other two are.
    assert sorted(_models(conn, row["id"])) == ["model.stl", "sub/part.3mf"]
    conn.close()


def test_a_pack_that_is_already_recorded_and_unchanged_is_left_completely_alone(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Known")
    conn = _conn(cfg)
    # As the server's startup does: the library a run records into
    # exists, so the row is whole.
    library_folders.sync(conn, cfg)
    _record_pack(conn, pack, "Known")
    before_packs = {k: dict(v) for k, v in _packs(conn).items()}
    before_models = {k: dict(v) for k, v in _models(conn, before_packs[str(pack)]["id"]).items()}
    conn.close()

    result = reconcile_library(cfg)

    assert result.adopted == []
    assert result.resynced == []
    assert result.unchanged == 1

    conn = _conn(cfg)
    assert {k: dict(v) for k, v in _packs(conn).items()} == before_packs
    assert {k: dict(v) for k, v in _models(conn, before_packs[str(pack)]["id"]).items()} == before_models
    conn.close()


def test_running_twice_adopts_once_and_leaves_accepted_at_alone(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Twice")

    reconcile_library(cfg)
    conn = _conn(cfg)
    first = dict(_packs(conn)[str(pack)])
    conn.close()

    # A later thumbnail backfill writes _img_ into pack folders, which
    # bumps their mtime - accepted_at must be captured once at adoption,
    # never re-derived, or the whole library's ordering shifts.
    time.sleep(0.01)
    (pack / IMG_FOLDER_NAME).mkdir()
    (pack / IMG_FOLDER_NAME / "model.png").write_bytes(b"png")

    result = reconcile_library(cfg)

    assert result.adopted == []
    conn = _conn(cfg)
    second = dict(_packs(conn)[str(pack)])
    assert second["accepted_at"] == first["accepted_at"]
    assert second["id"] == first["id"]
    # The _img_ png is not a model, so nothing about the pack drifted.
    assert result.resynced == []
    assert result.unchanged == 1
    conn.close()


def test_accepted_at_comes_from_the_folder_mtime_and_sorts_against_a_real_row(tmp_path):
    cfg = _config(tmp_path)
    old = _make_pack(cfg, "Old")
    # Backdate the folder well before "now", the way a real library's
    # older packs are.
    long_ago = time.time() - 90 * 24 * 3600
    os.utime(old, (long_ago, long_ago))
    recent = _make_pack(cfg, "Recent")
    conn = _conn(cfg)
    _record_pack(conn, recent, "Recent")  # recorded with _now_iso()
    conn.close()

    reconcile_library(cfg)

    conn = _conn(cfg)
    rows = conn.execute("SELECT display_name FROM packs ORDER BY accepted_at DESC").fetchall()
    # Plain lexicographic TEXT ordering must put the backdated adopted
    # pack last - it does only if the format matches _now_iso()'s
    # tz-aware isoformat exactly.
    assert [r["display_name"] for r in rows] == ["Recent", "Old"]
    conn.close()


def test_the_dated_orphan_dump_folder_is_skipped_and_never_becomes_a_pack(tmp_path):
    cfg = _config(tmp_path)
    _make_pack(cfg, "_orphaned_2026_08_26", files=(("poster.stl", b"solid"),))
    _make_pack(cfg, "Real Pack")

    result = reconcile_library(cfg)

    assert result.adopted == ["Real Pack"]
    assert any("_orphaned_2026_08_26" in s for s in result.skipped)
    conn = _conn(cfg)
    assert not any("_orphaned_" in path for path in _packs(conn))
    conn.close()


def test_skips_img_folders_dotfiles_and_loose_files_but_reports_them(tmp_path):
    cfg = _config(tmp_path)
    category = cfg.stl_out_path / UNSORTED_CATEGORY_NAME
    category.mkdir(parents=True)
    (category / IMG_FOLDER_NAME).mkdir()
    (category / ".Trash-1000").mkdir()
    (category / "loose.stl").write_bytes(b"solid")
    _make_pack(cfg, "Real Pack")

    result = reconcile_library(cfg)

    assert result.adopted == ["Real Pack"]
    assert any(IMG_FOLDER_NAME in s for s in result.skipped)
    assert any(".Trash-1000" in s for s in result.skipped)
    assert any("loose.stl" in s for s in result.skipped)


def test_a_pack_with_no_recognised_models_is_still_adopted(tmp_path):
    # Real case: 10 library packs hold only images, or only resin project
    # files. Skipping them would leave them invisible, which is the exact
    # problem reconcile exists to fix.
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Images Only", files=(("render.jpg", b"jpg"), ("readme.txt", b"hi")))

    result = reconcile_library(cfg)

    assert result.adopted == ["Images Only"]
    assert result.adopted_models == 0
    conn = _conn(cfg)
    row = _packs(conn)[str(pack)]
    assert _models(conn, row["id"]) == {}
    conn.close()


def test_lys_files_are_models_and_mark_the_pack_as_resin(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Camp Cubs", files=(("dog.lys", b"lys"), ("cat.lys", b"lys")))

    result = reconcile_library(cfg)

    assert result.adopted_models == 2
    assert result.resin_detected == ["Camp Cubs"]
    conn = _conn(cfg)
    row = _packs(conn)[str(pack)]
    assert row["print_technology"] == "resin"
    assert sorted(_models(conn, row["id"])) == ["cat.lys", "dog.lys"]
    conn.close()


def test_resin_signal_carried_only_by_a_directory_name_is_still_detected(tmp_path):
    # The single-walk refactor must keep directory names, not just file
    # names - "Presupported/" holding plainly-named STLs is a common real
    # layout, and a files-only scan would silently lose it.
    cfg = _config(tmp_path)
    _make_pack(cfg, "Knight", files=(("Presupported/body.stl", b"solid"),))

    result = reconcile_library(cfg)

    assert result.resin_detected == ["Knight"]


def test_dest_manifest_hash_matches_the_canonical_signature_function(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Hashed", files=(("a.stl", b"aaa"), ("deep/b.stl", b"bb")))

    reconcile_library(cfg)

    conn = _conn(cfg)
    assert _packs(conn)[str(pack)]["dest_manifest_hash"] == manifest_hash(pack)
    conn.close()


def test_a_unit_id_conflict_is_reported_and_never_attaches_models_to_the_other_pack(tmp_path):
    # The regression test for not reusing record_accepted_unit: its
    # INSERT OR IGNORE + re-select-by-unit_id would silently hand back
    # the pre-existing pack and file this pack's models under it.
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Moved", files=(("new.stl", b"solid"),))
    relative_path = pack.relative_to(cfg.stl_out_path).as_posix()
    import hashlib

    clashing_unit_id = f"adopted-{hashlib.sha1(relative_path.encode()).hexdigest()}"

    conn = _conn(cfg)
    library_db.adopt_pack(
        conn,
        unit_id=clashing_unit_id,
        display_name="Moved",
        stl_out_path="/somewhere/else/Moved",
        run_id="reconcile-earlier",
        accepted_at="2026-01-01T00:00:00+00:00",
        print_technology=None,
        dest_manifest_hash=None,
        model_rows=[],
    )
    conn.close()

    result = reconcile_library(cfg)

    assert result.adopted == []
    assert len(result.conflicts) == 1
    conn = _conn(cfg)
    other = conn.execute("SELECT * FROM packs WHERE stl_out_path = ?", ("/somewhere/else/Moved",)).fetchone()
    assert _models(conn, other["id"]) == {}
    assert str(pack) not in _packs(conn)
    conn.close()


def test_a_packs_row_whose_folder_is_gone_is_reported_and_never_deleted(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Vanishing")
    conn = _conn(cfg)
    _record_pack(conn, pack, "Vanishing")
    conn.close()
    for child in pack.iterdir():
        child.unlink()
    pack.rmdir()

    result = reconcile_library(cfg)

    assert any("Vanishing" in m for m in result.missing_on_disk)
    conn = _conn(cfg)
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1
    conn.close()


def test_resync_updates_the_model_set_without_disturbing_untouched_models(tmp_path):
    """The keyed-diff guarantee: a model whose file didn't change keeps
    its row identity, and therefore its printed status, printer link,
    thumbnail, and favorite mark."""
    cfg = _config(tmp_path)
    pack = _make_pack(
        cfg,
        "Drifting",
        files=(("keep.stl", b"same"), ("gone.stl", b"bye"), ("resized.stl", b"aa")),
    )
    conn = _conn(cfg)
    pack_id = _record_pack(conn, pack, "Drifting")
    keep_id = _models(conn, pack_id)["keep.stl"]["id"]
    printer_id = library_db.add_printer(conn, "Mars 4", "resin")
    library_db.set_model_printed_status(conn, keep_id, "successful", printer_id=printer_id)
    library_db.record_thumbnail(conn, keep_id, b"png-bytes")
    user_id = library_db.add_user(conn, "owner", role="admin")
    library_db.add_mark(conn, user_id, "favorite", model_id=keep_id)
    conn.close()

    (pack / "gone.stl").unlink()
    (pack / "resized.stl").write_bytes(b"much longer content")
    (pack / "arrived.stl").write_bytes(b"new")

    result = reconcile_library(cfg)

    assert result.resynced == ["Drifting"]
    assert (result.models_added, result.models_removed, result.models_resized) == (1, 1, 1)

    conn = _conn(cfg)
    models = _models(conn, pack_id)
    assert sorted(models) == ["arrived.stl", "keep.stl", "resized.stl"]
    assert models["resized.stl"]["size_bytes"] == len(b"much longer content")

    kept = models["keep.stl"]
    assert kept["id"] == keep_id, "an untouched model must keep its row identity"
    assert kept["printed_status"] == "successful"
    assert kept["printer_id"] == printer_id
    assert library_db.get_thumbnail_data(conn, keep_id) == b"png-bytes"
    assert conn.execute(
        "SELECT COUNT(*) FROM user_marks WHERE model_id = ? AND kind = 'favorite'", (keep_id,)
    ).fetchone()[0] == 1
    assert _packs(conn)[str(pack)]["dest_manifest_hash"] == manifest_hash(pack)
    conn.close()


def _write_tetrahedron_stl(path):
    """A different shape from the cube, in fewer bytes: a file replaced on
    disk by another model of the same name."""
    corners = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], dtype=float)
    shape = stl_mesh.Mesh(np.zeros(4, dtype=stl_mesh.Mesh.dtype))
    for i, face in enumerate([(0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3)]):
        shape.vectors[i] = corners[list(face)]
    shape.save(str(path))


def _changed_file_pack(cfg):
    """A pack reconcile adopted and the backfill rendered, with a person's
    printed status and favourite on its model; then its file replaced by
    a different model of the same name. Returns (pack, model id, the
    preview path, the old thumbnail, the old preview's bytes)."""
    pack = _make_pack(cfg, "Shapes", files=())
    _write_cube_stl(pack / "shape.stl")
    reconcile_library(cfg)
    generate_missing_thumbnails(cfg)
    conn = _conn(cfg)
    pack_id = next(iter(_packs(conn).values()))["id"]
    model_id = _models(conn, pack_id)["shape.stl"]["id"]
    library_db.set_model_printed_status(conn, model_id, "successful")
    library_db.add_mark(conn, library_db.add_user(conn, "owner", role="admin"), "favorite", model_id=model_id)
    old_thumbnail = library_db.get_thumbnail_data(conn, model_id)
    conn.close()
    preview = pack / IMG_FOLDER_NAME / "shape.jpg"
    old_preview = preview.read_bytes()
    _write_tetrahedron_stl(pack / "shape.stl")
    return pack, model_id, preview, old_thumbnail, old_preview


def test_a_model_whose_file_changed_is_rendered_again(tmp_path):
    """Reconcile recorded a changed file's new size and kept the thumbnail
    of the old one, and the backfill, which asks only whether a thumbnail
    exists, never drew it again: a cube's picture for a file that was now
    a pyramid, for good."""
    cfg = _config(tmp_path)
    _pack, model_id, preview, old_thumbnail, old_preview = _changed_file_pack(cfg)

    result = reconcile_library(cfg)

    assert result.models_resized == 1
    conn = _conn(cfg)
    model = library_db.get_model(conn, model_id)
    assert library_db.get_thumbnail_data(conn, model_id) is None
    assert (model["preview_stale"], model["preview_owed"]) == (1, 0)
    # What is a person's stays: the row is the same model, with a new file.
    assert model["printed_status"] == "successful"
    assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE model_id = ?", (model_id,)).fetchone()[0] == 1
    conn.close()

    rendered = generate_missing_thumbnails(cfg)

    assert rendered.rendered_count == 1
    conn = _conn(cfg)
    new_thumbnail = library_db.get_thumbnail_data(conn, model_id)
    assert new_thumbnail is not None and new_thumbnail != old_thumbnail
    assert library_db.get_model(conn, model_id)["preview_stale"] == 0
    conn.close()
    # The full-size preview is this tool's, so it is drawn again too.
    assert preview.read_bytes() != old_preview


def test_a_changed_file_keeps_the_preview_its_archive_carried_in(tmp_path):
    """The author's picture beats this tool's, whatever happened to the
    file: the thumbnail is drawn again, and the preview the archive
    brought is left as it is."""
    cfg = _config(tmp_path)
    pack, model_id, preview, old_thumbnail, _old_preview = _changed_file_pack(cfg)
    preview.write_bytes(b"the author's own picture")
    conn = _conn(cfg)
    pack_id = library_db.get_model(conn, model_id)["pack_id"]
    library_db.record_pack_original_images(conn, pack_id, [f"{IMG_FOLDER_NAME}/shape.jpg"])
    conn.close()

    reconcile_library(cfg)
    conn = _conn(cfg)
    assert library_db.get_model(conn, model_id)["preview_stale"] == 0
    conn.close()
    generate_missing_thumbnails(cfg)

    conn = _conn(cfg)
    assert library_db.get_thumbnail_data(conn, model_id) not in (None, old_thumbnail)
    conn.close()
    assert preview.read_bytes() == b"the author's own picture"


def test_a_file_that_did_not_change_keeps_its_pictures(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Shapes", files=())
    _write_cube_stl(pack / "shape.stl")
    reconcile_library(cfg)
    generate_missing_thumbnails(cfg)
    preview = pack / IMG_FOLDER_NAME / "shape.jpg"
    before = preview.stat().st_mtime_ns

    result = reconcile_library(cfg)

    assert result.models_resized == 0
    assert generate_missing_thumbnails(cfg).rendered_count == 0
    assert preview.stat().st_mtime_ns == before


def test_one_packs_failure_does_not_abort_the_pass(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    _make_pack(cfg, "AAA Broken")
    _make_pack(cfg, "ZZZ Fine")

    def exploding(pack_dir, library_root):
        if pack_dir.name == "AAA Broken":
            raise OSError("stale NFS file handle")
        return see_pack(pack_dir, library_root)

    monkeypatch.setattr("omnichest3d.execution.reconcile.see_pack", exploding)

    result = reconcile_library(cfg)

    assert result.adopted == ["ZZZ Fine"]
    assert len(result.failures) == 1
    assert "AAA Broken" in result.failures[0]


def test_dry_run_reports_without_writing_anything(tmp_path):
    cfg = _config(tmp_path)
    _make_pack(cfg, "Untouched")

    result = reconcile_library(cfg, dry_run=True)

    assert result.adopted == ["Untouched"]
    assert result.adopted_models == 1
    conn = _conn(cfg)
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM models").fetchone()[0] == 0
    conn.close()


def test_reports_progress(tmp_path):
    cfg = _config(tmp_path)
    _make_pack(cfg, "Solo")
    progress = _RecordingReconcileProgress()

    reconcile_library(cfg, on_progress=progress)

    assert progress.calls[0] == ("scan_started",)
    assert progress.calls[1] == ("scan_finished", 1)
    assert progress.calls[2] == ("unit_started", 0, 1, "Solo")
    assert progress.calls[3] == ("unit_finished", 0, 1, "Solo", ReconcileOutcome.ADOPTED.value)


def test_reconcile_never_writes_run_state(tmp_path):
    # A current-run pointer would make runner._check_no_pending_run treat
    # reconcile as an unresolved run and block every later real run.
    from omnichest3d.execution.run_state import read_current_run_pointer

    cfg = _config(tmp_path)
    _make_pack(cfg, "Solo")

    reconcile_library(cfg)

    assert read_current_run_pointer(cfg.config_path) is None


def test_reconcile_does_not_create_tags(tmp_path):
    # Adopting a pack fills in its MAIN category, because that is the
    # folder it was found in. Secondary tags are a human's judgement and
    # reconcile has none - inventing one from a folder name would put a
    # pack under a category nobody filed it in.
    cfg = _config(tmp_path)
    _make_pack(cfg, "Solo")

    reconcile_library(cfg)

    conn = _conn(cfg)
    assert conn.execute("SELECT COUNT(*) FROM pack_tags").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0] == 0
    conn.close()


def test_a_pack_symlinked_outside_the_library_is_refused(tmp_path):
    cfg = _config(tmp_path)
    (cfg.stl_out_path / UNSORTED_CATEGORY_NAME).mkdir(parents=True)
    outside = tmp_path / "outside" / "Sneaky"
    outside.mkdir(parents=True)
    (outside / "model.stl").write_bytes(b"solid")
    try:
        (cfg.stl_out_path / UNSORTED_CATEGORY_NAME / "Sneaky").symlink_to(outside, target_is_directory=True)
    except OSError:  # pragma: no cover - symlinks unavailable
        pytest.skip("symlinks not supported here")

    result = reconcile_library(cfg)

    assert result.adopted == []
    assert any("Sneaky" in s for s in result.skipped)


def test_adopting_a_pack_skips_macos_metadata(tmp_path):
    # reconcile has its own walk (_scan_pack), independent of
    # library_db.record_accepted_unit's - so the filter has to exist in
    # both or a hand-placed folder reintroduces what the run stripped.
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _make_pack(
        cfg,
        "Mac Pack",
        files=(
            ("model.stl", b"solid"),
            ("._model.stl", b"fork"),
            (".DS_Store", b"finder state"),
            ("__MACOSX/._model.stl", b"fork"),
        ),
    )
    conn.close()

    result = reconcile_library(cfg)

    conn = library_db.connect(cfg.config_path)
    pack = conn.execute("SELECT id FROM packs WHERE display_name = 'Mac Pack'").fetchone()
    assert result.adopted == ["Mac Pack"]
    assert sorted(m["relative_path"] for m in library_db.list_models(conn, pack["id"])) == ["model.stl"]


def test_reconcile_removes_macos_metadata_rows_an_older_run_recorded(tmp_path):
    # The real 1,188 rows: recorded before the filter existed, and this
    # is how they leave - no bespoke cleanup tool, just the re-sync diff
    # that already exists for any file that stops being a model.
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    pack = _make_pack(cfg, "Mac Pack", files=(("model.stl", b"solid"),))
    pack_id = _record_pack(conn, pack, "Mac Pack")
    library_db.add_model(conn, pack_id, "__MACOSX/._model.stl", "stl", 324)
    library_db.add_model(conn, pack_id, "._model.stl", "stl", 324)
    conn.commit()
    conn.close()

    result = reconcile_library(cfg)

    conn = library_db.connect(cfg.config_path)
    assert result.models_removed == 2
    assert [m["relative_path"] for m in library_db.list_models(conn, pack_id)] == ["model.stl"]
    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 1


# A stale display_name is drift between the database and the disk, so
# reconcile is where it gets corrected. The rows that need it are the 26
# real ones the runner wrote before it started naming a pack after its
# folder; the UPDATE below is how each test reconstructs that pre-fix
# state, independent of what the writer does today.


def _make_name_stale(conn, pack, stale):
    conn.execute("UPDATE packs SET display_name = ? WHERE stl_out_path = ?", (stale, str(pack)))
    conn.commit()


def test_resync_corrects_a_display_name_that_drifted_from_the_folder(tmp_path):
    """No model has changed here at all - the name is the only drift.
    Before this landed that meant UNCHANGED and no write, which is why
    26 real rows stayed wrong through several reconcile passes."""
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "ShelterSlide Under Desk Laptop Bracket")
    conn = _conn(cfg)
    _record_pack(conn, pack, "ShelterSlide Under Desk Laptop Bracket")
    _make_name_stale(conn, pack, "ShelterSlide+Under-Desk+Laptop+Bracket")
    conn.close()

    result = reconcile_library(cfg)

    assert result.resynced == ["ShelterSlide Under Desk Laptop Bracket"]
    assert result.unchanged == 0
    assert result.renamed == [
        "ShelterSlide+Under-Desk+Laptop+Bracket -> ShelterSlide Under Desk Laptop Bracket"
    ]
    assert (result.models_added, result.models_removed, result.models_resized) == (0, 0, 0)

    conn = _conn(cfg)
    assert _packs(conn)[str(pack)]["display_name"] == "ShelterSlide Under Desk Laptop Bracket"
    conn.close()


def test_a_corrected_name_makes_the_pack_findable_again(tmp_path):
    """The search a user would run."""
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "ShelterSlide Under Desk Laptop Bracket")
    conn = _conn(cfg)
    _record_pack(conn, pack, "ShelterSlide Under Desk Laptop Bracket")
    _make_name_stale(conn, pack, "ShelterSlide+Under-Desk+Laptop+Bracket")
    assert library_db.search_packs(conn, name_terms=["%under desk%"])[1] == 0
    conn.close()

    reconcile_library(cfg)

    conn = _conn(cfg)
    assert library_db.search_packs(conn, name_terms=["%under desk%"])[1] == 1
    conn.close()


def test_dry_run_does_not_correct_a_stale_display_name(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Clean Name")
    conn = _conn(cfg)
    _record_pack(conn, pack, "Clean Name")
    _make_name_stale(conn, pack, "Clean+Name_stls")
    conn.close()

    result = reconcile_library(cfg, dry_run=True)

    assert result.renamed == ["Clean+Name_stls -> Clean Name"]
    conn = _conn(cfg)
    assert _packs(conn)[str(pack)]["display_name"] == "Clean+Name_stls"
    conn.close()


def test_a_second_pass_after_a_correction_changes_nothing(tmp_path):
    """Idempotency - the Reconcile button is clicked more than once."""
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Clean Name")
    conn = _conn(cfg)
    _record_pack(conn, pack, "Clean Name")
    _make_name_stale(conn, pack, "Clean+Name_stls")
    conn.close()

    reconcile_library(cfg)
    result = reconcile_library(cfg)

    assert result.renamed == []
    assert result.resynced == []
    assert result.unchanged == 1


def test_a_pack_that_drifted_in_both_ways_is_corrected_in_one_pass(tmp_path):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Both Ways", files=(("keep.stl", b"same"), ("gone.stl", b"bye")))
    conn = _conn(cfg)
    pack_id = _record_pack(conn, pack, "Both Ways")
    _make_name_stale(conn, pack, "Both+Ways_stls")
    conn.close()

    (pack / "gone.stl").unlink()
    (pack / "arrived.stl").write_bytes(b"new")

    result = reconcile_library(cfg)

    assert result.resynced == ["Both Ways"]
    assert result.renamed == ["Both+Ways_stls -> Both Ways"]
    assert (result.models_added, result.models_removed) == (1, 1)

    conn = _conn(cfg)
    assert _packs(conn)[str(pack)]["display_name"] == "Both Ways"
    assert sorted(_models(conn, pack_id)) == ["arrived.stl", "keep.stl"]
    conn.close()


def test_a_folder_dated_in_the_future_is_not_adopted_with_that_date(tmp_path):
    """One library holds 2,262 files dated between 2038 and 6666. Every
    one of them is a FILE today and none is a directory, which is luck
    rather than a property - and accepted_at is captured once and never
    re-derived, so a single such directory would pin its pack to the top
    of "recently added" for forty years and correcting the folder later
    would not undo it."""
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Odd Pack")
    future = 4_102_444_800.0  # 2100-01-01
    os.utime(pack, (future, future))

    reconcile_library(cfg)

    conn = _conn(cfg)
    accepted_at = conn.execute("SELECT accepted_at FROM packs").fetchone()[0]
    conn.close()
    assert accepted_at < "2100"


# --- stopping a pass ---


class _StopAfter:
    """A ReconcileProgress that presses Stop once N packs have finished."""

    def __init__(self, cancel, after):
        self._cancel = cancel
        self._after = after
        self.finished = 0

    def scan_started(self): ...
    def scan_finished(self, total_units): ...
    def unit_started(self, index, total, name): ...

    def unit_finished(self, index, total, name, elapsed_seconds, outcome):
        self.finished += 1
        if self.finished == self._after:
            self._cancel.set()


def test_a_cancelled_pass_keeps_the_packs_it_finished_and_the_next_one_gets_the_rest(tmp_path):
    cfg = _config(tmp_path)
    for name in ("Alpha", "Bravo", "Charlie", "Delta"):
        _make_pack(cfg, name)
    cancel = threading.Event()

    first = reconcile_library(cfg, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    assert len(first.adopted) == 2
    second = reconcile_library(cfg)
    assert len(second.adopted) == 2  # the remainder
    assert second.unchanged == 2  # and the two the first pass already did
    assert reconcile_library(cfg).adopted == []


def test_a_cancelled_pass_does_not_decide_the_cover_sweep_on_half_a_walk(tmp_path):
    """The sweep asks "is this image shared?" of the FINISHED set of
    candidates - that is the entire reason it lives outside the loop
    (covers.shared_cover_sha1s). Asked of half a walk it gets a
    different, order-dependent answer: a logo in two packs of which only
    one was reached stops looking shared and becomes that pack's cover.

    So a cancelled pass writes no covers at all. It costs nothing - the
    next full pass detects every one of them - and it is the only
    answer that cannot be wrong.
    """
    cfg = _config(tmp_path)
    logo = b"\xff\xd8\xff" + b"the same vendor logo" * 40
    for name in ("Alpha", "Bravo"):
        _make_pack(cfg, name, files=((f"{name}.stl", b"solid"), ("logo.jpeg", logo)))
    cancel = threading.Event()

    stopped = reconcile_library(cfg, on_progress=_StopAfter(cancel, 1), cancel=cancel)

    assert stopped.covers_by_source == {}
    conn = _conn(cfg)
    assert conn.execute("SELECT COUNT(*) FROM pack_covers").fetchone()[0] == 0
    conn.close()

    # And the full pass that follows reaches the right answer: shared
    # bytes, so neither pack gets it.
    full = reconcile_library(cfg)
    assert full.covers_by_source == {}
    assert full.covers_swept == 2


def test_a_cancelled_pass_skips_the_missing_on_disk_scan(tmp_path):
    """A second full scan of every recorded pack, started by a pass that
    has just been told to stop."""
    cfg = _config(tmp_path)
    _make_pack(cfg, "Alpha")
    reconcile_library(cfg)
    conn = _conn(cfg)
    _record_pack(conn, cfg.stl_out_path / UNSORTED_CATEGORY_NAME / "Ghost", "Ghost")
    conn.close()

    assert "Ghost" in " ".join(reconcile_library(cfg).missing_on_disk)

    cancel = threading.Event()
    cancel.set()
    assert reconcile_library(cfg, cancel=cancel).missing_on_disk == []


# --- a pack's video or its picture: the Settings page decides ------------------


def _prefer_video(cfg, value):
    from omnichest3d import settings

    conn = _conn(cfg)
    settings.save(conn, settings.PREFER_VIDEO_COVER, value, user_id=None)
    conn.close()


def _cover_sources(cfg):
    conn = _conn(cfg)
    rows = conn.execute(
        "SELECT p.display_name, c.source FROM pack_covers c JOIN packs p ON p.id = c.pack_id"
    ).fetchall()
    conn.close()
    return dict(rows)


def test_with_pictures_preferred_the_next_reconcile_gives_a_pack_its_picture(tmp_path, make_video):
    """Packs already in the library change at the next Run Reconcile -
    and change back the same way."""
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Triceratops")
    make_video(pack / "Triceratops.mp4")
    (pack / "Triceratops.jpg").write_bytes(b"\xff\xd8\xff" + b"a triceratops" * 40)
    reconcile_library(cfg)
    assert _cover_sources(cfg) == {"Triceratops": "video"}

    _prefer_video(cfg, "off")
    reconcile_library(cfg)
    assert _cover_sources(cfg) == {"Triceratops": "named"}

    _prefer_video(cfg, "on")
    reconcile_library(cfg)
    assert _cover_sources(cfg) == {"Triceratops": "video"}


def test_with_pictures_preferred_a_pack_whose_only_picture_is_a_vendor_logo_keeps_its_video(
    tmp_path, make_video
):
    """Three of one library's 13 video-cover packs: the only picture
    beside the video is the shared `logo.jpeg`. The picture rule picks
    it, the vendor-logo rule takes it away - and without the fallback
    the pack was left with no cover at all, while its video sat beside
    it."""
    cfg = _config(tmp_path)
    logo = b"\xff\xd8\xff" + b"the same vendor logo" * 40
    for name in ("Alpha", "Bravo"):
        pack = _make_pack(cfg, name, files=((f"{name}.stl", b"solid"), ("logo.jpeg", logo)))
        make_video(pack / f"{name}.mp4")
    _make_pack(cfg, "Charlie", files=(("Charlie.stl", b"solid"), ("logo.jpeg", logo)))
    _prefer_video(cfg, "off")

    result = reconcile_library(cfg)

    assert result.covers_swept == 3
    # Charlie has no video to fall back to, and no cover, as before.
    assert _cover_sources(cfg) == {"Alpha": "video", "Bravo": "video"}


def test_a_single_pack_cover_follows_the_saved_preference(tmp_path, make_video):
    """detect_cover - the run's accept path, a merge, the clear-cover
    button - reads the setting itself."""
    from omnichest3d.execution import covers
    from omnichest3d.naming.marketing_strings import load_default

    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Triceratops")
    make_video(pack / "Triceratops.mp4")
    (pack / "Triceratops.jpg").write_bytes(b"\xff\xd8\xff" + b"a triceratops" * 40)
    reconcile_library(cfg)
    _prefer_video(cfg, "off")
    conn = _conn(cfg)
    pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
    library_db.clear_pack_cover(conn, pack_id)

    source = covers.detect_cover(conn, pack_id, pack, pack.name, scan_pack(pack).manifest_entries, load_default())

    assert source == "named"
    conn.close()


def test_a_pack_renamed_on_the_share_while_its_library_is_read_keeps_its_models(tmp_path, monkeypatch):
    """bugfix 627: the folder listed was gone when the reading came to
    it, which was read as a pack emptied: every model's row went, with its
    thumbnail, its marks and its printed status, and the next reading could
    not tell the renamed folder for the same pack."""
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Knight", files=(("body.stl", b"body"), ("arms/left.stl", b"arm")))
    _make_pack(cfg, "Other")
    reconcile_library(cfg)
    conn = _conn(cfg)
    try:
        before = {row["stl_out_path"]: row["id"] for row in library_db.list_packs(conn)}
        knight = before[str(pack)]
        models = {path: row["id"] for path, row in _models(conn, knight).items()}
        real = see_pack

        def renamed_first(pack_dir, library_root):
            if pack_dir == pack and pack.exists():
                pack.rename(pack.with_name("Black Knight"))
            return real(pack_dir, library_root)

        monkeypatch.setattr("omnichest3d.execution.reconcile.see_pack", renamed_first)
        during = reconcile_library(cfg)
        assert (during.models_removed, during.failures) == (0, [])
        assert {path: row["id"] for path, row in _models(conn, knight).items()} == models
        assert library_db.get_pack(conn, knight)["missing_since"] is not None

        monkeypatch.undo()
        after = reconcile_library(cfg)
        assert len(after.moved) == 1 and after.adopted == []
        row = library_db.get_pack(conn, knight)
        assert (row["display_name"], row["missing_since"]) == ("Black Knight", None)
        assert {path: row["id"] for path, row in _models(conn, knight).items()} == models
    finally:
        conn.close()


def test_a_new_folder_gone_before_it_is_read_is_not_a_pack(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Brief")

    def deleted_first(pack_dir, library_root):
        (pack / "model.stl").unlink()
        pack.rmdir()
        return see_pack(pack_dir, library_root)

    monkeypatch.setattr("omnichest3d.execution.reconcile.see_pack", deleted_first)

    result = reconcile_library(cfg)

    assert (result.adopted, result.failures) == ([], [])


def test_a_pack_gone_as_it_is_indexed_keeps_its_files_rows(tmp_path):
    from omnichest3d.execution import content_index

    cfg = _config(tmp_path)
    pack = _make_pack(cfg, "Pack")
    conn = _conn(cfg)
    try:
        pack_id = _record_pack(conn, pack, "Pack")
        content_index.index_pack(conn, pack_id, pack)
        pack.rename(pack.with_name("Elsewhere"))

        result = content_index.index_pack(conn, pack_id, pack)

        assert (result.finished, result.removed) == (False, 0)
        assert [f.relative_path for f in library_db.pack_files(conn, pack_id)] == ["model.stl"]
    finally:
        conn.close()
