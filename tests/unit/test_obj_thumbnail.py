"""Wavefront OBJ loading and rendering (rendering/obj_thumbnail.py).

Every syntax exercised here was found in real files, not in the specification.
vtkOBJReader abandons two real exports whole, and both of them have a test.
"""

import threading
import numpy as np
import pytest
from PIL import Image

from omnichest3d import orientation
from omnichest3d.rendering import mesh_render
from omnichest3d.rendering.obj_thumbnail import _triangles, load_obj_vectors, render_obj_thumbnail
from omnichest3d.rendering.result import SkipReason
from omnichest3d.rendering.stl_thumbnail import render_stl_thumbnail
from omnichest3d.webui.mesh_export import vectors_to_binary_stl

# A unit tetrahedron, written the plainest way an OBJ can be written.
_TETRA = """\
# a comment
v 0 0 0
v 1 0 0
v 0 1 0
v 0 0 1
f 1 2 3
f 1 2 4
f 1 3 4
f 2 3 4
"""


def _write(path, text: str, newline: bytes = b"\n"):
    path.write_bytes(text.replace("\n", newline.decode()).encode())
    return path


def _as_rendered(*points):
    """Expected geometry, written in the OBJ file's own Y-up coordinates
    and turned the quarter turn the loader applies to every OBJ. Written
    this way so each test below still reads in the numbers that are
    actually in its fixture - the rotation itself is pinned once, by
    test_every_obj_is_turned_from_y_up_to_z_up."""
    return [[x, -z, y] for x, y, z in points]


def test_a_plain_obj_loads_every_face(tmp_path):
    vectors, unusable = _triangles(_write(tmp_path / "tetra.obj", _TETRA))

    assert vectors.shape == (4, 3, 3)
    assert unusable == 0
    assert vectors[0].tolist() == _as_rendered((0, 0, 0), (1, 0, 0), (0, 1, 0))


def test_load_obj_vectors_arrives_z_up_for_the_viewer(tmp_path):
    """The 3D viewer's public loader turns the same quarter turn the
    thumbnail does, so a vertex the file puts up in Y comes back up in Z -
    the 3D view and the thumbnail stand the same way up."""
    text = "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n"

    vectors = load_obj_vectors(_write(tmp_path / "flat.obj", text))

    assert vectors.shape == (1, 3, 3)
    # The Y-up (0, 1, 0) corner is Z-up (0, 0, 1) once turned.
    assert vectors[0].tolist() == [[0, 0, 0], [1, 0, 0], [0, 0, 1]]


def test_load_obj_vectors_raises_when_there_are_no_faces(tmp_path):
    with pytest.raises(ValueError, match="no faces"):
        load_obj_vectors(_write(tmp_path / "cloud.obj", "v 0 0 0\nv 1 0 0\n"))


def test_every_obj_is_turned_from_y_up_to_z_up(tmp_path):
    """OBJ inherits Maya's Y-up convention through every tool that
    exports it, and mesh_render's camera assumes Z-up because print
    models are authored that way. Four of one library's five OBJs are
    Y-up and render standing on their nose without this quarter turn.
    Applied to every OBJ, not guessed at per file - see _z_up for the
    heuristic that was measured and rejected."""
    # Tall in Y and shallow in Z, in the file's own coordinates.
    text = "v 0 0 0\nv 1 0 0\nv 0 9 0\nv 0 0 2\nf 1 2 3\nf 1 3 4\n"

    vectors, _ = _triangles(_write(tmp_path / "tall.obj", text))

    assert vectors[0].tolist() == [[0, 0, 0], [1, 0, 0], [0, 0, 9]]
    corners = vectors.reshape(-1, 3)
    extent = (corners.max(axis=0) - corners.min(axis=0)).tolist()
    assert extent == [1, 2, 9], "the file's tall axis is the rendered up axis"



