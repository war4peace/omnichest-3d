"""What a model file is found to be as it is drawn
(rendering/integrity.py): damaged, cut short, empty, holding no model, or
sound. Every file here is shaped like one that a library holds."""

import io
import zipfile

import numpy as np
import pytest
from PIL import Image

from tests.unit.test_rendering import (
    _RECORD,
    _facet_text,
    _scrambled,
    _sound_cube,
    _text_stl,
    _write_cube_stl,
    _write_records,
)
from tests.unit.test_thumbnailing import _THREEMF_CONTENT_TYPES, _THREEMF_MODEL_XML, _write_3mf_with_embedded_thumbnail
from omnichest3d.rendering import integrity, stl_thumbnail
from omnichest3d.rendering.integrity import CUT_SHORT, DAMAGED, EMPTY, NO_MODEL, SOUND, Verdict
from omnichest3d.rendering.obj_thumbnail import render_obj_thumbnail
from omnichest3d.rendering.result import SkipReason
from omnichest3d.rendering.stl_thumbnail import render_stl_thumbnail
from omnichest3d.rendering.threemf_thumbnail import render_3mf_thumbnail


def _verdict(path):
    return render_stl_thumbnail(path, 64).verdict


def _read(path):
    """The reading judge's verdict, as for a file its reader failed on."""
    with path.open("rb") as handle:
        return integrity.judge_stl_file(handle, path.stat().st_size, handle.read(4096))


def _records(vectors, normals):
    records = np.zeros(len(vectors), dtype=_RECORD)
    records["n"], records["v"] = normals, vectors
    return records.tobytes()


def _binary(path, body, count, header=b"\0" * 80):
    path.write_bytes(header + count.to_bytes(4, "little") + body)
    return path


# --- binary STL --------------------------------------------------------


def test_a_sound_stl_is_sound_whatever_normals_its_writer_states(tmp_path):
    """Slicers state unit normals, some writers none, and numpy-stl's own
    saves state normals as long as twice the face's area: 21 sound files
    of 3,773 sampled were written so, and a rule asking for unit normals
    called them holding no model."""
    vectors, normals = _sound_cube()
    _write_records(tmp_path / "unit.stl", vectors, normals)
    _write_records(tmp_path / "none.stl", vectors, np.zeros_like(normals))
    _write_cube_stl(tmp_path / "numpy.stl")

    for name in ("unit.stl", "none.stl", "numpy.stl"):
        assert _verdict(tmp_path / name) == SOUND, name
        assert _read(tmp_path / name) == SOUND, name


def test_a_header_and_nothing_after_it_is_empty(tmp_path):
    """Ten live STLs are 84 bytes: a header counting 0, and no record."""
    path = _binary(tmp_path / "Ropes supported.stl", b"", 0, b"exported".ljust(80, b"\0"))

    result = render_stl_thumbnail(path, 64)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert result.verdict == Verdict(EMPTY, "holds a header and no triangles")


def test_a_file_of_nothing_but_zero_bytes_is_empty(tmp_path):
    """`Tikbalan_Whole_head2.stl`: 25 MB of zero bytes, header included."""
    path = tmp_path / "head2.stl"
    path.write_bytes(b"\0" * (84 + 50 * 100))
    shorter = tmp_path / "short.stl"
    shorter.write_bytes(b"\0" * 30)
    nothing = tmp_path / "nothing.stl"
    nothing.write_bytes(b"")

    assert _verdict(path) == Verdict(EMPTY, "all 5,084 of its bytes are zero")
    assert _verdict(shorter) == Verdict(EMPTY, "all 30 of its bytes are zero")
    assert _verdict(nothing) == Verdict(EMPTY, "is 0 bytes")


def test_records_of_zero_bytes_after_a_header_are_empty(tmp_path):
    path = _binary(tmp_path / "zeros.stl", b"\0" * 50 * 100, 100, b"MESHMIXER".ljust(80, b"-"))

    assert _verdict(path) == Verdict(EMPTY, "all 100 of its records are zero bytes")


