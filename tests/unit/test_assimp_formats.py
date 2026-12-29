"""The eleven formats beside Blender and FBX that assimp reads for the
thumbnails and the 3D view (rendering/assimp_thumbnail.py).

Every real file of each was read through the loader before it was
registered; these pin what that pass settled: that each is drawn and
served, that a format assimp brings into Y-up is turned to stand on Z and
one that is not stays as stored, that a mesh mixing lines with triangles
reads, and that each has a weight of its own.

The fixtures are the smallest hand-written files of the four text
formats among the eleven: one tall model, ten units along one axis and
one along the others (Y, but Z for the Source figure), so which axis it
stands along says whether it was turned.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from omnichest3d.config import RENDER_SIZE_WEIGHTS, VIEWER_SIZE_WEIGHTS
from omnichest3d.execution.thumbnailing import _RENDERERS
from omnichest3d.rendering.assimp_thumbnail import (
    ASSIMP_EXTS,
    Y_UP_EXTS,
    load_assimp_vectors,
    render_assimp_thumbnail,
)
from omnichest3d.webui import mesh_export, viewer

#: The eleven.
ADDED = {"x", "3ds", "lwo", "cob", "dae", "ply", "glb", "smd", "pmx", "vrm", "x3d"}

_PLY = """ply
format ascii 1.0
element vertex 4
property float x
property float y
property float z
element face 4
property list uchar int vertex_indices
end_header
0 0 0
1 0 0
0 10 0
0 0 1
3 0 1 2
3 0 1 3
3 0 2 3
3 1 2 3
"""

_X = """xof 0303txt 0032
Mesh {
 4;
 0.0;0.0;0.0;,
 1.0;0.0;0.0;,
 0.0;10.0;0.0;,
 0.0;0.0;1.0;;
 4;
 3;0,1,2;,
 3;0,1,3;,
 3;0,2,3;,
 3;1,2,3;;
}
"""

_DAE = """<?xml version="1.0" encoding="utf-8"?>
<COLLADA xmlns="http://www.collada.org/2005/11/COLLADASchema" version="1.4.1">
  <asset><up_axis>Y_UP</up_axis></asset>
  <library_geometries>
    <geometry id="g"><mesh>
      <source id="p">
        <float_array id="pa" count="12">0 0 0 1 0 0 0 10 0 0 0 1</float_array>
        <technique_common><accessor source="#pa" count="4" stride="3">
          <param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/>
        </accessor></technique_common>
      </source>
      <vertices id="v"><input semantic="POSITION" source="#p"/></vertices>
      <triangles count="4"><input semantic="VERTEX" source="#v" offset="0"/>
        <p>0 1 2 0 1 3 0 2 3 1 2 3</p></triangles>
    </mesh></geometry>
  </library_geometries>
  <library_visual_scenes>
    <visual_scene id="s"><node id="n"><instance_geometry url="#g"/></node></visual_scene>
  </library_visual_scenes>
  <scene><instance_visual_scene url="#s"/></scene>
</COLLADA>
"""

_SMD = """version 1
nodes
0 "root" -1
end
skeleton
time 0
0 0 0 0 0 0 0
end
triangles
grey
0 0 0 0 0 0 1 0 0
0 1 0 0 0 0 1 0 0
0 0 0 10 0 0 1 0 0
grey
0 0 0 0 0 0 1 0 0
0 1 0 0 0 0 1 0 0
0 0 1 0 0 0 1 0 0
end
"""

_FIXTURES = {"ply": _PLY, "x": _X, "dae": _DAE, "smd": _SMD}


def _write(tmp_path: Path, ext: str, text: str | None = None) -> Path:
    path = tmp_path / f"model.{ext}"
    path.write_text(text if text is not None else _FIXTURES[ext])
    return path


def _tallest_axis(vectors: np.ndarray) -> str:
    flat = vectors.reshape(-1, 3)
    return "XYZ"[int(np.argmax(flat.max(0) - flat.min(0)))]


def test_the_eleven_are_drawn_served_and_turnable():
    """One registration reaches all three: the backfill draws them, the
    3D view serves them, and the saved turn and the Upright download
    follow the mesh route (mesh_export.can_convert)."""
    assert ADDED <= ASSIMP_EXTS
    for ext in ADDED:
        assert _RENDERERS[ext] is render_assimp_thumbnail
        assert mesh_export.can_convert(ext)
        assert ext in viewer.MESH_ROUTE_EXTS


def test_each_has_weights_of_its_own():
    """Measured on its own real files: an unmeasured format would weigh
    1.0, as if a byte of it cost what a byte of binary STL does."""
    for ext in ADDED:
        assert ext in RENDER_SIZE_WEIGHTS, ext
        assert ext in VIEWER_SIZE_WEIGHTS, ext


def test_the_formats_left_out_are_not_registered():
    """Every real `.mdl` (Source's, which assimp does not read) and
    `.mesh` (XNALara's, which assimp takes for Ogre's) failed, and one of
    two `.lxo` crashed the reader's process."""
    for ext in ("mdl", "mesh", "lxo"):
        assert ext not in _RENDERERS
        assert not mesh_export.can_convert(ext)


@pytest.mark.parametrize("ext", ["x", "dae"])
def test_a_y_up_format_is_turned_to_stand_on_z(tmp_path, ext):
    """assimp brings these into its own Y-up; drawn both ways, real files
    stood only when turned, as an OBJ is."""
    assert ext in Y_UP_EXTS

    assert _tallest_axis(load_assimp_vectors(_write(tmp_path, ext))) == "Z"


@pytest.mark.parametrize("ext, tall", [("ply", "Y"), ("smd", "Z")])
def test_a_format_left_as_stored_keeps_its_axes(tmp_path, ext, tall):
    """PLY records no up axis and its print-ready files stand as stored;
    a Source figure stands on Z as written."""
    assert ext not in Y_UP_EXTS

    assert _tallest_axis(load_assimp_vectors(_write(tmp_path, ext))) == tall


@pytest.mark.parametrize("ext", sorted(_FIXTURES))
def test_each_text_format_draws(tmp_path, ext):
    result = _RENDERERS[ext](_write(tmp_path, ext), 128)

    assert result.ok, result.detail
    assert result.image.size == (128, 128)


def test_a_mesh_mixing_lines_with_triangles_reads(tmp_path):
    """Four real `.lwo` mixed them in one mesh, and numpy refused the
    ragged face array ("inhomogeneous shape"). SortByPType splits the
    lines into a mesh of their own, which is skipped."""
    mixed = _PLY.replace("element face 4", "element face 5") + "2 2 3\n"

    vectors = load_assimp_vectors(_write(tmp_path, "ply", mixed))

    assert vectors.shape == (4, 3, 3)
