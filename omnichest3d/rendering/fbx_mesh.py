"""FBX for the thumbnails and the 3D view: read by ufbx, and by assimp only
where ufbx cannot.

WHY UFBX. assimp refuses FBX 6.1 - the format of 2010 and earlier, 353 of
the 1,583 FBX of two libraries - and needs 42 times a file's size in memory,
so it refuses the largest too. ufbx (rendering/ufbx/, v0.23.1, MIT) reads
every FBX from version 3000. All 1,583 were read by both: ufbx drew every
one of the 1,203 assimp had drawn, and 352 of the other 380 - the FBX 6.1
files, the 11 refused for their size and one on which assimp crashes - with
the same triangles where both read (1,185 of 1,209 to the triangle, the rest
within 3.3%), at 0.95 GB and at most 9 times its size of memory, and its
reading took 7 minutes where assimp's took 183. Of the 28 it did not draw,
27 hold no triangles and one is damaged, which assimp cannot read either.

AS IT IS STORED. Neither reader turns a model by the up axis the file
declares: drawn as stored, tabletop miniatures stand on their base. Where
the two differed - 11 files whose parts carry FBX's own pre-rotations, which
assimp leaves out - ufbx's is the file's own, and the cars, figures and
helmet among them stand upright.

ASSIMP AFTER UFBX only for a file of ASSIMP_FALLBACK_MAX_BYTES or less. A
model's memory is set aside by ufbx's estimate (config.render_size_ weight),
and assimp needs 42 times its size: the band of models drawn side by side
allows a 100 MB file's 5.2 GB, and nothing larger is handed to assimp in a
worker that was given ufbx's share. Of those 1,583 files, assimp read none
that ufbx could not. Without the library built (scripts/build-readers.sh),
assimp reads every FBX, at its own estimate, and the log says so once.

The library is ctypes over rendering/ufbx/omnichest_ufbx.c, which hands back
the triangles in world space as one float array; it is loaded on first
use in each process, so the server's own process never loads it.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
from pathlib import Path

import numpy as np

from omnichest3d import config as config_module
from omnichest3d.rendering import assimp_thumbnail
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail
from omnichest3d.rendering.result import RenderResult, SkipReason

log = logging.getLogger(__name__)

#: The largest FBX assimp reads after ufbx could not (see the docstring).
ASSIMP_FALLBACK_MAX_BYTES = 100_000_000

NO_TRIANGLES = "the reader found no triangles in it"


class UfbxError(ValueError):
    """ufbx could not read the file; the message is its own."""


class _Mesh(ctypes.Structure):
    """omnichest_ufbx.c's omnichest_mesh, field for field."""

    _fields_ = [
        ("xyz", ctypes.POINTER(ctypes.c_float)),
        ("triangles", ctypes.c_size_t),
        ("version", ctypes.c_uint),
        ("error", ctypes.c_char * 1024),
    ]


@functools.cache
def _library() -> ctypes.CDLL | None:
    """The built reader, or None - said once a process - when it is not."""
    path = config_module.UFBX_LIBRARY
    try:
        library = ctypes.CDLL(str(path))
    except OSError as e:
        log.warning(
            "FBX files are read by assimp alone, which cannot read FBX 6.1: the ufbx reader is not built "
            "(%s). scripts/build-readers.sh builds it.",
            e,
        )
        return None
    library.omnichest_load.argtypes = [ctypes.c_char_p, ctypes.POINTER(_Mesh)]
    library.omnichest_load.restype = ctypes.c_int
    library.omnichest_free.argtypes = [ctypes.POINTER(_Mesh)]
    library.omnichest_free.restype = None
    return library


def ufbx_triangles(model_path: Path) -> np.ndarray | None:
    """(N, 3, 3) float32 triangles in world space, as the file stores them;
    None when the reader is not built. Raises UfbxError for a file it
    cannot read."""
    library = _library()
    if library is None:
        return None
    mesh = _Mesh()
    if library.omnichest_load(os.fsencode(model_path), ctypes.byref(mesh)) != 0:
        raise UfbxError(" ".join(mesh.error.decode("utf-8", "replace").split()) or "ufbx could not read it")
    try:
        if not mesh.triangles:
            return np.empty((0, 3, 3), np.float32)
        flat = np.ctypeslib.as_array(mesh.xyz, shape=(mesh.triangles * 9,))
        return flat.reshape(-1, 3, 3).copy()
    finally:
        library.omnichest_free(ctypes.byref(mesh))


def _assimp_may_try(model_path: Path) -> bool:
    try:
        return model_path.stat().st_size <= ASSIMP_FALLBACK_MAX_BYTES
    except OSError:
        return False


def render_fbx_thumbnail(model_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """The thumbnail backfill's renderer for `.fbx` (execution/thumbnailing
    ._RENDERERS)."""
    foreign = assimp_thumbnail._not_a_model(model_path, conclusive_only=True)
    if foreign is not None:
        return foreign
    try:
        vectors = ufbx_triangles(model_path)
    except UfbxError as e:
        refused: UfbxError | None = e
        vectors = None
    else:
        refused = None
        if vectors is None:  # not built: assimp
            return assimp_thumbnail.render_assimp_thumbnail(model_path, size, orientation)
        if vectors.shape[0]:
            return render_mesh_thumbnail(vectors, size, orientation)
    also = ""
    if _assimp_may_try(model_path):
        instead = assimp_thumbnail.render_assimp_thumbnail(model_path, size, orientation)
        if instead.image is not None:
            log.info("model %s: read by assimp, ufbx could not (%s)", model_path, refused or NO_TRIANGLES)
            return instead
        also = instead.detail
    if refused is not None:
        return assimp_thumbnail._not_a_model(model_path) or RenderResult.skipped(
            SkipReason.UNREADABLE, _both(refused, also)
        )
    return assimp_thumbnail._not_a_model(model_path) or RenderResult.skipped(SkipReason.NO_GEOMETRY, NO_TRIANGLES)


def load_fbx_vectors(model_path: Path) -> np.ndarray:
    """(N, 3, 3) triangles for the 3D view's mesh route (webui/mesh_export.py).
    Raises ValueError, as every loader there does."""
    try:
        vectors = ufbx_triangles(model_path)
    except UfbxError as e:
        refused: UfbxError | None = e
    else:
        refused = None
        if vectors is None:
            return assimp_thumbnail.load_assimp_vectors(model_path)
        if vectors.shape[0]:
            return vectors
    also = ""
    if _assimp_may_try(model_path):
        try:
            return assimp_thumbnail.load_assimp_vectors(model_path)
        except ValueError as e:
            also = str(e)
    raise ValueError(_both(refused, also) if refused is not None else NO_TRIANGLES)


def _both(refused: UfbxError, also: str) -> str:
    """Why neither reader could: ufbx's words, which for a damaged file are
    often only "Failed to load", and assimp's, which say where."""
    return f"ufbx: {refused}; assimp: {also}" if also and also != NO_TRIANGLES else str(refused)