def test_a_file_holding_fewer_triangles_than_its_header_counts_is_cut_short(tmp_path):
    """`gantzarmright.stl` holds 169,467 of the 300,442 its header counts,
    and is drawn from what it holds."""
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "gantzarmright.stl", _records(vectors, normals), 100)

    result = render_stl_thumbnail(path, 64)

    assert result.ok
    assert result.verdict == Verdict(CUT_SHORT, "holds 48 of the 100 triangles its header counts")
    assert _read(path) == result.verdict


def test_a_header_counting_a_few_more_than_a_whole_file_holds_is_sound(tmp_path):
    """`bumblebee.stl` (Transformers) holds 1,274,902 of the 1,274,903
    triangles its header counts, ends on a whole record, every triangle
    sound, and opens in every slicer: an exporter's miscount, not a
    download cut short. Up to ten over is whole, for the judge and for
    the pre-check alike."""
    vectors, normals = _sound_cube()
    for over in (1, 10):
        path = _binary(tmp_path / f"bumblebee{over}.stl", _records(vectors, normals), len(vectors) + over)

        result = render_stl_thumbnail(path, 64)

        assert result.ok
        assert result.verdict == SOUND, over
        assert _read(path) == SOUND, over
        assert stl_thumbnail.reads_whole(path), over


def test_a_header_counting_more_than_ten_over_is_still_cut_short(tmp_path):
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "over11.stl", _records(vectors, normals), len(vectors) + 11)

    assert _verdict(path) == Verdict(CUT_SHORT, "holds 48 of the 59 triangles its header counts")
    assert _read(path) == _verdict(path)
    assert not stl_thumbnail.reads_whole(path)


def test_one_short_of_its_count_partway_through_a_record_is_still_cut_short(tmp_path):
    """A download that stopped stops partway through a record 49 times in
    50: the file is not whole, whatever its count is short by."""
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "partway.stl", _records(vectors, normals) + b"\x01" * 20, len(vectors) + 1)

    assert _verdict(path) == Verdict(CUT_SHORT, "holds 48 of the 49 triangles its header counts")
    assert _read(path) == _verdict(path)
    assert not stl_thumbnail.reads_whole(path)


def test_one_short_of_its_count_with_scrambled_records_is_still_cut_short(tmp_path):
    """`_15_BEL_MMG_GUNNER_SUP.stl` (March to Dawn) held 235,423 of the
    235,424 its header counted, and 107,144 of those were sound."""
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "gunner.stl", _records(vectors, normals) + _scrambled(40), len(vectors) + 41)

    verdict = _verdict(path)

    assert verdict.kind == CUT_SHORT
    assert verdict.detail.startswith("holds 88 of the 89 triangles its header counts, and ")
    assert _read(path) == verdict
    assert not stl_thumbnail.reads_whole(path)


def _sphere(rings=48, segments=96):
    """A sphere of radius 1 made of many small triangles, as models are,
    stating unit normals."""
    theta = np.linspace(0.0, np.pi, rings + 1)[:, None]
    phi = np.linspace(0.0, 2 * np.pi, segments + 1)[None, :]
    points = np.stack(
        [np.sin(theta) * np.cos(phi), np.sin(theta) * np.sin(phi), np.cos(theta) * np.ones_like(phi)], axis=-1
    )
    a, b, c, d = points[:-1, :-1], points[1:, :-1], points[1:, 1:], points[:-1, 1:]
    vectors = np.concatenate([np.stack([a, b, c], axis=2), np.stack([a, c, d], axis=2)]).reshape(-1, 3, 3)
    cross = np.cross(vectors[:, 1] - vectors[:, 0], vectors[:, 2] - vectors[:, 0])
    length = np.linalg.norm(cross, axis=1)
    keep = length > 1e-9
    return vectors[keep].astype(np.float32), (cross[keep] / length[keep, None]).astype(np.float32)


#: A model drawn big: centred and a hundred kilometres across, and a
#: hundred metres across far off the origin, where none of its
#: coordinates is under a kilometre.
_DRAWN_BIG = {"centred": (1e8, 0.0), "far off": (1e5, 5e6)}


