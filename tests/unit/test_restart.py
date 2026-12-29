"""The re-exec behind the WebUI's Restart button (webui/restart.py).

Never actually execs: `schedule_restart` takes the execv it calls, so
the whole path is exercised without replacing the process running the
suite. It takes the child-process sweep the same way, so the tests about
the exec do not kill workers the suite itself started.
"""

import importlib
import logging
import multiprocessing
import os
import signal
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import resource_tracker

from omnichest3d.webui import restart


def _no_children() -> list[int]:
    return []


def _gone(pid: int) -> bool:
    """True once `pid` has exited AND been reaped - a zombie still has a
    /proc entry, and a zombie is exactly what an unreaped child becomes."""
    return not os.path.exists(f"/proc/{pid}")


def test_the_command_is_this_interpreter_and_this_argv():
    command = restart.restart_command()
    assert command[0] == sys.executable
    assert command[2:] == sys.argv[1:]


def test_a_relative_launch_path_is_resolved_at_import_not_at_exec(monkeypatch, tmp_path):
    """The real server is launched as `.venv/bin/omnichest3d serve` - a
    relative path that only resolves from the repository root.

    Reimported under a relative argv[0] and THEN chdir'd away from it,
    which is the situation the absolutising exists for: resolving at
    exec time would work in every ordinary test and fail at the one
    moment nobody is watching. Asserting `isabs` on the suite's own argv
    proves nothing - pytest's argv[0] is already absolute.
    """
    launch_dir = tmp_path / "somewhere"
    (launch_dir / "bin").mkdir(parents=True)
    (launch_dir / "bin" / "omnichest3d").write_text("")
    monkeypatch.chdir(launch_dir)
    monkeypatch.setattr(sys, "argv", ["bin/omnichest3d", "serve"])
    reloaded = importlib.reload(restart)
    try:
        monkeypatch.chdir(tmp_path)  # as any later code in the process could
        command = reloaded.restart_command()
        assert command[1] == str(launch_dir / "bin" / "omnichest3d")
        assert command[2:] == ["serve"]
    finally:
        # Other tests read the real module-level capture.
        monkeypatch.undo()
        importlib.reload(restart)


def test_it_execs_the_rebuilt_command():
    seen = []
    done = threading.Event()

    def fake_execv(path, argv):
        seen.append((path, argv))
        done.set()

    restart.schedule_restart(delay_seconds=0, execv=fake_execv, end_children=_no_children)
    assert done.wait(timeout=5)
    path, argv = seen[0]
    assert path == sys.executable
    assert argv == restart.restart_command()


def test_a_failed_exec_leaves_the_process_running(caplog):
    """The reason this is execv rather than spawn-a-child-and-exit: a
    failure here has to be survivable. The old image is a working
    server; a spawn that failed after exiting would be nothing at all."""
    done = threading.Event()

    def broken_execv(path, argv):
        done.set()
        raise OSError("no such file")

    with caplog.at_level(logging.ERROR):
        restart.schedule_restart(delay_seconds=0, execv=broken_execv, end_children=_no_children)
        assert done.wait(timeout=5)
        for _ in range(50):
            if any("restart failed" in r.message for r in caplog.records):
                break
            threading.Event().wait(0.02)

    assert any("restart failed" in record.message for record in caplog.records)


def test_it_returns_before_the_exec_happens():
    """The response has to reach the browser first - execv never
    returns, so calling it inline would replace the process mid-request
    and the admin would see a connection reset."""
    started = threading.Event()

    def slow_execv(path, argv):
        started.set()

    restart.schedule_restart(delay_seconds=0.3, execv=slow_execv, end_children=_no_children)
    # Back immediately, with the exec still pending.
    assert not started.is_set()
    assert started.wait(timeout=5)


def test_the_children_are_ended_before_the_exec():
    """The order is the point: an exec first would leave nothing behind
    to do the ending."""
    order = []
    done = threading.Event()

    def end_children():
        order.append("end children")
        return []

    def fake_execv(path, argv):
        order.append("exec")
        done.set()

    restart.schedule_restart(delay_seconds=0, execv=fake_execv, end_children=end_children)
    assert done.wait(timeout=5)
    assert order == ["end children", "exec"]


def test_a_child_that_would_not_end_is_named_in_the_log(caplog):
    done = threading.Event()

    def fake_execv(path, argv):
        done.set()

    with caplog.at_level(logging.WARNING):
        restart.schedule_restart(delay_seconds=0, execv=fake_execv, end_children=lambda: [4242])
        assert done.wait(timeout=5)

    assert any("4242" in r.message and "would not end" in r.message for r in caplog.records)


