"""Names what a file on disk ACTUALLY is, from its leading bytes.

A loader exception cannot tell "this is a PNG someone renamed to .stl"
from "this is a real STL and it is broken", and that is precisely the
distinction a human needs: of the 1,480 models the first backfill could
not render, 1,153 were macOS AppleDouble forks and 323 were PNG images
carrying a .stl suffix - both of which are *not models* and neither of
which is a defect in this tool - against 4 that genuinely failed to
render. Without the sniff, all 1,480 read as failures.

Deliberately small: only signatures actually observed in the real
library plus the obvious neighbours. This is not a general-purpose
libmagic and should not grow into one - a format not listed here simply
returns None, which the callers correctly treat as "no evidence it is
something else", i.e. a broken file of the format its extension claims.

**Widened to video, and the remit restated because of it.** One vendor
serves an animated preview as an MP4 named `.gif`, and the intake path
has to tell a still from a clip to route it: an image is downsampled by
Pillow, a clip has a poster decoded out of it, and sending either down
the other path produces no picture at all. So the question this module
answers is now "which of the kinds this tool HANDLES is this" - models,
images, documents, archives and now video - rather than "is this an
image wearing a model's name". It is still not "what is this file", and
a format nothing here processes still belongs nowhere near this list.

**Signatures carry an OFFSET, because video does not put its at the
front.** An MP4's `ftyp` sits at byte 4, behind a length word, and the
RIFF family (AVI, WebP) identifies itself at byte 8 behind `RIFF` and a
size - `RIFF` alone cannot tell an AVI from a WebP from a WAV, so the
offset-8 word is the signature and the prefix is not. Everything that
was here before carries offset 0 and is unchanged.

Binary STL has no magic at all (80 free-form header bytes), so absence
of a foreign signature is the only evidence we can have that a .stl is
really an STL. ASCII STL does start with "solid", but so do some binary
files whose header text says so, which is why that is not used as proof
of anything here.

CONCLUSIVE vs. MERELY SUGGESTIVE. Those 80 header bytes are usually the
exporter's name, so a two-byte signature can occur there by accident -
an STL headed "BMW chassis" starts with BMP's entire signature. A
signature of three bytes or more cannot plausibly be an accident. The
distinction matters because callers use the sniff for two different
jobs: EXPLAINING a parse that already failed on its own (any signature
will do - the failure is independent evidence) and OVERRULING a parse
that succeeded (only a conclusive signature may, or a real model gets
thrown away over its exporter's name).
"""

from __future__ import annotations

from pathlib import Path

from omnichest3d import file_head

#: (offset, signature, name). Ordered most specific first, so a general
#: signature never shadows a narrower one sharing its bytes: the
#: QuickTime brand is checked before the `ftyp` that every ISO-media file
#: carries, and the RIFF family's offset-8 word before nothing at all -
#: `RIFF` on its own is deliberately absent, because it cannot tell an
#: AVI from a WebP from a WAV and a signature that names the wrong format
#: is worse than none.
_SIGNATURES: tuple[tuple[int, bytes, str], ...] = (
    (0, b"\x89PNG\r\n\x1a\x0a", "PNG image"),
    (0, b"0&\xb2u\x8ef\xcf\x11", "ASF video"),
    (0, b"7z\xbc\xaf\x27\x1c", "7z archive"),
    (0, b"Rar!\x1a\x07", "RAR archive"),
    (0, b"\x00\x05\x16\x07", "macOS metadata (AppleDouble)"),
    (8, b"qt  ", "QuickTime video"),
    (8, b"WEBP", "WebP image"),
    (8, b"AVI ", "AVI video"),
    (0, b"\x1aE\xdf\xa3", "Matroska or WebM video"),
    (0, b"\x00\x00\x01\xba", "MPEG program stream"),
    (0, b"\x00\x00\x01\xb3", "MPEG video"),
    (4, b"ftyp", "MP4 video"),
    (0, b"%PDF", "PDF document"),
    (0, b"8BPS", "Photoshop document"),
    (0, b"GIF8", "GIF image"),
    (0, b"PK\x03\x04", "ZIP archive"),
    (0, b"\xff\xd8\xff", "JPEG image"),
    (0, b"\x1f\x8b", "gzip archive"),
    (0, b"BM", "BMP image"),
)

#: How far in a signature can reach, so `sniff` reads once and reads
#: enough. Driven off the table rather than written down, or the day
#: somebody adds a signature further in is the day sniff silently stops
#: matching it.
_MAX_SIGNATURE = max(offset + len(sig) for offset, sig, _ in _SIGNATURES)

#: The kinds that are moving pictures. Named as a set rather than
#: inferred from "video" being in the string, because
#: `discovery/scanner.py` routes a file on this answer and a substring
#: test is not a decision anybody made.
VIDEO_KINDS = frozenset(
    {
        "MP4 video",
        "QuickTime video",
        "Matroska or WebM video",
        "AVI video",
        "ASF video",
        "MPEG program stream",
        "MPEG video",
    }
)

#: The kinds that are still pictures - the same rule, the other side.
IMAGE_KINDS = frozenset({"PNG image", "JPEG image", "GIF image", "BMP image", "WebP image"})

