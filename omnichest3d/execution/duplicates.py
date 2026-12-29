"""Copies inside a pack: whole folders a pack holds twice, found from the content
index and removed when an admin presses for it.

Inside one pack, copies of whole folders go: **exact twins** (two folders, the same
names and the same bytes: `Anime_Nomiro/nomiro_cg_trader` beside `nomiro_cg_trader`),
**renamed twins** (the same bytes under other names: `Kroga Kado/Kodo files` and
`Kroga Kado/Kroga Kado`) and **a folder repeating everything beside it**
(`Glider152/Glider152/…` beside `Glider152/…`). Single files repeated inside a pack
stay: they are mostly meant, a base in every variant.

**Which one stays**: of two copies, the one holding what a user did - a printed
status, a printer, a turn, a mark or a print on one of its models, or the pack's
chosen cover. Then a folder repeating its parent loses the repeat; of twins, the
shallower stays, then the shorter path, then the first by name. Nothing is asked.
**What a user did in the copy that goes passes to the one that stays**
(handover.to_twins): only the pack's chosen cover, or a model there already holding
another value, keeps a copy, and the page says why.

**A pair never loses both sides**: the copies are chosen largest first, and each only
while every one of its files is still somewhere else in the pack, outside every
folder already chosen (execution/copies.py's rule, at least once). **Round after
round**: what is left once a round's copies go is looked at again, until a round
finds none, so one press takes what a look after it would find. **Junk proves nothing
either way**: the files the library's options call junk (execution/junk.py) are left
out of every comparison, as the tool's own previews are left out of the index.

**Found from the index by a job, kept as a record** (look_for_duplicates,
`duplicates/<library id>.json`), as the Junk page's look is: the page draws from it,
and a pack left out is saved in it. **The removal does only what the page showed**
(remove_duplicates): it makes the list again and refuses one whose fingerprint
differs; each pack is found again from the index as it is now, and a folder no longer
a copy there stays and is named; each one that still is goes through
copies.remove_folder - proved again on disk, logged before and after, its rows
forgotten. **The list after it is what stayed**: a copy whose folder the index no
longer holds is not listed, so the record stays the look's.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from omnichest3d import library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import copies, duplicate_pairs, look_records
from omnichest3d.library_db import handover
from omnichest3d.planning import choice_files
from omnichest3d.naming.marketing_strings import load_with_override

logger = logging.getLogger(__name__)

#: The import slot's jobs.
DUPLICATES_LOOK_ACTION = "duplicates_looking"
DUPLICATES_REMOVE_ACTION = "duplicates_removing"
#: The button that removes the copies inside packs, on the Duplicates
#: page's first tab.
REMOVE_BUTTON = "Remove duplicate copies"

#: A twin smaller than this stays: it saves next to nothing, and its
#: folder's name may be all that says what it is - a mech's 3 KB base,
#: alone in a folder whose other parts never arrived.
MIN_TWIN_BYTES = 1_000_000

#: A side in a file's name: `left_arm` and `right_arm` holding the same
#: bytes are one part printed twice, meant by the vendor - EASYONE
#: ailerons, a folder at a time.
_SIDE = re.compile(r"(?<![a-z0-9])(left|right|l|r)(?![a-z0-9])")


class Shape(StrEnum):
    TWIN = "twin"
    RENAMED = "renamed"
    REPEAT = "repeat"


SHAPE_LABELS = {
    Shape.TWIN: "The same files under the same names",
    Shape.RENAMED: "The same files under other names",
    Shape.REPEAT: "Everything beside it, again",
}


@dataclass(frozen=True)
class Copy:
    """A folder of a pack that is a copy of another place in it."""

    #: The folder that goes, by its path in the pack.
    folder: str
    #: Where its files stay: another folder, or "" for what sits beside
    #: it in the pack's own root.
    copy_of: str
    shape: Shape
    files: int
    size_bytes: int
    models: int
    #: Why it stays although it is a copy, or "" when it goes.
    kept: str = ""

    @property
    def goes(self) -> bool:
        return not self.kept


# --- the finding ---------------------------------------------------------------------


def _depth(folder: str) -> int:
    return folder.count("/") + 1 if folder else 0


def _inside(path: str, folder: str) -> bool:
    return path.startswith(folder + "/")


def _within(path: str, folders: Iterable[str]) -> bool:
    return any(path == f or _inside(path, f) for f in folders)


def find_in_pack(
    files: Iterable[tuple[str, int, bytes]],
    ignore: Callable[[str, int], bool],
    did: Callable[[str], str],
    models: set[str] = frozenset(),
    keeps: Callable[[str, str], str] | None = None,
    stays: frozenset[str] = frozenset(),
) -> list[Copy]:
    """The copies inside one pack whose files are `files` - its index rows
    as (path, size, sha256) - in the order they are chosen: each going
    copy, and each copy kept for what a person did that cannot pass to
    the one it is a copy of (`keeps(folder, copy_of)` says why, or "").
    `did(folder)` says what a person did, or "": the copy holding it
    stays. `ignore` names the junk left out of every comparison; `models`
    the pack's model paths, for the counts; `stays` folders that do not
    go, whatever they are a copy of - the removal's, once one has stayed
    at its turn.

    **Round after round**: once a round's copies go, what is left is
    looked at again, until a round finds none. A folder that held a copy
    of its own files is then another's twin; twins whose neighbours
    differed only by a copy no longer look like two versions of one thing;
    a twin's renamed twin is no longer hidden behind it. Each round's
    copies follow the last's, the order the removal takes them in, each
    counting what is left of it then. A copy kept in one round and found
    again is said once, as it ends: kept, or going then, or inside a
    folder going then."""
    rows = list(files)
    chosen: list[Copy] = []
    while True:
        found = _one_round(rows, ignore, did, models, keeps, stays)
        going = {c.folder for c in found if c.goes}
        chosen += found
        if not going:
            break
        rows = [row for row in rows if not _under_any(row[0], going)]
    gone = [c.folder for c in chosen if c.goes]
    said: set[str] = set()
    ended: list[Copy] = []
    for c in chosen:
        if not c.goes and (c.folder in said or _within(c.folder, gone)):
            continue
        said.add(c.folder)
        ended.append(c)
    return ended


def _under_any(path: str, folders: set[str]) -> bool:
    """Whether `path` is inside one of `folders`, asked of its own
    folders, so a pack of many files and many copies stays quick."""
    cut = path.find("/")
    while cut != -1:
        if path[:cut] in folders:
            return True
        cut = path.find("/", cut + 1)
    return False


def _one_round(
    every: list[tuple[str, int, bytes]],
    ignore: Callable[[str, int], bool],
    did: Callable[[str], str],
    models: set[str],
    keeps: Callable[[str, str], str] | None,
    stays: frozenset[str],
) -> list[Copy]:
    """One round of find_in_pack: the copies among `every` as they are."""
    proof = [(path, size, sha) for path, size, sha in every if not ignore(path, size)]
    count = Counter(sha for _path, _size, sha in proof)
    if all(n == 1 for n in count.values()):
        return []
    # Every folder, the root "" among them, with what it holds: (its path
    # inside the folder, sha256, size).
    under: dict[str, list[tuple[str, bytes, int]]] = defaultdict(list)
    for path, size, sha in proof:
        parts = path.split("/")
        for i in range(len(parts)):
            under["/".join(parts[:i])].append(("/".join(parts[i:]), sha, size))

    def repeated(folder: str) -> bool:
        return all(count[sha] >= 2 for _inner, sha, _size in under[folder])

    candidates = [f for f in under if f and repeated(f)]
    exact: dict[frozenset, list[str]] = defaultdict(list)
    content: dict[tuple, list[str]] = defaultdict(list)
    for folder in candidates:
        items = under[folder]
        exact[frozenset((inner.casefold(), sha) for inner, sha, _size in items)].append(folder)
        content[tuple(sorted(sha for _inner, sha, _size in items))].append(folder)

    def top_most(group: list[str]) -> list[str]:
        """The members no other member holds: a folder holding only one
        other folder has its content too, and is no copy of it."""
        return sorted(f for f in group if not any(o != f and _inside(f, o) for o in group))

    groups: list[tuple[Shape, list[str]]] = []
    twinned: set[str] = set()
    for group in exact.values():
        members = top_most(group)
        if len(members) >= 2:
            groups.append((Shape.TWIN, members))
            twinned.update(members)
    for group in content.values():
        members = top_most([f for f in group if f not in twinned])
        if len(members) >= 2:
            groups.append((Shape.RENAMED, members))

    # A folder repeating everything beside it: its content, path by path,
    # is its parent's without it.
    pairs: list[tuple[str, str, Shape]] = []
    for folder in candidates:
        parent = folder.rsplit("/", 1)[0] if "/" in folder else ""
        if 2 * len(under[folder]) != len(under[parent]):
            continue
        prefix = folder.rsplit("/", 1)[-1] + "/"
        rest = frozenset((inner.casefold(), sha) for inner, sha, _size in under[parent] if not inner.startswith(prefix))
        if rest and rest == frozenset((inner.casefold(), sha) for inner, sha, _size in under[folder]):
            pairs.append((folder, parent, Shape.REPEAT))

    done: dict[str, str] = {}

    def done_by(folder: str) -> str:
        if folder not in done:
            done[folder] = did(folder)
        return done[folder]

    # What each folder holds directly, every file counted, junk too: a
    # folder holding nothing but the next folder down is a wrapper.
    entries: dict[str, set[str]] = defaultdict(set)
    holds_model: set[str] = set()
    for path, _size, _sha in every:
        parts = path.split("/")
        for i in range(len(parts)):
            entries["/".join(parts[:i])].add(parts[i])
        if path in models:
            holds_model.update("/".join(parts[:i]) for i in range(1, len(parts)))

    keys: dict[str, object] = {}

    def key(folder: str, name: str):
        """What `name` in `folder` is, to compare: a file's bytes, a
        folder's names and bytes."""
        path = f"{folder}/{name}" if folder else name
        if path not in keys:
            if path in under:
                keys[path] = frozenset((inner.casefold(), sha) for inner, sha, _size in under[path])
            else:
                keys[path] = next((sha for inner, sha, _size in under[folder] if inner == name), None)
        return keys[path]

    def parent_of(folder: str) -> str:
        return folder.rsplit("/", 1)[0] if "/" in folder else ""

    def two_versions(a: str, b: str) -> bool:
        """Whether `a` and `b` are the same part of two versions of one
        thing - a variant's walls, two planes' stand: at some level up
        from them, the folders holding the two also hold something else
        under one name that is not the same. Taking one would leave its
        version without it."""
        while True:
            pa, pb = parent_of(a), parent_of(b)
            if pa == pb:
                return False
            here = {n.casefold(): n for n in entries[pa] if (f"{pa}/{n}" if pa else n) != a}
            there = {n.casefold(): n for n in entries[pb] if (f"{pb}/{n}" if pb else n) != b}
            if any(key(pa, here[n]) != key(pb, there[n]) for n in here.keys() & there.keys()):
                return True
            if not pa or not pb:
                return False
            a, b = pa, pb

    def mirrored(a: str, b: str) -> bool:
        """Whether two renamed twins differ only by a side in their
        names: one part printed twice, not a copy."""
        names_a = sorted(inner.casefold() for inner, _sha, _size in under[a])
        names_b = sorted(inner.casefold() for inner, _sha, _size in under[b])
        return names_a != names_b and sorted(_SIDE.sub("", n) for n in names_a) == sorted(
            _SIDE.sub("", n) for n in names_b
        )

    def whole(folder: str, keep: str) -> str:
        """`folder` with every wrapper above it that holds nothing else, so
        no empty folder is left: never as far as what holds `keep`."""
        while "/" in folder:
            parent = folder.rsplit("/", 1)[0]
            if len(entries[parent]) != 1 or keep == parent or _inside(keep, parent):
                break
            folder = parent
        return folder

    for shape, members in groups:
        # The one that stays: what a person did first, then the shallower,
        # the shorter path, the first by name.
        ranked = sorted(members, key=lambda f: (not done_by(f), _depth(f), len(f), f.casefold()))
        keep = ranked[0]
        for member in ranked[1:]:
            # A twin holding no model is a shared picture or document
            # folder, a small one saves nothing worth its name, and one
            # that is one version's part is no copy.
            if (
                member in holds_model
                and sum(size for _inner, _sha, size in under[member]) >= MIN_TWIN_BYTES
                and not two_versions(member, keep)
                and not (shape is Shape.RENAMED and mirrored(member, keep))
            ):
                pairs.append((whole(member, keep), keep, shape))

    def size_of(folder: str) -> int:
        return sum(size for _inner, _sha, size in under[folder])

    # A copy holding what a person did is taken last: what a person did
    # passes when it goes, but a copy beside it holding none may go
    # instead, and then this one is the only place left.
    pairs.sort(key=lambda p: (bool(done_by(p[0])), -size_of(p[0]), -_depth(p[0]), p[0]))

    left = Counter(count)
    going: list[str] = []
    chosen: list[Copy] = []
    seen: set[str] = set()
    for folder, copy_of, shape in pairs:
        if folder in seen or _within(folder, going) or any(_inside(g, folder) for g in going):
            continue
        if any(s == folder or _inside(s, folder) for s in stays):
            continue
        if _within(copy_of, going):
            continue
        seen.add(folder)
        inside = Counter(sha for _inner, sha, _size in under[folder])
        if any(left[sha] - n < 1 for sha, n in inside.items()):
            continue
        all_files = [(p, s) for p, s, _sha in every if _inside(p, folder)]
        lost = keeps(folder, copy_of) if keeps is not None and done_by(folder) else ""
        made = Copy(
            folder=folder,
            copy_of=copy_of,
            shape=shape,
            files=len(all_files),
            size_bytes=sum(s for _p, s in all_files),
            models=sum(1 for p, _s in all_files if p in models),
            kept=lost,
        )
        chosen.append(made)
        if made.goes:
            going.append(folder)
            left.subtract(inside)
    return chosen


