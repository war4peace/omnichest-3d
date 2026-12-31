"""A stop handled as a restart: `docker stop`, Unraid's Stop or an
update, `systemctl stop`."""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from types import SimpleNamespace

from omnichest3d.webui.routes_admin_system import stop_like_a_restart


class _Runner:
    """A job slot as stop_like_a_restart sees one."""

    def __init__(self, running: bool):
        self.current = SimpleNamespace(status="running" if running else "done")
        self.cancelled = self.closed = False

    def cancel(self) -> bool:
        """Asks the job to stop; its status is the worker's to change."""
        self.cancelled = True
        return True

    def close(self) -> None:
        self.closed = True


def _slots(**running: bool) -> dict[str, _Runner]:
    names = ("pipeline", "thumbnails", "import", "categories", "print-archive", "database", "looks", "moves")
    return {name: _Runner(running.get(name.replace("-", "_"), False)) for name in names}


def test_the_resumable_jobs_stop_unpaused_every_slot_closes_and_the_workers_end():
    """Cancelled as Restart cancels them, with no pause recorded, so the
    next start resumes them, and a look as them, which the next start
    begins again; a run is not asked, and is cut off."""
    slots = _slots(thumbnails=True, pipeline=True, looks=True, moves=True)
    slots["import"] = _Runner(True)
    waited, ended = [], []

    stop_like_a_restart(
        slots, wait=lambda runners: waited.append(runners) or True, end_children=lambda: ended.append(True) or []
    )

    assert [name for name, runner in slots.items() if runner.cancelled] == ["thumbnails", "import", "looks", "moves"]
    assert waited == [[slots["import"], slots["looks"], slots["moves"], slots["thumbnails"]]]
    assert all(runner.closed for runner in slots.values())
    assert ended == [True]


def test_a_job_that_does_not_stop_in_time_is_named_and_cut_off(caplog):
    slots = _slots(thumbnails=True)
    caplog.set_level(logging.WARNING)

    stop_like_a_restart(slots, wait=lambda runners: False, end_children=lambda: [4321])

    assert "drawing thumbnails did not stop in time" in caplog.text
    assert "child process(es) 4321 would not end" in caplog.text


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_a_server_with_no_library_starts_and_a_stop_ends_it_promptly(tmp_path):
    """The real program: started as a container's image starts it, with no
    library and a log on the console as well as in its file, then sent
    SIGTERM, as `docker stop` sends it."""
    for name in ("downloads", "scratch", "config"):
        (tmp_path / name).mkdir()
    port = _free_port()
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("OMNICHEST_")},
        "OMNICHEST_STL_DL_PATH": str(tmp_path / "downloads"),
        "OMNICHEST_STL_TMP_PATH": str(tmp_path / "scratch"),
        "OMNICHEST_STL_OUT_PATH": "",
        "OMNICHEST_CONFIG_PATH": str(tmp_path / "config"),
        "OMNICHEST_LOG_FILE": str(tmp_path / "config" / "server.log"),
        "OMNICHEST_LOG_TO_STDERR": "true",
        "OMNICHEST_WEBUI_PORT": str(port),
        "OMNICHEST_BACKUP_PATH": "",
    }
    server = subprocess.Popen(
        [sys.executable, "-m", "omnichest3d", "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/login", timeout=2) as answer:
                    assert answer.status == 200
                break
            except OSError:
                assert server.poll() is None, server.stderr.read().decode()
                assert time.monotonic() < deadline, "the server did not answer"
                time.sleep(0.2)
        began = time.monotonic()
        server.send_signal(signal.SIGTERM)
        # uvicorn ends the process by raising the signal again.
        assert server.wait(timeout=30) in (0, -signal.SIGTERM)
        took = time.monotonic() - began
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
    console = server.stderr.read().decode()
    assert took < 15, took
    assert "uvicorn: Application startup complete." in console and "uvicorn.error" not in console
    assert "stopped; the next start resumes what was running" in console
    assert "stopped; the next start resumes what was running" in (tmp_path / "config" / "server.log").read_text()


def test_a_real_job_stops_at_the_item_in_hand_and_nothing_new_starts():
    """With the server's own job slots: the thumbnails' job sees the stop
    at its next item and ends, no pause recorded by anyone, and a job
    pressed in the moment left is refused."""
    import threading

    from omnichest3d.webui import activity
    from omnichest3d.webui.pipeline_jobs import PipelineJobRunner

    slots = {slot: PipelineJobRunner() for slot, _ in activity.SLOTS}
    items = []

    def draw(cancel: threading.Event) -> str:
        while not cancel.is_set():
            items.append(1)
            time.sleep(0.01)
        return "stopped at an item boundary"

    assert slots["thumbnails"].start("thumbnail_backfill", draw)
    began = time.monotonic()

    stop_like_a_restart(slots, end_children=lambda: [])

    assert time.monotonic() - began < 5
    assert slots["thumbnails"].current.status != "running"
    assert items
    assert not slots["pipeline"].start("run", lambda cancel: "never")


def test_the_requests_in_flight_get_a_bounded_wait_inside_the_stop():
    """uvicorn waits for them with no limit by default; the stop has 60
    seconds in all, and the jobs' own wait comes after it."""
    from omnichest3d.webui import forms
    from omnichest3d.webui.routes_admin_system import RESUME_WAIT_SECONDS

    config = forms.server_config(lambda scope, receive, send: None, 9791)

    assert config.timeout_graceful_shutdown == forms.REQUESTS_AT_A_STOP_SECONDS
    assert forms.REQUESTS_AT_A_STOP_SECONDS + RESUME_WAIT_SECONDS + 10 < 60
