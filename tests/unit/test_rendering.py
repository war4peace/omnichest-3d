import re

import numpy as np
from PIL import Image
from stl import mesh as stl_mesh

from omnichest3d.rendering.mesh_render import _drop_far_flung, y_up_to_z_up
from omnichest3d.rendering.result import SkipReason
from omnichest3d.rendering.stl_thumbnail import load_stl, load_stl_vectors, render_stl_thumbnail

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


def _write_cube_stl(path, num_triangles=12):
    faces = _CUBE_FACES
    if num_triangles > 12:
        # repeat the face list to synthesize a mesh with more triangles
        reps = -(-num_triangles // 12)
        faces = np.tile(_CUBE_FACES, (reps, 1))[:num_triangles]
    mesh = stl_mesh.Mesh(np.zeros(faces.shape[0], dtype=stl_mesh.Mesh.dtype))
    for i, f in enumerate(faces):
        for j in range(3):
            mesh.vectors[i][j] = _CUBE_VERTICES[f[j]]
    mesh.save(str(path))


def _write_two_cubes_stl(path):
    """Two separated solids, ~1,200 triangles - enough that stride
    subsampling would visibly open the surface."""
    faces = np.tile(_CUBE_FACES, (50, 1))
    tris = []
    for offset in ([0.0, 0.0, 0.0], [3.0, 0.0, 0.0]):
        for f in faces:
            tris.append([_CUBE_VERTICES[f[j]] + offset for j in range(3)])
    mesh = stl_mesh.Mesh(np.zeros(len(tris), dtype=stl_mesh.Mesh.dtype))
    for i, tri in enumerate(tris):
        mesh.vectors[i] = tri
    mesh.save(str(path))


def _write_sphere_stl(path, rings=8, segments=8):
    """A UV sphere - a genuinely curved surface, which a cube is not."""
    theta = np.linspace(0, np.pi, rings + 1)
    phi = np.linspace(0, 2 * np.pi, segments + 1)
    pts = np.stack(
        [
            np.outer(np.sin(theta), np.cos(phi)),
            np.outer(np.sin(theta), np.sin(phi)),
            np.outer(np.cos(theta), np.ones_like(phi)),
        ],
        axis=-1,
    )
    tris = []
    for i in range(rings):
        for j in range(segments):
            a, b, c, d = pts[i, j], pts[i, j + 1], pts[i + 1, j + 1], pts[i + 1, j]
            tris.append([a, b, c])
            tris.append([a, c, d])
    mesh = stl_mesh.Mesh(np.zeros(len(tris), dtype=stl_mesh.Mesh.dtype))
    for i, tri in enumerate(tris):
        mesh.vectors[i] = tri
    mesh.save(str(path))

def test_valid_cube_renders_an_rgba_image_of_the_requested_size(tmp_path):
    path = tmp_path / "cube.stl"
    _write_cube_stl(path)

    result = render_stl_thumbnail(path, 128)

    assert result.ok and result.reason is None
    assert isinstance(result.image, Image.Image)
    assert result.image.mode == "RGBA"
    assert result.image.size == (128, 128)
    arr = np.array(result.image)
    assert (arr[..., 3] > 0).any()  # something was actually drawn


def test_zero_triangle_mesh_is_reported_as_no_geometry(tmp_path):
    path = tmp_path / "empty.stl"
    mesh = stl_mesh.Mesh(np.zeros(0, dtype=stl_mesh.Mesh.dtype))
    mesh.save(str(path))

    result = render_stl_thumbnail(path, 128)

    assert result.image is None
    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail == "0 triangles"


def test_degenerate_coincident_vertex_mesh_is_reported_as_degenerate(tmp_path):
    path = tmp_path / "degenerate.stl"
    faces = np.zeros((4, 3), dtype=int)  # all vertices index 0 -> single point
    mesh = stl_mesh.Mesh(np.zeros(faces.shape[0], dtype=stl_mesh.Mesh.dtype))
    for i in range(faces.shape[0]):
        for j in range(3):
            mesh.vectors[i][j] = [5.0, 5.0, 5.0]
    mesh.save(str(path))

    result = render_stl_thumbnail(path, 128)

    assert result.image is None
    assert result.reason is SkipReason.DEGENERATE_GEOMETRY
    assert "4 triangles" in result.detail  # says how much was there, not just that it failed


def test_a_header_counting_more_than_any_stl_holds_says_what_the_file_holds(tmp_path):
    """Shaped like the real casualties: B3dwarf Hornboy Sculpture's trio,
    whose binary headers declare 808,464,432 triangles because bytes
    80-84 are the ASCII string "0000" (0x30303030). numpy-stl's *File too
    large* was kept as the only thing that said why; what the file holds
    says it, in its Corrupted mark's words."""
    path = tmp_path / "hornboy.stl"
    path.write_bytes(b"B3dwarf Hornboy".ljust(80, b"\x00") + b"0000")

    result = render_stl_thumbnail(path, 128)

    assert result.image is None
    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail == "holds no model: is 84 bytes, and what would be its header counts no triangles"
    assert result.detail == result.verdict.describe()


def test_a_png_wearing_a_stl_extension_is_not_a_failure_but_not_a_model(tmp_path):
    """323 of the first backfill's 1,480 blanks were exactly this - e.g.
    images/large_preview_McGonagall_split.stl, whose 4-byte "triangle
    count" field reads 2,384,480,968. Nothing is wrong with this tool
    when it meets one, and the reason has to say so."""
    path = tmp_path / "large_preview.stl"
    # Bytes 80-84 are the binary-STL triangle count; a real image puts
    # arbitrary data there, so the loader raises.
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x8e" * 76 + b"\x8e\x1e\x24\x00" + b"\x00" * 64)

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == "PNG image with a .stl extension"


def test_a_foreign_file_that_parses_as_an_empty_stl_is_still_not_a_model(tmp_path):
    """The subtle half, and the reason the sniff is consulted twice.

    Binary STL is 80 free-form header bytes then a 4-byte triangle
    count, so any foreign file with zeros at 80-84 loads cleanly as a
    valid STL of no triangles - no exception at all. Reporting that as
    "no geometry" would blame the geometry for a file that was never a
    model.
    """
    path = tmp_path / "preview.stl"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == "PNG image with a .stl extension"


def test_a_png_that_parses_as_a_real_mesh_is_still_rejected(tmp_path):
    """The worst of the three cases, and the one that is not a failure at
    all. Bytes 80-84 of a binary STL are the triangle count, so a PNG
    with a small plausible number there loads as a mesh of garbage floats
    and RENDERS. Measured on the real library: 16 PNG previews in a
    single pack produced 16 nonsense thumbnails exactly this way,
    declaring between 17 and 735 triangles. The user sees those, so a
    wrong success is worse than a failure.
    """
    path = tmp_path / "card_preview_Narcissa.stl"
    _write_cube_stl(path)
    data = bytearray(path.read_bytes())
    data[0:8] = b"\x89PNG\r\n\x1a\n"  # real geometry behind a PNG signature
    path.write_bytes(bytes(data))

    result = render_stl_thumbnail(path, 128)

    assert result.image is None, "a PNG must never produce a thumbnail"
    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == "PNG image with a .stl extension"


def test_a_two_byte_signature_never_overrules_a_model_that_parses(tmp_path):
    """The limit on the rule above. An STL's 80 header bytes are usually
    the exporter's name, and "BMW chassis" opens with BMP's entire
    two-byte signature - discarding a real model over that would be a
    worse trade than the one being fixed."""
    path = tmp_path / "chassis.stl"
    _write_cube_stl(path)
    data = bytearray(path.read_bytes())
    data[0:11] = b"BMW chassis"
    path.write_bytes(bytes(data))

    result = render_stl_thumbnail(path, 128)

    assert result.ok, "a real model was thrown away over its header text"
    assert result.image.size == (128, 128)


def test_a_macos_metadata_fork_is_reported_as_not_a_model(tmp_path):
    """AppleDouble forks, written beside the real file by macOS (removed
    at intake; they must be correctly named here)."""
    path = tmp_path / "._Dragon.stl"
    path.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + b"\x00" * 512)

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == "macOS metadata (AppleDouble) with a .stl extension"


