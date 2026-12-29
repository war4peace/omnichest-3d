"""A slicer project's colours, read from its `.3mf` (architecture.md, "A project's
colors").

A project saved by Bambu Studio, OrcaSlicer or Creality Print lists its filaments in
`Metadata/project_settings.config` (JSON), and one saved by PrusaSlicer or SuperSlicer
in `Metadata/Slic3r_PE.config`. The list is not what the print uses: *Flexi Goblin
Cats_4x_X2D.3mf* lists five and uses two, *Ozzy Orbourne by tinker3d BAMBU.3mf* twelve
and uses seven. So the reader works out which filaments the print uses, as the slicer
would:

- **each part's filament**: `Metadata/model_settings.config` (Bambu) or
  `Metadata/Slic3r_PE_model.config` (Prusa), a part's own or else its
  object's, or else the first; a modifier part that sets one, and a layer
  range that does;
- **the colours painted on its triangles**: `paint_color` (Bambu) or
  `slic3rpe:mmu_segmentation` (Prusa) on each painted triangle of the
  mesh, in the slicers' own code (`_states`), whose state *n* is filament
  *n* and 0 the part's own;
- **a filament changed to at a layer** (a tool change in the per-layer
  G-code), for every object on its plate.

Supports and the wipe tower are left out: they are no colour of the model.

**Which colours meet.** Colours used by one object, painted onto it or as its parts,
are printed together, and stay in one material: `ProjectColour.together` numbers each
such group. A colour that is only ever an object of its own is printed apart, and has
none.

**The colour shown is the slicer's.** Bambu's `filament_colour`, or each of a
multi-colour filament's colours from `filament_multi_colour`. PrusaSlicer shows
`extruder_colour` where it is set and `filament_colour` otherwise, and so does this: a
PrusaSlicer MMU project leaves every `filament_colour` at its default orange, #FF8000.

**What it answers** (`ProjectReading.outcome`): COLOURS, the print uses two colours or
more, which are listed; ONE, a slicer project whose print uses fewer (one color means
any color, and is shown as none); NONE, no slicer project at all, a design program's
colours included; UNREADABLE, a file that is not the zip or the XML it says it is,
with the reason. A file the share will not let be read raises its OSError: that is the
share's answer, not the file's, and the caller asks again later.

It reads the file only, through the zip, and writes nothing. A mesh is
read only when the file lists two colours or more, and then streamed, a
few megabytes at a time, whatever its size: a 1 GB model costs time, not
memory. Called in a `spawn` worker, so nothing here may need the server.
"""

from __future__ import annotations

import bisect
import json
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

COLOURS, ONE, NONE, UNREADABLE = "colours", "one", "none", "unreadable"
OUTCOMES = (COLOURS, ONE, NONE, UNREADABLE)

BAMBU_CONFIG = "Metadata/project_settings.config"
BAMBU_MODEL_CONFIG = "Metadata/model_settings.config"
BAMBU_LAYER_RANGES = "Metadata/layer_config_ranges.xml"
BAMBU_LAYER_GCODE = "Metadata/custom_gcode_per_layer.xml"
PRUSA_CONFIG = "Metadata/Slic3r_PE.config"
PRUSA_MODEL_CONFIG = "Metadata/Slic3r_PE_model.config"
PRUSA_LAYER_GCODE = "Metadata/Prusa_Slicer_custom_gcode_per_print_z.xml"

#: A per-layer G-code entry that switches to another filament from that
#: height on (both slicers' CustomGCode::Type, ToolChange). A manual colour
#: change (ColorChange, 0) names a colour no filament holds, and none of
#: the library's 2,939 projects has one: it is not read.
_TOOL_CHANGE = "2"

#: How much of a mesh is read at a time.
_CHUNK = 8 << 20

