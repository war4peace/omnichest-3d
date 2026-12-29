"""A live process of the tool that is not this one, for what asks whether
another process makes a run (run_state.an_omnichest3d_process)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path


def another_omnichest3d() -> subprocess.Popen:
    """Started, and known by its command line: that reads empty for a
    moment after the start, and a test that asked in that moment found no
    run. The caller ends it."""
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "omnichest3d"])
    cmdline = Path(f"/proc/{other.pid}/cmdline")
    deadline = time.monotonic() + 10
    while b"omnichest3d" not in cmdline.read_bytes() and time.monotonic() < deadline:
        time.sleep(0.01)
    return other
