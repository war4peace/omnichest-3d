"""A library's pack renames, worked out from the naming rules its admin
switched on.

The rules that name a download, offered for the packs of an imported
library, each with a switch of its own. This module only reads: it says
what each pack would be called, and which renames cannot be made. Moving
folders is execution/renaming.py's, one pack at a time, through its own
checks.

**A pack's name is its folder's name**, read from its path: that is what
a rename moves (`renaming.plan_rename`), and `display_name` is only ever
a copy of it.

**A clash keeps both names.** A new name another pack in the same
category folder has now, or would be given, is not a rename this makes:
the pack keeps its name and is listed with the packs holding it. Names
are compared without case - 14 pairs of folders in one library already
differ only by case (`Goldsmith` and `goldsmith`). On the share each
opens by its own name, but a Windows disk cannot hold both: copied or
unzipped there, they become one folder. A rename never makes another.
One that changes only a pack's capitals beside such a pair is made
(`MINIATURES` → `Miniatures` beside `miniatures`): the pair is there
already, and the rename makes no other. Two packs that would both take
one new name both keep theirs: which of them should have it is a
person's decision, and only 2 of one library's 42 clashing pairs hold
the same model files.

**A name the rules cannot make a folder of keeps its name** - empty,
`.`, `..`, dot-led, or one reconcile skips - by the one definition of a
legal name a rename uses (`library_moves.refuse_bad_component`).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from omnichest3d import library_db
from omnichest3d.execution.library_moves import MoveRefused, refuse_bad_component
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.naming.marketing_strings import MarketingStringDB
from omnichest3d.naming.sanitize import NameRule, pack_key

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: The switches a library starts with: every rule. The hyphens' rule can
#: be on because it keeps a spaced ` - ` typed as a separator, and a
#: hyphen between two digits (`smart_hyphens`): of 11,787 names in one
#: library, 4,555 hold a hyphen, 3,740 of them as a separator.
DEFAULT_RULES: frozenset[NameRule] = frozenset(NameRule)

#: Renames shown beside each rule on the page.
EXAMPLES_PER_RULE = 3

#: Each switch as the page and the list say it.
RULE_LABELS: dict[NameRule, str] = {
    NameRule.CREATOR_TAGS: "Remove creator tags",
    NameRule.TIMESTAMPS: "Remove export timestamps",
    NameRule.EMOJI: "Remove emoji",
    NameRule.UNDERSCORES: "Turn underscores and plus signs into spaces",
    NameRule.HYPHENS: "Smart hyphen adjustment",
    NameRule.SPACES: "Remove doubled and trailing spaces",
    NameRule.ARCHIVE_WORDS: "Remove a zip, rar, 7z or .part1 left in a folder's name",
    NameRule.TITLE_TWICE: "Keep a title written twice once",
    NameRule.STL_SUFFIX: "Remove a trailing stl or stls",
    NameRule.COPY_NUMBER: "Remove a trailing (1), (2)…",
    NameRule.UPLOAD_ID: "Remove a trailing download id",
    NameRule.SHOUTED: "Write all-capitals names in ordinary capitals",
}

@dataclass(frozen=True)
class RuleShown:
    """A rule as the choices for new libraries explain it: a name before
    and after, and what a reader may wonder."""

    before: str
    after: str
    help: str


RULES_SHOWN: dict[NameRule, RuleShown] = {
    NameRule.CREATOR_TAGS: RuleShown(
        "Dragon Vase @modelshop", "Dragon Vase",
        "Removes words that start with @, and other known advertising texts.",
    ),
    NameRule.TIMESTAMPS: RuleShown(
        "Dragon Vase 20240305T102241Z", "Dragon Vase",
        "Removes the date and time that some websites add to a download. A year or a date that somebody typed stays.",
    ),
    NameRule.EMOJI: RuleShown("Dragon Vase 🐉", "Dragon Vase", "Removes emoji. Letters of every language stay."),
    NameRule.UNDERSCORES: RuleShown(
        "Dragon_Vase+Tall", "Dragon Vase Tall",
        "An underscore between two numbers becomes a hyphen, as in a scale or a date (1_10 becomes 1-10). "
        "Underscores at the start of a name stay, because they keep a folder at the top of the list.",
    ),
    NameRule.HYPHENS: RuleShown(
        "Dragon-vase-tall", "Dragon vase tall",
        "Turns a hyphen between two words into a space. A hyphen with spaces around stays (Maker - Vase), and so "
        "does a hyphen between two numbers (2023-05).",
    ),
    NameRule.SPACES: RuleShown(
        "Dragon  Vase ", "Dragon Vase",
        "Keeps a single space between words, and removes spaces at the start and at the end of a name.",
    ),
    NameRule.ARCHIVE_WORDS: RuleShown(
        "Dragon Vase.zip", "Dragon Vase",
        "Only the name of the folder changes. No archive is opened, changed or deleted by this rule. Some programs "
        "unpack Dragon Vase.zip into a folder that is also called Dragon Vase.zip; this rule corrects the name of "
        "that folder.",
    ),
    NameRule.TITLE_TWICE: RuleShown(
        "Dragon Vase - Tall Dragon Vase", "Dragon Vase - Tall",
        "Removes the second title from the name of a folder. No file or folder is deleted.",
    ),
    NameRule.STL_SUFFIX: RuleShown(
        "Dragon Vase STL", "Dragon Vase",
        "Changes the name of the folder only. The .stl files inside the folder keep their names.",
    ),
    NameRule.COPY_NUMBER: RuleShown(
        "Dragon Vase (1)", "Dragon Vase",
        "Browsers add these numbers when a file is downloaded twice. Only the name changes. If a folder with the "
        "shorter name exists, the folder keeps the number.",
    ),
    NameRule.UPLOAD_ID: RuleShown(
        "Dragon Vase_8053859190", "Dragon Vase",
        "Removes the 10-character code that some websites add at the end of a name. Shorter numbers, such as a "
        "scale or a version, stay.",
    ),
    NameRule.SHOUTED: RuleShown(
        "DRAGON VASE", "Dragon Vase", "Applies only when the whole name is in capitals."
    ),
}


def why(rename: Rename) -> str:
    """The rules that gave a pack its new name, as its list of changes
    says them."""
    if rename.chosen:
        return "A name chosen for the pack"
    return "; ".join(RULE_LABELS[rule] for rule in rename.rules) or "A space or a dot at the end of the name"


def rules_of(library: LibraryFolder) -> frozenset[NameRule]:
    """The switches an admin left on for `library` (schema 47), or the
    defaults while none is stored. A stored name that is no switch - one
    renamed or retired since - is passed over, said in the log, rather
    than costing the page."""
    if library.name_rules is None:
        return DEFAULT_RULES
    chosen = set()
    for value in json.loads(library.name_rules):
        try:
            chosen.add(NameRule(value))
        except ValueError:
            logger.warning("%s's naming switches name %r, which is no switch: passed over", library.label, value)
    return frozenset(chosen)


def switch_rule(conn: sqlite3.Connection, library: LibraryFolder, rule: NameRule, on: bool) -> None:
    """One switch pressed: that rule on or off for `library`, the others
    as they are."""
    library_db.switch_library_folder_name_rule(
        conn, library.id, NameRule(rule).value, on, sorted(default.value for default in DEFAULT_RULES)
    )


@dataclass(frozen=True)
class PackFolder:
    """One pack as the renaming sees it. `chosen` is the name a person
    chose for it (`packs.chosen_name`), which the rules never override."""

    pack_id: int
    category: str
    path: str
    chosen: str | None = None

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def parent(self) -> str:
        """The folder its name has to be unique in."""
        return str(Path(self.path).parent)


@dataclass(frozen=True)
class Rename:
    pack_id: int
    category: str
    old_name: str
    new_name: str
    rules: tuple[NameRule, ...]
    #: The new name is the one a person chose, not the rules'.
    chosen: bool = False


#: How another pack stops a rename, as the list says it: it has the very
#: name now; it has it in other capitals, which a Windows disk cannot hold
#: beside it; or its own new name is the same. Each is said for what it
#: is: that `MINIATURES` is kept because another pack has `Miniatures`
#: would confuse an admin.
HAS, OTHER_CAPITALS, ALSO_GIVEN = "has", "other_capitals", "also_given"

Holders = tuple[tuple[int, str], ...]  # (pack id, its name now)


def holder_groups(new_name: str, holders: Holders) -> tuple[tuple[str, Holders], ...]:
    """`holders` by how each stops `new_name`, in HAS, OTHER_CAPITALS,
    ALSO_GIVEN order, leaving out a way none of them does."""
    groups: dict[str, list[tuple[int, str]]] = {HAS: [], OTHER_CAPITALS: [], ALSO_GIVEN: []}
    for pack_id, name in holders:
        if name == new_name:
            groups[HAS].append((pack_id, name))
        elif name.lower() == new_name.lower():
            groups[OTHER_CAPITALS].append((pack_id, name))
        else:
            groups[ALSO_GIVEN].append((pack_id, name))
    return tuple((how, tuple(group)) for how, group in groups.items() if group)


@dataclass(frozen=True)
class Clash:
    """A rename not made: other packs in its folder hold or take the name."""

    rename: Rename
    holders: Holders

    @property
    def holder_groups(self) -> tuple[tuple[str, Holders], ...]:
        return holder_groups(self.rename.new_name, self.holders)


@dataclass(frozen=True)
class Unusable:
    """A rename not made: the new name is no folder name."""

    rename: Rename
    reason: str


@dataclass(frozen=True)
class LibraryRenames:
    packs: int
    renames: tuple[Rename, ...]
    clashes: tuple[Clash, ...]
    unusable: tuple[Unusable, ...]
    #: Packs the rules would rename that keep the name chosen for them:
    #: renamed back by hand, or their own name typed on the list.
    held: tuple[Rename, ...] = ()


@dataclass(frozen=True)
class RuleCount:
    """What one rule does to a library on its own: how many packs it
    renames, and a few of them, old beside new. On its own, so the count
    beside a switch says the same whatever the other switches are."""

    rule: NameRule
    packs: int
    examples: tuple[tuple[str, str], ...]


def pack_folders(conn: sqlite3.Connection, folder_id: int) -> list[PackFolder]:
    """Every pack of a library with a folder to rename."""
    return [
        PackFolder(
            pack_id=row["id"], category=row["category"] or "", path=row["stl_out_path"], chosen=row["chosen_name"]
        )
        for row in library_db.pack_folders_of_library(conn, folder_id)
    ]


def _new_name(name: str, marketing_db: MarketingStringDB, rules: Iterable[str]) -> tuple[str, tuple[NameRule, ...]]:
    result = pack_key(name, marketing_db, rules=rules, keep_leading_underscore=True)
    return result.name, result.rules


@lru_cache(maxsize=1 << 15)
def _proposed(
    name: str, marketing_db: MarketingStringDB, rules: frozenset[NameRule]
) -> tuple[str, tuple[NameRule, ...]]:
    """The rules' name for `name`, remembered: a name chosen on the list
    works the library's renames out again, and only the choices change."""
    return _new_name(name, marketing_db, rules)


