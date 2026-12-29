"""What an Anycubic `.pwmx` says about itself: the plate render, the
machine, the exposure, and what the resin cost.

The resin half of the print files. Same job as `gcode_metadata.py` and
the same `PrintJobMetadata` out, on a container that could not be less
alike: a `.gcode` is text that describes a process, a `.pwmx` is a
binary archive of rasterised layer bitmaps with a header bolted to the
front.

THE CONTAINER, measured against all 263 real files.

    0    b"ANYCUBIC" + four zero bytes
    12   uint32 version          - 516 in every real file
    16   uint32 area count       - 8, or 11 when ChituBox wrote it
    20   uint32 offset x count   - absolute, one per section

Each section begins with a 12-byte NUL-padded tag and a uint32 length,
and the sections are found through that table and never by walking: two
of the eight entries point at raw layer data with no tag at all, and one
of those two has a "length" of 0xFFFFFFFF. **The length field is not
even consistent between sections** - `HEADER` states its payload,
`PREVIEW` and `MACHINE` state payload plus their own 16 bytes - so it is
used to bound a read and never to find the next thing.

WHAT IS IN THEM:

  - `HEADER`   - 21 words (24 from ChituBox), the print itself.
  - `PREVIEW`  - width, a constant, height, then raw RGB565 pixels. All
    263 decode: 214 at 224x168, 49 at 400x300. One is a flat grey
    rectangle, which is what that file contains.
  - `MACHINE`  - a 96-byte machine name, a 24-byte layer-image format,
    then the display size and Z height.
  - `LAYERDEF` - a layer count, then 32 bytes per layer.
  - `EXTRA`, `CHITUBOX`, `Model`, `SUBIMGS` - see the end of this file
    for what is deliberately not read.

WHAT A RESIN JOB CANNOT TELL YOU: what was on the plate. There is no
object list anywhere in the container, because by the time it is written
the models have been rasterised into 4623 monochrome bitmaps and their
names are gone. `PrintJobMetadata.objects` is therefore always empty and
`objects_complete` is True - nothing was truncated, there was nothing to
truncate - and a resin job links to a library pack only by where its
file sits. The filename is very often the model's name and matching on
it was considered and rejected: `Kingfisher-50Percent_all` is not a
model in anybody's library, and a name match that is *usually* right is
the wrong-success this component refuses everywhere else.

WHY EVERY NUMBER IS RANGE-CHECKED. The header has fields the slicer
does not always fill, and it does not zero them: 105 of the 263 real
files carry uninitialised memory in the weight word - values like
1.4e-43 and 1.92e+31 - while stating a perfectly good volume beside it.
Written through, a plate would claim to weigh 19 quadrillion tonnes.
So a value is taken only if it is physically possible, and the weight,
which is the field that goes wrong, must also agree with the volume:
every real weight in the archive is exactly 1.1 g/ml, and all 105 bad
ones miss a 0.5-2.5 window by twenty-odd orders of magnitude.
"""

from __future__ import annotations

import logging
import math
import struct
from pathlib import Path

from PIL import Image

from omnichest3d.rendering.print_job_metadata import RESIN, PrintJobMetadata

logger = logging.getLogger(__name__)

MAGIC = b"ANYCUBIC"

#: The fixed part: magic, version, area count. The section table follows.
_PRELUDE = 20
#: A tag and a length. Every section starts with one.
_SECTION_HEADER = 16
#: Sanity ceilings on things the file states about itself, so a corrupt
#: word cannot make this allocate. The real files use 8 and 11 areas, a
#: 96-byte header and a 240,000-byte preview.
_MAX_AREAS = 64
_MAX_HEADER_BYTES = 4096
_MAX_PREVIEW_EDGE = 4096

#: Header words, by index. Named here rather than unpacked into locals
#: because the mapping IS the knowledge in this module, and a reader
#: checking one field against a hex dump should find it in one place.
_PIXEL_UM, _LAYER_HEIGHT, _EXPOSURE, _WAIT_BEFORE_CURE = 0, 1, 2, 3
_BOTTOM_EXPOSURE, _BOTTOM_LAYERS = 4, 5
_LIFT_HEIGHT, _LIFT_SPEED, _RETRACT_SPEED = 6, 7, 8
_VOLUME_ML, _ANTI_ALIAS, _RES_X, _RES_Y = 9, 10, 11, 12
_WEIGHT_G, _PRICE, _CURRENCY = 13, 14, 15
_PRINT_SECONDS = 17
_HEADER_WORDS = 21

#: Resin is 1.0-1.3 g/ml, so a stated weight outside this band against
#: the stated volume is not a weight. See the module docstring.
_DENSITY_MIN, _DENSITY_MAX = 0.5, 2.5


