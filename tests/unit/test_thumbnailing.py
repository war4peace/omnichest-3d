import collections
import contextlib
import dataclasses
import errno
import hashlib
import io
import logging
import multiprocessing
import os
import random
import shutil
import signal
import threading
import time
import zipfile
import zlib
from concurrent.futures.process import BrokenProcessPool
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from stl import mesh as stl_mesh

from omnichest3d import library_db
from omnichest3d import config as config_module
from omnichest3d.config import Config
from omnichest3d.constants import (
    IMG_FOLDER_NAME,
    PREVIEW_BACKGROUND,
    THREEMF_THUMBNAIL_RELATIONSHIP_TYPE,
    THUMBNAIL_SIZE_PX,
)
from omnichest3d.execution import content_index
from omnichest3d.execution import thumbnailing as thumbnailing_mod
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d import cli
from omnichest3d.execution.thumbnailing import (
    count_missing_thumbnails,
    ThumbnailBackfillResult,
    generate_missing_thumbnails,
)
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.library_db.pack_files import IndexedFile, write_pack_files
from omnichest3d.rendering.result import SkipReason
from tests.unit.test_config import FOLDERS
from tests.unit.test_priority import background, in_a_thread, niceness_of_this_thread
from pathlib import Path

_THREEMF_CONTENT_TYPES = b"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
 <Default Extension="png" ContentType="image/png"/>
</Types>
"""

_THREEMF_MODEL_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">
 <resources>
  <object id="1" type="model">
   <mesh>
    <vertices>
     <vertex x="0" y="0" z="0"/>
     <vertex x="1" y="0" z="0"/>
     <vertex x="0" y="1" z="0"/>
    </vertices>
    <triangles>
     <triangle v1="0" v2="1" v3="2"/>
    </triangles>
   </mesh>
  </object>
 </resources>
 <build>
  <item objectid="1"/>
 </build>
</model>
"""


def _failures_by_reason(conn) -> dict[str, int]:
    """How many models failed to draw, by reason."""
    return dict(conn.execute("SELECT reason, COUNT(*) FROM thumbnail_failures GROUP BY reason").fetchall())


def _write_3mf_with_embedded_thumbnail(path):
    thumb = Image.new("RGB", (80, 60), (255, 128, 0))
    buf = io.BytesIO()
    thumb.save(buf, format="PNG")

    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        f'<Relationship Target="/Auxiliaries/.thumbnails/thumbnail_3mf.png" Id="rel-2" '
        f'Type="{THREEMF_THUMBNAIL_RELATIONSHIP_TYPE}"/>'
        "</Relationships>"
    ).encode()

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _THREEMF_CONTENT_TYPES)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", _THREEMF_MODEL_XML)
        z.writestr("Auxiliaries/.thumbnails/thumbnail_3mf.png", buf.getvalue())

_CUBE_VERTICES = np.array(
    [
        [-1, -1, -1],
        [1, -1, -1],
        [1, 1, -1],
        [-1, 1, -1],
        [-1, -1, 1],
        [1, -1, 1],
        [1, 1, 1],
        [-1, 1, 1],
    ]
)
_CUBE_FACES = np.array(
    [
        [0, 3, 1],
        [1, 3, 2],
        [4, 5, 7],
        [5, 6, 7],
        [0, 1, 5],
        [0, 5, 4],
        [2, 3, 7],
        [2, 7, 6],
        [1, 2, 6],
        [1, 6, 5],
        [0, 4, 7],
        [0, 7, 3],
    ]
)


def _write_cube_stl(path):
    mesh = stl_mesh.Mesh(np.zeros(_CUBE_FACES.shape[0], dtype=stl_mesh.Mesh.dtype))
    for i, f in enumerate(_CUBE_FACES):
        for j in range(3):
            mesh.vectors[i][j] = _CUBE_VERTICES[f[j]]
    mesh.save(str(path))


def _config(tmp_path, save_full_size_previews=True) -> Config:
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
        save_full_size_previews=save_full_size_previews,
    )


def _conn(cfg: Config):
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    return conn


def _make_dest(tmp_path, name):
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    return dest


def _record_pack(conn, dest, name):
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/pack.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))


