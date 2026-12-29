"""What a sliced print job says about itself: settings, cost, time, the
objects it printed, and the picture the slicer embedded in it.

Pure and standalone. A path in, a `PrintJobMetadata` out; no database, no
config, no writes, and nothing beyond two reads on one file. That is
deliberate - see architecture.md, "The print archive".

WHY THIS IS NOT A RENDERER, and why `gcode` is not in `MODEL_EXTS`. Every other
reader in this package exists to feed `execution/thumbnailing.py`'s
`_RENDERERS`, and this one deliberately does not. A `.gcode` is not a model - it
is evidence that a model *was printed*, on a named machine, with recorded
settings, at a measurable cost. Its fields describe an event, not a file.
Admitting the extension would rescue **three** of 11,768 packs from registering
zero models while creating 4,320 rows for objects already counted as the `.stl`
beside them, and the vendor gcode inside those packs carries a thumbnail 2 times
in 120. The interesting files are somewhere else entirely: in a user's own
folder of print files, which is not library content.

WHAT IT READS: TWO READS, THREE WINDOWS.

  - A **2 MB head**, for the object list. Every object prints on the
    first layer - all 513 files with a settings block say
    `complete_objects = 0` - but a 23-object plate's first layer runs to
    byte 1,093,677. At 2 MB all 527 real files give up their COMPLETE
    object list, ground-truthed against a whole-file scan including a
    365 MB one.
  - The **first 256 KB of that head** (`_HEADER_BYTES`), for the
    thumbnail and the slicer line. The deepest `thumbnail end` in the
    archive is byte 185,328.
  - A **256 KB tail**, for the summary block and the entire slicing
    profile. Both live at the very end; the profile itself is ~11 KB.

The head is read once and the narrower window is a slice of it, so this
is still two reads and 2.25 MB per file - a 1 GB job costs what an 80 KB
one costs. Giving each parser the smallest window its own evidence
justifies, rather than the 2 MB the reader happens to hold, is worth
half the runtime: a regex pass over 2 MB of toolpath is not free and
only the object scan needs one. Reading the whole real archive - 527
files, 10.0 GB - takes **about 15 s**, of which 6 s is the I/O.

WHY THE TAIL IS PARSED WITHOUT LOOKING FOR THE FENCE. Current
PrusaSlicer wraps the profile in `; prusaslicer_config = begin/end`, and
**27 of the real files are old enough to have no fence at all** - they
dump the same `; key = value` lines bare. Searching for the fence would
silently lose those 27; scanning the tail for the line shape finds both.
The two shapes cannot collide: a settings key is one identifier
(`layer_height`), a summary key contains spaces (`filament used [g]`),
and a body comment (`;TYPE:Perimeter`, `;Z:0.4`) has no ` = ` at all.

THE OBJECT LIST CARRIES A COMPLETENESS FLAG rather than a promise.
`objects_complete` is True when the head window reached the end of the
file, or when it holds at least two layer markers - which means a whole
first layer is inside it, and by-layer printing puts every object there.
On the real archive that is true for 527 of 527 and never claimed
wrongly. It is a flag and not an assertion because the window is a
bound: a plate large enough to overrun it should under-report and SAY
so, not under-report silently. A print job attached to the wrong pack
because half its objects went unseen is the wrong-success this project
refuses everywhere else.

WHAT IT DELIBERATELY DOES NOT READ.

  - **Toolpaths.** Every number worth having is in a comment. Rendering
    the G1 moves would mean reading 10 GB instead of 2.25 MB per file to
    produce a worse picture than the slicer already embedded.
  - **Simplify3D.** 103 of 120 print files sampled inside library packs.
    A different dialect entirely
    (`; Settings Summary` as `;   key,value` at the head, `; Build
    Summary` at the tail) and a separate decision.
  - **Cura's settings block.** 14 files, and its `;SETTING_3` payload is
    escaped JSON hard-wrapped mid-token at a fixed column. Cura's plain
    header is read, which still yields the slicer, the time, the printer
    name and the objects.
  - **`.bgcode`.** PrusaSlicer 2.7+ can write a binary container. None
    exists in the real archive, and one would be *unread* rather than
    misread, because nothing here matches its bytes.
"""

from __future__ import annotations

import base64
import binascii
import io
import re
from pathlib import Path