# A tetrahedron a different length along each axis, so that each of the
# 24 turns stands it differently; its points in the OBJ's own Y-up.
_LOPSIDED_POINTS = [(0, 0, 0), (1, 0, 0), (0, 2, 0), (0, 0, 3)]
_LOPSIDED_FACES = [(1, 2, 3), (1, 2, 4), (1, 3, 4), (2, 3, 4)]
_LOPSIDED = "".join(f"v {x} {y} {z}\n" for x, y, z in _LOPSIDED_POINTS) + "".join(
    f"f {a} {b} {c}\n" for a, b, c in _LOPSIDED_FACES
)
#: Two turns, about Z and then Y: neither undoes the OBJ's quarter turn
#: about X, nor commutes with it.
_SAVED_TURN = orientation.turn(orientation.turn(None, "z"), "y")


def test_a_saved_turn_turns_an_obj_after_its_quarter_turn_as_it_turns_the_same_stl(tmp_path, monkeypatch):
    """An OBJ is turned Z-up as it is read, and an admin's saved turn
    goes on top of that: the OBJ is drawn as the same model in an STL,
    already Z-up, is drawn under the same turn. The other order, the
    saved turn first, would draw another mesh."""
    obj = _write(tmp_path / "lopsided.obj", _LOPSIDED)
    in_file = np.array([[_LOPSIDED_POINTS[i - 1] for i in face] for face in _LOPSIDED_FACES], dtype=np.float32)
    z_up = np.array([_as_rendered(*triangle) for triangle in in_file.tolist()], dtype=np.float32)
    stl = tmp_path / "lopsided.stl"
    stl.write_bytes(vectors_to_binary_stl(z_up))
    drawn = []
    render = mesh_render._render

    here = threading.current_thread()

    def recorded(vectors, render_size):
        # Not what a thumbnail job of an earlier test still draws.
        if threading.current_thread() is here:
            drawn.append(np.array(vectors, dtype=np.float64))
        return render(vectors, render_size)

    monkeypatch.setattr(mesh_render, "_render", recorded)

    from_obj = render_obj_thumbnail(obj, 96, _SAVED_TURN)
    from_stl = render_stl_thumbnail(stl, 96, _SAVED_TURN)

    assert from_obj.ok and from_stl.ok
    np.testing.assert_array_equal(drawn[0], drawn[1])
    assert from_obj.image.tobytes() == from_stl.image.tobytes()
    turned_first = np.array([_as_rendered(*t) for t in orientation.apply(in_file, _SAVED_TURN).tolist()])
    assert not np.array_equal(turned_first, drawn[0])
    assert not np.array_equal(z_up, drawn[0])  # the saved turn moved it


def test_a_valid_obj_renders_an_rgba_image_of_the_requested_size(tmp_path):
    result = render_obj_thumbnail(_write(tmp_path / "tetra.obj", _TETRA), 128)

    assert result.ok and result.reason is None
    assert isinstance(result.image, Image.Image)
    assert result.image.mode == "RGBA"
    assert result.image.size == (128, 128)
    assert (np.array(result.image)[..., 3] > 0).any()  # something was drawn


def test_a_polygon_is_fan_triangulated_from_its_first_corner(tmp_path):
    """`f` takes any number of corners. A quad is two triangles sharing
    the first vertex, and a pentagon is three - the renderer only ever
    sees triangles."""
    quad = "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nf 1 2 3 4\n"

    vectors, unusable = _triangles(_write(tmp_path / "quad.obj", quad))

    assert vectors.shape == (2, 3, 3)
    assert unusable == 0
    assert vectors[0].tolist() == _as_rendered((0, 0, 0), (1, 0, 0), (1, 1, 0))
    assert vectors[1].tolist() == _as_rendered((0, 0, 0), (1, 1, 0), (0, 1, 0))