def did_in_folders(conn: sqlite3.Connection, pack: sqlite3.Row) -> Callable[[str], str]:
    """What a person did inside a folder of `pack`, in words, or "" -
    asked of the database once per folder."""
    return lambda folder: handover.did_in(conn, pack["id"], pack["stl_out_path"], folder)


def what_cannot_pass(conn: sqlite3.Connection, pack: sqlite3.Row) -> Callable[[str, str], str]:
    """Why a copy of `pack` stays, or "": what a person did in it that
    cannot pass to the place it is a copy of (handover.to_twins)."""
    pack_dir = pack["stl_out_path"]
    return lambda folder, copy_of: handover.to_twins(
        conn, pack["id"], pack_dir, folder, pack["id"], pack_dir, prefer=copy_of
    ).kept


def pack_rows(conn: sqlite3.Connection, pack_id: int) -> list[tuple[str, int, bytes]]:
    return [
        (row[0], row[1], row[2])
        for row in conn.execute(
            "SELECT relative_path, size_bytes, sha256 FROM pack_files WHERE pack_id = ?", (pack_id,)
        )
    ]


def find_pack(
    conn: sqlite3.Connection,
    pack: sqlite3.Row,
    ignore: Callable[[str, int], bool],
    stays: frozenset[str] = frozenset(),
) -> list[Copy]:
    """find_in_pack over one pack as the index holds it now."""
    models = {row[0] for row in conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (pack["id"],))}
    return find_in_pack(
        pack_rows(conn, pack["id"]),
        ignore,
        did_in_folders(conn, pack),
        models,
        what_cannot_pass(conn, pack),
        stays,
    )