_CODE = re.compile(r"#?([0-9A-Fa-f]{6})([0-9A-Fa-f]{2})?")
_OBJECT = re.compile(rb'<object\b[^>]*?\bid="(\d+)"')
_COMPONENT = re.compile(rb"<component\b([^>]*)>")
_ITEM = re.compile(rb"<item\b([^>]*)>")
_OBJECT_ID = re.compile(rb'\bobjectid="(\d+)"')
_PATH = re.compile(rb'\bpath="([^"]*)"')
_PAINT = re.compile(rb'\b(?:paint_color|slic3rpe:mmu_segmentation)="([0-9A-Fa-f]*)"')
_TRIANGLE = b"<triangle"
#: The tag that holds them, which starts as each of them does.
_TRIANGLES = b"<triangles"


@dataclass(frozen=True)
class ProjectColour:
    """One filament the print uses, as the file has it."""

    #: Its place in the file's list of filaments, from 1.
    slot: int
    #: "#RRGGBB", upper case.
    code: str
    #: A multi-colour filament's other colours, each "#RRGGBB".
    others: tuple[str, ...] = ()
    #: "PLA", "PETG": the file's word for it.
    material: str = ""
    #: The file's own name for the filament, "Bambu PLA Basic @BBL X2D".
    filament: str = ""
    #: The plates it is printed on, from 1; empty in a project with none.
    plates: tuple[int, ...] = ()
    #: The group of colours it is printed together with, from 1, or None
    #: when it is only ever printed apart.
    together: int | None = None
    #: How opaque the file says it is, 0 to 1, or None when it does not say.
    opacity: float | None = None


@dataclass(frozen=True)
class ProjectReading:
    outcome: str
    colours: tuple[ProjectColour, ...] = ()
    #: Why an UNREADABLE file is.
    detail: str = ""


class _Unreadable(Exception):
    pass


@dataclass(frozen=True)
class _Slot:
    code: str
    others: tuple[str, ...]
    material: str
    filament: str
    opacity: float | None = None


def _code(text: str) -> str:
    match = _CODE.fullmatch(text.strip())
    return f"#{match.group(1).upper()}" if match else ""


def _opacity(text: str) -> float | None:
    """What a color's last two of eight digits say, None for six."""
    match = _CODE.fullmatch(text.strip())
    return round(int(match.group(2), 16) / 255, 2) if match and match.group(2) else None


# --- the slicers' paint code --------------------------------------------------


def _states(code: str) -> tuple[frozenset[int], bool]:
    """The filaments a painted triangle's code names, and whether part of
    it keeps its part's own (state 0).

    The code is the slicers' TriangleSelector, read from its last hex
    digit to its first: a digit whose two low bits are not 0 splits the
    triangle into that many plus one pieces, each read in turn; one whose
    low bits are 0 is a piece, its state in its two high bits, or, when
    both are set, in the next digit plus 3. A next digit of 15 is not the
    whole of it: the digit after counts on from there, so filament 19 is
    F and then 1."""
    digits = [int(c, 16) for c in reversed(code)]
    states: set[int] = set()
    pos = 0
    pending = 1
    while pending:
        if pos >= len(digits):
            raise _Unreadable("a painted triangle's code ends early")
        digit = digits[pos]
        pos += 1
        pending -= 1
        if digit & 0b11:
            pending += (digit & 0b11) + 1
        elif digit & 0b1100 == 0b1100:
            state = 3
            while True:
                if pos >= len(digits):
                    raise _Unreadable("a painted triangle's code ends early")
                state += digits[pos]
                pos += 1
                if digits[pos - 1] != 15:
                    break
            states.add(state)
        else:
            states.add(digit >> 2)
    return frozenset(states - {0}), 0 in states


@dataclass
class _Painted:
    """What the painted triangles of one part say."""

    triangles: int = 0
    states: set[int] = field(default_factory=set)
    #: Part of a painted triangle keeps the part's own filament.
    keeps_own: bool = False


@dataclass
class _Mesh:
    triangles: int = 0
    #: By part: one part for a Bambu mesh, a volume's index for Prusa's.
    painted: dict[int, _Painted] = field(default_factory=lambda: defaultdict(_Painted))
    components: list[tuple[str | None, int]] = field(default_factory=list)


