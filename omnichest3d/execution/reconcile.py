"""Reconcile the library database against what is actually on disk in
stl_out: adopt pack folders that have no `packs` row, and re-sync the
`models` rows of a pack whose contents changed underneath the tool.

Why this exists (real, measured): stl_out held 246 pack folders and `packs`
held 30 rows. 216 real packs had no row at all, so no `models` rows either -
no thumbnails, no search hits, no downloads, no favorite/wishlist marks.
They were invisible in the WebUI, which is the thing the tool exists to
provide.

They got there legitimately. They were processed while recording into
library_db was still gated behind config.allow_source_deletion (the bug
fixed in 875d7da) - the gate is gone, but nothing retroactively adopted
what was processed under it. Their stl_dl sources are long deleted, so
they can never be re-run: a reconcile pass is the only recovery short of
manual SQL.

It is not a one-off, either. The same drift appears whenever anything
touches stl_out outside the tool - a hand-moved folder, a rename, a
manual delete. architecture.md's Database section lists exactly this as
an open question ("how it stays in sync with the filesystem if files are
changed/removed outside the tool"), and execution/cut_off_run.py's docstring
calls "a stray stl_out folder with no packs row" a known-possible state
that until now was only ever caught reactively, by a later pre-check
reporting DESTINATION_COLLISION_STL_OUT.

Shaped after execution/thumbnailing.py, the existing precedent for a
library-wide, run-agnostic maintenance operation: safe to run at any
time, safe to interrupt (each pack commits on its own, and adopted
unit_ids are deterministic, so a re-run simply picks up where it left
off), and a per-pack failure is logged and skipped rather than aborting
the pass.

Two invariants worth stating up front, because both are load-bearing:

1. It NEVER deletes a `packs` row. A row whose folder has vanished is
   reported, never removed - the same refusal to touch stl_out that
   planning/collision.py's check_stl_out_collision already makes, for the
   same reason (stl_out is the permanent library, not scratch). It is
   marked, too (packs.missing_since), and an admin forgets it from the
   Libraries page's list of packs gone from the share, on confirmation
   (execution/gone_packs.py).

2. It NEVER writes run state - no write_run_meta, no
   write_current_run_pointer. A pointer would make a reading cut off
   look like a run cut off, for the next start to tidy up
   (execution/cut_off_run.py). The synthetic
   run_id below is only ever a `packs.run_id` value; nothing enumerates
   runs/, so a run_id with no meta file is harmless - and it doubles as
   an exact manual rollback handle
   (`DELETE FROM packs WHERE run_id = '<id>'`).
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from omnichest3d import access_problems, library_db, library_folders, locked_leftovers, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME, ORPHANED_FOLDER_PREFIX
from omnichest3d.execution import content_index, covers, macos_leftovers, moved_packs
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.execution.pack_scan import PackScan, PackSeen, scan_pack, see_pack
from omnichest3d.execution.read_ahead import ReadAhead
from omnichest3d.execution.signatures import manifest_hash_from_entries
from omnichest3d.macos_metadata import is_macos_metadata_name
from omnichest3d.naming.marketing_strings import MarketingStringDB, load_with_override

if TYPE_CHECKING:
    from omnichest3d.execution.library_watch import Placing

logger = logging.getLogger(__name__)


class ReconcileOutcome(str, Enum):
    ADOPTED = "adopted"
    MOVED = "moved"
    RESYNCED = "resynced"
    UNCHANGED = "unchanged"
    CONFLICT = "conflict"
    FAILED = "failed"


@dataclass
class ReconcileResult:
    run_id: str = ""
    adopted: list[str] = field(default_factory=list)
    adopted_models: int = 0
    resynced: list[str] = field(default_factory=list)
    models_added: int = 0
    models_removed: int = 0
    models_resized: int = 0
    # Model files moved inside their pack, each keeping its row;
    # index_rows_moved the same for the content index's rows.
    models_moved: int = 0
    # "old -> new" per pack whose display_name had drifted from its
    # folder. A rename is a resync, not an outcome of its own - see
    # _resync - so these packs are also counted in `resynced`.
    renamed: list[str] = field(default_factory=list)
    # "old -> new" per pack whose folder was moved or renamed outside the
    # tool, its row carried to where the folder is now. Neither adopted nor
    # resynced: the same pack, with everything it had, somewhere else.
    moved: list[str] = field(default_factory=list)
    # A folder with the model files of more than one gone pack, or one of
    # several with one's: adopted as new, the gone ones left missing, and
    # said here - "<new> could be any of: <old>, <old>".
    moves_unclear: list[str] = field(default_factory=list)
    # "pack/folder -> new" per folder moved out of a pack by hand, its
    # rows carried with it to a pack of its own.
    folders_carried: list[str] = field(default_factory=list)
    #: Folders moved by hand into another pack and carried there with
    #: their rows, as "from -> to".
    folders_carried_in: list[str] = field(default_factory=list)
    #: Rows a reading of one pack kept under a folder gone from it, for
    #: the library's next reading to carry or let go; a reading of the
    #: library holds none at its end.
    models_held: int = 0
    unchanged: int = 0
    conflicts: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # The same skips counted by SkipNote.kind, for the import's review, which
    # says how many of each there were.
    skip_kinds: dict[str, int] = field(default_factory=dict)
    # packs rows whose stl_out_path is gone from disk - REPORTED ONLY.
    missing_on_disk: list[str] = field(default_factory=list)
    # A library not walked because it is not there, one line each with
    # why (library_folders.state): none of its packs is called missing.
    unavailable: list[str] = field(default_factory=list)
    # Everything this pass could not list or look at, each already
    # logged with its reason (architecture.md, "Library permissions").
    # Summaries only point at the log; `access.summary()` is that line.
    access: access_problems.Tally = field(default_factory=access_problems.Tally)
    # Pack covers (architecture.md, "Pack covers"), by
    # source: how many packs had a cover recorded or changed this pass.
    # Counts rather than names - the big library has 11,767 packs and
    # ~5,000 of them have a cover, which is a number, not a list.
    covers_by_source: dict[str, int] = field(default_factory=dict)
    # Automatically-chosen covers NOT kept, because the same bytes are
    # some other pack's candidate too - the vendor-logo rule. See
    # covers.shared_cover_sha1s.
    covers_swept: int = 0
    # What a Mac left behind, by library id: each pack folder's, and the
    # entries at the library's top or in a category folder - the record a
    # whole reading writes for the page that removes them
    # (execution/macos_leftovers.py).
    macos: dict[int, list[macos_leftovers.PackLeftovers]] = field(default_factory=dict)
    macos_outside: dict[int, list[macos_leftovers.Leftover]] = field(default_factory=dict)
    # Packs auto-detected as resin. Surfaced because RESIN_NAME_SIGNAL
    # ("supported") substring-matches "unsupported" too: harmless when a
    # human records one pack at a time, worth being able to spot-check
    # when 216 are recorded unattended in one pass.
    resin_detected: list[str] = field(default_factory=list)
    # The content index kept current: files read again because their
    # size or mtime changed, and rows dropped for files that are gone.
    # Only packs a pass has already indexed - an adopted pack waits for
    # the library-wide pass.
    index_files_read: int = 0
    index_rows_removed: int = 0
    index_rows_moved: int = 0
    #: A look's alone: the packs whose changed files were not all read,
    #: since something else waited for the library. They are read before
    #: the walk goes on, so a reading holds none at its end.
    index_left_off: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class Noticed:
    """What the watching of a library noticed (execution/library_watch.py),
    for a reading of that and nothing else."""

    #: The pack folders to read, as paths.
    packs: frozenset[str]
    #: Every pack folder the library has, which the watching knows and a
    #: walk of the library would find.
    there: Collection[str]


class ReconcileProgress(Protocol):
    """Optional live-progress callback, same shape as
    planning.dryrun.DryRunProgress and execution.thumbnailing.
    ThumbnailProgress. unit_finished carries an outcome STRING rather
    than a bool (thumbnailing's `rendered`) - this operation has six
    distinct per-pack outcomes, not two.

    `index` counts the packs finished, not the walk's order: a folder set
    aside as a possible move (execution/moved_packs.py) is started in the
    walk and finished after it, when every other pack is."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def unit_started(self, index: int, total: int, name: str) -> None: ...
    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, outcome: str
    ) -> None: ...


def _adopted_unit_id(relative_path: str, folder_id: int) -> str:
    """Deterministic, so re-running reconcile adopts nothing twice and an
    interrupted pass resumes cleanly.

    The "adopted-" prefix keeps this namespace provably disjoint from a
    real discovery/models.py _unit_id, which is a bare 40-hex sha1. That
    disjointness is a safety property, not cosmetics: execution/cut_off_run.py
    finds a row by its run and a unit_id read out of that run's journal
    (library_db.find_pack_a_run_made), and a journal only ever contains
    real ones - so a tidy-up can never reach an adopted row.

    Keyed on the path RELATIVE to its library, so the same pack keeps the same id if
    that library's root is ever remapped. library_db.adopt_pack explains what happens
    when the absolute path moves but this does not.

    **And on the library it is in**, or the same `<category>/<pack>` adopted in two
    libraries derives one id, and `packs.unit_id` being UNIQUE, the second is never
    adopted. Two libraries may well both hold a `Music/Slash`. Library 1 keeps the id
    it always had, so no row changes; every other library hashes `"<id>:" + path`. The
    library is its row's id, not its path, so a remapped root still keeps its ids.
    """
    keyed = relative_path if folder_id == 1 else f"{folder_id}:{relative_path}"
    return f"adopted-{hashlib.sha1(keyed.encode('utf-8')).hexdigest()}"


