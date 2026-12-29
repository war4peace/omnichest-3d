"""The pictures fourteen more model formats keep of the model, inside the
file or beside it.

This module only finds the picture. `embedded_preview.
render_embedded_preview` draws it as it draws a `.skp`'s, refuses a
flat one, and sets it on a transparent square. No mesh is read, so none
of these formats opens in the 3D view.

Every reader was written against the real files in two libraries. Every
file was read, and each family's pictures were looked at beside the
file's name before the family was registered: a picture inside a file may
be a texture or a decal, and none taken here is.

WHERE EACH KEEPS IT, and how many real files carry one:

  * ZBrush `.ztl`, `.zpr` and `.zbp` - **251 of 251.** The tool's
    thumbnail, as ZBrush's own palette shows it: a record named `Image`
    near the start, 96 px square in 249 and 512 px in two, the model in
    ZBrush's material on black or on ZBrush's grey ground. The format is
    undocumented; see `_zbrush_picture` for how it was read and what
    proves a read. One of the 251 is all black and is refused as an empty
    viewport is.
  * SolidWorks `.sldprt` and `.sldasm` - **121 of 151.** A 640x480 PNG.
    The 101 older files are OLE compound files with a `PreviewPNG`
    stream; 30 of them were saved without one. The 50 newer files use
    SolidWorks' own container, where the PNG is a deflated record near
    the end, its CRC stored beside it.
  * Inventor `.ipt` - **40 of 40.** A 180 px PNG inside one property
    set of the OLE file.
  * Fusion `.f3d` and `.123dx` - **52 of 53.** A zip: the active
    design's `Previews/small.png`, 256 px, and in a `.123dx` a 1024 px
    `big.png` too, which is taken. An `.f3d` also holds the pictures
    the design is decorated with (`Images.BlobParts`), never taken.
  * Rhino `.3dm` - **14 of 16.** The viewport as Rhino last showed it,
    1024 px wide, as a zlib-compressed bitmap in the properties table.
  * Marmoset `.mview` - **19 of 19.** A rendered `thumbnail.jpg`, the
    archive's first entry, 768x400 in all but one.
  * PreForm `.form` - **14 of 15.** A render of the build plate, PNG,
    within the first 2 KB.
  * CATIA `.catpart` - **5 of 5.** A 130x110 JPEG, 13 to 15 KB from the
    end.
  * FreeCAD `.fcstd` - **1 of 3.** A zip's `thumbnails/Thumbnail.png`,
    saved only when FreeCAD is set to save one.
  * DAZ Studio `.duf` - **148 of 150.** No picture inside, but DAZ ships
    one beside it, named after it: `Name.png`, `Name.duf.png`, or
    `Name.tip.png` at 256 px beside a 91 px `Name.png`; the largest is
    taken. A picture is taken from beside a file for `.duf` alone. Most
    show the item; a few are the vendor's logo, which is what DAZ's own
    library shows for them.

Formware's `.fw3d`, looked at too, holds no picture: 19 of 19 are a
.NET-serialised scene whose only "JPEG" signatures sit in vertex data.

WHAT IT COSTS. Each reader takes a bounded part of the file: a head, a
tail, one stream or one zip entry, never the geometry. So each format
weighs 0.01 in `config.RENDER_SIZE_WEIGHTS`, as the other pictures do.
"""

from __future__ import annotations

import io
import os
import stat
import re
import struct
import zipfile
import zlib
from pathlib import Path

import numpy as np
import olefile
from PIL import Image

from omnichest3d import daz_pictures, file_head

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"

#: The most any one picture is allowed to cost, decoded or inflated: a
#: corrupt length must not pull a gigabyte into memory. The largest
#: measured is a 1024x609 Rhino bitmap, 1.9 MB.
_MAX_PICTURE_BYTES = 16 << 20

#: How much of a file's head holds a PreForm or Marmoset picture: the
#: PNG starts by byte 1,601 in every real `.form`, and `.mview`'s first
#: entry is its picture.
_HEAD_BYTES = 1 << 16