# --- the record of a look ------------------------------------------------------------


@dataclass(frozen=True)
class PackCopies:
    pack_id: int
    copies: tuple[Copy, ...]


@dataclass(frozen=True)
class Record:
    folder_id: int
    library_path: str
    looked_at: str
    packs: tuple[PackCopies, ...]
    #: Packs the admin left out: never touched by the removal.
    left_out: frozenset[int] = frozenset()


def save(config_path: Path, record: Record) -> None:
    look_records.save(
        config_path,
        look_records.COPIES,
        folder_id=record.folder_id,
        library_path=record.library_path,
        looked_at=record.looked_at,
        body={
            "packs": [
                [
                    p.pack_id,
                    [[c.folder, c.copy_of, c.shape.value, c.files, c.size_bytes, c.models, c.kept] for c in p.copies],
                ]
                for p in record.packs
            ],
            "left_out": sorted(record.left_out),
        },
    )


def load(config_path: Path, library: library_folders.LibraryFolder) -> Record | None:
    """The library's last look, or None: never looked, or looked when the
    library was at another path (look_records.load)."""

    def decode(looked_at: str, doc: dict) -> Record:
        packs = tuple(
            PackCopies(
                pack_id,
                tuple(
                    Copy(f, of, Shape(shape), n, size, models, kept) for f, of, shape, n, size, models, kept in found
                ),
            )
            for pack_id, found in doc["packs"]
        )
        return Record(library.id, str(library.path), looked_at, packs, frozenset(doc.get("left_out", ())))

    return look_records.load(config_path, look_records.COPIES, library, decode)


