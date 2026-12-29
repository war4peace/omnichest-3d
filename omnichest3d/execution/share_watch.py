"""A library's share that goes away while the library is added with nobody
at the screen.

**Unreadable is not gone, and neither is empty.** A share that was
unmounted leaves an empty folder, in which every file answers "no such
file". A step that believed it would count each file as deleted and take
its rows out. So while an adding runs, ShareWatch stands between the
steps and the share:

- it is the steps' Stop (`is_set`), which they ask between two items: at
  most a second after the share went, they stop as they do for a Pause;
- it is asked at each "no such file" (access_problems.watching): in that
  second, a file is gone only if the library is still there;
- after a stage, `went` says whether the share was away at any moment, or
  is another mount than at the stage's start. Then what the stage did is
  not trusted: once the share is back, the stage is run again, which does
  only what is still to be done.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from omnichest3d import library_folders

#: How often a stage's Stop asks for the share, and how often one that is
#: away is asked for again, in seconds.
LOOK_EVERY, ASK_AGAIN_EVERY = 1.0, 10.0


class ShareWatch(threading.Event):
    """Read through is_set alone, as every cancel is."""

    def __init__(self, cancel: threading.Event, path: Path, held: Callable[[], int]) -> None:
        super().__init__()
        self._cancel = cancel
        self._path = path
        #: How many packs the library is known to hold: with any, an empty
        #: folder is a share that is not mounted. Read as a stage begins.
        self._held = held
        self._packs = 0
        self._looked_at = 0.0
        self._was: tuple[int, int] | None = None
        #: Why the share was found away since the stage began, or "".
        self.why = ""

    def is_set(self) -> bool:
        if self._cancel.is_set() or self.why:
            return True
        if time.monotonic() - self._looked_at >= LOOK_EVERY:
            self.there()
        return bool(self.why)

    def there(self) -> bool:
        """Whether the library is there now. Safe in any thread."""
        found = library_folders.look(self._path, self._packs)
        self._looked_at = time.monotonic()
        if found.unavailable:
            self.why = found.why
        return not found.unavailable

    def _mount(self) -> tuple[int, int] | None:
        try:
            found = os.stat(self._path)
        except OSError:
            return None
        return found.st_dev, found.st_ino

    def wait(self, away: Callable[[str], None], back: Callable[[], None]) -> bool:  # type: ignore[override]
        """Wait until the library is there: False when stopped meanwhile.
        `away` is called with why, once, and `back` after it."""
        self._packs = self._held()
        told = False
        while not self._cancel.is_set():
            self.why = ""
            self._was = self._mount()
            if self.there():
                if told:
                    back()
                return True
            if not told:
                told = True
                away(self.why)
            self._cancel.wait(ASK_AGAIN_EVERY)
        return False

    def went(self) -> bool:
        """Whether the share was away since the stage began."""
        return bool(self.why) or not self.there() or self._mount() != self._was
