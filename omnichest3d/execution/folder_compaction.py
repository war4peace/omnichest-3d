"""Folders one level too deep, compacted. The page is called Redundant path length: a chain of moves
takes a folder up more than one level.

A download manager may extract an archive into the right folder and still add a level: a picture - a
Telegram download's `photo_2021-10-06_13-33-16.jpg` - beside one subfolder repeating the path
(`Miniatures and Terrain_Ravenfell Miniatures_#02 Ravenfell Miniatures...`). In one library, 6,806
models sat past the 259 characters a Windows program can use unless it is built for more.

**The rule.** A folder that holds exactly one subfolder, and beside it only pictures (PICTURE_EXTS)
or nothing at all: everything in the subfolder moves up beside them, and the emptied subfolder is
removed. In one library, 538 folders held one subfolder and no file. A folder holding nothing, or
nothing but what a Mac leaves behind, is not counted either: the database never sees one, and a
library may have folders whose real files never arrived and only their `._` forks did. Deepest
folders first, and a folder is looked at again after its move, so a chain of such folders ends in
the top one. The tool's own `_img_` previews and what a Mac leaves behind are not counted, and move
with the rest. Nothing is compacted in a DAZ Studio or Poser figure's content (FIGURE_EXTS): at or
below the folder that holds its `data` or `Runtime` folder. Those programs find a figure's files by
fixed paths below them, and give every folder of the content an icon - `Merade.png` beside `Merade/`
- which is exactly the shape the rule takes.

**A name the folder already holds**, compared ignoring letter case as
Windows sees the share:

- the same bytes: the copy in the subfolder is deleted, and the folder keeps its own. One of the two
  is deleted without asking. Deleting the one that would move rather than the one already in place
  ends the same, and means the folder is never without its picture part way through a move, and no
  cover has to follow it;
- a different picture: the one coming up is called `<name>_large` or `<name>_small`, larger by width
  x height and by bytes when both are the same size, and numbered, `1_large_2.jpg`, when that name
  is taken too;
- two `_img_` folders, or two `__MACOSX` folders: they become one;
- what a Mac leaves behind, in both: the subfolder's is deleted, once its content says it is that
  (macos_metadata.confirmed), since nothing needs it;
- anything else - a folder and a file, two pictures the same in size and
  bytes but not the same, a name in both previews folders - leaves the
  folder as it is, and says why.

**The list comes first, from the database, by a look** (look_for_compactions()): every model and
every indexed file, a pack at a time, about five and a half seconds at a library of 1.2 million
files - too long for a page to pay on every open, so a job in the import's slot works it out and
keeps it as the library's record, `compaction/<library id>.json`, and the page draws from that, as
the Junk page does. It reads nothing from the share - the pixels of 176 clashing pictures took 72
seconds over NFS
- so a different picture is listed as coming up with `_large` or `_small`, and the run, which reads
both, decides which. **The run does only what the list showed** (compact()): it refuses to start
when the record's list is not the one the page showed (Listing.fingerprint, which the look's moment
is part of), and the moves it makes leave the record. Each folder is looked at again on the share
before anything in it moves, and is left as it is when it no longer matches. The moves are made on
the share first, then every row that names a path below the subfolder is rewritten in one
transaction (library_db.move_up_in_pack), so a model keeps its id and with it its thumbnail, marks,
printed state, orientation and print links, and the content index is not read again; rows the
transaction refuses put the files back. Only then are the copies deleted, and what a share that
keeps one path on two disks still shows in the subfolder swept (deletions.remove_left_behind).
"""

from __future__ import annotations

import filecmp
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace
from itertools import groupby
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, change_list, deletions, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import look_records
from omnichest3d.macos_metadata import MACOS_METADATA_DIR, confirmed, is_macos_metadata_name
from omnichest3d.paths import pack_folder_within_library

logger = logging.getLogger(__name__)

#: The import slot's job that compacts them, and the one that looks for them.
COMPACT_ACTION = "folders_compacting"
COMPACT_LOOK_ACTION = "folders_compaction_looking"

#: What counts as a picture: the six a cover can be, and the other
#: picture files one library held beside a single subfolder - `.jfif`, a
#: JPEG by another name (60 folders), `.tga` (2), `.psd` (1)
#: - and TIFF.
PICTURE_EXTS = frozenset({"jpg", "jpeg", "png", "webp", "gif", "bmp", "jfif", "tga", "psd", "tif", "tiff"})

#: A pack holding one of these holds a DAZ Studio or Poser figure, and a
#: folder holding one of FIGURE_FOLDERS is the root of its content.
FIGURE_EXTS = (".duf", ".dsf", ".pz2", ".cr2")
FIGURE_FOLDERS = frozenset({"runtime", "data"})

#: A picture named `photo_<date>_<time>.jpg`, as Telegram and other
#: sources name a download's: with a subfolder repeating its folder's
#: name, the mark of JDownloader's extra level.
_TELEGRAM = re.compile(r"photo_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.jpe?g", re.IGNORECASE)

#: Folders that, met in both places, become one.
MERGED_FOLDERS = frozenset({IMG_FOLDER_NAME, MACOS_METADATA_DIR})

IDENTICAL = "identical"
RENAMED = "renamed"
MERGED = "merged"

_FIGURE_WHY = "it is inside a DAZ Studio or Poser figure's content, whose files are found by their paths"


def is_picture(name: str) -> bool:
    return PurePosixPath(name).suffix[1:].lower() in PICTURE_EXTS


def _counted(name: str) -> bool:
    """Whether a name counts towards the rule: not the tool's `_img_`
    previews, not what a Mac leaves behind."""
    return name != IMG_FOLDER_NAME and not is_macos_metadata_name(name)


def _plain(name: str) -> str:
    return re.sub(r"[\s_]+", " ", name).strip().casefold()


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def picture_pixels(path: Path) -> int | None:
    """Width x height from the picture's header, or None when it cannot
    be read - then its bytes decide."""
    from PIL import Image

    try:
        with Image.open(path) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 - any picture that cannot be read is decided by its bytes
        return None
    return width * height


