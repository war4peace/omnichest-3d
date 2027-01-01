"""Junk in a library: files nobody needs, and packs holding no model, as each library's options say.

**Junk is** what Windows leaves (`Thumbs.db`, `desktop.ini`), what a Mac leaves once a Windows tool
has taken its dot (`DS_Store`, `_DS_Store`, and a file's Finder data under `_name`), unfinished
downloads and temporary files (`.crdownload`, `.part`, `.tmp`, `~$name`), and Blender's own backups
(`.blend1`) - and an OBJ's material file no model uses (`.mtl`). **Web shortcuts** (`.url`, `.lnk`)
are an option the admin chooses: some users save them by hand, to the pages their models came from.
**What other programs leave** is junk too: Sound Forge's waveform files (`.sfk`) and the settings
Orynt3D writes into each folder it scans (`config.orynt3d`). **A pack holding no model** is an
option too - delete it, list it, keep it - and a folder with no model inside a pack that has models
is never touched. Deleted, it holds only pictures, documents, videos, programs and junk. A label
printer's files are documents. Anything else - an archive, a file with no extension - keeps it on
the list to review. **The options are per library** (schema 52), saved as they are switched.

**The name says what to look at; the content says what goes**, as the sweep of a Mac's files does:
confirmed() reads each file's first bytes. An unfinished download has no header of its own and goes
by its name. A file whose content is not what its name says is kept, and named. A Mac's Finder data
under `_name` is told by its content alone, whatever its extension says (proven_kind()): a name
starting with `_` says nothing by itself, and `_Grout.url` is a shortcut's Finder data, not a
shortcut. One library held 1,365 such files, 1,176 of them counted as models - 4 KB copies of
nothing, named `_Base_1.stl`.

**Looked for by a job, kept as a record** (look_for_junk(), save(), load()): reading the first bytes
of every file whose name looks like junk is a minute and more over a cold share, which no page pays.
The page draws from the record, and switching an option filters it at once. **Packs holding no model
come from the database** when the page is drawn (listing()). **The removal does only what the page
showed** (remove_junk()): it makes the list again from the record and the options and refuses one
whose fingerprint differs. Each file is looked at again - its size and time, and its content -
before it goes; each pack holding no model is walked again, and kept when anything in it is not a
picture, a document or junk; then it goes as Delete pack takes a pack (execution/pack_deletion.py).
A file that is a model whose person did something to it - a printed status, a printer, a turn, a
mark, a print - is kept. **The record is written again without what the removal took**: a file the
removal took has no row left, but an empty folder had none to begin with, so without it the page
went on listing every folder the removal took, and a second press logged each one removed again. A
recorded file or folder already gone leaves the record too, and is neither logged nor counted as
removed.

**Empty folders are junk too, and no folder is left empty**. The removal takes each folder it
empties, up to the pack's own and never that (deletions.remove_emptied_folders), as Delete files and
the sweep on the way in do. And a kind of its own, *empty folders*, on by default: the look walks
each pack - the index cannot see a folder with no file - and records each folder inside it with no
file anywhere below, the topmost of such a tree; the removal walks each again and removes it only
while it is still empty.

**A preview this tool left half-written is a partial file too**. A preview is written under a
dot-name ending `.partial` in `_img_` and renamed into place, a video's poster frame under its own
name and `.partial`; a worker killed mid-write has its leftover removed at once
(execution/thumbnailing.py), but a power cut, or a kill of the whole server, left it for good, and
the index leaves `_img_` out, so no look saw it. The walk for empty folders names each one
(half_written_preview()), only once it is an hour old, so a running backfill's is never listed, and
never one the index holds, which an archive carried in. The removal takes it as it takes any junk
file: still a file of the size and time the look found.

**A refresh's look walks no pack again**. A library's refresh walks every pack folder in its first
stage, and the look its Clean-up checks stage runs takes the empty folders and half-written previews
from that walk (Walks), as the Mac leftovers are taken from it: a second walk cost an hour in a
library of 11,261 packs. A pack that walk did not see - one a Run brought in while the stages after
Covers read - is walked as before, and so is every pack in the look the Junk step's own Refresh
starts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import groupby
from pathlib import Path, PurePosixPath

from omnichest3d import (
    access_problems,
    change_list,
    content_kinds,
    deletions,
    file_head,
    library_db,
    library_folders,
    settings,
)
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import ARCHIVE_EXTS, IMG_FOLDER_NAME, MODEL_EXTS, PRINT_FILE_EXTS, VIDEO_SIDECAR_EXTS
from omnichest3d.execution import look_records, pack_deletion
from omnichest3d.execution.folder_compaction import PICTURE_EXTS
from omnichest3d.execution.pack_scan import PackScan
from omnichest3d.execution.read_ahead import ReadAhead
from omnichest3d.library_db import handover
from omnichest3d.macos_metadata import (
    APPLEDOUBLE_MAGIC,
    APPLESINGLE_MAGIC,
    FINDER_STATE_MAGIC,
    is_macos_metadata_path,
)

logger = logging.getLogger(__name__)

#: The import slot's jobs.
JUNK_LOOK_ACTION = "junk_looking"
JUNK_REMOVE_ACTION = "junk_removing"

#: How much of a file is read to say what it is.
HEAD_BYTES = 4096

#: A file's Finder data is a few kilobytes; one larger is not looked at.
MAC_FORK_LIMIT = 64 * 1024

#: How much of an OBJ is read for the material files it names: every
#: `mtllib` line in two libraries' 6,714 OBJs sat in its first ten.
OBJ_HEAD_BYTES = 16 * 1024


class JunkKind(StrEnum):
    WINDOWS = "windows"
    MAC = "mac"
    #: What other programs leave beside a pack's files.
    PROGRAMS = "program_leftovers"
    UNFINISHED = "unfinished"
    BACKUPS = "backups"
    SHORTCUTS = "shortcuts"
    MATERIALS = "materials"
    #: A folder inside a pack with no file anywhere in it.
    EMPTY_FOLDERS = "empty_folders"


#: Switched on for a library nobody has set: everything that counts as
#: junk; shortcuts are kept until an admin says otherwise.
DEFAULT_KINDS = (
    JunkKind.WINDOWS,
    JunkKind.MAC,
    JunkKind.PROGRAMS,
    JunkKind.UNFINISHED,
    JunkKind.BACKUPS,
    JunkKind.MATERIALS,
    JunkKind.EMPTY_FOLDERS,
)

#: A kind's switch on the Junk page: a short name, and what it covers in
#: `KIND_HELP`.
KIND_LABELS = {
    JunkKind.WINDOWS: "Windows leftovers",
    JunkKind.MAC: "Mac leftovers",
    JunkKind.PROGRAMS: "Program leftovers",
    JunkKind.UNFINISHED: "Partial files",
    JunkKind.BACKUPS: "Blender backups",
    JunkKind.SHORTCUTS: "Web shortcuts: .url, .lnk",
    JunkKind.MATERIALS: "Unused materials",
    JunkKind.EMPTY_FOLDERS: "Empty folders",
}

#: What a switch covers, shown while the pointer is over it. A kind not
#: here says all it needs in its name.
KIND_HELP = {
    JunkKind.WINDOWS: "Thumbs.db, desktop.ini",
    JunkKind.MAC: "DS_Store, Finder data",
    JunkKind.PROGRAMS: "Sound Forge's .sfk waveform files, Orynt3D's config.orynt3d settings",
    JunkKind.UNFINISHED: (
        "Unfinished downloads and temporary files: .crdownload, .part, .tmp, ~$name, "
        "and a preview this tool left half-written"
    ),
    JunkKind.MATERIALS: "An OBJ model's material file that no model uses: .mtl",
}


#: A kind's files in a sentence, one and several: what the look's summary
#: says of a kind the library keeps.
KIND_FILES = {
    JunkKind.WINDOWS: ("a file Windows leaves", "files Windows leaves"),
    JunkKind.MAC: ("a file a Mac leaves", "files a Mac leaves"),
    JunkKind.PROGRAMS: ("a file another program leaves", "files other programs leave"),
    JunkKind.UNFINISHED: ("an unfinished download or temporary file", "unfinished downloads or temporary files"),
    JunkKind.BACKUPS: ("a Blender backup", "Blender backups"),
    JunkKind.SHORTCUTS: ("a web shortcut", "web shortcuts"),
    JunkKind.MATERIALS: ("a material file no model uses", "material files no model uses"),
    JunkKind.EMPTY_FOLDERS: ("an empty folder", "empty folders"),
}


#: A kind's name in the Junk page's table, one row's: its switch's name.
KIND_SHORT = {
    JunkKind.WINDOWS: "Windows leftover",
    JunkKind.MAC: "Mac leftover",
    JunkKind.PROGRAMS: "Program leftover",
    JunkKind.UNFINISHED: "Partial file",
    JunkKind.BACKUPS: "Blender backup",
    JunkKind.SHORTCUTS: "Web shortcut",
    JunkKind.MATERIALS: "Unused material",
    JunkKind.EMPTY_FOLDERS: "Empty folder",
}

#: A kind in a word, for the log and the run's journal ("named like
#: Windows junk", "3 junk files removed (2 Windows, 1 Mac)").
KIND_WORD = {
    JunkKind.WINDOWS: "Windows",
    JunkKind.MAC: "Mac",
    JunkKind.PROGRAMS: "Program",
    JunkKind.UNFINISHED: "Unfinished",
    JunkKind.BACKUPS: "Backup",
    JunkKind.SHORTCUTS: "Shortcut",
    JunkKind.MATERIALS: "Material",
    JunkKind.EMPTY_FOLDERS: "Empty folder",
}


class Modelless(StrEnum):
    DELETE = "delete"
    REVIEW = "review"
    KEEP = "keep"


DEFAULT_MODELLESS = Modelless.REVIEW

MODELLESS_LABELS = {
    Modelless.DELETE: "Delete them",
    Modelless.REVIEW: "List them",
    Modelless.KEEP: "Keep them",
}

#: Documents: what a pack holding no model may hold and still be deleted
#: by the option, as it may pictures, videos and programs, and what goes
#: with a pack another pack holds whole. A label printer's labels are
#: documents (`.lbx`, Brother P-touch).
DOCUMENT_EXTS = frozenset(
    {"txt", "pdf", "html", "htm", "mhtml", "url", "lnk", "md", "doc", "docx", "rtf", "nfo", "ini", "json",
     "xml", "csv", "odt", "xls", "xlsx", "lbx"}
)

#: Videos and programs, which a pack holding no model may hold and still
#: be deleted: a turntable or a showcase of a model that is not there,
#: an installer, a crack's library.
VIDEO_EXTS = frozenset(VIDEO_SIDECAR_EXTS)
PROGRAM_EXTS = frozenset({"exe", "msi", "dll", "bat", "cmd"})

#: What other programs leave, by its extension.
PROGRAM_LEFTOVER_EXTS = frozenset({"sfk", "orynt3d"})

_BLEND_BACKUP = re.compile(r"blend\d+")

#: What this tool writes in an `_img_` folder before its rename: a
#: preview, `.<name>.<8 random characters>.partial` (thumbnailing.
#: _write_preview, tempfile.mkstemp), and a video's poster frame,
#: `<name>.poster.jpg.partial` (covers.py).
_HALF_WRITTEN = re.compile(r"\..+\.[a-z0-9_]{8}\.partial|.+\.poster\.jpg\.partial")

#: How old a half-written preview is before a look names it: a preview is
#: written and renamed within a second, so one an hour old is no running
#: backfill's, whatever the two clocks say.
HALF_WRITTEN_AGE_NS = 3600 * 1_000_000_000
_INI_SECTION = re.compile(r"^\s*\[[^\]\r\n]+\]", re.MULTILINE)


def kinds_of(library: library_folders.LibraryFolder) -> frozenset[JunkKind]:
    """The kinds switched on in `library`."""
    if library.junk_rules is None:
        return frozenset(DEFAULT_KINDS)
    chosen = set()
    for value in json.loads(library.junk_rules):
        try:
            chosen.add(JunkKind(value))
        except ValueError:
            continue
    return frozenset(chosen)


def modelless_of(library: library_folders.LibraryFolder) -> Modelless:
    try:
        return Modelless(library.modelless_packs) if library.modelless_packs else DEFAULT_MODELLESS
    except ValueError:
        return DEFAULT_MODELLESS


def switch_kind(conn: sqlite3.Connection, library: library_folders.LibraryFolder, kind: JunkKind, on: bool) -> None:
    library_db.switch_library_folder_junk_kind(conn, library.id, kind.value, on, [k.value for k in DEFAULT_KINDS])


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[1].lower() if "." in name.lstrip(".") else ""


def kind_of(name: str, size: int) -> JunkKind | None:
    """The kind of junk a file's name says it may be - its content
    decides (confirmed()) - or None."""
    lower = name.lower()
    if lower in ("thumbs.db", "desktop.ini"):
        return JunkKind.WINDOWS
    if lower in ("ds_store", "_ds_store"):
        return JunkKind.MAC
    if lower.startswith("~$"):
        return JunkKind.UNFINISHED
    ext = _ext(name)
    if ext in ("crdownload", "part", "tmp"):
        return JunkKind.UNFINISHED
    if _BLEND_BACKUP.fullmatch(ext):
        return JunkKind.BACKUPS
    if ext in ("url", "lnk"):
        return JunkKind.SHORTCUTS
    if ext == "mtl":
        return JunkKind.MATERIALS
    if ext in PROGRAM_LEFTOVER_EXTS:
        return JunkKind.PROGRAMS
    if name.startswith("_") and size <= MAC_FORK_LIMIT:
        return JunkKind.MAC
    return None


def half_written_preview(relative_path: str) -> bool:
    """Whether the file at `relative_path` in a pack is a preview this
    tool began and never renamed into place: named as one is written, in
    an `_img_` folder."""
    parts = relative_path.split("/")
    return IMG_FOLDER_NAME in parts[:-1] and _HALF_WRITTEN.fullmatch(parts[-1]) is not None


def _is_finder_data(head: bytes) -> bool:
    return head[:8] == FINDER_STATE_MAGIC or head[:4] in (APPLEDOUBLE_MAGIC, APPLESINGLE_MAGIC)


def _text(head: bytes) -> str:
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return head.decode("utf-16", errors="replace")
    return head.decode("utf-8-sig", errors="replace")


def confirmed(name: str, kind: JunkKind, head: bytes) -> bool:
    """Whether a file named `name`, whose first bytes are `head`, is the
    junk its name says."""
    lower = name.lower()
    if kind is JunkKind.WINDOWS:
        if lower == "thumbs.db":
            return head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        # A section, or nothing at all - only white space once a
        # byte-order mark is passed over, and the whole file read (some
        # files are `FF FE` alone).
        text = _text(head)
        return _INI_SECTION.search(text) is not None or (len(head) < HEAD_BYTES and not text.strip())
    if kind is JunkKind.MAC:
        return _is_finder_data(head)
    if kind is JunkKind.BACKUPS:
        return head[:7] == b"BLENDER" or head[:2] == b"\x1f\x8b" or head[:4] == b"\x28\xb5\x2f\xfd"
    if kind is JunkKind.SHORTCUTS:
        if _ext(name) == "lnk":
            return head[:4] == b"L\x00\x00\x00"
        return "[internetshortcut]" in _text(head).lower()
    if kind is JunkKind.MATERIALS:
        # Text: material definitions, or only comments - Blender writes
        # `# Material Count: 0` for a mesh with none - or nothing at all.
        if b"\x00" in head:
            return False
        text = _text(head).lower()
        return not text.strip() or "newmtl" in text or text.lstrip().startswith("#")
    if kind is JunkKind.PROGRAMS:
        # Sound Forge's peak file starts SFPK; Orynt3D's settings are a
        # JSON object - every one of the 26 in Models starts {"version":4.
        if _ext(name) == "sfk":
            return head[:4] == b"SFPK"
        return b"\x00" not in head and _text(head).lstrip().startswith("{")
    return True  # unfinished: no header of its own


def needs_context(kind: JunkKind) -> bool:
    """Whether a file of `kind` is junk only by what is around it, which
    its name and content cannot say: an OBJ's material file goes only
    when no model uses it (MaterialUse)."""
    return kind is JunkKind.MATERIALS


def _named_mac(name: str) -> bool:
    return name.lower() in ("ds_store", "_ds_store")


def may_be_a_fork(name: str, kind: JunkKind, size: int) -> bool:
    """Whether a file its name calls `kind` may be a Mac's Finder data
    instead: a `_name` of MAC_FORK_LIMIT or less, whatever its extension
    says. Such a file is read even when `kind` is switched off, or a
    model is beside it."""
    return kind is not JunkKind.MAC and name.startswith("_") and size <= MAC_FORK_LIMIT


def proven_kind(name: str, kind: JunkKind, size: int, head: bytes) -> JunkKind | None:
    """The junk a file named like `kind`, of `size` bytes, is by its first
    bytes `head` - `kind`, or a Mac's - or None when it is not junk.

    A `_name` holding a Mac's Finder data is a Mac's whatever its extension
    says: three `_Guardians of the Garden Ravager Grout ….url` in one library
    were a shortcut's Finder data, its dot lost, and were kept as shortcuts
    that were not ones."""
    if may_be_a_fork(name, kind, size) and _is_finder_data(head):
        return JunkKind.MAC
    return kind if confirmed(name, kind, head) else None


_MTLLIB = re.compile(r"^[ \t]*mtllib[ \t]+([^\r\n]+)", re.MULTILINE)


def mtllib_names(head: bytes) -> set[str]:
    """The material files an OBJ's first bytes name, by file name, case
    folded. A `mtllib` line may name several separated by spaces, and a
    name may hold a space - `mtllib Kneeling monk for OBJ.mtl` - so both
    readings count. Read as `desktop.ini` is (_text): a byte-order mark
    a Windows editor puts first is passed over, and a UTF-16 file read
    as one - else a `mtllib` on the first line, where exporters put it,
    names nothing."""
    names: set[str] = set()
    for match in _MTLLIB.finditer(_text(head)):
        rest = match.group(1).strip().replace("\\", "/")
        names.add(rest.rsplit("/", 1)[-1].casefold())
        names.update(part.rsplit("/", 1)[-1].casefold() for part in rest.split())
    return names


class MaterialUse:
    """Whether an OBJ's material file in one pack - or one download - is
    used, from every path in it: a material file stays when a model is
    beside it, when an OBJ anywhere in it names it on a `mtllib` line
    (two libraries keep 2,558 in a folder of their own, `MTL/`, away
    from the OBJs that name them), or when it holds an archive at all,
    which may hold the model that uses it. The OBJs are read only when a
    material file needs them, and once."""

    def __init__(self, root: Path, paths: Iterable[str]) -> None:
        self._model_folders: set[str] = set()
        self._objs: list[Path] = []
        self._archive = False
        for relative_path in paths:
            folder, _, name = relative_path.rpartition("/")
            ext = _ext(name)
            if ext in MODEL_EXTS:
                self._model_folders.add(folder)
            if ext == "obj":
                self._objs.append(root / relative_path)
            if ext in ARCHIVE_EXTS:
                self._archive = True
        self._named: set[str] | None = None
        self._unread = False

    @classmethod
    def walked(cls, root: Path) -> MaterialUse:
        """From the folder itself."""
        paths = []
        for top, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d != IMG_FOLDER_NAME]
            base = Path(top).relative_to(root).as_posix()
            paths.extend(name if base == "." else f"{base}/{name}" for name in names)
        return cls(root, paths)

    def kept_because(self, relative_path: str, *, read: bool = True) -> str:
        """Why the material file at `relative_path` stays, or "" when no
        model uses it - or, `read` False, when its paths alone do not say
        that one does, no OBJ read."""
        folder, _, name = relative_path.rpartition("/")
        if folder in self._model_folders:
            return "a model is beside it"
        if self._archive:
            return "its pack holds an archive, which may hold the model that uses it"
        if not read:
            return ""
        named = self._read_objs()
        if name.casefold() in named:
            return "an OBJ in its pack names it"
        if self._unread:
            return "an OBJ in its pack could not be read"
        return ""

    def _read_objs(self) -> set[str]:
        if self._named is None:
            self._named = set()
            for path in self._objs:
                try:
                    self._named |= mtllib_names(file_head.read_head(path, OBJ_HEAD_BYTES))
                except OSError as exc:
                    if not access_problems.is_absent(exc):
                        self._unread = True
        return self._named


def empty_folders(
    pack_dir: Path,
    unreadable: list[OSError] | None = None,
    half_written: list[tuple[str, int, int]] | None = None,
) -> list[tuple[str, int]]:
    """The folders inside `pack_dir` with no file anywhere below them, as
    (path in the pack, its time), the topmost of each such tree: its
    empty folders go with it. Never the pack's own folder. A link, or
    anything that is not a folder, is something in a folder; a folder
    that cannot be read is not empty, and is added to `unreadable`. So is
    a folder named in no UTF-8, which no record can hold, and nothing
    below one is named: a pack's walk leaves it out alike
    (pack_scan.scan_pack), so that both say the same.

    Given `half_written`, the same walk adds each preview this tool left
    half-written (half_written_preview()) to it, as (path in the pack,
    size, time as the index keeps one): the index leaves `_img_` out, so
    only a walk finds them."""
    empty: dict[str, int] = {}
    failed: list[OSError] = []
    for top, dirs, names in os.walk(pack_dir, topdown=False, onerror=failed.append):
        here = Path(top)
        if here == pack_dir:
            continue
        relative = here.relative_to(pack_dir).as_posix()
        if not access_problems.nameable(relative):
            continue
        if half_written is not None:
            _half_written_in(here, relative, names, half_written, failed)
        if names or any(os.path.islink(here / d) or (here / d).relative_to(pack_dir).as_posix() not in empty
                        for d in dirs):
            continue
        try:
            empty[relative] = os.lstat(here).st_mtime_ns
        except OSError as exc:
            failed.append(exc)
    unread = {Path(exc.filename).relative_to(pack_dir).as_posix() for exc in failed if exc.filename}
    # A folder holding one that could not be read is not known to be empty.
    keep = {
        folder: mtime
        for folder, mtime in empty.items()
        if not any(u == folder or u.startswith(folder + "/") for u in unread)
    }
    if unreadable is not None:
        unreadable.extend(failed)
    return sorted(
        (folder, mtime) for folder, mtime in keep.items() if str(PurePosixPath(folder).parent) not in keep
    )


def _walk_for_folders(
    pack_dir: Path,
) -> tuple[list[tuple[str, int]], list[tuple[str, int, int]], list[OSError]]:
    """One pack's walk for the look (execution/read_ahead.py): its empty
    folders, its half-written previews, and what could not be read."""
    unreadable: list[OSError] = []
    half_written: list[tuple[str, int, int]] = []
    return empty_folders(pack_dir, unreadable, half_written), half_written, unreadable


def _half_written_in(
    here: Path, relative: str, names: list[str], half_written: list[tuple[str, int, int]], failed: list[OSError]
) -> None:
    """The half-written previews among `names`, the files of the folder
    `here`, at `relative` in its pack. One gone since the folder was
    listed was renamed into place, by a write still running."""
    for name in names:
        path = f"{relative}/{name}"
        if not half_written_preview(path) or not access_problems.nameable(name):
            continue
        try:
            found = os.lstat(here / name)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                failed.append(exc)
            continue
        if stat.S_ISREG(found.st_mode):
            half_written.append((path, *library_db.stamp_of(found.st_size, found.st_mtime_ns)))


@dataclass(frozen=True)
class Walked:
    """What one walk of a pack folder saw that the look would walk the
    folder again for: what empty_folders() finds, less each empty
    folder's time, which the look reads."""

    #: The topmost folders with nothing below them, by their path in the pack.
    empty_folders: tuple[str, ...] = ()
    #: The previews this tool left half-written, as empty_folders() gives
    #: them: (path in the pack, size, time as the index keeps one).
    half_written: tuple[tuple[str, int, int], ...] = ()
    #: Folders the walk could not list, and half-written previews it could
    #: not look at: each logged by the walk already.
    unreadable: int = 0