def test_every_corner_token_form_produces_the_same_mesh(tmp_path):
    """`v`, `v/vt`, `v/vt/vn`, `v//vn` and the bare `v//` that CHITUBOX
    writes - the last is the one vtkOBJReader rejects the whole file
    over ("Invalid token after // in OBJ file"), on a real 51,218-face
    export in the library."""
    vertices = "v 0 0 0\nv 1 0 0\nv 0 1 0\n"
    forms = [
        "f 1 2 3",
        "f 1/1 2/2 3/3",
        "f 1/1/1 2/2/2 3/3/3",
        "f 1//1 2//2 3//3",
        "f 1// 2// 3//",
    ]

    meshes = [
        _triangles(_write(tmp_path / f"form{i}.obj", vertices + form + "\n"))
        for i, form in enumerate(forms)
    ]

    assert all(unusable == 0 for _, unusable in meshes)
    for vectors, _ in meshes:
        assert vectors.tolist() == meshes[0][0].tolist()
    assert meshes[0][0].shape == (1, 3, 3)


def test_negative_indices_count_back_from_the_vertices_seen_so_far(tmp_path):
    """netfabb writes relative indices, and `-1` means the LAST vertex
    read at that point in the file - not the last in the file. Two
    groups, each naming its own three vertices, is the case that tells
    the two readings apart. vtkOBJReader rejects the file outright
    ("Unexpected point index value: -1")."""
    text = (
        "v 0 0 0\nv 1 0 0\nv 0 1 0\n"
        "f -3 -2 -1\n"
        "v 0 0 5\nv 1 0 5\nv 0 1 5\n"
        "f -3 -2 -1\n"
    )

    vectors, unusable = _triangles(_write(tmp_path / "relative.obj", text))

    assert unusable == 0
    assert vectors.shape == (2, 3, 3)
    assert vectors[0].tolist() == _as_rendered((0, 0, 0), (1, 0, 0), (0, 1, 0))
    assert vectors[1].tolist() == _as_rendered((0, 0, 5), (1, 0, 5), (0, 1, 5))


def test_crlf_line_endings_load_the_same_as_unix_ones(tmp_path):
    unix, _ = _triangles(_write(tmp_path / "unix.obj", _TETRA))
    dos, _ = _triangles(_write(tmp_path / "dos.obj", _TETRA, newline=b"\r\n"))

    assert dos.tolist() == unix.tolist()


def test_extra_fields_after_the_coordinates_are_ignored(tmp_path):
    """A `v` line may carry a fourth `w` component, or three colour
    channels after the coordinates. Only the first three are geometry."""
    text = "v 0 0 0 1.0\nv 1 0 0 0.5 0.5 0.5\nv 0 1 0\nf 1 2 3\n"

    vectors, unusable = _triangles(_write(tmp_path / "extra.obj", text))

    assert unusable == 0
    assert vectors[0].tolist() == _as_rendered((0, 0, 0), (1, 0, 0), (0, 1, 0))


def test_texture_normal_and_material_lines_are_skipped_silently(tmp_path):
    text = (
        "mtllib thing.mtl\no thing\ng group\ns 1\nusemtl grey\n"
        "vt 0 0\nvn 0 0 1\nvp 0.5\n"
        "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n"
    )

    vectors, unusable = _triangles(_write(tmp_path / "decorated.obj", text))

    assert vectors.shape == (1, 3, 3)
    assert unusable == 0, "a line this reader ignores is not a line it could not read"


def test_an_unreadable_vertex_keeps_its_index_so_later_faces_stay_right(tmp_path):
    """The one line that cannot simply be dropped: every absolute index
    after it would point at the wrong vertex. It is held as NaN, which
    mesh_render already drops at the array boundary - so the triangle
    that uses it is lost and the ones that do not are not."""
    text = (
        "v 0 0 0\nv 1 0 0\nv nonsense 1 0\nv 0 0 1\n"
        "f 1 2 3\n"  # touches the bad vertex
        "f 1 2 4\n"  # does not
    )

    vectors, unusable = _triangles(_write(tmp_path / "badvertex.obj", text))

    assert unusable == 1
    assert vectors.shape == (2, 3, 3)
    assert vectors[1].tolist() == _as_rendered((0, 0, 0), (1, 0, 0), (0, 0, 1))
    assert np.isnan(vectors[0]).any()


