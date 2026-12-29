"""A library's statistics page: its sections, each a line that gives the main
figure and a chart under it.

The figures are the tool's records, as the library's tab counts them: a
file changed by hand on the share counts once the library is refreshed.
The share is asked one thing, how much room is left on it.

`library_statistics` is the page, and `repeated_files` its last section,
which takes about as long to count as all the others and is asked for once the
page is drawn.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass
from datetime import date
from itertools import pairwise

from omnichest3d import library_db, library_folders
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.library_db import statistics
from omnichest3d.library_db.statistics import MonthEnd, Total
from omnichest3d.paths import is_unsorted
from omnichest3d.report.render import format_size_rounded
from omnichest3d.webui.charts import (
    COLOURS,
    REST,
    Breakdown,
    ChangeByMonth,
    MonthOf,
    Part,
    Place,
    RowBars,
    Shares,
    breakdown,
    change_by_month,
    month_name,
    percent,
    row_bars,
    shares,
    signed,
)
from omnichest3d.webui.search_query import exactly, packs_of_library

#: What the page calls each kind of file, and its colour, the same in
#: every chart of them.
_KINDS = {
    statistics.MODELS: ("Models", 1),
    statistics.IMAGES: ("Images", 2),
    statistics.PRINT_FILES: ("Print files", 3),
    statistics.OTHER_FILES: ("Other files", 4),
}

#: The share of the models, or of their space, from which a type is
#: named. Of either, so that both charts name the same.
_TYPE_NAMED_FROM = 0.01

_MODEL_SIZES = ("Up to 1 MB", "1 to 10 MB", "10 to 100 MB", "Over 100 MB")
_PACK_SIZES = ("Up to 100 MB", "100 MB to 1 GB", "1 to 10 GB", "10 to 100 GB", "Over 100 GB")

#: How many categories have a bar of their own, and how many packs are in
#: a *Top 10*.
_CATEGORIES_NAMED, _TOP = 15, 10


@dataclass(frozen=True)
class OtherType:
    name: str
    count: str


@dataclass(frozen=True)
class Growth:
    #: When counting started (ISO, UTC), and what the library held then.
    since: str
    start_files: int
    start_size: str
    #: None while nothing has changed since.
    chart: ChangeByMonth | None
    #: A month of the chart is worked out from older totals.
    approximate: bool


@dataclass(frozen=True)
class LibraryStatistics:
    #: Packs the index has not read: their files are not counted yet.
    unindexed_packs: int
    size_line: str
    files: Breakdown | None
    growth_line: str
    #: None until the library's first index has finished.
    growth: Growth | None
    types_line: str
    types: Breakdown | None
    #: The types grouped as *Others*, the most frequent first.
    other_types: tuple[OtherType, ...]
    model_sizes_line: str
    model_sizes: Breakdown | None
    middle_model_size: str
    packs_line: str
    #: The packs by size; None where no pack's size is known.
    pack_sizes: Breakdown | None
    largest_packs: RowBars | None
    categories_line: str
    #: None, as `details`, where the library holds no packs.
    categories: RowBars | None
    details_line: str
    details: Shares | None


@dataclass(frozen=True)
class RepeatedFiles:
    line: str
    #: Where the copies are, and what they are; None without a copy.
    places: Breakdown | None = None
    kinds: Breakdown | None = None
    #: None where no file is in two packs.
    packs: RowBars | None = None
    files: RowBars | None = None


def _counted(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def free_on_share(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> int | None:
    """The room left where the library is, or None when its share is not
    there: an unmounted share leaves an empty folder, whose room is this
    computer's own disk."""
    if library_folders.state(conn, library).unavailable:
        return None
    try:
        return shutil.disk_usage(library.path).free
    except OSError:
        return None


def _types(models: statistics.ModelTotals) -> tuple[Breakdown, tuple[OtherType, ...]]:
    """The models by type, the most frequent first: those of 1% of the
    models or of their space by name, and the rest as *Others*. At most as
    many are named as there are colours, those with the largest shares."""
    whole = models.all

    def share(ext: str) -> float:
        total = models.by_ext[ext]
        return max(total.count / whole.count, total.size / whole.size if whole.size else 0)

    ordered = sorted(models.by_ext, key=lambda ext: (-models.by_ext[ext].count, ext))
    named = {ext for ext in sorted(ordered, key=share, reverse=True)[:COLOURS] if share(ext) >= _TYPE_NAMED_FROM}
    parts = [
        Part(f".{ext}", models.by_ext[ext].count, models.by_ext[ext].size, colour)
        for colour, ext in enumerate((ext for ext in ordered if ext in named), 1)
    ]
    rest = [ext for ext in ordered if ext not in named]
    if rest:
        grouped = sum((models.by_ext[ext] for ext in rest), Total())
        parts.append(Part(f"Others ({_counted(len(rest), 'type', 'types')})", grouped.count, grouped.size, REST))
    return (
        breakdown("Type", "Models", parts),
        tuple(OtherType(f".{ext}", f"{models.by_ext[ext].count:,}") for ext in rest),
    )


