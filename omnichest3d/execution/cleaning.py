"""The clean-up a library is given as it is added: the steps chosen in
Settings, one after another in the order of the Clean-up page, each a look
and then the action behind its page's own button, so a step sees what the
one before it left.

**A step does what its page proposes and nothing else.** The fingerprint
its action is held to is that of the list just made. The pairs step is
the exception, and does less: only one of two packs that are the same
goes by itself (`duplicate_pairs.identical_only`).

**The quarter rule**: a step whose list would delete more than a quarter
of the library's packs, or of its bytes, does nothing, and is left for the
admin. The library is measured as the adding found it, so a step resumed
after a restart is judged by all it deletes and not by the rest of it. An
archive unpacked is no deletion: its files stay.

Every change is on the import's list (omnichest3d/change_list.py). A step
that raises stops the import, as any stage does. No FastAPI here.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field

from omnichest3d import change_list, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import (
    content_index,
    archives_action,
    archives_in_packs,
    duplicate_pairs,
    duplicates,
    folder_compaction,
    future_dates,
    junk,
    lost_extensions,
    macos_leftovers,
    windows_names,
    wrong_extensions,
)
from omnichest3d.new_libraries import CLEANUP_TITLES
from omnichest3d.report.render import format_size_short
from omnichest3d.settings import CLEANUP_STEPS

logger = logging.getLogger(__name__)

#: Who the deletions log says did it.
WHO = "Adding a library"

#: The share of a library a step may delete by itself.
MOST = 0.25

#: Windows names renamed between two looks at Stop, in packs.
_PACKS_AT_ONCE = 100

#: Progress as (done, of).
Progress = Callable[[int, int], None]


@dataclass
class Proposal:
    """What a step's list comes to, and its action."""

    #: Whether there is anything to do.
    to_do: bool = False
    #: What it would delete.
    packs: int = 0
    size_bytes: int = 0
    #: The action. Answers what it left as it was, as (where, why).
    act: Callable[[threading.Event | None, Progress], list[tuple[str, str]]] = lambda cancel, progress: []


@dataclass
class _Work:
    """What the steps share."""

    config: Config
    folder_id: int
    cancel: threading.Event | None
    #: What the Discover stage's walk saw, while it still holds: None once
    #: a step has changed something.
    walked: junk.Walks | None
    #: The duplicates look has been made, and nothing changed since.
    duplicates_looked: bool = False

    def library(self, conn: sqlite3.Connection) -> library_folders.LibraryFolder:
        library = library_folders.folder(conn, self.folder_id)
        if library is None:
            raise RuntimeError("There is no such library.")
        return library

    def listed(self, listing: Callable):
        """`listing(conn, library)`, on a connection of its own: an action
        opens its own, and none is held across it."""
        conn = library_db.connect(self.config.database_path)
        try:
            return listing(conn, self.library(conn))
        finally:
            conn.close()


def _told(progress: Progress):
    return lambda result: progress(result.visited, result.total)


# --- the steps ---------------------------------------------------------------------


def _archives(work: _Work) -> Proposal:
    archives_in_packs.look_at_archives(work.config, work.folder_id, cancel=work.cancel)
    listing = work.listed(
        lambda conn, library: archives_in_packs.listing(
            conn, library, archives_in_packs.load(work.config.config_path, library)
        )
    )
    going = [a for a in listing.broken if a.pack_goes]

    def act(cancel, progress):
        done = archives_action.remove_archives(
            work.config, work.folder_id, listing.fingerprint, who=WHO, cancel=cancel, on_progress=_told(progress)
        )
        return [*done.kept, *done.failed]

    return Proposal(
        to_do=bool(listing.to_do),
        packs=len({a.archive.pack_id for a in going}),
        size_bytes=sum(a.archive.size_bytes for a in (*listing.copies, *going)),
        act=act,
    )