def _loaded(blob: bytes) -> Image.Image:
    """The image in `blob`, decoded now: Pillow decodes lazily, and a
    decode that fails later fails outside the caller's try."""
    image = Image.open(io.BytesIO(blob))
    image.load()
    return image


# --- ZBrush ----------------------------------------------------------------
#
# A ZBrush file opens `ZBrush File.Copyright 1977-20NN.PIXOLOGIC INC`,
# and soon after comes a record named `Image`: the tool's thumbnail.
# Among the record's fields is a run that names the picture - its size
# in bytes, 4 channels, the bytes in a row, then `1, 0, 2` - and after it
# a count and that many chunk sizes, a 0 ending the chunks. Each chunk
# is a band of rows: blue, green, red and an unused fourth channel, each
# a plane of its own, run-length coded. A control byte below 0x80
# repeats the next byte that many times; one from 0x80 copies the next
# 256 - c bytes as they are. Files from ZBrush 4.6 on start each chunk
# with a 4-byte 1, which ZBrush 3.1 did not write.
#
# Measured on all 251 real files: every chunk decodes to a whole number
# of rows, the rows add up to the picture, and every compressed byte is
# used. A misread would fail one of the three, so each is checked.

_ZBRUSH_FIELDS = re.compile(rb"(.{4})\x04\x00(.{2})\x01\x00\x00\x00\x00\x00\x02\x00(.{4})", re.DOTALL)
#: How far into the file the record's fields are looked for. They end by
#: byte 300 in every real file.
_ZBRUSH_HEAD_BYTES = 4096
_ZBRUSH_MAX_EDGE = 2048
_ZBRUSH_MAX_CHUNKS = 64


