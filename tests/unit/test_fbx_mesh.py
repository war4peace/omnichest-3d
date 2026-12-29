"""FBX read by ufbx first and assimp where ufbx cannot. scripts/check.sh builds
the reader before these run; they fail rather than skip without it, so a broken
build is seen."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from omnichest3d import config as config_module
from omnichest3d.rendering import assimp_thumbnail, fbx_mesh
from omnichest3d.rendering.result import SkipReason

#: An FBX 6.1 file, the format of 2010 and earlier that assimp refuses: a
#: tetrahedron 10 units a side.
FBX_61 = """; FBX 6.1.0 project file
FBXHeaderExtension:  {
	FBXHeaderVersion: 1003
	FBXVersion: 6100
}
Objects:  {
	Model: "Model::Tetra", "Mesh" {
		Version: 232
		Vertices: 0,0,0,10,0,0,0,10,0,0,0,10
		PolygonVertexIndex: 0,2,-2,0,1,-4,0,3,-3,1,2,-4
		GeometryVersion: 124
	}
}
Connections:  {
	Connect: "OO", "Model::Tetra", "Model::Scene"
}
"""


@pytest.fixture(autouse=True)
def _fresh_library():
    fbx_mesh._library.cache_clear()
    yield
    fbx_mesh._library.cache_clear()


def _old_fbx(tmp_path: Path) -> Path:
    path = tmp_path / "tetra61.fbx"
    path.write_text(FBX_61)
    return path


def _new_fbx(tmp_path: Path) -> Path:
    """An FBX 7.4 tetrahedron, as assimp writes one."""
    import impasse
    from impasse.constants import ProcessingStep

    source = tmp_path / "source.obj"
    source.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n")
    scene = impasse.load(str(source), processing=ProcessingStep.Triangulate)
    path = tmp_path / "tetra.fbx"
    impasse.export(scene, str(path), "fbx")
    return path


def _unbuilt(monkeypatch, tmp_path):
    monkeypatch.setattr(config_module, "UFBX_LIBRARY", tmp_path / "missing" / "libomnichest_ufbx.so")
    fbx_mesh._library.cache_clear()


def test_the_reader_is_built():
    """check.sh builds it; without it every other test here says less."""
    assert fbx_mesh._library() is not None


def test_an_fbx_61_assimp_refuses_is_drawn_by_ufbx(tmp_path):
    path = _old_fbx(tmp_path)

    refused = assimp_thumbnail.render_assimp_thumbnail(path, 256)
    drawn = fbx_mesh.render_fbx_thumbnail(path, 256)

    assert refused.reason is SkipReason.UNREADABLE
    assert refused.detail == "AssimpError: an FBX 6.1 file, from 2010 or earlier, which assimp cannot read"
    assert drawn.image is not None
    vectors = fbx_mesh.load_fbx_vectors(path)
    assert vectors.shape == (4, 3, 3)
    assert vectors.reshape(-1, 3).max(axis=0).tolist() == [10.0, 10.0, 10.0]


def test_ufbx_returns_the_triangles_assimp_does(tmp_path):
    """Of 1,209 FBX both read, 1,185 came back to the triangle."""
    path = _new_fbx(tmp_path)

    ours = fbx_mesh.ufbx_triangles(path)
    theirs = assimp_thumbnail._triangles(path)

    assert ours.shape == theirs.shape == (4, 3, 3)
    assert np.allclose(np.sort(ours.reshape(-1, 3), axis=0), np.sort(theirs.reshape(-1, 3), axis=0))


def test_assimp_draws_a_small_file_ufbx_cannot_read(tmp_path, monkeypatch):
    path = _new_fbx(tmp_path)

    def refuse(_path):
        raise fbx_mesh.UfbxError("Failed to load")

    monkeypatch.setattr(fbx_mesh, "ufbx_triangles", refuse)

    assert fbx_mesh.render_fbx_thumbnail(path, 256).image is not None
    assert fbx_mesh.load_fbx_vectors(path).shape == (4, 3, 3)


def test_assimp_is_not_handed_a_file_over_the_fallback_size(tmp_path, monkeypatch):
    """The model's memory was set aside by ufbx's estimate, and assimp's
    is three times it and more: past ASSIMP_FALLBACK_MAX_BYTES, ufbx's
    word is the last."""
    path = _new_fbx(tmp_path)
    monkeypatch.setattr(fbx_mesh, "ASSIMP_FALLBACK_MAX_BYTES", path.stat().st_size - 1)
    def refuse(_path):
        raise fbx_mesh.UfbxError("Failed to load")

    monkeypatch.setattr(fbx_mesh, "ufbx_triangles", refuse)
    asked = []
    monkeypatch.setattr(assimp_thumbnail, "render_assimp_thumbnail", lambda *a, **k: asked.append(a))

    result = fbx_mesh.render_fbx_thumbnail(path, 256)

    assert result.reason is SkipReason.UNREADABLE and result.detail == "Failed to load"
    assert asked == []
    with pytest.raises(ValueError, match="^Failed to load$"):
        fbx_mesh.load_fbx_vectors(path)


def test_a_file_neither_reads_names_both_reasons(tmp_path):
    """ufbx says only "Failed to load" of a damaged file; assimp says where."""
    path = tmp_path / "damaged.fbx"
    path.write_text("; FBX 7.1.0 project file\nFBXHeaderExtension:  {\n\tFBXVersion: 7100\n}\nObjects:  {\n\t,,,\n")

    result = fbx_mesh.render_fbx_thumbnail(path, 256)

    assert result.reason is SkipReason.UNREADABLE
    assert result.detail.startswith("ufbx: ") and "; assimp: " in result.detail


def test_a_file_with_no_triangles_says_so(tmp_path):
    path = tmp_path / "rig.fbx"
    rig = FBX_61.replace('"Mesh" {', '"Null" {').replace("Vertices:", "X:").replace("PolygonVertexIndex:", "Y:")
    path.write_text(rig)

    result = fbx_mesh.render_fbx_thumbnail(path, 256)

    assert result.reason is SkipReason.NO_GEOMETRY and result.detail == fbx_mesh.NO_TRIANGLES


def test_without_the_reader_built_assimp_reads_every_fbx(tmp_path, monkeypatch, caplog):
    """assimp reads it, and the log says why FBX 6.1 goes undrawn."""
    _unbuilt(monkeypatch, tmp_path)

    assert fbx_mesh.ufbx_triangles(_new_fbx(tmp_path)) is None
    assert fbx_mesh.render_fbx_thumbnail(_new_fbx(tmp_path), 256).image is not None
    old = fbx_mesh.render_fbx_thumbnail(_old_fbx(tmp_path), 256)
    assert old.reason is SkipReason.UNREADABLE and "FBX 6.1" in old.detail
    assert "the ufbx reader is not built" in caplog.text


def test_an_fbx_is_estimated_by_the_reader_that_will_read_it(monkeypatch):
    """ufbx: 1 GB and 12x its size, measured over 1,583 FBX. assimp, where
    ufbx is not built: 1 GB and 42x."""
    monkeypatch.setattr(config_module, "ufbx_built", lambda: True)
    assert config_module.render_cost_bytes("fbx", 761_000_000) == int(761_000_000 * 2.0 + 1e9 / 6.0)
    monkeypatch.setattr(config_module, "ufbx_built", lambda: False)
    assert config_module.render_cost_bytes("fbx", 761_000_000) == int(761_000_000 * 7.0 + 1e9 / 6.0)
    assert config_module.render_cost_bytes("blend", 1_000_000) == int(1_000_000 * 23.3)
