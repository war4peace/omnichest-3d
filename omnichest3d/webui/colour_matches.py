"""A project's colors matched with the Filament Manager (architecture.md, "A
project's colors"): what the colours pop-up and the model's page show.

Nothing here reads a file or asks Spoolman. `build` takes the colours the
database keeps for one model (library_db.colours_of_models), the Spoolman
read the copy holds (spoolman.Inventory, or None), the three settings, and
what the pop-up's boxes say, and returns what the template draws. The rules:

- **Stock**: a filament counts when a spool of it is not Empty; a filament
  with no spool at all is never shown; one of several colours never matches a
  colour of one.
- **The same and close**: within COLOUR_SAME is the same colour, every such
  filament offered; else within COLOUR_CLOSE, up to three, nearest first;
  else nothing, which the pop-up writes *N/A*.
- **Printed together or apart**: colours in one group meet on one object and
  are matched in one material, the group's Material box, which starts at the
  file's; a colour printed apart is matched in any material, the file's first
  among those as close. Two materials are one when their names are, case and
  spaces aside, or when a line of MATERIALS_ALIKE holds both.
- **A colour of several colours** is shown split, and nothing is recommended
  for it.
- **Picks**: every filament with a spool may be picked, the recommendations
  first, then the rest nearest first. A pick that is not recommended carries
  the warning triangle, whose text says why: not close, with the difference;
  a material that may not bond well with the one it meets; its spools all
  empty.
- **Plates**: each colour says its plates, and the Plate box shows one
  plate's colours.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from omnichest3d import colour_difference, spoolman
from omnichest3d.settings import material_key
from omnichest3d.webui import filament_list

SAME = "same"
CLOSE = "close"
NONE = "none"
SPLIT = "split"
#: A color as the 3D view sends one.
_CODE = re.compile(r"#[0-9A-Fa-f]{6}")
#: The words by which a filament's name, material or color family says that
#: light passes through it.
_TRANSLUCENT = re.compile(r"\b(?:translucent|transparent|clear)\b", re.IGNORECASE)
#: How opaque the 3D view draws such a filament when nothing says how
#: opaque it is.
TRANSLUCENT_OPACITY = 0.25
#: The least opaque a color is drawn, and set on the 3D view: at less, a
#: part could not be seen.
LEAST_OPACITY = 0.1
#: The most close filaments offered for a colour.
CLOSE_OFFERED = 3
#: The order of a filament's spools in its line: in use first.
_STATE_ORDER = {"opened": 0, "unopened": 1, "ordered": 2}


@dataclass(frozen=True)
class Filament:
    """A Spoolman filament as the pop-up offers it."""

    id: int
    #: Its brand and name, "Bambu Lab PLA Basic Red".
    name: str
    #: Spoolman's word for its material, "" for none.
    material: str
    #: Its material's group (Materials.of).
    kind: str
    colours: tuple[filament_list.Colour, ...]
    #: Whether a spool of it is not Empty.
    in_stock: bool
    #: Its spools in a line: "2 spools: Opened 230 g, Unopened full".
    spools: str
    #: Its brand, and its own name without it, as a template keeps them.
    brand: str = ""
    own_name: str = ""
    #: Rebuilt from a template's copy: deleted in Spoolman.
    gone: bool = False
    #: A saved print's own colour, no Spoolman filament.
    outside: bool = False
    #: A colour picked on the 3D view with no filament behind it.
    bare: bool = False
    #: How opaque the 3D view draws it (drawn_opacity). The Filament Manager
    #: and the pop-up show what Spoolman says, in `colours`.
    opacity: float = 1.0

    @property
    def several(self) -> bool:
        return len(self.colours) > 1

    @property
    def translucent(self) -> bool:
        return any(colour.opacity < 1 for colour in self.colours)

    def difference(self, code: str) -> float | None:
        """How far its colour looks from `code`; None when it has none,
        or several."""
        if len(self.colours) != 1:
            return None
        return colour_difference.difference(code, self.colours[0].rgb)


class Materials:
    """Which materials count as the same: a name's group is its line's
    first name, or the name itself."""

    def __init__(self, lines: tuple[tuple[str, ...], ...]) -> None:
        self._group: dict[str, str] = {}
        self._label: dict[str, str] = {}
        for names in lines:
            first = material_key(names[0])
            self._label[first] = ", ".join(names)
            for name in names:
                self._group.setdefault(material_key(name), first)

    def of(self, name: str) -> str:
        key = material_key(name)
        return self._group.get(key, key)

    def label(self, group: str, fallback: str) -> str:
        """The group as the Material box offers it: its line, or the
        material's own name."""
        return self._label.get(group, fallback)

    def first_name(self, group: str, fallback: str) -> str:
        """The group as a sentence names it: its line's first name."""
        label = self._label.get(group)
        return label.split(",")[0].strip() if label else fallback