def _accepted_at_from_mtime(pack_dir: Path) -> str:
    """The pack folder's mtime, formatted EXACTLY as library_db's
    _now_iso() formats a real one.

    Both matter. `accepted_at` is a TEXT column compared
    lexicographically (search_packs' ORDER BY accepted_at DESC), so a
    naive datetime.fromtimestamp() - no UTC offset, and shifted by local
    time - would sort as a prefix, before every real row, and be wrong
    by the TZ offset on top. And using now() instead of the mtime would
    collapse the library's whole chronology into one instant, floating
    216 adopted packs above everything genuinely recent.

    Captured once, at adoption, and never re-derived on a later pass:
    execution/thumbnailing.py writes _img_/ into pack directories, which
    mutates their mtimes, so a future "refresh accepted_at from mtime"
    would scramble the ordering the moment a backfill finishes.

    **A mtime in the future is clamped to now.** One library holds 2,262
    files dated between 2038 and 6666 - garbage timestamps that survived
    an extraction years ago - and while every one of them is a FILE
    today, not one of the directories this reads, that is luck rather
    than a property. A single such directory would pin its pack to the
    top of "recently added" for the next forty years, and because the
    value is captured once and never re-derived, correcting the folder
    afterwards would not fix the row. Clamping costs one comparison and
    removes the whole class. `execution/cleanup.py` corrects the disk
    itself; this is what makes the database right regardless.
    """
    now = datetime.now(tz=timezone.utc)
    stamped = datetime.fromtimestamp(pack_dir.stat().st_mtime, tz=timezone.utc)
    return (now if stamped > now else stamped).isoformat()



#: Why the walk passed over an entry, as SkipNote.kind names it: the
#: review counts by it, and the Libraries page's list of what was skipped
#: groups by it and says each in words (execution/import_review.py).
SKIP_FILE_IN_LIBRARY = "file-in-library-folder"
SKIP_FILE_IN_CATEGORY = "file-in-category"
SKIP_HIDDEN = "hidden"
SKIP_PREVIEWS = "previews"
SKIP_ORPHANS = "orphans"
SKIP_LINK = "link"
SKIP_UNREADABLE = "unreadable"
SKIP_MACOS = "left-by-a-mac"
SKIP_UNNAMED = "name-not-utf8"
SKIP_OTHER = "other"

#: The reason for SKIP_UNNAMED: a category or pack folder whose name is
#: not UTF-8, which no row can hold.
NAME_NOT_UTF8 = "its name is not UTF-8"

#: The reasons for SKIP_MACOS: a file or folder a Mac leaves behind at
#: the library's top or in a category folder, and a pack folder holding
#: nothing else.
LEFT_BY_A_MAC = "left by a Mac"
ONLY_LEFT_BY_A_MAC = "holds only files a Mac leaves behind"


@dataclass(frozen=True)
class SkipNote:
    """One entry the walk did not take as a pack, and why. `str()` is the
    line every report has always printed - "Cat (category level: not a
    directory)", "Cat/notes.txt (not a directory)" - and `kind` is what
    that reason is, decided where the reason is, never read back out of
    the line: a reason quoting the share's own error can hold anything."""

    #: Inside the library: "Cat" at the category level, "Cat/name" below
    #: it, or a pack folder's own name for a skip made while reading it.
    path: str
    reason: str
    category_level: bool = False
    #: A folder, not a file - said for a Mac's leftovers, which the
    #: reading's record lists (execution/macos_leftovers.py).
    folder: bool = False

    def __str__(self) -> str:
        if self.category_level:
            return f"{self.path} (category level: {self.reason})"
        return f"{self.path} ({self.reason})"

    @property
    def kind(self) -> str:
        if self.reason == "not a directory":
            return SKIP_FILE_IN_LIBRARY if self.category_level else SKIP_FILE_IN_CATEGORY
        if self.reason == "dot-prefixed":
            return SKIP_HIDDEN
        if self.reason == "generated preview folder":
            return SKIP_PREVIEWS
        if self.reason == "orphan dump folder":
            return SKIP_ORPHANS
        if self.reason in ("symlink", "resolves outside its library"):
            return SKIP_LINK
        if self.reason.startswith(("cannot be looked at", "cannot be listed")):
            return SKIP_UNREADABLE
        if self.reason in (LEFT_BY_A_MAC, ONLY_LEFT_BY_A_MAC):
            return SKIP_MACOS
        if self.reason == NAME_NOT_UTF8:
            return SKIP_UNNAMED
        return SKIP_OTHER


def _note_skip(result: ReconcileResult, note: SkipNote, prefix: str = "") -> None:
    result.skipped.append(prefix + str(note))
    result.skip_kinds[note.kind] = result.skip_kinds.get(note.kind, 0) + 1


def _is_skippable(entry: Path, tally: access_problems.Tally | None = None) -> str | None:
    """Returns a human-readable reason to skip, or None to proceed.

    One lstat, and its failure is a reason of its own: `is_dir()` answers
    False for an entry it was refused a look at, which used to report a
    permission problem as "not a directory".
    """
    name = entry.name
    tally = tally if tally is not None else access_problems.Tally()
    if not access_problems.nameable(name):
        tally.unnamed(entry)
        return NAME_NOT_UTF8
    try:
        mode = entry.lstat().st_mode
    except OSError as exc:
        return f"cannot be looked at: {tally.add(entry, exc, doing='look at')}"
    if stat.S_ISLNK(mode):
        return "symlink"
    if not stat.S_ISDIR(mode):
        return "not a directory"
    if name.startswith("."):
        # pathlib does not hide dotfiles, and .Trash-1000 is a real
        # thing on an Unraid share.
        return "dot-prefixed"
    if name == IMG_FOLDER_NAME:
        return "generated preview folder"
    return None


def iter_pack_dirs(
    stl_out_root: Path, tally: access_problems.Tally | None = None
) -> tuple[list[Path], list[str]]:
    """Walks EXACTLY two levels - stl_out/<category>/<pack> - matching
    what planning/destination.py writes
    (stl_out_root / UNSORTED_CATEGORY_NAME / folder_name).

    One level must never be added as a fallback, and this is worth being
    blunt about: if category folders were treated as candidate packs,
    _UNSORTED itself becomes a pack row owning every model in the
    library. Delete Pack would then be one click away from removing the
    whole thing.

    That click is refused on its own account - paths.py's
    pack_folder_within_library requires a pack row's path to sit EXACTLY
    two levels below its library's root, which a category folder does not.
    This docstring is why that depth check exists. It does not make
    one-level adoption safe: it makes the consequence a refusal instead of
    a catastrophe, and _UNSORTED-as-a-pack would still be wrong in every
    other way. There is still no content heuristic worth it.

    Returns (pack_dirs, skip_notes), each note its line (SkipNote's
    str); walk_pack_dirs gives the notes themselves. Skips are REPORTED
    rather than silently dropped - a loose .stl sitting directly in a
    category folder is information, not noise.

    Public, and named that way, because execution/cleanup.py walks the
    library too. Two components asking "what is a pack?" and answering it
    separately is how one of them ends up sweeping a category folder, so
    they ask this instead.

    A category folder it cannot list is a skip note like any other, and
    is logged with its reason through `tally`. It used to raise out of
    here and end the whole pass. The library's root itself still raises:
    with nothing listable there is no pass to run.
    """
    pack_dirs, notes = walk_pack_dirs(stl_out_root, tally)
    return pack_dirs, [str(note) for note in notes]


def _left_by_a_mac(entry: Path, reason: str | None) -> bool | None:
    """Whether a top-level or category-level entry is a folder (True) or a
    file (False) a Mac leaves behind - a `__MACOSX` that would otherwise
    be walked as a category or a pack, a `.DS_Store` that would be a file
    in the wrong place - or None when it is not one. A link or an entry
    that could not be looked at keeps its own reason."""
    if not is_macos_metadata_name(entry.name):
        return None
    if reason is None:
        return True
    if reason in ("not a directory", "dot-prefixed"):
        return reason == "dot-prefixed"
    return None


def walk_pack_dirs(
    stl_out_root: Path,
    tally: access_problems.Tally | None = None,
    *,
    before_listing: Callable[[Path], None] = lambda folder: None,
) -> tuple[list[Path], list[SkipNote]]:
    """iter_pack_dirs, with each skip a SkipNote: its path, its reason,
    and the kind of thing it is. `before_listing` is called with the
    library's folder and with each category's, before it is listed
    (execution/library_watch.py)."""
    pack_dirs: list[Path] = []
    skipped: list[SkipNote] = []
    tally = tally if tally is not None else access_problems.Tally()

    if not stl_out_root.is_dir():
        return pack_dirs, skipped

    before_listing(stl_out_root)
    for category, note in categories_in(stl_out_root, tally):
        if note is not None:
            skipped.append(note)
            continue
        before_listing(category)
        found, notes = packs_in_category(category, tally)
        pack_dirs.extend(found)
        skipped.extend(notes)

    return pack_dirs, skipped


def categories_in(
    stl_out_root: Path, tally: access_problems.Tally
) -> Iterator[tuple[Path, SkipNote | None]]:
    """Each entry of a library's own folder, by name: a category folder
    with None, or what else it is, with its skip note."""
    for entry in sorted(stl_out_root.iterdir(), key=lambda p: p.name):
        reason = _is_skippable(entry, tally)
        mac = _left_by_a_mac(entry, reason)
        if mac is not None:
            yield entry, SkipNote(entry.name, LEFT_BY_A_MAC, category_level=True, folder=mac)
        elif reason is not None:
            yield entry, SkipNote(access_problems.shown(entry.name), reason, category_level=True)
        else:
            yield entry, None


def packs_in_category(
    category: Path,
    tally: access_problems.Tally,
    *,
    but: Collection[str] = (),
    until: Callable[[], bool] = lambda: False,
) -> tuple[list[Path], list[SkipNote]]:
    """The pack folders of one category folder, and what else is in it,
    less the names the caller knows (`but`), which are not looked at.
    `until` is asked before each entry, and ends the look when it says so
    (execution/folder_check.py)."""
    pack_dirs: list[Path] = []
    skipped: list[SkipNote] = []
    try:
        packs = sorted((p for p in category.iterdir() if p.name not in but), key=lambda p: p.name)
    except OSError as exc:
        reason = tally.add(category, exc, doing="list")
        return [], [SkipNote(category.name, f"cannot be listed: {reason}", category_level=True)]
    for pack in packs:
        if until():
            break
        note = _no_pack(pack, tally)
        if note is None:
            pack_dirs.append(pack)
        else:
            skipped.append(note)
    return pack_dirs, skipped


