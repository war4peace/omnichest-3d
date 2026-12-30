"""The mesh the 3D viewer draws, as binary STL.

The browser parses exactly one format. A binary STL file already is that
format and is served as it stands; anything else - an ASCII STL, and
3MF, OBJ, FBX and Blender - is read by the same loader the thumbnail
pipeline uses and written out as binary STL. That keeps the 3D view and
the thumbnail agreeing about what a file contains, which a second reader
in JavaScript would not: three.js's 3MFLoader, for one, ignores the
Production Extension most of this library's 3MFs are built on.

Conversion runs in a SEPARATE PROCESS, not in the server. A mesh the loaders
build can be gigabytes, and a file that asks for more than the machine has is
taken by the OOM killer with SIGKILL - which, in-process, would take the
server and every background job with it. MeshConverter owns one spawn worker
for the job; a worker that dies costs the one conversion it was running, and
the pool is rebuilt for the next. The mesh never crosses back into the server:
the worker writes the STL to a file the cache names (webui/mesh_cache.py) and
returns only its triangle count. The same worker judges a file on its first
view (judge), as the check job reads it, so a reader that takes the machine's
memory costs the worker there too.

No FastAPI in here, so all of it is tested without a server.
"""

from __future__ import annotations

import contextlib
import multiprocessing
import os
import struct
import threading
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import numpy as np
from stl import mesh as stl_mesh

from omnichest3d import orientation as orientation_module
from omnichest3d.rendering.assimp_thumbnail import ASSIMP_EXTS, load_assimp_vectors
from omnichest3d.rendering.cad_mesh import CAD_EXTS, Limits, load_cad_exact, load_cad_vectors, read_cad
from omnichest3d.rendering.container_meshes import CONTAINER_EXTS, load_container_vectors
from omnichest3d.rendering.fbx_mesh import load_fbx_vectors
from omnichest3d.rendering.integrity import Verdict
from omnichest3d.rendering.mesh_render import _drop_non_finite
from omnichest3d.rendering.model_reading import CHECKED_EXTS, read_model
from omnichest3d.rendering.obj_thumbnail import load_obj_vectors
from omnichest3d.rendering.stl_thumbnail import load_stl_vectors
from omnichest3d.rendering.threemf_mesh import load_3mf_vectors
from omnichest3d.rendering.threemf_view import load_3mf_printed, load_3mf_view

#: Part of every converted response's ETag, and of every cache file's
#: name. Bump it after any change to a loader or to vectors_to_binary_stl,
#: or browsers keep the old mesh for as long as IMAGE_CACHE_CONTROL lets
#: them and the cache serves the stale file it named under the old number.
#: 2: the STL loader reads a text STL's every whole facet, of every solid.
#: 3: it reads every whole record of a binary STL whose header counts
#: other than it holds, and a converted STL is its sound part. 4: an FBX
#: is read by ufbx, which applies the rotations FBX keeps on a model's
#: parts. 5: a 3MF's triangles carry their filament and plate, its painted
#: triangles are split as painted, and its helper shapes are left out. 6:
#: a 3MF's copy downloaded upright leaves them out too. 7: a 3MF's
#: triangles carry their part's layer.
MESH_EXPORT_VERSION = 7

_HEADER_BYTES = 80
_COUNT_BYTES = 4
#: 12 bytes of normal, 36 of vertices, 2 of attributes - numpy-stl's
#: Mesh.dtype is exactly this record, which is why the writer below needs
#: no Mesh object.
_RECORD_BYTES = 50

#: How many worker processes MeshConverter keeps. One, on purpose: a
#: second concurrent conversion is a second multi-gigabyte mesh in memory
#: beside the first, which the thumbnails avoid by starting a model only
#: beside what leaves it the memory (thumbnailing._fits_beside). Requests
#: queue instead (the semaphore).
WORKER_COUNT = 1

#: What each extension is read with. Every loader returns an (N, 3, 3)
#: triangle array or raises. The keys are viewer.MESH_ROUTE_EXTS, and a
#: test holds the two together and to execution/thumbnailing._RENDERERS.
_LOADERS: dict[str, Callable[[Path], np.ndarray]] = {
    "stl": load_stl_vectors,
    "3mf": load_3mf_vectors,
    "obj": load_obj_vectors,
    "fbx": load_fbx_vectors,
    # Blender and the eleven other formats assimp reads.
    **dict.fromkeys(sorted(ASSIMP_EXTS), load_assimp_vectors),
    # The six that are unpacked from a container.
    **dict.fromkeys(sorted(CONTAINER_EXTS), load_container_vectors),
    # STEP and IGES. Both tasks below read them with limits of their own.
    **dict.fromkeys(sorted(CAD_EXTS), load_cad_vectors),
}

