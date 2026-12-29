"""Archives the operator has said are one pack, kept until a run makes
that pack.

WHY THIS EXISTS. A vendor ships one product as several downloads - one
per variant, plus one holding nothing but the renders - and the library
ends up with four packs that are one thing. `execution/merge.py` puts
them back together AFTER a run, and that works: select the packs, name
the folder, confirm. It stops working at scale. A batch of 150 archives
comes out interleaved with everything else, the operator has to remember
which downloads belonged together, and real sets share no words at all
to jog the memory:

    Prone.zip  Standing.zip  Attacking.zip  Defending.zip  At-ease.zip

Getting it wrong merges the wrong packs, and there is no unmerge
(architecture.md, "Merging several packs into one"). So the decision
moves to the one moment the evidence is on screen - the pre-check, where
each archive's name sits beside the folder it is about to become, and
nothing has been extracted yet.

WHAT A SET IS. Its NAME, and nothing else. Two units carrying the same
set name are one pack; that is the whole data model. No ids to keep in
sync, a file a person can read and correct, and `rename` below is the
only operation the indirection an id would have bought was ever needed
for.

Keyed by `unit_id` (discovery/models._unit_id - the sha1 of a unit's
sorted source filenames), because that is the only identifier a unit
carries from one scan to the next, and stored beside
`pack_name_overrides.json` for the same reasons that file gives: the
library holds packs that exist and none of these do yet, a decision made
in the browser is one `omnichest3d run` in a terminal also honours, and
it survives a restart of the server.

The run consumes them: execution/runner.py forgets a set entry once the
unit it names has been processed, because the archive it applied to has
been deleted. An entry for a unit the run skipped stays, since that unit
is still sitting in stl_dl waiting for whatever blocked it.

Nothing here trusts the file. Every name is put back through
`refuse_bad_component` on the way in AND on the way out - a set name
becomes a folder directly, so the file is one `"set_name": "../.."` away
from a path that leaves the share.

A SET'S CATEGORY lives here too, keyed by the set's name. A set that merges
is one pack, one pack is one folder, and so it has one category - which
belongs to no single archive in it. In this file rather than one beside it
because `rename` has to move it: one file means one lock and one write, so a
renamed set can never be read with its category left behind under the old
name. A category whose set has no members left is dropped on every write,
which is how the run forgets it.

And A SET'S LIBRARY, under `"libraries"`, for the same reasons and with the
same life: renamed with the set, dropped with its last member. A library id
rather than a label, as pack_libraries.py stores it.

And A SET'S PRINT TECHNOLOGY, under `"technologies"`, the same again: the
set's row has the Tech cell, and a choice is kept only where it differs from
what the set's archives were found to hold (planning/pack_technologies.py).
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Iterable

from omnichest3d.constants import COVER_IMAGE_EXTS, UNSORTED_CATEGORY_NAME, VIDEO_SIDECAR_EXTS
from omnichest3d.discovery.models import IntakeKind, IntakeUnit, unit_id_of
from omnichest3d.execution.library_moves import refuse_bad_component
from omnichest3d.paths import category_key
from omnichest3d.planning import choice_files, pack_categories, pack_libraries, pack_technologies

logger = logging.getLogger(__name__)

FILENAME = "pack_sets.json"

#: Bumped only if the on-disk shape changes. Read but not enforced, same
#: as planning/name_overrides.py: an unknown version still loads, since
#: every entry is validated individually anyway and refusing the whole
#: file would silently drop decisions a person made.
VERSION = 1

#: Below this a set is not a set. Deliberately the same number
#: execution/merge.py refuses under (MIN_PACKS_TO_MERGE), because the run
#: forms a set BY merging - one is not a smaller version of the
#: operation, it is not the operation.
MIN_MEMBERS = 2


#: The two kinds of thing a pack set can hold. An ARCHIVE becomes one of
#: the folders inside the pack; a COVER is a passenger that becomes the
#: pack's picture and nothing else (architecture.md,
#: "Pack sets").
MEMBER_ARCHIVE = "archive"
MEMBER_COVER = "cover"


def member_role(unit: IntakeUnit) -> str | None:
    """What this unit would be in a pack set, or None if it cannot be in
    one at all.

    The third answer is the reason this exists. A `.log`, a `.txt`, a
    half-named `.part` - anything the scan calls an ORPHAN that is not
    cover media - can never become a pack and can never become a cover,
    so a set holding one is held forever by a fact that will not change.
    Before this, the box took the name and the operator found out by
    watching four archives sit still across every run.

    Asked of the unit rather than the filename because "is this an
    archive" is the scan's answer, not a suffix's: a `.rar` that is one
    volume of a set, a folder with no archive, and a loose `.stl` all
    become packs and none of them is decided by an extension.
    """
    if unit.kind is not IntakeKind.ORPHAN:
        return MEMBER_ARCHIVE
    if len(unit.sources) == 1 and unit.sources[0].ext in COVER_IMAGE_EXTS | VIDEO_SIDECAR_EXTS:
        return MEMBER_COVER
    return None


def at_the_root(unit: IntakeUnit) -> bool:
    """Whether this member's files go in the pack itself rather than in
    a folder of their own: model files downloaded without an archive (a
    loose file group, rule 6).

    An archive and a `.3mf` downloaded beside it put in one set, "the
    .3mf file should be added to the pack set as a file in the root of
    the new pack set". An archive's folder keeps what the vendor packed
    together apart from the rest; a file that came on its own has nothing
    to keep apart, and a folder named after it holding only it is one
    more level to open."""
    return unit.kind is IntakeKind.LOOSE_FILE_GROUP


class SetNameRefused(Exception):
    """A set name the pre-check will not accept, with the reason in the
    message. Always shown to the person who typed it, so the message is
    UI text and reads like one."""


def path_for(config_path: Path) -> Path:
    return config_path / FILENAME


def clean(name: str) -> str:
    """The one definition of a legal hand-typed set name - the same one a
    pack name, a rename and a merge use (execution/library_moves.
    refuse_bad_component). A set name IS a pack folder name: the run
    hands it straight to `plan_merge` as `folder_name`."""
    return refuse_bad_component(name, what="pack set name", refuse=SetNameRefused)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_list(config_path: Path, key: str) -> list[dict]:
    path = path_for(config_path)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A truncated or hand-mangled file must not take a pre-check down
        # with it: the worst it can cost is the decisions in it, and the
        # next edit rewrites it whole.
        logger.warning("ignoring unreadable %s", path)
        return []
    entries = data.get(key) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _key(entry: dict) -> str:
    """How two set names are compared: ignoring letter case."""
    name = entry.get("set_name")
    return name.casefold() if isinstance(name, str) else ""


def _spellings(entries: list[dict]) -> dict[str, str]:
    """A set's name ignoring letter case -> the spelling it is known by:
    the one it was first given, by `set_at`.

    One set, however its name was typed on each row. A set name becomes
    a folder on a share Windows reads, where `Not From Mars Alien` and
    `Not From mars Alien` are one folder. Typed on two rows and told
    apart, they would be two sets of one, each held for "a pack set
    needs at least two archives", with nothing on the page to say why."""
    first: dict[str, tuple[str, str]] = {}
    for entry in entries:
        name = entry.get("set_name")
        if not isinstance(name, str):
            continue
        at = str(entry.get("set_at", ""))
        held = first.get(name.casefold())
        if held is None or at < held[0]:
            first[name.casefold()] = (at, name)
    return {key: name for key, (_at, name) in first.items()}