def test_a_large_mesh_renders_every_triangle_rather_than_subsampling(tmp_path):
    """The bug the whole VTK swap exists to kill.

    MAX_RENDER_TRIANGLES used to reduce a mesh with `vectors[::stride]`.
    On an STL - a triangle soup with no shared vertices - that is not
    decimation: it punches holes in the surface and the render fills with
    salt-and-pepper noise where the interior shows through. Two real
    models were reported for exactly this, one of them only 4.6% over the
    cap and so losing half its triangles.

    A shifted copy of the cube gives two separated solids; subsampling
    every other triangle would open at least one of them. The assertion
    is on the rendered result, not on a triangle count, because "the
    surface is closed" is the property that actually matters.
    """
    path = tmp_path / "big.stl"
    _write_two_cubes_stl(path)

    result = render_stl_thumbnail(path, 256)
    assert result.ok
    arr = np.array(result.image)

    opaque = arr[..., 3] > 250
    assert opaque.sum() > 2000, "almost nothing was drawn"
    # A holed surface shows as isolated transparent pixels INSIDE the
    # silhouette. Fill each row between its first and last drawn pixel and
    # count what is still missing.
    holes = 0
    for row in range(arr.shape[0]):
        drawn = np.nonzero(opaque[row])[0]
        if len(drawn) < 2:
            continue
        holes += (~opaque[row, drawn[0]:drawn[-1] + 1]).sum()
    assert holes / opaque.sum() < 0.35, f"surface is full of holes: {holes} gap pixels"


def test_non_finite_vertices_drop_only_their_own_triangles(tmp_path):
    """Fixed at the boundary rather than in each renderer.

    Real model: KpStudio Kylo Ren .../Bust/supports/head.stl - 1,067,746
    valid triangles of which 160 carry a NaN vertex. min/max propagate
    NaN across the whole array, so the old extent guard threw away the
    entire model over 0.015% of it.
    """
    path = tmp_path / "nan.stl"
    _write_cube_stl(path, num_triangles=48)
    mesh = stl_mesh.Mesh.from_file(str(path))
    mesh.vectors[3][1] = [np.nan, np.nan, np.nan]
    mesh.vectors[17][0] = [np.inf, 0.0, 0.0]
    mesh.save(str(path))

    result = render_stl_thumbnail(path, 128)

    assert result.ok, "two bad triangles must not discard the mesh"
    assert (np.array(result.image)[..., 3] > 0).any()
    # The drop is reported rather than logged: this runs inside a spawn
    # worker whose logger has no handlers, so a log call would vanish.
    assert result.note == "dropped 2 of 48 triangles with non-finite vertices"


