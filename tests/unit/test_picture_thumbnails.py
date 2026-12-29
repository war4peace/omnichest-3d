"""Thumbnails shrunk from the large pictures after a restore
(omnichest3d/execution/picture_thumbnails.py), where two models of one
stem share a folder.

A restored copy made before the two were drawn names both pictures by
the stem, whatever the drawing decided since: one of them is
`_img_/TESTA2.jpg`, the other's is named by its whole name. Shrinking
`_img_/TESTA2.jpg` for both gave the second model the first's drawing,
for good.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from tests.unit.test_shared_previews import _heads, _models, _shows, _text_chunk_too_long, _too_many_pixels
from omnichest3d import library_db, library_folders
from omnichest3d.execution import picture_thumbnails
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails


def _drawn_then_restored(tmp_path, *, without_a_picture_of_its_name=False):
    """Both drawn, then as a restore of a copy made before that leaves
    them: no thumbnail, and both rows naming their picture by the stem.
    Their first drawings, and which was named by its whole name."""
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    models = _models(conn, pack_id)
    first = {name: library_db.get_thumbnail_data(conn, row["id"]) for name, row in models.items()}
    by_name = next(name for name, row in models.items() if row["preview_by_name"])
    by_stem = next(name for name in models if name != by_name)
    with conn:
        conn.execute("UPDATE models SET preview_by_name = 0 WHERE pack_id = ?", (pack_id,))
        conn.execute("DELETE FROM images.thumbnails")
    if without_a_picture_of_its_name:
        (heads / "_img_" / f"{by_name}.jpg").unlink()
    return cfg, conn, heads, pack_id, first, by_name, by_stem


def test_a_model_beside_another_of_its_stem_takes_only_the_picture_of_its_whole_name(tmp_path):
    cfg, conn, heads, pack_id, first, by_name, by_stem = _drawn_then_restored(tmp_path)

    result = picture_thumbnails.shrink_large_pictures(cfg)

    assert (result.considered, result.shrunk, result.left) == (2, 1, 1)
    models = _models(conn, pack_id)
    assert models[by_name]["preview_by_name"] == 1
    assert library_db.get_thumbnail_data(conn, models[by_name]["id"]) == picture_thumbnails.shrunk(
        heads / "_img_" / f"{by_name}.jpg"
    )
    # The stem's picture may be either's: left for the drawing pass.
    assert models[by_stem]["preview_by_name"] == 0
    assert library_db.get_thumbnail_data(conn, models[by_stem]["id"]) is None

    generate_missing_thumbnails(cfg)

    models = _models(conn, pack_id)
    assert library_db.get_thumbnail_data(conn, models[by_stem]["id"]) == first[by_stem]
    assert models[by_stem]["preview_by_name"] == 0
    assert _shows(conn, heads / "_img_" / "TESTA2.jpg", models[by_stem]["id"])
    assert _shows(conn, heads / "_img_" / f"{by_name}.jpg", models[by_name]["id"])
    assert not _shows(conn, heads / "_img_" / "TESTA2.jpg", models[by_name]["id"])
    assert sorted(p.name for p in (heads / "_img_").iterdir()) == sorted(["TESTA2.jpg", f"{by_name}.jpg"])


def test_without_a_picture_of_its_whole_name_neither_takes_the_stems(tmp_path):
    cfg, conn, _heads_dir, pack_id, first, _by_name, _by_stem = _drawn_then_restored(
        tmp_path, without_a_picture_of_its_name=True
    )

    result = picture_thumbnails.shrink_large_pictures(cfg)

    assert (result.considered, result.shrunk, result.left) == (2, 0, 2)
    generate_missing_thumbnails(cfg)
    for name, row in _models(conn, pack_id).items():
        assert library_db.get_thumbnail_data(conn, row["id"]) == first[name]


@pytest.mark.parametrize("picture", [_too_many_pixels, _text_chunk_too_long], ids=lambda made: made.__name__)
def test_a_picture_pillow_refuses_otherwise_than_with_an_oserror_is_no_picture(tmp_path, picture):
    """It ended a restore's shrink, again each time it was started. Left to
    the drawing pass, as a picture cut short is."""
    path = tmp_path / "_img_" / "model.jpg"
    path.parent.mkdir()
    path.write_bytes(picture())

    assert picture_thumbnails.shrunk(path) is None


@pytest.mark.parametrize("loaded", ["omnichest3d.execution.thumbnailing", "omnichest3d.execution.covers"])
def test_every_process_holds_one_limit_on_a_picture_s_pixels(loaded):
    """Set where every process that opens a picture looks
    (rendering/encode.py): a render worker loads the thumbnails, the
    server the covers too, which alone set it. Pillow refuses a picture
    of more than twice it."""
    said = subprocess.run(
        [sys.executable, "-c", f"import {loaded}; from PIL import Image; print(Image.MAX_IMAGE_PIXELS)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert 2 * int(said) == 200_000_000


@pytest.mark.parametrize("linked", ["_img_", "its parent"])
def test_a_picture_in_a_folder_the_drawing_would_not_write_into_is_no_model_s(tmp_path, linked):
    """Through a link in the folder's place it is another pack's drawing,
    or a file outside the library."""
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    (heads / "TESTA2.obj").unlink()
    with conn:
        conn.execute("DELETE FROM models WHERE relative_path LIKE '%.obj'")
    generate_missing_thumbnails(cfg)
    with conn:
        conn.execute("DELETE FROM images.thumbnails")
    moved = heads / "_img_" if linked == "_img_" else heads
    elsewhere = tmp_path / "elsewhere"
    moved.rename(elsewhere)
    moved.symlink_to(elsewhere)

    result = picture_thumbnails.shrink_large_pictures(cfg)

    assert (result.considered, result.shrunk) == (1, 0)
    assert library_db.get_thumbnail_data(conn, _models(conn, pack_id)["TESTA2.stl"]["id"]) is None


def test_the_estimate_reads_the_pictures_of_a_copy_whose_rows_name_no_library(tmp_path, monkeypatch):
    cfg, conn, _heads_dir, _pack_id, _first, _by_name, _by_stem = _drawn_then_restored(tmp_path)
    rows = conn.execute(
        "SELECT m.id, m.pack_id, m.relative_path, m.ext, m.size_bytes, m.preview_stale, m.preview_owed, "
        "m.preview_by_name, p.stl_out_path FROM models m JOIN packs p ON p.id = m.pack_id"
    ).fetchall()
    read = []
    monkeypatch.setattr(picture_thumbnails, "shrunk", read.append)

    picture_thumbnails.measured_seconds(rows, {}, library_folders.folders(conn))

    assert [path.name for path in read] == ["TESTA2.jpg", "TESTA2.jpg"]