#: What a mesh's header says, and what the header of one read at the lower
#: precision says after it, for want of memory or time (rendering/cad_mesh.py).
#: viewer-worker.js looks for the second, and the view then says so.
_HEADER = b"OmniChest 3D mesh export"
_LOWER_PRECISION = b", lower precision"


class MeshConversionKilled(RuntimeError):
    """The conversion worker died mid-job - almost always the OOM killer
    taking it for a mesh too large to hold - or ran past its time and was
    stopped. The route answers 503; the pool has already been rebuilt for
    the next request."""


class ConverterBusy(RuntimeError):
    """No conversion could start in time, because others are running or
    waiting. The route answers 503 with Retry-After, and nothing was done."""


#: How long a request waits for the one conversion slot, and how many may
#: wait at once. Every sync route runs on anyio's 40-thread pool, and a
#: request waiting here holds one of those threads - with no limit, a few
#: impatient reloads of large models could take them all and stall every
#: other page. Past either limit the answer is 503 and "try again", which
#: viewer.js shows as it is.
SLOT_WAIT_SECONDS = 60.0
MAX_WAITING = 4

#: A conversion's time limit is the mesh the model holds (the measure a
#: render's time limit uses, config.mesh_size_weight) at this many bytes a
#: second, on top of a fixed allowance. Generous on purpose - the
#: thumbnail backfill drew 829 large models in 0.05 to 1.7 s a MB of file
#: - since the limit is only there so that a worker that will never finish
#: does not hold a thread, the slot and its memory for ever.
CONVERT_BASE_SECONDS = 120.0
CONVERT_BYTES_PER_SECOND = 2_000_000


def unpacked_bytes(path: Path) -> int | None:
    """How many bytes a `.3mf`'s geometry holds unpacked, as its archive's
    directory says, with nothing unpacked: what the viewer judges a large one
    by (viewer.judged_unpacked). None when that cannot be read, which the
    conversion then says better."""
    try:
        with zipfile.ZipFile(path) as archive:
            return sum(part.file_size for part in archive.infolist() if part.filename.lower().endswith(".model"))
    except (OSError, ValueError, NotImplementedError, zipfile.BadZipFile):
        return None


def conversion_timeout_seconds(weighted_bytes: int) -> float:
    return CONVERT_BASE_SECONDS + weighted_bytes / CONVERT_BYTES_PER_SECOND


class ConversionSlot:
    """One conversion at a time, with a queue that is short and not
    patient.

    Re-entrant for the thread that holds it, so mesh_cache.get_or_build
    can take it to re-check the cache and then call the converter, which
    takes it too, without deadlocking against itself.
    """

    def __init__(self, wait_seconds: float = SLOT_WAIT_SECONDS, max_waiting: int = MAX_WAITING) -> None:
        self._semaphore = threading.BoundedSemaphore(1)
        self._lock = threading.Lock()
        self._waiting = 0
        self._held = threading.local()
        self.wait_seconds = wait_seconds
        self.max_waiting = max_waiting

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        if getattr(self._held, "yes", False):
            yield
            return
        # Straight in when it is free; only a request that has to wait
        # counts against the queue.
        if not self._semaphore.acquire(blocking=False):
            with self._lock:
                if self._waiting >= self.max_waiting:
                    raise ConverterBusy("other models are waiting to be converted; try again in a moment")
                self._waiting += 1
            try:
                acquired = self._semaphore.acquire(timeout=self.wait_seconds)
            finally:
                with self._lock:
                    self._waiting -= 1
            if not acquired:
                raise ConverterBusy("another model is being converted; try again in a moment")
        self._held.yes = True
        try:
            yield
        finally:
            self._held.yes = False
            self._semaphore.release()


def is_binary_stl(path: Path, size: int) -> bool:
    """True exactly when the size is 84 + 50 x the declared count.

    The size decides, not the header: a binary STL's 80 header bytes are
    free-form and often start with "solid", which is the word an ASCII
    STL starts with too."""
    with path.open("rb") as handle:
        head = handle.read(_HEADER_BYTES + _COUNT_BYTES)
    if len(head) < _HEADER_BYTES + _COUNT_BYTES:
        return False
    (count,) = struct.unpack("<I", head[_HEADER_BYTES:])
    return size == _HEADER_BYTES + _COUNT_BYTES + _RECORD_BYTES * count


