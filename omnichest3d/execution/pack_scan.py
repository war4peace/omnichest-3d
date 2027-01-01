"""One filesystem walk per pack directory, feeding every consumer.

Split out of execution/reconcile.py, which is where it was first written
and where its reasoning was worked out. It now has two callers -
reconcile, and execution/runner.py's accept path - and that is the whole
point of the item: the runner was walking each accepted unit's tree FOUR
times. Reconcile asks through `see_pack`, several packs at once
(execution/read_ahead.py).

Counted directly, on a real 653-file pack in stl_out: the four walks made
**4,383** stat/lstat syscalls, this one makes **917**. Every one of those
is an NFS round trip. (Wall-clock is not quoted anywhere for this,
deliberately - on this array the attribute cache dominates so completely
that the same comparison reads as 16.3 s vs 77 ms or as 14.0 s vs 528 ms
depending only on which order the two are run in. The syscall count is
the honest number.)

The second reason to share it is not about syscalls at all. Accept-time
and reconcile-time were enumerating models with two different
implementations of the same rule, and reconcile's entire job is to detect
drift between the database and the disk - so any disagreement between the
two enumerations is indistinguishable from real drift. They are now the
same code.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems, content_kinds
from omnichest3d.constants import MODEL_EXTS
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.locked_leftovers import is_locked_leftover


@dataclass(frozen=True)
class ScannedFile:
    """One file as the walk saw it, for execution/content_index.py: its
    modification time is what tells the content index a file is
    unchanged without reading it again, and a symlink is left out of the
    index altogether - hashing through one would record content that is
    not in the pack."""

    relative_path: str
    size_bytes: int
    mtime_ns: int
    is_symlink: bool


@dataclass(frozen=True)
class PackScan:
    """Everything one pack directory has to say, gathered in exactly ONE
    filesystem walk.

    Doing it the obvious way - manifest_hash(), _detect_resin_signal()
    and model enumeration each doing their own rglob - is three walks at
    ~2 os.stat calls per file each (`p.is_file()` then `p.stat()`), so ~5
    stats per file. Against the real library that is ~68,000 NFS round
    trips instead of ~13,600. execution/runner.py's accept path uses this
    too, rather than a walker of its own.

    entry_names carries DIRECTORY names as well as file names, kept
    separate from file_exts (files only) because resin detection needs
    both halves and needs them differently - see
    library_db.detect_resin_signal_from_names, where getting this wrong
    silently loses the very common "Presupported/" folder signal.
    """

    entry_names: tuple[str, ...]
    file_exts: tuple[str, ...]
    model_rows: tuple[tuple[str, str, int], ...]  # (relative_path, ext, size_bytes), MODEL_EXTS only
    manifest_entries: tuple[tuple[str, int], ...]  # (relative_path, size_bytes), EVERY file
    unreadable_files: int
    # What the walk could not look at, which is NOT the same as what is
    # not there (architecture.md, "Library permissions"). Folders that
    # could not be listed, relative to the pack - "." is the pack itself
    # - and listed files whose stat failed for any reason but absence.
    # Rows beneath either are unknown, and a caller diffing against the
    # database must keep them rather than read them as deleted.
    unlistable_dirs: tuple[str, ...] = ()
    unknown_files: tuple[str, ...] = ()
    # Every file manifest_entries holds, with its mtime and whether it is
    # a symlink - read from the same stat, so it costs no extra syscall
    # for a regular file.
    files: tuple[ScannedFile, ...] = ()
    # Files and folders left out because their names are not UTF-8,
    # relative to the pack, as access_problems.shown writes them.
    # Nothing below such a folder is walked. No row can hold such a
    # name, so none is kept for them.
    unnamed: tuple[str, ...] = ()
    # The folders inside the pack with nothing anywhere below them, the
    # topmost of each such tree, relative to the pack: what the Junk
    # look would otherwise walk the pack again for. Read from what the
    # walk listed, at no syscall of its own, by junk.empty_folders'
    # rule: a link, a file the walk leaves out and a folder it could not
    # list are each something in their folder.
    empty_folders: tuple[str, ...] = ()
    # The pack's own folder was not there. Nothing was seen of it, which
    # says nothing of its files: a caller that read it as a pack with no
    # files deleted every model's row of a pack renamed on the share while
    # a refresh ran.
    absent: bool = False

    @property
    def complete(self) -> bool:
        """Whether this walk saw every file under the pack. A manifest
        hash of an incomplete walk would attest to a subset, so callers
        store NULL instead - and one that left a file out for its name
        attests to a subset too."""
        return not (self.unreadable_files or self.unlistable_dirs or self.unnamed or self.absent)

    @property
    def has_unknowns(self) -> bool:
        """Whether anything under the pack could not be looked at - as
        opposed to `complete`, which a broken symlink also clears."""
        return bool(self.unlistable_dirs or self.unknown_files or self.absent)

    def is_unknown(self, relative_path: str) -> bool:
        """Whether a path this walk did not return might still exist."""
        if self.absent or relative_path in self.unknown_files:
            return True
        return any(
            folder == "." or relative_path.startswith(folder + "/") for folder in self.unlistable_dirs
        )


def _ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def scan_pack(
    pack_dir: Path,
    tally: access_problems.Tally | None = None,
    *,
    every_name: bool = False,
    before_listing: Callable[[str], None] | None = None,
) -> PackScan:
    """One os.walk, feeding every consumer. Never raises for a single
    unreadable file (a broken symlink, or a file removed mid-walk by a
    concurrent run) - those are counted, matching thumbnailing.py's
    per-item resilience, and the count is what makes the caller store a
    NULL manifest hash instead of one silently computed over a subset.

    Nor for a folder it cannot list. os.walk's default is to skip one
    without a word, which made a permission problem look exactly like
    deleted models; `onerror` records it instead. Every such item is logged
    through access_problems, into `tally` when the caller is keeping one.

    manifest_entries deliberately includes _img_ preview PNGs, because
    execution/signatures.py's manifest_hash includes them and the two
    must agree byte for byte. model_rows excludes them for free, since
    MODEL_EXTS has never contained "png".

    macOS metadata is filtered out of model_rows and NOTHING ELSE, for the
    same reason. `._Rear Light.stl` is an AppleDouble resource fork wearing
    a model extension, so it must not become a `models` row - but
    manifest_entries has to keep reporting every file that is genuinely on
    disk, or this hash and manifest_hash's stop agreeing.
    entry_names/file_exts are left alone too: they feed
    detect_resin_signal_from_names, and what that should see is a separate
    question from what counts as a model.

    `before_listing` is called with each folder's path before it is listed,
    the pack's own first: a watch placed there misses nothing that the
    listing does not show (execution/library_watch.py).
    """
    entry_names: list[str] = []
    file_exts: list[str] = []
    model_rows: list[tuple[str, str, int]] = []
    manifest_entries: list[tuple[str, int]] = []
    files: list[ScannedFile] = []
    unreadable = 0
    unlistable: list[str] = []
    unknown: list[str] = []
    unnamed: list[str] = []
    tally = tally if tally is not None else access_problems.Tally()
    absent = False

    def nameable(base: Path, names: list[str]) -> list[str]:
        """`names` but those that are not UTF-8, each left out logged -
        unless the caller copies what the walk finds (`every_name`), and
        must see it all."""
        if every_name:
            return names
        kept = []
        for name in names:
            if access_problems.nameable(name):
                kept.append(name)
            else:
                tally.unnamed(base / name)
                unnamed.append(access_problems.shown((base / name).relative_to(pack_dir).as_posix()))
        return kept

    def unlisted(exc: OSError) -> None:
        nonlocal absent
        folder = Path(exc.filename) if exc.filename else pack_dir
        if access_problems.is_absent(exc):
            # Gone since it was listed - absent, the one thing that is not
            # unknown. The pack's own folder is the pack gone, not its files.
            absent = absent or folder == pack_dir
            return
        tally.add(folder, exc, doing="list")
        unlistable.append(folder.relative_to(pack_dir).as_posix())

    # Each folder the walk listed, relative to the pack: whether it holds
    # a file of any kind, and the folders in it, by their path in the pack.
    listed: dict[str, tuple[bool, list[str]]] = {}

    if before_listing is not None:
        before_listing(str(pack_dir))
    for dirpath, dirnames, filenames in os.walk(pack_dir, onerror=unlisted):
        base = Path(dirpath)
        here = base.relative_to(pack_dir).as_posix()
        # As listed, before anything is left out: a folder holding only a
        # name the walk skips is not empty.
        listed[here] = (bool(filenames), [d if here == "." else f"{here}/{d}" for d in dirnames])
        # What a filesystem keeps for a handle still open after the file
        # was deleted is not the pack's, and goes by itself: not a file,
        # a size, or a name to read.
        filenames = [name for name in filenames if not is_locked_leftover(name)]
        # A name that is not UTF-8 is left out, and a folder so named is
        # not walked: no row, page or hash can hold its name.
        dirnames[:] = nameable(base, dirnames)
        filenames = nameable(base, filenames)
        if before_listing is not None:
            # os.walk lists them only once this round is over.
            for name in dirnames:
                before_listing(str(base / name))
        entry_names.extend(dirnames)
        entry_names.extend(filenames)
        for name in filenames:
            # lstat first, and a second stat only for a symlink: for a
            # regular file the two answer the same, so this is still one
            # syscall per file, and a symlink's size is still its
            # target's, exactly as before.
            try:
                st = os.lstat(base / name)
                is_symlink = stat.S_ISLNK(st.st_mode)
                if is_symlink:
                    st = os.stat(base / name)
            except OSError as exc:
                unreadable += 1
                tally.add(base / name, exc, doing="look at")
                if not access_problems.is_absent(exc):
                    unknown.append((base / name).relative_to(pack_dir).as_posix())
                continue
            size = st.st_size
            relative_path = (base / name).relative_to(pack_dir).as_posix()
            manifest_entries.append((relative_path, size))
            files.append(ScannedFile(relative_path, size, st.st_mtime_ns, is_symlink))
            ext = _ext_of(name)
            file_exts.append(ext)
            if content_kinds.counted_ext(name) in MODEL_EXTS and not is_macos_metadata_path(relative_path):
                model_rows.append((relative_path, ext, size))

    return PackScan(
        entry_names=tuple(entry_names),
        file_exts=tuple(file_exts),
        model_rows=tuple(model_rows),
        manifest_entries=tuple(manifest_entries),
        unreadable_files=unreadable,
        unlistable_dirs=tuple(unlistable),
        unknown_files=tuple(unknown),
        files=tuple(files),
        unnamed=tuple(unnamed),
        empty_folders=_empty_folders(listed),
        absent=absent,
    )


@dataclass(frozen=True)
class PackSeen:
    """One pack folder as a walk of its library sees it (`see_pack`),
    before the database is asked anything of it."""

    #: Whether it is in its library once every link is followed. One that
    #: is not is never walked, and `scan` is None.
    inside: bool
    scan: PackScan | None
    #: What could not be accessed, for the walk's tally to count and log.
    problems: tuple[access_problems.Problem, ...]
    seconds: float
    #: When it was begun, by the clock every process of the computer has
    #: (time.monotonic).
    began: float = 0.0
    #: The watches placed on its folders, when its library is watched
    #: (execution/library_watch.py): each one's number and folder, by its
    #: path in the pack, "." its own; and each folder refused one, with
    #: the error's number.
    watches: tuple[tuple[int, str], ...] = ()
    refused: tuple[tuple[str, int], ...] = ()


def see_pack(
    pack_dir: Path, library_root: Path, before_listing: Callable[[str], None] | None = None
) -> PackSeen:
    """One pack folder of a library's walk: whether it is inside
    `library_root`, the library's folder with its links followed, and its
    scan. All the share is asked of it, so that several can be asked at
    once, in another process (execution/read_ahead.py)."""
    began = time.monotonic()
    resolved = pack_dir.resolve()
    if resolved != library_root and library_root not in resolved.parents:
        return PackSeen(False, None, (), time.monotonic() - began, began)
    kept = access_problems.Kept()
    scan = scan_pack(pack_dir, kept, before_listing=before_listing)
    return PackSeen(True, scan, tuple(kept.problems), time.monotonic() - began, began)


def _empty_folders(listed: dict[str, tuple[bool, list[str]]]) -> tuple[str, ...]:
    """The topmost folders of `listed` with nothing anywhere below them,
    never the pack's own folder ("."). A folder the walk did not list - a
    link, which it does not follow, one named in no UTF-8, one it could
    not list - is something in its folder, as junk.empty_folders has it."""
    empty: set[str] = set()
    # The deepest first, so each folder's own folders are settled before it.
    for here in sorted(listed, key=lambda folder: folder.count("/"), reverse=True):
        holds_files, folders = listed[here]
        if here != "." and not holds_files and all(folder in empty for folder in folders):
            empty.add(here)
    return tuple(sorted(folder for folder in empty if folder.rpartition("/")[0] not in empty))