class _MeshScan:
    """Every `.model` file's objects, streamed: each object's triangles,
    what is painted on them by part, and the components it is made of."""

    def __init__(self, volumes: dict[int, list[int]] | None = None) -> None:
        #: Prusa's volumes, by object id: the first triangle of each,
        #: sorted, so a painted triangle's volume is a bisection.
        self.volumes = volumes or {}
        self.meshes: dict[tuple[str, int], _Mesh] = {}
        self.items: list[int] = []
        self._codes: dict[bytes, tuple[frozenset[int], bool]] = {}

    def scan(self, archive: zipfile.ZipFile, name: str, *, root: bool) -> None:
        current: _Mesh | None = None
        current_id = 0
        tail = b""
        with archive.open(name) as handle:
            while True:
                chunk = handle.read(_CHUNK)
                buf = tail + chunk
                if not chunk:
                    cut = len(buf)
                else:
                    cut = buf.rfind(b">") + 1
                text, tail = buf[:cut], buf[cut:]
                starts = [(m.start(), int(m.group(1))) for m in _OBJECT.finditer(text)]
                bounds = [0, *(start for start, _ in starts), len(text)]
                for index in range(len(bounds) - 1):
                    if index > 0:
                        current_id = starts[index - 1][1]
                        current = self.meshes.setdefault((name, current_id), _Mesh())
                    segment_start, segment_end = bounds[index], bounds[index + 1]
                    if current is None:
                        if root:
                            self._items(text[segment_start:segment_end])
                        continue
                    self._segment(text, segment_start, segment_end, current, current_id, name)
                if root and current is not None:
                    # The build follows the last object.
                    self._items(text[starts[-1][0] if starts else 0 :])
                if not chunk:
                    break

    def _items(self, text: bytes) -> None:
        for match in _ITEM.finditer(text):
            found = _OBJECT_ID.search(match.group(1))
            if found:
                self.items.append(int(found.group(1)))

    def _segment(self, text: bytes, start: int, end: int, mesh: _Mesh, object_id: int, name: str) -> None:
        for match in _COMPONENT.finditer(text, start, end):
            attributes = match.group(1)
            found = _OBJECT_ID.search(attributes)
            if found:
                path = _PATH.search(attributes)
                mesh.components.append(
                    (path.group(1).decode("utf-8", "replace") if path else None, int(found.group(1)))
                )
        firsts = self.volumes.get(object_id)
        pos = start
        index = mesh.triangles
        for match in _PAINT.finditer(text, start, end):
            index += _triangles(text, pos, match.start())
            pos = match.start()
            code = match.group(1)
            if not code:
                continue
            states = self._codes.get(code)
            if states is None:
                states = self._codes[code] = _states(code.decode("ascii"))
            # The triangle the code is on began before it: index - 1.
            part = bisect.bisect_right(firsts, index - 1) - 1 if firsts else 0
            painted = mesh.painted[part]
            painted.triangles += 1
            painted.states |= states[0]
            painted.keeps_own = painted.keeps_own or states[1]
        mesh.triangles = index + _triangles(text, pos, end)


def _triangles(text: bytes, start: int, end: int) -> int:
    """How many triangles begin between `start` and `end`."""
    return text.count(_TRIANGLE, start, end) - text.count(_TRIANGLES, start, end)


# --- the two kinds of project ---------------------------------------------------


@dataclass
class _Part:
    filament: int
    #: A modifier, which uses its filament only where one was set.
    modifier: bool = False
    #: The triangles it holds in its object's mesh, for Prusa's volumes.
    first: int = 0
    last: int = -1


@dataclass
class _Object:
    filament: int
    parts: dict[int, _Part] = field(default_factory=dict)
    #: Filaments a layer range sets.
    ranges: set[int] = field(default_factory=set)
    #: The parts never printed as shapes, whatever their filament: a cut-out,
    #: a modifier, a support blocker or enforcer. A Bambu part by its id, a
    #: Prusa volume by the triangles it holds, first and last.
    helpers: set[int] = field(default_factory=set)
    helper_triangles: list[tuple[int, int]] = field(default_factory=list)


