"""Files whose name lost its extension, named again by what they hold.

A pack may seem to hold no model because its only file is an archive without an extension. A file is
what its extension says to everything else in the tool: without one an STL is no model and a zip no
archive. One library held 1,354 such files. 1,257 were a Mac's files that lost their dot, which are
junk and not this module's (execution/junk.py); 64 were named by their content, one of them the same
bytes as the file beside it under the name it would get: renaming it would put the model in its pack
twice, so it is removed instead. The rest keep their names.

**A name without a dot** is what is looked at; one starting with a dot, `.png`, is all extension and
keeps it. **Determined means one content, one extension** (identify(), in content_kinds.py, which
execution/mislabeled.py asks too): a header that only one format starts with - an archive's, a
picture's, a resin slicer's, LightWave's - or a binary STL, whose triangle count gives its exact
size. Text never gets one: `LICENSE` and `LOG` are whole names. `19 00 FD 12` is CBDDLP's and
Photon's both, the same format: `.cbddlp`. A zip holding `3D/3dmodel.model` is a 3MF.

**The list comes from the index and the share** (lost_extensions()): the index names every file
without an extension, and the first 4 KB of each is read, about two seconds at a library of 1.2
million files. **The rename does only what the list showed** (add_extensions()): it makes the list
again and refuses to start when it is not the one the page showed (Listing.fingerprint). Each file
is looked at again before it is renamed and kept when it changed; then it is renamed on the share
and its rows after (library_db.rename_in_pack), so what the index read is not read again. A rename
the share will not make keeps that file, with the reason, and the list goes on. A copy of the file
beside it goes only once both are read again whole and are still the same bytes. A pack that gained
a model or a picture is read again (reconcile.read_pack_again): the model gets its row, and a
thumbnail is owed.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, change_list, deletions, library_db, library_folders, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.content_kinds import (  # noqa: F401 - re-exported, the names callers and tests use
    BLEND,
    CBDDLP,
    CHITUBOX,
    CTB,
    GCODE,
    GIF,
    HEAD_BYTES,
    JPEG,
    LIGHTWAVE,
    LYCHEE,
    PDF,
    PNG,
    RAR,
    SEVEN_Z,
    SHORTCUT,
    STL,
    THREE_MF,
    WEBP,
    ZIP,
    Kind,
    identify,
    what_it_is,
)
from omnichest3d.content_kinds import is_mac as _is_mac
from omnichest3d.content_kinds import read_head as _read_head
from omnichest3d.content_kinds import same_bytes as _same_bytes
from omnichest3d.execution import future_dates, look_records, reconcile
from omnichest3d.execution.archive_tools import list_archive_contents
from omnichest3d.macos_metadata import (
    is_macos_metadata_path,
)
from omnichest3d.naming.marketing_strings import load_with_override

logger = logging.getLogger(__name__)

#: The import slot's job that renames them.
ADD_EXTENSIONS_ACTION = "extensions_adding"

#: A Mac's Finder state, its dot lost: junk, never read.
_MAC_NAMES = frozenset({"ds_store", "_ds_store"})


def _lacks_extension(relative_path: str) -> bool:
    """A name with no dot in it. One that starts with a dot - `.png`,
    `.gitignore` - is all extension, or a name of its own: one library's
    two `.png` pictures would otherwise become `..png`."""
    name = relative_path.rsplit("/", 1)[-1]
    return "." not in name


def new_name(name: str, ext: str, taken: set[str]) -> str:
    """`name` with `ext`: a name ending in its letters without the dot
    gets the dot (`…(Adventurer)7z` is `…(Adventurer).7z`); a name that
    is only the letters keeps them (`png.png`); a name `taken` holds -
    case-folded, as a Windows computer sees the share - takes ` (2)`."""
    if name.lower().endswith(ext) and len(name) > len(ext):
        stem, ending = name[: -len(ext)], name[-len(ext) :]
    else:
        stem, ending = name, ext
    candidate, number = f"{stem}.{ending}", 2
    while candidate.casefold() in taken:
        candidate = f"{stem} ({number}).{ending}"
        number += 1
    return candidate


@dataclass(frozen=True)
class Found:
    """One file to name: what it is, and the name it gets."""

    pack_id: int
    pack: str
    #: Its path inside the pack, as it is now.
    old: str
    new_name: str
    kind: Kind
    size_bytes: int
    mtime_ns: int
    pack_dir: Path
    #: The name of the file beside it that holds the same bytes under the
    #: name it would get - it is removed, not renamed - or "".
    copy_of: str = ""

    @property
    def path(self) -> Path:
        return self.pack_dir / self.old

    @property
    def twin(self) -> Path:
        return self.path.with_name(self.copy_of)

    @property
    def new(self) -> str:
        return PurePosixPath(self.old).with_name(self.new_name).as_posix()


@dataclass(frozen=True)
class Listing:
    library_id: int
    #: Pack by pack, by name.
    found: tuple[Found, ...]
    #: Files without an extension the share would not let be read.
    unreadable: int = 0

    @property
    def to_rename(self) -> list[Found]:
        return [f for f in self.found if not f.copy_of]

    @property
    def to_remove(self) -> list[Found]:
        """The copies of the file beside them, which go."""
        return [f for f in self.found if f.copy_of]

    @property
    def packs(self) -> int:
        return len({f.pack_id for f in self.to_rename})

    @property
    def models(self) -> int:
        return sum(f.kind.is_model for f in self.to_rename)

    @property
    def by_pack(self) -> list[tuple[int, str, list[Found]]]:
        """What is renamed, pack by pack."""
        return _by_pack(self.to_rename)

    @property
    def work_by_pack(self) -> list[tuple[int, str, list[Found]]]:
        """What is renamed and what is removed, pack by pack."""
        return _by_pack(list(self.found))

    @property
    def button(self) -> str:
        """What the page's button says, and the job's summary repeats."""
        if self.to_rename:
            return "Add the extensions"
        return "Remove it" if len(self.to_remove) == 1 else "Remove them"

    @property
    def fingerprint(self) -> str:
        """What the job is held to: the names the page showed, and the
        copies it showed going - the index's own list, so no look's
        moment."""
        return look_records.fingerprint(None, [f"{f.pack_id}\0{f.old}\0{f.new_name}\0{f.copy_of}" for f in self.found])


def _by_pack(found: list[Found]) -> list[tuple[int, str, list[Found]]]:
    packs = []
    for pack_id, group in groupby(found, key=lambda f: f.pack_id):
        items = list(group)
        packs.append((pack_id, items[0].pack, items))
    return packs


def named_by_content(path: Path, size: int) -> Kind | None:
    """A file whose name has no extension, at `path`: what its content
    names it, or None - a name with a dot, a Mac's leftover, or no single
    format. The pre-check asks it of a download in stl_dl
    (discovery/scanner.py), as the Files without an extension page asks it
    of a library's file. OSError is the caller's."""
    if not _lacks_extension(path.name) or path.name.lower() in _MAC_NAMES:
        return None
    head = _read_head(path)
    if _is_mac(head):
        return None
    return what_it_is(head, size, path)


def lost_extensions(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    read_head: Callable[[Path], bytes] = _read_head,
) -> Listing:
    """Every file of `library`'s packs whose name has no extension and
    whose content names one, with the name it gets. A pack marked gone is
    left out. The content index's rows with no dot in their name, read
    through their own partial index (library_db.files_without_extension) -
    never the whole table, which the page read on every open - then the
    first bytes of each such file from the share."""
    packs = {
        row["id"]: (Path(row["stl_out_path"]), row["display_name"])
        for row in conn.execute(
            "SELECT id, stl_out_path, display_name FROM packs WHERE folder_id = ? AND missing_since IS NULL",
            (library.id,),
        )
    }
    candidates: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in library_db.files_without_extension(conn, library.id):
        if row["pack_id"] in packs and _lacks_extension(row["relative_path"]):
            if row["relative_path"].rsplit("/", 1)[-1].lower() not in _MAC_NAMES:
                candidates[row["pack_id"]].append(row)
    found: list[Found] = []
    unreadable = 0
    for pack_id in sorted(candidates, key=lambda i: (packs[i][1].casefold(), i)):
        pack_dir, pack_name = packs[pack_id]
        taken: set[tuple[str, str]] | None = None
        contents: dict[str, bytes] = {}
        for row in sorted(candidates[pack_id], key=lambda r: r["relative_path"]):
            path = pack_dir / row["relative_path"]
            try:
                head = read_head(path)
            except OSError:
                unreadable += 1
                continue
            if _is_mac(head):
                continue
            kind = what_it_is(head, row["size_bytes"], path)
            if kind is None:
                continue
            if taken is None:
                taken, contents = names_in(conn, pack_id)
            folder, _, name = row["relative_path"].rpartition("/")
            in_folder = {n for p, n in taken if p == folder}
            plain = new_name(name, kind.ext, set())
            twin = contents.get(f"{folder}/{plain}".lstrip("/").casefold())
            copy_of = (
                twin[0].rsplit("/", 1)[-1]
                if twin is not None and row["sha256"] is not None and twin[1] == row["sha256"]
                else ""
            )
            chosen = plain if copy_of else new_name(name, kind.ext, in_folder)
            if not copy_of:
                taken.add((folder, chosen.casefold()))
            found.append(
                Found(
                    pack_id,
                    pack_name,
                    row["relative_path"],
                    chosen,
                    kind,
                    row["size_bytes"],
                    row["mtime_ns"],
                    pack_dir,
                    copy_of,
                )
            )
    return Listing(library.id, tuple(found), unreadable)


@dataclass(frozen=True)
class Named:
    """A file of a download named by what it holds, as a run prepares it
    - or, `removed`, deleted as the same bytes as `new` beside it."""

    old: Path
    new: Path
    kind: Kind
    removed: bool = False


def name_in_tree(root: Path) -> list[Named]:
    """Give each file under `root` - a download extracted into stl_tmp,
    never a library - whose name lost its extension the one its content
    names, by the rules the Files without an extension page uses: a
    name already taken in its folder takes ` (2)`, and a file the same as
    the one beside it under the name it would get is deleted: a copy in
    stl_tmp, whose twin arrives in the pack."""
    named: list[Named] = []
    for top, dirs, names in os.walk(root):
        folder = Path(top)
        taken = {n.casefold() for n in (*names, *dirs)}
        for name in sorted(names):
            if not _lacks_extension(name) or name.lower() in _MAC_NAMES:
                continue
            path = folder / name
            try:
                found = os.lstat(path)
                if not stat.S_ISREG(found.st_mode):
                    continue
                head = _read_head(path)
            except OSError as exc:
                logger.warning("%s could not be read, and keeps its name: %s", path, exc)
                continue
            if _is_mac(head):
                continue
            kind = what_it_is(head, found.st_size, path)
            if kind is None:
                continue
            plain = folder / new_name(name, kind.ext, set())
            if plain.exists() and _same_bytes(path, plain):
                path.unlink()
                logger.info("%s is the same file as %s beside it, and was deleted", path, plain.name)
                named.append(Named(path, plain, kind, removed=True))
                continue
            target = folder / new_name(name, kind.ext, taken)
            if target.exists():
                continue
            path.rename(target)
            taken.add(target.name.casefold())
            named.append(Named(path, target, kind))
    return named


def names_in(
    conn: sqlite3.Connection, pack_id: int
) -> tuple[set[tuple[str, str]], dict[str, tuple[str, bytes]]]:
    """(folder, case-folded name) for every file and folder the pack's
    rows name; and each indexed file's path and bytes, by its case-folded
    path - a file whose new name holds the same bytes is a copy, and
    renaming it would put the model in the pack twice."""
    names: set[tuple[str, str]] = set()
    contents: dict[str, tuple[str, bytes]] = {}
    for table in ("pack_files", "models"):
        for (relative_path,) in conn.execute(f"SELECT relative_path FROM {table} WHERE pack_id = ?", (pack_id,)):
            parts = relative_path.split("/")
            for depth in range(len(parts)):
                names.add(("/".join(parts[:depth]), parts[depth].casefold()))
    for relative_path, sha256 in conn.execute(
        "SELECT relative_path, sha256 FROM pack_files WHERE pack_id = ?", (pack_id,)
    ):
        contents[relative_path.casefold()] = (relative_path, sha256)
    return names, contents


@dataclass(frozen=True)
class ArchiveLook:
    """What an archive holds, from its own listing - for the page."""

    opens: bool
    files: int = 0
    #: Its files whose size and CRC32 a file in the library already has.
    in_library: int = 0


def look_into(conn: sqlite3.Connection, path: Path, kind: Kind) -> ArchiveLook:
    """Whether the archive at `path` opens, and how many of its files the
    library already holds - by size and CRC32, from its listing, which
    reads no file it holds. A Mac's files in it are not counted."""
    entries = list_archive_contents(path, kind.ext)
    if entries is None:
        return ArchiveLook(opens=False)
    files = [e for e in entries if not is_macos_metadata_path(e.relative_path)]
    held = sum(
        1
        for e in files
        if e.crc32 is not None
        and conn.execute(
            "SELECT 1 FROM pack_files WHERE size_bytes = ? AND crc32 = ? LIMIT 1", (e.size_bytes, e.crc32)
        ).fetchone()
        is not None
    )
    return ArchiveLook(opens=True, files=len(files), in_library=held)