from PIL import Image

from omnichest3d.rendering.print_job_metadata import PrintedObject, PrintJobMetadata

# See the module docstring for how these were measured. Each parser gets
# the SMALLEST window its own evidence justifies rather than the largest
# window this reader happens to be holding - measured, that is the whole
# difference between 30 s and 15 s over the real archive, because a
# regex pass over 2 MB of toolpath is not free and only the object scan
# needs one. `_HEADER_BYTES` covers the thumbnails (deepest `thumbnail
# end` in the archive: byte 185,328) and the slicer header.
_HEAD_BYTES = 2 << 20
_HEADER_BYTES = 256 << 10
_TAIL_BYTES = 256 << 10

# `; layer_height = 0.2` - one identifier, so this can never match a
# summary line, whose keys contain spaces.
_SETTING = re.compile(rb"^; ([a-zA-Z_][a-zA-Z_0-9]*) = (.*)$", re.M)
# `; filament used [cm3] = 81.85`, `; estimated printing time (normal mode) = 3h 46m 35s`
_SUMMARY = re.compile(rb"^; ([a-z][a-z0-9 ()\[\]^3]*?) = (.+)$", re.M)
# `;TIME:1943`, `;TARGET_MACHINE.NAME:RatRig V-Core 3 500mm`, and also
# `;Layer height: 0.3` - Cura breaks its own SHOUTING convention for two
# of its keys, and an upper-case-only pattern silently drops both.
_CURA_HEADER = re.compile(rb"^;([A-Za-z][A-Za-z0-9_. ]*?):[ \t]*(.*)$", re.M)
_GENERATED_BY = re.compile(rb"^; generated by (.+?)(?: on \d.*)?$", re.M)
_CURA_GENERATED = re.compile(rb"^;Generated with (.+?)\r?$", re.M)
# Both halves of the pair, because a short object's `stop` line can be
# the only one of the two inside a window.
_OBJECT = re.compile(rb"^; (?:printing|stop printing) object (.+?) id:(\d+) copy (\d+)\s*$", re.M)
_CURA_MESH = re.compile(rb"^;MESH:(.+?)\r?$", re.M)
_LAYER_MARKER = re.compile(rb"^;LAYER_CHANGE|^;LAYER:", re.M)
_THUMBNAIL_BEGIN = re.compile(rb"^; ?thumbnail(_[A-Z]+)? begin (\d+)[xX](\d+) (\d+)\s*$", re.M)
_DURATION = re.compile(r"(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?")

# Cura writes `;MESH:NONMESH` between objects; it is a marker, not a name.
_CURA_NON_MESH = "NONMESH"


def read_gcode_metadata(job_path: Path) -> PrintJobMetadata:
    """Read one sliced job. Total: never raises for a file it cannot
    make sense of, because a print archive is walked in bulk and one bad
    file must not end the pass - the same resilience rule
    execution/thumbnailing.py applies per model.

    An OSError from the open itself is NOT caught: that is the caller's
    file, and a disappearing or unreadable path is a different fact from
    an unparseable one.
    """
    head, tail = _windows(job_path)
    settings = _settings(tail)
    summary = _summary(tail)
    cura = _cura_header(head[:_HEADER_BYTES])

    objects, complete = _objects(head, tail, job_path)
    return PrintJobMetadata(
        slicer=_slicer(head[:_HEADER_BYTES]),
        print_seconds=_print_seconds(summary, cura),
        filament_mm=_summary_float(summary, "filament used [mm]")
        if "filament used [mm]" in summary
        else _cura_filament_mm(cura),
        material_cm3=_summary_float(summary, "filament used [cm3]"),
        # "total filament used [g]" includes the wipe tower; "filament
        # used [g]" is one extruder's share. Both are present in 511 of
        # the real files and identical in every single-extruder one, so
        # the total is preferred as the honest whole-job number.
        material_g=_summary_float(summary, "total filament used [g]", "filament used [g]"),
        material_cost=_summary_float(summary, "total filament cost", "filament cost"),
        printer_profile=_text(settings, "printer_settings_id") or _cura_text(cura, "TARGET_MACHINE.NAME"),
        printer_model=_text(settings, "printer_model"),
        nozzle_mm=_number(settings, "nozzle_diameter"),
        gcode_flavor=_text(settings, "gcode_flavor"),
        bed_shape=_text(settings, "bed_shape"),
        max_print_height_mm=_number(settings, "max_print_height"),
        print_profile=_text(settings, "print_settings_id"),
        layer_height_mm=_number(settings, "layer_height") or _cura_number(cura, "Layer height"),
        first_layer_height_mm=_number(settings, "first_layer_height"),
        infill_percent=_percent(settings, "fill_density"),
        infill_pattern=_text(settings, "fill_pattern"),
        perimeters=_integer(settings, "perimeters"),
        supports=_flag(settings, "support_material"),
        vase_mode=_flag(settings, "spiral_vase"),
        filament_profile=_text(settings, "filament_settings_id"),
        filament_type=_text(settings, "filament_type"),
        filament_vendor=_text(settings, "filament_vendor"),
        filament_colour=_text(settings, "filament_colour"),
        nozzle_temp_c=_integer(settings, "temperature"),
        bed_temp_c=_integer(settings, "bed_temperature"),
        objects=objects,
        objects_complete=complete,
        settings=settings,
        preview=_preview(head[:_HEADER_BYTES]),
    )


