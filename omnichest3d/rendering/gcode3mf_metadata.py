"""What a Bambu sliced file says about itself: a `.gcode.3mf`.

Bambu Studio, and the slicers that share its format, saves a sliced plate
as a 3MF package: a zip holding each plate's G-code beside the files that
describe it. Everything this reader wants is in three small members, so
the G-code itself, up to hundreds of megabytes (the libraries hold a
0.42 GB one), is never read beyond its first line:

  - `Metadata/slice_info.config`, XML, one `<plate>` each: its time
    (`prediction`, seconds), its weight, the objects on it, and each
    filament it used, by its number in the project (`id`, from 1), with
    its colour, its type and its length.
  - `Metadata/project_settings.config`, JSON: the slicing profile, each
    filament's values in a list by that number (`filament_settings_id`,
    `filament_vendor`, ...).
  - `Metadata/plate_<n>.png`, the plate's picture.

**A file with several plates is one print**, its times, weights and
lengths summed, its objects and colours those of all its plates.

**A filament's number is the project's** (the slot a project's colours
are read by, rendering/project_colours.py), which is what lets a print
be compared with its project's colours. A filament only used for supports
is not a colour of the print: the project's colours are those its parts
use.

Pure: a path in, a `PrintJobMetadata` out. A file that is not such a
package (not a zip, or with no `slice_info.config`) is refused with
`Gcode3mfFormatError`, which the print archive reports as unreadable, as
a `.pwmx` with the wrong magic is.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image

from omnichest3d.rendering.print_job_metadata import PrintedObject, PrintFilament, PrintJobMetadata

#: The largest member read whole. The real files' slice_info.config is
#: under 2 KB and their project_settings.config 60 KB; a member past this
#: is not one this reader knows, and a zip is allowed to claim anything.
_LARGEST_MEMBER = 16 << 20
#: What is read of a plate's G-code: its first lines, for the slicer.
_GCODE_HEAD = 4 << 10

_SLICER_LINE = re.compile(rb"^; ((?:BambuStudio|OrcaSlicer|[A-Za-z]+(?:Slicer|Studio)) [0-9][0-9.]*)", re.M)
_PERCENT = re.compile(r"^\s*([0-9.]+)\s*%?\s*$")

#: Which of a profile's bed temperatures a plate type uses.
_BED_TEMPERATURE = {
    "Cool Plate": "cool_plate_temp",
    "Engineering Plate": "eng_plate_temp",
    "High Temp Plate": "hot_plate_temp",
    "Textured PEI Plate": "textured_plate_temp",
    "Smooth PEI Plate": "hot_plate_temp",
    "Supertack Plate": "supertack_plate_temp",
}


class Gcode3mfFormatError(ValueError):
    """Not a sliced 3MF package: not a zip, or none of what one holds."""


def read_gcode3mf_metadata(job_path: Path) -> PrintJobMetadata:
    """Read one sliced 3MF. An OSError from opening it is the caller's, as
    the other readers leave it."""
    try:
        with zipfile.ZipFile(job_path) as archive:
            names = set(archive.namelist())
            if "Metadata/slice_info.config" not in names:
                raise Gcode3mfFormatError("no Metadata/slice_info.config: not a sliced file")
            plates = _plates(_member(archive, "Metadata/slice_info.config"))
            settings = _settings(archive, names)
            preview = _preview(archive, names, plates)
            slicer = _slicer(archive, names, plates)
    except zipfile.BadZipFile as e:
        raise Gcode3mfFormatError(f"not a zip: {e}") from e
    except ElementTree.ParseError as e:
        raise Gcode3mfFormatError(f"slice_info.config is not XML: {e}") from e

    filaments = _filaments(plates, settings)
    first = filaments[0] if filaments else None
    used_m = [length for plate in plates for length in plate.lengths]
    return PrintJobMetadata(
        slicer=slicer,
        print_seconds=_sum_int(plate.seconds for plate in plates),
        filament_mm=round(sum(used_m) * 1000, 2) if used_m else None,
        material_g=_sum_float(plate.grams for plate in plates),
        printer_profile=_text(settings, "printer_settings_id"),
        printer_model=_text(settings, "printer_model"),
        nozzle_mm=_number(settings, "nozzle_diameter"),
        gcode_flavor=_text(settings, "gcode_flavor"),
        bed_shape=_text(settings, "printable_area"),
        max_print_height_mm=_number(settings, "printable_height"),
        print_profile=_text(settings, "print_settings_id"),
        layer_height_mm=_number(settings, "layer_height"),
        first_layer_height_mm=_number(settings, "initial_layer_print_height"),
        infill_percent=_percent(settings.get("sparse_infill_density")),
        infill_pattern=_text(settings, "sparse_infill_pattern"),
        perimeters=_integer(settings, "wall_loops"),
        supports=_flag(settings, "enable_support"),
        vase_mode=_flag(settings, "spiral_mode"),
        filament_profile=(first.name or None) if first else None,
        filament_type=", ".join(dict.fromkeys(f.material for f in filaments if f.material)) or None,
        filament_vendor=_of_slot(settings, "filament_vendor", first.slot) if first else None,
        filament_colour=first.colour if first else None,
        nozzle_temp_c=_integer_of(_of_slot(settings, "nozzle_temperature", first.slot)) if first else None,
        bed_temp_c=_bed_temperature(settings, first.slot) if first else None,
        objects=_objects(plates),
        settings={key: _flat(value) for key, value in settings.items()},
        preview=preview,
        filaments=filaments,
    )


class _Plate:
    def __init__(self) -> None:
        self.index: int | None = None
        self.seconds: int | None = None
        self.grams: float | None = None
        self.lengths: list[float] = []
        self.objects: list[tuple[str, str]] = []
        #: (number, colour, type), each filament its parts use.
        self.filaments: list[tuple[int, str, str]] = []


def _member(archive: zipfile.ZipFile, name: str) -> bytes:
    info = archive.getinfo(name)
    if info.file_size > _LARGEST_MEMBER:
        raise Gcode3mfFormatError(f"{name} claims {info.file_size:,} bytes")
    return archive.read(info)


def _plates(xml: bytes) -> list[_Plate]:
    plates = []
    for element in ElementTree.fromstring(xml).iter("plate"):
        plate = _Plate()
        for item in element.findall("metadata"):
            key, value = item.get("key"), item.get("value") or ""
            if key == "index":
                plate.index = _integer_of(value)
            elif key == "prediction":
                plate.seconds = _integer_of(value)
            elif key == "weight":
                plate.grams = _float(value)
        for item in element.findall("object"):
            plate.objects.append((item.get("name") or "", item.get("identify_id") or ""))
        for item in element.findall("filament"):
            number = _integer_of(item.get("id"))
            length = _float(item.get("used_m"))
            if length is not None:
                plate.lengths.append(length)
            if number is None or number < 1 or item.get("used_for_object") == "false":
                continue
            plate.filaments.append((number, _colour(item.get("color")), (item.get("type") or "").strip()))
        plates.append(plate)
    return plates


def _filaments(plates: list[_Plate], settings: dict) -> tuple[PrintFilament, ...]:
    """Each filament the print's parts used, once, by its number."""
    found: dict[int, PrintFilament] = {}
    for plate in plates:
        for number, colour, material in plate.filaments:
            if number in found:
                continue
            found[number] = PrintFilament(
                slot=number,
                colour=colour or _colour(_of_slot(settings, "filament_colour", number)),
                material=material or (_of_slot(settings, "filament_type", number) or ""),
                name=_of_slot(settings, "filament_settings_id", number) or "",
            )
    return tuple(found[number] for number in sorted(found))