# --- the rename ---------------------------------------------------------------------


class AddRefused(RuntimeError):
    """The rename cannot start: the sentence says why."""


@dataclass
class Added:
    """What a rename did, so far and in the end."""

    total: int = 0
    visited: int = 0
    #: `pack/old` and the new name, for each file renamed.
    renamed: list[tuple[str, str]] = field(default_factory=list)
    #: `pack/old` and the name of the file beside it, for each copy removed.
    removed: list[tuple[str, str]] = field(default_factory=list)
    #: `pack/old` and the new name, for each file whose wrong extension was
    #: changed (execution/wrong_extensions.py).
    changed: list[tuple[str, str]] = field(default_factory=list)
    #: Of those, how many were counted as models and are not now.
    no_longer_models: int = 0
    models: int = 0
    packs_read: int = 0
    #: `pack/old` and why, for each file left as it was.
    kept: list[tuple[str, str]] = field(default_factory=list)
    #: What the share still showed under an old name afterwards and is
    #: not the same as the renamed file: kept, `pack/old`.
    left_behind: list[str] = field(default_factory=list)
    finished: bool = False
    access: access_problems.Tally = field(default_factory=access_problems.Tally)
    #: The page's button, for "... again finishes it".
    button: str = "Add the extensions"
    #: The files dated in the future given a date their pack already had
    #: (execution/future_dates.py), and their folders.
    dates: future_dates.Corrected = field(default_factory=future_dates.Corrected)
    #: How many files dated in the future the press listed.
    dates_listed: int = 0

    def summary(self) -> str:
        n, r, c = len(self.renamed), len(self.removed), len(self.changed)
        d = len(self.dates.files)
        lines = []
        if d or self.dates.folders:
            lines.append(self.dates.line())
        if c:
            gone = self.no_longer_models
            if not gone:
                models = ""
            elif c == 1:
                models = ", which is no longer counted as a model"
            else:
                models = f", {gone:,} of them no longer counted as {'a model' if gone == 1 else 'models'}"
            lines.append(
                f"Changed the extension of {c:,} file{'' if c == 1 else 's'} to what "
                f"{'it holds' if c == 1 else 'they hold'}{models}."
            )
        if n:
            if self.models == 1:
                models = ", now a model" if n == 1 else ", 1 of them now a model"
            else:
                models = f", {self.models:,} of them now models" if self.models else ""
            lines.append(f"Added an extension to {n:,} file{'' if n == 1 else 's'}{models}.")
        if r:
            lines.append(
                f"Removed {r:,} file{'' if r == 1 else 's'}, {'the same' if r == 1 else 'each the same'} as the "
                "file beside it under the name it would get: "
                + "; ".join(f"{where} (as {twin})" for where, twin in self.removed[:20])
                + (f"; and {r - 20:,} more, each in the log" if r > 20 else "")
                + "."
            )
        if not n and not r and not c and not d and not self.dates.folders:
            lines.append(
                "No file was renamed, removed or given another date."
                if self.dates_listed
                else "No file was renamed or removed."
            )
        if self.kept:
            k = len(self.kept)
            lines.append(
                f"Left {k:,} file{'' if k == 1 else 's'} as {'it was' if k == 1 else 'they were'}: "
                + "; ".join(f"{where}: {why}" for where, why in self.kept[:20])
                + (f"; and {k - 20:,} more, each in the log" if k > 20 else "")
                + "."
            )
        if self.left_behind:
            k = len(self.left_behind)
            lines.append(
                f"The share still showed {k:,} file{'' if k == 1 else 's'} under the old name afterward, not the "
                "same as the renamed one, and kept " + ("it" if k == 1 else "them") + ": "
                + ", ".join(self.left_behind[:20]) + "."
            )
        if not self.finished:
            lines.append(f"Stopped after {self.visited:,} of {self.total:,}; {self.button} again finishes it.")
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