def name_for_the_one_coming_up(name: str, larger: bool, taken: set[str]) -> str:
    """`1.jpg` as `1_large.jpg` or `1_small.jpg`, numbered from 2 when
    that is taken too (`taken` is casefolded, and the new name joins it)."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, dot, ext = name, "", ""
    word = "large" if larger else "small"
    candidate, number = f"{stem}_{word}{dot}{ext}", 2
    while candidate.casefold() in taken:
        candidate, number = f"{stem}_{word}_{number}{dot}{ext}", number + 1
    taken.add(candidate.casefold())
    return candidate


@dataclass(frozen=True)
class Clash:
    """A name in the subfolder that the folder already holds."""

    #: In the subfolder, and the folder's own.
    name: str
    own: str
    #: IDENTICAL, RENAMED or MERGED; "" when it leaves the folder as it is.
    outcome: str
    #: RENAMED: what it comes up as, and whether it was the larger. The
    #: list has not read the pictures, and says only that it is renamed.
    new_name: str = ""
    larger: bool = False
    listed: bool = False
    #: "" when it was decided, or why the folder is left as it is.
    why: str = ""
    #: Where the name is inside the pack as the share holds it now, when
    #: that is not in the subfolder: a move made before this one brought
    #: it up, perhaps under a new name. "" otherwise.
    present: str = ""

    def describe(self) -> str:
        if self.outcome == IDENTICAL:
            return f"the same picture as “{self.own}”: the copy in the subfolder is deleted"
        if self.outcome == RENAMED and self.listed:
            return (
                f"a different picture from “{self.own}”: it comes up with _large or _small added to its name, "
                "whichever it is"
            )
        if self.outcome == RENAMED:
            return (
                f"a {'larger' if self.larger else 'smaller'} picture than “{self.own}”: "
                f"it comes up as “{self.new_name}”"
            )
        if self.outcome == MERGED:
            return "the two previews folders become one"
        return self.why


@dataclass(frozen=True)
class Move:
    """One folder's subfolder, moved up into it."""

    pack_id: int
    #: The pack's folder inside the library, `Fantasy/Opal Miniatures`.
    pack: str
    #: The folder inside the pack, "" for the pack's own folder.
    folder: str
    subfolder: str
    pictures: int
    #: Its second or later move: the subfolder held one folder.
    again: bool
    #: The subfolder repeats the folder's name, or a picture is named
    #: `photo_<date>_<time>.jpg`: JDownloader's extra level.
    repeats: bool
    #: Model files below the subfolder: what this move carries up.
    models: int
    #: Of them, the ones no earlier move carried: a folder's parent can
    #: move them again, and a total counts them once.
    first_moved: int = 0
    clashes: tuple[Clash, ...] = ()
    #: Why it is left as it is, or "" when it is made.
    kept: str = ""
    #: The subfolder inside the pack as the share holds it before any
    #: move, when that is not subfolder_path: the move is a folder's
    #: second. "" otherwise.
    present: str = ""
    #: What the move carries up, by the rows: everything below the
    #: subfolder, less a copy deleted rather than moved. None in a record
    #: of an old version, and on a move left as it is.
    size_bytes: int | None = None
    #: What the rows place in the subfolder, and in the folder beside it:
    #: what tells a move a run began and was cut off in (_behind).
    items: tuple[str, ...] = field(default=(), repr=False)
    own: tuple[str, ...] = field(default=(), repr=False)

    @property
    def where(self) -> str:
        return self.folder or "the pack's own folder"

    @property
    def now(self) -> str:
        """The subfolder inside the pack as the share holds it now."""
        return self.present or self.subfolder_path

    @property
    def subfolder_path(self) -> str:
        return _join(self.folder, self.subfolder)


@dataclass(frozen=True)
class Shown:
    """A move as the page lists it: where the subfolder is now, and the
    folder its files are in once every listed move is made, both inside
    the pack, "" for the pack's own folder."""

    move: Move
    now: str
    after: str


@dataclass(frozen=True)
class Listing:
    library_id: int
    #: In the order they are made: pack by pack, deepest first.
    moves: tuple[Move, ...]
    #: When the look that found them ran: part of what the run is held to.
    looked_at: str = ""

    @property
    def to_move(self) -> list[Move]:
        return [m for m in self.moves if not m.kept]

    @property
    def kept(self) -> list[Move]:
        """The moves left as they are, each subfolder once: a folder's
        second move can name the subfolder that the level below it left
        as it is - two DAZ figures' content in one library, seen once
        their paths were listed."""
        seen: set[tuple[int, str]] = set()
        kept = []
        for m in self.moves:
            if m.kept and (m.pack_id, m.now) not in seen:
                seen.add((m.pack_id, m.now))
                kept.append(m)
        return kept

    @property
    def folders(self) -> int:
        return len({(m.pack_id, m.folder) for m in self.to_move})

    @property
    def packs(self) -> int:
        return len({m.pack_id for m in self.to_move})

    @property
    def models(self) -> int:
        """Models moved, each once."""
        return sum(m.first_moved for m in self.to_move)

    @property
    def shown(self) -> list[Shown]:
        """The moves to make, each with the folder its files end in: a
        later move can move the folder they went into, or one above it,
        up again - 1,235 of the 8,470 moves one library's look found.
        The moves are in the order they are made, so each later one is
        applied to the path as the moves before it left it."""
        moves = self.to_move
        shown = []
        for index, move in enumerate(moves):
            after = move.folder
            for later in moves[index + 1 :]:
                if later.pack_id != move.pack_id:
                    break
                inner = later.subfolder_path
                if after == inner:
                    after = later.folder
                elif after.startswith(inner + "/"):
                    after = _join(later.folder, after[len(inner) + 1 :])
            shown.append(Shown(move, move.now, after))
        return shown

    @property
    def clashes(self) -> list[tuple[Move, Clash]]:
        return [(m, c) for m in self.moves for c in m.clashes]

    @property
    def fingerprint(self) -> str:
        """What the run is held to: the moves the page showed, in order,
        and the look they came from."""
        lines = [f"{m.pack_id}\0{m.folder}\0{m.subfolder}" for m in self.to_move]
        return look_records.fingerprint(self.looked_at, lines)