def test_a_render_says_how_many_lines_it_could_not_read(tmp_path):
    text = "v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 x 4\n"

    result = render_obj_thumbnail(_write(tmp_path / "partly.obj", text), 64)

    assert result.ok, "one bad line does not lose the model"
    assert result.note == "skipped 1 unreadable line"


def test_a_face_naming_a_vertex_that_does_not_exist_is_dropped_and_counted(tmp_path):
    text = "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\nf 1 2 99\n"

    vectors, unusable = _triangles(_write(tmp_path / "outofrange.obj", text))

    assert vectors.shape == (1, 3, 3)
    assert unusable == 1


def test_a_face_with_fewer_than_three_corners_is_not_a_face(tmp_path):
    text = "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2\nf 1 2 3\n"

    vectors, unusable = _triangles(_write(tmp_path / "edge.obj", text))

    assert vectors.shape == (1, 3, 3)
    assert unusable == 1


def test_index_zero_names_nothing_because_obj_counts_from_one(tmp_path):
    text = "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 0 1 2\n"

    vectors, unusable = _triangles(_write(tmp_path / "zero.obj", text))

    assert vectors.shape == (0, 3, 3)
    assert unusable == 1


def test_a_point_cloud_with_no_faces_is_reported_as_no_geometry(tmp_path):
    text = "".join(f"v {i} 0 0\n" for i in range(10))

    result = render_obj_thumbnail(_write(tmp_path / "cloud.obj", text), 64)

    assert result.image is None
    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail == "no faces"


def test_an_empty_file_is_reported_as_no_geometry(tmp_path):
    path = tmp_path / "empty.obj"
    path.write_bytes(b"")

    result = render_obj_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.NO_GEOMETRY


def test_a_png_wearing_an_obj_extension_is_not_a_model(tmp_path):
    """The library holds 1,481 files that are not models at all wearing a
    model extension. An OBJ is text, so a PNG does not raise here the way
    it does for STL - it parses to nothing - and NO_GEOMETRY would be the
    wrong story to tell about it."""
    path = tmp_path / "preview.obj"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)

    result = render_obj_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == "PNG image with a .obj extension"


def test_a_macos_metadata_fork_is_not_a_model(tmp_path):
    path = tmp_path / "._Dragon.obj"
    path.write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 512)

    result = render_obj_thumbnail(path, 64)

    assert result.reason is SkipReason.NOT_A_MODEL
    assert "AppleDouble" in result.detail


def test_a_missing_file_is_reported_as_unreadable(tmp_path):
    result = render_obj_thumbnail(tmp_path / "gone.obj", 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE
    assert "FileNotFoundError" in result.detail


def test_a_single_degenerate_triangle_still_names_its_own_reason(tmp_path):
    """The renderer's reasons survive the OBJ path unchanged - a mesh
    that is one point is DEGENERATE_GEOMETRY, not NO_GEOMETRY."""
    text = "v 5 5 5\nf 1 1 1\n"

    result = render_obj_thumbnail(_write(tmp_path / "point.obj", text), 64)

    assert result.image is None
    assert result.reason is SkipReason.DEGENERATE_GEOMETRY


def test_an_obj_starting_with_a_byte_order_mark_keeps_its_first_vertex(tmp_path):
    """`EF BB BF v 0 0 0` matched no line kind, so the first vertex was
    dropped, every face named the vertex after the one it meant, and the
    last fell off the end - one triangle of three, of the wrong corners,
    drawn without a word."""
    body = b"v 0 0 0\nv 10 0 0\nv 0 10 0\nv 0 0 10\nf 1 2 3\nf 1 2 4\nf 2 3 4\n"
    plain, marked = tmp_path / "plain.obj", tmp_path / "marked.obj"
    plain.write_bytes(body)
    marked.write_bytes(b"\xef\xbb\xbf" + body)

    assert np.array_equal(load_obj_vectors(marked), load_obj_vectors(plain))
    assert load_obj_vectors(marked).shape == (3, 3, 3)
    assert _triangles(marked)[1] == 0  # nothing unusable