_SAW_NOTHING = Walked()


def walked_of(scan: PackScan) -> Walked:
    """What `scan`, one walk of a pack folder, saw that the look needs.
    A link is left out, as empty_folders() leaves it."""
    half_written = tuple(
        (f.relative_path, *library_db.stamp_of(f.size_bytes, f.mtime_ns))
        for f in scan.files
        if not f.is_symlink and half_written_preview(f.relative_path)
    )
    unreadable = len(scan.unlistable_dirs) + sum(1 for path in scan.unknown_files if half_written_preview(path))
    if not (scan.empty_folders or half_written or unreadable):
        return _SAW_NOTHING
    return Walked(scan.empty_folders, half_written, unreadable)


class Walks:
    """The pack folders one walk of a library saw, by their path, each with
    what the look needs of it: filled by a refresh's discovery
    (reconcile_library's `on_scan`), and read by the look its Clean-up
    checks stage runs, which then walks only the packs it does not hold.
    Most packs hold nothing, and share one note."""

    def __init__(self) -> None:
        #: When the walk began: a preview is judged half-written by its age
        #: then, as a walk of its own judges it by its age at the look.
        self.started_ns = time.time_ns()
        self.packs: dict[str, Walked] = {}

    def note(self, pack_dir: Path, scan: PackScan) -> None:
        self.packs[str(pack_dir)] = walked_of(scan)