# --- the list, from the database ------------------------------------------------------


@dataclass(slots=True)
class _File:
    size: int
    model: bool
    #: Its path inside the pack as the share holds it now: what a clash
    #: is decided by, and listed at.
    rel: str | None = None
    sha256: bytes | None = None


class _Folder:
    __slots__ = ("files", "origin", "subs")

    def __init__(self, origin: str = "") -> None:
        self.files: dict[str, _File] = {}
        self.subs: dict[str, _Folder] = {}
        #: Where the share holds it inside the pack, before any move.
        self.origin = origin

    def holds_figure_content(self) -> bool:
        return any(name.casefold() in FIGURE_FOLDERS for name in self.subs)

    def single_subfolder(self) -> str | None:
        """The subfolder the rule moves up, or None when the folder is
        not one the rule takes."""
        subs = [name for name in self.subs if _counted(name)]
        files = [name for name in self.files if _counted(name)]
        if len(subs) == 1 and all(is_picture(name) for name in files):
            return subs[0]
        return None

    def models(self) -> Iterator[_File]:
        yield from (f for f in self.files.values() if f.model)
        for sub in self.subs.values():
            yield from sub.models()

    def size(self) -> int:
        return sum(f.size or 0 for f in self.files.values()) + sum(sub.size() for sub in self.subs.values())