def test_a_kept_pool_worker_and_the_resource_tracker_are_ended_and_reaped(capfd, monkeypatch):
    """The leak itself. MeshConverter and ThumbnailRenderer each keep
    exactly this: a spawn ProcessPoolExecutor that has done one job and
    is waiting for the next. Nothing about an exec reaches it - it holds
    its own call queue open - so it has to be ended from this side, and
    the resource tracker it started with it.

    The semaphores checked are THIS pool's, recorded as multiprocessing
    registers them. The test used to compare the whole of /dev/shm before
    and after, which is machine-wide: under a parallel run the other
    workers' pools create their own `sem.mp-*` entries in the same
    seconds, and it failed on semaphores that were never its own."""
    # A tracker of this test's own, so what it prints is captured here.
    resource_tracker._resource_tracker._stop()
    ours: set[str] = set()
    real_register = resource_tracker.register

    def recording(name, rtype):
        if rtype == "semaphore":
            ours.add("sem." + name.lstrip("/"))
        return real_register(name, rtype)

    # multiprocessing.synchronize.SemLock imports `register` from this
    # module at the moment it creates each named semaphore.
    monkeypatch.setattr(resource_tracker, "register", recording)
    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    try:
        worker = pool.submit(os.getpid).result(timeout=60)
        tracker = resource_tracker._resource_tracker._pid
        assert tracker is not None
        assert not _gone(worker)
        assert ours, "the pool's queues created no named semaphores to check"
        assert ours <= set(os.listdir("/dev/shm"))  # the queues' semaphores

        assert restart.end_child_processes(timeout=10) == []

        assert _gone(worker)
        assert _gone(tracker)
        assert multiprocessing.active_children() == []
        assert not (ours & set(os.listdir("/dev/shm")))
        # Released by this process, not swept up after it by the tracker,
        # which says so on stderr - a line per restart in server.stderr.log.
        assert "leaked" not in capfd.readouterr().err
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def test_a_child_that_ignores_sigterm_is_killed():
    """SIGTERM first, so a child that can exit cleanly does - then SIGKILL
    for one that will not, because a restart that leaves it running is
    the leak again."""
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    # `exec` as the target so the child needs nothing from this module: a
    # spawn child re-imports its target, and a test module is not
    # something it should have to import (webui/mesh_export._die_task).
    child = ctx.Process(
        target=exec,
        args=(
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "ready.set()\n"
            "time.sleep(60)\n",
            {"ready": ready},
        ),
    )
    child.start()
    try:
        assert ready.wait(timeout=60)

        # The production budget (CHILD_EXIT_SECONDS), not a tighter one.
        # A child that ignores SIGTERM burns the whole of it before the
        # kill, so a second here was four times faster and four times
        # tighter than anything that ever runs - and a machine running
        # this suite, a pre-check and a push hook at once missed it,
        # failing a push over a fixture's timing. What the test is about
        # is the escalation, not the size of the budget.
        assert restart.end_child_processes() == []

        assert _gone(child.pid)
        assert child.exitcode == -signal.SIGKILL
    finally:
        if child.is_alive():
            child.kill()
            child.join()


def test_a_child_that_has_exited_is_reaped_with_a_blocking_wait(monkeypatch):
    """The race a parallel run caught. A child's sentinel closes while it
    is exiting, a moment before it can be reaped, and join(0) - a
    non-blocking waitpid - reaps nothing in that gap, leaving a zombie
    across the exec. Only a positive timeout makes the reap a blocking
    waitpid, so that is what this pins: every child whose exit was seen
    is joined with one, and a survivor is not waited for."""
    import multiprocessing as mp_mod

    joined: list[tuple[str, float | None]] = []

    class Child:
        def __init__(self, name, sentinel):
            self.name, self.sentinel, self.pid = name, sentinel, hash(name) & 0xFFFF

        def terminate(self):
            pass

        def kill(self):
            pass

        def join(self, timeout=None):
            joined.append((self.name, timeout))

    reader, writer = os.pipe()
    os.close(writer)  # a sentinel that has fired: the child has exited
    blocked, never = os.pipe()  # one that never fires: a survivor
    try:
        exited, stuck = Child("exited", reader), Child("stuck", blocked)
        monkeypatch.setattr(mp_mod, "active_children", lambda: [exited, stuck])

        assert restart.end_child_processes(timeout=0.2) == [stuck.pid]
    finally:
        for fd in (reader, blocked, never):
            os.close(fd)

    assert joined == [("exited", restart._REAP_SECONDS)]
    assert restart._REAP_SECONDS > 0


def test_a_child_its_pool_has_already_reaped_counts_as_ended():
    """The race a live restart lost. The pool's manager thread reaps a
    worker the moment it dies; after that, multiprocessing's own
    `is_alive()` reports the child as running for good, because its
    waitpid gets ECHILD and that is swallowed. Asked that way, the sweep
    named a dead worker as a survivor and left the tracker unreaped.

    Reaped here by hand, exactly as the pool's thread would, so the race
    is not a race in the test."""
    ctx = multiprocessing.get_context("spawn")
    child = ctx.Process(target=exec, args=("import time\ntime.sleep(60)\n",))
    child.start()
    tracker = resource_tracker._resource_tracker._pid
    try:
        os.kill(child.pid, signal.SIGKILL)
        os.waitpid(child.pid, 0)
        assert child.is_alive()  # the lie the sweep must not believe

        assert restart.end_child_processes(timeout=10) == []

        assert _gone(tracker)
    finally:
        if child.is_alive():
            child.kill()


def test_a_failed_exec_gives_the_caller_back_what_it_took():
    """The restart route holds the library lock from the click until the
    process is replaced, so the one path where this process carries on
    living has to give it back."""
    released = threading.Event()

    def broken_execv(path, argv):
        raise OSError("no such image")

    restart.schedule_restart(
        delay_seconds=0,
        execv=broken_execv,
        end_children=_no_children,
        on_failure=released.set,
    )

    assert released.wait(timeout=5), "a server that is still up must not hold the library for ever"


def test_a_successful_exec_never_runs_the_undo():
    """It cannot: the process is gone. This pins the ordering anyway,
    because an on_failure that ran before the exec would release a lock
    the restart still needs."""
    execed = threading.Event()
    released = threading.Event()

    restart.schedule_restart(
        delay_seconds=0,
        execv=lambda path, argv: execed.set(),
        end_children=_no_children,
        on_failure=released.set,
    )

    assert execed.wait(timeout=5)
    threading.Event().wait(0.1)
    assert not released.is_set()
