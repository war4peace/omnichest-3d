"""Each stage of a library's reading, drawn as the Prepare tab's line.

A stage on a library's tab, and a step on the Add a library page, draws
the line `_macros.html`'s `progress_line` draws for a job: its state,
*Processing…* while it runs, then *Done.*, *Paused.*, *Stopped.* or
*Failed.*; its items, counted with a bar; a click on either opening its
log; and once it has ended, an (i) whose Summary is what the stage said.
Every job's progress has this one look.

**A stage's log** is the items it went through, the last 500, which the
import keeps in memory as it goes (`ImportTracker.log`): the same import
begun again, after its review or Resume, keeps it, and a restart or the
next import drops it, as a restart drops a job's.

**The Thumbnails stage** is the thumbnail backfill's while it draws this
library: its models counted with the bar, then the time left and when it
would finish, and its log with the time each model took. Once the backfill
has ended, its (i) holds what it did here: the models it read, the
thumbnails drawn, those that got none, and how long it took. While it is
not drawing this library, its line says how many models wait, and why.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from urllib.parse import urlencode

from omnichest3d.execution.library_import import (
    BACKGROUND,
    DONE,
    FAILED,
    PAUSED,
    PENDING,
    REVIEW,
    RUNNING,
    STOPPED,
    StageState,
)
from omnichest3d.webui.job_payloads import ThumbnailPasses

#: A stage's state, in the words of the Prepare tab's line.
STATE_WORDS = {
    PENDING: "Waiting.",
    REVIEW: "Waits for your review.",
    RUNNING: "Processing…",
    DONE: "Done.",
    STOPPED: "Stopped.",
    PAUSED: "Paused.",
    FAILED: "Failed.",
    # A thumbnail stage that owes models while no backfill draws it.
    BACKGROUND: "Waiting.",
}


@dataclass(frozen=True)
class StageLine:
    """One stage's line, in what `progress_line` reads."""

    state: str
    running: bool = False
    completed: int = 0
    total: int | None = None
    log_lines: tuple[str, ...] = ()
    log_lines_total: int = 0
    current: str | None = None
    #: After the bar while it runs: the time left, and when it would
    #: finish, an instant in UTC each page writes in its reader's clock.
    time_left: str | None = None
    finishes_at: str | None = None
    #: In the items' place when it counts none: *1 model pending.*
    words: str = ""
    #: The (i)'s whole tooltip, or "".
    summary: str = ""
    #: A failed stage's error, under its line.
    error: str | None = None


def summary_id(key: str) -> str:
    return f"pipeline-summary-{key}"


def _tooltip(key: str, body: str) -> str:
    return f'<span class="help-text pipeline-summary" id="{summary_id(key)}" role="tooltip">{body}</span>'


def _said(key: str, lines: list[str]) -> str:
    """The (i) of a stage that has ended: what it said, a paragraph a
    line."""
    if not lines:
        return ""
    return _tooltip(key, "".join(f'<span class="help-para">{escape(line)}</span>' for line in lines))


def stage_line(
    stage: StageState, state: str, key: str, lines: list[str], log: tuple[tuple[str, ...], int] = ((), 0)
) -> StageLine:
    """Every stage but the thumbnails': `state` is the one the page draws
    it in (routes_admin_libraries._stage_view), `lines` what it said
    (library_import.shown_lines), `log` its log while the import that
    wrote it is still held in memory."""
    running = stage.status == RUNNING
    failed = state == FAILED
    return StageLine(
        state=STATE_WORDS.get(state, state),
        running=running,
        completed=stage.completed,
        total=stage.total,
        log_lines=log[0],
        log_lines_total=log[1],
        current=stage.current if running else None,
        time_left=stage.note if running else None,
        summary="" if running or failed else _said(key, lines),
        error="\n".join(lines) if failed and lines else None,
    )


def _pending(owed: int) -> str:
    """*28,640 models pending*."""
    return f"{owed:,} model{'' if owed == 1 else 's'} pending"


def thumbnail_line(
    stage: StageState,
    state: str,
    key: str,
    *,
    job,
    drawing: bool,
    owed: int,
    waiting_for: str | None,
    folder_id: int,
) -> StageLine:
    """The Thumbnails stage's line. `job` is the backfill as this
    library's tab is shown it (routes_admin_libraries._library_context's
    `thumbnail_job`), `drawing` whether it draws this library now, `owed`
    the models still owed a first try, and `waiting_for` the library it
    draws while this one waits its turn."""
    if drawing and job is not None and job.progress is not None:
        p = job.progress
        return StageLine(
            state=STATE_WORDS[RUNNING],
            running=True,
            completed=p.completed,
            total=p.total,
            log_lines=p.log_lines,
            log_lines_total=p.log_lines_total,
            current=p.current,
            time_left=p.time_left,
            finishes_at=p.finishes_at,
        )
    if stage.status != BACKGROUND:
        # Not handed to the backfill yet: the import has still to reach it.
        return StageLine(state=STATE_WORDS.get(state, state))
    words = ""
    if state != DONE and owed:
        words = _pending(owed) + (f" until the thumbnails of “{waiting_for}” are done." if waiting_for else ".")
    done_here = _pass_of(job, folder_id)
    # What the import said as it handed them off is not drawn: true while
    # the backfill ran, it said so beside Done. on one library.
    summary = _tooltip(key, _pass_table(done_here, skipped_link(job, folder_id))) if done_here is not None else ""
    # The log is this library's pass's own, never the job's: that is the
    # last pass's, and may be another library's.
    return StageLine(
        state=STATE_WORDS.get(state, state),
        log_lines=done_here.log_lines if done_here is not None else (),
        log_lines_total=done_here.log_lines_total if done_here is not None else 0,
        words=words,
        summary=summary,
        error=(done_here.result.stopped() or None) if done_here is not None else None,
    )


def skipped_link(job, folder_id: int) -> str:
    """The models an ended backfill drew no thumbnail for in one library,
    and why: the failures it recorded between its start and its end, less
    any model tried again since."""
    scope = {"since": job.started_at, "until": job.finished_at or "", "library": folder_id}
    return f"/admin/thumbnails/skipped?{urlencode(scope)}"


def _pass_of(job, folder_id: int):
    """What an ended backfill did in this library, or None: it drew
    nothing here, or it has not ended. One that failed has this payload
    where a library went while it drew."""
    if job is None or job.status == "running" or not isinstance(job.payload, ThumbnailPasses):
        return None
    return next((one for one in job.payload.passes if one.folder_id == folder_id), None)


def _pass_table(done, link: str) -> str:
    """The (i)'s Summary of one library's pass, a row a count: the models
    read, the thumbnails drawn, those that got none, linked to which and
    why, and how long it took."""
    result = done.result
    skipped = f"{result.skipped_count:,}"
    rows = [
        ("Models read", escape(f"{result.processed_models:,}")),
        ("Thumbnails drawn", escape(f"{result.rendered_count:,}")),
        ("No thumbnail", f'<a href="{escape(link)}">{skipped}</a>' if result.skipped_count else skipped),
    ]
    if done.took:
        rows.append(("Took", escape(done.took.removeprefix("Took ").removesuffix("."))))
    cells = "".join(f"<tr><th>{label}</th><td>{value}</td></tr>" for label, value in rows)
    return f'<table class="report-table report-table-kv pipeline-summary-table"><tbody>{cells}</tbody></table>'
