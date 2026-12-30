"""Each model's full-size preview its own.

`HEAD2.obj` and `HEAD2.stl` must not have one `_img_/HEAD2.jpg` between
them, the STL's drawing: the OBJ's tile would show the head upright, and
its large picture lying on its back. A model first drawn beside another
of its stem has `_img_/<name>.<ext>.jpg` (`models.preview_by_name`,
previews_folder), and the backfill gives a picture that two models of an
old version still share to the one it shows
(execution/shared_previews.py).
"""

from __future__ import annotations

import errno
import re
import sqlite3
import struct
import zlib

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.unit.test_container_meshes import _chitubox, _factory, _model, _one_object, _stl
from tests.unit.test_thumbnailing import _config, _conn, _make_dest, _record_pack, _write_cube_stl
from omnichest3d import library_db
from omnichest3d.execution import picture_thumbnails, shared_previews
from omnichest3d.execution.model_previews import ToolPreviews
from omnichest3d.execution.thumbnailing import RENDERABLE_EXTS, generate_missing_thumbnails
from omnichest3d.rendering.encode import flattened
from omnichest3d.webui.app import create_app

#: A tetrahedron leaning away from the cube: another drawing altogether.
_TETRA_OBJ = b"v 0 0 0\nv 3 0 0\nv 0 1 0\nv 0 0 5\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n"


def _heads(tmp_path):
    """`TESTA2.stl` (a cube) beside `TESTA2.obj` (a tetrahedron) in a
    folder of a pack."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "Helos League 36")
    heads = dest / "HLT064 - Heads"
    heads.mkdir()
    _write_cube_stl(heads / "TESTA2.stl")
    (heads / "TESTA2.obj").write_bytes(_TETRA_OBJ)
    pack_id = _record_pack(conn, dest, "Helos League 36")
    return cfg, conn, dest, heads, pack_id


def _models(conn, pack_id) -> dict[str, sqlite3.Row]:
    return {
        row["relative_path"].rsplit("/", 1)[-1]: row
        for row in conn.execute(
            "SELECT id, relative_path, preview_by_name, preview_owed FROM models WHERE pack_id = ?", (pack_id,)
        )
    }


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _too_many_pixels() -> bytes:
    """A PNG whose header says 20,000 x 20,000 pixels: Pillow refuses it
    as it opens, with DecompressionBombError, not an OSError."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 20000, 20000, 1, 0, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"\x00" * 64))
        + _png_chunk(b"IEND", b"")
    )


def _text_chunk_too_long() -> bytes:
    """A PNG whose text chunk unpacks past Pillow's limit: ValueError."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 0, 0, 0, 0))
        + _png_chunk(b"zTXt", b"k\x00\x00" + zlib.compress(b"\x00" * 80_000_000))
        + _png_chunk(b"IDAT", zlib.compress(b"\x00" * 72))
        + _png_chunk(b"IEND", b"")
    )


def _small(path) -> Image.Image:
    with Image.open(path) as image:
        return flattened(image.convert("RGBA")).resize((256, 256), Image.LANCZOS)


def _shows(conn, picture, model_id) -> bool:
    """Whether the picture on disk is that model's drawing."""
    return shared_previews._difference(_small(picture), library_db.get_thumbnail_data(conn, model_id)) < 10


def _as_before_299(conn, heads, pack_id) -> tuple[str, str]:
    """The pair as an old version left it: both named by their stem, one
    `_img_/TESTA2.jpg` - the drawing of the one that wrote it - and no
    picture of the other's own. (other) by file name."""
    models = _models(conn, pack_id)
    by_name = next(name for name, row in models.items() if row["preview_by_name"])
    (heads / "_img_" / f"{by_name}.jpg").unlink()
    with conn:
        conn.execute("UPDATE models SET preview_by_name = 0 WHERE pack_id = ?", (pack_id,))
    owner = next(name for name in models if name != by_name)
    return owner, by_name


