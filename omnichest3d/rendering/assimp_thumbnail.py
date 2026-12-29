"""Blender, FBX and eleven more formats for the thumbnail renderer
(architecture.md, "Other formats"), through Open Asset Import
Library.

One module for every format assimp reads for this tool: Blender, an FBX ufbx cannot
read, and `.x`, `.3ds`, `.lwo`, `.cob`, `.dae`, `.ply`, `.glb`, `.smd`, `.pmx`,
`.vrm` and `.x3d` (ASSIMP_ EXTS). The extension appears only in the words a skip
uses, and in the one table of formats turned a quarter (Y_UP_EXTS). Everything else
is stl_thumbnail.py's shape: produce an (N, 3, 3) triangle-vertex array, hand it to
mesh_render, and say why when there isn't one.

WHY ASSIMP. Neither format can be read by anything already installed, and it is by
far the cheapest thing that can: `libassimp6` is 5 apt packages and 11 MB installed,
against Blender's 209 packages and 800 MB (and the `bpy` wheel, which is 402 MB and
pinned to Python 3.13, so it cannot be installed here at all). `impasse` binds it in
~50 KB of pure Python over cffi; `assimp-py` has no cp314 wheel.

THE READER'S OWN LIMITS, measured on a library of 1.2 million files rather than taken
from its documentation:

  * FBX: 40 of 50 real files read. Every one of the ten failures is the
    same refusal - `FBX-DOM unsupported, old format version, supported
    are only FBX 2011, FBX 2012 and FBX 2013`. A fifth of this library's
    FBX predates 2011 and assimp will not read it; those come back as
    UNREADABLE naming the version, which is the truth.
  * Blender: 115 of 120 read with real geometry. The other five are the
    dangerous ones and `_is_only_a_box` exists for them.

TWO THINGS ABOUT THE BINDING, both of which have to be worked around
and neither of which is our doing:

  * `AssimpError` derives from BaseException, not Exception - so it
    walks straight through an `except Exception`, which is how every
    other loader here catches a bad file. Caught by name below; getting
    it wrong would take a worker down on the first pre-2011 FBX instead
    of producing a skip.
  * It raises one sentence for every failure, "Could not import file!",
    and throws away the one assimp wrote. `_reader_error` gets it back,
    because for that fifth of the library assimp's sentence is the whole
    answer and the binding's is nothing.

WHAT IT ASKS FOR. `Triangulate`, because mesh_render takes triangles,
and `PreTransformVertices`, which flattens the scene graph into world
space - an FBX is a scene, not a mesh, and without it every part of a
396-mesh kitbash renders stacked at the origin. Nothing else: no
materials, no normals (mesh_render recomputes them at a feature angle),
no animation.

THE ELEVEN, read through this module, every real file in two libraries: `.x` 1,527 of
1,527, `.3ds` 389 of 394 (four empty assembly files, one bare box), `.lwo` 319 of 319
once SortByPType split four that mix lines with triangles, `.cob` 50 of 50, `.dae` 46
of 47 (one whose index count is wrong), `.ply` 16 of 16, `.glb` 9 of 9, `.smd` 7 of
7, `.pmx` 1, `.vrm` 2 and `.x3d` 2. Left out: `.mdl`, 36 Source engine models
(assimp: "HL2 MDLs are not implemented"); `.mesh`, 5 XNALara files assimp takes for
Ogre's; and `.lxo`, whose second file crashed the reader's process outright.

TURNED A QUARTER, AS OBJ IS: `.x`, `.3ds`, `.lwo`, `.dae`, `.glb`, `.pmx`, `.vrm` and
`.x3d` (Y_UP_EXTS). assimp brings each into its own Y-up convention, whatever the
file said. Drawn both ways, 58 real files of the eleven, the turned picture stood:
3DS's bear, jet, steering wheel, mech and cars, Collada's crocodile, space marine and
rat, LightWave's cars and truck, three of four glTF cars, the MikuMikuDance head,
both VRM figures. Drawn as stored: `.ply`, which records no up axis, and whose
print-ready files stand as stored while scanned busts would want the turn, the FBX
case again; and `.cob` and `.smd`, whose trueSpace vehicles and Source figure stand
as stored.

ORIENTATION OF BLENDER AND FBX: LEFT ALONE, unlike OBJ, and that is a measured
decision rather than an oversight. OBJ needs a quarter turn because the format
records nothing about which way is up. Blender's world is Z-up natively. An FBX
declares an UpAxis, but assimp does NOT apply it - read without it, ufbx returns the
same geometry - and turning by it tips the miniatures over, so they are drawn as
stored. FBX is read by ufbx first (rendering/fbx_mesh.py); this module reads it where
ufbx cannot.

Checked rather than assumed, because the opposite was assumed first and
was wrong. Unrotated, the tallest axis is already Z more often than
anything else (blend 13 Z / 8 Y / 7 X, fbx 21 Z / 14 Y / 15 X), and the
images say it far more plainly than the counts do: eleven real files
rendered both ways, and rotated, ten of the eleven tabletop miniatures
lie on their backs while unrotated every one of them stands on its base.
The one that looks better turned is a car whose exporter wrote the wrong
axis, and no fixed rule fixes a file that lies about itself.

MEMORY is where these two are unlike every format before them, and the
reason the size guards weigh them heavily: a Blender file at about 140
times its size in memory, an FBX read by ufbx at 1 GB plus 12 times
(config.RENDER_SIZE_WEIGHTS, RENDER_FIXED_BYTES). Peak memory follows the
TRIANGLES, but both formats are binary and compact, so bytes on disk
predict triangles badly: across real files the density ran from 5 to 99
bytes per triangle, a 20x spread. A 9.6 MB `.blend` holds 1.5 million
triangles, as many as a 75 MB binary STL. The size guards can only see the file size,
so their weights are set from the worst density measured, and they are
deliberately pessimistic: refusing a model up front says so and names
the limit, where guessing low ends as an OOM kill.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from omnichest3d import content_kinds
from omnichest3d.rendering.file_kind import sniff
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail, y_up_to_z_up
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception

#: The formats this module reads for the thumbnails and the 3D view:
#: Blender, and eleven more. An FBX comes here only when ufbx cannot
#: read it (rendering/fbx_mesh.py).
ASSIMP_EXTS = frozenset({"blend", "x", "3ds", "lwo", "cob", "dae", "ply", "glb", "smd", "pmx", "vrm", "x3d"})

#: The formats assimp brings into its own Y-up, turned a quarter as an
#: OBJ is so they stand on Z (mesh_render.y_up_to_z_up). Decided by
#: drawing real files both ways (the module docstring).
Y_UP_EXTS = frozenset({"x", "3ds", "lwo", "dae", "glb", "pmx", "vrm", "x3d"})

#: A cube has 12 triangles. Nothing else in this module is a magic
#: number, and this one is the format's, not ours.
_BOX_TRIANGLES = 12
_BOX_CORNERS = 8


def render_assimp_thumbnail(model_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    foreign = _not_a_model(model_path, conclusive_only=True)
    if foreign is not None:
        return foreign

    try:
        vectors = _triangles(model_path)
    except BaseException as e:  # noqa: BLE001 - AssimpError is not an Exception; see the module docstring
        return _not_a_model(model_path) or RenderResult.skipped(
            SkipReason.UNREADABLE, describe_exception(e)
        )

    if vectors.shape[0] == 0:
        return _not_a_model(model_path) or RenderResult.skipped(
            SkipReason.NO_GEOMETRY, "the reader found no triangles in it"
        )

    if _is_only_a_box(vectors):
        return RenderResult.skipped(
            SkipReason.UNREADABLE,
            "the reader returned a bare box, which is what it does when it "
            "cannot reach the real meshes",
        )

    return render_mesh_thumbnail(vectors, size, orientation)


def _triangles(model_path: Path) -> np.ndarray:
    """(N, 3, 3) triangle-vertex array in world space.

    The arrays impasse hands back are views into the C scene, which is
    freed when the scene is collected - so every one of them is copied
    here, before this function returns anything.
    """
    # Imported here rather than at module scope on purpose. `impasse`
    # dlopens libassimp when it is first imported, and _RENDERERS imports
    # this module at startup - so a missing system package would stop
    # `omnichest3d serve` from starting at all rather than costing two
    # formats their thumbnails. vtk is imported at module scope in
    # mesh_render because without libosmesa6 NOTHING renders and failing
    # loudly is right; this is the other case.
    import impasse
    from impasse.constants import ProcessingStep
    from impasse.errors import AssimpError

    try:
        # SortByPType splits a mesh that mixes triangles with lines or
        # points into one mesh per kind, so each face array has one width:
        # four real `.lwo` mixed them, and numpy refused the ragged array.
        # The lines' meshes are skipped below.
        scene = impasse.load(
            str(model_path),
            processing=ProcessingStep.Triangulate
            | ProcessingStep.PreTransformVertices
            | ProcessingStep.SortByPType,
        )
    except AssimpError as e:
        # The binding raises one message for every failure - "Could not
        # import file!" - and throws away the one assimp wrote, which
        # for a fifth of this library's FBX is the whole answer. See
        # _reader_error.
        raise AssimpError(_plain(_reader_error()) or str(e)) from None
    chunks = []
    for mesh in scene.meshes:
        faces = np.asarray(mesh.faces)
        # Triangulate leaves points and lines alone rather than dropping
        # them, and a 2-column face array would reshape into nonsense.
        if faces.size == 0 or faces.shape[-1] != 3:
            continue
        chunks.append(np.asarray(mesh.vertices).astype(np.float32)[faces])
    if not chunks:
        return np.empty((0, 3, 3), np.float32)
    vectors = np.concatenate(chunks)
    # In the loader, as OBJ's is, so the thumbnail, the 3D view and the
    # Upright download all start from a model standing on Z.
    return y_up_to_z_up(vectors) if model_path.suffix.lower().lstrip(".") in Y_UP_EXTS else vectors


def load_assimp_vectors(model_path: Path) -> np.ndarray:
    """(N, 3, 3) triangle-vertex array for the 3D viewer's mesh route
    (webui/mesh_export.py), for every format in ASSIMP_EXTS.

    Raises ValueError - and never AssimpError, which derives from
    BaseException and would walk straight through the route's and the
    conversion worker's `except Exception` (see the module docstring), as
    well as not surviving the pickle back across the worker boundary. The
    bare-box refusal `render_assimp_thumbnail` applies (a leftover default
    cube where assimp could not reach the real meshes) applies here too."""
    from impasse.errors import AssimpError

    try:
        vectors = _triangles(model_path)
    except AssimpError as e:
        raise ValueError(describe_exception(e)) from None
    if vectors.shape[0] == 0:
        raise ValueError("the reader found no triangles in it")
    if _is_only_a_box(vectors):
        raise ValueError(
            "the reader returned a bare box, which is what it does when it "
            "cannot reach the real meshes"
        )
    return vectors


def _reader_error() -> str:
    """assimp's own account of the last failure, or "" if it cannot be
    had - which is the same posture file_kind.sniff takes: no evidence
    is not evidence.

    Worth the small reach for, because `impasse` raises the same
    sentence for every failure and drops the useful one. What this
    recovers, on a real file:

        AssimpError('Could not import file!')
        -> FBX-DOM unsupported, old format version, supported are only
           FBX 2011, FBX 2012 and FBX 2013

    The second of those must exist somewhere a human can read it.
    `aiGetErrorString` is not in impasse's cdef, so it is reached
    through ctypes - the same library, since dlopen of one path returns
    one mapping, and the string is assimp's own global written moments
    ago on this thread.
    """
    try:
        import ctypes
        import ctypes.util

        name = ctypes.util.find_library("assimp")
        if name is None:
            return ""
        library = ctypes.CDLL(name)
        library.aiGetErrorString.restype = ctypes.c_char_p
        message = library.aiGetErrorString()
    except Exception:  # noqa: BLE001 - a better message is never worth an exception
        return ""
    return " ".join(message.decode("utf-8", "replace").split())[:180] if message else ""


#: assimp's refusal of an FBX older than 2011, which names the versions it
#: reads rather than the one it was given, and reads as if the file were
#: too new.
_OLD_FBX = "old format version"


def _plain(message: str) -> str:
    """assimp's words, but its refusal of an old FBX said as what it is.
    ufbx reads those (rendering/fbx_mesh.py); this is what is said where
    the ufbx reader is not built."""
    if _OLD_FBX in message:
        return "an FBX 6.1 file, from 2010 or earlier, which assimp cannot read"
    return message


def _is_only_a_box(vectors: np.ndarray) -> bool:
    """Twelve triangles standing on the eight corners of their own
    bounding box, and nothing else in the scene.

    Five of 120 real `.blend` files come back exactly like this, and the
    mesh is named `Cube`: a leftover default Blender cube that shares the
    file with the real sculpt, which assimp's Blender loader could not
    read. Walking the block table of one of them shows three mesh
    datablocks where assimp returned one. Rendered, they produce a
    flawless grey cube with nothing at all to say it is wrong - and
    stl_thumbnail.py already settled what to do about that: "a wrong
    success is worse than a failure, not better - the user sees it."

    The cost is a real box model refused, and it is worth paying: a
    calibration cube loses a thumbnail that told nobody anything, while
    without this a pack of Pokemon sculpts becomes a wall of identical
    cubes. Applied to every format that comes through this reader, since
    nothing about the argument is Blender's alone.

    Twelve triangles standing on exactly eight distinct positions is the
    whole test - deliberately not "and those eight are the corners of
    the bounding box", which would be true of the files seen here and
    false of the same placeholder under a rotation. Nothing but a box
    has that shape, so the looser test costs no precision and survives a
    transform.
    """
    if vectors.shape[0] != _BOX_TRIANGLES:
        return False
    return len(np.unique(vectors.reshape(-1, 3), axis=0)) == _BOX_CORNERS


def _not_a_model(model_path: Path, conclusive_only: bool = False) -> RenderResult | None:
    """A RenderResult naming what the file really is, or None when the
    leading bytes give no evidence it is anything but what it claims."""
    kind = sniff(model_path, conclusive_only)
    # A zip under a format that may be one, as the rule that renames reads
    # it: an older Lychee `.lys`.
    if kind is None or (kind == "ZIP archive" and content_kinds.may_be_a_zip(content_kinds.ext_of(model_path.name))):
        return None
    return RenderResult.skipped(
        SkipReason.NOT_A_MODEL, f"{kind} with a {model_path.suffix.lower()} extension"
    )
