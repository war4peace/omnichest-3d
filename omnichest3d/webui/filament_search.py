"""The Filaments page's search box (architecture.md, "The Filaments
page").

The grammar is the pack list's (webui/search_query.py): the same
tokenizer, so a quoted value is one term; a leading `!` turns any term
around and `!!` writes a value that starts with one; `*` stands for any
run of characters and `?` for one. Every term must hold, as on the pack
list, two of one key included. Only the keys are the Filaments' own:

- **A word on its own** searches brand, name, material, colour, format,
  where, shop, the comments and a household's own text fields.
- **`name:`, `where:` and `shop:`** narrow a word to one field and match
  anywhere in it.
- **`brand:`, `material:`, `color:`, `format:`, `diameter:`, `state:`
  and `dry:`** name a value exactly, wildcards allowed, as `in:` names a
  category on the pack list. `dry:` takes yes or no, and `dry:!yes` is
  `dry:no`, as the pack list folds `fav:`.
- **The spool keys**, `state:`, `dry:`, `format:`, `where:` and `shop:`,
  narrow the spool lines inside a row too, and a row with none left goes.
  A word on its own, and the filament keys, keep or drop the whole row.

A key the page does not know, or a `dry:` that is neither yes nor no, is
left out and named, as on the pack list. The box opens with
`state:!empty`, and Reset puts it back.

What the boxes of this kind have in common is webui/keyed_search.py's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from omnichest3d.webui.keyed_search import KeyedQuery

#: What the box holds when the page opens, and after Reset.
DEFAULT = "state:!empty"
#: Keys matched anywhere in their field.
ANYWHERE = frozenset({"name", "where", "shop"})
#: Keys that name a value exactly, wildcards allowed.
EXACT = frozenset({"brand", "material", "color", "format", "diameter", "state", "dry"})
#: Keys that narrow a row's spool lines.
SPOOL_KEYS = frozenset({"state", "dry", "format", "where", "shop"})
_YES = {"yes", "true", "1"}
_NO = {"no", "false", "0"}


@dataclass
class FilamentQuery(KeyedQuery):
    @property
    def narrows_spools(self) -> bool:
        return any(term.key in SPOOL_KEYS for term in self.terms)

    def keeps_filament(self, values: dict[str, str]) -> bool:
        """Whether a filament's own values pass every filament key."""
        return all(
            term.holds_for(values.get(term.key, "")) for term in self.terms if term.key and term.key not in SPOOL_KEYS
        )

    def keeps_spool(self, values: dict[str, str]) -> bool:
        """Whether one spool passes every spool key."""
        return all(term.holds_for(values.get(term.key, "")) for term in self.terms if term.key in SPOOL_KEYS)

    def keeps_words(self, words: list[str]) -> bool:
        """Whether every word on its own is found among `words`: a row's
        filament and the spools the spool keys leave it."""
        return all(term.holds_for_any(words) for term in self.terms if not term.key)

    @property
    def dry(self) -> bool | None:
        """Whether the box asks for Dry first (True), for not (False), or
        neither: the Dry first box is ticked for `dry:yes` alone."""
        terms = self.of("dry")
        return terms[0].text == "yes" if len(terms) == 1 else None


def _diameter(text: str) -> str:
    """`1.75`, `1.75mm` and `"1.75 mm"` alike: the page writes a diameter
    in millimetres."""
    return re.sub(r"\s*mm\Z", "", text.strip(), flags=re.IGNORECASE)


def _written(key: str, text: str, negated: bool) -> tuple[str, bool] | None:
    if key == "dry":
        lowered = text.lower()
        if lowered not in _YES | _NO:
            return None
        # Two values, so a `!` names the other one (as fav:).
        return ("yes" if (lowered in _YES) != negated else "no"), False
    return (_diameter(text) if key == "diameter" else text), negated


def american(raw: str) -> str:
    """The box with `colour:`, the key's old name, as `color:`: an address
    kept from before still finds what it did."""
    return re.sub(r"(?<!\S)colour:", "color:", raw, flags=re.IGNORECASE)


def parse(raw: str) -> FilamentQuery:
    """The box, taken apart. Never raises: what it cannot read is named
    in `unrecognized`."""
    query = FilamentQuery()
    query.read(american(raw or ""), exact=EXACT, anywhere=ANYWHERE, written=_written)
    return query