@dataclass(frozen=True)
class Offer:
    """A filament for a colour, and how far it looks from it."""

    filament: Filament
    #: None for a filament of no colour or several.
    difference: float | None
    recommended: bool


@dataclass(frozen=True)
class MaterialChoice:
    value: str
    label: str


@dataclass
class Group:
    """Colours printed together, and the material they are matched in."""

    number: int
    #: The slots of its colours the pop-up shows, in order.
    slots: list[int]
    material: str
    choices: list[MaterialChoice]
    #: The material as a sentence names it, "PLA".
    named: str


@dataclass
class Match:
    """One colour the print uses, with what the Filament Manager has for
    it."""

    colour: Any
    #: "#RRGGBB" each: the colour, then a split filament's others.
    codes: tuple[str, ...]
    plates: tuple[int, ...]
    group: int | None
    #: SAME, CLOSE, NONE or SPLIT.
    kind: str = NONE
    offered: list[Offer] = field(default_factory=list)
    #: The pick box's lines: the recommendations, then every other
    #: filament with a spool, nearest first.
    options: list[Offer] = field(default_factory=list)
    pick: Offer | None = None
    #: Why the pick is not recommended; none when it is, or there is none.
    reasons: list[str] = field(default_factory=list)

    @property
    def slot(self) -> int:
        return self.colour["slot"]


@dataclass
class Matches:
    matches: list[Match]
    #: Every match, the ones the Plate box leaves out included, for the
    #: picks they keep.
    every: list[Match]
    #: The groups with a colour shown.
    groups: list[Group]
    #: Every group, for the materials the Plate box leaves out.
    every_group: list[Group]
    #: Whether some colour shown is printed apart.
    apart: bool
    plates: list[int]
    plate: int | None
    #: Whether there is a Spoolman read to match against.
    matched: bool


def _text(value: Any) -> str:
    """A value Spoolman holds as words; "" for none."""
    return str(value).strip() if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def plates_of(colour: Any) -> tuple[int, ...]:
    return tuple(int(plate) for plate in str(colour["plates"] or "").split(",") if plate.strip().isdigit())


def codes_of(colour: Any) -> tuple[str, ...]:
    return (colour["code"], *str(colour["others"] or "").split())


def _spools_line(spools: list[dict[str, Any]]) -> str:
    kept = []
    for spool in spools:
        state = filament_list.state_of(spool)
        if state == filament_list.EMPTY:
            continue
        kept.append((spool, state))
    if not kept:
        return "Only empty spools."
    kept.sort(key=lambda item: (_STATE_ORDER.get(item[1].casefold(), 3), item[0].get("id") or 0))
    parts = []
    for spool, state in kept:
        left = filament_list.left_of(spool, state)
        form = _text(filament_list.decoded(spool.get("extra"), "omnichest_format"))
        state = state or "No state"
        if left == filament_list.NOT_KNOWN:
            words = f"{state}, weight left not known"
        elif left == filament_list.FULL:
            words = f"{state}, full"
        else:
            words = " ".join(filter(None, (state, left)))
        parts.append(f"{words} ({form})" if form and form != filament_list.FORMAT_DEFAULT else words)
    count = f"{len(kept)} spool" + ("" if len(kept) == 1 else "s")
    return f"{count}: {', '.join(parts)}."


