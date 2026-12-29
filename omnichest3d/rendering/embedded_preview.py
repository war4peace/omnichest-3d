"""The preview a `.skp`, `.c4d`, `.max`, `.lys` or `.lyt` already carries
(architecture.md, "Other formats") - and the thumbnail a
`.blend` carries, read only for one too large to render (see the section
near the end).

Fourteen more formats are drawn the same way, from the picture CAD and sculpting programs
keep inside the file, or DAZ beside it. Their readers live in `saved_pictures.py`, and
`render_embedded_preview` draws what they find.

Unlike every other module in this package, this one never reads a mesh. It cannot: SketchUp,
Cinema 4D, 3ds Max and Lychee Slicer are closed formats whose only readers are the
applications themselves, and no free library reads any of the four. What all four DO carry is
an image the application put there when the file was saved, and that image is not the cheap
route to a thumbnail, it is the only one.

That makes this the same trade `threemf_thumbnail.py` already takes for
3MF's OPC thumbnail, and it borrows that module's contract exactly: an
image, letterboxed onto a transparent square, or a reason.

WHERE EACH FORMAT KEEPS IT, measured on every real file in one library rather than taken from
documentation:

  * `.skp` - a PNG inside the first 64 KB, at byte 1,900-2,300 in all
    but five. **137 of 140.** SketchUp writes a real model preview on a
    plain background: of everything here these are indistinguishable
    from a render. 128x128 typical, 400x221 at best.
  * `.c4d` - a JPEG at byte 45 exactly, present when the file's magic
    starts `QC4D` and absent when it starts `XC4D`. **277 of 340**, and
    53 of those are blank (see below), so 224 usable. 500x340 - the
    largest previews here, and the worst: they are the artist's last
    viewport, grid and gizmo and HUD text included.
  * `.max` - an OLE2 compound file with the image in one of two places,
    and reading only the documented one misses 12% of them. That
    route is `\x05SummaryInformation` property 17, a clipboard metafile
    wrapping a DIB (691 files, 128px wide typical, 512x330 at best).
    The other is a whole OLE stream named `ThumbnailImage` holding a
    bare 64x48 DIB (85 files). **They never both appear**, so reading
    only the documented one costs 85 files - 776 of 901 rather than
    691.
  * `.lys` - one 512x512 PNG near the END of the file, never more than
    one, never another size. **103 of 120** sampled real files. The
    best picture of the four by some distance, and the only one that
    needs no apology: Lychee renders the supported model in grey **on a
    transparent ground**, which is this module's output contract and
    mesh_render's own house style, arrived at independently. Checked
    rather than assumed - 40 of 40 sampled previews are RGBA with a
    fully transparent corner.
  * `.lyt` - Lychee's other scene file, often an autosave kept beside the scene. It starts as
    a `.lys` does and keeps the same picture in the same place: **800 of the 884** in two
    libraries; 79 carry none, and 5 a blank one. Read exactly as a `.lys`.

`.lys` IS THE ODD ONE, and not only because it is a slicer project rather than an authoring
file. The container is undocumented, apparently integrity-checked, and nobody has ever
published a parser for the geometry inside it. But the geometry does not have to be parsed at
all: the file carries a picture. THE PREVIEW IS AT THE BACK OF A `.lys`, not the front, and
that decides how it is read. Measured over the 103 real files that have one, the PNG starts
0.03 to 4.84 MB before the end - median 0.35 MB, p99 2.86 MB - so the reader takes the last 8
MB and searches that. Reading the whole file instead would cost 763 GB across a library of
44,653 such files against 306 GB, and finds nothing extra: every one of the 17 sampled files
with no PNG in that window has none anywhere, each one checked end to end.

Searching is safe HERE in a way it is not for `.c4d` below, and the
difference is the evidence rather than the technique: a `.lys` holds
exactly one PNG and it is always 512x512, so there is no second image
for a scan to find by mistake, and PNG's own CRCs make a decode proof.

TWO WRONG SUCCESSES THIS REFUSES, both found by looking at the output
rather than at the counts, and both worth more than the files they cost
(stl_thumbnail.py: "a wrong success is worse than a failure, not better
- the user sees it"):

  * **The material sphere.** A `.c4d` holds more JPEGs than one: after
    the document preview come 90x90 renders of each material, a chrome
    ball on a checkerboard. Scanning for the first JPEG that decodes
    finds the ball whenever the document preview is missing, and it
    looks exactly like a legitimate thumbnail. Hence byte 45 exactly,
    which is structure rather than search - it cost three files and
    bought certainty on 340.
  * **The black frame.** 53 of 340 `.c4d` previews and 36 of 901
    `.max` previews are a single flat colour, almost always pure black:
    the file was saved with the viewport showing nothing. A black tile in the grid reads as a
    broken render, and it also displaces the pack cover the card would
    otherwise borrow, so an image with exactly one colour in it is
    refused rather than stored. It has never fired on a `.lys`: of 206
    real Lychee previews extracted, none is one colour and the emptiest
    still carries the model across 2.4% of its pixels. It would fire on
    a Lychee preview that is entirely transparent, which is right - the
    alpha flattens to black, and an empty render is an empty render.

WHAT IT COSTS. Effectively nothing, which is why these formats have a
`config.RENDER_SIZE_WEIGHTS` entry a hundredth the size of an STL's:
the geometry is never touched, so the work is bounded by the preview,
not by the file. The worst case measured is a 1.4 GB `.max`, whose
preview cost 6.5 MB of peak RSS over the interpreter's own and 0.2 s.

WHAT THIS DOES NOT FIX. A `.c4d` or `.max` preview is a screenshot of
somebody's viewport - lit however the scene was lit, framed however the
artist left it, and carrying interface furniture no render of ours
would have. Beside a grid of neutral grey renders they look like what
they are. `.skp` and `.lys` are the exceptions and look like the rest.
"""