def _zbrush_picture(model_path: Path) -> Image.Image | None:
    head = file_head.read_head(model_path, _ZBRUSH_HEAD_BYTES)
    at = head.find(b"Image\x00")
    found = _ZBRUSH_FIELDS.search(head, at) if at >= 0 else None
    if found is None:
        return None
    (size,) = struct.unpack("<I", found.group(1))
    (row,) = struct.unpack("<H", found.group(2))
    (count,) = struct.unpack("<I", found.group(3))
    width = row // 4
    if not (row % 4 == 0 and 0 < width <= _ZBRUSH_MAX_EDGE and 0 < count <= _ZBRUSH_MAX_CHUNKS):
        return None
    if size % row or not 0 < size // row <= _ZBRUSH_MAX_EDGE:
        return None
    end = found.end() + 4 * count
    if end > len(head):
        return None
    sizes = struct.unpack_from(f"<{count}I", head, found.end())
    chunks = sizes[: sizes.index(0)] if 0 in sizes else sizes
    if sum(chunks) > _MAX_PICTURE_BYTES:
        return None
    blob = file_head.read_at(model_path, end, sum(chunks))
    bands, at = [], 0
    for length in chunks:
        chunk = blob[at : at + length]
        at += length
        if chunk[:4] == b"\x01\x00\x00\x00":
            chunk = chunk[4:]
        plain = _zbrush_runs(chunk, size)
        if plain is None or not plain or len(plain) % row:
            return None
        planes = np.frombuffer(plain, np.uint8).reshape(4, len(plain) // row, width)
        bands.append(np.dstack([planes[2], planes[1], planes[0]]))
    if not bands or sum(band.shape[0] for band in bands) != size // row:
        return None
    return Image.fromarray(np.vstack(bands))


def _zbrush_runs(coded: bytes, limit: int) -> bytes | None:
    """One chunk's bytes, decoded; None when the codes run past the end,
    or past `limit`, which no real chunk does."""
    plain = bytearray()
    at = 0
    while at < len(coded):
        control = coded[at]
        at += 1
        if control < 0x80:
            if at >= len(coded):
                return None
            plain += coded[at : at + 1] * control
            at += 1
        else:
            count = 256 - control
            if at + count > len(coded):
                return None
            plain += coded[at : at + count]
            at += count
        if len(plain) > limit:
            return None
    return bytes(plain)


# --- SolidWorks --------------------------------------------------------------
#
# Before 2015 a SolidWorks file is an OLE compound file, and its preview
# is the `PreviewPNG` stream. Since, it is SolidWorks' own container: a
# run of records, each a zip-like header (version 20, flags 6, method 8:
# deflate), a CRC, the compressed and the plain size, the name's length
# and the name with each byte's halves swapped, then the deflated data.
# Near the start sit records named `PreviewPNG` whose sizes do not hold
# and whose data does not inflate; the real one is near the end, at most
# 4.03 MB from it in the 50 real files, and its CRC matches in all 50.

_SOLIDWORKS_RECORD = b"\x14\x00\x06\x00\x08\x00"
_SOLIDWORKS_NAME = bytes(((b << 4) | (b >> 4)) & 0xFF for b in b"PreviewPNG")
#: How much of a newer file's end is searched: twice the farthest
#: measured.
_SOLIDWORKS_TAIL_BYTES = 8 << 20


def _solidworks_picture(model_path: Path) -> Image.Image | None:
    if olefile.isOleFile(str(model_path)):
        with olefile.OleFileIO(str(model_path)) as ole:
            if not ole.exists("PreviewPNG") or ole.get_size("PreviewPNG") > _MAX_PICTURE_BYTES:
                return None
            return _loaded(ole.openstream("PreviewPNG").read())
    size = model_path.stat().st_size
    tail = file_head.read_at(model_path, max(0, size - _SOLIDWORKS_TAIL_BYTES), _SOLIDWORKS_TAIL_BYTES)
    at = len(tail)
    while (at := tail.rfind(_SOLIDWORKS_NAME, 0, at)) >= 26:
        if tail[at - 26 : at - 20] != _SOLIDWORKS_RECORD:
            continue
        crc, packed, plain_size, name_length = struct.unpack_from("<IIII", tail, at - 16)
        if name_length != len(_SOLIDWORKS_NAME) or plain_size > _MAX_PICTURE_BYTES:
            continue
        start = at + name_length
        try:
            plain = zlib.decompressobj(-zlib.MAX_WBITS).decompress(tail[start : start + packed], plain_size)
        except zlib.error:
            continue
        if zlib.crc32(plain) == crc and plain.startswith(_PNG_SIGNATURE):
            return _loaded(plain)
    return None


# --- Inventor ----------------------------------------------------------------

#: The property set holding an Inventor file's thumbnail, named as OLE
#: names a set by its class id. The same in all 40 real files.
_INVENTOR_THUMBNAIL_SET = "\x05Zrxrt4arFafyu34gYa3l3ohgHg"


def _inventor_picture(model_path: Path) -> Image.Image | None:
    if not olefile.isOleFile(str(model_path)):
        return None
    with olefile.OleFileIO(str(model_path)) as ole:
        if not ole.exists(_INVENTOR_THUMBNAIL_SET) or ole.get_size(_INVENTOR_THUMBNAIL_SET) > _MAX_PICTURE_BYTES:
            return None
        blob = ole.openstream(_INVENTOR_THUMBNAIL_SET).read()
    at = blob.find(_PNG_SIGNATURE)
    return _loaded(blob[at:]) if at >= 0 else None


# --- Fusion and FreeCAD: a zip ------------------------------------------------


def _zip_entry(model_path: Path, choose) -> Image.Image | None:
    """The picture in the zip entry `choose` picks from the entry names,
    or None when it picks none."""
    with zipfile.ZipFile(model_path) as archive:
        name = choose(archive.namelist())
        if name is None or archive.getinfo(name).file_size > _MAX_PICTURE_BYTES:
            return None
        return _loaded(archive.read(name))


def _fusion_preview(names: list[str]) -> str | None:
    """The active design's own preview, the larger where there are two;
    never `Animation/` or `Simulation Model/`, and never the pictures a
    design is decorated with."""
    for wanted in ("[Active]/Previews/big.png", "[Active]/Previews/small.png"):
        for name in names:
            if name.endswith(wanted) and name.count("/") == 2:
                return name
    return None


def _fusion_picture(model_path: Path) -> Image.Image | None:
    return _zip_entry(model_path, _fusion_preview)


_FREECAD_THUMBNAIL = "thumbnails/Thumbnail.png"


def _freecad_picture(model_path: Path) -> Image.Image | None:
    return _zip_entry(model_path, lambda names: _FREECAD_THUMBNAIL if _FREECAD_THUMBNAIL in names else None)


# --- Rhino -------------------------------------------------------------------
#
# A `.3dm` is openNURBS: a 32-byte header naming the version, then
# chunks, each a type code and a length (4 bytes before version 5, 8
# since). The properties table comes second or third, and in it the
# preview: a BITMAPINFOHEADER, then the bits' length, a CRC, a method
# byte and, for method 1, a chunk of zlib data. Every real preview is
# compressed this way; the one version 2 file has none.

_RHINO_HEADER = b"3D Geometry File Format "
_RHINO_PROPERTIES = 0x10000014
_RHINO_COMPRESSED_PREVIEW = 0x20008025
_RHINO_SHORT = 0x80000000
_RHINO_END = 0xFFFFFFFF
#: Chunks walked before the properties table, which comes after the
#: comment block in every real file.
_RHINO_CHUNKS_BEFORE = 8


def _rhino_picture(model_path: Path) -> Image.Image | None:
    with open(model_path, "rb") as rhino:
        header = rhino.read(32)
        if not header.startswith(_RHINO_HEADER):
            return None
        try:
            version = int(header[24:32].strip())
        except ValueError:
            return None
        length_format = "<q" if version >= 5 else "<i"
        chunk = struct.Struct("<I" + length_format[1])

        def next_chunk() -> tuple[int, int] | None:
            raw = rhino.read(chunk.size)
            return chunk.unpack(raw) if len(raw) == chunk.size else None

        for _ in range(_RHINO_CHUNKS_BEFORE):
            found = next_chunk()
            if found is None:
                return None
            code, length = found
            if code == _RHINO_PROPERTIES:
                break
            if not code & _RHINO_SHORT:
                rhino.seek(length, io.SEEK_CUR)
        else:
            return None
        table_end = rhino.tell() + length
        while rhino.tell() < table_end:
            found = next_chunk()
            if found is None or found[0] == _RHINO_END:
                return None
            code, length = found
            if code & _RHINO_SHORT:
                continue
            if not 0 <= length <= _MAX_PICTURE_BYTES:
                return None
            if code == _RHINO_COMPRESSED_PREVIEW:
                return _rhino_bitmap(rhino, next_chunk)
            rhino.seek(length, io.SEEK_CUR)
    return None


def _rhino_bitmap(rhino, next_chunk) -> Image.Image | None:
    """The compressed preview: its header as written, then its bits,
    which Pillow reads as a bitmap with no file header. A palette or a
    method other than zlib is in no real file, and is not read."""
    header = rhino.read(40)
    (bits,) = struct.unpack_from("<H", header, 14)
    (plain_size,) = struct.unpack("<I", rhino.read(4))
    rhino.read(4)  # the CRC of the bits, which zlib's own check covers
    if bits < 16 or plain_size > _MAX_PICTURE_BYTES or rhino.read(1) != b"\x01":
        return None
    found = next_chunk()
    if found is None or not 4 <= found[1] <= _MAX_PICTURE_BYTES:
        return None
    plain = zlib.decompressobj().decompress(rhino.read(found[1] - 4), plain_size)
    return _loaded(header + plain)


# --- Marmoset, PreForm and CATIA -------------------------------------------------


def _marmoset_picture(model_path: Path) -> Image.Image | None:
    """The archive's first entry: a name, a type, flags, the stored and
    the plain size, then the data, which flag 1 would mean compressed.
    No real file compresses its picture."""
    head = file_head.read_head(model_path, _HEAD_BYTES)
    name_end = head.find(b"\x00")
    type_end = head.find(b"\x00", name_end + 1)
    if head[:name_end] != b"thumbnail.jpg" or type_end < 0 or len(head) < type_end + 13:
        return None
    flags, stored, _plain = struct.unpack_from("<III", head, type_end + 1)
    if flags & 1 or stored > _MAX_PICTURE_BYTES:
        return None
    return _loaded(file_head.read_at(model_path, type_end + 13, stored))


def _preform_picture(model_path: Path) -> Image.Image | None:
    """The first PNG in the head. Its length is stored nowhere, so its
    chunks are walked to their end and only those bytes read."""
    head = file_head.read_head(model_path, _HEAD_BYTES)
    at = head.find(_PNG_SIGNATURE)
    if at < 0:
        return None
    with open(model_path, "rb") as form:
        form.seek(at + len(_PNG_SIGNATURE))
        while form.tell() - at <= _MAX_PICTURE_BYTES:
            chunk = form.read(8)
            if len(chunk) < 8:
                return None
            length, kind = struct.unpack(">I4s", chunk)
            form.seek(length + 4, io.SEEK_CUR)
            if kind == b"IEND":
                return _loaded(file_head.read_at(model_path, at, form.tell() - at))
    return None


#: How much of a `.catpart`'s end is searched: the JPEG starts 12.8 to
#: 14.8 KB before it in every real file, and is the only one there.
_CATIA_TAIL_BYTES = 1 << 16


def _catia_picture(model_path: Path) -> Image.Image | None:
    size = model_path.stat().st_size
    tail = file_head.read_at(model_path, max(0, size - _CATIA_TAIL_BYTES), _CATIA_TAIL_BYTES)
    at = tail.find(_JPEG_SIGNATURE)
    return _loaded(tail[at:]) if at >= 0 else None


# --- DAZ Studio --------------------------------------------------------------

def _daz_picture(model_path: Path) -> Image.Image | None:
    """The largest picture beside the `.duf` named after it
    (daz_pictures). One that cannot be opened is passed over for one that
    can."""
    best = None
    unopened: list[str] = []
    unread: OSError | None = None
    for name in os.listdir(model_path.parent):
        suffix = daz_pictures.picture_suffix(name, model_path.name)
        if suffix is None:
            continue
        path = model_path.parent / name
        try:
            about = os.lstat(path)
            # Never through a link, which may lead anywhere.
            if not stat.S_ISREG(about.st_mode) or about.st_size > _MAX_PICTURE_BYTES:
                continue
            blob = path.read_bytes()
        except OSError as exc:
            unread = exc
            continue
        try:
            picture = _loaded(blob)
        except Exception:  # noqa: BLE001 - whatever Pillow makes of it, it is no picture
            unopened.append(suffix)
            continue
        if best is None or picture.width * picture.height > best.width * best.height:
            best = picture
    if best is None and unread is not None:
        raise unread
    if best is None and unopened:
        raise PictureBesideUnopened(sorted(unopened))
    return best


class PictureBesideUnopened(Exception):
    """Every picture beside a `.duf` is one that cannot be opened. Says
    which by what follows the model's name in theirs, so that all such
    models are one line in the list of models with no thumbnail."""

    def __init__(self, suffixes: list[str]) -> None:
        one = len(suffixes) == 1
        super().__init__(
            f"a .duf file, and the {' and '.join(suffixes)} {'picture' if one else 'pictures'} beside it "
            "cannot be opened"
        )


READERS = {
    "ztl": _zbrush_picture,
    "zpr": _zbrush_picture,
    "zbp": _zbrush_picture,
    "sldprt": _solidworks_picture,
    "sldasm": _solidworks_picture,
    "ipt": _inventor_picture,
    "f3d": _fusion_picture,
    "123dx": _fusion_picture,
    "3dm": _rhino_picture,
    "mview": _marmoset_picture,
    "form": _preform_picture,
    "catpart": _catia_picture,
    "fcstd": _freecad_picture,
    "duf": _daz_picture,
}
