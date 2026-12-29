"""The Filaments page's List view, drawn from one read of Spoolman
(architecture.md, "The Filaments page").

Nothing here asks Spoolman or keeps anything: `build` takes an
`spoolman.Inventory`, as a fresh read or the heartbeat's copy gives it,
and returns what the template draws. It is the one place that says what
Spoolman's records mean on the page:

- **One row per filament, its spools stacked in one cell**, one line per
  spool, and identical spools on one line as "2×". Spools join only when
  everything their line shows is the same, their format among it.
- **States**: the State field's Ordered, Unopened or Opened, and Empty
  for a spool archived in Spoolman.
- **The search** (webui/filament_search.py): the filament keys and the
  words on their own keep or drop a row, and the spool keys keep or drop
  each spool before its lines are drawn, so "2×" counts the spools the
  search leaves. A row with no spool left goes. The box opens with
  `state:!empty`, so Empty spools are shown only when it asks.
- **Weights**: an Ordered or Unopened spool with no weight is full; an
  Opened one with nothing used is "not known", as is any other with no
  weight.
- **A spool with no Format is a Spool**, and **Dry first** on its
  filament or on itself marks its line.
- **A filament with no spool is never shown**; the counts' (?) says how
  many.
- **The one-value rule**: a column empty, or holding one value, for
  everything the Spoolman holds is left out. Empty spools and filaments
  with no spool count, so what is shown never makes a column come or go.
  Name and Spools always show.
- **The household's own fields** follow the tool's columns: every field
  Spoolman holds that is not one of the setup's.
- **The headings sort**, Material, then Brand, then Name to start with; a
  blank sorts last either way.
- **The controls**, Material, Colour, Brand, State and Dry first, offer
  the values of everything read, each with how many it holds: filaments
  for the first three, spools for State. A control with one value to
  offer is left out.
- **By color family** puts the same rows under their family's heading, in
  the families' order, a family the setup's list lacks after them A to Z,
  and a filament with none under "Unknown", last. Each heading keeps the
  List's order.

What Spoolman holds is text. The template escapes it as every page
does; a colour reaches a style attribute only as six or eight hex
digits, and a maker's page is a link only when it starts with http://
or https://.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from omnichest3d import spoolman
from omnichest3d.webui.filament_search import FilamentQuery
from omnichest3d.webui.search_query import exactly

#: A spool archived in Spoolman.
EMPTY = "Empty"
#: What a spool with no Format is.
FORMAT_DEFAULT = "Spool"
NOT_KNOWN = "not known"
FULL = "full"
#: The order of a filament's lines: in use first, archived last.
_STATE_ORDER = {"opened": 0, "unopened": 1, "ordered": 2}
#: The setup's keys, which are the tool's columns and lines, never the
#: household's own.
_TOOLS = {entity: {f.key for f in spoolman.SETUP_FIELDS if f.entity == entity} for entity in spoolman.ENTITIES}
_HEX = re.compile(r"[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?")
#: The starting order.
DEFAULT_SORT = "material"
#: The State control's choice that the box opens with.
ALL_BUT_EMPTY = "!empty"
#: Own fields whose values a word on its own searches.
_WORDED = ("text", "choice")
#: The heading of the filaments with no color family, last.
UNKNOWN = "Unknown"
#: Each color family's place: the setup's list, in its order.
_FAMILY_PLACE = {family.casefold(): place for place, family in enumerate(spoolman.COLOUR_FAMILIES)}


@dataclass(frozen=True)
class Shown:
    """One value as the page shows it."""

    #: The words; "" for nothing.
    text: str = ""
    #: What it sorts by: folded text or a number; None sorts last.
    sort: Any = None
    #: An ISO moment the page writes as the reader's date.
    date: str = ""

    @property
    def blank(self) -> bool:
        return not self.text and not self.date


NOTHING = Shown()


@dataclass(frozen=True)
class Colour:
    #: Six hex digits, upper case.
    rgb: str
    #: 0 to 1, from the colour's alpha (a translucent filament).
    opacity: float


@dataclass(frozen=True)
class Column:
    #: What `?sort=` names it by.
    key: str
    heading: str
    #: "filament" for one value a row; "spool" for one value a line.
    level: str
    numeric: bool = False
    sortable: bool = True


@dataclass(frozen=True)
class SpoolMore:
    """One spool's part of a row that unfolds."""

    state: str
    bought: str
    shop: str
    #: Spoolman's First used, the day the spool was opened.
    opened: str
    emptied: str
    comment: str

    @property
    def anything(self) -> bool:
        return any((self.bought, self.shop, self.opened, self.emptied, self.comment))

    @property
    def heading(self) -> str:
        """ "Opened spool", or "Spool" for one with no state."""
        return f"{self.state} spool" if self.state else "Spool"

    @property
    def parts(self) -> list[tuple[str, str, str]]:
        """What the unfolded line says of it, each part as the words
        before its date, the date (ISO, "" for none) and the words after:
        *bought 01.12.2026 at 3DJake, opened 02.12.2026, "Tangled"*."""
        parts = []
        if self.bought:
            parts.append(("bought", self.bought, f"at {self.shop}" if self.shop else ""))
        elif self.shop:
            parts.append((f"bought at {self.shop}", "", ""))
        if self.opened:
            parts.append(("opened", self.opened, ""))
        if self.emptied:
            parts.append(("emptied", self.emptied, ""))
        if self.comment:
            parts.append((f"“{self.comment}”", "", ""))
        return parts


