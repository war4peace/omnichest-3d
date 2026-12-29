"""The charts a page draws, worked out on the server and drawn by
templates/_charts.html.

A **breakdown** is one whole split into named parts, each with a count and
the space it takes, drawn as a pie with its table beside it. A **change by
month** is a stacked bar for each month, what came above zero and what
went below it, with its table in a fold under it. **Row bars** are for a
list of things by name, the largest first: a table with a bar in each row.
So are **shares**, for what part of one whole has each of a few things,
which can overlap. The table says everything its chart shows, so nothing
is told by a colour or by pointing alone. Each chart is drawn twice, by
count and by space, and the page's *Count / Space* switch shows one of
them.

**Colours.** A part's colour is a number, 1 to 8, whose value each theme
names (style.css, `--chart-1` on), in an order in which neighbours stay
apart for a reader who tells few colours apart: the order is the safety,
so a part takes the next number and never one picked for its look. REST
is the grey of what is grouped as *Others*. A page that gives the same
thing a colour in two charts gives it the same one.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from omnichest3d.report.render import format_size_rounded

#: How many colours a theme names.
COLOURS = 8
#: The colour of *Others*.
REST = 0

#: The pie's radius, in the units its picture is drawn in.
RADIUS = 100
#: From this share on, a slice has room for its percentage.
_LABEL_FROM = 0.06
#: How far out from the middle a slice's percentage is written.
_LABEL_AT = 0.66


@dataclass(frozen=True)
class Place:
    """Where a part is: the name of the first place, the page that shows
    it, and the rest in words: *and 2 more packs*."""

    name: str
    url: str
    more: str = ""


@dataclass(frozen=True)
class Part:
    name: str
    count: int
    size: int
    colour: int = REST
    #: The page that shows it, or "".
    url: str = ""
    #: The count and the space its shares are of, where that is not the
    #: chart's whole.
    of: tuple[int, int] | None = None
    place: Place | None = None


@dataclass(frozen=True)
class Slice:
    """One part of a pie, as the template draws it."""

    #: Its place in the table beside the pie, from 0.
    row: int
    colour: int
    path: str
    #: Too thin for the line that keeps two slices apart.
    thin: bool
    #: Its percentage, and where it is written; "" when it has no room.
    label: str
    x: float
    y: float


@dataclass(frozen=True)
class Row:
    """One part, in the words the table and the pointer's note use."""

    name: str
    colour: int
    count: str
    count_share: str
    size: str
    size_share: str
    #: The space one of them takes, on average.
    average: str
    #: The page its name opens, or "".
    url: str
    place: Place | None


@dataclass(frozen=True)
class Breakdown:
    #: What the parts are - *Kind*, *Type* - and what is counted: *Files*.
    head: str
    unit: str
    rows: tuple[Row, ...]
    by_count: tuple[Slice, ...]
    by_space: tuple[Slice, ...]


def percent(part: int, whole: int) -> str:
    """*84.5%*. A share too small for a tenth says *under 0.1%*, and one
    short of the whole never says *100.0%*."""
    if not part or not whole:
        return "0%"
    if part == whole:
        return "100%"
    share = 100 * part / whole
    if share < 0.1:
        return "under 0.1%"
    return "over 99.9%" if share >= 99.95 else f"{share:.1f}%"


def _point(share: float, at: float = 1.0) -> tuple[float, float]:
    """Where a share of the way round is: from the top, clockwise."""
    angle = 2 * math.pi * share - math.pi / 2
    return round(at * RADIUS * math.cos(angle), 3), round(at * RADIUS * math.sin(angle), 3)


def _slices(parts: Sequence[Part], values: Sequence[int]) -> tuple[Slice, ...]:
    whole = sum(values)
    slices = []
    before = 0
    for row, (part, value) in enumerate(zip(parts, values, strict=True)):
        if not value:
            continue
        start, end = before / whole, (before + value) / whole
        before += value
        share = value / whole
        if value == whole:
            # An arc that ends where it starts draws nothing: two halves.
            path = f"M0 {-RADIUS}A{RADIUS} {RADIUS} 0 1 1 0 {RADIUS}A{RADIUS} {RADIUS} 0 1 1 0 {-RADIUS}Z"
            x, y = 0.0, 0.0
        else:
            (x1, y1), (x2, y2) = _point(start), _point(end)
            path = f"M0 0L{x1} {y1}A{RADIUS} {RADIUS} 0 {int(share > 0.5)} 1 {x2} {y2}Z"
            x, y = _point((start + end) / 2, _LABEL_AT)
        label = percent(value, whole) if share >= _LABEL_FROM else ""
        slices.append(Slice(row, part.colour, path, share < 0.02, label, x, y))
    return tuple(slices)


