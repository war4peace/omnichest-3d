"""Leading-bytes sniffing.

The signatures here are not decorative: 1,153 of the first backfill's
1,480 blank models were AppleDouble forks and 323 were PNG images
wearing a .stl suffix. Naming those correctly is what separates 1,476
files that were never models from the 4 that genuinely failed.
"""

import pytest

from omnichest3d.rendering.file_kind import sniff, sniff_bytes


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "PNG image"),
        (b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X", "macOS metadata (AppleDouble)"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "JPEG image"),
        (b"8BPS\x00\x01\x00\x00", "Photoshop document"),
        (b"PK\x03\x04\x14\x00\x00\x00", "ZIP archive"),
        (b"%PDF-1.7", "PDF document"),
        (b"Rar!\x1a\x07\x00", "RAR archive"),
        (b"7z\xbc\xaf\x27\x1c\x00\x04", "7z archive"),
        (b"\x1f\x8b\x08\x00", "gzip archive"),
        (b"GIF89a", "GIF image"),
        (b"BM\x36\x00", "BMP image"),
    ],
)
def test_known_formats_are_named(head, expected):
    assert sniff_bytes(head) == expected


def test_a_binary_stl_header_is_not_mistaken_for_anything():
    """Binary STL's first 80 bytes are free-form text, so the sniff must
    stay quiet rather than guess - "no evidence" is the answer that lets
    the caller report the real parse error instead."""
    assert sniff_bytes(b"Exported by Blender".ljust(80, b"\x00")) is None


def test_an_ascii_stl_is_not_claimed_either():
    assert sniff_bytes(b"solid teapot\n facet normal 0 0 1") is None


def test_an_empty_file_matches_nothing():
    assert sniff_bytes(b"") is None


def test_sniffing_a_real_file(tmp_path):
    path = tmp_path / "._Dragon.stl"
    path.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + b"\x00" * 4000)

    assert sniff(path) == "macOS metadata (AppleDouble)"


def test_an_unreadable_path_is_no_evidence_rather_than_an_error(tmp_path):
    """The caller is already holding a real exception to report; a
    second one raised from the sniff would replace a useful message with
    a useless one."""
    assert sniff(tmp_path / "does_not_exist.stl") is None


def test_a_two_byte_signature_is_suggestive_but_not_conclusive():
    """An STL's 80 header bytes are free-form and usually the exporter's
    name, so two bytes can land there by accident - "BMW chassis" opens
    with BMP's whole signature. Enough to explain a load that already
    failed; not enough to overrule one that succeeded."""
    assert sniff_bytes(b"BMW chassis v2") == "BMP image"
    assert sniff_bytes(b"BMW chassis v2", conclusive_only=True) is None


def test_three_bytes_or_more_is_conclusive():
    for head in (b"\xff\xd8\xff\xe0", b"\x89PNG\r\n\x1a\n", b"\x00\x05\x16\x07", b"8BPS", b"%PDF-1.7"):
        assert sniff_bytes(head, conclusive_only=True) == sniff_bytes(head), head


def test_gzip_is_the_other_two_byte_signature():
    assert sniff_bytes(b"\x1f\x8b\x08\x00") == "gzip archive"
    assert sniff_bytes(b"\x1f\x8b\x08\x00", conclusive_only=True) is None


# --- video, and the offsets it needed ---
#
# Widening this module to video is what lets discovery/scanner.py tell a
# still from a clip by reading it rather than by trusting its name. The
# case that forced it: a vendor serves an MP4 named `.gif`, which Pillow
# cannot open, so routed as an image it produced no picture anywhere.


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        # The real first bytes of such a file.
        (b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41", "MP4 video"),
        (b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00", "QuickTime video"),
        (b"RIFF\x24\x08\x00\x00AVI LIST", "AVI video"),
        (b"RIFF\x24\x08\x00\x00WEBPVP8 ", "WebP image"),
        (b"\x1aE\xdf\xa3\x01\x00\x00\x00", "Matroska or WebM video"),
        (b"\x00\x00\x01\xba\x44\x00\x04\x00", "MPEG program stream"),
        (b"\x00\x00\x01\xb3\x16\x01\x20\x13", "MPEG video"),
        (b"0&\xb2u\x8ef\xcf\x11\xa6\xd9\x00\xaa", "ASF video"),
    ],
)
def test_video_and_riff_signatures(head, expected):
    assert sniff_bytes(head) == expected
    assert sniff_bytes(head, conclusive_only=True) == expected


def test_a_signature_behind_the_front_of_the_file_is_still_found():
    """`ftyp` sits at byte 4, behind a length word that differs between
    files - so a prefix match cannot see it, which is why signatures
    carry an offset at all. The four bytes in front are deliberately
    different in these two."""
    assert sniff_bytes(b"\x00\x00\x00\x20ftypmp42") == "MP4 video"
    assert sniff_bytes(b"\x00\x00\x00\x18ftypmp42") == "MP4 video"


def test_riff_alone_names_nothing():
    """`RIFF` cannot tell an AVI from a WebP from a WAV, so the offset-8
    word is the signature and the prefix is not. A WAV is not a format
    this tool handles, and answering "AVI video" for one would be worse
    than answering nothing."""
    assert sniff_bytes(b"RIFF\x24\x08\x00\x00WAVEfmt ") is None
    assert sniff_bytes(b"RIFF\x24\x08\x00\x00") is None


def test_a_head_too_short_for_an_offset_signature_does_not_match():
    """The slice a short read produces is shorter than the signature, so
    it compares unequal rather than raising or matching by accident."""
    assert sniff_bytes(b"\x00\x00\x00\x20fty") is None
    assert sniff_bytes(b"") is None


def test_the_kind_sets_partition_every_picture_signature():
    """VIDEO_KINDS and IMAGE_KINDS are what discovery/scanner.py routes
    on, so a signature in neither is a file the pairing would silently
    treat by its extension alone. Everything this module calls an image
    or a video has to be in exactly one of them."""
    from omnichest3d.rendering.file_kind import _SIGNATURES, IMAGE_KINDS, VIDEO_KINDS

    pictures = {name for _o, _s, name in _SIGNATURES if "image" in name or "video" in name or "MPEG" in name}
    assert pictures == IMAGE_KINDS | VIDEO_KINDS
    assert not (IMAGE_KINDS & VIDEO_KINDS)


def test_every_video_kind_that_can_be_renamed_names_one_extension():
    """A kind in _TRUE_SUFFIXES is one execution/runner.py will rename a
    sidecar to on the way into a pack. "Matroska or WebM video" is
    deliberately absent: the signature is identical for both and only
    `webm` is browser-playable, so guessing would cost a file its
    playback."""
    from omnichest3d.rendering.file_kind import _TRUE_SUFFIXES, VIDEO_KINDS

    assert "Matroska or WebM video" not in _TRUE_SUFFIXES
    for kind in VIDEO_KINDS - {"Matroska or WebM video"}:
        assert _TRUE_SUFFIXES[kind].startswith("."), kind