def test_a_mesh_that_is_entirely_non_finite_says_so(tmp_path):
    path = tmp_path / "allnan.stl"
    _write_cube_stl(path, num_triangles=12)
    mesh = stl_mesh.Mesh.from_file(str(path))
    mesh.vectors[:] = np.nan
    mesh.save(str(path))

    result = render_stl_thumbnail(path, 128)

    assert result.image is None
    assert result.reason is SkipReason.NO_GEOMETRY
    # Distinguishable from an empty file, which is the whole point.
    assert result.detail == "all 12 triangles had non-finite vertices"


# A damaged file: a sound model, then records still 50 bytes apart
# holding scrambled numbers.
_RECORD = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])


def _sound_cube(reps=4):
    """A cube soup whose records state unit normals, as slicers write."""
    vectors = _CUBE_VERTICES[np.tile(_CUBE_FACES, (reps, 1))].astype(np.float32)
    cross = np.cross(vectors[:, 1] - vectors[:, 0], vectors[:, 2] - vectors[:, 0])
    return vectors, (cross / np.linalg.norm(cross, axis=1, keepdims=True)).astype(np.float32)


def _write_records(path, vectors, normals, tail=b""):
    records = np.zeros(len(vectors), dtype=_RECORD)
    records["n"], records["v"] = normals, vectors
    count = len(vectors) + len(tail) // _RECORD.itemsize
    path.write_bytes(b"\0" * 80 + count.to_bytes(4, "little") + records.tobytes() + tail)


def _scrambled(records):
    """Seeded random bytes, as the damaged files' tails are: most of their
    numbers are coordinates no model has, a few are NaN."""
    return np.random.default_rng(189).bytes(records * _RECORD.itemsize)


def _stray(at):
    """One record stating a unit normal, with believable coordinates far
    from the model - the scrambled record that slips through."""
    record = np.zeros(1, dtype=_RECORD)
    record["v"] = [[[at, at, at], [at + 1, at, at], [at, at + 1, at]]]
    record["n"] = [[0.0, 0.0, 1.0]]
    return record.tobytes()


def _drawn(path):
    result = render_stl_thumbnail(path, 128)
    assert result.ok, result.detail
    return result, np.array(result.image)


def test_a_damaged_file_is_drawn_from_its_sound_part_only(tmp_path):
    """Three such files took 5-11 minutes and came out as a few shards:
    coordinates up to 3.4e38 stretched the bounds, so welding compared
    every point with every other and the camera framed a speck. Their
    sound part alone draws in seconds, and is the same picture as the
    sound part on its own."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "sound.stl", vectors, normals)
    _write_records(tmp_path / "damaged.stl", vectors, normals, _scrambled(400))

    _, sound = _drawn(tmp_path / "sound.stl")
    result, damaged = _drawn(tmp_path / "damaged.stl")

    assert result.note == "a damaged file: drew the 48 of its 448 triangles that are sound"
    assert np.array_equal(damaged, sound)


def test_a_stray_scrambled_record_does_not_stretch_the_frame(tmp_path):
    """One scrambled record in 60,000 states a unit normal with believable
    coordinates; the outline of what is kept does not count the outermost
    points, so it cannot pull the frame out to it."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "sound.stl", vectors, normals)
    _write_records(tmp_path / "damaged.stl", vectors, normals, _scrambled(400) + _stray(400.0))

    _, sound = _drawn(tmp_path / "sound.stl")
    result, damaged = _drawn(tmp_path / "damaged.stl")

    assert result.note == "a damaged file: drew the 48 of its 449 triangles that are sound"
    assert np.array_equal(damaged, sound)


def test_a_damaged_file_without_unit_normals_still_loses_what_no_model_has(tmp_path):
    """Where the writer states no unit normals (here all zero), they say
    nothing about which records are sound: what no model has goes, and
    the outline still leaves the stray out."""
    vectors, normals = _sound_cube()
    zero = np.zeros_like(normals)
    wild = np.zeros(20, dtype=_RECORD)
    wild["v"] = 1e30
    _write_records(tmp_path / "sound.stl", vectors, zero)
    _write_records(tmp_path / "damaged.stl", vectors, zero, wild.tobytes() + _stray(400.0))

    _, sound = _drawn(tmp_path / "sound.stl")
    result, damaged = _drawn(tmp_path / "damaged.stl")

    assert result.note == "a damaged file: drew the 48 of its 69 triangles that are sound"
    assert np.array_equal(damaged, sound)


def test_a_damaged_file_with_nothing_sound_says_so(tmp_path):
    wild = np.zeros(12, dtype=_RECORD)
    wild["v"] = 1e30
    path = tmp_path / "wild.stl"
    path.write_bytes(b"\0" * 80 + (12).to_bytes(4, "little") + wild.tobytes())

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail == "a damaged file: none of its 12 triangles is sound"


def test_a_file_whose_only_fault_is_nan_triangles_is_not_damaged(tmp_path):
    """Hundreds of real files hold blocks of NaN triangles and are sound
    otherwise: they are drawn, unit normals or not."""
    vectors, normals = _sound_cube()
    nan = np.full((16, 3, 3), np.nan, dtype=np.float32)
    _write_records(tmp_path / "nan.stl", np.concatenate([vectors, nan]), np.concatenate([normals, normals[:16]]))

    result, _ = _drawn(tmp_path / "nan.stl")

    assert result.note == "dropped 16 of 64 triangles with non-finite vertices"


