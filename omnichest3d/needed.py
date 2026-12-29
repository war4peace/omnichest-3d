"""What the tool needed and did not have. A dismissed warning comes back
each time the missing thing is needed again.

The top bar's warnings (webui/tool_warnings.py) say what the tool lacks,
and an admin can dismiss one. The code that meets the lack - an archive
program that is not installed, Spoolman that does not answer, a change in
a library nothing was watching - runs below the WebUI, in Prepare, a run,
a clean-up or a refresh. It says so here, by the warning's key, and the
running server listens and brings the warning back. Nothing listens in a
command-line run, and nothing is remembered.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

#: The keys of the warnings, or how each begins.
SPOOLMAN = "spoolman"
ARCHIVE_PROGRAM = "archive_program:"
LIBRARY_WATCH = "library_watch:"

_listener: Callable[[str], None] | None = None


def listen(listener: Callable[[str], None] | None) -> None:
    """Have `listener` told each key from now on; None for nobody."""
    global _listener
    _listener = listener


def tell(key: str) -> None:
    """What `key`'s warning is about was needed and missing. Never raises:
    the work that needed it goes on as it would."""
    listener = _listener
    if listener is None:
        return
    try:
        listener(key)
    except Exception:
        logger.exception("the warning %s could not be brought back", key)