def test_a_model_drawn_big_is_sound_and_drawn_whole(tmp_path):
    """bumblebee.stl scaled by 100,000 was *damaged: 236,699 of its
    1,274,902 triangles are sound*, and moved off the origin *holds no
    model*: every far-out coordinate was damage, and none was a
    coordinate a model has. Its far-out triangles are small next to
    where they lie, as a real model's are and scrambled numbers' are
    not, whatever normals its writer states."""
    vectors, normals = _sphere()
    for name, (scale, shift) in _DRAWN_BIG.items():
        for stated in (normals, np.zeros_like(normals)):
            path = tmp_path / f"{name}.stl"
            _write_records(path, (vectors.astype(np.float64) * scale + shift).astype(np.float32), stated)

            result = render_stl_thumbnail(path, 64)

            assert result.ok, name
            assert result.verdict == SOUND, name
            assert _read(path) == SOUND, name
            assert integrity.sound_mask(np.fromfile(path, dtype=_RECORD, offset=84)["v"], stated) is None


def test_a_text_stl_or_an_obj_drawn_big_is_sound(tmp_path):
    """`SD2Good.stl`, an Imperial Star Destroyer in a text STL, was
    *damaged: 0 of its 607,167 triangles are sound* and drew nothing:
    every triangle lay over a kilometre out."""
    vectors, normals = _sphere(24, 48)
    for name, (scale, shift) in _DRAWN_BIG.items():
        big = vectors.astype(np.float64) * scale + shift
        text = _text_stl(tmp_path / f"{name}.stl", _facet_text(big, normals))
        obj = tmp_path / f"{name}.obj"
        lines = [f"v {x!r} {y!r} {z!r}" for x, y, z in big.reshape(-1, 3)]
        lines += [f"f {3 * i + 1} {3 * i + 2} {3 * i + 3}" for i in range(len(big))]
        obj.write_text("\n".join(lines) + "\n")

        assert _verdict(text) == SOUND, name
        assert render_obj_thumbnail(obj, 64).verdict == SOUND, name


def test_a_corner_flung_far_out_is_damage_however_few(tmp_path):
    """Marlow Hills' `highland_AW06_supports.stl`: 6 of its 623,920
    triangles each have a corner's coordinate's exponent flipped, 23.17
    read as 1.48e23 - in PrusaSlicer a long pink line, scaled to -inf."""
    vectors, normals = _sphere()
    flung = vectors.copy()
    flung[100:106, 1, 1] = 1.48e23
    path = tmp_path / "highland_AW06_supports.stl"
    _write_records(path, flung, normals)

    verdict = _verdict(path)

    assert verdict == Verdict(DAMAGED, f"{len(vectors) - 6:,} of its {len(vectors):,} triangles are sound")
    assert _read(path) == verdict


def test_a_cut_short_file_says_when_its_records_are_scrambled_too(tmp_path):
    """`torso.stl` holds 126,106 of the 804,220 its header counts, and the
    last is scrambled: one kind, both in its words."""
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "torso.stl", _records(vectors, normals) + _scrambled(400), 2000)

    verdict = _verdict(path)

    assert verdict.kind == CUT_SHORT
    assert verdict.detail.startswith("holds 448 of the 2,000 triangles its header counts, and ")
    assert verdict.detail.endswith(" of those are sound")


def test_a_header_counting_none_before_its_records_is_cut_short(tmp_path):
    """A Chitubox export that stopped before writing its count back:
    `GolemRightArm-Supported v2.stl` counts 0 before 60,167 records."""
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "GolemRightArm.stl", _records(vectors, normals), 0, b"CHITUBOX".ljust(80, b"\0"))

    result = render_stl_thumbnail(path, 64)

    assert result.ok
    assert result.verdict == Verdict(CUT_SHORT, "holds 48 triangles, and its header counts none")


def test_a_file_ending_in_a_block_of_zero_records_is_cut_short(tmp_path):
    """A download that set the file's size and never finished: the live
    `arch-spikes.stl` holds the records its header counts, the last 72%
    of them zero bytes. A record or two of zeros is a writer's own."""
    vectors, normals = _sound_cube()
    body = _records(vectors, normals)
    cut = _binary(tmp_path / "arch-spikes.stl", body + b"\0" * 50 * 100, 148)
    padded = _binary(tmp_path / "padded.stl", body + b"\0" * 50, 49)

    assert _verdict(cut) == Verdict(CUT_SHORT, "ends in 5,000 zero bytes, after 48 triangles")
    assert _read(cut) == _verdict(cut)
    assert _verdict(padded) == SOUND


