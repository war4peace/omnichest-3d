"""Files whose extension is wrong, in a library's packs.

A file with a wrong extension gets the right one. In one library, 19,547
of the `.stl` "models" were PNG pictures. The rule is
content_kinds.called_for, the one the way in renames by
(execution/mislabeled.py); what each file's bytes call for is recorded in
the content index (`pack_files.content_ext`, schema 56) by every pass
that hashes a file.

**The look reads what the index read before it could tell**: every row of
the library whose `content_ext` is still NULL, the first 4 KB of each
file whose extension the rule asks about, pack by pack, the answer
written beside the row in short batches. A file whose extension the rule
never asks about is answered `''` without being read. **Stopped, it keeps
what it read**, unlike the Junk look: the next press goes on from the
rows still NULL. It holds no lock - it changes nothing on the share - and
each write is held to the row's size and time, so a pass that hashed the
file again in between wins.

**A file changed since the index read it has its pack read again**: its
size and time no longer match the row, so its first bytes say nothing the
row can keep. Once every row is read, the look takes the library's lock -
for that part alone, since the look itself can take a day - and reads
each such pack again as its page's Read again does
(reconcile.read_pack_again): its models, sizes and content index brought
up to date, which records what each file read again calls for, and a
changed model's thumbnail drawn again. Then it reads what is still NULL
in those packs. Without the lock (another job holds the library) they are
left, and the summary says why. One gone, or one the share will not let
be read, is counted and left as it was.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from itertools import groupby
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, change_list, content_kinds, deletions, library_db, library_folders, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import MODEL_EXTS
from omnichest3d.execution import future_dates, look_records, lost_extensions, mislabeled, reconcile
from omnichest3d.library_db import handover
from omnichest3d.naming.marketing_strings import load_with_override

logger = logging.getLogger(__name__)

#: The import slot's job that reads them.
LOOK_ACTION = "extensions_looking"

#: The extensions the rule asks about: every other file is answered `''`
#: unread.
READ_EXTS = content_kinds.TYPED_EXTS

#: Rows written at a time: a short transaction, as the index's batches.
_BATCH = 256


class LookRefused(RuntimeError):
    """The look cannot start: the sentence says why."""


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


@dataclass
class Read:
    """What a look did, so far and in the end."""

    total: int = 0
    visited: int = 0
    #: Rows it found whose bytes call for another extension.
    wrong: int = 0
    #: Changed since the index read them, and each pack's count of them:
    #: their packs are read again once every row is read.
    changed: int = 0
    changed_in: dict[int, int] = field(default_factory=dict)
    #: The packs read again, and the files in them still not settled.
    read_again: int = 0
    changed_left: int = 0
    #: Each pack that could not be read again: its name and why.
    not_read_again: list[tuple[str, str]] = field(default_factory=list)
    #: What held the library, when its packs could not be read again.
    busy: str | None = None
    gone: int = 0
    unreadable: int = 0
    finished: bool = False
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        """Every file it looked at, once: the ones with the wrong
        extension, and any it left as they were and why."""
        if not self.finished:
            return (
                f"Stopped after {self.visited:,} of {self.total:,} files; what it read is kept, "
                "and Check reads the rest."
            )
        if not self.total:
            return "Every file in this library had been checked already."
        wrong = "none of them has" if not self.wrong else f"{self.wrong:,} {'has' if self.wrong == 1 else 'have'}"
        lines = [f"Checked {_plural(self.total, 'file', 'files')}: {wrong} the wrong extension."]
        if self.changed:
            files = _plural(self.changed, "file", "files")
            if self.busy and self.read_again:
                lines.append(
                    f"{files} had changed since the library was read. {self.read_again:,} of their "
                    f"{len(self.changed_in):,} packs {'was' if self.read_again == 1 else 'were'} read again, and the "
                    f"rest could not be while {self.busy} held the library: press Check again once it is done."
                )
            elif self.busy:
                lines.append(
                    f"{files} had changed since the library was read. "
                    f"{'Its pack' if len(self.changed_in) == 1 else 'Their packs'} could not be read again "
                    f"while {self.busy} held the library: press Check again once it is done."
                )
            elif self.read_again:
                packs = "its pack was" if self.read_again == 1 else f"their {self.read_again:,} packs were"
                lines.append(f"{files} had changed since the library was read, so {packs} read again.")
                if self.changed_left:
                    left = _plural(self.changed_left, "file", "files")
                    lines.append(
                        f"{left} still could not be checked, and {'is' if self.changed_left == 1 else 'are'} "
                        "left for the library's next reading."
                    )
            else:
                lines.append(
                    f"{files} had changed since the library was read, and will be checked when it is read again."
                )
        for name, why in self.not_read_again:
            lines.append(f"“{name}” could not be read again: {why}")
        if self.gone:
            lines.append(f"{_plural(self.gone, 'file was', 'files were')} no longer there.")
        access = self.access.summary("the library")
        if access is not None:
            lines.append(access)
        return "\n".join(lines)


# --- when the look last finished ---

# Each library's record (look_records.EXTENSIONS) is when its look last
# read every file it had to, for the Extensions step - a skip is kept
# until the step's next look. The stamp alone: the step's lists are the
# index's own.


def save_looked(config_path: Path, library: library_folders.LibraryFolder) -> None:
    """The look read every file it had to, now."""
    look_records.save(
        config_path,
        look_records.EXTENSIONS,
        folder_id=library.id,
        library_path=str(library.path),
        looked_at=look_records.stamp(),
        body={},
    )


def looked_at(config_path: Path, library: library_folders.LibraryFolder) -> str | None:
    """When the look last read every file it had to, or None - never, or
    for a path the library no longer has."""
    return look_records.load(config_path, look_records.EXTENSIONS, library, lambda moment, _doc: moment)


def forget(config_path: Path, folder_id: int) -> None:
    """A forgotten library's record goes with it."""
    look_records.forget(config_path, look_records.EXTENSIONS, folder_id)


