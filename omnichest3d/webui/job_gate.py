"""The thumbnails wait while a category is renamed or merged, and go on
after it.

A model drawn while its pack's folder moves is drawn twice; a merge moves
thousands of packs while every worker draws. So the backfill asks this
gate before each library's pass, and what moves the folders closes it
first: the pass in hand ends as a Pause ends one, the models being drawn
given their ten seconds (thumbnailing.PAUSE_WAIT_SECONDS), and the job
stays where it is, with what it has tried, until the gate opens.

Not an admin's Pause: nothing is recorded, and no library is held. A
restart meanwhile leaves the backfill `running`, for the next start to
pick up (webui/resume.py).

Every slot has one (PipelineJobRunner.gate), and the thumbnails' job is
the only one that asks its own.
"""

from __future__ import annotations

import threading

#: How often a wait looks at its own Stop.
_LOOK_SECONDS = 0.2


class JobGate:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        #: Why it is closed, as `library_lock` names it, or None.
        self._closed_for: str | None = None
        self._passing = False
        #: Set while it is closed: what a pass reads as its Stop.
        self.closing = threading.Event()

    @property
    def closed_for(self) -> str | None:
        with self._changed:
            return self._closed_for

    def close(self, why: str, cancel: threading.Event) -> bool:
        """Close it and wait until no pass goes on: True, or False when
        `cancel` is set first, the gate then open again."""
        with self._changed:
            self._closed_for = why
            self.closing.set()
            while self._passing:
                if cancel.is_set():
                    self._open()
                    return False
                self._changed.wait(_LOOK_SECONDS)
            return True

    def open(self) -> None:
        with self._changed:
            self._open()

    def _open(self) -> None:
        self._closed_for = None
        self.closing.clear()
        self._changed.notify_all()

    def enter(self, cancel: threading.Event) -> bool:
        """Begin a pass, once the gate is open: True, or False when
        `cancel` is set first."""
        with self._changed:
            while self._closed_for is not None:
                if cancel.is_set():
                    return False
                self._changed.wait(_LOOK_SECONDS)
            self._passing = True
            return True

    def leave(self) -> None:
        with self._changed:
            self._passing = False
            self._changed.notify_all()