def _respelled(entries: list[dict], spellings: dict[str, str]) -> list[dict]:
    """`entries` with every set name in the spelling its set is known by."""
    for entry in entries:
        spelling = spellings.get(_key(entry))
        if spelling is not None:
            entry["set_name"] = spelling
    return entries


def _read(config_path: Path) -> list[dict]:
    entries = _read_list(config_path, "sets")
    return _respelled(entries, _spellings(entries))


def _read_choices(config_path: Path, key: str) -> list[dict]:
    """The choices made on sets' rows, under the spelling each set is
    known by - a choice made while a set was split by letter case still
    belongs to it."""
    return _respelled(_read_list(config_path, key), _spellings(_read_list(config_path, "sets")))


def _read_categories(config_path: Path) -> list[dict]:
    return _read_choices(config_path, "categories")


def _read_libraries(config_path: Path) -> list[dict]:
    return _read_choices(config_path, "libraries")


def _read_technologies(config_path: Path) -> list[dict]:
    return _read_choices(config_path, "technologies")


def _write(
    config_path: Path,
    entries: list[dict],
    categories: list[dict] | None = None,
    libraries: list[dict] | None = None,
    technologies: list[dict] | None = None,
) -> None:
    """Write the file whole. `categories`, `libraries` and `technologies`
    None keep the ones already in it; either way, one whose set no longer has a member
    is dropped - the set is gone, and a choice surviving it would be
    picked up again by an unrelated set that happened to reuse the name.

    Every set name is written in the spelling its set is known by
    (_spellings), so a name typed in other letter case joins the set
    already there, and its choices go with it: one each, the last made."""
    path = path_for(config_path)
    if categories is None:
        categories = _read_categories(config_path)
    if libraries is None:
        libraries = _read_libraries(config_path)
    if technologies is None:
        technologies = _read_technologies(config_path)
    spellings = _spellings(entries)
    ordered = sorted(
        _respelled(entries, spellings),
        key=lambda e: (str(e.get("set_name", "")).lower(), str(e.get("source_name", "")).lower()),
    )
    payload: dict = {"version": VERSION, "sets": ordered}
    for key, chosen in (("categories", categories), ("libraries", libraries), ("technologies", technologies)):
        last: dict[str, dict] = {}
        for entry in _respelled(chosen, spellings):
            if _key(entry) in spellings:
                last[_key(entry)] = entry
        kept = sorted(last.values(), key=lambda e: str(e.get("set_name", "")).lower())
        if kept:
            payload[key] = kept
    choice_files.write(path, payload)


