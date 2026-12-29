"""The thumbnails' time left, by the size left of each type, and the
models drawn far longer than their size suggests:
execution/drawing_pace.py, on a clock the test moves."""

from __future__ import annotations

import pytest

from omnichest3d.execution.draw_estimate import Rates
from omnichest3d.execution.drawing_pace import LATE_AFTER_SECONDS, DrawingPace

_NO_RATES = Rates(by_kind={}, overall=None)
MB = 1_000_000


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _model(model_id: int, ext: str = "stl", size: int = MB, name: str | None = None) -> dict:
    return {"id": model_id, "ext": ext, "size_bytes": size, "relative_path": name or f"m{model_id}.{ext}"}


def _draw(pace: DrawingPace, clock: _Clock, model: dict, seconds: float) -> None:
    """One model drawn alone, taking `seconds`."""
    pace.started(model)
    clock.now += seconds
    pace.finished(model, drawn=True)


def test_each_type_left_is_timed_at_its_own_rate():
    """Three STLs drawn at 1 s a MB, one at a time, then 10 MB of STL and
    nothing else left: ten seconds. A count would have said one model's
    pace times the models left, whatever their size."""
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    left = [_model(10, size=4 * MB), _model(11, size=6 * MB)]
    pace.found(done + left)
    for model in done:
        _draw(pace, clock, model, 1.0)

    assert pace.reading().seconds_left == pytest.approx(10.0)


def test_a_type_not_drawn_yet_takes_its_stored_rate():
    clock = _Clock()
    pace = DrawingPace(Rates(by_kind={"chitubox": 2.0 / MB}, overall=None), clock)
    done = [_model(i) for i in range(3)]
    pace.found([*done, _model(10, ext="chitubox", size=5 * MB)])
    for model in done:
        _draw(pace, clock, model, 1.0)

    assert pace.reading().seconds_left == pytest.approx(10.0)


def test_with_no_rate_of_its_own_a_type_takes_every_types():
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    pace.found([*done, _model(10, ext="obj", size=5 * MB)])
    for model in done:
        _draw(pace, clock, model, 2.0)

    assert pace.reading().seconds_left == pytest.approx(10.0)


def test_the_time_left_is_divided_by_how_many_draw_at_once():
    """Four models of 4 s each finishing over 4 s is four at a time: the
    workers got through four seconds of drawing in each second."""
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    together = [_model(i) for i in range(4)]
    pace.found([*together, _model(10, size=8 * MB)])
    for model in together:
        pace.started(model)
    clock.now += 4.0
    for model in together:
        pace.finished(model, drawn=True)

    assert pace.reading().seconds_left == pytest.approx(8 * 4.0 / 4)


def test_time_spent_on_a_model_comes_off_what_is_left():
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    big = _model(10, size=20 * MB)
    pace.found([*done, big])
    for model in done:
        _draw(pace, clock, model, 1.0)
    before = pace.reading().seconds_left
    pace.started(big)
    clock.now += 5.0

    after = pace.reading().seconds_left

    assert after < before
    assert pace.reading().late == ()


def test_a_model_far_past_its_size_is_named_and_the_rest_are_timed_without_it():
    """Drawn for three times what its size suggests, and a minute, it is
    named with how long it has been drawing, and the time left is the
    other models'."""
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    slow = _model(10, ext="chitubox", size=20 * MB, name="Greater_Eagle_full_wing_B.chitubox")
    other = _model(11, size=5 * MB)
    pace.found([*done, slow, other])
    pace.started(slow)
    for model in done:
        _draw(pace, clock, model, 1.0)
    clock.now += 12 * 60

    reading = pace.reading()

    ((late,),) = [reading.late]
    assert (late.name, late.size_bytes) == ("Greater_Eagle_full_wing_B.chitubox", 20 * MB)
    assert late.seconds == pytest.approx(12 * 60 + 3)
    assert reading.seconds_left is not None and reading.seconds_left > 0