def drawn_opacity(opacity: float | None, *words: str) -> float:
    """How opaque the 3D view draws a filament: as its color says, or, where
    that says nothing, TRANSLUCENT_OPACITY for one that is translucent by
    any of `words` - its name, material or color family - and solid for
    every other."""
    if opacity is None:
        return TRANSLUCENT_OPACITY if any(_TRANSLUCENT.search(text) for text in words) else 1.0
    return max(LEAST_OPACITY, opacity)


def file_opacity(colour: Any) -> float:
    """drawn_opacity of one of a file's own colors, a row of model_colours."""
    return drawn_opacity(colour["opacity"], colour["filament"], colour["material"])


def _spoolman_opacity(record: dict[str, Any], material: str) -> float:
    """drawn_opacity of a Spoolman filament: its first color's, which is the
    one drawn. Six digits say nothing of it, eight do."""
    codes = filament_list.colour_codes(record)
    said = filament_list.colours(record)[0].opacity if codes and len(codes[0]) == 8 else None
    family = _text(filament_list.decoded(record.get("extra"), "omnichest_color_family"))
    return drawn_opacity(said, _text(record.get("name")), material, family)


def _copied_opacity(pick: Any) -> float:
    """drawn_opacity of a template's copy of a filament, which does not tell
    an opacity of 1 from none."""
    colours = _copied(pick)
    said = colours[0].opacity if colours and colours[0].opacity < 1 else None
    return drawn_opacity(said, pick.name, pick.material)


def filaments_of(inventory: spoolman.Inventory, materials: Materials) -> list[Filament]:
    """The filaments that have a spool, Empty or not."""
    spools: dict[int, list[dict[str, Any]]] = {}
    for spool in inventory.spools:
        owner = spool.get("filament")
        if isinstance(owner, dict) and isinstance(owner.get("id"), int):
            spools.setdefault(owner["id"], []).append(spool)
    found = []
    for record in inventory.filaments:
        fid = record.get("id")
        if not isinstance(fid, int) or fid not in spools:
            continue
        vendor = record.get("vendor")
        brand = _text(vendor.get("name")) if isinstance(vendor, dict) else ""
        name = " ".join(filter(None, (brand, _text(record.get("name"))))) or f"Filament {fid}"
        material = _text(record.get("material"))
        found.append(
            Filament(
                id=fid,
                name=name,
                material=material,
                kind=materials.of(material),
                colours=filament_list.colours(record),
                in_stock=any(filament_list.state_of(spool) != filament_list.EMPTY for spool in spools[fid]),
                spools=_spools_line(spools[fid]),
                brand=brand,
                own_name=_text(record.get("name")),
                opacity=_spoolman_opacity(record, material),
            )
        )
    return found


def _nearest(code: str, filaments: list[Filament], file_kind: str | None) -> list[Offer]:
    """`filaments` nearest first, the file's material first among those
    that look as close, then by name."""
    offers = [Offer(filament, filament.difference(code), recommended=False) for filament in filaments]
    return sorted(
        offers,
        key=lambda offer: (
            offer.difference is None,
            round(offer.difference, 1) if offer.difference is not None else 0.0,
            file_kind is not None and offer.filament.kind != file_kind,
            offer.filament.name.casefold(),
        ),
    )


def _recommend(code: str, stock: list[Filament], same: float, close: float, file_kind: str | None):
    """(kind, offers) for one colour of one colour."""
    near = [
        offer
        for offer in _nearest(code, stock, file_kind)
        if offer.difference is not None and offer.difference <= max(same, close)
    ]
    alike = [Offer(o.filament, o.difference, True) for o in near if o.difference <= same]
    if alike:
        return SAME, alike
    close_ones = [Offer(o.filament, o.difference, True) for o in near if o.difference <= close][:CLOSE_OFFERED]
    return (CLOSE, close_ones) if close_ones else (NONE, [])


