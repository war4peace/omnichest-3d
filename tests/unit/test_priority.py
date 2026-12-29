"""Background priority (omnichest3d/priority.py): a library-wide pass
lowers the thread it runs in, and only that thread.

Every check reads the kernel's own answer - os.getpriority for a thread
id or a process id - rather than trusting that a call was made. The
passes themselves are checked beside their own tests: test_content_index,
test_thumbnailing (whose render workers are real spawned processes) and
test_covers.
"""

import logging
import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor

import pytest

from omnichest3d import priority
from omnichest3d.priority import BACKGROUND_NICENESS, background_priority


def niceness_of_this_thread() -> int:
    return os.getpriority(os.PRIO_PROCESS, threading.get_native_id())


def niceness_of_the_main_thread() -> int:
    return os.getpriority(os.PRIO_PROCESS, os.getpid())


def background() -> int:
    """The niceness a pass is expected at: BACKGROUND_NICENESS below the
    process's main thread - this test worker's, as the server's in the
    WebUI and the command's in the CLI."""
    return min(niceness_of_the_main_thread() + BACKGROUND_NICENESS, 19)


def in_a_thread(work):
    """Runs `work` on a thread of its own, the way the WebUI runs a job,
    and returns what it returned - or raises what it raised."""
    outcome = {}

    def run():
        try:
            outcome["value"] = work()
        except BaseException as e:  # noqa: BLE001 - re-raised below, in the test's thread
            outcome["error"] = e

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=120)
    assert not thread.is_alive()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def test_a_background_block_lowers_its_own_thread_and_not_the_main_one():
    main = niceness_of_the_main_thread()

    def work():
        before = niceness_of_this_thread()
        with background_priority():
            inside = (niceness_of_this_thread(), niceness_of_the_main_thread())
        return before, inside

    before, (inside, main_meanwhile) = in_a_thread(work)

    assert before == main
    assert inside == background() > main
    assert main_meanwhile == main


@pytest.mark.skipif(os.geteuid() != 0, reason="raising a thread back needs root's privilege")
def _may_raise_priority() -> bool:
    """Whether this process may raise a thread it lowered: root on the
    VM, not root in a container, which lacks CAP_SYS_NICE."""

    def probe():
        thread = threading.get_native_id()
        before = os.getpriority(os.PRIO_PROCESS, thread)
        os.setpriority(os.PRIO_PROCESS, thread, min(before + 1, 19))
        try:
            os.setpriority(os.PRIO_PROCESS, thread, before)
        except PermissionError:
            return False
        return True

    return in_a_thread(probe)


def test_the_thread_is_raised_back_when_the_block_ends():
    if not _may_raise_priority():
        pytest.skip("this process may not raise a thread's priority; the next test covers it")

    def work():
        with background_priority():
            pass
        return niceness_of_this_thread()

    assert in_a_thread(work) == niceness_of_the_main_thread()


def test_a_thread_that_may_not_be_raised_back_stays_lowered_and_the_pass_is_not_failed(monkeypatch, caplog):
    """An unprivileged process may lower a thread but not raise it again.
    The block still ends normally; the thread just stays where it was put,
    which is harmless because it is the pass's own thread."""
    lowered = []
    real = os.setpriority

    def unprivileged(which, who, value):
        if lowered and value < lowered[-1]:
            raise PermissionError(13, "Permission denied")
        lowered.append(value)
        real(which, who, value)

    monkeypatch.setattr(priority.os, "setpriority", unprivileged)
    caplog.set_level(logging.DEBUG, logger="omnichest3d.priority")

    def work():
        with background_priority():
            ran = True
        return ran, niceness_of_this_thread()

    ran, after = in_a_thread(work)

    assert ran and after == background()
    assert "could not raise this thread back" in caplog.text


def test_a_pass_that_cannot_be_lowered_still_runs(monkeypatch, caplog):
    def refused(which, who, value):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(priority.os, "setpriority", refused)

    def work():
        with background_priority():
            return niceness_of_this_thread()

    assert in_a_thread(work) == niceness_of_the_main_thread()
    assert "runs at normal priority" in caplog.text


def test_a_process_started_from_a_lowered_thread_is_lowered_too():
    """The mechanism the render workers rely on, with nothing of their own
    to set: a `spawn` worker takes the niceness of the thread whose pool
    started it."""

    def work():
        with background_priority():
            with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
                return pool.submit(os.getpriority, os.PRIO_PROCESS, 0).result(timeout=60)

    assert in_a_thread(work) == background()