@dataclass
class Line:
    """One line of a row's Spools cell: one spool, or several alike."""

    state: str
    left: str
    dry: bool
    #: Spool-level column key -> its value on this line.
    values: dict[str, Shown]
    spool_ids: list[int] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.spool_ids)

    @property
    def left_known(self) -> bool:
        return self.left != NOT_KNOWN


@dataclass(frozen=True)
class ShownSpool:
    """One spool the search leaves, as its line and its unfolded part
    say it: what Export writes a row of."""

    state: str
    left: str
    #: The weight left in grams when `left` is one, else None.
    remaining: float | None
    dry: bool
    #: Spool-level column key -> its value.
    values: dict[str, Shown]
    more: SpoolMore


@dataclass
class Row:
    filament_id: int
    colours: tuple[Colour, ...]
    #: Filament-level column key -> its value.
    values: dict[str, Shown]
    lines: list[Line]
    maker_page: str
    maker_page_linked: bool
    comment: str
    #: Its spools the search leaves, in the lines' order.
    spools: list[ShownSpool]
    #: The colours as Spoolman holds them, six or eight hex digits each.
    colour_codes: tuple[str, ...] = ()

    @property
    def spools_more(self) -> list[SpoolMore]:
        return [spool.more for spool in self.spools]

    @property
    def translucent(self) -> bool:
        return any(colour.opacity < 1 for colour in self.colours)

    @property
    def anything_more(self) -> bool:
        return bool(self.maker_page or self.comment or any(s.anything for s in self.spools_more))


@dataclass(frozen=True)
class Option:
    """One value a control offers."""

    value: str
    #: Filaments holding it, or spools for State.
    count: int

    @property
    def written(self) -> str:
        """As the box takes it: a value that starts with "!" is written
        with two, the grammar's one escape."""
        return exactly(self.value)


@dataclass(frozen=True)
class Control:
    """A filter control: a key the box takes, and the values it offers."""

    key: str
    label: str
    options: tuple[Option, ...]

    def picked(self, query: FilamentQuery) -> str | None:
        """What the control shows for `query`: "" for All, an option's
        value, ALL_BUT_EMPTY, or None for what it cannot show."""
        if self.key == "state":
            terms = query.of("state")
            if len(terms) == 1 and terms[0].negated and terms[0].text.casefold() == EMPTY.casefold():
                return ALL_BUT_EMPTY
        return query.chosen(self.key, [option.value for option in self.options])