def _number(text: str | None) -> int:
    try:
        return int(text or 0)
    except ValueError:
        return 0


def _xml(archive: zipfile.ZipFile, name: str) -> ET.Element | None:
    if name not in archive.NameToInfo:
        return None
    try:
        return ET.fromstring(archive.read(name))
    except ET.ParseError as e:
        raise _Unreadable(f"{name} is not readable XML ({e})") from None


def _bambu_slots(archive: zipfile.ZipFile) -> list[_Slot]:
    try:
        settings = json.loads(archive.read(BAMBU_CONFIG))
    except ValueError as e:
        raise _Unreadable(f"{BAMBU_CONFIG} is not readable JSON ({e})") from None
    if not isinstance(settings, dict):
        raise _Unreadable(f"{BAMBU_CONFIG} holds no settings")

    def listed(key: str) -> list[str]:
        value = settings.get(key)
        if isinstance(value, list):
            return [str(item) for item in value]
        return str(value).split(";") if value else []

    colours, multi = listed("filament_colour"), listed("filament_multi_colour")
    types, names = listed("filament_type"), listed("filament_settings_id")
    slots = []
    for index, colour in enumerate(colours):
        written = [text for text in (multi[index] if index < len(multi) else "").split() if _code(text)] or [colour]
        codes = [_code(text) for text in written]
        slots.append(
            _Slot(
                codes[0],
                tuple(codes[1:]),
                types[index].strip() if index < len(types) else "",
                names[index].strip() if index < len(names) else "",
                _opacity(written[0]),
            )
        )
    return slots


def _prusa_values(text: str) -> list[str]:
    """`"Prusament PLA";"Generic PETG"` or `#FF8000;#FFFFFF`: one value an
    extruder, a quoted one holding what it likes."""
    values, current, quoted = [], [], False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            values.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    values.append("".join(current).strip())
    return values


def _prusa_slots(archive: zipfile.ZipFile) -> list[_Slot]:
    text = archive.read(PRUSA_CONFIG).decode("utf-8", "replace")
    settings = dict(re.findall(r"^; (\w+) = (.*)$", text, re.M))

    def listed(key: str) -> list[str]:
        return _prusa_values(settings[key]) if settings.get(key) else []

    colours, extruders = listed("filament_colour"), listed("extruder_colour")
    types, names = listed("filament_type"), listed("filament_settings_id")
    count = max(len(colours), len(extruders))
    slots = []
    for index in range(count):
        written = extruders[index] if index < len(extruders) else ""
        if not _code(written) and index < len(colours):
            written = colours[index]
        slots.append(
            _Slot(
                _code(written),
                (),
                types[index] if index < len(types) else "",
                names[index] if index < len(names) else "",
                _opacity(written),
            )
        )
    return slots


def _bambu_objects(archive: zipfile.ZipFile) -> tuple[dict[int, _Object], dict[int, list[int]]]:
    """Each object's filament and its parts', by the object's id in the
    build; and the plates, each with its objects."""
    objects: dict[int, _Object] = {}
    plates: dict[int, list[int]] = {}
    config = _xml(archive, BAMBU_MODEL_CONFIG)
    if config is None:
        return objects, plates
    for element in config.iter("object"):
        own = next((m.get("value") for m in element.findall("metadata") if m.get("key") == "extruder"), None)
        thing = _Object(_number(own))
        for part in element.findall("part"):
            subtype = part.get("subtype", "normal_part")
            if subtype != "normal_part":
                thing.helpers.add(_number(part.get("id")))
            if subtype not in ("normal_part", "modifier_part"):
                continue
            set_to = next((m.get("value") for m in part.findall("metadata") if m.get("key") == "extruder"), None)
            if subtype == "modifier_part" and not _number(set_to):
                continue
            thing.parts[_number(part.get("id"))] = _Part(_number(set_to), modifier=subtype == "modifier_part")
        objects[_number(element.get("id"))] = thing
    for plate in config.iter("plate"):
        number = next((_number(m.get("value")) for m in plate.findall("metadata") if m.get("key") == "plater_id"), 0)
        held = [
            _number(m.get("value"))
            for instance in plate.findall("model_instance")
            for m in instance.findall("metadata")
            if m.get("key") == "object_id"
        ]
        if number:
            plates.setdefault(number, []).extend(held)
    ranges = _xml(archive, BAMBU_LAYER_RANGES)
    if ranges is not None:
        for element in ranges.iter("object"):
            thing = objects.get(_number(element.get("id")))
            if thing is None:
                continue
            for option in element.iter("option"):
                if option.get("opt_key") == "extruder" and _number(option.text):
                    thing.ranges.add(_number(option.text))
    return objects, plates