def compactions(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> Listing:
    """Every move the rule makes in `library`'s packs, in the order it
    makes them, from what the database knows: the model files and every
    file the content index has read, a pack at a time - the whole of a
    large library at once held half a gigabyte. A pack marked gone is
    left out. What a look keeps (look_for_compactions)."""
    packs = _packs_in(conn, library)
    return Listing(library.id, tuple(m for pack_id, pack in packs for m in _moves_in(conn, library, pack_id, pack)))


def _packs_in(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> list[tuple[int, str]]:
    """The library's packs, (id, folder inside the library), in the order
    the list takes them."""
    packs: dict[int, str] = {}
    for row in conn.execute(
        "SELECT id, stl_out_path, display_name FROM packs WHERE folder_id = ? AND missing_since IS NULL", (library.id,)
    ):
        try:
            packs[row["id"]] = PurePosixPath(row["stl_out_path"]).relative_to(library.path.as_posix()).as_posix()
        except ValueError:
            continue  # not inside its library: no writer touches it
    return [(pack_id, packs[pack_id]) for pack_id in sorted(packs, key=lambda i: (packs[i].casefold(), i))]


def _moves_in(conn: sqlite3.Connection, library: library_folders.LibraryFolder, pack_id: int, pack: str) -> list[Move]:
    moves: list[Move] = []
    tree, figure = _tree(conn, pack_id)
    _plan(
        tree, "", PurePosixPath(pack).name, pack_id, pack, library.path / pack, figure, moves, set(), in_figure=False
    )
    return moves


# --- the look, and its record ----------------------------------


@dataclass(frozen=True)
class Record:
    """What the last look found in a library: its moves, as the page
    lists them and the run makes them."""

    folder_id: int
    library_path: str
    looked_at: str
    moves: tuple[Move, ...]


def save(config_path: Path, record: Record) -> None:
    look_records.save(
        config_path,
        look_records.COMPACTION,
        folder_id=record.folder_id,
        library_path=record.library_path,
        looked_at=record.looked_at,
        body={"moves": [asdict(m) for m in record.moves]},
    )


def _move_of(doc: dict) -> Move:
    return Move(
        **{
            **doc,
            "clashes": tuple(Clash(**c) for c in doc["clashes"]),
            "items": tuple(doc["items"]),
            "own": tuple(doc["own"]),
        }
    )


def load(config_path: Path, library: library_folders.LibraryFolder) -> Record | None:
    """The last look's record, or None - none taken, or taken of a path
    the library no longer has (look_records.load)."""

    def decode(looked_at: str, doc: dict) -> Record:
        return Record(
            folder_id=library.id,
            library_path=str(library.path),
            looked_at=looked_at,
            moves=tuple(_move_of(m) for m in doc["moves"]),
        )

    return look_records.load(config_path, look_records.COMPACTION, library, decode)


def forget(config_path: Path, folder_id: int) -> None:
    look_records.forget(config_path, look_records.COMPACTION, folder_id)


def listing_of(record: Record) -> Listing:
    """The list a record holds: what the page shows."""
    return Listing(record.folder_id, record.moves, record.looked_at)


@dataclass
class Looked:
    """What a look did, so far and in the end."""

    #: Packs to look at, and looked at.
    total: int = 0
    visited: int = 0
    listing: Listing | None = None
    finished: bool = False

    def summary(self) -> str:
        if not self.finished or self.listing is None:
            return f"Stopped after {self.visited:,} of {self.total:,} packs; nothing was kept. Press Refresh to finish."
        found = self.listing
        if not found.to_move:
            line = "Found no folder to compact."
        else:
            line = (
                f"Found {found.folders:,} folder{'' if found.folders == 1 else 's'} to compact in "
                f"{found.packs:,} pack{'' if found.packs == 1 else 's'}, with {found.models:,} "
                f"model{'' if found.models == 1 else 's'} below {'it' if found.folders == 1 else 'them'}."
            )
        kept = len(found.kept)
        if kept:
            left = "is left as it is" if kept == 1 else "are left as they are"
            line += f" {kept:,} {left}: the log says why."
        return line


def look_for_compactions(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Looked], None] | None = None,
) -> Looked:
    """Work out the list a pack at a time, from the database, and keep it
    as the library's record. A stopped look keeps nothing: the record
    before it stays."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise CompactionRefused("There is no such library.")
        packs = _packs_in(conn, library)
        result = Looked(total=len(packs))
        moves: list[Move] = []
        for pack_id, pack in packs:
            if is_cancelled(cancel):
                return result
            moves.extend(_moves_in(conn, library, pack_id, pack))
            result.visited += 1
            if on_progress is not None and (result.visited % 100 == 0 or result.visited == result.total):
                on_progress(result)
        record = Record(library.id, str(library.path), look_records.stamp(), tuple(moves))
        save(config.config_path, record)
        result.listing = listing_of(record)
        # The step says how many are left as they are; the log names each,
        # with why.
        for m in result.listing.kept:
            logger.info("looking for compactions: %s/%s is left as it is: %s", m.pack, m.now, m.kept)
        result.finished = True
        return result
    finally:
        conn.close()


def _tree(conn: sqlite3.Connection, pack_id: int) -> tuple[_Folder, bool]:
    """One pack's folders, as its rows have them, and whether it holds a
    figure."""
    root, figure = _Folder(), False

    def add(relative_path: str, size: int, model: bool, sha256: bytes | None = None) -> None:
        nonlocal figure
        node = root
        *folders, name = relative_path.split("/")
        for part in folders:
            child = node.subs.get(part)
            if child is None:
                child = node.subs[part] = _Folder(_join(node.origin, part))
            node = child
        known = node.files.get(name)
        if known is None:
            node.files[name] = _File(size, model, relative_path, sha256 if is_picture(name) else None)
        else:
            known.model = known.model or model
        figure = figure or relative_path.lower().endswith(FIGURE_EXTS)

    for relative_path, size, sha256 in conn.execute(
        "SELECT relative_path, size_bytes, sha256 FROM pack_files WHERE pack_id = ?", (pack_id,)
    ):
        add(relative_path, size, False, sha256)
    for relative_path, size in conn.execute(
        "SELECT relative_path, size_bytes FROM models WHERE pack_id = ?", (pack_id,)
    ):
        add(relative_path, size, True)
    return root, figure


def _plan(
    node: _Folder,
    path: str,
    name: str,
    pack_id: int,
    pack: str,
    pack_dir: Path,
    figure: bool,
    moves: list[Move],
    moved: set[int],
    *,
    in_figure: bool,
) -> None:
    # A figure's content root and everything below it: looked at before
    # anything below has moved.
    in_figure = in_figure or (figure and node.holds_figure_content())
    # Sorted, so that the page and the run make the list in one order.
    for child, sub in sorted(node.subs.items()):
        _plan(sub, _join(path, child), child, pack_id, pack, pack_dir, figure, moves, moved, in_figure=in_figure)
    again = False
    while (subfolder := node.single_subfolder()) is not None:
        sub = node.subs[subfolder]
        pictures = [n for n in node.files if _counted(n)]
        models = [id(f) for f in sub.models()]
        move = Move(
            pack_id=pack_id,
            pack=pack,
            folder=path,
            subfolder=subfolder,
            pictures=len(pictures),
            again=again,
            repeats=_plain(name) in _plain(subfolder) or any(_TELEGRAM.fullmatch(p) for p in pictures),
            models=len(models),
            first_moved=sum(1 for m in models if m not in moved),
            items=tuple(sorted({*sub.files, *sub.subs})),
            own=tuple(sorted({*node.files, *node.subs} - {subfolder})),
            present="" if sub.origin == _join(path, subfolder) else sub.origin,
        )
        # Nor is a content root ever dissolved into the folder above it.
        if in_figure or (figure and sub.holds_figure_content()):
            moves.append(replace(move, kept=_FIGURE_WHY))
            return
        clashes = [_placed(clash, sub) for clash in _clashes(node, sub, subfolder, pack_dir)]
        why = next((c.why for c in clashes if not c.outcome), "")
        deleted = sum(sub.files[c.name].size or 0 for c in clashes if c.outcome == IDENTICAL)
        moves.append(
            replace(move, clashes=tuple(clashes), kept=why, size_bytes=None if why else sub.size() - deleted)
        )
        if why:
            return
        _move_in_tree(node, sub, subfolder, clashes)
        moved.update(models)
        again = True


def _clashes(node: _Folder, sub: _Folder, subfolder: str, pack_dir: Path) -> list[Clash]:
    """What each name the folder already holds comes to. Pictures are not
    read: a different one is decided by its bytes here, for the names
    that follow it, and by its pixels when it moves."""
    own = {n.casefold(): n for n in (*node.files, *node.subs) if n != subfolder}
    taken = set(own) | {n.casefold() for n in (*sub.files, *sub.subs)}
    clashes = []
    for name in (*sub.files, *sub.subs):
        mine = own.get(name.casefold())
        if mine is None:
            continue
        if name == IMG_FOLDER_NAME and mine == IMG_FOLDER_NAME and name in sub.subs and mine in node.subs:
            inner = {n.casefold() for n in (*node.subs[mine].files, *node.subs[mine].subs)}
            both = [n for n in (*sub.subs[name].files, *sub.subs[name].subs) if n.casefold() in inner]
            clashes.append(
                Clash(name, mine, "", why=f"both previews folders hold “{both[0]}”")
                if both
                else Clash(name, mine, MERGED)
            )
        elif name in sub.files and mine in node.files and is_picture(name) and is_picture(mine):
            ours, theirs = node.files[mine], sub.files[name]
            if _same_in_db(ours, theirs, pack_dir):
                clashes.append(Clash(name, mine, IDENTICAL))
            else:
                # Bytes stand in for the pixels here, a tie for larger;
                # the run reads both pictures and decides.
                larger = theirs.size >= ours.size
                new_name = name_for_the_one_coming_up(name, larger, taken)
                clashes.append(Clash(name, mine, RENAMED, new_name=new_name, larger=larger, listed=True))
        else:
            clashes.append(Clash(name, mine, "", why=f"“{name}” is in both the folder and its subfolder"))
    return clashes


def _placed(clash: Clash, sub: _Folder) -> Clash:
    """The clash, with where its name is on the share now when that is
    not in the subfolder (Clash.present)."""
    item = sub.files.get(clash.name)
    now = item.rel if item is not None else sub.subs[clash.name].origin
    return clash if not now or now == _join(sub.origin, clash.name) else replace(clash, present=now)


def _same_in_db(ours: _File, theirs: _File, pack_dir: Path) -> bool:
    if ours.size != theirs.size:
        return False
    if ours.sha256 is not None and theirs.sha256 is not None:
        return ours.sha256 == theirs.sha256
    # A pack the content index has not finished: the share says.
    try:
        return filecmp.cmp(pack_dir / ours.rel, pack_dir / theirs.rel, shallow=False)
    except OSError:
        return False


def _picture_clash(
    name: str,
    mine: str,
    taken: set[str],
    *,
    same: bool,
    ours: tuple[int | None, int],
    theirs: tuple[int | None, int],
) -> Clash:
    """Two pictures under one name: the same, or which is larger - by
    pixels when both can be read and differ, else by bytes."""
    if same:
        return Clash(name, mine, IDENTICAL)
    (our_pixels, our_size), (their_pixels, their_size) = ours, theirs
    if our_pixels is not None and their_pixels is not None and our_pixels != their_pixels:
        larger = their_pixels > our_pixels
    elif our_size != their_size:
        larger = their_size > our_size
    else:
        return Clash(name, mine, "", why=f"“{name}” is a different picture the same size as the folder's own")
    return Clash(name, mine, RENAMED, new_name=name_for_the_one_coming_up(name, larger, taken), larger=larger)


def _move_in_tree(node: _Folder, sub: _Folder, subfolder: str, clashes: list[Clash]) -> None:
    for clash in clashes:
        if clash.outcome == IDENTICAL:
            del sub.files[clash.name]
        elif clash.outcome == RENAMED:
            sub.files[clash.new_name] = sub.files.pop(clash.name)
        elif clash.outcome == MERGED:
            mine, theirs = node.subs[clash.own], sub.subs.pop(clash.name)
            mine.files.update(theirs.files)
            mine.subs.update(theirs.subs)
    del node.subs[subfolder]
    node.files.update(sub.files)
    node.subs.update(sub.subs)


# --- the run ---------------------------------------------------------------------------


class CompactionRefused(RuntimeError):
    """The run cannot start: the sentence says why."""


@dataclass
class Compacted:
    """What a run did, so far and in the end."""

    #: Moves to make, and looked at.
    total: int = 0
    visited: int = 0
    moved: int = 0
    folders: set[tuple[int, str]] = field(default_factory=set)
    packs: set[int] = field(default_factory=set)
    models: int = 0
    #: `pack/path` of each copy deleted, and each picture that came up
    #: under a new name, with it.
    deleted: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    #: Files a Mac left in a subfolder whose folder held its own.
    mac_leftovers: int = 0
    #: `pack/folder` and why, for each move left as it is.
    kept: list[tuple[str, str]] = field(default_factory=list)
    #: What the share still showed in a subfolder afterwards and is not the
    #: same as what moved up: kept, `pack/path`.
    left_behind: list[str] = field(default_factory=list)
    #: `pack/path` and why, for each copy or Mac leftover in a subfolder
    #: whose folder holds its own, which the share would not delete:
    #: kept.
    not_deleted: list[tuple[str, str]] = field(default_factory=list)
    #: `pack/folder` of each move the share had made in part already - a
    #: run cut off between its renames and its rows - finished, and its
    #: pack read again.
    finished_late: list[str] = field(default_factory=list)
    #: Of them, `pack/folder` and why, each whose pack could not be read.
    not_read_again: list[tuple[str, str]] = field(default_factory=list)
    finished: bool = False
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        folders, packs = len(self.folders), len(self.packs)
        lines = [
            f"Compacted {folders:,} folder{'' if folders == 1 else 's'} in {packs:,} pack{'' if packs == 1 else 's'}, "
            f"moving {self.models:,} model{'' if self.models == 1 else 's'} up."
            if folders
            else "Nothing was compacted."
        ]
        if self.finished_late:
            n = len(self.finished_late)
            lines.append(
                f"{n:,} folder{' had' if n == 1 else 's had'} been moved up in part before this run, by one cut off "
                f"half-way or by hand: the rest moved up, and {'its pack was' if n == 1 else 'their packs were'} "
                "read again."
            )
        if self.not_read_again:
            n = len(self.not_read_again)
            lines.append(
                f"{n:,} of them could not be read again, and the next reading of the library brings "
                f"{'its rows' if n == 1 else 'their rows'} in line: "
                + "; ".join(f"{where}: {why}" for where, why in self.not_read_again[:20])
                + "."
            )
        if self.deleted:
            n = len(self.deleted)
            lines.append(
                f"Deleted {n:,} picture{'' if n == 1 else 's'} the same as the one already in the folder above."
            )
        if self.mac_leftovers:
            n = self.mac_leftovers
            lines.append(
                f"Deleted {n:,} file{'' if n == 1 else 's'} a Mac left behind in a subfolder whose folder held "
                f"{'its' if n == 1 else 'their'} own."
            )
        if self.renamed:
            n = len(self.renamed)
            lines.append(
                f"{n:,} picture{'' if n == 1 else 's'} came up under a new name, ending in _large or _small: "
                + ", ".join(f"{new}" for _old, new in self.renamed[:20])
                + (f" and {n - 20:,} more" if n > 20 else "")
                + "."
            )
        if self.kept:
            n = len(self.kept)
            lines.append(
                f"Left {n:,} folder{'' if n == 1 else 's'} as {'it was' if n == 1 else 'they were'}: "
                + "; ".join(f"{where}: {why}" for where, why in self.kept[:20])
                + (f"; and {n - 20:,} more, each in the log" if n > 20 else "")
                + "."
            )
        if self.not_deleted:
            n = len(self.not_deleted)
            lines.append(
                f"Kept {n:,} file{'' if n == 1 else 's'} the folder above already holds, which the share would not "
                "delete: "
                + "; ".join(f"{where}: {why}" for where, why in self.not_deleted[:20])
                + (f"; and {n - 20:,} more, each in the log" if n > 20 else "")
                + "."
            )
        if self.left_behind:
            n = len(self.left_behind)
            lines.append(
                f"The share still showed {n:,} file{'' if n == 1 else 's'} in a subfolder afterward, not the same "
                "as what moved up, and kept "
                + ("it" if n == 1 else "them")
                + ": "
                + ", ".join(self.left_behind[:20])
                + (f" and {n - 20:,} more" if n > 20 else "")
                + "."
            )
        if not self.finished:
            lines.append(f"Stopped after {self.visited:,} of {self.total:,}; Compact them again finishes it.")
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


def compact(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[Compacted], None] | None = None,
    pixels: Callable[[Path], int | None] = picture_pixels,
) -> Compacted:
    """Make the moves the page showed - the last look's list, whose
    fingerprint is `fingerprint` - on the worker's own connection.
    Refused with CompactionRefused, before anything moves, when the
    library is not there, may not be written, has no look, or its list is
    not the one the page showed. A Stop is honoured between packs. The
    moves made leave the record, so the page lists what is left and
    pressing again makes the rest; each move is looked at again on the
    share as it is made, however old the look."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise CompactionRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "compacted")
        except library_folders.WriteRefused as exc:
            raise CompactionRefused(str(exc)) from exc
        record = load(config.config_path, library)
        if record is None:
            raise CompactionRefused("This library has not been checked yet: press Check first.")
        listing = listing_of(record)
        if listing.fingerprint != fingerprint:
            raise CompactionRefused("The library has changed since the page was drawn: look at the list again.")
        result = Compacted(total=len(listing.to_move))
        read_again = _reader(config, conn)
        made: set[tuple[int, str, str]] = set()
        try:
            for _pack_id, moves in groupby(listing.to_move, key=lambda m: m.pack_id):
                if is_cancelled(cancel):
                    break
                left: set[str] = set()
                for move in moves:
                    # A folder whose move was left as it is is not looked
                    # at for the next level down: that waited on it.
                    if not (move.again and move.folder in left):
                        if _make(conn, library, move, who, result, pixels, read_again):
                            made.add((move.pack_id, move.folder, move.subfolder))
                        else:
                            left.add(move.folder)
                    result.visited += 1
                    if on_progress is not None:
                        on_progress(result)
            else:
                result.finished = True
        finally:
            if made:
                kept = tuple(m for m in record.moves if (m.pack_id, m.folder, m.subfolder) not in made)
                save(config.config_path, replace(record, moves=kept))
    finally:
        conn.close()
    result.access.log_summary("the library")
    return result


