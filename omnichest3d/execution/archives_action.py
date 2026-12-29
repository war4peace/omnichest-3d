"""The Archives step's action (removing the copies, opening the rest).

What the page showed going, as the look recorded it, and nothing else. Each
archive is pulled out whole into a folder of its own under `stl_tmp` - never
into the library - and every file the archive lists must come out of it,
matched by size and CRC32. Its names that are not UTF-8 are read in the DOS
code page they were written in, as a download's are. Then its bytes decide,
whatever the look said:

- **a copy**: every file in it is held - its SHA-256 equal to a file the
  same library still holds, that file still the size and time the index
  read - or is junk the library's choices remove, left behind, or a
  picture or a document (archives_in_packs.beside_copies), put in the
  pack in a folder named after the archive. An archive inside it is
  proved the same way. An archive the look listed to open that is a copy
  by now - another opened before it held the same files - is removed as
  one, never opened twice.
- **to open**, when the look listed it so and it holds a file the library
  lacks: what came out is put in the shape a download's is on the way in
  - links dropped, a Mac's files stripped, the library's junk swept, the
  archives inside it opened, a folder holding nothing but one folder
  moved up - and put in the pack, in a folder named after the archive.
  Its models are the pack's, their thumbnails owed.
- **kept**, with why: a copy that holds a file the library lacks by now,
  one that changed, one that does not open in full.

Whatever goes into a pack is copied in under a hidden name, checked, and
renamed into place, so a copy cut short leaves no folder that looks
finished; only then is the archive deleted and its pack read again. A
pack holding nothing but an archive that does not open is walked again
and deleted as Delete pack deletes one.

The look's size and CRC32 only chose what to prove; the proof is this
module's own reading of the bytes. A file the action deletes is never
counted as holding another's bytes. Each archive is checked first - its
size and time as the look found them - and again once it has been read.
A Stop is honoured between archives; what went is gone, and the record
is written again without it, so pressing again finishes.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from omnichest3d import (
    access_problems,
    change_list,
    copying,
    deletions,
    file_head,
    library_db,
    library_folders,
    scratch_folders,
)
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import ARCHIVE_EXTS, EXTRACTION_TIMEOUT_SECONDS
from omnichest3d.execution import archive_tools, arrivals, junk, library_moves, pack_deletion, reconcile
from omnichest3d.execution.archive_tools import ArchiveEntry
from omnichest3d.execution.archives_in_packs import (
    NESTED_DEPTH,
    Archive,
    ArchivesRefused,
    Listed,
    Record,
    Verdict,
    beside_copies,
    listing,
    load,
    save,
)
from omnichest3d.execution.archives_in_packs import _ext, _files_of, _kind_by_bytes
from omnichest3d.execution.content_index import hash_file
from omnichest3d.execution.dispatch import make_tree_writable
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.naming.marketing_strings import load_with_override

logger = logging.getLogger(__name__)

#: The button that starts it, and finishes one stopped.
ACT_BUTTON = "Process archives"

#: What the deletions log says of a pack deleted with its archive.
_PACK_GOES = "its archive does not open, and it holds no model"

_EXTRACT = {
    "zip": archive_tools.extract_zip,
    "rar": archive_tools.extract_rar,
    "7z": archive_tools.extract_7z,
}


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _size(size_bytes: int) -> str:
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:,.1f} GB"
    return f"{size_bytes / 1_000_000:,.1f} MB"


@dataclass
class Removed:
    """What the action did, so far and in the end."""

    total: int = 0
    visited: int = 0
    #: Archives removed as copies, and their size.
    archives: int = 0
    size_bytes: int = 0
    #: Of them, archives the look listed to open that were copies by
    #: their turn.
    became_copies: int = 0
    #: Pictures, documents and videos only the copies held, put in their
    #: packs; and the programs only they held, left out.
    moved: int = 0
    programs: int = 0
    #: Archives opened into their packs and removed; their size, and the
    #: models they brought.
    opened: int = 0
    opened_bytes: int = 0
    models: int = 0
    packs_deleted: list[str] = field(default_factory=list)
    #: (the archive or the pack, why) for each left as it was.
    kept: list[tuple[str, str]] = field(default_factory=list)
    #: (the archive or the pack, why) for each whose delete did not finish.
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: Archives the share no longer had: they only leave the record.
    gone: int = 0
    #: Packs that could not be read again once their archive went.
    unread: int = 0
    #: Each recorded archive this action took or found gone, as (pack
    #: id, path): what the record is written again without.
    taken: set[tuple[int, str]] = field(default_factory=set)
    finished: bool = False

    def summary(self) -> str:
        lines = []
        if not self.finished:
            lines.append(f"Stopped after {self.visited:,} of {self.total:,}. Press {ACT_BUTTON} again to finish.")
        if self.opened:
            them = "it" if self.opened == 1 else "them"
            lines.append(
                f"Extracted {_plural(self.opened, 'archive', 'archives')} holding files the library did not have "
                f"({_size(self.opened_bytes)}) and deleted {them}: what was in each is in its pack, in a folder "
                "named after it."
            )
            if self.models:
                its = "Its thumbnail is" if self.models == 1 else "Their thumbnails are"
                lines.append(
                    f"{_plural(self.models, 'model', 'models')} came out of them. {its} still to be drawn: "
                    "press Start thumbnails on the library's tab."
                )
        if self.archives:
            copies = "was a copy" if self.archives == 1 else "were copies"
            lines.append(
                f"Removed {_plural(self.archives, 'archive', 'archives')} that {copies} of what the library "
                f"holds ({_size(self.size_bytes)})."
            )
        if self.became_copies:
            one = self.became_copies == 1
            lines.append(
                f"{_plural(self.became_copies, 'archive', 'archives')} of them {'was' if one else 'were'} listed "
                f"to extract, and by {'its' if one else 'their'} turn the library held what was in "
                f"{'it' if one else 'them'}."
            )
        if self.moved:
            each = "it is" if self.moved == 1 else "each is"
            lines.append(
                f"Kept {_plural(self.moved, 'picture, document or video', 'pictures, documents and videos')} "
                f"the library lacked: {each} in its pack, in a folder named after its archive."
            )
        if self.programs:
            one = self.programs == 1
            lines.append(
                f"Left out {_plural(self.programs, 'program', 'programs')} only the "
                f"{'archive' if one else 'archives'} held: a downloaded program is not kept."
            )
        if self.packs_deleted:
            n = len(self.packs_deleted)
            holding = "holding" if n == 1 else "each holding"
            lines.append(
                f"Deleted {_plural(n, 'pack', 'packs')} {holding} an archive that does not open, and no model."
            )
        if not lines:
            lines.append("Nothing was removed.")
        if self.gone:
            lines.append(f"Already missing, so not removed: {_plural(self.gone, 'archive', 'archives')}.")
        if self.unread:
            one = self.unread == 1
            lines.append(
                f"{_plural(self.unread, 'pack', 'packs')} could not be read again afterward: the log names "
                f"{'it' if one else 'them'}, and Read again on {'its' if one else 'their'} page puts "
                f"{'it' if one else 'them'} right."
            )
        for what, items in (("Left as it was", self.kept), ("Not deleted", self.failed)):
            for where, why in items[:5]:
                lines.append(f"{what}: {where}, as {why}.")
            if len(items) > 5:
                lines.append(f"{len(items) - 5:,} more {what.lower()}; the log says why.")
        return "\n".join(lines)


class _Stays(Exception):
    """An archive is kept: the sentence ends *as `why`*."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class _Lacks(_Stays):
    """A file in an archive is not in the library: a copy stays, and one
    listed to open is opened."""


