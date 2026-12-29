import zipfile

import numpy as np
import pytest
from PIL import Image

from omnichest3d.rendering.result import SkipReason
from omnichest3d.rendering.threemf_mesh import (
    _load_vectors,
    load_3mf_vectors,
    render_3mf_mesh_thumbnail,
)

_CONTENT_TYPES = b"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
"""

_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
    "</Relationships>"
).encode()

_NS = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'

_TETRA_VERTICES = """
     <vertex x="0" y="0" z="0"/>
     <vertex x="1" y="0" z="0"/>
     <vertex x="0" y="1" z="0"/>
     <vertex x="0" y="0" z="1"/>
"""
_TETRA_TRIANGLES = """
     <triangle v1="0" v2="1" v3="2"/>
     <triangle v1="0" v2="1" v3="3"/>
     <triangle v1="0" v2="2" v3="3"/>
     <triangle v1="1" v2="2" v3="3"/>
"""


def _write_3mf_model(path, model_xml: str):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("3D/3dmodel.model", model_xml.encode())


def _model(resources_xml: str, build_xml: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<model {_NS} unit="millimeter">
 <resources>
{resources_xml}
 </resources>
 <build>
{build_xml}
 </build>
</model>
"""


def _single_object_xml(obj_id="1", vertices=_TETRA_VERTICES, triangles=_TETRA_TRIANGLES):
    return f"""
  <object id="{obj_id}" type="model">
   <mesh>
    <vertices>{vertices}</vertices>
    <triangles>{triangles}</triangles>
   </mesh>
  </object>
"""


def test_single_object_no_transform_returns_raw_coordinates(tmp_path):
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(_single_object_xml(), '<item objectid="1"/>'))

    vectors, _problems = _load_vectors(path)

    assert vectors.shape == (4, 3, 3)
    expected_verts = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]])
    assert np.allclose(vectors[0], expected_verts[[0, 1, 2]])


def test_item_transform_translates_vertices(tmp_path):
    path = tmp_path / "part.3mf"
    transform = "1 0 0 0 1 0 0 0 1 10 20 30"
    _write_3mf_model(path, _model(_single_object_xml(), f'<item objectid="1" transform="{transform}"/>'))

    vectors, _problems = _load_vectors(path)

    assert vectors.shape == (4, 3, 3)
    assert np.allclose(vectors[0][0], [10, 20, 30])
    assert np.allclose(vectors[0][1], [11, 20, 30])


def test_component_and_item_transforms_compose_inner_then_outer(tmp_path):
    # Object A (id=2) has a <components> pointing at object B (id=1, the
    # real mesh) with its own transform (scale by 2). The build item
    # references A with a translation. Expected: raw @ M_comp @ M_item +
    # (t_comp @ M_item + t_item) - i.e. scale first, then translate.
    resources = _single_object_xml(obj_id="1") + """
  <object id="2" type="model">
   <components>
    <component objectid="1" transform="2 0 0 0 2 0 0 0 2 0 0 0"/>
   </components>
  </object>
"""
    item_transform = "1 0 0 0 1 0 0 0 1 10 0 0"
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(resources, f'<item objectid="2" transform="{item_transform}"/>'))

    vectors, _problems = _load_vectors(path)

    assert vectors.shape == (4, 3, 3)
    raw = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]])
    expected = raw * 2 + np.array([10, 0, 0])  # scale by 2 (inner), then translate (outer)
    assert np.allclose(vectors[0], expected)


def test_two_build_items_of_same_object_concatenate(tmp_path):
    path = tmp_path / "part.3mf"
    build = (
        '<item objectid="1"/>'
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 0 0"/>'
    )
    _write_3mf_model(path, _model(_single_object_xml(), build))

    vectors, _problems = _load_vectors(path)

    assert vectors.shape == (8, 3, 3)
    assert np.allclose(vectors[4][0], [100, 0, 0])


def test_non_printable_item_is_excluded(tmp_path):
    path = tmp_path / "part.3mf"
    build = '<item objectid="1" printable="0"/>'
    _write_3mf_model(path, _model(_single_object_xml(), build))

    vectors, _problems = _load_vectors(path)

    assert vectors.shape == (0, 3, 3)


def test_dangling_component_reference_contributes_nothing_but_does_not_raise(tmp_path):
    resources = """
  <object id="2" type="model">
   <components>
    <component objectid="99"/>
   </components>
  </object>
"""
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(resources, '<item objectid="2"/>'))

    vectors, problems = _load_vectors(path)

    assert vectors.shape == (0, 3, 3)
    # The branch is still skipped rather than raising, but the loss no
    # longer vanishes with it.
    assert problems == ["object 99 referenced but not defined in 3D/3dmodel.model"]