def _extensions(work: _Work) -> Proposal:
    # The import holds the library already, so a pack read again waits for
    # nothing.
    wrong_extensions.look_for_wrong_extensions(
        work.config, work.folder_id, cancel=work.cancel, hold=lambda: nullcontext(None)
    )
    lost, wrong, dated = work.listed(
        lambda conn, library: (
            lost_extensions.lost_extensions(conn, library),
            wrong_extensions.listed(conn, library),
            future_dates.listed(conn, library),
        )
    )

    def act(cancel, progress):
        done = wrong_extensions.correct_them(
            work.config,
            work.folder_id,
            wrong_extensions.fingerprint_of(lost, wrong, dated),
            who=WHO,
            cancel=cancel,
            on_progress=_told(progress),
        )
        return done.kept

    copies = (*lost.to_remove, *wrong.to_remove)
    return Proposal(
        to_do=bool(lost.to_rename or wrong.to_rename or dated.found or copies),
        size_bytes=sum(copy.size_bytes for copy in copies),
        act=act,
    )


def _junk(work: _Work) -> Proposal:
    junk.look_for_junk(work.config, work.folder_id, cancel=work.cancel, walked=work.walked)
    listing = work.listed(
        lambda conn, library: junk.listing(conn, library, junk.load(work.config.config_path, library))
    )

    def act(cancel, progress):
        done = junk.remove_junk(
            work.config, work.folder_id, listing.fingerprint, who=WHO, cancel=cancel, on_progress=_told(progress)
        )
        return [*done.kept, *done.failed]

    return Proposal(
        to_do=bool(listing.files or listing.going),
        packs=len(listing.going),
        size_bytes=listing.size_bytes,
        act=act,
    )


def _macos(work: _Work) -> Proposal:
    # The Discover stage recorded them as it walked the library; its walk
    # is as good as a look until something has changed.
    if work.walked is None:
        macos_leftovers.look_for_leftovers(work.config, work.folder_id, cancel=work.cancel)
    found = work.listed(lambda conn, library: macos_leftovers.load(work.config.config_path, library))
    if found is None or found.empty:
        return Proposal()

    def act(cancel, progress):
        done = macos_leftovers.remove_leftovers(
            work.config, work.folder_id, found.looked_at, who=WHO, cancel=cancel, on_progress=_told(progress)
        )
        return [(each, "") for each in done.not_deleted] + [
            (each, "it is not what its name says") for each in done.kept
        ]

    return Proposal(to_do=True, packs=len(found.going_packs), size_bytes=found.size, act=act)


def _compaction(work: _Work) -> Proposal:
    looked = folder_compaction.look_for_compactions(work.config, work.folder_id, cancel=work.cancel)
    listing = looked.listing
    if listing is None or not listing.to_move:
        return Proposal()

    def act(cancel, progress):
        done = folder_compaction.compact(
            work.config, work.folder_id, listing.fingerprint, who=WHO, cancel=cancel, on_progress=_told(progress)
        )
        return [*done.kept, *done.not_deleted]

    return Proposal(to_do=True, act=act)


def _look_for_duplicates(work: _Work) -> None:
    """The look the two Duplicates steps share, made again for the second
    only when the first removed something."""
    if not work.duplicates_looked:
        duplicates.look_for_duplicates(work.config, work.folder_id, cancel=work.cancel)
        work.duplicates_looked = True


def _copies(work: _Work) -> Proposal:
    _look_for_duplicates(work)
    listing = work.listed(
        lambda conn, library: duplicates.listing(conn, library, duplicates.load(work.config.config_path, library))
    )

    def act(cancel, progress):
        done = duplicates.remove_duplicates(
            work.config, work.folder_id, listing.fingerprint, who=WHO, cancel=cancel, on_progress=_told(progress)
        )
        return [*done.kept, *done.failed]

    return Proposal(to_do=bool(listing.removing), size_bytes=listing.size_bytes, act=act)


def _pairs(work: _Work) -> Proposal:
    _look_for_duplicates(work)

    def listing_of(conn, library):
        record = duplicate_pairs.load(work.config.config_path, library)
        if record is None:
            return None
        return duplicate_pairs.listing(conn, library, duplicate_pairs.identical_only(record))

    listing = work.listed(listing_of)
    if listing is None or not listing.removing:
        return Proposal()

    def act(cancel, progress):
        done = duplicate_pairs.remove_pairs(
            work.config, work.folder_id, listing.fingerprint, who=WHO, cancel=cancel,
            on_progress=_told(progress), identical=True,
        )
        return [*done.kept, *done.failed]

    return Proposal(to_do=True, packs=listing.packs, size_bytes=listing.size_bytes, act=act)