def test_the_loader_keeps_the_normals_the_file_states(tmp_path):
    """Not numpy-stl's own: those are unnormalised cross products, and
    would make every record look scrambled."""
    vectors, normals = _sound_cube(reps=1)
    _write_records(tmp_path / "cube.stl", vectors, normals)

    loaded = load_stl(tmp_path / "cube.stl")

    assert np.array_equal(loaded.vectors, vectors)
    assert np.array_equal(loaded.normals, normals)


# STLs numpy-stl drew nothing from: text STLs it gave up on, and binary
# ones whose header counts 0 before the records.


def _facet_text(vectors, normals):
    """Each triangle as a text STL facet, laid out as exporters write it."""
    facets = []
    for triangle, normal in zip(vectors, normals, strict=True):
        lines = [f"  facet normal {normal[0]:e} {normal[1]:e} {normal[2]:e}", "    outer loop"]
        lines += [f"      vertex {x:e} {y:e} {z:e}" for x, y, z in triangle]
        lines += ["    endloop", "  endfacet"]
        facets.append(("\r\n".join(lines) + "\r\n").encode())
    return facets


def _text_stl(path, *facet_runs, end=True):
    """`solid`, the facets, `endsolid` - several solids for several runs."""
    data = b""
    for run in facet_runs:
        data += b"solid thing\r\n" + b"".join(run) + (b"endsolid thing\r\n" if end else b"")
    path.write_bytes(data)
    return path


def test_a_text_stl_reads_as_numpy_stl_reads_a_sound_one(tmp_path):
    """The guard on the reader that replaced numpy-stl's for text: the
    same triangles and stated normals from a file both read."""
    vectors, normals = _sound_cube()
    path = _text_stl(tmp_path / "cube.stl", _facet_text(vectors, normals))

    loaded = load_stl(path)
    theirs = stl_mesh.Mesh.from_file(str(path), calculate_normals=False)

    assert np.array_equal(loaded.vectors, theirs.vectors)
    assert np.array_equal(loaded.normals, theirs.normals)
    assert loaded.skipped == 0


def test_a_text_stl_with_a_byte_order_mark_reads_as_text(tmp_path):
    """A text STL saved through a Windows editor begins with a UTF-8
    byte-order mark. The reader took it for binary, numpy-stl read the
    text at offset 80 as a count of 1.87 billion, and the judge called
    the file one holding no model: a sound model marked corrupted and
    hidden from the slicers."""
    from omnichest3d.rendering import integrity
    from omnichest3d.rendering.stl_thumbnail import read_stl_for_its_verdict

    vectors, normals = _sound_cube()
    plain = _text_stl(tmp_path / "plain.stl", _facet_text(vectors, normals))
    marked = tmp_path / "marked.stl"
    marked.write_bytes(b"\xef\xbb\xbf" + plain.read_bytes())
    spaced = tmp_path / "spaced.stl"
    spaced.write_bytes(b"\xef\xbb\xbf\r\n  " + plain.read_bytes())

    for path in (marked, spaced):
        loaded = load_stl(path)
        assert loaded.text is not None, path.name
        assert np.array_equal(loaded.vectors, load_stl(plain).vectors)
        assert loaded.skipped == 0  # the mark is not counted as stray bytes
        result = render_stl_thumbnail(path, 64)
        assert result.ok and result.verdict == integrity.SOUND, path.name
        assert read_stl_for_its_verdict(path).verdict == integrity.SOUND


def test_a_text_stl_whose_first_facet_is_past_a_long_preamble_reads_as_text(tmp_path):
    """The same symptom from a second cause: 4 KB of comment lines before
    the first facet left the reader nothing to know it by in the bytes it
    looks at. Text all through is text; a binary STL's records are never
    text for long."""
    from omnichest3d.rendering import integrity, stl_thumbnail

    vectors, normals = _sound_cube()
    body = _text_stl(tmp_path / "plain.stl", _facet_text(vectors, normals)).read_bytes()
    path = tmp_path / "preamble.stl"
    path.write_bytes(body.replace(b"solid thing\r\n", b"solid thing\r\n" + b"# comment line\r\n" * 300, 1))
    assert b"facet" not in path.read_bytes()[:4096]

    loaded = load_stl(path)

    assert loaded.text is not None and len(loaded.vectors) == len(vectors)
    assert render_stl_thumbnail(path, 64).verdict == integrity.SOUND
    # Only a whole head of preamble: a short file saying `solid` and no
    # facet is no text STL, and is not judged as an empty one.
    short = b"solid thing\r\n# comment line\r\n"
    assert not stl_thumbnail._is_text(short, len(short))


def test_a_text_stl_with_long_numbers_reads_as_numpy_stl_reads_it(tmp_path):
    """Thirty digits and an exponent: a number is not cut short to fit,
    which would make -1.234000e-01 a -1.234."""
    vectors, normals = _sound_cube(reps=1)
    vectors = vectors * np.float32(0.1234)
    facets = [re.sub(rb"(\d)e", rb"\g<1>000000000000000000000000e", facet) for facet in _facet_text(vectors, normals)]
    path = _text_stl(tmp_path / "long.stl", facets)

    loaded = load_stl(path)
    theirs = stl_mesh.Mesh.from_file(str(path), calculate_normals=False)

    assert len(max(path.read_bytes().split(), key=len)) > 32
    assert np.array_equal(loaded.vectors, theirs.vectors)
    assert np.array_equal(loaded.normals, theirs.normals)


