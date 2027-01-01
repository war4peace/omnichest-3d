"""What a library holds, counted for its statistics page
(webui/library_statistics.py draws it), and what it held as each month
ended.

Two counts, from two tables. `file_totals` reads the content index, which
has a row for every file of a pack; `model_totals` reads the models. They
can differ: a file saved to the share between an import's two stages is in
the index and is no model until the next reading. So *Library size*
counts by the first, and *Model types* and *Model sizes* by the second.
The packs are counted from their own rows, each with the size the index
gave it (`pack_size_sql`): a pack not indexed yet is counted, and its size
is not known. The repeated files are counted from the index, by what is in
them (`repeated_files`).

**Growth is the difference between two totals** (schema 87,
`library_totals`), for the tool keeps no date of a file's arriving or
leaving. `save_totals` writes what the library holds under this month,
over what it wrote there the day before; webui/library_totals.py calls
it once a day. The first time, it also writes it under the month before,
as what every later change counts from.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from heapq import nsmallest
from itertools import groupby
from operator import itemgetter

from omnichest3d import content_kinds
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.library_db.common import _now_iso, pack_size_sql
from omnichest3d.library_db.pack_moves import not_in_line_sql
from omnichest3d.library_db.search import HAS_TECHNOLOGY_SQL

logger = logging.getLogger(__name__)

#: The kinds a library's files are counted as.
MODELS, IMAGES, PRINT_FILES, OTHER_FILES = "models", "images", "print_files", "other_files"
FILE_KINDS = (MODELS, IMAGES, PRINT_FILES, OTHER_FILES)

_KIND_OF_TYPE = {
    content_kinds.MODEL: MODELS,
    content_kinds.IMAGE: IMAGES,
    content_kinds.PRINT_FILE: PRINT_FILES,
}

#: Where one group of model sizes ends and the next begins: 1, 10 and 100
#: MB, in the 1,000s the page writes its sizes in (report/render.py's
#: format_size_rounded).
MODEL_SIZE_LIMITS = (10**6, 10**7, 10**8)

#: The same for packs: 100 MB, 1, 10 and 100 GB.
PACK_SIZE_LIMITS = (10**8, 10**9, 10**10, 10**11)


@dataclass(frozen=True)
class Total:
    """How many, and the space they take."""

    count: int = 0
    size: int = 0

    def __add__(self, other: Total) -> Total:
        return Total(self.count + other.count, self.size + other.size)


@dataclass(frozen=True)
class ModelTotals:
    #: By extension, in lower case.
    by_ext: dict[str, Total]
    #: One for each group of MODEL_SIZE_LIMITS, the last of those over it.
    by_size: tuple[Total, ...]
    #: The size half of the models do not exceed; None without a model.
    middle_size: int | None

    @property
    def all(self) -> Total:
        return sum(self.by_ext.values(), Total())


@dataclass(frozen=True)
class PackTotals:
    """A library's packs. Each total is of the packs, and of the space of
    those whose size is known."""

    all: Total
    #: How many of them have a known size.
    sized: int
    #: Those, one total for each group of PACK_SIZE_LIMITS.
    by_size: tuple[Total, ...]
    #: By the category's folder, `_UNSORTED` with them.
    by_category: dict[str, Total]
    #: Those with a print technology (search.py's HAS_TECHNOLOGY_SQL), and
    #: those with a tag.
    with_technology: Total
    with_tags: Total


@dataclass(frozen=True)
class LargePack:
    id: int
    name: str
    files: int
    size: int


@dataclass(frozen=True)
class SharedPack:
    """A pack with files another pack of the library holds too."""

    id: int
    name: str
    #: Those files, and all of the pack's.
    shared: Total
    whole: Total


@dataclass(frozen=True)
class RepeatedFile:
    """A file the library holds more than once, as the first of its packs
    holds it."""

    name: str
    pack_id: int
    pack: str
    #: How many packs hold it, that one with them.
    packs: int
    #: The others, without the one named.
    copies: Total


@dataclass(frozen=True)
class RepeatedFiles:
    """A library's copies: of each content it holds more than once, every
    file but one."""

    #: The space of all the library's files, copies or not.
    library_size: int
    #: In a pack that holds the same file already, and in one that had
    #: none of it.
    in_same_pack: Total
    in_another_pack: Total
    #: Each of FILE_KINDS.
    by_kind: dict[str, Total]
    #: The packs with the most files in other packs too, and those whose
    #: such files take the most space; a pack that is both once.
    packs: list[SharedPack]
    #: The files with the most copies, and those whose copies take the most
    #: space, in the same way.
    files: list[RepeatedFile]

    @property
    def all(self) -> Total:
        return self.in_same_pack + self.in_another_pack


def kind_of_ext(ext: str) -> str:
    """The one of FILE_KINDS a file with this extension is counted as."""
    return _KIND_OF_TYPE.get(content_kinds.type_of_ext(ext), OTHER_FILES)


def file_totals(conn: sqlite3.Connection, folder_id: int) -> dict[str, Total]:
    """Every file the index holds in the library's packs, by kind: each of
    FILE_KINDS, in that order.

    The extension is taken here and not in SQL, so that it is read as the
    rest of the tool reads it (content_kinds.counted_ext), and asked of each
    extension once: 0.9 s for a library of 913,475 files."""
    by_ext: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    ext_of = content_kinds.counted_ext
    for relative_path, size in conn.execute(
        "SELECT f.relative_path, f.size_bytes FROM pack_files f JOIN packs p ON p.id = f.pack_id "
        "WHERE p.folder_id = ?",
        (folder_id,),
    ):
        total = by_ext[ext_of(relative_path.rsplit("/", 1)[-1])]
        total[0] += 1
        total[1] += size
    totals = dict.fromkeys(FILE_KINDS, Total())
    for ext, (count, size) in by_ext.items():
        totals[kind_of_ext(ext)] += Total(count, size)
    return totals


def model_totals(conn: sqlite3.Connection, folder_id: int) -> ModelTotals:
    """The library's models, by type and by size."""
    by_ext: dict[str, Total] = defaultdict(Total)
    by_size = [Total()] * (len(MODEL_SIZE_LIMITS) + 1)
    for ext, group, count, size in conn.execute(
        "SELECT m.ext, (m.size_bytes > ?) + (m.size_bytes > ?) + (m.size_bytes > ?) AS size_group, "
        "COUNT(*), SUM(m.size_bytes) FROM models m JOIN packs p ON p.id = m.pack_id "
        "WHERE p.folder_id = ? GROUP BY m.ext, size_group",
        (*MODEL_SIZE_LIMITS, folder_id),
    ):
        by_ext[ext.lower()] += Total(count, size)
        by_size[group] += Total(count, size)
    return ModelTotals(dict(by_ext), tuple(by_size), _middle_size(conn, folder_id, by_size))