def test_once_only_late_models_are_left_there_is_no_time_left():
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    slow = _model(10, size=2 * MB)
    pace.found([*done, slow])
    for model in done:
        _draw(pace, clock, model, 1.0)
    pace.started(slow)
    clock.now += LATE_AFTER_SECONDS - 1

    assert pace.reading().late == ()
    assert pace.reading().seconds_left == 0.0

    clock.now += 2

    assert [one.name for one in pace.reading().late] == ["m10.stl"]
    assert pace.reading().seconds_left is None


def test_a_small_model_a_few_seconds_over_is_not_named():
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    small = _model(10)
    pace.found([*done, small, _model(11)])
    for model in done:
        _draw(pace, clock, model, 1.0)
    pace.started(small)
    clock.now += 30

    assert pace.reading().late == ()


def test_nothing_is_said_before_three_models_are_drawn():
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    models = [_model(i) for i in range(5)]
    pace.found(models)
    for model in models[:2]:
        _draw(pace, clock, model, 1.0)

    assert pace.reading().seconds_left is None


def test_a_model_not_drawn_leaves_the_count_and_times_nothing():
    """A model whose row went, or whose file was not there and waits for
    the next round, is taken off what is left, and its type's rate is not
    touched: the next round's `found` counts it again."""
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    done = [_model(i) for i in range(3)]
    gone = _model(10, size=50 * MB)
    pace.found([*done, gone, _model(11, size=2 * MB)])
    for model in done:
        _draw(pace, clock, model, 1.0)
    pace.started(gone)
    pace.finished(gone, drawn=False)

    assert pace.reading().seconds_left == pytest.approx(2.0)
    assert pace.models_left == 1


def test_the_pace_is_the_last_half_hours_and_at_least_ten_models():
    """STLs drawn at 10 s a MB more than half an hour ago no longer set
    the STLs' pace: the half hour since holds ten STLs at 1 s a MB, among
    400 OBJs, all one at a time."""
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    slow = [_model(i) for i in range(10)]
    objs = [_model(100 + i, ext="obj") for i in range(400)]
    quick = [_model(1000 + i) for i in range(10)]
    pace.found([*slow, *objs, *quick, _model(9999, size=10 * MB)])
    for model in slow:
        _draw(pace, clock, model, 10.0)
    for model in objs:
        _draw(pace, clock, model, 5.0)
    for model in quick:
        _draw(pace, clock, model, 1.0)

    assert pace.reading().seconds_left == pytest.approx(10.0)


def test_models_of_empty_files_leave_the_half_hour_without_an_error():
    """A type's entry went with its last byte, and an empty file adds
    none, so the first of two empty OBJs to leave the half hour took the
    OBJs' entry with it, and the second raised KeyError, ending the pass.
    Two empty OBJs, then eleven STLs over 31 minutes, at 170 s a MB."""
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    empty = [_model(1, ext="obj", size=0), _model(2, ext="obj", size=0)]
    stls = [_model(10 + i) for i in range(11)]
    pace.found([*empty, *stls, _model(999, size=10 * MB)])
    for model in empty:
        _draw(pace, clock, model, 1.0)
    for model in stls:
        _draw(pace, clock, model, 170.0)

    # Both OBJs have left the half hour; the eleven STLs set the pace.
    assert pace.reading().seconds_left == pytest.approx(10 * 170.0)


def test_until_ten_are_drawn_in_the_half_hour_the_pace_reaches_back_to_ten():
    clock = _Clock()
    pace = DrawingPace(_NO_RATES, clock)
    models = [_model(i) for i in range(10)]
    pace.found([*models, _model(999, size=10 * MB)])
    for model in models[:9]:
        _draw(pace, clock, model, 10.0)
    clock.now += 3600
    _draw(pace, clock, models[9], 1.0)

    # Ten models, 91 s of drawing for 10 MB, over the 3,691 s since the pass began.
    assert pace.reading().seconds_left == pytest.approx(10 * 9.1 / (91 / 3691))