def test_a_text_stl_without_endsolid_is_drawn_whole(tmp_path):
    """J-104.stl, a ring of 1,368 whole facets: numpy-stl ran out of lines
    looking for the end, read the text as binary and took "0000" for a
    count of 808,464,432 triangles."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "sound.stl", vectors, normals)
    _text_stl(tmp_path / "J-104.stl", _facet_text(vectors, normals), end=False)

    _, sound = _drawn(tmp_path / "sound.stl")
    result, text = _drawn(tmp_path / "J-104.stl")

    assert result.note == ""
    assert np.array_equal(text, sound)


def test_a_text_stl_holding_other_bytes_is_drawn_from_its_whole_facets(tmp_path):
    """Taurus.stl holds 65,536 bytes of something else where 2.56 MB of
    text should be; numpy-stl stopped there. The facets the block broke
    are lost, the rest are drawn, and what was skipped is said."""
    vectors, normals = _sound_cube(reps=8)
    facets = _facet_text(vectors, normals)
    broken = facets[40][:30]  # a facet the block landed in
    path = _text_stl(tmp_path / "Taurus.stl", facets[:40] + [broken + b"\0" * 4096] + facets[41:])

    loaded = load_stl(path)
    result = render_stl_thumbnail(path, 128)

    assert len(loaded.vectors) == 95
    assert np.array_equal(loaded.vectors, np.delete(vectors, 40, axis=0))
    assert loaded.skipped == len(broken.translate(None, b" \t\r\n")) + 4096
    assert result.ok
    assert result.note == f"skipped {loaded.skipped:,} bytes that are not whole facets"


def test_a_text_stl_cut_short_is_drawn_from_the_facets_it_holds(tmp_path):
    """mauricemoss.stl ends inside a facet, and the two Videl files end in
    hundreds of megabytes of zeros, as an unfinished download does."""
    vectors, normals = _sound_cube()
    facets = _facet_text(vectors, normals)
    _write_records(tmp_path / "sound.stl", vectors[:47], normals[:47])
    cut = _text_stl(tmp_path / "cut.stl", facets[:47] + [facets[47][:100]], end=False)
    zeros = _text_stl(tmp_path / "zeros.stl", facets[:47] + [facets[47][:100] + b"\0" * 50_000], end=False)

    _, sound = _drawn(tmp_path / "sound.stl")
    for path in (cut, zeros):
        result, drawn = _drawn(path)
        assert np.array_equal(drawn, sound)
        assert "bytes that are not whole facets" in result.note


def test_every_solid_of_a_text_stl_is_drawn(tmp_path):
    """numpy-stl stopped at the first `endsolid`, so of a file holding
    several solids it drew the first."""
    vectors, normals = _sound_cube(reps=1)
    apart = vectors + np.float32(5.0)
    path = _text_stl(tmp_path / "two.stl", _facet_text(vectors, normals), _facet_text(apart, normals))

    loaded = load_stl(path)

    assert np.array_equal(loaded.vectors, np.concatenate([vectors, apart]))
    assert loaded.skipped == 0


def test_a_text_stl_is_read_whole_across_its_blocks(tmp_path, monkeypatch):
    """The reader takes a block at a time; a facet across a cut is read
    with the next block, and a stretch of other bytes longer than a block
    loses only the facet it broke."""
    from omnichest3d.rendering import stl_thumbnail

    monkeypatch.setattr(stl_thumbnail, "_TEXT_BLOCK_BYTES", 1_000)
    monkeypatch.setattr(stl_thumbnail, "_FACET_REACH", 700)
    vectors, normals = _sound_cube(reps=10)
    facets = _facet_text(vectors, normals)
    path = _text_stl(tmp_path / "long.stl", facets[:60] + [facets[60][:50] + b"\0" * 5_000] + facets[61:])

    loaded = load_stl(path)

    assert np.array_equal(loaded.vectors, np.delete(vectors, 60, axis=0))
    assert loaded.skipped == 50 - facets[60][:50].count(b" ") + 5_000


def test_an_empty_text_stl_has_no_geometry(tmp_path):
    path = tmp_path / "empty.stl"
    path.write_bytes(b"solid empty\nendsolid empty\n")

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail == "0 triangles"


def test_a_binary_stl_whose_header_counts_none_is_read_by_its_size(tmp_path):
    """GolemRightArm-Supported v2.stl, a Chitubox export: 60,167 whole
    records behind a count of 0. numpy-stl believed the count."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "sound.stl", vectors, normals)
    data = bytearray((tmp_path / "sound.stl").read_bytes())
    data[:80] = b"CHITUBOX_Engine_export".ljust(80, b"\0")
    data[80:84] = bytes(4)
    (tmp_path / "hydra.stl").write_bytes(bytes(data))

    _, sound = _drawn(tmp_path / "sound.stl")
    result, hydra = _drawn(tmp_path / "hydra.stl")

    assert result.note == ""
    assert np.array_equal(hydra, sound)


def test_a_file_of_zero_bytes_says_its_triangles_span_nothing(tmp_path):
    """Tikbalan_Whole_head2.stl is 25 MB of zeros: read by its size, its
    500,265 records are all one point."""
    path = tmp_path / "zeros.stl"
    path.write_bytes(bytes(84 + 50 * 10))

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.DEGENERATE_GEOMETRY
    assert result.detail == "10 triangles spanning 0 units"


# Binary STLs whose header counts other than the records they hold.