@dataclass(frozen=True)
class Family:
    """One heading of By color family, and its filaments."""

    name: str
    rows: tuple[Row, ...]


@dataclass
class FilamentList:
    rows: list[Row]
    #: The columns shown after the swatch, in the page's order, Spools
    #: among them; the admins' Spoolman column is the template's.
    columns: list[Column]
    swatch: bool
    sort: str
    version: str
    #: Everything read, the hidden included.
    filaments: int
    spools: int
    #: Filaments with no spool, never shown.
    no_spool: int
    #: Material, Colour, Brand and State, those with values to choose
    #: between.
    controls: list[Control]
    #: Every column the page could show, the one-value rule not applied:
    #: what Export names its columns after.
    every_column: list[Column]
    #: Whether Dry first is on some spools and off others, and so offered.
    dry_control: bool
    #: Whether this Spoolman keeps fields of its own, and which of the
    #: setup's it lacks.
    keeps_fields: bool
    missing_fields: tuple[str, ...]
    #: Spoolman's currency, which a card writes after a price.
    currency: str = ""

    def is_sorted_by(self, key: str) -> bool:
        return self.sort.lstrip("-") == key

    @property
    def descending(self) -> bool:
        return self.sort.startswith("-")

    @property
    def families(self) -> list[Family]:
        """The rows under their color family's heading: the setup's
        families in its order, any other A to Z after them, and the
        filaments with none under "Unknown", last; a family named
        Unknown joins them. Each keeps the List's order."""
        grouped: dict[str, list[Row]] = {}
        for row in self.rows:
            name = row.values["color"].text
            grouped.setdefault(UNKNOWN if name.casefold() in ("", UNKNOWN.casefold()) else name, []).append(row)
        return [
            Family(name, tuple(grouped[name]))
            for name in sorted(grouped, key=lambda n: (n == UNKNOWN, *family_rank(n)))
        ]

    @property
    def card_facts(self) -> list[Column]:
        """The filament's columns a card writes on the line under its
        name: those the one-value rule keeps, less Name, which heads it,
        and Colour, which heads its family."""
        return [c for c in self.columns if c.level == "filament" and c.key not in ("name", "color")]

    @property
    def card_spool_facts(self) -> list[Column]:
        """The spool's columns a card writes on each spool's line."""
        return [c for c in self.columns if c.level == "spool" and c.key != "spools"]


# --- reading Spoolman's values ----------------------------------------------


def decoded(extra: Any, key: str) -> Any:
    """An extra field's value: Spoolman keeps each as JSON text. One that
    is not JSON is taken as it is."""
    raw = extra.get(key) if isinstance(extra, dict) else None
    if raw is None or raw == "":
        return None
    try:
        return json.loads(raw)
    except TypeError, ValueError:
        return raw


def _text(value: Any) -> str:
    """A value as words: a list as its items, "" for none."""
    if value is None or isinstance(value, (dict, bool)):
        return ""
    if isinstance(value, list):
        return ", ".join(word for word in (_text(item) for item in value) if word)
    return str(value).strip()


def _number(value: Any) -> float | None:
    """A number Spoolman holds, or None for none. JSON allows an integer
    of any length, and one past a float's range is no number here, nor is
    an infinity or a NaN."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _plain(text: str) -> Shown:
    return Shown(text, text.casefold()) if text else NOTHING


def grams(weight: float) -> str:
    return f"{weight:,.0f} g"


def _moment(value: Any) -> Shown:
    """A date Spoolman holds (ISO 8601), written for the reader."""
    text = _text(value)
    return Shown(text[:10], text, date=text) if text else NOTHING


def colour_codes(filament: dict[str, Any]) -> tuple[str, ...]:
    """A filament's colours as Spoolman holds them, upper case: one to
    three, anything that is not six or eight hex digits left out."""
    raw = filament.get("multi_color_hexes") or filament.get("color_hex") or ""
    parts = (part.strip().lstrip("#") for part in str(raw).split(","))
    return tuple(part.upper() for part in parts if _HEX.fullmatch(part))


def colours(filament: dict[str, Any]) -> tuple[Colour, ...]:
    """A filament's colours, each with its opacity."""
    return tuple(
        Colour(code[:6], round(int(code[6:8], 16) / 255 if len(code) == 8 else 1.0, 2))
        for code in colour_codes(filament)
    )


