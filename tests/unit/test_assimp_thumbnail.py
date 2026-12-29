"""FBX and Blender loading and rendering (rendering/assimp_thumbnail.py).

FBX fixtures are real files: assimp exports binary FBX, so the round trip
below writes one and reads it back through the same code path production uses.
**Blender fixtures cannot be built** - assimp reads `.blend` and does not
write it, and nothing else here can - so the reading of Blender files was
measured against 120 real files, while the logic that needs (`_is_only_a_box`)
is tested directly on arrays where a fixture would prove nothing extra.
"""

import zipfile

import numpy as np
import pytest
from PIL import Image

from omnichest3d.execution.thumbnailing import _RENDERERS
from omnichest3d.rendering.assimp_thumbnail import (
    _is_only_a_box,
    _triangles,
    load_assimp_vectors,
    render_assimp_thumbnail,
)
from omnichest3d.rendering.result import RenderResult, SkipReason

_TETRA_OBJ = "v 0 0 0\nv 1 0 0\nv 0 9 0\nv 0 0 2\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n"

_CUBE_OBJ = """\
v -1 -1 -1
v  1 -1 -1
v  1  1 -1
v -1  1 -1
v -1 -1  1
v  1 -1  1
v  1  1  1
v -1  1  1
f 1 3 2
f 1 4 3
f 5 6 7
f 5 7 8
f 1 2 6
f 1 6 5
f 3 4 8
f 3 8 7
f 2 3 7
f 2 7 6
f 1 5 8
f 1 8 4
"""


def _fbx(tmp_path, obj_text: str, name: str = "model.fbx"):
    """A real binary FBX, written by assimp's own exporter from OBJ."""
    impasse = pytest.importorskip("impasse")
    from impasse.constants import ProcessingStep

    source = tmp_path / "source.obj"
    source.write_text(obj_text)
    scene = impasse.load(str(source), processing=ProcessingStep.Triangulate)
    out = tmp_path / name
    impasse.export(scene, str(out), "fbx")
    assert out.read_bytes().startswith(b"Kaydara FBX Binary"), "the fixture is not an FBX"
    return out


def test_a_real_fbx_renders_an_rgba_image_of_the_requested_size(tmp_path):
    result = render_assimp_thumbnail(_fbx(tmp_path, _TETRA_OBJ), 128)

    assert result.ok and result.reason is None
    assert isinstance(result.image, Image.Image)
    assert result.image.mode == "RGBA"
    assert result.image.size == (128, 128)
    assert (np.array(result.image)[..., 3] > 0).any()  # something was drawn


def test_an_fbx_keeps_the_axes_it_declares_unlike_an_obj(tmp_path):
    """OBJ gets a quarter turn because the format records nothing about
    which way is up. These two do: Blender is Z-up natively and an FBX
    declares its own UpAxis, which assimp applies on import. Turning them
    anyway laid ten of eleven real tabletop miniatures on their backs
    (mesh_render.y_up_to_z_up)."""
    vectors = _triangles(_fbx(tmp_path, _TETRA_OBJ))  # tall in Y, in the file

    corners = vectors.reshape(-1, 3)
    extent = (corners.max(axis=0) - corners.min(axis=0)).tolist()
    assert extent == pytest.approx([1, 9, 2]), "the file's own axes, untouched"


def test_every_mesh_in_the_scene_is_loaded_not_only_the_first(tmp_path):
    """An FBX is a scene, not a mesh. A 396-mesh kitbash that rendered
    only its first part would look plausible and be wrong."""
    two_objects = "o first\n" + _TETRA_OBJ + "o second\nv 5 0 0\nv 6 0 0\nv 5 1 0\nf -3 -2 -1\n"

    vectors = _triangles(_fbx(tmp_path, two_objects, "two.fbx"))

    assert len(vectors) == 5, "four triangles from the first object and one from the second"


