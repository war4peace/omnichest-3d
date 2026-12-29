"""Packs and folders another pack holds: pairs across a library's packs, found from the
content index, proposed by the page, picked by an admin.

Across packs, the admin picks and the page proposes: each pair side by side with its
pictures, **the standalone pack proposed to stay and the copy inside the bundle to go,
unless the other one holds prints, marks or a chosen cover**.

**Three kinds of pair**, each held by bytes at least once
(execution/copies.py's one definition of a copy):

- **identical packs** - *Star Wars - Complete Big Batch* and *Complete Big Batch*: one
  stays, and which one follows from an order of rules;
- **a pack inside a bigger one** - *Superhen Bust* inside *DC*: the pack
  stays, and its copy in the bigger pack goes when the copy is one
  folder of it. A copy spread through the bigger pack cannot go as a
  folder, so nothing is proposed, and the admin may still remove the
  pack on its own;
- **a top-level folder another pack holds** - `Aeromodelos` of *RC cars
  and planes*, every file of it in *Pack aviones 3dairprint*: the folder
  goes.

**A whole pack is held over what is not a picture or a document**: a pack that is one
folder and the vendor's picture is the pack, not a folder of it.

**Which one stays**: the side holding what a user did - a printed status, a printer, a
turn, a mark, a tag, a print, or the pack's chosen cover. Then the one filed outside
`_UNSORTED`, then the one holding pictures no other pack holds, then the older. **What
a user did in the side that goes passes to the other**: a pack gives its tags and marks
to the pack that holds it, its pictures and documents no other pack holds move there,
and each model gives its printed status, printer, turn, marks and prints to the model
there holding the same bytes (handover.to_twins) - a folder too, as Move to category's
copies do. Only the pack's chosen cover, or a model there already holding another
value, keeps a side; when both sides are kept, neither is proposed, and the page says
why.

**A side holding a file twice is still the copy** of one holding it once: the sides are
proved by their contents, so the side that goes may count more files and models than
the one that stays. Each side counts its files holding the bytes of another of its
files, and the page says so under both sides when either holds any - 85 of Models'
2,730 proposals, `Mudservants_03_base.stl` beside the `Mudservants_02_base.stl` it
repeats among them.

**A pack is never emptied folder by folder**: the folder taking the last of its pack's
models takes the pack, whole, its tags and marks given to each pack holding one of its
folders (_settle) - or stays, when what is left is more than pictures and documents
(cannot_go_whole).

**A pair never loses both sides**: the removals are settled largest
first, and one whose files would stay only in something already going,
or whose own files another removal stays proved by, is held back and
named (_settle). The disk has the last word: every removal proves its
side a copy once more, against the files the other side holds then.

**A selection made from several packs stays**: a pack whose every model is a copy, in
folders held by two packs or more, would lose them all folder by folder - the flowers a
person picked out of five packs. Nothing of such a pack is proposed, and the page says
why (SELECTION); an admin's pick still takes a folder of it.

**Round after round**: the look settles the pairs it finds with the admin's picks, then
finds pairs again over the index without what those take (find_rounds, _Gone), until a
round takes nothing - so one press takes what a look after it would find. A pick that
changes what an earlier round takes leaves the later ones waiting for a new look
(_basis, WAITS).

**The page draws every side that goes**: a side another pair's removal takes - inside a
folder going, the same folder going twice, or its pack going whole with its last folder
- is drawn going on its own pair too, saying what takes it, though its own pair removes
nothing (_along). Drawn by its own pair alone, 129 sides of Models' pairs went and
showed as staying, ten of them *Armies of the Swamp*' folders inside the copy *Tobler
Factory* holds.

**Found within one library**: each page removes from its own library, and a pack held
by a pack of another library is that pair's business on neither. **Found from the index
by the Duplicates page's look** (execution/duplicates.py's job), and kept beside its
record as `duplicates/<library id>-pairs.json`; **a choice is kept in the database**
(schema 53, `duplicate_choices`), for the pair it was made on only: a look that no
longer finds the pair drops it, and a pack removed takes its choices with it. **The
list after a removal is what stayed**: a pair whose pack is gone, or whose folder the
index no longer holds, is not listed.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from omnichest3d import change_list, deletions, library_db, library_folders, library_permissions
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index, copies, junk, library_moves, look_records, pack_deletion
from omnichest3d.library_db import handover
from omnichest3d.naming.marketing_strings import load_with_override

logger = logging.getLogger(__name__)



class Kind(StrEnum):
    SAME = "same"
    INSIDE = "inside"
    FOLDER = "folder"


KIND_LABELS = {
    Kind.SAME: "Identical packs",
    Kind.INSIDE: "A pack inside a bigger one",
    Kind.FOLDER: "A folder another pack holds",
}

#: Which side goes: the first, the second, or neither.
FIRST, SECOND, NEITHER = "first", "second", ""

#: The button that removes the sides going on the three pair tabs.
REMOVE_BUTTON = "Remove identical, nested and folder-based duplicates"
#: The import slot's job that removes them: the pairs' step's own, beside
#: the copies' (duplicates.DUPLICATES_REMOVE_ACTION), whose look it
#: shares.
PAIRS_REMOVE_ACTION = "duplicate_pairs_removing"


@dataclass(frozen=True)
class Side:
    """One side of a pair: a whole pack (`folder` "") or a folder of one."""

    pack_id: int
    folder: str
    files: int
    size_bytes: int
    models: int
    #: What a person did in it, in words, or "": it passes to the other
    #: side when this one goes.
    did: str = ""
    #: Why it is never removed, or "" when it may be: a pack holding more
    #: than the other side, or what a person did that cannot pass to the
    #: other side (handover.to_twins).
    stays: str = ""
    #: A folder whose removal leaves its pack holding no model.
    empties: bool = False
    #: A whole pack's pictures and documents no other pack holds, in words
    #: ("1 picture"), or "": when it goes they move to the pack that
    #: stays.
    alone: str = ""
    #: Its files holding the bytes of another of its files, empty ones
    #: aside: why it may count more than the other side, a copy of it.
    #: None in a record looked before it counted.
    repeats: int | None = None

    @property
    def region(self) -> tuple[int, str]:
        return (self.pack_id, self.folder)

    @property
    def removable(self) -> bool:
        return not self.stays


@dataclass(frozen=True)
class Pair:
    kind: Kind
    first: Side
    second: Side
    #: FIRST, SECOND, or NEITHER: what the page proposes goes.
    proposal: str
    #: Why the proposal is what it is, in words.
    why: str
    #: The folders of the other side's pack ("" its root) whose files hold
    #: the bytes of the first side, and of the second: what each is proved
    #: by, so a removal that takes one of them holds the side back.
    first_rests_on: tuple[str, ...] = ()
    second_rests_on: tuple[str, ...] = ()
    #: The look's round that found it: 1, or a later one, a pair only
    #: once the removals of the rounds before it are done.
    round: int = 1

    @property
    def key(self) -> str:
        """The pair, whichever side is first: what a choice is kept by. Its
        kind is part of it - two packs that were identical and are now one
        inside the other are another pair, and a choice on the first is not
        one on the second."""
        a, b = sorted((self.first.region, self.second.region))
        return json.dumps([self.kind.value, a[0], a[1], b[0], b[1]], ensure_ascii=False)

    @property
    def sides(self) -> tuple[Side, Side]:
        return self.first, self.second

    def side(self, which: str) -> Side | None:
        return self.first if which == FIRST else self.second if which == SECOND else None

    def other(self, which: str) -> Side | None:
        return self.second if which == FIRST else self.first if which == SECOND else None

    def rests_on(self, which: str) -> tuple[str, ...]:
        return self.first_rests_on if which == FIRST else self.second_rests_on if which == SECOND else ()

    @property
    def has_repeats(self) -> bool:
        """Whether either side holds a file twice: the page then counts
        them under both, so the two compare."""
        return bool(self.first.repeats or self.second.repeats)


# --- what the index holds ------------------------------------------------------------


_SHARED_SQL = """
SELECT f.sha256 FROM pack_files f JOIN packs p ON p.id = f.pack_id
WHERE p.folder_id = ? AND p.missing_since IS NULL AND f.size_bytes > 0 AND {kept}
GROUP BY f.sha256 HAVING COUNT(DISTINCT f.pack_id) > 1
"""

_ROWS_SQL = """
SELECT f.pack_id, f.relative_path, f.size_bytes, f.sha256 FROM pack_files f JOIN packs p ON p.id = f.pack_id
WHERE p.folder_id = ? AND p.missing_since IS NULL AND {kept} ORDER BY f.pack_id
"""


class _Gone:
    """What the removals of the rounds before take, played in the index so
    the look finds the next round: their regions - a folder of a pack, or
    the whole pack ("") - in a table of the look's own connection, which
    each reading of the index below leaves out. Nothing is written to the
    library's database: the table is the connection's temporary one,
    written outside its transactions, and dropped when the look ends. Not
    played: the pictures a pack that goes moves over, which are no side of
    any pair, and what a person did passing, which the removal asks again
    at each side's turn."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.regions: set[tuple[int, str]] = set()
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS omnichest_pairs_gone (pack_id INTEGER NOT NULL, folder TEXT NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS temp.omnichest_pairs_gone_pack ON omnichest_pairs_gone (pack_id)")
        self._write("DELETE FROM temp.omnichest_pairs_gone", ())

    def add(self, regions: Iterable[tuple[int, str]]) -> None:
        new = sorted(set(regions) - self.regions)
        self.regions.update(new)
        self._write("INSERT INTO temp.omnichest_pairs_gone (pack_id, folder) VALUES (?, ?)", new)

    def drop(self) -> None:
        self.conn.execute("DROP TABLE IF EXISTS temp.omnichest_pairs_gone")

    def _write(self, sql: str, rows: list[tuple[int, str]] | tuple) -> None:
        """One write to the temporary table alone: the connection's own
        transactions begin IMMEDIATE, which would take the library's
        write lock for it."""
        if self.conn.in_transaction:
            self.conn.commit()
        level = self.conn.isolation_level
        self.conn.isolation_level = None
        try:
            self.conn.execute("BEGIN")
            if rows:
                self.conn.executemany(sql, rows)
            elif "?" not in sql:
                self.conn.execute(sql)
            self.conn.execute("COMMIT")
        finally:
            self.conn.isolation_level = level


def _kept(gone: _Gone | None, table: str) -> str:
    """The condition keeping a row of `table` (pack_files or models, or
    their alias) that no earlier round takes: always true without one."""
    if gone is None:
        return "1"
    return (
        f"NOT EXISTS (SELECT 1 FROM temp.omnichest_pairs_gone g WHERE g.pack_id = {table}.pack_id AND (g.folder = '' "
        f"OR ({table}.relative_path >= g.folder || '/' AND {table}.relative_path < g.folder || '0')))"
    )

#: A content no other pack of the library holds: a folder holding one is
#: held by no other pack.
_ALONE = -1


@dataclass
class _Top:
    """A top-level folder of a pack, as the reading of the index found it."""

    content: frozenset[int]
    files: int
    size_bytes: int


class _Index:
    """The library's index, read once: each pack's content that another
    pack also holds, as small numbers, and how much content it holds in
    all - enough to say which packs hold a set of contents whole.

    **A pack is held whole over what is not a picture or a document**: a
    pack that is one folder and the vendor's picture beside it is the
    pack, inside a bigger one or identical to another, though no other
    pack holds its picture. Its pictures and documents go with it when it
    goes, and the page says so (Side.alone)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        library_id: int,
        ignore_of: Callable[[int], Callable[[str, int], bool]],
        cancel: threading.Event | None,
        gone: _Gone | None = None,
    ) -> None:
        self.conn = conn
        self.ignore_of = ignore_of
        #: What earlier rounds of the look take, left out of every reading.
        self.gone = gone
        shared = _SHARED_SQL.format(kept=_kept(gone, "f"))
        self.number: dict[bytes, int] = {row[0]: i for i, row in enumerate(conn.execute(shared, (library_id,)))}
        #: Per pack: how many contents it holds, junk aside; which of them
        #: another pack holds too; its files and bytes, junk included.
        self.distinct: dict[int, int] = {}
        self.shared: dict[int, frozenset[int]] = {}
        #: Per pack: the contents another pack holds that are not only
        #: pictures and documents; how many of those no other pack holds;
        #: and its pictures and documents no other pack holds, in words.
        self.essential: dict[int, frozenset[int]] = {}
        self.loose: dict[int, int] = {}
        self.alone: dict[int, str] = {}
        self.files: dict[int, int] = {}
        self.size_bytes: dict[int, int] = {}
        #: Per pack: its files holding the bytes of another of its files,
        #: empty ones aside - junk too, as its files count it.
        self.pack_repeats: dict[int, int] = {}
        #: Top-level folders whose every content another pack holds too.
        self.tops: dict[tuple[int, str], _Top] = {}
        self.cancelled = False
        rows = conn.execute(_ROWS_SQL.format(kept=_kept(gone, "f")), (library_id,))
        for pack_id, group in itertools.groupby(rows, key=lambda row: row[0]):
            if is_cancelled(cancel):
                self.cancelled = True
                return
            self._read(pack_id, group)
        self.holding: dict[int, list[int]] = defaultdict(list)
        for pack_id, content in self.shared.items():
            for n in content:
                self.holding[n].append(pack_id)
        self._under: dict[int, dict[str, set[int]]] = {}
        self._paths: dict[int, dict[int, list[str]]] = {}

    def _read(self, pack_id: int, group: Iterable[tuple]) -> None:
        ignore = self.ignore_of(pack_id)
        content: set[bytes] = set()
        #: Contents some file of which is not a picture or a document.
        essential: set[bytes] = set()
        beside: list[tuple[str, int, bytes]] = []
        top_content: dict[str, set[bytes]] = defaultdict(set)
        top_files: dict[str, int] = defaultdict(int)
        top_size: dict[str, int] = defaultdict(int)
        every: set[bytes] = set()
        files = size = repeats = 0
        for _pack_id, path, size_bytes, sha in group:
            files += 1
            size += size_bytes
            if size_bytes:
                repeats += sha in every
                every.add(sha)
            top = path.split("/", 1)[0] if "/" in path else None
            if top is not None:
                top_files[top] += 1
                top_size[top] += size_bytes
            if ignore(path, size_bytes):
                continue
            content.add(sha)
            if junk.picture_or_document(path.rsplit("/", 1)[-1]):
                beside.append((path, size_bytes, sha))
            else:
                essential.add(sha)
            if top is not None:
                top_content[top].add(sha)
        number = self.number
        self.distinct[pack_id] = len(content)
        self.shared[pack_id] = frozenset(number[sha] for sha in content if sha in number)
        self.essential[pack_id] = frozenset(number[sha] for sha in essential if sha in number)
        self.loose[pack_id] = sum(1 for sha in essential if sha not in number)
        alone = [(path, size) for path, size, sha in beside if sha not in number and sha not in essential]
        if alone:
            self.alone[pack_id] = junk.what_it_holds(alone)[0]
        self.files[pack_id] = files
        self.size_bytes[pack_id] = size
        self.pack_repeats[pack_id] = repeats
        for top, held in top_content.items():
            if all(sha in number for sha in held):
                self.tops[(pack_id, top)] = _Top(frozenset(number[sha] for sha in held), top_files[top], top_size[top])

    def whole(self, pack_id: int) -> bool:
        """Whether another pack might hold every content of the pack that
        is not only pictures and documents."""
        return bool(self.essential[pack_id]) and not self.loose[pack_id]

    def size(self, pack_id: int) -> int:
        """How much a pack holds that is not only pictures and documents:
        two packs the same size, one holding the other, are identical."""
        return len(self.essential[pack_id]) + self.loose[pack_id]

    def holders(self, content: frozenset[int], besides: int) -> list[int]:
        """The packs, `besides` aside, holding every one of `content`."""
        rarest = min(content, key=lambda n: len(self.holding[n]))
        return [q for q in self.holding[rarest] if q != besides and content <= self.shared[q]]

    def under(self, pack_id: int) -> dict[str, set[int]]:
        """Each folder of a pack, at every depth, with the contents it
        holds, junk aside - read from the index once per pack."""
        if pack_id not in self._under:
            self._read_paths(pack_id)
        return self._under[pack_id]

    def paths(self, pack_id: int) -> dict[int, list[str]]:
        """Where in a pack each content another pack holds too sits."""
        if pack_id not in self._paths:
            self._read_paths(pack_id)
        return self._paths[pack_id]

    def _read_paths(self, pack_id: int) -> None:
        ignore = self.ignore_of(pack_id)
        found: dict[str, set[int]] = defaultdict(set)
        where: dict[int, list[str]] = defaultdict(list)
        for path, size, sha in self.conn.execute(
            "SELECT relative_path, size_bytes, sha256 FROM pack_files "
            f"WHERE pack_id = ? AND {_kept(self.gone, 'pack_files')}",
            (pack_id,),
        ):
            if ignore(path, size):
                continue
            n = self.number.get(sha, _ALONE)
            if n != _ALONE:
                where[n].append(path)
            parts = path.split("/")
            for i in range(1, len(parts)):
                found["/".join(parts[:i])].add(n)
        self._under[pack_id] = found
        self._paths[pack_id] = where

    def rests_on(self, content: frozenset[int], pack_id: int, folder: str = "") -> tuple[str, ...]:
        """The folders of a pack ("" its root) holding a copy of each of
        `content` - within `folder` when one is given - the shallowest
        copy of each: what a side whose content it is would be proved by."""
        where = self.paths(pack_id)
        found: set[str] = set()
        for n in content:
            inside = [p for p in where.get(n, ()) if not folder or p.startswith(folder + "/")]
            if not inside:
                continue
            path = min(inside, key=lambda p: (p.count("/"), p))
            found.add(path.rsplit("/", 1)[0] if "/" in path else "")
        return tuple(sorted(found))

    def content_of(self, pack_id: int, folder: str = "") -> frozenset[int]:
        """What a pack, or a folder of it, holds that another pack holds
        too."""
        if not folder:
            return self.shared[pack_id]
        top = self.tops.get((pack_id, folder))
        if top is not None:
            return top.content
        return frozenset(n for n in self.under(pack_id).get(folder, ()) if n != _ALONE)

    def copy_in(
        self, pack_id: int, content: frozenset[int], besides: str = "", *, may: frozenset[int] | None = None
    ) -> str | None:
        """The folder of a pack holding exactly `content`, the shallowest
        and then the first by name - a wrapper holding only the copy is
        the copy - or None when the content is spread through it.
        `besides` is a folder that is never the answer. With `may`, the
        folder holds every one of `content` and nothing outside `may`: a
        pack's copy with or without the pictures beside it."""
        allowed = content if may is None else may
        found = [
            f for f, held in self.under(pack_id).items() if content <= held <= allowed and f != besides
        ]
        if not found:
            return None
        top_most = [f for f in found if not any(f.startswith(o + "/") for o in found)]
        return min(top_most, key=lambda f: (f.count("/"), f.casefold(), f))

    def repeats(self, pack_id: int, folder: str = "") -> int:
        """A pack's, or a folder's, files holding the bytes of another of
        its files, empty ones aside."""
        if not folder:
            return self.pack_repeats[pack_id]
        start, end = folder + "/", folder + "0"
        return self.conn.execute(
            "SELECT COUNT(*) - COUNT(DISTINCT sha256) FROM pack_files "
            f"WHERE pack_id = ? AND relative_path >= ? AND relative_path < ? AND size_bytes > 0 "
            f"AND {_kept(self.gone, 'pack_files')}",
            (pack_id, start, end),
        ).fetchone()[0]

    def folder_counts(self, pack_id: int, folder: str) -> tuple[int, int]:
        start, end = folder + "/", folder + "0"
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM pack_files "
            f"WHERE pack_id = ? AND relative_path >= ? AND relative_path < ? AND {_kept(self.gone, 'pack_files')}",
            (pack_id, start, end),
        ).fetchone()
        return row[0], row[1]