def forget(config_path: Path, folder_id: int) -> None:
    """The step's records of a library: its copies, and its pairs across
    packs."""
    look_records.forget(config_path, look_records.COPIES, folder_id)
    duplicate_pairs.forget(config_path, folder_id)


@choice_files.serialized
def leave_out(config_path: Path, library: library_folders.LibraryFolder, pack_id: int, out: bool) -> None:
    """One pack left out of the removal, or put back - saved as its box is
    switched, touching nothing else in the record. Read, changed and
    written under the record's lock, so two boxes switched at once both
    stay switched."""
    record = load(config_path, library)
    if record is None:
        return
    left = set(record.left_out)
    (left.add if out else left.discard)(pack_id)
    save(config_path, Record(record.folder_id, record.library_path, record.looked_at, record.packs, frozenset(left)))


# --- the look ------------------------------------------------------------------------


class DuplicatesRefused(RuntimeError):
    """A look or a removal cannot start: the sentence says why."""


@dataclass
class Looked:
    total: int = 0
    visited: int = 0
    packs: int = 0
    folders: int = 0
    size_bytes: int = 0
    #: Once the copies inside each pack are found: the pairs across packs
    #: (execution/duplicate_pairs.py) - being looked for, then found.
    across: bool = False
    pairs: int = 0
    #: The round of pairs being looked for, and how many are found so
    #: far; then how many are pairs only once others have gone.
    round: int = 0
    pairs_so_far: int = 0
    later: int = 0
    finished: bool = False

    def summary(self) -> str:
        if not self.finished:
            return f"Stopped after {self.visited:,} of {self.total:,} packs; nothing was kept. Press Refresh to finish."
        looked = f"Checked {self.total:,} pack{'' if self.total == 1 else 's'} holding a file twice"
        if not self.folders:
            line = f"{looked}: no folder in {'it' if self.total == 1 else 'them'} is a copy."
        else:
            line = (
                f"{looked}: {self.folders:,} folder{'' if self.folders == 1 else 's'} in {self.packs:,} "
                f"pack{'' if self.packs == 1 else 's'} {'is a copy' if self.folders == 1 else 'are copies'} "
                "of another place in their pack."
            )
        if self.pairs:
            line += (
                f" {self.pairs:,} pair{'' if self.pairs == 1 else 's'} across packs, each a pack or a folder "
                "another pack holds."
            )
            if self.later:
                are = "is a pair" if self.later == 1 else "are pairs"
                line += f" {self.later:,} of them {are} only once others are deleted."
        else:
            line += " No pack or folder is held by another pack."
        return line