def _packs(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> dict[int, Path]:
    return {
        row["id"]: Path(row["stl_out_path"])
        for row in conn.execute(
            "SELECT id, stl_out_path FROM packs WHERE folder_id = ? AND missing_since IS NULL", (library.id,)
        )
    }


def to_read(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> int:
    """How many of the library's files the look has still to read: the
    rows still NULL, through the partial index that holds only those."""
    return conn.execute(
        "SELECT count(*) FROM pack_files f JOIN packs p ON p.id = f.pack_id "
        "WHERE f.content_ext IS NULL AND p.folder_id = ? AND p.missing_since IS NULL",
        (library.id,),
    ).fetchone()[0]


def found(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> int:
    """How many of the library's files the index or a look has found whose
    bytes call for another extension, through the partial index of those."""
    return conn.execute(
        "SELECT count(*) FROM pack_files f JOIN packs p ON p.id = f.pack_id "
        "WHERE f.content_ext <> '' AND p.folder_id = ? AND p.missing_since IS NULL",
        (library.id,),
    ).fetchone()[0]


def look_for_wrong_extensions(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Read], None] | None = None,
    hold: Callable[[], AbstractContextManager[str | None]] | None = None,
) -> Read:
    """Read the first bytes of each of the library's files the index read
    before schema 56, and record what they call for. Refused with
    LookRefused when the library cannot be read.

    `hold` takes the library's lock for reading the changed packs again,
    yielding None when it is held and otherwise what holds it (the
    WebUI's library_lock.held_by). Without one, they are left."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise LookRefused("There is no such library.")
        refusal = library_folders.read_refusal(conn, library)
        if refusal is not None:
            raise LookRefused(refusal)
        packs = _packs(conn, library)
        result = Read(total=to_read(conn, library))
        for pack_id in sorted(packs):
            if not _read_pack(conn, pack_id, packs[pack_id], result, cancel, on_progress):
                return result
        if result.changed_in:
            if not _read_changed_again(conn, config, packs, result, cancel, hold):
                return result
        result.finished = True
        save_looked(config.config_path, library)
    finally:
        conn.close()
    result.access.log_summary("the library")
    logger.info("looked at %d files for their extensions: %d wrong", result.visited, result.wrong)
    return result


def _read_pack(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: Path,
    result: Read,
    cancel: threading.Event | None,
    on_progress: Callable[[Read], None] | None,
) -> bool:
    """One pack's rows still NULL. False when a Stop came: what was read
    is written first."""
    rows = conn.execute(
        "SELECT relative_path, size_bytes, mtime_ns FROM pack_files WHERE pack_id = ? AND content_ext IS NULL",
        (pack_id,),
    ).fetchall()
    batch: list[tuple[str, str, int, int]] = []

    def flush() -> None:
        if batch:
            library_db.record_content_exts(conn, pack_id, batch)
            batch.clear()

    for relative_path, size_bytes, mtime_ns in rows:
        if is_cancelled(cancel):
            flush()
            return False
        name = relative_path.rsplit("/", 1)[-1]
        changed = result.changed
        answer = _answer(pack_dir / relative_path, name, size_bytes, mtime_ns, result)
        if result.changed != changed:
            result.changed_in[pack_id] = result.changed_in.get(pack_id, 0) + 1
        if answer is not None:
            batch.append((answer, relative_path, size_bytes, mtime_ns))
            result.wrong += answer != ""
        result.visited += 1
        if len(batch) >= _BATCH:
            flush()
        if on_progress is not None and (result.visited % 200 == 0 or result.visited == result.total):
            on_progress(result)
    flush()
    return True


def _read_changed_again(
    conn: sqlite3.Connection,
    config: Config,
    packs: dict[int, Path],
    result: Read,
    cancel: threading.Event | None,
    hold: Callable[[], AbstractContextManager[str | None]] | None,
) -> bool:
    """Each pack holding a file changed since the index read it, read
    again under the library's lock, then its rows still NULL read as
    above. The lock is held for one pack at a time, so what waits for it
    waits for one pack; taken by something else in between, the packs
    left are left. False when a Stop came."""
    if hold is None:
        result.changed_left = result.changed
        return True
    names = load_with_override(config.config_path)
    video = settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
    for pack_id in sorted(result.changed_in):
        if is_cancelled(cancel):
            return False
        with hold() as blocked_by:
            if blocked_by is not None:
                result.busy = blocked_by
                return True
            try:
                reading = reconcile.read_pack_again(conn, pack_id, names, prefer_video=video)
            except reconcile.ReadAgainRefused as exc:
                pack = library_db.get_pack(conn, pack_id)
                result.not_read_again.append((pack["display_name"], str(exc)))
                result.changed_left += result.changed_in[pack_id]
                continue
            logger.info("read %s again: %s", packs[pack_id], reading.summary())
            result.read_again += 1
            again = Read()
            if not _read_pack(conn, pack_id, packs[pack_id], again, cancel, None):
                return False
            result.wrong += again.wrong
            result.changed_left += again.changed
    return True


def _answer(path: Path, name: str, size_bytes: int, mtime_ns: int, result: Read) -> str | None:
    """What one row's file calls for, or None when it is left as it was:
    changed since the index read it, gone, or unreadable - each counted."""
    if content_kinds.ext_of(name) not in READ_EXTS:
        return ""
    try:
        seen = os.lstat(path)
        if not library_db.as_indexed(seen, size_bytes, mtime_ns):
            result.changed += 1
            return None
        head = content_kinds.read_head(path)
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.gone += 1
        else:
            result.unreadable += 1
            result.access.add(path, exc, doing="read")
        return None
    return content_kinds.content_ext(name, head, size_bytes, path)


# --- the list, and the press ----------------------------------------------


#: What the page calls what a file's bytes are, by the extension they
#: call for.
_WORDS = {
    "png": "a PNG picture",
    "jpg": "a JPEG picture",
    "gif": "a GIF picture",
    "webp": "a WebP picture",
    "pdf": "a PDF document",
    "psd": "a Photoshop document",
    "mp4": "an MP4 video",
    "mov": "a QuickTime video",
    "avi": "an AVI video",
    "wmv": "a Windows Media video",
    "mpg": "an MPEG video",
    "zip": "a zip archive",
    "rar": "a RAR archive",
    "7z": "a 7-Zip archive",
    "3mf": "a 3MF model",
    "stl": "an STL model",
    "lys": "a Lychee scene",
    "chitubox": "a Chitubox project",
    "lwo": "a LightWave object",
    "blend": "a Blender file",
    "gcode": "a gcode file",
    "ctb": "a sliced Chitubox file",
    "cbddlp": "a sliced resin file",
    "url": "a web shortcut",
    "obj": "an OBJ model",
    "fbx": "an FBX model",
    "glb": "a binary glTF model",
    "ply": "a PLY model",
    "step": "a STEP model",
    "dae": "a Collada model",
    "wrl": "a VRML model",
}

#: Pictures must decode before a rename (architecture.md, "Mislabeled
#: files"): eight bytes are a weaker statement than Pillow's.
_MUST_DECODE = frozenset({"png", "jpg", "gif", "psd"})


@dataclass(frozen=True)
class Wrong:
    """One file whose extension is wrong, and the name it gets - or, with
    `copy_of`, the copy of the file beside it under that name, removed."""

    pack_id: int
    pack: str
    #: Its path inside the pack, as it is now.
    old: str
    new_name: str
    #: The extension its bytes call for.
    ext: str
    size_bytes: int
    mtime_ns: int
    pack_dir: Path
    copy_of: str = ""

    @property
    def what(self) -> str:
        return _WORDS.get(self.ext, f"a .{self.ext} file")

    @property
    def is_model(self) -> bool:
        """Whether its name counts it as a model and its new name does
        not: its row goes. A model renamed as another model format, an STL
        named `.3mf`, keeps its row."""
        return (
            content_kinds.counted_ext(self.old.rsplit("/", 1)[-1]) in MODEL_EXTS
            and content_kinds.counted_ext(self.new_name) not in MODEL_EXTS
        )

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
    found: tuple[Wrong, ...]

    @property
    def to_rename(self) -> list[Wrong]:
        return [w for w in self.found if not w.copy_of]

    @property
    def to_remove(self) -> list[Wrong]:
        return [w for w in self.found if w.copy_of]

    @property
    def packs(self) -> int:
        return len({w.pack_id for w in self.to_rename})

    @property
    def models(self) -> int:
        return sum(w.is_model for w in self.to_rename)

    @property
    def by_pack(self) -> list[tuple[int, str, list[Wrong]]]:
        return _by_pack(self.to_rename)

    @property
    def work_by_pack(self) -> list[tuple[int, str, list[Wrong]]]:
        return _by_pack(list(self.found))

    @property
    def fingerprint(self) -> str:
        """What the job is held to: the index's own list, so no look's
        moment."""
        return look_records.fingerprint(None, [f"{w.pack_id}\0{w.old}\0{w.new_name}\0{w.copy_of}" for w in self.found])


def _by_pack(found: list[Wrong]) -> list[tuple[int, str, list[Wrong]]]:
    packs = []
    for pack_id, group in groupby(found, key=lambda w: w.pack_id):
        items = list(group)
        packs.append((pack_id, items[0].pack, items))
    return packs


def _free_name(stem: str, ext: str, taken: set[str]) -> str:
    """`stem.ext`, or `stem (2).ext` and on, the first `taken` - case
    folded, as a Windows computer sees the share - does not hold."""
    candidate, number = f"{stem}.{ext}", 2
    while candidate.casefold() in taken:
        candidate = f"{stem} ({number}).{ext}"
        number += 1
    return candidate


def listed(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> Listing:
    """Every file of `library`'s packs whose bytes call for another
    extension, from the content index alone - the rows its partial index
    holds - with the name each gets. A pack marked gone is left out."""
    packs = {
        row["id"]: (Path(row["stl_out_path"]), row["display_name"])
        for row in conn.execute(
            "SELECT id, stl_out_path, display_name FROM packs WHERE folder_id = ? AND missing_since IS NULL",
            (library.id,),
        )
    }
    rows: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT f.pack_id, f.relative_path, f.size_bytes, f.mtime_ns, f.sha256, f.content_ext "
        "FROM pack_files f JOIN packs p ON p.id = f.pack_id "
        "WHERE f.content_ext <> '' AND p.folder_id = ? AND p.missing_since IS NULL",
        (library.id,),
    ):
        rows.setdefault(row["pack_id"], []).append(row)
    found: list[Wrong] = []
    for pack_id in sorted(rows, key=lambda i: (packs[i][1].casefold(), i)):
        pack_dir, pack_name = packs[pack_id]
        taken, contents = lost_extensions.names_in(conn, pack_id)
        for row in sorted(rows[pack_id], key=lambda r: r["relative_path"]):
            folder, _, name = row["relative_path"].rpartition("/")
            ext = row["content_ext"]
            stem = name.rsplit(".", 1)[0] if "." in name else name
            plain = f"{stem}.{ext}"
            twin = contents.get(f"{folder}/{plain}".lstrip("/").casefold())
            copy_of = twin[0].rsplit("/", 1)[-1] if twin is not None and twin[1] == row["sha256"] else ""
            if copy_of:
                chosen = plain
            else:
                chosen = _free_name(stem, ext, {n for p, n in taken if p == folder})
                taken.add((folder, chosen.casefold()))
            found.append(
                Wrong(
                    pack_id,
                    pack_name,
                    row["relative_path"],
                    chosen,
                    ext,
                    row["size_bytes"],
                    row["mtime_ns"],
                    pack_dir,
                    copy_of,
                )
            )
    return Listing(library.id, tuple(found))


def fingerprint_of(lost: lost_extensions.Listing, wrong: Listing, dated: future_dates.Listing) -> str:
    """What the Extensions and dates page's one press is held to: its
    three lists."""
    return look_records.fingerprint(None, (lost.fingerprint, wrong.fingerprint, dated.fingerprint))


def button_of(lost: lost_extensions.Listing, wrong: Listing, dated: future_dates.Listing) -> str:
    """What the page's one button says, and the job's summary repeats."""
    if dated.found:
        return "Correct them" if lost.found or wrong.found else "Correct the dates"
    if lost.to_rename and wrong.to_rename:
        return "Rename them"
    if lost.to_rename:
        return "Add the extensions"
    if wrong.to_rename:
        return "Change the extensions"
    removed = len(lost.to_remove) + len(wrong.to_remove)
    return "Remove it" if removed == 1 else "Remove them"


def correct_them(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[lost_extensions.Added], None] | None = None,
) -> lost_extensions.Added:
    """The Extensions and dates page's one press: what its three lists
    showed, held to `fingerprint`, a pack at a time - the files dated in
    the future first (execution/future_dates.py), then the files without
    an extension (lost_extensions.work_through) and the ones with the
    wrong one, each held to the date it has now. Refused with
    lost_extensions.AddRefused, before anything is changed, when the
    library is not there, may not be written, or its lists are not the
    ones the page showed. A Stop is honoured between packs."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise lost_extensions.AddRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "renamed")
        except library_folders.WriteRefused as exc:
            raise lost_extensions.AddRefused(str(exc)) from exc
        lost = lost_extensions.lost_extensions(conn, library)
        wrong = listed(conn, library)
        dated = future_dates.listed(conn, library)
        if fingerprint_of(lost, wrong, dated) != fingerprint:
            raise lost_extensions.AddRefused(
                "The library has changed since the page was drawn: look at the list again."
            )
        result = lost_extensions.Added(
            total=len(lost.found) + len(wrong.found) + len(dated.found),
            button=button_of(lost, wrong, dated),
            dates_listed=len(dated.found),
        )

        def visited() -> None:
            result.visited += 1
            if on_progress is not None:
                on_progress(result)

        reached, retimed = future_dates.correct(
            conn, dated, who, result.dates, result.kept, result.access, cancel=cancel, visited=visited
        )
        # A file of both lists was looked at as the index read it; its date
        # is the tool's own now, and its rename is held to that.
        if retimed:
            lost = replace(lost, found=tuple(_redated(f, retimed) for f in lost.found))
            wrong = replace(wrong, found=tuple(_redated(w, retimed) for w in wrong.found))
        result.finished = (
            reached
            and lost_extensions.work_through(conn, config, lost, who, result, cancel=cancel, on_progress=on_progress)
            and _work_through(conn, config, wrong, who, result, cancel=cancel, on_progress=on_progress)
        )
    finally:
        conn.close()
    result.access.log_summary("the library")
    return result


def _redated(item, retimed: dict[tuple[int, str], int]):
    """`item`, a file of the step's other lists, with the date the press
    gave it, when it gave it one."""
    stamp = retimed.get((item.pack_id, item.old))
    return item if stamp is None else replace(item, mtime_ns=stamp)


def _work_through(
    conn: sqlite3.Connection,
    config: Config,
    listing: Listing,
    who: str,
    result: lost_extensions.Added,
    *,
    cancel: threading.Event | None,
    on_progress: Callable[[lost_extensions.Added], None] | None,
) -> bool:
    """The wrong ones, a pack at a time, each pack that changed read again
    after: a picture is a cover candidate, and the pack's models are its
    models. True when it reached the end."""
    marketing_db = load_with_override(config.config_path)
    prefer_video = settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
    for pack_id, pack_name, items in listing.work_by_pack:
        if is_cancelled(cancel):
            return False
        changed = False
        for item in items:
            done = _remove_copy(conn, item, who, result) if item.copy_of else _change(conn, item, who, result)
            changed = done or changed
            result.visited += 1
            if on_progress is not None:
                on_progress(result)
        if changed:
            try:
                reading = reconcile.read_pack_again(conn, pack_id, marketing_db, prefer_video=prefer_video)
                result.packs_read += 1
                logger.info(
                    "%s read %s again after changing extensions: %s", who, items[0].pack_dir, reading.summary()
                )
            except RuntimeError as exc:
                result.kept.append((pack_name, f"renamed, but not read again: {exc}"))
    return True


def _looked_at_again(item: Wrong, result: lost_extensions.Added) -> bool:
    """The file on the share is still the one the page listed, still the
    kind it said, and - a picture - still decodes. False, with why in
    `result.kept`, when not."""
    where = f"{item.pack}/{item.old}"
    try:
        found = os.lstat(item.path)
        head = content_kinds.read_head(item.path)
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.kept.append((where, "it is no longer there"))
        else:
            result.kept.append((where, result.access.add(item.path, exc, doing="read")))
        return False
    if not library_db.as_indexed(found, item.size_bytes, item.mtime_ns):
        result.kept.append((where, "it changed since the page was drawn"))
        return False
    if content_kinds.content_ext(item.path.name, head, found.st_size, item.path) != item.ext:
        result.kept.append((where, "it is no longer what the page said"))
        return False
    if item.ext in _MUST_DECODE and not mislabeled.decodes(item.path):
        result.kept.append((where, f"it starts like {item.what} but will not open as one"))
        return False
    return True


def _person_kept(conn: sqlite3.Connection, item: Wrong, result: lost_extensions.Added) -> bool:
    """A model someone printed, turned, marked, put on a printer or
    printed from is kept as it is when its row would go with its name. A
    model renamed as another model format keeps its row, and so all of
    that."""
    if not item.is_model and not item.copy_of:
        return False
    row = conn.execute(
        "SELECT id FROM models WHERE pack_id = ? AND relative_path = ?", (item.pack_id, item.old)
    ).fetchone()
    done = handover.did_to_model(conn, row[0]) if row is not None else ""
    if done:
        result.kept.append((f"{item.pack}/{item.old}", f"renaming it would lose {done}"))
    return bool(done)


def _change(conn: sqlite3.Connection, item: Wrong, who: str, result: lost_extensions.Added) -> bool:
    """One file looked at again, renamed on the share and its rows after:
    a models row it had goes, with its thumbnail. A rename the rows
    refuse is undone. False when it was left as it is, and why is in
    `result.kept`."""
    where = f"{item.pack}/{item.old}"
    if not _looked_at_again(item, result) or _person_kept(conn, item, result):
        return False
    source = item.path
    target = source.with_name(item.new_name)
    try:
        beside = {name.casefold() for name in os.listdir(source.parent)}
    except OSError as exc:
        result.kept.append((where, result.access.add(source.parent, exc, doing="list")))
        return False
    if item.new_name.casefold() in beside:
        result.kept.append((where, f"a file called “{item.new_name}” is already there"))
        return False
    why = f"The file is {item.what}, and the extension said otherwise."
    with change_list.making(change_list.RENAMED, change_list.FILE, source, became=target, why=why) as change:
        try:
            os.rename(source, target)
        except OSError as exc:
            if access_problems.is_absent(exc):
                result.kept.append((where, "it is no longer there"))
            else:
                refused = result.access.add(source, exc, doing="rename")
                result.kept.append((where, f"it could not be renamed: {refused}"))
            return False
        was_model = conn.execute(
            "SELECT 1 FROM models WHERE pack_id = ? AND relative_path = ?", (item.pack_id, item.old)
        ).fetchone()
        try:
            library_db.rename_in_pack(conn, item.pack_id, item.old, item.new)
        except Exception:
            os.rename(target, source)
            raise
        change.done()
    if was_model is not None and content_kinds.counted_ext(item.new_name) not in MODEL_EXTS:
        library_db.delete_model(conn, item.pack_id, item.new)
        result.no_longer_models += 1
    library_db.set_content_ext(conn, item.pack_id, item.new, "")
    logger.info("%s changed an extension: %s -> %s (%s)", who, source, target.name, item.what)
    result.changed.append((where, item.new_name))
    if os.path.lexists(source):
        left = deletions.remove_left_behind(source, target)
        if left.different:
            result.left_behind.append(where)
    return True


def _remove_copy(conn: sqlite3.Connection, item: Wrong, who: str, result: lost_extensions.Added) -> bool:
    """One copy of the file beside it under its new name, removed with its
    rows: kept when either changed, when they are no longer the same
    bytes read whole, when a cover or a print names it, or when a person
    did something to the model it was counted as."""
    where = f"{item.pack}/{item.old}"
    if not _looked_at_again(item, result) or _person_kept(conn, item, result):
        return False
    try:
        beside = os.lstat(item.twin)
    except OSError as exc:
        if access_problems.is_absent(exc):
            result.kept.append((where, f"“{item.copy_of}” beside it is no longer there"))
        else:
            result.kept.append((where, result.access.add(item.twin, exc, doing="read")))
        return False
    if not stat.S_ISREG(beside.st_mode) or not content_kinds.same_bytes(item.path, item.twin):
        result.kept.append((where, f"it is no longer the same file as “{item.copy_of}” beside it"))
        return False
    if conn.execute(
        "SELECT 1 FROM pack_covers WHERE pack_id = ? AND ? IN (relative_path, video_path) LIMIT 1",
        (item.pack_id, item.old),
    ).fetchone() or conn.execute("SELECT 1 FROM print_jobs WHERE path = ? LIMIT 1", (str(item.path),)).fetchone():
        result.kept.append((where, "a cover or a print names it"))
        return False
    why = f"the same file as {item.copy_of} beside it, under the name it would get"
    listed = f"The same file as {item.twin.name}, in the same folder."
    with deletions.deleting(
        who, item.path.parent, str(item.path.parent), str(item.path), why, listed=listed
    ) as going:
        removal = going.file(item.path.name)
    if not removal.done:
        result.kept.append((where, f"it could not be removed: {removal.describe()}"))
        return False
    model = conn.execute("SELECT 1 FROM models WHERE pack_id = ? AND relative_path = ?", (item.pack_id, item.old))
    if model.fetchone():
        library_db.delete_model(conn, item.pack_id, item.old)
        result.no_longer_models += 1
    library_db.forget_pack_files(conn, item.pack_id, [item.old])
    result.removed.append((where, item.copy_of))
    return True
