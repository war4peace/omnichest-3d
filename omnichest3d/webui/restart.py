"""Restarting the server from the WebUI.

WHY THIS EXISTS. Python code reaches a running server only when the process restarts, and
so do its templates (webui/templating.py): a new template over old Python would show a
button whose route does not exist yet. The button matters under a systemd unit too
(docs/developer-notes.md, "Getting it running"), because an admin in a browser has no shell
to run systemctl from. The exec keeps the unit's main pid, so systemd never sees a restart.

HOW IT RESTARTS: os.execv, replacing this process with a fresh copy of
itself. Not spawn-a-child-and-exit, which is the obvious alternative and
is worse in the way that matters: a spawn that fails leaves NOTHING
running, and the admin who pressed the button is now looking at a dead
server with no way to press anything else. execv either succeeds - same
pid, same cwd, same inherited stdout/stderr, so a server.log the process
was launched with keeps receiving output - or it raises and the process
carries on running the old image, which is exactly where it started.
A log file the process opened for itself (OMNICHEST_LOG_FILE) is closed by the
exec, because Python marks fds non-inheritable, and reopened in append
mode by the new image - which is why the flush below covers the logging
handlers as well as the streams. The failure mode is "nothing happened", not "the server is
gone".

Two details are load-bearing:

- **argv[0] is absolutised at import**, before anything in the process
  could chdir. The observed command line is `.venv/bin/omnichest3d
  serve` - a RELATIVE path that only resolves from the repository root.
  Re-exec'ing that after a chdir would fail, and it would fail at the
  one moment nobody is watching.
- **The exec happens on a short delay, from a thread**, because execv
  never returns: calling it inside the request handler would replace the
  process before the response reached the browser, so the admin would
  see a connection reset rather than the "restarting" page.

The listening socket needs no special handling. Python marks sockets
non-inheritable (PEP 446), so it closes as part of the exec and the new
image binds fresh - there is no window in which two processes hold the
port, because there is only ever one process.

CHILD PROCESSES NEED HANDLING. The exec skips the app's lifespan shutdown, which is what
stops the kept spawn workers (webui/mesh_export.MeshConverter, webui/thumbnail_render.
ThumbnailRenderer) - and a ProcessPoolExecutor worker never notices its parent has gone: it
holds the write end of its own call queue, so it waits for work forever, and it holds the
resource tracker's pipe, so the tracker waits with it. Without that, every restart after a
3D view or an orientation save would leave one or two such processes behind, idle, until
the server was next stopped for real - and then they would carry on under PID 1. So before
the exec, `end_child_processes` ends every child this image started and waits for each one,
and stops the resource tracker the same way the interpreter does at a normal exit. Anything
a child was doing is lost, which is what a restart already means for the request that was
waiting on it.
"""

from __future__ import annotations

import logging
import multiprocessing
import multiprocessing.connection
import os
import sys
import threading
import time
from collections.abc import Callable
from multiprocessing import resource_tracker
from multiprocessing import util as multiprocessing_util

from omnichest3d.logging_setup import flush_log_handlers

logger = logging.getLogger(__name__)

# At import, deliberately. See the module docstring.
_ARGV0 = os.path.abspath(sys.argv[0])

RESTART_DELAY_SECONDS = 0.75

#: The header `GET /login` answers with: which start of the server drew
#: the answer, a value `create_app` makes (`app.state.start`), so a new
#: image has another. The page a Restart or a Restore answers with asks
#: `/login` until one of another start answers, then goes on. Any answer
#: would not do: the old image goes on answering until the exec, 0.75 s
#: after the press, and up to 15 s more while the import or the
#: thumbnail backfill finishes the item in hand, and 10 s more if a kept
#: worker will not end.
START_HEADER = "X-Server-Start"

#: How long the children get to exit after SIGTERM, and again after
#: SIGKILL. An idle worker is gone in milliseconds, and so is a busy one:
#: neither installs a SIGTERM handler. Only a process stuck in the kernel
#: (a read from a hung NFS mount) outlasts both.
CHILD_EXIT_SECONDS = 5.0