def look_for_duplicates(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Looked], None] | None = None,
) -> Looked:
    """Find the copies inside every pack of the library from the index,
    and keep them as the library's record. A pack holding no file twice
    is passed over by one query. A stopped look keeps nothing."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise DuplicatesRefused("There is no such library.")
        proves_nothing = copies.ProvesNothing(config, conn, library)
        twice = [
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT f.pack_id FROM pack_files f JOIN packs p ON p.id = f.pack_id
                WHERE p.folder_id = ? AND p.missing_since IS NULL
                GROUP BY f.pack_id, f.sha256 HAVING COUNT(*) > 1
                """,
                (library.id,),
            )
        ]
        previous = load(config.config_path, library)
        result = Looked(total=len(twice))
        found: list[PackCopies] = []
        for pack_id in twice:
            if is_cancelled(cancel):
                return result
            pack = library_db.get_pack(conn, pack_id)
            if pack is not None:
                pack_copies = find_pack(conn, pack, proves_nothing.of(pack_id))
                if pack_copies:
                    found.append(PackCopies(pack_id, tuple(pack_copies)))
                    going = [c for c in pack_copies if c.goes]
                    if going:
                        result.packs += 1
                        result.folders += len(going)
                        result.size_bytes += sum(c.size_bytes for c in going)
            result.visited += 1
            if on_progress is not None and (result.visited % 50 == 0 or result.visited == result.total):
                on_progress(result)
        # The pairs across packs, from the same index.
        result.across = True
        if on_progress is not None:
            on_progress(result)
        # Round after round, as one press takes them.
        def on_round(number: int, so_far: int) -> None:
            result.round, result.pairs_so_far = number, so_far
            if on_progress is not None:
                on_progress(result)

        rounds = duplicate_pairs.find_rounds(conn, library.id, proves_nothing.of, cancel=cancel, on_round=on_round)
        if rounds is None:
            return result
        pairs, basis = rounds
        result.later = sum(1 for pair in pairs if pair.round > 1)
        looked_at = look_records.stamp()
        kept_out = frozenset(p.pack_id for p in found) & (previous.left_out if previous else frozenset())
        save(
            config.config_path,
            Record(
                folder_id=library.id,
                library_path=str(library.path),
                looked_at=looked_at,
                packs=tuple(found),
                left_out=kept_out,
            ),
        )
        duplicate_pairs.save(
            config.config_path,
            duplicate_pairs.Record(library.id, str(library.path), looked_at, tuple(pairs), basis),
        )
        duplicate_pairs.keep_choices_for(conn, library.id, pairs)
        result.pairs = len(pairs)
        result.finished = True
        return result
    finally:
        conn.close()


