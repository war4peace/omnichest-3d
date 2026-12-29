"""Files dated in the future, in a library's packs: the Extensions and
dates step lists them and sets each back to a date its pack already has.
The `cleanup` command's second pass (execution/cleanup.py) did the same
from the terminal only.

**Listed from the content index, as the step's other lists are**
(`Step.live`): every row whose modification time is more than a day ahead
of the clock, through the index on that column (schema 75), so the
Libraries page asks on every draw. One library held 1,985 such files in 7
packs, dated from 2029 to 6666. A date past 2262 is held at the latest the
index keeps (library_db.pack_files), so it is listed too.

**What a file is set to: the newest date of its pack's other files**,
the index's own, and when every file in the pack is dated ahead, the day
the pack came into the library (`packs.accepted_at`). Not now: a date
ahead is what an extraction left, and a date the pack already carries is
at least true of the pack, and invents nothing. A day of tolerance,
because the clock compared with is this machine's and the date is served
by another (`TOLERANCE_SECONDS`).

**Where the share lets only a file's owner choose its date, it gets
today's** (`set_date`): live's NFS export squashes the tool's user to
65534, and every file dated ahead there belongs to another, so a chosen
date is refused with EPERM; the present date needs only write access.

**The index keeps the date it is set to** (`library_db.set_indexed_mtime`):
every later pass knows a file unchanged by its size and date, and a file
whose date moved without its row would be read whole again, or refused
by every removal as changed since the index read it.

**The folders of a pack listed are set to the same date, when they are
dated ahead**: the index holds no folder, and a pack's own folder's date
is the one with a database consequence, `packs.accepted_at`, which
reconcile reads once, at adoption, clamping a date ahead to that moment
(execution/reconcile.py). A pack whose own folder was dated ahead has its
`accepted_at` set to the date it now has, as the `cleanup` command does.

**Only a pack listed for a file has its folders looked at.** A pack
whose one entry dated ahead is a folder is never listed, since the list
is the index's and the index holds no folder, and finding such folders
would mean walking every folder of the share on every draw of the
Libraries page. The step leaves that folder as it is; the `cleanup`
command, which walks each pack, sets it back, and reconcile already
clamps the one date with a consequence, a pack folder's, as it adopts
the pack.

**A run sets them back on the way in**, by the same rule, so a download
never brings one into the library: `set_back_in_tree`, a new pack's tree in
`stl_tmp` the moment before it moves, its sidecars in it, the newest date
of its files the one they get, and now when every file is ahead, which is
the moment the pack comes in; `set_back_joining`, the files a run copies
into a pack that was there before, the pack's own dates counted in. In
`stl_tmp` the files are the tool's own, so the date chosen is set, and a
copy across the shares keeps it. Process archives leaves them to this step,
which follows it, as it leaves the names (architecture.md, "Archives inside
the packs").
"""

from __future__ import annotations

import errno
import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path

from omnichest3d import access_problems, change_list, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.execution import look_records

logger = logging.getLogger(__name__)

#: A day, not a second: the comparison is between this machine's clock
#: and a date served over NFS by another one, and a few seconds of skew
#: between them is normal. Correcting a file because the array is
#: briefly ahead would rewrite real dates, and do it again on every pass.
#: The nearest date ahead on live is years off.
TOLERANCE_SECONDS = 24 * 60 * 60

_NS = 1_000_000_000

#: The latest date the index keeps: a later one is kept as this one.
_LATEST_KEPT_NS = 2**63 - 1


def cutoff_ns(now: float | None = None) -> int:
    """The moment after which a date is in the future: a day from `now`."""
    return int(((time.time() if now is None else now) + TOLERANCE_SECONDS) * _NS)


def said(ns: int) -> str:
    """A date as ISO 8601, UTC, for a `<time>` element."""
    return datetime.fromtimestamp(ns / _NS, tz=timezone.utc).isoformat(timespec="seconds")


def accepted_ns(accepted_at: str | None) -> int | None:
    """`packs.accepted_at` in nanoseconds since 1970, None when unknown."""
    if not accepted_at:
        return None
    try:
        moment = datetime.fromisoformat(accepted_at)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * _NS)


@dataclass(frozen=True)
class Dated:
    """One file dated in the future, and the date it gets."""

    pack_id: int
    pack: str
    #: Its path inside the pack.
    relative_path: str
    size_bytes: int
    #: Its modification time as the index keeps it.
    mtime_ns: int
    pack_dir: Path
    #: The date it gets, in nanoseconds since 1970.
    set_to_ns: int

    @property
    def path(self) -> Path:
        return self.pack_dir / self.relative_path

    @property
    def dated(self) -> str:
        return said(self.mtime_ns)

    @property
    def later_than_kept(self) -> bool:
        """Dated after 2262, the latest date the index can keep: the page
        says so instead of a date (library_db.pack_files)."""
        return self.mtime_ns >= _LATEST_KEPT_NS

    @property
    def set_to(self) -> str:
        return said(self.set_to_ns)