def _windows(job_path: Path) -> tuple[bytes, bytes]:
    """The head and tail this reader works from.

    A file that fits inside the head window is its own tail - read once
    and hand the same bytes back twice, rather than seeking backwards
    into bytes already in hand.

    **The tail is the last `_TAIL_BYTES` of the file, overlap or not.**
    Clamping the seek forward to the end of the head - to avoid
    re-reading bytes already in hand - looks like an optimisation and is
    a defect: a 2,107,582-byte file is 10,430 bytes past the head
    window, so the "tail" became those 10,430 bytes, and the summary
    plus profile is about 11.6 KB. One real file in the archive is
    exactly that size and lost its whole profile. Found by running this
    reader over the live archive, not by reading it.

    The parsers tolerate the overlap: the settings scan only matches
    shapes the body never produces, and the object scan de-duplicates.
    """
    size = job_path.stat().st_size
    with job_path.open("rb") as handle:
        head = handle.read(_HEAD_BYTES)
        if size <= _HEAD_BYTES:
            return head, head
        handle.seek(size - _TAIL_BYTES)
        return head, handle.read(_TAIL_BYTES)


def _decode(raw: bytes) -> str:
    """Real filenames in this library carry non-UTF-8 bytes, and a print
    job names files - so replace rather than raise, exactly as
    execution/pack_scan.py's callers do."""
    return raw.decode("utf-8", "replace").strip()


def _settings(tail: bytes) -> dict[str, str]:
    """The slicing profile, fence or no fence.

    Quotes are stripped because PrusaSlicer quotes some values and not
    others (`filament_settings_id = "Generic PETG HF - 0.6mm Nozzle"`
    beside `filament_type = PETG`), and a caller should not have to know
    which.

    The fence itself is dropped. `; prusaslicer_config = begin` has the
    exact shape of a setting, so a plain scan leaves a
    `prusaslicer_config = end` entry behind - a key that looks like a
    profile option, is not one, and would be shown as one by anything
    that iterates this dict. Which slicer wrote the fence is not fixed
    (`slic3r_config`, `superslicer_config`), so the test is the shape: a
    `*_config` key whose whole value is `begin` or `end`.
    """
    found: dict[str, str] = {}
    for raw_key, raw_value in _SETTING.findall(tail):
        key, value = raw_key.decode(), _decode(raw_value).strip('"')
        if key.endswith("_config") and value in ("begin", "end"):
            continue
        found[key] = value
    return found


def _summary(tail: bytes) -> dict[str, str]:
    """The per-job totals block that sits above the profile."""
    return {key.decode(): _decode(value) for key, value in _SUMMARY.findall(tail)}


def _cura_header(head: bytes) -> dict[str, str]:
    """Cura's `;KEY:value` header.

    First occurrence wins. The same pattern matches Cura's per-layer
    body comments (`;TYPE:SKIRT`, `;LAYER:0`), which repeat thousands of
    times and would otherwise leave the LAST one in the dict - and the
    header is what this is for.
    """
    found: dict[str, str] = {}
    for key, value in _CURA_HEADER.findall(head):
        found.setdefault(key.decode(), _decode(value))
    return found


