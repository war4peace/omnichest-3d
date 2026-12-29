"""Whatever is done to two libraries that are watched, the database comes
to hold what is there: random things done to their folders while the
server runs, each reading it makes of them by itself, and a whole reading
at the end that has nothing left to find. `WATCHING_SEEDS` runs more of
them, and `WATCHING_AT` puts the libraries somewhere else, such as on a
FUSE filesystem."""

import os
import random
import shutil
import time
from pathlib import Path

import pytest

from tests.unit.test_library_looks import libraries  # noqa: F401 - fixture
from tests.unit.test_library_watch import _something
from tests.unit.test_library_watching import docker, until  # noqa: F401 - fixture
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.reconcile import reconcile_library

NAMES = [f"n{number}" for number in range(6)]


@pytest.fixture
def seed(request):
    return request.param


@pytest.fixture
def config(tmp_path, seed):
    """Two libraries of random packs, each model with bytes of its own."""
    at = Path(os.environ.get("WATCHING_AT", tmp_path)) / f"anything-{os.getpid()}-{seed}"
    for sub in ("stl_dl", "stl_tmp", "config"):
        (tmp_path / sub).mkdir()
    rng = random.Random(seed)
    for name in ("one", "two"):
        (at / name / "Cat" / f"{name} 0").mkdir(parents=True)
        # An empty library's folder is a share that is not there: one
        # whose every category was deleted holds this still.
        (at / name / "readme.txt").write_bytes(b"")
        (at / name / "Cat" / f"{name} 0" / "body.stl").write_bytes(name.encode())
        for _ in range(40):
            _something(rng, at / name, NAMES)
        (at / name / "Cat" / "kept").mkdir(parents=True, exist_ok=True)
        (at / name / "Cat" / "kept" / "kept.stl").write_bytes(name.encode() * 3)
    yield Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=at / "one",
        other_library_paths=(at / "two",),
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )
    shutil.rmtree(at, ignore_errors=True)


def _is_settled(server):
    """Nothing is being read, and nothing is left to be. Not asked while
    what was noticed is on its way from the watching to its reading."""
    watcher = server.watcher
    with server.state.look_starts:
        if server.busy() or not watcher.caught_up():
            return False
        with watcher._lock:
            return not (watcher._changed or watcher._moves or watcher._gone or watcher._left)


def _crossed(rng, one: Path, two: Path) -> None:
    """A pack, or a folder of one, moved from a library to the other."""
    source, target = rng.sample([one, two], 2)
    folders = [Path(folder) for folder, _, _ in os.walk(source)][1:]
    inside = [folder for folder in folders if len(folder.relative_to(source).parts) > 1]
    if inside:
        moving, to = rng.choice(inside), target / rng.choice(NAMES) / rng.choice(NAMES)
        to.parent.mkdir(exist_ok=True)
        if not to.exists():
            moving.rename(to)


@pytest.mark.parametrize("seed", range(int(os.environ.get("WATCHING_SEEDS", "3"))), indirect=True)
def test_whatever_is_done_to_the_libraries_the_database_comes_to_hold(docker, config, seed):  # noqa: F811
    rng = random.Random(seed + 10_000)
    server = docker()
    one, two = server.one.path, server.two.path
    # From before the first look has ended, on.
    for _ in range(6):
        for _ in range(rng.randint(1, 12)):
            _crossed(rng, one, two) if rng.random() < 0.1 else _something(rng, rng.choice([one, two]), NAMES)
            if rng.random() < 0.3:
                time.sleep(rng.random() * 0.05)
        time.sleep(rng.choice([0.0, 0.2, 0.6]))
    try:
        until(lambda: server.is_watched(server.one) and server.is_watched(server.two), within=30)
        until(lambda: _is_settled(server), within=30)
    except AssertionError as exc:
        watcher = server.watcher
        left = {name: getattr(watcher, name) for name in ("_changed", "_moves", "_gone", "_left")}
        job = server.state.look_jobs.current
        raise AssertionError(
            f"not settled: watched {watcher.whole()}, busy {server.busy()} with {job and job.action}, left {left}, "
            f"why {server.watching._why}, said {server.said()[-12:]}"
        ) from exc

    problems = []
    for library in (server.one, server.two):
        found = reconcile_library(config, dry_run=True, folder_id=library.id)
        marked = {
            pack["stl_out_path"]
            for pack in server.conn.execute("SELECT stl_out_path FROM packs WHERE missing_since IS NOT NULL")
        }
        for kind in ("adopted", "resynced", "moved", "folders_carried", "folders_carried_in", "conflicts", "failures"):
            if getattr(found, kind):
                problems.append((library.label, kind, getattr(found, kind)))
        for pack in library_db.list_packs(server.conn):
            folder = Path(pack["stl_out_path"])
            if not folder.is_relative_to(library.path):
                continue
            if folder.is_dir() == (str(folder) in marked):
                problems.append((str(folder), "is there" if folder.is_dir() else "is gone", "and marked otherwise"))
            held = {
                str(path.relative_to(folder)): path.stat().st_size for path in folder.rglob("*.stl") if path.is_file()
            } if folder.is_dir() else None
            known = {
                model["relative_path"]: model["size_bytes"]
                for model in library_db.list_models(server.conn, pack["id"])
            }
            if held is not None and held != known:
                problems.append((str(folder), "holds", held, "known", known))
    assert not problems, problems