@dataclass(frozen=True)
class Listing:
    library_id: int
    #: Pack by pack, by name, then by path.
    found: tuple[Dated, ...]

    @property
    def packs(self) -> int:
        return len({d.pack_id for d in self.found})

    @property
    def by_pack(self) -> list[tuple[int, str, list[Dated]]]:
        packs = []
        for pack_id, group in groupby(self.found, key=lambda d: d.pack_id):
            items = list(group)
            packs.append((pack_id, items[0].pack, items))
        return packs

    @property
    def fingerprint(self) -> str:
        """What the step's press is held to: each file and the date it
        gets, the index's own list, so no look's moment."""
        return look_records.fingerprint(
            None, [f"{d.pack_id}\0{d.relative_path}\0{d.mtime_ns}\0{d.set_to_ns}" for d in self.found]
        )


def listed(conn: sqlite3.Connection, library: library_folders.LibraryFolder, *, now: float | None = None) -> Listing:
    """Every file of `library`'s packs dated in the future, from the
    content index alone, each with the date it gets."""
    cutoff = cutoff_ns(now)
    rows: dict[int, list[sqlite3.Row]] = {}
    for row in library_db.dated_after(conn, library.id, cutoff):
        rows.setdefault(row["pack_id"], []).append(row)
    if not rows:
        return Listing(library.id, ())
    packs = {
        row["id"]: row
        for row in conn.execute(
            f"SELECT id, stl_out_path, display_name, accepted_at FROM packs WHERE id IN ({','.join('?' * len(rows))})",
            list(rows),
        )
    }
    found: list[Dated] = []
    for pack_id in sorted(rows, key=lambda i: (packs[i]["display_name"].casefold(), i)):
        pack = packs[pack_id]
        set_to = library_db.newest_dated_before(conn, pack_id, cutoff)
        if set_to is None:
            set_to = accepted_ns(pack["accepted_at"]) or int(time.time() * _NS)
        for row in sorted(rows[pack_id], key=lambda r: r["relative_path"]):
            found.append(
                Dated(
                    pack_id,
                    pack["display_name"],
                    row["relative_path"],
                    row["size_bytes"],
                    row["mtime_ns"],
                    Path(pack["stl_out_path"]),
                    set_to,
                )
            )
    return Listing(library.id, tuple(found))


@dataclass
class Corrected:
    """What setting the dates did, beside the step's renames
    (lost_extensions.Added carries it)."""

    #: `pack/path` of each file whose date was set back.
    files: list[str] = field(default_factory=list)
    folders: int = 0
    #: Of the files and folders, how many were given today's date: the
    #: share let only their owner choose one.
    today: int = 0
    #: Packs whose own folder was dated ahead: their `accepted_at` moved.
    packs_redated: int = 0

    def line(self) -> str:
        """*Set 1,985 files and 1 folder dated in the future: 76 to the
        newest date already in their pack, and 1,910 to today, since the
        share lets only their owner choose another date.*"""
        files, folders = len(self.files), self.folders
        what = []
        if files:
            what.append(f"{files:,} file{'' if files == 1 else 's'}")
        if folders:
            what.append(f"{folders:,} folder{'' if folders == 1 else 's'}")
        one = files + folders == 1
        its = "its" if one else "their"
        said = f"Set {' and '.join(what)} dated in the future"
        chosen = files + folders - self.today
        if not self.today:
            return f"{said} to the newest date already in {its} pack."
        if not chosen:
            return f"{said} to today: the share lets only {its} owner choose another date."
        return (
            f"{said}: {chosen:,} to the newest date already in their pack, and {self.today:,} to today, "
            "since the share lets only their owner choose another date."
        )


