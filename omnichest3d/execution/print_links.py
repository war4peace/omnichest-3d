"""Attaching a print job to the model it printed.

Links a print to its models (architecture.md, "Linking a print to its
models"). A job names the objects on its plate (`; printing object
VaseV914.stl id:0 copy 0`); this decides which pack
- and where possible which `models` row - each of those names is.

THE GOVERNING RULE IS THAT A WRONG LINK IS WORSE THAN NO LINK.
`stl_thumbnail.py` states it for renders and it applies here with a
number behind it: **`Base.stl` matches 1,272 packs** in one library,
`Top.stl` 60, `bow.stl` 38. Attaching a print to the wrong pack would be
confidently, invisibly wrong on a page a person trusts. So a name that
could be several things links to none of them and says which ones it
could be.

THREE ANSWERS, IN ORDER OF CONFIDENCE.

  1. **Containment.** The job file lives inside a pack folder, so that
     pack is the answer - no name matching needed and nothing to be
     wrong about. This is not the rare case: on a library of 1.2 million
     files 4,317 of 4,320 `.gcode` files sit inside a pack, and since
     the scan defaults to `stl_out` (config.print_archive_roots) that is
     exactly the population this rule serves.
  2. **A name that matches exactly one pack** in the whole library.
     226 of the 376 real object names do.
  3. **Everything else**, split into what a user can act on: `ambiguous`
     (several packs, and it says how many) and `unmatched` (nothing,
     which for 117 of those 376 names is the correct and permanent
     answer - they are parts the user drew in CAD).

An answer a PERSON gave - a row with a `confirmed_at`, whether they
picked a pack or said none of them - is never touched by any of the
three. A derived answer is recomputed on every pass, because the library
moves underneath it: a pack merged, renamed or newly arrived changes the
right answer, and the derivation is the only thing that knows.

WHY THIS IS RE-RUNNABLE ON ITS OWN. The scan runs it at the end, which
is what makes the button do the whole job - but the library changes
without the archive changing at all. A pack that arrives next week is
the answer to a question this pass already answered "unmatched", and
nothing about the job file will have moved to trigger a re-read.

WHY ONE SCAN OF `models` RATHER THAN A QUERY PER NAME. Measured against
the reference library: one pass over all 729,062 rows, filtered in
Python against the names actually wanted, is **0.6 s**. A query per name
would be 376 of them, each needing the trigram index and its
selectivity heuristics - more machinery, for a pass that is already fast
and is O(1) in the number of names rather than O(n).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import library_db
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config

logger = logging.getLogger(__name__)

#: How many candidate packs are worth naming in an `ambiguous` note
#: before the number is the only useful part of the answer.
_MAX_NAMED_CANDIDATES = 3


@dataclass
class LinkResult:
    considered: int = 0
    by_containment: int = 0
    by_name: int = 0
    ambiguous: int = 0
    unmatched: int = 0
    #: name -> how many packs hold it, for the ones a person has to
    #: settle. Kept so the summary can say WHICH names are the problem
    #: rather than only how many there are.
    ambiguous_names: dict[str, int] = field(default_factory=dict)

    @property
    def linked(self) -> int:
        return self.by_containment + self.by_name


def _basename(relative_path: str) -> str:
    """Lower-cased final component. Lower-cased because a slicer records
    the name the operating system gave it and a library records the name
    the vendor shipped, and `Frame.STL` beside `frame.stl` is the same
    file to everyone except a byte comparison."""
    return relative_path.rsplit("/", 1)[-1].lower()


def _packs_by_path(conn: sqlite3.Connection) -> dict[str, int]:
    """Every pack folder, so containment can be answered by walking a
    job's parents rather than by comparing every path to every pack."""
    return {row["stl_out_path"]: row["id"] for row in conn.execute("SELECT id, stl_out_path FROM packs")}


def _containing_pack(job_path: str, packs: dict[str, int]) -> int | None:
    """The pack whose folder holds this job, if any.

    Walks up the parents and takes the FIRST hit, which is the deepest
    pack - packs do not nest today, but a merged pack holds its members'
    folders as subfolders, and the deepest is the one that is still a
    pack row.
    """
    for parent in Path(job_path).parents:
        pack_id = packs.get(str(parent))
        if pack_id is not None:
            return pack_id
    return None