def _reasons(match: Match, pick: Offer, group: Group | None, close: float) -> list[str]:
    """Why a pick is not recommended."""
    filament = pick.filament
    reasons = []
    if match.kind == SPLIT:
        reasons.append("The file's filament is of several colors, so nothing is recommended for it.")
    if filament.gone:
        reasons.append("Deleted in Spoolman.")
    if filament.several:
        reasons.append("A filament of several colors.")
    elif not filament.colours:
        reasons.append("Spoolman has no color for it.")
    bonds = group is None or filament.kind == group.material
    if not bonds:
        material = filament.material or "Its material"
        reasons.append(f"{material} may not bond well with the {group.named} it is printed together with.")
    if pick.difference is not None and match.kind != SPLIT:
        if pick.difference > close:
            reasons.append(f"Not close: a difference of {pick.difference:.1f}.")
        elif bonds and filament.in_stock:
            reasons.append(f"Not recommended: a difference of {pick.difference:.1f}.")
    if not filament.in_stock and not filament.gone:
        reasons.append("Its spools are all empty.")
    return reasons


def _number(text: str | None) -> int | None:
    try:
        return int(text) if text not in (None, "") else None
    except ValueError:
        return None


def build(
    colours: list[Any],
    inventory: spoolman.Inventory | None,
    *,
    same: float,
    close: float,
    materials: Materials,
    asked: Mapping[str, str] | None = None,
    ghosts: Mapping[int, Filament] | None = None,
) -> Matches:
    """What the pop-up shows for one model's colours. `asked` is what its boxes sent: `plate`,
    `material_<group>` with `was_<group>` (the material the picks were made in), and `pick_<slot>`,
    a filament's id or "" for none. A colour with no pick asked for has its first recommendation; a
    group whose material changed has its picks made again. `near_<slot>`, which a template asks
    (template_asked), is a code to pick the nearest filament to in the file's colour's place, by the
    same rules, and no pick when none is close. `ghosts` are filaments a template keeps that
    Spoolman no longer holds, offered only where one is the pick asked for."""
    asked = asked or {}
    filaments = filaments_of(inventory, materials) if inventory is not None else []
    stock = [filament for filament in filaments if filament.in_stock and len(filament.colours) == 1]
    by_id = {filament.id: filament for filament in filaments}

    plates = sorted({plate for colour in colours for plate in plates_of(colour)})
    plate = _number(asked.get("plate"))
    plate = plate if plate in plates and len(plates) > 1 else None

    # Each group's material: the box's, else the file's for its first
    # colour. The box offers what is in stock, and the file's.
    groups: dict[int, Group] = {}
    stocked_kinds: dict[str, str] = {}
    for filament in stock:
        if filament.kind and filament.material:
            stocked_kinds.setdefault(filament.kind, filament.material)
    remade: set[int] = set()
    for colour in colours:
        number = colour["together"]
        if number is None or number in groups:
            continue
        file_kind = materials.of(colour["material"] or "")
        kinds = dict(stocked_kinds)
        if file_kind:
            kinds.setdefault(file_kind, colour["material"])
        chosen = asked.get(f"material_{number}")
        chosen = chosen if chosen in kinds else file_kind
        if asked.get(f"was_{number}") not in (None, chosen):
            remade.add(number)
        groups[number] = Group(
            number=number,
            slots=[],
            material=chosen,
            choices=sorted(
                (MaterialChoice(kind, materials.label(kind, name)) for kind, name in kinds.items()),
                key=lambda choice: choice.label.casefold(),
            ),
            named=materials.first_name(chosen, kinds.get(chosen, chosen)),
        )

    every = []
    for colour in colours:
        group = groups.get(colour["together"]) if colour["together"] is not None else None
        match = Match(colour=colour, codes=codes_of(colour), plates=plates_of(colour), group=colour["together"])
        every.append(match)
        if inventory is None:
            continue
        code = colour["code"]
        file_kind = materials.of(colour["material"] or "")
        allowed = stock if group is None else [f for f in stock if f.kind == group.material]
        if len(match.codes) > 1:
            match.kind = SPLIT
        else:
            match.kind, match.offered = _recommend(code, allowed, same, close, file_kind if group is None else None)
        offered_ids = {offer.filament.id for offer in match.offered}
        others = _nearest(code, [f for f in filaments if f.id not in offered_ids], file_kind)
        match.options = match.offered + others
        wanted = asked.get(f"pick_{match.slot}")
        near = asked.get(f"near_{match.slot}", "")
        if wanted is None and _CODE.fullmatch(near):
            _kind, nearest_ones = _recommend(near, allowed, same, close, file_kind if group is None else None)
            wanted = str(nearest_ones[0].filament.id) if nearest_ones else ""
        if wanted is None or (group is not None and group.number in remade):
            match.pick = match.offered[0] if match.offered else None
        else:
            number = _number(wanted)
            picked = by_id.get(number or -1)
            match.pick = next((offer for offer in match.options if picked and offer.filament.id == picked.id), None)
            ghost = (ghosts or {}).get(number or -1) if picked is None else None
            if ghost is not None:
                match.pick = Offer(ghost, ghost.difference(code), recommended=False)
                match.options = [*match.options, match.pick]
        if match.pick is not None and not match.pick.recommended:
            match.reasons = _reasons(match, match.pick, group, close)

    shown = [match for match in every if plate is None or not match.plates or plate in match.plates]
    for match in shown:
        if match.group is not None:
            groups[match.group].slots.append(match.slot)
    return Matches(
        matches=shown,
        every=every,
        groups=[group for group in groups.values() if group.slots],
        every_group=list(groups.values()),
        apart=any(match.group is None for match in shown),
        plates=plates if len(plates) > 1 else [],
        plate=plate,
        matched=inventory is not None,
    )