def _prusa_objects(archive: zipfile.ZipFile) -> dict[int, _Object]:
    objects: dict[int, _Object] = {}
    config = _xml(archive, PRUSA_MODEL_CONFIG)
    if config is None:
        return objects
    for element in config.iter("object"):
        own = next(
            (
                m.get("value")
                for m in element.findall("metadata")
                if m.get("type") == "object" and m.get("key") == "extruder"
            ),
            None,
        )
        thing = _Object(_number(own))
        for index, volume in enumerate(element.findall("volume")):
            values = {m.get("key"): m.get("value") for m in volume.findall("metadata")}
            kind = values.get("volume_type") or ("ParameterModifier" if values.get("modifier") == "1" else "ModelPart")
            if kind != "ModelPart" and volume.get("firstid") and volume.get("lastid"):
                thing.helper_triangles.append((_number(volume.get("firstid")), _number(volume.get("lastid"))))
            if kind not in ("ModelPart", "ParameterModifier"):
                continue
            set_to = _number(values.get("extruder"))
            if kind == "ParameterModifier" and not set_to:
                continue
            thing.parts[index] = _Part(
                set_to,
                modifier=kind == "ParameterModifier",
                first=_number(volume.get("firstid")),
                last=_number(volume.get("lastid")),
            )
        for layer_range in element.iter("range"):
            for m in layer_range.findall("metadata"):
                if m.get("key") == "extruder" and _number(m.get("value")):
                    thing.ranges.add(_number(m.get("value")))
        objects[_number(element.get("id"))] = thing
    return objects


def _tool_changes(archive: zipfile.ZipFile, name: str) -> dict[int, set[int]]:
    """The filaments changed to at a layer, by plate (0: every plate)."""
    changes: dict[int, set[int]] = defaultdict(set)
    root = _xml(archive, name)
    if root is None:
        return changes
    plates = root.findall("plate") or [root]
    for plate in plates:
        info = plate.find("plate_info")
        number = _number(info.get("id")) if info is not None else 0
        for entry in list(plate.iter("layer")) + list(plate.iter("code")):
            if entry.get("type") == _TOOL_CHANGE and _number(entry.get("extruder")):
                changes[number].add(_number(entry.get("extruder")))
    return changes


def _model_names(archive: zipfile.ZipFile) -> tuple[str | None, list[str]]:
    """The root model file, and every other `.model` file."""
    models = [name for name in archive.namelist() if name.lower().startswith("3d/") and name.lower().endswith(".model")]
    root = next((name for name in models if name.lower() == "3d/3dmodel.model"), None)
    return root, [name for name in models if name != root]


def _used_by_part(painted: _Painted | None, own: int, triangles: int | None) -> set[int]:
    """A part's filaments: those painted on it, and its own unless every
    triangle of it is painted with another."""
    if painted is None:
        return {own}
    used = set(painted.states)
    if painted.keeps_own or triangles is None or painted.triangles < triangles:
        used.add(own)
    return used


