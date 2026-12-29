"""How fast a job is going, over its last half hour, and so how long the
rest of it takes.

Every time left the tool says comes from here, and is said so - "2 hours,
10 minutes left based on the last 30 minutes of work": a job's own
estimate (webui/pipeline_jobs.py's ThroughputEstimator - the thumbnails,
Forget, the gone packs, Rename packs, compaction, a Mac's leftovers), a
job's pace once it counts towards a total (JobState.seconds_left), and an
import's stages (execution/library_import.py's ImportTracker).
report/render.format_time_left words each, in one place: six of the jobs
once said "about 3h 04m left" their own way.

The last half hour, not the whole job: a job whose items change speed
says so within half an hour. In a thumbnail pass that came to its large
models last, the average since its start still said 16 minutes left with
1,372 large models to go, drawn at about 25 every ten minutes. Half an
hour holds enough models that their unevenness evens out: replayed on
that pass, the half hour's estimate caught up within half an hour of the
first large model and then moved between 8.5 and 11.5 hours.

The thumbnails count bytes, not models, in the same half hour: each
type's left at its own rate (execution/drawing_pace.py).

Free of the WebUI, so the execution layer's import tracker can use it.
"""

from __future__ import annotations

import threading
from collections import deque

#: How far back a job's pace looks.
WINDOW_SECONDS = 30 * 60.0

#: What follows every time left: how it was worked out, and how far back
#: the pace looks.
TIME_LEFT_BASIS = f"left based on the last {WINDOW_SECONDS / 60:.0f} minutes of work"


def left_words(ran_seconds: float | None) -> str:
    """What follows a time left: TIME_LEFT_BASIS once the work it is
    taken over has gone on for the whole window, and "left" alone
    before: a job seconds old said its time left was based on the last
    30 minutes. `ran_seconds` is how long that work has gone on, None
    where nothing says."""
    return TIME_LEFT_BASIS if ran_seconds is not None and ran_seconds >= WINDOW_SECONDS else "left"

#: The fewest items a pace is taken over: where the last half hour holds
#: fewer - a job whose items take minutes each, as the thumbnails' large
#: models do - the pace reaches back to the time its last ten took.
LEAST_ITEMS = 10

#: A sample at most this often. A job counting thousands of items a
#: minute keeps under two thousand samples for its half hour.
_SAMPLE_EVERY_SECONDS = 1.0


class RecentPace:
    """A job's pace over its last WINDOW_SECONDS, from (time, count)
    samples: how long one unit took, and so how long the rest takes.

    The window reaches further back only to hold `least` units, and
    before the job has run for WINDOW_SECONDS it is all of the job. The
    times are a monotonic clock's seconds, the caller's. Counted from a
    worker and read from a request, so a lock keeps the two apart."""

    def __init__(self, began: float, done: float = 0, *, least: float = 1) -> None:
        self._lock = threading.Lock()
        self._least = least
        self._samples: deque[tuple[float, float]] = deque([(began, done)])

    def count(self, now: float, done: float) -> None:
        """Where the count stood at `now`. A count that goes back is a
        new count, and the pace starts again from it."""
        with self._lock:
            last_at, last_done = self._samples[-1]
            if done < last_done:
                self._samples = deque([(now, done)])
                return
            if done == last_done or now - last_at < _SAMPLE_EVERY_SECONDS:
                return
            self._samples.append((now, done))
            self._from(now, done)

    def span(self, now: float, done: float) -> tuple[float, float] | None:
        """(units, seconds) over the window ending at `now` with `done`
        counted, or None while there is no pace to say: no unit finished
        in it, or no time gone."""
        with self._lock:
            at, then = self._from(now, done)
        units, seconds = done - then, now - at
        if units <= 0 or seconds <= 0:
            return None
        return units, seconds

    def seconds_per_unit(self, now: float, done: float) -> float | None:
        span = self.span(now, done)
        return None if span is None else span[1] / span[0]

    def seconds_left(self, now: float, done: float, total: float) -> float | None:
        """How long the units from `done` to `total` take at the window's pace."""
        per_unit = self.seconds_per_unit(now, done)
        if per_unit is None or done >= total:
            return None
        return per_unit * (total - done)

    def _from(self, now: float, done: float) -> tuple[float, float]:
        """The sample the window starts at: the latest one at least
        WINDOW_SECONDS old with at least `least` units counted since, or
        the oldest kept. Every sample before it is dropped: as time goes
        on and the count grows, a sample that starts the window once
        always could, so none older is needed again."""
        samples = self._samples
        while len(samples) > 1:
            at, then = samples[1]
            if at > now - WINDOW_SECONDS or done - then < self._least:
                break
            samples.popleft()
        return samples[0]