def _own_value(definition: dict[str, Any], value: Any) -> Shown:
    """A household's own field's value, by its kind."""
    if value is None or value == "" or value == []:
        return NOTHING
    kind = definition.get("field_type")
    if kind == "boolean":
        return Shown("Yes", 1) if value is True else Shown("No", 0) if value is False else _plain(_text(value))
    if kind == "datetime":
        return _moment(value)
    number = _number(value) if kind in ("integer", "float") else None
    if number is not None:
        return Shown(f"{value:,}" if kind == "integer" else f"{value:g}", number)
    return _plain(_text(value))


def state_of(spool: dict[str, Any]) -> str:
    """Empty for a spool archived in Spoolman, else its State."""
    if spool.get("archived"):
        return EMPTY
    return _text(decoded(spool.get("extra"), "omnichest_state"))


def left_of(spool: dict[str, Any], state: str) -> str:
    """The weight left as the line says it."""
    if state == EMPTY:
        return ""
    remaining = _number(spool.get("remaining_weight"))
    if state.casefold() == "opened" and not _number(spool.get("used_weight")):
        return NOT_KNOWN
    if remaining is None:
        return FULL if state.casefold() in ("ordered", "unopened") else NOT_KNOWN
    return grams(remaining)


def family_rank(family: str) -> tuple[int, str]:
    """Where a color family goes: the setup's in its order, any other A
    to Z after them."""
    folded = family.casefold()
    return _FAMILY_PLACE.get(folded, len(_FAMILY_PLACE)), folded


def _state_rank(state: str) -> tuple[int, str]:
    folded = state.casefold()
    if folded in _STATE_ORDER:
        return _STATE_ORDER[folded], ""
    if state == EMPTY:
        return 5, ""
    return (3, folded) if state else (4, "")


# --- the one-value rule ------------------------------------------------------


def shows(values: list[Shown]) -> bool:
    """Whether a column with these values, one for each record the
    Spoolman holds, is shown: not when every one is blank, nor when
    every one is the same."""
    distinct = {(value.text, value.date) for value in values}
    if not distinct or distinct == {("", "")}:
        return False
    return len(distinct) > 1


# --- the list ----------------------------------------------------------------


def _filament_values(filament: dict[str, Any], own: list[dict[str, Any]]) -> dict[str, Shown]:
    vendor = filament.get("vendor")
    diameter = _number(filament.get("diameter"))
    weight = _number(filament.get("weight"))
    values = {
        "brand": _plain(_text(vendor.get("name")) if isinstance(vendor, dict) else ""),
        "name": _plain(_text(filament.get("name"))),
        "material": _plain(_text(filament.get("material"))),
        "color": _plain(_text(decoded(filament.get("extra"), "omnichest_color_family"))),
        "diameter": Shown(f"{diameter:g} mm", diameter) if diameter is not None else NOTHING,
        "weight": Shown(grams(weight), weight) if weight is not None else NOTHING,
    }
    for definition in own:
        values[f"filament.{definition['key']}"] = _own_value(
            definition, decoded(filament.get("extra"), definition["key"])
        )
    return values


