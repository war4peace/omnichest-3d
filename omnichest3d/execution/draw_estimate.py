"""How long drawing a set of models takes, from how long they took.

A restore of the library alone drops the thumbnails made after its copy,
and the admin chooses between shrinking the large pictures and drawing
the models again, each with its time. An estimate is allowed there, an
exception to the rule that the WebUI guesses no durations, because the
choice depends on it. So the thumbnail backfill records each model's
reading and drawing in `models.draw_seconds` (schema 74), and this adds
them up.

**As the pass draws them** (thumbnailing._render_in_turn): every model
side by side, in its turn, so their seconds are divided by the workers;
and those over the render limit none, since they are never drawn. A time
recorded in a pass already carries what drawing side by side costs each
model, which is what the estimate wants.

**A model with no time of its own** takes the seconds per byte of the
models of its kind that have one, times its size: the ratio of the
sums, so the total over a mix like theirs comes out right. A kind with
none takes the seconds per byte of every timed model, by what each costs
to draw (config.render_cost_bytes). With no model timed at all there is
nothing to go on, and the estimate says so rather than inventing one.

The render limit is held against config.render_cost_bytes alone: the
pass also reads a large STL's first bytes to tell a text one, which an
estimate of thousands of models on a share should not.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from omnichest3d.config import Config, render_cost_bytes


@dataclass(frozen=True)
class Rates:
    """Seconds per byte, by kind and over every timed model."""

    #: ext -> seconds per byte of file, from the timed models of that kind.
    by_kind: dict[str, float]
    #: Seconds per byte of what a model costs to draw, over all of them;
    #: None when no model has a time.
    overall: float | None

    @property
    def known(self) -> bool:
        return self.overall is not None


def rates(conn: sqlite3.Connection) -> Rates:
    """The library's rates, from every model with a recorded time."""
    by_kind: dict[str, float] = {}
    seconds = cost = 0.0
    rows = conn.execute(
        """
        SELECT lower(ext) AS ext, SUM(draw_seconds) AS seconds, SUM(size_bytes) AS size, COUNT(*) AS n
        FROM models
        WHERE draw_seconds IS NOT NULL AND size_bytes > 0
        GROUP BY lower(ext)
        """
    ).fetchall()
    for row in rows:
        ext = _ext(row["ext"])
        by_kind[ext] = row["seconds"] / row["size"]
        seconds += row["seconds"]
        cost += render_cost_bytes(ext, row["size"] / row["n"]) * row["n"]
    return Rates(by_kind=by_kind, overall=seconds / cost if cost else None)


@dataclass(frozen=True)
class DrawEstimate:
    #: The models asked about, and how their time was found.
    models: int
    timed: int
    from_kind: int
    from_all: int
    #: Never drawn: over the render limit (thumbnailing._over_the_limit).
    refused: int
    #: How long, in seconds; None when no model has a time to go on.
    seconds: float | None

    def said(self) -> str:
        """The time as a sentence's end: "about 2 days, 5 hours", or why
        there is none. The basis follows it wherever it is shown."""
        from omnichest3d.report.render import format_duration_in_words

        if self.seconds is None:
            return "not known yet: no model has been drawn since drawing times were first recorded"
        said = format_duration_in_words(self.seconds)
        return said if said.startswith("less") else f"about {said}"


#: What follows every estimate, so it is never read as a promise.
BASIS = "from how long these models took to draw"


def estimate(models: Iterable[Mapping], config: Config, found: Rates) -> DrawEstimate:
    """How long drawing `models` takes: rows with `ext`, `size_bytes` and
    `draw_seconds`, from whichever database holds them - a copy being
    restored carries its own times - at the rates `found`."""
    drawn: list[float] = []
    timed = from_kind = from_all = refused = count = 0
    unknown = False
    limit = config.model_limit()  # measured once for the list
    for model in models:
        count += 1
        ext = _ext(model["ext"])
        size = int(model["size_bytes"] or 0)
        cost = render_cost_bytes(ext, size)
        if limit and cost > limit:
            refused += 1
            continue
        recorded = model["draw_seconds"]
        if recorded is not None:
            seconds = float(recorded)
            timed += 1
        elif ext in found.by_kind:
            seconds = found.by_kind[ext] * size
            from_kind += 1
        elif found.overall is not None:
            seconds = found.overall * cost
            from_all += 1
        else:
            unknown = True
            continue
        drawn.append(seconds)
    if unknown:
        total = None
    else:
        workers = 1 if len(drawn) <= 1 else min(max(1, config.thumbnail_workers), len(drawn))
        total = sum(drawn) / workers
    return DrawEstimate(
        models=count, timed=timed, from_kind=from_kind, from_all=from_all, refused=refused, seconds=total
    )


def _ext(ext: str) -> str:
    return str(ext).lower().lstrip(".")