# --- who holds a file's bytes ------------------------------------------------------


class _Holders:
    """Whether the library holds a file's bytes: a file of the same SHA-256
    in one of its packs, still the size and time the index read it, and
    not one this action deletes."""

    def __init__(self, conn: sqlite3.Connection, folder_id: int, going: set[tuple[int, str]], packs_going: set[int]):
        self._conn = conn
        self._folder_id = folder_id
        self._going = going
        self._packs_going = packs_going
        self._as_indexed: dict[tuple[int, str], bool] = {}

    def holds(self, digest: bytes) -> bool:
        for row in self._conn.execute(
            "SELECT f.pack_id, f.relative_path, f.size_bytes, f.mtime_ns, p.stl_out_path FROM pack_files f "
            "JOIN packs p ON p.id = f.pack_id "
            "WHERE f.sha256 = ? AND p.folder_id = ? AND p.missing_since IS NULL",
            (digest, self._folder_id),
        ):
            key = (row["pack_id"], row["relative_path"])
            if key in self._going or row["pack_id"] in self._packs_going:
                continue
            same = self._as_indexed.get(key)
            if same is None:
                try:
                    found = os.lstat(Path(row["stl_out_path"]) / row["relative_path"])
                    same = library_db.as_indexed(found, row["size_bytes"], row["mtime_ns"])
                except OSError:
                    same = False
                self._as_indexed[key] = same
            if same:
                return True
        return False


