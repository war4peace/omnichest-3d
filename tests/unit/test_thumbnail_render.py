"""The kept spawn worker that re-renders one model's thumbnail with a saved
orientation (webui/thumbnail_render.py). Mirrors test_mesh_export's checks for
MeshConverter: one worker, a real render off-process, and a killed worker
degraded rather than propagated."""

from __future__ import annotations

from concurrent.futures.process import BrokenProcessPool

from omnichest3d.config import Config
from omnichest3d.rendering.result import SkipReason
from omnichest3d.webui import thumbnail_render


def _config(tmp_path, **overrides) -> Config:
    base = {
        "stl_dl_path": tmp_path / "stl_dl",
        "stl_tmp_path": tmp_path / "stl_tmp",
        "stl_out_path": tmp_path / "stl_out",
        "config_path": tmp_path / "config",
        "log_level": "INFO",
        "free_space_floor_gb": 50.0,
        "free_space_safety_margin": 1.15,
    }
    return Config(**{**base, **overrides})


def test_the_renderer_keeps_one_worker():
    assert thumbnail_render.WORKER_COUNT == 1


def test_a_real_model_re_renders_off_process_and_writes_the_img(tmp_path, cube_stl):
    """A render returns the small BLOB's bytes and, worker-side, writes
    the full-size _img_ preview - the file other software opens."""
    model_dir = tmp_path / "stl_out" / "pack"
    cube_stl(model_dir / "model.stl")
    config = _config(tmp_path)

    renderer = thumbnail_render.ThumbnailRenderer()
    try:
        result = renderer.render(config, model_dir / "model.stl", None, library_root=config.stl_out_path)
        assert result.image is not None and result.reason is None
        assert (model_dir / "_img_" / "model.jpg").is_file()
    finally:
        renderer.shutdown()


class _BrokenPool:
    """A pool whose next submit resolves to a BrokenProcessPool, the
    OOM-kill signature, without spawning anything."""

    def submit(self, *args, **kwargs):
        class _Future:
            def result(self_inner):
                raise BrokenProcessPool("worker gone")

        return _Future()

    def shutdown(self, **kwargs):
        pass


def test_a_killed_worker_is_degraded_not_raised_and_the_pool_is_rebuilt(tmp_path):
    """A worker taken mid-render must not raise into the save route: the
    render comes back as the killed-worker skip (so the old thumbnail is
    kept), and the pool is reset so the next save gets a fresh one."""
    renderer = thumbnail_render.ThumbnailRenderer()
    try:
        renderer._pool = _BrokenPool()
        result = renderer.render(_config(tmp_path), tmp_path / "x.stl", None)
        assert result.image is None
        assert result.reason is SkipReason.RENDER_ERROR
        assert renderer._pool is None  # rebuilt on next use
    finally:
        renderer.shutdown()