def vectors_to_binary_stl(
    vectors: np.ndarray,
    marks: np.ndarray | None = None,
    layers: np.ndarray | None = None,
    *,
    paints: np.ndarray | None = None,
    coarse: bool = False,
) -> bytearray:
    """Binary STL with zero normals - the browser computes its own, as
    many exporters' zero normals oblige it to anyway. Non-finite
    triangles are dropped first, as mesh_render drops them, so the 3D
    view and the thumbnail draw the same triangles. `marks`, one for each
    triangle, go into the two attribute bytes of its record: the filament
    and plate threemf_view found, which only the 3D view is sent. So are
    the `layers`, as the first number of the normal nobody reads. `paints`
    takes the two numbers after it: a CAD file's own color for the triangle,
    0xRRGGBB and 1 more, 0 for none, and how opaque it is. A 3MF's colors
    are the page's to give, since a pack's list shows them too. `coarse` is
    said in the header."""
    vectors = np.asarray(vectors, dtype=np.float32)
    finite, dropped = _drop_non_finite(vectors)
    sound = np.isfinite(vectors).all(axis=(1, 2)) if dropped else slice(None)
    # The records are written where they are sent from: a mesh can be 0.9 GB.
    head = _HEADER_BYTES + _COUNT_BYTES
    data = bytearray(head + len(finite) * _RECORD_BYTES)
    header = (_HEADER + (_LOWER_PRECISION if coarse else b"")).ljust(_HEADER_BYTES, b" ")
    data[:head] = header + struct.pack("<I", len(finite))
    records = np.frombuffer(data, dtype=stl_mesh.Mesh.dtype, offset=head)
    records["vectors"] = finite
    if marks is not None:
        records["attr"][:, 0] = marks[sound]
    if layers is not None:
        records["normals"][:, 0] = layers[sound]
    if paints is not None:
        records["normals"][:, 1:] = paints[sound]
    return data


def can_convert(ext: str) -> bool:
    return ext.lower() in _LOADERS


def _triangle_count(stl_bytes: int) -> int:
    return (stl_bytes - _HEADER_BYTES - _COUNT_BYTES) // _RECORD_BYTES


def _cad_as_stl(path: Path, limits: Limits | None) -> bytes:
    """A CAD file with the colors read of it, and at the lower precision where
    the memory or the time does not last for the full one."""
    mesh = read_cad(path, limits)
    if not mesh.colours:
        return vectors_to_binary_stl(mesh.vectors, coarse=mesh.coarse)
    told = np.array([(0.0, 0.0), *((colour.rgb + 1, colour.opacity) for colour in mesh.colours)], dtype=np.float32)
    return vectors_to_binary_stl(mesh.vectors, mesh.marks, paints=told[mesh.marks], coarse=mesh.coarse)


def _convert_task(path_str: str, ext: str, destination_str: str, limits: Limits | None = None) -> int:
    """Runs in the worker process: load the file, write it out as binary
    STL to `destination`, and return only the triangle count. The mesh
    itself never leaves the worker - the parent renames the file the
    cache asked for and serves it from disk. A 3MF is read for its colors
    too (threemf_view), and so is a CAD file, within `limits`."""
    if ext.lower() == "3mf":
        data = vectors_to_binary_stl(*load_3mf_view(Path(path_str)))
    elif ext.lower() in CAD_EXTS:
        data = _cad_as_stl(Path(path_str), limits)
    else:
        data = vectors_to_binary_stl(_LOADERS[ext.lower()](Path(path_str)))
    Path(destination_str).write_bytes(data)
    return _triangle_count(len(data))


#: What the first view judges: every format the corrupted rule knows
#: (rendering/model_reading.py).
JUDGED_EXTS = CHECKED_EXTS


def _judge_task(path_str: str, ext: str) -> Verdict | None:
    """Runs in the worker process: the verdict the check job makes of the
    file (model_reading.read_model) - a binary STL a chunk of records at a
    time, a text STL for its whole facets, an OBJ's lines, a 3MF's zip, a
    Blender file's blocks - or None when it cannot be judged."""
    return read_model(path_str, ext).verdict


def _upright_task(path_str: str, ext: str, code: str, destination_str: str, limits: Limits | None = None) -> int:
    """Runs in the worker process, like `_convert_task`, but bakes a
    non-identity orientation into the exported mesh: load the file, turn
    every vertex by `code`, and write the result out as binary STL. This
    is the only place the correction is baked into geometry - every
    preview applies it at draw time; the download is the one copy carried
    away, so it has to carry the turn in the file itself. A 3MF's helper
    shapes are left out of it, as they are of the view: in an STL a
    cut-out would be a solid part. A CAD file is read at the full precision
    or not at all: people print this copy."""
    if ext.lower() in CAD_EXTS:
        read = load_cad_exact(Path(path_str), limits)
    else:
        read = (load_3mf_printed if ext.lower() == "3mf" else _LOADERS[ext.lower()])(Path(path_str))
    vectors = orientation_module.apply(read, code)
    data = vectors_to_binary_stl(vectors)
    Path(destination_str).write_bytes(data)
    return _triangle_count(len(data))


