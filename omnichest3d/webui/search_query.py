"""Discord-style structured search query parsing for the /packs search bar
(architecture.md, "Search"). Deliberately has no sqlite3/DB dependency -
library_db.py stays a plain data layer, callable from the CLI too, so
query-string parsing lives entirely here instead.

Grammar: whitespace-separated tokens (shlex-tokenized, so a quoted value
like name:"Dragon Egg" is one token). A token shaped "key:value" (key one of
the ones below, case-insensitive) is a structured filter; any other token is
a BARE term, which searches everything - the pack's name, its category, its
tags and the names of its files. `name:`, `tag:` and `file:` are that same
match narrowed to one of those fields and `in:` names a category exactly, so
the keys partition what a bare term unions (architecture.md, "Search").
`model:` is `file:` narrowed to the models, and `ext:` names the extension
of a file, whole: `ext:ctb` does not find `seat.ctbx`.
`library:` names a library exactly, as `in:` names a category.
`preview:yes|no` is whether the pack's card shows a picture, and
`hasmodels:yes|no` whether it holds a model file at all (some packs can
never get a preview, and a pack of images alone is one to delete or merge).
`corrupted:yes|no` is whether a model file of the pack was found damaged,
cut short, empty or holding no model. `tagged:yes|no` is whether the pack
carries any tag, and `type:none` that neither it nor a model of it has a
print technology set: what a library's statistics page counts under
*Without* opens by them. An unrecognized key, or an unrecognized value for a
known key (e.g. type:vinyl), is dropped from filtering and collected into
`unrecognized` instead of raising - a typo narrows nothing rather than
breaking the whole search.

**A leading `!` negates a term, and it works on every filter**: `!dragon`,
`name:!dragon`, `in:!"Star Wars"`, `type:!resin`, `status:!none`,
`fav:!yes`, `starts:!A`: `in:!"Star Wars"` finds every pack NOT in the Star
Wars category.

It works on the filters that name a state too: somebody who owns only an FDM
printer wants the resin-only packs gone, and `type:fdm` is not that query -
it is the packs somebody has classified. One rule with no exceptions also
beats five that take a `!` and three that do not.

A value that really begins with `!` - a category folder named to sort
first, say - is written `!!`, the one escape in this grammar.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from urllib.parse import urlencode

from omnichest3d.library_db import NO_TECHNOLOGY, OTHER_INITIALS, Term

_PRINT_TECHNOLOGIES = {"resin", "fdm", "both", NO_TECHNOLOGY}
_PRINTED_STATUSES = {"successful", "failed", "none"}
_TRUE_VALUES = {"yes", "true", "1"}
_FALSE_VALUES = {"no", "false", "0"}


@dataclass
class ParsedQuery:
    """One search box, taken apart.

    `any_terms` are the bare words, which match EVERYTHING - pack name,
    category, tag, file name. The other term lists are the same match
    narrowed to one field by `name:`, `tag:`, `model:`, `file:` and `ext:`,
    `categories` is `in:`, which names a category exactly, and
    `libraries` is `library:`, which names a library the same way. A
    loose search is comprehensive, and a key is disciplined.

    Every filter that selects a subset is a `Term`, which carries
    whether a leading `!` negated it. `favorite` and `wishlist` are the
    exception and stay plain tri-state booleans: they have only two
    values, so `fav:!yes` is not a new state, it IS `fav:no`, and the
    parser folds it rather than making every reader of this field ask
    twice.
    """

    @staticmethod
    def _chosen(terms: list[Term]) -> str | None:
        """What a CONTROL should show as selected: the value of the one
        term there is.

        A negated term has ruled a value out rather than picked it, and
        of two terms neither is the whole filter, so a chip or a dropdown
        that lit up for one would be disagreeing with the box it writes -
        the one thing the filter row exists not to do.
        """
        return terms[0].text if len(terms) == 1 and not terms[0].negated else None

    @property
    def selected_technology(self) -> str | None:
        return self._chosen(self.technologies)

    @property
    def selected_status(self) -> str | None:
        return self._chosen(self.statuses)

    @property
    def selected_start(self) -> str | None:
        return self._chosen(self.starts)

    any_terms: list[Term] = field(default_factory=list)
    name_terms: list[Term] = field(default_factory=list)
    tag_terms: list[Term] = field(default_factory=list)
    model_terms: list[Term] = field(default_factory=list)
    file_terms: list[Term] = field(default_factory=list)
    #: Extensions without their dot, however they were typed.
    ext_terms: list[Term] = field(default_factory=list)
    #: `type:`, `status:` and `starts:`, each said as often as it was: they
    #: combine, as every filter does.
    technologies: list[Term] = field(default_factory=list)
    statuses: list[Term] = field(default_factory=list)
    starts: list[Term] = field(default_factory=list)
    favorite: bool | None = None
    wishlist: bool | None = None
    #: `preview:`, `hasmodels:`, `corrupted:` and `tagged:`, tri-state
    #: and folded like `fav:`.
    preview: bool | None = None
    has_models: bool | None = None
    corrupted: bool | None = None
    tagged: bool | None = None
    categories: list[Term] = field(default_factory=list)
    libraries: list[Term] = field(default_factory=list)
    unrecognized: list[str] = field(default_factory=list)

    @property
    def text_terms(self) -> list[Term]:
        """Every term that is matched against text, whichever field it
        was aimed at - what the twelve-term cap counts, since each one
        is a SQL clause and an index probe wherever it lands."""
        return [term for terms in self._text_lists() for term in terms]

    def _text_lists(self) -> tuple[list[Term], ...]:
        return (
            self.any_terms,
            self.name_terms,
            self.tag_terms,
            self.model_terms,
            self.file_terms,
            self.ext_terms,
        )


def glob_to_like(value: str) -> str:
    """Translate a user-facing glob (*, ?) into a SQL LIKE pattern,
    escaping any literal %/_/\\ first, then wrapping the result %...%
    so every term is a substring match.

    The %...% wrap is applied to a term with a wildcard too. Without it,
    typing a wildcard would silently switch the search from "contains" to
    "matches exactly" - LIKE tests the whole string, so `dragon*` would
    mean "starts with dragon" and `red*dragon` "starts with red AND ends
    with dragon", which misses "Red Fire Dragon Sculpture".

    A wildcard widens a search instead of narrowing it. The cost is that
    no term can be anchored at the start - which is the job of the A-Z
    strip, rather than of a character most people expect to mean
    "anything".
    """
    return f"%{_as_like(value)}%"


def extension_to_like(value: str) -> str:
    """The same for `ext:`, which names an extension whole: nothing is put
    around it, and `st*` finds `.stl` and `.step`."""
    return _as_like(value)


def _as_like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped.replace("*", "%").replace("?", "_")


#: What the box will look at, in characters. A term is a SQL clause and
#: an FTS probe, so their number and length need a bound: 1,200
#: three-letter terms returned "Expression tree is too large (maximum
#: depth 1000)" and 400 two-letter ones held a worker thread for 17
#: seconds at target scale. 500 characters is far more than anyone types
#: and far less than either of those; it is the cap on the RAW string,
#: so it bounds the token count for both boxes at once.
_MAX_QUERY_CHARS = 500

#: And the number of text terms the pack list will actually search for,
#: counted across every key that matches text and the bare ones together.
#: Each one is a look through the names of up to every file. The terms
#: past this go into `unrecognized`, so the page says they were dropped
#: rather than quietly answering a different question.
_MAX_NAME_TERMS = 12


def _tokenize(raw: str) -> list[str]:
    """Whitespace-separated, but shlex-aware so a quoted phrase stays one
    token. Unbalanced quotes fall back to a naive split rather than
    erroring the whole search.

    NULs are dropped before anything else sees them. One in a term
    reached SQLite inside an FTS5 MATCH expression, where the C API stops
    at it and leaves the quoting open: `?q=dragon%00egg` was an
    `OperationalError: unterminated string`, which is an HTTP 500 for a
    string a browser will happily send. Nothing can be searched for with
    a NUL in it, so removing it loses nothing.
    """
    raw = raw.replace("\x00", "")[:_MAX_QUERY_CHARS]
    try:
        return shlex.split(raw, posix=True)
    except ValueError:
        return raw.split()


def split_terms(raw: str) -> list[str]:
    """The tokens of a search box that has NO key grammar - the one on a
    pack page, which filters that pack's own models - or a grammar of
    its own, the Filaments page's (webui/filament_search.py).

    Deliberately not parse_search_query: this box has no `type:` or
    `fav:` to give a token to, and running the pack grammar over it
    would make `type:resin` vanish silently instead of failing to match
    anything. Same tokenizer, so a quoted phrase behaves the same in
    both boxes, and the terms are fed through the same glob_to_like.
    """
    return _tokenize(raw)


def term_matches(term: str, text: str) -> bool:
    """Whether one search term matches a string, in PYTHON - the same
    rule glob_to_like expresses in SQL.

    The pack list needs this to say WHICH tag put a card in the results
    (architecture.md, "Search"), and asking the database again for 24
    cards to re-derive something it has just filtered on would be the
    expensive way round. Case-insensitive and unanchored, with `*` for
    any run and `?` for one, exactly as the SQL arm does it.
    """
    pattern = "".join(
        ".*" if char == "*" else "." if char == "?" else re.escape(char) for char in term
    )
    return re.search(pattern, text, re.IGNORECASE) is not None


def split_negation(value: str) -> Term | None:
    """`!dragon` -> Term("dragon", negated=True); `dragon` -> Term(
    "dragon"); `!!odd` -> Term("!odd"); `!` alone -> None.

    The escape exists because `!` is a perfectly ordinary first
    character for a folder - people name one `!New` precisely so it
    sorts first - and a grammar that cannot say "the category literally
    called !New" would have taken something away. It is only ever needed
    for a leading one; a `!` anywhere else in a term is already literal.

    None means the term was nothing but bangs, which is a typo rather
    than a search, and the caller reports it. The Filaments page's box
    reads its terms with it too (webui/filament_search.py).
    """
    if value.startswith("!!"):
        return Term(value[1:])
    if value.startswith("!"):
        return Term(value[1:], negated=True) if len(value) > 1 else None
    return Term(value)


def exactly(name: str) -> str:
    """A name as a key's value says it: one that starts with `!` is
    written with two, so that it is not read as *not* the rest of it."""
    return f"!{name}" if name.startswith("!") else name


def _parse_bool(value: str) -> bool | None:
    lowered = value.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return None


def parse_search_query(raw: str) -> ParsedQuery:
    result = ParsedQuery()
    if not raw or not raw.strip():
        return result

    for token in _tokenize(raw):
        key, sep, value = token.partition(":")
        if not sep or not value:
            # A bare token, which may itself be negated: `!dragon`.
            term = split_negation(token)
            if term is None:
                result.unrecognized.append(token)
            else:
                result.any_terms.append(term)
            continue

        key = key.lower()
        # The bang comes off first, for every key alike, and what is
        # left is validated exactly as it was before negation existed -
        # so `type:!vinyl` is still a typo and still says so.
        term = split_negation(value)
        if term is None:
            result.unrecognized.append(token)
            continue

        if key == "ext":
            # `.ctb` and `*.ctb` are the same extension as `ctb`.
            extension = term.text.removeprefix("*.").lstrip(".")
            if extension:
                result.ext_terms.append(Term(extension, term.negated))
            else:
                result.unrecognized.append(token)
        elif key in ("name", "tag", "model", "file", "in", "library"):
            {
                "name": result.name_terms,
                "tag": result.tag_terms,
                "model": result.model_terms,
                "file": result.file_terms,
                "in": result.categories,
                "library": result.libraries,
            }[key].append(term)
        elif key == "type":
            if term.text.lower() in _PRINT_TECHNOLOGIES:
                result.technologies.append(Term(term.text.lower(), term.negated))
            else:
                result.unrecognized.append(token)
        elif key == "status":
            if term.text.lower() in _PRINTED_STATUSES:
                result.statuses.append(Term(term.text.lower(), term.negated))
            else:
                result.unrecognized.append(token)
        elif key in ("fav", "wish", "preview", "hasmodels", "corrupted", "tagged"):
            # Folded rather than carried: these have two values, so
            # `fav:!yes` is not a new state, it is `fav:no`. Keeping the
            # negation would make every reader of the field handle a
            # combination that means something it can already spell.
            parsed = _parse_bool(term.text)
            if parsed is None:
                result.unrecognized.append(token)
            else:
                setattr(
                    result,
                    {
                        "fav": "favorite",
                        "wish": "wishlist",
                        "preview": "preview",
                        "hasmodels": "has_models",
                        "corrupted": "corrupted",
                        "tagged": "tagged",
                    }[key],
                    parsed != term.negated,
                )
        elif key == "starts":
            parsed = _parse_initial(term.text)
            if parsed is None:
                result.unrecognized.append(token)
            else:
                result.starts.append(Term(parsed, term.negated))
        else:
            result.unrecognized.append(token)

    # The cap is over ALL the text terms together, not per key: the cost
    # it exists to bound is the number of clauses the query grows, and
    # twelve `model:` terms cost what twelve bare ones do. Trimmed from
    # the end of each list in turn, longest first, so a box holding one
    # deliberate `tag:` and thirty pasted words keeps the deliberate one.
    dropped: list[str] = []
    while len(result.text_terms) > _MAX_NAME_TERMS:
        longest = max(result._text_lists(), key=len)
        # Back into the text it was typed as, bang and all: this list is
        # printed to the reader as "not searched for", and a repr of the
        # dataclass is not a thing anybody typed.
        term = longest.pop()
        dropped.append(f"!{term.text}" if term.negated else term.text)
    result.unrecognized.extend(reversed(dropped))

    return result


def _emit(token: str) -> str:
    """One token, written back into the search box the way a person
    would type it.

    The box is read and edited by hand, so a category with spaces has to
    come back as `in:"Movies and TV"` and not as shlex.quote's
    `'in:Movies and TV'`, which hides the key inside the quoting and
    reads like a phrase search. Both parse identically; only one of them
    is legible.

    A token the tokenizer reads back as itself is written as it was
    typed. Tested against shlex.quote instead, every `!` was quoted:
    `type:!resin` came back as `type:!"resin"` at the next chip, and the
    Filaments page's `state:!empty` at every control."""
    try:
        if shlex.split(token, posix=True) == [token]:
            return token
    except ValueError:
        pass
    key, sep, value = token.partition(":")
    if sep and key and " " not in key:
        # The bang stays OUTSIDE the quotes - `in:!"Star Wars"`, which is
        # how it reads. `in:"!Star Wars"` parses to the same thing and
        # looks like a category whose name starts with a bang. Where it
        # does start with one, both stay out.
        bang = "!!" if value.startswith("!!") else "!" if value.startswith("!") else ""
        value = value[len(bang) :]
        quoted = value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))
        return f'{key}:{bang}"{quoted}"'
    return shlex.quote(token)


