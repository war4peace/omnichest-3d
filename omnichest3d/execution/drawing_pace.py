"""How long the rest of a thumbnail pass takes, by the size of what is
left of each type, and which models run far past what their size
suggests.

**By size, not by count.** The time a model takes grows with its size
for the formats drawn from a mesh: over 21,950 stored times, the rank
correlation was 0.93 for `.chitubox` and 0.94 for `.stl`. A pace in
models counts a 1.38 GB file as a 2 MB one, so a pass could say that
less than a minute was left with five large files and 22 minutes to go.
So each type's bytes left are timed at the seconds a byte of that type
took in the last half hour (pace.WINDOW_SECONDS, reaching back over at
least pace.LEAST_ITEMS models), and the sum is divided by the drawing
the workers got through in each second of that half hour, which is how
many draw at once. A type the half hour does not hold takes its rate in
this pass so far, then its stored one (draw_estimate.rates, from
`models.draw_seconds`), then every type's. Replayed on the pass of a
large library, the typical miss fell from 30% to 12% of the time truly
left above half the job, and from 99% to 77% in its last 15 minutes. A
fixed time for each file did better on some runs and worse on others, so
there is none.

**Time spent on a model comes off what is left**: a model being drawn
owes what its size suggests less how long it has been at it, and never
less than nothing. That time counts as drawing the workers got through,
too, or a model drawn for minutes would make its worker look idle. So
the time left falls while a model is drawn, worked out whenever it is
asked for (the panel asks every few seconds).

**What no size can tell.** Six of that run's 15,749 models took 102 of
the workers' 1,484 minutes: `Greater_Eagle_full_wing_B.chitubox`, 143
MB, would take about 20 s by its size and ran 27 minutes before its
worker was stopped. A model drawn for more than LATE_TIMES what its size
suggests, and for at least LATE_AFTER_SECONDS, is named with how long it
has been drawing (Reading.late), and the time left is the other models'.
Once only such models are left there is no time left at all. Over that
run the rule names 19 models.

Fed by the backfill's own thread (execution/thumbnailing.py) and read by
the panel through the progress callbacks called on that thread, so it
needs no lock. Free of the WebUI.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from omnichest3d import pace
from omnichest3d.config import render_cost_bytes
from omnichest3d.execution.draw_estimate import Rates

#: A model drawn for more than this many times what its size suggests is
#: late. The tenth of `.chitubox` files slowest for their size took 2.7
#: times the median's seconds per byte or more.
LATE_TIMES = 3.0

#: And for at least this long, so the line it gets can say minutes, and a
#: small model a few seconds over is not named.
LATE_AFTER_SECONDS = 60.0

#: The fewest models drawn before a time left is said: one unlucky first
#: model would set it for the whole pass (ThroughputEstimator's too).
LEAST_DRAWN = 3


@dataclass(frozen=True)
class Late:
    """A model drawn far longer than its size suggests."""

    name: str
    size_bytes: int
    seconds: float


@dataclass(frozen=True)
class Reading:
    #: How long the rest takes, the late models left out; None while it
    #: would be a guess, or once only late models are left.
    seconds_left: float | None
    #: The late models, longest drawn first.
    late: tuple[Late, ...] = ()


def _ext(model: Mapping[str, Any]) -> str:
    return str(model["ext"]).lower().lstrip(".")


class DrawingPace:
    """One pass's time left. `found` adds the models a round will draw,
    `started` marks one handed to a renderer, and `finished` takes one
    off, drawn or not. A model over the render limit is never drawn, so
    the caller gives it to none of them: it adds nothing."""

    def __init__(self, stored: Rates, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._stored = stored
        #: ext -> bytes left, and how many models are left.
        self._left: dict[str, int] = {}
        self._count = 0
        #: id -> (ext, size, name, when it was handed out).
        self._drawing: dict[int, tuple[str, int, str, float]] = {}
        #: The models drawn in the window: (finished, ext, size, seconds).
        self._window: deque[tuple[float, str, int, float]] = deque()
        #: ext -> [bytes, seconds], over the window and over the pass.
        self._recent: dict[str, list[float]] = {}
        self._whole: dict[str, list[float]] = {}
        #: ext -> how many of the window's models are of it. A type's
        #: entry in `_recent` goes with its last model, not with its last
        #: byte: a model of an empty file adds no bytes, and its entry,
        #: gone with the type's other models, was not there to take it
        #: off when it left in its turn.
        self._recent_models: dict[str, int] = {}
        #: The seconds the window's models took, together.
        self._recent_seconds = 0.0
        self._drawn = 0
        #: When the window starts: the pass's start, or when the model
        #: before the window's first was drawn.
        self._since = clock()

    @property
    def models_left(self) -> int:
        return self._count

    def found(self, models: Iterable[Mapping[str, Any]]) -> None:
        """The models a round will draw, each with `ext` and `size_bytes`."""
        for model in models:
            ext = _ext(model)
            self._left[ext] = self._left.get(ext, 0) + int(model["size_bytes"] or 0)
            self._count += 1

    def started(self, model: Mapping[str, Any]) -> None:
        """`model` was handed to a renderer, now."""
        self._drawing[model["id"]] = (
            _ext(model),
            int(model["size_bytes"] or 0),
            model["relative_path"],
            self._clock(),
        )

    def finished(self, model: Mapping[str, Any], *, drawn: bool) -> None:
        """`model` is done with, for this round: drawn, which times its
        type by how long it took since it was handed out, or not (its row
        went, or its file was not there and it waits for the next round,
        whose `found` counts it again)."""
        now = self._clock()
        ext, size = _ext(model), int(model["size_bytes"] or 0)
        self._left[ext] = max(0, self._left.get(ext, 0) - size)
        self._count = max(0, self._count - 1)
        handed = self._drawing.pop(model["id"], None)
        if not drawn or handed is None:
            return
        seconds = now - handed[3]
        self._window.append((now, ext, size, seconds))
        self._recent_seconds += seconds
        for sums in (self._recent, self._whole):
            both = sums.setdefault(ext, [0.0, 0.0])
            both[0] += size
            both[1] += seconds
        self._recent_models[ext] = self._recent_models.get(ext, 0) + 1
        self._drawn += 1
        self._expire(now)

    def reading(self) -> Reading:
        now = self._clock()
        self._expire(now)
        late = tuple(
            sorted(
                (
                    Late(name=name, size_bytes=size, seconds=now - since)
                    for ext, size, name, since in self._drawing.values()
                    if self._late(ext, size, now - since)
                ),
                key=lambda one: -one.seconds,
            )
        )
        return Reading(seconds_left=self._seconds_left(now, len(late)), late=late)

    def _seconds_left(self, now: float, late: int) -> float | None:
        if self._drawn < LEAST_DRAWN or self._count <= late:
            return None
        span = now - self._since
        # The models being drawn count what they have spent in the
        # window, or one drawn for minutes would make its worker look idle.
        drawing = self._recent_seconds + sum(
            min(now - since, span) for _ext, _size, _name, since in self._drawing.values()
        )
        if span <= 0 or drawing <= 0:
            return None
        work = 0.0
        for ext, size in self._left.items():
            if size:
                owed = self._expected(ext, size)
                if owed is None:
                    return None
                work += owed
        for ext, size, _name, since in self._drawing.values():
            work -= min(now - since, self._expected(ext, size) or 0.0)
        return max(0.0, work) / (drawing / span)

    def _late(self, ext: str, size: int, seconds: float) -> bool:
        expected = self._expected(ext, size)
        return expected is not None and seconds >= LATE_AFTER_SECONDS and seconds > LATE_TIMES * expected

    def _expected(self, ext: str, size: int) -> float | None:
        """What `size` bytes of `ext` take: at its rate in the window, in
        the pass, then stored; then at every type's, in the pass and
        stored, by what it costs to draw. None with nothing to go on."""
        for sums in (self._recent, self._whole):
            both = sums.get(ext)
            if both and both[0] > 0:
                return size * both[1] / both[0]
        if ext in self._stored.by_kind:
            return size * self._stored.by_kind[ext]
        drawn = sum(both[0] for both in self._whole.values())
        if drawn > 0:
            return size * sum(both[1] for both in self._whole.values()) / drawn
        if self._stored.overall is not None:
            return self._stored.overall * render_cost_bytes(ext, size)
        return None

    def _expire(self, now: float) -> None:
        """Drop the models drawn before the window, keeping
        pace.LEAST_ITEMS at least."""
        window = self._window
        while len(window) > pace.LEAST_ITEMS and window[0][0] <= now - pace.WINDOW_SECONDS:
            at, ext, size, seconds = window.popleft()
            self._recent_seconds -= seconds
            both = self._recent[ext]
            both[0] -= size
            both[1] -= seconds
            self._recent_models[ext] -= 1
            if not self._recent_models[ext]:
                del self._recent[ext], self._recent_models[ext]
            self._since = at