def _clash_order(holders: dict[int, str]) -> Holders:
    return tuple(sorted(holders.items(), key=lambda item: item[1].lower()))


def work_out(
    packs: Sequence[PackFolder], marketing_db: MarketingStringDB, rules: Iterable[str]
) -> LibraryRenames:
    """The renames the switched-on `rules` make and the names people chose,
    and the renames that cannot be made.

    **A pack with a chosen name** is renamed to it, or keeps its name when
    the name is its own; the rules never rename it. **A chosen name that is
    taken** - another pack has it, or the rules give it to another - is not
    taken: that pack keeps its name. It yields where two names the rules
    give both keep theirs, so typing a name never stops the rules renaming
    another pack."""
    rules = frozenset(rules)
    now: dict[tuple[str, str], list[PackFolder]] = defaultdict(list)
    for pack in packs:
        now[(pack.parent, pack.name.lower())].append(pack)

    proposed: list[tuple[PackFolder, Rename]] = []
    typed: list[tuple[PackFolder, Rename]] = []
    held: list[Rename] = []
    unusable: list[Unusable] = []
    for pack in packs:
        if pack.chosen is not None:
            if pack.chosen == pack.name:
                if _proposed(pack.name, marketing_db, rules)[0] != pack.name:
                    held.append(Rename(pack.pack_id, pack.category, pack.name, pack.name, (), chosen=True))
                continue
            rename = Rename(pack.pack_id, pack.category, pack.name, pack.chosen, (), chosen=True)
            into = typed
        else:
            new_name, applied = _proposed(pack.name, marketing_db, rules)
            if new_name == pack.name:
                continue
            rename = Rename(pack.pack_id, pack.category, pack.name, new_name, applied)
            into = proposed
        try:
            cleaned = refuse_bad_component(rename.new_name, what="pack name")
        except MoveRefused as refused:
            unusable.append(Unusable(rename, str(refused)))
            continue
        if cleaned != rename.new_name:
            rename = replace(rename, new_name=cleaned)
            if cleaned == pack.name:
                continue
        into.append((pack, rename))

    def key(pack: PackFolder, rename: Rename) -> tuple[str, str]:
        return pack.parent, rename.new_name.lower()

    def holding(pack: PackFolder, rename: Rename, *taking: Iterable[PackFolder]) -> dict[int, str]:
        """The other packs with `rename`'s new name now, or `taking` it. A
        pack whose name is `pack`'s own in other capitals - `miniatures`
        beside `MINIATURES` - holds only the very name: a rename that
        changes only capitals leaves that pair as it is."""
        only_capitals = rename.new_name.lower() == pack.name.lower()
        holders: dict[int, str] = {}
        for other in now.get(key(pack, rename), ()):
            if other.pack_id != pack.pack_id and not (only_capitals and other.name != rename.new_name):
                holders[other.pack_id] = other.name
        for others in taking:
            for other in others:
                if other.pack_id != pack.pack_id:
                    holders[other.pack_id] = other.name
        return holders

    taking: dict[tuple[str, str], list[PackFolder]] = defaultdict(list)
    for pack, rename in proposed:
        taking[key(pack, rename)].append(pack)

    renames: list[Rename] = []
    clashes: list[Clash] = []
    given: dict[tuple[str, str], list[PackFolder]] = defaultdict(list)
    for pack, rename in proposed:
        holders = holding(pack, rename, taking[key(pack, rename)])
        if holders:
            clashes.append(Clash(rename, _clash_order(holders)))
        else:
            renames.append(rename)
            given[key(pack, rename)].append(pack)

    typing: dict[tuple[str, str], list[PackFolder]] = defaultdict(list)
    for pack, rename in typed:
        typing[key(pack, rename)].append(pack)
    for pack, rename in typed:
        holders = holding(pack, rename, given[key(pack, rename)], typing[key(pack, rename)])
        if holders:
            clashes.append(Clash(rename, _clash_order(holders)))
        else:
            renames.append(rename)
    return LibraryRenames(
        packs=len(packs),
        renames=tuple(renames),
        clashes=tuple(clashes),
        unusable=tuple(unusable),
        held=tuple(held),
    )