def test_a_binary_stl_holding_triangles_past_its_count_is_drawn_whole(tmp_path):
    """68 of 47,290 sampled binary STLs, every one headed `COLOR=…
    MATERIAL=…`, hold sound triangles past their count, and were drawn
    from the count: `PreSupported_FDM_PackSaddle_Tail_Trunk.stl` from a
    twentieth of them. Every record is read, and drawn as the same
    triangles in one file of the right count would be."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "counted.stl", vectors, normals)
    header = b"COLOR=\x7f\x7f\x7f MATERIAL=\x7f\x7f\x7f \x7f\x7f\x7f \x7f\x7f\x7f".ljust(80, b" ")
    records = np.zeros(len(vectors), dtype=_RECORD)
    records["n"], records["v"] = normals, vectors
    path = tmp_path / "PackHowdah_Tail_Trunk.stl"
    path.write_bytes(header + (12).to_bytes(4, "little") + records.tobytes())

    loaded = load_stl(path)
    _, whole = _drawn(tmp_path / "counted.stl")
    _, read = _drawn(path)

    assert len(loaded.vectors) == 48
    assert np.array_equal(read, whole)


def test_bytes_past_the_count_that_are_not_triangles_keep_the_count(tmp_path):
    """`C-001.stl` is a sound binary STL with a text STL after it, and a
    ZBrush document named `.stl` counts 1,008 of its own bytes: what
    follows the count is not triangles, and is not drawn."""
    vectors, normals = _sound_cube()
    path = tmp_path / "C-001.stl"
    _write_records(path, vectors, normals)
    text = b"".join(_facet_text(vectors, normals))
    path.write_bytes(path.read_bytes() + text[: len(text) // 50 * 50])

    assert len(load_stl(path).vectors) == 48


def test_a_count_no_stl_holds_is_read_by_the_size_when_its_records_are_triangles(tmp_path):
    """Six Nature Tiles STLs count 1.6 to 3.5 billion - their start was
    overwritten - and are drawn from their sound part. A file of
    something else under such a count still fails as it did, rather than
    being drawn as shards."""
    vectors, normals = _sound_cube()
    records = np.zeros(len(vectors), dtype=_RECORD)
    records["n"], records["v"] = normals, vectors
    manifest = b'<?xml version="1.0" encoding="UTF-8"?><assembly manifestVersion="1.0">'.ljust(84, b" ")
    path = tmp_path / "E - Irregular Walls.stl"
    path.write_bytes(manifest + records.tobytes())
    other = tmp_path / "other.stl"
    other.write_bytes(manifest + np.random.default_rng(191).bytes(50 * 48))

    assert len(load_stl(path).vectors) == 48
    assert _drawn(path)[0].ok
    refused = render_stl_thumbnail(other, 128)
    assert refused.reason is SkipReason.NO_GEOMETRY
    assert refused.detail == f"holds no model: {refused.verdict.detail}"


def test_an_error_page_saved_as_an_stl_says_it_is_text_not_that_it_is_too_large(tmp_path):
    """Numpy-stl reads the bytes 80-84 of a download site's error page as
    a count of 1.7 billion triangles and refuses it as *File too large*."""
    path = tmp_path / "03 black RP1 tank skin pos I.stl"
    path.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>NoSuchKey</Code><Message>The specified key '
        b"does not exist.</Message><Key>models/03.stl</Key><RequestId>4442587FB7D0A2F9</RequestId></Error>"
    )

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail == (
        'text, not an STL: it begins “<?xml version="1.0" encoding="UTF-8"?> <Error><Code>NoSuchKey</Code>'
        "<Message>The specified key does…”"
    )
    assert result.verdict.kind == "no_model"


def test_a_count_no_stl_holds_over_no_triangles_says_what_its_records_are(tmp_path):
    """Four of the nine have their start overwritten and records that are
    not triangles after it: the words their Corrupted mark has."""
    path = tmp_path / "TiberonLordofThunder_75mm_Body_Supported.stl"
    path.write_bytes(b"\x85\xc0\xa6~" * 20 + (3_720_447_920).to_bytes(4, "little")
                     + np.random.default_rng(285).bytes(50 * 400))

    result = render_stl_thumbnail(path, 128)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.detail.startswith("holds no model: ")
    assert "File too large" not in result.detail


def test_a_model_of_another_format_is_one_this_reader_cannot_read_not_a_damaged_stl(tmp_path):
    """`Ki-Adi-Mundi1.2_fixed.stl` is a ZBrush OBJ: it was refused as
    *File too large* and marked damaged."""
    path = tmp_path / "Ki-Adi-Mundi1.2_fixed.stl"
    path.write_bytes(b"# File exported by ZBrush version 2019\n" + b"v 0.5 1.25 0.03\n" * 400 + b"f 1 2 3\n" * 100)

    result = render_stl_thumbnail(path, 128)

    assert (result.reason, result.detail) == (SkipReason.UNREADABLE, "an OBJ model, not an STL")
    assert not result.verdict.corrupted


def test_another_format_the_rule_names_is_said_up_front(tmp_path):
    """What the rule that renames finds - here a gcode file - is said, as
    file_kind's signatures are, and not marked: the extensions check
    gives it its own name."""
    path = tmp_path / "Turret2.stl"
    path.write_bytes(b"; generated by PrusaSlicer 2.9.6\nG28\nG1 X10 Y10\n" * 40)

    result = render_stl_thumbnail(path, 128)

    assert (result.reason, result.detail) == (SkipReason.NOT_A_MODEL, "gcode file with a .stl extension")
    assert not result.verdict.corrupted


def test_the_3d_view_is_given_a_damaged_files_sound_part(tmp_path):
    """The 3D view's conversion reads what the thumbnail draws, so the
    scrambled records do not frame it on a speck."""
    vectors, normals = _sound_cube()
    path = tmp_path / "Boat 3x3.stl"
    _write_records(path, vectors, normals, _scrambled(400))

    assert len(load_stl_vectors(path)) == 48


def test_a_binary_stl_whose_header_reads_like_text_stays_binary(tmp_path):
    """A binary header is free-form and many open with `solid`; a size
    exactly what the count says decides, even with a facet's words in it."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "solid.stl", vectors, normals)
    data = bytearray((tmp_path / "solid.stl").read_bytes())
    data[:80] = b"solid made by an exporter\nfacet normal".ljust(80, b" ")
    (tmp_path / "solid.stl").write_bytes(bytes(data))

    loaded = load_stl(tmp_path / "solid.stl")

    assert np.array_equal(loaded.vectors, vectors)


