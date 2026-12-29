"""What *Rename…* and *Merge…* on the Categories page say before anything
moves.

One pop-up, whose box says which it is: a category given a name nothing
has is renamed (execution/rename_category.py), and one given another
category's name is merged into it (execution/merge_categories.py), which
the pop-up says in a warning of its own before the button can be pressed.
Several categories, and `_UNSORTED`, are always merged.

Either way a folder the tool has not read yet goes along, and has a box
that makes it a pack.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import merge_categories, rename_category
from omnichest3d.execution.category_folders import ChangeRefused, Unread, alike, fold, listed, quoted
from omnichest3d.paths import category_key, is_unsorted

#: How many folders not read yet have a box each. More than this are for
#: Refresh library, which can be paused.
MOST_BOXES = 300


@dataclass(frozen=True)
class TagRow:
    """One category of a merge, and the box that keeps its name."""

    name: str
    packs: int
    #: The tag it becomes; None for `_UNSORTED` and for a name too long.
    tag: str | None
    ticked: bool
    #: It is the one merged into.
    stays: bool
    unsorted: bool


@dataclass(frozen=True)
class FolderRow:
    """A folder not in the library yet, and the box that makes it a
    pack."""

    folder: Unread
    #: What its box sends: a stamp of its path, whose name can hold what a
    #: form would change.
    value: str
    ticked: bool


@dataclass(frozen=True)
class Popup:
    names: tuple[str, ...]
    typed: str
    #: Why nothing can be done, whatever the name.
    cannot: str | None = None
    #: Why it cannot be `typed`.
    refused: str | None = None
    found: rename_category.Found | None = None
    #: The new name, where this is a rename.
    new: str | None = None
    merges: bool = False
    plan: merge_categories.Plan | None = None
    rows: tuple[TagRow, ...] = ()
    #: The boxes unticked for categories not listed now, kept for when
    #: they are again.
    unticked: tuple[str, ...] = ()
    folders: tuple[FolderRow, ...] = ()
    #: The same of the folders' boxes.
    folders_unticked: tuple[str, ...] = ()
    moves: str = ""
    #: Every category, for the box's list.
    known: tuple[str, ...] = ()
    #: A stamp of what it warns about: pressed after that changed, it
    #: asks again.
    seen: str = ""

    @property
    def title(self) -> str:
        if len(self.names) == 1:
            unsorted = is_unsorted(self.names[0])
            return f"{'Merge' if unsorted else 'Rename'} “{self.names[0]}”"
        return f"Merge {len(self.names):,} categories"

    @property
    def can_go(self) -> bool:
        if self.merges:
            return self.plan is None or self.plan.can_go
        return self.found is not None and self.found.can_go

    @property
    def ready(self) -> bool:
        """Whether the button does what the pop-up says."""
        settled = self.plan is not None if self.merges else self.new is not None
        return self.cannot is None and self.refused is None and settled and self.can_go

    @property
    def boxes(self) -> bool:
        return len(self.folders) <= MOST_BOXES

    @property
    def folders_offered(self) -> str:
        """The boxes drawn, and those unticked earlier, for the next
        answer to keep."""
        return ",".join([*(row.value for row in self.folders if self.boxes), *self.folders_unticked])

    @property
    def to_add(self) -> frozenset[Path]:
        """The folders ticked."""
        return frozenset(row.folder.path for row in self.folders if self.boxes and row.ticked)


def merges(conn: sqlite3.Connection, names: Sequence[str], typed: str) -> bool:
    """Whether giving `names` the name `typed` is a merge."""
    if len(names) != 1 or is_unsorted(names[0]):
        return True
    known = {*library_db.list_categories(conn), *library_db.list_hidden_categories(conn)}
    key = category_key(names[0])
    return any(category_key(other) != key and alike(other, typed.strip()) for other in known)


def asked(
    conn: sqlite3.Connection,
    config: Config,
    names: Sequence[str],
    typed: str | None,
    *,
    offered: Collection[str] = (),
    tags: Collection[str] = (),
    folders: str = "",
    add: Collection[str] = (),
    pressed: bool = False,
) -> Popup:
    """The pop-up for `names` with `typed` in its box; None for one just
    opened, which has the category's own name there, or nothing for a
    merge. Of the categories `offered` a box, those in `tags` have it
    ticked; every other box starts ticked. So do the boxes of the folders
    not read yet: `folders` are those offered one, as `folders_offered`
    gave them, and `add` those ticked. A box emptied to type in is
    refused only once the button is `pressed`."""
    names = list({category_key(name): name for name in names}.values())
    if not names:
        return Popup((), "", cannot="Select two or more categories to merge them.")
    try:
        if typed is None:
            typed = "" if merges(conn, names, "") else names[0]
        if merges(conn, names, typed):
            popup = _merge(conn, config, names, typed, set(offered) - set(tags), pressed)
        else:
            popup = _rename(conn, config, names[0], typed, pressed)
        return _with_folders(popup, set(filter(None, folders.split(","))) - set(add))
    except ChangeRefused as why:
        return Popup(tuple(names), typed or "", cannot=_sentence(why))


def _sentence(why: ChangeRefused) -> str:
    """The refusal as a sentence of its own: a folder name's
    (library_moves.refuse_bad_component) is a clause, written to follow
    *Could not move:*."""
    said = str(why)
    return f"{said[:1].upper()}{said[1:]}{'' if said.endswith('.') else '.'}"


def _with_folders(popup: Popup, unticked: set[str]) -> Popup:
    unread = (popup.plan.unread if popup.plan is not None else ()) if popup.merges else popup.found.unread
    rows = tuple(
        FolderRow(folder, value, value not in unticked) for folder in unread for value in [_stamp(folder.path)]
    )
    return replace(popup, folders=rows, folders_unticked=tuple(sorted(unticked - {row.value for row in rows})))


def _rename(conn: sqlite3.Connection, config: Config, name: str, typed: str, pressed: bool) -> Popup:
    found = rename_category.look(conn, config, name)
    if typed == name:
        # As the page spells it, where its folders differ.
        typed = found.category
    new, refused = None, None
    try:
        new = rename_category.new_name(found, typed)
        if new is None and pressed:
            refused = f"“{found.category}” is its name now. Type another name."
    except ChangeRefused as why:
        refused = _sentence(why) if pressed or typed.strip() else None
    return Popup(
        names=(found.category,),
        typed=typed,
        refused=refused,
        found=found,
        new=new,
        moves=_rename_moves(found, new),
        known=tuple(sorted((other for other in found.others if not is_unsorted(other)), key=fold)),
        seen=_stamp(*found.stays, *found.unread),
    )


def _rename_moves(found: rename_category.Found, new: str | None) -> str:
    """How many packs move, and in which libraries: not one that spells
    the category so already."""
    if new is None or not found.can_go:
        return ""
    return _moves([(part.label, part.packs) for part in found.parts if part.packs and part.folder.name != new], new)


def _merge(
    conn: sqlite3.Connection, config: Config, names: Sequence[str], typed: str, unticked: set[str], pressed: bool
) -> Popup:
    found = merge_categories.look(conn, config, names)
    plan, refused = None, None
    if typed.strip() or pressed:
        try:
            plan = merge_categories.into(conn, config, found, typed)
        except ChangeRefused as why:
            refused = _sentence(why)
    target = plan.target if plan is not None else None
    rows = tuple(
        TagRow(
            one.name, one.packs, one.tag, one.name not in unticked, one.name == target, is_unsorted(one.name)
        )
        for one in sorted(found.sources, key=lambda one: (is_unsorted(one.name), fold(one.name)))
    )
    boxes = {row.name for row in rows if row.tag and not row.stays}
    return Popup(
        names=tuple(row.name for row in rows),
        typed=typed,
        refused=refused,
        merges=True,
        plan=plan,
        rows=rows,
        unticked=tuple(sorted(unticked - boxes)),
        moves=_merge_moves(plan) if plan is not None else "",
        known=tuple(sorted((name for name in found.known if not is_unsorted(name)), key=fold)),
        seen=_merge_stamp(plan) if plan is not None else "",
    )


def _merge_moves(plan: merge_categories.Plan) -> str:
    if not plan.can_go:
        return "" if plan.stays or plan.stuck else "No packs are in it."
    emptied = [name for name in plan.moving if not is_unsorted(name)]
    said = [_moves(plan.by_library, plan.target)]
    if len(emptied) == 1:
        said.append("The old folder is removed once it is empty.")
    elif emptied:
        said.append("The old folders are removed once they are empty.")
    if len(emptied) < len(plan.moving):
        said.append("“_UNSORTED” stays, for packs without a category.")
    return " ".join([*said, "A merge cannot be undone."])


def _merge_stamp(plan: merge_categories.Plan) -> str:
    return _stamp(
        plan.target,
        plan.joins,
        *((move.pack.id, move.pack.folder, move.target) for move in plan.moves),
        *plan.stays,
        *plan.stuck,
        *plan.waiting,
        *(one.name for one in plan.sources if one.hidden),
    )


def _moves(parts: Sequence[tuple[str, int]], new: str) -> str:
    """*5 packs move to “War”: 3 in “Models” and 2 in “Miniatures”. …*"""
    if not parts:
        return "No packs are in it."
    total = sum(packs for _label, packs in parts)
    said = f"{total:,} {'pack moves' if total == 1 else 'packs move'} to “{new}”"
    if len(parts) == 1:
        return f"{said}, in “{parts[0][0]}”."
    return f"{said}: {listed([f'{packs:,} in “{label}”' for label, packs in parts])}. Each stays in its own library."


def _stamp(*said: object) -> str:
    return hashlib.sha256("\n".join(map(str, said)).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def hidden_says(popup: Popup) -> str:
    """Hidden wins, said where it changes something."""
    marked: list[str] = []
    name = popup.new
    if popup.plan is not None:
        name = popup.plan.target
        marked = [one.name for one in popup.plan.sources if one.hidden]
    elif popup.found is not None and popup.found.hidden:
        marked = [popup.found.category]
    if name is None or not marked or (popup.merges and popup.plan is not None and popup.plan.target_hidden):
        return ""
    are = "is" if len(marked) == 1 else "are"
    return f"{quoted(marked)} {are} hidden, so “{name}” will be hidden from viewers too."
