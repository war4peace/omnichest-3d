"""One program draws thumbnails at a time, and what Check them reads
beside a pass (execution/drawing_turn.py)."""

import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.unit.test_live_progress import _FakeJobs
from tests.unit.test_thumbnailing import (
    _arm_worker_kill,
    _config,
    _conn,
    _make_dest,
    _parallel_config,
    _record_pack,
    _write_cube_stl,
)
from omnichest3d import library_db
from omnichest3d.execution import drawing_turn, thumbnailing
from omnichest3d.execution.content_index import index_pack
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui.routes_admin_jobs import _LiveThumbnailProgress


def _cubes(tmp_path, cfg, count):
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    for i in range(count):
        _write_cube_stl(dest / f"cube{i}.stl")
    _record_pack(conn, dest, "pack")
    return conn


def _hold(cfg, who, held):
    with drawing_turn.turn(cfg, who, wait=False):
        held.set()
        time.sleep(60)


@pytest.fixture
def elsewhere(tmp_path):
    """Another process that has the turn; called, it starts one."""
    ctx = multiprocessing.get_context("spawn")
    started = []

    def start(cfg, who):
        held = ctx.Event()
        process = ctx.Process(target=_hold, args=(cfg, who, held), daemon=True)
        process.start()
        started.append(process)
        assert held.wait(30)
        return process

    yield start
    for process in started:
        process.kill()
        process.join(10)


def _pass(cfg, go, drawn):
    go.wait(30)
    drawn.put(generate_missing_thumbnails(cfg).rendered_count)


def test_two_passes_in_two_processes_draw_each_model_once(tmp_path):
    cfg = _config(tmp_path)
    conn = _cubes(tmp_path, cfg, 6)
    ctx = multiprocessing.get_context("spawn")
    go, drawn = ctx.Event(), ctx.Queue()
    passes = [ctx.Process(target=_pass, args=(cfg, go, drawn)) for _ in range(2)]
    for one in passes:
        one.start()
    go.set()

    counts = sorted(drawn.get(timeout=60) for _ in passes)
    for one in passes:
        one.join(30)

    assert counts == [0, 6]
    assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 6


def test_the_terminals_pass_refuses_while_the_server_draws(tmp_path, elsewhere):
    cfg = _config(tmp_path)
    conn = _cubes(tmp_path, cfg, 1)
    server = elsewhere(cfg, drawing_turn.SERVER)

    with pytest.raises(drawing_turn.DrawnElsewhere, match="^The server is drawing thumbnails now.$"):
        generate_missing_thumbnails(cfg, from_terminal=True)
    assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 0

    # A server that is killed leaves nothing in the way.
    server.kill()
    server.join(10)
    assert generate_missing_thumbnails(cfg, from_terminal=True).rendered_count == 1


def test_the_servers_pass_waits_for_the_terminals_and_a_stop_ends_the_wait(tmp_path, elsewhere):
    cfg = _config(tmp_path)
    conn = _cubes(tmp_path, cfg, 2)
    terminal = elsewhere(cfg, drawing_turn.TERMINAL)
    waits, said = threading.Event(), []

    class Progress:
        def waiting_for(self, holder):
            said.append(holder)
            waits.set()

        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    cancel = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        stopped = pool.submit(generate_missing_thumbnails, cfg, Progress(), cancel=cancel)
        assert waits.wait(10)
        cancel.set()
        assert stopped.result(10).processed_models == 0
        assert set(said) == {"A terminal"}

        waits.clear()
        drawn = pool.submit(generate_missing_thumbnails, cfg, Progress())
        assert waits.wait(10)
        assert conn.execute("SELECT COUNT(*) FROM images.thumbnails").fetchone()[0] == 0
        terminal.kill()
        assert drawn.result(30).rendered_count == 2


def test_a_folder_that_takes_no_locks_does_not_stop_the_drawing(tmp_path, monkeypatch, caplog):
    cfg = _config(tmp_path)
    _cubes(tmp_path, cfg, 1)

    def refused(*_args):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(drawing_turn.fcntl, "flock", refused)

    assert generate_missing_thumbnails(cfg, from_terminal=True).rendered_count == 1
    assert "cannot be locked" in caplog.text


def test_a_model_drawn_since_the_list_was_made_is_passed_over(tmp_path, monkeypatch):
    """Drawn from its page, say, while a list days long waits."""
    cfg = _config(tmp_path)
    conn = _cubes(tmp_path, cfg, 3)
    ids = [row[0] for row in conn.execute("SELECT id FROM models ORDER BY relative_path")]
    real, drawn = thumbnailing._render_task, []

    def draw(config, path, *args, **kwargs):
        drawn.append(path.name)
        if path.name == "cube0.stl":
            library_db.record_thumbnail(conn, ids[1], b"drawn from its page")
        return real(config, path, *args, **kwargs)

    monkeypatch.setattr(thumbnailing, "_render_task", draw)

    result = generate_missing_thumbnails(cfg)

    assert drawn == ["cube0.stl", "cube2.stl"]
    assert (result.processed_models, result.rendered_count) == (2, 2)
    assert library_db.get_thumbnail_data(conn, ids[1]) == b"drawn from its page"
    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0


@pytest.mark.parametrize("reads", ["beside it", "before it", "never"])
def test_a_kill_beside_check_them_is_not_counted_as_the_models_own(tmp_path, monkeypatch, reads):
    cfg = _parallel_config(tmp_path, workers=2)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "killer.stl")
    index_pack(conn, _record_pack(conn, dest, "pack"), dest)
    _arm_worker_kill(tmp_path, monkeypatch, "killer.stl")

    def failure():
        return tuple(conn.execute("SELECT detail, interruptions, drawing FROM thumbnail_failures").fetchone())

    if reads == "before it":
        with drawing_turn.reading():
            pass
    for turn in (1, 2):
        if reads == "beside it":
            with drawing_turn.reading():
                assert generate_missing_thumbnails(cfg).processed_models == 1
            detail, interruptions, drawing = failure()
            assert detail.endswith(", while Check them was reading beside it")
            assert (interruptions, drawing) == (0, None)
        else:
            assert generate_missing_thumbnails(cfg).processed_models == 1
            assert failure()[1:] == (turn, thumbnailing.DRAWING_VERSION)
    # The second kill stands only where nothing read beside it.
    assert thumbnailing.count_missing_thumbnails(cfg) == (1 if reads == "beside it" else 0)


def test_the_servers_job_says_what_it_waits_for():
    jobs = _FakeJobs()

    _LiveThumbnailProgress(jobs, label="Models").waiting_for(drawing_turn.TERMINAL)

    assert jobs.snapshots[-1].current == "Waiting. A terminal is drawing thumbnails."