@dataclass
class _Entry:
    name: str
    is_dir: bool
    is_file: bool


def _entries(path: Path) -> list[_Entry]:
    with os.scandir(path) as listing:
        found = [
            _Entry(entry.name, entry.is_dir(follow_symlinks=False), entry.is_file(follow_symlinks=False))
            for entry in listing
        ]
    return sorted(found, key=lambda e: e.name)


@dataclass
class _Steps:
    """What one move does on the share, decided before anything moves."""

    #: The subfolder's items, by name, that move up, as named on arrival.
    up: dict[str, str] = field(default_factory=dict)
    #: Copies the same as the folder's own: deleted, not moved.
    copies: dict[str, str] = field(default_factory=dict)
    #: What a Mac left in both places: the subfolder's is deleted.
    mac_leftovers: list[str] = field(default_factory=list)
    #: The subfolder's own name is among its items: it steps aside first.
    aside: bool = False
    #: MERGED_FOLDERS met in both places.
    merge: list[str] = field(default_factory=list)


#: The name a subfolder steps aside under while its items move up (_make),
#: before any number _free_name adds.
_ASIDE = "{} (compacting)"


@dataclass(frozen=True)
class _CutOff:
    """A move the share had made in part before this run: begun by a run
    cut off between its renames on the share and its rows - a restart, a
    kill - or moved up by hand since the last reading. Its rows still
    place the items in the subfolder, so they are no guide: the share is."""

    #: Where the subfolder's items are now - its own name, or the name it
    #: stepped aside under - or None when neither is there.
    work: str | None
    #: What the rows place in the subfolder that is in the folder already.
    up: frozenset[str]