def test_two_models_of_one_stem_drawn_together_each_get_their_own_picture(tmp_path):
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 2
    models = _models(conn, pack_id)
    assert sorted(row["preview_by_name"] for row in models.values()) == [0, 1]
    by_name = next(name for name, row in models.items() if row["preview_by_name"])
    by_stem = next(name for name in models if name != by_name)
    assert sorted(p.name for p in (heads / "_img_").iterdir()) == sorted(["TESTA2.jpg", f"{by_name}.jpg"])
    assert _shows(conn, heads / "_img_" / f"{by_name}.jpg", models[by_name]["id"])
    assert not _shows(conn, heads / "_img_" / f"{by_name}.jpg", models[by_stem]["id"])
    assert _shows(conn, heads / "_img_" / "TESTA2.jpg", models[by_stem]["id"])
    assert not _shows(conn, heads / "_img_" / "TESTA2.jpg", models[by_name]["id"])


def test_a_model_drawn_alone_keeps_its_picture_when_another_of_its_stem_comes(tmp_path):
    """A file put beside a drawn model never moves its picture: the one
    that comes is named by its whole name."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "Dragon.stl")
    pack_id = _record_pack(conn, dest, "pack")
    generate_missing_thumbnails(cfg)
    drawn = (dest / "_img_" / "Dragon.jpg").read_bytes()
    (dest / "Dragon.obj").write_bytes(_TETRA_OBJ)
    with conn:
        conn.execute(
            "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, 'Dragon.obj', 'obj', ?)",
            (pack_id, len(_TETRA_OBJ)),
        )

    generate_missing_thumbnails(cfg)

    models = _models(conn, pack_id)
    assert (models["Dragon.stl"]["preview_by_name"], models["Dragon.obj"]["preview_by_name"]) == (0, 1)
    assert (dest / "_img_" / "Dragon.jpg").read_bytes() == drawn
    assert _shows(conn, dest / "_img_" / "Dragon.obj.jpg", models["Dragon.obj"]["id"])


@pytest.mark.parametrize(
    ("name", "project"),
    [("Bust.chitubox", _chitubox(_one_object())), ("Bust.factory", _factory(*_model(1, _stl())))],
    ids=["chitubox", "factory"],
)
def test_a_project_beside_its_drawn_stl_leaves_the_stls_picture_alone(tmp_path, name, project):
    """4,094 real `.chitubox` and 250 real `.factory` files have an STL of
    their name beside them, drawn long before they could be."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "Bust.stl")
    (dest / name).write_bytes(project)
    pack_id = _record_pack(conn, dest, "pack")
    stl = _models(conn, pack_id)["Bust.stl"]["id"]
    with conn:  # as it was while nothing drew the project
        conn.execute("DELETE FROM models WHERE relative_path = ?", (name,))
    generate_missing_thumbnails(cfg)
    drawn = (dest / "_img_" / "Bust.jpg").read_bytes()
    with conn:
        conn.execute(
            "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, ?, ?)",
            (pack_id, name, name.rpartition(".")[2], len(project)),
        )

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 1
    models = _models(conn, pack_id)
    assert models[name]["preview_by_name"] == 1
    assert (dest / "_img_" / "Bust.jpg").read_bytes() == drawn
    assert _shows(conn, dest / "_img_" / "Bust.jpg", stl)
    assert _shows(conn, dest / "_img_" / f"{name}.jpg", models[name]["id"])


def _undrawn(conn, pack_id, name, *, by_name=0, thumbnail=False) -> sqlite3.Row:
    with conn:
        model_id = conn.execute(
            "INSERT INTO models (pack_id, relative_path, ext, size_bytes, preview_by_name) VALUES (?, ?, ?, 1, ?)",
            (pack_id, name, name.rsplit(".", 1)[1], by_name),
        ).lastrowid
    if thumbnail:
        library_db.record_thumbnail(conn, model_id, b"drawn")
    return library_db.model_to_render(conn, model_id)


