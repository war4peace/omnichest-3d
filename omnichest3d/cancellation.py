"""A long job's stop signal, and the one rule about where it may be
checked.

WHY A SIGNAL AND NOT AN INTERRUPT. Every job the WebUI can start - the
thumbnail backfill, the cover backfill, reconcile, a run, a pre-check, a
tidy-up - is a loop over items, and every one of them already commits each
item as it finishes. That is what makes them safe to interrupt at all:
the module docstrings say so, and the resume behaviour is tested. So
stopping one needs no unwinding and no rollback. It needs the loop to be
told, between two items, not to start the next one.

`threading.Event` because that is what a WebUI job already is: a daemon
thread started by webui/pipeline_jobs.py, with a request handler on the
other side wanting to set a flag it will read. The CLI passes nothing and
gets the same behaviour it always had.

**THE RULE: a cancel is checked between units, never inside one.** The
execution layer's guarantees are per-unit, and a check placed inside a
unit would be the one thing that could leave a half-done one behind. In
execution/runner.py that rule is not a style preference but the whole
safety argument: the check sits at the top of the per-unit block, above
the `mkdir`, so a unit is either untouched (its source still in stl_dl,
nothing in stl_tmp or stl_out) or fully accepted. There is no third
state, because the block is never entered part-way.

The cost of that rule is that a cancel arriving mid-item waits for the
item - about two minutes for the largest real archive, and up to a
90-second model render. That is the right trade, and the Stop button says
so rather than pretending the stop is instant.

Where each loop puts its check, and why, is documented at the check
itself. Two shapes exist and the difference is the price of one item:
where an item is cheap (a cover decode is ~12 ms, a reconcile pack is a
stat walk) the check is at the TOP of the loop, which reads as "do not
start another one"; where an item is expensive (a model render is ~0.8 s
and can be 90) it is at the BOTTOM, after the result has been recorded,
so a cancel never throws away a render that had already finished.
"""

from __future__ import annotations

import threading


def is_cancelled(cancel: threading.Event | None) -> bool:
    """Whether the caller has asked this job to stop.

    Takes the Event-or-None rather than a bool so the None case - every
    CLI invocation, and every test that does not care - lives here once
    instead of at each of the checks.
    """
    return cancel is not None and cancel.is_set()
