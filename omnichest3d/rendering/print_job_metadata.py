"""What a sliced print job says about itself, whatever sliced it.

One shape, three readers. `gcode_metadata.py` builds one of these from a
`.gcode`; `pwmx_metadata.py` builds one from an Anycubic `.pwmx`;
`gcode3mf_metadata.py` from a Bambu sliced `.gcode.3mf`. They
share a type because they share a destination: `print_jobs` is one
table, and `library_db.upsert_print_job` reads these field names off
whatever it is handed.

WHY THE MATERIAL FIELDS ARE NOT CALLED `filament_*`. Three of them used
to be, and a resin job's 5.5 ml would have gone into `filament_cm3`
holding a number nobody could read without also knowing the row's
technology. A millilitre and a cubic centimetre are the same quantity,
so the column was right and only the name was lying - which is the
cheapest kind of wrong to fix and the most expensive to leave, because
the totals line on `/prints` adds these up across a mixed archive.

`filament_mm` kept its name for the opposite reason: a length of
filament is filament and nothing else, and a resin job leaves it NULL.
The same goes for `filament_type`, `_profile`, `_vendor` and `_colour` -
what a `.pwmx` states about its resin is nothing at all.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PIL import Image

#: `print_jobs.technology`, the same two words `packs.print_technology`
#: uses, and the first two of `printers.printer_type`'s. Not 'both': a job
#: ran on one machine.
FDM = "fdm"
RESIN = "resin"


@dataclass(frozen=True)
class PrintedObject:
    """One object on the plate, and how many of it were printed.

    `copies` counts distinct `(id, copy)` pairs rather than `copy`
    values, because PrusaSlicer numbers a repeated object BOTH ways: a
    real 8-up plate here reads `id:0 copy 0` once and `id:1 copy 0..6`
    seven times, which is eight instances and only seven distinct copy
    numbers.
    """

    name: str
    copies: int


@dataclass(frozen=True)
class PrintFilament:
    """A filament a print's parts used, by its number in the project it
    was sliced from (its `slot`, from 1, as rendering/project_colours.py
    numbers a project's colours): its colour as `#RRGGBB`, its material
    and its profile's name, such as "Bambu PLA Basic @BBL X1C". Only
    rendering/gcode3mf_metadata.py reads them."""

    slot: int
    colour: str
    material: str
    name: str


@dataclass(frozen=True)
class PrintJobMetadata:
    """Everything one print job says about itself.

    Every field is optional because every dialect answers a different
    subset, and a file that answers none of it is still a file the
    caller has to do something with. Coverage over the 527 real `.gcode`:
    slicer and print time 100%, objects 97%, the whole settings block
    97%, an embedded preview 87%. Over the 263 real `.pwmx`: printer,
    time, layer height, volume and preview 100%, objects 0% - a resin
    file is rasterised layers, and the names of the things that made
    them are gone by the time it is written.

    `settings` is the raw profile - 386 distinct keys in a PrusaSlicer
    file, 254 of them in every single one; 21 decoded fields in a
    `.pwmx` - kept whole so the named fields above it stay a convenience
    rather than a ceiling. The dataclass is frozen against reassignment,
    not against mutating that dict; treat it as read-only.
    """

    #: FDM or RESIN. Defaulted rather than required because every
    #: `.gcode` in the archive is FDM and the reader that predates this
    #: field builds hundreds of these; a reader for anything else says
    #: so explicitly, and its own test asserts that it does.
    technology: str = FDM

    slicer: str | None = None
    print_seconds: int | None = None

    #: Filament only - see the module docstring.
    filament_mm: float | None = None
    #: Either material, in the unit both are measured in (1 ml = 1 cm³).
    material_cm3: float | None = None
    material_g: float | None = None
    material_cost: float | None = None

    printer_profile: str | None = None
    printer_model: str | None = None
    nozzle_mm: float | None = None
    gcode_flavor: str | None = None
    bed_shape: str | None = None
    max_print_height_mm: float | None = None

    print_profile: str | None = None
    layer_height_mm: float | None = None
    first_layer_height_mm: float | None = None
    infill_percent: float | None = None
    infill_pattern: str | None = None
    perimeters: int | None = None
    supports: bool | None = None
    vase_mode: bool | None = None

    filament_profile: str | None = None
    filament_type: str | None = None
    filament_vendor: str | None = None
    filament_colour: str | None = None
    nozzle_temp_c: int | None = None
    bed_temp_c: int | None = None

    objects: tuple[PrintedObject, ...] = ()
    objects_complete: bool = True
    #: Each filament its parts used, from a sliced 3MF; () from the others.
    filaments: tuple[PrintFilament, ...] = ()
    settings: dict[str, str] = field(default_factory=dict)
    preview: Image.Image | None = None

    @property
    def is_empty(self) -> bool:
        """Nothing was recognised - no slicer, no settings, no objects,
        no picture. A hand-written `.gcode` reads this way, and so does a
        file that is not gcode at all; the two are indistinguishable from
        the outside and the caller decides what that means."""
        return self.slicer is None and not self.settings and not self.objects and self.preview is None
