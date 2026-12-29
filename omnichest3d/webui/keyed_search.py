"""What the search boxes that filter a list held in memory have in common:
the Filaments page's (webui/filament_search.py) and the Printers page's
(webui/printer_search.py).

The grammar is the pack list's (webui/search_query.py): the same
tokenizer, so a quoted value is one term; a leading `!` turns any term
around and `!!` writes a value that starts with one; `*` stands for any
run of characters and `?` for one. Every term must hold, two of one key
included. A page brings its keys, those that name a value exactly and
those found anywhere in their field, and says what each reads. A key it
does not know is left out and named, as on the pack list.

The words are matched here, in Python: no pattern backtracks, so no term
of the 500 characters a box keeps can hold a worker.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field

from omnichest3d.webui import search_query


def _pattern(text: str, *, anchored: bool) -> re.Pattern[str]:
    """`text` with `*` and `?` as wildcards, case ignored: the whole
    value when `anchored`, anywhere in it otherwise. Each piece between
    two `*` is found at its first place, in an atomic group, as fnmatch
    does, so nothing backtracks."""
    pieces = [re.escape(piece).replace(r"\?", ".") for piece in text.split("*")]
    if not anchored:
        pieces = ["", *pieces, ""]
    if len(pieces) == 1:
        body = pieces[0]
    else:
        first, *middle, last = pieces
        body = first + "".join(f"(?>.*?{piece})" for piece in middle) + ".*" + last
    return re.compile(rf"\A{body}\Z", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class Term:
    """One term of the box: `key` is "" for a word on its own."""

    key: str
    text: str
    negated: bool = False
    pattern: re.Pattern[str] = field(compare=False, repr=False, default=re.compile(""))

    @classmethod
    def of(cls, key: str, text: str, negated: bool = False, *, exact: bool = False) -> Term:
        return cls(key, text, negated, _pattern(text, anchored=exact))

    @property
    def plain(self) -> bool:
        """Whether it names one value, as a control does: not turned
        around, and no wildcard in it."""
        return not self.negated and "*" not in self.text and "?" not in self.text

    def holds_for(self, value: str) -> bool:
        return bool(self.pattern.match(value)) != self.negated

    def holds_for_any(self, values: Iterable[str]) -> bool:
        """Found in any of `values`, or, turned around, in none."""
        return any(self.pattern.match(value) for value in values) != self.negated


@dataclass
class KeyedQuery:
    terms: list[Term] = field(default_factory=list)
    #: The tokens left out, as typed, for the page to name.
    unrecognized: list[str] = field(default_factory=list)

    def of(self, key: str) -> list[Term]:
        return [term for term in self.terms if term.key == key]

    def chosen(self, key: str, values: Iterable[str]) -> str | None:
        """What a control shows for `key`: "" when the box holds no term
        of it, the value when it holds one that names one of `values`,
        and None when it holds anything else, which the control cannot
        show."""
        terms = self.of(key)
        if not terms:
            return ""
        if len(terms) == 1 and terms[0].plain:
            folded = terms[0].text.casefold()
            for value in values:
                if value.casefold() == folded:
                    return value
        return None

    def read(
        self,
        raw: str,
        *,
        exact: Collection[str],
        anywhere: Collection[str],
        written: Callable[[str, str, bool], tuple[str, bool] | None] | None = None,
    ) -> None:
        """The box, taken apart into `terms`. Never raises: what it cannot
        read is named in `unrecognized`. `written` may give a key's value
        another text, or None for one it does not take; it is handed the
        key, the value and whether it is turned around."""
        for token in search_query.split_terms(raw or ""):
            key, sep, value = token.partition(":")
            if not sep or not value:
                # A word on its own, as on the pack list, `brand:` with no
                # value among them.
                bare = search_query.split_negation(token)
                if bare is None:
                    self.unrecognized.append(token)
                else:
                    self.terms.append(Term.of("", bare.text, bare.negated))
                continue
            key = key.lower()
            named = search_query.split_negation(value)
            if named is None or (key not in exact and key not in anywhere):
                self.unrecognized.append(token)
                continue
            said = (named.text, named.negated) if written is None else written(key, named.text, named.negated)
            if said is None or not said[0]:
                self.unrecognized.append(token)
                continue
            self.terms.append(Term.of(key, *said, exact=key in exact))