@pytest.mark.parametrize(
    ("beside", "named"),
    [
        ([("Bust.stl", 0, True)], 1),  # drawn, its picture the stem's
        ([("Bust.stl", 0, False)], 1),  # drawn in the same pass, handed out first
        ([("Bust.stl", 1, True)], 0),  # named by its own: the stem's is free
        ([("Bust.step", 0, False)], 1),  # a CAD file, which draws too
        ([("Bust.scad", 0, False)], 0),  # draws nothing
        ([("Parts/Bust.stl", 0, True), ("Bust (2).stl", 0, True)], 0),  # another folder, another stem
    ],
    ids=[
        "beside-a-drawn-one", "beside-one-not-drawn-yet", "beside-one-named-by-its-name",
        "beside-a-step", "beside-a-scad", "alone",
    ],
)
def test_a_models_first_preview_is_named_by_its_name_only_beside_another_of_its_stem(tmp_path, beside, named):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    pack_id = _record_pack(conn, _make_dest(tmp_path, "pack"), "pack")
    for name, by_name, drawn in beside:
        _undrawn(conn, pack_id, name, by_name=by_name, thumbnail=drawn)
    model = _undrawn(conn, pack_id, "Bust.obj")

    named_now = library_db.name_first_preview(conn, model, RENDERABLE_EXTS)

    assert named_now["preview_by_name"] == named
    assert conn.execute("SELECT preview_by_name FROM models WHERE id = ?", (model["id"],)).fetchone()[0] == named


def test_a_whole_pack_asked_at_once_answers_as_each_model_asked_alone(tmp_path):
    """models_sharing_previews, the restore's shrink's question, asks
    shares_its_preview of a pack in one read."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    pack_id = _record_pack(conn, _make_dest(tmp_path, "pack"), "pack")
    for name, by_name in [
        ("Bust.stl", 0), ("Bust.obj", 0),  # a pair
        ("Head.stl", 0), ("Head.obj", 1),  # the other named by its name
        ("Arm.stl", 0), ("Arm.scad", 0),  # the other draws nothing
        ("Leg.stl", 0), ("Parts/Leg.stl", 0), ("Leg (2).stl", 0),  # another folder, another stem
        ("Parts/Base.stl", 0), ("Parts/Base.3mf", 0), ("Parts/Base.obj", 0),  # three, in a folder
    ]:
        _undrawn(conn, pack_id, name, by_name=by_name)
    rows = conn.execute("SELECT id, pack_id, relative_path, preview_by_name FROM models").fetchall()
    one_by_one = {
        row["id"]
        for row in rows
        if not row["preview_by_name"]
        and row["relative_path"].rpartition(".")[2] in RENDERABLE_EXTS
        and library_db.shares_its_preview(conn, row, RENDERABLE_EXTS)
    }

    at_once = library_db.models_sharing_previews(conn, pack_id, RENDERABLE_EXTS)

    assert at_once == one_by_one
    names = {row["id"]: row["relative_path"] for row in rows}
    assert sorted(names[model_id] for model_id in at_once) == [
        "Bust.obj", "Bust.stl", "Parts/Base.3mf", "Parts/Base.obj", "Parts/Base.stl"
    ]


def test_a_model_drawn_before_keeps_its_previews_name(tmp_path):
    """Its picture is `_img_/<stem>.jpg` already; its turn or a changed
    file draws it again there."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    pack_id = _record_pack(conn, _make_dest(tmp_path, "pack"), "pack")
    _undrawn(conn, pack_id, "Bust.stl", thumbnail=True)
    model = _undrawn(conn, pack_id, "Bust.obj", thumbnail=True)

    assert library_db.name_first_preview(conn, model, RENDERABLE_EXTS)["preview_by_name"] == 0


# --- the pictures two drawn before still share --------------------------


