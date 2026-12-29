"""The preview a .skp, .c4d or .max already carries
(rendering/embedded_preview.py).

Every fixture here is BUILT, and the .max ones are built by
`_compound_file`, 60 lines of OLE2 at the bottom of this module. That is
more scaffolding than a test file normally earns and it is here because the
alternative was worse: no free library WRITES an OLE2 compound file, so
without it the .max route would have no executable test at all. The writer
is checked against olefile itself in the first test, so a fixture that stops
being a real compound file says so rather than quietly passing.

Sizes are not arbitrary either: a stream under 4,096 bytes lives in an
OLE2 file's mini-stream, which `_compound_file` does not implement, and
both real payloads (a 9 KB bitmap, a 25 KB metafile) are well over that
line.
"""

import io
import struct
import zipfile

import pytest
from PIL import Image

from omnichest3d.execution.thumbnailing import _RENDERERS
from omnichest3d.rendering.embedded_preview import (
    _TAIL_BYTES,
    _first_dib,
    _is_one_colour,
    fit_square,
    render_embedded_preview,
)
from omnichest3d.rendering.result import SkipReason

_SKP_HEADER = "﻿SketchUp Model".encode("utf-16-le")


def _picture_bytes(size: tuple[int, int], fmt: str) -> bytes:
    """A picture with more than one colour in it, so it survives the
    blank-preview guard the way a real preview does."""
    image = Image.new("RGB", size, (200, 40, 40))
    image.paste(Image.new("RGB", (size[0] // 2, size[1] // 2), (20, 60, 200)), (0, 0))
    buffer = io.BytesIO()
    image.save(buffer, fmt)
    return buffer.getvalue()


def _dib_bytes(size: tuple[int, int]) -> bytes:
    """A bottom-up 24-bit device-independent bitmap: what both of a
    .max's two preview slots actually hold."""
    width, height = size
    header = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, 0, 2834, 2834, 0, 0)
    row = b"\x14\x3c\xc8" * (width // 2) + b"\x28\x28\xc8" * (width - width // 2)
    padded = row.ljust((len(row) + 3) // 4 * 4, b"\x00")
    return header + padded * height


def _skp(tmp_path, picture: bytes | None, name: str = "model.skp"):
    path = tmp_path / name
    path.write_bytes(_SKP_HEADER + b"\x00" * 1900 + (picture or b"") + b"\x00" * 4000)
    return path


def _c4d(tmp_path, picture: bytes | None, name: str = "model.c4d"):
    path = tmp_path / name
    path.write_bytes(b"QC4DC4D6".ljust(45, b"\x00") + (picture or b"\x00" * 64) + b"\x00" * 4000)
    return path


def _lys(tmp_path, picture: bytes | None, trailing: int = 300_000, name: str = "model.lys"):
    """A Lychee project: the preview sits near the END, with hundreds of
    kilobytes of slicer data after it."""
    path = tmp_path / name
    path.write_bytes(
        b"\x04\x00\x00\x00\xcc\x00\x00\x00" + b"\x00" * 4000
        + (picture or b"") + b"\x11" * trailing
    )
    return path


def _max(tmp_path, streams: dict[str, bytes], name: str = "model.max"):
    path = tmp_path / name
    path.write_bytes(_compound_file(streams))
    return path


def test_the_fixture_writer_really_produces_an_ole2_file(tmp_path):
    """Guards every .max test below: if this stops being a compound file
    olefile can open, the rest would fail for the wrong reason."""
    import olefile

    path = _max(tmp_path, {"ThumbnailImage": b"payload".ljust(9000, b"."), "Scene": b"x" * 5000})

    assert olefile.isOleFile(str(path))
    with olefile.OleFileIO(str(path)) as ole:
        assert {"/".join(entry) for entry in ole.listdir()} == {"ThumbnailImage", "Scene"}
        assert ole.openstream("ThumbnailImage").read()[:7] == b"payload"


def test_a_sketchup_file_gives_up_the_png_it_carries(tmp_path):
    result = render_embedded_preview(_skp(tmp_path, _picture_bytes((128, 81), "PNG")), 1024)

    assert result.ok and result.reason is None
    assert result.image.mode == "RGBA"
    assert result.image.size == (128, 128), "square, at the picture's own scale"


def test_only_the_first_png_in_a_sketchup_file_is_the_model(tmp_path):
    """89 of 137 real .skp files carry more than one PNG in their first
    64 KB, and where they differ the later ones are 64x40 component
    icons. Taking the largest, or the last, would swap the model for a
    part of it."""
    path = tmp_path / "many.skp"
    path.write_bytes(
        _SKP_HEADER
        + b"\x00" * 1900
        + _picture_bytes((128, 81), "PNG")
        + _picture_bytes((64, 40), "PNG")
    )

    result = render_embedded_preview(path, 1024)

    assert result.image.size == (128, 128)


def test_a_sketchup_file_without_a_preview_says_so(tmp_path):
    result = render_embedded_preview(_skp(tmp_path, None), 1024)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW
    assert result.detail == "a .skp file"


def test_a_cinema_4d_file_gives_up_the_jpeg_at_byte_45(tmp_path):
    result = render_embedded_preview(_c4d(tmp_path, _picture_bytes((500, 340), "JPEG")), 1024)

    assert result.ok
    assert result.image.size == (500, 500)


def test_a_cinema_4d_preview_is_taken_from_byte_45_or_not_at_all(tmp_path):
    """The one place in this module where a search would work and is
    refused anyway. A .c4d holds a 90x90 JPEG of every material after
    the document preview - a chrome ball on a checkerboard - so scanning
    for the first JPEG that decodes produces a confident, wrong
    thumbnail on exactly the files that have no preview. Measured, it
    would have done that to three of 340."""
    path = tmp_path / "materials.c4d"
    path.write_bytes(
        b"XC4DC4D6".ljust(45, b"\x00") + b"\x00" * 2000 + _picture_bytes((90, 90), "JPEG")
    )

    result = render_embedded_preview(path, 1024)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW


def test_a_blank_preview_is_refused_rather_than_stored(tmp_path):
    """53 of 340 real .c4d previews are one flat colour, almost always
    pure black - saved with the viewport showing nothing. A black tile
    reads as a broken render AND displaces the pack cover the card would
    otherwise borrow, so it is worse than no thumbnail at all."""
    blank = io.BytesIO()
    Image.new("RGB", (500, 340), (0, 0, 0)).save(blank, "JPEG")

    result = render_embedded_preview(_c4d(tmp_path, blank.getvalue()), 1024)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW
    assert "single flat color" in result.detail


def test_one_colour_is_the_test_and_two_colours_is_not():
    assert _is_one_colour(Image.new("RGB", (8, 8), (0, 0, 0)))
    assert _is_one_colour(Image.new("RGB", (8, 8), (255, 255, 255)))

    nearly_blank = Image.new("RGB", (8, 8), (0, 0, 0))
    nearly_blank.putpixel((0, 0), (0, 0, 1))
    assert not _is_one_colour(nearly_blank), "a threshold would throw away real pictures"


def test_a_lychee_project_gives_up_the_png_near_its_end(tmp_path):
    """103 of 120 real .lys files carry one, and it is the best picture
    of the four formats here: Lychee renders the supported model in grey
    on a transparent ground, which is the contract mesh_render produces
    for an STL. 40 of 40 sampled previews are RGBA with a transparent
    corner, so the alpha has to survive the trip."""
    picture = io.BytesIO()
    render = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    render.paste(Image.new("RGBA", (200, 300), (190, 190, 190, 255)), (150, 100))
    render.save(picture, "PNG")

    result = render_embedded_preview(_lys(tmp_path, picture.getvalue()), 1024)

    assert result.ok and result.reason is None
    assert result.image.size == (512, 512)
    assert result.image.getpixel((2, 2))[3] == 0, "the transparent ground is not flattened here"
    assert result.image.getpixel((256, 256))[:3] == (190, 190, 190)


def test_a_lychee_preview_is_found_past_the_head_of_a_large_file(tmp_path):
    """The whole point of reading a .lys from the back. Measured over
    the real files that have one, the PNG starts 0.03 to 4.84 MB before
    the end - never at the front - so a head-only read of any plausible
    size finds nothing at all."""
    path = tmp_path / "big.lys"
    picture = _picture_bytes((512, 512), "PNG")
    with path.open("wb") as handle:
        handle.truncate(12 << 20)  # sparse: no bytes are actually written
        handle.seek(12 << 20)
        handle.write(picture + b"\x11" * 400_000)

    result = render_embedded_preview(path, 1024)

    assert result.ok
    assert result.image.size == (512, 512)
    assert path.stat().st_size > _TAIL_BYTES / 2, "the fixture has to outgrow a head read"


def test_a_lychee_preview_beyond_the_window_is_reported_not_hunted(tmp_path):
    """A deliberate limit rather than an oversight: the window is 8 MB
    because reading every .lys whole would cost 763 GB across one
    library against 306 GB, and buys nothing - all 17 sampled files with
    no PNG in the window had none anywhere either."""
    path = tmp_path / "buried.lys"
    with path.open("wb") as handle:
        handle.write(b"\x04\x00\x00\x00\xcc\x00\x00\x00")
        handle.write(_picture_bytes((512, 512), "PNG"))
        handle.truncate(_TAIL_BYTES + (4 << 20))

    result = render_embedded_preview(path, 1024)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW


def test_a_lychee_project_without_a_preview_says_so(tmp_path):
    result = render_embedded_preview(_lys(tmp_path, None), 1024)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW
    assert result.detail == "a .lys file"


def test_a_lychee_autosave_gives_up_the_same_png_a_scene_does(tmp_path):
    """A `.lyt` starts as a `.lys` does and keeps the same 512x512
    picture near its end - 800 of 884 real files do."""
    path = _lys(tmp_path, _picture_bytes((512, 512), "PNG"), name="model_autosave.lyt")

    result = render_embedded_preview(path, 1024)

    assert result.ok
    assert result.image.size == (512, 512)


def test_a_lychee_autosave_without_a_preview_says_so_in_its_own_name(tmp_path):
    """79 of the 884 real ones carry none; the reason names `.lyt`, so the
    Skipped page counts them as what they are."""
    result = render_embedded_preview(_lys(tmp_path, None, name="model.lyt"), 1024)

    assert result.reason is SkipReason.NO_PREVIEW
    assert result.detail == "a .lyt file"


def test_a_3ds_max_file_gives_up_its_thumbnail_stream(tmp_path):
    """85 of 901 real files keep the preview here and nowhere else, so
    reading only the documented SummaryInformation route misses every
    one of them."""
    path = _max(tmp_path, {"ThumbnailImage": _dib_bytes((64, 48)), "Scene": b"x" * 5000})

    result = render_embedded_preview(path, 1024)

    assert result.ok
    assert result.image.size == (64, 64)


def test_a_3ds_max_file_gives_up_the_bitmap_inside_its_summary_metafile(tmp_path):
    """The documented route, and the one 691 of 901 real files use: a
    clipboard metafile in property 17 of the summary information, with
    the bitmap somewhere inside it."""
    path = _max(tmp_path, {"\x05SummaryInformation": _summary_information(_dib_bytes((128, 67)))})

    result = render_embedded_preview(path, 1024)

    assert result.ok
    assert result.image.size == (128, 128)


def test_the_bigger_of_the_two_bitmaps_wins(tmp_path):
    """No real file carries both. The point of reading both is that
    nothing in the format says one of them has to be missing."""
    path = _max(
        tmp_path,
        {
            "ThumbnailImage": _dib_bytes((64, 48)),
            "\x05SummaryInformation": _summary_information(_dib_bytes((96, 72))),
        },
    )

    assert render_embedded_preview(path, 1024).image.size == (96, 96)


def test_a_3ds_max_file_with_no_preview_anywhere_says_so(tmp_path):
    path = _max(tmp_path, {"Scene": b"geometry" * 1000})

    result = render_embedded_preview(path, 1024)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW
    assert result.detail == "a .max file"


def test_a_max_file_that_is_not_a_compound_file_is_not_a_crash(tmp_path):
    """Five real .max files are not OLE2 at all, and their leading bytes
    match no signature file_kind knows, so nothing but this says what
    they are."""
    path = tmp_path / "modern.max"
    path.write_bytes(b"\x00\x00N4\x00\x00)4" + b"\x00" * 5000)

    result = render_embedded_preview(path, 1024)

    assert result.reason is SkipReason.NO_PREVIEW


def test_a_bogus_bitmap_header_never_reaches_the_decoder():
    """Four bytes reading as 40 occur by accident. Handing the decoder a
    header that claims 60,000 pixels of width is how that coincidence
    becomes a gigabyte allocation, so the fields are checked first."""
    huge = struct.pack("<IiiHH", 40, 60000, 60000, 1, 24) + b"\x00" * 64
    assert _first_dib(huge) is None

    plausible_but_junk = struct.pack("<IiiHH", 40, 8, 8, 3, 7) + b"\x00" * 64
    assert _first_dib(plausible_but_junk) is None

    assert _first_dib(b"no bitmap in here at all") is None


def test_the_bitmap_is_found_after_the_metafile_preamble():
    blob = b"\xff\xff\xff\xff\x03\x00\x00\x00" + b"\x01\x00\x09\x00" * 12 + _dib_bytes((32, 24))

    found = _first_dib(blob)

    assert found is not None and found.size == (32, 24)


@pytest.mark.parametrize("suffix", [".skp", ".c4d", ".max", ".lys"])
def test_a_png_wearing_a_model_extension_is_not_a_model(tmp_path, suffix):
    path = tmp_path / f"preview{suffix}"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512)

    result = render_embedded_preview(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == f"PNG image with a {suffix} extension"


def test_an_older_lychee_scene_is_a_zip_and_a_model_with_no_preview(tmp_path):
    """An older Lychee saved its scene as a zip of `scene.bin` and the
    mesh, with no picture in it - 164 of Models' `.lys`, recorded as "ZIP
    archive with a .lys extension" and sent to the extensions page, which
    rightly keeps their name."""
    path = tmp_path / "Bouncer.lys"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("scene.bin", b"\x01\x00\x00\x00" + bytes(range(256)) * 40)
        zf.writestr("a039d20b5c507463812245917a7c0bfe.bin", b"\xe4\x91\x00\x00" + b"\x00\x00\x80?" * 900)

    result = render_embedded_preview(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.NO_PREVIEW
    assert result.detail == "a .lys file"


def test_a_zip_under_a_format_that_is_never_one_is_still_not_a_model(tmp_path):
    path = tmp_path / "chair.max"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("chair.stl", b"solid chair\nendsolid chair\n")

    result = render_embedded_preview(path, 64)

    assert (result.reason, result.detail) == (SkipReason.NOT_A_MODEL, "ZIP archive with a .max extension")


def test_a_missing_file_is_reported_as_unreadable(tmp_path):
    result = render_embedded_preview(tmp_path / "gone.skp", 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE


def test_a_preview_larger_than_the_thumbnail_is_shrunk_to_fit():
    big = Image.new("RGB", (2000, 1000), (10, 20, 30))

    assert fit_square(big, 256).size == (256, 256)


def test_a_preview_smaller_than_the_thumbnail_keeps_its_own_scale():
    """Why fit_square exists rather than a plain letterbox: renderers are
    asked for 1024 and these previews are 64 to 500 px, so a canvas
    pinned at the requested size leaves the picture as an island that
    thumbnailing.py then shrinks a second time."""
    small = Image.new("RGB", (128, 67), (10, 20, 30))

    fitted = fit_square(small, 1024)

    assert fitted.size == (128, 128)
    assert fitted.getbbox() == (0, 30, 128, 97), "spanning the square it is centred on"


def test_all_five_extensions_are_registered_against_the_one_reader():
    for ext in ("skp", "c4d", "max", "lys", "lyt"):
        assert _RENDERERS[ext] is render_embedded_preview


def test_every_format_the_one_reader_draws_has_a_reader_and_a_weight():
    """A format named in _RENDERERS against render_embedded_preview with
    no entry in _READERS would fail every file with a KeyError, and one
    with no weight would be weighed as a mesh at 1.0."""
    from omnichest3d.config import RENDER_SIZE_WEIGHTS
    from omnichest3d.rendering.embedded_preview import _READERS

    pictures = {ext for ext, fn in _RENDERERS.items() if fn is render_embedded_preview}
    assert pictures == set(_READERS)
    assert all(RENDER_SIZE_WEIGHTS[ext] == 0.01 for ext in pictures)


# --------------------------------------------------------------------
# OLE2, enough of it to build a .max. See the module docstring.

_SECTOR = 512
_FREE, _ENDOFCHAIN, _FATSECT = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD

#: FMTID_SummaryInformation, the section a .max's property 17 lives in.
_SUMMARY_FMTID = bytes.fromhex("e0859ff2f94f6810ab9108002b27b3d9")
_VT_CF = 71
_CF_METAFILEPICT = 3


def _summary_information(dib: bytes) -> bytes:
    """A property set holding one VT_CF property: a clipboard metafile
    with the bitmap inside it, which is the shape 3ds Max writes."""
    clipboard = struct.pack("<iI", -1, _CF_METAFILEPICT) + b"\x01\x00\x09\x00" * 4 + dib
    value = struct.pack("<II", _VT_CF, len(clipboard)) + clipboard
    section = struct.pack("<IIII", 16 + len(value), 1, 17, 16) + value
    return (
        struct.pack("<HHI", 0xFFFE, 0, 2)
        + b"\x00" * 16
        + struct.pack("<I", 1)
        + _SUMMARY_FMTID
        + struct.pack("<I", 48)
        + section
    )


def _directory_entry(name: str, kind: int, start: int, size: int, child: int, right: int) -> bytes:
    raw = name.encode("utf-16-le")
    return (
        raw.ljust(64, b"\x00")
        + struct.pack("<HBB", len(raw) + 2, kind, 1)
        + struct.pack("<III", _FREE, right, child)
        + b"\x00" * 36
        + struct.pack("<IQ", start, size)
    )


def _compound_file(streams: dict[str, bytes]) -> bytes:
    """An OLE2 file laid out as FAT, directory, then stream data.

    One FAT sector, no DIFAT and no mini-stream, which caps a fixture at
    64 KB and means every stream in one has to be at least 4,096 bytes -
    both true of everything this module builds.
    """
    names = sorted(streams, key=lambda name: (len(name), name.upper()))
    directory_sectors = -(-((1 + len(names)) * 128) // _SECTOR)
    entries = [_directory_entry("Root Entry", 5, _ENDOFCHAIN, 0, 1, _FREE)]
    fat = [_FREE] * (_SECTOR // 4)
    fat[0] = _FATSECT
    for sector in range(1, directory_sectors):
        fat[sector] = sector + 1
    fat[directory_sectors] = _ENDOFCHAIN

    at = 1 + directory_sectors
    payloads = []
    for index, name in enumerate(names):
        blob = streams[name]
        assert len(blob) >= 4096, f"{name} would live in the mini-stream"
        sectors = -(-len(blob) // _SECTOR)
        payloads.append(blob.ljust(sectors * _SECTOR, b"\x00"))
        right = index + 2 if index + 2 <= len(names) else _FREE
        entries.append(_directory_entry(name, 2, at, len(blob), _FREE, right))
        for step in range(sectors - 1):
            fat[at + step] = at + step + 1
        fat[at + sectors - 1] = _ENDOFCHAIN
        at += sectors
    assert at <= _SECTOR // 4, "too big for a single-FAT-sector fixture"

    header = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + b"\x00" * 16
        + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6)
        + b"\x00" * 6
        + struct.pack("<IIIIIIIII", 0, 1, 1, 0, 4096, _ENDOFCHAIN, 0, _ENDOFCHAIN, 0)
        + struct.pack("<I", 0)  # DIFAT[0]: the FAT is in sector 0
        + struct.pack("<I", _FREE) * 108
    )
    return (
        header.ljust(_SECTOR, b"\x00")
        + b"".join(struct.pack("<I", entry) for entry in fat)
        + b"".join(entries).ljust(directory_sectors * _SECTOR, b"\x00")
        + b"".join(payloads)
    )
