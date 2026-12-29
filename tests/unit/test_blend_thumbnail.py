"""The thumbnail a `.blend` carries, for one too large to render
(rendering/embedded_preview.render_blend_picture_only, asked).

The files here are built block by block the way Blender writes them: a
12-byte header, then blocks of code, length, old pointer, SDNA index and
count - REND first, then TEST holding the thumbnail, bottom row first.
Measured on the real thing: 128 of one library's 131 `.blend` files over
this machine's render limit come out with a picture.
"""

import gzip
import struct
from compression import zstd

from PIL import Image

from omnichest3d.rendering.embedded_preview import render_blend_picture_only
from omnichest3d.rendering.result import SkipReason


def _block(code: bytes, payload: bytes) -> bytes:
    # code, length, 8-byte old pointer, SDNA index, count - little-endian, 64-bit
    return code + struct.pack("<iQii", len(payload), 0x1234, 0, 1) + payload


def _blend(pixels_top_row_first=None, *, width=2, height=2, header=b"BLENDER-v280") -> bytes:
    blocks = [_block(b"REND", b"\0" * 32)]
    if pixels_top_row_first is not None:
        rows = [pixels_top_row_first[i * width : (i + 1) * width] for i in range(height)]
        stored = b"".join(bytes(px) for row in reversed(rows) for px in row)  # bottom row first
        blocks.append(_block(b"TEST", struct.pack("<ii", width, height) + stored))
    blocks += [_block(b"GLOB", b"\0" * 64), _block(b"DNA1", b"\0" * 16), b"ENDB"]
    return header + b"".join(blocks)


RED, BLUE = (255, 0, 0, 255), (0, 0, 255, 255)
TOP_RED = [RED, RED, BLUE, BLUE]  # red row on top, blue row below


def test_the_saved_thumbnail_comes_out_the_right_way_up(tmp_path):
    path = tmp_path / "hero.blend"
    path.write_bytes(_blend(TOP_RED))

    result = render_blend_picture_only(path, 64)

    assert result.ok
    image = result.image.convert("RGBA")
    # Letterboxed onto the square like every other saved picture; the
    # red row is still on top.
    top = image.getpixel((image.width // 2, image.height // 4))
    bottom = image.getpixel((image.width // 2, 3 * image.height // 4))
    assert top[:3] == (255, 0, 0) and bottom[:3] == (0, 0, 255)


def test_a_compressed_blend_is_read_as_far_as_its_thumbnail(tmp_path):
    """gzip before Blender 3.0, zstd since - one of the 131 real files is."""
    for name, pack in (("old.blend", gzip.compress), ("new.blend", zstd.compress)):
        path = tmp_path / name
        path.write_bytes(pack(_blend(TOP_RED)))

        assert render_blend_picture_only(path, 64).ok, name


def test_no_thumbnail_is_said(tmp_path):
    path = tmp_path / "plain.blend"
    path.write_bytes(_blend(None))

    result = render_blend_picture_only(path, 64)

    assert (result.reason, result.detail) == (SkipReason.NO_PREVIEW, "no thumbnail saved in the file")


def test_a_flat_thumbnail_is_no_thumbnail(tmp_path):
    """Two of the 131 real ones: an empty viewport saves as one colour."""
    path = tmp_path / "empty.blend"
    path.write_bytes(_blend([BLUE] * 4))

    result = render_blend_picture_only(path, 64)

    assert result.reason is SkipReason.NO_PREVIEW
    assert "single flat color" in result.detail


def test_a_header_this_does_not_read_is_no_thumbnail_rather_than_a_guess(tmp_path):
    """Blender 5.0's header is longer, with 64-bit block lengths."""
    path = tmp_path / "future.blend"
    path.write_bytes(_blend(TOP_RED, header=b"BLENDER17-01v0500"))

    assert render_blend_picture_only(path, 64).reason is SkipReason.NO_PREVIEW


def test_something_that_is_not_a_blend_is_no_thumbnail(tmp_path):
    path = tmp_path / "picture.blend"
    Image.new("RGB", (4, 4)).save(path, format="PNG")

    assert render_blend_picture_only(path, 64).reason is SkipReason.NO_PREVIEW