def _timed(pack_dir: Path, folders: Iterable[str], unreadable: list[OSError]) -> list[tuple[str, int]]:
    """The empty folders a walk saw in `pack_dir`, each with its time, as
    empty_folders() gives them. One gone since is left out; one that
    cannot be looked at is added to `unreadable`."""
    timed = []
    for folder in folders:
        try:
            timed.append((folder, os.lstat(pack_dir / folder).st_mtime_ns))
        except OSError as exc:
            unreadable.append(exc)
    return timed


def _absent(path: Path) -> bool:
    """Whether the share has nothing at `path` - not a folder it cannot
    read, which deletions.remove_empty_folder names."""
    try:
        os.lstat(path)
    except OSError as exc:
        return access_problems.is_absent(exc)
    return False


def _read_head(path: Path) -> bytes:
    return file_head.read_head(path, HEAD_BYTES)


# --- the record of a look -----------------------------------------------------------


@dataclass(frozen=True)
class JunkFile:
    pack_id: int
    #: Its path inside the pack.
    path: str
    kind: JunkKind
    size_bytes: int
    mtime_ns: int


@dataclass(frozen=True)
class Record:
    """What the last look found in a library."""

    folder_id: int
    library_path: str
    looked_at: str
    files: tuple[JunkFile, ...]
    #: (pack id, path, kind): named like junk, and not.
    not_junk: tuple[tuple[int, str, JunkKind], ...] = ()
    unreadable: int = 0


