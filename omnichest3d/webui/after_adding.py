"""*What was changed* and *What waits for you*, on the tab of a library
just added. What was changed is the import's own list, counted; what waits
is worked out from the steps' records each time, so a line goes once its
step has been taken."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import archives_in_packs, duplicate_pairs, junk
from omnichest3d.execution.cleaning import steps_said
from omnichest3d.execution.library_import import REFUSED, StageState
from omnichest3d.new_libraries import CLEANUP_TITLES
from omnichest3d.webui import cleanup


@dataclass(frozen=True)
class Line:
    title: str
    said: str
    #: Where it is reviewed; "" for what has no page.
    review: str = ""


def _counted(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def changed(tallies: Iterable[library_db.Tally]) -> list[Line]:
    """A line a step that changed something."""
    return [Line(title, said) for title, said in steps_said(tallies)]


def refused(stages: Iterable[StageState]) -> dict[str, int]:
    """The steps the quarter rule stopped, with the percent of the library
    each would have deleted."""
    return {
        name.removeprefix(REFUSED): int(value)
        for stage in stages
        if stage.key == "cleanup"
        for name, value in stage.counts
        if name.startswith(REFUSED)
    }


def waiting(
    conn: sqlite3.Connection,
    config: Config,
    library: library_folders.LibraryFolder,
    states: Iterable[cleanup.StepState],
    stopped: dict[str, int],
) -> list[Line]:
    """What the admin is left with, in the steps' order."""
    lines: list[Line] = []
    at = config.config_path
    for state in states:
        key = state.step.key
        review = cleanup.wizard_url(library.id, key)
        if key in stopped and state.line:
            lines.append(
                Line(
                    CLEANUP_TITLES[key],
                    f"would have deleted {stopped[key]}% of the library, so nothing was deleted",
                    review,
                )
            )
        elif state.line and key != "pairs":
            lines.append(Line(state.step.title, state.line, review))
        if key == "archives":
            listing = archives_in_packs.listing(conn, library, archives_in_packs.load(at, library))
            locked = sum(1 for each in listing.kept if "password" in each.archive.why)
            if locked:
                lines.append(Line("Archives", f"{locked:,} need{'s' if locked == 1 else ''} a password", review))
        elif key == "junk":
            listing = junk.listing(conn, library, junk.load(at, library))
            if listing.looking:
                lines.append(
                    Line("Packs with no model", _counted(len(listing.looking), "pack", "packs"), review)
                )
        elif key == "pairs":
            listing = duplicate_pairs.listing(conn, library, duplicate_pairs.load(at, library))
            same = [p for p in listing.pairs if p.pair.kind is duplicate_pairs.Kind.SAME]
            shared = {
                side.pack_id
                for p in listing.pairs
                if p.pair.kind is not duplicate_pairs.Kind.SAME
                for side in (p.pair.first, p.pair.second)
            }
            if same and key not in stopped:
                lines.append(Line("Identical packs", _counted(len(same), "pair", "pairs"), review))
            if shared:
                lines.append(
                    Line(
                        "Packs that share models",
                        f"{len(shared):,} packs hold models that are also in other packs",
                        review,
                    )
                )
    coverage = library_db.content_index_coverage(conn, library.id)
    unread = coverage.packs - coverage.indexed_packs
    if unread:
        lines.append(Line("Could not be read", f"{_counted(unread, 'pack', 'packs')}. The log says why"))
    return lines