def _row(part: Part, count: int, size: int) -> Row:
    """`count` and `size`: the whole's, unless the part has its own."""
    count, size = part.of or (count, size)
    return Row(
        name=part.name,
        colour=part.colour,
        count=f"{part.count:,}",
        count_share=percent(part.count, count),
        size=format_size_rounded(part.size),
        size_share=percent(part.size, size),
        average=format_size_rounded(round(part.size / part.count)) if part.count else "",
        url=part.url,
        place=part.place,
    )


def breakdown(head: str, unit: str, parts: Sequence[Part]) -> Breakdown:
    counts, sizes = [part.count for part in parts], [part.size for part in parts]
    return Breakdown(
        head=head,
        unit=unit,
        rows=tuple(_row(part, sum(counts), sum(sizes)) for part in parts),
        by_count=_slices(parts, counts),
        by_space=_slices(parts, sizes),
    )


# --- bars in a table's rows ---


@dataclass(frozen=True)
class BarRow:
    row: Row
    #: Its bar, in percent of the longest; 0 is no bar.
    length: float


@dataclass(frozen=True)
class RowBars:
    #: What the rows are - *Category*, *Pack* - and what is counted.
    head: str
    unit: str
    #: Each with the largest first, so the two can hold other rows.
    by_count: tuple[BarRow, ...]
    by_space: tuple[BarRow, ...]


def _length(part: int, whole: int) -> float:
    """In percent; of something, however little, never 0."""
    return max(round(100 * part / whole, 2), 0.01) if part and whole else 0


def row_bars(
    head: str,
    unit: str,
    parts: Sequence[Part],
    most: int,
    *,
    whole: tuple[int, int] | None = None,
    others: Callable[[int], str] | None = None,
    last: Sequence[Part] = (),
) -> RowBars:
    """The `most` largest of `parts`, by count and by space, and `last`
    under them whatever its size.

    `others` names the rest, by how many they are, for a row of their own
    above `last`; without it they are left out. `whole`, the count and the
    space each share is of: that of all the rows, unless given."""
    count, size = whole or (
        sum(part.count for part in (*parts, *last)),
        sum(part.size for part in (*parts, *last)),
    )

    def largest(of: Callable[[Part], int]) -> tuple[BarRow, ...]:
        ordered = sorted(parts, key=lambda part: (-of(part), part.name))
        shown, rest = ordered[:most], ordered[most:]
        if rest and others:
            shown.append(Part(others(len(rest)), sum(part.count for part in rest), sum(part.size for part in rest)))
        shown += last
        longest = max((of(part) for part in shown), default=0)
        return tuple(BarRow(_row(part, count, size), _length(of(part), longest)) for part in shown)

    return RowBars(head, unit, by_count=largest(lambda part: part.count), by_space=largest(lambda part: part.size))


@dataclass(frozen=True)
class ShareRow:
    """How much of a whole has something."""

    name: str
    share: str
    #: The same, as its bar is drawn, in percent.
    length: float
    having: str
    lacking: str
    #: The page that shows what lacks it, "" where nothing does.
    url: str


@dataclass(frozen=True)
class Shares:
    #: What the whole is of: *Packs*.
    unit: str
    by_count: tuple[ShareRow, ...]
    by_space: tuple[ShareRow, ...]


def shares(unit: str, parts: Sequence[Part], count: int, size: int) -> Shares:
    """`parts`: what of the whole, `count` and `size`, has each thing,
    each with the page of what lacks it."""

    def rows(of: Callable[[Part], int], whole: int, written: Callable[[int], str]) -> tuple[ShareRow, ...]:
        return tuple(
            ShareRow(
                name=part.name,
                share=percent(of(part), whole),
                length=_length(of(part), whole),
                having=written(of(part)),
                lacking=written(whole - of(part)),
                url=part.url if part.count < count else "",
            )
            for part in parts
        )

    return Shares(
        unit,
        by_count=rows(lambda part: part.count, count, _count),
        by_space=rows(lambda part: part.size, size, format_size_rounded),
    )