# --- the proof ---------------------------------------------------------------------


@dataclass
class _Proof:
    """What an archive pulled out holds: its files the library holds, its
    junk, and what goes into the pack - (the file pulled out, its path in
    the archive's folder, its SHA-256)."""

    held: int = 0
    junk: int = 0
    moving: list[tuple[Path, str, bytes]] = field(default_factory=list)
    #: Programs only the archive held, by their path in it: left out, never
    #: put in the pack.
    programs: list[str] = field(default_factory=list)


@dataclass
class _Context:
    config: Config
    holders: _Holders
    kinds: frozenset
    #: Where each archive is pulled out, a folder of its own each time.
    scratch: Path
    #: The action's Stop, looked at while an archive is pulled out and
    #: proved, file by file.
    cancel: threading.Event | None = None
    #: What a log line calls the archive in hand.
    what: str = ""


class _Stopped(Exception):
    """The Stop reached the archive in hand: it is kept as it was, nothing
    of it deleted, and the action ends."""


def _is_junk(name: str, size: int, path: Path, kinds: frozenset) -> bool:
    """Junk the library's choices remove, by its name and its bytes: left
    behind with the archive, as the Junk step would remove it."""
    kind = junk.kind_of(name, size)
    if kind is None or kind not in kinds or junk.needs_context(kind):
        return False
    return junk.confirmed(name, kind, file_head.read_head(path, junk.HEAD_BYTES))


def _files_in(tree: Path) -> list[tuple[str, Path]]:
    """Each file pulled out into `tree`, as (its path inside, its path), a
    Mac's left out. A link, or anything that is not a file or a folder,
    keeps the archive."""
    files: list[tuple[str, Path]] = []
    pending = [tree]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                relative = Path(entry.path).relative_to(tree).as_posix()
                if is_macos_metadata_path(relative):
                    continue
                if entry.is_symlink():
                    raise _Stays(f"“{relative}” in it is a link")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    files.append((relative, Path(entry.path)))
                else:
                    raise _Stays(f"“{relative}” in it is not a file")
    return sorted(files)


def _all_out(listed: list[ArchiveEntry], found: list[tuple[int, int]]) -> bool:
    """Every file the archive lists was pulled out, matched by size and
    CRC32 rather than by name: the tools that list and the tools that
    extract may spell an old zip's names differently. A listing without
    a CRC32 for a file is matched by its size."""
    exact = Counter(found)
    sizes = Counter(size for size, _crc in found)
    unchecked = []
    for entry in listed:
        if entry.crc32 is None:
            unchecked.append(entry.size_bytes)
            continue
        key = (entry.size_bytes, entry.crc32)
        if exact[key] <= 0:
            return False
        exact[key] -= 1
        sizes[entry.size_bytes] -= 1
    for size in unchecked:
        if sizes[size] <= 0:
            return False
        sizes[size] -= 1
    return True