def _spool_values(spool: dict[str, Any], filament: dict[str, Any], own: list[dict[str, Any]]) -> dict[str, Shown]:
    price = _number(spool.get("price"))
    if price is None:
        price = _number(filament.get("price"))
    values = {
        "format": _plain(_text(decoded(spool.get("extra"), "omnichest_format")) or FORMAT_DEFAULT),
        "where": _plain(_text(spool.get("location"))),
        "price": Shown(f"{price:,.2f}", price) if price is not None else NOTHING,
    }
    for definition in own:
        values[f"spool.{definition['key']}"] = _own_value(definition, decoded(spool.get("extra"), definition["key"]))
    return values


def _own(fields: tuple[dict[str, Any], ...], entity: str) -> list[dict[str, Any]]:
    """A household's own fields of `entity`, in Spoolman's order."""
    own = [f for f in fields if isinstance(f.get("key"), str) and f["key"] not in _TOOLS[entity]]
    return sorted(own, key=lambda f: f.get("order") if isinstance(f.get("order"), int) else 0)


def _dry(extra: Any) -> bool:
    return decoded(extra, "omnichest_dry_first") is True


def _spool_more(spool: dict[str, Any], state: str) -> SpoolMore:
    extra = spool.get("extra")
    return SpoolMore(
        state=state,
        bought=_moment(decoded(extra, "omnichest_bought")).date,
        shop=_text(decoded(extra, "omnichest_shop")),
        opened=_moment(spool.get("first_used")).date,
        emptied=_moment(decoded(extra, "omnichest_emptied")).date,
        comment=_text(spool.get("comment")),
    )


def _words(values: dict[str, Shown], keys: list[str], comment: str) -> list[str]:
    """What a word on its own looks at in one filament or spool."""
    return [text for text in (*(values[key].text for key in keys), comment) if text]