# --- colour templates ------------------------------------------------------


def copied_colours(filament: Filament) -> str:
    """A filament's colours as a template's copy keeps them."""
    return " ".join(f"{colour.rgb}:{colour.opacity:g}" for colour in filament.colours)


def _copied(pick: Any) -> tuple:
    """A template's copy of a pick's colours, as a filament has them."""
    colours = []
    for part in pick.colours.split():
        code, _, opacity = part.partition(":")
        try:
            colours.append(filament_list.Colour(code.upper(), float(opacity or 1)))
        except ValueError:
            continue
    return tuple(colours)


#: What a template from a print says of a colour no Spoolman filament
#: had.
NOT_IN_SPOOLMAN = "Not in your Filament Manager."
#: What stands in a filament's place for a colour picked without one.
NO_FILAMENT = "No filament"


def bare_code(pick: Any) -> str:
    """The code of a colour picked on the 3D view with no filament, ""
    for any other pick. A saved print's own colour has its filament's
    name or material."""
    if pick.filament_id is not None or not pick.colours or pick.name or pick.brand or pick.material:
        return ""
    return f"#{pick.colours.split()[0].split(':')[0].upper()}"


def _changed(pick: Any) -> bool:
    """Whether a colour with no filament is another than the file's: the
    file's own, saved beside one that was picked, asks for nothing."""
    code = bare_code(pick)
    return bool(code) and code != pick.file_code.split(" ")[0].upper()


def outside_of(pick: Any, materials: Materials) -> Filament:
    """A saved print's own colour and filament name, where Spoolman had no
    filament of that colour, or a colour picked on the 3D view, which has
    none."""
    if bare_code(pick):
        return Filament(
            id=0,
            name=NO_FILAMENT,
            material="",
            kind="",
            colours=_copied(pick),
            in_stock=False,
            spools="",
            bare=True,
            opacity=_copied_opacity(pick),
        )
    return Filament(
        id=0,
        name=pick.name or pick.material,
        material=pick.material,
        kind=materials.of(pick.material),
        colours=_copied(pick),
        in_stock=False,
        spools=NOT_IN_SPOOLMAN,
        own_name=pick.name,
        outside=True,
        opacity=_copied_opacity(pick),
    )


def ghost_of(pick: Any, materials: Materials) -> Filament:
    """A filament as a template's copy has it, for one Spoolman no longer
    holds: shown, and marked deleted."""
    colours = list(_copied(pick))
    return Filament(
        id=pick.filament_id,
        name=" ".join(filter(None, (pick.brand, pick.name))) or f"Filament {pick.filament_id}",
        material=pick.material,
        kind=materials.of(pick.material),
        colours=tuple(colours),
        in_stock=False,
        spools="Deleted in Spoolman.",
        brand=pick.brand,
        own_name=pick.name,
        gone=True,
        opacity=_copied_opacity(pick),
    )


