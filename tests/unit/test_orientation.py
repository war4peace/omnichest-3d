"""The shared orientation maths (omnichest3d/orientation.py).

These pin the convention the thumbnail renderer and the browser both
depend on: M maps a column vector, v' = M v, which numpy applies as `v @
M.T`. If this drifts, the picture and the 3D view rotate a model
differently.
"""

from __future__ import annotations

import numpy as np
import pytest

from omnichest3d import orientation as o


def test_there_are_exactly_twenty_four_orientations():
    assert len(o.ORIENTATIONS) == 24
    assert len(o.ORIENTATION_CODES) == 24  # all distinct codes


def test_every_derived_orientation_is_valid():
    for matrix in o.ORIENTATIONS:
        assert o.is_valid(matrix)


def test_is_valid_rejects_reflections_and_garbage():
    reflection = np.array([[-1, 0, 0], [0, 1, 0], [0, 0, 1]])  # det -1
    assert not o.is_valid(reflection)
    scaled = np.array([[2, 0, 0], [0, 1, 0], [0, 0, 1]])  # entry not in {-1,0,1}
    assert not o.is_valid(scaled)
    two_per_row = np.array([[1, 1, 0], [0, 0, 1], [1, 0, 0]])
    assert not o.is_valid(two_per_row)
    assert not o.is_valid(np.eye(2))  # wrong shape


def test_code_round_trip_is_stable():
    for matrix in o.ORIENTATIONS:
        assert np.array_equal(o.from_code(o.to_code(matrix)), matrix)


def test_from_code_tolerates_spaces_and_refuses_wrong_length():
    assert np.array_equal(o.from_code("1, 0, 0, 0, 1, 0, 0, 0, 1"), np.eye(3))
    with pytest.raises(ValueError):
        o.from_code("1,0,0")


def test_code_or_identity_treats_none_and_empty_as_identity():
    assert np.array_equal(o.code_or_identity(None), np.eye(3))
    assert np.array_equal(o.code_or_identity(""), np.eye(3))


def test_apply_turns_a_known_vertex():
    # +90 about world X sends (0, 1, 0) to (0, 0, 1).
    triangle = np.array([[[0, 1, 0], [0, 0, 0], [0, 0, 0]]], dtype=np.float32)
    turned = o.apply(triangle, o.to_code(o.TURNS["x"]))
    assert np.allclose(turned[0, 0], [0, 0, 1])
    assert turned.shape == triangle.shape
    assert turned.dtype == np.float32  # a float32 mesh stays float32


def test_apply_identity_is_a_no_op_returning_the_input():
    triangle = np.arange(9, dtype=np.float32).reshape(1, 3, 3)
    assert o.apply(triangle, None) is triangle


def test_turn_pre_multiplies_and_folds_back_to_none_after_four():
    code = None
    for _ in range(4):
        code = o.turn(code, "x")
    assert code is None  # four quarter-turns is the identity, stored as NULL


def test_turn_is_a_world_axis_turn_not_a_local_one():
    # Pre-multiply: turning X then Y is R_y . R_x, not R_x . R_y.
    after = o.from_code(o.turn(o.turn(None, "x"), "y"))
    assert np.array_equal(after, o.TURNS["y"] @ o.TURNS["x"])


def test_turn_rejects_an_unknown_axis():
    with pytest.raises(ValueError):
        o.turn(None, "w")


def test_canonical_or_none_maps_identity_to_none():
    assert o.canonical_or_none("1,0,0,0,1,0,0,0,1") is None
    assert o.canonical_or_none(None) is None
    assert o.canonical_or_none(o.to_code(o.TURNS["x"])) == o.to_code(o.TURNS["x"])


def test_every_turn_stays_within_the_twenty_four():
    # Whatever sequence of turns is made, the result is always one of the
    # 24 - the property that lets the viewer turn freely and always land
    # on a storable orientation.
    rng = np.random.default_rng(0)
    code = None
    for _ in range(200):
        code = o.turn(code, rng.choice(["x", "y", "z"]))
        matrix = o.code_or_identity(code)
        assert o.to_code(matrix) in o.ORIENTATION_CODES