class PwmxFormatError(ValueError):
    """This file is not a readable `.pwmx`.

    Raised rather than returned empty, unlike `gcode_metadata`, and the
    difference is the file: a text file that says nothing recognisable
    is still a text file somebody may have written by hand, while a
    binary container whose magic is wrong is a file this reader has no
    business having an opinion about. The scanner reports it as
    unreadable, which is exactly what it is.
    """


def read_pwmx_metadata(job_path: Path) -> PrintJobMetadata:
    """Read one sliced resin job.

    Raises `PwmxFormatError` for a file that is not one, and OSError
    from the reads themselves - the caller's file is the caller's
    problem. Anything the file merely fails to state comes back None.
    """
    with job_path.open("rb") as handle:
        size = job_path.stat().st_size
        sections = _sections(handle, size)
        header = _header(handle, sections.get("HEADER"))
        machine, display, machine_z = _machine(handle, sections.get("MACHINE"))
        layers = _layer_count(handle, sections.get("LAYERDEF"))
        preview = _preview(handle, sections.get("PREVIEW"), size)

    volume = _positive(header.get(_VOLUME_ML), 1e6)
    weight = _weight(header.get(_WEIGHT_G), volume)
    layer_height = _positive(header.get(_LAYER_HEIGHT), 10.0)
    settings = _settings(header, machine, display, machine_z, layers, weight, volume)

    return PrintJobMetadata(
        technology=RESIN,
        # ChituBox stamps itself with a section of its own; nothing else
        # in the archive does, and the two writers disagree about the
        # capital C in "AnyCubic" as well. Photon Workshop is the format's
        # own slicer, so an unstamped file is its output as far as the
        # file can say - which is the claim being made here.
        slicer="ChiTuBox" if "CHITUBOX" in sections else "Photon Workshop",
        print_seconds=_seconds(header.get(_PRINT_SECONDS)),
        material_cm3=volume,
        material_g=weight,
        material_cost=_positive(header.get(_PRICE), 1e6),
        # The machine name IS the profile a person picked in the slicer -
        # 49 of the real files say "Photon Custom", which is a profile
        # and not a machine. `printer_model` stays empty rather than
        # repeating it as if the file had said both.
        printer_profile=machine,
        max_print_height_mm=machine_z,
        layer_height_mm=layer_height,
        # Deliberately empty. See the module docstring.
        objects=(),
        objects_complete=True,
        settings=settings,
        preview=preview,
    )


# --- the container ------------------------------------------------------


def _sections(handle, size: int) -> dict[str, int]:
    """Tag -> absolute offset, from the table at the front.

    First occurrence wins, and an entry whose tag is not printable ASCII
    is skipped rather than treated as a section: two of the eight
    entries in every real file point straight at layer bitmaps.
    """
    prelude = handle.read(_PRELUDE)
    if len(prelude) < _PRELUDE or not prelude.startswith(MAGIC):
        raise PwmxFormatError(f"not a .pwmx: magic is {prelude[:8]!r}")
    area_count = struct.unpack_from("<I", prelude, 16)[0]
    if not 0 < area_count <= _MAX_AREAS:
        raise PwmxFormatError(f"not a .pwmx: {area_count} sections claimed")

    table = handle.read(4 * area_count)
    if len(table) < 4 * area_count:
        raise PwmxFormatError("not a .pwmx: the section table is cut off")

    found: dict[str, int] = {}
    for (offset,) in struct.iter_unpack("<I", table):
        if not offset or offset + _SECTION_HEADER > size:
            continue
        handle.seek(offset)
        raw = handle.read(12).split(b"\x00")[0]
        try:
            tag = raw.decode("ascii")
        except UnicodeDecodeError:
            continue
        if tag and tag.isprintable():
            found.setdefault(tag, offset)
    if "HEADER" not in found:
        raise PwmxFormatError("not a .pwmx: no HEADER section")
    return found


def _payload(handle, offset: int, cap: int) -> bytes:
    """One section's bytes, bounded by what it says and by `cap`.

    The stated length is a hint, not a promise - see the module
    docstring on the two sections that count their own tag - so a short
    read is normal and the callers all check what they got.
    """
    handle.seek(offset + 12)
    stated = struct.unpack("<I", handle.read(4))[0]
    return handle.read(min(stated, cap))