def _no_pack(entry: Path, tally: access_problems.Tally) -> SkipNote | None:
    """Why an entry of a category folder is no pack, or None for one that
    is."""
    path = f"{entry.parent.name}/{entry.name}"
    reason = _is_skippable(entry, tally)
    mac = _left_by_a_mac(entry, reason)
    if mac is not None:
        return SkipNote(path, LEFT_BY_A_MAC, folder=mac)
    if reason is not None:
        return SkipNote(access_problems.shown(path), reason)
    if entry.name.startswith(ORPHANED_FOLDER_PREFIX):
        # The dated orphan dump, shared across units and runs - a bag of
        # loose unrecognized files, never a pack.
        return SkipNote(path, "orphan dump folder")
    return None


def _adopt(
    conn: sqlite3.Connection,
    pack_dir: Path,
    relative_path: str,
    scan: PackScan,
    run_id: str,
    result: ReconcileResult,
    dry_run: bool,
    folder_id: int | None,
) -> ReconcileOutcome:
    resin = library_db.detect_resin_signal_from_names(pack_dir.name, scan.entry_names, scan.file_exts)
    # A hash over a subset would read as authoritative while being
    # wrong; NULL honestly reads as "not known".
    manifest = None if not scan.complete else manifest_hash_from_entries(scan.manifest_entries)

    if not dry_run:
        assert folder_id is not None, "a pass that writes has synced its library"
        try:
            library_db.adopt_pack(
                conn,
                unit_id=_adopted_unit_id(relative_path, folder_id),
                display_name=pack_dir.name,
                stl_out_path=str(pack_dir),
                run_id=run_id,
                accepted_at=_accepted_at_from_mtime(pack_dir),
                print_technology="resin" if resin else None,
                dest_manifest_hash=manifest,
                model_rows=scan.model_rows,
            )
        except library_db.PackConflictError as e:
            result.conflicts.append(str(e))
            return ReconcileOutcome.CONFLICT

    result.adopted.append(pack_dir.name)
    result.adopted_models += len(scan.model_rows)
    if resin:
        result.resin_detected.append(pack_dir.name)
    return ReconcileOutcome.ADOPTED


def _resync(
    conn: sqlite3.Connection,
    pack_dir: Path,
    existing: sqlite3.Row,
    scan: PackScan,
    result: ReconcileResult,
    dry_run: bool,
    *,
    carried: bool = False,
    leaving: frozenset[str] = frozenset(),
    ins: moved_packs.FolderInFinder | None = None,
) -> ReconcileOutcome:
    """Brings an already-recorded pack's `models` rows back in line with
    what is on disk, as a diff keyed on relative_path rather than a
    delete-and-rebuild.

    **A model moved inside its pack keeps its row**: a file gone and a
    new file of the same name and size elsewhere in the pack are one
    model, its path rewritten, when that name and size is one file's on
    each side (moved_packs. moved_inside). A wrapper folder flattened by
    hand used to cost every model in it its row: 111 models and 76
    thumbnails on one real case (execution/cleanup.py).

    `carried`: a pack _carry just carried here, counted as moved rather
    than resynced, and named by the carry. `leaving`: its folders, at any
    depth, this reading carried to packs of their own - their rows went
    with them, and in a dry run, which carries nothing, they are not
    called vanished either.

    `ins`, the reading's search for folders moved into another pack: a
    folder new inside this pack whose model files are a folder's gone
    from another is carried here, its rows and all, and not added; and
    this pack's rows under a folder gone from it are held rather than
    deleted, for a pack read later to take - the reading deletes those no
    pack took once the walk is whole.

    The end state is identical either way, but the route matters a great
    deal. Deleting a models row cascades to thumbnail_failures and
    user_marks, unlinks the print_job_objects that named it (ON DELETE
    SET NULL), and takes its rendered thumbnail by delete_model's
    explicit delete - thumbnails live across an ATTACH, where a cascade
    cannot reach. The row itself carries printed_status, printer_id,
    print_technology and orientation - all user-owned. Rebuilding
    wholesale would silently destroy all of that for every model,
    including thumbnails that cost ~37s each to re-render. Diffing means
    only a file that GENUINELY disappeared loses any of that.

    It also corrects a display_name that has drifted from the pack
    folder's name, which is what that column is defined to be (see
    library_db.record_accepted_unit). The rows that need it are the ones
    the runner wrote before it started naming a pack after its folder -
    26 of 246 real packs, showing a raw pre-sanitization source name in
    the WebUI and unfindable by the name the user could see on disk.

    Worth being precise about what this does NOT catch, since it is
    tempting to read it as general: reconcile finds a pack by
    stl_out_path, so a folder someone RENAMES by hand is not seen here
    at all. Its row is carried to the new path by _carry, when its model
    files are the folder's (execution/moved_packs.py); otherwise its old
    row goes to missing_on_disk and its new path is adopted as a
    brand-new pack. Correcting a name in place only ever happens for a
    row whose path still matches.

    Note what decides drift: the model set, NOT dest_manifest_hash.
    signatures.manifest_hash covers every file under the pack, including
    the _img_ preview PNGs that thumbnailing writes there - so running a
    thumbnail backfill changes every pack's manifest hash. Keying drift
    off that hash would report every pack as drifted forever, for a
    change that touched no models at all. The hash is stored and
    refreshed as provenance; it never decides anything.
    """
    pack_id = existing["id"]
    on_disk = {relative_path: (ext, size) for relative_path, ext, size in scan.model_rows}
    in_db = {row["relative_path"]: row["size_bytes"] for row in library_db.list_models(conn, pack_id)}

    added = on_disk.keys() - in_db.keys()
    # A row the walk did not return is only gone if the walk could have
    # returned it. Beneath a folder it could not list, or for a file it
    # could not stat, the row is unknown and stays - with its thumbnail,
    # marks and printed status.
    removed = {
        p for p in in_db.keys() - on_disk.keys() if not scan.is_unknown(p) and not moved_packs.under_any(p, leaving)
    }
    moved = moved_packs.moved_inside(
        in_db, {path: size for path, (_ext, size) in on_disk.items()}, removed, added
    )
    added = sorted(added - {new for _, new in moved})
    removed = sorted(removed - {old for old, _ in moved})
    resized = sorted(p for p in on_disk.keys() & in_db.keys() if on_disk[p][1] != in_db[p])
    deleted = removed
    if ins is not None:
        carried_in, moves_in = ins.carry_in(
            existing, added, {path: size for path, (_ext, size) in on_disk.items()}, in_db.keys(), dry_run
        )
        added = [path for path in added if path not in carried_in]
        deleted = ins.hold(existing, removed)
        result.models_held += len(removed) - len(deleted)
        for out, folder in moves_in:
            was = {"stl_out_path": f"{out.host['stl_out_path']}/{out.folder}", "folder_id": out.host["folder_id"]}
            now = {"stl_out_path": f"{pack_dir}/{folder}", "folder_id": existing["folder_id"]}
            moved_in = f"{library_folders.shown_path(conn, was)} -> {library_folders.shown_path(conn, now)}"
            logger.info("carried %s: a folder moved into another pack by hand", moved_in)
            result.folders_carried_in.append(moved_in)

    stale_name = not carried and existing["display_name"] != pack_dir.name

    if not (added or removed or resized or moved or stale_name):
        if not carried:
            result.unchanged += 1
        return ReconcileOutcome.UNCHANGED

    if not dry_run:
        if stale_name:
            library_db.set_pack_display_name(conn, pack_id, pack_dir.name)
        if moved:
            library_db.move_models(conn, pack_id, moved)
        for relative_path in added:
            ext, size = on_disk[relative_path]
            library_db.add_model(conn, pack_id, relative_path, ext, size)
        for relative_path in deleted:
            library_db.delete_model(conn, pack_id, relative_path)
        for relative_path in resized:
            library_db.model_file_changed(conn, pack_id, relative_path, on_disk[relative_path][1])
        library_db.set_pack_dest_manifest_hash(
            conn,
            pack_id,
            None if not scan.complete else manifest_hash_from_entries(scan.manifest_entries),
        )

    if not carried:
        result.resynced.append(pack_dir.name)
    if stale_name:
        result.renamed.append(f"{existing['display_name']} -> {pack_dir.name}")
    result.models_added += len(added)
    result.models_removed += len(deleted)
    result.models_resized += len(resized)
    result.models_moved += len(moved)
    return ReconcileOutcome.RESYNCED


def changed_files_line(count: int) -> str:
    """What a reconcile or an import's reading says when model files
    changed on disk: each has let go of the pictures of the file it was
    (library_db.model_file_changed)."""
    return f"{count} model file(s) changed on disk and will be rendered again."


def refresh_pack(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: Path,
    marketing_db: MarketingStringDB,
    *,
    known: Mapping[str, library_db.IndexedFile] | None = None,
) -> ReconcileResult:
    """One pack brought back in line with its folder after the tool itself
    changed what is in it - a run adding a download's new files to it: its
    models, its manifest hash, its content index, and a cover if it had
    none. The steps reconcile takes for every pack, for this one, from one
    walk.

    A cover it already has is kept. The files just added are more of the
    same pack, not a reason to pick its picture again - and a cover the
    admin chose, or one the cover rules preferred, is not the run's to
    replace. `known` is content_index.index_pack's."""
    result = ReconcileResult()
    scan = scan_pack(pack_dir, result.access)
    existing = library_db.get_pack(conn, pack_id)
    # A folder moved into this pack by hand is carried with its rows, as
    # Read again carries it. Unlike Read again nothing is held: this
    # runs after the tool itself took files out of the pack, and their
    # rows go as they always did.
    finder = moved_packs.one_pack_finder(conn, holding=False)
    _resync(conn, pack_dir, existing, scan, result, dry_run=False, ins=finder)
    indexed = content_index.index_pack(conn, pack_id, pack_dir, scan=scan, tally=result.access, known=known)
    result.index_files_read += indexed.hashed
    result.index_rows_removed += indexed.removed
    result.index_rows_moved += indexed.moved
    if library_db.get_pack_cover(conn, pack_id) is None and not scan.has_unknowns:
        if covers.detect_cover(conn, pack_id, pack_dir, pack_dir.name, scan.manifest_entries, marketing_db):
            covers.render_and_record(conn, pack_id, pack_dir)
        library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES)
    return result