def _spread(pack_id: int) -> str:
    """A stable order that is not the alphabet's: examples drawn from
    the whole library rather than its first category."""
    return hashlib.sha1(str(pack_id).encode()).hexdigest()


def rule_counts(packs: Sequence[PackFolder], marketing_db: MarketingStringDB) -> tuple[RuleCount, ...]:
    """Each rule on its own over the library, in the chain's order."""
    counts = []
    for rule in NameRule:
        changed = []
        for pack in packs:
            new_name, _ = _new_name(pack.name, marketing_db, {rule})
            if new_name != pack.name:
                changed.append((pack, new_name))
        changed.sort(key=lambda item: _spread(item[0].pack_id))
        counts.append(
            RuleCount(
                rule=rule,
                packs=len(changed),
                examples=tuple((pack.name, new) for pack, new in changed[:EXAMPLES_PER_RULE]),
            )
        )
    return tuple(counts)


class _Kept:
    """The last thing of one kind worked out for each library, with what it
    was worked out from: kept while that stays the same, one per library
    however many there are. Worked out under the library's own lock, so a
    page that asks while the names are worked out ahead waits for them
    rather than working them out a second time."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[int, threading.Lock] = {}
        self._kept: dict[int, tuple[object, object]] = {}

    def get(self, library_id: int, source: object, work: Callable[[], T]) -> tuple[T, bool]:
        """What `work()` gives for `source`, and whether it was worked out
        now rather than kept."""
        with self._guard:
            lock = self._locks.setdefault(library_id, threading.Lock())
        with lock:
            kept = self._kept.get(library_id)
            if kept is not None and kept[0] == source:
                return kept[1], False  # type: ignore[return-value]
            value = work()
            self._kept[library_id] = (source, value)
            return value, True


#: Each rule's own count, from the packs' names without the names chosen
#: for them; and what the switched-on rules and the chosen names come to.
_COUNTS = _Kept()
_RENAMES = _Kept()


@dataclass(frozen=True)
class LibraryNames:
    """What the Pack names step shows of one library: the switches, each
    rule's own count, and what the switched-on rules come to."""

    rules: frozenset[NameRule]
    counts: tuple[RuleCount, ...]
    renames: LibraryRenames