def _behind(folder: Path, move: Move) -> _CutOff | None:
    """The move as one the share had made in part, or None: when the
    share's subfolder holds everything its rows place there, when nothing
    shows a move begun, when the subfolder is gone and nothing it held is
    in the folder, or when the folder cannot be read (_look_again says
    why). A move begun shows as the subfolder stepped aside, or as
    something the rows place in it now in the folder, or as a name the
    rows do not know arrived in the folder - a picture that came up
    renamed."""
    try:
        mine = {e.name: e for e in _entries(folder)}
    except OSError:
        return None
    aside = _ASIDE.format(move.subfolder)
    if aside in mine and mine[aside].is_dir and aside not in move.own:
        work: str | None = aside
    elif move.subfolder in mine and mine[move.subfolder].is_dir:
        work = move.subfolder
    else:
        work = None
    try:
        theirs = {e.name for e in _entries(folder / work)} if work is not None else set()
    except OSError:
        return None
    missing = [name for name in move.items if name not in theirs]
    up = frozenset(name for name in missing if name in mine and name not in move.own)
    arrived = any(
        _counted(name) and name not in move.own and name not in move.items and name not in (work, move.subfolder)
        for name in mine
    )
    if work is None and not up:
        return None  # gone, and nothing of it is here: "no longer there"
    if work == aside or (missing and (up or arrived)):
        return _CutOff(work, up)
    return None


class _NotReadAgain(RuntimeError):
    """A pack that could not be read again: the sentence says why."""


def _reader(config: Config, conn: sqlite3.Connection) -> Callable[[int], object]:
    """Read one pack again (reconcile.read_pack_again), what it needs
    loaded at the first: a move the share had made in part is settled by
    the share, not by its rows."""
    loaded: dict[str, object] = {}

    def read(pack_id: int) -> object:
        # Imported here: reconcile reads junk, which reads this module.
        from omnichest3d import settings
        from omnichest3d.execution import reconcile
        from omnichest3d.naming.marketing_strings import load_with_override

        if not loaded:
            loaded["names"] = load_with_override(config.config_path)
            loaded["video"] = settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
        try:
            return reconcile.read_pack_again(conn, pack_id, loaded["names"], prefer_video=loaded["video"])
        except reconcile.ReadAgainRefused as exc:
            raise _NotReadAgain(str(exc)) from exc

    return read