def build(inventory: spoolman.Inventory, *, sort: str = "", query: FilamentQuery | None = None) -> FilamentList:
    """The List view of what `inventory` holds that `query` keeps (all of
    it with no query), sorted by `sort` (a column's key, "-" before it
    for the other way), else Material, Brand and Name."""
    own_filament = _own(inventory.filament_fields, "filament")
    own_spool = _own(inventory.spool_fields, "spool")

    filaments: dict[int, dict[str, Any]] = {}
    for filament in inventory.filaments:
        if isinstance(filament.get("id"), int):
            filaments[filament["id"]] = filament
    spools_of: dict[int, list[dict[str, Any]]] = {}
    for spool in inventory.spools:
        filament = spool.get("filament")
        if not isinstance(filament, dict) or not isinstance(filament.get("id"), int):
            continue
        # A filament added since the filament list was read arrives with
        # its spool.
        filaments.setdefault(filament["id"], filament)
        spools_of.setdefault(filament["id"], []).append(spool)

    filament_values = {fid: _filament_values(f, own_filament) for fid, f in filaments.items()}
    spool_values = {
        id(spool): _spool_values(spool, filaments[fid], own_spool)
        for fid, spools in spools_of.items()
        for spool in spools
    }

    every_column = _every_column(inventory, own_filament, own_spool)
    columns = _columns(every_column, filament_values, list(spool_values.values()))
    swatch = shows([_plain(",".join(f"{c.rgb}{c.opacity}" for c in colours(f))) for f in filaments.values()])
    query = query if query is not None else FilamentQuery()
    filament_words = [f"filament.{d['key']}" for d in own_filament if d.get("field_type") in _WORDED]
    spool_words = [f"spool.{d['key']}" for d in own_spool if d.get("field_type") in _WORDED]

    rows: list[Row] = []
    for fid, filament in filaments.items():
        values_of_filament = filament_values[fid]
        diameter = values_of_filament["diameter"].sort
        if not query.keeps_filament(
            {key: values_of_filament[key].text for key in ("brand", "name", "material", "color")}
            | {"diameter": f"{diameter:g}" if diameter is not None else ""}
        ):
            continue
        filament_dry = _dry(filament.get("extra"))
        spools = [
            spool
            for spool in sorted(
                spools_of.get(fid, []),
                key=lambda s: (_state_rank(state_of(s)), s.get("id") if isinstance(s.get("id"), int) else 0),
            )
            if query.keeps_spool(
                {
                    "state": state_of(spool),
                    "dry": "yes" if filament_dry or _dry(spool.get("extra")) else "no",
                    "format": spool_values[id(spool)]["format"].text,
                    "where": spool_values[id(spool)]["where"].text,
                    "shop": _text(decoded(spool.get("extra"), "omnichest_shop")),
                }
            )
        ]
        # A filament with no spool, or none the search leaves, is not
        # shown.
        if not spools:
            continue
        words = _words(values_of_filament, ["brand", "name", "material", "color", *filament_words],
                       _text(filament.get("comment")))  # fmt: skip
        for spool in spools:
            words += _words(spool_values[id(spool)], ["format", "where", *spool_words], _text(spool.get("comment")))
            words += [shop for shop in (_text(decoded(spool.get("extra"), "omnichest_shop")),) if shop]
        if not query.keeps_words(words):
            continue
        lines: dict[tuple, Line] = {}
        alike: dict[tuple, list[ShownSpool]] = {}
        for spool in spools:
            state = state_of(spool)
            values = spool_values[id(spool)]
            left = left_of(spool, state)
            dry = filament_dry or _dry(spool.get("extra"))
            key = (state, left, dry, tuple((k, v.text, v.date) for k, v in sorted(values.items())))
            line = lines.setdefault(key, Line(state, left, dry, values))
            if isinstance(spool.get("id"), int):
                line.spool_ids.append(spool["id"])
            remaining = _number(spool.get("remaining_weight")) if left not in ("", FULL, NOT_KNOWN) else None
            alike.setdefault(key, []).append(ShownSpool(state, left, remaining, dry, values, _spool_more(spool, state)))
        maker_page = _text(decoded(filament.get("extra"), "omnichest_url"))
        rows.append(
            Row(
                filament_id=fid,
                colours=colours(filament),
                values=filament_values[fid],
                lines=list(lines.values()),
                maker_page=maker_page,
                maker_page_linked=maker_page.lower().startswith(("http://", "https://")),
                comment=_text(filament.get("comment")),
                # Spools alike side by side, as their line shows them.
                spools=[spool for key in lines for spool in alike[key]],
                colour_codes=colour_codes(filament),
            )
        )

    sortable = {column.key for column in columns if column.sortable}
    sort = sort if sort.lstrip("-") in sortable and sort.count("-") <= 1 else DEFAULT_SORT
    rows = _sorted(rows, sort, {column.key: column.level for column in columns})

    keys = {
        entity: {f.get("key") for f in fields}
        for entity, fields in (("filament", inventory.filament_fields), ("spool", inventory.spool_fields))
    }
    missing = tuple(f.name for f in spoolman.SETUP_FIELDS if f.key not in keys[f.entity])
    return FilamentList(
        rows=rows,
        columns=columns,
        swatch=swatch,
        sort=sort,
        version=inventory.version,
        filaments=len(filaments),
        spools=sum(len(spools) for spools in spools_of.values()),
        no_spool=sum(1 for fid in filaments if fid not in spools_of),
        controls=_controls(columns, filament_values, spools_of),
        every_column=every_column,
        dry_control=len(
            {
                _dry(filaments[fid].get("extra")) or _dry(spool.get("extra"))
                for fid, spools in spools_of.items()
                for spool in spools
            }
        )
        > 1,
        keeps_fields=inventory.keeps_fields,
        missing_fields=missing if inventory.keeps_fields else (),
        currency=inventory.currency,
    )


