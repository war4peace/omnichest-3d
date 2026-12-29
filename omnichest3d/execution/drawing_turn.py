"""What else draws, or reads models whole, beside the thumbnails' pass.

**One program draws at a time**. The server's pass and `omnichest3d
thumbnails` in a terminal are two processes over one list: each counted
the memory of its own workers alone, so a model that fits by itself could
run out of it beside the other's, twice, and be refused for good. `turn`
is a lock on a file beside the database, held while a pass draws. The
system lets go of it when the process ends, however it ends, so no crash
leaves it behind, and it holds between two containers of one machine. The
terminal's pass refuses while another has it; the server's, which a run
or an import starts by itself, waits.

**Check them reads models whole in the server**, beside the pass. A
worker killed for memory meanwhile may be killed for what the readers
held, so that kill is not counted as the model's own (`read_since`).
"""

from __future__ import annotations

import fcntl
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config

logger = logging.getLogger(__name__)

LOCK_FILE = "thumbnails.lock"

#: Who has the turn, as a sentence begins with them.
SERVER, TERMINAL = "The server", "A terminal"

#: How often a pass that waits asks again, and looks whether it was stopped.
_ASK_SECONDS = 0.5


class DrawnElsewhere(RuntimeError):
    """Another process is drawing thumbnails; the sentence says which."""


@contextmanager
def turn(
    config: Config,
    who: str,
    *,
    wait: bool,
    cancel: threading.Event | None = None,
    on_wait: Callable[[str], None] | None = None,
) -> Iterator[bool]:
    """Holds the turn while the block runs. With another process drawing,
    raises DrawnElsewhere, or with `wait` waits for it, `on_wait` told who;
    False when `cancel` ended the wait, and the block has no turn then.

    Where the folder takes no locks the pass goes on without one: two
    passes beside each other draw some models twice, and none wrong."""
    path = config.database_path / LOCK_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        file = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - closed below, which lets the lock go
    except OSError as exc:
        logger.warning("%s cannot be opened (%s): thumbnails are drawn without looking for another pass", path, exc)
        yield True
        return
    with file:
        said = False
        while not _taken(file, path):
            holder = _read(file) or "Another program"
            if not wait:
                raise DrawnElsewhere(f"{holder} is drawing thumbnails now.")
            if not said:
                logger.info("%s is drawing thumbnails; this pass waits until it has finished", holder)
                said = True
            if on_wait is not None:
                on_wait(holder)
            if is_cancelled(cancel):
                yield False
                return
            time.sleep(_ASK_SECONDS)
        file.seek(0)
        file.truncate()
        file.write(who)
        file.flush()
        yield True


def _taken(file, path: Path) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as exc:
        logger.warning("%s cannot be locked (%s): thumbnails are drawn without looking for another pass", path, exc)
    return True


def _read(file) -> str:
    file.seek(0)
    return file.read().strip()


_lock = threading.Lock()
_reading = 0
_read_until = float("-inf")


@contextmanager
def reading() -> Iterator[None]:
    """Check them reads models in this process while the block runs."""
    global _reading, _read_until
    with _lock:
        _reading += 1
    try:
        yield
    finally:
        with _lock:
            _reading -= 1
            _read_until = time.monotonic()


def read_since(moment: float) -> bool:
    """Whether Check them has read at any time since `moment`, by
    time.monotonic."""
    with _lock:
        return _reading > 0 or _read_until >= moment