# --- the list the page shows ---------------------------------------------------------


@dataclass(frozen=True)
class PackListed:
    pack_id: int
    pack: str
    stl_out_path: str
    copies: tuple[Copy, ...]
    left_out: bool

    @property
    def going(self) -> list[Copy]:
        return [c for c in self.copies if c.goes]

    @property
    def kept(self) -> list[Copy]:
        return [c for c in self.copies if not c.goes]

    @property
    def size_bytes(self) -> int:
        return sum(c.size_bytes for c in self.going)

    def ending(self, copy: Copy) -> Ending | None:
        """Where a going copy's files stay when the place it is a copy of
        goes after it, as a copy of another: the place at the end of that
        chain. None when its own place stays, or the pack is left out and
        nothing goes."""
        if self.left_out:
            return None
        going = self.going
        place, through = copy.copy_of, ""
        for later in going[going.index(copy) + 1 :]:
            if place and _within(place, (later.folder,)):
                place, through = later.copy_of, later.folder
        return Ending(place, through) if through else None


@dataclass(frozen=True)
class Ending:
    """Where a copy's files stay once every copy after it has gone."""

    #: The place, by its path in the pack: "" for the files beside `through`.
    place: str
    #: The last copy on the way, which goes as a copy of `place`.
    through: str


@dataclass(frozen=True)
class Listing:
    library_id: int
    record: Record | None
    #: Every pack with a copy, by name.
    packs: tuple[PackListed, ...]

    @property
    def removing(self) -> list[PackListed]:
        """The packs the removal takes copies from: not left out."""
        return [p for p in self.packs if p.going and not p.left_out]

    @property
    def folders(self) -> int:
        return sum(len(p.going) for p in self.removing)

    @property
    def size_bytes(self) -> int:
        return sum(p.size_bytes for p in self.removing)

    @property
    def models(self) -> int:
        return sum(c.models for p in self.removing for c in p.going)

    @property
    def fingerprint(self) -> str:
        """What the removal is held to: the copies the page showed going,
        and the look they came from."""
        lines = [f"{p.pack_id}\0{c.folder}\0{c.copy_of}" for p in self.removing for c in p.going]
        return look_records.fingerprint(self.record.looked_at if self.record else None, lines)


