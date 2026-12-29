"""One kept spawn worker that re-renders a single model's thumbnail with
a saved orientation.

When an admin turns a model upright in the 3D preview and saves, the row
must show the corrected picture - "wait, then it is fixed". Rendering it
re-reads the whole model and builds its mesh, which for a 128 MB part is
a mesh a browser would struggle with and for a 1 GB one is more than the
server should ever hold. So the render runs HERE, in a separate process,
exactly as the 3D viewer's mesh conversion does
(webui/mesh_export.MeshConverter): a worker that dies to the OOM killer
costs the one re-render it was doing, not the server.

The worker writes the _img_ preview file itself (execution/thumbnailing
does that worker-side already) and returns the small BLOB's bytes; the
PARENT records them in the database, because nothing holding a sqlite3
connection belongs in a spawn worker.

No FastAPI in here, so it is tested without a server.
"""

from __future__ import annotations

import multiprocessing
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from omnichest3d.config import Config
from omnichest3d.execution import thumbnailing
from omnichest3d.execution.thumbnailing import ThumbnailRender, _killed_worker, rerender_model_task

#: One worker, for the same reason MeshConverter keeps one: a second
#: concurrent re-render is a second large mesh in memory beside the first.
#: Saves queue on the semaphore instead.
WORKER_COUNT = 1


class ThumbnailRenderer:
    """One spawn worker that re-renders a model's thumbnail on demand.

    Created on first use and kept, because the first render pays for
    importing VTK and numpy-stl into the worker and a kept pool spends
    that once. `create_app` puts one on `app.state.thumbnail_renderer`
    and shuts it down when the server stops.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: One re-render at a time, so saves queue rather than stack a
        #: second mesh in memory beside the first.
        self._slot = threading.BoundedSemaphore(1)
        self._pool: ProcessPoolExecutor | None = None

    def _get_pool(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(
                    max_workers=WORKER_COUNT,
                    mp_context=multiprocessing.get_context("spawn"),
                )
            return self._pool

    def _reset(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def render(
        self,
        config: Config,
        model_path: Path,
        orientation: str | None,
        keep_existing: bool = False,
        *,
        library_root: Path | None = None,
        read_only: bool = False,
        by_name: bool = False,
    ) -> ThumbnailRender:
        """Re-render `model_path` with `orientation`, returning the
        ThumbnailRender (its `image` is the small BLOB's bytes, or None
        with a reason). A worker killed mid-render comes back as the
        killed-worker skip rather than an exception, so the save route can
        keep the old picture and say what happened - the same graceful
        degradation the backfill uses (execution/thumbnailing).

        `keep_existing` leaves the full-size preview on disk alone, for a
        model whose preview the archive carried in. The caller decides,
        because the caller has the database, as it does `by_name`: the
        model's preview named by its whole file name."""
        with self._slot:
            pool = self._get_pool()
            try:
                return pool.submit(
                    rerender_model_task,
                    config,
                    model_path,
                    orientation,
                    keep_existing,
                    # The library the model is in, which its preview
                    # folder is checked against - and whether it is
                    # read-only, when the preview is owed instead.
                    library_root=library_root,
                    read_only=read_only,
                    # Read here, in the server, and sent: the worker would
                    # read its own freshly imported copy otherwise
                    # (execution/thumbnailing._render_small_and_save_preview).
                    preview_size_px=thumbnailing.PREVIEW_SIZE_PX,
                    by_name=by_name,
                ).result()
            except BrokenProcessPool:
                self._reset()
                return _killed_worker()

    def shutdown(self) -> None:
        self._reset()
