"""*Check them* reads several files at once: model_checks._Readers hands
the models out in path order to READERS readers, each with a worker of
its own, within the memory one render may use, and a Stop ends the reads
in hand."""

from __future__ import annotations

import dataclasses
import threading
import time

import pytest

from tests.unit.test_corrupted_check import STL_LIB, _verdicts
from tests.unit.test_corrupted_check import library  # noqa: F401 - the fixture
from tests.unit.test_thumbnailing import _config
from omnichest3d.execution import model_checks
from omnichest3d.execution.model_checks import ReadStopped, _Passed, _Read, check_drawn_models
from omnichest3d.rendering.integrity import SOUND


def _models(count: int, ext: str = "stl", size: int = 1000) -> list[dict]:
    return [
        {"id": i, "pack_id": 1, "relative_path": f"m{i:03}.{ext}", "ext": ext, "size_bytes": size,
         "stl_out_path": "/lib"}
        for i in range(count)
    ]


class _Watch:
    """A stand-in for one read: it takes a moment, and records how many
    reads - and how much of the budget - were in hand when it began."""

    def __init__(self, costs: dict[int, int] | None = None, seconds: float = 0.02) -> None:
        self.costs = costs or {}
        self.seconds = seconds
        self.lock = threading.Lock()
        self.in_hand = 0
        self.held = 0
        self.most = 0
        self.most_held = 0
        self.order: list[int] = []

    def read(self, _config, model, _reader):
        cost = self.costs.get(model["id"], 0)
        with self.lock:
            self.in_hand += 1
            self.held += cost
            self.most = max(self.most, self.in_hand)
            self.most_held = max(self.most_held, self.held)
            self.order.append(model["id"])
        time.sleep(self.seconds)
        with self.lock:
            self.in_hand -= 1
            self.held -= cost
        return _Read(model["id"], model["size_bytes"], SOUND, False)


def _readers(monkeypatch, watch: _Watch, count: int, cancel=None):
    monkeypatch.setattr(model_checks, "_read_one", watch.read)
    monkeypatch.setattr(model_checks, "_read_cost", lambda model: watch.costs.get(model["id"], 0))
    return model_checks._Readers(in_process=False, cancel=cancel, count=count)


def test_every_model_is_read_once_by_as_many_readers_as_there_are(tmp_path, monkeypatch):
    watch = _Watch()
    config = _config(tmp_path)

    with _readers(monkeypatch, watch, 4) as readers:
        outcomes = list(readers.outcomes(config, _models(40)))

    assert sorted(model["id"] for model, _read in outcomes) == list(range(40))
    assert watch.most == 4
    # Handed out in path order: the order the files lie in on the share.
    assert watch.order[:4] == [0, 1, 2, 3] and not readers.stopped


def test_the_reads_in_hand_hold_no_more_memory_than_one_render_may_use(tmp_path, monkeypatch):
    """An OBJ read whole waits for the reads before it to end, and one
    the budget cannot hold beside anything is read alone."""
    costs = {3: 6, 4: 6, 9: 10, 10: 3}
    watch = _Watch(costs)
    config = dataclasses.replace(_config(tmp_path), max_model_bytes=10)

    with _readers(monkeypatch, watch, 4) as readers:
        outcomes = list(readers.outcomes(config, _models(16)))

    assert len(outcomes) == 16
    assert watch.most_held <= 10
    assert watch.most == 4  # the reads that cost nothing go four at a time


def test_without_a_render_limit_nothing_waits_for_memory(tmp_path, monkeypatch):
    watch = _Watch(dict.fromkeys(range(8), 10**12))
    config = dataclasses.replace(_config(tmp_path), max_model_bytes=0)

    with _readers(monkeypatch, watch, 4) as readers:
        list(readers.outcomes(config, _models(8)))

    assert watch.most == 4


def test_a_stop_ends_the_reads_in_hand_and_keeps_those_read(tmp_path, monkeypatch):
    """The reads the Stop reached are neither judged nor passed over; the
    ones that had ended are handed back to be written."""
    cancel = threading.Event()
    begun = threading.Semaphore(0)

    def read(_config, model, _reader):
        if model["id"] < 2:
            return _Read(model["id"], model["size_bytes"], SOUND, False)
        begun.release()
        while not cancel.is_set():
            time.sleep(0.01)
        raise ReadStopped

    monkeypatch.setattr(model_checks, "_read_one", read)
    monkeypatch.setattr(model_checks, "_read_cost", lambda model: 0)
    config = _config(tmp_path)

    with model_checks._Readers(in_process=False, cancel=cancel, count=3) as readers:
        outcomes = readers.outcomes(config, _models(20))
        got = [next(outcomes)[0]["id"], next(outcomes)[0]["id"]]
        assert begun.acquire(timeout=10)
        cancel.set()
        rest = list(outcomes)

    assert sorted(got) == [0, 1] and rest == []
    assert readers.stopped


def test_in_this_process_it_reads_in_turn(tmp_path, monkeypatch):
    watch = _Watch()

    with _readers(monkeypatch, watch, 1) as readers:
        assert readers.count == 1
    readers = model_checks._Readers(in_process=True, cancel=None, count=8)
    assert readers.count == 1


def test_a_passed_over_model_is_counted_by_the_check_not_the_reader():
    """The readers' threads change nothing but what they return."""
    result = model_checks.Checked()
    for reason in ("gone", "changed", "too_large", "unreadable", "unreadable"):
        model_checks._count(result, _Passed(1, 10, reason))
    model_checks._count(result, _Read(2, 10, SOUND, False))

    assert (result.gone, result.changed, result.too_large, result.unreadable) == (1, 1, 1, 2)


def test_an_obj_and_a_large_text_stl_are_read_whole_and_the_rest_cost_nothing(tmp_path):
    from omnichest3d.config import render_cost_bytes

    big = tmp_path / "big.stl"
    big.write_bytes(b"solid big\n" + b"facet normal 0 0 1\n" * 64)
    row = {"stl_out_path": str(tmp_path), "relative_path": "big.stl", "ext": "stl", "size_bytes": 300_000_000}

    assert model_checks._read_cost(row) == int(300_000_000 * 0.25)
    assert model_checks._read_cost({**row, "ext": "obj"}) == render_cost_bytes("obj", 300_000_000)
    assert model_checks._read_cost({**row, "ext": "stl", "size_bytes": 1000}) == 0
    assert model_checks._read_cost({**row, "ext": "blend"}) == 0
    assert model_checks._read_cost({**row, "ext": "3mf"}) == 0


@pytest.mark.parametrize("count", [1, 3])
def test_check_them_in_workers_judges_the_same_whatever_the_readers(library, monkeypatch, count):  # noqa: F811
    config, conn, ids, _pack = library
    monkeypatch.setattr(model_checks, "READERS", count)

    result = check_drawn_models(config, STL_LIB)

    assert result.finished and result.visited == 8 and result.corrupted == 3
    assert len(_verdicts(conn)) == 8