def _middle_size(conn: sqlite3.Connection, folder_id: int, by_size: list[Total]) -> int | None:
    """The size half of the models do not exceed. It is in one of the
    groups already counted, so only that group's sizes are sorted, a third
    of the time all of them take."""
    models = sum(total.count for total in by_size)
    if not models:
        return None
    before, group = (models - 1) // 2, 0
    while before >= by_size[group].count:
        before -= by_size[group].count
        group += 1
    conditions, limits = "", []
    if group > 0:
        conditions += " AND m.size_bytes > ?"
        limits.append(MODEL_SIZE_LIMITS[group - 1])
    if group < len(MODEL_SIZE_LIMITS):
        conditions += " AND m.size_bytes <= ?"
        limits.append(MODEL_SIZE_LIMITS[group])
    return conn.execute(
        f"SELECT m.size_bytes FROM models m JOIN packs p ON p.id = m.pack_id WHERE p.folder_id = ?{conditions} "
        "ORDER BY m.size_bytes LIMIT 1 OFFSET ?",
        (folder_id, *limits, before),
    ).fetchone()[0]


@dataclass(frozen=True)
class CategoryHeld:
    """What one library holds in one category: its packs, and the files
    and the space of those that are indexed. `key` is the name as every
    library's count of the category shares it, in any case."""

    folder_id: int | None
    key: str
    category: str
    packs: int
    unindexed: int
    files: int
    size: int