def _bambu_used(scan: _MeshScan, root: str, objects: dict[int, _Object]) -> dict[int, set[int]]:
    used: dict[int, set[int]] = {}
    ids = scan.items or sorted(objects) or sorted(id_ for file, id_ in scan.meshes if file == root)
    for object_id in ids:
        thing = objects.get(object_id, _Object(0))
        own = thing.filament or 1
        mesh = scan.meshes.get((root, object_id))
        filaments: set[int] = set()
        components = mesh.components if mesh is not None else []
        if components:
            for path, part_id in components:
                part = thing.parts.get(part_id)
                if part is not None and part.modifier:
                    filaments.add(part.filament)
                    continue
                part_filament = (part.filament if part is not None else 0) or own
                file = path.lstrip("/") if path else root
                part_mesh = scan.meshes.get((file, part_id))
                if part_mesh is None:
                    filaments.add(part_filament)
                    continue
                filaments |= _used_by_part(part_mesh.painted.get(0), part_filament, part_mesh.triangles)
            # A part the configuration names but no component holds:
            # its filament counts, as the slicer would print it.
            named = {part_id for _, part_id in components}
            for part_id, part in thing.parts.items():
                if part_id not in named and (part.modifier or part.filament):
                    filaments.add(part.filament or own)
        elif mesh is not None:
            filaments |= _used_by_part(mesh.painted.get(0), own, mesh.triangles)
            filaments |= {part.filament for part in thing.parts.values() if part.filament}
        else:
            filaments.add(own)
        filaments |= thing.ranges
        used[object_id] = filaments
    return used


def _prusa_used(scan: _MeshScan, root: str, objects: dict[int, _Object]) -> dict[int, set[int]]:
    used: dict[int, set[int]] = {}
    ids = scan.items or sorted(objects)
    for object_id in ids:
        thing = objects.get(object_id, _Object(0))
        own = thing.filament or 1
        mesh = scan.meshes.get((root, object_id))
        filaments: set[int] = set()
        if not thing.parts:
            filaments |= _used_by_part(mesh.painted.get(0) if mesh else None, own, mesh.triangles if mesh else None)
        ordered = sorted(thing.parts.items(), key=lambda item: item[1].first)
        for position, (_, part) in enumerate(ordered):
            if part.modifier:
                filaments.add(part.filament)
                continue
            painted = mesh.painted.get(position) if mesh is not None else None
            filaments |= _used_by_part(painted, part.filament or own, part.last - part.first + 1)
        filaments |= thing.ranges
        used[object_id] = filaments
    return used


# --- reading a file ------------------------------------------------------------------


def _reading(archive: zipfile.ZipFile) -> ProjectReading:
    names = archive.NameToInfo
    if BAMBU_CONFIG in names:
        slots = _bambu_slots(archive)
        bambu = True
    elif PRUSA_CONFIG in names:
        slots = _prusa_slots(archive)
        bambu = False
    else:
        return ProjectReading(NONE)
    if len({slot.code for slot in slots if slot.code}) < 2 and not any(slot.others for slot in slots):
        return ProjectReading(ONE)

    root, others = _model_names(archive)
    if root is None:
        raise _Unreadable("it holds no 3D/3dmodel.model")
    if bambu:
        objects, plates = _bambu_objects(archive)
        scan = _MeshScan()
        changes = _tool_changes(archive, BAMBU_LAYER_GCODE)
    else:
        objects, plates = _prusa_objects(archive), {}
        firsts = {
            object_id: [part.first for part in sorted(thing.parts.values(), key=lambda p: p.first)]
            for object_id, thing in objects.items()
            if thing.parts
        }
        scan = _MeshScan(firsts)
        changes = _tool_changes(archive, PRUSA_LAYER_GCODE)
    scan.scan(archive, root, root=True)
    for name in others:
        scan.scan(archive, name, root=False)
    used = (_bambu_used if bambu else _prusa_used)(scan, root, objects)

    plate_of: dict[int, list[int]] = defaultdict(list)
    for number, held in sorted(plates.items()):
        for object_id in held:
            plate_of[object_id].append(number)
    for number, filaments in changes.items():
        for object_id in used:
            if number == 0 or number in plate_of.get(object_id, ()):
                used[object_id] |= filaments

    known = set(range(1, len(slots) + 1))
    shown = {slot for filaments in used.values() for slot in filaments if slot in known and slots[slot - 1].code}
    codes = {code for slot in shown for code in (slots[slot - 1].code, *slots[slot - 1].others)}
    if len(codes) < 2:
        return ProjectReading(ONE)

    # Colours that meet on one object are printed together: joined
    # into groups, numbered in the order of their first filament.
    group: dict[int, int] = {}

    def find(slot: int) -> int:
        while group.get(slot, slot) != slot:
            slot = group[slot]
        return slot

    for filaments in used.values():
        meeting = sorted(filaments & shown)
        for slot in meeting[1:]:
            group[find(slot)] = find(meeting[0])
    met = {slot for filaments in used.values() if len(filaments & shown) > 1 for slot in filaments & shown}
    numbers: dict[int, int] = {}
    for slot in sorted(met):
        numbers.setdefault(find(slot), len(numbers) + 1)

    colours = []
    for slot in sorted(shown):
        held = sorted(
            {
                plate
                for object_id, filaments in used.items()
                if slot in filaments
                for plate in plate_of.get(object_id, ())
            }
        )
        found = slots[slot - 1]
        colours.append(
            ProjectColour(
                slot=slot,
                code=found.code,
                others=found.others,
                material=found.material,
                filament=found.filament,
                plates=tuple(held),
                together=numbers.get(find(slot)) if slot in met else None,
                opacity=found.opacity,
            )
        )
    return ProjectReading(COLOURS, tuple(colours))