def add_extensions(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[Added], None] | None = None,
) -> Added:
    """Rename what the page showed - the list whose fingerprint is
    `fingerprint` - on the worker's own connection, a pack at a time, and
    read again each pack that gained a model or a picture. Refused with
    AddRefused, before anything is renamed, when the library is not
    there, may not be written, or its list is not the one the page
    showed. A copy of the file beside it is removed rather than renamed
    (_remove_copy). A Stop is honoured between packs."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise AddRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "renamed")
        except library_folders.WriteRefused as exc:
            raise AddRefused(str(exc)) from exc
        listing = lost_extensions(conn, library)
        if listing.fingerprint != fingerprint:
            raise AddRefused("The library has changed since the page was drawn: look at the list again.")
        result = Added(total=len(listing.found), button=listing.button)
        result.finished = work_through(conn, config, listing, who, result, cancel=cancel, on_progress=on_progress)
    finally:
        conn.close()
    result.access.log_summary("the library")
    return result


def work_through(
    conn: sqlite3.Connection,
    config: Config,
    listing: Listing,
    who: str,
    result: Added,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Added], None] | None = None,
) -> bool:
    """Rename and remove what `listing` holds, a pack at a time, and read
    again each pack that gained a model or a picture. True when it reached
    the end, False when a Stop came between packs. Also the first half of
    the extensions page's one press (wrong_extensions.correct_them)."""
    marketing_db = load_with_override(config.config_path)
    prefer_video = settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
    for pack_id, pack_name, items in listing.work_by_pack:
        if is_cancelled(cancel):
            return False
        pack_dir = items[0].pack_dir
        gained = False
        for item in items:
            if item.copy_of:
                _remove_copy(conn, item, who, result)
            elif _rename(conn, item, who, result):
                gained = gained or item.kind.is_model or item.kind.is_picture
                result.models += item.kind.is_model
            result.visited += 1
            if on_progress is not None:
                on_progress(result)
        if gained:
            try:
                reading = reconcile.read_pack_again(conn, pack_id, marketing_db, prefer_video=prefer_video)
                result.packs_read += 1
                logger.info("%s read %s again after adding extensions: %s", who, pack_dir, reading.summary())
            except RuntimeError as exc:
                result.kept.append((pack_name, f"renamed, but not read again: {exc}"))
    return True