def _objects(plates: list[_Plate]) -> tuple[PrintedObject, ...]:
    """Each object, and how many of it: distinct `identify_id`s of a name."""
    copies: dict[str, set[str]] = {}
    for plate in plates:
        for name, identity in plate.objects:
            if name:
                copies.setdefault(name, set()).add(f"{plate.index}:{identity}")
    return tuple(PrintedObject(name, len(ids)) for name, ids in copies.items())


def _settings(archive: zipfile.ZipFile, names: set[str]) -> dict:
    if "Metadata/project_settings.config" not in names:
        return {}
    try:
        settings = json.loads(_member(archive, "Metadata/project_settings.config"))
    except ValueError:
        return {}
    return settings if isinstance(settings, dict) else {}


def _preview(archive: zipfile.ZipFile, names: set[str], plates: list[_Plate]) -> Image.Image | None:
    for plate in plates:
        name = f"Metadata/plate_{plate.index}.png"
        if name in names:
            try:
                image = Image.open(io.BytesIO(_member(archive, name)))
                image.load()
                return image
            except OSError, Gcode3mfFormatError, Image.DecompressionBombError:
                return None
    return None


def _slicer(archive: zipfile.ZipFile, names: set[str], plates: list[_Plate]) -> str | None:
    """The slicer and its version, from the G-code's second line
    (`; BambuStudio 02.04.00.03`)."""
    for plate in plates:
        name = f"Metadata/plate_{plate.index}.gcode"
        if name in names:
            with archive.open(name) as gcode:
                found = _SLICER_LINE.search(gcode.read(_GCODE_HEAD))
            return found.group(1).decode() if found else None
    return None


def _flat(value: object) -> str:
    if isinstance(value, list):
        return ";".join(str(item) for item in value)
    return str(value)


def _first(value: object) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _of_slot(settings: dict, key: str, number: int) -> str | None:
    """A filament's value: the list's by its number, or its only one."""
    value = settings.get(key)
    if isinstance(value, list):
        if 1 <= number <= len(value):
            return _first(value[number - 1])
        return None
    return _first(value)


def _text(settings: dict, key: str) -> str | None:
    value = settings.get(key)
    if isinstance(value, list) and key == "printable_area":
        return ",".join(str(item) for item in value) or None
    return _first(value)


def _float(raw: str | None) -> float | None:
    try:
        return float(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def _number(settings: dict, key: str) -> float | None:
    return _float(_first(settings.get(key)))


def _integer_of(raw: str | None) -> int | None:
    number = _float(raw)
    return int(number) if number is not None else None


def _integer(settings: dict, key: str) -> int | None:
    return _integer_of(_first(settings.get(key)))


def _percent(raw: object) -> float | None:
    found = _PERCENT.match(str(_first(raw) or ""))
    return float(found.group(1)) if found else None


def _flag(settings: dict, key: str) -> bool | None:
    value = _first(settings.get(key))
    if value is None:
        return None
    return value.lower() in ("1", "true")


def _bed_temperature(settings: dict, number: int) -> int | None:
    key = _BED_TEMPERATURE.get(str(_first(settings.get("curr_bed_type")) or ""))
    return _integer_of(_of_slot(settings, key, number)) if key else None


def _colour(raw: str | None) -> str:
    """`#RRGGBB`, upper case; Bambu writes `#RRGGBBAA` for some."""
    text = (raw or "").strip().upper()
    if re.fullmatch(r"#[0-9A-F]{6}([0-9A-F]{2})?", text):
        return text[:7]
    return ""


def _sum_int(values) -> int | None:
    found = [value for value in values if value is not None]
    return sum(found) if found else None


def _sum_float(values) -> float | None:
    found = [value for value in values if value is not None]
    return round(sum(found), 2) if found else None
