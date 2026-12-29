"""A library's clean-up, as steps.

The checks in the order they are best taken - each action changes what the next
one finds - and, for each, where it stands, worked out every time from its
record and the library's `library_cleanup` row and never stored: *not looked
at*, *looking*, *acting*, *something to do*, *done* or *skipped*. A step's look
is due when it has none, or when its last one is older than an earlier step's
last action; a skip lasts until the step's next look. Duplicates is two steps,
the copies inside a pack and the packs another pack holds, under one look. The
archives inside the packs come first: what comes out of one gets every other
check.

Each step is drawn in *Clean up this library*, its bar under it: *Back*, *Skip
this step*, *Next*. The step open is the one asked for, or the first that is
neither done nor skipped. A step has no page of its own: the address an old
version gave it leads to its place there.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from omnichest3d import library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import archives_in_packs, duplicate_pairs, duplicates, folder_compaction, junk
from omnichest3d.execution import macos_leftovers
from omnichest3d.execution import future_dates, windows_names, wrong_extensions
from omnichest3d.execution.library_import import NOTHING_TO_DO, CleanupCheck
from omnichest3d.execution.lost_extensions import ADD_EXTENSIONS_ACTION, lost_extensions
from omnichest3d.library_db.cleanup import CleanupMarks
from omnichest3d.report.render import format_size_short
from omnichest3d.webui import library_lock as lib_lock


@dataclass(frozen=True)
class JobWords:
    """One job of a step - its look or its action - in the words of every
    place that names it while it runs. Kept in one place, so that no page
    misses a job."""

    #: The progress control's task: *Checking the archives*.
    doing: str
    #: What follows it there, with the library: * in {library}*.
    where: str
    #: The library's tab while it runs: *Checking archives*.
    tab: str
    #: A second press while it runs, and the Forget pop-up's refusal:
    #: *A library's archives are being checked*.
    busy: str
    #: What a button the import's slot greys waits for: *the archives in
    #: {library} are being checked*.
    waiting: str


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    #: The address its routes sit under, `{id}` the library's: its body,
    #: its look, its action. Its own page there is gone: the address
    #: leads to its place in Clean up this library.
    page: str
    #: The job that is its look, and the jobs that are its action.
    look: str
    acts: tuple[str, ...]
    #: The progress control's name for its jobs: *Archives*, *Mac files*.
    label: str
    #: Its look's words, and its action's - None for the Windows names
    #: step, whose renames are made in the request, not by a job.
    looking: JobWords
    acting: JobWords | None
    #: The library lock its action holds (webui/library_lock.py).
    holder: str
    #: What its action does to a library, as the library's refusal says
    #: it cannot be done (library_folders.refusal): *removed*. Its page
    #: and its jobs say the one word.
    doing: str
    #: Its last look's time and its line, as the Libraries tab and the
    #: wizard's stepper show them (readings()): read from its record
    #: alone, cheap enough for the tab, which asks every 3 seconds. Not
    #: its body's context, which draws pictures and opens archives.
    reading: Callable[[sqlite3.Connection, Config, library_folders.LibraryFolder], Reading]
    #: What the check is, as the (i) after its name says it on the
    #: Libraries tab and in Clean up this library: the words its own
    #: page opened with. Markup, written here.
    about: str
    #: Its look starts by itself when it is due - all but the Extensions
    #: step's, a read made once that held the import's slot for most of a
    #: day on Models.
    looks_by_itself: bool = True
    #: Its list is the index's own, worked out each time it is drawn - the
    #: Extensions step's: the index reads every new file's extension as it
    #: hashes it, so an earlier step's run cannot make it old, and only
    #: files still to be read make its look due. What it says, then, in
    #: place of its last check's date.
    live: str = ""

    def owns(self, job) -> bool:
        """`job` is this step's look or action, whichever library's: by its
        action alone. Two steps share a look (the Duplicates steps'), never
        an action."""
        return job is not None and (job.action == self.look or job.action in self.acts)

    def jobs(self) -> tuple[tuple[str, JobWords], ...]:
        """Its look and each of its actions, with their words."""
        return ((self.look, self.looking),) + tuple((act, self.acting) for act in self.acts if self.acting)

    def words_of(self, job) -> JobWords:
        """The words of `job`, one of this step's own (`owns`)."""
        if job.action == self.look or self.acting is None:
            return self.looking
        return self.acting


#: The two Duplicates steps share their look, and the words that name it
#: and their two removals.
_DUPLICATES_LOOKING = JobWords(
    "Checking for duplicates",
    " in {library}",
    "Checking for duplicates",
    "A library is being checked for duplicates",
    "the copies in {library} are being checked",
)
_DUPLICATES_ACTING = JobWords(
    "Removing duplicates",
    " from {library}",
    "Removing duplicates",
    "A library's duplicates are being removed",
    "the copies in {library} are being removed",
)

# --- each step's reading: its look's time and its line, from its record ---------


@dataclass(frozen=True)
class Reading:
    looked_at: str | None
    to_do: str | None
    note: str | None = None


def _recorded(record, line: Callable[[], str | None]) -> Reading:
    """A step's reading from its look's record: the look's time and
    `line()`, or neither when it has no record yet."""
    return Reading(record.looked_at, line()) if record is not None else Reading(None, None)


def _archives_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    record = archives_in_packs.load(config.config_path, library)
    return _recorded(record, lambda: archives_line(archives_in_packs.listing(conn, library, record)))


def _extensions_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    """The index's own list, worked out each time (Step.live): files it
    has still to read make its look due, and say so in its note."""
    unread = wrong_extensions.to_read(conn, library)
    if unread:
        return Reading(None, None, extensions_unread(unread))
    line = extensions_line(
        lost_extensions(conn, library), wrong_extensions.listed(conn, library), future_dates.listed(conn, library)
    )
    return Reading(extensions_looked_at(conn, config.config_path, library), line)


def _junk_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    record = junk.load(config.config_path, library)
    return _recorded(record, lambda: junk_line(junk.listing(conn, library, record)))


def _macos_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    leftovers = macos_leftovers.load(config.config_path, library)
    return _recorded(leftovers, lambda: macos_line(leftovers))


def _compaction_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    record = folder_compaction.load(config.config_path, library)
    return _recorded(record, lambda: compaction_line(folder_compaction.listing_of(record)))


def _copies_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    record = duplicates.load(config.config_path, library)
    return _recorded(record, lambda: copies_line(duplicates.listing(conn, library, record)))


def _pairs_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    record = duplicate_pairs.load(config.config_path, library)
    return _recorded(record, lambda: pairs_line(duplicate_pairs.listing(conn, library, record)))


def _windows_names_reading(conn, config: Config, library: library_folders.LibraryFolder) -> Reading:
    record = windows_names.load(config.config_path, library)
    return _recorded(record, lambda: windows_line(windows_names.listing_of(record)))


#: The checks, in the order they are best taken, the archives first.
STEPS: tuple[Step, ...] = (
    Step(
        "archives",
        "Archives",
        "/admin/libraries/{id}/archives",
        archives_in_packs.ARCHIVES_LOOK_ACTION,
        (archives_in_packs.ARCHIVES_REMOVE_ACTION,),
        "Archives",
        JobWords(
            "Checking the archives",
            " in {library}",
            "Checking archives",
            "A library's archives are being checked",
            "the archives in {library} are being checked",
        ),
        JobWords(
            "Processing archives",
            " in {library}",
            "Processing archives",
            "A library's archives are being processed",
            "the archives in {library} are being processed",
        ),
        lib_lock.ARCHIVES,
        "removed",
        reading=_archives_reading,
        about="The archives inside this library's packs, and whether the library already holds what is in them.",
    ),
    # Its dates too: one step more would be one more to take.
    Step(
        "extensions",
        "Extensions and dates",
        "/admin/libraries/{id}/extensions",
        wrong_extensions.LOOK_ACTION,
        (ADD_EXTENSIONS_ACTION,),
        "Extensions and dates",
        JobWords(
            "Checking for files with the wrong extension",
            " in {library}",
            "Checking extensions",
            "A library's files are being checked for the wrong extension",
            "the files of {library} are being checked for the wrong extension",
        ),
        JobWords(
            "Correcting extensions and dates",
            " in {library}",
            "Correcting files",
            "A library's extensions and dates are being corrected",
            "the extensions and dates in {library} are being corrected",
        ),
        lib_lock.ADDING_EXTENSIONS,
        "renamed",
        looks_by_itself=False,
        live="Up to date: every file has been read for its extension",
        reading=_extensions_reading,
        about=(
            "Files whose name has lost its extension, or whose extension is not what they hold, each given "
            "the one its content calls for. A model is a model again, with a thumbnail, and every program "
            "opens the file for what it is. Files dated in the future get the newest date their pack already "
            "has."
        ),
    ),
    Step(
        "junk",
        "Junk",
        "/admin/libraries/{id}/junk",
        junk.JUNK_LOOK_ACTION,
        (junk.JUNK_REMOVE_ACTION,),
        "Junk",
        JobWords(
            "Checking for junk",
            " in {library}",
            "Checking for junk",
            "A library is being checked for junk",
            "the junk in {library} is being checked",
        ),
        JobWords(
            "Removing junk",
            " from {library}",
            "Removing junk",
            "A library's junk is being removed",
            "the junk in {library} is being removed",
        ),
        lib_lock.JUNK,
        "removed",
        reading=_junk_reading,
        about=(
            "Files nobody needs, and packs that hold no model. What counts as junk is this library's own "
            "choice, saved as it is switched."
        ),
    ),
    Step(
        "macos",
        "Mac leftovers",
        "/admin/libraries/{id}/macos",
        macos_leftovers.LOOK_ACTION,
        (macos_leftovers.LEFTOVERS_ACTION,),
        "Mac files",
        JobWords(
            "Checking for Mac leftovers",
            " in {library}",
            "Checking for Mac leftovers",
            "A library is being checked for Mac leftovers",
            "{library} is being checked for Mac leftovers",
        ),
        JobWords(
            "Removing Mac leftovers",
            " in {library}",
            "Removing Mac leftovers",
            "Mac leftovers are being removed from a library",
            "Mac leftovers are being removed from {library}",
        ),
        lib_lock.MACOS_LEFTOVERS,
        "removed",
        reading=_macos_reading,
        about=(
            "Finder's <code>.DS_Store</code>, the <code>._</code> files and <code>__MACOSX</code> folders a "
            "Mac adds beside what it copies, and the placeholders iCloud leaves for files it never "
            "downloaded. Other computers do not need these files."
        ),
    ),
    Step(
        "compaction",
        "Redundant path length",
        "/admin/libraries/{id}/compaction",
        folder_compaction.COMPACT_LOOK_ACTION,
        (folder_compaction.COMPACT_ACTION,),
        "Compaction",
        JobWords(
            "Checking for folders to compact",
            " in {library}",
            "Checking folders",
            "A library's folders are being checked",
            "the folders of {library} are being checked",
        ),
        JobWords(
            "Compacting folders",
            " in {library}",
            "Compacting folders",
            "A library's folders are being compacted",
            "the folders of {library} are being compacted",
        ),
        lib_lock.FOLDER_COMPACTION,
        "compacted",
        reading=_compaction_reading,
        about=(
            "Folders that hold one subfolder, and beside it only pictures or nothing at all. Compacting one "
            "moves everything in the subfolder up a level, and removes the empty subfolder."
        ),
    ),
    Step(
        "duplicates",
        "Copies inside a pack",
        "/admin/libraries/{id}/duplicates",
        duplicates.DUPLICATES_LOOK_ACTION,
        (duplicates.DUPLICATES_REMOVE_ACTION,),
        "Duplicates",
        _DUPLICATES_LOOKING,
        _DUPLICATES_ACTING,
        lib_lock.DUPLICATES,
        "removed",
        reading=_copies_reading,
        about="Folders that a single pack holds twice.",
    ),
    Step(
        "pairs",
        "Packs another pack holds",
        "/admin/libraries/{id}/duplicates/pairs",
        duplicates.DUPLICATES_LOOK_ACTION,
        (duplicate_pairs.PAIRS_REMOVE_ACTION,),
        "Duplicates",
        _DUPLICATES_LOOKING,
        _DUPLICATES_ACTING,
        lib_lock.DUPLICATES,
        "removed",
        reading=_pairs_reading,
        about="Packs and folders that another pack holds too, shown in pairs.",
    ),
    # Its renames are made in the request, holding the library's lock, not
    # by a job.
    Step(
        "windows_names",
        "Names Windows cannot open",
        "/admin/libraries/{id}/windows-names",
        windows_names.WINDOWS_LOOK_ACTION,
        (),
        "Windows names",
        JobWords(
            "Checking for names Windows cannot open",
            " in {library}",
            "Checking names",
            "A library's names are being checked",
            "the names in {library} are being checked",
        ),
        None,
        lib_lock.WINDOWS_NAMES,
        "renamed",
        reading=_windows_names_reading,
        about=(
            "Folders and files in this library's packs, and packs' own folders, whose names a Windows "
            "computer cannot hold. Explorer shows them under short made-up names, and the helper cannot open "
            "the models in them."
        ),
    ),
)
STEP = {step.key: step for step in STEPS}


def step_of(job) -> Step | None:
    """The step whose look or action `job` is, whichever library's (`Step.owns`):
    the Duplicates steps' shared look is the copies' step's, the first."""
    return next((step for step in STEPS if step.owns(job)), None)

#: Where a step stands.
NOT_LOOKED, LOOKING, ACTING, TO_DO, DONE, SKIPPED = "not looked", "looking", "acting", "to do", "done", "skipped"


@dataclass(frozen=True)
class StepState:
    step: Step
    state: str
    #: What its last look found, in a line, while there is something to do.
    line: str | None = None
    looked_at: str | None = None
    #: Its last look is older than an earlier step's last action: it has
    #: one, but it is no longer what the library holds. The title of the
    #: step whose action did it, the latest: its row says *before
    #: Extensions and dates ran*.
    made_old_by: str | None = None
    #: Its look is due: it has none, or one an earlier step's action has
    #: made old - skipped or not.
    look_due: bool = False
    #: Said of a step not looked at, when there is more to say: the
    #: Extensions step's files still to be read.
    note: str | None = None
    #: When its action last ran to its end.
    ran_at: str | None = None

    @property
    def settled(self) -> bool:
        """Done or skipped: the wizard goes past it."""
        return self.state in (DONE, SKIPPED)

    @property
    def stale(self) -> bool:
        """An earlier step's action has made its last look old."""
        return self.made_old_by is not None


def _moment(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return None
    # A time without its zone is UTC, as every stamp here is written.
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Action:
    """A step's last action: when, and which step."""

    at: str
    step: Step


def earlier_action(marks: dict[str, CleanupMarks], key: str) -> Action | None:
    """The last action of any step before `key`, or None."""
    latest: tuple[datetime, Action] | None = None
    for step in STEPS:
        if step.key == key:
            break
        at = marks.get(step.key, CleanupMarks()).acted_at
        moment = _moment(at)
        if moment is not None and (latest is None or moment > latest[0]):
            latest = (moment, Action(at, step))
    return None if latest is None else latest[1]


def state_of(
    step: Step,
    *,
    folder_id: int,
    looked_at: str | None,
    to_do: str | None,
    marks: dict[str, CleanupMarks],
    job=None,
    note: str | None = None,
) -> StepState:
    """Where `step` stands for library `folder_id`: `looked_at` is its
    record's look, None without one; `to_do` the line saying what that
    look found to do, None when nothing; `job` the import slot's job.

    Its own job running comes first; then a look it has not had, or one an
    earlier step's action has made old; then something to do - skipped, if
    Skip was pressed since the look - or done. A step skipped before it
    was looked at stays skipped until it is."""
    ran_at = marks.get(step.key, CleanupMarks()).ran_at
    if (
        job is not None
        and job.status == "running"
        and job.folder_id == folder_id
        and (step.owns(job))
    ):
        return StepState(step, LOOKING if job.action == step.look else ACTING, looked_at=looked_at, ran_at=ran_at)
    looked = _moment(looked_at)
    skipped = _moment(marks.get(step.key, CleanupMarks()).skipped_at)
    skipped_since = skipped is not None and (looked is None or skipped > looked)
    earlier = earlier_action(marks, step.key)
    made_old_by = (
        earlier.step.title
        if not step.live and looked is not None and earlier is not None and _moment(earlier.at) > looked
        else None
    )
    if looked is None or made_old_by is not None:
        return StepState(
            step,
            SKIPPED if skipped_since else NOT_LOOKED,
            looked_at=looked_at,
            made_old_by=made_old_by,
            look_due=True,
            note=note,
            ran_at=ran_at,
        )
    if not to_do:
        return StepState(step, DONE, looked_at=looked_at, ran_at=ran_at)
    return StepState(step, SKIPPED if skipped_since else TO_DO, to_do, looked_at, ran_at=ran_at)


def own_job_ended_short(step: Step, folder_id: int, job) -> bool:
    """Its own look or action, the slot's last job, failed or was stopped: its
    look does not start by itself again - the step says what happened and
    waits for Refresh."""
    return (
        job is not None
        and job.status in ("failed", "cancelled")
        and job.folder_id == folder_id
        and step.owns(job)
    )


def acted(database_path: Path, folder_id: int, key: str, *, finished: bool) -> None:
    """A step's action ran, to its end or not: the library changed, and
    every later step's look is older than it; `finished`, it ran to its
    end, neither stopped nor failed - its last successful run. On a
    connection of its own: called from the action's worker, as it ends."""
    conn = library_db.connect(database_path)
    try:
        library_db.mark_cleanup_acted(conn, folder_id, key, finished=finished)
    finally:
        conn.close()


# --- each step's line: what its last look found to do, or None -------------


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def extensions_line(lost, wrong, dated) -> str | None:
    """*63 files without an extension, 1,204 with the wrong one and 1,948
    dated in the future, in 40 packs, and 3 copies to remove*: *files*
    said once, after the first count."""
    lost_count, wrong_count, dated_count = len(lost.to_rename), len(wrong.to_rename), len(dated.found)
    removals = len(lost.to_remove) + len(wrong.to_remove)
    if not (lost_count or wrong_count or dated_count or removals):
        return None
    said = []
    if lost_count:
        said.append((lost_count, "without an extension"))
    if wrong_count:
        said.append((wrong_count, "with the wrong one" if lost_count else "with the wrong extension"))
    if dated_count:
        said.append((dated_count, "dated in the future"))
    parts = [f"{count:,} {what}" for count, what in said]
    if parts:
        parts[0] = f"{_plural(said[0][0], 'file', 'files')} {said[0][1]}"
    line = " and ".join(parts) if len(parts) < 3 else ", ".join(parts[:-1]) + " and " + parts[-1]
    packs = {f.pack_id for f in (*lost.to_rename, *wrong.to_rename, *lost.to_remove, *wrong.to_remove, *dated.found)}
    if removals:
        line += (", and " if line else "") + f"{_plural(removals, 'copy', 'copies')} to remove"
    return f"{line}, in {_plural(len(packs), 'pack', 'packs')}"


def archives_line(listing) -> str | None:
    """*214 archives in 66 packs: 211 copies, 2 to extract and 1 that does
    not open*. An archive kept as it is - one needing a password, or one part of
    a set - and one that does not open in a pack that stays leave nothing to
    do."""
    copies, to_open = len(listing.copies), len(listing.to_open)
    goes = sum(1 for a in listing.broken if a.pack_goes)
    if not (copies or to_open or goes):
        return None
    parts = []
    if copies:
        parts.append(_plural(copies, "copy", "copies"))
    if to_open:
        parts.append(f"{to_open:,} to extract")
    if goes:
        parts.append(f"{goes:,} that {'does' if goes == 1 else 'do'} not open")
    said = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    total = copies + to_open + goes
    return f"{_plural(total, 'archive', 'archives')} in {_plural(listing.packs, 'pack', 'packs')}: {said}"


def junk_line(listing) -> str | None:
    """*75 junk files and 3 empty folders in 6 packs, and 2 packs holding
    no model: 16.5 MB*."""
    files, folders, going = len(listing.junk_files), len(listing.empty_folders), len(listing.going)
    if not (files or folders or going):
        return None
    parts = []
    if files:
        parts.append(_plural(files, "junk file", "junk files"))
    if folders:
        parts.append(_plural(folders, "empty folder", "empty folders"))
    line = " and ".join(parts)
    if parts:
        line += f" in {_plural(len(listing.files_by_pack), 'pack', 'packs')}"
    if going:
        line += (", and " if line else "") + _plural(going, "pack holding no model", "packs holding no model")
    return f"{line}: {format_size_short(listing.size_bytes)}"


def macos_line(found) -> str | None:
    """*7 files in 3 packs, and 2 entries where no pack is: 5.2 MB*."""
    if found is None or found.empty:
        return None
    line = _plural(found.files, "file", "files")
    if found.packs:
        line += f" in {_plural(len(found.packs), 'pack', 'packs')}"
    if found.outside:
        where = _plural(len(found.outside), "entry", "entries")
        line += (", and " if found.packs else " in ") + f"{where} where no pack is"
    return f"{line}: {format_size_short(found.size)}"


def compaction_line(listing) -> str | None:
    """*12 folders in 10 packs, with 340 models below them*."""
    if listing is None or not listing.to_move:
        return None
    return (
        f"{_plural(listing.folders, 'folder', 'folders')} in {_plural(listing.packs, 'pack', 'packs')}, "
        f"with {_plural(listing.models, 'model', 'models')} below {'it' if listing.folders == 1 else 'them'}"
    )


def copies_line(listing) -> str | None:
    """*51 folders in 15 packs: 2.1 GB*."""
    if listing is None or not listing.folders:
        return None
    return (
        f"{_plural(listing.folders, 'folder', 'folders')} in {_plural(len(listing.removing), 'pack', 'packs')}: "
        f"{format_size_short(listing.size_bytes)}"
    )


def pairs_line(listing) -> str | None:
    """*1,200 packs and 29 folders to remove: 1.2 TB*."""
    if listing is None or not listing.removing:
        return None
    parts = []
    if listing.packs:
        parts.append(_plural(listing.packs, "pack", "packs"))
    if listing.folders:
        parts.append(_plural(listing.folders, "folder", "folders"))
    return f"{' and '.join(parts)} to remove: {format_size_short(listing.size_bytes)}"


def windows_line(listing) -> str | None:
    """*45 names in 12 packs*."""
    if listing is None or not listing.to_rename:
        return None
    packs = {r.pack_id for r in listing.to_rename}
    return f"{_plural(len(listing.to_rename), 'name', 'names')} in {_plural(len(packs), 'pack', 'packs')}"


def extensions_unread(count: int) -> str:
    return f"{_plural(count, 'file', 'files')} still to be read"


def extensions_looked_at(conn, config_path: Path, library: library_folders.LibraryFolder) -> str | None:
    """When the Extensions step was last looked at, for a skip: the
    later of its look's last whole read and the library's last index,
    which reads every new file's extension as it hashes it."""
    moments = [wrong_extensions.looked_at(config_path, library)]
    latest = library_db.latest_import(conn, library.id)
    if latest is not None:
        moments.append(latest["index_finished_at"])
    moments.append(library.added_at)
    known = [(m, iso) for iso in moments if (m := _moment(iso)) is not None]
    return max(known)[1] if known else None


# --- every step at once: the wizard's stepper ---------------------------------


def readings(conn, config: Config, library: library_folders.LibraryFolder) -> dict[str, Reading]:
    """What each step's record says: its look's time and its line, by the
    reading each step declares."""
    return {step.key: step.reading(conn, config, library) for step in STEPS}


# --- every step's look at once: a library's refresh ----------------------------


def refresh_checks(
    config: Config,
    library: library_folders.LibraryFolder,
    hold: Callable[[], AbstractContextManager[str | None]],
) -> tuple[CleanupCheck, ...]:
    """Every step's look, in the steps' order, as a library's refresh runs them in
    its Clean-up checks stage: the look its step's own Refresh runs, less the step's
    progress, since the stage counts in steps. Each answers its steps' lines: what
    it found to do, or nothing.

    Mac leftovers are not looked for again: the refresh's first stage recorded them
    as it walked the library (execution/reconcile.py), and a second walk would find
    the same. Nor does the Junk look walk a pack that stage walked: it is given what
    that walk saw. The two Duplicates steps share their look, so it counts as two.

    The nightly checks are these too (webui/library_checks.py). `hold`
    takes the library for a pack the Extensions look reads again: a
    refresh's the lock's, the night's its turn."""
    folder_id = library.id
    looks: dict[str, Callable[[object, junk.Walks | None], object] | None] = {
        "archives": lambda cancel, walked: archives_in_packs.look_at_archives(config, folder_id, cancel=cancel),
        "extensions": lambda cancel, walked: wrong_extensions.look_for_wrong_extensions(
            config, folder_id, cancel=cancel, hold=hold
        ),
        "junk": lambda cancel, walked: junk.look_for_junk(config, folder_id, cancel=cancel, walked=walked),
        "macos": None,
        "compaction": lambda cancel, walked: folder_compaction.look_for_compactions(
            config, folder_id, cancel=cancel
        ),
        "duplicates": lambda cancel, walked: duplicates.look_for_duplicates(config, folder_id, cancel=cancel),
        "windows_names": lambda cancel, walked: windows_names.look_for_windows_names(
            config, folder_id, cancel=cancel
        ),
    }
    groups: list[list[Step]] = []
    for step in STEPS:
        if groups and groups[-1][0].look == step.look:
            groups[-1].append(step)
        else:
            groups.append([step])
    return tuple(
        CleanupCheck(group[0].looking.doing, _looked(config, library, group, looks[group[0].key]), steps=len(group))
        for group in groups
    )


def _looked(config: Config, library: library_folders.LibraryFolder, steps: list[Step], look) -> Callable:
    """A look, then what its steps' records say it found."""

    def run(cancel, walked: junk.Walks | None = None) -> list[str]:
        if look is not None:
            look(cancel, walked)
        if is_cancelled(cancel):
            return []
        conn = library_db.connect(config.database_path)
        try:
            lines = []
            for step in steps:
                to_do = step.reading(conn, config, library).to_do
                lines.append(f"{step.title}: {to_do}." if to_do else f"{step.title}: {NOTHING_TO_DO}")
            return lines
        finally:
            conn.close()

    return run


def step_states(conn, config: Config, library: library_folders.LibraryFolder, job) -> list[StepState]:
    """Every step, where it stands, in order."""
    marks = library_db.cleanup_marks(conn, library.id)
    found = readings(conn, config, library)
    return [
        state_of(
            step,
            folder_id=library.id,
            looked_at=found[step.key].looked_at,
            to_do=found[step.key].to_do,
            marks=marks,
            job=job,
            note=found[step.key].note,
        )
        for step in STEPS
    ]


def first_open(states: list[StepState], after: str | None = None) -> str | None:
    """The step the wizard opens: the first after `after` - or from the
    start - that is neither done nor skipped; then any before it; None
    when every step is."""
    keys = [s.step.key for s in states]
    start = keys.index(after) + 1 if after in keys else 0
    for s in (*states[start:], *states[:start]):
        if not s.settled:
            return s.step.key
    return None


# --- where a step's forms return to, and the wizard's bar ---------------------


def finished_line(states: list[StepState]) -> str:
    """The wizard's closing line, every step done or skipped: how many of
    each, or *All steps done.* / *All steps skipped.* when the other count
    is none."""
    done = sum(1 for s in states if s.state == DONE)
    skipped = sum(1 for s in states if s.state == SKIPPED)
    if not skipped:
        return "All steps done."
    if not done:
        return "All steps skipped."
    return f"{_plural(done, 'step', 'steps')} done, {_plural(skipped, 'step', 'steps')} skipped."


def wizard_url(folder_id: int, key: str | None = None) -> str:
    return f"/admin/libraries/{folder_id}/cleanup" + (f"?step={key}" if key else "")


def tab_url(folder_id: int) -> str:
    """The library's tab on the Libraries page, where its checks are rows and
    a look starts from its row."""
    return f"/admin/libraries?library={folder_id}"


def page_of(step: Step, folder_id: int) -> str:
    """The address `step`'s routes sit under, for library `folder_id`."""
    return step.page.format(id=folder_id)


def look_url(step: Step, folder_id: int) -> str:
    """Where a step's look is started: under the address of the first step
    whose look it is - the two duplicates steps share one, the copies'."""
    first = next(s for s in STEPS if s.look == step.look)
    return f"{page_of(first, folder_id)}/look"


#: A pair tab's place, kept on the way back: `&show=same&page=2`.
_PAIRS_PLACE = r"(?:[?&]show=(?:same|inside|folders))?(?:&page=[0-9]{1,6})?"


def back_of(back: str, folder_id: int, key: str) -> str:
    """Where a step's forms return to: its place in the wizard, or - for a
    look started from its row - the library's tab on the Libraries page:
    `back` when it is one of those for this library and this step, matched
    whole, and the step's place in the wizard otherwise. The step's own
    page is gone."""
    wizard = re.escape(wizard_url(folder_id, key))
    place = _PAIRS_PLACE if key == "pairs" else ""
    if re.fullmatch(f"{wizard}{place}", back or "") or back == tab_url(folder_id):
        return back
    return wizard_url(folder_id, key)


def in_wizard(back: str, folder_id: int) -> bool:
    return back.startswith(wizard_url(folder_id) + "?step=")


def quoted(back: str) -> str:
    """`back` as a query value, for a step's poll."""
    return quote(back, safe="")


@dataclass(frozen=True)
class Bar:
    """The wizard's bar under the step open."""

    #: The step before's place in the wizard, None for the first.
    back: str | None
    #: Skip this step offered.
    skip: bool
    #: Next's link, None while it is not offered.
    next: str | None


def bar_of(state: StepState, folder_id: int, running: bool) -> Bar:
    """Back to the step before; Skip while the step has something to do or
    has not been looked at; Next once it is done or skipped. While its own
    look or action runs, Back only: Stop is in the progress control."""
    keys = [step.key for step in STEPS]
    at = keys.index(state.step.key)
    back = wizard_url(folder_id, keys[at - 1]) if at else None
    if running:
        return Bar(back, False, None)
    if state.settled:
        return Bar(back, False, f"/admin/libraries/{folder_id}/cleanup?after={state.step.key}")
    return Bar(back, True, None)


# --- a check's row on the Libraries page's tab ---

LOOK, REVIEW = "look", "review"


@dataclass(frozen=True)
class Row:
    """A check's row: where its step stands, and its button - a look,
    started from the row in place; *Review them*, which opens the step in
    Clean up this library, since what goes is shown before it goes, with
    *Refresh* beside it, since what was found may be days old by the time
    it is reviewed; or none, while its look or action runs or when there
    is nothing to look at again."""

    state: StepState
    #: Its step's place in Clean up this library, and its look's POST.
    review: str
    look: str
    button: str
    label: str
    #: How far its own look or action has got, while it runs: the job's
    #: ProgressSnapshot, or None before its first.
    progress: object | None = None
    #: Beside *Review them*: its look can be made again from the row.
    refresh: bool = False


def row_of(state: StepState, folder_id: int, job=None) -> Row:
    step = state.step
    review, look = wizard_url(folder_id, step.key), look_url(step, folder_id)
    if state.state in (LOOKING, ACTING):
        return Row(state, review, look, "", "", job.progress if step.owns(job) else None)
    if state.line and state.state in (TO_DO, SKIPPED):
        # Not the Extensions step's: its list is worked out from the index
        # each time the tab is drawn, and its look, once every file is
        # read, reads nothing.
        return Row(state, review, look, REVIEW, "Review them", refresh=step.key != "extensions")
    if step.key == "extensions":
        # Its look reads what the index has not; once every file is read,
        # a look would read nothing.
        return Row(state, review, look, LOOK, "Check") if state.look_due else Row(state, review, look, "", "")
    return Row(state, review, look, LOOK, "Refresh" if state.looked_at else "Check")


def rows(states: list[StepState], folder_id: int, job=None) -> list[Row]:
    return [row_of(state, folder_id, job) for state in states]