@dataclass(frozen=True)
class ProjectParts:
    """What a slicer project says of its parts, for the 3D view
    (rendering/threemf_view.py)."""

    bambu: bool
    objects: dict[int, _Object]
    #: The plate each build item is printed on, by its object and its place
    #: among that object's items; an item on none is not here.
    plate_of: dict[tuple[int, int], int]


def project_parts(archive: zipfile.ZipFile) -> ProjectParts | None:
    """The project's parts, or None for a file that is no slicer project,
    or one whose settings cannot be read: the 3D view draws it all the same,
    in gray."""
    try:
        if BAMBU_CONFIG in archive.NameToInfo:
            objects, _plates = _bambu_objects(archive)
            return ProjectParts(True, objects, _bambu_plate_of(archive))
        if PRUSA_CONFIG in archive.NameToInfo:
            return ProjectParts(False, _prusa_objects(archive), {})
    except (_Unreadable, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        pass
    return None


def _bambu_plate_of(archive: zipfile.ZipFile) -> dict[tuple[int, int], int]:
    config = _xml(archive, BAMBU_MODEL_CONFIG)
    plate_of: dict[tuple[int, int], int] = {}
    for plate in config.iter("plate") if config is not None else ():
        number = next((_number(m.get("value")) for m in plate.findall("metadata") if m.get("key") == "plater_id"), 0)
        for instance in plate.findall("model_instance"):
            values = {m.get("key"): m.get("value") for m in instance.findall("metadata")}
            if number and values.get("object_id"):
                plate_of[_number(values["object_id"]), _number(values.get("instance_id"))] = number
    return plate_of


def read_project_colours(path: Path | str) -> ProjectReading:
    """What the `.3mf` at `path` says of the colours its print uses. Raises
    the OSError of a file the share would not let be read, or that went."""
    try:
        with zipfile.ZipFile(path) as archive:
            return _reading(archive)
    except _Unreadable as e:
        return ProjectReading(UNREADABLE, detail=str(e))
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as e:
        return ProjectReading(UNREADABLE, detail=f"{type(e).__name__}: {e}"[:300])
    except RuntimeError as e:
        # zipfile's answer for an encrypted member; anything else is ours.
        if "encrypted" not in str(e):
            raise
        return ProjectReading(UNREADABLE, detail=str(e)[:300])


def read_in_worker(path: str, ext: str = "3mf") -> ProjectReading | OSError:
    """read_project_colours, as a reader's worker calls it
    (execution/colour_reading.py, model_checks._Reader): the share's
    OSError handed back rather than raised, so the parent can tell a file
    gone or refused from one it could not make sense of."""
    del ext
    try:
        return read_project_colours(path)
    except OSError as e:
        return e