def _rename(conn: sqlite3.Connection, item: Found, who: str, result: Added) -> bool:
    """One file looked at again on the share and renamed, its rows after;
    a rename the rows refuse is undone. False when it was left as it is -
    gone, changed, its new name taken, or a rename the share would not
    make - and why is in `result.kept`."""
    where = f"{item.pack}/{item.old}"
    source = item.path
    target = source.with_name(item.new_name)
    try:
        found = os.lstat(source)
        head = _read_head(source)
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.kept.append((where, "it is no longer there"))
        else:
            result.kept.append((where, result.access.add(source, exc, doing="read")))
        return False
    if not library_db.as_indexed(found, item.size_bytes, item.mtime_ns):
        result.kept.append((where, "it changed since the page was drawn"))
        return False
    if what_it_is(head, found.st_size, source) != item.kind:
        result.kept.append((where, "it is no longer what the page said"))
        return False
    try:
        beside = {name.casefold() for name in os.listdir(source.parent)}
    except OSError as exc:
        result.kept.append((where, result.access.add(source.parent, exc, doing="list")))
        return False
    if item.new_name.casefold() in beside:
        result.kept.append((where, f"a file called “{item.new_name}” is already there"))
        return False
    why = f"The file is {item.kind.what}, and the name had no extension."
    with change_list.making(change_list.RENAMED, change_list.FILE, source, became=target, why=why) as change:
        try:
            os.rename(source, target)
        except OSError as exc:
            # A share that stops answering, or refuses, mid-list: this file is
            # kept and said, and the list goes on.
            if access_problems.is_absent(exc):
                result.kept.append((where, "it is no longer there"))
            else:
                refused = result.access.add(source, exc, doing="rename")
                result.kept.append((where, f"it could not be renamed: {refused}"))
            return False
        try:
            library_db.rename_in_pack(conn, item.pack_id, item.old, item.new)
        except Exception:
            os.rename(target, source)
            raise
        change.done()
    # Named by its content, so its bytes agree with its new name (schema 56).
    library_db.set_content_ext(conn, item.pack_id, item.new, "")
    logger.info("%s added an extension: %s -> %s (%s)", who, source, target.name, item.kind.what)
    result.renamed.append((where, item.new_name))
    # A share that keeps one path on two disks shows the other copy once
    # this one is renamed: the same goes, anything else stays, and is
    # said.
    if os.path.lexists(source):
        left = deletions.remove_left_behind(source, target)
        if left.different:
            result.left_behind.append(where)
    return True