def held_by_category(conn: sqlite3.Connection) -> list[CategoryHeld]:
    """Every library's packs by category, for the Categories page. As in
    pack_totals, two folders whose names differ only in case are one
    category, and a pack half read counts as a pack alone: its number of
    files only looks right. A pack on its way to another library is in no
    number, as it is in no list that a number opens."""
    size = pack_size_sql()
    not_in_line = not_in_line_sql(conn)
    where = f"WHERE {not_in_line} " if not_in_line else ""
    return [
        CategoryHeld(*row)
        for row in conn.execute(
            # LOWER and NOCASE change the same letters, A to Z.
            f"SELECT p.folder_id, LOWER(COALESCE(NULLIF(p.category, ''), ?1)) AS key, "
            f"MIN(COALESCE(NULLIF(p.category, ''), ?1)), COUNT(*), SUM({size} IS NULL), "
            f"COALESCE(SUM(CASE WHEN {size} IS NOT NULL THEN f.files END), 0), COALESCE(SUM({size}), 0) "
            "FROM packs p LEFT JOIN (SELECT pack_id, COUNT(*) AS files FROM pack_files GROUP BY pack_id) f "
            f"ON f.pack_id = p.id {where}GROUP BY p.folder_id, key",
            (UNSORTED_CATEGORY_NAME,),
        )
    ]


def pack_totals(conn: sqlite3.Connection, folder_id: int) -> PackTotals:
    """The library's packs, by size and by category, and how many of them
    have a print technology and a tag.

    Two folders whose names differ only in case are one category, as they
    are to `in:`, so a category's number is the number of packs its link
    opens."""
    size = pack_size_sql()
    by_size = [Total()] * (len(PACK_SIZE_LIMITS) + 1)
    over = " + ".join(f"({size} > ?)" for _ in PACK_SIZE_LIMITS)
    for group, count, taken in conn.execute(
        f"SELECT {over} AS size_group, COUNT(*), SUM({size}) FROM packs p "
        f"WHERE p.folder_id = ? AND {size} IS NOT NULL GROUP BY size_group",
        (*PACK_SIZE_LIMITS, folder_id),
    ):
        by_size[group] = Total(count, taken)
    by_category = {
        category: Total(count, taken)
        for category, count, taken in conn.execute(
            f"SELECT MIN(COALESCE(p.category, ?1)), COUNT(*), COALESCE(SUM({size}), 0) FROM packs p "
            "WHERE p.folder_id = ?2 GROUP BY COALESCE(p.category, ?1) COLLATE NOCASE",
            (UNSORTED_CATEGORY_NAME, folder_id),
        )
    }

    def having(what: str) -> Total:
        return Total(
            *conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM({size}), 0) FROM packs p WHERE p.folder_id = ? AND {what}",
                (folder_id,),
            ).fetchone()
        )

    return PackTotals(
        all=sum(by_category.values(), Total()),
        sized=sum(total.count for total in by_size),
        by_size=tuple(by_size),
        by_category=by_category,
        with_technology=having(HAS_TECHNOLOGY_SQL),
        with_tags=having("EXISTS (SELECT 1 FROM pack_tags pt WHERE pt.pack_id = p.id)"),
    )


def largest_packs(conn: sqlite3.Connection, folder_id: int, most: int) -> list[LargePack]:
    """The `most` packs with the most files and the `most` that take the
    most space, a pack that is both once. Of those whose size is known: a
    pack half read has a number of files that only looks right."""
    size = pack_size_sql()
    files = "(SELECT COUNT(*) FROM pack_files f WHERE f.pack_id = p.id)"
    largest = {}
    for by in ("files", "size"):
        for row in conn.execute(
            f"SELECT p.id, p.display_name AS name, {files} AS files, {size} AS size FROM packs p "
            f"WHERE p.folder_id = ? AND {size} IS NOT NULL ORDER BY {by} DESC, name, p.id LIMIT ?",
            (folder_id, most),
        ):
            largest[row["id"]] = LargePack(row["id"], row["name"], row["files"], row["size"])
    return list(largest.values())