# --- change by month ---

#: The chart, in the units its picture is drawn in, and the room kept in
#: it: for the scale on the left, and over and under the bars for their
#: numbers and the months' names.
WIDTH, HEIGHT = 900, 334
_LEFT, _TOP, _BOTTOM = 76, 24, 44
#: A bar's share of its month's width, and the widest it gets (few
#: months make wide bars).
_BAR_SHARE, _BAR_WIDEST = 0.6, 150
#: What keeps two parts of one bar apart.
_GAP = 2
#: The most months whose change is written at their bars, where their
#: numbers have room; and the room a character of one takes.
_WRITTEN_UP_TO, _CHARACTER = 12, 6.5
#: The width a month's name takes: *Jan 2027*.
_NAME_WIDTH = 46
#: About how many steps the scale has.
_STEPS = 5

_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


@dataclass(frozen=True)
class MonthOf:
    """One month, as it is handed in."""

    #: YYYY-MM.
    month: str
    #: What came less what went, of each part: below zero where more
    #: went. Every month has the same parts, in the same order.
    changes: tuple[Part, ...]
    #: What there was at its end.
    count: int
    size: int
    approximate: bool = False
    #: The month is not over.
    so_far: bool = False


@dataclass(frozen=True)
class Bar:
    """One part of a month's change."""

    colour: int
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True)
class Mark:
    """Words in the picture, and where: a line of the scale, a month's
    change at its bar, or its name."""

    text: str
    x: float
    y: float


@dataclass(frozen=True)
class Column:
    """A month's whole height, which the pointer finds."""

    #: Its row of the table, from 0.
    row: int
    x: float
    width: float


@dataclass(frozen=True)
class MonthRow:
    name: str
    #: Of each part.
    changes: tuple[str, ...]
    change: str
    total: str


@dataclass(frozen=True)
class Bars:
    """The chart by one measure, and its table, the newest month first."""

    lines: tuple[Mark, ...]
    zero: float
    bars: tuple[Bar, ...]
    changes: tuple[Mark, ...]
    names: tuple[Mark, ...]
    columns: tuple[Column, ...]
    rows: tuple[MonthRow, ...]


@dataclass(frozen=True)
class ChangeByMonth:
    #: What the bars are parted into, with their colours.
    parts: tuple[Part, ...]
    by_count: Bars
    by_space: Bars
    width: int = WIDTH
    height: int = HEIGHT


@dataclass(frozen=True)
class _Scale:
    """From `low` to `high`, both whole steps, zero between them."""

    step: int
    low: int
    high: int

    @classmethod
    def over(cls, lowest: int, highest: int) -> _Scale:
        """In steps of 1, 2, 2.5 or 5 times a power of ten, and of a
        whole number: there is no half of a file."""
        least = (highest - lowest) / _STEPS
        if not least:
            return cls(1, 0, 1)
        size = 10 ** math.floor(math.log10(least))
        steps = (max(times * size, 1) for times in (1, 2, 2.5, 5, 10))
        step = int(next(step for step in steps if step >= least and step == int(step)))
        return cls(step, math.floor(lowest / step) * step, math.ceil(highest / step) * step)

    def y(self, value: int) -> float:
        share = (self.high - value) / (self.high - self.low)
        return round(_TOP + share * (HEIGHT - _TOP - _BOTTOM), 2)


def month_name(month: str) -> str:
    """*December 2026*, of 2026-12."""
    year, number = month.split("-")
    return f"{_MONTHS[int(number) - 1]} {year}"


def signed(value: int, written: Callable[[int], str]) -> str:
    """*+1,700*, *−781*, *0*."""
    if not value:
        return "0"
    return ("+" if value > 0 else "−") + written(abs(value))


def _count(value: int) -> str:
    return f"{value:,}"


def _count_on_the_scale(value: int, step: int) -> str:
    """*500*, *2,500*; *20K* where every line is in thousands."""
    return f"{value // 1000:,}K" if step >= 5_000 else _count(value)