def _room(config, where: Path, unpacked_bytes: int) -> bool:
    """`where` - stl_tmp, or the library's share - has room for this much,
    with the margin and above the floor a run keeps."""
    try:
        free = shutil.disk_usage(where).free
    except OSError:
        return False
    need = int(unpacked_bytes * config.free_space_safety_margin)
    return free - need >= int(config.free_space_floor_gb * 1024**3)


def _pull_out(
    archive: Path, kind: str, into: Path, unpacked_bytes: int, cancel: threading.Event | None = None
) -> None:
    """The whole archive extracted into `into`, or _Stays; _Stopped when
    the Stop killed the tool."""
    timeout = archive_tools.effective_timeout_seconds(EXTRACTION_TIMEOUT_SECONDS, unpacked_bytes)
    result = _EXTRACT[kind](archive, into, timeout, cancel=cancel)
    if result.success:
        return
    if result.stopped:
        raise _Stopped
    if result.password_protected:
        raise _Stays("it needs a password")
    if result.timed_out:
        raise _Stays("it took too long to extract")
    if result.tool_missing:
        raise _Stays(f"{archive_tools.tool_for_ext(kind)} is not installed")
    raise _Stays("it was not extracted in full")


def _prove(
    archive: Path,
    kind: str,
    ctx: _Context,
    proof: _Proof,
    *,
    into: Path | None = None,
    to: str = "",
    inside: str = "",
    depth: int = 0,
) -> int:
    """`archive` pulled out into `into`, or a folder of its own under
    `stl_tmp`, every file it lists checked out, and each held, junk, or a
    picture or a document to put in the pack - an archive inside it that
    the library lacks pulled out and proved the same way, as the way in
    opens one: into a folder of its name. `to` is where its files go in
    the archive's folder, `inside` its path inside the outer archive, for
    saying which file keeps it. Its unpacked size; raises _Lacks at the
    first file the library lacks, and _Stays for anything else."""
    named = f"“{inside.rstrip('/')}” in it" if inside else "it"
    listed = archive_tools.list_archive_contents(archive, kind)
    if listed is None:
        raise _Stays(f"{named} does not open")
    listed = _files_of(listed)
    unpacked = sum(entry.size_bytes for entry in listed)
    if not _room(ctx.config, ctx.scratch, unpacked):
        raise _Stays("the unpacking folder does not have enough free space to extract it")
    here = into if into is not None else Path(tempfile.mkdtemp(dir=ctx.scratch, prefix="out-"))
    _pull_out(archive, kind, here, unpacked, ctx.cancel)
    # Step 4 of the way in (execution/arrivals.py), a copy's files read as
    # an opened archive's are, before anything below names one: a name
    # that is not UTF-8 is read in the DOS code page it was written in.
    # Kept under its bytes, a copy's picture reached the pack where no
    # page lists it, or failed on a share that refuses the name. Made
    # writable first, as a download is, or a folder extracted read-only
    # refuses the rename.
    make_tree_writable(here)
    arrivals.read_names(here, f"“{inside.rstrip('/')}” in {ctx.what}" if inside else ctx.what)
    hashed: list[tuple[str, Path, int, int, bytes]] = []
    for relative, path in _files_in(here):
        if is_cancelled(ctx.cancel):
            raise _Stopped
        crc, digest, size = hash_file(path)
        hashed.append((relative, path, size, crc, digest))
    if not _all_out(listed, [(size, crc) for _r, _p, size, crc, _d in hashed]):
        raise _Stays(f"{named} was not extracted in full")
    for relative, path, size, _crc, digest in hashed:
        name = relative.rsplit("/", 1)[-1]
        if ctx.holders.holds(digest):
            proof.held += 1
        elif _is_junk(name, size, path, ctx.kinds):
            proof.junk += 1
        elif junk.video_or_program(name) == "program":
            proof.programs.append(f"{inside}{relative}")
        elif beside_copies(name, size):
            proof.moving.append((path, f"{to}{relative}", digest))
        elif _ext(name) in ARCHIVE_EXTS and depth < NESTED_DEPTH and (inner := _kind_by_bytes(path, size)):
            parent, _, file_name = relative.rpartition("/")
            folder = (f"{parent}/" if parent else "") + file_name.rsplit(".", 1)[0]
            _prove(path, inner, ctx, proof, to=f"{to}{folder}/", inside=f"{inside}{relative}/", depth=depth + 1)
        else:
            raise _Lacks(f"“{inside}{relative}” in it is not in the library")
    return unpacked