def repeated_files(conn: sqlite3.Connection, folder_id: int, most: int) -> RepeatedFiles:
    """The library's files that are copies of another in it, by their
    content, whatever their names; with the `most` packs and the `most`
    files that have the most of them.

    Of the files with one content, the first in the first pack is the file
    and the others are its copies. An empty file is no copy: it holds
    nothing another could repeat.

    The slowest count of the page: 1 s for 128,290 copies among 913,475
    files. The contents come one after the other, so that only the
    repeated ones are remembered.

    **The repeated contents first, then their files** (CROSS JOIN, which
    SQLite takes in the order it is written): the index by content gives
    the first in a tenth of a second, over every library, and only the
    files that hold them are read. Left to choose, SQLite read every file
    of the library, which took 0.5 s more for Models."""
    same, another = [0, 0], [0, 0]
    by_ext: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    shared: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    #: (copies, the space they take, the file's path, its pack, how many packs)
    repeated: list[tuple[int, int, str, int, int]] = []
    ext_of = content_kinds.counted_ext

    def add(total: list[int], count: int, size: int) -> None:
        total[0] += count
        total[1] += count * size

    for _, files in groupby(
        conn.execute(
            "SELECT f.sha256, f.pack_id, f.relative_path, f.size_bytes "
            "FROM (SELECT sha256 FROM pack_files GROUP BY sha256 HAVING COUNT(*) > 1) again "
            "CROSS JOIN pack_files f ON f.sha256 = again.sha256 CROSS JOIN packs p ON p.id = f.pack_id "
            "WHERE p.folder_id = ? AND f.size_bytes > 0 ORDER BY f.sha256, f.pack_id, f.relative_path",
            (folder_id,),
        ),
        key=itemgetter(0),
    ):
        (_, pack_id, path, size), *copies = files
        if not copies:
            continue  # repeated in another library
        holding = [pack_id, *(copy[1] for copy in copies)]
        packs = len(set(holding))
        add(same, len(holding) - packs, size)
        add(another, packs - 1, size)
        for _, _, copy_path, _ in copies:
            add(by_ext[ext_of(copy_path.rsplit("/", 1)[-1])], 1, size)
        if packs > 1:
            for holder in holding:
                add(shared[holder], 1, size)
        repeated.append((len(copies), len(copies) * size, path, pack_id, packs))

    by_kind = dict.fromkeys(FILE_KINDS, Total())
    for ext, total in by_ext.items():
        by_kind[kind_of_ext(ext)] += Total(*total)

    top_packs: dict[int, None] = {}
    top_files: dict[tuple[int, int, str, int, int], None] = {}
    for by in (itemgetter(0), itemgetter(1)):  # the count, the space
        top_packs |= dict.fromkeys(nsmallest(most, shared, key=lambda pack_id: (-by(shared[pack_id]), pack_id)))
        top_files |= dict.fromkeys(nsmallest(most, repeated, key=lambda file: (-by(file), *file[2:])))
    named = {
        pack_id: conn.execute(
            "SELECT p.display_name, COUNT(*), SUM(f.size_bytes) FROM packs p JOIN pack_files f ON f.pack_id = p.id "
            "WHERE p.id = ?",
            (pack_id,),
        ).fetchone()
        for pack_id in {*top_packs, *(file[3] for file in top_files)}
    }
    return RepeatedFiles(
        library_size=conn.execute(
            "SELECT COALESCE(SUM(f.size_bytes), 0) FROM packs p JOIN pack_files f ON f.pack_id = p.id "
            "WHERE p.folder_id = ?",
            (folder_id,),
        ).fetchone()[0],
        in_same_pack=Total(*same),
        in_another_pack=Total(*another),
        by_kind=by_kind,
        packs=[
            SharedPack(pack_id, named[pack_id][0], Total(*shared[pack_id]), Total(*named[pack_id][1:]))
            for pack_id in top_packs
        ],
        files=[
            RepeatedFile(path.rsplit("/", 1)[-1], pack_id, named[pack_id][0], packs, Total(count, size))
            for count, size, path, pack_id, packs in top_files
        ],
    )


# --- what it held as each month ended ---


@dataclass(frozen=True)
class MonthEnd:
    """What a library held as a month ended; in the newest, as it was
    last counted."""

    #: YYYY-MM, so that months compare as they follow each other.
    month: str
    #: Each of FILE_KINDS.
    kinds: dict[str, Total]
    #: Worked out from older totals, not counted at the time.
    approximate: bool = False


