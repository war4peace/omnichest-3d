"""Several categories made one, or `_UNSORTED`'s packs given a category
(architecture.md, "The Categories page").

Each pack moves as *Change category…* moves one
(execution/recategorize.py): its folder, then its row, and the folder
back if the row refuses, within its own library. A category is one name
across the libraries, so the packs of every library that has it go.

**`look`, then `into`, then `merge`.** `look` asks the shares about what is
ticked, whatever it goes into: which packs can be moved, what cannot be
written, and which folders the tool has not read yet. `into` settles the
rest for the name typed: whose packs join whose, which get a longer name
because another pack there has theirs, and what stays. Nothing is moved
that `into` did not list.

**One pack at a time, and the pack in hand is finished**. What has moved
stays moved, whatever stops the rest. The pack in hand is written down
before its folder moves (`FILENAME`), and `settle` brings its row to its
folder at the next start, so a server cut off between the two loses
nothing, and goes on with nothing by itself. What follows the last pack
(`_finish`) is written down there too, and done again if it was cut off.

A folder the tool has not read yet moves as a pack does, and becomes one
once every pack has moved, if its box was ticked
(execution/new_folders.py).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from omnichest3d import access_problems, deletions, library_db, library_folders, library_permissions
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import category_folders, library_moves, new_folders
from omnichest3d.execution.category_folders import (
    ChangeRefused,
    Unread,
    alike,
    fold,
    folders_not_read_yet,
    is_folder,
    its_packs,
    quoted,
)
from omnichest3d.paths import category_key, is_unsorted

logger = logging.getLogger(__name__)

#: The pack in hand, beside the choice files.
FILENAME = "category_merge.json"

#: How many packs that could not be moved the result names; the log has
#: them all.
NAMED = 10


@dataclass(frozen=True)
class Source:
    """A category ticked."""

    name: str
    packs: int
    hidden: bool

    @property
    def tag(self) -> str | None:
        """Its name as a tag on its packs: none for `_UNSORTED`, which
        is no category, nor for a name longer than a tag can be."""
        if is_unsorted(self.name):
            return None
        try:
            return library_db.normalize_tag_name(self.name)
        except library_db.TagRefused:
            return None


@dataclass(frozen=True)
class Pack:
    """A pack of a ticked category, or a folder there that is none to the
    tool yet (`id` None)."""

    id: int | None
    folder: Path
    #: The category as the page spells it, which can differ from its
    #: folder's name in letter case.
    category: str
    library_id: int

    @property
    def name(self) -> str:
        return self.folder.name


@dataclass(frozen=True)
class Library:
    """One holding something of a ticked category, as its share was found."""

    id: int
    label: str
    root: Path
    names: tuple[str, ...]


@dataclass(frozen=True)
class Blocked:
    """Packs that stay, by category, and the sentence that says why, given
    what they do instead: *so its 3 packs stay in “Lamps”*."""

    packs: tuple[tuple[str, int], ...]
    says: Callable[[str], str]

    def of(self, moving: Collection[str]) -> list[str]:
        """The categories it keeps, of those whose packs were to move."""
        return [category for category, _packs in self.packs if category in moving]

    def sentence(self, moving: Collection[str]) -> str:
        total = sum(packs for category, packs in self.packs if category in moving)
        return self.says(f"{its_packs(total)} in {quoted(self.of(moving))}")


@dataclass(frozen=True)
class Stuck:
    """One pack that stays, and why."""

    name: str
    category: str
    library: str
    why: str


@dataclass(frozen=True)
class Found:
    """What is ticked, whatever it goes into."""

    sources: tuple[Source, ...]
    packs: tuple[Pack, ...]
    libraries: tuple[Library, ...]
    blocked: tuple[Blocked, ...]
    stuck: tuple[Stuck, ...]
    #: Every category and its packs, one hidden with none in it too.
    known: dict[str, int]
    hidden: frozenset[str]


@dataclass(frozen=True)
class Move:
    pack: Pack
    target: Path

    @property
    def longer(self) -> str | None:
        """The name it gets because another pack there has its own."""
        return self.target.name if self.target.name != self.pack.name else None


@dataclass(frozen=True)
class Plan:
    """What merging does, everything the pop-up says included."""

    target: str
    #: Whether it is hidden already.
    target_hidden: bool
    #: The packs the category has already; None for a new one.
    joins: int | None
    sources: tuple[Source, ...]
    moves: tuple[Move, ...]
    libraries: tuple[Library, ...]
    #: A sentence for each library, and each folder, that cannot be
    #: written.
    stays: tuple[str, ...]
    stuck: tuple[Stuck, ...]
    #: What waits on the Import page for a category that will be gone.
    waiting: tuple[str, ...]

    @property
    def moving(self) -> tuple[str, ...]:
        """The categories whose packs move: not the one they go into."""
        return tuple(one.name for one in self.sources if one.name != self.target)

    @property
    def packs(self) -> int:
        return sum(1 for move in self.moves if move.pack.id is not None)

    @property
    def by_library(self) -> list[tuple[str, int]]:
        counts = Counter(move.pack.library_id for move in self.moves if move.pack.id is not None)
        return [(library.label, counts[library.id]) for library in self.libraries if counts[library.id]]

    @property
    def longer(self) -> list[Move]:
        return sorted((move for move in self.moves if move.longer), key=lambda move: fold(move.pack.name))

    @property
    def unread(self) -> list[Unread]:
        """Each folder not read yet."""
        labels = {library.id: library.label for library in self.libraries}
        return [
            Unread(move.pack.folder, move.pack.category, labels[move.pack.library_id])
            for move in self.moves
            if move.pack.id is None
        ]

    @property
    def can_go(self) -> bool:
        """Whether there is anything to do: something to move, or a
        category with nothing in it, of which only the name is left."""
        if self.moves:
            return True
        return not (self.stays or self.stuck) and any(not is_unsorted(name) for name in self.moving)


@dataclass(frozen=True)
class Merged:
    """What a merge did."""

    sources: tuple[str, ...]
    target: str
    asked: int
    packs: int = 0
    longer: int = 0
    stopped: bool = False
    stays: tuple[str, ...] = ()
    #: The categories that are no more.
    gone: tuple[str, ...] = ()
    #: What lost its choice on the Import page.
    cleared: tuple[str, ...] = ()
    #: The folders that became packs.
    added: new_folders.Added = new_folders.Added()
    #: The folders not read yet that Stop kept where they were.
    unmoved: tuple[str, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        """The categories that are not what they were."""
        return *self.gone, self.target

    def lines(self) -> list[str]:
        """What the page and the progress control say it did."""
        what = f"{self.packs:,} {'pack' if self.packs == 1 else 'packs'}"
        longer = f", {self.longer:,} of them with a longer name" if self.longer else ""
        if self.stopped:
            first = f"Stopped. {self.packs:,} of {self.asked:,} packs moved to “{self.target}”{longer}."
            if self.packs < self.asked:
                first += " The rest are where they were."
            elif self.unmoved:
                are = "is where it was" if len(self.unmoved) == 1 else "are where they were"
                first += f" {new_folders.named(self.unmoved, 'folder')} {are}."
        elif self.packs or not self.stays:
            first = f"Merged {quoted(self.sources, most=12)} into “{self.target}”: {what} moved{longer}."
        else:
            first = f"No pack moved to “{self.target}”."
        return [first, *self.added.lines(), *self.stays]


def look(conn: sqlite3.Connection, config: Config, names: Sequence[str]) -> Found:
    """What is ticked, asked of the shares now: every library with a pack
    of it, every category folder, and every pack's own, can each be found
    and written."""
    category_folders.refuse_after_a_cut_off_run(config)
    library_folders.sync(conn, config)
    hidden = {category_key(name): name for name in library_db.list_hidden_categories(conn)}
    counts = library_db.packs_per_category(conn)
    # The spelling the packs have wins over the hidden mark's.
    spelled = {**hidden, **{category_key(name): name for name in counts}}
    known = {name: counts.get(name, 0) for name in spelled.values()}

    ticked: dict[str, str] = {}
    for name in names:
        key = category_key(name)
        if key not in spelled and not is_unsorted(name):
            raise ChangeRefused(f"There is no category “{name}” anymore.")
        ticked[key] = spelled.get(key, name)
    sources = [Source(name, known.get(name, 0), key in hidden) for key, name in ticked.items()]

    mine: dict[int | None, list[Pack]] = defaultdict(list)
    for row in library_db.packs_in_categories(conn, list(ticked.values())):
        name = ticked[category_key(row["category"])]
        mine[row["folder_id"]].append(Pack(row["id"], Path(row["stl_out_path"]), name, row["folder_id"]))

    packs: list[Pack] = []
    libraries: list[Library] = []
    blocked: list[Blocked] = []
    stuck: list[Stuck] = []
    for library in library_folders.folders(conn):
        here = mine.pop(library.id, [])
        refused = library_folders.refusal(conn, library)
        if refused:
            blocked.append(Blocked(_counted(here), _refused(refused)))
            continue
        try:
            root = tuple(sorted(os.listdir(library.path)))
        except OSError as exc:
            blocked.append(Blocked(_counted(here), _unreadable(library.label, library.path, exc)))
            continue
        if not os.access(library.path, os.W_OK | os.X_OK):
            blocked.append(Blocked(_counted(here), _unwritable(library.label)))
            continue
        libraries.append(Library(library.id, library.label, library.path, root))
        folders: dict[Path, list[Pack]] = defaultdict(list)
        for pack in here:
            folders[pack.folder.parent].append(pack)
        for entry in root:
            if category_key(entry) in ticked and is_folder(library.path / entry):
                folders.setdefault(library.path / entry, [])
        for folder in sorted(folders):
            inside = folders[folder]
            name = ticked.get(category_key(folder.name), folder.name)
            try:
                there = set(os.listdir(folder))
            except OSError as exc:
                blocked.append(Blocked(_counted(inside), _unreadable(library.label, folder, exc)))
                continue
            if not os.access(folder, os.W_OK | os.X_OK):
                blocked.append(Blocked(_counted(inside), _unchangeable(library.label, folder)))
                continue
            unread = [Pack(None, folder / one, name, library.id) for one in folders_not_read_yet(conn, folder)]
            for pack in [*inside, *unread]:
                why = None
                if pack.name not in there:
                    why = "its folder is not there"
                elif not os.access(pack.folder, os.W_OK | os.X_OK):
                    why = "its folder cannot be changed now"
                if why is None:
                    packs.append(pack)
                else:
                    stuck.append(Stuck(pack.name, pack.category, library.label, why))
    elsewhere = [pack for rest in mine.values() for pack in rest]
    if elsewhere:
        one = len(elsewhere) == 1
        blocked.append(
            Blocked(
                _counted(elsewhere),
                lambda keeps: f"{len(elsewhere):,} {'pack is' if one else 'packs are'} in no library, so {keeps}.",
            )
        )
    return Found(
        sources=tuple(sources),
        packs=tuple(packs),
        libraries=tuple(libraries),
        blocked=tuple(blocked),
        stuck=tuple(sorted(stuck, key=lambda one: (fold(one.name), one.category))),
        known=known,
        hidden=frozenset(spelled[key] for key in hidden),
    )


def _counted(packs: Sequence[Pack]) -> tuple[tuple[str, int], ...]:
    return tuple(Counter(pack.category for pack in packs).items())


def _refused(refused: library_folders.Refusal) -> Callable[[str], str]:
    return lambda keeps: replace(refused, consequence=keeps).sentence or ""


def _unreadable(label: str, path: Path, exc: OSError) -> Callable[[str], str]:
    why = access_problems.describe(path, exc)
    return lambda keeps: f"“{label}” could not be read ({why}), so {keeps}."


def _unwritable(label: str) -> Callable[[str], str]:
    return lambda keeps: f"“{label}” cannot be written now, so {keeps}."


def _unchangeable(label: str, folder: Path) -> Callable[[str], str]:
    return lambda keeps: f"“{folder.name}” in “{label}” cannot be changed now, so {keeps}."


def into(conn: sqlite3.Connection, config: Config, found: Found, typed: str) -> Plan:
    """What merging what was `found` into the category `typed` does.
    Raises ChangeRefused for a name it cannot have."""
    name = library_moves.refuse_bad_component(typed, what="category name", refuse=ChangeRefused)
    if is_unsorted(name):
        raise ChangeRefused("“_UNSORTED” is for packs without a category. Type another name.")
    # As it is spelled; one that differs in letter case or in how an
    # accent is written is the same folder on Windows.
    same = [one for one in found.known if not is_unsorted(one) and alike(one, name)]
    target = name if name in same else next(iter(same), name)
    moving = {one.name for one in found.sources} - {target}
    if not moving:
        raise ChangeRefused(f"“{target}” is the only category selected. Type another name.")

    sizes = {one.name: one.packs for one in found.sources}
    waiting_packs = sorted(
        (pack for pack in found.packs if pack.category in moving),
        # A folder not read yet gives way to every pack; then the larger
        # category's keeps its name.
        key=lambda pack: (pack.id is None, -sizes[pack.category], fold(pack.category), fold(pack.name), pack.name),
    )
    by_library: dict[int, list[Pack]] = defaultdict(list)
    for pack in waiting_packs:
        by_library[pack.library_id].append(pack)

    moves: list[Move] = []
    blocked = list(found.blocked)
    for library in found.libraries:
        here = by_library.get(library.id)
        if not here:
            continue
        folder = _folder_in(library, target)
        reason, taken = _room_in(conn, library, folder)
        if reason is not None:
            blocked.append(Blocked(_counted([pack for pack in here if pack.id is not None]), reason))
            continue
        for pack in here:
            given = pack.name if fold(pack.name) not in taken else _longer(pack, taken)
            taken.add(fold(given))
            moves.append(Move(pack, folder / given))
    stuck = tuple(one for one in found.stuck if one.category in moving)
    blocked = [one for one in blocked if one.of(moving)]
    left = {one.category for one in stuck}.union(*(one.of(moving) for one in blocked))
    return Plan(
        target=target,
        target_hidden=target in found.hidden,
        joins=found.known[target] if target in found.known else None,
        sources=found.sources,
        moves=tuple(moves),
        libraries=found.libraries,
        stays=tuple(one.sentence(moving) for one in blocked),
        stuck=stuck,
        waiting=tuple(
            waits
            for one in found.sources
            if one.name in moving and one.name not in left and not is_unsorted(one.name)
            for waits in category_folders.waiting_for(config, one.name)
        ),
    )


def _folder_in(library: Library, target: str) -> Path:
    """The folder of `target` in one library: the one it has, in its own
    letter case, or the one to make."""
    entries = [entry for entry in library.names if alike(entry, target)]
    if target not in entries:
        for entry in entries:
            if category_key(entry) != category_key(target):
                raise ChangeRefused(f"“{library.label}” already has a folder “{entry}”. Type another name.")
    entry = target if target in entries or not entries else entries[0]
    if entry in entries and not is_folder(library.root / entry):
        raise ChangeRefused(f"“{library.label}” has “{entry}”, which is not a folder. Type another name.")
    return library.root / entry


def _room_in(
    conn: sqlite3.Connection, library: Library, folder: Path
) -> tuple[Callable[[str], str] | None, set[str]]:
    """Why no pack can go into `folder` now, or None and the names it has:
    what is there, and any recorded there whose folder is gone."""
    taken = {fold(name) for name in library_db.pack_names_below(conn, str(folder))}
    if not os.path.lexists(folder):
        return None, taken
    try:
        taken.update(fold(name) for name in os.listdir(folder))
    except OSError as exc:
        return _unreadable(library.label, folder, exc), taken
    if not os.access(folder, os.W_OK | os.X_OK):
        return _unchangeable(library.label, folder), taken
    return None, taken


def _longer(pack: Pack, taken: Collection[str]) -> str:
    """*Harley Quill (Sorix3D)*, and a number where even that is taken.
    The name is cut where the two are longer than a folder's can be."""
    # Without the underscore and the capitals, which mark a folder.
    category = "Unsorted" if is_unsorted(pack.category) else _cut(pack.category, 120)
    count = 1
    while True:
        ending = f" ({category})" if count == 1 else f" ({category} {count})"
        given = _cut(pack.name, library_moves.MAX_COMPONENT_BYTES - len(ending.encode())) + ending
        if fold(given) not in taken:
            return given
        count += 1