def _windows_names(work: _Work) -> Proposal:
    looked = windows_names.look_for_windows_names(work.config, work.folder_id, cancel=work.cancel)
    if looked.listing is None or not looked.listing.to_rename:
        return Proposal()
    by_pack: dict[int, set[tuple[int, str]]] = {}
    for rename in looked.listing.to_rename:
        by_pack.setdefault(rename.pack_id, set()).add((rename.pack_id, rename.old))

    def act(cancel, progress):
        """The page renames in one request; here a hundred packs at a
        time, so that Stop is answered."""
        left: list[tuple[str, str]] = []
        packs = list(by_pack.values())
        conn = library_db.connect(work.config.database_path)
        try:
            library = work.library(conn)
            library_folders.refuse_writes(conn, library, "renamed")
            for first in range(0, len(packs), _PACKS_AT_ONCE):
                if is_cancelled(cancel):
                    break
                some = packs[first : first + _PACKS_AT_ONCE]
                shown = set().union(*some)
                done = windows_names.rename_for_windows(conn, work.config, library, shown, WHO)
                left.extend((f"{r.pack}/{r.old}", r.kept) for r in done.kept)
                progress(min(first + _PACKS_AT_ONCE, len(packs)), len(packs))
        finally:
            conn.close()
        return left

    return Proposal(to_do=True, act=act)


@dataclass(frozen=True)
class _Step:
    propose: Callable[[_Work], Proposal]
    #: What the stage says while it looks, and while it acts.
    looking: str
    acting: str


_STEPS: dict[str, _Step] = {
    "archives": _Step(_archives, "Checking the archives", "Unpacking and deleting archives"),
    "extensions": _Step(_extensions, "Checking extensions and dates", "Correcting extensions and dates"),
    "junk": _Step(_junk, "Looking for junk", "Deleting junk"),
    "macos": _Step(_macos, "Looking for Mac leftovers", "Deleting Mac leftovers"),
    "compaction": _Step(_compaction, "Looking for redundant path length", "Moving folders up"),
    "duplicates": _Step(_copies, "Looking for copies inside a pack", "Deleting copies inside a pack"),
    "pairs": _Step(_pairs, "Looking for identical packs", "Deleting identical packs"),
    "windows_names": _Step(
        _windows_names, "Looking for names Windows cannot open", "Renaming what Windows cannot open"
    ),
}
assert tuple(_STEPS) == CLEANUP_STEPS


# --- what they did, in words -------------------------------------------------------

_NOUNS = {
    change_list.PACK: ("pack", "packs"),
    change_list.FOLDER: ("folder", "folders"),
    change_list.FILE: ("file", "files"),
    change_list.ARCHIVE: ("archive", "archives"),
}
_ACTIONS = (
    change_list.UNPACKED, change_list.DELETED, change_list.MOVED, change_list.RENAMED, change_list.DATED
)


def changes_said(tallies: Iterable[library_db.Tally]) -> str:
    """One step's changes: *14 archives unpacked, 9 archives deleted,
    48 MB*. The size is of what was deleted. "" for none."""
    kinds = tuple(_NOUNS)
    tallies = sorted(tallies, key=lambda t: (_ACTIONS.index(t.action), kinds.index(t.kind)))
    said = []
    for tally in tallies:
        noun = _NOUNS[tally.kind][tally.count != 1]
        done = "given a correct date" if tally.action == change_list.DATED else tally.action
        said.append(f"{tally.count:,} {noun} {done}")
    freed = sum(tally.size_bytes for tally in tallies if tally.action == change_list.DELETED)
    if freed:
        said.append(format_size_short(freed))
    return ", ".join(said)


#: The steps of the list of changes, in the order they are taken.
STEP_TITLES = {**CLEANUP_TITLES, library_db.NAMES: "Naming rules"}


def steps_said(tallies: Iterable[library_db.Tally]) -> list[tuple[str, str]]:
    """Each step that changed something, and what: *Mac leftovers*, *3
    files deleted, 14 KB*."""
    tallies = list(tallies)
    return [
        (title, said)
        for key, title in STEP_TITLES.items()
        if (said := changes_said(t for t in tallies if t.step == key))
    ]