def test_a_damaged_file_counts_exactly_what_is_drawn(tmp_path):
    """Scrambled records, judged by the mask the renderer draws with:
    the verdict and the drawn note can never name different numbers."""
    vectors, normals = _sound_cube()
    path = tmp_path / "STL_door_Supported.stl"
    _write_records(path, vectors, normals, _scrambled(400))

    result = render_stl_thumbnail(path, 64)

    assert result.note == "a damaged file: drew the 48 of its 448 triangles that are sound"
    assert result.verdict == Verdict(DAMAGED, "48 of its 448 triangles are sound")
    assert _read(path).kind == DAMAGED


@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_scrambled_records_are_judged_without_a_numpy_warning(tmp_path):
    """Scrambled bytes hold signalling NaNs, and widening a far-out
    record's to float64 would warn "invalid value encountered in cast":
    a line in the server's stderr for each file, saying nothing."""
    vectors, normals = _sound_cube()
    path = tmp_path / "STL_door_Supported.stl"
    _write_records(path, vectors, normals, _scrambled(400))

    with path.open("rb") as handle:
        read = integrity.read_stl_file(handle, path.stat().st_size, handle.read(84))

    assert read.verdict.kind == DAMAGED


def test_blocks_of_nan_triangles_alone_are_not_damage(tmp_path):
    """Hundreds of live files hold blocks of NaN triangles, sound
    otherwise."""
    vectors, normals = _sound_cube()
    nan = np.full((16, 3, 3), np.nan, dtype=np.float32)
    path = tmp_path / "nan.stl"
    _write_records(path, np.concatenate([vectors, nan]), np.concatenate([normals, np.zeros((16, 3), np.float32)]))

    assert _verdict(path) == SOUND


def test_a_file_whose_start_is_overwritten_is_damaged(tmp_path):
    """Six Nature Tiles STLs open with a Windows manifest or a signature
    block, their header's count with them - 1.6 to 3.5 billion - and are
    98-99.9% sound records after it. They are read by their size and
    drawn from their sound part, which the verdict counts."""
    vectors, normals = _sound_cube()
    manifest = b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<assembly>'
    head = (manifest * 30)[: 84 + 50 * 40]
    path = tmp_path / "Boat 3x3.stl"
    path.write_bytes(head + _records(np.tile(vectors, (10, 1, 1)), np.tile(normals, (10, 1))))

    result = render_stl_thumbnail(path, 64)

    assert result.note == "a damaged file: drew the 480 of its 520 triangles that are sound"
    assert result.verdict == Verdict(DAMAGED, "its start is overwritten; 480 of its 520 triangles are sound")
    assert _read(path).kind == DAMAGED


def test_a_file_holding_something_else_holds_no_model(tmp_path):
    """An Amazon S3 error page saved as `Leg and arm nut 2.stl`; ZBrush
    documents named `.stl`, whose few counted records are their own
    bytes."""
    page = tmp_path / "Leg and arm nut 2.stl"
    page.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>InternalError</Code><Message>We encountered an'
        b" internal error. Please try again.</Message><RequestId>8D1A</RequestId><HostId>x0Ow</HostId></Error>"
        b"\n" + b"<!-- padding -->" * 8
    )
    zbrush = tmp_path / "vegeta_for_3dprint.stl"
    zbrush.write_bytes(b"ZBrush File.Copyright 1977-2014.PIXOLOGIC".ljust(80, b" ") + (8).to_bytes(4, "little")
                       + np.random.default_rng(70).bytes(50 * 2000 + 17))

    assert _verdict(page) == Verdict(NO_MODEL, "none of its 4 records could be triangles")
    verdict = _verdict(zbrush)
    assert verdict.kind == NO_MODEL and verdict.detail.endswith(" of its 2,000 records could be triangles")


def test_a_file_too_short_for_a_record_whose_count_is_text_holds_no_model(tmp_path):
    """A note saved under a model's name, shorter than a header and one
    record: what would be its count is four letters."""
    path = tmp_path / "note.stl"
    path.write_bytes(b"This file was removed by the uploader. Please download the pack again from the store. Thanks!")

    assert _verdict(path) == Verdict(NO_MODEL, "is 93 bytes, and what would be its header counts no triangles")