def _every_column(
    inventory: spoolman.Inventory, own_filament: list[dict[str, Any]], own_spool: list[dict[str, Any]]
) -> list[Column]:
    """Every column the page has, in this order: the tool's, then a
    household's own, a filament's before a spool's."""
    price = f"Price ({inventory.currency})" if inventory.currency else "Price"
    every = [
        Column("brand", "Brand", "filament"),
        Column("name", "Name", "filament"),
        Column("material", "Material", "filament"),
        Column("color", "Color", "filament"),
        Column("format", "Format", "spool"),
        Column("diameter", "Diameter", "filament", numeric=True),
        Column("weight", "Net weight", "filament", numeric=True),
        Column("spools", "Spools", "spool", sortable=False),
        Column("where", "Where", "spool"),
        Column("price", price, "spool", numeric=True),
    ]
    for entity, own in (("filament", own_filament), ("spool", own_spool)):
        for definition in own:
            numeric = definition.get("field_type") in ("integer", "float")
            every.append(Column(f"{entity}.{definition['key']}", _name(definition), entity, numeric))
    return every


def _columns(
    every_column: list[Column],
    filament_values: dict[int, dict[str, Shown]],
    spool_values: list[dict[str, Shown]],
) -> list[Column]:
    """The page's columns less those the one-value rule leaves out; Name
    and Spools always show."""

    def kept(column: Column) -> bool:
        if column.key in ("name", "spools"):
            return True
        if column.level == "filament":
            return shows([values[column.key] for values in filament_values.values()])
        return shows([values[column.key] for values in spool_values])

    return [column for column in every_column if kept(column)]


def _controls(
    columns: list[Column],
    filament_values: dict[int, dict[str, Shown]],
    spools_of: dict[int, list[dict[str, Any]]],
) -> list[Control]:
    """Material, Colour and Brand, each where its column shows, and
    State, offering the values of everything read: a filament with no
    spool is never shown, so its values are not offered. One with fewer
    than two values is left out. Colour keeps the families' order, State
    the lines' order, the rest go A to Z."""
    shown = {column.key for column in columns}
    controls = []
    for key, label in (("material", "Material"), ("color", "Color"), ("brand", "Brand")):
        if key not in shown:
            continue
        counts = Counter(filament_values[fid][key].text for fid in spools_of if filament_values[fid][key].text)
        if key == "color":
            order = sorted(counts, key=family_rank)
        else:
            order = sorted(counts, key=str.casefold)
        controls.append(Control(key, label, tuple(Option(value, counts[value]) for value in order)))
    states = Counter(state_of(spool) for spools in spools_of.values() for spool in spools if state_of(spool))
    controls.append(
        Control("state", "State", tuple(Option(state, states[state]) for state in sorted(states, key=_state_rank)))
    )
    return [control for control in controls if len(control.options) > 1]


def _name(definition: dict[str, Any]) -> str:
    return _text(definition.get("name")) or str(definition.get("key"))


def _comparable(value: Any) -> tuple[int, Any]:
    """Numbers before words, so a household's number field holding a word
    still sorts."""
    return (0, value) if isinstance(value, (int, float)) else (1, str(value))


def _sorted(rows: list[Row], sort: str, levels: dict[str, str]) -> list[Row]:
    """`rows` by `sort`, then Material, Brand and Name; a blank last
    either way. A line's column sorts its row by its lowest value going
    up and its highest going down. Ties keep the starting order."""
    descending = sort.startswith("-")
    key = sort.lstrip("-")

    def then(row: Row, name: str) -> tuple[bool, str]:
        value = row.values[name].sort
        return value is None, value or ""

    rows = sorted(rows, key=lambda r: (then(r, "material"), then(r, "brand"), then(r, "name"), r.filament_id))

    def value(row: Row) -> Any:
        if levels.get(key) == "spool":
            found = [_comparable(line.values[key].sort) for line in row.lines if line.values[key].sort is not None]
            return (max(found) if descending else min(found)) if found else None
        found = row.values[key].sort
        return _comparable(found) if found is not None else None

    having = [row for row in rows if value(row) is not None]
    blank = [row for row in rows if value(row) is None]
    return sorted(having, key=value, reverse=descending) + blank