def test_a_shared_picture_is_given_to_the_model_it_shows_and_the_other_drawn_again(tmp_path):
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    owner, other = _as_before_299(conn, heads, pack_id)
    picture = (heads / "_img_" / "TESTA2.jpg").read_bytes()
    drawn_at = conn.execute(
        "SELECT generated_at FROM images.thumbnails WHERE model_id = ?", (_models(conn, pack_id)[other]["id"],)
    ).fetchone()[0]

    sorting = shared_previews.sort_out(conn, None)

    assert sorting == shared_previews.Sorting(pictures=1, kept=1, redrawn=1, left=0)
    models = _models(conn, pack_id)
    assert (models[owner]["preview_by_name"], models[owner]["preview_owed"]) == (0, 0)
    assert (models[other]["preview_by_name"], models[other]["preview_owed"]) == (1, 1)

    generate_missing_thumbnails(cfg)

    assert (heads / "_img_" / "TESTA2.jpg").read_bytes() == picture
    models = _models(conn, pack_id)
    assert models[other]["preview_owed"] == 0
    assert _shows(conn, heads / "_img_" / f"{other}.jpg", models[other]["id"])
    # Its thumbnail is the one it had.
    assert conn.execute(
        "SELECT generated_at FROM images.thumbnails WHERE model_id = ?", (models[other]["id"],)
    ).fetchone()[0] == drawn_at
    assert shared_previews.sort_out(conn, None) == shared_previews.Sorting()


def test_the_backfill_sorts_them_out_before_it_draws(tmp_path):
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    _owner, other = _as_before_299(conn, heads, pack_id)
    said = []

    class Progress:
        def scan_started(self): ...
        def scan_finished(self, total_units, workers): ...
        def unit_started(self, *args): ...
        def unit_finished(self, *args): ...
        def sorting_shared(self, done, total):
            said.append((done, total))

    result = generate_missing_thumbnails(cfg, on_progress=Progress())

    assert said == [(1, 1)]
    assert result.processed_models == 1
    assert (heads / "_img_" / f"{other}.jpg").is_file()


@pytest.mark.parametrize(
    "picture", ["unlike-either", "not-there", "the-authors", "too-many-pixels", "a-text-chunk-too-long"]
)
def test_a_picture_that_shows_neither_is_kept_by_neither(tmp_path, picture):
    """Both drawn again for their own. Nothing is deleted. A picture
    Pillow refuses otherwise than with an OSError is one too: it ended
    every backfill of its library at its start."""
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    _as_before_299(conn, heads, pack_id)
    shared = heads / "_img_" / "TESTA2.jpg"
    if picture == "unlike-either":
        Image.new("RGB", (1024, 1024), (255, 0, 255)).save(shared, format="JPEG")
    elif picture == "not-there":
        shared.unlink()
    elif picture == "too-many-pixels":
        shared.write_bytes(_too_many_pixels())
    elif picture == "a-text-chunk-too-long":
        shared.write_bytes(_text_chunk_too_long())
    else:
        library_db.record_pack_original_images(conn, pack_id, ["HLT064 - Heads/_img_/TESTA2.jpg"])

    sorting = shared_previews.sort_out(conn, None)

    assert (sorting.kept, sorting.redrawn) == (0, 2)
    assert {(row["preview_by_name"], row["preview_owed"]) for row in _models(conn, pack_id).values()} == {(1, 1)}
    assert shared.is_file() is (picture != "not-there")


def _as_a_restore_shrank_them_before_420(conn, heads, pack_id, *, shrunk_too=None) -> dict[str, bytes]:
    """The pair as an old version's restore left it: both rows by the
    stem, and the thumbnail shrunk from `_img_/TESTA2.jpg` given to
    `shrunk_too` - both when None - while the other keeps its drawing.
    Their first drawings, by file name."""
    models = _models(conn, pack_id)
    first = {name: library_db.get_thumbnail_data(conn, row["id"]) for name, row in models.items()}
    shrunk = picture_thumbnails.shrunk(heads / "_img_" / "TESTA2.jpg")
    with conn:
        conn.execute("UPDATE models SET preview_by_name = 0 WHERE pack_id = ?", (pack_id,))
    for name, row in models.items():
        if shrunk_too in (None, name):
            with conn:
                conn.execute("DELETE FROM images.thumbnails WHERE model_id = ?", (row["id"],))
            library_db.record_thumbnail(conn, row["id"], shrunk, from_picture=True)
    return first