def listing(conn: sqlite3.Connection, library: library_folders.LibraryFolder, record: Record | None) -> Listing:
    """What the page shows, and what the removal is held to: the record's
    packs still in the library, each with its copies the index still
    holds. A copy the removal took is gone from the index, so the list
    after it is what stayed: the record is the look's, and is not written
    again."""
    if record is None:
        return Listing(library.id, None, ())
    packs = []
    for found in record.packs:
        row = library_db.get_pack(conn, found.pack_id)
        if row is None or row["missing_since"] is not None or row["folder_id"] != library.id:
            continue
        left = tuple(c for c in found.copies if copies.still_indexed(conn, found.pack_id, c.folder))
        if not left:
            continue
        packs.append(
            PackListed(found.pack_id, row["display_name"], row["stl_out_path"], left, found.pack_id in record.left_out)
        )
    packs.sort(key=lambda p: (p.pack.casefold(), p.pack_id))
    return Listing(library.id, record, tuple(packs))


# --- the removal ---------------------------------------------------------------------


@dataclass
class Removed:
    """What a removal did, so far and in the end."""

    total: int = 0
    visited: int = 0
    folders: int = 0
    size_bytes: int = 0
    models: int = 0
    packs: set[int] = field(default_factory=set)
    #: (pack/folder, why) - a copy that stayed.
    kept: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    finished: bool = False

    def summary(self) -> str:
        line = (
            f"Removed {self.folders:,} folder{'' if self.folders == 1 else 's'} from "
            f"{len(self.packs):,} pack{'' if len(self.packs) == 1 else 's'}, {self.models:,} model"
            f"{'' if self.models == 1 else 's'} among their files."
        )
        if not self.finished:
            stopped = f"Stopped after {self.visited:,} of {self.total:,} packs."
            line = f"{stopped} {line} Press {REMOVE_BUTTON} again to finish."
        if self.kept:
            line += f" {len(self.kept):,} stayed; the log says why."
        if self.failed:
            line += f" {len(self.failed):,} could not be removed; the log says why."
        return line


