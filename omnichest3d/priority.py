"""Background priority for the library-wide passes.

Thumbnailing and indexing are background tasks. Here that means CPU
priority. The content index of the whole library
(execution/content_index.index_library), the thumbnail backfill
(execution/thumbnailing.generate_missing_thumbnails) and the cover
backfill (execution/covers.generate_missing_pack_covers) each run their
pass inside `background_priority()`, BACKGROUND_NICENESS below the
server, so a page someone is waiting on is served ahead of them. What
serves a person waiting is never lowered: a run, which indexes and
renders the one pack it just filed; the 3D viewer's converter; an
orientation's re-render.

**A thread's niceness is its own.** On Linux,
setpriority(PRIO_PROCESS, <thread id>) lowers that one thread and
nothing else - not the request threads beside it in the server, nor the
next job, which webui/pipeline_jobs.py starts on a thread of its own.

**What a lowered thread starts is lowered too.** A process or thread
takes the niceness of the thread that started it, so the backfill's
render workers - `spawn` processes its pool starts from the backfill's
thread - and a video cover's ffmpeg run at the same priority as the pass
that wanted them, with nothing of their own to set.

**Not I/O priority.** The shares reach this process over NFS (the VM) or
through Unraid's FUSE layer (the Docker app). Neither puts these reads in
a local block-device queue that `ionice` would rank.

**Inside a container, `nice` ranks only the container's own work**: the
WebUI ahead of the renderers and the hashing thread, which is what is
wanted. Ranking the container against the server's other containers is
Docker's CPU shares, the template's business.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Iterator

logger = logging.getLogger(__name__)

#: How far below the server a background pass runs. 10 is what `nice`
#: itself defaults to; at it a busy CPU gives the pass about a tenth of
#: what it gives a request.
BACKGROUND_NICENESS = 10

#: The lowest priority Linux has.
_LOWEST = 19


@contextlib.contextmanager
def background_priority() -> Iterator[None]:
    """Runs the block with the calling thread BACKGROUND_NICENESS below
    the process's main thread, and raises it back on the way out.

    Raising it back needs a privilege the process may not have: root has
    it (the VM's service runs as root), an unprivileged user does not.
    Without it the thread stays lowered until it ends, which every
    caller's thread soon does - a WebUI job's thread is its own, and the
    CLI's process ends with the pass.

    A failure to lower is logged and the pass goes on at normal priority:
    being in the background is a courtesy to the pages, never a reason
    for the work not to happen.
    """
    thread = threading.get_native_id()
    try:
        before = os.getpriority(os.PRIO_PROCESS, thread)
        # The main thread's id is the process's: the niceness the server
        # was started at, which a thread of its own may already be below.
        target = min(os.getpriority(os.PRIO_PROCESS, os.getpid()) + BACKGROUND_NICENESS, _LOWEST)
        lowered = before < target
        if lowered:
            os.setpriority(os.PRIO_PROCESS, thread, target)
    except OSError as e:
        logger.warning("could not lower this pass to background priority (%s); it runs at normal priority", e)
        lowered = False
    try:
        yield
    finally:
        if lowered:
            try:
                os.setpriority(os.PRIO_PROCESS, thread, before)
            except OSError as e:
                # Every pass in a container: no fault, so not at the level
                # the log is kept at.
                logger.debug("could not raise this thread back from background priority (%s)", e)
