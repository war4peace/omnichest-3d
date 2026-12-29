"""The pictures fourteen more formats keep of the model, inside the file
or beside it (rendering/saved_pictures.py).

Every fixture is built by hand to the layout measured on the real files,
the smallest that layout allows. The OLE files come from
test_embedded_preview's `_compound_file`, which olefile itself checks
there. Each picture has two colours, so it passes the blank-preview
guard as a real one does, and the ZBrush and Rhino fixtures check that
a colour comes out where it went in.
"""

import gzip
import io
import struct
import zipfile
import zlib

import pytest
from PIL import Image

from tests.unit.test_embedded_preview import _compound_file, _dib_bytes, _picture_bytes
from omnichest3d.execution.thumbnailing import _RENDERERS
from omnichest3d.rendering.embedded_preview import render_embedded_preview
from omnichest3d.rendering.result import SkipReason, describe_exception
from omnichest3d.rendering.saved_pictures import READERS

_PNG = _picture_bytes((64, 48), "PNG")
_JPEG = _picture_bytes((64, 48), "JPEG")


def _draw(path):
    return render_embedded_preview(path, 1024)


def _write(tmp_path, name: str, blob: bytes):
    path = tmp_path / name
    path.write_bytes(blob)
    return path


def test_the_fourteen_are_drawn_from_their_pictures_and_fw3d_is_not():
    """Formware's `.fw3d`, looked at with them, holds no picture in any
    of its 19 real files."""
    assert set(READERS) == {
        "ztl", "zpr", "zbp", "sldprt", "sldasm", "ipt", "f3d", "123dx", "3dm", "mview", "form", "catpart", "fcstd",
        "duf",
    }
    for ext in READERS:
        assert _RENDERERS[ext] is render_embedded_preview
    assert "fw3d" not in _RENDERERS


# --- ZBrush ------------------------------------------------------------------


def _runs(plain: bytes) -> bytes:
    """ZBrush's run-length code: a byte below 0x80 repeats the next that
    many times, one from 0x80 copies 256 - c bytes as they are."""
    coded, at = bytearray(), 0
    while at < len(plain):
        same = 1
        while at + same < len(plain) and plain[at + same] == plain[at] and same < 127:
            same += 1
        if same >= 3:
            coded += bytes([same, plain[at]])
            at += same
            continue
        end = at + 1
        while end < len(plain) and end - at < 128 and plain[end : end + 3] != plain[end : end + 1] * 3:
            end += 1
        coded += bytes([256 - (end - at)]) + plain[at:end]
        at = end
    return bytes(coded)


def _bands(width: int, rows: list[list[tuple[int, int, int]]], per_band: int) -> list[bytes]:
    """The picture's rows as ZBrush stores them: bands of `per_band`
    rows, each band blue, green, red and an unused fourth plane."""
    bands = []
    for first in range(0, len(rows), per_band):
        band = rows[first : first + per_band]
        planes = b""
        for channel in (2, 1, 0):
            planes += bytes(pixel[channel] for row in band for pixel in row)
        bands.append(planes + bytes(width * len(band)))
    return bands


def _zbrush(width: int, rows, per_band: int | None = None, flagged: bool = True, version: bytes = b"2018") -> bytes:
    bands = _bands(width, rows, per_band or len(rows))
    chunks = [(b"\x01\x00\x00\x00" if flagged else b"") + _runs(band) for band in bands]
    row = width * 4
    fields = (
        struct.pack("<I", row * len(rows))
        + b"\x04\x00"
        + struct.pack("<H", row)
        + b"\x01\x00\x00\x00\x00\x00\x02\x00"
        + struct.pack("<I", len(chunks) + 1)
        + struct.pack(f"<{len(chunks) + 1}I", *[len(chunk) for chunk in chunks], 0)
    )
    head = b"ZBrush File.Copyright 1977-" + version + b".PIXOLOGIC INC\x00" + bytes(57) + b"Image\x00" + bytes(100)
    return head + fields + b"".join(chunks) + bytes(2000)


#: A 6x4 picture: red, green and blue in the top row, black below, so a
#: swapped channel or a misplaced row shows.
_ZB_ROWS = [[(255, 0, 0), (0, 255, 0), (0, 0, 255)] * 2] + [[(0, 0, 0)] * 6] * 3