def _look_again(
    folder: Path, move: Move, pixels: Callable[[Path], int | None], cut: _CutOff | None = None
) -> tuple[_Steps | None, str]:
    """The move as the share has it now, or why it is left as it is. A
    move the share had made in part (`cut`) is looked at as the share has
    it: its items where they are now, and what is up already not held
    against the folder."""
    try:
        mine = _entries(folder)
    except OSError as exc:
        return None, access_problems.describe(folder, exc)
    work = move.subfolder if cut is None else cut.work
    unnamed = next((e.name for e in mine if not access_problems.nameable(e.name)), None)
    if unnamed is not None:
        return None, f"the folder holds “{access_problems.shown(unnamed)}”, whose name is not UTF-8"
    counted = [e for e in mine if _counted(e.name) and (cut is None or e.name not in cut.up)]
    if any(not (e.is_dir or e.is_file) for e in counted):
        return None, "the folder holds a link or something else that is neither a file nor a folder"
    folders = [e.name for e in counted if e.is_dir]
    pictures = [e.name for e in counted if e.is_file]
    if cut is None and move.subfolder not in folders:
        return None, f"“{move.subfolder}” is no longer there"
    beside = next((n for n in folders if n != work and _holds_a_file(folder / n)), None)
    if beside is not None:
        return None, f"the folder also holds “{beside}”, with files the last reading of the library did not list"
    if not all(is_picture(p) for p in pictures):
        return None, "the folder no longer holds only pictures beside its subfolder"
    sub = folder / work if work is not None else folder
    try:
        theirs = _entries(sub) if work is not None else []
    except OSError as exc:
        return None, access_problems.describe(sub, exc)
    unnamed = next((e.name for e in theirs if not access_problems.nameable(e.name)), None)
    if unnamed is not None:
        return None, f"“{work}” holds “{access_problems.shown(unnamed)}”, whose name is not UTF-8"
    own = {e.name.casefold(): e for e in mine if e.name != work}
    taken = set(own) | {e.name.casefold() for e in theirs}
    # Stepped aside already, a cut-off move's subfolder is not stepped
    # aside again: its own name is free in the folder, or up already.
    steps = _Steps(aside=cut is None and any(e.name.casefold() == move.subfolder.casefold() for e in theirs))
    for entry in theirs:
        other = own.get(entry.name.casefold())
        if other is None:
            steps.up[entry.name] = entry.name
        elif entry.name == other.name and entry.name in MERGED_FOLDERS and entry.is_dir and other.is_dir:
            try:
                inner = {e.name.casefold() for e in _entries(folder / entry.name)}
                both = [e.name for e in _entries(sub / entry.name) if e.name.casefold() in inner]
            except OSError as exc:
                return None, access_problems.describe(folder / entry.name, exc)
            if both:
                which = "previews" if entry.name == IMG_FOLDER_NAME else entry.name
                return None, f"both {which} folders hold “{both[0]}”"
            steps.merge.append(entry.name)
        elif (
            entry.is_file and other.is_file
            and is_macos_metadata_name(entry.name) and is_macos_metadata_name(other.name)
        ):
            if confirmed(sub / entry.name) is None:
                return None, f"“{entry.name}” is in both the folder and its subfolder, and is not what its name says"
            steps.mac_leftovers.append(entry.name)
        elif entry.is_file and other.is_file and is_picture(entry.name) and is_picture(other.name):
            ours, theirs_path = folder / other.name, sub / entry.name
            try:
                ours_size, their_size = os.lstat(ours).st_size, os.lstat(theirs_path).st_size
                same = ours_size == their_size and filecmp.cmp(ours, theirs_path, shallow=False)
            except OSError as exc:
                return None, access_problems.describe(theirs_path, exc)
            clash = _picture_clash(
                entry.name, other.name, taken, same=same,
                ours=(pixels(ours), ours_size), theirs=(pixels(theirs_path), their_size),
            )
            if clash.outcome == IDENTICAL:
                steps.copies[entry.name] = other.name
            elif clash.outcome == RENAMED:
                steps.up[entry.name] = clash.new_name
            else:
                return None, clash.why
        else:
            return None, f"“{entry.name}” is in both the folder and its subfolder"
    return steps, ""


def _holds_a_file(path: Path) -> bool:
    """Whether anything below `path` is more than a Mac leaves behind - a
    folder the database cannot see is one that holds nothing else. What
    cannot be read counts as holding something."""
    try:
        for _dirpath, dirnames, filenames in os.walk(path, onerror=_raise):
            dirnames[:] = [d for d in dirnames if not is_macos_metadata_name(d)]
            if any(not is_macos_metadata_name(name) for name in filenames):
                return True
    except OSError:
        return True
    return False


def _raise(exc: OSError) -> None:
    raise exc