def _models(conn: sqlite3.Connection, pack_id: int, folder: str = "", gone: _Gone | None = None) -> int:
    kept = _kept(gone, "models")
    if not folder:
        return conn.execute(f"SELECT COUNT(*) FROM models WHERE pack_id = ? AND {kept}", (pack_id,)).fetchone()[0]
    start, end = folder + "/", folder + "0"
    return conn.execute(
        f"SELECT COUNT(*) FROM models WHERE pack_id = ? AND relative_path >= ? AND relative_path < ? AND {kept}",
        (pack_id, start, end),
    ).fetchone()[0]


# --- what a person did ---------------------------------------------------------------


# --- the finding ---------------------------------------------------------------------


#: A folder smaller than this, held by another pack, stays: it saves next
#: to nothing, and its name may be all that says what it is
#: (duplicates.MIN_TWIN_BYTES, for the same reason).
MIN_FOLDER_BYTES = 1_000_000

#: A pack's name saying it is a copy of another's: `Plinth 2` beside
#: `Plinth`, `X (1)`, `X - Copy`.
_COPY_MARK = re.compile(r"^(?P<base>.+?)(?:\s*[-_]?\s*copy|\s*\(\d+\)|[\s_]+\d)$", re.IGNORECASE)


@dataclass
class Found:
    """What a finding read and found, for the look's progress."""

    packs: int = 0
    pairs: int = 0
    cancelled: bool = False