def test_a_damaged_file_with_most_of_it_scrambled_still_holds_a_model(tmp_path):
    """`A - Cave wall no bottom.stl`: 82% scrambled. What is left states
    unit normals, which no scrambled record does."""
    vectors, normals = _sound_cube()
    path = tmp_path / "Cave wall no bottom.stl"
    _write_records(path, vectors, normals, _scrambled(200))

    assert _verdict(path).kind == DAMAGED


def test_a_picture_or_another_model_kind_under_an_stl_name_is_not_marked(tmp_path):
    """A picture is the extensions check's, which renames it; a Chitubox
    project is a model of another format."""
    picture = tmp_path / "large_preview.stl"
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (200, 10, 10)).save(buf, format="PNG")
    picture.write_bytes(buf.getvalue())
    project = tmp_path / "project.stl"
    project.write_bytes(b"\x43\x12\x23\xab" + np.random.default_rng(3).bytes(9000))

    result = render_stl_thumbnail(picture, 64)
    assert result.reason is SkipReason.NOT_A_MODEL and result.verdict == SOUND
    assert render_stl_thumbnail(project, 64).verdict == SOUND


def test_records_beyond_the_count_are_not_corruption(tmp_path):
    """70 of 47,290 sampled binary STLs are longer than their count -
    most of them sound triangles a header counted short. Their reader
    draws the count; nothing is missing from the file."""
    vectors, normals = _sound_cube()
    body = _records(vectors, normals)
    path = _binary(tmp_path / "Faun33.stl", body + body + body, 48)

    assert _verdict(path) == SOUND


# --- text STL ----------------------------------------------------------


def test_a_sound_text_stl_is_sound_with_or_without_endsolid(tmp_path):
    """`J-104.stl` ends without `endsolid`, every facet whole: nothing is
    missing that anyone can tell."""
    facets = _facet_text(*_sound_cube(1))

    assert _verdict(_text_stl(tmp_path / "ring.stl", facets)) == SOUND
    assert _verdict(_text_stl(tmp_path / "J-104.stl", facets, end=False)) == SOUND


def test_a_text_stl_ending_inside_a_facet_is_cut_short(tmp_path):
    """`mauricemoss.stl`, 227 MB, stops inside its 852,493rd facet."""
    facets = _facet_text(*_sound_cube(1))
    path = tmp_path / "mauricemoss.stl"
    path.write_bytes(b"solid moss\r\n" + b"".join(facets) + facets[0][:70])

    result = render_stl_thumbnail(path, 64)

    assert result.ok
    assert result.verdict == Verdict(CUT_SHORT, "ends inside a facet, after 12 whole facets")


def test_a_text_stl_ending_in_zero_bytes_is_cut_short(tmp_path, monkeypatch):
    """The Videl files: 1.4 and 3 million whole facets, then 182 MB and
    113 MB of zero bytes, across many of the reader's blocks. Zeros after
    `endsolid` are a writer's padding."""
    monkeypatch.setattr(stl_thumbnail, "_TEXT_BLOCK_BYTES", 1024)
    facets = _facet_text(*_sound_cube(1))
    cut = tmp_path / "28.stl"
    cut.write_bytes(b"solid videl\r\n" + b"".join(facets) + facets[0][:40] + b"\0" * 10_000)
    padded = tmp_path / "padded.stl"
    padded.write_bytes(b"solid videl\r\n" + b"".join(facets) + b"endsolid videl\r\n" + b"\0" * 10_000)
    nul = tmp_path / "nul.stl"
    nul.write_bytes(b"solid videl\r\n" + b"".join(facets) + b"\0")

    assert _verdict(cut) == Verdict(CUT_SHORT, "ends in 10,000 zero bytes, after 12 whole facets")
    assert _verdict(padded) == SOUND
    assert _verdict(nul) == SOUND