def save(config_path: Path, record: Record) -> None:
    look_records.save(
        config_path,
        look_records.JUNK,
        folder_id=record.folder_id,
        library_path=record.library_path,
        looked_at=record.looked_at,
        body={
            "files": [[f.pack_id, f.path, f.kind.value, f.size_bytes, f.mtime_ns] for f in record.files],
            "not_junk": [[pack_id, p, kind.value] for pack_id, p, kind in record.not_junk],
            "unreadable": record.unreadable,
        },
    )


def load(config_path: Path, library: library_folders.LibraryFolder) -> Record | None:
    """The last look's record, or None - none taken, or taken of a path
    the library no longer has (look_records.load)."""

    def decode(looked_at: str, doc: dict) -> Record:
        return Record(
            folder_id=library.id,
            library_path=str(library.path),
            looked_at=looked_at,
            files=tuple(JunkFile(p, rel, JunkKind(k), s, m) for p, rel, k, s, m in doc["files"]),
            not_junk=tuple((p, rel, JunkKind(k)) for p, rel, k in doc.get("not_junk", [])),
            unreadable=int(doc.get("unreadable", 0)),
        )

    return look_records.load(config_path, look_records.JUNK, library, decode)


def forget(config_path: Path, folder_id: int) -> None:
    look_records.forget(config_path, look_records.JUNK, folder_id)


@dataclass
class Looked:
    """What a look did, so far and in the end."""

    total: int = 0
    visited: int = 0
    found: Counter = field(default_factory=Counter)
    #: Named like junk, and their content something else - listed on the
    #: page; part of what is not junk.
    not_junk: int = 0
    unreadable: int = 0
    #: Gone from the share since the index read them.
    gone: int = 0
    #: The kinds the library keeps - switched off on its Junk page when
    #: the look began. The look finds them all, so that switching one on
    #: shows its files at once, and its summary does not call them junk:
    #: a library may keep its web shortcuts.
    kept: frozenset[JunkKind] = frozenset()
    #: Previews this tool left half-written, which the walk for empty
    #: folders finds.
    half_written: int = 0
    #: The packs walked for empty folders, of how many.
    walked: int = 0
    packs: int = 0
    finished: bool = False

    def summary(self) -> str:
        """Every file it looked at, once: the junk, what is of a kind the
        library keeps, the rest that stays - a material file a model
        uses, a `_name` that is no Mac's, a file not what its name says,
        all alike to the admin - and any it could not read or found gone.
        The words added up to less than the total before."""
        if not self.finished:
            if self.visited < self.total or not self.packs:
                return (
                    f"Stopped after {self.visited:,} of {self.total:,} files; nothing was kept. "
                    "Press Refresh to finish."
                )
            return (
                f"Stopped after checking for empty folders in {self.walked:,} of {self.packs:,} packs; "
                "nothing was kept. Press Refresh to finish."
            )
        return self._files() + self._folders() + self._half_written()

    def _files(self) -> str:
        if not self.total:
            return "No file's name looks like junk."
        found = {kind: n for kind, n in self.found.items() if kind is not JunkKind.EMPTY_FOLDERS}
        junk = sum(n for kind, n in found.items() if kind not in self.kept)
        kept = sum(n for kind, n in found.items() if kind in self.kept)
        stays = self.total - junk - kept - self.unreadable - self.gone
        one = self.total == 1
        lead = f"Checked {self.total:,} file{'' if one else 's'} whose name{' looks' if one else 's look'} like junk"
        parts = []
        if junk:
            parts.append(f"{junk:,} {'is' if junk == 1 else 'are'} junk")
        if kept:
            parts.append(self._kept(kept))
        if stays:
            # "the other" only when the parts say the whole.
            other = "the other " if (junk or kept) and not (self.unreadable or self.gone) else ""
            what = "not" if junk else "not junk"
            verb, stay = ("is", "stays") if stays == 1 else ("are", "stay")
            parts.append(f"{other}{stays:,} {verb} {what} and {stay}")
        if self.unreadable:
            parts.append(f"{self.unreadable:,} could not be read")
        if self.gone:
            parts.append(f"{self.gone:,} {'was' if self.gone == 1 else 'were'} no longer there")
        said = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + ", and " + parts[-1]
        line = f"{lead}: {said}."
        if self.unreadable:
            line += f" The log says why {'it' if self.unreadable == 1 else 'they'} could not be read."
        return line

    def _folders(self) -> str:
        """The empty folders the walk found, in a sentence of their own."""
        n = self.found[JunkKind.EMPTY_FOLDERS]
        if not n:
            return ""
        said = _plural(n, "empty folder", "empty folders")
        if JunkKind.EMPTY_FOLDERS in self.kept:
            return f" It found {said}, which this library keeps."
        return f" It found {said}."

    def _half_written(self) -> str:
        """The previews left half-written, in a sentence of their own: the
        files before them are those whose names look like junk."""
        if not self.half_written:
            return ""
        said = _plural(self.half_written, "preview", "previews") + " left half-written"
        if JunkKind.UNFINISHED in self.kept:
            return f" It found {said}, which this library keeps as partial files."
        return f" It found {said}."

    def _kept(self, n: int) -> str:
        """The files of the kinds the library keeps, named by their kind
        when there is one."""
        kinds = [
            kind for kind in JunkKind if kind in self.kept and self.found[kind] and kind is not JunkKind.EMPTY_FOLDERS
        ]
        if len(kinds) > 1:
            return f"{n:,} are of kinds this library keeps"
        one, many = KIND_FILES[kinds[0]]
        return f"1 is {one}, which this library keeps" if n == 1 else f"{n:,} are {many}, which this library keeps"


