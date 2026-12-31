"""What *Move to library…* says before anything moves, of packs that are
selected or of whole categories.

The admin chooses the library, and one category for all the packs or none; the
pop-up says which packs go where, which need another name there, which stay and
why, and whether the library has room (execution/plan_move.py). It asks again as
something is chosen or typed, and once more when it is pressed: what it has not
said yet is said before anything moves.

It opens before the libraries have been asked, which can take a while for many
packs, and asks for the rest itself (`unchecked`). `Checks` keeps how far each
check is, for the pop-up to say meanwhile.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import category_moves, move_packs, plan_move
from omnichest3d.execution.category_folders import listed
from omnichest3d.execution.category_moves import Origin
from omnichest3d.execution.plan_move import Key, Plan, Report, Step, UnreadFolder
from omnichest3d.library_db import handover
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.paths import category_key, is_unsorted


@dataclass(frozen=True)
class Popup:
    #: The packs selected that are still there, and how many are not.
    ids: tuple[int, ...]
    vanished: int
    #: The libraries to choose from, and why each other one is not.
    libraries: tuple[LibraryFolder, ...]
    refusals: tuple[str, ...]
    categories: tuple[str, ...]
    #: The categories that move whole, where these are what is selected.
    whole: tuple[str, ...] = ()
    #: The libraries that can give packs of them, and those whose box is
    #: unchecked. One alone has no box.
    origins: tuple[Origin, ...] = ()
    left_alone: frozenset[int] = frozenset()
    #: No pack selected has a category to keep.
    all_unsorted: bool = False
    #: What was chosen.
    to: LibraryFolder | None = None
    category: str = ""
    new_category: str = ""
    #: Why the packs cannot go to that library or that category.
    refused: str | None = None
    plan: Plan | None = None
    hidden_says: str = ""
    #: Pressed after something changed that it had not said.
    changed: bool = False
    #: Drawn before the libraries were asked: it asks as it opens.
    unchecked: bool = False
    #: `_UNSORTED` alone, with no category chosen for its packs yet: there is
    #: nothing to check until one is.
    needs_category: bool = False
    #: How many of the packs that move, and of those that stay, it lists.
    listed: int = 500

    @property
    def title(self) -> str:
        if self.whole:
            what = f"“{self.whole[0]}”" if len(self.whole) == 1 else f"{len(self.whole):,} categories"
        else:
            what = "1 pack" if len(self.ids) == 1 else f"{len(self.ids):,} packs"
        return f"Move {what} to another library"

    @property
    def new_folders(self) -> int:
        """How many folders move that are no packs yet."""
        return 0 if self.plan is None else sum(pack.pack_id is None for pack in self.plan.going)

    @property
    def emptied(self) -> list[tuple[int, str]]:
        """The category folders that go too, each by its library."""
        return category_moves.emptied(self.plan.going) if self.whole and self.plan is not None else []

    @property
    def emptied_says(self) -> str:
        if self.plan is None or not self.emptied:
            return ""
        labels = {pack.from_folder_id: pack.library for pack in self.plan.going}
        libraries = listed(sorted({f"“{labels[library]}”" for library, _name in self.emptied}, key=str.casefold))
        names = sorted({name for _library, name in self.emptied}, key=str.casefold)
        if len(self.emptied) == 1:
            return f"The folder of “{names[0]}” will be removed from {libraries} when the folder is empty."
        whose = f"“{names[0]}”" if len(names) == 1 else "these categories"
        return f"The folders of {whose} will be removed from {libraries} when the folders are empty."

    @property
    def ready(self) -> bool:
        return self.plan is not None and self.plan.can_go

    @property
    def seen_for(self) -> str:
        """The library and the category that it speaks of."""
        return f"{self.to.id if self.to else ''}|{self.new_category.strip() or self.category}"

    @property
    def seen(self) -> str:
        """A stamp of what it says of each pack. Not the names typed, nor
        the packs left out, which are the admin's own."""
        if self.plan is None:
            return ""
        taken = {clash.key for clash in self.plan.clashes}
        said = [
            self.seen_for,
            *(f"goes {one.key} {one.category}" for one in self.plan.going if one.key not in taken),
            *(f"name {one.key} {one.category}" for one in self.plan.clashes),
            *(f"stays {one.key} {one.why}" for one in self.plan.stays),
        ]
        return hashlib.sha256("\n".join(sorted(said)).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def asked(
    conn: sqlite3.Connection,
    config: Config,
    pack_ids: Sequence[int],
    *,
    whole: Sequence[str] = (),
    left_alone: Collection[int] = (),
    to_id: int | None = None,
    category: str = "",
    new_category: str = "",
    names: Mapping[Key, str] | None = None,
    left_out: Collection[Key] = (),
    check: bool = True,
    report: Report = lambda step: None,
) -> Popup:
    """The pop-up for these packs, or for every pack of the categories `whole`,
    but for those of the libraries `left_alone`. A library that is the only one
    they can go to is chosen to begin with. Without a `check` it says what the
    packs can choose from, and nothing of what would happen to them."""
    whole = tuple({category_key(name): name for name in whole}.values())
    if whole:
        pack_ids = [pack_id for ids in category_moves.packs_of(conn, whole).values() for pack_id in ids]
    rows = library_db.selected_pack_rows(conn, list(pack_ids))
    usable, refusals = plan_move.destinations(conn)
    held = {row["folder_id"] for row in rows}
    choices = [library for library in usable if held != {library.id}]
    if to_id is None and len(choices) == 1:
        to_id = choices[0].id
    popup = Popup(
        ids=tuple(row["id"] for row in rows),
        vanished=len(set(pack_ids)) - len(rows),
        libraries=tuple(choices),
        refusals=tuple(refusals),
        categories=tuple(name for name in library_db.list_categories(conn) if not is_unsorted(name)),
        whole=tuple(sorted(whole, key=lambda name: (is_unsorted(name), name.casefold()))),
        all_unsorted=all(is_unsorted(name) for name in whole)
        if whole
        else bool(rows) and all(move_packs.has_no_category(row["category"]) for row in rows),
        to=next((library for library in choices if library.id == to_id), None),
        category=category,
        new_category=new_category,
    )
    if popup.to is None or not (rows or whole):
        return popup
    chosen = new_category.strip() or category or None
    if whole and popup.all_unsorted and chosen is None:
        return replace(popup, needs_category=True)
    if not check:
        return replace(popup, unchecked=True)
    try:
        ids: Sequence[int] = popup.ids
        folders: list[UnreadFolder] = []
        if whole:
            found = category_moves.look(conn, whole, popup.to, report)
            left_alone = frozenset(left_alone) if len(found.origins) > 1 else frozenset()
            popup = replace(popup, origins=found.origins, left_alone=left_alone)
            giving = [one for one in found.origins if one.id not in left_alone]
            ids = [*(pack_id for one in giving for pack_id in one.packs), *found.kept]
            folders = [folder for one in giving for folder in one.folders]
        plan = plan_move.plan_move(
            conn,
            config,
            ids,
            popup.to,
            category=chosen,
            folders=folders,
            names=names,
            left_out=left_out,
            report=report,
        )
    except plan_move.MoveRefused as why:
        said = str(why)
        return replace(popup, refused=said[:1].upper() + said[1:] + ("" if said.endswith(".") else "."))
    return replace(popup, plan=plan, hidden_says=_hidden_says(conn, plan))


def _hidden_says(conn: sqlite3.Connection, plan: Plan) -> str:
    """Hidden from viewers wins, said where the category chosen changes
    something."""
    if plan.category is None or not plan.going:
        return ""
    count = len(plan.going)
    hidden = {category_key(name) for name in library_db.list_hidden_categories(conn)}
    these = "this pack" if count == 1 else "these packs"
    if category_key(plan.category) in hidden:
        return f"“{plan.category}” is hidden, so {these} will be hidden from viewers too."
    marked = set(handover.hidden_among(conn, [pack.pack_id for pack in plan.going if pack.pack_id is not None], None))
    stay = [pack for pack in plan.going if pack.pack_id not in marked and category_key(pack.from_category) in hidden]
    if not stay:
        return ""
    if len(stay) == count:
        return f"{these[:1].upper()}{these[1:]} {'stays' if count == 1 else 'stay'} hidden from viewers."
    return f"{len(stay):,} of these packs {'stays' if len(stay) == 1 else 'stay'} hidden from viewers."


class Superseded(Exception):
    """The pop-up has asked again for something else, and nobody waits for
    this check any more."""


class Checks:
    """How far the check of each open pop-up is, by the mark that the pop-up
    was drawn with. Forgotten as the check ends."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: dict[str, tuple[object, Step | None]] = {}

    @staticmethod
    def mark() -> str:
        return secrets.token_urlsafe(12)

    @contextmanager
    def of(self, mark: str, *, pressed: bool = False) -> Iterator[Report]:
        """What a check of the pop-up `mark` reports its steps to. The next
        check of the same pop-up ends it with Superseded, unless it is the
        one of the press."""
        mark, this = mark or self.mark(), object()

        def report(step: Step) -> None:
            with self._lock:
                if self._is(mark, this):
                    self._current[mark] = (this, step)
                elif not pressed:
                    raise Superseded

        with self._lock:
            self._current[mark] = (this, None)
        try:
            yield report
        finally:
            with self._lock:
                if self._is(mark, this):
                    del self._current[mark]

    def _is(self, mark: str, this: object) -> bool:
        return mark in self._current and self._current[mark][0] is this

    def step(self, mark: str) -> Step | None:
        """None where nothing is being checked, or nothing is known yet."""
        with self._lock:
            return self._current.get(mark, (None, None))[1]