def _slicer(head: bytes) -> str | None:
    """`PrusaSlicer 2.8.1+win64`, `Cura_SteamEngine 5.7.1`.

    The trailing ` on 2024-11-04 at 08:36:25 UTC` is dropped: it records
    when the file was SLICED, and reporting it beside a print job would
    invite reading it as when the job was printed. Nothing in a gcode
    knows that.
    """
    match = _GENERATED_BY.search(head) or _CURA_GENERATED.search(head)
    if match is None:
        return None
    return _decode(match.group(1)) or None


def duration_seconds(text: str) -> int | None:
    """`3h 46m 35s`, `1m 16s`, `12s`, `1d 4h 5m 3s` - PrusaSlicer's own
    format, which omits any unit that is zero.

    Public because it is the one piece of parsing a caller might want to
    reuse, and because the archive proves it is worth trusting: 368 of
    the real filenames also encode a duration, and 359 agree with the
    parsed value within 60 s. All nine that disagree are re-slices saved
    over an older name - three `tree-1-base` files are all called `33m`
    and parse to 2,425 s, 2,462 s and 2,519 s. **The parsed value is the
    truthful one**; the filename is a stale copy.
    """
    match = _DURATION.fullmatch(text.strip())
    if match is None or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(part) if part else 0 for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _print_seconds(summary: dict[str, str], cura: dict[str, str]) -> int | None:
    """Normal mode only. A `silent mode` estimate exists in 15 real
    files and is the same print at a slower feed rate - reporting it
    would make two jobs look like different lengths of work."""
    estimate = summary.get("estimated printing time (normal mode)")
    if estimate is not None:
        return duration_seconds(estimate)
    raw = cura.get("TIME", "")
    return int(raw) if raw.isdigit() else None


def _cura_filament_mm(cura: dict[str, str]) -> float | None:
    """`;Filament used: 11.2145m` - metres, and the only figure Cura
    gives. It says nothing about grams or cost, which is why a Cura job
    row is thinner than a PrusaSlicer one rather than wrong."""
    raw = _cura_text(cura, "Filament used")
    if raw is None or not raw.endswith("m"):
        return None
    metres = _as_float(raw[:-1])
    return None if metres is None else metres * 1000


def _first(value: str) -> str:
    """One extruder's worth of a value PrusaSlicer writes per extruder.

    No file in the real archive is multi-extruder, so every one of these
    is already a single value - but the format allows `0.4,0.6` and
    `PETG;PLA`, and a reader that turned that into a float would raise
    on a file nobody has yet. Taking the first is what the WebUI would
    show anyway.
    """
    for separator in (",", ";"):
        value = value.split(separator, 1)[0]
    return value.strip()


def _text(settings: dict[str, str], key: str) -> str | None:
    """Empty is absent. `printer_model` is present but blank in 105 of
    the real files - an older PrusaSlicer emitting the key with nothing
    after it - and storing "" as if it were a printer name would put a
    nameless machine in the WebUI."""
    return settings.get(key, "").strip() or None


def _cura_text(cura: dict[str, str], key: str) -> str | None:
    return cura.get(key, "").strip() or None


def _number(settings: dict[str, str], key: str) -> float | None:
    return _as_float(_text(settings, key))


def _cura_number(cura: dict[str, str], key: str) -> float | None:
    return _as_float(_cura_text(cura, key))


def _as_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(_first(raw))
    except ValueError:
        return None


def _integer(settings: dict[str, str], key: str) -> int | None:
    value = _number(settings, key)
    return None if value is None else int(value)


def _percent(settings: dict[str, str], key: str) -> float | None:
    """`fill_density = 10%`. The suffix is always there in the real
    files, and dropping it rather than requiring it means an older
    profile writing a bare `10` reads the same."""
    raw = _text(settings, key)
    return None if raw is None else _as_float(_first(raw).rstrip("%"))


def _flag(settings: dict[str, str], key: str) -> bool | None:
    """PrusaSlicer's booleans are `0`/`1`. Absent stays absent rather
    than becoming False, so "this profile had no supports" and "this
    file never said" stay distinguishable."""
    raw = _text(settings, key)
    return None if raw is None else _first(raw) not in ("0", "")