def test_a_text_stl_holding_a_block_of_other_bytes_is_damaged(tmp_path):
    """`Taurus.stl`: 65,536 bytes of something else at 2.56 MB, on a 4 KB
    boundary, breaking the facets either side."""
    facets = _facet_text(*_sound_cube(2))
    junk = np.random.default_rng(190).bytes(3000)
    path = tmp_path / "Taurus.stl"
    path.write_bytes(
        b"solid taurus\r\n" + b"".join(facets[:10]) + facets[10][:50] + junk + facets[11][60:] + b"".join(facets[12:])
        + b"endsolid taurus\r\n"
    )

    result = render_stl_thumbnail(path, 64)

    assert result.ok
    assert result.verdict.kind == DAMAGED
    assert result.verdict.detail.endswith(" bytes among its 22 whole facets are something else")


def test_stray_text_in_a_text_stl_is_not_damage(tmp_path):
    """`Abuma_faixa.stl` holds a line `dd49` between two facets, and
    `sla_hand right.stl` a seller's e-mail address after `endsolid`."""
    facets = _facet_text(*_sound_cube(1))
    stray = tmp_path / "Abuma_faixa.stl"
    stray.write_bytes(b"solid a\r\n" + b"".join(facets[:6]) + b"dd49\r\n" + b"".join(facets[6:]) + b"endsolid a\r\n")
    signed = tmp_path / "sla_hand right.stl"
    signed.write_bytes(b"solid h\r\n" + b"".join(facets) + b"endsolid h\r\nseller@example.com\r\n")

    assert _verdict(stray) == SOUND
    assert _verdict(signed) == SOUND


def test_a_text_stl_with_no_facet_is_empty(tmp_path):
    path = tmp_path / "nothing.stl"
    path.write_bytes(b"solid nothing\r\nendsolid nothing\r\n")

    assert _verdict(path) == Verdict(EMPTY, "holds no facets")


# --- OBJ ---------------------------------------------------------------


_TETRA = b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n"


def test_a_sound_obj_is_sound(tmp_path):
    path = tmp_path / "tetra.obj"
    path.write_bytes(_TETRA)

    assert render_obj_thumbnail(path, 64).verdict == SOUND


def test_an_obj_with_no_face_is_empty(tmp_path):
    """`gulver bust.obj` (Gulver): a Blender exporter's comments and a
    material library, 74 bytes."""
    bare = tmp_path / "gulver bust.obj"
    bare.write_bytes(b"# Blender3D v249 OBJ File: \r\n# www.blender3d.org\r\nmtllib gulver bust.mtl\r\n")
    points = tmp_path / "points.obj"
    points.write_bytes(b"v 0 0 0\nv 1 0 0\nv 0 1 0\n")

    assert render_obj_thumbnail(bare, 64).verdict == Verdict(EMPTY, "holds no faces")
    assert render_obj_thumbnail(points, 64).verdict == Verdict(EMPTY, "holds 3 vertices and no faces")


def test_an_obj_stopping_partway_through_a_line_is_cut_short(tmp_path):
    """`cod-piece-Agent-Vapor-3d-printable-by-toys-com.obj`: a 3ds Max
    export of 254,180 vertices that stops at 8 MB, inside a vertex and
    before any face."""
    path = tmp_path / "cod-piece.obj"
    path.write_bytes(
        b"# 3ds Max Wavefront OBJ Exporter v0.97b\r\nv  1.5 1.1 1.2\r\nv  1.6 1.2 1.3\r\nv  1532.1733 1127."
    )
    faces_too = tmp_path / "faces.obj"
    faces_too.write_bytes(_TETRA + b"f 1 3")

    assert render_obj_thumbnail(path, 64).verdict == Verdict(
        CUT_SHORT, "stops partway through a line, after 3 vertices and no faces"
    )
    assert render_obj_thumbnail(faces_too, 64).verdict == Verdict(
        CUT_SHORT, "stops partway through a line, after 4 vertices and 4 faces"
    )


def test_an_obj_ending_without_a_line_end_is_not_cut_short(tmp_path):
    path = tmp_path / "tetra.obj"
    path.write_bytes(_TETRA.rstrip(b"\n"))

    assert render_obj_thumbnail(path, 64).verdict == SOUND