def ghosts_of(
    templates: list[tuple[Any, list[Any]]], inventory: spoolman.Inventory | None, materials: Materials
) -> dict[int, Filament]:
    """Every filament the model's templates pick that Spoolman no longer
    holds, from the templates' copies."""
    held = {record.get("id") for record in inventory.filaments} if inventory is not None else set()
    return {
        pick.filament_id: ghost_of(pick, materials)
        for _template, picks in templates
        for pick in picks
        if pick.filament_id is not None and pick.filament_id not in held
    }


def picks_of(matches: Matches) -> list[Any]:
    """The picks shown, as a template keeps them (library_db.TemplatePick):
    one for each colour, none where there is no pick."""
    from omnichest3d.library_db import TemplatePick

    kept = []
    for match in matches.every:
        file_code = " ".join(match.codes)
        if match.pick is None:
            kept.append(TemplatePick(match.slot, file_code))
            continue
        kept.append(_kept_pick(match.slot, file_code, match.pick.filament))
    return kept


def _kept_pick(slot: int, file_code: str, filament: Filament) -> Any:
    """A filament picked, as a template keeps it: with its copy."""
    from omnichest3d.library_db import TemplatePick

    return TemplatePick(
        slot,
        file_code,
        filament.id,
        copied_colours(filament),
        filament.brand,
        filament.own_name or filament.name,
        filament.material,
    )


def picks_on_view(
    colours: list[Any],
    fields: Mapping[str, str],
    templates: list[tuple[Any, list[Any]]],
    inventory: spoolman.Inventory | None,
    materials: Materials,
) -> list[Any]:
    """The colors the 3D view shows, as a template keeps them. For each of the
    file's colours the view sends one of: `kept_<slot>`, the template it has
    the color from, whose pick is taken over as it is; `filament_<slot>`, a
    filament's id; `colour_<slot>`, a code, with no filament behind it; or
    nothing, for no pick. A filament Spoolman no longer tells of is its code.
    `opacity_<slot>` is how opaque the color was made there, absent for a
    filament's own. ValueError for a code or an opacity that is none."""
    from omnichest3d.library_db import TemplatePick

    by_id = {f.id: f for f in filaments_of(inventory, materials)} if inventory is not None else {}
    of_template = {str(template["id"]): {pick.slot: pick for pick in picks} for template, picks in templates}
    found = []
    for colour in colours:
        slot, file_code = colour["slot"], " ".join(codes_of(colour))
        taken = of_template.get(fields.get(f"kept_{slot}", ""), {}).get(slot)
        filament = by_id.get(_number(fields.get(f"filament_{slot}")) or -1)
        code = fields.get(f"colour_{slot}", "")
        opacity = _opacity_sent(fields.get(f"opacity_{slot}"))
        if taken is not None:
            taken = dataclasses.replace(taken, file_code=file_code)
            found.append(taken if opacity is None else _with_opacity(taken, opacity))
        elif filament is not None:
            found.append(dataclasses.replace(_kept_pick(slot, file_code, filament), opacity=opacity))
        elif code:
            if not _CODE.fullmatch(code):
                raise ValueError(f"{code[:20]} is no color code: # and six digits, each 0 to 9 or A to F.")
            found.append(TemplatePick(slot, file_code, None, f"{code[1:].upper()}:{opacity or 1:g}"))
        else:
            found.append(TemplatePick(slot, file_code))
    return found


def _opacity_sent(text: str | None) -> float | None:
    """An opacity as the 3D view sends one, or None for none sent."""
    if not text:
        return None
    try:
        opacity = float(text)
    except ValueError:
        opacity = 0.0
    if not LEAST_OPACITY <= opacity <= 1:  # nor is NaN between them
        raise ValueError(f"{text[:20]} is no opacity: a number from {LEAST_OPACITY:g} to 1.")
    return round(opacity, 2)