class _Finder:
    """One finding over one library: the pairs, each with its proposal."""

    def __init__(self, conn: sqlite3.Connection, index: _Index, library_id: int) -> None:
        self.conn = conn
        self.index = index
        whole = " AND id NOT IN (SELECT pack_id FROM temp.omnichest_pairs_gone WHERE folder = '')" if index.gone else ""
        self.packs = {
            row["id"]: row
            for row in conn.execute(
                "SELECT id, display_name, category, accepted_at, stl_out_path FROM packs "
                f"WHERE folder_id = ? AND missing_since IS NULL{whole}",
                (library_id,),
            )
        }
        self._did: dict[tuple[int, str], str] = {}
        self._models: dict[tuple[int, str], int] = {}

    # --- each side, as the page names it

    def models(self, pack_id: int, folder: str = "") -> int:
        key = (pack_id, folder)
        if key not in self._models:
            self._models[key] = _models(self.conn, pack_id, folder, self.index.gone)
        return self._models[key]

    def did(self, pack_id: int, folder: str) -> str:
        """What a person did in a side, in words, or ""."""
        key = (pack_id, folder)
        if key not in self._did:
            pack = self.packs[pack_id]
            if folder:
                self._did[key] = handover.did_in(self.conn, pack_id, pack["stl_out_path"], folder)
            else:
                self._did[key] = handover.did_to_pack(self.conn, pack)
        return self._did[key]

    def pack_side(self, pack_id: int, *, holds_more: bool = False) -> Side:
        index = self.index
        return Side(
            pack_id,
            "",
            index.files[pack_id],
            index.size_bytes[pack_id],
            self.models(pack_id),
            self.did(pack_id, ""),
            "it holds more than the other" if holds_more else "",
            alone=index.alone.get(pack_id, ""),
            repeats=index.repeats(pack_id),
        )

    def folder_side(self, pack_id: int, folder: str) -> Side:
        top = self.index.tops.get((pack_id, folder)) if "/" not in folder else None
        files, size = (top.files, top.size_bytes) if top is not None else self.index.folder_counts(pack_id, folder)
        models = self.models(pack_id, folder)
        return Side(
            pack_id,
            folder,
            files,
            size,
            models,
            self.did(pack_id, folder),
            empties=bool(models) and models == self.models(pack_id),
            repeats=self.index.repeats(pack_id, folder),
        )

    def against(self, side: Side, other: Side) -> Side:
        """`side` as one side of a pair with `other`: never removed when
        what a person did in it cannot pass there (handover.to_twins)."""
        if side.stays or not side.did:
            return side
        pack, holder = self.packs[side.pack_id], self.packs[other.pack_id]
        kept = handover.to_twins(
            self.conn, side.pack_id, pack["stl_out_path"], side.folder, other.pack_id, holder["stl_out_path"],
            prefer=other.folder,
        ).kept
        return replace(side, stays=kept) if kept else side

    def both(self, a: Side, b: Side) -> tuple[Side, Side]:
        return self.against(a, b), self.against(b, a)

    def unsorted(self, pack_id: int) -> bool:
        return self.packs[pack_id]["category"] in (None, UNSORTED_CATEGORY_NAME)

    def named_as_copy(self, side: Side, of: Side) -> bool:
        """Whether a whole pack's name is the other's with a copy mark."""
        if side.folder or of.folder:
            return False
        match = _COPY_MARK.match(self.packs[side.pack_id]["display_name"])
        return match is not None and match["base"].casefold() == self.packs[of.pack_id]["display_name"].casefold()

    # --- which goes

    def ranked(self, a: Side, b: Side, *, smaller_stays: bool) -> tuple[str, str]:
        """Of two sides either of which may go, which the page proposes,
        and why: what a person did, then the one filed outside
        `_UNSORTED`, then a name marked as a copy, then the pack holding
        pictures or documents no other pack holds, then - for two folders -
        the one that is all its pack holds, and the one in the smaller
        pack; then the older, then the first by name. A side that never
        goes stays, and the other goes; when neither can, nothing is
        proposed."""
        if not a.removable and not b.removable:
            return NEITHER, _neither(a, b)
        packs, index = self.packs, self.index

        def order(side: Side, other: Side) -> tuple:
            return (
                not side.did,
                self.unsorted(side.pack_id),
                self.named_as_copy(side, other),
                not side.alone,
                not (smaller_stays and side.empties),
                index.size(side.pack_id) if smaller_stays else 0,
                packs[side.pack_id]["accepted_at"] or "",
                packs[side.pack_id]["display_name"].casefold(),
                side.pack_id,
            )

        oa, ob = order(a, b), order(b, a)
        stay, go = (a, b) if oa <= ob else (b, a)
        if not go.removable:
            return (FIRST if stay is a else SECOND), f"the copy that stays never goes: {go.stays}"
        which = FIRST if go is a else SECOND
        os_, og = (oa, ob) if stay is a else (ob, oa)
        reasons = (
            f"the side that goes is filed in {UNSORTED_CATEGORY_NAME}",
            "the name of the side that goes marks it as a copy of the other",
            f"the copy that stays holds {stay.alone} no other pack holds",
            "the copy that stays is all that its pack holds",
            "the side that goes is in the bigger pack",
            "the copy that stays came into the library first",
        )
        if stay.did and not go.did:
            why = f"the copy that stays holds what users added: {stay.did}"
        else:
            why = next(
                (said for said, mine, theirs in zip(reasons, os_[1:7], og[1:7], strict=True) if mine != theirs),
                "the copy that stays comes first by name",
            )
        return which, why

    def identical(self, keep: Side, other: Side) -> Pair:
        keep, other = self.both(keep, other)
        which, why = self.ranked(keep, other, smaller_stays=False)
        return Pair(Kind.SAME, keep, other, which, why)

    def inside(self, p: int, q: int, folder: str | None) -> Pair:
        """Pack `p` inside the bigger pack `q`, its copy there `folder`
        (None when spread through it)."""
        if folder is None:
            bundle = self.pack_side(q, holds_more=True)
            standalone = self.against(self.pack_side(p), bundle)
        else:
            standalone, copy = self.both(self.pack_side(p), self.folder_side(q, folder))
        # The bigger pack holding no other model is the pack itself, with
        # pictures or documents beside: the smaller one goes - unless the
        # bigger is filed in _UNSORTED and the smaller is not.
        fuller = (
            standalone.removable
            and not standalone.did
            and not (self.unsorted(q) and not self.unsorted(p))
        )
        if folder is None:
            if fuller and self.models(q) <= self.models(p):
                return Pair(
                    Kind.INSIDE, standalone, bundle, FIRST, "the bigger pack holds all of it, and no other model"
                )
            why = "its files are spread through the bigger pack, so no one folder of it is the copy"
            return Pair(Kind.INSIDE, standalone, bundle, NEITHER, why)
        if fuller and copy.empties:
            return Pair(Kind.INSIDE, standalone, copy, FIRST, "the bigger pack holds all of it, and no other model")
        # The copy goes, what a person did in it passing to the pack on its
        # own - unless only the copy holds any, or it never goes.
        if copy.removable and (not copy.did or standalone.did or not standalone.removable):
            return Pair(Kind.INSIDE, standalone, copy, SECOND, "the copy that stays is the pack on its own")
        if standalone.removable:
            why = (
                f"the other copy never goes: {copy.stays}"
                if copy.stays
                else f"the other copy holds what users added: {copy.did}"
            )
            return Pair(Kind.INSIDE, standalone, copy, FIRST, why)
        return Pair(Kind.INSIDE, standalone, copy, NEITHER, _neither(standalone, copy))

    def resting(self, pair: Pair) -> Pair:
        """The pair with where each side that may go rests in the other."""
        index = self.index

        def rests(side: Side, on: Side) -> tuple[str, ...]:
            if not side.removable:
                return ()
            return index.rests_on(index.content_of(side.pack_id, side.folder), on.pack_id, on.folder)

        return replace(
            pair, first_rests_on=rests(pair.first, pair.second), second_rests_on=rests(pair.second, pair.first)
        )

    def held_folder(self, p: int, top: str, q: int, twin: str | None) -> Pair:
        """The top-level folder `top` of pack `p`, held by pack `q` - as
        the folder `twin` of it, or spread through it (None)."""
        if twin is not None:
            folder, other = self.both(self.folder_side(p, top), self.folder_side(q, twin))
            which, why = self.ranked(folder, other, smaller_stays=True)
            return Pair(Kind.FOLDER, folder, other, which, why)
        holder = self.pack_side(q, holds_more=True)
        folder = self.against(self.folder_side(p, top), holder)
        if not folder.removable:
            return Pair(Kind.FOLDER, folder, holder, NEITHER, folder.stays)
        if folder.empties:
            # The folder is its pack's every model: the pack inside a bigger
            # one, whose copy spread through it cannot go as a folder - and the
            # pack is not emptied folder by folder.
            why = "it is every model of its pack, and its files are spread through the other pack"
            return Pair(Kind.FOLDER, folder, holder, NEITHER, why)
        if self.unsorted(q) and not self.unsorted(p):
            why = f"its only other copy is inside a pack filed in {UNSORTED_CATEGORY_NAME}"
            return Pair(Kind.FOLDER, folder, holder, NEITHER, why)
        return Pair(Kind.FOLDER, folder, holder, FIRST, "every file of it is in the other pack")


def _neither(a: Side, b: Side) -> str:
    """Why neither side of a pair goes, each never going."""
    return a.stays if a.stays == b.stays else "neither can go, as each side says"