from __future__ import annotations

import gzip
import io
import struct
from compression import zstd
from pathlib import Path

import olefile
from PIL import Image

from omnichest3d import content_kinds, file_head
from omnichest3d.rendering.file_kind import sniff
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception
from omnichest3d.rendering.saved_pictures import PictureBesideUnopened
from omnichest3d.rendering.saved_pictures import READERS as _SAVED_PICTURE_READERS

#: How far into a `.skp` or a `.c4d` the signature is looked for. A
#: `.max` needs none of this: it is an OLE2 container and olefile finds
#: its own way around. Generous against the 2.3 KB where a `.skp`'s PNG
#: actually starts, because the cost of being wrong is a lost thumbnail
#: and the cost of the bytes is nothing.
_HEAD_BYTES = 1 << 16

#: The window handed to the decoder once a signature is found. No
#: preview measured here exceeds 300 KB; this is the bound that keeps a
#: corrupt length field from pulling a gigabyte into memory.
_IMAGE_BYTES = 8 << 20

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"

#: How much of the tail of a `.lys` is searched. The preview is 4.84 MB
#: from the end in the worst of 103 real files and 0.35 MB in the
#: median; a file shorter than this is read whole, which most are.
_TAIL_BYTES = 8 << 20

#: A `.c4d`'s document preview begins here, immediately after the
#: fixed header, or it is not there at all. See the module docstring
#: for what scanning finds instead.
_C4D_PREVIEW_OFFSET = 45

#: BITMAPINFOHEADER: size, width, height, planes, bit count. A 40-byte
#: size is the signature, and the rest is what makes it a real one
#: rather than four bytes that happen to read as 40.
_DIB_HEADER = struct.Struct("<IiiHH")
_DIB_HEADER_SIZE = 40
_DIB_MAX_EDGE = 8192
_DIB_BIT_COUNTS = frozenset({1, 4, 8, 16, 24, 32})


