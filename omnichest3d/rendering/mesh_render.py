"""Format-agnostic core of thumbnail rendering (architecture.md,
"STL reading and thumbnails"). Takes a plain (N, 3, 3) triangle-vertex array -
format loaders (stl_thumbnail.py, threemf_mesh.py) only need to produce
that shape and hand it here.

Rendered by VTK offscreen, through OSMesa, with no X server and no GPU.

Decided, replacing a hand-rolled numpy rasterizer. The rasterizer's shading
was never the problem; MAX_RENDER_TRIANGLES was. It reduced any mesh above a
million triangles with `vectors[::stride]`, which on a triangle soup with no
shared vertices is not decimation - it punches holes and the interior shows
through as salt-and-pepper noise. Two real models were reported for exactly
that, one of them 4.6% over the cap and so losing half its triangles. VTK
renders every triangle of a two-million-triangle model in ~3 s where the old
code took ~25 s to produce a ruined one, so the cap is gone entirely.

THE LOADERS DELIBERATELY STAY numpy-stl. VTK's own STL reader returns
zero cells for real files numpy-stl parses correctly (measured: a valid
binary STL with an all-zero 80-byte header, 1,067,746 triangles). Only
rendering moved; reading did not.

Needs the system package libosmesa6 at runtime. Two apt packages, no X
server - deliberately not Xvfb, which would mean a second process beside
the app in the container.

Returns a RenderResult (result.py), never a bare image-or-None: this module
has three ways to produce nothing, and each must be reported. There is
deliberately no logger in here - this code runs inside spawn workers whose
root logger has no handlers, so a reason is only useful if it is returned.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from collections.abc import Iterator

import numpy as np

# OSMesa's window, named before VTK picks one. Left to itself, VTK's wheel
# tries X11 first and then EGL: on the development VM both fail, with a
# warning each, and OSMesa is what it ends on; in the image, which has no
# X11 library, the first try crashed every render worker with a
# segmentation fault. Set here, in every process that renders, render
# workers included, before the module below is imported; a value already
# set, someone's own choice, stands.
os.environ.setdefault("VTK_DEFAULT_OPENGL_WINDOW", "vtkOSOpenGLRenderWindow")

# The OpenGL implementations, OSMesa's offscreen render window among them,
# are registered with VTK's object factory as a SIDE EFFECT of importing
# this module. Nothing below names it, and without it vtkRenderWindow() has
# no implementation to hand back and nothing renders - so it is imported
# for that alone. `import vtk` used to do it implicitly, along with every
# other module VTK ships (vtkWebCore alone is 32 ms): the umbrella cost
# ~360 ms a process against ~125 ms for the five modules used here, and a
# spawn worker pays it every time a thumbnail pool starts.
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
from PIL import Image
from vtkmodules.util import numpy_support
from vtkmodules.vtkCommonCore import vtkLogger, vtkObject, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
from vtkmodules.vtkFiltersCore import vtkCleanPolyData, vtkPolyDataNormals
from vtkmodules.vtkRenderingCore import (
    vtkActor,
    vtkLight,
    vtkPolyDataMapper,
    vtkRenderer,
    vtkRenderWindow,
    vtkWindowToImageFilter,
)

from omnichest3d import orientation as orientation_module
from omnichest3d.rendering.integrity import sound_mask
from omnichest3d.rendering.result import RenderResult, SkipReason

# VTK logs to stderr by default, including a harmless "Failed to load
# Xcursor library" on every single render. Across a library-wide backfill
# that is one line per model in server.log, drowning everything else.
vtkLogger.SetStderrVerbosity(vtkLogger.VERBOSITY_OFF)
vtkObject.GlobalWarningDisplayOff()

_MIN_EXTENT = 1e-9
_SUPERSAMPLE = 2
_MULTISAMPLES = 8

# Feature angle for normal averaging: below it normals are shared and the
# surface shades smoothly, above it the edge stays hard. 40 degrees keeps
# a cube's corners crisp while a sphere shades continuously.
_FEATURE_ANGLE = 40.0

# Neutral grey resin, slightly cool. Matches how these models are
# actually printed, and stays legible on both WebUI themes.
_MATERIAL = {"color": (0.72, 0.73, 0.78), "ambient": 0.16, "diffuse": 0.78,
             "specular": 0.18, "specular_power": 24}

# Three camera-relative lights: key from the upper front left, a soft
# fill opposite it to keep shadow sides readable, and a low back light
# that separates the silhouette from the background.
_LIGHTS = (((0.45, -0.85, 0.75), 0.95), ((-0.85, -0.25, 0.15), 0.30), ((0.0, 0.75, 0.45), 0.22))

# Print models are authored Z-up. The previous fixed isometric matrix
# ignored that and laid every model on its side.
_CAMERA_POSITION = (1.0, -1.35, 0.72)
_VIEW_UP = (0.0, 0.0, 1.0)

# Ambient-occlusion radius as a fraction of the mesh's diagonal, so it
# behaves the same on a 20 mm miniature and a 300 mm bust.
_SSAO_RADIUS_FRACTION = 0.09

_FRAME_MARGIN = 0.04

# A corner is left out of the frame when an empty gap wider than
# _FAR_GAP times the model's own size - its middle corners' box, all but
# the outermost _FAR_SHARE on each axis - stands between it and the
# rest. A real file drew as nothing, 58 of its 171,541 triangles
# reaching z = 65,600 and beyond around a 14 mm figure, and three more x
# = 0 for 92, 85 mm off: ten times its size left those three drawn as a
# streak, three times draws it whole. Of 600 STLs drawn at random none
# loses a triangle at either.
_FAR_GAP = 3.0
_FAR_SHARE = 0.01

# Set for one render by plain_shading; a context variable rather than an
# argument because five format renderers stand between the backfill and
# _render, and only this one step reads it.
_PLAIN_SHADING: contextvars.ContextVar[bool] = contextvars.ContextVar("plain_shading", default=False)


@contextlib.contextmanager
def plain_shading(on: bool = True) -> Iterator[None]:
    """Renders inside it shade without splitting sharp edges or turning
    faces to agree. Both walk the neighbours of each edge, and on an
    edge thousands of triangles share that walk grows with the square of
    them: a real 1,093,886-triangle STL with one point under 83,951
    triangles held a worker for four hours and renders in 0.1 s without
    them. The picture loses its creases, not its shape - which is why
    the backfill asks for it only for a model that ran out of time the
    ordinary way."""
    token = _PLAIN_SHADING.set(on)
    try:
        yield
    finally:
        _PLAIN_SHADING.reset(token)


def render_mesh_thumbnail(
    vectors: np.ndarray,
    size: int,
    orientation: str | None = None,
    *,
    stated_normals: np.ndarray | None = None,
) -> RenderResult:
    """vectors: (N, 3, 3) triangle-vertex array (N triangles, 3 vertices,
    xyz), in the mesh's own units - any format loader can produce this.

    `orientation` is the per-model correction (omnichest3d.orientation): a
    signed-permutation matrix code that an admin has saved to turn a model
    authored the wrong way up back upright, or None for no correction. Every
    mesh format funnels through here, so applying it once here turns the small
    thumbnail, the full-size preview and (in the browser, from the same maths)
    the 3D view identically.

    `stated_normals` is the (N, 3) normal each triangle's record states,
    where the format has one (binary and ASCII STL): it tells a damaged
    file's sound records from its scrambled ones (_sound_part). Never
    used for shading - VTK computes its own.

    Returns a RenderResult carrying a square RGBA image with a transparent
    background, or the reason there is nothing to draw.
    """
    total = int(vectors.shape[0])
    sound = _sound_part(vectors, stated_normals)
    damaged = sound is not None
    if damaged:
        vectors, dropped = sound, total - sound.shape[0]
    else:
        vectors, dropped = _drop_non_finite(vectors)
    vectors, far = _drop_far_flung(vectors)
    # After the non-finite drop and before anything measures the mesh, so
    # the correction is baked into the geometry the renderer frames -
    # exactly where the browser applies it too (viewer.js _reorient).
    vectors = orientation_module.apply(vectors, orientation)
    if vectors.shape[0] == 0:
        word = "triangle" if total == 1 else "triangles"
        if damaged:
            detail = f"a damaged file: none of its {total:,} {word} is sound"
        else:
            detail = f"all {total} {word} had non-finite vertices" if dropped else "0 triangles"
        return RenderResult.skipped(SkipReason.NO_GEOMETRY, detail)

    mins = vectors.reshape(-1, 3).min(axis=0)
    maxs = vectors.reshape(-1, 3).max(axis=0)
    extent = float((maxs - mins).max())
    if extent < _MIN_EXTENT:
        # A single point, or every vertex coincident.
        return RenderResult.skipped(
            SkipReason.DEGENERATE_GEOMETRY, f"{vectors.shape[0]} triangles spanning {extent:.3g} units"
        )

    if damaged:
        note = f"a damaged file: drew the {vectors.shape[0] + far:,} of its {total:,} triangles that are sound"
    else:
        note = f"dropped {dropped} of {total} triangles with non-finite vertices" if dropped else ""
    if far:
        far_note = f"left out {far:,} of {total:,} triangles far from the rest"
        note = f"{note}; {far_note}" if note else far_note
    rgba = _render(vectors, size * _SUPERSAMPLE)
    return _fit_to_frame(rgba, size, note)


def y_up_to_z_up(array: np.ndarray) -> np.ndarray:
    """A quarter turn about X: (x, y, z) -> (x, -z, y).

    _CAMERA_POSITION above assumes the model is Z-up, because print
    models are authored that way. A loader for a format that is not
    calls this on its way out; it lives here rather than in one of them
    because it is the correction for an assumption made here.

    DECIDED PER FORMAT, on that format's own files, rather than once for
    all of them:

      * `.obj` does. The format records nothing at all about which way is
        up, and it inherits Maya's Y-up convention through every tool
        that exports it. Four of one library's five OBJs are Y-up, and
        unrotated they render standing on their nose - a DoLerano seen
        from underneath, Tom and Jerry upside down.
      * `.fbx` and `.blend` do NOT, which was checked because the
        opposite was assumed first. Blender's world is Z-up natively; an
        FBX declares an UpAxis that neither reader applies, and turning
        by it tips the miniatures over. Turned anyway, ten of eleven real
        tabletop miniatures lay on their backs; left alone, every one
        stood on its base.
      * Eight formats assimp brings into its own Y-up do: `.x`, `.3ds`,
        `.lwo`, `.dae`, `.glb`, `.pmx`, `.vrm` and `.x3d`
        (assimp_thumbnail.Y_UP_EXTS, decided by drawing real files both
        ways). `.ply`, `.cob` and `.smd` do not.

    A per-file guess was measured and rejected for OBJ. "The tallest
    axis is up" splits 27/24/27 across 78 real OBJs, because most of
    them are individual parts - an arm, a hinge, a panel - with no
    meaningful up at all. For those a fixed turn is neither right nor
    wrong, and where up is visible it is right, so the rule beats a
    guess that would be unpredictable on both.

    Indexes the LAST axis, so it takes a (V, 3) vertex list or an
    (N, 3, 3) triangle soup alike - callers hand it whichever is smaller
    at that point, which for a shared-vertex mesh is the vertex list by
    a factor of several.
    """
    rotated = array[..., (0, 2, 1)]
    rotated[..., 1] *= -1
    return rotated


def _drop_non_finite(vectors: np.ndarray) -> tuple[np.ndarray, int]:
    """A real 1,067,746-triangle model carried 160 triangles with a NaN
    vertex - 0.015% of it. min/max propagate NaN across the whole array,
    so an extent guard downstream discarded the entire model over those
    160.

    Masking here rather than in the renderer is deliberate: this is the
    boundary every loader passes through, so it protects whatever draws.

    The count comes back rather than being logged, because this runs
    inside a spawn worker whose logger has no handlers - see result.py.
    """
    # The least and the largest say it of nearly every mesh, without a mask as
    # long as the mesh: a NaN anywhere makes both NaN.
    if vectors.size == 0 or (np.isfinite(vectors.min()) and np.isfinite(vectors.max())):
        return vectors, 0
    finite = np.isfinite(vectors).all(axis=(1, 2))
    return vectors[finite], int((~finite).sum())


def _drop_far_flung(vectors: np.ndarray) -> tuple[np.ndarray, int]:
    """The triangles but those with a corner cut off from the rest by an
    empty gap over _FAR_GAP times the model's size, and how many went.
    The picture is framed to fit every corner, so a few corners of
    damaged bytes far away left a real figure under a pixel: the
    rifleman's third corners read z = 65,600 for 10.

    A gap, not a distance: a corner far from the middle of the corners
    but joined to it by others is kept - a statue whose detailed face
    holds nearly every corner keeps its body, a surface with no gap down
    its length. Only the outermost _FAR_SHARE of corners on an axis is
    looked at, and a mesh is never left with nothing: what all its
    triangles touch is not far from itself."""
    if vectors.shape[0] < 2:
        return vectors, 0
    points = vectors.reshape(-1, 3)
    low, high = np.quantile(points, (_FAR_SHARE, 1.0 - _FAR_SHARE), axis=0)
    gap = _FAR_GAP * float((high - low).max())
    if not np.isfinite(gap) or gap <= 0.0:
        return vectors, 0
    if (points.min(axis=0) >= low - gap).all() and (points.max(axis=0) <= high + gap).all():
        return vectors, 0  # nearly every mesh: nothing that far at all
    keep_low = np.full(3, -np.inf)
    keep_high = np.full(3, np.inf)
    for axis in range(3):
        column = points[:, axis]
        above = np.concatenate(([high[axis]], np.sort(column[column > high[axis]])))
        cut = np.flatnonzero(np.diff(above) > gap)
        if cut.size:
            keep_high[axis] = above[cut[0]]
        below = np.concatenate(([low[axis]], -np.sort(-column[column < low[axis]])))
        cut = np.flatnonzero(-np.diff(below) > gap)
        if cut.size:
            keep_low[axis] = below[cut[0]]
    inside = ((vectors >= keep_low) & (vectors <= keep_high)).all(axis=(1, 2))
    if inside.all() or not inside.any():
        return vectors, 0
    return vectors[inside], int((~inside).sum())


def _sound_part(vectors: np.ndarray, stated_normals: np.ndarray | None) -> np.ndarray | None:
    """A damaged file's sound triangles, or None for a file that is not
    damaged: integrity.sound_mask decides, so a damaged verdict counts
    exactly what is drawn."""
    mask = sound_mask(vectors, stated_normals)
    return None if mask is None else vectors[mask]


def _to_polydata(vectors: np.ndarray) -> vtkPolyData:
    """The (N, 3, 3) soup, unwelded, straight into VTK. vtkCleanPolyData
    does the welding downstream - doing it here in numpy would cost a
    sort over millions of vertices for no benefit.

    In one copy of its corners, which VTK keeps rather than copies, and
    triangles that are 32-bit and of a fixed size: corner i is point i,
    so they are 0 1 2, 3 4 5 and on, and VTK works out where each begins.
    The legacy format this replaced held four 64-bit numbers a triangle,
    built and then copied twice: of a 300 MB STL's 1.22 GB peak here, 0.8
    GB came and went in this step.
    """
    n = vectors.shape[0]
    corners = np.ascontiguousarray(vectors.reshape(-1, 3), np.float32)
    points = vtkPoints()
    points.SetData(numpy_support.numpy_to_vtk(corners, deep=False))  # keeps `corners` alive itself

    index = np.int32 if n * 3 < np.iinfo(np.int32).max else np.int64
    polys = vtkCellArray()
    if not polys.SetData(3, numpy_support.numpy_to_vtk(np.arange(n * 3, dtype=index), deep=False)):
        raise RuntimeError(f"VTK refused {n:,} triangles as a fixed-size cell array")

    polydata = vtkPolyData()
    polydata.SetPoints(points)
    polydata.SetPolys(polys)
    return polydata


def _render(vectors: np.ndarray, render_size: int) -> np.ndarray:
    # Each stage is run on its own and lets go of its input once it has
    # its output: chained, every stage's input lived until the picture
    # was taken - the unwelded soup beside the welded mesh beside the
    # shaded one - and a 300 MB STL peaked at 2.33 GB, Models' 3.41 GB
    # cane.stl past 15 GB.
    clean = vtkCleanPolyData()  # weld the soup so normals can be shared
    clean.SetInputData(_to_polydata(vectors))
    clean.PointMergingOn()
    clean.Update()
    welded = clean.GetOutput()
    del clean

    normals = vtkPolyDataNormals()
    normals.SetInputData(welded)
    normals.SetFeatureAngle(_FEATURE_ANGLE)
    # Both walk each edge's neighbours, which is fine on any real surface
    # and hours on an edge thousands of triangles share - see
    # plain_shading, the way out the backfill takes for such a mesh.
    edges = not _PLAIN_SHADING.get()
    normals.SetSplitting(edges)
    normals.SetConsistency(edges)
    normals.Update()
    shaded = normals.GetOutput()
    del normals, welded

    mapper = vtkPolyDataMapper()
    mapper.SetInputData(shaded)
    mapper.ScalarVisibilityOff()

    actor = vtkActor()
    actor.SetMapper(mapper)
    prop = actor.GetProperty()
    prop.SetInterpolationToPhong()
    prop.SetColor(*_MATERIAL["color"])
    prop.SetAmbient(_MATERIAL["ambient"])
    prop.SetDiffuse(_MATERIAL["diffuse"])
    prop.SetSpecular(_MATERIAL["specular"])
    prop.SetSpecularPower(_MATERIAL["specular_power"])

    renderer = vtkRenderer()
    renderer.AddActor(actor)
    renderer.SetBackground(1.0, 1.0, 1.0)
    renderer.SetBackgroundAlpha(0.0)
    renderer.AutomaticLightCreationOff()
    for position, intensity in _LIGHTS:
        light = vtkLight()
        light.SetLightTypeToCameraLight()
        light.SetPosition(*position)
        light.SetFocalPoint(0.0, 0.0, 0.0)
        light.SetIntensity(intensity)
        renderer.AddLight(light)

    bounds = shaded.GetBounds()
    diagonal = float(np.linalg.norm([bounds[1] - bounds[0], bounds[3] - bounds[2], bounds[5] - bounds[4]]))
    renderer.SetUseSSAO(True)
    renderer.SetSSAORadius(diagonal * _SSAO_RADIUS_FRACTION)
    renderer.SetSSAOBias(diagonal * 0.001)
    renderer.SetSSAOKernelSize(32)
    renderer.SetSSAOBlur(True)

    window = vtkRenderWindow()
    window.SetOffScreenRendering(True)
    window.AddRenderer(renderer)
    window.SetSize(render_size, render_size)
    window.SetMultiSamples(_MULTISAMPLES)
    window.SetAlphaBitPlanes(1)

    camera = renderer.GetActiveCamera()
    camera.SetViewUp(*_VIEW_UP)
    camera.SetPosition(*_CAMERA_POSITION)
    camera.SetFocalPoint(0.0, 0.0, 0.0)
    # Parallel, not perspective: a thumbnail is read as an object, and
    # perspective foreshortening on a tall model reads as distortion.
    camera.ParallelProjectionOn()
    renderer.ResetCamera()
    renderer.ResetCameraClippingRange()

    window.Render()

    grab = vtkWindowToImageFilter()
    grab.SetInput(window)
    grab.SetInputBufferTypeToRGBA()
    grab.ReadFrontBufferOff()
    grab.Update()
    image = grab.GetOutput()
    width, height, _ = image.GetDimensions()
    rgba = numpy_support.vtk_to_numpy(image.GetPointData().GetScalars()).reshape(height, width, 4)
    rgba = np.flipud(rgba).copy()  # VTK's origin is bottom-left, Pillow's is top-left

    window.Finalize()
    return rgba


def _fit_to_frame(rgba: np.ndarray, size: int, note: str = "") -> RenderResult:
    """Crop to what was actually drawn, then centre it in a square.

    A camera framed on a bounding box under-fills whenever the silhouette
    is not box-shaped - which for an organic model is always - so
    thumbnails floated in a corner of their tile at inconsistent sizes.
    Cropping the rendered alpha instead makes every thumbnail fill its
    frame by the same amount regardless of the model's shape or pose.
    """
    rows, cols = np.nonzero(rgba[..., 3])
    if len(rows) == 0:
        return RenderResult.skipped(
            SkipReason.EMPTY_RENDER, "the mesh rendered to a fully transparent image"
        )

    top, bottom = rows.min(), rows.max() + 1
    left, right = cols.min(), cols.max() + 1
    cropped = rgba[top:bottom, left:right]

    height, width = cropped.shape[:2]
    side = int(max(height, width) * (1.0 + 2.0 * _FRAME_MARGIN))
    square = np.zeros((side, side, 4), np.uint8)
    offset_y, offset_x = (side - height) // 2, (side - width) // 2
    square[offset_y:offset_y + height, offset_x:offset_x + width] = cropped

    return RenderResult.rendered(
        Image.fromarray(square, mode="RGBA").resize((size, size), Image.LANCZOS), note
    )