# --- opening one -------------------------------------------------------------------


def _sizes(tree: Path) -> dict[str, int]:
    found: dict[str, int] = {}
    for top, _dirs, names in os.walk(tree):
        for name in names:
            path = Path(top) / name
            found[path.relative_to(tree).as_posix()] = os.lstat(path).st_size
    return found


def _digests(tree: Path) -> dict[str, bytes]:
    """Every file's SHA-256, by its path in the tree, in path order: what
    `_copy_in` proves the copy in the pack against before the archive is
    deleted (a check by size alone would prove nothing about the content)."""
    found: dict[str, bytes] = {}
    for top, _dirs, names in os.walk(tree):
        for name in sorted(names):
            path = Path(top) / name
            if path.is_symlink():
                continue
            found[path.relative_to(tree).as_posix()] = hash_file(path)[1]
    return dict(sorted(found.items()))


# --- into the pack -----------------------------------------------------------------


def folder_for(archive: Path, kind: str) -> Path:
    """Where what came out of an archive goes in its pack: a folder beside
    it named after it, as the way in names one it opens - with its kind
    after the name when that is taken, then a number."""
    stem = archive.stem if archive.suffix.lower().lstrip(".") in ARCHIVE_EXTS else archive.name
    candidate = archive.parent / stem
    n = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = archive.parent / (f"{stem} ({kind})" if n == 1 else f"{stem} ({kind}) ({n})")
        n += 1
    return candidate


def _copy_in(config: Config, archive: Path, kind: str, tree: Path, digests: dict[str, bytes] | None = None) -> Path:
    """`tree`, laid out in `stl_tmp` as it goes, copied into the pack under
    a hidden name, given the library's modes, every file checked - its
    size, and its SHA-256 when `digests` names it - and renamed into place
    as the archive's folder (library_moves.copy_in): a copy cut short
    leaves no folder that looks finished, and the next start removes it.
    The folder; _Stays when it could not be put there."""

    def whole(hidden: Path) -> None:
        if _sizes(hidden) != _sizes(tree):
            raise _Stays("what was in it did not copy into the pack whole")
        for relative, digest in (digests or {}).items():
            if hash_file(hidden / relative)[1] != digest:
                raise _Stays(f"“{relative}” did not copy into the pack whole")

    folder = folder_for(archive, kind)
    try:
        with library_moves.in_hand(config.config_path, folder) as making:
            library_moves.copy_in(tree, folder, making=making, check=whole)
    except OSError as exc:
        why = access_problems.report(archive.parent, exc, doing="write to")
        raise _Stays(f"what was in it could not be put in the pack: {why}") from exc
    return folder


def _stage(moving: list[tuple[Path, str, bytes]], work: Path) -> Path:
    """The pictures and documents only a copy held, laid out as they go."""
    stage = work / "stage"
    stage.mkdir()
    for source, relative, _digest in moving:
        target = stage / relative
        if target.exists():
            raise _Stays(f"two of its files would be “{relative}”")
        target.parent.mkdir(parents=True, exist_ok=True)
        copying.move(source, target)
    return stage


# --- each archive ------------------------------------------------------------------