def _models_by_name(conn: sqlite3.Connection, wanted: set[str]) -> dict[str, list[sqlite3.Row]]:
    """One pass over `models`, keeping only the names some job asked
    about. See the module docstring for why this is a scan."""
    found: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute("SELECT id, pack_id, relative_path FROM models"):
        name = _basename(row["relative_path"])
        if name in wanted:
            found[name].append(row)
    return found


def _model_in_pack(candidates: list[sqlite3.Row], pack_id: int) -> int | None:
    """The one `models` row in this pack with that name, or None if the
    pack holds several of them.

    Several is ordinary - a pack can ship `body.stl` in `Presupported/`
    and again in `Unsupported/` - and picking one would be a guess. The
    pack link is still right, and it is the useful half.
    """
    in_pack = [row["id"] for row in candidates if row["pack_id"] == pack_id]
    return in_pack[0] if len(in_pack) == 1 else None


def link_print_job_objects(
    config: Config,
    *,
    cancel: threading.Event | None = None,
) -> LinkResult:
    """Decide what every relinkable plate object is, and record it.

    Safe to run at any time and safe to run twice: it reads the library
    as it is now and rewrites only the derived links, so a second pass
    over an unchanged library writes the same answers.

    **No live progress, unlike every other library-wide pass here**, and
    that is a judgement rather than an omission: the whole thing is one
    0.6 s scan of `models` plus an update per object, against the 20 s
    of file reading the scan that calls it spends. A progress panel for
    it would flicker once and say nothing, and the numbers that matter
    are in the summary. It still takes `cancel`, because a pass that
    cannot be stopped is a pass that can hold a button hostage.
    """
    result = LinkResult()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        pending = library_db.list_relinkable_print_job_objects(conn)
        result.considered = len(pending)

        if not pending:
            return result

        packs = _packs_by_path(conn)
        by_name = _models_by_name(conn, {_basename(row["name"]) for row in pending})

        for index, row in enumerate(pending):
            if is_cancelled(cancel):
                logger.info(
                    "print-job linking stopped on request after %d of %d object(s)",
                    index,
                    result.considered,
                )
                break
            _link_one(conn, row, packs, by_name, result)
    finally:
        conn.close()
    return result


def _link_one(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    packs: dict[str, int],
    by_name: dict[str, list[sqlite3.Row]],
    result: LinkResult,
) -> None:
    name = row["name"]
    candidates = by_name.get(_basename(name), [])
    pack_id = _containing_pack(row["path"], packs)
    if pack_id is not None:
        state = library_db.UNIQUE_LINK
        result.by_containment += 1
    else:
        pack_ids = {candidate["pack_id"] for candidate in candidates}
        if len(pack_ids) == 1:
            pack_id, state = pack_ids.pop(), library_db.UNIQUE_LINK
            result.by_name += 1
        elif pack_ids:
            state = "ambiguous"
            result.ambiguous += 1
            result.ambiguous_names[name] = len(pack_ids)
        else:
            state = library_db.UNMATCHED_LINK
            result.unmatched += 1

    library_db.set_print_job_object_link(
        conn,
        row["id"],
        model_id=_model_in_pack(candidates, pack_id) if pack_id is not None else None,
        pack_id=pack_id,
        link_state=state,
    )


def describe_result(result: LinkResult) -> list[str]:
    """The linking summary, as lines - shared by the CLI and the WebUI
    so the two cannot describe the same pass differently."""
    if not result.considered:
        return ["Nothing new to link."]
    object_word = "object" if result.considered == 1 else "objects"
    lines = [
        f"Linked {result.linked} of {result.considered} plate {object_word} "
        f"({result.by_containment} by the pack they sit in, {result.by_name} by name)."
    ]
    if result.ambiguous:
        named = sorted(result.ambiguous_names.items(), key=lambda item: -item[1])
        worst = ", ".join(f"{name} ({count} packs)" for name, count in named[:_MAX_NAMED_CANDIDATES])
        more = len(named) - _MAX_NAMED_CANDIDATES
        lines.append(
            f"{result.ambiguous} could be several packs and were left for an admin: "
            f"{worst}{f', and {more} more' if more > 0 else ''}."
        )
    if result.unmatched:
        lines.append(
            f"{result.unmatched} match nothing in the library, which is often the right "
            "answer - a job can print something you never filed."
        )
    return lines
