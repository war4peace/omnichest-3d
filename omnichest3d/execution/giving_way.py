"""How a pass over a library gives way to what an admin does.

A refresh is pressed, and holds its library from its start until its
covers are drawn: whatever would move a folder is refused meanwhile, with
the refresh's name. A look is started by nobody (execution/library_look.py),
so it may refuse nobody. It holds its library for one pack's writing at a
time, a *turn*, and lets go between two.

The passes a refresh and a look share - reconcile's walk, the content
index, the covers - take each step's turn from a `Way`, and are told
whether something else had the library since they last looked, when what
they read of it may no longer be so. This module holds the refresh's way,
which has the library already: every turn is its own at once, and nothing
changes behind it. The look's is webui/library_lock.py's, which knows who
else holds the library; nothing here does.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager


class Way:
    """The way of a pass whose library is its own for as long as it runs:
    an import, a command in a terminal, a test. `GivesWay`
    (webui/library_lock.py) is a look's."""

    #: Set while something waits for what the pass holds: the pass ends
    #: its turn as soon as it can, and goes on from there in the next.
    wanted: threading.Event = threading.Event()

    @contextmanager
    def turn(self) -> Iterator[bool]:
        """One step's hold of the library. False when the pass was stopped
        while it waited: nothing is held, and the pass ends."""
        yield True

    @contextmanager
    def reading(self) -> Iterator[threading.Event | None]:
        """For a step that only reads the share and writes rows, beside
        whatever moves folders: what it is to take for its Stop, or None
        when it has only its own."""
        yield None

    def mark(self) -> int:
        """A moment in the library's history, for `changed_since`."""
        return 0

    def changed_since(self, mark: int) -> bool:
        """Whether anything else has had the library since `mark`."""
        return False


#: The way of every pass that is given none.
ALONE = Way()