def _summary_float(summary: dict[str, str], *keys: str) -> float | None:
    """The first of `keys` the file actually STATES, in preference
    order - not the first that happens to be truthy.

    `a or b` reads the same and is wrong, because a real job here says
    `total filament used [g] = 0.00` (a filament profile with no density
    set) and zero grams is the file's answer, not a miss. Two real files
    lost their weight that way and seven lost their cost, found by
    running this over the live archive.
    """
    for key in keys:
        if key in summary:
            value = _as_float(summary[key])
            if value is not None:
                return value
    return None


def _objects(head: bytes, tail: bytes, job_path: Path) -> tuple[tuple[PrintedObject, ...], bool]:
    """What was on the plate, and whether that list is trustworthy.

    Order is first-appearance rather than alphabetical: on a
    multi-object plate that is plate order, which is what a person
    comparing the list against the thumbnail sees.
    """
    instances: dict[str, set[tuple[int, int]]] = {}
    order: list[str] = []
    for window in (head, tail):
        for match in _OBJECT.finditer(window):
            name = _decode(match.group(1))
            if name not in instances:
                instances[name] = set()
                order.append(name)
            instances[name].add((int(match.group(2)), int(match.group(3))))
    if not instances:
        # Only when the PrusaSlicer form found nothing. The two dialects
        # never co-occur and 513 of the 527 real files are the first
        # one, so scanning every file for both spends 3.7 s of the
        # archive's runtime answering a question already settled.
        #
        # The window stays the FULL head, unlike the thumbnail and
        # header scans: Cura puts nothing where PrusaSlicer puts its
        # object list, and two real lithophanes name their mesh first at
        # bytes 345,783 and 303,147. Bounding this to `_HEADER_BYTES`
        # looked equally safe and silently lost both.
        for match in _CURA_MESH.finditer(head):
            # Cura names a mesh once per layer and has no copy notion,
            # so an instance count would be a layer count. One is the
            # honest answer.
            name = _decode(match.group(1))
            if name != _CURA_NON_MESH and name not in instances:
                instances[name] = {(0, 0)}
                order.append(name)

    objects = tuple(PrintedObject(name, len(instances[name])) for name in order)
    return objects, _objects_are_complete(head, job_path)


def _objects_are_complete(head: bytes, job_path: Path) -> bool:
    """True when a whole first layer is inside the head window, which is
    where every object appears - see the module docstring. Two markers
    are needed, not one: the first opens layer 1 and the second closes
    it, and only a closed layer proves nothing was cut off."""
    if job_path.stat().st_size <= len(head):
        return True
    markers = _LAYER_MARKER.finditer(head)
    return next(markers, None) is not None and next(markers, None) is not None


def _preview(head: bytes) -> Image.Image | None:
    """The largest embedded picture, decoded.

    Files carry two or three: a 400x300 or 220x220 for a screen and a
    64x64 or 16x16 for the printer's own LCD. Largest wins, which needs
    every block decoded rather than the first - and every one of the 459
    in the real archive decoded, with none of them a single flat colour.
    That is why there is no blank-image guard here and there is one in
    embedded_preview.py: a slicer writes the picture from a plate it has
    just sliced, so an empty one is not a state it can reach.
    """
    best: Image.Image | None = None
    for match in _THUMBNAIL_BEGIN.finditer(head):
        image = _decode_block(head, match)
        if image is None:
            continue
        if best is None or image.width * image.height > best.width * best.height:
            best = image
    return best


def _decode_block(head: bytes, match: re.Match[bytes]) -> Image.Image | None:
    """One `; thumbnail[_KIND] begin WxH LEN` block.

    The declared `WxH LEN` is deliberately not trusted - the decoded
    image reports its own size, and a mismatch would mean believing the
    comment over the pixels. A block whose `end` marker is missing (a
    truncated file) or whose base64 is corrupt yields nothing and lets
    the next block try.
    """
    kind = match.group(1) or b""
    end = head.find(b"thumbnail" + kind + b" end", match.end())
    if end < 0:
        return None
    payload = b"".join(line.strip().lstrip(b";").strip() for line in head[match.end() : end].split(b"\n"))
    try:
        image = Image.open(io.BytesIO(base64.b64decode(payload, validate=True)))
        image.load()
    except binascii.Error, ValueError, OSError, Image.DecompressionBombError:
        return None
    return image