def correct(
    conn: sqlite3.Connection,
    listing: Listing,
    who: str,
    corrected: Corrected,
    kept: list[tuple[str, str]],
    access: access_problems.Tally,
    *,
    cancel: threading.Event | None = None,
    visited: Callable[[], None] | None = None,
    now: float | None = None,
) -> tuple[bool, dict[tuple[int, str], int]]:
    """Set each listed file's date to the one the page showed, a pack at a
    time, then the pack's folders dated ahead to the same. A file changed
    since the index read it, or gone, is kept as it is, with why in
    `kept`. Returns whether it reached the end - a Stop is honoured
    between packs - and each file's new date as the index now keeps it,
    by (pack, path): the step's renames that follow are held to it."""
    cutoff = cutoff_ns(now)
    retimed: dict[tuple[int, str], int] = {}
    for pack_id, pack_name, items in listing.by_pack:
        if is_cancelled(cancel):
            return False, retimed
        for item in items:
            stamp = _correct_file(conn, item, who, kept, access, corrected)
            if stamp is not None:
                retimed[(pack_id, item.relative_path)] = stamp
                corrected.files.append(f"{pack_name}/{item.relative_path}")
            if visited is not None:
                visited()
        folders, own = _correct_folders(items[0].pack_dir, items[0].set_to_ns, cutoff, access, corrected)
        corrected.folders += folders
        if own:
            # Only for the date the page said: a folder given today's date
            # keeps the moment reconcile adopted it at (see
            # reconcile._accepted_at_from_mtime), which is nearer the truth
            # than today.
            library_db.set_pack_accepted_at(conn, pack_id, items[0].set_to)
            corrected.packs_redated += 1
        if folders:
            logger.info("%s set %d folder(s) of %s dated in the future", who, folders, pack_name)
    return True, retimed


def set_date(path: Path, set_to_ns: int) -> bool:
    """`path`'s date set to `set_to_ns`, or - when the share lets only
    its owner choose a date - to now, which anyone may write may set
    (the share squashes the tool's user, and the files are another's).
    True when it was given now. Neither follows a link: the date is the
    link's, never that of a file it points at, which may be outside the
    library."""
    try:
        os.utime(path, ns=(set_to_ns, set_to_ns), follow_symlinks=False)
        return False
    except PermissionError as exc:
        if exc.errno != errno.EPERM:
            raise
    os.utime(path, None, follow_symlinks=False)
    return True


def _correct_file(
    conn: sqlite3.Connection,
    item: Dated,
    who: str,
    kept: list[tuple[str, str]],
    access: access_problems.Tally,
    corrected: Corrected,
) -> int | None:
    """One file looked at again, its date set and its row after: the date
    as the index keeps it now, or None when it was left as it is."""
    where = f"{item.pack}/{item.relative_path}"
    try:
        found = os.lstat(item.path)
    except OSError as exc:
        if access_problems.is_absent(exc):
            kept.append((where, "it is no longer there"))
        else:
            kept.append((where, access.add(item.path, exc, doing="read")))
        return None
    if not library_db.as_indexed(found, item.size_bytes, item.mtime_ns):
        kept.append((where, "it changed since the page was drawn"))
        return None
    dated = "after the year 2262" if item.later_than_kept else item.dated[:10]
    why = f"The file was dated in the future: {dated}."
    with change_list.making(change_list.DATED, change_list.FILE, item.path, why=why) as change:
        try:
            today = set_date(item.path, item.set_to_ns)
            now = os.lstat(item.path)
        except OSError as exc:
            refused = access.add(item.path, exc, doing="change the date of")
            kept.append((where, f"its date could not be changed: {refused}"))
            return None
        change.done()
    corrected.today += today
    library_db.set_indexed_mtime(
        conn, item.pack_id, item.relative_path, item.size_bytes, item.mtime_ns, now.st_mtime_ns
    )
    logger.info(
        "%s set the date of %s from %s to %s%s",
        who,
        item.path,
        item.dated,
        said(now.st_mtime_ns),
        ", today's: the share lets only its owner choose another" if today else "",
    )
    return library_db.stamp_of(now.st_size, now.st_mtime_ns)[1]


def _correct_folders(
    pack_dir: Path, set_to_ns: int, cutoff: int, access: access_problems.Tally, corrected: Corrected
) -> tuple[int, bool]:
    """Every folder of the pack dated ahead, its own included, set to
    `set_to_ns`, or today's date where the share lets only its owner
    choose one: how many, and whether its own was given `set_to_ns`."""
    count, own = 0, False
    for folder in (pack_dir, *_folders_below(pack_dir, access)):
        try:
            found = os.lstat(folder)
            if not stat.S_ISDIR(found.st_mode) or found.st_mtime_ns <= cutoff:
                continue
            today = set_date(folder, set_to_ns)
        except OSError as exc:
            if not access_problems.is_absent(exc):
                access.add(folder, exc, doing="change the date of")
            continue
        count += 1
        corrected.today += today
        own = own or (folder == pack_dir and not today)
    return count, own


def _folders_below(pack_dir: Path, access: access_problems.Tally) -> list[Path]:
    folders = []
    for parent, names, _files in os.walk(pack_dir, onerror=lambda exc: access.add(exc.filename, exc, doing="list")):
        folders.extend(Path(parent) / name for name in names)
    return folders


