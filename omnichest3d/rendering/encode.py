"""How a rendered image is turned into stored bytes, and how those bytes
name themselves afterwards.

**Two stores, two formats, and the difference is who reads them.**

- The small thumbnail is a BLOB in `images.thumbnails`, read by nothing
  but this tool's own routes. Its format is therefore free, and WebP is
  the cheapest thing that keeps alpha: measured over 40 real thumbnails
  from the production database, PNG as stored averages **43,482 bytes**
  and WebP q85 **8,951** - 4.9x, for an image nobody can tell apart at
  256 px. At the reference library's 635,230 renderable models that is
  the difference between ~27 GB and ~5.7 GB of database.
- The full-size preview is a real file in the pack's `_img_` folder, and
  it is NOT this tool's alone. It exists so a person can browse the
  share directly - Windows Explorer, a file manager over SMB, whatever
  viewer they already have - and WebP is still not universal there. JPEG
  is. Measured over 25 real 1024 px previews: PNG 472 KB, JPEG q85 **62
  KB**, WebP q85 44 KB. Scaled to the whole target library that is ~39
  GB against ~28 GB - eleven gigabytes apart on a 14.4 TiB share, for an
  artifact whose whole point is that other software opens it. (offering
  the argument as possibly a weak one. It is not; the measurement is why
  accepting it costs nothing.)

**Alpha is kept in the BLOB and flattened in the file.** The renderer
crops to the rendered alpha, so a thumbnail is a silhouette on nothing
and the page colour shows through it. JPEG cannot hold that, so the
preview is composited onto the same neutral the WebUI puts behind every
thumbnail - otherwise the hover panel visibly changes tone the moment
the large version replaces the small one.
"""

from __future__ import annotations

import io
import warnings

from PIL import Image

from omnichest3d.constants import (
    PREVIEW_BACKGROUND,
    PREVIEW_QUALITY,
    THUMBNAIL_QUALITY,
)

#: The most pixels a picture this tool opens may hold. Pillow refuses one
#: of more than twice its `MAX_IMAGE_PIXELS` (DecompressionBombError), and
#: only warns between the two, so the limit is half of this. Set here
#: because every process that opens a picture imports this module - the
#: server and a render worker alike; it was set in execution/covers.py
#: alone, to 200,000,000, which refused only above 400 million pixels, and
#: only where that module was loaded. A 118-megapixel cover is in the
#: library; a 400-megapixel picture, a 48 KB PNG of one-bit pixels, takes
#: 1.6 GB once made RGBA.
MOST_PIXELS = 200_000_000
Image.MAX_IMAGE_PIXELS = MOST_PIXELS // 2
# Between the two a picture is drawn: the warning says nothing to act on.
warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)

#: What a stored image's leading bytes say it is, mapped to the media
#: type the route serves it as. Sniffed rather than assumed because the
#: conversion of already-stored PNGs runs in resumable chunks, so a
#: half-converted table is a state this has to answer correctly - and
#: because a format decision recorded in exactly one place is one that
#: cannot drift from what is actually in the column.
_MEDIA_TYPES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\x0a", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"RIFF", "image/webp"),  # RIFF....WEBP; the four size bytes sit between
)

DEFAULT_MEDIA_TYPE = "image/webp"


def image_media_type(data: bytes | None) -> str:
    """The media type of stored image bytes, from their signature.

    Falls back to the format this tool writes today rather than to
    something generic: a byte string that matches nothing here is not an
    image at all, and `application/octet-stream` would turn a storage
    bug into a silent download prompt instead of a broken image.
    """
    if data:
        for signature, media_type in _MEDIA_TYPES:
            if data.startswith(signature):
                return media_type
    return DEFAULT_MEDIA_TYPE


def thumbnail_bytes(image: Image.Image, quality: int = THUMBNAIL_QUALITY) -> bytes:
    """The database BLOB: WebP, alpha intact."""
    buf = io.BytesIO()
    image.save(buf, format="WEBP", quality=quality)
    return buf.getvalue()


def jpeg_bytes(image: Image.Image, quality: int = PREVIEW_QUALITY) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def flattened(image: Image.Image, background: tuple[int, int, int] = PREVIEW_BACKGROUND) -> Image.Image:
    """RGB, with any transparency composited onto `background` rather
    than dropped.

    Moved here from execution/covers.py when the model previews needed
    the same thing - two copies of "how do we get an alpha image into a
    JPEG" would eventually disagree about the answer, and this one has a
    measurement behind it.

    **A bare .convert("RGB") is the trap this exists to avoid.** It
    discards the alpha channel and leaves whatever was underneath, which
    for a rendered mesh cropped to its own silhouette is solid black -
    a preview that is a black rectangle with a model-shaped hole in it.

    It also silences a warning that really did appear during a real
    5,111-cover pass - "Palette images with Transparency expressed in
    bytes should be converted to RGBA images" - at the source rather
    than by filtering.
    """
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        image = image.convert("RGBA")
        canvas = Image.new("RGB", image.size, background)
        canvas.paste(image, mask=image.split()[-1])
        return canvas
    return image.convert("RGB")
