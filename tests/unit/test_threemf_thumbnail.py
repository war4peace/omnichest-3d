import io
import zipfile

from PIL import Image

from omnichest3d.constants import THREEMF_THUMBNAIL_RELATIONSHIP_TYPE
from omnichest3d.rendering.result import SkipReason
from omnichest3d.rendering.threemf_thumbnail import render_3mf_thumbnail

_CONTENT_TYPES = b"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
 <Default Extension="png" ContentType="image/png"/>
</Types>
"""

_MODEL_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">
 <resources>
  <object id="1" type="model">
   <mesh>
    <vertices>
     <vertex x="0" y="0" z="0"/>
     <vertex x="1" y="0" z="0"/>
     <vertex x="0" y="1" z="0"/>
     <vertex x="0" y="0" z="1"/>
    </vertices>
    <triangles>
     <triangle v1="0" v2="1" v3="2"/>
     <triangle v1="0" v2="1" v3="3"/>
     <triangle v1="0" v2="2" v3="3"/>
     <triangle v1="1" v2="2" v3="3"/>
    </triangles>
   </mesh>
  </object>
 </resources>
 <build>
  <item objectid="1"/>
 </build>
</model>
"""

_EMPTY_MODEL_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">
 <resources/>
 <build/>
</model>
"""


def _make_png_bytes(size, color):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _write_3mf(
    path,
    thumbnail_bytes=None,
    thumbnail_target="Auxiliaries/.thumbnails/thumbnail_3mf.png",
    model_xml=_MODEL_XML,
):
    rels = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>',
    ]
    if thumbnail_bytes is not None:
        rels.append(
            f'<Relationship Target="/{thumbnail_target}" Id="rel-2" '
            f'Type="{THREEMF_THUMBNAIL_RELATIONSHIP_TYPE}"/>'
        )
    rels.append("</Relationships>")

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", "".join(rels).encode())
        z.writestr("3D/3dmodel.model", model_xml)
        if thumbnail_bytes is not None:
            z.writestr(thumbnail_target, thumbnail_bytes)


def test_embedded_thumbnail_is_extracted(tmp_path):
    path = tmp_path / "part.3mf"
    thumb_bytes = _make_png_bytes((100, 100), (255, 0, 0))
    _write_3mf(path, thumbnail_bytes=thumb_bytes)

    result = render_3mf_thumbnail(path, 64)

    assert result.ok
    image = result.image
    assert isinstance(image, Image.Image)
    assert image.mode == "RGBA"
    assert image.size == (64, 64)
    center = image.getpixel((32, 32))
    assert center[:3] == (255, 0, 0)
    assert center[3] > 0


def test_falls_back_to_mesh_render_when_no_embedded_thumbnail(tmp_path):
    # No thumbnail relationship, but _MODEL_XML has a real renderable
    # mesh - render_3mf_thumbnail should fall back to threemf_mesh
    # instead of giving up.
    path = tmp_path / "part.3mf"
    _write_3mf(path, thumbnail_bytes=None)

    result = render_3mf_thumbnail(path, 64)

    assert result.ok
    image = result.image
    assert isinstance(image, Image.Image)
    assert image.mode == "RGBA"
    assert image.size == (64, 64)
    arr_alpha = [image.getpixel((x, y))[3] for x in range(64) for y in range(64)]
    assert any(a > 0 for a in arr_alpha)  # something was actually drawn


def test_falls_back_to_mesh_render_when_thumbnail_target_missing(tmp_path):
    # Relationship present but the referenced entry isn't in the
    # archive - embedded-extraction fails, mesh fallback should still
    # succeed since _MODEL_XML has a real mesh.
    path = tmp_path / "part.3mf"
    thumb_bytes = _make_png_bytes((50, 50), (0, 255, 0))
    _write_3mf(path, thumbnail_bytes=thumb_bytes)

    # Rewrite without the referenced entry, keeping the relationship.
    with zipfile.ZipFile(path) as z:
        entries = {n: z.read(n) for n in z.namelist() if n != "Auxiliaries/.thumbnails/thumbnail_3mf.png"}
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)

    result = render_3mf_thumbnail(path, 64)

    assert result.ok
    assert result.image.size == (64, 64)


def test_both_paths_failing_reports_the_mesh_reason(tmp_path):
    # No embedded thumbnail AND no renderable geometry (empty
    # resources/build) - the genuine "nothing to show" case.
    path = tmp_path / "part.3mf"
    _write_3mf(path, thumbnail_bytes=None, model_xml=_EMPTY_MODEL_XML)

    result = render_3mf_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.NO_GEOMETRY
    # An absent embedded thumbnail is routine and must not be reported
    # as a second failure alongside the real one.
    assert "embedded" not in result.detail


def test_a_broken_embedded_thumbnail_is_named_when_the_mesh_also_fails(tmp_path):
    """A thumbnail relationship pointing at an entry that is not in the
    package is a different fault from having no thumbnail at all, and it
    used to be swallowed identically. It only surfaces when the mesh
    fallback fails too - which is exactly when a human needs both halves
    of the story."""
    path = tmp_path / "part.3mf"
    _write_3mf(path, thumbnail_bytes=_make_png_bytes((8, 8), (0, 255, 0)), model_xml=_EMPTY_MODEL_XML)
    with zipfile.ZipFile(path) as z:
        entries = {n: z.read(n) for n in z.namelist() if n != "Auxiliaries/.thumbnails/thumbnail_3mf.png"}
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)

    result = render_3mf_thumbnail(path, 64)

    assert result.reason is SkipReason.NO_GEOMETRY
    assert "embedded thumbnail also failed" in result.detail
    assert "thumbnail_3mf.png" in result.detail


def test_non_square_thumbnail_is_letterboxed(tmp_path):
    path = tmp_path / "part.3mf"
    thumb_bytes = _make_png_bytes((40, 20), (0, 0, 255))
    _write_3mf(path, thumbnail_bytes=thumb_bytes)

    image = render_3mf_thumbnail(path, 64).image

    assert image.size == (40, 40), "square, and no larger than the picture in the file"
    assert image.getpixel((0, 0))[3] == 0  # transparent letterbox padding
    center = image.getpixel((20, 20))
    assert center[:3] == (0, 0, 255)
    assert center[3] > 0


def test_a_small_embedded_thumbnail_is_not_left_adrift_in_a_large_square(tmp_path):
    """The canvas follows the picture rather than the requested size.
    Pinned at the requested size instead, a 3MF plate render lands as a
    small island in a big transparent field, and thumbnailing.py then
    resizes the whole field to 256 - which is why the 3MF thumbnails in
    one library today are 240x180 pictures occupying 66x50 pixels of
    their own tile."""
    path = tmp_path / "plate.3mf"
    _write_3mf(path, thumbnail_bytes=_make_png_bytes((240, 180), (0, 0, 255)))

    image = render_3mf_thumbnail(path, 1024).image

    assert image.size == (240, 240)
    filled = image.convert("RGBA").getbbox()
    assert filled == (0, 30, 240, 210), "the picture spans the square it is centred on"


def test_corrupt_3mf_file_is_reported_as_unreadable(tmp_path):
    path = tmp_path / "broken.3mf"
    path.write_bytes(b"this is not a zip file at all")

    result = render_3mf_thumbnail(path, 64)

    assert result.image is None
    assert result.reason is SkipReason.UNREADABLE
    assert "BadZipFile" in result.detail