def end_child_processes(timeout: float = CHILD_EXIT_SECONDS) -> list[int]:
    """End and reap every child process this one started through
    multiprocessing, then the resource tracker. Returns the pids of any
    child that would not end, which is empty unless something is stuck.

    `multiprocessing.active_children` lists every ProcessPoolExecutor
    worker there is, so this covers pools it has never heard of. It does
    not list the resource tracker, which is started differently and
    ignores SIGTERM; the tracker exits by itself once the last worker is
    gone and its pipe is closed, and `_stop` closes this side and waits
    for it - the order an ordinary interpreter exit uses, finalizers
    first. Without the wait it would exit AFTER the exec, as a zombie
    the new image has no record of and so never reaps.

    A worker killed here breaks its pool, so if the exec then FAILS, the
    kept worker's next job comes back as a killed worker - one failed 3D
    view or re-render, after which the pool is rebuilt. A failed exec is
    already the rare case, so that is where this leaves it.
    """
    children = multiprocessing.active_children()
    for child in children:
        child.terminate()
    running = _wait_for_exit(children, timeout)
    for child in running:
        child.kill()
    left = [child.pid for child in _wait_for_exit(running, timeout)]
    survivors = set(left)
    for child in children:
        if child.pid in survivors:
            continue
        # Reaps it, unless its pool's own thread got there first - and with
        # a POSITIVE timeout, which is not a detail. _wait_for_exit watches
        # each child's sentinel, a pipe the kernel closes while the process
        # is exiting and a moment before the process can be reaped. join(0)
        # is a non-blocking waitpid, and in that gap it reaps nothing, so
        # the child outlives this as a zombie - across an exec, one the new
        # image never collects (the leak this function exists for). join(t)
        # with t > 0 waits on the sentinel, which has already fired, then
        # does a BLOCKING waitpid, which returns the instant the child is
        # reapable; if the pool's thread already reaped it, multiprocessing
        # swallows the ECHILD. Caught by a parallel test run, where load
        # widened the gap enough to see it.
        child.join(_REAP_SECONDS)
    if left:
        # A survivor still holds the tracker's pipe, so waiting for the
        # tracker would wait for the survivor. Both outlive the restart.
        return left
    try:
        # What a normal exit runs first: among others, the finalizers that
        # unlink each pool queue's named semaphores from /dev/shm and tell
        # the tracker so. Skipped, the exec strands them, and the tracker
        # unlinks them itself with a "leaked semaphore objects" warning in
        # server.stderr.log on every restart. Both calls are private, so a
        # Python upgrade could change them; that must cost a zombie or a
        # warning at worst, never the restart.
        multiprocessing_util._run_finalizers(0)
        resource_tracker._resource_tracker._stop()
    except Exception:
        logger.exception("could not stop the multiprocessing resource tracker")
    return left


#: The longest end_child_processes waits to reap one child whose exit it
#: has already seen. Never the wait itself - that returns in microseconds,
#: once the kernel finishes the exit - only a bound on it.
_REAP_SECONDS = 1.0


def _wait_for_exit(
    children: list[multiprocessing.process.BaseProcess], timeout: float
) -> list[multiprocessing.process.BaseProcess]:
    """Wait up to `timeout` in total for them to exit; return the ones
    still running.

    Asked of each child's SENTINEL, the pipe that closes when it exits,
    never of `is_alive()` or `join()`. Those reap, and the pool's own
    manager thread reaps the same child the moment it sees a worker die.
    The one that loses that race gets ECHILD from the kernel, which
    multiprocessing swallows, so it reports "still running" for a process
    that is gone. That happened on a live restart while this was being
    verified: a worker reaped in milliseconds read as a survivor, and the
    tracker was left unreaped.
    """
    pending = {child.sentinel: child for child in children}
    deadline = time.monotonic() + timeout
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        for sentinel in multiprocessing.connection.wait(list(pending), remaining):
            del pending[sentinel]
    return list(pending.values())


def restart_command() -> list[str]:
    """The argv this process would be relaunched with - `sys.executable`
    plus this process's own arguments, with argv[0] made absolute.

    Rebuilt from the real argv rather than hardcoded so a server started
    with arguments this file has never heard of keeps them."""
    return [sys.executable, _ARGV0, *sys.argv[1:]]


def schedule_restart(
    *,
    delay_seconds: float = RESTART_DELAY_SECONDS,
    execv: Callable[[str, list[str]], None] = os.execv,
    end_children: Callable[[], list[int]] = end_child_processes,
    on_failure: Callable[[], None] | None = None,
    before_exec: Callable[[], None] | None = None,
) -> None:
    """Replace this process with a fresh copy of itself, shortly.

    Returns immediately; the caller's response goes out first. `execv`
    and `end_children` are injectable so tests can prove the whole path
    without replacing, or killing the workers of, the process running
    them.

    `on_failure` runs when the exec did NOT happen, which is the one path
    where this process carries on living and has to give back what it took:
    the restart route holds the library lock from the click until the
    process is replaced, and a server that is still up must not hold it for
    ever.

    `before_exec` runs on this thread after the delay and before the
    children are ended: the restart route's wait for the jobs it stopped to
    reach an item boundary.
    """
    command = restart_command()

    def go() -> None:
        time.sleep(delay_seconds)
        if before_exec is not None:
            before_exec()
        logger.warning("restarting on admin request: %s", " ".join(command))
        # Before the flush below, so what this says reaches the log too.
        left = end_children()
        if left:
            logger.warning(
                "child process(es) %s would not end, even killed; they will outlive this restart",
                ", ".join(map(str, left)),
            )
        # Python's own buffers do not survive an exec, and the line above
        # is written immediately before one - so without this it is the
        # one line guaranteed to be missing from the log of a restart.
        # Both halves are needed: the streams for a server launched with
        # a shell redirect, and the logging handlers for one writing to
        # its own rotating file.
        flush_log_handlers()
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except (ValueError, OSError):
                pass
        try:
            execv(command[0], command)
        except OSError:
            # Still running the old image, which is a working server.
            logger.exception("restart failed; the server is still up on the previous build")
            if on_failure is not None:
                on_failure()

    threading.Thread(target=go, daemon=True, name="restart").start()
