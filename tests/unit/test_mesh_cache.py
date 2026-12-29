"""webui/mesh_cache.py: the converted-mesh cache and its bounded,
own-files-only pruning."""

from __future__ import annotations

import logging
import os
import time
from types import SimpleNamespace

from omnichest3d.webui import mesh_cache


def _stat(mtime_ns: int, size: int) -> SimpleNamespace:
    return SimpleNamespace(st_mtime_ns=mtime_ns, st_size=size)


def _make_cache_file(config_path, model_id, size, *, mtime_ns=1, real_mtime=None):
    """A file named exactly as the cache names its own, filled to `size`,
    with its filesystem mtime optionally pinned (for LRU order)."""
    path = mesh_cache.cache_path(config_path, model_id, mtime_ns, size)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if real_mtime is not None:
        os.utime(path, (real_mtime, real_mtime))
    return path


def test_the_cache_is_pruned_oldest_first_to_its_cap(tmp_path):
    oldest = _make_cache_file(tmp_path, 1, 100, mtime_ns=1, real_mtime=1_000)
    middle = _make_cache_file(tmp_path, 2, 100, mtime_ns=2, real_mtime=2_000)
    newest = _make_cache_file(tmp_path, 3, 100, mtime_ns=3, real_mtime=3_000)

    removed = mesh_cache.prune_mesh_cache(tmp_path, cap_bytes=250)

    assert removed == 1
    assert not oldest.exists()
    assert middle.exists() and newest.exists()


def test_pruning_leaves_files_it_did_not_write(tmp_path):
    cache_a = _make_cache_file(tmp_path, 1, 100, mtime_ns=1, real_mtime=1_000)
    cache_b = _make_cache_file(tmp_path, 2, 100, mtime_ns=2, real_mtime=2_000)
    foreign = mesh_cache.cache_dir(tmp_path) / "notes.txt"
    foreign.write_bytes(b"not mine")
    almost = mesh_cache.cache_dir(tmp_path) / "1-2-3-full.stl"  # missing the -m<version>
    almost.write_bytes(b"y" * 100)

    removed = mesh_cache.prune_mesh_cache(tmp_path, cap_bytes=1)

    assert removed == 2
    assert not cache_a.exists() and not cache_b.exists()
    assert foreign.exists() and almost.exists()  # neither matches a cache name


def test_a_cap_of_zero_prunes_nothing(tmp_path):
    _make_cache_file(tmp_path, 1, 1_000, mtime_ns=1)
    assert mesh_cache.prune_mesh_cache(tmp_path, cap_bytes=0) == 0


def test_get_or_build_builds_once_then_hits(tmp_path):
    stat = _stat(111, 222)
    builds = []

    def build(destination):
        builds.append(destination)
        destination.write_bytes(b"mesh")
        return 1

    first = mesh_cache.get_or_build(tmp_path, 7, stat, 0, build)
    second = mesh_cache.get_or_build(tmp_path, 7, stat, 0, build)

    assert first == second
    assert len(builds) == 1  # the second call was a hit
    assert first.read_bytes() == b"mesh"


def test_a_changed_source_gets_a_new_cache_entry(tmp_path):
    def build(destination):
        destination.write_bytes(b"mesh")
        return 1

    first = mesh_cache.get_or_build(tmp_path, 7, _stat(111, 222), 0, build)
    # Same model id, a re-imported source: different mtime and size.
    second = mesh_cache.get_or_build(tmp_path, 7, _stat(999, 555), 0, build)

    assert first != second
    assert first.exists() and second.exists()


def test_a_kind_gets_its_own_entry_beside_full(tmp_path):
    """The baked-upright download shares the cache with the viewer's
    orientation-agnostic mesh; the `kind` segment keeps the two apart, so
    the same source builds (and keeps) both without one serving the
    other."""
    stat = _stat(111, 222)
    built = []

    def build(destination):
        built.append(destination.name)
        destination.write_bytes(b"mesh")
        return 1

    full = mesh_cache.get_or_build(tmp_path, 7, stat, 0, build)
    up = mesh_cache.get_or_build(tmp_path, 7, stat, 0, build, kind="up100000n1010")

    assert full != up
    assert full.exists() and up.exists()
    assert len(built) == 2  # neither hit the other
    # And a prune sweeps both flavours (each matches a cache name).
    assert mesh_cache.prune_mesh_cache(tmp_path, cap_bytes=1) == 2


def test_a_failed_build_leaves_no_partial_file(tmp_path):
    stat = _stat(111, 222)

    def build(destination):
        destination.write_bytes(b"half")
        raise ValueError("loader blew up")

    try:
        mesh_cache.get_or_build(tmp_path, 7, stat, 0, build)
    except ValueError:
        pass
    target = mesh_cache.cache_path(tmp_path, 7, 111, 222)
    assert not target.exists()
    # And no temp file left behind either.
    assert list(mesh_cache.cache_dir(tmp_path).glob("*")) == []


# --- a mesh larger than the cap ---