def load(config_path: Path) -> dict[str, str]:
    """unit_id -> the name of the pack this unit is to become part of.
    Entries that are not a legal folder name are dropped with a warning
    rather than raising: this is on the read path of every pre-check and
    every run."""
    sets: dict[str, str] = {}
    for entry in _read(config_path):
        unit_id = entry.get("unit_id")
        name = entry.get("set_name")
        if not isinstance(unit_id, str) or not isinstance(name, str) or not unit_id:
            continue
        try:
            sets[unit_id] = clean(name)
        except SetNameRefused as exc:
            logger.warning("ignoring pack set %r for unit %s: %s", name, unit_id, exc)
    return sets


def members(config_path: Path) -> dict[str, list[str]]:
    """set name -> the unit_ids in it, in the order the file lists them.

    The same information as `load` read the other way round. Both exist
    because both questions get asked: the report asks "what set is this
    unit in", and the hold rule asks "who else is in this set"."""
    grouped: dict[str, list[str]] = defaultdict(list)
    for unit_id, name in load(config_path).items():
        grouped[name].append(unit_id)
    return dict(grouped)


def categories(config_path: Path) -> dict[str, str]:
    """set name -> the category the pack it makes is filed in. A set with
    no entry is filed in `_UNSORTED`.

    Both names are put back through their own rule on the way out, as
    `load` does: the set name becomes the pack folder and the category
    the folder above it, so either is one hand edit away from a path
    that leaves the share. A bad entry costs that set its category and
    nothing else."""
    chosen: dict[str, str] = {}
    for entry in _read_categories(config_path):
        name = entry.get("set_name")
        category = entry.get("category")
        if not isinstance(name, str) or not isinstance(category, str):
            continue
        try:
            cleaned_name = clean(name)
            cleaned = pack_categories.clean(category)
        except (SetNameRefused, pack_categories.CategoryRefused) as exc:
            logger.warning("ignoring category %r for pack set %r: %s", category, name, exc)
            continue
        if not pack_categories.is_default(cleaned):
            chosen[cleaned_name] = cleaned
    return chosen


def libraries(config_path: Path, known: Collection[int] | None = None) -> dict[str, int]:
    """set name -> the library the pack it makes is built in. A set with
    no entry goes where the rule sends it (planning/library_choice.py).

    `known` drops a choice naming a library that is gone or set aside, as
    pack_libraries.load does."""
    chosen: dict[str, int] = {}
    for entry in _read_libraries(config_path):
        name = entry.get("set_name")
        library = pack_libraries.library_id(entry.get("library"))
        if not isinstance(name, str) or library is None:
            continue
        if known is not None and library not in known:
            continue
        try:
            chosen[clean(name)] = library
        except SetNameRefused as exc:
            logger.warning("ignoring the library of pack set %r: %s", name, exc)
    return chosen