def _as_looked(path: Path, archive: Archive) -> str | None:
    """None while the archive is still the size and time the look found;
    "gone" when the share no longer has it; otherwise why it stays."""
    try:
        found = os.lstat(path)
    except OSError as exc:
        if access_problems.is_absent(exc):
            return "gone"
        return access_problems.report(path, exc, doing="look at")
    if not library_db.as_indexed(found, archive.size_bytes, archive.mtime_ns):
        return "it changed since it was checked"
    return None


def _still_as_looked(path: Path, archive: Archive) -> None:
    changed = _as_looked(path, archive)
    if changed is not None:
        raise _Stays("it went while it was read" if changed == "gone" else "it changed while it was read")


def _act(conn: sqlite3.Connection, ctx: _Context, listed: Listed, who: str, result: Removed, marketing_db) -> None:
    """One archive: proved a copy and removed, or opened and removed, or
    kept with why."""
    archive = listed.archive
    where = f"“{archive.path}” in “{listed.pack}”"
    key = (archive.pack_id, archive.path)
    pack = library_db.get_pack(conn, archive.pack_id)
    if pack is None:
        result.taken.add(key)
        result.gone += 1
        return
    pack_dir = Path(pack["stl_out_path"])
    path = pack_dir / archive.path
    changed = _as_looked(path, archive)
    if changed == "gone":
        result.taken.add(key)
        result.gone += 1
        return
    if changed is not None:
        result.kept.append((where, changed))
        return
    what = f"the archive “{archive.path}” in {pack_deletion.what(pack)}"
    work = Path(tempfile.mkdtemp(dir=ctx.scratch, prefix="archive-"))
    try:
        proof = _Proof()
        out = work / "out"
        out.mkdir()
        opening = False
        models_before = len(library_db.list_models(conn, archive.pack_id))
        try:
            try:
                _prove(path, archive.kind, replace(ctx, scratch=work, what=what), proof, into=out)
            except _Lacks:
                if archive.verdict is not Verdict.OPEN:
                    raise
                opening = True
            _still_as_looked(path, archive)
            if opening:
                unpacked = sum(_sizes(out).values())
                timeout = archive_tools.effective_timeout_seconds(EXTRACTION_TIMEOUT_SECONDS, unpacked)
                # Put in the shape a download's is on the way in, steps 3
                # to 9 of execution/arrivals.py. Not its names, steps 10 and
                # 11 (arrivals.name_files): a file without an extension or
                # with the wrong one is the Extensions step's, which comes
                # right after this one (architecture.md, "Archives inside
                # the packs").
                try:
                    shaped = arrivals.shape(out, ctx.kinds, timeout, name=what)
                except arrivals.InsideFails as failed:
                    raise _Stays(f"an archive inside it does not open: {failed.result.error_detail}") from None
                # The share's room is asked of what will be copied: the tree
                # once the archives inside it are opened, not their packed
                # size.
                if not _room(ctx.config, pack_dir, sum(_sizes(out).values())):
                    raise _Stays("the library's share has no room for what is in it")
                pictures = arrivals.pictures_carried_in(out)
                folder = _copy_in(ctx.config, path, archive.kind, out, _digests(out)) if any(out.iterdir()) else None
                if folder is not None and pictures:
                    prefix = folder.relative_to(pack_dir).as_posix()
                    library_db.record_pack_original_images(
                        conn,
                        archive.pack_id,
                        library_db.pack_original_images(conn, archive.pack_id) | {f"{prefix}/{p}" for p in pictures},
                    )
                logger.info(
                    "%s extracted %s into %s (%d junk file(s) left out, %d archive(s) inside it extracted)",
                    who,
                    what,
                    folder.relative_to(pack_dir).as_posix() if folder is not None else "nothing",
                    shaped.junk,
                    shaped.opened,
                )
                proved = "every file in it is now in the pack, in its own folder"
                listed = change_list.Listed(
                    "Unpacked into the pack, then deleted.",
                    change_list.UNPACKED,
                    change_list.ARCHIVE,
                    folder,
                )
            else:
                folder = None
                if proof.moving:
                    digests = {relative: digest for _source, relative, digest in proof.moving}
                    folder = _copy_in(ctx.config, path, archive.kind, _stage(proof.moving, work), digests)
                    logger.info(
                        "%s put %d picture(s), document(s) and video(s) only %s held in %s",
                        who,
                        len(proof.moving),
                        what,
                        folder.relative_to(pack_dir).as_posix(),
                    )
                if proof.programs:
                    logger.info(
                        "%s left out %d program(s) only %s held, not kept: %s",
                        who,
                        len(proof.programs),
                        what,
                        ", ".join(proof.programs[:5]),
                    )
                proved = (
                    f"every file in it is in the library ({proof.held} held, {proof.junk} junk, "
                    f"{len(proof.moving)} put in the pack, {len(proof.programs)} program(s) left out)"
                )
                said = "The library already holds every model in the archive."
                if folder is not None:
                    said += (
                        f" {_counted(len(proof.moving), 'other file')} of the archive "
                        f"{'was' if len(proof.moving) == 1 else 'were'} unpacked into the pack."
                    )
                if proof.programs:
                    said += f" {_counted(len(proof.programs), 'program')} in the archive went with the archive."
                listed = change_list.Listed(said, kind=change_list.ARCHIVE, became=folder)
        except _Stays as stays:
            result.kept.append((where, stays.why))
            logger.info("%s kept %s: %s", who, what, stays.why)
            return
        except OSError as exc:
            result.kept.append((where, access_problems.report(path, exc, doing="extract")))
            return
        # The line before and after, and the folder it alone was in are
        # the deletion's.
        with deletions.deleting(who, pack_dir, pack_deletion.what(pack), what, proved) as going:
            removal = going.file(archive.path, listed=listed)
        if removal.done:
            result.taken.add(key)
            if opening:
                result.opened += 1
                result.opened_bytes += archive.size_bytes
            else:
                result.archives += 1
                result.size_bytes += archive.size_bytes
                result.moved += len(proof.moving)
                result.programs += len(proof.programs)
                if archive.verdict is Verdict.OPEN:
                    result.became_copies += 1
        else:
            if not opening:
                result.moved += len(proof.moving)
            result.failed.append((where, f"it could not be deleted: {removal.describe()}"))
        try:
            reconcile.refresh_pack(conn, archive.pack_id, pack_dir, marketing_db)
        except Exception:  # noqa: BLE001 - the archive is gone either way; the next look reads it so
            logger.exception("%s could not read %s again after %s", who, pack_deletion.what(pack), what)
            result.unread += 1
        if opening:
            result.models += max(0, len(library_db.list_models(conn, archive.pack_id)) - models_before)
    finally:
        # An archive can keep its folders read-only.
        scratch_folders.remove_tree(work)