def _header(handle, offset: int | None) -> dict[int, float]:
    """The print itself, as word index -> value.

    Floats and unsigned ints from the same bytes, because the header
    mixes them: `_seconds` and the resolution words want the integer
    reading and everything else the float. Keeping both and letting each
    field choose is cheaper than two passes and much clearer than
    guessing from the value.
    """
    if offset is None:
        return {}
    payload = _payload(handle, offset, _MAX_HEADER_BYTES)
    words = min(len(payload) // 4, _HEADER_WORDS)
    floats = struct.unpack_from(f"<{words}f", payload)
    return dict(enumerate(floats))


def _machine(handle, offset: int | None) -> tuple[str | None, tuple[float, float] | None, float | None]:
    """The machine name, its display size in mm, and its Z height."""
    if offset is None:
        return None, None, None
    payload = _payload(handle, offset, 1024)
    if len(payload) < 96:
        return None, None, None
    name = payload[:96].split(b"\x00")[0].decode("utf-8", "replace").strip() or None
    # 96 bytes of name, 24 of layer-image format ("pw0Img"), then the
    # geometry. Off by eight bytes in the first draft of this, which read
    # the machine's Z height as its display width and the file version -
    # 516, as a float, 7.2e-43 - as its display height. The real archive
    # caught it in one pass; a synthetic fixture built from the same
    # wrong offsets never would have.
    if len(payload) < 132:
        return name, None, None
    raw_width, raw_height, raw_z = struct.unpack_from("<3f", payload, 120)
    width, height = _positive(raw_width, 10000), _positive(raw_height, 10000)
    display = (width, height) if width is not None and height is not None else None
    return name, display, _positive(raw_z, 10000)


def _layer_count(handle, offset: int | None) -> int | None:
    """LAYERDEF opens with the number of layers, then 32 bytes each."""
    if offset is None:
        return None
    handle.seek(offset + _SECTION_HEADER)
    raw = handle.read(4)
    if len(raw) < 4:
        return None
    count = struct.unpack("<I", raw)[0]
    return count if 0 < count < 1_000_000 else None


def _preview(handle, offset: int | None, size: int) -> Image.Image | None:
    """The plate render, RGB565, little-endian, no compression.

    Sandwiched between the section header and the pixels are three more
    words: width, a constant (120, or 42 from ChituBox), height. The
    constant is not read - it is not a length, and nothing here needs it.
    """
    if offset is None:
        return None
    handle.seek(offset + _SECTION_HEADER)
    raw = handle.read(12)
    if len(raw) < 12:
        return None
    width, _constant, height = struct.unpack("<3I", raw)
    if not (0 < width <= _MAX_PREVIEW_EDGE and 0 < height <= _MAX_PREVIEW_EDGE):
        return None
    expected = width * height * 2
    if offset + _SECTION_HEADER + 12 + expected > size:
        return None
    pixels = handle.read(expected)
    if len(pixels) < expected:
        return None
    return Image.frombytes("RGB", (width, height), pixels, "raw", "BGR;16")


# --- what to believe ----------------------------------------------------


#: The floor under every quantity this reads. Nothing physical here is
#: smaller: not a micron, not a microsecond, not a millilitre. What IS
#: this small is a uint32 read as a float - 516 comes out as 7.2e-43 -
#: which is the shape uninitialised words and misread offsets both take,
#: and the reason a ceiling alone was not enough.
_FLOOR = 1e-6


def _positive(value: float | None, ceiling: float) -> float | None:
    """A stated number, or None if it cannot be one.

    NaN, infinity, zero, negatives, denormal dust and anything past a
    physical ceiling are all "the slicer did not fill this in" - see the
    module docstring for the 105 real files that prove the field is not
    zeroed when it is unused.
    """
    if value is None or not math.isfinite(value) or not _FLOOR <= value < ceiling:
        return None
    # Six significant figures, because the container stores 32-bit
    # floats and a 32-bit float carries about seven. Widened to a
    # double and kept whole, the layer height every one of these files
    # was sliced at prints as `0.05000000074505806 mm` on the job page -
    # seventeen digits of which one is the file's and sixteen are the
    # conversion's. This also keeps a column and its settings entry
    # agreeing, since both round the same way.
    return float(f"{value:.6g}")


def _weight(value: float | None, volume: float | None) -> float | None:
    """The stated weight, but only if it agrees with the stated volume.

    This is the field that goes wrong, and it goes wrong loudly: every
    real weight in the archive is 1.1 g/ml and every bad one misses by
    orders of magnitude. With no volume to check against there is
    nothing to check, so it is refused - a weight nobody can corroborate
    is not worth the row it would be printed in.
    """
    weight = _positive(value, 1e9)
    if weight is None or volume is None:
        return None
    return weight if _DENSITY_MIN <= weight / volume <= _DENSITY_MAX else None


def _seconds(value: float | None) -> int | None:
    """Print time. Stated as a uint32 rather than a float, so it is read
    back out of the float word - the bit pattern is the same and the
    header mixes the two."""
    if value is None:
        return None
    raw = struct.unpack("<I", struct.pack("<f", value))[0]
    # A month. Long enough for the 20-hour maximum in the real archive
    # and any plate anybody would actually run.
    return raw if 0 < raw < 31 * 24 * 3600 else None


def _uint(value: float | None, ceiling: int) -> int | None:
    if value is None:
        return None
    raw = struct.unpack("<I", struct.pack("<f", value))[0]
    return raw if 0 < raw < ceiling else None


def _number(value: float | None) -> str | None:
    return None if value is None else f"{value:g}"


def _settings(
    header: dict[int, float],
    machine: str | None,
    display: tuple[float, float] | None,
    machine_z: float | None,
    layers: int | None,
    weight: float | None,
    volume: float | None,
) -> dict[str, str]:
    """Everything the container states, for the job page's profile table.

    Only the words whose meaning is corroborated by the real archive - a
    0.05 mm layer, a 192x120 display on a Photon Mono X, a price that
    matches the volume it was quoted for. Four words of the header, and
    the `EXTRA` section entirely, are left out rather than guessed at:
    naming them would put a number under a label this module cannot
    stand behind, and `.pwmx` has no published specification to check
    against.
    """
    height = None
    layer_height = _positive(header.get(_LAYER_HEIGHT), 10.0)
    if layers is not None and layer_height is not None:
        height = layers * layer_height

    stated = {
        "layer_height_mm": _number(layer_height),
        "layer_count": None if layers is None else str(layers),
        "height_mm": _number(height),
        "exposure_seconds": _number(_positive(header.get(_EXPOSURE), 3600)),
        "bottom_exposure_seconds": _number(_positive(header.get(_BOTTOM_EXPOSURE), 3600)),
        "bottom_layers": _number(_positive(header.get(_BOTTOM_LAYERS), 1000)),
        "wait_before_cure_seconds": _number(_positive(header.get(_WAIT_BEFORE_CURE), 3600)),
        "lift_height_mm": _number(_positive(header.get(_LIFT_HEIGHT), 1000)),
        "lift_speed_mm_s": _number(_positive(header.get(_LIFT_SPEED), 10000)),
        "retract_speed_mm_s": _number(_positive(header.get(_RETRACT_SPEED), 10000)),
        "pixel_size_um": _number(_positive(header.get(_PIXEL_UM), 10000)),
        "resolution_x": _number(_uint(header.get(_RES_X), 100000)),
        "resolution_y": _number(_uint(header.get(_RES_Y), 100000)),
        "anti_aliasing": _number(_uint(header.get(_ANTI_ALIAS), 100)),
        "resin_volume_ml": _number(volume),
        "resin_weight_g": _number(weight),
        "price": _number(_positive(header.get(_PRICE), 1e6)),
        "price_currency": _currency(header.get(_CURRENCY)),
        "machine_name": machine,
        "display_width_mm": _number(display[0]) if display else None,
        "display_height_mm": _number(display[1]) if display else None,
        "machine_height_mm": _number(machine_z),
    }
    return {key: value for key, value in stated.items() if value is not None}


def _currency(value: float | None) -> str | None:
    """The currency is one character, stored as its code point. Every
    real file says 36, which is `$` - and says it whatever the price was
    actually quoted in, so this is the symbol the slicer would draw and
    not a claim about money."""
    code = _uint(value, 0x110000)
    if code is None:
        return None
    symbol = chr(code)
    return symbol if symbol.isprintable() else None


# WHAT IS DELIBERATELY NOT READ
#
# `EXTRA` - 24 bytes of lift heights and speeds for the bottom layers,
# by shape rather than by documentation. The fields this module does
# publish are each corroborated by something outside the file (a Photon
# Mono X really is 192x120x245; 20.88 ml really does weigh 22.97 g at
# 1.1); these are not, and a plausible guess in a settings table is
# indistinguishable from a fact.
#
# `Model` - present only in the 9 ChituBox files, and a bounding box
# rather than a name: (-19.26, -10.98, 5.0) to (76.35, 54.30, 29.73) in
# the file that was measured. Genuinely useful, and left out because a
# fact 3% of the archive carries would appear on the job page as a row
# that is empty for the other 97% with no way to tell "no" from "not
# said".
#
# `SUBIMGS`, `LAYERDEF` past its count, and the layer bitmaps - this is
# a metadata reader. Decoding 4,623 monochrome layers to re-render a
# plate the file already contains a picture of would be work in the
# wrong direction.
#
# `.pwmb`, `.pws`, `.pw0` and the rest of the Photon family share this
# container and would very likely read correctly here. None of them was
# tried, so none of them is claimed: the extension list in
# execution/print_archive.py names what was read from real files.