def technologies(config_path: Path) -> dict[str, str]:
    """set name -> the technology chosen for the pack it makes, one of
    pack_technologies.CHOICES. A set with no entry gets what its archives
    were found to hold."""
    chosen: dict[str, str] = {}
    for entry in _read_technologies(config_path):
        name = entry.get("set_name")
        if not isinstance(name, str):
            continue
        try:
            chosen[clean(name)] = pack_technologies.clean(entry.get("technology"))
        except (SetNameRefused, pack_technologies.TechnologyRefused):
            logger.warning("ignoring technology %r for pack set %r", entry.get("technology"), name)
    return chosen


@choice_files.serialized
def set_technology(config_path: Path, *, name: str, technology: str, found: str | None) -> str:
    """Give the pack that set `name` makes `technology`, and return it
    cleaned. `found` is what the set's archives were found to hold:
    choosing that takes the choice back. A set with no member in the file
    keeps nothing, as for its category."""
    cleaned = pack_technologies.clean(technology)
    kept = [entry for entry in _read_technologies(config_path) if _key(entry) != name.casefold()]
    if cleaned != pack_technologies.as_choice(found):
        kept.append({"set_name": name, "technology": cleaned, "set_at": _now_iso()})
    _write(config_path, _read(config_path), technologies=kept)
    return cleaned


@choice_files.serialized
def set_library(config_path: Path, *, name: str, library: int | None) -> None:
    """Build the pack that set `name` makes in `library`, or take the
    choice back with None - which is what choosing the default is. A set
    with no member in the file keeps nothing, as for its category."""
    kept = [entry for entry in _read_libraries(config_path) if _key(entry) != name.casefold()]
    if library is not None:
        kept.append({"set_name": name, "library": library, "set_at": _now_iso()})
    _write(config_path, _read(config_path), libraries=kept)


def category_notes(config_path: Path) -> dict[str, str]:
    """set name -> what its row says about the category it had, which was
    renamed (pack_categories.note)."""
    return {
        entry["set_name"]: said
        for entry in _read_categories(config_path)
        if isinstance(entry.get("set_name"), str) and (said := pack_categories.note(entry)) is not None
    }


@choice_files.serialized
def category_renamed(config_path: Path, *, old: str, new: str) -> list[str]:
    """Clear every set's choice naming the category `old`, now `new`, and
    return the sets' names (pack_categories.category_renamed)."""
    entries = _read_categories(config_path)
    if not entries:
        return []
    cleared = pack_categories.renamed(entries, old=old, new=new)
    _write(config_path, _read(config_path), entries)
    return [str(entry["set_name"]) for entry in cleared]


def choosing(config_path: Path, category: str) -> list[str]:
    """The sets whose choice names `category`."""
    return [
        str(entry["set_name"])
        for entry in _read_categories(config_path)
        if isinstance(entry.get("set_name"), str)
        and isinstance(entry.get("category"), str)
        and category_key(entry["category"]) == category_key(category)
    ]


@choice_files.serialized
def set_category(config_path: Path, *, name: str, category: str) -> str:
    """File the pack that set `name` makes in `category`, and return the
    category in force afterwards - `_UNSORTED` when the choice was the
    default or empty, which takes an earlier choice back rather than
    storing one (the same rule as pack_categories.set_for).

    Raises CategoryRefused for a name the library would not accept as a
    folder. A set with no member in the file keeps nothing: `_write`
    drops a category nobody is in."""
    kept = [entry for entry in _read_categories(config_path) if _key(entry) != name.casefold()]
    if pack_categories.is_default(category.strip()):
        _write(config_path, _read(config_path), kept)
        return UNSORTED_CATEGORY_NAME
    cleaned = pack_categories.clean(category)
    kept.append({"set_name": name, "category": cleaned, "set_at": _now_iso()})
    _write(config_path, _read(config_path), kept)
    return cleaned


@choice_files.serialized
def set_for(config_path: Path, *, unit_id: str, name: str, source_name: str) -> str:
    """Record that `unit_id` belongs to the pack `name`, and return the
    name cleaned. Raises SetNameRefused for a name the library would not
    accept as a folder.

    `source_name` is not used for anything - it is there so a person who
    opens the file sees which archive each sha1 belongs to.

    A name another set already has in other letter case joins that set,
    and the name returned is the set's own spelling."""
    cleaned = clean(name)
    entries = [entry for entry in _read(config_path) if entry.get("unit_id") != unit_id]
    entries.append(
        {"unit_id": unit_id, "set_name": cleaned, "source_name": source_name, "set_at": _now_iso()}
    )
    _write(config_path, entries)
    return _spellings(entries).get(cleaned.casefold(), cleaned)


