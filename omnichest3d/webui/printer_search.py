"""The Printers page's search box (architecture.md, "The Printers page").

The grammar is the pack list's, as the Filaments page's is
(webui/keyed_search.py). Its keys:

- **A word on its own** searches the name, the area, the rack, the
  purpose, the brand, the model and the technology.
- **`name:`** narrows it to the name and matches anywhere in it.
- **`area:`, `rack:`, `purpose:`, `brand:`, `model:`, `technology:`,
  `size:` and `state:`** name a value exactly, wildcards allowed. A model
  answers to its own name and to its brand's and its own together, as the
  Model filter writes it.
- **`none`** names a printer with nothing given there: `purpose:none`.

A printer still being asked has no state yet, so no `state:` finds it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from omnichest3d import library_db
from omnichest3d.webui import printer_view
from omnichest3d.webui.keyed_search import KeyedQuery
from omnichest3d.webui.printer_view import Card

ANYWHERE = frozenset({"name"})
EXACT = frozenset({"area", "rack", "purpose", "brand", "model", "technology", "size", "state"})

#: What a key's value is where nothing is given.
NOT_GIVEN = "none"

#: The state a retired printer answers to.
RETIRED = "Retired"


def state_word(card: Card) -> str:
    """What `state:` finds a printer by; "" while it is being asked."""
    if card.printer["status"] == library_db.RETIRED:
        return RETIRED
    return printer_view.STATE_NAMES.get(card.state.key, "")


def _values(card: Card) -> dict[str, tuple[str, ...]]:
    """What each exact key finds a printer by."""
    printer = card.printer
    values = {key: (printer[key],) if printer[key] else () for key in ("area", "rack", "purpose", "brand")}
    values["model"] = (printer["model"], printer_view.made(printer)) if printer["model"] else ()
    values["technology"] = (printer_view.technology(printer),)
    band = printer_view.size_band(printer)
    values["size"] = (band,) if band else ()
    values = {key: found or (NOT_GIVEN,) for key, found in values.items()}
    values["state"] = (state_word(card),)
    return values


@dataclass
class PrinterQuery(KeyedQuery):
    @property
    def asks_state(self) -> bool:
        return bool(self.of("state"))

    def whatever_state(self) -> PrinterQuery:
        """The same search with no word on the state: what the states'
        counts are counted in."""
        return replace(self, terms=[term for term in self.terms if term.key != "state"])

    def keeps(self, card: Card) -> bool:
        name, values = card.printer["name"], _values(card)
        words = [name, *(value for key, found in values.items() if key != "state" for value in found)]
        words = [word for word in words if word != NOT_GIVEN]
        for term in self.terms:
            if not term.key:
                if not term.holds_for_any(words):
                    return False
            elif not term.holds_for_any((name,) if term.key == "name" else values[term.key]):
                return False
        return True


def parse(raw: str) -> PrinterQuery:
    """The box, taken apart. Never raises: what it cannot read is named
    in `unrecognized`."""
    query = PrinterQuery()
    query.read(raw, exact=EXACT, anywhere=ANYWHERE)
    return query