def test_a_scene_that_is_nothing_but_a_box_is_refused_rather_than_drawn(tmp_path):
    """Five of 120 real `.blend` files come back as a lone 12-triangle
    mesh named `Cube` - a leftover default cube sharing the file with the
    real sculpt, which assimp could not read. Drawn, they are a flawless
    grey cube with nothing to say it is wrong, and stl_thumbnail.py
    already settled that a wrong success is worse than a failure."""
    result = render_assimp_thumbnail(_fbx(tmp_path, _CUBE_OBJ, "cube.fbx"), 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE
    assert "bare box" in result.detail


def test_load_assimp_vectors_reads_an_fbx_for_the_viewer(tmp_path):
    """The viewer's public loader returns the same triangles the
    thumbnail reads, and keeps the file's own axes."""
    vectors = load_assimp_vectors(_fbx(tmp_path, _TETRA_OBJ))

    assert vectors.shape == (4, 3, 3)
    corners = vectors.reshape(-1, 3)
    extent = (corners.max(axis=0) - corners.min(axis=0)).tolist()
    assert extent == pytest.approx([1, 9, 2])


def test_load_assimp_vectors_refuses_a_bare_box_as_a_valueerror(tmp_path):
    """The bare-box refusal render_assimp_thumbnail applies is the
    viewer's too - and it is a ValueError, not the SkipReason a thumbnail
    speaks, because the mesh route turns a raised reason into its 422."""
    pytest.importorskip("impasse")
    with pytest.raises(ValueError, match="bare box"):
        load_assimp_vectors(_fbx(tmp_path, _CUBE_OBJ, "cube.fbx"))


def test_the_box_guard_needs_both_twelve_triangles_and_eight_corners():
    box = np.array(
        [[[x, y, z] for x, y, z in tri] for tri in _corner_triangles()], np.float32
    )
    assert _is_only_a_box(box)

    assert not _is_only_a_box(box[:11]), "eleven triangles is not a closed box"
    assert not _is_only_a_box(np.concatenate([box, box[:1] + 4.0])), "a box plus something else"

    # Twelve triangles that stand on more than eight positions are a
    # twelve-triangle model, which is a thing that exists.
    fan = np.arange(36, dtype=np.float32).reshape(12, 3, 1) * np.array([1.0, 2.0, 3.0], np.float32)
    assert not _is_only_a_box(fan)


def test_the_box_guard_survives_a_rotation(tmp_path):
    """Deliberately not "the eight positions are the bounding box's
    corners": that is true of the files seen here and false of the same
    placeholder under any transform, and nothing but a box stands on
    twelve triangles and eight points."""
    box = np.array([[[x, y, z] for x, y, z in tri] for tri in _corner_triangles()], np.float32)
    angle = np.pi / 5
    turn = np.array(
        [[np.cos(angle), -np.sin(angle), 0], [np.sin(angle), np.cos(angle), 0], [0, 0, 1]],
        np.float32,
    )

    assert _is_only_a_box(box @ turn.T)


def _corner_triangles():
    corners = [
        (-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
        (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1),
    ]
    faces = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3),
    ]
    return [[corners[i] for i in face] for face in faces]


def test_an_assimp_error_is_a_skip_even_though_it_is_not_an_exception(tmp_path, monkeypatch):
    """`AssimpError` derives from BaseException, so `except Exception` -
    which is how every other loader here catches a bad file - does not
    see it. A pre-2011 FBX raises it, and a fifth of this library's FBX
    is pre-2011, so getting this wrong would take a worker down rather
    than record a skip."""
    impasse = pytest.importorskip("impasse")
    from impasse.errors import AssimpError

    assert not issubclass(AssimpError, Exception), "the hazard this test exists for is gone"

    def refuse(*args, **kwargs):
        raise AssimpError("Could not import file!")

    monkeypatch.setattr(impasse, "load", refuse)
    path = tmp_path / "ancient.fbx"
    path.write_bytes(b"Kaydara FBX Binary  \x00" + b"\x00" * 256)

    result = render_assimp_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE
    assert "Could not import file" in result.detail


def test_a_failure_carries_assimps_own_words_not_the_binding_s(tmp_path):
    """`impasse` raises one sentence for every failure - "Could not
    import file!" - and drops the one assimp wrote. For the fifth of
    this library's FBX that predates 2011, assimp's sentence names the
    version and the binding's names nothing, and the first of those must
    reach a human."""
    pytest.importorskip("impasse")
    path = tmp_path / "junk.fbx"
    path.write_bytes(b"this is not a model at all\n" * 10)

    result = render_assimp_thumbnail(path, 64)

    assert result.reason is SkipReason.UNREADABLE
    assert "FBX-Parser" in result.detail, result.detail
    assert "Could not import file" not in result.detail


@pytest.mark.parametrize("suffix", [".fbx", ".blend"])
def test_a_png_wearing_a_mesh_extension_is_not_a_model(tmp_path, suffix):
    path = tmp_path / f"preview{suffix}"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)

    result = render_assimp_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == f"PNG image with a {suffix} extension"


@pytest.mark.parametrize("suffix", [".fbx", ".blend"])
def test_a_zip_wearing_a_mesh_extension_is_not_a_model(tmp_path, suffix):
    """Neither format is ever a zip (content_kinds.may_be_a_zip): the rule
    that renames gives this one `.zip`, so it is sent to be renamed."""
    path = tmp_path / f"parts{suffix}"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("part.stl", b"solid part\nendsolid part\n")

    result = render_assimp_thumbnail(path, 64)

    assert (result.reason, result.detail) == (SkipReason.NOT_A_MODEL, f"ZIP archive with a {suffix} extension")


def test_a_missing_file_is_reported_as_unreadable(tmp_path):
    result = render_assimp_thumbnail(tmp_path / "gone.fbx", 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE


def test_blend_is_read_by_assimp_and_fbx_by_ufbx_first(tmp_path, monkeypatch):
    """FBX by ufbx and by assimp where ufbx cannot; a Blender file by
    assimp, and judged by its blocks."""
    from omnichest3d.rendering import blend_thumbnail
    from omnichest3d.rendering.fbx_mesh import render_fbx_thumbnail

    assert _RENDERERS["fbx"] is render_fbx_thumbnail
    assert _RENDERERS["blend"] is blend_thumbnail.render_blend_thumbnail
    asked = []

    def refuse(*args):
        asked.append(args)
        return RenderResult.skipped(SkipReason.UNREADABLE, "no")

    monkeypatch.setattr(blend_thumbnail, "render_assimp_thumbnail", refuse)
    path = tmp_path / "a.blend"
    path.write_bytes(b"not a blend")

    result = _RENDERERS["blend"](path, 64)

    assert asked == [(path, 64, None)] and result.verdict.kind == "no_model"