def find_pairs(
    conn: sqlite3.Connection,
    library_id: int,
    ignore_of: Callable[[int], Callable[[str, int], bool]],
    *,
    cancel: threading.Event | None = None,
    found: Found | None = None,
    gone: _Gone | None = None,
) -> list[Pair] | None:
    """Every pair in the library, each with the page's proposal - as made,
    not yet settled against the others (_settle does that, with the
    admin's choices): None when stopped. `ignore_of(pack id)` names the
    junk left out of every comparison (copies.ProvesNothing.of). A pack or
    a folder holding no model is never one side: a picture shared by two
    packs is a vendor's, and a folder with no model inside a pack with
    models stays. With `gone`, over the index without what earlier rounds
    of the look take (find_rounds)."""
    found = found if found is not None else Found()
    index = _Index(conn, library_id, ignore_of, cancel, gone)
    if index.cancelled:
        found.cancelled = True
        return None
    found.packs = len(index.distinct)
    finder = _Finder(conn, index, library_id)
    packs = finder.packs
    pairs: list[Pair] = []

    held_by: dict[int, list[int]] = {}
    for p in index.distinct:
        if p in packs and index.whole(p) and finder.models(p):
            holders = [q for q in index.holders(index.essential[p], p) if q in packs]
            if holders:
                held_by[p] = holders

    # Identical packs, in groups: one stays, each other goes.
    parent: dict[int, int] = {}

    def root(p: int) -> int:
        while parent.get(p, p) != p:
            p = parent[p]
        return p

    for p, holders in held_by.items():
        for q in holders:
            if index.size(q) == index.size(p):
                parent.setdefault(p, p)
                parent.setdefault(q, q)
                parent[root(q)] = root(p)
    groups: dict[int, list[int]] = defaultdict(list)
    for p in parent:
        groups[root(p)].append(p)
    copies_of_another: set[int] = set()
    for members in groups.values():
        sides = [finder.pack_side(p) for p in sorted(members)]
        # The one the others are paired with: what the page proposes keeps.
        keep = sides[0]
        for other in sides[1:]:
            if finder.ranked(keep, other, smaller_stays=False)[0] == FIRST:
                keep = other
        for other in sides:
            if other is not keep:
                copies_of_another.add(other.pack_id)
                pairs.append(finder.identical(keep, other))

    # A pack inside a bigger one: the pack stays, its copy there goes.
    inside: set[tuple[int, str]] = set()
    for p, holders in held_by.items():
        if p in copies_of_another:
            continue
        for q in holders:
            if index.size(q) == index.size(p) or q in copies_of_another:
                continue
            folder = index.copy_in(q, index.essential[p], may=index.shared[p])
            if folder is not None:
                inside.add((q, folder))
            pairs.append(finder.inside(p, q, folder))

    # A top-level folder another pack holds: the folder goes.
    seen = {pair.key for pair in pairs}
    for (p, top), held in sorted(index.tops.items(), key=lambda item: (item[0][0], item[0][1].casefold())):
        if is_cancelled(cancel):
            found.cancelled = True
            return None
        if p not in packs or p in held_by or (p, top) in inside or held.size_bytes < MIN_FOLDER_BYTES:
            continue
        holders = [q for q in index.holders(held.content, p) if q in packs]
        if not holders or not finder.models(p, top):
            continue
        # The holder whose copy is one folder first, then the smallest.
        options = []
        for q in holders:
            twin = index.copy_in(q, held.content)
            options.append((twin is None, index.size(q), packs[q]["display_name"].casefold(), q, twin))
        *_rest, q, twin = min(options)
        pair = finder.held_folder(p, top, q, twin)
        if pair.key not in seen:
            seen.add(pair.key)
            pairs.append(pair)
    found.pairs = len(pairs)
    return [finder.resting(pair) for pair in pairs]


# --- a pair never loses both sides ---------------------------------------------------


def _covers(going: tuple[int, str], region: tuple[int, str]) -> bool:
    return going[0] == region[0] and (not going[1] or region[1] == going[1] or region[1].startswith(going[1] + "/"))


@dataclass(frozen=True)
class Settled:
    """A pair with the side that goes once every choice is made, and,
    when that side cannot go after all, why."""

    pair: Pair
    #: FIRST, SECOND or NEITHER: the admin's choice, or the proposal.
    goes: str
    #: Whether `goes` is the admin's choice rather than the proposal.
    chosen: bool = False
    #: Why the side chosen stays after all, or "".
    held: str = ""
    #: The removal's order: the largest goes first.
    order: int = 0
    #: The last of its pack's models going: the pack then goes whole,
    #: giving its tags and marks to each of these packs, which hold its
    #: folders - or (). The first holds most of its models, and takes its
    #: pictures and documents no other pack holds.
    whole_after: tuple[int, ...] = ()
    #: That, in words, for the page: "" when it does not.
    whole: str = ""
    #: The packs holding its pack's folders, when this side is the last of
    #: that pack's models - whether the pack may go whole or not.
    empties_to: tuple[int, ...] = ()

    @property
    def going(self) -> Side | None:
        return None if self.held else self.pair.side(self.goes)


@dataclass(frozen=True)
class PackLeft:
    """What _settle asks of a pack its folders' removals may empty."""

    #: The models it holds.
    models: int
    #: Why it cannot go whole once its models are gone, or "".
    refusal: str = ""


#: Why a pair of a later round goes nowhere once a pick has changed what
#: the rounds before it take.
WAITS = "your picks since the check change what goes before it: press Refresh to see whether it still goes"


def _settle(
    chosen: list[tuple[Pair, str, bool]],
    name: Callable[[Side], str],
    packs: dict[int, PackLeft] | None = None,
    waiting: frozenset[str] = frozenset(),
) -> list[Settled]:
    """Each pair with the side that goes, in the order the removal takes
    them - round by round, the largest first in each; a pair in `waiting`
    (its key) goes nowhere, saying WAITS. A side inside one an earlier
    removal takes goes with it; a side is held back when a folder its
    files rest on in the other side (Pair.rests_on) is one an earlier
    removal takes, since by its turn they would be gone. `name` says a
    side as the page does.

    **A pack is never emptied folder by folder**: given `packs`, the
    folder that takes the last of its pack's models takes the pack with
    it - whole, its tags and marks given to each pack holding one of its
    folders (Settled.whole_after) - or, when the pack cannot go whole
    (PackLeft.refusal), stays."""

    def size(item: tuple[Pair, str, bool]) -> int:
        side = item[0].side(item[1])
        return side.size_bytes if side is not None else -1

    order = sorted(range(len(chosen)), key=lambda i: (chosen[i][0].round, -size(chosen[i]), chosen[i][0].key))
    #: Per pack, the sides going from it so far, each with the other side
    #: of its pair.
    going: dict[int, list[tuple[Side, Side]]] = defaultdict(list)
    #: Per pack, the models its folders going so far hold, and per
    #: holder of them.
    taken: dict[int, int] = defaultdict(int)
    taken_by: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    out: dict[int, Settled] = {}
    for position, i in enumerate(order):
        pair, which, by_choice = chosen[i]
        side, other = pair.side(which), pair.other(which)
        held = WAITS if side is not None and pair.key in waiting else ""
        whole_after: tuple[int, ...] = ()
        empties_to: tuple[int, ...] = ()
        if side is not None and other is not None and not held:
            for earlier, beside in going[side.pack_id]:
                if earlier.region == side.region:
                    held = f"it goes already, as the copy of {name(beside)}"
                    break
                if _covers(earlier.region, side.region):
                    held = f"it goes with {name(earlier)}"
                    break
            if not held:
                for earlier, _beside in going[other.pack_id]:
                    if _covers(earlier.region, other.region):
                        held = f"{name(earlier)} goes first"
                        break
                    if any(_covers(earlier.region, (other.pack_id, folder)) for folder in pair.rests_on(which)):
                        held = f"{name(other)} loses {name(earlier)} first"
                        break
            left = packs.get(side.pack_id) if packs is not None and side.folder else None
            if not held and left is not None and left.models and taken[side.pack_id] + side.models >= left.models:
                pack = name(replace(side, folder=""))
                by = dict(taken_by[side.pack_id])
                by[other.pack_id] = by.get(other.pack_id, 0) + side.models
                empties_to = tuple(sorted(by, key=lambda holder: (-by[holder], holder)))
                if left.refusal:
                    held = f"it would leave {pack} with no model, and {left.refusal}"
                else:
                    whole_after = empties_to
            if not held:
                going[side.pack_id].append((side, other))
                if side.folder:
                    taken[side.pack_id] += side.models
                    taken_by[side.pack_id][other.pack_id] += side.models
        out[i] = Settled(pair, which, by_choice, held, position, whole_after, empties_to=empties_to)
    return [out[i] for i in range(len(chosen))]


# --- the record of a look ------------------------------------------------------------


def _side_doc(side: Side) -> list:
    return [
        side.pack_id, side.folder, side.files, side.size_bytes, side.models, side.did, side.stays, side.empties,
        side.alone, side.repeats,
    ]


def _side(doc: list) -> Side:
    """A side as the record keeps it. One from an old version has no
    count of its repeated files: it still loads, its picks kept, and the
    page asks for a new look to show the counts."""
    pack_id, folder, files, size, models, did, stays, empties, alone, *counted = doc
    if len(counted) > 1:
        raise ValueError("a side of the record holds more than it can say")
    return Side(pack_id, folder, files, size, models, did, stays, bool(empties), alone, *counted)


@dataclass(frozen=True)
class Record:
    folder_id: int
    library_path: str
    looked_at: str
    pairs: tuple[Pair, ...]
    #: For each round from the second, what the rounds before it take as
    #: the look settled them (_basis).
    basis: tuple[str, ...] = ()
    #: Whether the look found every round: one made before found the
    #: first alone, and the page asks for another.
    in_rounds: bool = True


def identical_only(record: Record) -> Record:
    """The pairs of packs that are the same, and no other: what goes by
    itself while a library is added. Of a later round, none: those are
    identical only once other pairs have gone."""
    pairs = tuple(pair for pair in record.pairs if pair.kind is Kind.SAME and pair.round == 1)
    return replace(record, pairs=pairs, basis=())


def save(config_path: Path, record: Record) -> None:
    look_records.save(
        config_path,
        look_records.PAIRS,
        folder_id=record.folder_id,
        library_path=record.library_path,
        looked_at=record.looked_at,
        body={
            "pairs": [
                [
                    p.kind.value,
                    _side_doc(p.first),
                    _side_doc(p.second),
                    p.proposal,
                    p.why,
                    list(p.first_rests_on),
                    list(p.second_rests_on),
                    p.round,
                ]
                for p in record.pairs
            ],
            "basis": list(record.basis),
        },
    )


