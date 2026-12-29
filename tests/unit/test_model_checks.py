"""The verdict on each model's file, kept as the backfill draws it (schema
58, `model_checks`)."""

import dataclasses
import logging

from tests.unit.test_integrity import _binary, _records
from tests.unit.test_rendering import _sound_cube, _write_records
from tests.unit.test_thumbnailing import _config, _conn, _make_dest, _record_pack, _sized, _write_cube_stl
from omnichest3d import library_db
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.library_db import schema


def _checks(conn, pack_id):
    return {
        model["relative_path"]: (
            None if (row := library_db.model_check(conn, model["id"])) is None else (row["kind"], row["detail"])
        )
        for model in library_db.list_models(conn, pack_id)
    }


def _pack(tmp_path, cfg, conn, name="pack"):
    dest = _make_dest(tmp_path, name)
    vectors, normals = _sound_cube()
    _write_records(dest / "sound.stl", vectors, normals)
    _binary(dest / "gantzarmright.stl", _records(vectors, normals), 100)
    (dest / "Ropes supported.stl").write_bytes(b"exported".ljust(80, b"\0") + bytes(4))
    (dest / "tetra.obj").write_bytes(b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n")
    (dest / "readme.txt").write_bytes(b"not a model")
    return dest, _record_pack(conn, dest, name)


def test_the_backfill_records_a_verdict_for_every_model_it_reads(tmp_path, caplog):
    """Drawn or not: the cut-short file is drawn from what it holds, the
    empty one fails as holding no geometry, and both are judged in the
    transaction that records them. The log names each corrupted file."""
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _dest, pack_id = _pack(tmp_path, cfg, conn)

    with caplog.at_level(logging.INFO, logger="omnichest3d.execution.thumbnailing"):
        result = generate_missing_thumbnails(cfg)

    assert result.processed_models == 4
    assert _checks(conn, pack_id) == {
        "sound.stl": (None, ""),
        "gantzarmright.stl": ("cut_short", "holds 48 of the 100 triangles its header counts"),
        "Ropes supported.stl": ("empty", "holds a header and no triangles"),
        "tetra.obj": (None, ""),
    }
    logged = [r.getMessage() for r in caplog.records]
    assert any(
        line.endswith("(gantzarmright.stl): corrupted, cut short: holds 48 of the 100 triangles its header counts")
        for line in logged
    )
    assert any(
        line.endswith("(Ropes supported.stl): corrupted, empty: holds a header and no triangles") for line in logged
    )
    assert "thumbnail backfill: 2 of 4 model(s) are corrupted - damaged, cut short, empty or holding no model" in logged


def test_a_format_the_rule_does_not_judge_and_a_file_never_read_get_no_row(tmp_path):
    """A `.max` is a format whose reader's failures say nothing about the
    file, and a model over the render limit is refused unread."""
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "huge.stl")
    (dest / "scene.max").write_bytes(b"not really a compound file")
    pack_id = _record_pack(conn, dest, "pack")
    _sized(conn, "huge.stl", 2 * 1024**3)

    generate_missing_thumbnails(cfg)

    assert _checks(conn, pack_id) == {"huge.stl": None, "scene.max": None}


def test_a_changed_file_loses_its_verdict_with_its_thumbnail_and_is_judged_again(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest, pack_id = _pack(tmp_path, cfg, conn)
    generate_missing_thumbnails(cfg)
    vectors, normals = _sound_cube()
    _write_records(dest / "gantzarmright.stl", vectors, normals)

    library_db.model_file_changed(conn, pack_id, "gantzarmright.stl", (dest / "gantzarmright.stl").stat().st_size)
    assert _checks(conn, pack_id)["gantzarmright.stl"] is None
    generate_missing_thumbnails(cfg)

    assert _checks(conn, pack_id)["gantzarmright.stl"] == (None, "")


def test_a_verdict_goes_with_its_model(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _dest, pack_id = _pack(tmp_path, cfg, conn)
    generate_missing_thumbnails(cfg)

    library_db.delete_model(conn, pack_id, "gantzarmright.stl")

    assert conn.execute("SELECT COUNT(*) FROM model_checks").fetchone()[0] == 3


def test_no_verdict_is_written_for_a_model_deleted_while_it_rendered(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)

    with conn:
        library_db.record_check(conn, 4242, ("damaged", "1 of its 2 triangles are sound"))
    library_db.record_thumbnail_failure(conn, 4243, "unreadable", "", check=("empty", "is 0 bytes"))

    assert conn.execute("SELECT COUNT(*) FROM model_checks").fetchone()[0] == 0


def test_a_render_that_did_not_judge_leaves_the_verdict_it_had(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _dest, pack_id = _pack(tmp_path, cfg, conn)
    generate_missing_thumbnails(cfg)
    model_id = next(m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "sound.stl")

    library_db.replace_thumbnail(conn, model_id, b"turned")

    assert library_db.model_check(conn, model_id)["kind"] is None


def test_schema_58_adds_the_table_and_judges_nothing_yet(tmp_path):
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    _dest, pack_id = _pack(tmp_path, cfg, conn)
    with conn:
        conn.execute("DROP TABLE model_checks")
        conn.execute("PRAGMA user_version = 57")

    schema.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == schema._SCHEMA_VERSION >= 58
    assert set(_checks(conn, pack_id).values()) == {None}


def test_a_verdict_crosses_back_from_a_render_worker(tmp_path):
    """Renders run in spawn workers; the verdict travels back on the
    render, as the picture does."""
    cfg = dataclasses.replace(_config(tmp_path), thumbnail_workers=2)
    conn = _conn(cfg)
    _dest, pack_id = _pack(tmp_path, cfg, conn)

    generate_missing_thumbnails(cfg)

    checks = _checks(conn, pack_id)
    assert checks["gantzarmright.stl"] == ("cut_short", "holds 48 of the 100 triangles its header counts")
    assert checks["sound.stl"] == (None, "")


def test_a_reader_that_dies_costs_its_file_and_the_next_gets_a_worker(monkeypatch, caplog):
    """A worker the reader kills - its memory taken, a reader crashed -
    costs that file its verdict, said in the log, and the next file is
    read in a new worker rather than the pool the death broke."""
    import logging
    from concurrent.futures import Future
    from concurrent.futures.process import BrokenProcessPool
    from pathlib import Path

    from omnichest3d.execution import model_checks
    from omnichest3d.rendering.integrity import SOUND
    from omnichest3d.rendering.model_reading import Reading

    made = []

    class Pool:
        def __init__(self, **_kwargs):
            self.shut = False
            made.append(self)

        def submit(self, _read, path, _ext):
            future = Future()
            if path.endswith("dies.stl"):
                future.set_exception(BrokenProcessPool("the worker was killed"))
            else:
                future.set_result(Reading(SOUND))
            return future

        def shutdown(self, **_kwargs):
            self.shut = True

    monkeypatch.setattr(model_checks, "ProcessPoolExecutor", Pool)
    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.model_checks"):
        with model_checks._Reader(in_process=False) as reader:
            assert reader.read(Path("/lib/pack/dies.stl"), "stl", 100) is None
            assert reader.read(Path("/lib/pack/next.stl"), "stl", 100).verdict == SOUND

    assert len(made) == 2 and made[0].shut
    assert any("the reader's worker died on it; it is not judged" in r.getMessage() for r in caplog.records)