def test_triangles_far_from_the_rest_are_left_out_of_the_frame():
    """`15_GRE_RIFLEMAN_I.stl` drew as nothing - 58 of its 171,541
    triangles have a third corner at z = 65,600 or beyond, a few damaged
    bits, and the frame fitted them around a 14 mm figure."""
    vectors, _ = _sound_cube(reps=40)
    bent = vectors[:3].copy()
    bent[:, 2, 2] = 65_600.0
    far = np.concatenate([vectors, bent])

    alone = render_mesh_thumbnail(vectors, 128)
    result = render_mesh_thumbnail(far, 128)

    assert result.ok, result.detail
    assert result.note == "left out 3 of 483 triangles far from the rest"
    assert np.array_equal(np.array(result.image), np.array(alone.image))


def test_a_part_joined_to_the_rest_is_kept_however_far_it_reaches():
    """A gap is what leaves a corner out, not its distance: a statue whose
    face holds nearly every corner keeps a body twenty times the face's
    size, whose surface runs on with no gap down its length."""
    rng = np.random.default_rng(287)
    face = rng.uniform(0.0, 10.0, size=(20_000, 3, 3))
    steps = np.arange(0.0, 200.0, 2.0)
    body = np.stack([[[0.0, 0.0, -z], [5.0, 0.0, -z - 2.0], [0.0, 5.0, -z - 2.0]] for z in steps])
    statue = np.concatenate([face, body])

    kept, left_out = _drop_far_flung(statue)

    assert left_out == 0
    assert kept is statue


def test_the_render_fills_its_frame(tmp_path):
    """A camera framed on a bounding box under-fills whenever the
    silhouette is not box-shaped - which for organic models is always,
    and is why thumbnails floated in a corner of their tile. The fix
    crops to what was drawn and centres it, so the subject reaches close
    to the frame edge on the long axis whatever its shape.
    """
    path = tmp_path / "cube.stl"
    _write_cube_stl(path)

    arr = np.array(render_stl_thumbnail(path, 256).image)
    drawn = arr[..., 3] > 0
    rows, cols = np.nonzero(drawn)
    span = max(rows.max() - rows.min(), cols.max() - cols.min()) + 1

    assert span / 256 > 0.85, f"subject fills only {span / 256:.0%} of the frame"
    assert rows.min() > 0 and rows.max() < 255, "subject is clipped at the frame edge"


def test_the_background_stays_transparent(tmp_path):
    # thumbnailing.py and the WebUI both rely on RGBA with a clear
    # background; the corners must never be painted.
    path = tmp_path / "cube.stl"
    _write_cube_stl(path)

    arr = np.array(render_stl_thumbnail(path, 128).image)
    assert arr.shape[2] == 4
    for y, x in ((0, 0), (0, 127), (127, 0), (127, 127)):
        assert arr[y, x, 3] == 0, f"corner {(y, x)} was painted"


def test_rendering_the_same_mesh_twice_is_byte_identical(tmp_path):
    # A re-run must not churn every thumbnail row for no visible reason.
    path = tmp_path / "cube.stl"
    _write_cube_stl(path)

    first = np.array(render_stl_thumbnail(path, 128).image)
    second = np.array(render_stl_thumbnail(path, 128).image)

    assert np.array_equal(first, second)


def test_curved_surfaces_are_smooth_shaded_not_faceted(tmp_path):
    """Flat per-triangle shading made decimated meshes look like cut
    gems. Normals are averaged across a 40 degree feature angle, so a
    sphere shades continuously while a cube keeps its hard edges.
    """
    sphere_path = tmp_path / "sphere.stl"
    _write_sphere_stl(sphere_path)   # 128 facets, deliberately coarse

    arr = np.array(render_stl_thumbnail(sphere_path, 256).image).astype(int)
    drawn = arr[..., 3] > 250
    values = np.unique(arr[..., 0][drawn])

    # Flat shading can produce at most one luminance per facet. Anything
    # far above the facet count can only come from interpolated normals.
    assert len(values) > 128, f"only {len(values)} shades across 128 facets - flat-shaded"


def test_every_skip_reason_has_a_label():
    """SkipReason.label is a dict lookup, so a reason added without one
    raises KeyError at the moment it is being reported - which is
    exactly when nothing should go wrong."""
    assert all(reason.label for reason in SkipReason)