@dataclass(frozen=True)
class OnTheWayIn:
    """What a run's arrival had set back (`set_back_in_tree`,
    `set_back_joining`)."""

    files: int = 0
    folders: int = 0
    #: Of them, how many were given today's date: the share let only
    #: their owner choose one. Never any in `stl_tmp`, where the files
    #: are the tool's own.
    today: int = 0
    #: The date they were given, None when nothing was dated ahead.
    set_to_ns: int | None = None

    @property
    def empty(self) -> bool:
        return not (self.files or self.folders)

    def describe(self) -> str:
        """*76 files and 1 folder dated in the future set to
        2026-09-14T08:12:40+00:00*, the run's journal and log line."""
        what = []
        if self.files:
            what.append(f"{self.files:,} file{'' if self.files == 1 else 's'}")
        if self.folders:
            what.append(f"{self.folders:,} folder{'' if self.folders == 1 else 's'}")
        said_line = f"{' and '.join(what)} dated in the future set to {said(self.set_to_ns or 0)}"
        if self.today:
            said_line += (
                f", {self.today:,} of them to today's date: the share lets only their owner choose another"
            )
        return said_line


def set_back_in_tree(tree: Path, *, now: float | None = None) -> OnTheWayIn:
    """Every file and folder of a new pack's tree in `stl_tmp` dated in
    the future, its own folder too, set to the newest date of its other
    files, or to now when every file is ahead: the moment the pack comes
    in, which its `accepted_at` will say. Called the moment before the
    tree moves into the library, once its sidecars are in it."""
    files: list[Path] = []
    folders: list[Path] = [tree]
    for parent, names, filenames in os.walk(tree):
        folders.extend(Path(parent) / name for name in names)
        files.extend(Path(parent) / name for name in filenames)
    return _set_back(files, folders, None, None, now)


def set_back_joining(
    conn: sqlite3.Connection,
    pack_id: int,
    files: Iterable[Path],
    *,
    accepted_at: str | None = None,
    now: float | None = None,
) -> OnTheWayIn:
    """The `files` a run just copied into a pack that was there before,
    those dated in the future set to the newest date of the pack's other
    files, as the index keeps them, and of these: then the day the pack
    came into the library, then now. Called before the index reads them,
    which it then does with the date they have. Only files: the folders a
    copy makes are dated now."""
    cutoff = cutoff_ns(now)
    return _set_back(
        list(files), [], library_db.newest_dated_before(conn, pack_id, cutoff), accepted_ns(accepted_at), now
    )


def _set_back(
    files: list[Path],
    folders: list[Path],
    newest_ns: int | None,
    fallback_ns: int | None,
    now: float | None,
) -> OnTheWayIn:
    """The files and folders dated ahead set to the newest date of the
    regular files among `files` that are not, `newest_ns` counted in;
    `fallback_ns`, then now, when there is none. An entry that cannot be
    read or set is logged and left: the Extensions and dates step lists
    it later, which is a better outcome than a download failed for a
    date."""
    cutoff = cutoff_ns(now)
    ahead: list[Path] = []
    newest = newest_ns
    for path in files:
        try:
            found = os.lstat(path)
        except OSError as exc:
            logger.warning("could not read the date of %s: %s", path, access_problems.describe(path, exc))
            continue
        if not stat.S_ISREG(found.st_mode):
            continue
        if found.st_mtime_ns > cutoff:
            ahead.append(path)
        elif newest is None or found.st_mtime_ns > newest:
            newest = found.st_mtime_ns
    ahead_folders: list[Path] = []
    for folder in folders:
        try:
            found = os.lstat(folder)
        except OSError as exc:
            logger.warning("could not read the date of %s: %s", folder, access_problems.describe(folder, exc))
            continue
        if stat.S_ISDIR(found.st_mode) and found.st_mtime_ns > cutoff:
            ahead_folders.append(folder)
    if not ahead and not ahead_folders:
        return OnTheWayIn()
    if newest is None:
        newest = fallback_ns if fallback_ns is not None else int((time.time() if now is None else now) * _NS)
    counts = {"files": 0, "folders": 0}
    today = 0
    for kind, entries in (("files", ahead), ("folders", ahead_folders)):
        for path in entries:
            try:
                today += set_date(path, newest)
            except OSError as exc:
                logger.warning(
                    "could not set back the date of %s, dated in the future: %s",
                    path,
                    access_problems.describe(path, exc),
                )
                continue
            counts[kind] += 1
    return OnTheWayIn(counts["files"], counts["folders"], today, newest)
