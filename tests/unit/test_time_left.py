"""Every time left a job says is worded one way, and says what it is taken
over (report/render.format_time_left, pace.TIME_LEFT_BASIS). The same way
for all: Forget, the gone packs, Rename packs, compaction and a Mac's
leftovers, looked for and removed.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnichest3d.pace import TIME_LEFT_BASIS
from omnichest3d.report.render import format_time_left
from omnichest3d.webui import routes_admin_libraries
from omnichest3d.webui.cleanup_steps import compaction, macos
from omnichest3d.webui.pipeline_jobs import ProgressSnapshot, ThroughputEstimator
from omnichest3d.webui.stage_lines import stage_line
from omnichest3d.webui.templating import templates

#: 3 hours and 5 minutes.
LEFT = 3 * 3600 + 5 * 60
SAID = "3 hours, 5 minutes left based on the last 30 minutes of work"


def test_a_time_left_is_said_in_words_with_what_it_is_taken_over():
    assert format_time_left(LEFT, 1800) == SAID
    assert format_time_left(LEFT, 7200).endswith(TIME_LEFT_BASIS)
    assert format_time_left(20, 1800) == f"less than a minute {TIME_LEFT_BASIS}"


@pytest.mark.parametrize("ran", [0, 5, 1799.9, None])
def test_a_job_younger_than_half_an_hour_says_its_time_left_alone(ran):
    """"Based on the last 30 minutes of work" makes no sense of a job
    seconds old."""
    assert format_time_left(LEFT, ran) == "3 hours, 5 minutes left"


class _Jobs:
    """A job runner that keeps what it is told."""

    def __init__(self) -> None:
        self.progress: ProgressSnapshot | None = None

    def update_progress(self, progress: ProgressSnapshot) -> None:
        self.progress = progress


#: Every count any of the six reads from its job's result.
RESULT = SimpleNamespace(
    total=500, packs=120, done=120, visited=120, models=900, files=40, renamed=118, failed=[], folders=[]
)


@pytest.mark.parametrize(
    "writer",
    [
        routes_admin_libraries._ForgetProgress,
        routes_admin_libraries._GoneProgress,
        routes_admin_libraries._RenameProgress,
        compaction._CompactionProgress,
        macos._LeftoversProgress,
        macos._LeftoversLookProgress,
    ],
    ids=lambda writer: writer.__name__,
)
@pytest.mark.parametrize(
    "ran, said", [(1800.0, SAID), (60.0, "3 hours, 5 minutes left")], ids=["half an hour", "a minute"]
)
def test_each_job_says_its_time_left_with_its_basis(writer, ran, said, monkeypatch):
    monkeypatch.setattr(ThroughputEstimator, "estimate", lambda self, completed, total: (90.0, float(LEFT)))
    monkeypatch.setattr(ThroughputEstimator, "ran_seconds", lambda self: ran)
    jobs = _Jobs()

    writer(jobs)(RESULT)

    assert jobs.progress is not None and jobs.progress.rate_note == said


def _snapshot() -> ProgressSnapshot:
    return ProgressSnapshot(log_lines=(), total=500, completed=120, so_far="118 renamed", rate_note=SAID)


def _drawn(words: str) -> list[str]:
    """The Prepare tab's line of `_snapshot`: its words, its packs and
    their bar, then what it has done so far and its time left."""
    return [
        f'<div class="pipeline-lines"><span class="pipeline-line"><span class="pipeline-state">{words}</span></span>'
        '<span class="pipeline-items">Packs: 120/500 <span class="items-bar" role="progressbar" aria-valuenow="120"'
        ' aria-valuemin="0" aria-valuemax="500"><span class="items-bar-text">24%</span>'
        '<span class="items-bar-fill" style="width: 24%"><span class="items-bar-text">24%</span></span></span>'
        f' <span class="pipeline-after">118 renamed · {SAID}</span></span></div>',
    ]


def _lines(html: str, holding: str) -> list[str]:
    return [" ".join(line.split()) for line in html.splitlines() if holding in line]


def test_rename_packs_draws_it():
    page = templates.env.get_template("partials/pack_names.html").render(
        library=SimpleNamespace(id=1, label="Models"),
        names_renaming=True,
        names_job=SimpleNamespace(status="running", progress=_snapshot(), cancel_requested=False),
        csrf_token="x",
    )

    assert _lines(page, "pipeline-") == _drawn("Renaming its packs…")


def test_the_first_reading_s_forget_draws_it():
    page = templates.env.get_template("partials/import_wizard_steps.html").render(
        steps={2: "Read it"},
        step=2,
        wizard=SimpleNamespace(thumbnails=5, names=4),
        view=SimpleNamespace(
            forgetting=True, forget_job=SimpleNamespace(status="running", progress=_snapshot()), stage_of={}
        ),
        library=SimpleNamespace(id=1, label="Models", origin="settings"),
        csrf_token="x",
    )

    assert _lines(page, "pipeline-") == _drawn("Taking its first reading out of the database…")


def test_an_import_stage_draws_it():
    """The import's own (execution/library_import.ImportTracker): a stage
    counting packs, its time left after the bar as the Prepare tab's line
    draws it."""
    stage = SimpleNamespace(
        key="covers", title="Covers", status="running", total=57, completed=8, note=SAID, current=None, lines=()
    )
    view = SimpleNamespace(
        views={"covers": SimpleNamespace(state="running", word="running")},
        thumbnails_running=False,
        thumbnail_job=None,
        thumbnail_debt=0,
        lines={"covers": ()},
        line={"covers": stage_line(stage, "running", "stage-covers", [])},
    )

    page = templates.env.get_template("partials/import_stage.html").render(stage=stage, view=view)

    assert f'<span class="pipeline-after">{SAID}</span>' in page
    assert "Items: 8/57 " in page


def test_every_job_s_progress_on_a_page_is_one_line():
    """Five bars were drawn by as many templates. A job's progress is
    drawn by `_macros.html`'s progress_line, and a task in the progress
    control's panel by its second half, items_line. How far a printer is
    with a print is no job's, and is a bar of its own."""
    folder = Path(templates.env.get_template("_macros.html").filename).parent
    drawn = {
        str(path.relative_to(folder))
        for path in folder.rglob("*.html")
        if re.search(r'role="progressbar"|<progress\b', path.read_text())
    }

    assert drawn == {"_macros.html", "partials/printer_live.html"}