def _counted(count: int, what: str) -> str:
    return f"{count:,} {what}{'' if count == 1 else 's'}"


def _delete_pack(conn: sqlite3.Connection, config: Config, listed: list[Listed], who: str, result: Removed) -> None:
    """A pack holding nothing but archives that do not open: each still as
    the look found it, the pack still holding no model and nothing else
    but pictures, documents and junk (junk.first_other_file), then deleted
    as Delete pack deletes one."""
    first = listed[0]
    keys = {(a.archive.pack_id, a.archive.path) for a in listed}
    row = library_db.get_pack(conn, first.archive.pack_id)
    if row is None:
        result.taken |= keys
        result.gone += len(keys)
        return
    pack_dir = Path(row["stl_out_path"])
    if library_db.list_models(conn, row["id"]):
        result.kept.append((f"“{first.pack}”", "it holds a model now"))
        return
    for a in listed:
        changed = _as_looked(pack_dir / a.archive.path, a.archive)
        if changed is not None:
            why = "its archive is missing" if changed == "gone" else f"its archive “{a.archive.path}”: {changed}"
            result.kept.append((f"“{first.pack}”", why))
            return
    other = junk.first_other_file(pack_dir, passing=frozenset(a.archive.path for a in listed))
    if other is not None:
        result.kept.append((f"“{first.pack}”", junk.held(other, "checked")))
        return
    problem = pack_deletion.delete_pack(
        conn,
        config,
        row,
        who,
        because=_PACK_GOES,
        listed="The archive in the pack does not open, and the pack holds no model.",
    )
    if problem is None:
        result.packs_deleted.append(first.pack)
        result.taken |= keys
    else:
        result.failed.append((f"“{first.pack}”", problem))