def load(config_path: Path, library: library_folders.LibraryFolder) -> Record | None:
    """The pairs the library's last look found, or None: never looked,
    looked when the library was at another path, or looked before the
    record took its present shape (look_records.PAIRS's version)."""

    def decode(looked_at: str, doc: dict) -> Record:
        pairs = tuple(_pair(each) for each in doc["pairs"])
        basis = tuple(str(each) for each in doc.get("basis", ()))
        return Record(library.id, str(library.path), looked_at, pairs, basis, "basis" in doc)

    return look_records.load(config_path, look_records.PAIRS, library, decode)


def _pair(doc: list) -> Pair:
    """A pair as the record keeps it: one from an old version has no
    round, and is of the first."""
    kind, first, second, proposal, why, rests_a, rests_b, *found_in = doc
    if len(found_in) > 1:
        raise ValueError("a pair of the record holds more than it can say")
    number = int(found_in[0]) if found_in else 1
    return Pair(Kind(kind), _side(first), _side(second), proposal, why, tuple(rests_a), tuple(rests_b), number)


def forget(config_path: Path, folder_id: int) -> None:
    """The record of a library that is forgotten (forget_library)."""
    look_records.forget(config_path, look_records.PAIRS, folder_id)


# --- the admin's choices -------------------------------------------------------------


def _sorted_sides(pair: Pair) -> tuple[Side, Side]:
    return (pair.first, pair.second) if pair.first.region <= pair.second.region else (pair.second, pair.first)


def choices(conn: sqlite3.Connection, library_id: int) -> dict[str, str]:
    """The choices an admin made in a library: each pair's key with the
    side that goes as the table keeps it - 'a', 'b' or 'neither'."""
    return {
        row[0]: row[1]
        for row in conn.execute("SELECT pair, goes FROM duplicate_choices WHERE folder_id = ?", (library_id,))
    }


def chosen_side(pair: Pair, kept: str) -> str:
    """A kept choice as FIRST, SECOND or NEITHER for `pair`."""
    if kept == "neither":
        return NEITHER
    a, _b = _sorted_sides(pair)
    first_is_a = pair.first is a
    return FIRST if (kept == "a") == first_is_a else SECOND


def choose(conn: sqlite3.Connection, library_id: int, pair: Pair, which: str, user_id: int | None) -> None:
    """An admin's choice for one pair, saved as it is made: the side that
    goes, or NEITHER. A choice that is the proposal keeps no row, so the
    pair follows the page again."""
    side = pair.side(which)
    if which not in (FIRST, SECOND, NEITHER) or (side is not None and not side.removable):
        raise ValueError(f"{which!r} cannot go in this pair")
    with conn:
        if which == pair.proposal:
            conn.execute("DELETE FROM duplicate_choices WHERE pair = ?", (pair.key,))
            return
        a, b = _sorted_sides(pair)
        goes = "neither" if side is None else "a" if side is a else "b"
        conn.execute(
            "INSERT OR REPLACE INTO duplicate_choices (pair, folder_id, pack_a, pack_b, goes, chosen_by, chosen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pair.key, library_id, a.pack_id, b.pack_id, goes, user_id, datetime.now(timezone.utc).isoformat()),
        )


def keep_choices_for(conn: sqlite3.Connection, library_id: int, pairs: Iterable[Pair]) -> int:
    """A new look's pairs: the choices for any pair it no longer finds are
    dropped, being for a pair that is no more. How many went."""
    found = {pair.key for pair in pairs}
    gone = [key for key in choices(conn, library_id) if key not in found]
    with conn:
        for key in gone:
            conn.execute("DELETE FROM duplicate_choices WHERE pair = ?", (key,))
    return len(gone)


# --- the list the page shows ---------------------------------------------------------


@dataclass(frozen=True)
class PackNamed:
    pack_id: int
    name: str
    category: str
    stl_out_path: str


@dataclass(frozen=True)
class PairListed:
    settled: Settled
    first: PackNamed
    second: PackNamed
    #: What takes each side when a removal of another pair does, in words,
    #: or "": the side goes, though this pair's own removal does not take
    #: it (_along).
    first_along: str = ""
    second_along: str = ""

    @property
    def pair(self) -> Pair:
        return self.settled.pair

    def pack(self, side: Side) -> PackNamed:
        return self.first if side is self.pair.first else self.second

    @property
    def going(self) -> Side | None:
        """The side this pair's own removal takes, or None: what Remove
        them removes for it."""
        return self.settled.going

    def along(self, side: Side) -> str:
        return self.first_along if side is self.pair.first else self.second_along

    def goes(self, side: Side) -> bool:
        """Whether its button's removal takes the side - by this pair's
        removal or by another's: what the page draws going."""
        return self.going is side or bool(self.along(side))

    @property
    def later(self) -> bool:
        """Whether the pair is one only once the removals of the rounds
        before it are done."""
        return self.pair.round > 1

    @property
    def waits(self) -> bool:
        """Whether a pick since the look changed what the rounds before it
        take, so it goes nowhere until a new look."""
        return self.settled.held == WAITS

    def name(self, side: Side) -> str:
        """The side as the page says it: “folder” of “pack”, or “pack”."""
        pack = self.pack(side).name
        return f"“{side.folder}” of “{pack}”" if side.folder else f"“{pack}”"

    @property
    def drawn(self) -> tuple:
        """What the pair's drawing depends on: a pick redraws each other
        pair whose drawing it changed."""
        settled = self.settled
        return settled.goes, settled.held, settled.whole, self.first_along, self.second_along


@dataclass(frozen=True)
class Listing:
    library_id: int
    record: Record | None
    #: Every pair still in the library, in the removal's order.
    pairs: tuple[PairListed, ...]

    @property
    def removing(self) -> list[PairListed]:
        return [p for p in self.pairs if p.going is not None]

    @property
    def folders(self) -> int:
        return sum(1 for p in self.removing if p.going.folder)

    @property
    def packs(self) -> int:
        """Packs that go: whole, or whole once their last folder goes."""
        return sum(1 for p in self.removing if not p.going.folder or p.settled.whole_after)

    @property
    def size_bytes(self) -> int:
        return sum(p.going.size_bytes for p in self.removing)

    @property
    def models(self) -> int:
        return sum(p.going.models for p in self.removing)

    def of_kind(self, kind: Kind) -> list[PairListed]:
        return [p for p in self.pairs if p.pair.kind is kind]

    @property
    def undecided(self) -> list[PairListed]:
        """The pairs where nothing goes."""
        return [p for p in self.pairs if p.going is None]

    @property
    def fingerprint(self) -> str:
        """What the removal is held to: each side the page showed going,
        in its order, and the look they came from."""
        lines = [f"{p.pair.key}\0{p.pair.round}\0{p.settled.goes}\0{p.settled.whole_after}" for p in self.removing]
        return look_records.fingerprint(self.record.looked_at if self.record else None, lines)


def side_name(names: dict[int, str]) -> Callable[[Side], str]:
    def name(side: Side) -> str:
        pack = names.get(side.pack_id, "a pack no longer in the library")
        return f"“{pack}”" if not side.folder else f"“{side.folder}” of “{pack}”"

    return name


def listing(conn: sqlite3.Connection, library: library_folders.LibraryFolder, record: Record | None) -> Listing:
    """What the page shows, and what the removal is held to: the record's
    pairs whose two packs are still in the library, and whose folders the
    index still holds, each with the admin's choice or the proposal,
    settled against the others. A folder the removal took is gone from
    the index, as a pack it took is gone from the library, so the list
    after it is what stayed."""
    if record is None:
        return Listing(library.id, None, ())
    packs = _packs_named(conn, library.id, record.pairs)
    name = side_name({pack_id: named.name for pack_id, named in packs.items()})
    present = [
        pair
        for pair in record.pairs
        if all(
            side.pack_id in packs and (not side.folder or copies.still_indexed(conn, side.pack_id, side.folder))
            for side in (pair.first, pair.second)
        )
    ]
    settled = sorted(_settled_rounds(conn, library.id, present, packs, name, record.basis), key=lambda s: s.order)
    listed = [PairListed(each, packs[each.pair.first.pack_id], packs[each.pair.second.pack_id]) for each in settled]
    return Listing(library.id, record, tuple(_along(listed, name)))