def _cut(name: str, size: int) -> str:
    """`name` in at most `size` bytes, whole letters only."""
    raw = os.fsencode(name)
    return name if len(raw) <= size else raw[:size].decode("utf-8", "ignore").rstrip()


def merge(
    conn: sqlite3.Connection,
    config: Config,
    plan: Plan,
    *,
    tags: Collection[str] = (),
    add: Collection[Path] = (),
    user_id: int | None = None,
    cancel: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Merged:
    """Move every pack `plan` lists, one after the other. `tags` are the
    categories whose name is kept as a tag on their packs; `user_id` is
    who adds it. `cancel` stops after the current pack. Then each folder
    of `add`, those not read yet, becomes a pack."""
    kept = {one.name: one.tag for one in plan.sources if one.name in tags}
    moved = longer = handled = 0
    stopped = False
    failed: list[str] = []
    created: list[Path] = []
    total = plan.packs + len(add)
    to_add: list[new_folders.NewFolder] = []
    unmoved: list[str] = []
    for index, move in enumerate(plan.moves):
        if on_progress is not None:
            on_progress(handled, total)
        if is_cancelled(cancel):
            stopped = True
            unmoved = [left.pack.name for left in plan.moves[index:] if left.pack.id is None]
            break
        handled += move.pack.id is not None
        folder = move.target.parent
        if not folder.is_dir():
            try:
                library_permissions.make_dirs(folder)
                created.append(folder)
            except OSError as exc:
                failed.append(_failure(move, "could not be moved", access_problems.describe(folder, exc)))
                continue
        why = _move_one(conn, config, move, tag=kept.get(move.pack.category), user_id=user_id)
        if why is not None:
            failed.append(why)
        elif move.pack.id is not None:
            moved += 1
            longer += move.longer is not None
        elif move.pack.folder in add:
            to_add.append(
                new_folders.NewFolder(
                    move.pack.library_id,
                    move.target,
                    tag=kept.get(move.pack.category),
                    longer=move.longer is not None,
                )
            )
    if on_progress is not None:
        on_progress(handled, total)
    for folder in created:
        # A category made for packs that then stayed is none.
        library_moves.prune_if_empty(folder)

    stays = [*plan.stays, *(f"“{one.name}” stays in “{one.category}”: {one.why}." for one in plan.stuck), *failed]
    if len(stays) > NAMED:
        stays = [*stays[:NAMED], f"{len(stays) - NAMED:,} more stay. The Logs page names them."]
    for one in plan.stuck:
        logger.warning("%s in %s stays in %s: %s", one.name, one.library, one.category, one.why)
    earlier = _written_down(config)
    _write_down(
        config,
        [
            *earlier,
            {
                "emptied": list(plan.moving),
                "into": plan.target,
                "libraries": [[one.id, one.label, str(one.root), list(one.names)] for one in plan.libraries],
            },
        ],
    )
    gone, cleared, left = _finish(conn, config, plan.moving, plan.target, plan.libraries)
    _write_down(config, earlier)
    if not stopped:
        stays.extend(left)
    added = new_folders.add(
        conn, config, to_add, user_id=user_id, cancel=cancel, reached=handled, total=total, on_progress=on_progress
    )
    result = Merged(
        sources=plan.moving,
        target=plan.target,
        asked=plan.packs,
        packs=moved,
        longer=longer,
        stopped=stopped,
        stays=tuple(stays),
        gone=gone,
        cleared=cleared,
        added=added,
        unmoved=tuple(unmoved),
    )
    logger.info("merging categories: %s", " ".join(result.lines()))
    return result


def _failure(move: Move, what: str, why: object) -> str:
    return f"“{move.pack.name}” {what} ({why}), so it stays in “{move.pack.category}”."


def _move_one(
    conn: sqlite3.Connection, config: Config, move: Move, *, tag: str | None, user_id: int | None
) -> str | None:
    """One pack's folder, then its row; None, or the sentence that says
    why it stays."""
    source, target = move.pack.folder, move.target
    if os.path.lexists(target):
        return _failure(move, "could not be moved", f"another folder “{target.name}” is there now")
    entry = {
        "pack": move.pack.id,
        "from": str(source),
        "to": str(target),
        "was": move.pack.category,
        "longer": move.longer,
        "tag": tag,
        "user": user_id,
    }
    earlier = _written_down(config)
    _write_down(config, [*earlier, entry])
    try:
        library_moves.move(source, target, config.config_path)
    except OSError as exc:
        logger.exception("could not move %s to %s", source, target)
        _write_down(config, earlier)
        return _failure(move, "could not be moved", access_problems.describe(source, exc))
    try:
        _row_follows(conn, entry)
    except Exception as exc:  # noqa: BLE001 - put the folder back whatever went wrong
        logger.exception("could not record %s at %s; putting the folder back", source, target)
        try:
            library_moves.move(target, source, config.config_path)
            _write_down(config, earlier)
        except OSError:
            # Still written down, so the next start brings the row.
            logger.exception("could not put %s back at %s", target, source)
        return _failure(move, "could not be recorded", exc)
    _write_down(config, earlier)
    logger.info("moved %s to %s", source, target)
    return None


def _row_follows(conn: sqlite3.Connection, entry: dict) -> None:
    if entry["pack"] is None:
        return
    target = Path(entry["to"])
    library_db.pack_joins_category(
        conn,
        entry["pack"],
        # The folder's own spelling: packs.category is read from the path.
        category=target.parent.name,
        stl_out_path=str(target),
        longer_name=entry["longer"],
        was_in=entry["was"],
        tag=entry["tag"],
        user_id=entry["user"],
    )


def _finish(
    conn: sqlite3.Connection, config: Config, sources: Sequence[str], target: str, libraries: Sequence[Library]
) -> tuple[tuple[str, ...], tuple[str, ...], list[str]]:
    """Once the packs have moved: the emptied folders removed, and for each category with no pack
    left, its hidden mark and the choices waiting on the Import page. `_UNSORTED` is emptied and
    never removed. All of it can be done again. Returns the categories gone, what lost its
    choice, and a sentence for each folder that has more in it."""
    gone: list[str] = []
    cleared: list[str] = []
    left: list[str] = []
    for source in sources:
        if is_unsorted(source):
            continue
        for library in libraries:
            for entry in library.names:
                folder = library.root / entry
                if category_key(entry) != category_key(source) or not is_folder(folder):
                    continue
                if not category_folders.remove_emptied(folder) and not library_db.pack_names_below(conn, str(folder)):
                    left.append(f"“{library.label}” still has a folder “{entry}”, with what is no pack in it.")
        if library_db.packs_by_library_in_category(conn, source):
            continue
        gone.append(source)
        library_db.hidden_category_follows(conn, source, target)
        cleared.extend(category_folders.clear_choices(conn, config, source, target))
    return tuple(gone), tuple(cleared), left


# --- what a restart cut off ---


#: What each entry holds (category_folders.written_down).
_ENTRY = {
    "pack": (int, type(None)),
    "from": str,
    "to": str,
    "was": str,
    "longer": (str, type(None)),
    "tag": (str, type(None)),
    "user": (int, type(None)),
}
#: What the entry of a merge whose packs have all moved holds: the
#: categories merged, and each Library.
_FINISHING = {"emptied": list, "into": str, "libraries": list}


def _written_down(config: Config) -> list[dict]:
    path = config.config_path / FILENAME
    return category_folders.written_down(path, _ENTRY) + category_folders.written_down(path, _FINISHING)


def _write_down(config: Config, entries: list[dict]) -> None:
    category_folders.write_down(config.config_path / FILENAME, entries)


def settle(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Bring the row of the pack a restart cut off to where its folder is,
    or finish a merge cut off after its last pack, and return what was
    finished, in words, for the log. No other pack is moved.

    A library that is not there is asked again at the next start: an
    unmounted share shows neither folder. Not for a merge's end, where
    what it misses there is an empty folder."""
    entries = _written_down(config)
    finished: list[str] = []
    unknown: list[dict] = []
    for entry in entries:
        if "emptied" in entry:
            if not _finished_again(conn, config, entry):
                unknown.append(entry)
            else:
                finished.append(f"the merge of {', '.join(entry['emptied'])} into {entry['into']}")
            continue
        source, target = Path(entry["from"]), Path(entry["to"])
        if not is_folder(target):
            library_moves.prune_if_empty(target.parent)
            if not is_folder(source):
                unknown.append(entry)
            continue
        try:
            row = library_db.get_pack(conn, entry["pack"]) if entry["pack"] is not None else None
            if row is not None and row["stl_out_path"] == entry["from"]:
                _row_follows(conn, entry)
                finished.append(f"the move of the pack {source} to {target}")
            if os.path.lexists(source):
                deletions.remove_left_behind(source, target, copied=True)
        except Exception:  # noqa: BLE001 - the server starts whatever this finds
            logger.exception("could not finish the move of %s to %s", source, target)
            unknown.append(entry)
            continue
        _finish(conn, config, [entry["was"]], target.parent.name, list(_library_of(source)))
    if entries:
        _write_down(config, unknown)
    return finished


def _finished_again(conn: sqlite3.Connection, config: Config, entry: dict) -> bool:
    try:
        libraries = [
            Library(number, label, Path(root), tuple(names)) for number, label, root, names in entry["libraries"]
        ]
        _finish(conn, config, entry["emptied"], entry["into"], libraries)
    except Exception:  # noqa: BLE001 - the server starts whatever this finds
        logger.exception("could not finish the merge of categories into %s", entry["into"])
        return False
    return True


def _library_of(pack: Path) -> Iterator[Library]:
    """The library a pack was in, as _finish reads one: its one category
    folder."""
    folder = pack.parent
    if is_folder(folder):
        yield Library(0, folder.parent.name, folder.parent, (folder.name,))