def look_for_junk(
    config: Config,
    folder_id: int,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Looked], None] | None = None,
    walked: Walks | None = None,
) -> Looked:
    """Read the first bytes of every file in the library's packs whose
    name looks like junk, and keep what is as the library's record. A
    stopped look keeps nothing: the record before it stays.

    Each pack is walked for its empty folders and half-written previews,
    unless `walked`, a walk of the library just before, saw it."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise JunkRefused("There is no such library.")
        refusal = library_folders.read_refusal(conn, library)
        if refusal is not None:
            raise JunkRefused(refusal)
        packs = {
            row["id"]: Path(row["stl_out_path"])
            for row in conn.execute(
                "SELECT id, stl_out_path FROM packs WHERE folder_id = ? AND missing_since IS NULL", (library.id,)
            )
        }
        candidates = []
        for row in conn.execute("SELECT pack_id, relative_path, size_bytes, mtime_ns FROM pack_files"):
            if row["pack_id"] in packs:
                kind = kind_of(row["relative_path"].rsplit("/", 1)[-1], row["size_bytes"])
                if kind is not None:
                    candidates.append((row, kind))
        # A material file a model is beside, or whose pack holds an
        # archive, is no candidate at all: the index says so. One no
        # model is beside is looked at with what its pack's OBJs name.
        uses: dict[int, MaterialUse] = {}
        for pack_id in sorted({row["pack_id"] for row, kind in candidates if needs_context(kind)}):
            uses[pack_id] = MaterialUse(
                packs[pack_id],
                (r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))),
            )
        candidates = [
            (row, kind)
            for row, kind in candidates
            if not needs_context(kind)
            or may_be_a_fork(row["relative_path"].rsplit("/", 1)[-1], kind, row["size_bytes"])
            or not uses[row["pack_id"]].kept_because(row["relative_path"], read=False)
        ]
        result = Looked(total=len(candidates), kept=frozenset(JunkKind) - kinds_of(library), packs=len(packs))
        files: list[JunkFile] = []
        not_junk: list[tuple[int, str, JunkKind]] = []
        for row, kind in candidates:
            if is_cancelled(cancel):
                return result
            name = row["relative_path"].rsplit("/", 1)[-1]
            path = packs[row["pack_id"]] / row["relative_path"]
            fork = may_be_a_fork(name, kind, row["size_bytes"])
            if needs_context(kind) and not fork and uses[row["pack_id"]].kept_because(row["relative_path"]):
                result.visited += 1
                continue
            try:
                head = _read_head(path)
            except OSError as exc:
                if access_problems.is_absent(exc):
                    result.gone += 1
                else:
                    access_problems.report(path, exc, doing="read")
                    result.unreadable += 1
                head = None
            if head is not None:
                proven = proven_kind(name, kind, row["size_bytes"], head)
                if proven is not None and needs_context(proven) and uses[row["pack_id"]].kept_because(
                    row["relative_path"]
                ):
                    pass  # a material file a model uses, read as a possible fork
                elif proven is not None:
                    # Kept as what it is, so the removal checks it as that.
                    files.append(
                        JunkFile(row["pack_id"], row["relative_path"], proven, row["size_bytes"], row["mtime_ns"])
                    )
                    result.found[proven] += 1
                elif not (kind is JunkKind.MAC and not _named_mac(name)):
                    # A `_name` that is not a Mac's says nothing: it was
                    # only looked at because of its first letter.
                    not_junk.append((row["pack_id"], row["relative_path"], kind))
                    result.not_junk += 1
                    # The page says how many in a line; the log names each.
                    logger.info(
                        "%s in pack %d is named like %s junk and is not: it stays",
                        row["relative_path"], row["pack_id"], KIND_WORD[kind],
                    )
            result.visited += 1
            if on_progress is not None and (result.visited % 100 == 0 or result.visited == result.total):
                on_progress(result)
        # Each pack walked for its empty folders: the index holds files, and
        # a folder with none is not in it. The same walk finds the previews
        # left half-written in `_img_`, which the index leaves out: one an
        # hour old and more, and no file of the index's. A pack a walk just
        # before saw is not walked again. The rest are walked several at
        # once.
        now = time.time_ns()
        unseen = [pack_id for pack_id in sorted(packs) if walked is None or str(packs[pack_id]) not in walked.packs]
        order = {pack_id: number for number, pack_id in enumerate(unseen)}
        ahead = ReadAhead(
            _walk_for_folders,
            [(packs[pack_id],) for pack_id in unseen],
            settings.saved_or_default(conn, settings.PACKS_AT_ONCE),
        )
        with ahead:
            for pack_id in sorted(packs):
                if is_cancelled(cancel):
                    return result
                seen = walked.packs.get(str(packs[pack_id])) if walked is not None else None
                if seen is None:
                    found_empty, half_written, failed = ahead.answer(order[pack_id])
                    settled = now - HALF_WRITTEN_AGE_NS
                else:
                    failed = []
                    half_written = list(seen.half_written)
                    found_empty = _timed(packs[pack_id], seen.empty_folders, failed)
                    settled = walked.started_ns - HALF_WRITTEN_AGE_NS
                    result.unreadable += seen.unreadable
                for folder, mtime_ns in found_empty:
                    files.append(JunkFile(pack_id, folder, JunkKind.EMPTY_FOLDERS, 0, mtime_ns))
                    result.found[JunkKind.EMPTY_FOLDERS] += 1
                for path, size, mtime_ns in half_written:
                    if mtime_ns > settled or conn.execute(
                        "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path = ?", (pack_id, path)
                    ).fetchone():
                        continue
                    files.append(JunkFile(pack_id, path, JunkKind.UNFINISHED, size, mtime_ns))
                    result.half_written += 1
                for exc in failed:
                    if not access_problems.is_absent(exc):
                        access_problems.report(exc.filename or packs[pack_id], exc, doing="list")
                        result.unreadable += 1
                result.walked += 1
                if on_progress is not None and (result.walked % 100 == 0 or result.walked == result.packs):
                    on_progress(result)
        save(
            config.config_path,
            Record(
                folder_id=library.id,
                library_path=str(library.path),
                looked_at=look_records.stamp(),
                files=tuple(files),
                not_junk=tuple(not_junk),
                unreadable=result.unreadable,
            ),
        )
        result.finished = True
        return result
    finally:
        conn.close()


# --- the list the page shows --------------------------------------------------------


@dataclass(frozen=True)
class KindCount:
    kind: JunkKind
    on: bool
    files: int = 0
    packs: int = 0
    size_bytes: int = 0


@dataclass(frozen=True)
class ModellessPack:
    pack_id: int
    pack: str
    files: int
    size_bytes: int
    #: What it holds, in words.
    holds: str
    #: Deleted by the removal (the option is Delete them, and it holds
    #: only pictures, documents, videos, programs and junk). What a person
    #: did to it - a mark, a tag, a cover chosen by hand - goes with it,
    #: and the list says so first.
    goes: bool
    #: Why it is listed for a look rather than deleted, or "".
    why: str = ""


@dataclass(frozen=True)
class Listing:
    library_id: int
    kinds: frozenset[JunkKind]
    modelless: Modelless
    record: Record | None
    #: Junk files of the switched-on kinds, still as the look found them,
    #: outside packs that go whole: pack by pack.
    files: tuple[JunkFile, ...]
    counts: tuple[KindCount, ...]
    #: Every pack holding no model, unless they are kept.
    packs: tuple[ModellessPack, ...]
    modelless_total: int
    names: dict[int, str]
    #: Junk the look found that has changed or gone since.
    changed: int = 0

    @property
    def going(self) -> list[ModellessPack]:
        return [p for p in self.packs if p.goes]

    @property
    def looking(self) -> list[ModellessPack]:
        return [p for p in self.packs if not p.goes]

    @property
    def junk_files(self) -> list[JunkFile]:
        return [f for f in self.files if f.kind is not JunkKind.EMPTY_FOLDERS]

    @property
    def empty_folders(self) -> list[JunkFile]:
        return [f for f in self.files if f.kind is JunkKind.EMPTY_FOLDERS]

    @property
    def files_by_pack(self) -> list[tuple[int, str, list[JunkFile]]]:
        packs = []
        for pack_id, group in groupby(self.files, key=lambda f: f.pack_id):
            packs.append((pack_id, self.names.get(pack_id, ""), list(group)))
        return packs

    @property
    def size_bytes(self) -> int:
        return sum(f.size_bytes for f in self.files) + sum(p.size_bytes for p in self.going)

    @property
    def fingerprint(self) -> str:
        """What the removal is held to: the files and packs the page
        showed going, and the look they came from."""
        lines = [f"f{f.pack_id}\0{f.path}" for f in self.files] + [f"p{p.pack_id}" for p in self.going]
        return look_records.fingerprint(self.record.looked_at if self.record else None, lines)


def _is_picture(name: str) -> bool:
    return _ext(name) in PICTURE_EXTS


def holds_a_print_file(paths: Iterable[str]) -> bool:
    """Whether any of `paths` is a sliced print job (PRINT_FILE_EXTS, and a
    plate in the container of a 3MF): not a model, and not junk - a pack or a
    download holding one is never one holding no model."""
    return any(content_kinds.counted_ext(path.rsplit("/", 1)[-1]) in PRINT_FILE_EXTS for path in paths)


def _is_document(name: str) -> bool:
    return _ext(name) in DOCUMENT_EXTS


def picture_or_document(name: str) -> bool:
    """Whether a file named `name` is a picture or a document: what a pack
    holding no model may hold and still be deleted by the option, and what
    goes with a pack another pack holds whole
    (execution/duplicate_pairs.py)."""
    return _is_picture(name) or _is_document(name)


def video_or_program(name: str) -> str:
    """"video", "program", or "": the two kinds that are "not content" for
    a pack holding no model, by their extensions (VIDEO_EXTS,
    PROGRAM_EXTS), the one definition the Junk step and the Archives step
    share (a video only an archive holds goes into the pack, a program is
    deleted)."""
    if _ext(name) in VIDEO_EXTS:
        return "video"
    if _ext(name) in PROGRAM_EXTS:
        return "program"
    return ""


def _is_junk_name(name: str, size: int) -> bool:
    kind = kind_of(name, size)
    return kind is not None and not (kind is JunkKind.MAC and name.lower() not in ("ds_store", "_ds_store"))


def proves_nothing(name: str, size: int, kinds: frozenset[JunkKind]) -> bool:
    """Whether a file named `name` is junk of one of `kinds` by its name -
    left out of every proof that a folder is a copy (execution/copies.py,
    execution/duplicates.py): a `Thumbs.db` one copy holds and the other
    does not says nothing about either. A `_name` says nothing by its name
    alone, so it is never left out, nor is a material file, which only
    what is around it makes junk."""
    kind = kind_of(name, size)
    return kind is not None and kind in kinds and not needs_context(kind) and not (
        kind is JunkKind.MAC and name.lower() not in ("ds_store", "_ds_store")
    )


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


#: How many extensions of a pack's other files its line names.
OTHERS_NAMED = 4


def _sort_of(name: str, size: int) -> str:
    """What a file is to a pack holding no model, by its name: junk, a
    picture, a document, a video, a program, or "" - anything else."""
    # A web shortcut is said as a document: a library may keep them.
    if _is_junk_name(name, size) and kind_of(name, size) is not JunkKind.SHORTCUTS:
        return "junk"
    if _is_picture(name):
        return "picture"
    if _is_document(name):
        return "document"
    return video_or_program(name)


def _other(name: str) -> str:
    return f".{_ext(name)}" if _ext(name) else "no extension"


def what_it_holds(files: Iterable[tuple[str, int]]) -> tuple[str, list[str]]:
    """What a pack's files are, in words, and the extensions of what is
    neither a picture, a document nor junk - `files` as (path, size). The
    words name the extensions of what is none of those, a video nor a
    program, the commonest first: *"2 other files"* alone would send the
    admin to the pack's folder to find an `F16.IGS` and an `F16.SLDPRT`.
    The pre-check asks it of a download
    (planning/modelless_downloads.py). What keeps a pack holding no model
    is keeps_it()'s."""
    sorts: Counter[str] = Counter()
    others: Counter[str] = Counter()
    beyond: Counter[str] = Counter()
    for path, size in files:
        name = path.rsplit("/", 1)[-1]
        sort = _sort_of(name, size)
        sorts[sort or "other"] += 1
        if not sort:
            others[_other(name)] += 1
        if sort not in ("junk", "picture", "document"):
            beyond[_other(name)] += 1
    named = [e for e, _ in others.most_common(OTHERS_NAMED)]
    more = len(others) - len(named)
    parts = [
        _plural(sorts["picture"], "picture", "pictures") if sorts["picture"] else "",
        _plural(sorts["document"], "document", "documents") if sorts["document"] else "",
        _plural(sorts["video"], "video", "videos") if sorts["video"] else "",
        _plural(sorts["program"], "program", "programs") if sorts["program"] else "",
        _plural(sorts["junk"], "junk file", "junk files") if sorts["junk"] else "",
        _plural(sorts["other"], "other file", "other files")
        + ": " + ", ".join(named) + (f" and {more:,} more" if more else "")
        if others
        else "",
    ]
    return ", ".join(p for p in parts if p) or "nothing the index has read", [
        e for e, _ in beyond.most_common(OTHERS_NAMED)
    ]