def test_a_mesh_over_the_cap_is_returned_whole_and_every_other_entry_stays(tmp_path):
    """The prune after the build removed every other entry and then the
    mesh itself, and the route answered 500 after the conversion."""
    kept = [
        mesh_cache.get_or_build(tmp_path, i, _stat(1, 10), 100, lambda d: d.write_bytes(b"x" * 30)) for i in range(3)
    ]

    over = mesh_cache.get_or_build(tmp_path, 9, _stat(1, 10), 100, lambda d: d.write_bytes(b"y" * 500))

    assert over.read_bytes() == b"y" * 500
    assert mesh_cache.passing(over) and not any(mesh_cache.passing(path) for path in kept)
    assert all(path.exists() for path in kept)
    assert not mesh_cache.cache_path(tmp_path, 9, 1, 10).exists()
    mesh_cache.discard(over)
    assert not over.exists()
    assert sorted(mesh_cache.cache_dir(tmp_path).iterdir()) == sorted(kept)
    # One the cache keeps is never discarded.
    mesh_cache.discard(kept[0])
    assert kept[0].exists()


def test_the_prune_after_a_build_never_takes_the_mesh_just_built(tmp_path):
    """Whatever the clock says of its age: here the others are dated
    later, as a clock set back since they were cached leaves them."""
    later = time.time() + 86_400
    others = [_make_cache_file(tmp_path, i, 40, mtime_ns=i, real_mtime=later + i) for i in (1, 2)]

    built = mesh_cache.get_or_build(tmp_path, 9, _stat(1, 10), 100, lambda d: d.write_bytes(b"y" * 80))

    assert built == mesh_cache.cache_path(tmp_path, 9, 1, 10) and built.exists()
    assert [path.exists() for path in others] == [False, False]


def _send(response, *, gone_after: int | None = None) -> list[dict]:
    """The response sent as an ASGI server sends it; with `gone_after`,
    the browser goes away after that many messages."""
    import asyncio

    sent: list[dict] = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if gone_after is not None and len(sent) >= gone_after:
            raise OSError("the browser went away")
        sent.append(message)

    scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "query_string": b""}
    try:
        asyncio.run(response(scope, receive, send))
    except OSError:
        pass
    return sent


def test_a_mesh_not_kept_is_removed_once_sent_whole_or_not(tmp_path):
    over = mesh_cache.get_or_build(tmp_path, 9, _stat(1, 10), 100, lambda d: d.write_bytes(b"y" * 500))
    sent = _send(mesh_cache.MeshResponse(over, media_type="model/stl"))
    assert b"".join(m.get("body", b"") for m in sent) == b"y" * 500
    assert not over.exists()

    again = mesh_cache.get_or_build(tmp_path, 9, _stat(1, 10), 100, lambda d: d.write_bytes(b"y" * 500))
    assert again != over  # built again: it was not kept
    _send(mesh_cache.MeshResponse(again, media_type="model/stl"), gone_after=1)
    assert not again.exists()

    kept = mesh_cache.get_or_build(tmp_path, 1, _stat(1, 10), 100, lambda d: d.write_bytes(b"x" * 30))
    _send(mesh_cache.MeshResponse(kept, media_type="model/stl"))
    assert kept.exists()


def _temporary(config_path, model_id, *, hours_old: float, name=None):
    """A build's temporary file as get_or_build writes it,
    `.<cache name>.<32 hex>.tmp`, or under `name`, aged `hours_old`."""
    directory = mesh_cache.cache_dir(config_path)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (name or f".{mesh_cache.cache_name(model_id, 1, 2)}.{'ab' * 16}.tmp")
    path.write_bytes(b"half a mesh")
    when = time.time() - hours_old * 3600
    os.utime(path, (when, when))
    return path


def test_a_temporary_file_a_stopped_server_left_goes_and_nothing_else(tmp_path, caplog):
    """A server killed mid-build left its temporary file for good, since
    the leading dot keeps it out of the cache's names. The prune now takes
    one an hour old, cap or no cap, and leaves a younger one, which may be
    a build still writing, and every other name."""
    left = _temporary(tmp_path, 1, hours_old=2)
    writing = _temporary(tmp_path, 2, hours_old=0.5)
    others = [
        _temporary(tmp_path, 3, hours_old=2, name=".notes.tmp"),
        _temporary(tmp_path, 4, hours_old=2, name=f".{mesh_cache.cache_name(4, 1, 2)}.tmp"),
        _temporary(tmp_path, 5, hours_old=2, name=f"{mesh_cache.cache_name(5, 1, 2)}.{'ab' * 16}.tmp"),
        _temporary(tmp_path, 6, hours_old=2, name=f".{mesh_cache.cache_name(6, 1, 2)}.{'AB' * 16}.tmp"),
    ]
    folder = mesh_cache.cache_dir(tmp_path) / f".{mesh_cache.cache_name(7, 1, 2)}.{'cd' * 16}.tmp"
    folder.mkdir()

    with caplog.at_level(logging.INFO, logger="omnichest3d.webui.mesh_cache"):
        assert mesh_cache.prune_mesh_cache(tmp_path, cap_bytes=0) == 0

    assert not left.exists()
    assert writing.exists() and folder.is_dir() and all(path.exists() for path in others)
    assert any(
        record.getMessage().startswith("removed 1 mesh-cache temporary file(s), 11 bytes") for record in caplog.records
    )


def test_the_startup_tidy_takes_a_temporary_file_left(tmp_path):
    from tests.unit.test_appdata import _config
    from omnichest3d.appdata import tidy_appdata

    config = _config(tmp_path)
    left = _temporary(tmp_path, 1, hours_old=2)
    stray = _temporary(tmp_path, 2, hours_old=2, name="readme.txt")

    tidy_appdata(config)

    assert not left.exists() and stray.exists()