def _record_without(config_path: Path, library: library_folders.LibraryFolder, record: Record, taken) -> None:
    """The look's record written again without what the action took, so
    the page lists what is left - unless a look has written its own since."""
    if not taken:
        return
    now = load(config_path, library)
    if now is None or now.looked_at != record.looked_at:
        return
    try:
        save(config_path, replace(now, archives=tuple(a for a in now.archives if (a.pack_id, a.path) not in taken)))
    except OSError as exc:
        logger.warning("The archives record for %s could not be written again: %s", library.path, exc)


def remove_archives(
    config: Config,
    folder_id: int,
    fingerprint: str,
    *,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[Removed], None] | None = None,
) -> Removed:
    """Do what the page showed - the list whose fingerprint is
    `fingerprint` - on the worker's own connection: the archives to open
    first, so a copy of what one holds is proved against what came out of
    it; then the copies; then the packs holding nothing but an archive
    that does not open. Refused with ArchivesRefused, before anything
    changes, when the library is not there, may not be written, has no
    look, or its list is not the one the page showed. A Stop is honoured
    between archives, and within one while it is pulled out and proved:
    the tool is killed and the archive kept as it was, since nothing is
    deleted until the proof is whole."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise ArchivesRefused("There is no such library.")
        try:
            library_folders.refuse_writes(conn, library, "removed")
        except library_folders.WriteRefused as exc:
            raise ArchivesRefused(str(exc)) from exc
        record = load(config.config_path, library)
        if record is None:
            raise ArchivesRefused("This library's archives have not been checked yet: press Check first.")
        found = listing(conn, library, record)
        if found.fingerprint != fingerprint:
            raise ArchivesRefused("The library has changed since the page was drawn: look at the list again.")
        archives = [*found.to_open, *found.copies]
        packs: dict[int, list[Listed]] = {}
        for a in found.broken:
            if a.pack_goes:
                packs.setdefault(a.archive.pack_id, []).append(a)
        going = {(a.archive.pack_id, a.archive.path) for a in archives}
        result = Removed(total=len(archives) + len(packs))
        scratch = scratch_folders.make(config.config_path, Path(config.stl_tmp_path), ".omnichest-archives-")
        ctx = _Context(config, _Holders(conn, library.id, going, set(packs)), junk.kinds_of(library), scratch, cancel)
        marketing_db = load_with_override(config.config_path)
        stopped = False
        try:
            for a in archives:
                if is_cancelled(cancel):
                    stopped = True
                    break
                try:
                    _act(conn, ctx, a, who, result, marketing_db)
                except _Stopped:
                    logger.info("%s stopped Process archives while “%s” was read: it is kept", who, a.archive.path)
                    stopped = True
                    break
                result.visited += 1
                if on_progress is not None:
                    on_progress(result)
            if not stopped:
                for listed in packs.values():
                    if is_cancelled(cancel):
                        stopped = True
                        break
                    _delete_pack(conn, config, listed, who, result)
                    result.visited += 1
                    if on_progress is not None:
                        on_progress(result)
        finally:
            scratch_folders.remove(config.config_path, scratch)
            # Stopped, or cut off by an error, too: what went is gone.
            _record_without(config.config_path, library, record, result.taken)
        result.finished = not stopped
        return result
    finally:
        conn.close()
