"""When a printer's print history is read by itself, and when it is not
(webui/printer_history.py).

The looks are made by hand and the clock is moved by hand; what is read of
a printer is tests/unit/test_print_runs.py's subject, so here it is only
counted.
"""

from __future__ import annotations

import threading
import time

import pytest

from omnichest3d.execution.print_runs import PrinterOutcome
from omnichest3d.moonraker import PrinterStatus
from omnichest3d.webui import printer_history
from omnichest3d.webui.printer_glance import PrinterGlance, Reading
from omnichest3d.webui.printer_history import PrinterHistories

OFF = Reading(unreachable=True)
IDLE = Reading(PrinterStatus("ready", state="standby"))


def _printing(seconds=600.0, file="a.gcode", state="printing") -> Reading:
    return Reading(PrinterStatus("ready", state=state, filename=file, print_seconds=seconds))


def _over(seconds=900.0, file="a.gcode", state="complete") -> Reading:
    return _printing(seconds, file, state)


class _Bench:
    """The histories, with their clock and what was read."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.read: list[int] = []
        #: What the next readings find: a trouble, "" for none.
        self.trouble = ""
        self.histories = PrinterHistories(None, clock=lambda: self.now)

    def look(self, reading: Reading, *, after: float = 5.0, printer: int = 1, url: str = "http://a") -> int:
        """One look, `after` seconds on. How many histories it had read."""
        self.now += after
        before = len(self.read)
        self.histories.seen({"id": printer, "name": "V-Core", "url": url, "key": None}, reading)
        self.settle()
        return len(self.read) - before

    def settle(self) -> None:
        for _ in range(500):
            if not self.histories._readers:
                return
            time.sleep(0.01)
        raise AssertionError("a history is still being read")


@pytest.fixture
def bench(monkeypatch):
    bench = _Bench()

    def read(config, printer_id):
        bench.read.append(printer_id)
        return PrinterOutcome("V-Core", error=bench.trouble or None)

    monkeypatch.setattr(printer_history, "read_printer_history", read)
    return bench


def test_a_printer_that_comes_on_is_read_once(bench):
    """The first time it answers since the server started, and every time
    it answers after it was off."""
    assert bench.look(OFF) == 0
    assert bench.look(IDLE, after=60) == 1
    assert [bench.look(IDLE) for _ in range(5)] == [0] * 5
    assert bench.look(OFF) == 0
    # One that answers with no use, such as a 401, is no more seen than one
    # that is off.
    assert bench.look(Reading(error="/server/info answered HTTP 401"), after=60) == 0
    assert bench.look(IDLE, after=60) == 1


def test_a_print_that_ends_is_read_at_the_look_after(bench):
    """Moonraker writes the end down a moment after Klipper says it."""
    bench.look(_printing(10))
    assert bench.look(_printing(20)) == 0
    assert [bench.look(_over()) for _ in range(4)] == [0, 1, 0, 0]


@pytest.mark.parametrize(
    "then",
    [
        _over(state="cancelled"),
        _over(state="error"),
        IDLE,
        Reading(PrinterStatus("shutdown")),
        _printing(5, "b.gcode"),  # another file on the bed already
        _printing(5),  # the same file, begun again
    ],
    ids=["cancelled", "error", "idle", "shutdown", "another file", "begun again"],
)
def test_however_a_print_ends_its_history_is_read(bench, then):
    bench.look(_printing(600))

    assert (bench.look(then), bench.look(then)) == (0, 1)


def test_a_print_that_came_and_went_between_two_looks_is_read(bench):
    bench.look(_over(900))
    assert bench.look(_over(900)) == 0

    assert (bench.look(_over(40)), bench.look(_over(40))) == (0, 1)
    bench.look(IDLE)
    assert (bench.look(_over(40)), bench.look(_over(40))) == (0, 1)


def test_a_print_under_way_is_not_read_whatever_the_connection_did(bench):
    """Nothing has ended, and the printer is busy with the print."""
    bench.look(_printing(600))

    assert bench.look(OFF) == 0
    assert bench.look(_printing(700), after=60) == 0
    assert bench.look(_printing(700, state="paused")) == 0
    assert bench.look(_printing(9000), after=printer_history.OUT_OF_SIGHT * 10) == 0
    assert bench.look(_printing(9005)) == 0


def test_a_printer_nobody_looked_at_for_a_while_is_read_at_once(bench):
    """A print may have come and gone unseen."""
    bench.look(IDLE)

    assert bench.look(IDLE, after=printer_history.OUT_OF_SIGHT) == 0
    assert bench.look(IDLE, after=printer_history.OUT_OF_SIGHT + 1) == 1


def test_another_address_is_another_printer(bench):
    bench.look(IDLE)

    assert bench.look(IDLE, url="http://b") == 1
    assert bench.look(IDLE, url="http://b") == 0


def test_a_printer_in_use_again_is_read_at_its_next_answer(bench):
    """Also when it was retired for a moment only."""
    bench.look(IDLE)
    bench.histories.again(1)

    assert (bench.look(OFF), bench.look(IDLE, after=60)) == (0, 1)


def test_a_history_that_cannot_be_read_is_not_asked_for_at_every_look(bench):
    """Its page says why, and it is tried again every ten minutes, or when
    the printer gives it a reason."""
    bench.trouble = "/server/history/list answered HTTP 500"
    assert bench.look(IDLE) == 1
    assert bench.histories.trouble(1, "http://a", None) == bench.trouble
    looks = int(printer_history.TRIED_AGAIN_AFTER // 5)

    assert sum(bench.look(IDLE) for _ in range(looks - 1)) == 0
    assert bench.look(IDLE) == 1
    bench.look(_printing(600))
    assert (bench.look(_over()), bench.look(_over())) == (0, 1)
    # Another address's is not this one's, and one that is off has none: it
    # is read when it comes on.
    assert bench.histories.trouble(1, "http://b", None) == bench.histories.trouble(2, "http://a", None) == ""
    bench.look(OFF)
    assert bench.histories.trouble(1, "http://a", None) == ""
    bench.trouble = ""
    assert bench.look(IDLE, after=60) == 1
    assert bench.histories.trouble(1, "http://a", None) == ""


def test_a_reading_that_breaks_is_told_and_tried_again(bench, monkeypatch, caplog):
    def broken(config, printer_id):
        raise OSError("disk I/O error")

    monkeypatch.setattr(printer_history, "read_printer_history", broken)
    bench.look(IDLE)

    assert "its log says why" in bench.histories.trouble(1, "http://a", None)
    assert "disk I/O error" in caplog.text
    with bench.histories.held([1], wait=0.0) as held:
        assert held  # and it is let go of


def test_a_hundred_printers_seen_together_are_read_a_few_at_a_time(bench, monkeypatch):
    at_once, most, lock = [0], [0], threading.Lock()

    def slow(config, printer_id):
        with lock:
            at_once[0] += 1
            most[0] = max(most[0], at_once[0])
        time.sleep(0.005)
        with lock:
            at_once[0] -= 1
            bench.read.append(printer_id)
        return PrinterOutcome("x")

    monkeypatch.setattr(printer_history, "read_printer_history", slow)
    for n in range(100):
        bench.histories.seen({"id": n, "name": str(n), "url": "http://a", "key": None}, IDLE)
    bench.settle()

    assert sorted(bench.read) == list(range(100))
    assert most[0] <= printer_history.READ_AT_ONCE


def test_a_print_that_ends_while_its_printer_is_read_is_read_after(bench, monkeypatch):
    reading, finish = threading.Event(), threading.Event()

    def slow(config, printer_id):
        bench.read.append(printer_id)
        reading.set()
        finish.wait(5)
        return PrinterOutcome("x")

    monkeypatch.setattr(printer_history, "read_printer_history", slow)
    printer = {"id": 1, "name": "V-Core", "url": "http://a", "key": None}
    bench.histories.seen(printer, _printing(600))
    assert reading.wait(5)
    bench.now += 5
    bench.histories.seen(printer, _over())
    bench.histories.seen(printer, _over())
    assert bench.read == [1]  # never two of one printer at once
    with bench.histories.held([2, 1], wait=0.01) as held:
        assert not held
    finish.set()
    bench.settle()

    assert bench.look(_over()) == 1
    with bench.histories.held([1, 2, 1], wait=0.0) as held:
        assert held


def test_every_fresh_reading_of_the_glance_is_seen_and_no_shared_one(monkeypatch):
    from omnichest3d import library_db
    from omnichest3d.webui import printer_glance

    now, seen = [1000.0], []
    monkeypatch.setattr(printer_glance, "_read", lambda printer: IDLE)
    glance = PrinterGlance(
        clock=lambda: now[0], on_reading=lambda printer, reading: seen.append((printer["id"], reading))
    )
    printer = {
        "id": 7, "name": "V-Core", "moonraker_url": "http://a", "moonraker_key": None,
        "status": library_db.IN_USE, "monitoring_enabled": 1,
    }

    glance.look(printer)
    glance.look(printer)
    assert seen == [(7, IDLE)]
    now[0] += 6
    glance.look(printer)
    assert len(seen) == 2
    glance.close()
