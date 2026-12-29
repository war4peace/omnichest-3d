"""Each clean-up step's own module: what varies from step to step - what
its body draws from its record, and what its look and its action run.
The frame they all share is webui/cleanup_frame.py; their declarations
are webui/cleanup.py's STEPS; their routes are
webui/routes_cleanup.py's.

`PAGES` lists every step, in STEPS' order: a step declared and not
listed here, or listed out of order, stops the program as it starts.
"""

from __future__ import annotations

from omnichest3d.webui import cleanup
from omnichest3d.webui.cleanup_frame import StepPage
from omnichest3d.webui.cleanup_steps import archives, compaction, duplicates, extensions, junk, macos, windows_names

PAGES: dict[str, StepPage] = {
    page.step.key: page
    for page in (
        archives.PAGE,
        extensions.PAGE,
        junk.PAGE,
        macos.PAGE,
        compaction.PAGE,
        duplicates.COPIES,
        duplicates.PAIRS,
        windows_names.PAGE,
    )
}

# Every step, in STEPS' order, and each the step it says it is.
if list(PAGES) != [step.key for step in cleanup.STEPS]:
    raise RuntimeError(f"cleanup_steps.PAGES is not every step in cleanup.STEPS' order: {list(PAGES)}")
if any(page.step is not cleanup.STEP[key] for key, page in PAGES.items()):
    raise RuntimeError("a page of cleanup_steps.PAGES is not the step it is listed as")