def test_an_obj_of_something_else_holds_no_model_and_one_of_zeros_is_empty(tmp_path):
    page = tmp_path / "page.obj"
    page.write_bytes(b'<?xml version="1.0"?>\n<Error><Code>NoSuchKey</Code></Error>\n')
    zeros = tmp_path / "zeros.obj"
    zeros.write_bytes(b"\0" * 5000)

    assert render_obj_thumbnail(page, 64).verdict == Verdict(NO_MODEL, "holds no OBJ statement")
    assert render_obj_thumbnail(zeros, 64).verdict == Verdict(EMPTY, "all 5,000 of its bytes are zero")


def test_an_stl_under_an_obj_or_3mf_name_is_not_marked(tmp_path):
    """A model of another format under a model's name is a model - also
    when its size is not what its count says, which `Shrike1.3mf`
    (Frostcraft) is not, by 3,200 bytes."""
    vectors, normals = _sound_cube()
    exact = tmp_path / "part.obj"
    _write_records(exact, vectors, normals)
    longer = _binary(tmp_path / "Shrike1.3mf", _records(vectors, normals) + b"\0" * 3200, 48, b"COLOR=".ljust(80))
    longer_obj = _binary(tmp_path / "Shrike1.obj", _records(vectors, normals) + b"\0" * 3200, 48)

    assert render_obj_thumbnail(exact, 64).verdict == SOUND
    assert render_3mf_thumbnail(longer, 64).verdict == SOUND
    assert render_obj_thumbnail(longer_obj, 64).verdict == SOUND


def test_an_obj_holding_a_coordinate_no_model_has_is_damaged(tmp_path):
    faces = b"".join(line + b"\n" for line in _TETRA.splitlines() if line.startswith(b"f")) * 20
    path = tmp_path / "far.obj"
    # One corner flung, as scrambled numbers fling it: a triangle small
    # next to where it lies is a model drawn big's, not damage.
    path.write_bytes(_TETRA + faces + b"v 3e30 0 0\nv 0 1 0\nv 0 0 1\nf 5 6 7\n")

    assert render_obj_thumbnail(path, 64).verdict == Verdict(DAMAGED, "84 of its 85 triangles are sound")


# --- 3MF ---------------------------------------------------------------


def _3mf_without_picture(path, model=_THREEMF_MODEL_XML):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _THREEMF_CONTENT_TYPES)
        z.writestr("3D/3dmodel.model", model)
    return path


def test_a_sound_3mf_is_sound_drawn_from_its_picture_or_its_mesh(tmp_path):
    pictured = tmp_path / "pictured.3mf"
    _write_3mf_with_embedded_thumbnail(pictured)
    meshed = _3mf_without_picture(tmp_path / "meshed.3mf")

    assert render_3mf_thumbnail(pictured, 64).verdict == SOUND
    assert render_3mf_thumbnail(meshed, 64).verdict == SOUND


def test_a_3mf_without_the_end_of_its_zip_is_cut_short(tmp_path):
    whole = tmp_path / "whole.3mf"
    _write_3mf_with_embedded_thumbnail(whole)
    path = tmp_path / "cut.3mf"
    path.write_bytes(whole.read_bytes()[:-200])

    result = render_3mf_thumbnail(path, 64)

    assert not result.ok
    assert result.verdict == Verdict(CUT_SHORT, "stops before the end of its zip archive")


def test_a_3mf_of_something_else_or_of_zeros(tmp_path):
    page = tmp_path / "page.3mf"
    page.write_bytes(b"<html><body>404 Not Found</body></html>\n")
    zeros = tmp_path / "zeros.3mf"
    zeros.write_bytes(b"\0" * 3000)

    assert render_3mf_thumbnail(page, 64).verdict == Verdict(NO_MODEL, "is not a zip archive, as a 3MF is")
    assert render_3mf_thumbnail(zeros, 64).verdict == Verdict(EMPTY, "all 3,000 of its bytes are zero")


def test_a_3mf_whose_meshes_hold_no_triangle_is_empty(tmp_path):
    empty = _THREEMF_MODEL_XML.replace(b'<triangle v1="0" v2="1" v3="2"/>', b"")
    path = _3mf_without_picture(tmp_path / "empty.3mf", empty)

    assert render_3mf_thumbnail(path, 64).verdict == Verdict(EMPTY, "its meshes hold no triangles")


# --- what is never judged ---------------------------------------------


