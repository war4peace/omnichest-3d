"""Packs gone from the share: the packs a reading found absent, listed for
an admin, and forgotten when an admin confirms - never by themselves.

**What is listed.** A pack a reading marked gone (packs.missing_since,
reconcile's missing check) whose folder is still absent when the list is
drawn: one lstat each, and only absence counts - a folder the server may
not look at is not gone (access_problems), and is left off. A library that
is not there (library_folders.state) lists nothing: an unmounted share's
every folder lstats absent. Marked by a reading - the library's, or the
pack's own Read again (reconcile.read_pack_again) - and never by drawing a
page, because a pack moved by hand since the last reading is absent too,
and the next reading carries it to its new folder.

**Hidden from viewers while it is marked**
(library_db.visible_to_viewers_sql), and badged *folder gone* for an
admin. Opening its page looks for the folder, and takes the mark off when
it is there again (`found_again`).

**Never forgotten while a share holds a folder no pack has**. A pack put
back after the reading that marked it
- under another name, from a folder outside the libraries, into another
library - is still absent at its old path, and is still listed; the next
reading carries it all the same. Forgotten first, its folder would be read
as a new pack, without its tags, marks, cover and thumbnails. So while
anything is listed, every library a reading of them all walks
(library_folders.to_walk) is listed as that reading lists it, two levels
down (reconcile.walk_pack_dirs), and a pack folder no row names - what the
reading would adopt or carry - holds the forget until a reading has taken
it in. The pack itself is not looked for: that is the reading's search,
and the page sends the admin to it. The tool's own runs, renames and moves
write their rows as they go, and hold nothing; a folder a reading cannot
take in holds it, named, until it is put right. A forgotten library, or
one whose first reading waits for its review, is left out, as that reading
leaves it out: only its own import reads it.

**What is forgotten.** On confirmation, the packs the pop-up named, by
id: those still marked, in that library, looked at again - one whose
folder came back is kept - and forgotten the way a library is
(execution/forget_library.py), a short transaction at a time
(library_db.forget_next_of), the next step sized from the last. Rows
only: their folders are gone already, and nothing on the share is
touched. Each pack is written to the deletions log.

The tidy-up of a run a restart cut off (execution/cut_off_run.py) needs
no refusal here, unlike a library's forget: it treats an absent folder
as removed and deletes its row, so a pack that run half-made whose
folder is gone comes to the same end either way.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import access_problems, deletions, library_db, library_folders
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution.forget_library import FIRST_BUDGET, next_budget
from omnichest3d.execution.reconcile import walk_pack_dirs
from omnichest3d.library_db.common import _chunked

logger = logging.getLogger(__name__)

#: The job slot's action name: the import's slot, which the Libraries page
#: tells this forget from a library's and from an import by.
GONE_ACTION = "gone_packs_forgetting"


@dataclass
class GoneListing:
    """The packs gone from one library's share, as the share is now."""

    #: gone_packs' rows whose folders are absent, by category and name.
    packs: list[sqlite3.Row] = field(default_factory=list)
    #: Marked gone, and there again: the next reading unmarks them.
    came_back: int = 0
    #: Marked gone, and not looked at now: (name, why) each, not listed.
    unreadable: list[tuple[str, str]] = field(default_factory=list)
    #: Why nothing is listed: the library is not there.
    unavailable: str | None = None
    #: The pack folders no pack has, in every library a reading walks:
    #: (its library, the folder inside it) each. Looked for only while
    #: something is listed.
    unread: list[tuple[library_folders.LibraryFolder, str]] = field(default_factory=list)
    #: Why what is listed may not be forgotten now: `unread`, in a sentence.
    wait: str | None = None
    #: How long looking at the share took.
    seconds: float = 0.0

    @property
    def ids(self) -> list[int]:
        return [row["id"] for row in self.packs]

    @property
    def model_count(self) -> int:
        return sum(row["model_count"] for row in self.packs)

    @property
    def model_bytes(self) -> int:
        return sum(row["model_bytes"] for row in self.packs)

    @property
    def by_category(self) -> list[tuple[str, list[sqlite3.Row]]]:
        """(category, its packs) in the order listed; '' for none."""
        groups: dict[str, list[sqlite3.Row]] = {}
        for row in self.packs:
            groups.setdefault(row["category"] or "", []).append(row)
        return list(groups.items())