def _with_opacity(pick: Any, opacity: float) -> Any:
    """A template's pick made as opaque: a color with no filament has its
    opacity beside its code, and a missing pick none."""
    if code := bare_code(pick):
        return dataclasses.replace(pick, colours=f"{code[1:]}:{opacity:g}")
    return dataclasses.replace(pick, opacity=opacity) if pick.colours or pick.filament_id is not None else pick


#: The most filaments the 3D view's color box lists at once.
NEAREST_LISTED = 100


def nearest(
    inventory: spoolman.Inventory, materials: Materials, code: str, words: str
) -> tuple[list[Filament], int]:
    """The filaments with a color whose name and material hold every one
    of `words`, nearest to `code` first, those of several colors last, and
    how many there are: the 3D view's color box lists the first
    NEAREST_LISTED. ValueError for a code that is none."""
    colour_difference.lab(code)
    wanted = words.casefold().split()
    found = [
        filament
        for filament in filaments_of(inventory, materials)
        if filament.colours and all(word in f"{filament.name} {filament.material}".casefold() for word in wanted)
    ]
    return [offer.filament for offer in _nearest(code, found, None)[:NEAREST_LISTED]], len(found)


def template_asked(picks: list[Any], colours: list[Any], materials: Materials) -> dict[str, str]:
    """What the pop-up's boxes say for a template's picks: each colour of
    the file today its pick, and each group the material of its first
    pick, so that picks made in another material are its own and not
    warned of (Use, and a template's warnings)."""
    by_slot = {pick.slot: pick for pick in picks}
    asked: dict[str, str] = {}
    for colour in colours:
        pick = by_slot.get(colour["slot"])
        if pick is None:
            continue
        group = colour["together"]
        if group is not None and f"material_{group}" not in asked and pick.material:
            asked[f"material_{group}"] = asked[f"was_{group}"] = materials.of(pick.material)
        if _changed(pick):
            # Picked with no filament: the nearest one to it, not to the
            # file's colour.
            asked[f"near_{colour['slot']}"] = bare_code(pick)
            continue
        if pick.filament_id is None and pick.colours:
            # A print's own colour, or the file's: its box keeps its first
            # recommendation.
            continue
        asked[f"pick_{colour['slot']}"] = str(pick.filament_id) if pick.filament_id is not None else ""
    return asked


@dataclass
class TemplateShown:
    """A template as the pop-up lists it."""

    id: int
    #: Its name, or its picks' names in its place.
    label: str
    #: Each pick's filament, None where there is none, by slot.
    picks: list[Filament | None]
    printed_at: str | None
    #: Why any of its picks would not be recommended today, each prefixed
    #: with its filament: the warning triangle's text.
    reasons: list[str]
    #: Made for an earlier version of the file.
    earlier: bool
    #: Whether this account may delete it: its maker, or an admin.
    deletable: bool
    #: Added by a saved print: when its file was saved, and its job's id
    #: while the print archive still holds it.
    from_print_saved: str | None = None
    from_print_job: int | None = None


def label_of(name: str, picks: list[Any]) -> str:
    if name:
        return name
    return " + ".join(
        pick.name or pick.brand or pick.material or bare_code(pick) or f"Filament {pick.filament_id}"
        for pick in picks
        if pick.filament_id is not None or pick.colours
    )