def library_names(conn: sqlite3.Connection, library: LibraryFolder, marketing_db: MarketingStringDB) -> LibraryNames:
    """One library's renames as its switches stand.

    Kept for as long as the library's packs, their paths, the creator-tag
    list and the switches are the same: on Models each rule's own count is
    1.5 s and the renames 0.4 s, and the wizard's page asks again every 3
    seconds while anything in the import's slot runs. Reading the packs,
    which decides whether anything changed, is 20 ms there. The server works
    them out ahead (webui/names_ahead.py), so the page seldom waits."""
    return _library_names(library, tuple(pack_folders(conn, library.id)), marketing_db)[0]


def work_out_ahead(conn: sqlite3.Connection, library: LibraryFolder, marketing_db: MarketingStringDB) -> bool:
    """library_names, for the server working the names out before a page
    asks: whether anything had to be worked out."""
    return _library_names(library, tuple(pack_folders(conn, library.id)), marketing_db)[1]


def _library_names(
    library: LibraryFolder, packs: tuple[PackFolder, ...], marketing_db: MarketingStringDB
) -> tuple[LibraryNames, bool]:
    rules = rules_of(library)
    # Each rule's own count is the rules' alone, whatever was chosen: a
    # name chosen does not count every rule again (1.5 s).
    unchosen = tuple(PackFolder(pack.pack_id, pack.category, pack.path) for pack in packs)
    counts, counted = _COUNTS.get(library.id, (unchosen, marketing_db), lambda: rule_counts(unchosen, marketing_db))
    renames, renamed = _RENAMES.get(
        library.id, (packs, marketing_db, rules), lambda: work_out(packs, marketing_db, rules)
    )
    return LibraryNames(rules=rules, counts=counts, renames=renames), counted or renamed