@dataclass(frozen=True)
class SavedTotals:
    #: When counting started (ISO, UTC), and what the library held then.
    started_at: str
    start: MonthEnd
    #: The months since, oldest first; the first is the one it started in.
    months: tuple[MonthEnd, ...]


def month_of(day: date) -> str:
    return f"{day:%Y-%m}"


def _month_number(month: str) -> int:
    year, number = month.split("-")
    return int(year) * 12 + int(number) - 1


def _months(first: str, last: str) -> list[str]:
    """Every month from `first` to `last`, both with them."""
    numbers = range(_month_number(first), _month_number(last) + 1)
    return [f"{number // 12:04d}-{number % 12 + 1:02d}" for number in numbers]


def saved_totals(conn: sqlite3.Connection, folder_id: int) -> SavedTotals | None:
    """What was saved of the library, or None before its counting has
    started."""
    ends: dict[str, MonthEnd] = {}
    started_at = None
    for row in conn.execute(
        "SELECT month, kind, files, size_bytes, started_at, approximate FROM library_totals "
        "WHERE folder_id = ? ORDER BY month",
        (folder_id,),
    ):
        started_at = started_at or row["started_at"]
        end = ends.setdefault(
            row["month"], MonthEnd(row["month"], dict.fromkeys(FILE_KINDS, Total()), bool(row["approximate"]))
        )
        end.kinds[row["kind"]] = Total(row["files"], row["size_bytes"])
    if started_at is None:
        return None
    start, *months = ends.values()
    return SavedTotals(started_at, start, tuple(months))


def counting_has_started(conn: sqlite3.Connection, folder_id: int) -> bool:
    return conn.execute("SELECT 1 FROM library_totals WHERE folder_id = ? LIMIT 1", (folder_id,)).fetchone() is not None


def _one_look_s(conn: sqlite3.Connection, folder_id: int, this_month: str) -> bool:
    """Whether the months saved after this one, if any, are one look's:
    it writes the same under this month and each after it. Months counted
    in their own time differ as soon as the library changed, and those
    are history. With none saved at or before this month nothing tells
    the two apart, and the first is when the counting started."""
    held: dict[str, set[tuple]] = {}
    for month, *total in conn.execute(
        "SELECT month, kind, files, size_bytes FROM library_totals WHERE folder_id = ? AND month >= ?",
        (folder_id, this_month),
    ):
        held.setdefault(month, set()).add(tuple(total))
    if not any(month > this_month for month in held):
        return True
    return this_month in held and all(total == held[this_month] for total in held.values())


def save_totals(conn: sqlite3.Connection, folder_id: int, today: date) -> None:
    """Writes what the library holds now under this month.

    **And under each month since the last one written**, that one with
    them: the first look of a month finds what the month before ended
    with, also where the server was off at its end, for only a command
    run by hand changes a library while it is off.

    The first time, under the month before this one too, as what the
    library started with.

    **Months after this one are from a look with the server's clock
    ahead**, and are taken back, or nothing would be written until the
    real date reached them. Where they cannot be such a look's, the
    clock is behind now, and nothing is written."""
    this_month = month_of(today)
    if not _one_look_s(conn, folder_id, this_month):
        logger.warning(
            "library %d's totals are saved for months after %s, so nothing is saved now: "
            "the server's clock is behind, or was ahead",
            folder_id,
            this_month,
        )
        return
    kinds = file_totals(conn, folder_id)
    last = conn.execute(
        "SELECT MAX(month) FROM library_totals WHERE folder_id = ? AND month <= ?", (folder_id, this_month)
    ).fetchone()[0]
    started_at = None
    if last is None:
        started_at = _now_iso()
        last = f"{today.year - 1:04d}-12" if today.month == 1 else f"{today.year:04d}-{today.month - 1:02d}"
    with conn:
        conn.execute("DELETE FROM library_totals WHERE folder_id = ? AND month > ?", (folder_id, this_month))
        conn.executemany(
            "INSERT INTO library_totals (folder_id, month, kind, files, size_bytes, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (folder_id, month, kind) DO UPDATE SET "
            "files = excluded.files, size_bytes = excluded.size_bytes, approximate = 0",
            [
                (folder_id, month, kind, total.count, total.size, started_at if month == last else None)
                for month in _months(last, this_month)
                for kind, total in kinds.items()
            ],
        )