def test_component_cycle_does_not_hang_or_raise(tmp_path):
    resources = """
  <object id="1" type="model">
   <components><component objectid="2"/></components>
  </object>
  <object id="2" type="model">
   <components><component objectid="1"/></components>
  </object>
"""
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(resources, '<item objectid="1"/>'))

    vectors, problems = _load_vectors(path)

    assert vectors.shape == (0, 3, 3)
    assert problems == ["reference cycle at object 1"]


def test_missing_3dmodel_entry_is_reported_as_unreadable(tmp_path):
    path = tmp_path / "part.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)

    result = render_3mf_mesh_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE
    assert "3D/3dmodel.model" in result.detail


def test_malformed_xml_is_reported_as_unreadable_with_the_parse_error(tmp_path):
    path = tmp_path / "part.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("3D/3dmodel.model", b"not xml at all <<<")

    result = render_3mf_mesh_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE
    assert "ParseError" in result.detail


def test_a_png_wearing_a_3mf_extension_is_reported_as_not_a_model(tmp_path):
    path = tmp_path / "plate.3mf"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128)

    result = render_3mf_mesh_thumbnail(path, 64)

    assert result.reason is SkipReason.NOT_A_MODEL
    assert result.detail == "PNG image with a .3mf extension"


def test_a_package_whose_parts_all_went_missing_says_so(tmp_path):
    """A 3MF that renders nothing because every component pointed at a
    part that is not in the package used to look exactly like a 3MF with
    no geometry in it. The two need different answers from a human, so
    the branch-level losses are reported alongside the empty result."""
    resources = """
  <object id="1" type="model">
   <components>
    <component objectid="7" p:path="/3D/Objects/gone.model" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"/>
   </components>
  </object>
"""
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(resources, '<item objectid="1"/>'))

    result = render_3mf_mesh_thumbnail(path, 64)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert "3D/Objects/gone.model" in result.detail
    assert "0 triangles" in result.detail


def test_valid_geometry_renders_an_image(tmp_path):
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(_single_object_xml(), '<item objectid="1"/>'))

    result = render_3mf_mesh_thumbnail(path, 64)

    assert result.ok
    assert isinstance(result.image, Image.Image)
    assert result.image.size == (64, 64)


def test_load_3mf_vectors_returns_the_geometry_for_the_viewer(tmp_path):
    """The viewer's public loader returns the same array _load_vectors
    does when there is geometry, dropping the problems list the route has
    no use for."""
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(_single_object_xml(), '<item objectid="1"/>'))

    vectors = load_3mf_vectors(path)

    assert vectors.shape == (4, 3, 3)


def test_load_3mf_vectors_raises_naming_the_problem_when_empty(tmp_path):
    """A package whose only build item points at a missing object yields
    no triangle - the loader raises, carrying the branch-level problem,
    where render_3mf_mesh_thumbnail would return a skip."""
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(_single_object_xml(), '<item objectid="99"/>'))

    with pytest.raises(ValueError, match="99"):
        load_3mf_vectors(path)


def test_a_part_is_never_read_whole(tmp_path, monkeypatch):
    """The reader used to be `archive.read(part)` into
    `ElementTree.fromstring` - the whole inflated XML plus an Element
    per vertex and per triangle, all alive at once. On real files from
    one library that was 63.6x to 89.6x the package's own size: a 56.3
    MB one peaked at 4.8 GB.

    The property that fixes it is testable without measuring memory:
    nothing in the parse asks the zip for a part's whole contents. With
    `ZipFile.read` refusing to answer, the geometry still comes out.
    """

    def refuse(self, name, pwd=None):
        raise AssertionError(f"read the whole of {name} instead of streaming it")

    monkeypatch.setattr(zipfile.ZipFile, "read", refuse)
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(_single_object_xml(), '<item objectid="1"/>'))

    vectors, problems = _load_vectors(path)

    assert vectors.shape == (4, 3, 3)
    assert problems == []


def test_one_object_placed_twice_is_parsed_once(tmp_path):
    """The streaming parse keeps numpy arrays rather than XML, so a
    second placement is a transform over arrays that already exist
    instead of a second pass over the same elements. The result is what
    it always was: both copies, at their own positions."""
    resources = _single_object_xml()
    build = '<item objectid="1"/><item objectid="1" transform="1 0 0 0 1 0 0 0 1 10 0 0"/>'
    path = tmp_path / "part.3mf"
    _write_3mf_model(path, _model(resources, build))

    vectors, _problems = _load_vectors(path)

    assert vectors.shape == (8, 3, 3)
    assert vectors[4:, :, 0].min() == 10.0