def remove_duplicates(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Removed], None] | None = None,
) -> Removed:
    """Remove the copies the page showed going: the list made again and
    held to `fingerprint`; each pack found again from the index as it is
    now, a copy that is no longer one there kept and named, the rest
    through copies.remove_folder. A pack whose cover went with a copy has
    one found again. A Stop is honoured between packs."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise DuplicatesRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "removed")
        except library_folders.WriteRefused as exc:
            raise DuplicatesRefused(str(exc)) from exc
        record = load(config.config_path, library)
        if record is None:
            raise DuplicatesRefused("This library has not been checked for duplicates yet: press Check first.")
        found = listing(conn, library, record)
        if found.fingerprint != fingerprint:
            raise DuplicatesRefused("The library has changed since the page was drawn: look at the list again.")
        proves_nothing = copies.ProvesNothing(config, conn, library)
        result = Removed(total=len(found.removing))
        marketing_db = load_with_override(config.config_path)
        for listed in found.removing:
            if is_cancelled(cancel):
                return result
            _remove_from_pack(conn, config, listed, proves_nothing.of(listed.pack_id), who, result, marketing_db)
            result.visited += 1
            if on_progress is not None:
                on_progress(result)
        result.finished = True
        return result
    finally:
        conn.close()


def _remove_from_pack(
    conn: sqlite3.Connection,
    config: Config,
    listed: PackListed,
    ignore: Callable[[str, int], bool],
    who: str,
    result: Removed,
    marketing_db,
) -> None:
    pack = library_db.get_pack(conn, listed.pack_id)
    if pack is None:
        return
    pack_dir = Path(pack["stl_out_path"])
    now = {(c.folder, c.copy_of): c for c in find_pack(conn, pack, ignore)}
    looked = set(now)
    # The folders that stayed at their turn: the pack is found again with
    # them staying, since a copy found only once they had gone is none
    # now.
    stayed: list[str] = []
    had_cover = library_db.get_pack_cover(conn, listed.pack_id) is not None
    for shown in listed.going:
        where = f"{listed.pack}/{shown.folder}"
        found = now.get((shown.folder, shown.copy_of))
        if found is None or not found.goes:
            if found is not None:
                why = found.kept
            elif stayed and (shown.folder, shown.copy_of) in looked:
                why = f"it is a copy only once others before it are deleted, and “{stayed[0]}” stayed"
            else:
                why = "the pack changed since the look"
            result.kept.append((where, why))
            logger.info("%s kept %s: %s", who, where, why)
            continue
        copy_of = f"“{shown.copy_of}”" if shown.copy_of else "the files beside it"
        outcome = copies.remove_folder(
            conn,
            config,
            pack_id=listed.pack_id,
            pack_dir=pack_dir,
            folder=shown.folder,
            holder_id=listed.pack_id,
            holder_dir=pack_dir,
            holder_name=listed.pack,
            named=f"the pack “{listed.pack}” (pack {listed.pack_id}, {pack_dir})",
            what=f"the folder “{shown.folder}” of the pack “{listed.pack}” (pack {listed.pack_id}, {pack_dir})",
            where=f"{copy_of} in the same pack",
            files=shown.files,
            who=who,
            ignore=ignore,
            prefer=shown.copy_of,
            listed=(
                f"The same files are in “{shown.copy_of}” in the same pack."
                if shown.copy_of
                else "The same files are in the folder above."
            ),
        )
        if outcome is None:
            result.folders += 1
            result.size_bytes += shown.size_bytes
            result.models += shown.models
            result.packs.add(listed.pack_id)
            continue
        if outcome[0] == "kept":
            result.kept.append((where, outcome[1]))
        else:
            result.failed.append((where, outcome[1]))
        stayed.append(shown.folder)
        now = {(c.folder, c.copy_of): c for c in find_pack(conn, pack, ignore, frozenset(stayed))}
    if had_cover and library_db.get_pack_cover(conn, listed.pack_id) is None:
        # Its cover was in a copy: one found again, as a merge finds one.
        copies.find_cover_again(conn, listed.pack_id, pack_dir, marketing_db)