def _by_size(models: statistics.ModelTotals) -> Breakdown:
    groups = enumerate(zip(_MODEL_SIZES, models.by_size, strict=True), 1)
    parts = [Part(name, total.count, total.size, colour) for colour, (name, total) in groups]
    return breakdown("Size", "Models", parts)


def _pack_sizes(packs: statistics.PackTotals) -> Breakdown:
    groups = enumerate(zip(_PACK_SIZES, packs.by_size, strict=True), 1)
    parts = [Part(name, total.count, total.size, colour) for colour, (name, total) in groups]
    return breakdown("Size", "Packs", parts)


def _categories(library: library_folders.LibraryFolder, packs: statistics.PackTotals) -> tuple[str, RowBars]:
    """The section's line, and its bars: the largest categories, the rest
    together, and the packs without one."""
    named, unsorted = [], []
    for name, total in packs.by_category.items():
        without = is_unsorted(name)
        colour = REST if without else 1
        part = Part(name, total.count, total.size, colour, packs_of_library(library.label, "in", exactly(name)))
        (unsorted if without else named).append(part)
    line = "No categories"
    if named:
        largest = min(named, key=lambda part: (-part.size, part.name))
        line = f"{_counted(len(named), 'category', 'categories')}, "
        line += f"{'the largest is ' if len(named) > 1 else ''}{largest.name}: {format_size_rounded(largest.size)}"
    return line, row_bars(
        "Category",
        "Packs",
        named,
        _CATEGORIES_NAMED,
        others=lambda rest: f"Others ({_counted(rest, 'category', 'categories')})",
        last=unsorted,
    )


def _details(library: library_folders.LibraryFolder, packs: statistics.PackTotals) -> tuple[str, Shares]:
    whole = packs.all
    sorted_ones = sum((total for name, total in packs.by_category.items() if not is_unsorted(name)), Total())
    parts = [
        Part(name, having.count, having.size, url=packs_of_library(library.label, key, value))
        for name, having, key, value in (
            ("Category", sorted_ones, "in", UNSORTED_CATEGORY_NAME),
            ("Print technology", packs.with_technology, "type", library_db.NO_TECHNOLOGY),
            ("Tags", packs.with_tags, "tagged", "no"),
        )
    ]
    category, technology, tags = (_about(part.count, whole.count) for part in parts)
    return (
        f"{category} of the packs have a category, {technology} a print technology, {tags} a tag",
        shares("Packs", parts, whole.count, whole.size),
    )


def _about(part: int, whole: int) -> str:
    """*75%*; the tenths are kept where they say something: *0.1%*,
    *99.6%*."""
    share = 100 * part / whole
    return f"{share:.0f}%" if 1 <= share < 99.5 else percent(part, whole)


def _by_kind(kinds: dict[str, Total], unit: str = "Files") -> Breakdown:
    parts = [Part(name, kinds[kind].count, kinds[kind].size, colour) for kind, (name, colour) in _KINDS.items()]
    return breakdown("Kind", unit, parts)


def _change(before: MonthEnd, end: MonthEnd, so_far: bool) -> MonthOf:
    held = sum(end.kinds.values(), Total())
    changes = []
    for kind, (name, colour) in _KINDS.items():
        was, is_now = before.kinds[kind], end.kinds[kind]
        changes.append(Part(name, is_now.count - was.count, is_now.size - was.size, colour))
    return MonthOf(
        month=end.month,
        changes=tuple(changes),
        count=held.count,
        size=held.size,
        # Of the two totals it is the difference of, either can be.
        approximate=before.approximate or end.approximate,
        so_far=so_far,
    )


def _growth(
    conn: sqlite3.Connection, library: library_folders.LibraryFolder, kinds: dict[str, Total], today: date
) -> tuple[str, Growth | None]:
    """The section's line, and the section. The month so far is what the
    library holds now, `kinds`, and not what was last saved of it."""
    saved = statistics.saved_totals(conn, library.id)
    if saved is None:
        return "Not counted yet", None
    now = MonthEnd(statistics.month_of(today), kinds)
    ends = [saved.start, *(end for end in saved.months if end.month < now.month), now]
    months = [_change(before, end, so_far=end is now) for before, end in pairwise(ends)]

    month = months[-1]
    files, size = sum(part.count for part in month.changes), sum(part.size for part in month.changes)
    change = "no change"
    if files or size:
        unit = "file" if abs(files) == 1 else "files"
        about = "≈ " if month.approximate else ""
        change = f"{about}{signed(files, '{:,}'.format)} {unit}, {signed(size, format_size_rounded)}"
    line = f"{month_name(month.month).split()[0]} so far: {change}"

    start = sum(saved.start.kinds.values(), Total())
    changed = any(part.count or part.size for month in months for part in month.changes)
    return line, Growth(
        since=saved.started_at,
        start_files=start.count,
        start_size=format_size_rounded(start.size),
        chart=change_by_month(months) if changed else None,
        approximate=any(month.approximate for month in months),
    )