def found_again(conn: sqlite3.Connection, pack: sqlite3.Row) -> bool:
    """Whether the folder of `pack`, marked gone, is there now: one look
    at the share, and its mark taken off if so, as the next reading
    would. Viewers do not see a pack marked gone, so a folder put back
    should not wait for a reading of the whole library once an admin
    opens the pack. A folder that cannot be looked at keeps its mark."""
    try:
        there = stat.S_ISDIR(os.stat(pack["stl_out_path"]).st_mode)
    except OSError:
        return False
    if there:
        library_db.record_missing_packs(conn, (), (pack["id"],))
    return there


def gone_listing(
    conn: sqlite3.Connection,
    library: library_folders.LibraryFolder,
    *,
    category: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> GoneListing:
    """The packs of `library` a reading found gone whose folders are still
    absent - only `category`'s, when it is named - and, while there are
    any, the folders no pack has that hold their forget, in every library
    and not only this one's or this category's: a pack put back can be
    anywhere. Nothing is written: a pack whose folder came back is
    counted, and unmarked by the next reading."""
    started = clock()
    refusal = library_folders.away_refusal(conn, library, "nothing in it counts as missing")
    if refusal is not None:
        return GoneListing(unavailable=refusal, seconds=clock() - started)
    listing = GoneListing()
    for row in library_db.gone_packs(conn, library.id, category=category):
        try:
            os.lstat(row["stl_out_path"])
            listing.came_back += 1
        except OSError as exc:
            if access_problems.is_absent(exc):
                listing.packs.append(row)
            else:
                listing.unreadable.append((row["display_name"], access_problems.describe(row["stl_out_path"], exc)))
    if listing.packs:
        listing.unread = folders_no_pack_has(conn)
        listing.wait = _wait_for_a_reading(conn, listing.unread)
    listing.seconds = clock() - started
    return listing


def folders_no_pack_has(conn: sqlite3.Connection) -> list[tuple[library_folders.LibraryFolder, str]]:
    """The pack folders of every library a reading of them all walks -
    not set aside, not forgotten, not waiting for its review, and there -
    that no row names: what that reading would adopt, or carry a gone pack
    to. Each as (its library, the folder inside it), in the walk's order.
    A library whose root cannot be listed is left out: no reading walks
    it either."""
    known = library_db.pack_paths(conn)
    found: list[tuple[library_folders.LibraryFolder, str]] = []
    for library in library_folders.folders(conn):
        if library.set_aside_at or library.forgotten_at or library.in_review:
            continue
        if library_folders.state(conn, library).unavailable:
            continue
        try:
            pack_dirs, _skipped = walk_pack_dirs(library.path, access_problems.Tally())
        except OSError:
            continue
        found.extend(
            (library, Path(pack_dir).relative_to(library.path).as_posix())
            for pack_dir in pack_dirs
            if str(pack_dir) not in known
        )
    return found


#: How many of the folders no pack has the sentence names.
_NAMED = 3


def _wait_for_a_reading(
    conn: sqlite3.Connection, unread: list[tuple[library_folders.LibraryFolder, str]]
) -> str | None:
    """Why nothing listed may be forgotten while `unread` holds a folder,
    in a sentence that names it and the import that takes it in."""
    if not unread:
        return None
    libraries = list({library.id: library for library, _ in unread}.values())
    one_library = len(libraries) == 1
    named = ", ".join(
        folder if one_library else f"{folder} in “{library.label}”" for library, folder in unread[:_NAMED]
    )
    if len(unread) > _NAMED:
        named += f" and {len(unread) - _NAMED:,} more"
    imports = " and ".join(
        f"“{library.label}”" if library_db.latest_import(conn, library.id) is None else f"“{library.label}” again"
        for library in libraries
    )
    if len(unread) == 1:
        found = f"A folder no pack has yet is in “{libraries[0].label}”: {named}. It could be one of these packs"
    else:
        where = f"in “{libraries[0].label}”" if one_library else "on the shares"
        found = f"{len(unread):,} folders no pack has yet are {where}: {named}. Any of them could be one of these packs"
    return f"{found}, put back: import {imports} before forgetting them."


class GoneRefused(ValueError):
    """Packs that may not be forgotten now, with the sentence why."""


@dataclass
class GoneForgetResult:
    folder_id: int
    label: str
    #: The category the pop-up was for; None for every one.
    category: str | None = None
    #: The packs to forget: named by the pop-up, still gone.
    total: int = 0
    packs: int = 0
    models: int = 0
    files: int = 0
    #: Named by the pop-up, and kept: back on the share, or not looked at.
    kept: int = 0
    steps: int = 0
    longest_seconds: float = 0.0
    checkpoint_seconds: float = 0.0
    seconds: float = 0.0
    #: Packs still in the database when it stopped: 0 unless cut off.
    left: int = 0

    @property
    def where(self) -> str:
        library = f"“{self.label}”"
        return f"{self.category or 'no category'} in {library}" if self.category is not None else library

    def summary(self) -> str:
        if self.left:
            return (
                f"Forgetting the packs missing from {self.where} stopped after {self.packs:,} of {self.total:,}: "
                f"{self.left:,} {'is' if self.left == 1 else 'are'} still listed. Forget them again to finish."
            )
        lines = [
            f"Forgot {self.packs:,} pack{'' if self.packs == 1 else 's'} missing from {self.where}: "
            f"{self.models:,} model{'' if self.models == 1 else 's'} and {self.files:,} indexed "
            f"file{'' if self.files == 1 else 's'} are out of the database, with their marks, tags, covers "
            "and thumbnails. Their folders were already missing; nothing on the share was touched."
        ]
        if self.kept:
            lines.append(
                f"{self.kept:,} {'was' if self.kept == 1 else 'were'} kept: back on the share, or not to be "
                "looked at, since the list was drawn."
            )
        lines.append(
            f"{self.steps:,} transaction{'' if self.steps == 1 else 's'} in {self.seconds:.1f} s, "
            f"the longest {self.longest_seconds:.2f} s; checkpoints {self.checkpoint_seconds:.1f} s in all."
        )
        return "\n".join(lines)


def forget_gone_packs(
    config: Config,
    folder_id: int,
    pack_ids: Sequence[int],
    *,
    category: str | None = None,
    who: str = "",
    cancel: threading.Event | None = None,
    on_progress: Callable[[GoneForgetResult], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> GoneForgetResult:
    """Forget the packs `pack_ids` - the ones a pop-up named - of library
    `folder_id`: each still marked gone, in that library, and absent now,
    on the worker's own connection, since the pop-up was drawn a while
    ago. Refused with GoneRefused, before anything goes, when the library
    is not there or a share holds a folder no pack has. `who` is for the
    deletions log; `on_progress` is handed the result so far after every
    step."""
    started = clock()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise GoneRefused("There is no such library.")
        listing = gone_listing(conn, library, category=category)
        if listing.unavailable is not None:
            raise GoneRefused(listing.unavailable)
        if listing.wait is not None:
            raise GoneRefused(listing.wait)
        named = set(pack_ids)
        rows = {row["id"]: row for row in listing.packs if row["id"] in named}
        result = GoneForgetResult(folder_id, library.label, category, total=len(rows), kept=len(named) - len(rows))
        logger.info(
            "forgetting %d pack(s) missing from %s (%s), %d kept", result.total, result.where, library.path, result.kept
        )
        if on_progress is not None:
            on_progress(result)
        # This connection's own, closed below: forget_library's docstring.
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        remaining = list(rows)
        budget = FIRST_BUDGET
        while remaining and not is_cancelled(cancel):
            step = library_db.forget_next_of(conn, remaining, budget)
            if step is None:
                break
            result.steps += 1
            result.packs += step.packs
            result.models += step.models
            result.files += step.files
            result.longest_seconds = max(result.longest_seconds, step.seconds)
            if step.forgotten:
                done = set(step.forgotten)
                remaining = [pack_id for pack_id in remaining if pack_id not in done]
                for pack_id in step.forgotten:
                    row = rows[pack_id]
                    deletions.log.info(
                        "%s forgot the pack “%s” (pack %d, %s), missing from the share since %s: %d model(s)",
                        who or "an admin", row["display_name"], pack_id, row["stl_out_path"],
                        row["missing_since"], row["model_count"],
                    )
            budget = next_budget(budget, step)
            checkpoint_started = clock()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            result.checkpoint_seconds += clock() - checkpoint_started
            if on_progress is not None:
                on_progress(result)
        result.left = _still_there(conn, remaining)
        result.seconds = clock() - started
        logger.info(
            "%s %d pack(s) missing from %s: %d model(s), %d indexed file(s) in %d transaction(s), the longest %.3f s; "
            "checkpoints %.1f s; %.1f s in all%s",
            "stopped forgetting" if result.left else "forgot", result.packs, result.where, result.models,
            result.files, result.steps, result.longest_seconds, result.checkpoint_seconds, result.seconds,
            f"; {result.left} pack(s) left" if result.left else "",
        )
        return result
    finally:
        conn.close()


def _still_there(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> int:
    """How many of `pack_ids` still have a row."""
    return sum(
        conn.execute(
            f"SELECT COUNT(*) FROM packs WHERE id IN ({','.join('?' * len(chunk))})", tuple(chunk)
        ).fetchone()[0]
        for chunk in _chunked(list(pack_ids))
    )