def upright_kind(code: str) -> str:
    """The mesh-cache `kind` segment (and ETag token) for an upright bake
    of orientation `code`. The stored code is nine ints with commas and
    minus signs, neither allowed in a cache-file segment (`-` is the
    field separator); "-1" becomes "n1" and commas drop, giving a compact
    lowercase-alnum token unique to the orientation."""
    return "up" + code.replace(",", "").replace("-", "n")


def upright_etag(st_mtime_ns: int, st_size: int, code: str) -> str:
    """An upright download's validator: the source file's identity, the
    orientation baked in, and the converter's version - so a re-imported
    file, a different turn, or a fixed exporter each read as a new mesh."""
    return f'"{st_mtime_ns}-{st_size}-{upright_kind(code)}-m{MESH_EXPORT_VERSION}"'


def _die_task(*_args: object) -> int:
    """Only the killed-worker test submits this. It ends the worker the
    way an OOM SIGKILL does - abruptly, with no exception the pool can
    return - so MeshConverter has to notice the broken pool and rebuild
    it. It lives here, rather than in the test, because a spawn worker
    imports this module and cannot import a test one."""
    os._exit(1)


def _sleep_task(seconds: float) -> int:
    """Only the timeout test submits this: a job that runs past its limit,
    so MeshConverter has to stop the worker and rebuild. Here for the
    reason _die_task is."""
    import time

    time.sleep(seconds)
    return 0


class MeshConverter:
    """One spawn worker that converts a mesh file to binary STL on disk.

    Created on first use and kept, because the first conversion pays for
    importing numpy-stl and VTK in the worker and a kept pool spends that
    once. `create_app` puts one on `app.state.mesh_converter` and shuts
    it down when the server stops.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: One conversion at a time, so requests queue rather than stack a
        #: second mesh in memory beside the first - and the queue is
        #: bounded in length and in patience (ConversionSlot).
        self.slot = ConversionSlot()
        self._pool: ProcessPoolExecutor | None = None

    def _get_pool(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(
                    max_workers=WORKER_COUNT,
                    mp_context=multiprocessing.get_context("spawn"),
                )
            return self._pool

    def _reset(self, *, kill: bool = False) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is None:
            return
        if kill:
            # shutdown() does not stop a task already running, so a worker
            # that ran out of time would go on holding its memory. There is
            # no public way to reach the processes; if a Python upgrade
            # moves this, the worker is merely left to finish on its own.
            for process in list(getattr(pool, "_processes", {}).values()):
                with contextlib.suppress(Exception):
                    process.kill()
        pool.shutdown(wait=False, cancel_futures=True)

    def _run(self, task: Callable[..., object], *args: object, timeout: float | None = None):
        with self.slot.hold():
            pool = self._get_pool()
            try:
                return pool.submit(task, *args).result(timeout=timeout)
            except FutureTimeout as e:
                self._reset(kill=True)
                raise MeshConversionKilled(
                    f"the conversion took longer than {timeout:.0f} s and was stopped"
                ) from e
            except BrokenProcessPool as e:
                self._reset()
                raise MeshConversionKilled(
                    "the conversion worker was killed, most likely for a mesh "
                    "too large to hold"
                ) from e

    def convert(
        self,
        path: Path,
        ext: str,
        destination: Path,
        *,
        timeout: float | None = None,
        limits: Limits | None = None,
    ) -> int:
        """Convert `path` into binary STL at `destination`, returning the
        triangle count written. Raises the loader's own error for a bad
        file, MeshConversionKilled if the worker died or ran past
        `timeout`, or ConverterBusy if no slot came free in time. `limits`
        are a CAD file's (rendering/cad_mesh.py)."""
        return self._run(_convert_task, str(path), ext.lower(), str(destination), limits, timeout=timeout)

    def judge(self, path: Path, ext: str, *, timeout: float | None = None) -> Verdict | None:
        """The verdict on `path`, read in the worker as the check job reads
        it, or None when it cannot be judged. Raises as `convert` does for
        a dead or slow worker or no slot."""
        return self._run(_judge_task, str(path), ext.lower(), timeout=timeout)

    def convert_upright(
        self,
        path: Path,
        ext: str,
        code: str,
        destination: Path,
        *,
        timeout: float | None = None,
        limits: Limits | None = None,
    ) -> int:
        """Like `convert`, but bakes orientation `code` into the exported
        binary STL at `destination`. `code` must be a non-identity valid
        orientation - the caller checks that before spending the worker."""
        return self._run(_upright_task, str(path), ext.lower(), code, str(destination), limits, timeout=timeout)

    def shutdown(self) -> None:
        self._reset()


def export_etag(st_mtime_ns: int, st_size: int) -> str:
    """A converted mesh's validator: the source file's identity plus the
    converter's version, so a changed file and a fixed loader both read
    as a new mesh."""
    return f'"{st_mtime_ns}-{st_size}-m{MESH_EXPORT_VERSION}"'