def with_filter(raw: str, key: str, value: str | None) -> str:
    """Return `raw` with `key:` set to `value`, or removed when value is
    None. Token-level, so everything else in the box survives untouched
    - including tokens this module does not understand, which the user
    is probably mid-way through typing.

    This is what lets the filter row above the pack list stay honest:
    the controls WRITE the query rather than living beside it, so there
    is exactly one description of what is being filtered and no way for
    a dropdown to disagree with the text (architecture.md, "Search").
    """
    try:
        tokens = shlex.split(raw, posix=True) if raw and raw.strip() else []
    except ValueError:
        tokens = raw.split()
    kept = [token for token in tokens if token.partition(":")[0].lower() != key.lower() or ":" not in token]
    if value is not None:
        kept.append(f"{key}:{value}")
    return " ".join(_emit(token) for token in kept)


def every_pack_of_library(label: str) -> str:
    """The address of the pack list at one library's packs."""
    return "/packs?" + urlencode({"q": with_filter("", "library", exactly(label))})


def packs_of_library(label: str, key: str, value: str) -> str:
    """The address of the pack list at one library's packs that
    `key:value` finds."""
    return "/packs?" + urlencode({"q": with_filter(with_filter("", "library", exactly(label)), key, value)})


def _parse_initial(value: str) -> str | None:
    """One ASCII letter, or the "#" bucket for everything else. Anything
    longer is a typo rather than a prefix search - `name:` already does
    prefixes, and a two-letter strip is not a thing that was asked for."""
    if value == OTHER_INITIALS:
        return value
    if len(value) == 1 and value.isascii() and value.isalpha():
        return value.upper()
    return None