def _make(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    move: Move,
    who: str,
    result: Compacted,
    pixels: Callable[[Path], int | None],
    read_again: Callable[[int], object],
) -> bool:
    """Make one move, or leave it and say why: whether it was made.

    A move the share had made in part before this run (_behind) is
    finished from where its items are now, and its pack read again: its
    rows still placed the items in the subfolder, so the page refused it,
    the reason naming the move's own half-made result. The rows are
    written as for any move where they can be; where a name they hold
    twice now refuses that - a picture the earlier run renamed - the
    reading alone settles them."""
    where = f"{move.pack}/{move.subfolder_path}"
    try:
        pack_dir = pack_folder_within_library(library.path / move.pack, library.path, action="compact")
    except RuntimeError as exc:
        result.kept.append((where, str(exc)))
        return False
    folder = pack_dir / move.folder if move.folder else pack_dir
    cut = _behind(folder, move)
    steps, why = _look_again(folder, move, pixels, cut)
    if steps is None:
        result.kept.append((where, why))
        logger.info("compacting by %s: left %s as it is: %s", who, folder / move.subfolder, why)
        return False
    arriving = [_join(move.folder, new) for new in steps.up.values()]
    stale = (
        library_db.paths_held_in_pack(conn, move.pack_id, arriving, apart_from=move.subfolder_path)
        if cut is None
        else None
    )
    if stale:
        why = (
            f"the database still lists “{PurePosixPath(stale[0]).name}” in the folder; "
            "the next reading of the library sees what is there"
        )
        result.kept.append((where, why))
        logger.info("compacting by %s: left %s as it is: %s", who, folder / move.subfolder, why)
        return False

    made: list[tuple[Path, Path]] = []  # renames, undone backwards when the rows refuse
    if cut is None:
        work: Path | None = folder / move.subfolder
    else:
        work = folder / cut.work if cut.work is not None else None
    # Listed first: the pictures that come up under another name.
    changes = [
        change_list.begin(
            change_list.RENAMED, change_list.FILE, folder / move.subfolder / name, became=folder / new,
            why="The folder above has another picture with this name.",
        )
        for name, new in steps.up.items()
        if new != name
    ]
    changes.append(
        change_list.begin(
            change_list.MOVED, change_list.FOLDER, folder / move.subfolder, became=folder,
            why="The folder above held nothing else, or only pictures.",
        )
    )

    def put_back() -> None:
        _undo(made)
        for change in changes:
            change.dropped()

    try:
        if steps.aside:
            aside = _free_name(folder, f"{move.subfolder} (compacting)")
            os.rename(work, aside)
            made.append((work, aside))
            work = aside
        for name, new in steps.up.items():
            if new != name:
                os.rename(work / name, work / new)
                made.append((work / name, work / new))
        for new in steps.up.values():
            os.rename(work / new, folder / new)
            made.append((work / new, folder / new))
        for merged in steps.merge:
            for entry in _entries(work / merged):
                os.rename(work / merged / entry.name, folder / merged / entry.name)
                made.append((work / merged / entry.name, folder / merged / entry.name))
    except OSError as exc:
        put_back()
        why = result.access.add(work or folder, exc, doing="move up")
        result.kept.append((where, why))
        return False
    try:
        try:
            library_db.move_up_in_pack(
                conn,
                move.pack_id,
                move.subfolder_path,
                move.folder,
                renamed={name: new for name, new in steps.up.items() if new != name},
                # A copy stays where it is until it is deleted, under the
                # name the subfolder has by then.
                copies_at=(
                    _join(move.folder, work.name)
                    if work is not None and work.name != move.subfolder
                    else None
                ),
                copies=steps.copies,
            )
        except sqlite3.IntegrityError as exc:
            if cut is None:
                # Rows the transaction refused: nothing of them changed, and
                # the files go back. The folder is left as it is, and the run
                # goes on - one refusal ended a run 3,578 moves in, the rest
                # never looked at.
                put_back()
                why = "its rows could not take the new paths, so everything was put back"
                result.kept.append((where, why))
                logger.warning("compacting by %s: left %s as it is: %s: %s", who, folder / move.subfolder, why, exc)
                return False
            # A name the rows hold twice now: the reading below settles it.
    except Exception:
        put_back()
        raise
    if cut is not None:
        # The moves stand whatever the reading says: the rows may be
        # written already, and the next reading of the library reads it.
        try:
            read_again(move.pack_id)
        except _NotReadAgain as exc:
            result.not_read_again.append((where, str(exc)))
            logger.warning("compacting by %s: %s moved up, but its pack was not read again: %s", who, where, exc)

    for change in changes:
        change.done()
    result.moved += 1
    result.folders.add((move.pack_id, move.folder))
    result.packs.add(move.pack_id)
    result.models += move.first_moved
    if cut is not None:
        result.finished_late.append(where)
        logger.info(
            "compacting by %s: %s had been moved up in part before; the rest moved up, and its pack read again",
            who, folder / move.subfolder,
        )
    for name, new in steps.up.items():
        if new != name:
            result.renamed.append((f"{move.pack}/{_join(move.subfolder_path, name)}", new))
    logger.info(
        "compacted by %s: %s moved up into %s (%d item(s))", who, folder / move.subfolder, folder, len(steps.up)
    )

    if work is None:
        return True  # nothing was left in a subfolder to delete
    copies_rel = _join(move.folder, work.name)
    # What the share would not delete stays, said once, as itself: not a
    # folder left as it was, nor a second copy the share showed.
    refused: set[str] = set()

    def delete(name: str, why: str, listed: str) -> bool:
        """One file of the subfolder, a deletion of its own
        (deletions.deleting): True once it went."""
        with deletions.deleting(
            who, work, str(work), str(work / name), f"while compacting, {why}", listed=f"{listed}."
        ) as going:
            removal = going.file(name)
        if not removal.done:
            refused.add(name)
            result.not_deleted.append((f"{move.pack}/{_join(move.subfolder_path, name)}", removal.describe()))
        return removal.done

    for name, mine in steps.copies.items():
        if delete(name, f"the same as {folder / mine} beside it", f"The same picture as {mine}, one folder up"):
            library_db.forget_copy_in_pack(conn, move.pack_id, _join(copies_rel, name), _join(move.folder, mine))
            result.deleted.append(f"{move.pack}/{_join(move.subfolder_path, name)}")
    for name in steps.mac_leftovers:
        if delete(name, "what a Mac leaves behind, and the folder above holds its own", "Mac leftover"):
            result.mac_leftovers += 1
    # The subfolder, now empty - or holding what a share that keeps one
    # path on two disks showed once the first copy moved: the same as
    # what moved up goes, anything else stays and is named.
    left = deletions.remove_left_behind(work, folder)
    for inside in left.different:
        if inside not in refused:
            result.left_behind.append(f"{move.pack}/{_join(move.subfolder_path, inside)}")
    for inside, problem in left.problems:
        if problem != deletions.DIFFERENT and inside not in refused:
            result.kept.append((where, f"{inside}: {problem}"))
    return True


def _free_name(folder: Path, wanted: str) -> Path:
    candidate, number = folder / wanted, 2
    while os.path.lexists(candidate):
        candidate, number = folder / f"{wanted} {number}", number + 1
    return candidate


def _undo(made: list[tuple[Path, Path]]) -> None:
    """Put back what a move did, last first. A name that is there again
    is not overwritten - the share showed another copy - and is logged."""
    for source, target in reversed(made):
        if os.path.lexists(source):
            logger.warning("compacting: could not put %s back as %s: the name is there again", target, source)
            continue
        try:
            os.rename(target, source)
        except OSError as exc:
            access_problems.report(target, exc, doing="put back")
