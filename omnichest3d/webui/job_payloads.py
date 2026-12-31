"""What a job tells the pages about itself.

A job a page starts for a library carries a `ForLibrary` as its payload
(`JobState.payload`): the library it is for, and what that library was
called when the job started. Every page that draws a job asks the job,
`JobState.library` or `JobState.folder_id`, never the payload's
attributes by name: the library's tab and its greyed buttons, a clean-up
step's page, the wizard, the second press's notice and the progress
control. A payload of any other class is a job for no library.

Three jobs have one fact more that a page reads, each a subclass: a
forget's `again`, the renames' `result`, a thumbnail pass's own Pause
(`pausing`). The pages ask for those by the subclass.

Four payloads name no library: the pre-check's `DryRunReport` and a
finished backfill's `ThumbnailPasses`, results kept to be acted on and
drawn, what the Categories page does, which is every library's
(`CategoryRename`, `CategoryMerge`), and a move of packs from one library
to another (`MovingPacks`).

It imports nothing of the WebUI's, so the progress control
(webui/activity.py), which the routes that build these import, can ask
for the subclasses.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from omnichest3d.execution.category_folders import quoted

if TYPE_CHECKING:
    from omnichest3d.execution.merge_categories import Merged
    from omnichest3d.execution.move_packs import Progress
    from omnichest3d.execution.rename_category import Renamed
    from omnichest3d.execution.rename_packs import RenameResult
    from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult


@dataclass(frozen=True)
class ForLibrary:
    """The library a job is for: its id, and its label as it was when the
    job started. The progress control and the second press's notice give
    the library the name it has now (activity.labels), and this one only
    to a library no longer listed (a forget that removed it)."""

    folder_id: int
    label: str


@dataclass(frozen=True)
class Refreshing(ForLibrary):
    """A library's import once it has been added: its refresh. The
    progress control and the second press's notice say *Refreshing*
    where a first adding's say *Adding*."""


@dataclass(frozen=True)
class Forgetting(ForLibrary):
    """A library's forget (execution/forget_library.py)."""

    #: Forgotten to be read again, its first reading under review (the
    #: review's Read it again; forget_refusal's `again`): the import
    #: follows in the same slot, and the pages say it is cleared to be
    #: read again, not forgotten.
    again: bool = False


@dataclass(frozen=True)
class Renaming(ForLibrary):
    """A library's packs renamed by its switches (execution/rename_packs.py)."""

    #: What it did, once it has ended: the Pack names page and the wizard
    #: draw it.
    result: RenameResult | None = None


@dataclass(frozen=True)
class CategoryRename:
    """A category given another name, in every library that has it
    (execution/rename_category.py)."""

    old: str
    new: str
    #: What it did, once it has ended: the Categories page draws it.
    result: Renamed | None = None
    #: Whether folders not in the library yet become packs after it.
    adds: bool = False

    @property
    def stops(self) -> str:
        """When Stop takes effect, under the button."""
        return f"it stops before the next library{' or folder' if self.adds else ''}."

    @property
    def words(self) -> str:
        return f"Renaming “{self.old}” to “{self.new}”"


@dataclass(frozen=True)
class CategoryMerge:
    """Categories made one, in every library that has any of them
    (execution/merge_categories.py)."""

    names: tuple[str, ...]
    target: str
    #: What it did, once it has ended: the Categories page draws it.
    result: Merged | None = None

    stops = "it stops after the current pack."

    @property
    def words(self) -> str:
        return f"Merging {quoted(self.names)} into “{self.target}”"


@dataclass(frozen=True)
class MovingPacks:
    """A move of packs to another library (webui/pack_mover.py). How far it
    is is its thread's own `progress`, which every reader asks as it is."""

    move_id: int
    #: *Moving 10 packs to “Models”*.
    words: str
    progress: Progress = field(compare=False)
    #: Stop was pressed, not Pause.
    ending: threading.Event = field(default_factory=threading.Event, compare=False)

    @property
    def waits_for(self) -> str | None:
        return self.progress.waits_for


@dataclass(frozen=True)
class ThumbnailPass(ForLibrary):
    """What the backfill renders now: one library's thumbnails. That
    library's tab draws the job's progress as its own, and its *Pause
    thumbnails* sets `stop`: the pass ends after the current model, and the
    backfill goes on to the next library started."""

    stop: threading.Event = field(default_factory=threading.Event, compare=False)

    @property
    def pausing(self) -> bool:
        """Its library's Pause was pressed and the pass is finishing the
        models in hand: the job's own cancel is not set by it, so the
        progress control asks this as well."""
        return self.stop.is_set()


@dataclass(frozen=True)
class LibraryThumbnails:
    """One library's pass, as a finished backfill reports it."""

    label: str
    result: ThumbnailBackfillResult
    elapsed: float
    #: Ended by its own tab's Pause, the backfill going on without it.
    paused: bool
    #: Its library, whose tab's Thumbnails stage draws it
    #: (webui/stage_lines.py).
    folder_id: int | None = None
    #: Its own log, the last lines and how many it wrote in all: the
    #: job's is the last pass's, another library's.
    log_lines: tuple[str, ...] = ()
    log_lines_total: int = 0

    @property
    def said(self) -> str:
        """Its line in the report: *Models: rendered 527 thumbnails across
        6,842 models.*"""
        result = self.result
        if result.away:
            return f"{self.label}: {result.stopped() or ' '.join(result.away)}"
        thumb_word = "thumbnail" if result.rendered_count == 1 else "thumbnails"
        model_word = "model" if result.processed_models == 1 else "models"
        rendered = f"rendered {result.rendered_count:,} {thumb_word} across {result.processed_models:,} {model_word}"
        return f"{self.label}: paused after it {rendered}." if self.paused else f"{self.label}: {rendered}."

    @property
    def took(self) -> str | None:
        """How long it took and how fast, None when it drew nothing. The
        live estimate disappears with the progress panel, and "how long
        did that take, and how fast" is the first thing asked of a run
        that took hours."""
        # Here, not at the top: report.render reaches the WebUI's polling.
        from omnichest3d.report.render import format_duration_coarse

        if not self.result.processed_models:
            return None
        return (
            f"Took {format_duration_coarse(self.elapsed)}, "
            f"{self.elapsed / self.result.processed_models:.1f}s per model."
        )


@dataclass(frozen=True)
class ThumbnailPasses:
    """A finished backfill's payload: what each library's pass did. The
    progress control quotes it a line per library (webui/activity.py's
    _finished): the report's first lines are its first library's alone."""

    passes: tuple[LibraryThumbnails, ...] = ()

    @property
    def skipped_count(self) -> int:
        """For the panel's link to the files it could not do."""
        return sum(one.result.skipped_count for one in self.passes)
