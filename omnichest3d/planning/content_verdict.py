"""A download compared with the library by content (architecture.md
"Content signatures").

**What is compared.** Every file the download holds (planning/
unit_contents.py: an archive's header, or the files themselves) is looked
up in the content index (execution/content_index.py) by its size and
CRC32. Size alone would be worthless - 66% of the reference library's
models share their exact size with another - and the pair is what every
zip, 7z and RAR header already records. Paths play no part in whether a
file is found: the same files re-zipped, repacked as a 7z, or laid out
differently are the same files.

**Which pack.** The download is compared with the pack that holds most of
its model files, then most of its files, and with every pack that has its
name: the one at its destination, and any in other categories. Three
verdicts:

- CONTAINED: every file of it is in that one pack - the same download
  again, or a pack that has more;
- OVERLAP: that pack holds at least one of its MODEL files and not all of
  it. A new picture or document beside models the pack already has is an
  overlap too, and the operator chooses;
- NOTHING_IN_COMMON: no pack holds any of its model files. Pictures and
  documents alone never make an overlap - a vendor's `logo.jpeg` may be in
  a quarter of a library's packs, and its `readme.txt` too, so they would
  make every new release from that vendor ask a question.

**Filler is evidence of nothing**. Bytes the library already holds in
FILLER_PACKS or more packs are not the content of any one of them. Every
such model is one of two things: a distributor's padding, the same few
STLs dropped into every folder of every release under made-up names (one
406,284-byte STL is in 9 unrelated packs under 11 names - `Base`, `rio`,
`Mira`, `Board`, `Pop`...), or a vendor's stock bases, shipped again with
each monthly release. A real overlap is in two packs. So filler never
chooses the pack and never makes an overlap - it still counts towards
CONTAINED, which needs every file wherever it is, so a download the
library already holds is still recognised.

**Where a file would land**, for counting a changed one (the same path,
different bytes): an archive's wrapper folders are stripped the way
execution/compaction.py strips them from the extracted tree, and the rest
is lined up with the pack by the files the two have in common - if
`STL/body.stl` in the download is `Hornboy/STL/body.stl` in the pack, a
new `STL/arm.stl` lands at `Hornboy/STL/arm.stl`. A picture beside an
archive lands at the pack's root under the pack's name, as the run puts it
there.

**Nothing here decides anything irreversible.** A CRC32 match is likely,
not proven; a run confirms a CONTAINED download file by file by SHA-256
before it deletes it.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems
from omnichest3d.constants import MODEL_EXTS
from omnichest3d.discovery.models import IntakeUnit
from omnichest3d.execution import content_index
from omnichest3d.planning.unit_contents import unit_contents
from omnichest3d.report.models import ContentMatch, ContentVerdict, DestinationPlan, PackComparison

logger = logging.getLogger(__name__)

#: How many packs must already hold a file's bytes for it to be filler
#: rather than content. Measured on one library: of 17,307 distinct model
#: contents, 215 are in exactly two packs - 208 of them in three genuine
#: pairs of releases - and all 21 in three or more are distributor padding
#: or a vendor's stock bases.
FILLER_PACKS = 3


@dataclass(frozen=True)
class _Incoming:
    #: Where it would land in a pack. For a picture beside an archive,
    #: only its suffix - it lands under the pack's own name.
    path: str
    size: int
    crc32: int
    model: bool
    sidecar: bool = False


def is_model_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower().lstrip(".") in MODEL_EXTS


def strip_wrappers(paths: list[str]) -> list[str]:
    """The paths an extracted tree ends up with once compaction has removed
    the folders it wraps everything in: while every file sits under one and
    the same top folder, that folder goes (execution/compaction.py stops at
    the first level that holds a file or two folders)."""
    parts = [p.split("/") for p in paths]
    while parts and all(len(p) > 1 for p in parts) and len({p[0] for p in parts}) == 1:
        parts = [p[1:] for p in parts]
    return ["/".join(p) for p in parts]


def _common_suffix(a: list[str], b: list[str]) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    return n


def learn_offset(pairs: list[tuple[str, list[str]]]) -> tuple[str, str] | None:
    """How the download's layout maps onto the pack's, learned from the
    files the two share: (download prefix, pack prefix), the one most of
    those files agree on. None when no shared file keeps its name.

    `pairs` is (download path, the pack's paths holding the same bytes)."""
    votes: Counter[tuple[str, str]] = Counter()
    for incoming, held_at in pairs:
        a = incoming.split("/")
        best = max((p.split("/") for p in held_at), key=lambda b: _common_suffix(a, b))
        n = _common_suffix(a, best)
        if n == 0:
            continue  # the same bytes under another name says nothing about layout
        votes["/".join(a[: len(a) - n]), "/".join(best[: len(best) - n])] += 1
    if not votes:
        return None
    return min(votes, key=lambda k: (-votes[k], k))


def land(path: str, offset: tuple[str, str] | None) -> str:
    """Where a download's file lands in the pack, by `offset`."""
    if offset is None:
        return path
    source, target = offset
    if source:
        if not path.startswith(source + "/"):
            return path
        path = path[len(source) + 1 :]
    return f"{target}/{path}" if target else path


def _category(row: sqlite3.Row) -> str:
    return row["category"] or Path(row["stl_out_path"]).parent.name


def _compare(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    files: list[_Incoming],
    holders: list[dict[int, list[str]]],
    filler: list[bool],
) -> PackComparison:
    pack_id = row["id"]
    pack_name = Path(row["stl_out_path"]).name
    present = [i for i, held in enumerate(holders) if pack_id in held]
    # Filler says nothing about layout either: it sits in every folder,
    # under whatever name the distributor gave it this time.
    offset = learn_offset(
        [(files[i].path, holders[i][pack_id]) for i in present if not files[i].sidecar and not filler[i]]
    )
    paths = {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}
    only = changed = 0
    for i, f in enumerate(files):
        if pack_id in holders[i]:
            continue
        landing = f"{pack_name}{f.path}" if f.sidecar else land(f.path, offset)
        if landing in paths:
            changed += 1
        else:
            only += 1
    shared = [i for i in present if files[i].model and not filler[i]]
    return PackComparison(
        pack_id=pack_id,
        name=row["display_name"],
        stl_out_path=row["stl_out_path"],
        category=_category(row),
        accepted_at=row["accepted_at"] or "",
        present=len(present),
        present_models=len(shared),
        only_in_download=only,
        changed=changed,
        files_in_pack=len(paths),
        filler_models=sum(1 for i in present if filler[i] and files[i].model),
        shared_models=_names(files[i] for i in shared),
    )


_PACK_COLUMNS = "id, display_name, stl_out_path, category, accepted_at, files_indexed_at"


def _named_packs(conn: sqlite3.Connection, destination: DestinationPlan) -> list[sqlite3.Row]:
    """Every pack with this folder name, the one at the destination
    first. By the folder name, which is what `display_name` is defined to
    be (library_db.record_accepted_unit)."""
    rows = conn.execute(
        f"SELECT {_PACK_COLUMNS} FROM packs WHERE display_name = ? OR stl_out_path = ? ORDER BY id",
        (destination.stl_tmp_folder_name, str(destination.stl_out_path)),
    ).fetchall()
    return sorted(rows, key=lambda r: r["stl_out_path"] != str(destination.stl_out_path))


def _index_on_the_spot(conn: sqlite3.Connection, rows: list[sqlite3.Row], tally: access_problems.Tally) -> None:
    """A pack with this download's name, or the one it was made from, that
    no pass has read yet (one adopted after the library was imported) is
    read now: one pack, so bounded, and without it that pack could only
    ever look like it had nothing in common."""
    for row in rows:
        if row["files_indexed_at"] is not None:
            continue
        pack_dir = Path(row["stl_out_path"])
        if not pack_dir.is_dir():
            continue
        result = content_index.index_pack(conn, row["id"], pack_dir, tally=tally)
        logger.info(
            "indexed %s for the pre-check: %d file(s), %d byte(s) read",
            row["display_name"],
            result.hashed,
            result.bytes_read,
        )


def judge(
    unit: IntakeUnit,
    destination: DestinationPlan,
    conn: sqlite3.Connection,
    *,
    also_index: tuple[int, ...] = (),
    tally: access_problems.Tally | None = None,
) -> ContentVerdict | None:
    """Compare `unit` with the library. None when what it holds cannot be
    known (unit_contents says which downloads those are).

    `also_index` names packs to read first if no pass has - the one this
    download's archive was made from, when its bytes say so."""
    tally = tally if tally is not None else access_problems.Tally()
    named_rows = _named_packs(conn, destination)
    extra = [
        row
        for pack_id in also_index
        if (row := conn.execute(f"SELECT {_PACK_COLUMNS} FROM packs WHERE id = ?", (pack_id,)).fetchone())
    ]
    _index_on_the_spot(conn, [*named_rows, *extra], tally)

    contents = unit_contents(unit, conn, tally=tally)
    if contents is None:
        return None

    landed = strip_wrappers([e.relative_path for e in contents.entries])
    files: list[_Incoming] = []
    unknown = empty = 0
    for entry, path in zip(contents.entries, landed, strict=True):
        if entry.size_bytes == 0:
            empty += 1
        elif entry.crc32 is None:
            unknown += 1
        else:
            files.append(_Incoming(path, entry.size_bytes, entry.crc32, is_model_path(path)))
    for sidecar in contents.sidecars:
        if sidecar.size_bytes == 0:
            empty += 1
        elif sidecar.crc32 is None:
            unknown += 1
        else:
            suffix = PurePosixPath(sidecar.relative_path).suffix
            files.append(_Incoming(suffix, sidecar.size_bytes, sidecar.crc32, model=False, sidecar=True))

    lookups: dict[tuple[int, int], dict[int, list[str]]] = {}
    holders: list[dict[int, list[str]]] = []
    for f in files:
        key = (f.size, f.crc32)
        if key not in lookups:
            held: dict[int, list[str]] = {}
            for pack_id, relative_path in conn.execute(
                "SELECT pack_id, relative_path FROM pack_files WHERE size_bytes = ? AND crc32 = ?", key
            ):
                held.setdefault(pack_id, []).append(relative_path)
            lookups[key] = held
        holders.append(lookups[key])
    filler = [len(held) >= FILLER_PACKS for held in holders]

    # What the download shares with each pack: its content first, and the
    # filler only after it, so filler can never outvote content - but a
    # download that is ALL filler (or a pack the library holds three
    # times) still finds the pack that holds every file of it.
    tally_by_pack: dict[int, list[int]] = {}
    for f, held, padding in zip(files, holders, filler, strict=True):
        for pack_id in held:
            counts = tally_by_pack.setdefault(pack_id, [0, 0, 0, 0])
            if not padding:
                counts[0] += f.model
                counts[1] += 1
            counts[2] += f.model
            counts[3] += 1

    named_ids = {row["id"] for row in named_rows}
    at_destination = next(
        (row["id"] for row in named_rows if row["stl_out_path"] == str(destination.stl_out_path)), None
    )
    pack = None
    if tally_by_pack:
        # Most model files, then most files - content before filler; on a
        # tie the pack with this name wins, the one at its destination
        # first, then the oldest.
        best_id = max(
            tally_by_pack,
            key=lambda pid: (*tally_by_pack[pid], pid == at_destination, pid in named_ids, -pid),
        )
        best_row = conn.execute(f"SELECT {_PACK_COLUMNS} FROM packs WHERE id = ?", (best_id,)).fetchone()
        pack = _compare(conn, best_row, files, holders, filler)

    named = tuple(
        _compare(conn, row, files, holders, filler)
        for row in named_rows
        if pack is None or row["id"] != pack.pack_id
    )

    compared = len(files)
    if pack is not None and pack.present == compared and compared > 0 and unknown == 0:
        verdict = ContentMatch.CONTAINED
    elif pack is not None and pack.present_models > 0:
        verdict = ContentMatch.OVERLAP
    else:
        verdict = ContentMatch.NOTHING_IN_COMMON
    padding_models = [f for f, padding in zip(files, filler, strict=True) if padding and f.model]
    return ContentVerdict(
        verdict=verdict,
        compared=compared,
        models=sum(1 for f in files if f.model),
        compared_bytes=sum(f.size for f in files),
        unknown=unknown,
        empty=empty,
        pack=pack,
        named=named,
        filler_models=len(padding_models),
        filler_names=_names(padding_models),
    )


def _names(files) -> tuple[str, ...]:
    """Each file name once, alphabetically."""
    return tuple(sorted({PurePosixPath(f.path).name for f in files}, key=str.lower))


# --- what the pre-check says -----------------------------------------------------


def _count(n: int, one: str) -> str:
    return f"{n:,} {one}" if n == 1 else f"{n:,} {one}s"


def added_on(accepted_at: str | None) -> str:
    """`, added,` for a pack whose date is recorded."""
    return f", added on {accepted_at[:10]}," if accepted_at else ""


#: How many file names a note lists before it says how many more there
#: are: enough to recognise filler (`Pop.stl, Sana.stl, Volt.stl`) or a
#: real share at a glance, without the note becoming the file list.
_NAMES_SHOWN = 4


def _listed(names: tuple[str, ...]) -> str:
    shown = ", ".join(names[:_NAMES_SHOWN])
    more = len(names) - _NAMES_SHOWN
    return f"{shown} +{more} more" if more > 0 else shown


def _what_it_holds(pack: PackComparison, verdict: ContentVerdict) -> str:
    """What one pack holds of the download, in the terms the verdict is
    decided in: counts, and the names of the model files it shares, so the
    operator can tell a real share from filler the rule has not caught
    yet."""
    if pack.present == 0:
        return "none of the files of this download"
    if pack.present_models == 0:
        # No model file of it, so only what it does share: the identical
        # pictures or documents.
        held = []
        pictures = pack.present - pack.filler_models
        if pictures:
            held.append(f"{_count(pictures, 'identical picture')} or {'document' if pictures == 1 else 'documents'}")
        if pack.filler_models:
            held.append(f"{_count(pack.filler_models, 'model')} that many packs have")
        return " and ".join(held)
    return (
        f"{pack.present} of the {_count(verdict.compared, 'file')} of this download, "
        f"{_count(pack.present_models, 'model')} among them: {_listed(pack.shared_models)}"
    )


def pack_place(pack: PackComparison) -> str:
    """Where a pack is in its library: `<category>/<name>`."""
    return f"{pack.category}/{pack.name}"


def overlap_share(verdict: ContentVerdict) -> str:
    """How much of an overlapping download its pack holds, up to the
    pack's place: `5 of 163 pack files exist in`. The one figure the
    admin judges an overlap by - a few files is a pack of its own, most
    of them a copy, about half a pack to go and look at."""
    exist = "exists" if verdict.pack.present == 1 else "exist"
    return f"{verdict.pack.present} of {verdict.compared} pack files {exist} in"


def overlap_note(verdict: ContentVerdict) -> str:
    """The note an overlap is said by: `5 of 163 pack files exist in
    Vehicles/Airplane - Eastwind Cobra jet.` Neither the files under the
    same name with different bytes nor the shared models' names: asked,
    the count is what decides."""
    return f"{overlap_share(verdict)} {pack_place(verdict.pack)}."


def describe(verdict: ContentVerdict, destination: DestinationPlan) -> list[str]:
    """The notes a pre-check writes for a verdict: what was measured, and
    never more. "A DIFFERENT pack" is not a thing this can say - two packs
    that share no model file under one name are exactly that and nothing
    else, which is what the note on the Hornboy clash now reads."""
    notes: list[str] = []
    here = str(destination.stl_out_path)
    pack = verdict.pack
    if verdict.verdict is ContentMatch.CONTAINED:
        more = pack.files_in_pack - pack.present
        besides = f", which has {_count(more, 'more file')}" if more > 0 else ""
        held = (
            "The one file of this download is"
            if verdict.compared == 1
            else f"All {verdict.compared} files of this download are"
        )
        notes.append(f"{held} in the pack “{pack.name}” in {pack.category}{besides}.")
    elif verdict.verdict is ContentMatch.OVERLAP:
        # The pack at its own name too: the row is an overlap until the
        # admin chooses, and the place says the name.
        notes.append(overlap_note(verdict))
    elif pack is not None and pack.stl_out_path == here:
        notes.append(_name_taken(pack, verdict))
    elif pack is not None:
        notes.append(f"The pack “{pack.name}” in {pack.category} has {_what_it_holds(pack, verdict)}.")
    # Nothing at all in common is not said: it is what a new pack is.

    for other in verdict.named:
        if other.stl_out_path == here:
            notes.append(_name_taken(other, verdict))
        else:
            # Allowed, and said: a pack of this name in another category
            # is a neighbour, not a clash.
            notes.append(
                f"{other.category} also has a pack called “{other.name}”, which has "
                f"{_what_it_holds(other, verdict)}."
            )
    if verdict.filler_models:
        n = verdict.filler_models
        notes.append(
            f"{_count(n, 'model')} not counted, because {FILLER_PACKS} or more packs already have "
            f"{'this file' if n == 1 else 'these files'}: {_listed(verdict.filler_names)}."
        )
    if verdict.empty:
        notes.append(f"{_count(verdict.empty, 'empty file')} not compared.")
    if verdict.unknown:
        notes.append(
            f"{_count(verdict.unknown, 'file')} could not be read, so this download does not count as "
            "already in the library."
        )
    return notes


def _name_taken(pack: PackComparison, verdict: ContentVerdict) -> str:
    return f"The pack “{pack.name}”{added_on(pack.accepted_at)} has {_what_it_holds(pack, verdict)}."