def keeps_it(files: Iterable[tuple[str, int]]) -> list[str]:
    """The extensions, the commonest first, of what keeps a pack holding
    no model from being deleted - `files` as (path, size): anything but a
    picture, a document, a video, a program or junk. An archive is one:
    what is in it is not known."""
    others: Counter[str] = Counter()
    for path, size in files:
        name = path.rsplit("/", 1)[-1]
        if not _sort_of(name, size):
            others[_other(name)] += 1
    return [e for e, _ in others.most_common(OTHERS_NAMED)]


#: What a pack the index read and found no file in holds, in words. The index
#: leaves out what a Mac leaves behind - seven packs of one library held only
#: that, their real files never having arrived - and the list reads no
#: folder, so it cannot say which.
NOTHING_INDEXED = "no files, or only what a Mac leaves behind"


def listing(conn: sqlite3.Connection, library: library_folders.LibraryFolder, record: Record | None) -> Listing:
    """What the page shows, and what the removal is held to: the record's
    junk of the switched-on kinds that is still as it was found, and the
    packs holding no model, from the database."""
    kinds = kinds_of(library)
    modelless = modelless_of(library)
    names = {
        row["id"]: row["display_name"]
        for row in conn.execute(
            "SELECT id, display_name FROM packs WHERE folder_id = ? AND missing_since IS NULL", (library.id,)
        )
    }

    packs: list[ModellessPack] = []
    rows = conn.execute(
        "SELECT p.id, p.display_name, p.size_bytes, p.files_indexed_at FROM packs p "
        "WHERE p.folder_id = ? AND p.missing_since IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM models m WHERE m.pack_id = p.id) ORDER BY p.display_name COLLATE NOCASE, p.id",
        (library.id,),
    ).fetchall()
    # A pack holding a print file is not one holding no model: it is left
    # off the list, whatever the option.
    holding = []
    for row in rows:
        files = conn.execute(
            "SELECT relative_path, size_bytes FROM pack_files WHERE pack_id = ?", (row["id"],)
        ).fetchall()
        if not holds_a_print_file(f["relative_path"] for f in files):
            holding.append((row, files))
    if modelless is not Modelless.KEEP:
        for row, files in holding:
            holds, _ = what_it_holds((f["relative_path"], f["size_bytes"]) for f in files)
            others = keeps_it((f["relative_path"], f["size_bytes"]) for f in files)
            # No row is two things: a pack no pass has read, listed for a
            # look, and one read and found empty - its last files taken by
            # a removal, or never more than a Mac's leftovers - which the
            # option deletes as it does a pack of pictures. The removal
            # walks its folder again first.
            if not files and row["files_indexed_at"] is not None:
                holds = NOTHING_INDEXED
            why = ""
            if not files and row["files_indexed_at"] is None:
                why = "it holds nothing the index has read"
            elif others:
                exts = [e for e in others if e != "no extension"]
                said = [", ".join(exts) + " files"] if exts else []
                if "no extension" in others:
                    said.append("a file with no extension")
                why = "it holds " + " and ".join(said)
            packs.append(
                ModellessPack(
                    pack_id=row["id"],
                    pack=row["display_name"],
                    files=len(files),
                    size_bytes=sum(f["size_bytes"] for f in files),
                    holds=holds,
                    goes=modelless is Modelless.DELETE and not why,
                    why=why if modelless is Modelless.DELETE else "",
                )
            )
    going = {p.pack_id for p in packs if p.goes}

    files: list[JunkFile] = []
    changed = 0
    per_kind: dict[JunkKind, list[JunkFile]] = defaultdict(list)
    for f in record.files if record is not None else ():
        if f.pack_id not in names:
            continue
        if f.kind is JunkKind.EMPTY_FOLDERS:
            # A folder has no row; one the index holds a file below now is
            # no longer empty. The removal walks it again anyway.
            if library_db.holds_anything_below(conn, f.pack_id, f.path):
                changed += 1
                continue
        elif f.kind is JunkKind.UNFINISHED and half_written_preview(f.path):
            pass  # no row: the index leaves `_img_` out; the removal looks again
        else:
            now = conn.execute(
                "SELECT size_bytes, mtime_ns FROM pack_files WHERE pack_id = ? AND relative_path = ?",
                (f.pack_id, f.path),
            ).fetchone()
            if now is None or (now["size_bytes"], now["mtime_ns"]) != (f.size_bytes, f.mtime_ns):
                changed += 1
                continue
        per_kind[f.kind].append(f)
        if f.kind in kinds and f.pack_id not in going:
            files.append(f)
    files.sort(key=lambda f: (names[f.pack_id].casefold(), f.pack_id, f.path))
    counts = tuple(
        KindCount(
            kind,
            kind in kinds,
            len(per_kind[kind]),
            len({f.pack_id for f in per_kind[kind]}),
            sum(f.size_bytes for f in per_kind[kind]),
        )
        for kind in JunkKind
    )
    return Listing(
        library_id=library.id,
        kinds=kinds,
        modelless=modelless,
        record=record,
        files=tuple(files),
        counts=counts,
        packs=tuple(packs),
        modelless_total=len(holding),
        names=names,
        changed=changed,
    )


# --- the removal --------------------------------------------------------------------


class JunkRefused(RuntimeError):
    """A look or a removal cannot start: the sentence says why."""