def no_preview_detail(suffix: str) -> str:
    """What a file with no preview is, beside "no embedded preview": only
    its kind, as "a .lys file". That it can be read no other way goes
    without saying, and saying it made every such row of the list of
    models with no thumbnail the same sentence. A .duf's preview is a
    picture beside it, named after it, so its words say that is missing.
    Schema 86 gave the failures recorded before it these words."""
    ext = suffix.lower()
    if ext == ".duf":
        return f"a {ext} file, with no picture named after it beside it"
    return f"a {ext} file"


def render_embedded_preview(
    model_path: Path, size: int, orientation: str | None = None
) -> RenderResult:
    # `orientation` is accepted and ignored, so every renderer in
    # execution/thumbnailing._RENDERERS shares one signature. These
    # formats show a picture their program saved, not a mesh this tool
    # draws, so there is nothing to rotate - and an admin is never
    # offered the 3D controls for them (they have no mesh route).
    del orientation
    foreign = _not_a_model(model_path)
    if foreign is not None:
        return foreign

    reader = _READERS[model_path.suffix.lower().lstrip(".")]
    try:
        image = reader(model_path)
    except PictureBesideUnopened as e:
        return RenderResult.skipped(SkipReason.UNREADABLE, str(e))
    except Exception as e:  # noqa: BLE001 - one bad file must not stop a library-wide pass
        return RenderResult.skipped(SkipReason.UNREADABLE, describe_exception(e))

    if image is None:
        return RenderResult.skipped(SkipReason.NO_PREVIEW, no_preview_detail(model_path.suffix))
    if _is_one_colour(image):
        return RenderResult.skipped(
            SkipReason.NO_PREVIEW,
            "the preview in the file is a single flat color, which is what "
            "an empty viewport saves as",
        )
    return RenderResult.rendered(fit_square(image, size))


