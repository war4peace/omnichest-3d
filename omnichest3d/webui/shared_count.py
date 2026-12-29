"""One count at a time for everyone who asks for it at once.

A library's statistics take seconds to count, and the counting holds
Python's lock, so two admins who opened the page together each waited for
both counts, and a page loaded again before it was drawn started a second
beside the first. Whoever asks while a count runs is given that count's
result. Nothing is kept once it is done: the page says what the library
holds now.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable
from typing import Any, TypeVar

T = TypeVar("T")


class _Running:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.counted = False
        self.result: Any = None


class SharedCount:
    """The counts running now, each by its key. A result goes to several
    requests, so it must be one nobody changes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: dict[Hashable, _Running] = {}

    def of(self, key: Hashable, count: Callable[[], T]) -> T:
        """What `count` gives, or what the count already running under
        `key` does. One that failed is its own caller's to report: who
        waited for it counts anew."""
        while True:
            with self._lock:
                running = self._running.get(key)
                if running is None:
                    mine = self._running[key] = _Running()
                    break
            running.done.wait()
            if running.counted:
                return running.result
        try:
            mine.result = count()
            mine.counted = True
            return mine.result
        finally:
            with self._lock:
                del self._running[key]
            mine.done.set()