def refused_said(step: str, percent: int) -> str:
    """What the quarter rule says of a step it stopped."""
    return f"{CLEANUP_TITLES[step]}: nothing was deleted, because {percent}% of the library would have been deleted."


# --- the stage ---------------------------------------------------------------------


@dataclass
class Cleaned:
    #: A line a step.
    lines: list[str] = field(default_factory=list)
    #: The steps the quarter rule stopped, each with the share of the
    #: library it would have deleted, in percent.
    refused: dict[str, int] = field(default_factory=dict)
    #: How many files or folders a step could not change.
    left: int = 0
    changed: bool = False


def _share(conn: sqlite3.Connection, folder_id: int, import_id: int, step: str, proposal: Proposal) -> float:
    """How much of the library, as the adding found it, `step` would have
    deleted once `proposal` is done: of its packs or of its bytes, the
    larger."""
    now = library_db.content_index_coverage(conn, folder_id)
    gone = [t for t in library_db.import_change_tallies(conn, import_id) if t.action == change_list.DELETED]
    mine = [t for t in gone if t.step == step]

    def packs(tallies) -> int:
        return sum(t.count for t in tallies if t.kind == change_list.PACK)

    def size(tallies) -> int:
        return sum(t.size_bytes for t in tallies)

    def part(of: int, whole: int) -> float:
        return of / whole if whole else 0.0

    return max(
        part(proposal.packs + packs(mine), now.packs + packs(gone)),
        part(proposal.size_bytes + size(mine), now.bytes + size(gone)),
    )


def clean(
    config: Config,
    folder_id: int,
    import_id: int,
    steps: Iterable[str],
    *,
    cancel: threading.Event | None = None,
    walked: junk.Walks | None = None,
    doing: Callable[[str], None] = lambda words: None,
    progress: Progress = lambda done, of: None,
    step_done: Callable[[int, int], None] = lambda done, of: None,
) -> Cleaned:
    """Take `steps` in the library `folder_id`, for its import
    `import_id`. A Stop ends it after the item in hand, and what a cut-off
    leg changed is listed as the next one begins."""
    chosen = [key for key in CLEANUP_STEPS if key in set(steps)]
    result = Cleaned()
    work = _Work(config, folder_id, cancel, walked)
    conn = library_db.connect(config.database_path)
    try:
        root = work.library(conn).path
        for archive in change_list.look_again(conn, import_id, root):
            # What came out of it is in the pack and not in the index: read
            # now, or the archive would be unpacked beside it again.
            pack = root.joinpath(*archive.relative_to(root).parts[:2])
            row = library_db.find_pack_by_stl_out_path(conn, str(pack))
            if row is not None:
                content_index.index_pack(conn, row["id"], pack, cancel=cancel)
        if library_db.import_change_tallies(conn, import_id):
            work.walked = None  # an earlier leg's
        step_done(0, len(chosen))
        with change_list.recording(config.database_path, import_id, root) as recorder:
            for number, key in enumerate(chosen, start=1):
                if is_cancelled(cancel):
                    break
                step, title = _STEPS[key], CLEANUP_TITLES[key]
                recorder.step = key
                doing(step.looking)
                proposal = step.propose(work)
                if is_cancelled(cancel):
                    break
                before = library_db.import_change_tallies(conn, import_id)
                left: list[tuple[str, str]] = []
                if proposal.to_do:
                    share = _share(conn, folder_id, import_id, key, proposal)
                    if share > MOST:
                        percent = result.refused[key] = math.ceil(share * 100)
                        result.lines.append(refused_said(key, percent))
                        logger.warning("%s: %s left %s to you: %d%% would go", WHO, root, title, percent)
                        step_done(number, len(chosen))
                        continue
                    doing(step.acting)
                    left = proposal.act(cancel, progress)
                    for where, why in left:
                        logger.info("%s: %s: left as it was: %s: %s", WHO, title, where, why)
                after = library_db.import_change_tallies(conn, import_id)
                if after != before:
                    result.changed = True
                    work.walked, work.duplicates_looked = None, False
                said = changes_said(t for t in after if t.step == key)
                line = f"{title}: {said or 'nothing was changed'}."
                if left:
                    result.left += len(left)
                    line += f" {len(left):,} left unchanged. The log says why."
                result.lines.append(line)
                step_done(number, len(chosen))
    finally:
        conn.close()
    return result