def test_two_thumbnails_shrunk_from_one_picture_keep_it_for_neither_and_are_drawn_again(tmp_path):
    """They match the picture alike, so the first by path kept it: often
    the model it does not show."""
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    first = _as_a_restore_shrank_them_before_420(conn, heads, pack_id)

    sorting = shared_previews.sort_out(conn, None)

    assert sorting == shared_previews.Sorting(pictures=1, kept=0, redrawn=2, left=0)
    assert {(row["preview_by_name"], row["preview_owed"]) for row in _models(conn, pack_id).values()} == {(1, 0)}
    assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 0

    generate_missing_thumbnails(cfg)

    for name, row in _models(conn, pack_id).items():
        assert library_db.get_thumbnail_data(conn, row["id"]) == first[name]
        assert _shows(conn, heads / "_img_" / f"{name}.jpg", row["id"])


def test_a_drawn_thumbnail_keeps_the_picture_and_a_shrunk_copy_of_it_is_drawn_again(tmp_path):
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    owner = next(name for name, row in _models(conn, pack_id).items() if not row["preview_by_name"])
    other = next(name for name in _models(conn, pack_id) if name != owner)
    first = _as_a_restore_shrank_them_before_420(conn, heads, pack_id, shrunk_too=other)

    sorting = shared_previews.sort_out(conn, None)

    assert sorting == shared_previews.Sorting(pictures=1, kept=1, redrawn=1, left=0)
    models = _models(conn, pack_id)
    assert (models[owner]["preview_by_name"], models[owner]["preview_owed"]) == (0, 0)
    assert (models[other]["preview_by_name"], models[other]["preview_owed"]) == (1, 0)
    assert library_db.get_thumbnail_data(conn, models[other]["id"]) is None

    generate_missing_thumbnails(cfg)

    assert library_db.get_thumbnail_data(conn, models[other]["id"]) == first[other]
    assert library_db.get_thumbnail_data(conn, models[owner]["id"]) == first[owner]
    assert _shows(conn, heads / "_img_" / f"{other}.jpg", models[other]["id"])


def test_a_corrupted_model_is_not_sent_to_be_drawn_again(tmp_path):
    """It keeps no preview."""
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    _owner, other = _as_before_299(conn, heads, pack_id)
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO model_checks (model_id, kind, detail, checked_at) "
            "VALUES (?, 'damaged', 'cut short', 'now')",
            (_models(conn, pack_id)[other]["id"],),
        )

    sorting = shared_previews.sort_out(conn, None)

    assert (sorting.kept, sorting.redrawn) == (1, 0)
    assert (_models(conn, pack_id)[other]["preview_by_name"], _models(conn, pack_id)[other]["preview_owed"]) == (1, 0)


def test_a_picture_the_share_will_not_give_now_is_left_for_the_next_pass(tmp_path, monkeypatch):
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    _as_before_299(conn, heads, pack_id)

    def refused(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(shared_previews.Image, "open", refused)

    assert shared_previews.sort_out(conn, None) == shared_previews.Sorting(pictures=1, left=1)
    assert {row["preview_by_name"] for row in _models(conn, pack_id).values()} == {0}


def test_a_library_that_is_not_there_is_not_sorted(tmp_path):
    cfg, conn, _dest, heads, pack_id = _heads(tmp_path)
    generate_missing_thumbnails(cfg)
    _as_before_299(conn, heads, pack_id)
    with conn:
        conn.execute("UPDATE library_folders SET unavailable_since = 'now'")

    assert shared_previews.sort_out(conn, None) == shared_previews.Sorting()


# --- what reads a model's preview ---------------------------------------


def test_whether_a_model_is_drawn_is_read_from_the_index_not_the_pictures(tmp_path):
    """The sorting asks it of every model of a library before every
    round of a backfill pass. Probed by rowid, each model's ask landed
    on a page of `thumbnails.db` full of pictures' bytes - 1.9 GB for
    two libraries, to return no row."""
    conn = library_db.connect(tmp_path)
    try:
        library_db.initialize_schema(conn)
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + shared_previews._SHARED_SQL, (None, None))]
    finally:
        conn.close()

    assert "SEARCH t USING COVERING INDEX idx_thumbnails_present (model_id=?)" in plan, plan
    assert not [step for step in plan if step.startswith("SEARCH t USING INTEGER PRIMARY KEY")], plan