def _stacked(
    values: Sequence[tuple[Part, int]], side: int, scale: _Scale, x: float, width: float
) -> tuple[list[Bar], int]:
    """A month's parts on one `side` of zero, 1 above it and -1 below,
    each starting where the one before it ended; and where the last ends."""
    parts = [(part, value) for part, value in values if value * side > 0]
    bars, end = [], 0
    for place, (part, value) in enumerate(parts, 1):
        start, end = end, end + value
        top, bottom = sorted((scale.y(start), scale.y(end)))
        # The room between two parts is taken from the inner one, so the
        # bar ends where its number is.
        if place < len(parts) and bottom - top > 2 * _GAP:
            top, bottom = (top + _GAP, bottom) if side > 0 else (top, bottom - _GAP)
        # However few, they are seen.
        bars.append(Bar(part.colour, x, round(top, 2), width, round(max(bottom - top, 0.6), 2)))
    return bars, end


def _names(months: Sequence[MonthOf], slot: float) -> tuple[Mark, ...]:
    """The months' names: each where there is room, or every second,
    third, sixth or twelfth, January among them."""
    each = next((n for n in (1, 2, 3, 6) if n * slot >= _NAME_WIDTH), 12)
    names: list[Mark] = []
    for place, month in enumerate(months):
        year, number = month.month.split("-")
        if (int(number) - 1) % each:
            continue
        name = _MONTHS[int(number) - 1][:3]
        if not names or number == "01":
            name += f" {year}"
        names.append(Mark(name, round(_LEFT + slot * (place + 0.5), 2), HEIGHT - 8))
    return tuple(names)


def _bars(
    months: Sequence[MonthOf],
    of: Callable[[Part | MonthOf], int],
    written: Callable[[int], str],
    on_the_scale: Callable[[int, int], str],
) -> Bars:
    values = [[(part, of(part)) for part in month.changes] for month in months]
    scale = _Scale.over(
        min(sum(min(value, 0) for _, value in month) for month in values),
        max(sum(max(value, 0) for _, value in month) for month in values),
    )
    slot = (WIDTH - _LEFT) / len(months)
    width = round(min(_BAR_WIDEST, slot * _BAR_SHARE), 2)

    bars, changes, columns, rows = [], [], [], []
    for place, (month, parts) in enumerate(zip(months, values, strict=True)):
        middle = _LEFT + slot * (place + 0.5)
        up, top = _stacked(parts, 1, scale, round(middle - width / 2, 2), width)
        down, bottom = _stacked(parts, -1, scale, round(middle - width / 2, 2), width)
        bars += up + down
        change = sum(value for _, value in parts)
        change_text = ("≈ " if month.approximate else "") + signed(change, written)
        at = scale.y(top) - 6 if change >= 0 else scale.y(bottom) + 15
        changes.append(Mark(change_text, round(middle, 2), round(at, 2)))
        columns.append(Column(len(months) - 1 - place, round(_LEFT + slot * place, 2), round(slot, 2)))
        rows.append(
            MonthRow(
                name=month_name(month.month) + (" so far" if month.so_far else ""),
                changes=tuple(signed(value, written) for _, value in parts),
                change=change_text,
                total=written(of(month)),
            )
        )
    written_at_bars = len(months) <= _WRITTEN_UP_TO and max(len(row.change) for row in rows) * _CHARACTER <= slot
    return Bars(
        lines=tuple(
            Mark(signed(value, lambda size: on_the_scale(size, scale.step)), _LEFT - 8, scale.y(value))
            for value in range(scale.low, scale.high + 1, scale.step)
        ),
        zero=scale.y(0),
        bars=tuple(bars),
        changes=tuple(changes) if written_at_bars else (),
        names=_names(months, slot),
        columns=tuple(columns),
        rows=tuple(reversed(rows)),
    )


def change_by_month(months: Sequence[MonthOf]) -> ChangeByMonth:
    """The months from the oldest on, one at least."""
    return ChangeByMonth(
        parts=months[0].changes,
        by_count=_bars(months, lambda of: of.count, _count, _count_on_the_scale),
        by_space=_bars(months, lambda of: of.size, format_size_rounded, lambda size, step: format_size_rounded(size)),
    )