def fit_square(image: Image.Image, size: int) -> Image.Image:
    """The image centred on a transparent square, so callers get the
    same square-RGBA contract whatever produced it.

    **Shrunk to fit, never blown up to fit, and the square shrinks with
    it** - the square is the longest edge, or `size`, whichever is
    smaller. Both halves of that matter and the second one is why this
    function exists: renderers are asked for PREVIEW_SIZE_PX (1024) and
    an embedded preview is 64 to 500 px, so pinning the canvas at the
    requested size leaves the picture as a small island in a large
    transparent field - and execution/thumbnailing.py then resizes that
    whole field to 256, which shrinks the island again. Measured on the
    3MF thumbnails already in one library, that is a 240x180 plate
    render occupying 66x50 pixels of its own 256x256 tile.
    """
    fitted = image.convert("RGBA")
    side = min(size, max(fitted.width, fitted.height))
    fitted.thumbnail((side, side), Image.LANCZOS)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(fitted, ((side - fitted.width) // 2, (side - fitted.height) // 2), fitted)
    return canvas


def _skp_preview(model_path: Path) -> Image.Image | None:
    """The first PNG in the head, which is the one SketchUp wrote.

    Deliberately the FIRST and not the largest: 89 of 137 real files
    carry a second PNG further in, and where the two differ the extra
    ones are 64x40 component icons. Every file measured has the model
    preview first.
    """
    return _decode_at(model_path, _head(model_path).find(_PNG_SIGNATURE))


def _lys_preview(model_path: Path) -> Image.Image | None:
    """The one PNG in a Lychee Slicer project, which lives near the end
    of the file rather than the start - see the module docstring for
    what that costs and why searching for it is safe here."""
    size = model_path.stat().st_size
    tail = file_head.read_at(model_path, max(0, size - _TAIL_BYTES), _TAIL_BYTES)
    at = tail.find(_PNG_SIGNATURE)
    if at < 0:
        return None
    return _loaded(Image.open(io.BytesIO(tail[at:])))


def _c4d_preview(model_path: Path) -> Image.Image | None:
    """The JPEG at byte 45, or nothing. See the module docstring for
    what a search would find instead."""
    head = _head(model_path)
    if not head[_C4D_PREVIEW_OFFSET:].startswith(_JPEG_SIGNATURE):
        return None
    return _decode_at(model_path, _C4D_PREVIEW_OFFSET)


def _max_preview(model_path: Path) -> Image.Image | None:
    """Either of the two places 3ds Max puts a DIB, preferring the
    bigger when a file has both - which none of the 901 measured did,
    but the whole point of reading both is not knowing that in advance.
    """
    if not olefile.isOleFile(str(model_path)):
        return None
    with olefile.OleFileIO(str(model_path)) as ole:
        streams = {"/".join(entry) for entry in ole.listdir()}
        candidates = []
        if "ThumbnailImage" in streams:
            candidates.append(ole.openstream("ThumbnailImage").read())
        if "\x05SummaryInformation" in streams:
            packed = ole.getproperties("\x05SummaryInformation").get(17)
            if isinstance(packed, bytes):
                candidates.append(packed)
        found = [image for image in map(_first_dib, candidates) if image is not None]
    return max(found, key=lambda image: image.width * image.height, default=None)


def _first_dib(blob: bytes) -> Image.Image | None:
    """The first device-independent bitmap in a blob, which Pillow reads
    as its own "DIB" format with no BMP file header bolted on.

    A search rather than a walk, and that is a decision: the property
    holds a Windows metafile whose records would have to be walked to
    reach the `StretchDIBits` the bitmap is an argument to, which is
    ~80 lines of code for a format nobody has written to in a decade.
    The header is validated instead of trusted, so a false match cannot
    reach the decoder - a bogus width is how a four-byte coincidence
    turns into a gigabyte allocation.
    """
    at = 0
    while (at := blob.find(b"\x28\x00\x00\x00", at)) >= 0:
        if _is_dib_header(blob, at):
            try:
                return _loaded(Image.open(io.BytesIO(blob[at:])))
            except Exception:  # noqa: BLE001 - the next candidate still gets its turn
                pass
        at += 1
    return None


def _is_dib_header(blob: bytes, at: int) -> bool:
    if len(blob) - at < _DIB_HEADER_SIZE:
        return False
    size, width, height, planes, bits = _DIB_HEADER.unpack_from(blob, at)
    return (
        size == _DIB_HEADER_SIZE
        and 0 < width <= _DIB_MAX_EDGE
        # A negative height is a legal top-down bitmap.
        and 0 < abs(height) <= _DIB_MAX_EDGE
        and planes == 1
        and bits in _DIB_BIT_COUNTS
    )


def _head(model_path: Path) -> bytes:
    return file_head.read_head(model_path, _HEAD_BYTES)


def _decode_at(model_path: Path, offset: int) -> Image.Image | None:
    if offset < 0:
        return None
    blob = file_head.read_at(model_path, offset, _IMAGE_BYTES)
    return _loaded(Image.open(io.BytesIO(blob)))


def _loaded(image: Image.Image) -> Image.Image:
    """Pillow decodes lazily, and a decode that fails after this
    function returns fails outside the caller's try."""
    image.load()
    return image


def _is_one_colour(image: Image.Image) -> bool:
    """One distinct colour in the whole picture - the black frame in the
    module docstring.

    Deliberately exact rather than a variance threshold. Every one of
    the 53 real cases has a standard deviation of exactly 0.00 and one
    colour in it, so nothing is bought by guessing where "nearly flat"
    begins, and a real model photographed against a plain background is
    not something to throw away over a low number.
    """
    extrema = image.convert("RGB").getextrema()
    return all(low == high for low, high in extrema)


def _not_a_model(model_path: Path) -> RenderResult | None:
    """A RenderResult naming what the file really is, or None when the
    leading bytes give no evidence it is anything but what it claims.

    Conclusive signatures only, and every signature that reaches this is
    conclusive by construction: all three formats have magic of their
    own at byte 0, so nothing here has an STL's free-form header to
    stumble over. The real catch is `._Name.max`, the AppleDouble fork
    macOS leaves beside the file - two of them in one library.
    """
    kind = sniff(model_path, conclusive_only=True)
    # A zip under a format that may be one, as the rule that renames reads
    # it: an older Lychee `.lys`.
    if kind is None or (kind == "ZIP archive" and content_kinds.may_be_a_zip(content_kinds.ext_of(model_path.name))):
        return None
    return RenderResult.skipped(
        SkipReason.NOT_A_MODEL, f"{kind} with a {model_path.suffix.lower()} extension"
    )


# --- the thumbnail a Blender file carries --------------------------------
#
# For the one case where the mesh route cannot run: a `.blend` over the
# render limit (execution/thumbnailing. _refused_or_its_picture). Blender
# saves a thumbnail of the scene in a `TEST` block right after the file
# header when it writes a file, and 129 of the 131 large `.blend` files
# measured carry one (one is zstd-compressed, one has none).
#
# The file is a header and a run of blocks, each a code, a length, an
# old pointer, an SDNA index and a count; the thumbnail is two ints -
# width and height - and then that many RGBA pixels, bottom row first.
# Only the blocks before it are read, so a 4 GB file costs a few hundred
# kilobytes, and a compressed one - gzip before Blender 3.0, zstd since -
# is decompressed only that far.

#: The TEST block comes second in every file measured, after REND. A
#: bound, so a file with no thumbnail stops at its first real data
#: rather than walking gigabytes of blocks looking for one.
_BLEND_BLOCKS_SEARCHED = 64


def _open_blend(model_path: Path):
    """The file's bytes, decompressed if Blender compressed it."""
    magic = file_head.read_head(model_path, 4)
    if magic[:2] == b"\x1f\x8b":
        return gzip.open(model_path, "rb")
    if magic == b"\x28\xb5\x2f\xfd":
        return zstd.open(model_path, "rb")
    return open(model_path, "rb")


def _blend_thumbnail(model_path: Path) -> Image.Image | None:
    """The thumbnail Blender saved, or None when there is none - or when
    the header is not one this reads (Blender 5.0's longer one, with
    64-bit block lengths, is not; no file in the library has it yet)."""
    with _open_blend(model_path) as blend:
        header = blend.read(12)
        if not header.startswith(b"BLENDER"):
            return None
        pointer = {b"_": 4, b"-": 8}.get(header[7:8])
        order = {b"v": "<", b"V": ">"}.get(header[8:9])
        if pointer is None or order is None:
            return None
        head_size = 16 + pointer
        for _ in range(_BLEND_BLOCKS_SEARCHED):
            head = blend.read(head_size)
            if len(head) < head_size:
                return None
            code = head[:4]
            (length,) = struct.unpack(order + "i", head[4:8])
            if code == b"TEST":
                width, height = struct.unpack(order + "ii", blend.read(8))
                if width <= 0 or height <= 0 or width * height * 4 > length - 8:
                    return None
                pixels = blend.read(width * height * 4)
                if len(pixels) < width * height * 4:
                    return None
                return Image.frombytes("RGBA", (width, height), pixels).transpose(
                    Image.Transpose.FLIP_TOP_BOTTOM
                )
            if code in (b"DNA1", b"ENDB") or length < 0:
                return None
            blend.seek(length, io.SEEK_CUR)
    return None


def render_blend_picture_only(model_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """The thumbnail a `.blend` carries, and never its mesh - for one too
    large for this machine to render. `orientation` is refused by the
    caller: a turn needs the mesh."""
    del orientation
    try:
        image = _blend_thumbnail(model_path)
    except Exception as e:  # noqa: BLE001 - one bad file must not stop a library-wide pass
        return RenderResult.skipped(
            SkipReason.NO_PREVIEW, f"the thumbnail in the file could not be read ({describe_exception(e)})"
        )
    if image is None:
        return RenderResult.skipped(SkipReason.NO_PREVIEW, "no thumbnail saved in the file")
    if _is_one_colour(image):
        return RenderResult.skipped(
            SkipReason.NO_PREVIEW, "the thumbnail in the file is a single flat color"
        )
    return RenderResult.rendered(fit_square(image, size))


_READERS = {
    "skp": _skp_preview,
    "c4d": _c4d_preview,
    "max": _max_preview,
    "lys": _lys_preview,
    "lyt": _lys_preview,
    **_SAVED_PICTURE_READERS,
}