def test_a_preview_named_by_its_name_is_its_own_to_remove(tmp_path):
    """ToolPreviews: one named by the whole name is the model's alone;
    one named by the stem is the model's when no other there is named by
    it too."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    pack_id = _record_pack(conn, _make_dest(tmp_path, "pack"), "pack")
    _undrawn(conn, pack_id, "Heads/TESTA2.stl")
    _undrawn(conn, pack_id, "Heads/TESTA2.obj", by_name=1)
    _undrawn(conn, pack_id, "Heads/TESTA3.stl")
    _undrawn(conn, pack_id, "Heads/TESTA3.lys")
    rule = ToolPreviews(conn, pack_id)

    assert rule.of("Heads/TESTA2.obj") == ["Heads/_img_/TESTA2.obj.jpg"]
    assert rule.of("Heads/TESTA2.stl") == ["Heads/_img_/TESTA2.jpg", "Heads/_img_/TESTA2.png"]
    assert rule.of("Heads/TESTA3.stl") == []  # still shared, so neither's


def _pictured(tmp_path):
    """A pack whose `Base.stl` keeps `_img_/Base.jpg` (red) and whose
    `Base.obj` has `_img_/Base.obj.jpg` (blue), both drawn."""
    cfg, conn, dest, heads, pack_id = _heads(tmp_path)
    (heads / "_img_").mkdir()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(heads / "_img_" / "TESTA2.jpg", format="JPEG")
    Image.new("RGB", (64, 64), (30, 30, 200)).save(heads / "_img_" / "TESTA2.obj.jpg", format="JPEG")
    models = _models(conn, pack_id)
    with conn:
        conn.execute("UPDATE models SET preview_by_name = 1 WHERE id = ?", (models["TESTA2.obj"]["id"],))
    for row in models.values():
        library_db.record_thumbnail(conn, row["id"], b"drawn")
    conn.close()
    return cfg, heads, pack_id, models


def _admin(client):
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/setup").text).group(1)
    client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def test_each_models_large_picture_and_cover_tile_is_its_own(tmp_path):
    """The reported fault: the OBJ's tile, its large picture and the cover
    it makes are the OBJ's."""
    cfg, heads, pack_id, models = _pictured(tmp_path)
    with TestClient(create_app(cfg)) as client:
        _admin(client)
        obj = client.get(f"/packs/{pack_id}/preview/{models['TESTA2.obj']['id']}")
        stl = client.get(f"/packs/{pack_id}/preview/{models['TESTA2.stl']['id']}")
        assert obj.content == (heads / "_img_" / "TESTA2.obj.jpg").read_bytes()
        assert stl.content == (heads / "_img_" / "TESTA2.jpg").read_bytes()

        page = client.get(f"/packs/{pack_id}/cover/choose").text
        assert re.findall(r'class="cover-candidate-path" title="([^"]+)"', page) == [
            "HLT064 - Heads/TESTA2.obj",
            "HLT064 - Heads/TESTA2.stl",
        ]
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        client.post(
            f"/packs/{pack_id}/cover",
            data={"csrf_token": csrf, "model_id": models["TESTA2.obj"]["id"]},
            follow_redirects=False,
        )
    conn = library_db.connect(cfg.config_path)
    assert library_db.get_pack_cover(conn, pack_id)["relative_path"] == "HLT064 - Heads/_img_/TESTA2.obj.jpg"
    conn.close()


def test_the_progress_control_says_the_matching_once_it_ends():
    from tests.unit.test_live_progress import _FakeJobs
    from omnichest3d.webui.routes_admin_jobs import _LiveThumbnailProgress

    jobs = _FakeJobs()
    progress = _LiveThumbnailProgress(jobs, label="Models")

    progress.sorting_shared(64, 18_221)
    assert jobs.snapshots[-1].current == "Matching pictures shared by models of the same name in “Models”: 64 of 18,221"
    assert not jobs.snapshots[-1].log_lines
    progress.sorting_shared(18_221, 18_221)
    assert jobs.snapshots[-1].log_lines[-1] == (
        "Matched 18,221 pictures shared by models of the same name in “Models” to the model each shows. "
        "The other models are drawn again for pictures of their own."
    )
    assert "—" not in jobs.snapshots[-1].log_lines[-1]