@dataclass
class JunkRemoved:
    """What a removal did, so far and in the end."""

    total: int = 0
    visited: int = 0
    files: Counter = field(default_factory=Counter)
    size_bytes: int = 0
    packs_cleaned: set[int] = field(default_factory=set)
    models: int = 0
    packs_deleted: list[str] = field(default_factory=list)
    #: `pack/path` (or `pack`) and why, for each left as it was.
    kept: list[tuple[str, str]] = field(default_factory=list)
    #: `pack` and why, for each pack whose delete stopped part-way.
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: Packs whose last model and last file went with their junk.
    emptied: list[str] = field(default_factory=list)
    #: Folders removed: the empty ones listed, and those the removal
    #: left empty.
    folders: int = 0
    #: Each recorded entry this removal took or found gone already, as
    #: (pack id, path, kind): what the record is written again without.
    taken: set[tuple[int, str, JunkKind]] = field(default_factory=set)
    #: Of them, the files and the folders the share no longer had.
    gone_files: int = 0
    gone_folders: int = 0
    #: The library's option for packs holding no model, as the page showed it.
    modelless: Modelless = DEFAULT_MODELLESS
    finished: bool = False

    def summary(self) -> str:
        n = sum(self.files.values())
        lines = []
        if n:
            mb = self.size_bytes / 1_000_000
            lines.append(
                f"Removed {_plural(n, 'junk file', 'junk files')} ({mb:,.1f} MB) from "
                f"{_plural(len(self.packs_cleaned), 'pack', 'packs')}"
                + (f", {self.models:,} of them counted as models" if self.models else "")
                + "."
            )
        if self.folders:
            lines.append(f"Removed {_plural(self.folders, 'empty folder', 'empty folders')}.")
        if self.packs_deleted:
            lines.append(f"Deleted {_plural(len(self.packs_deleted), 'pack', 'packs')} holding no model.")
        if self.emptied:
            lines.append(self._emptied())
        if not lines:
            lines.append("Nothing was removed.")
        if self.gone_files or self.gone_folders:
            gone = [
                _plural(n, one, many)
                for n, one, many in (
                    (self.gone_files, "junk file", "junk files"),
                    (self.gone_folders, "empty folder", "empty folders"),
                )
                if n
            ]
            lines.append(f"Already missing, so not removed: {' and '.join(gone)}.")
        for what, items in (("Left as they were", self.kept), ("Not deleted", self.failed)):
            if items:
                lines.append(
                    f"{what} ({len(items):,}): "
                    + "; ".join(f"{where}: {why}" for where, why in items[:20])
                    + (f"; and {len(items) - 20:,} more, each in the log" if len(items) > 20 else "")
                    + "."
                )
        if not self.finished:
            lines.append(f"Stopped after {self.visited:,} of {self.total:,}; Remove them again finishes it.")
        return "\n".join(lines)


    def _emptied(self) -> str:
        """A pack this removal left with nothing in it, and where it is
        now."""
        names = ", ".join(f"“{name}”" for name in self.emptied[:EMPTIED_NAMED])
        if len(self.emptied) > EMPTIED_NAMED:
            names += f" and {len(self.emptied) - EMPTIED_NAMED:,} more"
        one = len(self.emptied) == 1
        said = f"{names} holds nothing now" if one else f"{len(self.emptied):,} packs hold nothing now: {names}"
        if self.modelless is Modelless.KEEP:
            return f"{said}. This library keeps packs holding no model."
        return f"{said}, and {'is' if one else 'are'} listed with the packs holding no model."


#: How many emptied packs the removal's summary names.
EMPTIED_NAMED = 5


def remove_junk(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[JunkRemoved], None] | None = None,
) -> JunkRemoved:
    """Remove what the page showed - the list whose fingerprint is
    `fingerprint` - on the worker's own connection: the junk files pack
    by pack, then the packs holding no model. Refused with JunkRefused,
    before anything goes, when the library is not there, may not be
    written, has no look, or its list is not the one the page showed. A
    Stop is honoured between packs."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise JunkRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "removed")
        except library_folders.WriteRefused as exc:
            raise JunkRefused(str(exc)) from exc
        record = load(config.config_path, library)
        if record is None:
            raise JunkRefused("This library has not been checked for junk yet: press Check first.")
        found = listing(conn, library, record)
        if found.fingerprint != fingerprint:
            raise JunkRefused("The library has changed since the page was drawn: look at the list again.")
        result = JunkRemoved(total=len(found.files) + len(found.going), modelless=found.modelless)
        stopped = False
        try:
            for pack_id, pack_name, files in found.files_by_pack:
                if is_cancelled(cancel):
                    stopped = True
                    break
                _remove_files(conn, pack_id, pack_name, files, who, result)
                result.visited += len(files)
                if on_progress is not None:
                    on_progress(result)
            if not stopped:
                for pack in found.going:
                    if is_cancelled(cancel):
                        stopped = True
                        break
                    _delete_modelless(conn, config, pack, who, result)
                    result.visited += 1
                    if on_progress is not None:
                        on_progress(result)
        finally:
            # Stopped, or cut off by an error, too: what went is gone.
            _record_without(config.config_path, library, record, result.taken)
        result.finished = not stopped
        return result
    finally:
        conn.close()


def _record_without(
    config_path: Path,
    library: library_folders.LibraryFolder,
    record: Record,
    taken: set[tuple[int, str, JunkKind]],
) -> None:
    """The look's record written again without each entry the removal
    took, so the page lists what is left and its "changed or gone since"
    counts only what changed some other way. Left alone when a look has
    written a record of its own since."""
    if not taken:
        return
    now = load(config_path, library)
    if now is None or now.looked_at != record.looked_at:
        return
    left = tuple(f for f in now.files if (f.pack_id, f.path, f.kind) not in taken)
    try:
        save(config_path, replace(now, files=left))
    except OSError as exc:
        logger.warning("The junk record for %s could not be written again: %s", library.path, exc)


def _remove_files(
    conn: sqlite3.Connection, pack_id: int, pack_name: str, files: list[JunkFile], who: str, result: JunkRemoved
) -> None:
    """One pack's junk files: each looked at again, removed with proof,
    and its rows after - its index row, and its models row when it was
    counted as a model. Then its empty folders, each walked again; and
    every folder the removal left empty, up to the pack's own."""
    pack = library_db.get_pack(conn, pack_id)
    if pack is None:
        return
    pack_dir = Path(pack["stl_out_path"])
    models = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
    what = pack_deletion.what(pack)
    folders = [f for f in files if f.kind is JunkKind.EMPTY_FOLDERS]
    files = [f for f in files if f.kind is not JunkKind.EMPTY_FOLDERS]
    going: list[tuple[JunkFile, Path]] = []
    # Walked again, as it is now, when a material file is among them.
    use = MaterialUse.walked(pack_dir) if any(needs_context(f.kind) for f in files) else None
    for f in files:
        where = f"{pack_name}/{f.path}"
        path = pack_dir / f.path
        try:
            found = os.lstat(path)
            head = _read_head(path)
        except OSError as exc:
            if access_problems.is_absent(exc):
                result.taken.add(_entry(f))
                result.gone_files += 1
            else:
                result.kept.append((where, access_problems.report(path, exc, doing="read")))
            continue
        if not library_db.as_indexed(found, f.size_bytes, f.mtime_ns):
            result.kept.append((where, "it changed since it was looked at"))
            continue
        if not confirmed(path.name, f.kind, head):
            result.kept.append((where, "it is not what its name says"))
            continue
        if use is not None and needs_context(f.kind):
            why = use.kept_because(f.path)
            if why:
                result.kept.append((where, why))
                continue
        if f.path in models:
            done = handover.did_to_model(conn, models[f.path])
            if done:
                result.kept.append((where, f"deleting it would lose {done}"))
                continue
        going.append((f, path))
    if going:
        _remove_going(conn, pack_id, pack_name, pack_dir, what, going, models, who, result)
    _remove_folders(pack_id, pack_name, pack_dir, what, folders, who, result)


def _remove_going(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_name: str,
    pack_dir: Path,
    what: str,
    going: list[tuple[JunkFile, Path]],
    models: dict[str, int],
    who: str,
    result: JunkRemoved,
) -> None:
    # One deletion for the pack's junk (deletions.deleting): the lines
    # before and after, a line for each file, and the folders it alone
    # was in.
    kinds = ", ".join(sorted({f.kind.value for f, _ in going}))
    junk_files = f"{_plural(len(going), 'junk file', 'junk files')} from {what}"
    with deletions.deleting(who, pack_dir, what, junk_files, kinds) as deleting:
        deleting.naming(f.path for f, _path in going)
        removed: list[JunkFile] = []
        for f, _path in going:
            removal = deleting.file(f.path, listed=change_list.Listed(f"{KIND_SHORT[f.kind]}."))
            if removal.done:
                removed.append(f)
                result.taken.add(_entry(f))
            else:
                result.kept.append((f"{pack_name}/{f.path}", f"it could not be removed: {removal.describe()}"))
        _forget_removed(conn, pack_id, pack_name, removed, models, result)
    result.folders += len(deleting.emptied)


