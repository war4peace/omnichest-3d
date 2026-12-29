"""Where a new pack goes.

**The rule**: a new pack goes to the library which holds its category. Without a
category, with a new one, or with one that several libraries hold, the default library of
the Settings page is selected, and the admin can pick another.

**And any library can be picked**: a category that the library lacks is created there. So
the cell is always a select, and the rule only says which library it starts on:

| The row's category | Selected until another is picked |
|---|---|
| in exactly one library, which can be written | that library |
| none (`_UNSORTED`) | the default |
| new (in no library yet) | the default |
| in two or more libraries | the default (the select lists them) |
| only in libraries that cannot be written | the default, saying why |

The run creates the category's folder in the library picked when it is
not there yet (execution/categorize.py), as it does for a new category.

"A category is in a library" when a pack in that library has it -
`packs.category` with `folder_id`, off the database, as
library_db.list_categories reads categories. A library set aside holds
none: its packs are out of the collection until it comes back.

**A saved choice is always honoured**, whatever the category: a category
typed after a library was picked leaves the pick alone, as every edit on
the page touches only its own field. A choice naming a library that is
gone or set aside is dropped when it is read. One naming a library still
in the collection that cannot be written now holds the pack
(LIBRARY_NOT_WRITABLE) rather than filing it elsewhere - a pack cannot be
moved between libraries yet, so one filed in the wrong library would stay
there.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.planning import pack_categories, pack_libraries, pack_sets
from omnichest3d.report.models import LibraryOption, LibraryPlace, PrecheckLibraries


def found(conn: sqlite3.Connection | None, config: Config) -> PrecheckLibraries:
    """The libraries as a pre-check finds them now: every one not set
    aside, each asked whether a new pack could be filed into it, the
    default, and the categories each holds.

    Asked of each share and not kept (library_folders.remember): a
    pre-check writes nothing. With no database yet - a first
    install's first pre-check - there is one library, the first
    configured, and nothing in it."""
    if conn is None:
        unrecorded = library_folders.unrecorded(config)
        if not unrecorded:
            # No library at all, as a fresh container starts:
            # intake_refusal says to add one before a pre-check runs.
            return PrecheckLibraries(every=())
        first = unrecorded[0]
        option = LibraryOption(id=first.id, label=first.label, path=first.path)
        return PrecheckLibraries(every=(option,), default_id=option.id)
    known = [library for library in library_folders.folders(conn) if library.set_aside_at is None]
    if not known:
        known = library_folders.unrecorded(config)[:1]
    every = []
    for library in known:
        refusal, state = "", ""
        if library.id:
            refused = library_folders.refusal(conn, library, consequence=library_folders.NO_NEW_PACKS, keep=False)
            refusal = refused.sentence or ""
            state = "not there" if refused.found.unavailable else "read-only" if refused.found.read_only else ""
        every.append(
            LibraryOption(
                id=library.id,
                label=library.label,
                path=library.path,
                refusal=refusal,
                state=state,
                thumbnails_held=library.thumbnails_held_at is not None,
            )
        )
    default = library_folders.default_folder(conn, config)
    return PrecheckLibraries(
        every=tuple(every),
        default_id=default.id if default is not None else every[0].id if every else None,
        categories=library_db.categories_by_library_folder(conn),
    )


def _place(option: LibraryOption, **cell) -> LibraryPlace:
    return LibraryPlace(
        id=option.id, label=option.label, path=option.path, thumbnails_held=option.thumbnails_held, **cell
    )


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _note(category: str, holders: list[LibraryOption]) -> str:
    """What the cell says about where the category already is, when that
    is not where the pack can simply go: only why the libraries holding
    it cannot take it. A category in two libraries or more says nothing."""
    if holders and all(holder.refusal for holder in holders):
        return f"{category} is in " + _listed([f"“{h.label}”, which is {h.state or 'set aside'}" for h in holders])
    return ""


def library_for(category: str | None, choice: int | None, libraries: PrecheckLibraries) -> LibraryPlace:
    """Which library one new pack goes into, by the rule (this module's
    table), and what its Library cell shows.

    `category` is the one in force for the row (None or `_UNSORTED` for
    none), `choice` the library saved for it in the pre-check, if any."""
    holders = (
        []
        if pack_categories.is_default(category)
        else [option for option in libraries.every if category in libraries.categories.get(option.id, ())]
    )
    note = _note(category or "", holders)
    chosen = libraries.option(choice)
    if chosen is not None:
        return _place(chosen, chosen=True, note=note, refusal=chosen.refusal)
    if len(holders) == 1 and not holders[0].refusal:
        return _place(holders[0])
    default = libraries.default
    return _place(default, note=note, refusal=default.refusal)


@dataclass(frozen=True)
class Chosen:
    """What the operator chose in the pre-check that decides a library:
    each unit's category and library, and each pack set's - and, read with
    them because describe_pack_sets takes this one argument, each set's
    print technology, which decides no library."""

    categories: dict[str, str]
    libraries: dict[str, int]
    set_categories: dict[str, str]
    set_libraries: dict[str, int]
    set_technologies: dict[str, str] = field(default_factory=dict)
    #: What a unit's, and a set's, row says about a category that was
    #: renamed while its choice waited (pack_categories.note).
    category_notes: dict[str, str] = field(default_factory=dict)
    set_category_notes: dict[str, str] = field(default_factory=dict)


def chosen(config_path: Path, libraries: PrecheckLibraries) -> Chosen:
    """The choice files, read once. A library that is gone or set aside
    is not in `libraries.every`, so a choice naming one is dropped here."""
    known = {option.id for option in libraries.every}
    return Chosen(
        categories=pack_categories.load(config_path),
        libraries=pack_libraries.load(config_path, known),
        set_categories=pack_sets.categories(config_path),
        set_libraries=pack_sets.libraries(config_path, known),
        set_technologies=pack_sets.technologies(config_path),
        category_notes=pack_categories.notes(config_path),
        set_category_notes=pack_sets.category_notes(config_path),
    )


def place_of_set(libraries: PrecheckLibraries, chosen: Chosen, name: str) -> LibraryPlace:
    """Where the pack a set builds goes: by its own category and choice,
    on the set's row."""
    return library_for(chosen.set_categories.get(name), chosen.set_libraries.get(name), libraries)


def place_of(
    libraries: PrecheckLibraries, chosen: Chosen, unit_id: str, *, merging_set: str | None = None
) -> LibraryPlace:
    """Where one unit's pack goes. A member of a set that merges goes
    where its set does: it is extracted into the library the set's pack
    is built in, and the merge never crosses libraries
    (execution/merge.py)."""
    if merging_set:
        return place_of_set(libraries, chosen, merging_set)
    return library_for(chosen.categories.get(unit_id), chosen.libraries.get(unit_id), libraries)


def add_refusal(libraries: PrecheckLibraries | None, pack_name: str, pack_path: str) -> str:
    """Why a download's new files cannot be added to the pack at
    `pack_path` - its library cannot be written - or "" when they can."""
    if libraries is None:
        return ""
    library = libraries.containing(pack_path)
    if library is None or not library.refusal:
        return ""
    return f"“{library.label}” is {library.state or 'set aside'}, so nothing can be added to “{pack_name}”."
