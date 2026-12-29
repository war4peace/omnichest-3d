"""What the Libraries page counts over a whole library, kept for a moment
while the page polls.

Two of the page's numbers are counts over every row a library has: what
its thumbnails are still owed (`thumbnail_debt`, every model) and how far
its content index reaches (`content_index_coverage`, every file). At one
library that is 308 ms and 57 ms, and the page asked for both on every
3-second poll while anything ran in the import's slot - a renaming, a
forget, another library's import - so an open tab spent about a tenth of
a core on numbers that job does not change.

While the page will poll again, a count under MAX_AGE seconds old is
used as it is. The render that stops the polling counts afresh, so the
page that settles is exact; a full page load with nothing running does
too. In memory, one per app, because a count is only worth keeping for
as long as somebody is watching it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from typing import TypeVar

T = TypeVar("T")


class LibraryCounts:
    #: How old a count may be on a page that is still polling. Ten polls.
    MAX_AGE = 30.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._kept: dict[Hashable, tuple[float, object]] = {}

    def count(self, key: Hashable, compute: Callable[[], T], *, polling: bool) -> T:
        """`compute()`, or the value it gave under MAX_AGE seconds ago
        when `polling` - the page will ask again in three seconds."""
        now = self._clock()
        if polling:
            with self._lock:
                kept = self._kept.get(key)
            if kept is not None and now - kept[0] < self.MAX_AGE:
                return kept[1]  # type: ignore[return-value]
        value = compute()
        with self._lock:
            self._kept[key] = (now, value)
        return value