#: A name in pieces, each one changed by the rename or not.
Pieces = tuple[tuple[str, bool], ...]


def marked_change(old: str, new: str) -> tuple[Pieces, Pieces]:
    """`old` and `new` in pieces, each piece changed or the same in both:
    the list marks what a rename takes out of a name, and what it puts
    in. Character by character, capitals included, so a shouted name
    marks the letters it lowers."""
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    before: list[tuple[str, bool]] = []
    after: list[tuple[str, bool]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if i2 > i1:
            before.append((old[i1:i2], tag != "equal"))
        if j2 > j1:
            after.append((new[j1:j2], tag != "equal"))
    return tuple(before), tuple(after)


#: What becomes of a pack on the list: renamed to the name in its box;
#: keeping its name because the name is taken, or because it is no
#: folder name; keeping the name chosen for it; or - a choice taken back
#: from a pack the rules leave alone - keeping it by the rules.
RENAMED, TAKEN, UNUSABLE, KEPT, UNCHANGED = "renamed", "taken", "unusable", "kept", "unchanged"


@dataclass(frozen=True)
class ListedRename:
    """One row of the list: a pack the rules would rename, or one with a
    name chosen for it. `value` is the name in its box - chosen, or the
    rules' - and `old` its name now, marked against it."""

    pack_id: int
    category: str
    old_name: str
    old: Pieces
    value: str
    rules: tuple[NameRule, ...]
    chosen: bool
    state: str
    holders: Holders = ()
    reason: str = ""

    @property
    def holder_groups(self) -> tuple[tuple[str, Holders], ...]:
        return holder_groups(self.value, self.holders)


@dataclass(frozen=True)
class NamesList:
    """The whole list the Pack names step's count opens (the text file it
    replaces, as a page to read, then to choose names on): every pack the
    rules would rename or one was chosen for, by category."""

    rules: tuple[NameRule, ...]
    renamed: int
    taken: int
    unusable: int
    kept: int
    by_category: tuple[tuple[str, tuple[ListedRename, ...]], ...]

    def row(self, pack_id: int) -> ListedRename | None:
        for _, rows in self.by_category:
            for row in rows:
                if row.pack_id == pack_id:
                    return row
        return None


def _without_case(text: str) -> tuple[str, str]:
    """Alphabetical without case; two names differing only by it - 14 such
    pairs of folders in one library - in one order always."""
    return text.lower(), text


def _listed(rename: Rename, state: str, holders: Holders = (), reason: str = "") -> ListedRename:
    old, _ = marked_change(rename.old_name, rename.new_name)
    return ListedRename(
        pack_id=rename.pack_id,
        category=rename.category,
        old_name=rename.old_name,
        old=old,
        value=rename.new_name,
        rules=rename.rules,
        chosen=rename.chosen,
        state=state,
        holders=holders,
        reason=reason,
    )


def names_list(names: LibraryNames) -> NamesList:
    """`names` as the list draws it: one row a pack, by category,
    categories and names in alphabetical order without case, as a file
    manager shows them. A pack keeping its name stays in its place,
    its box saying why."""
    result = names.renames
    rows = [
        *(_listed(rename, RENAMED) for rename in result.renames),
        *(_listed(clash.rename, TAKEN, holders=clash.holders) for clash in result.clashes),
        *(_listed(item.rename, UNUSABLE, reason=item.reason) for item in result.unusable),
        *(_listed(rename, KEPT) for rename in result.held),
    ]
    grouped: dict[str, list[ListedRename]] = defaultdict(list)
    for row in rows:
        grouped[row.category].append(row)
    by_category = tuple(
        (category, tuple(sorted(rows, key=lambda row: _without_case(row.old_name))))
        for category, rows in sorted(grouped.items(), key=lambda item: _without_case(item[0]))
    )
    return NamesList(
        rules=tuple(rule for rule in NameRule if rule in names.rules),
        renamed=len(result.renames),
        taken=len(result.clashes),
        unusable=len(result.unusable),
        kept=len(result.held),
        by_category=by_category,
    )


def proposed_name(names: LibraryNames, pack: PackFolder, marketing_db: MarketingStringDB) -> str:
    """The name the switched-on rules give `pack`, whatever was chosen for
    it: what the list's box goes back to."""
    return _proposed(pack.name, marketing_db, names.rules)[0]


def unlisted_row(pack: PackFolder) -> ListedRename:
    """The row of a pack the list no longer holds - its choice taken back,
    and the rules leave its name alone - for the box it was typed in."""
    return ListedRename(
        pack_id=pack.pack_id,
        category=pack.category,
        old_name=pack.name,
        old=((pack.name, False),),
        value=pack.name,
        rules=(),
        chosen=False,
        state=UNCHANGED,
    )