@pytest.mark.parametrize("ext", ["ztl", "zpr", "zbp"])
def test_a_zbrush_file_gives_up_its_tool_thumbnail(tmp_path, ext):
    picture = READERS[ext](_write(tmp_path, f"tool.{ext}", _zbrush(6, _ZB_ROWS)))

    assert picture.size == (6, 4)
    assert [picture.getpixel((x, 0)) for x in range(3)] == [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
    assert picture.getpixel((0, 1)) == (0, 0, 0)


def test_zbrush_31_wrote_no_flag_before_a_chunk(tmp_path):
    """Two of the 251 real files, saved by ZBrush 3.1."""
    picture = READERS["ztl"](_write(tmp_path, "old.ztl", _zbrush(6, _ZB_ROWS, flagged=False, version=b"2007")))

    assert picture.getpixel((0, 0)) == (255, 0, 0)


def test_a_larger_zbrush_picture_comes_in_bands_and_is_stacked(tmp_path):
    """The two 512 px pictures among the real files come in eight bands
    of 64 rows, each band with its own four planes."""
    rows = [[(10 * y, 0, 255 - 10 * y)] * 6 for y in range(8)]

    picture = READERS["ztl"](_write(tmp_path, "big.ztl", _zbrush(6, rows, per_band=2)))

    assert [picture.getpixel((0, y)) for y in range(8)] == [(10 * y, 0, 255 - 10 * y) for y in range(8)]


def test_a_zbrush_chunk_that_decodes_to_part_of_a_row_is_refused(tmp_path):
    """A misread fails one of the three checks; a picture is never drawn
    from one."""
    blob = bytearray(_zbrush(6, _ZB_ROWS))
    # The record's name and 100 bytes, its 16 bytes of fields, the count,
    # one size and the closing 0, the chunk's flag: then the first code.
    first_code = blob.find(b"Image\x00") + 6 + 100 + 16 + 4 + 8 + 4
    blob[first_code] = 0x7F  # a run of 127, more than the whole picture

    assert READERS["ztl"](_write(tmp_path, "bad.ztl", bytes(blob))) is None


def test_a_zbrush_file_with_no_thumbnail_record_says_so(tmp_path):
    result = _draw(_write(tmp_path, "none.zpr", b"ZBrush File.Copyright 1977-2018.PIXOLOGIC INC\x00" + bytes(4000)))

    assert result.reason is SkipReason.NO_PREVIEW


# --- SolidWorks ----------------------------------------------------------------

_SW_NAME = bytes(((b << 4) | (b >> 4)) & 0xFF for b in b"PreviewPNG")


def _sw_record(plain: bytes, crc: int | None = None, packed: bytes | None = None) -> bytes:
    deflate = zlib.compressobj(wbits=-15)
    packed = packed if packed is not None else deflate.compress(plain) + deflate.flush()
    return (
        b"\x9e\x11\x47\x03"
        + b"\x14\x00\x06\x00\x08\x00"
        + b"\x4b\x1a\xf4\x1b"
        + struct.pack("<IIII", zlib.crc32(plain) if crc is None else crc, len(packed), len(plain), len(_SW_NAME))
        + _SW_NAME
        + packed
    )


@pytest.mark.parametrize("ext", ["sldprt", "sldasm"])
def test_an_older_solidworks_file_gives_up_its_previewpng_stream(tmp_path, ext):
    path = _write(tmp_path, f"part.{ext}", _compound_file({"PreviewPNG": _PNG.ljust(4096, b"\x00")}))

    assert _draw(path).ok


def test_an_older_solidworks_file_saved_without_a_preview_says_so(tmp_path):
    """30 of the 101 real OLE files."""
    path = _write(tmp_path, "part.sldprt", _compound_file({"Header2": bytes(4096)}))

    assert _draw(path).reason is SkipReason.NO_PREVIEW


def test_a_newer_solidworks_file_gives_up_the_record_whose_crc_holds(tmp_path):
    """Real files hold records named PreviewPNG that neither inflate nor
    match their CRC. Searched from the end, one is passed over here."""
    stub = _sw_record(b"\x89PNG\r\n\x1a\n" + bytes(500), packed=bytes(range(200)))
    blob = b"\x57\x8b\xaf\x34\x00\x00\x00\x04" + bytes(3000) + _sw_record(_PNG) + stub + bytes(200)

    picture = READERS["sldprt"](_write(tmp_path, "part.sldprt", blob))

    assert picture.size == (64, 48)


def test_a_newer_solidworks_record_with_a_wrong_crc_is_not_taken(tmp_path):
    blob = b"\x57\x8b\xaf\x34\x00\x00\x00\x04" + _sw_record(_PNG, crc=12345) + bytes(200)

    assert READERS["sldprt"](_write(tmp_path, "part.sldprt", blob)) is None


# --- Inventor ------------------------------------------------------------------


def test_an_inventor_part_gives_up_the_png_in_its_property_set(tmp_path):
    stream = (b"\xfe\xff\x00\x00" + bytes(60) + _PNG).ljust(4096, b"\x00")
    path = _write(tmp_path, "part.ipt", _compound_file({"\x05Zrxrt4arFafyu34gYa3l3ohgHg": stream}))

    assert READERS["ipt"](path).size == (64, 48)


# --- Fusion and FreeCAD ----------------------------------------------------------


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_a_fusion_design_gives_up_its_own_preview_and_not_a_decal(tmp_path):
    """An `.f3d` also holds the pictures a design is decorated with,
    larger than its preview."""
    blob = _zip(
        {
            "FusionAssetName[Active]/Images.BlobParts/Image.1ebb.JPG": _picture_bytes((300, 300), "JPEG"),
            "FusionAssetName[Active]/Previews/small.png": _PNG,
        }
    )

    assert READERS["f3d"](_write(tmp_path, "design.f3d", blob)).size == (64, 48)


def test_a_123d_design_gives_up_the_larger_of_its_two_previews(tmp_path):
    blob = _zip(
        {
            "Fusion[Active]/Previews/small.png": _PNG,
            "Fusion[Active]/Previews/big.png": _picture_bytes((128, 96), "PNG"),
        }
    )

    assert READERS["123dx"](_write(tmp_path, "design.123dx", blob)).size == (128, 96)


def test_a_preview_of_another_part_of_a_fusion_file_is_not_the_design(tmp_path):
    blob = _zip({"Animation/Previews/small.png": _PNG, "FusionAssetName[Active]/Breps.BlobParts/x.smb": b"brep"})

    assert _draw(_write(tmp_path, "design.f3d", blob)).reason is SkipReason.NO_PREVIEW


def test_a_freecad_file_gives_up_its_thumbnail_when_it_saved_one(tmp_path):
    with_one = _write(tmp_path, "a.fcstd", _zip({"Document.xml": b"<x/>", "thumbnails/Thumbnail.png": _PNG}))
    without = _write(tmp_path, "b.fcstd", _zip({"Document.xml": b"<x/>"}))

    assert _draw(with_one).ok
    assert _draw(without).reason is SkipReason.NO_PREVIEW


# --- Rhino ---------------------------------------------------------------------


def _rhino(version: int, with_preview: bool = True) -> bytes:
    """A header, a comment block, and a properties table holding a short
    chunk, the compressed preview and the table's end."""
    wide = version >= 5
    length = "<q" if wide else "<i"

    def chunk(code: int, data: bytes) -> bytes:
        return struct.pack("<I", code) + struct.pack(length, len(data)) + data

    def short(code: int, value: int) -> bytes:
        return struct.pack("<I", code) + struct.pack(length, value)

    dib = _dib_bytes((8, 4))
    header, bits = dib[:40], dib[40:]
    packed = zlib.compress(bits)
    preview = header + struct.pack("<I", len(bits)) + b"\x00\x00\x00\x00\x01" + chunk(0x40008000, packed + b"crc!")
    stored = chunk(0x20008025, preview + b"crc!") if with_preview else b""
    table = short(0xA0000026, 1) + stored + short(0xFFFFFFFF, 0)
    return (
        b"3D Geometry File Format " + str(version).rjust(8).encode()
        + chunk(0x00000001, b"a comment")
        + chunk(0x10000014, table)
        + chunk(0x10000015, bytes(64))
    )


@pytest.mark.parametrize("version", [4, 5, 50, 60])
def test_a_rhino_file_gives_up_its_compressed_viewport(tmp_path, version):
    """Version 4 writes 4-byte chunk lengths, version 5 on 8-byte ones;
    the library holds both."""
    picture = READERS["3dm"](_write(tmp_path, "model.3dm", _rhino(version)))

    assert picture.size == (8, 4)
    assert picture.convert("RGB").getpixel((0, 0)) == (200, 60, 20)


def test_a_rhino_file_saved_without_a_preview_says_so(tmp_path):
    assert _draw(_write(tmp_path, "model.3dm", _rhino(50, with_preview=False))).reason is SkipReason.NO_PREVIEW


# --- Marmoset, PreForm and CATIA -------------------------------------------------


def test_a_marmoset_scene_gives_up_its_first_entry(tmp_path):
    entry = b"thumbnail.jpg\x00image/jpeg\x00" + struct.pack("<III", 0, len(_JPEG), len(_JPEG)) + _JPEG
    following = b"sky.dat\x00image/derp\x00" + struct.pack("<III", 1, 10, 20) + bytes(10)

    assert READERS["mview"](_write(tmp_path, "scene.mview", entry + following)).size == (64, 48)


def test_a_compressed_marmoset_picture_is_not_read(tmp_path):
    entry = b"thumbnail.jpg\x00image/jpeg\x00" + struct.pack("<III", 1, len(_JPEG), len(_JPEG)) + _JPEG

    assert READERS["mview"](_write(tmp_path, "scene.mview", entry)) is None


def test_a_preform_scene_gives_up_the_png_near_its_start(tmp_path):
    """Its length is stored nowhere, so the reader walks the PNG's chunks
    to their end."""
    blob = b"\xad\x8fFormlabs" + bytes(700) + _PNG + bytes(50_000)

    assert READERS["form"](_write(tmp_path, "scene.form", blob)).size == (64, 48)


def test_a_catia_part_gives_up_the_jpeg_near_its_end(tmp_path):
    blob = b"V5_CFV2\x00" + bytes(200_000) + _JPEG + bytes(13_000)

    assert READERS["catpart"](_write(tmp_path, "part.CATPart", blob)).size == (64, 48)


# --- DAZ Studio ------------------------------------------------------------------


def test_a_daz_file_takes_the_largest_picture_named_after_it(tmp_path):
    """DAZ ships a 91 px icon and, for some, a 256 px tip; a name that
    differs only in case is the same name, as `Boots pose.png` beside
    `Boots Pose.duf` is in the library."""
    duf = _write(tmp_path, "Boots Pose.duf", gzip.compress(b'{"file_version": "0.6.0.0"}'))
    _write(tmp_path, "Boots pose.png", _picture_bytes((91, 91), "PNG"))
    _write(tmp_path, "Boots Pose.tip.png", _picture_bytes((256, 256), "PNG"))
    _write(tmp_path, "Boots Pose 8.1.png", _picture_bytes((800, 800), "PNG"))

    assert READERS["duf"](duf).size == (256, 256)


@pytest.mark.parametrize("bad", [b"", b"<html>not a picture</html>", _PNG[:60]], ids=["empty", "text", "cut short"])
def test_a_picture_that_does_not_open_does_not_cost_a_daz_file_the_one_that_does(tmp_path, bad):
    """A `.png` of 0 bytes ended the search."""
    duf = _write(tmp_path, "Kaine.duf", b"{}")
    _write(tmp_path, "Kaine.png", bad)
    good = _write(tmp_path, "Kaine.tip.png", _PNG)
    assert _draw(duf).ok

    good.write_bytes(bad)
    result = _draw(duf)
    assert result.reason is SkipReason.UNREADABLE
    assert result.detail == "a .duf file, and the .png and .tip.png pictures beside it cannot be opened"
    good.unlink()
    assert _draw(duf).detail == "a .duf file, and the .png picture beside it cannot be opened"


def test_no_reason_holds_an_address_in_memory():
    """Each would be a line of its own in the list of models with no
    thumbnail."""
    with pytest.raises(OSError) as raised:
        Image.open(io.BytesIO(b"not a picture"))
    assert " at 0x" in str(raised.value)
    assert describe_exception(raised.value) == "UnidentifiedImageError: cannot identify image file"


def test_a_daz_picture_that_is_a_link_is_not_followed(tmp_path):
    """It may lead anywhere, out of the library too."""
    elsewhere = _write(tmp_path, "private.png", _PNG)
    folder = tmp_path / "pack"
    folder.mkdir()
    duf = _write(folder, "Kaine Shoes.duf", b"{}")
    (folder / "Kaine Shoes.png").symlink_to(elsewhere)

    assert READERS["duf"](duf) is None


def test_a_daz_picture_named_after_the_whole_file_is_taken(tmp_path):
    duf = _write(tmp_path, "Kaine Shoes.duf", b'{"file_version": "0.6.0.0"}')
    _write(tmp_path, "Kaine Shoes.duf.png", _PNG)

    assert _draw(duf).ok


def test_a_daz_file_with_only_another_variants_picture_says_so(tmp_path):
    """Only the picture named after the file is taken, a picture of
    another variant is not this one."""
    duf = _write(tmp_path, "Malinda.duf", b"{}")
    _write(tmp_path, "Malinda 8.1.png", _PNG)

    result = _draw(duf)

    assert result.reason is SkipReason.NO_PREVIEW
    # Its preview is a picture beside it, so its words say that is
    # missing.
    assert result.detail == "a .duf file, with no picture named after it beside it"


def test_a_flat_picture_beside_a_daz_file_is_refused_as_a_flat_one_inside_is(tmp_path):
    duf = _write(tmp_path, "Blank.duf", b"{}")
    flat = io.BytesIO()
    Image.new("RGB", (91, 91), (0, 0, 0)).save(flat, "PNG")
    _write(tmp_path, "Blank.png", flat.getvalue())

    assert _draw(duf).reason is SkipReason.NO_PREVIEW