def library_statistics(
    conn: sqlite3.Connection, library: library_folders.LibraryFolder, today: date | None = None
) -> LibraryStatistics:
    """`today`: the day by the server's clock, unless given."""
    coverage = library_db.content_index_coverage(conn, library.id)
    kinds = statistics.file_totals(conn, library.id)
    models = statistics.model_totals(conn, library.id)

    files = sum(kinds.values(), Total())
    size_line = "No files"
    if files.count:
        size_line = f"{format_size_rounded(files.size)} in {_counted(files.count, 'file', 'files')}"
    free = free_on_share(conn, library)
    if free is not None:
        size_line += f", {format_size_rounded(free)} free on its share"

    growth_line, growth = _growth(conn, library, kinds, today or date.today())

    whole = models.all
    types_line = model_sizes_line = "No models"
    types, others, model_sizes = None, (), None
    if whole.count:
        types, others = _types(models)
        model_sizes = _by_size(models)
        most = max(models.by_ext, key=lambda ext: models.by_ext[ext].count)
        types_line = (
            f"{_counted(len(models.by_ext), 'type', 'types')}, "
            f"{percent(models.by_ext[most].count, whole.count)} of the models are .{most}"
        )
        model_sizes_line = f"{format_size_rounded(round(whole.size / whole.count))} on average"

    packs = statistics.pack_totals(conn, library.id)
    packs_line, categories_line, details_line = "No packs", "No categories", "No packs"
    pack_sizes = largest = categories = details = None
    if packs.all.count:
        packs_line = _counted(packs.all.count, "pack", "packs")
        categories_line, categories = _categories(library, packs)
        details_line, details = _details(library, packs)
    if packs.sized:
        packs_line += f", {format_size_rounded(round(packs.all.size / packs.sized))} on average"
        pack_sizes = _pack_sizes(packs)
        largest = row_bars(
            "Pack",
            "Files",
            [
                Part(pack.name, pack.files, pack.size, 1, f"/packs/{pack.id}")
                for pack in statistics.largest_packs(conn, library.id, _TOP)
            ],
            _TOP,
            whole=(files.count, files.size),
        )

    return LibraryStatistics(
        unindexed_packs=coverage.packs - coverage.indexed_packs,
        size_line=size_line,
        files=_by_kind(kinds) if files.count else None,
        growth_line=growth_line,
        growth=growth,
        types_line=types_line,
        types=types,
        other_types=others,
        model_sizes_line=model_sizes_line,
        model_sizes=model_sizes,
        middle_model_size="" if models.middle_size is None else format_size_rounded(models.middle_size),
        packs_line=packs_line,
        pack_sizes=pack_sizes,
        largest_packs=largest,
        categories_line=categories_line,
        categories=categories,
        details_line=details_line,
        details=details,
    )


def repeated_files(conn: sqlite3.Connection, library: library_folders.LibraryFolder) -> RepeatedFiles:
    """The section *Repeated files*: figures only, for removing files is
    Clean-up's."""
    repeated = statistics.repeated_files(conn, library.id, _TOP)
    copies = repeated.all
    if not copies.count:
        return RepeatedFiles("No file is a copy of another" if repeated.library_size else "No files")
    places = [
        Part("In the same pack as the file", repeated.in_same_pack.count, repeated.in_same_pack.size, 1),
        Part("In another pack", repeated.in_another_pack.count, repeated.in_another_pack.size, 2),
    ]
    packs = [
        Part(
            pack.name,
            pack.shared.count,
            pack.shared.size,
            1,
            f"/packs/{pack.id}",
            of=(pack.whole.count, pack.whole.size),
        )
        for pack in repeated.packs
    ]
    files = [
        Part(
            file.name,
            file.copies.count,
            file.copies.size,
            1,
            place=Place(
                file.pack,
                f"/packs/{file.pack_id}",
                f"and {_counted(file.packs - 1, 'more pack', 'more packs')}" if file.packs > 1 else "",
            ),
        )
        for file in repeated.files
    ]
    return RepeatedFiles(
        line=f"{_counted(copies.count, 'file is a copy', 'files are copies')} of another file in the library, "
        f"taking {format_size_rounded(copies.size)} ({percent(copies.size, repeated.library_size)})",
        places=breakdown("Where", "Copies", places),
        kinds=_by_kind(repeated.by_kind, "Copies"),
        packs=row_bars("Pack", "Files also in other packs", packs, _TOP) if packs else None,
        files=row_bars("File", "Copies", files, _TOP),
    )