def _packs_named(conn: sqlite3.Connection, library_id: int, pairs: Iterable[Pair]) -> dict[int, PackNamed]:
    """The packs of `pairs` still in the library, by id."""
    ids = {side.pack_id for pair in pairs for side in (pair.first, pair.second)}
    packs: dict[int, PackNamed] = {}
    for chunk in _chunks(sorted(ids)):
        for row in conn.execute(
            f"SELECT id, display_name, category, stl_out_path, folder_id, missing_since FROM packs "
            f"WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            if row["folder_id"] == library_id and row["missing_since"] is None:
                packs[row["id"]] = PackNamed(row["id"], row["display_name"], row["category"] or "", row["stl_out_path"])
    return packs


def _settled_rounds(
    conn: sqlite3.Connection,
    library_id: int,
    pairs: list[Pair],
    packs: dict[int, PackNamed],
    name: Callable[[Side], str],
    basis: tuple[str, ...],
) -> list[Settled]:
    """`pairs`, every round of them, each with the admin's choice or the
    proposal, settled together - a pack's models taken across rounds
    still take it whole. A later round is the look's only while the
    rounds before it take what they took when it was found (`basis`,
    from round 2): from the first that differs, its pairs and those
    after it wait (WAITS)."""
    kept = choices(conn, library_id)
    chosen = []
    for pair in pairs:
        choice = kept.get(pair.key)
        which = chosen_side(pair, choice) if choice is not None else pair.proposal
        side = pair.side(which)
        if side is not None and not side.removable:
            which, choice = pair.proposal, None
        chosen.append((pair, which, choice is not None))
    waiting: set[str] = set()
    while True:
        settled = _settled_whole(conn, chosen, name, packs, frozenset(waiting))
        rounds = sorted({pair.round for pair in pairs if pair.round > 1 and pair.round - 2 < len(basis)})
        changed = next((n for n in rounds if _basis(settled, n) != basis[n - 2]), None)
        if changed is None:
            return settled
        more = {pair.key for pair in pairs if pair.round >= changed}
        if more <= waiting:
            return settled
        waiting |= more


def _basis(settled: Iterable[Settled], before: int) -> str:
    """What the rounds before round `before` take, as settled: the pairs
    whose side goes, which side, and the packs a pack gives to going
    whole."""
    digest = hashlib.sha1()
    going = sorted((each for each in settled if each.pair.round < before and each.going is not None),
                   key=lambda each: each.pair.key)
    for each in going:
        digest.update(f"{each.pair.key}\0{each.goes}\0{each.whole_after}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _moves_on(pair: Pair, earlier: Settled | None, kept: dict[str, str]) -> bool:
    """Whether a pair found again in a later round is listed there rather
    than where it was found first (find_rounds): it went nowhere there -
    held, or found otherwise now - and a side of it goes now, by the
    admin's choice or the proposal."""
    if earlier is None or earlier.going is not None:
        return False
    goes = chosen_side(pair, kept[pair.key]) if pair.key in kept else pair.proposal
    changed = replace(pair, round=earlier.pair.round) != earlier.pair
    return goes != NEITHER and (bool(earlier.held) or changed)


#: The most rounds a look finds: a removal's knock-on runs out within a few
#: (Models' copy: five).
MAX_ROUNDS = 20


#: Why nothing is proposed for a folder of a selection.
SELECTION = (
    "the pack is a selection made from several packs, and removing its copies would remove the whole pack: "
    "nothing is proposed"
)


def _left_whole(pairs: Iterable[Pair], selections: set[int]) -> list[Pair]:
    """`pairs` with nothing proposed where the proposal takes a folder of
    a pack in `selections`."""

    def one(pair: Pair) -> Pair:
        side = pair.side(pair.proposal)
        if side is None or not side.folder or side.pack_id not in selections:
            return pair
        return replace(pair, proposal=NEITHER, why=SELECTION)

    return [one(pair) for pair in pairs]


def _selections(settled: Iterable[Settled]) -> set[int]:
    """The packs whose folders all go, to copies in two packs or more,
    unless an admin picked every one of them."""
    settled = list(settled)
    whole = {each.pair.side(each.goes).pack_id for each in settled if len(each.empties_to) > 1}
    sides = [(each, each.pair.side(each.goes)) for each in settled if each.going is not None or each.empties_to]
    return {side.pack_id for each, side in sides if not each.chosen} & whole


class _Selection(Exception):
    """A later round found that a pack an earlier one took folders of is a
    selection: the rounds are found again with it left whole."""


def find_rounds(
    conn: sqlite3.Connection,
    library_id: int,
    ignore_of: Callable[[int], Callable[[str, int], bool]],
    *,
    cancel: threading.Event | None = None,
    found: Found | None = None,
    on_round: Callable[[int, int], None] | None = None,
) -> tuple[list[Pair], tuple[str, ...]] | None:
    """Every pair the button would take, round after round
    (_find_rounds), with each selection made from several packs left
    whole. None when stopped."""
    selections: set[int] = set()
    while True:
        try:
            return _find_rounds(
                conn, library_id, ignore_of, selections, cancel=cancel, found=found, on_round=on_round
            )
        except _Selection:
            continue  # `selections` holds one more: this ends


def _find_rounds(
    conn: sqlite3.Connection,
    library_id: int,
    ignore_of: Callable[[int], Callable[[str, int], bool]],
    selections: set[int],
    *,
    cancel: threading.Event | None = None,
    found: Found | None = None,
    on_round: Callable[[int, int], None] | None = None,
) -> tuple[list[Pair], tuple[str, ...]] | None:
    """Every pair the button would take, round after round: the pairs
    found (find_pairs), settled with the admin's choices as the removal
    takes them; then found again over the index without what those take,
    until a round takes nothing. A pair found again is listed once: moved
    to the later round when it goes nowhere in the earlier one - held, or
    found otherwise now - and a side of it would go in the later, by the
    admin's choice or the proposal; the earlier kept otherwise, its reason
    the fuller. With each round after the first, what the rounds before it
    take (_basis), so a pick that changes them leaves it waiting.
    `on_round(round, pairs so far)` as each round starts. None when
    stopped."""
    found = found if found is not None else Found()
    gone = _Gone(conn)
    try:
        pairs: list[Pair] = []
        settled: list[Settled] = []
        for number in range(1, MAX_ROUNDS + 1):
            if on_round is not None:
                on_round(number, len(pairs))
            more = find_pairs(
                conn, library_id, ignore_of, cancel=cancel, found=found, gone=gone if gone.regions else None
            )
            if more is None:
                return None
            more = _left_whole(more, selections)
            before = {each.pair.key: each for each in settled}
            kept = choices(conn, library_id)
            moved = {pair.key for pair in more if _moves_on(pair, before.get(pair.key), kept)}
            known = {pair.key for pair in pairs}
            pairs = [pair for pair in pairs if pair.key not in moved]
            pairs += [replace(pair, round=number) for pair in more if pair.key not in known or pair.key in moved]
            packs = _packs_named(conn, library_id, pairs)
            name = side_name({pack_id: named.name for pack_id, named in packs.items()})
            present = [pair for pair in pairs if pair.first.pack_id in packs and pair.second.pack_id in packs]
            settled = _settled_rounds(conn, library_id, present, packs, name, ())
            while new := _selections(settled) - selections:
                selections |= new
                if any(pack_id in new for pack_id, _folder in gone.regions):
                    raise _Selection
                pairs, present = _left_whole(pairs, selections), _left_whole(present, selections)
                settled = _settled_rounds(conn, library_id, present, packs, name, ())
            taking = [each for each in settled if each.pair.round == number and each.going is not None]
            if not taking:
                break
            gone.add(
                region
                for each in taking
                for region in ((each.going.region,) + (((each.going.pack_id, ""),) if each.whole_after else ()))
            )
        last = max((pair.round for pair in pairs), default=1)
        found.pairs = len(pairs)
        return pairs, tuple(_basis(settled, n) for n in range(2, last + 1))
    finally:
        gone.drop()


def _along(listed: list[PairListed], name: Callable[[Side], str]) -> list[PairListed]:
    """Each pair with the sides a removal of another pair takes, and what
    takes them: its folder going in another pair, a folder holding it, or
    its pack going whole with its last folder. The first removal to take
    it names it - the largest, as they run."""
    taking: dict[int, list[tuple[str, PairListed, bool]]] = defaultdict(list)
    for each in listed:
        going = each.going
        if going is None:
            continue
        taking[going.pack_id].append((going.folder, each, False))
        if each.settled.whole_after:
            taking[going.pack_id].append(("", each, True))

    def note(side: Side, of: PairListed) -> str:
        for folder, by, whole in taking[side.pack_id]:
            if by is of or not _covers((side.pack_id, folder), side.region):
                continue
            if whole:
                last = f"another pair removes {name(by.going)}, the last of its models"
                if not side.folder:
                    return f"It goes whole when {last}"
                return f"It goes with {name(replace(side, folder=''))}, which goes whole when {last}"
            if folder == side.folder:
                return f"Another pair removes it, as the copy of {name(by.pair.other(by.settled.goes))}"
            return f"It goes with {name(by.going)}, which another pair removes"
        return ""

    out = []
    for each in listed:
        first, second = (note(side, each) if each.going is not side else "" for side in each.pair.sides)
        out.append(replace(each, first_along=first, second_along=second) if first or second else each)
    return out


def _models_of(conn: sqlite3.Connection, ids: Iterable[int]) -> dict[int, int]:
    found: dict[int, int] = {}
    for chunk in _chunks(sorted(set(ids))):
        found.update(
            conn.execute(
                f"SELECT pack_id, COUNT(*) FROM models WHERE pack_id IN ({','.join('?' * len(chunk))}) "
                "GROUP BY pack_id",
                chunk,
            ).fetchall()
        )
    return found


def _outside(path: str, folders: Iterable[str]) -> bool:
    return not any(path.startswith(folder + "/") for folder in folders)


def cannot_go_whole(conn: sqlite3.Connection, pack: sqlite3.Row, going: Iterable[str]) -> tuple[str, str]:
    """A pack whose folders `going` take every model it holds: why it cannot go
    whole once they are gone, or "" - what is left of it must be only pictures,
    documents and junk - not a video nor a program, as a pack holding no model may
    hold: those would not move - and its cover not one an admin chose, which
    cannot be given (what a person did to its models passes with each folder) -
    and its pictures and documents left that no other pack holds, which move to
    the pack that stays, in words ("1 picture"), or ""."""
    folders = tuple(going)
    left = [
        row
        for row in conn.execute(
            "SELECT relative_path, size_bytes, mtime_ns, crc32, sha256, content_ext FROM pack_files WHERE pack_id = ?",
            (pack["id"],),
        )
        if _outside(row[0], folders)
    ]
    words, others = junk.what_it_holds([(row[0], row[1]) for row in left]) if left else ("", [])
    if others:
        return f"what is left of it is not only pictures and documents: {words}", ""
    if handover.chosen_cover_in(conn, pack["id"], ""):
        return handover.COVER_KEEPS, ""
    alone = alone_in_library(conn, pack, left)
    return "", junk.what_it_holds([(row[0], row[1]) for row in alone])[0] if alone else ""


def alone_in_library(conn: sqlite3.Connection, pack: sqlite3.Row, rows: Iterable[sqlite3.Row]) -> list[sqlite3.Row]:
    """The pictures and documents among a pack's index `rows` whose bytes
    no other pack of its library holds: what is lost unless it moves."""
    found = []
    for row in rows:
        if not junk.picture_or_document(row["relative_path"].rsplit("/", 1)[-1]):
            continue
        if not conn.execute(
            "SELECT 1 FROM pack_files f JOIN packs p ON p.id = f.pack_id WHERE f.sha256 = ? AND f.pack_id != ? "
            "AND p.folder_id = ? AND p.missing_since IS NULL LIMIT 1",
            (row["sha256"], pack["id"], pack["folder_id"]),
        ).fetchone():
            found.append(row)
    return found


def _settled_whole(
    conn: sqlite3.Connection,
    chosen: list[tuple[Pair, str, bool]],
    name: Callable[[Side], str],
    packs_named: dict[int, PackNamed],
    waiting: frozenset[str] = frozenset(),
) -> list[Settled]:
    """_settle with what each pack its folders may empty holds: settled
    once, then again for any such pack that cannot go whole - holding its
    last folder back may let another side go, so until nothing changes."""
    models = _models_of(
        conn, (side.pack_id for pair, _w, _c in chosen for side in (pair.first, pair.second) if side.folder)
    )
    packs = {pack_id: PackLeft(count) for pack_id, count in models.items()}
    words: dict[int, str] = {}
    settled = _settle(chosen, name, packs, waiting)
    for _round in range(5):
        refused = False
        regions: dict[int, list[str]] = defaultdict(list)
        for each in settled:
            if each.going is not None and each.going.folder:
                regions[each.going.pack_id].append(each.going.folder)
        for each in settled:
            pack_id = each.going.pack_id if each.whole_after else None
            if pack_id is None or packs[pack_id].refusal or pack_id in words:
                continue
            row = library_db.get_pack(conn, pack_id)
            refusal, left = cannot_go_whole(conn, row, regions[pack_id]) if row is not None else ("", "")
            if refusal:
                packs[pack_id] = replace(packs[pack_id], refusal=refusal)
                refused = True
            else:
                words[pack_id] = left
        if not refused:
            break
        words.clear()
        settled = _settle(chosen, name, packs, waiting)
    # A print linked to a pack that goes whole goes with its tags, or is
    # let go when several packs take them.
    linked = {pack_id: n for pack_id in words if (n := handover.linked_to(conn, pack_id))}
    return [
        replace(each, whole=_whole_said(each, words, name, packs_named, linked)) if each.whole_after else each
        for each in settled
    ]


def moves_to(alone: str, receiver: str, folder: str) -> str:
    """What moves to the pack that stays, said: "its 1 picture moves to
    “X”, in a folder “Y”"."""
    one = alone.startswith("1 ") and "," not in alone
    return f"its {alone} {'moves' if one else 'move'} to {receiver}, in a folder “{folder}”"


def _whole_said(
    each: Settled,
    words: dict[int, str],
    name: Callable[[Side], str],
    packs_named: dict[int, PackNamed],
    linked: dict[int, int],
) -> str:
    side = each.going
    pack = name(replace(side, folder=""))
    holders = [name(Side(pack_id, "", 0, 0, 0)) for pack_id in each.whole_after]
    given = holders[0] if len(holders) == 1 else ", ".join(holders[:-1]) + " and " + holders[-1]
    links = linked.get(side.pack_id, 0)
    prints = f"{links} linked print{'' if links == 1 else 's'}"
    what = f"Its tags, marks and {prints} are" if links and len(holders) == 1 else "Its tags and marks are"
    said = f"With it, {pack} goes whole: no model of it is left. {what} given to {given}"
    alone = words.get(side.pack_id, "")
    if alone:
        folder = packs_named[side.pack_id].stl_out_path.rsplit("/", 1)[-1]
        said += f", and {moves_to(alone, holders[0], folder)}"
    if links and len(holders) > 1:
        lose = "loses its" if links == 1 else "lose their"
        said += f". Its {prints} {lose} link, since a print can name only one pack"
    return said


def _chunks(ids: list[int], size: int = 500) -> Iterable[list[int]]:
    for start in range(0, len(ids), size):
        yield ids[start : start + size]


# --- the removal ---------------------------------------------------------------------


@dataclass
class Removed:
    """What a removal of pairs did, so far and in the end."""

    total: int = 0
    visited: int = 0
    folders: int = 0
    packs: int = 0
    size_bytes: int = 0
    models: int = 0
    #: (what, why) - a side that stayed.
    kept: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    finished: bool = False

    def summary(self) -> str:
        parts = []
        if self.packs:
            parts.append(f"{self.packs:,} pack{'' if self.packs == 1 else 's'}")
        if self.folders or not self.packs:
            parts.append(f"{self.folders:,} folder{'' if self.folders == 1 else 's'}")
        line = (
            f"Removed {' and '.join(parts)} another pack holds, {self.models:,} model"
            f"{'' if self.models == 1 else 's'} among their files."
        )
        if not self.finished:
            line = f"Stopped after {self.visited:,} of {self.total:,}. {line} Press {REMOVE_BUTTON} again to finish."
        if self.kept:
            line += f" {len(self.kept):,} stayed; the log says why."
        if self.failed:
            line += f" {len(self.failed):,} could not be removed; the log says why."
        return line


def give_to(conn: sqlite3.Connection, from_id: int, to_ids: list[int]) -> handover.Given:
    """A pack's tags and marks given to the pack(s) holding its files, as
    it goes (library_db/handover.py): its tags as they were put, with the
    viewers who hid one - the pack that stays holds both packs' tags then
    - and its marks on the pack. What a person did to its models passes
    to their twins (handover.to_twins), and a print linked to the pack
    itself to the one pack holding its files, or is let go with several."""
    with conn:
        return handover.pack_goes(conn, [from_id], to_ids, tags=handover.AS_PUT)


def remove_pairs(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Removed], None] | None = None,
    identical: bool = False,
) -> Removed:
    """Remove the sides the page showed going: the list made again and held
    to `fingerprint`, then each side in its order - asked again of the
    index whether the other side still holds every file of it and whether
    what a person did in it can still pass to the other, then proved on
    disk. A folder goes through copies.remove_folder; a pack gives its
    tags and marks to the other, what a person did to its models to their
    twins there (handover.to_twins), and goes as Delete pack takes one. A
    Stop is honoured between sides. `identical` takes only one of two
    packs that are the same (`identical_only`), and `fingerprint` is that
    shorter list's."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise PairsRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "removed")
        except library_folders.WriteRefused as exc:
            raise PairsRefused(str(exc)) from exc
        record = load(config.config_path, library)
        if record is None:
            raise PairsRefused("This library has not been checked for duplicates yet: press Check first.")
        if identical:
            record = identical_only(record)
        found = listing(conn, library, record)
        if found.fingerprint != fingerprint:
            raise PairsRefused("The library has changed since the page was drawn: look at the list again.")
        proves_nothing = copies.ProvesNothing(config, conn, library)
        marketing_db = load_with_override(config.config_path)
        result = Removed(total=len(found.removing))
        for listed in found.removing:
            if is_cancelled(cancel):
                return result
            _remove_one(conn, config, listed, proves_nothing, who, result, marketing_db)
            result.visited += 1
            if on_progress is not None:
                on_progress(result)
        result.finished = True
        return result
    finally:
        conn.close()


class PairsRefused(RuntimeError):
    """A removal of pairs cannot start: the sentence says why."""


def _remove_one(
    conn: sqlite3.Connection,
    config: Config,
    listed: PairListed,
    proves_nothing: copies.ProvesNothing,
    who: str,
    result: Removed,
    marketing_db,
) -> None:
    side, other = listed.going, listed.pair.other(listed.settled.goes)
    named, holder_named = listed.pack(side), listed.pack(other)
    where = f"{named.name}/{side.folder}" if side.folder else named.name
    pack, holder = library_db.get_pack(conn, side.pack_id), library_db.get_pack(conn, other.pack_id)
    if pack is None or holder is None or pack["missing_since"] is not None or holder["missing_since"] is not None:
        why = "it is no longer in the library" if pack is None else f"“{holder_named.name}” is no longer in the library"
        result.kept.append((where, why))
        logger.info("%s kept %s: %s", who, where, why)
        return
    ignore = proves_nothing.of(side.pack_id)
    # Asked again of the index as it is now: the other pack still holds
    # every file of it, and nothing a person did is in it.
    files = {
        inside: row
        for inside, row in copies.folder_files(conn, side.pack_id, side.folder).items()
        if not ignore(copies.in_pack(side.folder, inside), row["size_bytes"])
    }
    missing = copies.lacking(conn, side.pack_id, side.folder, files, other.pack_id)
    if not side.folder:
        # A whole pack is held over what is not a picture or a document.
        missing = tuple(each for each in missing if each.is_model or not junk.picture_or_document(each.path))
    # What a person did in it, asked again: it passes to the other side,
    # or keeps this one (a folder's is asked by copies.remove_folder).
    handed = handover.Handover()
    if not side.folder:
        handed = handover.to_twins(
            conn, side.pack_id, pack["stl_out_path"], "", other.pack_id, holder["stl_out_path"], other.folder
        )
    if missing:
        why = f"“{holder['display_name']}” no longer holds {len(missing):,} of its files"
    else:
        why = handed.kept
    if why:
        result.kept.append((where, why))
        logger.info("%s kept %s: %s", who, where, why)
        return
    pack_dir, holder_dir = Path(pack["stl_out_path"]), Path(holder["stl_out_path"])
    holder_said = f"“{holder['display_name']}”"
    if side.folder and listed.settled.whole_after and not _models(conn, side.pack_id) - side.models:
        _remove_with_its_pack(conn, config, listed, pack, holder, ignore, who, result)
        return
    if side.folder:
        had_cover = library_db.get_pack_cover(conn, side.pack_id) is not None
        outcome = copies.remove_folder(
            conn,
            config,
            pack_id=side.pack_id,
            pack_dir=pack_dir,
            folder=side.folder,
            holder_id=other.pack_id,
            holder_dir=holder_dir,
            holder_name=holder["display_name"],
            named=pack_deletion.what(pack),
            what=f"the folder “{side.folder}” of the pack “{pack['display_name']}” (pack {side.pack_id}, {pack_dir})",
            where=f"the pack {holder_said} (pack {other.pack_id}, {holder_dir})",
            files=len(files),
            who=who,
            ignore=ignore,
            prefer=other.folder,
            listed=f"The same files are in the pack {holder_said}.",
        )
        if outcome is None:
            result.folders += 1
            result.size_bytes += side.size_bytes
            result.models += side.models
            if had_cover and library_db.get_pack_cover(conn, side.pack_id) is None:
                copies.find_cover_again(conn, side.pack_id, pack_dir, marketing_db)
        elif outcome[0] == "kept":
            result.kept.append((where, outcome[1]))
        else:
            result.failed.append((where, outcome[1]))
        return
    # Its pictures and documents the holder lacks are proved by nothing
    # and left out of the proof; those no other pack holds move to the
    # holder before it goes.
    alone = {each.path for each in missing_beside(conn, side.pack_id, files, other.pack_id)}
    unproved = copies.prove_again(
        conn,
        side.pack_id,
        "",
        pack_dir,
        other.pack_id,
        holder_dir,
        holder["display_name"],
        lambda path, size: path in alone or ignore(path, size),
    )
    if unproved is not None:
        result.kept.append((where, unproved))
        logger.info("%s kept %s: not proved a copy of %s - %s", who, where, holder_said, unproved)
        return
    rows = conn.execute(
        "SELECT relative_path, size_bytes, mtime_ns, crc32, sha256, content_ext FROM pack_files WHERE pack_id = ?",
        (side.pack_id,),
    ).fetchall()
    beside = alone_in_library(conn, pack, [r for r in rows if r[0] in alone])
    unmoved = _move_over(conn, config, pack, holder, beside, who)
    if unmoved is not None:
        result.kept.append((where, unmoved))
        logger.info("%s kept %s: %s", who, where, unmoved)
        return

    def give_tags_and_marks() -> None:
        given = give_to(conn, side.pack_id, [other.pack_id])
        if given.tags or given.marks or given.links:
            deletions.log.info(
                "%s gave %d tag(s), %d mark(s) and %d print link(s) of %s to %s as it went",
                who,
                given.tags,
                given.marks,
                given.links,
                pack_deletion.what(pack),
                holder_said,
            )

    # What a person did to its models passes first: a delete that stops
    # part-way has taken the rows of the models whose files went. Its
    # tags and marks pass only once its folder is gone - stopped, the
    # pack keeps them, and they are on it alone.
    if handed.did:
        handover.give(conn, handed, other.pack_id)
        deletions.log.info(
            "%s gave %s of %s to %s before deleting it", who, handed.did, pack_deletion.what(pack), holder_said
        )
    models = side.models
    because = f"every one of its files is already in the pack {holder_said} (pack {other.pack_id}, {holder_dir})"
    if alone:
        because = (
            f"every one of its models is already in the pack {holder_said} (pack {other.pack_id}, {holder_dir}), "
            f"its pictures and documents no other pack held moved there"
        )
    stopped = pack_deletion.delete_pack(
        conn, config, pack, who, because=because, before_row=give_tags_and_marks,
        listed=f"The pack {holder_said} holds the same models.",
    )
    if stopped is None:
        result.packs += 1
        result.size_bytes += side.size_bytes
        result.models += models
    else:
        result.failed.append((where, stopped))


def missing_beside(
    conn: sqlite3.Connection, pack_id: int, files: dict[str, sqlite3.Row], holder_id: int
) -> tuple[copies.Lacking, ...]:
    """A whole pack's pictures and documents the holder lacks: what goes
    with it when it goes."""
    return tuple(
        each
        for each in copies.lacking(conn, pack_id, "", files, holder_id)
        if not each.is_model and junk.picture_or_document(each.path)
    )


def _unchanged_beside(conn: sqlite3.Connection, pack_id: int, pack_dir: Path, folder: str) -> str | None:
    """The files of a pack outside `folder`, on disk, as its index has
    them: None, or why not. What goes with a pack whose last folder goes
    must be what the page said - nothing put in since, nothing changed."""
    rows = copies.folder_files(conn, pack_id, "")
    originals = set(library_db.pack_original_images(conn, pack_id))
    unreadable: list[OSError] = []
    for top, dirs, names in os.walk(pack_dir, onerror=unreadable.append):
        here = Path(top).relative_to(pack_dir).as_posix()
        if here == folder:
            dirs[:] = []
            continue
        for name in names:
            inside = f"{here}/{name}" if here != "." else name
            if not content_index.is_indexed_content(inside, originals):
                continue
            row = rows.get(inside)
            if row is None:
                return "it holds a file put in since it was indexed"
            try:
                found = os.lstat(Path(top) / name)
            except OSError:
                return "a file in it could not be looked at"
            if not library_db.as_indexed(found, row["size_bytes"], row["mtime_ns"]):
                return "a file in it changed since it was indexed"
    if unreadable:
        return "part of it could not be read"
    return None


def _remove_with_its_pack(
    conn: sqlite3.Connection,
    config: Config,
    listed: PairListed,
    pack: sqlite3.Row,
    holder: sqlite3.Row,
    ignore: Callable[[str, int], bool],
    who: str,
    result: Removed,
) -> None:
    """The folder holding the last of a pack's models, its other folders
    gone before it: the pack goes whole. The folder proved a copy of its
    holder on disk; what is left of the pack only pictures, documents
    and junk, as the index and the disk both say, and nothing a person
    did lost that cannot be given; then its tags and marks given to
    every pack that held one of its folders, what a person did to the
    folder's models to their twins in its holder, and the pack deleted
    as Delete pack does."""
    side = listed.going
    named = listed.pack(side)
    where = f"{named.name}/{side.folder}"
    pack_dir, holder_dir = Path(pack["stl_out_path"]), Path(holder["stl_out_path"])
    refusal, left = cannot_go_whole(conn, pack, (side.folder,))
    why = f"it would leave “{pack['display_name']}” with no model, and {refusal}" if refusal else ""
    other = listed.pair.other(listed.settled.goes)
    handed = handover.to_twins(
        conn, side.pack_id, pack_dir, side.folder, holder["id"], holder_dir, other.folder if other else ""
    )
    why = why or handed.kept
    if not why:
        why = copies.prove_again(
            conn, side.pack_id, side.folder, pack_dir / side.folder, holder["id"], holder_dir,
            holder["display_name"], ignore,
        ) or _unchanged_beside(conn, side.pack_id, pack_dir, side.folder) or ""
    if why:
        result.kept.append((where, why))
        logger.info("%s kept %s: %s", who, where, why)
        return
    holders = [h for h in (library_db.get_pack(conn, pack_id) for pack_id in listed.settled.whole_after) if h]
    if not holders:
        result.kept.append((where, "no pack holding its folders is still in the library"))
        return
    left_rows = [
        row
        for row in conn.execute(
            "SELECT relative_path, size_bytes, mtime_ns, crc32, sha256, content_ext FROM pack_files WHERE pack_id = ?",
            (side.pack_id,),
        )
        if _outside(row[0], (side.folder,))
    ]
    unmoved = _move_over(conn, config, pack, holders[0], alone_in_library(conn, pack, left_rows), who)
    if unmoved is not None:
        result.kept.append((where, unmoved))
        logger.info("%s kept %s: %s", who, where, unmoved)
        return
    names = ", ".join(f"“{each['display_name']}” (pack {each['id']})" for each in holders)

    def give_tags_and_marks() -> None:
        given = give_to(conn, side.pack_id, [each["id"] for each in holders])
        if given.tags or given.marks or given.links or given.links_let_go:
            deletions.log.info(
                "%s gave %d tag(s), %d mark(s) and %d print link(s) of %s to %s as it went%s",
                who, given.tags, given.marks, given.links, pack_deletion.what(pack), names,
                f"; {given.links_let_go} print link(s) to it let go, a print naming one pack"
                if given.links_let_go else "",
            )

    # Tags and marks once its folder is gone, as _remove_one gives them.
    if handed.did:
        handover.give(conn, handed, holder["id"])
        deletions.log.info(
            "%s gave %s of the folder “%s” of %s to “%s” (pack %d) before deleting it",
            who, handed.did, side.folder, pack_deletion.what(pack), holder["display_name"], holder["id"],
        )
    stopped = pack_deletion.delete_pack(
        conn,
        config,
        pack,
        who,
        because=(
            f"its last models, the folder “{side.folder}”, are already in the pack “{holder['display_name']}” "
            f"(pack {holder['id']}, {holder_dir}), and the rest of its models went to {names} before it"
            + (f"; its {left} no other pack held moved to “{holders[0]['display_name']}”" if left else "")
        ),
        before_row=give_tags_and_marks,
        listed=f"Other packs hold the same models: {', '.join(f'“{each['display_name']}”' for each in holders)}.",
    )
    if stopped is None:
        result.packs += 1
        result.folders += 1
        result.size_bytes += side.size_bytes
        result.models += side.models
    else:
        result.failed.append((where, stopped))


def _free_path(root: Path, relative: str) -> str:
    """`relative` under `root`, or the first free name beside it: a
    number after its stem, as compaction names one (`promo 2.jpg`)."""
    if not os.path.lexists(root / relative):
        return relative
    folder, _, name = relative.rpartition("/")
    stem, dot, suffix = name.rpartition(".") if "." in name.lstrip(".") else (name, "", "")
    number = 2
    while True:
        candidate = f"{stem} {number}{dot}{suffix}"
        joined = f"{folder}/{candidate}" if folder else candidate
        if not os.path.lexists(root / joined):
            return joined
        number += 1


def _move_over(
    conn: sqlite3.Connection,
    config: Config,
    pack: sqlite3.Row,
    receiver: sqlite3.Row,
    rows: list[sqlite3.Row],
    who: str,
) -> str | None:
    """A pack's pictures and documents no other pack holds, moved into the
    pack that stays before it goes: into a folder of that pack named after
    this one - one already there takes them - each keeping its path inside
    the pack, a name already taken given a number. Their rows move with
    them, so nothing is read again. None once they are there; otherwise
    why not, with what moved put back."""
    if not rows:
        return None
    source, target = Path(pack["stl_out_path"]), Path(receiver["stl_out_path"])
    folder = source.name
    if os.path.lexists(target / folder) and not (target / folder).is_dir():
        folder = _free_path(target, folder)
    made: list[tuple[Path, Path]] = []
    moved: list[tuple[sqlite3.Row, str]] = []
    changes: list[change_list.Making] = []
    #: The folders this made, the deepest last.
    created: list[Path] = []
    try:
        for row in rows:
            relative = _free_path(target, f"{folder}/{row['relative_path']}")
            destination = target / relative
            missing = []
            parent = destination.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            library_permissions.make_dirs(destination.parent)
            created.extend(reversed(missing))
            moving = source / row["relative_path"]
            why = f"The pack “{pack['display_name']}” is deleted, and no other pack holds this file."
            changes.append(
                change_list.begin(change_list.MOVED, change_list.FILE, moving, became=destination, why=why)
            )
            library_moves.move(moving, destination, config.config_path)
            made.append((moving, destination))
            moved.append((row, relative))
    except OSError as exc:
        for change in changes:
            change.dropped()
        for back, there in reversed(made):
            try:
                library_moves.move(there, back, config.config_path)
            except OSError:
                logger.exception("could not put %s back as %s", there, back)
        for each in reversed(created):
            library_moves.prune_if_empty(each)
        return f"its pictures and documents could not be moved to “{receiver['display_name']}”: {exc}"
    for change in changes:
        change.done()
    files = []
    for row, relative in moved:
        found = os.lstat(target / relative)
        files.append(
            library_db.IndexedFile(
                relative, found.st_size, found.st_mtime_ns, row["crc32"], bytes(row["sha256"]), row["content_ext"]
            )
        )
    library_db.write_pack_files(conn, receiver["id"], files)
    library_db.forget_pack_files(conn, pack["id"], [row["relative_path"] for row, _relative in moved])
    deletions.log.info(
        "%s moved %d picture(s) and document(s) no other pack held from %s to “%s” (pack %d), folder “%s”, "
        "before deleting it",
        who,
        len(moved),
        pack_deletion.what(pack),
        receiver["display_name"],
        receiver["id"],
        folder,
    )
    return None