#: The extensions worth opening a file to check, for a caller deciding
#: whether it holds a still or a clip.
#:
#: **Not every media extension, and that is a cost decision**. Every
#: other extension in `constants.COVER_IMAGE_EXTS` and
#: `constants.VIDEO_SIDECAR_EXTS` names one side of that line
#: unambiguously, so reading one would be a round trip for an answer
#: already in hand. `gif` is the exception twice over: it is a real image
#: format, and it is also what one vendor calls the MP4 it serves as an
#: animated preview.
#:
#: Its one caller is execution/covers.py, asking of a file already inside
#: a pack - one reconcile adopted, since a run renames every sidecar it
#: copies to its true suffix. The size of the set is what keeps that
#: cheap: one library holds 153 `.gif` files against 120,062 `.jpg`, so a
#: full reconcile opens 153 files rather than 122,000.
#: discovery/scanner.py used it too until a second vendor was caught
#: serving an MP4 as `.jpg`; the download folder is a batch, not a
#: library, so it now reads every picture beside an archive. One line to
#: extend here when a lying file turns up inside an adopted pack.
AMBIGUOUS_EXTS = frozenset({"gif"})

# See the module docstring: three bytes or more cannot land in an STL's
# free-form header by accident; two can.
_CONCLUSIVE_LENGTH = 3

# The extension a file of this kind DESERVES, for the callers that rename a
# media sidecar on its way into a pack (execution/runner.py). The
# wrong-extension rule keeps a table of its own, archives in it, by kinds
# of file (content_kinds._SNIFFED). A kind absent from here is never
# renamed by those callers, and each absence is a decision:
#
# * **BMP is missing on purpose.** "BM" is two bytes, and the module
#   docstring's own example is an STL headed "BMW chassis" - a rename
#   driven off that would destroy a real model's name. Nothing below
#   _CONCLUSIVE_LENGTH may ever appear here. gzip ("\x1f\x8b") is out
#   for the same reason and would be out anyway as an archive.
# * **Archives are missing on purpose too** (7z/RAR/ZIP/gzip). A ZIP
#   sitting in the library wearing a .stl suffix is a different and
#   larger problem - renaming it to .zip makes the name honest and
#   leaves the models inside it still unreachable. Those want
#   re-processing, so they are reported and left alone.
# * **AppleDouble is missing on purpose.** macos_metadata.py already
#   recognises and excludes those; giving them an extension would
#   promote junk into a file worth keeping.
#
# * **"Matroska or WebM video" is missing on purpose**, and it is the
#   one entry whose absence is about the NAME rather than the risk. The
#   EBML signature is conclusive and identical for both, and the two
#   deserve different extensions: `webm` is in
#   `constants.BROWSER_PLAYABLE_VIDEO_EXTS` and `mkv` is not, so guessing
#   `.mkv` for a WebM would cost it playback in the browser. Telling them
#   apart means parsing the DocType element, which is a real parser and
#   not a signature. Recognised - which is all the intake path needs, since
#   it only has to know this is a clip - and never renamed.
#
# Images, documents and video: a vendor that names an MP4 `.gif` is exactly
# the case this map exists to make honest, and `execution/runner.py` uses
# it to give a sidecar its real extension on the way into a pack - which is
# what keeps every downstream check able to go on trusting an extension.
_TRUE_SUFFIXES: dict[str, str] = {
    "PNG image": ".png",
    "JPEG image": ".jpg",
    "GIF image": ".gif",
    "WebP image": ".webp",
    "PDF document": ".pdf",
    "Photoshop document": ".psd",
    "MP4 video": ".mp4",
    "QuickTime video": ".mov",
    "AVI video": ".avi",
    "ASF video": ".wmv",
    "MPEG program stream": ".mpg",
    "MPEG video": ".mpg",
}


def sniff(path: Path, conclusive_only: bool = False) -> str | None:
    """A human-readable format name, or None when the leading bytes match
    nothing known. Never raises - an unreadable file is itself "no
    evidence", and the caller already has a real exception to report."""
    try:
        head = file_head.read_head(path, _MAX_SIGNATURE)
    except OSError:
        return None
    return sniff_bytes(head, conclusive_only)


def sniff_bytes(head: bytes, conclusive_only: bool = False) -> str | None:
    """sniff() against bytes already in hand."""
    return next(
        (
            name
            for offset, sig, name in _SIGNATURES
            if head[offset : offset + len(sig)] == sig
            and not (conclusive_only and len(sig) < _CONCLUSIVE_LENGTH)
        ),
        None,
    )


def true_suffix(kind: str | None) -> str | None:
    """The extension a file of this kind should carry, or None when this
    module declines to rename it.

    Separate from `sniff` and taking its ANSWER rather than a path,
    because the two questions have different stakes. Sniffing explains a
    parse that already failed - being wrong there costs a misleading
    sentence in a log. Renaming rewrites a filename in a library, where
    being wrong costs a model its name. So the set that can be renamed
    is a deliberate subset of the set that can be recognised; see
    _TRUE_SUFFIXES for what is left out and why.
    """
    return _TRUE_SUFFIXES.get(kind) if kind is not None else None


def is_conclusive(kind: str) -> bool:
    """Whether this kind's signature is long enough to overrule a
    filename. Every kind in _TRUE_SUFFIXES already is - this exists so a
    test can assert that rather than trust it."""
    return any(name == kind and len(sig) >= _CONCLUSIVE_LENGTH for _offset, sig, name in _SIGNATURES)