class ReadAgainRefused(RuntimeError):
    """A pack that cannot be read again now, with the sentence that says
    why. Nothing was changed."""


def _counted(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


@dataclass
class PackReading:
    """What reading one pack again found (read_pack_again), for the
    sentence its page shows (summary())."""

    name: str
    models_added: int = 0
    models_removed: int = 0
    models_changed: int = 0
    models_moved: int = 0
    #: Folders moved into this pack by hand and carried here with their
    #: rows, `pack/folder -> pack/folder`, and the rows kept under a folder
    #: gone from it for the library's next reading.
    folders_carried_in: list[str] = field(default_factory=list)
    models_held: int = 0
    #: The name the pack had, when it took its folder's.
    renamed_from: str | None = None
    #: The files new to the content index since the last reading, and
    #: their paths when every one of them is a new file: a row moved
    #: inside the pack has a new path too.
    files_new: int = 0
    new_files: list[str] = field(default_factory=list)
    files_gone: int = 0
    files_changed: int = 0
    #: The cover before and after, by its path inside the pack: a video
    #: cover's video, not the poster in `_img_` that is its picture.
    cover_before: str | None = None
    cover_after: str | None = None
    #: A cover chosen by hand: kept, drawn again when its file has
    #: changed, and said when its file is gone.
    by_hand: bool = False
    hand_redrawn: bool = False
    hand_gone: bool = False
    #: The rules' pick, not taken because it is another pack's automatic
    #: cover too, or a picture other packs hold, and those packs' names.
    shared_pick: str | None = None
    shared_with: list[str] = field(default_factory=list)
    shared_is_a_cover: bool = True
    #: Part of the folder could not be looked at, so the cover was left.
    cover_left: bool = False
    #: Stopped before every file was read, so the cover was not chosen.
    cut_short: bool = False
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    def summary(self) -> str:
        sentences: list[str] = []
        if self.files_new and len(self.new_files) == self.files_new and self.files_new <= 3:
            sentences.append("New since the last reading: " + ", ".join(f"“{p}”" for p in self.new_files) + ".")
        elif self.files_new:
            sentences.append(f"{_counted(self.files_new, 'file is', 'files are')} new since the last reading.")
        gone, changed = self.files_gone, self.files_changed
        if gone and changed:
            sentences.append(f"{_counted(gone, 'file is', 'files are')} missing and {changed:,} changed.")
        elif gone:
            sentences.append(f"{_counted(gone, 'file is', 'files are')} missing.")
        elif changed:
            sentences.append(f"{_counted(changed, 'file has', 'files have')} changed.")
        models = [
            (count, what)
            for count, what in (
                (self.models_added, "added"),
                (self.models_removed, "removed"),
                (self.models_changed, "changed"),
                (self.models_moved, "moved inside the pack"),
            )
            if count
        ]
        if models:
            parts = [f"{count:,} {what}" for count, what in models]
            parts[0] = f"{_counted(models[0][0], 'model', 'models')} {models[0][1]}"
            sentences.append((", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]) + ".")
        for moved_in in self.folders_carried_in:
            sentences.append(f"A folder moved here by hand keeps its models: {moved_in}.")
        if self.models_held:
            sentences.append(
                f"{_counted(self.models_held, 'model', 'models')} under a folder missing from the pack are kept until "
                "the library is read, which finds whether the folder was moved into another pack or removed."
            )
        if self.renamed_from is not None:
            sentences.append(f"Its name is its folder's again: “{self.name}”.")
        if self.hand_gone:
            sentences.append(f"The cover chosen by hand, “{self.cover_before}”, is no longer in its folder.")
        elif self.hand_redrawn:
            sentences.append(f"The cover chosen by hand, “{self.cover_before}”, has changed and is drawn again.")
        elif self.cover_left:
            sentences.append("Its cover is left as it was: part of its folder could not be looked at.")
        if self.shared_pick is not None:
            others = f"“{self.shared_with[0]}”"
            if len(self.shared_with) > 1:
                others += f" and {_counted(len(self.shared_with) - 1, 'other pack', 'other packs')}"
            where = "the same picture as the cover of" if self.shared_is_a_cover else "a picture also in"
            sentences.append(
                f"“{self.shared_pick}” is {where} {others}, so it is not made this "
                "pack's cover by itself: it can be chosen by hand."
            )
        if not self.by_hand and self.cover_after != self.cover_before:
            if self.cover_after is not None:
                sentences.append(f"Its cover is now “{self.cover_after}”.")
            elif self.cover_before != self.shared_pick:
                sentences.append(f"“{self.cover_before}” is no longer its cover.")
        problems = self.access.summary("its folder")
        if problems is not None:
            sentences.append(problems)
        if not sentences:
            return "Read again: nothing has changed since the last reading."
        return "Read again. " + " ".join(sentences)


def read_pack_again(
    conn: sqlite3.Connection,
    pack_id: int,
    marketing_db: MarketingStringDB,
    *,
    prefer_video: bool,
    cancel: threading.Event | None = None,
) -> PackReading:
    """One pack read again on its own, as a reading reads each pack
    (architecture.md,
    "Reconcile", *One pack is read again on its own*): its models, its
    content index and its cover, from one walk. The caller holds the
    library lock over the pack's library and has asked whether the
    library is there.

    The cover is chosen again by the reading's rules, and unlike
    refresh_pack nothing is swept behind it: a pick that is another
    pack's automatic cover too is not taken, and the other pack keeps
    its own. A reading decides that rule over every pack at once and
    this cannot, so it changes this pack and no other.

    **A pack whose folder is not there is marked gone**, as a reading of
    the library marks it, unless its library is not there either: then
    the pack is out of reach, not gone.

    `cancel` stops between two files, for a folder read from a job with a
    Stop (execution/new_folders.py)."""
    pack = library_db.get_pack(conn, pack_id)
    pack_dir = Path(pack["stl_out_path"])
    reading = PackReading(name=pack["display_name"])
    try:
        found = pack_dir.stat()
    except OSError as exc:
        if access_problems.is_absent(exc):
            library = library_folders.folder_of(conn, pack)
            if library is None or not library_folders.state(conn, library).unavailable:
                library_db.record_missing_packs(conn, (pack_id,), ())
            raise ReadAgainRefused(
                "Its folder is not there anymore. Refresh library finds out whether it was moved or removed."
            ) from None
        raise ReadAgainRefused(f"Its folder cannot be looked at ({exc.strerror or exc}).") from None
    if not stat.S_ISDIR(found.st_mode):
        raise ReadAgainRefused("Its folder is not a folder anymore.")
    scan = scan_pack(pack_dir, reading.access)
    if scan.absent:
        raise ReadAgainRefused("Its folder went while it was being read. Nothing was changed.")
    if "." in scan.unlistable_dirs:
        advice = f" {access_problems.ADVICE}" if reading.access.refused else ""
        raise ReadAgainRefused(f"Its folder could not be listed, so nothing was changed; the log says why.{advice}")

    result = ReconcileResult(access=reading.access)
    before = library_db.pack_file_stamps(conn, pack_id)
    # A folder moved into this pack by hand is carried here with its rows,
    # as a reading of the library carries it, and this pack's rows under a
    # folder gone from it are held, not deleted: one pack cannot know
    # where its folder went, and the library's next reading can.
    _resync(conn, pack_dir, pack, scan, result, dry_run=False, ins=moved_packs.one_pack_finder(conn, holding=True))
    indexed = content_index.index_pack(conn, pack_id, pack_dir, scan=scan, tally=reading.access, cancel=cancel)
    after = library_db.pack_file_stamps(conn, pack_id)
    reading.models_added = result.models_added
    reading.models_removed = result.models_removed
    reading.models_changed = result.models_resized
    reading.models_moved = result.models_moved
    reading.folders_carried_in = result.folders_carried_in
    reading.models_held = result.models_held
    if result.renamed:
        reading.renamed_from, reading.name = pack["display_name"], pack_dir.name
    new = sorted(after.keys() - before.keys())
    reading.files_new = max(len(new) - indexed.moved, 0)
    reading.new_files = new if not indexed.moved else []
    reading.files_gone = max(len(before.keys() - after.keys()) - indexed.moved, 0)
    reading.files_changed = max(indexed.hashed - reading.files_new, 0)
    if pack["missing_since"] is not None:
        library_db.record_missing_packs(conn, (), (pack_id,))
    if not indexed.finished:
        reading.cut_short = True
        return reading

    existing = library_db.get_pack_cover(conn, pack_id)
    reading.cover_before = (existing["video_path"] or existing["relative_path"]) if existing is not None else None
    if existing is not None and existing["source"] == covers.COVER_SOURCE_ADMIN:
        reading.by_hand = True
        _hand_cover_again(conn, pack_id, pack_dir, existing, reading)
    elif scan.has_unknowns:
        reading.cover_left = True
    else:
        candidate = covers.find_cover(
            pack_dir,
            pack_dir.name,
            scan.manifest_entries,
            marketing_db,
            original_images=library_db.pack_original_images(conn, pack_id),
            prefer_video=prefer_video,
        )
        as_cover, in_them = covers.shared_elsewhere(conn, pack_id, candidate, pack_dir)
        if as_cover or in_them:
            reading.shared_pick = candidate.relative_path
            reading.shared_with = [row["display_name"] for row in as_cover or in_them]
            reading.shared_is_a_cover = bool(as_cover)
            candidate = candidate.fallback
        covers.record_cover(conn, pack_id, candidate)
    now = library_db.get_pack_cover(conn, pack_id)
    if now is not None and now["generated_at"] is None:
        covers.render_and_record(conn, pack_id, pack_dir)
    reading.cover_after = (now["video_path"] or now["relative_path"]) if now is not None else None
    return reading


def _chosen_by_hand(conn: sqlite3.Connection, pack_id: int) -> bool:
    cover = library_db.get_pack_cover(conn, pack_id)
    return cover is not None and cover["source"] == covers.COVER_SOURCE_ADMIN


def _hand_cover_again(
    conn: sqlite3.Connection, pack_id: int, pack_dir: Path, existing: sqlite3.Row, reading: PackReading
) -> None:
    """A cover chosen by hand stays, and is drawn again when its file has
    changed: a picture replaced under the same name. One whose file is
    gone is kept, as a reading keeps it, and said.

    A video chosen by hand (on the pack's page, or by a pre-check's
    *Cover of* a video) is its VIDEO: the row's hash is the video's, and
    its poster is drawn again from the video, which stays its video. Read
    by its poster, the hash never matched, and the redraw that followed
    every reading dropped the video from the row."""
    video = existing["video_path"]
    path = pack_dir / (video or existing["relative_path"])
    try:
        sha1 = covers.sha1_of(path)
    except OSError as exc:
        if access_problems.is_absent(exc):
            reading.hand_gone = True
        else:
            reading.access.add(path, exc, doing="read")
        return
    if sha1 == existing["source_sha1"] and existing["generated_at"] is not None:
        return
    relative_path = existing["relative_path"]
    if video:
        relative_path, render = covers.draw_video_cover(pack_dir, video)
    else:
        render = covers.render_cover_thumbnail(path)
    if render.image is None:
        logger.warning("no cover rendered for %s: %s", path, render.describe())
        return
    library_db.set_pack_cover(conn, pack_id, relative_path, covers.COVER_SOURCE_ADMIN, sha1, video_path=video)
    library_db.record_pack_cover_thumbnail(conn, pack_id, render.image)
    reading.hand_redrawn = sha1 != existing["source_sha1"]


def reconcile_library(
    config: Config,
    on_progress: ReconcileProgress | None = None,
    *,
    dry_run: bool = False,
    cancel: threading.Event | None = None,
    folder_id: int | None = None,
    only: Collection[str] | None = None,
    on_scan: Callable[[Path, PackScan], None] | None = None,
    way: Way = ALONE,
    placing: Placing | None = None,
    noticed: Noticed | None = None,
) -> ReconcileResult:
    """Makes the library database match what is on disk in stl_out: in
    every library that is not set aside, or in the one `folder_id` names.

    **A library is asked whether it is there before it is walked**
    (library_folders.state). One that is not - unmounted, mapped wrong -
    is skipped with one line in `unavailable`, and none of its packs is
    reported missing on disk: a library read as emptied would otherwise
    report every pack in it gone. A read-only one is walked like any
    other.

    With `dry_run=True` nothing is written at all - it reports exactly
    what it would have done. Worth having, and worth using first: this
    is the only thing in the codebase that writes `packs` rows outside
    execution/runner.py, and the first real pass writes hundreds at once.

    With `only`, the paths of new folders, those are read and nothing else
    is (execution/new_folders.py). The library is walked all the same: a
    pack moved by hand is told by what the walk does not find. What is
    asked of a whole library - whose cover is shared, which packs are
    gone, what a Mac left - is left to a whole reading, as after a Stop.

    A cancelled pass keeps every pack it finished and abandons BOTH of the
    whole-library phases below rather than running them over a partial walk
    - see the two checks after the loop.

    Each pack folder's walk is handed to `on_scan` as well, so a look that
    would walk the same folders again takes what this walk saw (a refresh's
    Junk look).

    The folders are read several at once (settings.PACKS_AT_ONCE), and each
    is handed in the walk's order to this thread, which does all the
    database's work (execution/read_ahead.py).

    `way` is a look's (execution/giving_way.py): it holds the library for
    one step at a time, and what else had it in between - a pack renamed,
    a folder moved, a run - is asked of the database again before the walk
    goes on. Packs read ahead are read again, a pairing is checked before
    it is carried, and a folder that came to a new path is read too.

    `placing` places the library's watches on the way, each folder's before
    it is listed (execution/library_watch.py).

    With `noticed`, the packs the watching noticed are read and nothing
    else is, and the library is not walked: the watching knows every
    folder of it. Their covers are chosen as *Read again* chooses one, and
    their files read. What is asked of a whole library is left to the next
    look, as with `only`. But models under a folder gone from its pack are
    let go: the watching has one that moved to another pack read here too,
    so one that no pack took was deleted.
    """
    run_id = f"reconcile-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    result = ReconcileResult(run_id=run_id)
    # Loaded once for the whole pass, not per pack: cover detection
    # compares an image's name with the pack's through the same naming
    # chain planning/destination.py uses, and that chain starts with the
    # marketing-strings database.
    marketing_db = load_with_override(config.config_path)

    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        # What the walk knows is from here on; `stale` says whether
        # anything else has had a library since.
        listed = mark = way.mark()
        disturbed = False
        with way.turn() as mine:
            if not mine:
                return result
            # Folders a delete had to leave for files still open elsewhere,
            # removed now if those have gone - before this walk could adopt
            # one. A dry run writes nothing.
            if not dry_run and noticed is None:
                locked_leftovers.sweep(config.config_path)
            # The libraries, for what is walked and for the ids an adopted
            # pack takes. A dry run writes nothing, these rows included, and
            # adopts nothing that would need an id.
            walkable, result.unavailable = library_folders.to_walk(conn, config, folder_id, writes=not dry_run)
        libraries = [library for library, _ in walkable]

        def stale() -> bool:
            return disturbed or way.changed_since(mark)

        before_listing = placing.listing if placing is not None else lambda folder: None
        see = placing.see if placing is not None else see_pack
        if on_progress is not None:
            on_progress.scan_started()
        # Unresolved, deliberately: runner.py records stl_out_path built
        # from the configured path, so reconcile must compare like with
        # like or it would fail to recognise every already-recorded pack.
        walk: list[tuple[library_folders.LibraryFolder, Path, Path]] = []
        for library in libraries:
            if noticed is None:
                pack_dirs, skipped = walk_pack_dirs(library.path, result.access, before_listing=before_listing)
            else:
                pack_dirs, skipped = _still_packs(noticed.packs, result.access), []
            named = f"{library.label}: " if len(libraries) > 1 else ""
            for note in skipped if only is None else ():
                _note_skip(result, note, named)
                if note.kind == SKIP_MACOS:
                    result.macos_outside.setdefault(library.id, []).append(
                        macos_leftovers.Leftover(note.path, folder=note.folder, files=0)
                    )
            resolved_root = library.path.resolve()
            walk.extend((library, resolved_root, pack_dir) for pack_dir in pack_dirs)
        # What the walk lists, which is what it reads; and what it found,
        # which a look adds to as the tool itself moves packs (`notice`).
        in_walk = {str(pack_dir) for _, _, pack_dir in walk}
        walked = set(in_walk) if noticed is None else in_walk.union(noticed.there)
        recorded = library_db.pack_paths(conn)
        if only is not None:
            walk = [entry for entry in walk if str(entry[2]) in only and str(entry[2]) not in recorded]
        total = len(walk)
        if on_progress is not None:
            on_progress.scan_finished(total)

        # Every pack's chosen cover, collected here and written after the
        # loop rather than as each pack is walked. See below.
        cover_candidates: list[tuple[int, covers.CoverCandidate | None]] = []
        # Read once for the pass: a pack's video or its picture as its
        # cover, as the Settings page says (settings.PREFER_VIDEO_COVER).
        prefer_video = settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
        at_once = settings.saved_or_default(conn, settings.PACKS_AT_ONCE)

        # Packs moved or renamed by hand: a folder with no row that has the
        # model files of a pack the walk did not find is set aside, and
        # carried or adopted once every folder has been seen - a move is one
        # to one, which only the whole walk can tell.
        moves = moved_packs.MoveFinder(conn, walked, libraries)
        # Folders moved out of a pack by hand: a folder with no row
        # holding exactly the model files of a folder gone from a pack
        # the walk found is set aside, and carried with its rows once
        # every new folder has been seen - BEFORE any pack with a row is
        # walked, whose resync would drop those rows as vanished. So the
        # new folders go first; the order is otherwise nothing the pass
        # depends on.
        gone = moved_packs.GoneFolders(conn, walked)
        outs = moved_packs.FolderOutFinder(conn, walked, gone)
        # Folders moved into another pack: held and carried by each pack's
        # resync, settled once the walk is whole.
        ins = moved_packs.FolderInFinder(conn, gone)
        walk.sort(key=lambda entry: str(entry[2]) in recorded)
        # How many packs are finished, which is what progress counts: a
        # folder set aside is finished after the walk.
        finished = 0

        def notice() -> None:
            """Something else has had the library, and this turn is the
            first to see it: what the database says is asked again. A pack
            it moved is where it is now, so a folder moved out of it by
            hand is still told for what it is."""
            nonlocal disturbed, mark, recorded
            mark, disturbed = way.mark(), True
            now = library_db.pack_paths(conn)
            walked.difference_update(recorded - now)
            walked.update(path for path in now - recorded if os.path.isdir(path))
            recorded = now
            for finder in (moves, gone, outs):
                finder.ask_again()

        def read(walk: list[tuple[library_folders.LibraryFolder, Path, Path]]) -> None:
            """Each folder of `walk` in its turn, several read ahead."""
            nonlocal finished
            outs_settled = False
            with ReadAhead(see, [(pack_dir, root) for _library, root, pack_dir in walk], at_once) as ahead:
                for index, (library, _root, pack_dir) in enumerate(walk):
                    # At the top of the loop: a pack is a stat walk and its
                    # work is committed by _reconcile_one before it returns,
                    # so there is nothing here for a bottom-of-loop check to
                    # protect (cancellation.py explains the two shapes).
                    if is_cancelled(cancel):
                        logger.info("reconcile stopped on request after %d of %d pack(s)", index, total)
                        return
                    if not outs_settled and str(pack_dir) in recorded:
                        outs_settled = True
                        settle_folders_out()
                    if on_progress is not None:
                        on_progress.unit_started(finished, total, pack_dir.name)
                    start = time.monotonic()
                    while True:
                        try:
                            seen = ahead.answer(index)
                            if placing is not None:
                                placing.seen(pack_dir, seen)
                            with way.turn() as mine:
                                if not mine:
                                    return
                                if way.changed_since(mark):
                                    notice()
                                    ahead.ask_again()
                                    continue
                                outcome = _reconcile_one(
                                    conn, library, pack_dir, seen, run_id, result,
                                    marketing_db, dry_run, cover_candidates, prefer_video, moves, outs, ins,
                                    on_scan=on_scan, way=way,
                                )
                        except Exception as e:  # noqa: BLE001 - one pack's failure must not abort the pass
                            logger.exception("reconcile failed for pack %s", pack_dir)
                            result.failures.append(f"{pack_dir.name}: {e}")
                            outcome = ReconcileOutcome.FAILED
                        break
                    _finish_indexing(conn, result, way, cancel)
                    if outcome is None:
                        continue  # set aside, and finished below
                    if on_progress is not None:
                        on_progress.unit_finished(
                            finished, total, pack_dir.name, time.monotonic() - start, outcome.value
                        )
                    finished += 1
            # A walk of new folders only.
            if not outs_settled and not is_cancelled(cancel):
                settle_folders_out()

        def settle_folders_out() -> None:
            nonlocal finished
            if way.changed_since(mark):
                notice()
            finished = _settle_folders_out(
                conn, outs, run_id, result, marketing_db, dry_run, cover_candidates, prefer_video,
                on_progress, finished, total, cancel, way, stale,
            )

        read(walk)
        # A look let something else have the library while it read: a pack
        # it moved to another path, or a run filed, was not listed.
        while noticed is None and way.changed_since(listed) and not is_cancelled(cancel):
            listed = way.mark()
            more = [
                (library, library.path.resolve(), pack_dir)
                for library in libraries
                for pack_dir in walk_pack_dirs(library.path, before_listing=before_listing)[0]
                if str(pack_dir) not in in_walk
            ]
            in_walk.update(str(pack_dir) for _, _, pack_dir in more)
            walked.update(in_walk)
            recorded = library_db.pack_paths(conn)
            more.sort(key=lambda entry: str(entry[2]) in recorded)
            total += len(more)
            read(more)

        # Rows held under a folder gone from its pack, once every pack has
        # been read: those no pack took are deleted as before. A stopped
        # pass deletes none; the next one holds them again.
        if not is_cancelled(cancel):
            with way.turn() as mine:
                result.models_removed += ins.finish(dry_run) if mine else 0
        result.moves_unclear.extend(ins.unclear)

        # The folders set aside, once the walk is whole: a cancelled one
        # leaves them for the next pass, which sets them aside again.
        carried: set[int] = set()
        # Each pack carried out of a hidden category, with a mark of its
        # own to keep it hidden: the category it left and the one it is in.
        left_hidden: list[tuple[int, str, str]] = []
        if not is_cancelled(cancel):
            if way.changed_since(mark):
                notice()
            pairing = moves.pair()
            result.moves_unclear.extend(pairing.unclear)
            for settled in pairing.settled:
                folder = settled.folder
                if is_cancelled(cancel):
                    break
                if on_progress is not None:
                    on_progress.unit_started(finished, total, folder.pack_dir.name)
                start = time.monotonic()
                try:
                    with way.turn() as mine:
                        if not mine:
                            break
                        if stale() and not moves.still_so(settled):
                            outcome = _left_for_the_next(folder)
                        else:
                            outcome = _settle(
                                conn, settled, moves, run_id, result,
                                marketing_db, dry_run, cover_candidates, prefer_video, way,
                            )
                    _finish_indexing(conn, result, way, cancel)
                except Exception as e:  # noqa: BLE001 - one pack's failure must not abort the pass
                    logger.exception("reconcile failed for pack %s", folder.pack_dir)
                    result.failures.append(f"{folder.pack_dir.name}: {e}")
                    outcome = ReconcileOutcome.FAILED
                if outcome is ReconcileOutcome.MOVED:
                    carried.add(settled.gone["id"])
                    if not dry_run and not settled.gone["hidden"]:
                        now = library_db.get_pack(conn, settled.gone["id"])
                        if now is not None and now["hidden"]:
                            left_hidden.append((now["id"], settled.gone["category"], now["category"]))
                if on_progress is not None:
                    on_progress.unit_finished(
                        finished, total, folder.pack_dir.name,
                        folder.seconds + time.monotonic() - start, outcome.value,
                    )
                finished += 1
        if left_hidden:
            with way.turn() as mine:
                for name in library_db.hide_renamed_categories(conn, left_hidden) if mine else ():
                    logger.info("the category “%s” is hidden: every pack in it came out of a hidden one", name)

        # AFTER every pack, deliberately. An incremental "is this image
        # already some other pack's cover?" check keeps whichever pack
        # happened to be walked first and drops the other 45, which makes
        # the answer depend on directory order. Deciding over the
        # finished set gives the same result whatever order they arrived
        # in: if the bytes are shared, none of them is a cover.
        #
        # DECIDED BEFORE WRITING, not by deleting afterwards, and that is
        # the whole point of collecting candidates above. Detecting into
        # the database and sweeping behind it reaches the same end state
        # and churns: every pass wrote the 50 shared covers of one
        # library and deleted the same 50 again, reporting "50 covers
        # recorded" for a pass that recorded nothing, and leaving a
        # window in which a concurrently-running cover backfill would
        # render 50 images about to be thrown away. Both phases below are
        # whole-library questions asked of a whole-library walk, so a
        # cancelled pass must not answer either of them.
        #
        # The cover sweep especially: it decides "is this image shared?"
        # over the FINISHED set of candidates, which is the entire reason
        # it is out here rather than inline (see the comment below and
        # covers.shared_cover_sha1s). Asked of half a walk it gets a
        # different, order-dependent answer - the vendor logo in 46 packs
        # of which 10 were reached is still swept, but the one in 2 packs
        # of which 1 was reached becomes that pack's cover. Skipping it
        # costs nothing: the next full pass detects them all.
        #
        # The missing-on-disk report is skipped for a simpler reason - it
        # is a second full scan of every recorded pack, and a pass that
        # has been told to stop should stop rather than start one.
        if only is not None or is_cancelled(cancel):
            return result
        if noticed is not None:
            _finish_noticed(conn, in_walk, cover_candidates, result, marketing_db, prefer_video, way, cancel, stale)
            return result

        # The record of what a Mac left, for the page that removes it -
        # only from a whole walk, as the two phases below, and one nothing
        # else was let into: what it saw may have been removed since.
        if not dry_run and not stale():
            for library in libraries:
                try:
                    macos_leftovers.record_reading(
                        config.config_path,
                        library,
                        result.macos.get(library.id, []),
                        result.macos_outside.get(library.id, []),
                    )
                except OSError:
                    logger.exception("could not record what a Mac left in %s", library.label)

        if not dry_run:
            shared = covers.shared_cover_sha1s(conn, cover_candidates)

            def kept(candidate: covers.CoverCandidate | None) -> covers.CoverCandidate | None:
                # A pack whose picture was chosen over its video keeps the
                # video; every other pack is left bare.
                return candidate.fallback if covers.is_shared_cover(candidate, shared) else candidate

            for start_at in range(0, len(cover_candidates), COVERS_A_TURN):
                with way.turn() as mine:
                    if not mine:
                        return result
                    for pack_id, candidate in cover_candidates[start_at : start_at + COVERS_A_TURN]:
                        result.covers_swept += covers.is_shared_cover(candidate, shared)
                        chosen = kept(candidate)
                        if stale() and covers.would_change(conn, pack_id, chosen):
                            # Chosen before something else had the library:
                            # looked at again before a cover is changed.
                            found_now, candidate = _cover_now(conn, pack_id, marketing_db, prefer_video)
                            if not found_now:
                                continue
                            chosen = kept(candidate)
                        source = covers.record_cover(conn, pack_id, chosen)
                        if source is not None:
                            result.covers_by_source[source] = result.covers_by_source.get(source, 0) + 1

            # The exempt sources never enter `shared`, so this only ever
            # reaches a row written by something that was not this pass -
            # the runner's accept path, or the admin picker - for a pack
            # this pass could not process. Normally zero, and cheap
            # enough to be worth keeping the guarantee absolute.
            with way.turn() as mine:
                if not mine:
                    return result
                result.covers_swept += library_db.delete_duplicate_automatic_covers(
                    conn, covers.SWEEP_EXEMPT_SOURCES
                )

        # Reported, never repaired - see this module's invariant 1. A
        # folder that cannot be looked at is not missing, and is not
        # called missing: `is_dir()` answers False for both. Only the
        # packs of the libraries walked - an unavailable one's are not
        # missing, they are out of reach - and, when every library was
        # walked, the packs outside all of them.
        walked_ids = {library.id for library in libraries}
        # And recorded: a pack found gone is marked from this reading on, for
        # the Libraries page's list of packs gone from the share, and one
        # found there again is unmarked. One that cannot be looked at keeps
        # what it had.
        missing: list[sqlite3.Row] = []
        back: list[int] = []
        # A pack carried this pass is where its folder is now - and in a
        # dry run, which carries nothing, where it would be.
        for row in library_db.list_packs(conn):
            if row["id"] in carried:
                continue
            if row["folder_id"] not in walked_ids and not (folder_id is None and row["folder_id"] is None):
                continue
            present = _folder_there(row, result.access)
            if present is False:
                missing.append(row)
            elif present and row["missing_since"] is not None:
                back.append(row["id"])
        with way.turn() as mine:
            if not mine:
                return result
            if missing:
                # A share that dropped out while it was read is not a
                # library emptied: its packs are out of reach, and the
                # reading says so instead of finishing.
                away = {library.id: library.label for library in libraries if
                        library_folders.state(conn, library).unavailable}
                result.unavailable.extend(f"{label}: went while it was being read" for label in away.values())
                missing = [row for row in missing if row["folder_id"] not in away]
            if stale():
                # Moved, deleted or forgotten since the rows were read.
                now = {row["id"]: library_db.get_pack(conn, row["id"]) for row in missing}
                missing = [row for row in now.values() if row is not None and _folder_there(row) is False]
                back = [pack_id for pack_id in back if (row := library_db.get_pack(conn, pack_id)) is not None
                        and _folder_there(row)]
            result.missing_on_disk.extend(f"{row['display_name']} ({row['stl_out_path']})" for row in missing)
            gone_now = [row["id"] for row in missing if row["missing_since"] is None]
            if not dry_run and (gone_now or back):
                library_db.record_missing_packs(conn, gone_now, back)
    finally:
        conn.close()

    result.access.log_summary("the library")
    return result


def _still_packs(paths: Collection[str], tally: access_problems.Tally) -> list[Path]:
    """Of the pack folders noticed, those that are pack folders still."""
    folders = [Path(path) for path in sorted(paths)]
    return [folder for folder in folders if os.path.isdir(folder) and _no_pack(folder, tally) is None]


def _finish_noticed(
    conn: sqlite3.Connection,
    paths: Collection[str],
    cover_candidates: list[tuple[int, covers.CoverCandidate | None]],
    result: ReconcileResult,
    marketing_db: MarketingStringDB,
    prefer_video: bool,
    way: Way,
    cancel: threading.Event | None,
    stale: Callable[[], bool],
) -> None:
    """The rest of what *Read again* does, for each pack noticed: the files
    of a new one read, a cover chosen and drawn, and a pack whose folder
    was gone back where it is."""
    picks = dict(cover_candidates)
    for path in sorted(paths):
        pack = library_db.find_pack_by_stl_out_path(conn, path)
        if pack is None:
            continue
        if pack["files_indexed_at"] is None:
            indexed = content_index.index_in_turns(conn, pack, way, tally=result.access, cancel=cancel)
            if is_cancelled(cancel):
                return
            result.index_files_read += indexed.hashed if indexed is not None else 0
        with way.turn() as mine:
            if not mine:
                return
            pack = library_db.get_pack(conn, pack["id"])
            if pack is None or not _folder_there(pack):
                continue
            if pack["missing_since"] is not None:
                library_db.record_missing_packs(conn, (), (pack["id"],))
            pack_dir = Path(pack["stl_out_path"])
            if _chosen_by_hand(conn, pack["id"]):
                reading = PackReading(name=pack["display_name"], access=result.access)
                _hand_cover_again(conn, pack["id"], pack_dir, library_db.get_pack_cover(conn, pack["id"]), reading)
                continue
            found, candidate = pack["id"] in picks, picks.get(pack["id"])
            if found and stale():
                found, candidate = _cover_now(conn, pack["id"], marketing_db, prefer_video)
            if not found:
                continue
            if any(covers.shared_elsewhere(conn, pack["id"], candidate, pack_dir)):
                candidate = candidate.fallback
            covers.record_cover(conn, pack["id"], candidate)
            cover = library_db.get_pack_cover(conn, pack["id"])
            if cover is not None and cover["generated_at"] is None:
                covers.render_and_record(conn, pack["id"], pack_dir)


#: How many packs' covers a look records in one turn of the library: a
#: cover that has not changed is one read of the database.
COVERS_A_TURN = 50


def _folder_there(pack: sqlite3.Row, tally: access_problems.Tally | None = None) -> bool | None:
    """Whether a pack's folder is there, or None when it cannot be looked
    at, which `tally` counts."""
    folder = Path(pack["stl_out_path"])
    try:
        return stat.S_ISDIR(folder.stat().st_mode)
    except OSError as exc:
        if access_problems.is_absent(exc):
            return False
        if tally is not None:
            tally.add(folder, exc, doing="look at")
        return None


def _left_for_the_next(folder: moved_packs.NewFolder) -> ReconcileOutcome:
    """A folder set aside that something else had meanwhile: what it was
    paired by is no longer so."""
    logger.info("%s is left for the next reading: its library changed while it was read", folder.pack_dir)
    return ReconcileOutcome.UNCHANGED


def _finish_indexing(
    conn: sqlite3.Connection, result: ReconcileResult, way: Way, cancel: threading.Event | None
) -> None:
    """The packs whose changed files were not all read, since something
    else waited for the library, read to their end."""
    while result.index_left_off:
        pack = library_db.get_pack(conn, result.index_left_off.pop())
        if pack is None:
            continue
        indexed = content_index.index_in_turns(conn, pack, way, tally=result.access, cancel=cancel)
        if indexed is not None:
            result.index_files_read += indexed.hashed
            result.index_rows_removed += indexed.removed
            result.index_rows_moved += indexed.moved


def _cover_now(
    conn: sqlite3.Connection, pack_id: int, marketing_db: MarketingStringDB, prefer_video: bool
) -> tuple[bool, covers.CoverCandidate | None]:
    """A pack's cover by the rules, from a look at its folder now: whether
    it can be said at all, and the pick."""
    pack = library_db.get_pack(conn, pack_id)
    if pack is None or _chosen_by_hand(conn, pack_id):
        return False, None
    pack_dir = Path(pack["stl_out_path"])
    scan = scan_pack(pack_dir)
    if scan.has_unknowns:
        return False, None
    return True, _cover_of(conn, pack_id, pack_dir, scan, marketing_db, prefer_video)


def _cover_of(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: Path,
    scan: PackScan,
    marketing_db: MarketingStringDB,
    prefer_video: bool,
) -> covers.CoverCandidate | None:
    return covers.find_cover(
        pack_dir,
        pack_dir.name,
        scan.manifest_entries,
        marketing_db,
        # A pack this walk adopted has no rows and gets an empty set, which
        # is the behaviour it always had; one that came through intake keeps
        # its author's pictures in the running.
        original_images=library_db.pack_original_images(conn, pack_id),
        prefer_video=prefer_video,
    )


def _reconcile_one(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    pack_dir: Path,
    seen: PackSeen,
    run_id: str,
    result: ReconcileResult,
    marketing_db: MarketingStringDB,
    dry_run: bool,
    cover_candidates: list[tuple[int, covers.CoverCandidate | None]],
    prefer_video: bool,
    moves: moved_packs.MoveFinder,
    outs: moved_packs.FolderOutFinder | None = None,
    ins: moved_packs.FolderInFinder | None = None,
    *,
    on_scan: Callable[[Path, PackScan], None] | None = None,
    way: Way = ALONE,
) -> ReconcileOutcome | None:
    """One pack folder of the walk: resynced when a row is at its path,
    adopted when none is - or set aside, None, when it has the model
    files of a pack the walk did not find, or of a folder gone from one it
    did (moved_packs).

    `seen` is all the share was asked of it, read BEFORE any transaction is
    opened: holding a write lock across a tree walk would hand `database is
    locked` 500s to anyone browsing the WebUI at the time."""
    # Adopted rows are the only packs rows in the system whose path came
    # from the filesystem rather than planning/destination.py, so they
    # are the only ones that could ever carry a path outside the library
    # into the WebUI's delete-pack rmtree. That rmtree has had its own
    # containment guard; this stays as the first line rather than the
    # only one - refusing to ADOPT such a folder is better than adopting
    # it and refusing to delete it later.
    if not seen.inside:
        _note_skip(result, SkipNote(pack_dir.name, "resolves outside its library"))
        return ReconcileOutcome.UNCHANGED

    for problem in seen.problems:
        result.access.take(problem)
    scan = seen.scan
    if scan.absent:
        # Moved, renamed or deleted since the library was listed. Its row
        # is left as it is: the missing check below marks it, and the next
        # reading finds where it went.
        logger.info("%s went while its library was being read", pack_dir)
        return ReconcileOutcome.UNCHANGED
    if on_scan is not None:
        on_scan(pack_dir, scan)
    relative_path = pack_dir.relative_to(library.path).as_posix()

    existing = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))
    if existing is None and "." in scan.unlistable_dirs:
        # Adopting it would record a pack with no models that is not
        # empty at all. Already logged by scan_pack; the next pass that
        # can list it adopts it properly.
        _note_skip(result, SkipNote(pack_dir.name, "cannot be listed"))
        return ReconcileOutcome.UNCHANGED
    leftovers, nothing_else = macos_leftovers.of_scan(scan)
    if leftovers:
        result.macos.setdefault(library.id, []).append(
            macos_leftovers.PackLeftovers(relative_path, leftovers, nothing_else)
        )
    if existing is None and nothing_else:
        # Nothing but what a Mac leaves behind: not a pack, and listed for
        # the page that removes them, which takes the folder with them.
        _note_skip(result, SkipNote(pack_dir.name, ONLY_LEFT_BY_A_MAC))
        return ReconcileOutcome.UNCHANGED
    if existing is None and not scan.files and locked_leftovers.holds_only_locked_leftovers(pack_dir):
        # What a delete left while something held a file open: it goes by
        # itself, and the folder with it. Adopted, it would be a pack with
        # no models under the deleted pack's name.
        _note_skip(result, SkipNote(pack_dir.name, "holds only files still open elsewhere, which go by themselves"))
        return ReconcileOutcome.UNCHANGED
    if existing is None and outs is not None and (found := outs.candidates(scan)):
        outs.set_aside(
            moved_packs.NewFolder(library, pack_dir, relative_path, scan, seen.seconds), found
        )
        return None
    if existing is None and moves.could_be_moved(scan, library):
        moves.set_aside(
            moved_packs.NewFolder(library, pack_dir, relative_path, scan, seen.seconds)
        )
        return None
    if existing is None:
        outcome = _adopt(conn, pack_dir, relative_path, scan, run_id, result, dry_run, library.id)
        if outs is not None and outcome is ReconcileOutcome.ADOPTED:
            near = outs.near(moved_packs.NewFolder(library, pack_dir, relative_path, scan, 0.0))
            if near is not None:
                result.moves_unclear.append(near)
    else:
        leaving = outs.leaving(existing["id"]) if outs is not None else frozenset()
        outcome = _resync(conn, pack_dir, existing, scan, result, dry_run, leaving=leaving, ins=ins)
    _keep_current(conn, pack_dir, scan, outcome, result, marketing_db, dry_run, cover_candidates, prefer_video, way)
    return outcome


def _settle_folders_out(
    conn: sqlite3.Connection,
    outs: moved_packs.FolderOutFinder,
    run_id: str,
    result: ReconcileResult,
    marketing_db: MarketingStringDB,
    dry_run: bool,
    cover_candidates: list[tuple[int, covers.CoverCandidate | None]],
    prefer_video: bool,
    on_progress: ReconcileProgress | None,
    finished: int,
    total: int,
    cancel: threading.Event | None,
    way: Way,
    stale: Callable[[], bool],
) -> int:
    """The folders set aside as moved out of a pack, once every new folder
    has been seen: each carried from the folder it left, or adopted when
    that is not one folder. Returns how many packs are finished now.
    `stale` says whether something else has had the library since they
    were set aside: each is then looked at again."""
    pairing, unclear = outs.pair()
    result.moves_unclear.extend(unclear)
    for carried in pairing:
        if is_cancelled(cancel):
            break
        folder = carried.folder
        if on_progress is not None:
            on_progress.unit_started(finished, total, folder.pack_dir.name)
        start = time.monotonic()
        try:
            with way.turn() as mine:
                if not mine:
                    break
                if stale() and not outs.still_so(carried):
                    outcome = _left_for_the_next(folder)
                else:
                    if carried.out is None:
                        outcome = _adopt(
                            conn, folder.pack_dir, folder.relative_path, folder.scan, run_id, result, dry_run,
                            folder.library.id,
                        )
                    else:
                        outcome = _carry_out(conn, folder, carried.out, outs, run_id, result, dry_run)
                    _keep_current(
                        conn, folder.pack_dir, folder.scan, outcome, result, marketing_db, dry_run,
                        cover_candidates, prefer_video, way,
                    )
            _finish_indexing(conn, result, way, cancel)
        except Exception as e:  # noqa: BLE001 - one pack's failure must not abort the pass
            logger.exception("reconcile failed for pack %s", folder.pack_dir)
            result.failures.append(f"{folder.pack_dir.name}: {e}")
            outcome = ReconcileOutcome.FAILED
        if on_progress is not None:
            on_progress.unit_finished(
                finished, total, folder.pack_dir.name, folder.seconds + time.monotonic() - start, outcome.value
            )
        finished += 1
    return finished


def _carry_out(
    conn: sqlite3.Connection,
    folder: moved_packs.NewFolder,
    out: moved_packs.FolderOut,
    outs: moved_packs.FolderOutFinder,
    run_id: str,
    result: ReconcileResult,
    dry_run: bool,
) -> ReconcileOutcome:
    """A folder moved out of a pack by hand made a pack of its own, its
    rows carried from the pack it left as Move to category carries them
    (library_db.move_folder_out): each model keeps its id, and with it its
    thumbnail, marks, printed status, turn and print links, and nothing is
    read again. It keeps the pack's tags, each as it was put there."""
    moved = f"{outs.shown_out(out)} -> {outs.shown(folder)}"
    if not dry_run:
        try:
            pack_id = library_db.move_folder_out(
                conn,
                host_id=out.host["id"],
                folder=out.folder,
                stl_out_path=str(folder.pack_dir),
                unit_id=library_db.split_unit_id(folder.relative_path, folder.library.id, run_id),
                run_id=run_id,
                keep_tags=True,
                moved_by=None,
            )
        except library_db.PackConflictError as e:
            result.conflicts.append(f"cannot carry {moved}: {e}")
            return ReconcileOutcome.CONFLICT
        _resync(conn, folder.pack_dir, library_db.get_pack(conn, pack_id), folder.scan, result, dry_run, carried=True)
    logger.info("carried %s: a folder moved out of its pack by hand", moved)
    result.folders_carried.append(moved)
    return ReconcileOutcome.MOVED


def _settle(
    conn: sqlite3.Connection,
    settled: moved_packs.Settled,
    moves: moved_packs.MoveFinder,
    run_id: str,
    result: ReconcileResult,
    marketing_db: MarketingStringDB,
    dry_run: bool,
    cover_candidates: list[tuple[int, covers.CoverCandidate | None]],
    prefer_video: bool,
    way: Way,
) -> ReconcileOutcome:
    """A folder set aside, once the walk is whole: the gone pack it is
    carried to it, or adopted as any new folder is."""
    folder = settled.folder
    if settled.gone is None:
        outcome = _adopt(
            conn, folder.pack_dir, folder.relative_path, folder.scan, run_id, result, dry_run, folder.library.id
        )
    else:
        outcome = _carry(conn, settled, moves, result, dry_run)
    _keep_current(
        conn, folder.pack_dir, folder.scan, outcome, result, marketing_db, dry_run, cover_candidates, prefer_video, way
    )
    return outcome


def _carry(
    conn: sqlite3.Connection,
    settled: moved_packs.Settled,
    moves: moved_packs.MoveFinder,
    result: ReconcileResult,
    dry_run: bool,
) -> ReconcileOutcome:
    """A gone pack's row carried to the folder it was moved to - its path,
    category, display name and library, and its print jobs' paths
    (library_db.carry_pack) - keeping its id, so everything that keys on
    it stays: models, thumbnails, the index, cover, tags, marks.

    Then resynced, as any pack found at its path is: nothing to do after
    an exact match, and after a near one what was added is adopted, what
    went is removed, and a model moved inside the pack keeps its row. Its
    index is kept current by the caller, as any pack's is, and reads
    nothing a move did not change."""
    folder, gone = settled.folder, settled.gone
    # The new folder named by its library only when that is another one.
    to = folder.relative_path if gone["folder_id"] == folder.library.id else moves.shown(folder)
    moved = f"{library_folders.shown_path(conn, gone)} -> {to}"
    if settled.near is not None:
        moved += f", {settled.near}"
    if not dry_run:
        try:
            library_db.carry_pack(
                conn,
                gone["id"],
                str(folder.pack_dir),
                adopted_unit_id=_adopted_unit_id(folder.relative_path, folder.library.id),
            )
        except sqlite3.IntegrityError as e:
            result.conflicts.append(f"cannot carry {moved}: {e}")
            return ReconcileOutcome.CONFLICT
        gone = library_db.get_pack(conn, gone["id"])
    result.moved.append(moved)
    _resync(conn, folder.pack_dir, gone, folder.scan, result, dry_run, carried=True)
    return ReconcileOutcome.MOVED


def _keep_current(
    conn: sqlite3.Connection,
    pack_dir: Path,
    scan: PackScan,
    outcome: ReconcileOutcome,
    result: ReconcileResult,
    marketing_db: MarketingStringDB,
    dry_run: bool,
    cover_candidates: list[tuple[int, covers.CoverCandidate | None]],
    prefer_video: bool,
    way: Way,
) -> None:
    """What every pack the walk settled has kept current from its walk:
    its content index and its cover's candidate."""
    pack = None
    if not dry_run and outcome not in (ReconcileOutcome.CONFLICT, ReconcileOutcome.FAILED):
        pack = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))

    # The content index, kept current from this walk rather than a second
    # one: only files whose size or mtime moved are read, and the rows of
    # any it could not look at are kept, by the same rule _resync
    # follows. Only a pack a pass has already indexed - one this pass
    # adopted is left for the library-wide pass.
    if pack is not None and pack["files_indexed_at"] is not None:
        indexed = content_index.index_pack(
            conn, pack["id"], pack_dir, scan=scan, tally=result.access, wanted=None if way is ALONE else way.wanted
        )
        result.index_files_read += indexed.hashed
        result.index_rows_removed += indexed.removed
        result.index_rows_moved += indexed.moved
        if indexed.gave_way:
            result.index_left_off.append(pack["id"])

    # Deliberately NOT folded into the outcome. A cover is derived data
    # about the pack, like a thumbnail - not part of the
    # pack-row-versus-folder relationship those outcomes describe.
    # Counting a newly-detected cover as a "resync" would report the
    # entire library as drifted on the first pass after this shipped,
    # which is exactly the kind of false signal reconcile exists to avoid
    # producing. Nor chosen from a walk that missed part of the pack: the
    # cover it would pick is a guess, and "no cover found" would remove a
    # real one. Nor for a pack whose cover an admin chose: no pick
    # replaces it, and a pick made anyway counted towards the vendor-logo
    # rule, so the picture put in by hand took the cover of every other
    # pack holding the same bytes, at every reading.
    if pack is not None and not scan.has_unknowns and not _chosen_by_hand(conn, pack["id"]):
        # Chosen now, while this pack's walk is in hand, and written
        # by the caller once every pack has been chosen for. The one
        # file read here is the hash of the winner, exactly as before.
        cover_candidates.append((pack["id"], _cover_of(conn, pack["id"], pack_dir, scan, marketing_db, prefer_video)))