def test_renders_thumbnail_for_stl_model_as_blob(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    (dest / "readme.txt").write_bytes(b"not a model")
    pack_id = _record_pack(conn, dest, "pack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 1
    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "cube.stl")
    data = library_db.get_thumbnail_data(conn, model["id"])
    assert data is not None
    image = Image.open(io.BytesIO(data))
    assert image.size == (THUMBNAIL_SIZE_PX, THUMBNAIL_SIZE_PX)
    # No file is written for the small thumbnail - it's a blob only.
    assert not (cfg.config_path / "thumbnails").exists()


def test_obj_model_is_rendered_by_the_backfill_like_any_other(tmp_path):
    """The backfill asks the database for models with a renderable
    extension, and that list comes from _RENDERERS - so registering the OBJ
    loader is what makes 22,619 model rows in one library stop being
    invisible to it."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "objpack")
    (dest / "tetra.obj").write_bytes(
        b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n"
    )
    pack_id = _record_pack(conn, dest, "objpack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 1
    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "tetra.obj")
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None
    assert (dest / IMG_FOLDER_NAME / "tetra.jpg").is_file()


def test_fbx_model_is_rendered_by_the_backfill_like_any_other(tmp_path):
    """The backfill asks the database for models with a renderable
    extension, and that list comes from _RENDERERS - so registering the
    assimp loader is what lets 1,724 FBX and 5,625 Blender rows in one
    library be attempted at all."""
    import impasse
    from impasse.constants import ProcessingStep

    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "fbxpack")
    source = tmp_path / "source.obj"
    source.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n")
    scene = impasse.load(str(source), processing=ProcessingStep.Triangulate)
    impasse.export(scene, str(dest / "tetra.fbx"), "fbx")
    pack_id = _record_pack(conn, dest, "fbxpack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 1
    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "tetra.fbx")
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None
    assert (dest / IMG_FOLDER_NAME / "tetra.jpg").is_file()


def test_a_sketchup_model_is_thumbnailed_from_the_preview_it_carries(tmp_path):
    """The three embedded-preview formats go through the same backfill
    as a mesh, and the pipeline never learns that no geometry was read -
    rendering/embedded_preview.py returns the same RenderResult
    everything else does."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "skppack")
    picture = io.BytesIO()
    swatch = Image.new("RGB", (128, 81), (200, 40, 40))
    swatch.paste(Image.new("RGB", (64, 40), (20, 60, 200)), (0, 0))
    swatch.save(picture, "PNG")
    (dest / "house.skp").write_bytes(b"SketchUp" + b"\x00" * 1900 + picture.getvalue())
    pack_id = _record_pack(conn, dest, "skppack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 1
    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "house.skp")
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None
    assert (dest / IMG_FOLDER_NAME / "house.jpg").is_file()


def test_a_lychee_project_is_thumbnailed_by_the_backfill(tmp_path):
    """44,653 model rows in one library, and 69 packs whose only models
    are these - the largest single thumbnail gap there was. The backfill
    reaches them because _RENDERERS names the extension, which is the
    whole of the change."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "lyspack")
    picture = io.BytesIO()
    render = Image.new("RGB", (512, 512), (0, 0, 0))
    render.paste(Image.new("RGB", (200, 300), (190, 190, 190)), (150, 100))
    render.save(picture, "PNG")
    (dest / "dragon.lys").write_bytes(
        b"\x04\x00\x00\x00" + b"\x00" * 4000 + picture.getvalue() + b"\x11" * 200_000
    )
    pack_id = _record_pack(conn, dest, "lyspack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 1
    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "dragon.lys")
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None


def test_a_lychee_autosave_is_thumbnailed_by_the_backfill(tmp_path):
    """A `.lyt` is Lychee's other scene file, often its autosave, and
    carries the same picture as a `.lys`: 800 of the 884 in two
    libraries. Not named in _RENDERERS, the backfill never asked for one,
    and every one showed a placeholder."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "lytpack")
    picture = io.BytesIO()
    render = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    render.paste(Image.new("RGBA", (200, 300), (190, 190, 190, 255)), (150, 100))
    render.save(picture, "PNG")
    (dest / "dragon_2022-07-25_19-24-01.lyt").write_bytes(
        b"\x04\x00\x00\x00" + b"\x00" * 4000 + picture.getvalue() + b"\x11" * 200_000
    )
    pack_id = _record_pack(conn, dest, "lytpack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 1
    (model,) = library_db.list_models(conn, pack_id)
    assert model["ext"] == "lyt"
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None


def test_a_huge_max_is_not_refused_for_a_cost_it_does_not_have(tmp_path):
    """The mirror of the OBJ case above, and why RENDER_SIZE_WEIGHTS has
    entries below 1. A .max thumbnail never touches the geometry, so a
    1.4 GB file costs 6.5 MB of peak RSS - measured - and refusing it
    against a memory ceiling would lose a thumbnail to arithmetic about
    a mesh nobody read."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "same_size.stl")
    (dest / "same_size.max").write_bytes(b"not really a compound file")
    _record_pack(conn, dest, "pack")
    _sized(conn, "same_size.stl", 2 * 1024**3)
    _sized(conn, "same_size.max", 2 * 1024**3)

    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {
        SkipReason.TOO_LARGE.value: 1,
        SkipReason.NO_PREVIEW.value: 1,
    }, "the STL is refused on size; the .max is opened and simply has no preview in it"


def test_3mf_not_even_a_valid_zip_gets_no_thumbnail_row(tmp_path):
    # Not a valid zip at all, so both the embedded-thumbnail and
    # mesh-render paths fail - skips gracefully, same as a corrupt STL.
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "mixedpack")
    (dest / "part.3mf").write_bytes(b"fake 3mf bytes")
    _record_pack(conn, dest, "mixedpack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 1
    assert result.rendered_count == 0
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 0


def test_3mf_model_with_embedded_thumbnail_gets_a_thumbnail_row_as_blob(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "threemfpack")
    _write_3mf_with_embedded_thumbnail(dest / "part.3mf")
    pack_id = _record_pack(conn, dest, "threemfpack")

    generate_missing_thumbnails(cfg)

    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "part.3mf")
    data = library_db.get_thumbnail_data(conn, model["id"])
    assert data is not None
    image = Image.open(io.BytesIO(data))
    assert image.size == (THUMBNAIL_SIZE_PX, THUMBNAIL_SIZE_PX)


def test_full_size_preview_written_next_to_stl_when_enabled(tmp_path):
    cfg = _config(tmp_path, save_full_size_previews=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "previewpack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "previewpack")

    generate_missing_thumbnails(cfg)

    preview_path = dest / IMG_FOLDER_NAME / "cube.jpg"
    assert preview_path.is_file()
    # architecture.md, "Library permissions": other software opens this
    # file from Windows, as an account only the "other" bits apply to.
    assert preview_path.stat().st_mode & 0o777 == 0o666
    assert preview_path.parent.stat().st_mode & 0o777 == 0o777


def test_a_corrupted_model_gets_no_full_size_preview(tmp_path):
    """A damaged STL's render is its sound part, which in `_img_` looks
    whole to anyone browsing the share, where no badge follows. The
    backfill writes none for it, and takes away the one it wrote before
    the file was found corrupted; the thumbnail BLOB is kept, for the
    page's denied icon to stand over."""
    from tests.unit.test_rendering import _scrambled, _sound_cube, _write_records

    cfg = _config(tmp_path, save_full_size_previews=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "damagedpack")
    _write_cube_stl(dest / "cube.stl")
    vectors, normals = _sound_cube()
    _write_records(dest / "door.stl", vectors, normals, _scrambled(400))
    _write_records(dest / "old.stl", vectors, normals, _scrambled(400))
    (dest / IMG_FOLDER_NAME).mkdir()
    (dest / IMG_FOLDER_NAME / "old.jpg").write_bytes(b"\xff\xd8\xff\xe0 drawn before its verdict")
    pack_id = _record_pack(conn, dest, "damagedpack")
    old = next(m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "old.stl")
    with conn:
        library_db.record_check(conn, old, ("damaged", "drawn before its verdict"))
        library_db.record_thumbnail(conn, old, b"webp")

    generate_missing_thumbnails(cfg)

    assert (dest / IMG_FOLDER_NAME / "cube.jpg").is_file()
    assert not (dest / IMG_FOLDER_NAME / "door.jpg").exists()
    assert not (dest / IMG_FOLDER_NAME / "old.jpg").exists()
    door = next(m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "door.stl")
    assert library_db.get_thumbnail_data(conn, door) is not None
    assert conn.execute("SELECT preview_owed FROM models WHERE id = ?", (door,)).fetchone()[0] == 0


def test_no_full_size_preview_when_disabled(tmp_path):
    cfg = _config(tmp_path, save_full_size_previews=False)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "nopreviewpack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "nopreviewpack")

    generate_missing_thumbnails(cfg)

    assert not (dest / IMG_FOLDER_NAME).exists()
    # the small thumbnail is still generated regardless of the toggle
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 1


def test_corrupt_stl_is_skipped_without_raising_or_partial_row(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "corruptpack")
    (dest / "broken.stl").write_bytes(b"not a real stl file")
    _record_pack(conn, dest, "corruptpack")

    result = generate_missing_thumbnails(cfg)  # must not raise

    assert result.rendered_count == 0
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 0


def test_already_thumbnailed_models_are_not_touched_again(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    pack_id = _record_pack(conn, dest, "pack")
    generate_missing_thumbnails(cfg)
    model = next(m for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "cube.stl")
    original = library_db.get_thumbnail_data(conn, model["id"])

    import omnichest3d.execution.thumbnailing as thumbnailing_mod

    def _boom(*args, **kwargs):
        raise AssertionError("already-thumbnailed model must not be re-rendered")

    monkeypatch.setattr(thumbnailing_mod, "_render_small_and_save_preview", _boom)

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 0
    assert library_db.get_thumbnail_data(conn, model["id"]) == original


def test_renders_missing_thumbnails_across_multiple_packs(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest_a = _make_dest(tmp_path, "pack_a")
    _write_cube_stl(dest_a / "cube.stl")
    _record_pack(conn, dest_a, "pack_a")
    dest_b = _make_dest(tmp_path, "pack_b")
    _write_cube_stl(dest_b / "cube.stl")
    _record_pack(conn, dest_b, "pack_b")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 2
    assert result.rendered_count == 2
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 2


def test_resumable_after_a_failure_partway_through(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest_a = _make_dest(tmp_path, "pack_a")
    _write_cube_stl(dest_a / "cube.stl")
    _record_pack(conn, dest_a, "pack_a")
    dest_b = _make_dest(tmp_path, "pack_b")
    _write_cube_stl(dest_b / "cube.stl")
    _record_pack(conn, dest_b, "pack_b")

    import omnichest3d.execution.thumbnailing as thumbnailing_mod

    real_render = thumbnailing_mod._render_small_and_save_preview

    def flaky(config, model_path, orientation=None, keep_existing=False, **kwargs):
        if "pack_b" in str(model_path):
            raise RuntimeError("simulated interruption")
        return real_render(config, model_path, orientation, keep_existing, **kwargs)

    monkeypatch.setattr(thumbnailing_mod, "_render_small_and_save_preview", flaky)

    first = generate_missing_thumbnails(cfg)
    assert first.processed_models == 2
    assert first.rendered_count == 1  # pack_a succeeded, pack_b failed (logged, not raised)

    monkeypatch.setattr(thumbnailing_mod, "_render_small_and_save_preview", real_render)
    second = generate_missing_thumbnails(cfg)

    # pack_a's already-thumbnailed model is no longer "missing"; only
    # pack_b's is picked up on the resume.
    assert second.processed_models == 1
    assert second.rendered_count == 1
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 2


class _RecordingThumbnailProgress:
    def __init__(self):
        self.calls: list[tuple] = []

    def scan_started(self):
        self.calls.append(("scan_started",))

    def scan_finished(self, total_units, workers):
        self.calls.append(("scan_finished", total_units, workers))

    def unit_started(self, index, total, name, size_bytes):
        self.calls.append(("unit_started", index, total, name, size_bytes))

    def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
        self.calls.append(("unit_finished", index, total, name, size_bytes, rendered, skipped_as))


def test_reports_progress(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")

    progress = _RecordingThumbnailProgress()
    generate_missing_thumbnails(cfg, on_progress=progress)

    assert progress.calls[0] == ("scan_started",)
    # One model, so one worker however thumbnail_workers is set - the
    # panel must not announce "4 at a time" for a single render.
    assert progress.calls[1] == ("scan_finished", 1, 1)
    # Both lines carry the model's size: the panel could not tell a huge
    # render from a hung one, and the started line is the one that had
    # to answer it.
    cube_bytes = (dest / "cube.stl").stat().st_size
    assert progress.calls[2] == ("unit_started", 0, 1, "cube.stl", cube_bytes)
    assert progress.calls[3] == ("unit_finished", 0, 1, "cube.stl", cube_bytes, True, "")


def test_no_missing_thumbnails_is_a_harmless_noop(tmp_path):
    cfg = _config(tmp_path)
    _conn(cfg)

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 0
    assert result.rendered_count == 0


def _parallel_config(tmp_path, workers=2):
    """The dataclass default is 1 so hand-built Configs stay in-process;
    a test that wants the real pool asks."""
    return dataclasses.replace(_config(tmp_path), thumbnail_workers=workers)


def _pack_of_cubes(tmp_path, conn, name, count):
    dest = _make_dest(tmp_path, name)
    for i in range(count):
        _write_cube_stl(dest / f"cube{i}.stl")
    _record_pack(conn, dest, name)
    return dest


def test_parallel_workers_render_every_model(tmp_path):
    """The real ProcessPoolExecutor, real spawned interpreters - not a
    mocked pool. Renders have to survive being pickled across a process
    boundary and come back as bytes the parent records; that is the whole
    mechanism, so faking it would test nothing."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack_a", 3)
    _pack_of_cubes(tmp_path, conn, "pack_b", 2)

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 5
    assert result.rendered_count == 5
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 5
    # Real image bytes, not empty rows - the parent is what writes these,
    # so this is also the assertion that worker output survived pickling.
    for (blob,) in conn.execute("SELECT thumbnail_data FROM images.thumbnails"):
        assert blob.startswith(b"RIFF") and blob[8:12] == b"WEBP"



class _NicenessOfTheWorkers(_RecordingThumbnailProgress):
    """At each finished model: the backfill thread's niceness, and that of
    every process this backfill's pool has started - read from the kernel
    by pid, while they are alive."""

    def __init__(self, before):
        super().__init__()
        self.before = before
        self.thread = set()
        self.workers = set()

    def unit_finished(self, *args):
        self.thread.add(niceness_of_this_thread())
        for child in multiprocessing.active_children():
            if child.pid not in self.before:
                self.workers.add(os.getpriority(os.PRIO_PROCESS, child.pid))


def test_the_backfill_and_its_render_workers_run_in_the_background(tmp_path):
    """The renderers are the backfill's real spawned workers, lowered
    with nothing of their own to set, because they are started from the
    backfill's lowered thread."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 3)
    progress = _NicenessOfTheWorkers({child.pid for child in multiprocessing.active_children()})

    result = in_a_thread(lambda: generate_missing_thumbnails(cfg, on_progress=progress))

    assert result.rendered_count == 3
    assert progress.thread == {background()}
    assert progress.workers == {background()}

def test_parallel_matches_serial_output(tmp_path):
    """Same models, same thumbnails, whichever path renders them. The
    worker count is a performance knob and must not be observable in the
    result."""
    (tmp_path / "serial").mkdir()
    (tmp_path / "parallel").mkdir()
    serial_cfg = _config(tmp_path / "serial")
    serial_conn = _conn(serial_cfg)
    _pack_of_cubes(tmp_path / "serial", serial_conn, "pack", 3)
    generate_missing_thumbnails(serial_cfg)
    serial_blobs = [row[0] for row in serial_conn.execute(
        "SELECT thumbnail_data FROM images.thumbnails ORDER BY model_id")]

    parallel_cfg = _parallel_config(tmp_path / "parallel", workers=3)
    parallel_conn = _conn(parallel_cfg)
    _pack_of_cubes(tmp_path / "parallel", parallel_conn, "pack", 3)
    generate_missing_thumbnails(parallel_cfg)
    parallel_blobs = [row[0] for row in parallel_conn.execute(
        "SELECT thumbnail_data FROM images.thumbnails ORDER BY model_id")]

    assert serial_blobs == parallel_blobs


def test_one_corrupt_model_under_parallel_workers_does_not_stop_the_batch(tmp_path):
    """The resilience guarantee in this module's docstring, re-proven
    across the process boundary: a worker-side exception comes back
    through the future, and must be logged and skipped exactly like an
    in-process one - not kill the pool or abort the remaining models."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "good1.stl")
    _write_cube_stl(dest / "good2.stl")
    (dest / "corrupt.stl").write_bytes(b"this is not an STL at all")
    _record_pack(conn, dest, "pack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 3
    assert result.rendered_count == 2
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 2


def test_parallel_progress_completions_are_monotonic_and_reach_total(tmp_path):
    """Under parallelism `index` stops being a queue position, so the
    thing the WebUI's progress bar reads - the completion count - is what
    has to stay well behaved. It must never go backwards and must finish
    at total, however the workers interleave."""
    cfg = _parallel_config(tmp_path, workers=3)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 6)

    class _Recorder:
        def __init__(self):
            self.total = None
            self.completions = []
            self.started = []

        def scan_started(self): ...
        def scan_finished(self, total_units, workers): self.total, self.workers = total_units, workers
        def unit_started(self, index, total, name, size_bytes): self.started.append(index)
        def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
            self.completions.append(index)

    progress = _Recorder()
    generate_missing_thumbnails(cfg, on_progress=progress)

    assert progress.total == 6
    assert progress.completions == list(range(6))  # monotonic, no gaps, ends at total
    assert sorted(progress.started) == list(range(6))
    # The panel has to be able to say how many are in flight, or its own
    # per-model times read as 3x too large - see ThumbnailProgress.
    assert progress.workers == 3


def test_the_reported_worker_count_is_the_effective_one(tmp_path):
    """Not config.thumbnail_workers, which is a ceiling.

    A backfill of two models on a four-worker machine renders two at a
    time, and a panel announcing "4 at a time" would be explaining a
    concurrency that is not happening. One model is the case that
    matters most: it takes the serial path entirely, and must be
    reported as one."""
    seen = []

    class _Recorder:
        def scan_started(self): ...
        def scan_finished(self, total_units, workers): seen.append((total_units, workers))
        def unit_started(self, index, total, name, size_bytes): ...
        def unit_finished(self, *args): ...

    cfg = _parallel_config(tmp_path, workers=4)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 2)
    generate_missing_thumbnails(cfg, on_progress=_Recorder())
    assert seen == [(2, 2)]

    seen.clear()
    _pack_of_cubes(tmp_path, conn, "solo", 1)
    generate_missing_thumbnails(cfg, on_progress=_Recorder())
    assert seen == [(1, 1)]


def test_a_worker_never_opens_the_database(tmp_path, monkeypatch):
    """The invariant the interrupt/resume guarantee rests on: workers
    return bytes and the PARENT records them. If a worker ever grew a
    connection of its own, resumability would depend on subprocess
    shutdown ordering instead of on a committed row."""
    import omnichest3d.execution.thumbnailing as thumbnailing_mod

    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 2)

    recorded = []
    real_record = library_db.record_thumbnail

    def watching_record(c, model_id, data, **kwargs):
        recorded.append(model_id)
        return real_record(c, model_id, data, **kwargs)

    # Patching in the PARENT only: if the worker were the one recording,
    # this would see nothing, because the subprocess never inherits it.
    monkeypatch.setattr(thumbnailing_mod.library_db, "record_thumbnail", watching_record)
    generate_missing_thumbnails(cfg)

    assert len(recorded) == 2
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 2


# --- Why a model produced no thumbnail ----------------


def _skip_rows(conn):
    return {
        row["relative_path"]: (row["reason"], row["detail"])
        for row in conn.execute(
            """
            SELECT m.relative_path, f.reason, f.detail
            FROM thumbnail_failures f JOIN models m ON m.id = f.model_id
            """
        )
    }


def test_a_skip_records_why_in_the_database(tmp_path):
    """The defect in one sentence: 1,480 models produced nothing and
    nothing anywhere said why. Each of these three fails differently and
    the database has to be able to tell them apart afterwards."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "good.stl")
    # AppleDouble CONTENT under an ordinary name. Nothing named
    # "._Dragon.stl" is recorded as a model at all, so that name would
    # not test the signature itself. A renamed fork is real enough.
    (dest / "Dragon.stl").write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + b"\x00" * 512)
    (dest / "preview.stl").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)
    (dest / "hornboy.stl").write_bytes(b"B3dwarf".ljust(80, b"\x00") + b"0000")
    _record_pack(conn, dest, "pack")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 4
    assert result.rendered_count == 1
    assert result.skipped_by_reason == {"not_a_model": 2, "no_geometry": 1}
    assert result.skipped_count == 3
    assert result.describe_skips() == "2 not a model, 1 no geometry"

    rows = _skip_rows(conn)
    assert set(rows) == {"Dragon.stl", "preview.stl", "hornboy.stl"}
    assert rows["Dragon.stl"] == ("not_a_model", "macOS metadata (AppleDouble) with a .stl extension")
    assert rows["preview.stl"] == ("not_a_model", "PNG image with a .stl extension")
    # A header counting 808,464,432 triangles: what the file holds, not
    # numpy-stl's *File too large*.
    assert rows["hornboy.stl"][0] == "no_geometry"
    assert rows["hornboy.stl"][1].startswith("holds no model: ")
    assert _failures_by_reason(conn) == {"not_a_model": 2, "no_geometry": 1}


def test_a_recorded_failure_never_stops_a_later_attempt(tmp_path):
    """A file can fail for a reason that looks permanent, and render
    after a change to the drawing. A failure stands only of the bytes
    the content index holds; this file is not in it, so its failure
    never stands."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    model = dest / "later_fixed.stl"
    model.write_bytes(b"\x00" * 84)  # a valid, empty binary STL
    _record_pack(conn, dest, "pack")

    first = generate_missing_thumbnails(cfg)
    assert first.skipped_by_reason == {"no_geometry": 1}

    # Whatever was wrong is now fixed - here, by the file itself gaining
    # geometry, which stands in for the renderer gaining the ability.
    _write_cube_stl(model)
    second = generate_missing_thumbnails(cfg)

    assert second.processed_models == 1, "a model with a recorded failure must still be attempted"
    assert second.rendered_count == 1
    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0
    assert _failures_by_reason(conn) == {}


def test_the_reason_survives_the_process_boundary(tmp_path):
    """The whole design turns on this. Renders happen in `spawn`
    workers, whose root logger has no handlers and whose effective level
    is WARNING - measured - so a reason logged at the swallow site is
    discarded outright. It only reaches a human if it comes back as
    data, and only the parent has the database."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "good.stl")
    (dest / "preview.stl").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)
    _record_pack(conn, dest, "pack")

    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {"not_a_model": 1}
    assert _skip_rows(conn)["preview.stl"] == ("not_a_model", "PNG image with a .stl extension")


def test_an_exception_escaping_a_worker_is_recorded_as_a_render_error(tmp_path, monkeypatch):
    """Distinct from a graceful skip: the renderer did not decline, it
    crashed. Both must be survivable, and the two must not look alike in
    the tally."""
    import omnichest3d.execution.thumbnailing as thumbnailing_mod

    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")

    def _boom(config, model_path, orientation=None, keep_existing=False, **kwargs):
        raise MemoryError("Unable to allocate 17.8 GiB")

    monkeypatch.setattr(thumbnailing_mod, "_render_small_and_save_preview", _boom)
    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {"render_error": 1}
    reason, detail = _skip_rows(conn)["cube.stl"]
    assert reason == "render_error"
    assert detail == "MemoryError: Unable to allocate 17.8 GiB"


def test_progress_names_the_reason_instead_of_could_not_render(tmp_path):
    """The WebUI job panel printed "skipped (could not render)" for
    every one of the 1,480, which is what a human actually saw."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "preview.stl").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)
    _record_pack(conn, dest, "pack")

    progress = _RecordingThumbnailProgress()
    generate_missing_thumbnails(cfg, on_progress=progress)

    finished = [c for c in progress.calls if c[0] == "unit_finished"]
    assert finished == [
        ("unit_finished", 0, 1, "preview.stl", 520, False, "not a model (PNG image with a .stl extension)")
    ]


def test_a_genuine_failure_is_warned_about_and_a_foreign_file_is_not(tmp_path, caplog):
    """1,476 of the 1,480 were files that were never models. Warning on
    those would bury the 4 that matter, so they go to debug and
    everything else is warned about with its path."""
    import logging

    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "preview.stl").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)
    (dest / "hornboy.stl").write_bytes(b"B3dwarf".ljust(80, b"\x00") + b"0000")
    _record_pack(conn, dest, "pack")

    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.thumbnailing"):
        generate_missing_thumbnails(cfg)

    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1
    assert "hornboy.stl" in warned[0] and "no geometry" in warned[0]
    assert not any("preview.stl" in message for message in warned)


def test_a_partial_render_says_what_it_dropped(tmp_path, caplog):
    """head.stl renders now, but it renders MINUS 160 triangles, and
    that was invisible too. The note comes back from the worker for the
    same reason the reasons do."""
    import logging

    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    path = dest / "nan.stl"
    _write_cube_stl(path)
    mesh = stl_mesh.Mesh.from_file(str(path))
    mesh.vectors[2][0] = [np.nan, np.nan, np.nan]
    mesh.save(str(path))
    _record_pack(conn, dest, "pack")

    with caplog.at_level(logging.INFO, logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    assert any("dropped 1 of 12 triangles with non-finite vertices" in r.getMessage() for r in caplog.records)


# --- One oversized model must not end the backfill ---

_KILL_HOOK = """
import os
import signal

target = os.environ.get("OMNICHEST_TEST_KILL_ON_MODEL")
if target:
    import omnichest3d.execution.thumbnailing as t

    _real = t._render_small_and_save_preview

    def _kill_instead(config, model_path, orientation=None, keep_existing=False, **kwargs):
        if model_path.name == target:
            os.kill(os.getpid(), int(os.environ.get("OMNICHEST_TEST_KILL_SIGNAL", signal.SIGKILL)))
        return _real(config, model_path, orientation, keep_existing, **kwargs)

    t._render_small_and_save_preview = _kill_instead
"""


def _arm_worker_kill(tmp_path, monkeypatch, model_name, sig=signal.SIGKILL):
    """Makes one named model SIGKILL the worker that renders it - or end
    it with another signal, `sig`.

    Nothing in the production code knows about this. A `spawn` child is a
    fresh interpreter, so a monkeypatch in the parent never reaches it -
    but the child does inherit the environment and does import
    `sitecustomize` at startup, which is enough to install the hook on
    the real render path. The kill is therefore the real thing:
    SIGKILL, no exception, the pool discovering a dead worker exactly as
    the OOM killer leaves it.
    """
    hook_dir = tmp_path / "kill_hook"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(_KILL_HOOK)
    monkeypatch.setenv("PYTHONPATH", str(hook_dir))
    monkeypatch.setenv("OMNICHEST_TEST_KILL_ON_MODEL", model_name)
    monkeypatch.setenv("OMNICHEST_TEST_KILL_SIGNAL", str(int(sig)))


def test_a_killed_worker_costs_its_models_not_the_backfill(tmp_path, monkeypatch):
    """An OOM kill is not an exception - the worker dies with SIGKILL,
    concurrent.futures marks the pool broken, and the very next submit
    raises. Each worker is a pool of its own holding one model, so the
    model that killed it is the only one it costs.
    """
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(8):
        _write_cube_stl(dest / f"cube{i}.stl")
    _write_cube_stl(dest / "killer.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_kill(tmp_path, monkeypatch, "killer.stl")

    result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 9  # every model accounted for
    rendered = {
        row[0]
        for row in conn.execute(
            "SELECT m.relative_path FROM models m JOIN thumbnails t ON t.model_id = m.id"
        )
    }
    failures = dict(
        conn.execute("SELECT m.relative_path, f.detail FROM models m "
                     "JOIN thumbnail_failures f ON f.model_id = m.id")
    )

    assert failures.keys() == {"killer.stl"}
    assert "render worker was killed" in failures["killer.stl"]
    assert rendered == {f"cube{i}.stl" for i in range(8)}


class _LateExitCode:
    """A dead worker whose exit code the pool's own thread collected: the
    first reads find nothing, then the code is there. `after` None never
    has it."""

    def __init__(self, after: int | None) -> None:
        self.after = after
        self.reads = 0

    def join(self, timeout: float | None = None) -> None:
        pass

    @property
    def exitcode(self) -> int | None:
        self.reads += 1
        if self.after is None or self.reads <= self.after:
            return None
        return -signal.SIGKILL


def _workers_with(process: _LateExitCode):
    workers = thumbnailing_mod._WatchedWorkers.__new__(thumbnailing_mod._WatchedWorkers)
    workers.pools = [SimpleNamespace(_processes={4242: process})]
    return workers


def test_a_dead_workers_exit_code_is_asked_for_until_it_is_there():
    """The pool's own thread joins a dead worker as this does, and when it collects
    the code first, this one's join finds nothing for a moment. Asked once, a worker
    the out-of-memory killer ended was written down as "died (cause unknown)" about
    once in a hundred under load, and
    test_a_killed_worker_costs_its_models_not_the_backfill failed now and then in
    the full suite."""
    late = _LateExitCode(after=3)
    assert _workers_with(late)._exitcode(0) == -signal.SIGKILL
    assert late.reads == 4


def test_a_dead_worker_whose_exit_code_never_comes_is_given_up_on(monkeypatch):
    """The wait still has its end: no code within _KILLED_EXIT_SECONDS is
    None, which is said as "died (cause unknown)"."""
    monkeypatch.setattr(thumbnailing_mod, "_KILLED_EXIT_SECONDS", 0.05)
    never = _LateExitCode(after=None)
    started = time.monotonic()
    assert _workers_with(never)._exitcode(0) is None
    assert time.monotonic() - started < 1.0
    assert never.reads > 1


@pytest.mark.parametrize(
    ("exitcode", "words"),
    [
        (-signal.SIGSEGV, "crashed (segmentation fault)"),
        (-signal.SIGBUS, "crashed (bus error)"),
        (-signal.SIGABRT, "crashed (abort)"),
        (-signal.SIGKILL, "was killed (out of memory?)"),
        (-signal.SIGUSR1, "was ended by SIGUSR1"),
        (-200, "was ended by signal 200"),
        (3, "exited with code 3"),
        (None, "died (cause unknown)"),
    ],
)
def test_what_ended_a_worker_is_said_from_its_exit_code(exitcode, words):
    """A worker that dies of a segmentation fault in the reader, with
    memory to spare, must not be reported as killed for want of it."""
    assert thumbnailing_mod.how_it_died(exitcode) == words
    assert thumbnailing_mod._killed_worker(exitcode).detail == f"render worker {words}"


@pytest.mark.parametrize(
    ("exitcode", "stands"),
    [(-signal.SIGSEGV, True), (-signal.SIGABRT, True), (3, True), (-signal.SIGKILL, False), (None, False)],
)
def test_only_a_worker_the_file_crashed_leaves_a_failure_that_stands(exitcode, stands):
    """A crash in the code reading the file is the file's, and stands
    while its bytes do; a kill for memory, or a death with no telling, is
    the machine's, and the model is drawn again."""
    assert thumbnailing_mod._killed_worker(exitcode).stands is stands
    # The kill for memory is counted as one of the machine's stops.
    assert thumbnailing_mod._killed_worker(exitcode).interrupted is (exitcode == -signal.SIGKILL)


def test_a_worker_ended_by_a_signal_of_its_own_is_not_said_to_be_out_of_memory(tmp_path, monkeypatch, caplog):
    """The exit code is read from the dead worker itself. SIGUSR1 ends a
    process as a crash does, without the core dump a real segmentation
    fault would leave behind a test."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(3):
        _write_cube_stl(dest / f"cube{i}.stl")
    _write_cube_stl(dest / "crasher.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_kill(tmp_path, monkeypatch, "crasher.stl", signal.SIGUSR1)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 3
    detail = conn.execute(
        "SELECT f.detail FROM thumbnail_failures f JOIN models m ON m.id = f.model_id "
        "WHERE m.relative_path = 'crasher.stl'"
    ).fetchone()[0]
    assert detail == "render worker was ended by SIGUSR1"
    assert any(
        "a render worker was ended by SIGUSR1 drawing model" in r.getMessage() for r in caplog.records
    )


def test_the_killed_models_are_attempted_again_next_time(tmp_path, monkeypatch):
    """A worker can die of what else the machine was doing, not of the
    model it held: killed for memory, its failure never stands, though
    the content index holds the file."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(6):
        _write_cube_stl(dest / f"cube{i}.stl")
    _write_cube_stl(dest / "killer.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    _arm_worker_kill(tmp_path, monkeypatch, "killer.stl")
    first = generate_missing_thumbnails(cfg)
    lost = first.skipped_count
    assert lost == 1  # the killer alone

    monkeypatch.delenv("OMNICHEST_TEST_KILL_ON_MODEL")
    second = generate_missing_thumbnails(cfg)

    # Only what the first pass lost is attempted again - the models it
    # did finish are not re-rendered - and all of it renders now.
    assert second.processed_models == lost
    assert second.rendered_count == lost
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 7
    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0


def test_a_pool_that_breaks_with_nothing_in_flight_is_rebuilt(tmp_path, monkeypatch):
    """The exact line the item is about. A worker can be killed while
    idle, and then nothing in `pending` ever raises - the break is
    learned about at the next submit, which used to sit outside the try
    that caught the same exception from a future.
    """
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 6)

    real_executor = thumbnailing_mod.ProcessPoolExecutor
    state = {"pools": 0}

    class BreaksOnceOnSubmit(real_executor):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            state["pools"] += 1
            # Only the first pool refuses, and only once, so the retry
            # inside submit_next has somewhere to succeed.
            self._refusals = 1 if state["pools"] == 1 else 0

        def submit(self, *args, **kwargs):
            if self._refusals:
                self._refusals -= 1
                raise BrokenProcessPool("simulated: a worker was killed while idle")
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(thumbnailing_mod, "ProcessPoolExecutor", BreaksOnceOnSubmit)

    result = generate_missing_thumbnails(cfg)

    # One pool a worker, and the broken one replaced, not propagated.
    assert state["pools"] == cfg.thumbnail_workers + 1
    assert result.rendered_count == 6  # and every model still rendered
    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0


# --- A render held to a time limit ---

_HANG_HOOK = """
import os
import time

target = os.environ.get("OMNICHEST_TEST_HANG_ON_MODEL")
if target:
    import omnichest3d.execution.thumbnailing as t
    from omnichest3d.rendering import mesh_render

    _real = t._render_small_and_save_preview
    always = os.environ.get("OMNICHEST_TEST_HANG_EVEN_PLAIN") == "1"
    plain_seconds = float(os.environ.get("OMNICHEST_TEST_PLAIN_SECONDS", "0"))
    slow_name, _, slow_seconds = os.environ.get("OMNICHEST_TEST_SLOW_MODEL", "").partition(":")
    begun_log = os.environ.get("OMNICHEST_TEST_BEGUN_LOG")
    partial = os.environ.get("OMNICHEST_TEST_HANG_WITH_PARTIAL") == "1"

    def _hang_instead(config, model_path, orientation=None, keep_existing=False, **kwargs):
        if begun_log:
            with open(begun_log, "a") as log:
                log.write(model_path.name + "\\n")
        if model_path.name == target:
            if always or not mesh_render._PLAIN_SHADING.get():
                if partial:
                    # As _write_preview leaves it when killed mid-write.
                    img = model_path.parent / "_img_"
                    img.mkdir(exist_ok=True)
                    (img / ("." + model_path.stem + ".jpg." + str(os.getpid()) + ".partial")).write_bytes(b"half")
                while True:
                    time.sleep(60)
            time.sleep(plain_seconds)
        if model_path.name == slow_name:
            time.sleep(float(slow_seconds))
        return _real(config, model_path, orientation, keep_existing, **kwargs)

    t._render_small_and_save_preview = _hang_instead
"""


def _arm_worker_hang(
    tmp_path, monkeypatch, model_name, *, even_plain=False, plain_seconds=0.0, slow=None, floor=3.0, partial=False
):
    """Makes one named model hang the worker that renders it - for ever,
    or (by default) only until it is drawn with plain shading, as the
    real model that held two workers for four hours did; drawn plain, it
    takes `plain_seconds` first. `slow` is (name, seconds), a model that
    takes that long however it is drawn. With `partial`, the hung model
    first leaves a half-written preview, as a kill in _write_preview
    would. Installed in the spawned
    workers the way _arm_worker_kill is; the clock is the parent's, so
    the limit is lowered here, in the parent, to `floor` seconds. The
    path returned lists each model a worker began, a line each time."""
    hook_dir = tmp_path / "hang_hook"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(_HANG_HOOK)
    begun = tmp_path / "begun.txt"
    monkeypatch.setenv("PYTHONPATH", str(hook_dir))
    monkeypatch.setenv("OMNICHEST_TEST_HANG_ON_MODEL", model_name)
    monkeypatch.setenv("OMNICHEST_TEST_BEGUN_LOG", str(begun))
    if even_plain:
        monkeypatch.setenv("OMNICHEST_TEST_HANG_EVEN_PLAIN", "1")
    if plain_seconds:
        monkeypatch.setenv("OMNICHEST_TEST_PLAIN_SECONDS", str(plain_seconds))
    if slow:
        monkeypatch.setenv("OMNICHEST_TEST_SLOW_MODEL", f"{slow[0]}:{slow[1]}")
    if partial:
        monkeypatch.setenv("OMNICHEST_TEST_HANG_WITH_PARTIAL", "1")
    monkeypatch.setattr(thumbnailing_mod, "RENDER_TIME_FLOOR_SECONDS", floor)
    monkeypatch.setattr(thumbnailing_mod, "RENDER_SECONDS_PER_MB", 0.0)
    monkeypatch.setattr(thumbnailing_mod, "_WATCH_SECONDS", 0.2)
    return begun


def _begun(log):
    """How many times a worker began each model, from _arm_worker_hang's log."""
    return collections.Counter(log.read_text().split())


def _rendered_and_failed(conn):
    rendered = {
        row[0] for row in conn.execute("SELECT m.relative_path FROM models m JOIN thumbnails t ON t.model_id = m.id")
    }
    failed = dict(
        conn.execute("SELECT m.relative_path, f.detail FROM models m JOIN thumbnail_failures f ON f.model_id = m.id")
    )
    return rendered, failed


def test_a_render_s_time_limit_is_per_mb_of_the_mesh_the_file_holds():
    """Models' 360 MB Spyro.OBJ, stuck in one edge walk, was given 2 h 40
    min and then 5 h 20 min plain by the memory weight (5 for OBJ). Its
    mesh weight is 2: 70 minutes, then 140. STL is as it was, and a
    SketchUp file, drawn from its picture, keeps its hundredth."""
    limit = thumbnailing_mod._time_limit
    assert limit({"size_bytes": 100_000_000, "ext": "stl"}) == 600 + 100 * 5
    assert limit({"size_bytes": 360_000_000, "ext": "obj"}) == 600 + 720 * 5
    assert limit({"size_bytes": 360_000_000, "ext": ".OBJ"}, plain=True) == 2 * (600 + 720 * 5)
    assert limit({"size_bytes": 26_000_000, "ext": "blend"}) == pytest.approx(600 + 286 * 5)
    assert limit({"size_bytes": 40_000_000, "ext": "fbx"}) == pytest.approx(600 + 120 * 5)
    assert limit({"size_bytes": 1_400_000_000, "ext": "skp"}) == pytest.approx(600 + 14 * 5)


def test_a_render_over_its_time_limit_is_drawn_again_plain(tmp_path, monkeypatch, caplog):
    """A worker held for hours by one model, with nothing to stop it. Its
    worker is killed at the limit and the model drawn again with plain
    shading; the other worker draws on: nothing is lost."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(6):
        _write_cube_stl(dest / f"cube{i}.stl")
    _write_cube_stl(dest / "stuck.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl")

    with caplog.at_level("INFO", logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    rendered, failed = _rendered_and_failed(conn)
    assert result.processed_models == 7  # each counted once, the retry too
    assert failed == {}
    assert rendered == {"stuck.stl", *(f"cube{i}.stl" for i in range(6))}
    assert "stuck.stl) took longer than 1 minute to draw, so its worker was stopped; drawing it again" in caplog.text
    assert "shared the pool" not in caplog.text and "died" not in caplog.text


def test_a_render_out_of_time_twice_is_recorded_and_the_pass_goes_on(tmp_path, monkeypatch, caplog):
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(4):
        _write_cube_stl(dest / f"cube{i}.stl")
    _write_cube_stl(dest / "stuck.stl")
    _record_pack(conn, dest, "pack")
    begun = _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl", even_plain=True, partial=True)

    with caplog.at_level("INFO", logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    rendered, failed = _rendered_and_failed(conn)
    assert _begun(begun)["stuck.stl"] == 2  # once as it is, once plain
    # Each kill's half-written preview went with it.
    assert not list((dest / "_img_").glob("*.partial"))
    stopped_plain = (
        "took longer than 1 minute to draw with simpler shading, so its worker was stopped; recorded as failed"
    )
    assert f"stuck.stl) {stopped_plain}" in caplog.text
    assert result.processed_models == 5
    assert failed == {"stuck.stl": "took longer than 1 minute to draw, even with simpler shading"}
    assert rendered == {f"cube{i}.stl" for i in range(4)}
    assert conn.execute("SELECT reason FROM thumbnail_failures").fetchone()[0] == "render_error"



def test_a_plain_draw_has_twice_the_time(tmp_path, monkeypatch):
    """Plain shading takes out the edge walks, and what is left grows with
    the triangles - Models' 573 MB rider drew plain in 98% of the limit, the
    316 MB Inquisitor in 88%. Here the plain draw takes longer than the
    limit and less than twice it, and used to be recorded *took longer than
    ... even with simpler shading*."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _write_cube_stl(dest / "stuck.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl", plain_seconds=5.0, floor=4.0)

    result = generate_missing_thumbnails(cfg)

    assert _rendered_and_failed(conn) == ({"cube.stl", "stuck.stl"}, {})
    assert result.processed_models == 2


def test_a_stop_costs_only_the_model_stopped(tmp_path, monkeypatch, caplog):
    """The clock's kill broke the one pool all the workers shared, so
    every render in flight started over - on Models, a small model's stop
    cost a 573 MB model 43 minutes of its plain draw. Each worker is a
    pool of its own now: the slow model, drawing beside the stuck one as
    it is stopped, is begun once."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "stuck.stl")
    _write_cube_stl(dest / "slow.stl")
    _record_pack(conn, dest, "pack")
    begun = _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl", slow=("slow.stl", 6.0))
    # Its own limit well past its 6 s, 3 s + 20 MB at a second a MB; the
    # stuck cube's stays 3 s, so it is stopped while the slow one draws.
    monkeypatch.setattr(thumbnailing_mod, "RENDER_SECONDS_PER_MB", 1.0)
    _sized(conn, "slow.stl", 20_000_000)

    with caplog.at_level("INFO", logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    assert _rendered_and_failed(conn) == ({"stuck.stl", "slow.stl"}, {})
    assert result.processed_models == 2
    assert _begun(begun) == {"stuck.stl": 2, "slow.stl": 1}
    assert "stuck.stl) took longer than 1 minute to draw, so its worker was stopped" in caplog.text
    assert "shared the pool" not in caplog.text

def test_the_large_band_is_held_to_the_clock_too(tmp_path, monkeypatch):
    """One at a time at the end of the pass, so a model stuck there held
    the whole backfill, not one worker of four."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("a.stl", "b.stl", "stuck.stl", "big.stl"):
        _write_cube_stl(dest / name)
    _record_pack(conn, dest, "pack")
    _sized(conn, "stuck.stl", 2 * 1024**3)
    _sized(conn, "big.stl", 2 * 1024**3)
    _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl")

    result = generate_missing_thumbnails(cfg)

    rendered, failed = _rendered_and_failed(conn)
    assert result.rendered_count == 4 and failed == {}
    assert rendered == {"a.stl", "b.stl", "stuck.stl", "big.stl"}


def _pause_after_one(cfg, caplog):
    """A backfill on a thread, Paused once its first model is recorded;
    (seconds from the Pause to the end, whether it ended)."""
    cancel = threading.Event()
    stopper = _StopAfter(cancel, 1)
    outcome = {}

    def backfill():
        generate_missing_thumbnails(cfg, on_progress=stopper, cancel=cancel)
        outcome["ended"] = time.monotonic()

    with caplog.at_level("INFO", logger="omnichest3d.execution.thumbnailing"):
        thread = threading.Thread(target=backfill, daemon=True)
        thread.start()
        thread.join(timeout=60)
    assert cancel.is_set()
    return outcome.get("ended", float("inf")) - stopper.pressed_at, not thread.is_alive()


def test_a_pause_stops_the_models_still_drawn_after_its_wait(tmp_path, monkeypatch, caplog):
    """A Pause does not wait for each model being drawn up to its time
    limit, which can be hours. It waits PAUSE_WAIT_SECONDS (10; 2 here)
    and stops the rest, which are drawn in the next pass and leave nothing
    half-written."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    # Two models on two workers, so both are in a worker when the cube's
    # finish presses Pause, whatever order they were listed in.
    _write_cube_stl(dest / "stuck.stl")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl", even_plain=True, partial=True, floor=300.0)
    monkeypatch.setattr(thumbnailing_mod, "PAUSE_WAIT_SECONDS", 2.0)
    before = {child.pid for child in multiprocessing.active_children()}

    seconds, ended = _pause_after_one(cfg, caplog)

    assert ended, "the Pause waited for the stuck render"
    # Its wait, and not the stuck render's 300 s limit: the line below is
    # the event; the bound only says the limit was not what ended it (no
    # assertion on how fast the box was).
    assert 2.0 <= seconds < 300
    assert "(stuck.stl) was still being drawn 2 seconds after the pass was paused or stopped" in caplog.text
    assert _rendered_and_failed(conn) == ({"cube.stl"}, {})  # stopped, so not recorded
    assert not list((dest / "_img_").glob("*.partial"))
    assert {child.pid for child in multiprocessing.active_children()} <= before

    monkeypatch.delenv("OMNICHEST_TEST_HANG_ON_MODEL")
    assert generate_missing_thumbnails(cfg).rendered_count == 1  # the next pass draws it
    assert _rendered_and_failed(conn) == ({"cube.stl", "stuck.stl"}, {})


def test_a_render_that_finishes_inside_the_pause_wait_is_not_stopped(tmp_path, monkeypatch, caplog):
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _write_cube_stl(dest / "slow.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_hang(tmp_path, monkeypatch, "none.stl", slow=("slow.stl", 3.0), floor=300.0)
    monkeypatch.setattr(thumbnailing_mod, "PAUSE_WAIT_SECONDS", 8.0)

    seconds, ended = _pause_after_one(cfg, caplog)

    # The event, not the clock: a render that ends inside the wait is not
    # stopped, so nothing was "still being drawn".
    assert ended
    assert "still being drawn" not in caplog.text
    # Its worker finished and wrote its preview; the thumbnail cannot be
    # handed on as the pass closes, so the next pass draws it.
    assert (dest / "_img_" / "slow.jpg").is_file()
    assert _rendered_and_failed(conn) == ({"cube.stl"}, {})


def test_a_pause_pressed_while_every_worker_draws_is_answered_from_the_press(tmp_path, monkeypatch, caplog):
    """The backfill must not ask for the Pause only after it records a
    model: a Pause pressed while every worker draws would wait for the
    first to finish. Pressed here from outside, as an admin presses it,
    not from a model's finish: the render loop asks for it itself."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "stuck.stl")
    _write_cube_stl(dest / "slow.stl")
    _record_pack(conn, dest, "pack")
    begun = _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl", even_plain=True, slow=("slow.stl", 30.0), floor=300.0)
    monkeypatch.setattr(thumbnailing_mod, "PAUSE_WAIT_SECONDS", 2.0)
    before = {child.pid for child in multiprocessing.active_children()}
    cancel = threading.Event()
    ended = {}

    def backfill():
        generate_missing_thumbnails(cfg, cancel=cancel)
        ended["at"] = time.monotonic()

    with caplog.at_level("INFO", logger="omnichest3d.execution.thumbnailing"):
        thread = threading.Thread(target=backfill, daemon=True)
        thread.start()
        drawing = time.monotonic() + 60
        while time.monotonic() < drawing and not (begun.exists() and len(_begun(begun)) == 2):
            time.sleep(0.1)
        assert _begun(begun) == {"stuck.stl": 1, "slow.stl": 1}
        pressed = time.monotonic()
        cancel.set()
        thread.join(timeout=60)

    assert not thread.is_alive()
    # The wait and a little, not the 28 seconds slow.stl has left.
    assert ended["at"] - pressed < 2.0 + 6
    assert "(stuck.stl) was still being drawn 2 seconds after the pass was paused or stopped" in caplog.text
    assert "(slow.stl) was still being drawn 2 seconds after the pass was paused or stopped" in caplog.text
    assert "thumbnail backfill stopped on request after 0 of 2 model(s)" in caplog.text
    assert _rendered_and_failed(conn) == (set(), {})
    assert {child.pid for child in multiprocessing.active_children()} <= before

    monkeypatch.delenv("OMNICHEST_TEST_HANG_ON_MODEL")
    monkeypatch.delenv("OMNICHEST_TEST_SLOW_MODEL")
    assert generate_missing_thumbnails(cfg).rendered_count == 2  # the next pass draws both
    assert _rendered_and_failed(conn) == ({"stuck.stl", "slow.stl"}, {})


def test_no_model_is_handed_over_once_a_pause_is_pressed(tmp_path, monkeypatch):
    """A Pause seen by the render loop hands no worker another model,
    large or not, so nothing is begun only to be stopped."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("a.stl", "b.stl", "big.stl"):
        _write_cube_stl(dest / name)
    _record_pack(conn, dest, "pack")
    _sized(conn, "big.stl", 2 * 1024**3)  # once the large band, now in its turn
    begun = _arm_worker_hang(tmp_path, monkeypatch, "none.stl")
    cancel = threading.Event()
    cancel.set()

    result = generate_missing_thumbnails(cfg, cancel=cancel)

    assert result.processed_models == 0
    assert not begun.exists()
    assert _rendered_and_failed(conn) == (set(), {})


def test_the_pause_wait_is_ten_seconds():
    """10 seconds: some leeway, while the admin does not wait for too
    long."""
    assert thumbnailing_mod.PAUSE_WAIT_SECONDS == 10.0


def test_only_the_models_own_half_written_preview_is_removed(tmp_path):
    library = tmp_path / "library"
    pack = library / "pack"
    img = pack / "_img_"
    img.mkdir(parents=True)
    names = {".a.jpg.x1.partial", ".a.jpg.x2.partial", ".ab.jpg.x3.partial", "a.jpg", "a.jpg.partial", ".a.jpg.x4"}
    for name in names:
        (img / name).write_bytes(b"x")
    model = {
        "id": 1, "stl_out_path": str(pack), "relative_path": "a.stl",
        "library_path": str(library), "library_read_only": 0,
    }
    clear = thumbnailing_mod._clear_half_written_preview

    # `a.obj`, drawing beside it, has the same preview, and may be writing it.
    clear(model, [{**model, "id": 2, "relative_path": "a.obj"}])
    clear({**model, "library_read_only": 1}, ())
    clear({**model, "library_path": None}, ())
    assert {p.name for p in img.iterdir()} == names

    clear(model, [model])
    assert {p.name for p in img.iterdir()} == names - {".a.jpg.x1.partial", ".a.jpg.x2.partial"}


def test_one_model_on_a_machine_of_several_workers_renders_in_a_pool(tmp_path, monkeypatch):
    """A band of one used to render inside the parent - the server, under
    the WebUI - where no clock can stop it and an OOM kill takes the
    server. Only an installation set to one worker renders there now."""
    cfg = _parallel_config(tmp_path, workers=4)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 1)

    def in_the_parent(*args, **kwargs):
        raise AssertionError("rendered in the parent")

    monkeypatch.setattr(thumbnailing_mod, "_render_serially", in_the_parent)

    assert generate_missing_thumbnails(cfg).rendered_count == 1


def test_an_installation_of_one_worker_renders_under_the_clock(tmp_path, monkeypatch):
    """A machine of 3 CPUs or under 4 GB gets one worker, and one worker
    used to mean rendering in the server itself, where no clock can stop a
    render: this model would have held the backfill for good. An
    installation's Config renders in a pool of one."""
    cfg = dataclasses.replace(_config(tmp_path), thumbnail_workers=1, render_in_workers=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _write_cube_stl(dest / "stuck.stl")
    _record_pack(conn, dest, "pack")
    _arm_worker_hang(tmp_path, monkeypatch, "stuck.stl", even_plain=True)

    result = generate_missing_thumbnails(cfg)

    rendered, failed = _rendered_and_failed(conn)
    assert result.processed_models == 2
    assert rendered == {"cube.stl"}
    assert failed == {"stuck.stl": "took longer than 1 minute to draw, even with simpler shading"}


# --- The three size bands ---


def _sized(conn, relative_path, size_bytes):
    """Rewrites a model's recorded size. The backfill sorts by the number
    in the database, not by a stat, so this is the whole of what makes a
    cube behave like a three-gigabyte model."""
    conn.execute(
        "UPDATE models SET size_bytes = ? WHERE relative_path = ?", (size_bytes, relative_path)
    )
    conn.commit()


class _Order:
    """The names of the models as each starts and finishes, in one list."""

    def __init__(self):
        self.events: list[tuple[str, str]] = []

    def scan_started(self): ...
    def scan_finished(self, total_units, workers): ...

    def unit_started(self, index, total, name, size_bytes):
        self.events.append(("started", name))

    def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
        self.events.append(("finished", name))

    def started(self) -> list[str]:
        return [name for what, name in self.events if what == "started"]


def _three_in_a_pack(tmp_path, cfg, sizes):
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in sizes:
        _write_cube_stl(dest / name)
    _record_pack(conn, dest, "pack")
    for name, size in sizes.items():
        if size is not None:
            _sized(conn, name, size)
    return conn


def test_a_large_model_is_drawn_in_its_turn_beside_what_fits(tmp_path):
    """A large model is no longer held back to the end of the pass. It
    starts in its turn, beside the models being drawn, when they leave it
    the memory."""
    cfg = dataclasses.replace(_parallel_config(tmp_path, workers=2), max_model_bytes=2_000_000_000)
    _three_in_a_pack(tmp_path, cfg, {"a.stl": None, "big.stl": 1_500_000_000, "c.stl": None})
    order = _Order()

    result = generate_missing_thumbnails(cfg, order)

    assert result.rendered_count == 3
    assert order.started() == ["a.stl", "big.stl", "c.stl"]
    # Both workers were handed a model before either finished.
    assert order.events[:2] == [("started", "a.stl"), ("started", "big.stl")]


def test_a_model_that_does_not_fit_waits_and_none_passes_it(tmp_path):
    """The next model waits for the memory it needs, and the ones after it
    wait behind it: c.stl would fit beside a.stl, and is still drawn after
    big.stl, which starts only once a.stl is done."""
    cfg = dataclasses.replace(_parallel_config(tmp_path, workers=2), max_model_bytes=1_000_000_000)
    _three_in_a_pack(tmp_path, cfg, {"a.stl": 400_000_000, "big.stl": 800_000_000, "c.stl": None})
    order = _Order()

    result = generate_missing_thumbnails(cfg, order)

    assert result.rendered_count == 3
    assert order.started() == ["a.stl", "big.stl", "c.stl"]
    assert order.events.index(("finished", "a.stl")) < order.events.index(("started", "big.stl"))


@pytest.mark.parametrize("workers", [1, 2])
def test_a_model_over_the_limit_is_refused_in_its_turn(tmp_path, workers):
    """Refused, or given its picture, where the list puts it, by both paths
    that draw: not after the rest, as the oversized band was."""
    cfg = dataclasses.replace(_config(tmp_path), thumbnail_workers=workers, max_model_bytes=2 * 1024**3)
    _three_in_a_pack(tmp_path, cfg, {"a.stl": None, "b.stl": 5 * 1024**3, "c.stl": None})
    order = _Order()

    result = generate_missing_thumbnails(cfg, order)

    assert (result.rendered_count, result.skipped_by_reason) == (2, {SkipReason.TOO_LARGE.value: 1})
    assert order.started() == ["a.stl", "b.stl", "c.stl"]


def test_the_models_are_listed_library_by_library_then_by_pack_name_then_by_path(tmp_path):
    """The order people look for them in: the libraries in the order
    their thumbnails were started, each one's packs by name as the
    library page sorts them, ignoring case, and each pack's models by
    path as its page lists them. drawing_order sorts a list joined from
    two queries exactly as SQLite does."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    names = ["gamma", "Beta", "alpha", "Émile", "emile", "_under", "Zed", "beta"]
    for name in names:
        dest = _make_dest(tmp_path, name)
        (dest / "b").mkdir()
        for relative in ("b/z.stl", "a.stl", "B.stl"):
            _write_cube_stl(dest / relative)
        _record_pack(conn, dest, name)
    for label, started in (("later", "2026-12-02T10:00:00+00:00"), ("sooner", "2026-12-01T10:00:00+00:00")):
        conn.execute(
            "INSERT INTO library_folders (path, label, origin, added_at, thumbnails_started_at) "
            "VALUES (?, ?, 'page', '2026-11-01T00:00:00+00:00', ?)",
            (str(tmp_path / label), label, started),
        )
    conn.execute(
        "UPDATE packs SET folder_id = (SELECT id FROM library_folders WHERE label = "
        "CASE WHEN display_name IN ('gamma', 'Zed', 'beta') THEN 'sooner' ELSE 'later' END)"
    )
    conn.commit()

    listed = library_db.list_models_missing_thumbnails(conn, ("stl",))

    packs = list(dict.fromkeys(row["pack_name"] for row in listed))
    assert packs == ["beta", "gamma", "Zed", "_under", "alpha", "Beta", "emile", "Émile"]
    assert [row["relative_path"] for row in listed[:3]] == ["B.stl", "a.stl", "b/z.stl"]
    shuffled = random.Random(399).sample(listed, len(listed))
    assert [row["id"] for row in sorted(shuffled, key=library_db.drawing_order)] == [row["id"] for row in listed]


def test_a_model_over_the_ceiling_is_refused_without_being_opened(tmp_path):
    """The one skip reason for which re-attempting is pointless until
    something changes, so it names the size and the limit - both of
    which the operator can act on."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=2 * 1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "fine.stl")
    _write_cube_stl(dest / "enormous.stl")
    _record_pack(conn, dest, "pack")
    _sized(conn, "enormous.stl", 5 * 1024**3)
    (dest / "enormous.stl").unlink()  # never opened, so it need not exist

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    assert result.skipped_by_reason == {SkipReason.TOO_LARGE.value: 1}
    reason, detail = conn.execute(
        "SELECT f.reason, f.detail FROM thumbnail_failures f JOIN models m ON m.id = f.model_id "
        "WHERE m.relative_path = 'enormous.stl'"
    ).fetchone()
    assert reason == "too_large"
    # In memory: what the model needs, and what one render may use - the
    # 2 GiB model limit's 3.33 GB.
    assert detail.startswith("5.37 GB model, needs about 32.21 GB of memory to render (a .stl needs about 6.0x")
    assert "over the 12.88 GB one render may use here" in detail


def _oversized_3mf(tmp_path, *, with_picture=True, orientation=None):
    """A 3MF recorded as 5 GB - 125 GB to render at the format's 25x -
    against a 2 GB ceiling: the shape of two real Bambu files, each
    carrying six plate pictures."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=2 * 1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    if with_picture:
        _write_3mf_with_embedded_thumbnail(dest / "Helmet - Bambu Studio Project.3mf")
    else:
        with zipfile.ZipFile(dest / "Helmet - Bambu Studio Project.3mf", "w") as z:
            z.writestr("[Content_Types].xml", _THREEMF_CONTENT_TYPES)
            z.writestr("3D/3dmodel.model", _THREEMF_MODEL_XML)
    _record_pack(conn, dest, "pack")
    _sized(conn, "Helmet - Bambu Studio Project.3mf", 5 * 1024**3)
    if orientation:
        conn.execute("UPDATE models SET orientation = ?", (orientation,))
    conn.commit()
    return cfg, conn, dest


def _failure(conn):
    return conn.execute("SELECT reason, detail FROM thumbnail_failures").fetchone()


def test_an_oversized_3mf_is_given_the_picture_it_carries(tmp_path, monkeypatch):
    """The limit exists to keep a MESH that cannot fit from killing the
    pass. A 3MF's own picture is one small zip entry, so it is taken
    instead of the model being refused - and the mesh is never read."""
    import omnichest3d.rendering.threemf_thumbnail as threemf_mod

    def no_mesh(*args, **kwargs):
        raise AssertionError("the mesh of an oversized model must not be read")

    monkeypatch.setattr(threemf_mod, "render_3mf_mesh_thumbnail", no_mesh)
    cfg, conn, dest = _oversized_3mf(tmp_path)

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    assert result.skipped_count == 0
    assert _failure(conn) is None
    assert (dest / "_img_" / "Helmet - Bambu Studio Project.jpg").is_file()


def test_an_oversized_blend_is_given_the_thumbnail_blender_saved(tmp_path, monkeypatch):
    """Asked: 128 of one library's 131 over-limit `.blend` files carry
    one. The mesh route (assimp) is never entered."""
    import struct

    import omnichest3d.execution.thumbnailing as thumb_mod

    def no_mesh(*args, **kwargs):
        raise AssertionError("the mesh of an oversized model must not be read")

    monkeypatch.setitem(thumb_mod._RENDERERS, "blend", no_mesh)
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=2 * 1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    pixels = bytes((255, 0, 0, 255)) * 2 + bytes((0, 0, 255, 255)) * 2
    test = struct.pack("<ii", 2, 2) + pixels
    dna = b"SDNA" + bytes(12)
    blocks = b"TEST" + struct.pack("<iQii", len(test), 1, 0, 1) + test
    blocks += b"DNA1" + struct.pack("<iQii", len(dna), 2, 0, 1) + dna + b"ENDB"
    (dest / "Bard.blend").write_bytes(b"BLENDER-v280" + blocks)
    _record_pack(conn, dest, "pack")
    _sized(conn, "Bard.blend", 1024**3)  # weighed 23.3x: far over 2 GB
    conn.commit()

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1 and result.skipped_count == 0
    assert (dest / "_img_" / "Bard.jpg").is_file()


def test_an_oversized_3mf_with_no_picture_is_refused_and_says_so(tmp_path):
    cfg, conn, _dest = _oversized_3mf(tmp_path, with_picture=False)

    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {SkipReason.TOO_LARGE.value: 1}
    reason, detail = _failure(conn)
    assert reason == "too_large"
    assert "one render may use here (75% of this machine's memory); and nothing to use instead - " in detail
    assert detail.endswith("no preview image in the file")


def test_an_oversized_3mf_with_a_saved_orientation_is_refused(tmp_path):
    """A turn is applied to the mesh; a flat picture cannot be rotated
    in three dimensions - and the refusal says so, since that is the one
    reason here the admin chose."""
    cfg, conn, _dest = _oversized_3mf(tmp_path, orientation="1,0,0,0,0,-1,0,1,0")

    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {SkipReason.TOO_LARGE.value: 1}
    assert "its saved orientation needs the model itself" in _failure(conn)[1]


def test_the_ceiling_is_measured_in_what_the_format_costs_to_render(tmp_path):
    """Both size thresholds were calibrated on binary STL, whose 50
    bytes per triangle is a fixed rate. An ASCII OBJ of the same size
    holds several times more triangles, so it is weighted before either
    threshold applies - otherwise the file that measures safest is the
    one that kills the pool (config.RENDER_SIZE_WEIGHTS)."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=int(1.2 * 1024**3))
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "same_size.stl")
    (dest / "same_size.obj").write_bytes(b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    _record_pack(conn, dest, "pack")
    _sized(conn, "same_size.stl", 1024**3)
    _sized(conn, "same_size.obj", 1024**3)

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1, "the STL of the same size is nowhere near the ceiling"
    assert result.skipped_by_reason == {SkipReason.TOO_LARGE.value: 1}
    detail = conn.execute(
        "SELECT f.detail FROM thumbnail_failures f JOIN models m ON m.id = f.model_id "
        "WHERE m.relative_path = 'same_size.obj'"
    ).fetchone()[0]
    # Without the middle clause a 1.07 GB model refused against a 7.73 GB
    # limit reads as a contradiction - so it says what the file costs.
    assert detail.startswith("1.07 GB model, needs about 8.38 GB of memory to render (a .obj needs about 7.8x")
    assert "over the 7.73 GB one render may use here" in detail


def test_a_weighted_format_is_over_the_limit_where_an_stl_of_its_size_is_not(tmp_path):
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "chunky.obj").write_bytes(b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    (dest / "ordinary.stl").write_bytes(b"")
    _record_pack(conn, dest, "pack")
    _sized(conn, "chunky.obj", 800 * 1024**2)  # 1.04 GiB of STL-equivalent
    _sized(conn, "ordinary.stl", 800 * 1024**2)

    over = _over_the_limit_of(conn, cfg, ("stl", "obj"))

    assert over == {"chunky.obj": True, "ordinary.stl": False}


def test_a_3mf_is_weighed_by_what_its_geometry_costs_not_by_its_zip(tmp_path):
    """`3mf` had no entry, so the table fell through to 1.0 and the
    guard compared the COMPRESSED size - while the 3D viewer weighed the
    same format at 18x. A thumbnail-less 3MF of tens of megabytes was
    rendered in the ordinary parallel band, where an OOM kill takes the
    whole in-flight window with it."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "plate.3mf").write_bytes(b"PK\x03\x04")
    (dest / "ordinary.stl").write_bytes(b"")
    _record_pack(conn, dest, "pack")
    _sized(conn, "plate.3mf", 200 * 1024**2)  # 1.27 GiB of STL-equivalent
    _sized(conn, "ordinary.stl", 200 * 1024**2)

    over = _over_the_limit_of(conn, cfg, ("stl", "3mf"))

    assert over == {"ordinary.stl": False, "plate.3mf": True}


def test_an_fbx_is_estimated_at_a_gigabyte_and_42_times_its_size(tmp_path, monkeypatch):
    """Not 70x its size, a small file's ratio, where loading the reader is
    most of the cost. Fifteen FBX of 0.17 to 0.33 GB drew in 2.0 to 11.7
    GB, and 52 more of 16 to 352 MB at most 1 GB and 39x. At the 23.5 GB a
    32 GB machine gives one render, an FBX of 0.43 GB is drawn (19 GB,
    where 70x says 30 GB) and one of 0.89 GB is refused (38 GB)."""
    monkeypatch.setattr(config_module, "ufbx_built", lambda: False)  # assimp reads them
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=int(23.5e9 / 6.0))
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("small.fbx", "jesus.fbx", "machinery.fbx"):
        (dest / name).write_bytes(b"Kaydara FBX Binary  \0")
    _record_pack(conn, dest, "pack")
    _sized(conn, "small.fbx", 16_000_000)
    _sized(conn, "jesus.fbx", 430_000_000)
    _sized(conn, "machinery.fbx", 890_000_000)

    over = _over_the_limit_of(conn, cfg, ("fbx",))

    assert over == {"jesus.fbx": False, "machinery.fbx": True, "small.fbx": False}
    jesus = _listed(conn, ("fbx",), "jesus.fbx")
    assert thumbnailing_mod._stl_equivalent_bytes(jesus) * 6.0 == pytest.approx(1e9 + 42 * 430e6, rel=1e-6)


def test_an_fbx_read_by_ufbx_is_estimated_at_a_gigabyte_and_12_times_its_size(tmp_path):
    """Ufbx reads FBX in a third of assimp's memory or less - 1,583 real
    files peaked at 0.95 GB and at most 9x their size. At 23.5 GB, an FBX
    of 0.89 GB that 42x refuses is drawn (11.7 GB), and one of 0.35 GB
    too."""
    assert config_module.ufbx_built(), "scripts/check.sh builds the reader"
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=int(23.5e9 / 6.0))
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("t34.fbx", "machinery.fbx"):
        (dest / name).write_bytes(b"Kaydara FBX Binary  \0")
    _record_pack(conn, dest, "pack")
    _sized(conn, "t34.fbx", 350_000_000)
    _sized(conn, "machinery.fbx", 890_000_000)

    over = _over_the_limit_of(conn, cfg, ("fbx",))

    assert over == {"machinery.fbx": False, "t34.fbx": False}
    machinery = _listed(conn, ("fbx",), "machinery.fbx")
    assert thumbnailing_mod._stl_equivalent_bytes(machinery) * 6.0 == pytest.approx(1e9 + 12 * 890e6, rel=1e-6)


def _listed(conn, exts, relative_path):
    return next(m for m in library_db.list_models_missing_thumbnails(conn, exts) if m["relative_path"] == relative_path)


def _over_the_limit_of(conn, cfg, exts):
    """{path: over the render limit} for each model the backfill would draw."""
    return {
        m["relative_path"]: thumbnailing_mod._over_the_limit(cfg, m)
        for m in library_db.list_models_missing_thumbnails(conn, exts)
    }


def _row(ext, size_bytes, path=None):
    row = {"ext": ext, "size_bytes": size_bytes, "relative_path": f"m.{ext}"}
    if path is not None:
        row.update(stl_out_path=str(path.parent), relative_path=path.name)
    return row


def test_a_model_is_handed_out_only_beside_what_leaves_it_the_memory():
    """A 1 GB STL needs 6 GB, and four at once are more than a small
    machine has. Each waits for the memory its estimate needs, within the
    render limit; with nothing drawn, or no limit, it goes."""
    cfg = Config.from_env(FOLDERS)
    cfg = dataclasses.replace(cfg, max_model_bytes=1_000_000_000, measure_memory=False)
    drawing = [_row("stl", 400_000_000), _row("obj", 300_000_000)]  # 0.4 + 0.39 GB of STL-equivalent

    assert thumbnailing_mod._fits_beside(cfg, _row("stl", 200_000_000), drawing)
    assert not thumbnailing_mod._fits_beside(cfg, _row("stl", 300_000_000), drawing)
    assert thumbnailing_mod._fits_beside(cfg, _row("stl", 900_000_000), [])
    assert thumbnailing_mod._fits_beside(dataclasses.replace(cfg, max_model_bytes=0), _row("stl", 9e9), drawing)


@pytest.mark.parametrize("limit", [1_000_000_000, 0], ids=["a limit", "no limit"])
def test_a_model_the_machine_stopped_while_drawn_is_drawn_alone(limit):
    """Nothing beside it, so the memory of a second kill was its own; with
    no limit too, as only the limit's off."""
    cfg = dataclasses.replace(Config.from_env(FOLDERS), max_model_bytes=limit, measure_memory=False)
    stopped = {**_row("stl", 1_000), "stopped_before": 1}
    small = {**_row("stl", 1_000), "stopped_before": 0}

    assert thumbnailing_mod._fits_beside(cfg, stopped, [])
    assert not thumbnailing_mod._fits_beside(cfg, stopped, [small])
    assert not thumbnailing_mod._fits_beside(cfg, small, [stopped])
    assert thumbnailing_mod._fits_beside(cfg, small, [small])


def test_models_that_fit_only_one_at_a_time_are_all_drawn(tmp_path):
    """The wait ends when a model is recorded: four cubes on two workers,
    with a limit that holds one cube at a time, are all drawn."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _pack_of_cubes(tmp_path, conn, "pack", 4)
    cube = (dest / "cube0.stl").stat().st_size
    cfg = dataclasses.replace(cfg, max_model_bytes=cube + cube // 2)

    result = generate_missing_thumbnails(cfg)

    assert (result.processed_models, result.rendered_count) == (4, 4)


def test_a_text_stl_is_weighed_by_the_triangles_it_holds(tmp_path, monkeypatch):
    """A text STL takes 263 bytes a triangle against binary's 50: Models'
    1.83 GB text statue peaked at 2.21 GB, where a binary STL of its
    size needs six times that. Told by its first bytes, from
    TEXT_STL_CHECKED_FROM_BYTES."""
    monkeypatch.setattr(thumbnailing_mod, "TEXT_STL_CHECKED_FROM_BYTES", 0)
    thumbnailing_mod._is_text_stl.cache_clear()
    text = tmp_path / "text.stl"
    text.write_text(
        "solid t\n facet normal 0 0 1\n  outer loop\n   vertex 0 0 0\n   vertex 1 0 0\n   vertex 0 1 0\n"
        "  endloop\n endfacet\nendsolid t\n"
    )
    binary = tmp_path / "binary.stl"
    _write_cube_stl(binary)

    assert thumbnailing_mod._stl_equivalent_bytes(_row("stl", 1_000_000, text)) == 250_000
    assert thumbnailing_mod._stl_equivalent_bytes(_row("stl", 1_000_000, binary)) == 1_000_000
    assert thumbnailing_mod._stl_equivalent_bytes(_row("stl", 1_000_000)) == 1_000_000  # nowhere to look


def test_no_ceiling_means_nothing_is_refused_for_size(tmp_path):
    """0 is "no ceiling", not "refuse everything" - and it is what a
    machine that will not say how much memory it has produces."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=0)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "huge.stl")
    _record_pack(conn, dest, "pack")
    _sized(conn, "huge.stl", 9 * 1024**3)

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    assert result.skipped_by_reason == {}


# --- Two stores, two formats ---


def _only_blob(conn):
    return conn.execute("SELECT thumbnail_data FROM images.thumbnails").fetchone()[0]


def test_the_stored_thumbnail_is_webp_with_its_alpha(tmp_path):
    """WebP because nothing but this tool reads the BLOB, so the format
    is free: 43,482 bytes as PNG against 8,951 as WebP over 40 real
    thumbnails, which at 635,230 models is ~27 GB against ~5.7 GB. Alpha
    stays because the renderer crops to it and the page colour is what
    shows through."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 1)

    generate_missing_thumbnails(cfg)

    blob = _only_blob(conn)
    assert blob.startswith(b"RIFF") and blob[8:12] == b"WEBP"
    with Image.open(io.BytesIO(blob)) as image:
        assert image.format == "WEBP"
        assert image.size == (THUMBNAIL_SIZE_PX, THUMBNAIL_SIZE_PX)
        assert image.convert("RGBA").getchannel("A").getextrema()[0] == 0  # really transparent


def test_the_stored_thumbnail_is_much_smaller_than_the_png_it_replaces(tmp_path):
    """The whole point of the item, asserted on a real render rather than
    on the measurement it was decided from."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 1)

    generate_missing_thumbnails(cfg)

    blob = _only_blob(conn)
    with Image.open(io.BytesIO(blob)) as image:
        as_png = io.BytesIO()
        image.save(as_png, format="PNG")
    assert len(blob) < len(as_png.getvalue())


def test_the_preview_on_disk_is_a_jpeg(tmp_path):
    """JPEG because this file is NOT this tool's alone - it exists so a
    person can open the share in Explorer or a file manager over SMB, and
    WebP is still not universal there."""
    cfg = _config(tmp_path, save_full_size_previews=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")

    generate_missing_thumbnails(cfg)

    preview = dest / IMG_FOLDER_NAME / "cube.jpg"
    assert preview.read_bytes().startswith(b"\xff\xd8\xff")
    with Image.open(preview) as image:
        assert image.format == "JPEG"
        # Read at call time, from the module that rendered it: the suite
        # renders at 320 rather than the shipped 1024 (tests/conftest.py),
        # and the name imported at the top of this file is still 1024.
        size = thumbnailing_mod.PREVIEW_SIZE_PX
        assert image.size == (size, size)


def test_the_preview_is_flattened_onto_the_colour_the_page_puts_behind_it(tmp_path):
    """A JPEG has no alpha, so what it is composited onto has to be what
    the transparent WebP beside it shows through to - otherwise the hover
    panel changes tone the moment the large version arrives. A bare
    .convert("RGB") would give a black rectangle with a model-shaped hole
    in it."""
    cfg = _config(tmp_path, save_full_size_previews=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")

    generate_missing_thumbnails(cfg)

    with Image.open(dest / IMG_FOLDER_NAME / "cube.jpg") as image:
        corner = image.convert("RGB").getpixel((0, 0))
    # JPEG is lossy, so the corner is near the colour rather than on it.
    assert all(abs(channel - expected) <= 4 for channel, expected in zip(corner, PREVIEW_BACKGROUND, strict=True))


# --- Never write through a link ---


def test_a_preview_that_is_a_link_out_of_the_library_is_replaced_not_written_through(tmp_path):
    """An archive can hold `_img_/<stem>.jpg -> <a database>`, whose
    target the backfill after the run must not overwrite. The preview is
    written beside and renamed over the top, which replaces the link
    itself."""
    cfg = _config(tmp_path, save_full_size_previews=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    pack_id = _record_pack(conn, dest, "pack")
    victim = tmp_path / "victim-outside-library.db"
    victim.write_bytes(b"SQLite format 3\x00 a server's accounts")
    (dest / IMG_FOLDER_NAME).mkdir()
    (dest / IMG_FOLDER_NAME / "cube.jpg").symlink_to(victim)

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    assert victim.read_bytes() == b"SQLite format 3\x00 a server's accounts"
    preview = dest / IMG_FOLDER_NAME / "cube.jpg"
    assert not preview.is_symlink()
    assert preview.read_bytes().startswith(b"\xff\xd8\xff")
    # A link was never a preview, so what replaces it has the library mode.
    assert preview.stat().st_mode & 0o777 == 0o666
    assert not list((dest / IMG_FOLDER_NAME).glob("*.partial"))
    model = library_db.list_models(conn, pack_id)[0]
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None


def test_nothing_is_written_through_a_linked_img_folder(tmp_path, caplog):
    """A linked `_img_` DIRECTORY would take every preview wherever it
    points. The model still gets its thumbnail; only the file is refused,
    and the log says why."""
    cfg = _config(tmp_path, save_full_size_previews=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    pack_id = _record_pack(conn, dest, "pack")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (dest / IMG_FOLDER_NAME).symlink_to(elsewhere)

    with caplog.at_level("INFO", logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    assert list(elsewhere.iterdir()) == []
    model = library_db.list_models(conn, pack_id)[0]
    assert library_db.get_thumbnail_data(conn, model["id"]) is not None
    assert "full-size preview not written" in caplog.text


def test_nothing_is_written_through_a_linked_parent_folder(tmp_path):
    """A folder inside the pack that is a link out of the library puts
    its `_img_` outside too; the preview is refused rather than written
    there."""
    cfg = _config(tmp_path, save_full_size_previews=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_cube_stl(elsewhere / "cube.stl")
    dest = _make_dest(tmp_path, "pack")
    (dest / "Parts").symlink_to(elsewhere)

    render = thumbnailing_mod._render_small_and_save_preview(
        cfg, dest / "Parts" / "cube.stl", library_root=cfg.stl_out_path
    )

    assert render.image is not None
    assert "full-size preview not written" in render.note
    assert sorted(p.name for p in elsewhere.iterdir()) == ["cube.stl"]


def test_a_preview_that_was_already_there_keeps_its_mode(tmp_path):
    """Writing beside and renaming is a new file, so the old one's mode
    has to be carried over by hand: a pre-existing library keeps its own
    (architecture.md, "Library permissions")."""
    cfg = _config(tmp_path, save_full_size_previews=True)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    (dest / IMG_FOLDER_NAME).mkdir()
    old = dest / IMG_FOLDER_NAME / "cube.jpg"
    old.write_bytes(b"an older render")
    old.chmod(0o640)

    thumbnailing_mod._render_small_and_save_preview(cfg, dest / "cube.stl", library_root=cfg.stl_out_path)

    assert old.read_bytes().startswith(b"\xff\xd8\xff")
    assert old.stat().st_mode & 0o777 == 0o640


# --- What a finished run knows to say ---


def test_counting_what_is_missing_does_not_materialise_it(tmp_path):
    """At target scale the answer is 635,230 rows, and the run summary
    only needs the number."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 3)
    dest = _make_dest(tmp_path, "other")
    (dest / "notes.txt").write_bytes(b"not a model")
    _record_pack(conn, dest, "other")

    assert count_missing_thumbnails(cfg) == 3  # the .txt is not renderable

    generate_missing_thumbnails(cfg)

    assert count_missing_thumbnails(cfg) == 0


def test_a_model_that_failed_to_render_is_still_counted_as_missing(tmp_path):
    """A failure that does not stand - here, of a file the content index
    does not hold - is attempted again, so the run's number has to
    include it or the two would disagree about the same work."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "corrupt.stl").write_bytes(b"this is not an STL at all")
    _record_pack(conn, dest, "pack")
    generate_missing_thumbnails(cfg)

    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 1
    assert count_missing_thumbnails(cfg) == 1


# --- A failure of the same bytes stands ---


def _index(conn, dest):
    """The content index's rows for a pack's files, as a reading of the
    library writes them: a failure stands by their SHA-256."""
    pack_id = conn.execute("SELECT id FROM packs WHERE stl_out_path = ?", (str(dest),)).fetchone()[0]
    files = []
    for path in sorted(dest.rglob("*")):
        if path.is_file() and IMG_FOLDER_NAME not in path.parts:
            data = path.read_bytes()
            files.append(
                IndexedFile(
                    str(path.relative_to(dest)),
                    len(data),
                    path.stat().st_mtime_ns,
                    zlib.crc32(data),
                    hashlib.sha256(data).digest(),
                )
            )
    write_pack_files(conn, pack_id, files)


def _model_id(conn, name):
    return conn.execute("SELECT id FROM models WHERE relative_path = ?", (name,)).fetchone()[0]


def _marked(conn):
    return conn.execute("SELECT COUNT(*) FROM thumbnail_failures WHERE interruptions > 0").fetchone()[0]


def test_an_unchanged_failed_file_is_not_drawn_again(tmp_path):
    """A failed file byte-identical to the one on the disk is skipped.
    Models read its 6,242 failures again on every pass, four minutes of
    it, and the 3.41 GB cane.stl for twenty more."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "corrupt.stl").write_bytes(b"this is not an STL at all")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)

    assert generate_missing_thumbnails(cfg).processed_models == 1
    why = _skip_rows(conn)["corrupt.stl"]

    assert count_missing_thumbnails(cfg) == 0
    assert generate_missing_thumbnails(cfg).processed_models == 0
    assert _skip_rows(conn)["corrupt.stl"] == why  # and it still says why


def test_a_failed_file_that_changed_is_drawn_again(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    model = dest / "fixed.stl"
    model.write_bytes(b"\x00" * 84)  # a valid, empty binary STL
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    generate_missing_thumbnails(cfg)

    _write_cube_stl(model)
    _index(conn, dest)  # the next reading of the library sees it changed
    again = generate_missing_thumbnails(cfg)

    assert (again.processed_models, again.rendered_count) == (1, 1)
    assert _rendered_and_failed(conn) == ({"fixed.stl"}, {})


def test_a_new_drawing_tries_every_failure_once_more(tmp_path, monkeypatch):
    """head.stl's lesson (record_thumbnail_failure): a change to the
    drawing can draw what failed, so it raises DRAWING_VERSION and every
    failure is tried again - once, and then it stands of the new one."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "corrupt.stl").write_bytes(b"this is not an STL at all")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    generate_missing_thumbnails(cfg)

    monkeypatch.setattr(thumbnailing_mod, "DRAWING_VERSION", thumbnailing_mod.DRAWING_VERSION + 1)

    assert count_missing_thumbnails(cfg) == 1
    assert generate_missing_thumbnails(cfg).processed_models == 1
    assert generate_missing_thumbnails(cfg).processed_models == 0


def test_a_refusal_for_size_is_decided_again_every_pass(tmp_path):
    """Not the file's bytes but the render limit, which the Settings page
    can raise, and deciding it again reads nothing."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=100)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)

    assert generate_missing_thumbnails(cfg).skipped_by_reason == {"too_large": 1}
    assert generate_missing_thumbnails(cfg).skipped_by_reason == {"too_large": 1}


def test_a_model_the_server_stopped_in_twice_is_not_drawn_again(tmp_path, monkeypatch):
    """A model can run its worker out of memory and take the server with
    it, and each restart resumes the pass on it. A pass marks each model
    as it hands it out (mark_thumbnail_attempt) and its result replaces
    the mark, so a server that stops leaves it: once is any stop and the
    model is drawn again, twice and it stands."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    cube = _model_id(conn, "cube.stl")
    drawing = thumbnailing_mod.DRAWING_VERSION

    library_db.mark_thumbnail_attempt(conn, cube, drawing=drawing)  # the server stopped once
    assert count_missing_thumbnails(cfg) == 1
    library_db.mark_thumbnail_attempt(conn, cube, drawing=drawing)  # its next pass stopped there too

    assert count_missing_thumbnails(cfg) == 0
    assert generate_missing_thumbnails(cfg).processed_models == 0
    assert _skip_rows(conn)["cube.stl"] == (
        "render_error",
        "the server stopped while drawing it (2 times), unless it is being drawn now",
    )

    monkeypatch.setattr(thumbnailing_mod, "DRAWING_VERSION", drawing + 1)
    assert generate_missing_thumbnails(cfg).rendered_count == 1
    assert _rendered_and_failed(conn) == ({"cube.stl"}, {})


def test_a_model_the_server_stopped_in_once_is_drawn_again(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    library_db.mark_thumbnail_attempt(conn, _model_id(conn, "cube.stl"), drawing=thumbnailing_mod.DRAWING_VERSION)

    assert generate_missing_thumbnails(cfg).rendered_count == 1
    assert _rendered_and_failed(conn) == ({"cube.stl"}, {})


def test_a_model_whose_worker_the_kernel_killed_twice_is_not_drawn_again(tmp_path, monkeypatch):
    """A kill for memory is one of the machine's stops. After the first
    the model is drawn again, alone; a second is then its own doing, and
    stands as a second stop of the server does. Every pass used to read
    it again and run the machine out of memory again."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(3):
        _write_cube_stl(dest / f"cube{i}.stl")
    _write_cube_stl(dest / "killer.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    killer = _model_id(conn, "killer.stl")
    _arm_worker_kill(tmp_path, monkeypatch, "killer.stl")

    assert generate_missing_thumbnails(cfg).rendered_count == 3
    assert count_missing_thumbnails(cfg) == 1
    assert library_db.model_to_render(conn, killer)["stopped_before"] == 1
    second = generate_missing_thumbnails(cfg)
    assert (second.processed_models, second.rendered_count) == (1, 0)

    monkeypatch.delenv("OMNICHEST_TEST_KILL_ON_MODEL")
    assert count_missing_thumbnails(cfg) == 0
    assert generate_missing_thumbnails(cfg).processed_models == 0
    assert _skip_rows(conn)["killer.stl"] == ("render_error", "render worker was killed (out of memory?)")


def test_a_worker_killed_once_and_then_a_failure_of_the_file_start_the_count_over(tmp_path, monkeypatch):
    """Only stops are counted together: a model killed once whose next
    draw fails of its own is a failure as any other, and one killed once
    whose file then changes is counted from one again."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _write_cube_stl(dest / "killer.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    killer = _model_id(conn, "killer.stl")
    _arm_worker_kill(tmp_path, monkeypatch, "killer.stl")
    generate_missing_thumbnails(cfg)

    (dest / "killer.stl").write_bytes(b"other bytes, and not an STL")
    _index(conn, dest)
    library_db.mark_thumbnail_attempt(conn, killer, drawing=thumbnailing_mod.DRAWING_VERSION)
    assert conn.execute("SELECT interruptions FROM thumbnail_failures").fetchone()[0] == 1
    assert count_missing_thumbnails(cfg) == 1

    monkeypatch.delenv("OMNICHEST_TEST_KILL_ON_MODEL")
    generate_missing_thumbnails(cfg)
    assert tuple(conn.execute("SELECT interruptions, drawing FROM thumbnail_failures").fetchone()) == (
        0,
        thumbnailing_mod.DRAWING_VERSION,
    )


def test_a_stop_of_another_drawing_is_not_counted_with_this_ones(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    cube = _model_id(conn, "cube.stl")
    drawing = thumbnailing_mod.DRAWING_VERSION
    library_db.mark_thumbnail_attempt(conn, cube, drawing=drawing)

    monkeypatch.setattr(thumbnailing_mod, "DRAWING_VERSION", drawing + 1)
    library_db.mark_thumbnail_attempt(conn, cube, drawing=drawing + 1)

    assert count_missing_thumbnails(cfg) == 1
    assert _skip_rows(conn)["cube.stl"][1] == "the server stopped while drawing it, unless it is being drawn now"


def test_a_pass_leaves_no_mark_of_what_it_drew_or_failed(tmp_path):
    """Drawn or failed, the result replaces the mark. Stopped, the pass
    takes it back, and the model is drawn as if never begun:
    test_a_pause_stops_the_models_still_drawn_after_its_wait finds no
    failure of the model it stopped."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(4):
        _write_cube_stl(dest / f"cube{i}.stl")
    (dest / "corrupt.stl").write_bytes(b"this is not an STL at all")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)

    generate_missing_thumbnails(cfg)

    assert _marked(conn) == 0
    assert set(_skip_rows(conn)) == {"corrupt.stl"}


def test_the_cli_hint_goes_to_stderr_so_a_json_run_stays_parseable(tmp_path, capsys):
    """`omnichest3d run --format json | jq` has to keep working: the
    report is the command's output and this is advice."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 2)

    cli._hint_at_pending_thumbnails(cfg, extracted_count=1)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "2 models need a thumbnail" in captured.err
    assert "omnichest3d thumbnails" in captured.err


def test_the_cli_says_nothing_when_a_run_accepted_nothing(tmp_path, capsys):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 2)

    cli._hint_at_pending_thumbnails(cfg, extracted_count=0)

    assert capsys.readouterr().err == ""


def test_the_cli_says_nothing_when_there_is_nothing_left_to_render(tmp_path, capsys):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 1)
    generate_missing_thumbnails(cfg)

    cli._hint_at_pending_thumbnails(cfg, extracted_count=1)

    assert capsys.readouterr().err == ""


# --- stopping a backfill ---


class _StopAfter:
    """A ThumbnailProgress that presses Stop once N models have finished."""

    def __init__(self, cancel, after):
        self._cancel = cancel
        self._after = after
        self.finished = 0
        self.pressed_at = float("inf")

    def scan_started(self): ...
    def scan_finished(self, total_units, workers): ...
    def unit_started(self, index, total, name, size_bytes): ...

    def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
        self.finished += 1
        if self.finished == self._after:
            self.pressed_at = time.monotonic()
            self._cancel.set()


def test_a_cancelled_backfill_keeps_what_it_rendered_and_the_next_one_finishes_the_rest(tmp_path):
    """The verification the item asked for, at a size a test can hold:
    stop a backfill part-way, and everything already rendered is in the
    database, nothing is rendered twice, and re-running does exactly the
    remainder.

    Which is the interrupt/resume guarantee this module has always had -
    each render commits on its own - now reachable from a button instead
    of only from `kill`.
    """
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "big pack", 8)
    cancel = threading.Event()

    first = generate_missing_thumbnails(cfg, on_progress=_StopAfter(cancel, 3), cancel=cancel)

    assert first.processed_models == 3
    assert first.rendered_count == 3
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 3

    second = generate_missing_thumbnails(cfg)

    assert second.processed_models == 5  # the remainder, and only the remainder
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 8


def test_a_backfill_cancelled_before_it_starts_renders_nothing(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "big pack", 4)
    cancel = threading.Event()
    cancel.set()

    result = generate_missing_thumbnails(cfg, cancel=cancel)

    # One model, not zero: the check is at the BOTTOM of the loop here,
    # after the render is recorded, because a render is ~0.8 s and can be
    # 90 - checking at the top would throw away the finished item a
    # cancel is most likely to be sitting behind. See cancellation.py.
    assert result.processed_models == 1
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 1


def test_a_cancelled_parallel_backfill_shuts_its_pool_down(tmp_path):
    """Real worker processes, cancelled part-way. The generator holding
    the pool is closed explicitly rather than left to the garbage
    collector, so the pool is gone by the time this returns rather than
    whenever the frame happens to die."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 6)
    cancel = threading.Event()

    result = generate_missing_thumbnails(cfg, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    assert result.processed_models == 2
    assert conn.execute("SELECT COUNT(*) FROM thumbnails").fetchone()[0] == 2
    assert generate_missing_thumbnails(cfg).processed_models == 4


def test_the_result_records_what_the_files_are_not_only_why_they_failed(tmp_path):
    """"328 not a model" names a reason and no subject. They may be PNG
    images and Photoshop documents wearing a .stl extension - which is
    not an error report at all, and must not read as one."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("a.stl", "b.stl"):
        (dest / name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 256)
    (dest / "c.stl").write_bytes(b"8BPS" + b"\x00" * 256)
    _record_pack(conn, dest, "pack")

    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {"not_a_model": 3}
    assert result.skipped_by_detail == {
        "not_a_model": {
            "PNG image with a .stl extension": 2,
            "Photoshop document with a .stl extension": 1,
        }
    }


def test_a_free_text_detail_is_never_used_as_a_grouping_key(tmp_path):
    """An unreadable model's detail carries the exception's own message,
    and a too-large one carries byte counts. Grouped on, either would
    make one row per model - which is the opposite of a summary."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "one.stl").write_bytes(b"solid")
    (dest / "two.stl").write_bytes(b"solid but different")
    _record_pack(conn, dest, "pack")

    result = generate_missing_thumbnails(cfg)

    assert result.skipped_by_reason == {"unreadable": 2}
    assert result.skipped_by_detail == {"unreadable": {"": 2}}


def test_the_skips_split_into_three_questions(tmp_path):
    """Is it a model? Can a picture be got out of it? Did something
    break? Only the last is work, and a single line naming reasons gave
    a reader no way to tell them apart."""
    result = ThumbnailBackfillResult(
        processed_models=375,
        rendered_count=36,
        skipped_by_reason={"not_a_model": 328, "no_preview": 11, "unreadable": 2},
        skipped_by_detail={
            "not_a_model": {
                "PNG image with a .stl extension": 325,
                "Photoshop document with a .stl extension": 3,
            },
            "no_preview": {"a .lys file": 11},
            "unreadable": {"": 2},
        },
        skipped_by_ext={"not_a_model": {".stl": 328}, "no_preview": {".lys": 11}, "unreadable": {".stl": 2}},
    )

    not_models, no_picture, failures = result.skip_buckets()

    assert not_models.count == 328
    assert not not_models.is_a_problem
    # Commonest first, each line a sentence with its count in it.
    assert not_models.title == "328 files are not models, whatever their names say:"
    assert not_models.lines == (
        "325 .stl files holding PNG image data",
        "3 .stl files holding Photoshop document data",
    )
    # Its wording.
    assert no_picture.title == "Could not generate thumbnails from 11 files:"
    assert no_picture.lines == ("11 .lys files with no preview available",)
    assert not no_picture.is_a_problem
    # The one bucket that is work, and the only one phrased as such.
    assert failures.title == "2 failed. Reasons below:"
    assert failures.is_a_problem
    assert failures.lines == ("2 could not be read",)


def test_too_large_says_what_the_limit_is_and_why_it_skips():
    """Asked: "the tool does not say what 'too large' means and why
    files that are too large are skipped". In memory, with the share it
    was set as and where to change it."""
    result = ThumbnailBackfillResult(
        processed_models=3, rendered_count=1, skipped_by_reason={"too_large": 2},
        skipped_by_detail={"too_large": {"": 2}}, skipped_by_ext={"too_large": {".fbx": 2}},
        render_limit=1_868_333_334, render_percent=75.0,
    )

    (failures,) = result.skip_buckets()

    assert failures.title == "2 failed. Reasons below:"
    assert failures.lines == (
        "2 too large for this machine's memory: rendering them would need more than the 11.21 GB "
        "(75% of its memory) one render may use, so they were skipped rather than risk running out "
        "of memory - the share can be changed in Settings",
    )


def test_one_file_reads_as_one_file():
    result = ThumbnailBackfillResult(
        processed_models=2, rendered_count=0,
        skipped_by_reason={"no_preview": 1, "too_large": 1},
        skipped_by_ext={"no_preview": {".max": 1}, "too_large": {".fbx": 1}},
        render_limit=6_100_000_000,
    )

    no_picture, failures = result.skip_buckets()

    assert no_picture.title == "Could not generate a thumbnail from 1 file:"
    assert no_picture.lines == ("1 .max file with no preview available",)
    assert failures.title == "1 failed. Reason below:"
    assert "rendering it would need" in failures.lines[0] and "it was skipped" in failures.lines[0]


def test_an_empty_bucket_is_not_printed(tmp_path):
    result = ThumbnailBackfillResult(
        processed_models=3, rendered_count=2, skipped_by_reason={"not_a_model": 1},
        skipped_by_detail={"not_a_model": {"PNG image with a .stl extension": 1}},
    )

    (only,) = result.skip_buckets()

    assert only.count == 1
    assert not only.is_a_problem
    assert ThumbnailBackfillResult(processed_models=1, rendered_count=1).skip_buckets() == ()


def test_a_preview_already_on_disk_is_kept_and_the_thumbnail_still_comes_back(tmp_path):
    """At the level the rule lives at.

    The backfill renders only for a model with no thumbnail row, and
    such a model's existing preview is either the author's (a fresh
    pack, whose `_img_` folder the archive carried in) or this tool's
    own from before `thumbnails.db` was deleted or reconcile adopted the
    pack. Keeping either is right - and the small BLOB still comes back,
    so the model gets its thumbnail.
    """
    from PIL import Image as PILImage

    cfg = _config(tmp_path)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    img_dir = dest / IMG_FOLDER_NAME
    img_dir.mkdir()
    preview = img_dir / "cube.jpg"
    PILImage.new("RGB", (400, 300), (10, 20, 30)).save(preview, format="JPEG", comment=b"NOT MINE")

    render = thumbnailing_mod._render_small_and_save_preview(
        cfg, dest / "cube.stl", keep_existing=True, library_root=cfg.stl_out_path
    )

    assert render.image is not None, "the model still gets its thumbnail"
    with PILImage.open(preview) as image:
        assert image.info.get("comment") == b"NOT MINE"

    # And without keep_existing - the orientation save's old behaviour,
    # and reconcile's - it is written over, which is what the backfill
    # used to do to every one of them.
    thumbnailing_mod._render_small_and_save_preview(cfg, dest / "cube.stl", library_root=cfg.stl_out_path)
    with PILImage.open(preview) as image:
        assert image.info.get("comment") is None


def test_a_preview_that_is_a_link_is_still_replaced_even_when_keeping_existing(tmp_path):
    """The one thing keep_existing must NOT keep: a preview that is a
    symbolic link is the hazard, not an original, and writing over it is
    how the link is destroyed - `_write_preview` writes a temporary name
    and `os.replace`s it."""
    cfg = _config(tmp_path)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"not a preview")
    img_dir = dest / IMG_FOLDER_NAME
    img_dir.mkdir()
    (img_dir / "cube.jpg").symlink_to(outside)

    thumbnailing_mod._render_small_and_save_preview(
        cfg, dest / "cube.stl", keep_existing=True, library_root=cfg.stl_out_path
    )

    assert not (img_dir / "cube.jpg").is_symlink()
    assert outside.read_bytes() == b"not a preview", "the link's target was written through"


# --- the preview size the suite renders at (tests/conftest.py) --------


def test_the_shipped_preview_size_is_1024(smaller_previews):
    """The suite renders at 320 px to save ~60% of its CPU; this is what
    stops that from quietly becoming the only size anything checks."""
    assert smaller_previews == 1024


def test_every_module_that_binds_the_preview_size_is_patched():
    """Each `from omnichest3d.constants import PREVIEW_SIZE_PX` is its own
    binding, and one the fixture misses renders at 1024 - correct, just
    slow, which is the failure nobody would notice."""
    import sys

    from tests.conftest import TEST_PREVIEW_SIZE_PX

    unpatched = sorted(
        name
        for name, module in list(sys.modules.items())
        if name.startswith("omnichest3d")
        and getattr(module, "PREVIEW_SIZE_PX", TEST_PREVIEW_SIZE_PX) != TEST_PREVIEW_SIZE_PX
    )
    assert unpatched == [], f"bind PREVIEW_SIZE_PX but the fixture does not patch them: {unpatched}"


def test_the_preview_size_reaches_a_spawned_worker(tmp_path):
    """A spawn worker re-imports thumbnailing and would read 1024 from its
    own copy. The size travels as an argument from the process that
    queued the work, and the proof is the full-size preview the WORKER
    wrote to disk."""
    from tests.conftest import TEST_PREVIEW_SIZE_PX

    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "pack", 2)

    assert generate_missing_thumbnails(cfg).rendered_count == 2

    previews = sorted((tmp_path / "stl_out").rglob("_img_/*"))
    assert previews, "no full-size preview was written"
    for preview in previews:
        with Image.open(preview) as image:
            assert image.size == (TEST_PREVIEW_SIZE_PX, TEST_PREVIEW_SIZE_PX), preview


# --- a pack deleted while one of its models renders ---
#
# The backfill does not take the library lock, so Delete Pack can remove
# a pack mid-render. What the render produces afterwards must not outlive
# the model: not a thumbnail row (thumbnails.db has no foreign key back to
# `models`, and the next model filed reuses the id), not a failure row
# (whose foreign key made the write raise, out of the backfill), and not
# a preview on disk (whose folder the writer used to create, parents and
# all - putting the deleted pack's folder back for reconcile to adopt).


class _DeleteOnStart:
    """A ThumbnailProgress that deletes the pack the moment its model is
    dispatched - the row always, and the folder when asked, which is what
    Delete Pack does (files first)."""

    def __init__(self, cfg, pack_id, dest, *, files):
        self._cfg, self._pack_id, self._dest, self._files = cfg, pack_id, dest, files

    def scan_started(self): ...
    def scan_finished(self, total_units, workers): ...

    def unit_started(self, index, total, name, size_bytes):
        if self._files:
            shutil.rmtree(self._dest)
        conn = library_db.connect(self._cfg.config_path)
        library_db.delete_pack(conn, self._pack_id)
        conn.close()

    def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as): ...


def test_a_render_that_lands_after_its_pack_row_went_leaves_nothing(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "cube.stl")
    pack_id = _record_pack(conn, dest, "pack")

    generate_missing_thumbnails(cfg, on_progress=_DeleteOnStart(cfg, pack_id, dest, files=False))

    assert library_db.count_orphaned_images(conn) == 0


def test_a_render_whose_file_went_first_does_not_stop_the_backfill(tmp_path):
    """Files first, then the row - Delete Pack's order. The render fails
    on the missing file, and recording that failure would raise FOREIGN
    KEY constraint failed out of the backfill. A file not there is left
    for the next round, which finds its row gone: nothing is recorded,
    or counted."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    doomed = _make_dest(tmp_path, "doomed")
    _write_cube_stl(doomed / "cube.stl")
    pack_id = _record_pack(conn, doomed, "doomed")

    result = generate_missing_thumbnails(cfg, on_progress=_DeleteOnStart(cfg, pack_id, doomed, files=True))

    assert result.processed_models == 0
    assert _failures_by_reason(conn) == {}
    assert library_db.count_orphaned_images(conn) == 0
    assert not doomed.exists()


def test_a_preview_is_not_written_into_a_pack_folder_deleted_mid_render(tmp_path, monkeypatch):
    """The render has the mesh in memory when the folder goes, so it
    succeeds - and the full-size preview used to recreate the folder."""
    cfg = _config(tmp_path)
    dest = _make_dest(tmp_path, "pack")
    (dest / "sub").mkdir()
    _write_cube_stl(dest / "sub" / "cube.stl")
    real_render = thumbnailing_mod._RENDERERS["stl"]

    def render_then_lose_the_pack(model_path, size, orientation):
        result = real_render(model_path, size, orientation)
        shutil.rmtree(dest)
        return result

    monkeypatch.setitem(thumbnailing_mod._RENDERERS, "stl", render_then_lose_the_pack)

    render = thumbnailing_mod._render_small_and_save_preview(
        cfg, dest / "sub" / "cube.stl", library_root=cfg.stl_out_path
    )

    assert not dest.exists()
    assert render.image is not None  # the row's guard is what drops it
    assert "not written" in render.note


# --- models added while a backfill runs ---


class _AddsAPackMidway:
    """A ThumbnailProgress that files more packs into the library while
    the backfill is rendering - what a run, or an import, does to a
    backfill already in flight - and records what the backfill reports."""

    def __init__(self, add, after=1, cancel=None, stop_after=None):
        self._add = add
        self._after = after
        self._cancel = cancel
        self._stop_after = stop_after
        self.finished: list[tuple[int, int, str]] = []
        self.started: list[tuple[int, int]] = []
        self.more: list[tuple[int, int, int]] = []

    def scan_started(self): ...
    def scan_finished(self, total_units, workers): ...

    def more_found(self, count, completed, total):
        self.more.append((count, completed, total))

    def unit_started(self, index, total, name, size_bytes):
        self.started.append((index, total))

    def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
        self.finished.append((index, total, name))
        # A pass that never ends is the failure the pass's own memory of
        # what it attempted prevents; fail on it rather than hang.
        assert len(self.finished) < 50, "the backfill kept rendering the same models round after round"
        if len(self.finished) == self._after:
            self._add()
        if self._stop_after is not None and len(self.finished) == self._stop_after:
            self._cancel.set()


def test_a_pack_filed_while_the_backfill_runs_is_rendered_by_that_backfill(tmp_path):
    """The defect, proven before it was fixed: the list was read once, so a pack added
    mid-pass waited for somebody to press the button again - after a run and the import
    had both said the backfill already going would reach it."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "first", 1)
    progress = _AddsAPackMidway(lambda: _pack_of_cubes(tmp_path, conn, "filed meanwhile", 2))

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert result.processed_models == 3
    assert result.rendered_count == 3
    assert count_missing_thumbnails(cfg) == 0
    # Two more found once the first list ran out, with the one already
    # done counted and the total grown to the whole.
    assert progress.more == [(2, 1, 3)]
    # The count goes on from where it was rather than starting again.
    assert [index for index, _total, _name in progress.finished] == [0, 1, 2]
    assert [total for _index, total, _name in progress.finished] == [1, 3, 3]


def test_the_same_holds_with_a_real_process_pool(tmp_path):
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "first", 3)
    progress = _AddsAPackMidway(lambda: _pack_of_cubes(tmp_path, conn, "filed meanwhile", 3))

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert result.rendered_count == 6
    assert count_missing_thumbnails(cfg) == 0
    assert sorted(index for index, _total in progress.started) == list(range(6))


def test_a_model_that_fails_is_attempted_once_per_pass_not_once_per_round(tmp_path):
    """A failure stays missing, so the second round's question finds it
    again. Without the pass's own memory of what it attempted, every round
    would render it again and the pass would never end."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "good.stl")
    (dest / "corrupt.stl").write_bytes(b"this is not an STL at all")
    _record_pack(conn, dest, "pack")
    progress = _AddsAPackMidway(lambda: _pack_of_cubes(tmp_path, conn, "filed meanwhile", 1), after=2)

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert result.processed_models == 3
    assert result.rendered_count == 2
    assert [name for _index, _total, name in progress.finished].count("corrupt.stl") == 1
    # And it is still missing, for the NEXT pass to try again - a recorded
    # failure is evidence, never a reason to skip it later.
    assert count_missing_thumbnails(cfg) == 1
    assert generate_missing_thumbnails(cfg).processed_models == 1


def test_a_stop_in_the_second_round_ends_the_pass_and_the_next_one_finishes(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "first", 2)
    cancel = threading.Event()
    progress = _AddsAPackMidway(
        lambda: _pack_of_cubes(tmp_path, conn, "filed meanwhile", 3), after=1, cancel=cancel, stop_after=3
    )

    first = generate_missing_thumbnails(cfg, on_progress=progress, cancel=cancel)

    assert first.processed_models == 3
    assert count_missing_thumbnails(cfg) == 2
    assert generate_missing_thumbnails(cfg).processed_models == 2
    assert count_missing_thumbnails(cfg) == 0


def test_a_stop_at_the_end_of_the_first_round_does_not_start_another(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "first", 2)
    cancel = threading.Event()
    progress = _AddsAPackMidway(
        lambda: _pack_of_cubes(tmp_path, conn, "filed meanwhile", 1), after=1, cancel=cancel, stop_after=2
    )

    result = generate_missing_thumbnails(cfg, on_progress=progress, cancel=cancel)

    assert result.processed_models == 2
    assert progress.more == []
    assert count_missing_thumbnails(cfg) == 1


def test_a_progress_object_without_more_found_still_works(tmp_path):
    """more_found is optional: the CLI passes no progress at all, and an
    observer written before rounds existed has no use for it."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _pack_of_cubes(tmp_path, conn, "first", 1)

    class _Old:
        def scan_started(self): ...
        def scan_finished(self, total_units, workers): ...
        def unit_started(self, index, total, name, size_bytes): ...

        def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
            if index == 0:
                _pack_of_cubes(tmp_path, conn, "filed meanwhile", 1)

    assert generate_missing_thumbnails(cfg, on_progress=_Old()).processed_models == 2


def test_the_pass_memory_holds_ids_as_bits():
    seen = thumbnailing_mod.ModelIds()
    for model_id in (0, 7, 8, 1_000_003):
        seen.add(model_id)
    assert all(model_id in seen for model_id in (0, 7, 8, 1_000_003))
    assert not any(model_id in seen for model_id in (1, 6, 9, 1_000_002, 1_000_004, 50_000_000))


def test_the_thumbnail_debt_leaves_out_what_was_tried_and_what_cannot_be_drawn(tmp_path):
    """What the import's thumbnail stage is owed: models never attempted. A recorded
    failure has been attempted, and a .scad has no renderer at all."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "drawn.stl")
    (dest / "broken.stl").write_bytes(b"this is not an STL at all")
    (dest / "box.scad").write_bytes(b"cube(10);")
    _record_pack(conn, dest, "pack")
    assert thumbnailing_mod.thumbnail_debt(conn) == thumbnailing_mod.ThumbnailDebt(owed=2, failed=0)

    generate_missing_thumbnails(cfg)
    _write_cube_stl(dest / "new.stl")
    library_db.add_model(conn, library_db.find_pack_by_stl_out_path(conn, str(dest))["id"], "new.stl", "stl", 684)

    assert thumbnailing_mod.thumbnail_debt(conn) == thumbnailing_mod.ThumbnailDebt(owed=1, failed=1)


# --- a pack moved while the backfill runs ---


class _MovesThePack:
    """A ThumbnailProgress that renames a pack the way the pack page does
    (renaming.plan_rename and apply_rename: the folder, then the row) -
    when the `at`-th model is handed to the renderer, or once `after`
    models are finished - and records what the backfill reports."""

    def __init__(self, cfg, conn, pack_id, new_name, *, at=None, after=None):
        self._cfg, self._conn, self._pack_id, self._new_name = cfg, conn, pack_id, new_name
        self._at, self._after = at, after
        self.started: list[tuple[int, int, str]] = []
        self.finished: list[tuple[int, int, str, bool]] = []
        self.more: list[tuple[int, int, int]] = []

    def _move(self):
        from omnichest3d.execution import renaming

        plan = renaming.plan_rename(self._conn, self._cfg, pack_id=self._pack_id, new_name=self._new_name)
        renaming.apply_rename(self._conn, self._cfg, plan)

    def scan_started(self): ...
    def scan_finished(self, total_units, workers): ...

    def more_found(self, count, completed, total):
        self.more.append((count, completed, total))

    def unit_started(self, index, total, name, size_bytes):
        self.started.append((index, total, name))
        if len(self.started) == self._at:
            self._move()

    def unit_finished(self, index, total, name, size_bytes, elapsed_seconds, rendered, skipped_as):
        self.finished.append((index, total, name, rendered))
        assert len(self.finished) < 50, "the backfill kept rendering the same models round after round"
        if len(self.finished) == self._after:
            self._move()


def _filed_pack(tmp_path, conn, name, count, category="Cat"):
    """A pack where the library's packs are, two levels down, so the pack
    page's rename takes it."""
    dest = _pack_of_cubes(tmp_path, conn, f"{category}/{name}", count)
    return dest, library_db.find_pack_by_stl_out_path(conn, str(dest))["id"]


def test_a_pack_renamed_mid_pass_is_rendered_at_its_new_path(tmp_path):
    """Renamed between its first render and its second. Each later model
    is read where its row says it is now."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest, pack_id = _filed_pack(tmp_path, conn, "Dragon", 3)
    progress = _MovesThePack(cfg, conn, pack_id, "Dragon Rider", after=1)

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert not dest.exists() and (dest.parent / "Dragon Rider").is_dir()
    assert (result.processed_models, result.rendered_count, result.skipped_by_reason) == (3, 3, {})
    assert _failures_by_reason(conn) == {}
    assert count_missing_thumbnails(cfg) == 0
    assert progress.more == []
    assert (dest.parent / "Dragon Rider" / IMG_FOLDER_NAME).is_dir()


def test_a_pack_renamed_after_its_model_was_handed_over_is_rendered_in_the_next_round(tmp_path):
    """Moved between the moment its row was read and the moment its file
    was opened: not there, so left for the next round, which reads it
    where it is now - neither a failure nor a model added."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest, pack_id = _filed_pack(tmp_path, conn, "Dragon", 3)
    progress = _MovesThePack(cfg, conn, pack_id, "Dragon Rider", at=2)

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert (result.processed_models, result.rendered_count, result.skipped_by_reason) == (3, 3, {})
    assert _failures_by_reason(conn) == {}
    assert count_missing_thumbnails(cfg) == 0
    assert progress.more == []
    assert [(index, total, rendered) for index, total, _name, rendered in progress.finished] == [
        (0, 3, True),
        (1, 3, True),
        (2, 3, True),
    ]
    # The second model handed over is the one asked for again, last.
    handed_over = progress.started[1][2]
    assert [name for _index, _total, name in progress.started].count(handed_over) == 2
    assert progress.finished[-1][2] == handed_over


@pytest.mark.parametrize("at", ["before its picture is written", "before its picture has its name"])
def test_a_pack_renamed_while_a_picture_is_written_has_it_in_its_new_place(tmp_path, monkeypatch, at):
    """The thumbnail was kept and the large picture lost, since nothing
    asks again for a model that has its thumbnail; and a temporary file
    went along with the pack, and stayed."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest, pack_id = _filed_pack(tmp_path, conn, "Dragon", 3)
    progress = _MovesThePack(cfg, conn, pack_id, "Dragon Rider")
    moved = []

    def move_once(*_args):
        if not moved:
            moved.append(1)
            progress._move()

    if at == "before its picture is written":
        real = thumbnailing_mod._write_preview
        monkeypatch.setattr(
            thumbnailing_mod, "_write_preview", lambda preview, data: (move_once(), real(preview, data))[1]
        )
    else:
        # The last thing before the rename, with the temporary file made.
        real = thumbnailing_mod.library_permissions.apply

        def apply(path, *args, **kwargs):
            real(path, *args, **kwargs)
            if str(path).endswith(".partial"):
                move_once()

        monkeypatch.setattr(thumbnailing_mod.library_permissions, "apply", apply)

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert moved and not dest.exists()
    pictures = dest.parent / "Dragon Rider" / IMG_FOLDER_NAME
    assert sorted(os.listdir(pictures)) == ["cube0.jpg", "cube1.jpg", "cube2.jpg"]
    assert (result.processed_models, result.rendered_count, result.skipped_by_reason) == (3, 3, {})
    assert progress.more == [] and {total for _i, total, _n, _r in progress.finished} == {3}
    assert conn.execute("SELECT SUM(preview_owed) FROM models").fetchone()[0] == 0


def test_a_pack_folder_deleted_on_the_share_meanwhile_is_not_drawn_for_ever(tmp_path, monkeypatch):
    """Its row says it is there: asked for once more, then left."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest, pack_id = _filed_pack(tmp_path, conn, "Dragon", 1)
    real = thumbnailing_mod._write_preview
    monkeypatch.setattr(
        thumbnailing_mod, "_write_preview", lambda preview, data: (shutil.rmtree(dest), real(preview, data))[1]
    )
    progress = _MovesThePack(cfg, conn, pack_id, "unused")

    generate_missing_thumbnails(cfg, on_progress=progress)

    assert len(progress.started) == 3 and not dest.exists()


def test_a_file_deleted_on_the_share_is_recorded_in_the_next_round_and_not_asked_for_again(tmp_path):
    """Not there, and its row says it is still there: asked for once more,
    then recorded - not asked for in every round for ever."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest, pack_id = _filed_pack(tmp_path, conn, "Dragon", 2)
    (dest / "cube1.stl").unlink()
    progress = _MovesThePack(cfg, conn, pack_id, "unused")

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert (result.processed_models, result.rendered_count) == (2, 1)
    assert result.skipped_by_reason == {"unreadable": 1}
    assert _failures_by_reason(conn) == {"unreadable": 1}
    assert progress.finished[-1][2] == "cube1.stl" and len(progress.started) == 3


def test_a_model_whose_row_went_before_it_was_reached_is_passed_over(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _filed_pack(tmp_path, conn, "Dragon", 1)
    doomed, doomed_id = _filed_pack(tmp_path, conn, "Wyvern", 2)

    def delete_the_pack():
        shutil.rmtree(doomed)
        library_db.delete_pack(conn, doomed_id)

    progress = _AddsAPackMidway(delete_the_pack)

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert (result.processed_models, result.rendered_count, result.skipped_by_reason) == (1, 1, {})
    assert _failures_by_reason(conn) == {}
    assert progress.more == [] and len(progress.started) == 1
    assert not doomed.exists()


def test_a_pause_stops_among_models_passed_over(tmp_path):
    """A model left for the next round records nothing, and a Pause is
    still heard after it - a category moved by hand is thousands of them."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _filed_pack(tmp_path, conn, "Dragon", 1)
    gone, _ = _filed_pack(tmp_path, conn, "Wyvern", 3)
    shutil.rmtree(gone)
    cancel = threading.Event()

    class _PauseAtTheSecond(_MovesThePack):
        def unit_started(self, index, total, name, size_bytes):
            super().unit_started(index, total, name, size_bytes)
            if len(self.started) == 2:
                cancel.set()

    progress = _PauseAtTheSecond(cfg, conn, None, "unused")

    result = generate_missing_thumbnails(cfg, on_progress=progress, cancel=cancel)

    assert len(progress.started) == 2
    assert (result.processed_models, result.rendered_count) == (1, 1)
    assert _failures_by_reason(conn) == {}


def test_a_pack_renamed_mid_pass_with_a_real_process_pool(tmp_path):
    """Submitted a window ahead of the workers, so a model can be in the
    pool when its pack moves: rendered at the new folder all the same,
    in this round or the next."""
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest, pack_id = _filed_pack(tmp_path, conn, "Dragon", 6)
    progress = _MovesThePack(cfg, conn, pack_id, "Dragon Rider", after=1)

    result = generate_missing_thumbnails(cfg, on_progress=progress)

    assert (result.processed_models, result.rendered_count, result.skipped_by_reason) == (6, 6, {})
    assert _failures_by_reason(conn) == {}
    assert count_missing_thumbnails(cfg) == 0
    assert progress.more == []


# --- a .duf, whose picture is a file beside it ---


def _picture(colour) -> bytes:
    """Two colours, as a picture of one is refused."""
    image = Image.new("RGB", (128, 128), (255, 255, 255))
    image.paste(colour, (32, 32, 96, 96))
    blob = io.BytesIO()
    image.save(blob, "PNG")
    return blob.getvalue()


def _daz_pack(tmp_path, pictures: dict[str, bytes]):
    """*Shoes*, with Boots.duf and Kaine.duf in a folder, read and drawn."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "Shoes")
    (dest / "People").mkdir()
    for name in ("Boots.duf", "Kaine.duf"):
        (dest / "People" / name).write_bytes(name.encode())
    for name, blob in pictures.items():
        (dest / "People" / name).write_bytes(blob)
    pack_id = _record_pack(conn, dest, "Shoes")
    content_index.index_pack(conn, pack_id, dest)
    generate_missing_thumbnails(cfg)
    return cfg, conn, pack_id, dest


def _drawn(conn) -> dict[str, tuple]:
    """The colour in the middle of each drawn model's picture."""
    drawn = {}
    for model_id, path in conn.execute("SELECT id, relative_path FROM models").fetchall():
        blob = library_db.get_thumbnail_data(conn, model_id)
        if blob:
            image = Image.open(io.BytesIO(blob)).convert("RGB")
            drawn[Path(path).name] = image.getpixel((image.width // 2, image.height // 2))
    return drawn


def _near(colour, wanted) -> bool:
    return all(abs(a - b) < 12 for a, b in zip(colour, wanted, strict=True))


@pytest.mark.parametrize("change", ["added", "replaced", "moved in", "gone"])
def test_a_picture_changed_beside_a_daz_file_has_it_drawn_again(tmp_path, change):
    red, blue = _picture((200, 0, 0)), _picture((0, 0, 200))
    pictures = {"Kaine.png": red} if change == "added" else {"Kaine.png": red, "Boots.png": red}
    if change == "moved in":
        pictures = {"Kaine.png": red, "spare.png": blue}
    cfg, conn, pack_id, dest = _daz_pack(tmp_path, pictures)
    before = _drawn(conn)
    assert ("Boots.duf" in before) is (change in ("replaced", "gone"))
    kaine = conn.execute("SELECT id FROM models WHERE relative_path = 'People/Kaine.duf'").fetchone()[0]

    # Matched without case, as the drawing does.
    picture = dest / "People" / ("Boots.png" if change in ("replaced", "gone") else "boots.PNG")
    if change == "gone":
        picture.unlink()
    elif change == "moved in":
        (dest / "People" / "spare.png").rename(picture)
    else:
        picture.write_bytes(blue + b"\0")
    content_index.index_pack(conn, pack_id, dest)

    assert library_db.get_thumbnail_data(conn, kaine), "its own picture did not change"
    result = generate_missing_thumbnails(cfg)
    assert result.processed_models == 1
    after = _drawn(conn)
    if change == "gone":
        assert "Boots.duf" not in after
    else:
        assert _near(after["Boots.duf"], (0, 0, 200))
    # And once: the next reading finds nothing changed.
    content_index.index_pack(conn, pack_id, dest)
    assert generate_missing_thumbnails(cfg).processed_models == 0


def test_a_packs_first_reading_draws_no_daz_file_again(tmp_path):
    cfg, conn, pack_id, dest = _daz_pack(tmp_path, {"Boots.png": _picture((200, 0, 0))})
    conn.execute("DELETE FROM pack_files")
    conn.execute("UPDATE packs SET files_indexed_at = NULL")
    conn.commit()

    content_index.index_pack(conn, pack_id, dest)

    assert list(_drawn(conn)) == ["Boots.duf"]


def test_a_picture_the_share_refuses_is_asked_for_again(tmp_path, monkeypatch):
    """Not the .duf's bytes, nor the picture's: it does not stand."""
    real = Path.read_bytes

    def refused(path):
        if path.name == "Boots.png":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path)

    real_open = thumbnailing_mod.access_problems.open_error
    monkeypatch.setattr(Path, "read_bytes", refused)
    monkeypatch.setattr(
        thumbnailing_mod.access_problems,
        "open_error",
        lambda path: PermissionError(errno.EACCES, "Permission denied")
        if Path(path).name == "Boots.png"
        else real_open(path),
    )
    cfg, conn, _pack_id, _dest = _daz_pack(tmp_path, {"Boots.png": _picture((200, 0, 0))})
    (detail, drawing) = conn.execute(
        "SELECT detail, drawing FROM thumbnail_failures f JOIN models m ON m.id = f.model_id "
        "WHERE m.relative_path = 'People/Boots.duf'"
    ).fetchone()
    assert detail.startswith("the picture beside it: permission denied") and drawing is None
    monkeypatch.undo()

    generate_missing_thumbnails(cfg)

    assert "Boots.duf" in _drawn(conn)


def test_the_pass_measures_memory_before_each_model_it_hands_out(tmp_path, monkeypatch):
    """A VM that starts during a pass takes memory the next model needs.
    Measured as each model is handed out, the first is drawn and the
    second refused, its line naming the memory free then."""
    cfg = dataclasses.replace(_parallel_config(tmp_path, workers=2), measure_memory=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("a.stl", "b.stl"):
        _write_cube_stl(dest / name)
    _record_pack(conn, dest, "pack")
    for name in ("a.stl", "b.stl"):
        _sized(conn, name, 10**9)  # each needs 6 GB to draw
    conn.commit()
    conn.close()
    handed = []
    real_submit = thumbnailing_mod._WatchedWorkers.submit

    def submit(self, *args, **kwargs):
        handed.append(True)
        return real_submit(self, *args, **kwargs)

    monkeypatch.setattr(thumbnailing_mod._WatchedWorkers, "submit", submit)
    # 10 GB free until the first model is handed out, then a VM takes 6.
    monkeypatch.setattr(config_module, "_memory_free_gb", lambda: 4.0 if handed else 10.0)
    monkeypatch.setattr(thumbnailing_mod, "_resident_bytes", lambda pid: 0)  # renders that take nothing

    result = generate_missing_thumbnails(cfg)

    assert (result.rendered_count, result.skipped_by_reason) == (1, {"too_large": 1})
    conn = _conn(cfg)
    try:
        (detail,) = conn.execute("SELECT detail FROM thumbnail_failures").fetchone()
    finally:
        conn.close()
    assert "over the 3.00 GB one render may use here (75% of this machine's memory)" in detail


def test_a_model_skipped_for_memory_is_drawn_by_a_later_pass_with_more_free(tmp_path, monkeypatch):
    """What the manual and the list of models with no thumbnail promise: a
    refusal for memory does not stand, so the next pass measures again,
    draws the model and clears the refusal."""
    cfg = dataclasses.replace(_parallel_config(tmp_path, workers=2), measure_memory=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "a.stl")
    _record_pack(conn, dest, "pack")
    _index(conn, dest)
    _sized(conn, "a.stl", 10**9)  # needs 6 GB to draw
    conn.commit()
    conn.close()
    free_gb = 4.0
    monkeypatch.setattr(config_module, "_memory_free_gb", lambda: free_gb)
    monkeypatch.setattr(thumbnailing_mod, "_resident_bytes", lambda pid: 0)

    skipped = generate_missing_thumbnails(cfg)
    free_gb = 10.0
    drawn = generate_missing_thumbnails(cfg)

    assert (skipped.rendered_count, skipped.skipped_by_reason) == (0, {"too_large": 1})
    assert (drawn.rendered_count, drawn.skipped_by_reason) == (1, {})
    conn = _conn(cfg)
    try:
        assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0
    finally:
        conn.close()


def test_what_the_renders_in_hand_have_taken_comes_back_to_the_limit(monkeypatch):
    """A render's memory is out of what is free while it draws, and its
    end gives it back, so the limit counts what each worker holds beyond
    what it held as it began. A render not begun, or done, adds nothing."""
    from concurrent.futures import Future

    pool = thumbnailing_mod._WatchedWorkers(3, multiprocessing.get_context("spawn"))
    try:
        drawing, done, queued = Future(), Future(), Future()
        done.set_result(None)
        pool.begun = {1: (101, 0.0, 300_000_000), 2: (102, 0.0, 300_000_000)}
        monkeypatch.setattr(thumbnailing_mod, "_is_our_worker", lambda pid: True)
        monkeypatch.setattr(thumbnailing_mod, "_resident_bytes", {101: 2_300_000_000, 102: 900_000_000}.get)

        grown = pool.grown_bytes({drawing: {"id": 1}, done: {"id": 2}, queued: {"id": 3}})
    finally:
        pool.shutdown()

    assert grown == 2_000_000_000


def test_a_worker_says_what_it_holds_as_it_begins(monkeypatch):
    heard = []
    monkeypatch.setattr(thumbnailing_mod, "_begun_queue", SimpleNamespace(put=heard.append))
    monkeypatch.setattr(thumbnailing_mod, "_render_task", lambda *args, **kwargs: "drawn")

    assert thumbnailing_mod._announced_render_task(7) == "drawn"
    ((model_id, pid, held),) = heard
    assert (model_id, pid) == (7, os.getpid()) and held > 0


@pytest.mark.parametrize("fails", [False, True], ids=["drawn", "failed"])
@pytest.mark.parametrize(
    "task, render",
    [
        (lambda: thumbnailing_mod._announced_render_task(7), "_render_task"),
        (lambda: thumbnailing_mod.rerender_model_task(None, Path("a.stl"), None), "_render_small_and_save_preview"),
    ],
    ids=["the backfill's", "the re-render's"],
)
def test_a_worker_hands_its_memory_back_after_every_model(task, render, fails, monkeypatch):
    """After the render, whether it drew the model or failed."""
    done = []

    def drawing(*args, **kwargs):
        done.append("render")
        if fails:
            raise ValueError("no mesh")
        return "drawn"

    monkeypatch.setattr(thumbnailing_mod, render, drawing)
    monkeypatch.setattr(thumbnailing_mod, "_malloc_trim", lambda: lambda keep: done.append(("handed back", keep)))

    with pytest.raises(ValueError) if fails else contextlib.nullcontext():
        assert task() == "drawn"
    assert done == ["render", ("handed back", 0)]


def _held_after_freeing(answer) -> None:
    """In a process of its own: 200 MB in small pieces, all freed but the
    last, which keeps the C library from giving any back by itself."""
    pieces = [bytes(1000) for _ in range(200_000)]
    last = pieces[-1]
    del pieces
    before = thumbnailing_mod._resident_bytes(os.getpid())
    thumbnailing_mod._hand_memory_back()
    answer.put((before, thumbnailing_mod._resident_bytes(os.getpid()), len(last)))


@pytest.mark.skipif(thumbnailing_mod._malloc_trim() is None, reason="glibc's own")
def test_what_is_handed_back_leaves_the_process():
    ctx = multiprocessing.get_context("spawn")
    answer = ctx.SimpleQueue()
    worker = ctx.Process(target=_held_after_freeing, args=(answer,))
    worker.start()
    worker.join(60)

    before, after, _last = answer.get()
    assert before - after > 150_000_000


def test_a_c_library_without_it_keeps_its_memory(monkeypatch):
    monkeypatch.setattr(thumbnailing_mod, "_malloc_trim", lambda: None)
    thumbnailing_mod._hand_memory_back()


def test_a_model_waits_for_the_memory_a_render_in_hand_gives_back(tmp_path, monkeypatch):
    """While `a` draws, the 6 GB it has taken is out of the memory free,
    and `b`, needing as much, would be refused as too large if that were
    all the limit counted. What `a` has taken since it began comes back
    to the limit, so `b` waits for it and is drawn."""
    _arm_worker_hang(tmp_path, monkeypatch, "nothing.stl", slow=("a.stl", 2.5), floor=60.0)
    cfg = dataclasses.replace(_parallel_config(tmp_path, workers=2), measure_memory=True)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for name in ("a.stl", "b.stl"):
        _write_cube_stl(dest / name)
    _record_pack(conn, dest, "pack")
    for name in ("a.stl", "b.stl"):
        _sized(conn, name, 10**9)  # each needs 6 GB to draw
    conn.commit()
    conn.close()
    pools = []
    real_init = thumbnailing_mod._WatchedWorkers.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        pools.append(self)

    monkeypatch.setattr(thumbnailing_mod._WatchedWorkers, "__init__", init)
    # 10 GB free, less 6 for each render begun and not yet done.
    monkeypatch.setattr(config_module, "_memory_free_gb", lambda: 10.0 - 6.0 * len(pools[-1].begun) if pools else 10.0)
    monkeypatch.setattr(thumbnailing_mod, "_resident_bytes", lambda pid: 6 * 10**9 + 400 * 10**6)

    result = generate_missing_thumbnails(cfg)

    assert (result.rendered_count, result.skipped_by_reason) == (2, {})