def templates_shown(
    templates: list[tuple[Any, list[Any]]],
    colours: list[Any],
    inventory: spoolman.Inventory | None,
    *,
    same: float,
    close: float,
    materials: Materials,
    user_id: int | None,
    admin: bool,
    hidden_prints: frozenset[int] = frozenset(),
) -> list[TemplateShown]:
    """The model's templates, each with its warnings as today's Spoolman
    and the settings have them: a pick that would not be recommended,
    deleted in Spoolman or with only Empty spools. `hidden_prints`: the prints
    this account is not shown, which no template links to."""
    today = {(colour["slot"], " ".join(codes_of(colour))) for colour in colours}
    ghosts = ghosts_of(templates, inventory, materials)
    by_id = {f.id: f for f in filaments_of(inventory, materials)} if inventory is not None else {}
    shown = []
    for template, picks in templates:
        reasons: list[str] = []
        if inventory is not None:
            asked = template_asked(picks, colours, materials)
            found = build(colours, inventory, same=same, close=close, materials=materials, asked=asked, ghosts=ghosts)
            own = {pick.slot: pick for pick in picks}
            for match in found.every:
                pick = own.get(match.slot)
                if pick is not None and bare_code(pick):
                    if _changed(pick):
                        # What Use does about it.
                        nearest_one = (
                            f"Use picks the nearest in stock, {match.pick.filament.name}."
                            if match.pick is not None
                            else "No filament in stock is close."
                        )
                        reasons.append(f"{bare_code(pick)}: No filament is picked. {nearest_one}")
                elif pick is not None and pick.filament_id is None and pick.colours:
                    reasons.append(f"{pick.name or pick.material}: {NOT_IN_SPOOLMAN}")
                elif pick is not None and pick.filament_id is not None and match.pick is not None and match.reasons:
                    reasons.append(f"{match.pick.filament.name}: {' '.join(match.reasons)}")
        shown.append(
            TemplateShown(
                id=template["id"],
                label=label_of(template["name"], picks),
                picks=[_shown_pick(pick, by_id, ghosts, inventory, materials) for pick in picks],
                printed_at=template["printed_at"],
                reasons=reasons,
                earlier={(pick.slot, pick.file_code) for pick in picks} != today,
                deletable=admin or (user_id is not None and template["made_by"] == user_id),
                from_print_saved=template["from_print_saved"],
                from_print_job=(
                    None if template["from_print_job_id"] in hidden_prints else template["from_print_job_id"]
                ),
            )
        )
    return shown


def templates_drawn(
    templates: list[tuple[Any, list[Any]]], inventory: spoolman.Inventory | None, materials: Materials
) -> list[dict[str, Any]]:
    """The model's templates as its 3D view's Colors box has them: the name
    the pop-up gives each, and a color for each of the file's filaments, the
    picked filament's first, with its name and how opaque it is drawn: as
    set there, else the filament's own (drawn_opacity). No code where there
    is no pick, or a filament with no color."""
    ghosts = ghosts_of(templates, inventory, materials)
    by_id = {f.id: f for f in filaments_of(inventory, materials)} if inventory is not None else {}
    drawn = []
    for template, picks in templates:
        colours = []
        for pick in picks:
            filament = _shown_pick(pick, by_id, ghosts, inventory, materials)
            colours.append(
                {
                    "filament": pick.slot,
                    "code": f"#{filament.colours[0].rgb}" if filament is not None and filament.colours else "",
                    "name": filament.name if filament is not None else "No pick",
                    "opacity": pick.opacity or (filament.opacity if filament is not None else 1.0),
                }
            )
        drawn.append({"id": template["id"], "label": label_of(template["name"], picks), "colours": colours})
    return drawn


def _shown_pick(pick: Any, by_id: dict, ghosts: dict, inventory: Any, materials: Materials) -> Filament | None:
    """A template's pick as its swatch draws it: the filament as Spoolman
    has it today, or its copy, marked deleted only when Spoolman answered
    without it."""
    if pick.filament_id is None:
        return outside_of(pick, materials) if pick.colours else None
    if pick.filament_id in by_id:
        return by_id[pick.filament_id]
    if inventory is not None:
        return ghosts[pick.filament_id]
    return dataclasses.replace(ghost_of(pick, materials), gone=False, spools="")


def state_of(matches: Matches, read: str) -> list[tuple[str, str]]:
    """What the pop-up shows, as its boxes would send it: what a template's
    buttons send with them, and its links' addresses, so that the pop-up
    drawn after them is the one they were pressed in."""
    state = [("read", read)] if read else []
    if matches.plate is not None:
        state.append(("plate", str(matches.plate)))
    for group in matches.every_group:
        state += [(f"material_{group.number}", group.material), (f"was_{group.number}", group.material)]
    if matches.matched:
        for match in matches.every:
            state.append((f"pick_{match.slot}", str(match.pick.filament.id) if match.pick else ""))
    return state
