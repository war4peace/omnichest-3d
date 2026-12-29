"""How long a model took to draw, kept, and how long drawing many takes.

The backfill records each model's reading and drawing in
`models.draw_seconds` (schema 74), a model that fails records nothing,
and execution/draw_estimate.py adds the times up as the pass draws:
every model side by side, in its turn, and those over the render limit
never.
"""

from __future__ import annotations

import dataclasses

import pytest

from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from omnichest3d import library_db
from omnichest3d.execution import draw_estimate
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails


def _times(config) -> dict[str, float | None]:
    conn = library_db.connect(config.database_path)
    try:
        return {row[0]: row[1] for row in conn.execute("SELECT relative_path, draw_seconds FROM models")}
    finally:
        conn.close()


# --- recorded ------------------------------------------------------------------


def test_a_model_drawn_keeps_how_long_it_took_and_one_that_failed_keeps_nothing(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron(), "broken.stl": b"solid nothing"})
    reconcile_library(config)

    generate_missing_thumbnails(config)

    times = _times(config)
    assert times["broken.stl"] is None
    assert times["dragon.stl"] is not None and 0 < times["dragon.stl"] < 60


def test_a_model_drawn_again_keeps_its_new_time_and_a_call_without_one_keeps_the_old(tmp_path):
    """The orientation save draws one model again (replace_thumbnail): its
    time is the new drawing's. A write that did not time anything - the
    shrunk pictures - leaves the time that was recorded."""
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    try:
        model_id = conn.execute("SELECT id FROM models").fetchone()[0]
        library_db.record_thumbnail(conn, model_id, b"webp", draw_seconds=2.5)
        library_db.replace_thumbnail(conn, model_id, b"webp2", draw_seconds=0.75)
        library_db.replace_thumbnail(conn, model_id, b"webp3")
        assert conn.execute("SELECT draw_seconds FROM models").fetchone()[0] == 0.75
    finally:
        conn.close()


def test_a_database_from_before_schema_74_gets_the_column_empty(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon")
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    try:
        conn.execute("ALTER TABLE models DROP COLUMN draw_seconds")
        conn.execute("PRAGMA user_version = 73")
        conn.commit()
        library_db.initialize_schema(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
        assert [row[0] for row in conn.execute("SELECT draw_seconds FROM models")] == [None]
    finally:
        conn.close()


# --- estimated -----------------------------------------------------------------


def _model(ext="stl", size=1_000_000, seconds=None) -> dict:
    return {"ext": ext, "size_bytes": size, "draw_seconds": seconds}


@pytest.fixture
def config(tmp_path):
    return dataclasses.replace(
        _config(tmp_path, "stl_lib"),
        thumbnail_workers=4,
        max_model_bytes=4_000_000_000,
    )


_NO_RATES = draw_estimate.Rates(by_kind={}, overall=None)


def test_every_model_is_drawn_side_by_side_the_large_ones_too(config):
    """A large model takes its turn beside the others, so its time is
    shared by the workers like theirs."""
    models = [_model(seconds=10.0) for _ in range(8)] + [_model(size=2_000_000_000, seconds=300.0)]

    found = draw_estimate.estimate(models, config, _NO_RATES)

    assert found.seconds == pytest.approx((80 + 300) / 4)
    assert (found.models, found.timed, found.refused) == (9, 9, 0)
    assert found.said() == "about 1 minute"


def test_a_model_over_the_render_limit_is_never_drawn(config):
    found = draw_estimate.estimate([_model(size=5_000_000_000), _model(seconds=4.0)], config, _NO_RATES)

    assert (found.refused, found.seconds) == (1, 4.0)


def test_one_ordinary_model_has_a_worker_to_itself(config):
    assert draw_estimate.estimate([_model(seconds=6.0)], config, _NO_RATES).seconds == 6.0


def test_a_model_with_no_time_takes_its_kind_s_rate_then_everyone_s(tmp_path, config):
    """Of a kind with times, the seconds per byte of that kind; of one
    without, the seconds per byte of what drawing costs, over them all."""
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"a.stl": b"x", "b.stl": b"x", "c.obj": b"x"})
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    try:
        conn.execute("UPDATE models SET size_bytes = 1000000, draw_seconds = 2.0 WHERE relative_path = 'a.stl'")
        conn.execute("UPDATE models SET size_bytes = 3000000, draw_seconds = 6.0 WHERE relative_path = 'b.stl'")
        conn.commit()
        found = draw_estimate.rates(conn)
    finally:
        conn.close()

    assert found.by_kind == {"stl": pytest.approx(2e-6)}
    assert found.known
    stl = draw_estimate.estimate([_model(size=5_000_000)], config, found)
    # An OBJ costs 1.3 times its size to draw, and no OBJ has a time.
    obj = draw_estimate.estimate([_model(ext="obj", size=5_000_000)], config, found)

    assert (stl.from_kind, stl.seconds) == (1, pytest.approx(10.0))
    assert (obj.from_all, obj.seconds) == (1, pytest.approx(13.0))


def test_with_nothing_timed_the_estimate_says_so(config):
    found = draw_estimate.estimate([_model(), _model(seconds=3.0)], config, _NO_RATES)

    assert found.seconds is None
    assert found.said().startswith("not known yet")