def test_a_verdict_that_cannot_be_made_is_none_and_never_costs_the_picture(tmp_path, monkeypatch):
    vectors, normals = _sound_cube()
    path = tmp_path / "cube.stl"
    _write_records(path, vectors, normals)

    def broken(*args):
        raise RuntimeError("a bug in the judge")

    monkeypatch.setattr(integrity, "judge_binary_stl", broken)
    result = render_stl_thumbnail(path, 64)

    assert result.ok and result.verdict is None


def test_every_kind_reads_as_words():
    assert [Verdict(kind, "x").describe() for kind in integrity.KINDS] == [
        "holds no model: x",
        "empty: x",
        "cut short: x",
        "damaged: x",
    ]
    assert SOUND.describe() == "sound" and not SOUND.corrupted


def test_a_damaged_file_read_for_this_alone_counts_what_is_drawn(tmp_path):
    """The check job and the 3D view judge a file without drawing it: the
    sound part is counted as the renderer draws it, but for the outline,
    which leaves out a few stray records at most - on the 14 live damaged
    files, 0 to 7."""
    vectors, normals = _sound_cube()
    path = tmp_path / "STL_door_Supported.stl"
    _write_records(path, vectors, normals, _scrambled(400) + _records(vectors[:3] + 1e5, normals[:3]))

    drawn = render_stl_thumbnail(path, 64).verdict

    assert drawn.kind == DAMAGED
    assert _read(path).detail == "51 of its 451 triangles are sound"
    assert drawn.detail == "48 of its 451 triangles are sound"


def test_a_text_stl_its_reader_fails_on_is_not_judged(tmp_path, monkeypatch):
    """A reader's failure is not a mark. A text STL - a byte-order mark
    before its `solid` included - whose text reader raises is never judged
    as binary records, where its letters read as float32 made it a file
    holding no model."""
    vectors, normals = _sound_cube()
    plain = _text_stl(tmp_path / "plain.stl", _facet_text(vectors, normals))
    marked = tmp_path / "marked.stl"
    marked.write_bytes(b"\xef\xbb\xbf" + plain.read_bytes())

    def fails(handle):
        raise MemoryError("the reader ran out")

    monkeypatch.setattr(stl_thumbnail, "_read_text", fails)
    for path in (plain, marked):
        result = render_stl_thumbnail(path, 64)
        assert result.reason is SkipReason.UNREADABLE and result.verdict is None, path.name
        assert stl_thumbnail.read_stl_for_its_verdict(path).verdict is None
        assert stl_thumbnail._judged_unread(path) is None


def _named_text_stl(path, name, facets, between=b""):
    half = len(facets) // 2
    body = b"".join(facets[:half]) + between + b"".join(facets[half:])
    path.write_bytes(b"solid " + name + b"\r\n" + body + b"endsolid " + name + b"\r\n")
    return path


def test_a_solid_named_with_facet_in_it_is_sound(tmp_path):
    """The reader counted the bare word `facet` anywhere, so on the line
    `endsolid facetted_thing` a facet began after the last `endsolid`,
    and a whole model was marked cut short - damaged, with one control
    byte anywhere in it. The solid's name takes no part in the reading."""
    vectors, normals = _sound_cube()
    facets = _facet_text(vectors, normals)
    for name in (b"facetted_thing", b"Facet_Cube", b"multifaceted gem endfacet facet"):
        path = _named_text_stl(tmp_path / "named.stl", name, facets)
        assert _verdict(path) == SOUND, name
        assert stl_thumbnail.read_stl_for_its_verdict(path).verdict == SOUND, name
        stray = _named_text_stl(tmp_path / "stray.stl", name, facets, between=b"note\x01\r\n")
        assert _verdict(stray) == SOUND, name


def test_a_text_stl_cut_inside_a_facet_is_still_cut_short_whatever_its_name(tmp_path):
    vectors, normals = _sound_cube()
    facets = _facet_text(vectors, normals)
    path = tmp_path / "cut.stl"
    path.write_bytes(b"solid facetted_thing\r\n" + b"".join(facets) + facets[0][:60])
    verdict = _verdict(path)
    assert verdict.kind == CUT_SHORT and "ends inside a facet" in verdict.detail