def test_y_up_to_z_up_is_a_quarter_turn_about_x():
    """The camera's Z-up assumption is defined in this module, so the
    correction for a source that is not is too. OBJ is the only format
    that needs it so far - FBX and Blender were checked and declare
    their own axes."""
    points = np.array([[1.0, 2.0, 3.0], [0.0, 5.0, 0.0]], np.float32)

    assert y_up_to_z_up(points).tolist() == [[1.0, -3.0, 2.0], [0.0, 0.0, 5.0]]


def test_y_up_to_z_up_takes_a_vertex_list_or_a_triangle_soup():
    """It indexes the last axis, so a loader hands it whichever array is
    smaller at that point - obj_thumbnail passes the vertex list, which
    for a shared-vertex mesh is several times smaller than the soup the
    faces expand it into."""
    soup = np.array([[[1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [7.0, 8.0, 9.0]]], np.float32)

    turned = y_up_to_z_up(soup)

    assert turned.shape == soup.shape
    assert turned[0].tolist() == [[1.0, -3.0, 2.0], [4.0, -6.0, 5.0], [7.0, -9.0, 8.0]]


def test_y_up_to_z_up_leaves_its_argument_alone():
    """It is called on an array that is still a view into somebody
    else's buffer - the array.array obj_thumbnail accumulates into."""
    points = np.array([[1.0, 2.0, 3.0]], np.float32)

    y_up_to_z_up(points)

    assert points.tolist() == [[1.0, 2.0, 3.0]]


# --- Orientation correction threaded through render_mesh_thumbnail -------

from omnichest3d import orientation as _orientation  # noqa: E402
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail  # noqa: E402


def _tall_box_vectors():
    """A 1x1x4 box (asymmetric, unlike the cube), as (N, 3, 3) vectors -
    so a turn actually changes the silhouette."""
    verts = _CUBE_VERTICES.astype(float).copy()
    verts[:, 2] *= 4.0  # stretch along Z
    return verts[_CUBE_FACES]


def test_an_orientation_turns_the_rendered_image():
    box = _tall_box_vectors()
    upright = render_mesh_thumbnail(box, 128)
    # A quarter turn about X lays the tall box on its side.
    on_side = render_mesh_thumbnail(box, 128, _orientation.to_code(_orientation.TURNS["x"]))
    assert upright.ok and on_side.ok
    assert not np.array_equal(np.array(upright.image), np.array(on_side.image))


def test_no_orientation_matches_the_identity_code():
    box = _tall_box_vectors()
    without = render_mesh_thumbnail(box, 128)
    identity = render_mesh_thumbnail(box, 128, "1,0,0,0,1,0,0,0,1")
    assert np.array_equal(np.array(without.image), np.array(identity.image))


# --- Plain shading, the second try at a stuck model ---

from omnichest3d.rendering import mesh_render as _mesh_render  # noqa: E402


def _fan_sharing_one_edge(count):
    """`count` triangles that all share the edge (0,0,0)-(0,0,1): the
    shape, in miniature, of the real 55 MB STL whose 83,951 triangles
    around one point held a worker for four hours."""
    rng = np.random.default_rng(233)
    tips = rng.uniform(-1.0, 1.0, size=(count, 3))
    tips[:, 2] = rng.uniform(0.0, 1.0, size=count)
    vectors = np.empty((count, 3, 3), np.float32)
    vectors[:, 0] = (0.0, 0.0, 0.0)
    vectors[:, 1] = (0.0, 0.0, 1.0)
    vectors[:, 2] = tips
    return vectors


def test_plain_shading_turns_off_the_edge_walks_for_the_renders_inside_it(monkeypatch):
    asked = []

    class RecordingNormals(_mesh_render.vtkPolyDataNormals):
        def SetSplitting(self, on):
            asked.append(("splitting", bool(on)))
            super().SetSplitting(on)

        def SetConsistency(self, on):
            asked.append(("consistency", bool(on)))
            super().SetConsistency(on)

    monkeypatch.setattr(_mesh_render, "vtkPolyDataNormals", RecordingNormals)
    box = _tall_box_vectors()

    assert render_mesh_thumbnail(box, 64).ok
    with _mesh_render.plain_shading():
        assert render_mesh_thumbnail(box, 64).ok
    assert render_mesh_thumbnail(box, 64).ok

    assert asked == [
        ("splitting", True), ("consistency", True),
        ("splitting", False), ("consistency", False),
        ("splitting", True), ("consistency", True),
    ]


def test_a_fan_of_triangles_on_one_edge_draws_plain_in_seconds():
    import time

    fan = _fan_sharing_one_edge(20_000)
    start = time.monotonic()
    with _mesh_render.plain_shading():
        result = render_mesh_thumbnail(fan, 128)
    assert result.ok
    # Smooth shading took minutes on this fan; the bound is that order,
    # not the box's speed.
    assert time.monotonic() - start < 60


def test_the_renderer_asks_vtk_for_osmesas_window():
    """Left to choose, VTK's wheel tries X11 first, which crashed every
    render worker in the image, where there is no X11 library. Named before
    VTK picks, in every process that imports the renderer."""
    import os

    from vtkmodules.vtkRenderingCore import vtkRenderWindow

    from omnichest3d.rendering import mesh_render  # noqa: F401 - names it

    assert os.environ["VTK_DEFAULT_OPENGL_WINDOW"] == "vtkOSOpenGLRenderWindow"
    assert vtkRenderWindow().GetClassName() == "vtkOSOpenGLRenderWindow"