@choice_files.serialized
def clear(config_path: Path, unit_id: str) -> bool:
    """Take this unit out of whatever set it was in. True when there was
    one to leave."""
    return forget(config_path, [unit_id]) > 0


@choice_files.serialized
def forget(config_path: Path, unit_ids: Iterable[str]) -> int:
    """Drop several at once and return how many went. Used by a finished
    run for the units it processed."""
    doomed = set(unit_ids)
    if not doomed:
        return 0
    entries = _read(config_path)
    kept = [entry for entry in entries if entry.get("unit_id") not in doomed]
    if len(kept) == len(entries):
        return 0
    _write(config_path, kept)
    return len(entries) - len(kept)


@choice_files.serialized
def rename(config_path: Path, old: str, new: str) -> int:
    """Rename a whole set at once, and return how many members moved.

    The one operation that would have been free if a set had an id and a
    name rather than being its name. It is worth the function: a typo in
    a five-member set is otherwise five corrections, each of which can be
    got wrong in the same way as the first.

    Raises SetNameRefused for a name the library would not accept.
    Merging one set into another by renaming it onto an existing name is
    allowed - the operator can see both, and refusing would make the
    obvious way to correct a split set ("Skelator" beside "Skellion")
    impossible.

    The set's category, library and technology go with it. Renamed ONTO a set that
    already has one, the target's stays: it is the set being joined, and
    the operator chose it while looking at it. The renamed set's own
    entry then has no members and `_write` drops it."""
    cleaned = clean(new)
    entries = _read(config_path)
    moved = 0
    for entry in entries:
        if _key(entry) == old.casefold():
            entry["set_name"] = cleaned
            entry["set_at"] = _now_iso()
            moved += 1
    if moved:
        # Onto a set already there in other letter case, the set is
        # joined under that one's spelling, as a box typed so would be;
        # the earliest `set_at` is what makes it so (_spellings). Its own
        # letter case changed, the set is renamed.
        chosen = []
        for read in (_read_categories, _read_libraries, _read_technologies):
            listed = read(config_path)
            if cleaned.casefold() != old.casefold() and not any(
                _key(entry) == cleaned.casefold() for entry in listed
            ):
                for entry in listed:
                    if _key(entry) == old.casefold():
                        entry["set_name"] = cleaned
            chosen.append(listed)
        _write(config_path, entries, *chosen)
    return moved


def as_scanned(sets: dict[str, str], units: Iterable[IntakeUnit]) -> dict[str, str]:
    """`sets` (unit_id -> set name, as `load` reads it) as this scan's
    units carry it.

    One thing differs from the file. RAR volumes the scan joined into one
    archive were each a unit of their own when the operator typed the set
    name on their rows, so the file names them one by one and the joined
    unit - whose id is made of all their names - is not in it. Where the
    set holds nothing else that is still here, it was saying exactly
    "these volumes are one", the join has done that, and the joined
    archive is in no set: a set of one archive with no cover would
    otherwise be held as a set of one. Where it holds other downloads too
    - a renders archive beside the volumes - the joined archive stays a
    member, and the set is built as it would have been.

    The entries for the separate volumes stay in the file until the
    download is gone - a run or Delete now deletes it, or a pre-check no
    longer finds it (planning/spent_choices.py forgets a joined unit's
    volumes too) - which is what lets a join that stops holding - a
    volume re-downloaded, damaged - fall back to the set the operator
    typed."""
    units = list(units)
    present = {unit.unit_id for unit in units}
    extended = dict(sets)
    for unit in units:
        group = unit.multipart
        if group is None or unit.unit_id in sets:
            continue
        volume_ids = {unit_id_of((part,)) for part in group.parts}
        names = {sets[volume_id] for volume_id in volume_ids if volume_id in sets}
        if len(names) != 1:
            continue
        (name,) = names
        others = [uid for uid, other in sets.items() if other == name and uid in present and uid not in volume_ids]
        if others:
            extended[unit.unit_id] = name
    return extended


def unit_ids(config_path: Path) -> set[str]:
    """Every download this file holds an entry for, the ones `load`
    would drop too: a pre-check forgets each one it no longer finds in
    stl_dl (planning/spent_choices.forget_gone)."""
    return {entry["unit_id"] for entry in _read(config_path) if isinstance(entry.get("unit_id"), str)}