def _remove_copy(conn: sqlite3.Connection, item: Found, who: str, result: Added) -> bool:
    """One copy of the file beside it removed, and its index row after:
    kept when either has changed - it since the page, or the two are no
    longer the same bytes, read whole - or when a cover or a print names
    it. False when it was left as it is, and why is in `result.kept`."""
    where = f"{item.pack}/{item.old}"
    source, twin = item.path, item.twin
    try:
        found = os.lstat(source)
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.kept.append((where, "it is no longer there"))
        else:
            result.kept.append((where, result.access.add(source, exc, doing="read")))
        return False
    if not library_db.as_indexed(found, item.size_bytes, item.mtime_ns):
        result.kept.append((where, "it changed since the page was drawn"))
        return False
    try:
        beside = os.lstat(twin)
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.kept.append((where, f"“{item.copy_of}” beside it is no longer there"))
        else:
            result.kept.append((where, result.access.add(twin, exc, doing="read")))
        return False
    if not stat.S_ISREG(beside.st_mode) or not _same_bytes(source, twin):
        result.kept.append((where, f"it is no longer the same file as “{item.copy_of}” beside it"))
        return False
    if conn.execute(
        "SELECT 1 FROM pack_covers WHERE pack_id = ? AND ? IN (relative_path, video_path) LIMIT 1",
        (item.pack_id, item.old),
    ).fetchone() or conn.execute("SELECT 1 FROM print_jobs WHERE path = ? LIMIT 1", (str(source),)).fetchone():
        result.kept.append((where, "a cover or a print names it"))
        return False
    why = f"the same file as {item.copy_of} beside it, under the name it would get"
    listed = f"The same file as {twin.name}, in the same folder."
    with deletions.deleting(who, source.parent, str(source.parent), str(source), why, listed=listed) as going:
        removal = going.file(source.name)
    if not removal.done:
        result.kept.append((where, f"it could not be removed: {removal.describe()}"))
        return False
    library_db.forget_pack_files(conn, item.pack_id, [item.old])
    result.removed.append((where, item.copy_of))
    return True