def _forget_removed(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_name: str,
    removed: list[JunkFile],
    models: dict[str, int],
    result: JunkRemoved,
) -> None:
    """The rows of the junk files that went."""
    for f in removed:
        if f.path in models:
            library_db.delete_model(conn, pack_id, f.path)
            result.models += 1
    library_db.forget_pack_files(conn, pack_id, [f.path for f in removed])
    for f in removed:
        result.files[f.kind] += 1
        result.size_bytes += f.size_bytes
    if removed:
        result.packs_cleaned.add(pack_id)
        # Its last files were junk: the pack is empty now, and the list
        # of packs holding no model takes it.
        if not conn.execute(
            "SELECT 1 FROM models WHERE pack_id = ? UNION ALL SELECT 1 FROM pack_files WHERE pack_id = ? LIMIT 1",
            (pack_id, pack_id),
        ).fetchone():
            result.emptied.append(pack_name)


def _entry(f: JunkFile) -> tuple[int, str, JunkKind]:
    """A recorded entry, as JunkRemoved.taken holds it."""
    return (f.pack_id, f.path, f.kind)


def _remove_folders(
    pack_id: int, pack_name: str, pack_dir: Path, what: str, folders: list[JunkFile], who: str, result: JunkRemoved
) -> None:
    """One pack's empty folders, each walked again and removed while it is
    still empty, then the folders above it that this left empty. One the
    share no longer has is neither logged nor counted as removed: it only
    leaves the record."""
    if not folders:
        return
    there: list[JunkFile] = []
    for f in folders:
        if _absent(pack_dir / f.path):
            result.taken.add(_entry(f))
            result.gone_folders += 1
        else:
            there.append(f)
    if not there:
        return
    # One deletion for the pack's empty folders, naming them
    # (deletions.deleting): each removed while it is still empty
    # (deletions.remove_empty_folder), and the folders above it that it
    # alone was in.
    empty_folders = f"{_plural(len(there), 'empty folder', 'empty folders')} from {what}"
    named = ", ".join(f.path for f in there)
    with deletions.deleting(who, pack_dir, what, empty_folders, named, listed="Empty folder.") as deleting:
        for f in there:
            removal = deleting.empty_folder(f.path)
            if not removal.done:
                result.kept.append((f"{pack_name}/{f.path}", removal.describe()))
                continue
            result.taken.add(_entry(f))
            result.folders += 1
    result.folders += len(deleting.emptied)


def _delete_modelless(
    conn: sqlite3.Connection, config: Config, pack: ModellessPack, who: str, result: JunkRemoved
) -> None:
    """A pack holding no model, walked again and deleted as Delete pack
    deletes one - kept when it now holds a model, or anything that is not
    a picture, a document or junk."""
    row = library_db.get_pack(conn, pack.pack_id)
    if row is None:
        return
    if library_db.list_models(conn, pack.pack_id):
        result.kept.append((pack.pack, "it holds a model now"))
        return
    other = first_other_file(Path(row["stl_out_path"]))
    if other is not None:
        result.kept.append((pack.pack, held(other, "indexed")))
        return
    problem = pack_deletion.delete_pack(conn, config, row, who, listed="The pack holds no model.")
    if problem is None:
        result.packs_deleted.append(pack.pack)
    else:
        result.failed.append((pack.pack, problem))


def held(other: str, since: str) -> str:
    """Why a pack is kept for `other`, first_other_file's answer: a file
    put in since the pack was `since` (indexed, checked) - or one whose
    name is not UTF-8, which no reading lists."""
    if not access_problems.nameable(other):
        return f"it holds “{access_problems.shown(other)}”, whose name is not UTF-8"
    return f"it holds “{other}”, put in since it was {since}"


def first_other_file(root: Path, passing: frozenset[str] = frozenset()) -> str | None:
    """The path under `root` of its first file that is neither a picture,
    a document, a video, a program nor junk, or None when it holds only
    those - the test a pack holding no model meets before the option
    deletes it (keeps_it()), asked of the folder itself. The tool's own
    previews and a Mac's metadata are passed over, and so are the paths
    `passing` names: the archives that do not open, that a pack holding
    nothing else goes with (execution/archives_action.py). A file whose
    name is not UTF-8 is always one: no page has shown it; `held` says
    so."""
    for top, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != IMG_FOLDER_NAME)
        for name in sorted(names):
            relative = (Path(top) / name).relative_to(root).as_posix()
            if not access_problems.nameable(relative):
                return relative
            if is_macos_metadata_path(relative) or relative in passing:
                continue
            try:
                size = os.lstat(Path(top) / name).st_size
            except OSError:
                size = 0
            if not _sort_of(name, size):
                return relative
    return None


# --- on the way in ------------------------------------------------------------------


@dataclass
class Swept:
    """The junk taken out of a download as a run prepares it."""

    removed: Counter = field(default_factory=Counter)
    size_bytes: int = 0
    #: Named like junk of a switched-on kind, and not what the name says:
    #: (path in the download, kind).
    kept: list[tuple[str, JunkKind]] = field(default_factory=list)
    #: Folders that held nothing but junk, gone with it.
    folders: int = 0
    #: Folders the download brought holding no file, gone when the library
    #: counts empty folders as junk.
    bare: int = 0

    @property
    def empty(self) -> bool:
        return not self.removed and not self.bare

    def describe(self) -> str:
        """One line for the run's journal."""
        count = sum(self.removed.values())
        bare = _plural(self.bare, "empty folder", "empty folders")
        if not count:
            return f"{bare} removed"
        kinds = ", ".join(f"{n} {KIND_WORD[k]}" for k, n in sorted(self.removed.items(), key=lambda kv: kv[0].value))
        line = f"{_plural(count, 'junk file', 'junk files')} removed ({kinds})"
        if self.folders:
            line += f", and {_plural(self.folders, 'folder', 'folders')} that held only junk"
        if self.bare:
            line += f", and {bare}"
        return line


def sweep_tree(root: Path, kinds: frozenset[JunkKind]) -> Swept:
    """Remove from `root` - a download extracted into stl_tmp, never a
    library - the junk of `kinds`, each file's content looked at first as
    the Junk page's look does, and the folders left empty by it. A file
    whose content is not what its name says stays."""
    swept = Swept()
    emptied: set[Path] = set()
    use: MaterialUse | None = None
    for top, _dirs, names in os.walk(root):
        for name in names:
            path = Path(top) / name
            try:
                found = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(found.st_mode):
                continue
            kind = kind_of(name, found.st_size)
            if kind is None:
                continue
            if kind not in kinds and not (JunkKind.MAC in kinds and may_be_a_fork(name, kind, found.st_size)):
                continue
            try:
                head = _read_head(path)
            except OSError as exc:
                logger.warning("%s could not be read, and stays: %s", path, exc)
                continue
            proven = proven_kind(name, kind, found.st_size, head)
            if proven is None:
                if kind in kinds and not (kind is JunkKind.MAC and not _named_mac(name)):
                    swept.kept.append((path.relative_to(root).as_posix(), kind))
                continue
            if proven not in kinds:
                continue
            if needs_context(proven):
                # The whole download, as it was before this sweep took
                # anything: only junk has gone since, never a model, an
                # OBJ or an archive.
                use = use if use is not None else MaterialUse.walked(root)
                if use.kept_because(path.relative_to(root).as_posix()):
                    continue
            path.unlink()
            swept.removed[proven] += 1
            swept.size_bytes += found.st_size
            emptied.add(path.parent)
    # Deepest first, so a folder whose only content was a folder of junk
    # goes too; never `root` itself.
    for folder in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
        while folder != root and folder.is_relative_to(root):
            try:
                folder.rmdir()
            except OSError:
                break
            swept.folders += 1
            folder = folder.parent
    # And the folders the download brought empty, when the library counts
    # them as junk: the topmost of each, with what is in it.
    if JunkKind.EMPTY_FOLDERS in kinds:
        for folder, _mtime in empty_folders(root):
            if deletions.remove_empty_folder(root / folder).done:
                swept.bare += 1
    for relative, kind in swept.kept:
        logger.info("%s is named like %s junk and is not: it stays", relative, KIND_WORD[kind])
    return swept
