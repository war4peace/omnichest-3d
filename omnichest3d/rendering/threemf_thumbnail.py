"""3MF thumbnailing (architecture.md, "Other formats" -
decided). Two-step: try extracting an embedded thumbnail first, fall
back to rendering the mesh geometry directly if none exists.

3MF is a ZIP package that can carry an embedded thumbnail image via the
standard OPC package-relationship mechanism
(THREEMF_THUMBNAIL_RELATIONSHIP_TYPE in constants.py). When present,
extracting it is far cheaper and usually nicer-looking than rendering
the mesh ourselves - and real-data sampling of stl_dl found essentially
every real 3MF file carries one. When absent, render_3mf_mesh_thumbnail
(threemf_mesh.py) parses the model's own geometry and renders it
through the same renderer STL uses. A 3MF where both paths fail (e.g.
neither an embedded thumbnail nor any renderable geometry) reports the
mesh path's reason, same "skip gracefully, but say why" contract as a
degenerate STL.

Embedded thumbnails are typically non-square, plate-style renders (e.g.
~240x180) - letterboxed onto a transparent square canvas so callers get
the same square-RGBA-with-transparent-padding contract regardless of
which loader produced the image. That letterbox is now
embedded_preview.fit_square, shared with the three formats whose only
route to a thumbnail is an image they already carry; its docstring
records why the canvas shrinks to the picture rather than the other way
round, which this module's own stored thumbnails are the evidence for.

An embedded thumbnail that is PRESENT BUT BROKEN is a different thing
from one that is simply absent, and this used to swallow both into the
same bare None. Absent is routine and says nothing; broken is worth
carrying, so if the mesh fallback then also fails, the reported detail
names both failures rather than only the second one.
"""

from __future__ import annotations

import dataclasses
import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image

from omnichest3d.constants import THREEMF_THUMBNAIL_RELATIONSHIP_TYPE
from omnichest3d.rendering.embedded_preview import fit_square
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception
from omnichest3d.rendering.threemf_mesh import render_3mf_mesh_thumbnail, verdict_of

_RELS_PATH = "_rels/.rels"


def render_3mf_thumbnail(threemf_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    # An admin's orientation correction can only be applied to the mesh -
    # the embedded thumbnail is a flat picture baked into the file, and
    # rotating it 90 degrees is not something a 2D image can do. So when
    # there is a correction, render from the mesh and skip the embedded
    # preview; without one, the embedded preview still wins (it is what
    # the authoring tool chose to show, and every real 3MF carries one).
    #
    # The file is judged either way (integrity.judge_3mf): from its zip
    # alone when its picture is used, from its meshes too when they are
    # read to draw it.
    if not orientation:
        embedded, embedded_failure = _try_embedded_thumbnail(threemf_path, size)
        if embedded is not None:
            return RenderResult.rendered(embedded, verdict=verdict_of(threemf_path))
    else:
        embedded_failure = ""

    mesh = render_3mf_mesh_thumbnail(threemf_path, size, orientation)
    if mesh.ok or not embedded_failure or mesh.reason is SkipReason.NOT_A_MODEL:
        # NOT_A_MODEL already names what the file really is; that the
        # embedded-thumbnail path also choked on it adds nothing.
        return mesh
    return dataclasses.replace(
        mesh, detail=f"{mesh.detail}; embedded thumbnail also failed ({embedded_failure})"
    )


def render_3mf_picture_only(threemf_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """The picture the file carries, and never its mesh - for a 3MF too
    large for this machine to render (execution/thumbnailing.
    _refused_or_its_picture). Lifting one zip entry out costs kilobytes
    whatever the model weighs: on two real Bambu files over the limit - a
    0.27 GB project and a 0.42 GB sliced `.gcode.3mf`, both with six plate
    pictures inside - it took 0.09 s and 0.03 s. `orientation` is refused
    by the caller, not here: a turn needs the mesh, and the mesh is what
    this exists to avoid."""
    del orientation
    image, failure = _try_embedded_thumbnail(threemf_path, size)
    if image is not None:
        return RenderResult.rendered(image)
    return RenderResult.skipped(
        SkipReason.NO_PREVIEW,
        f"the picture in the file could not be read ({failure})" if failure else "no preview image in the file",
    )


def _try_embedded_thumbnail(threemf_path: Path, size: int) -> tuple[Image.Image | None, str]:
    """Returns (image, failure). An absent embedded thumbnail is
    (None, "") - routine, nothing to report - while a present but
    unreadable one is (None, "<what went wrong>")."""
    try:
        return _extract_embedded_thumbnail(threemf_path, size), ""
    except Exception as e:  # noqa: BLE001 - the mesh fallback still gets its turn
        return None, describe_exception(e)


def _extract_embedded_thumbnail(threemf_path: Path, size: int) -> Image.Image | None:
    with zipfile.ZipFile(threemf_path) as archive:
        try:
            rels_xml = archive.read(_RELS_PATH)
        except KeyError:
            return None  # no package relationships at all: absent, not broken
        target = _find_thumbnail_target(rels_xml)
        if target is None:
            return None
        image_bytes = archive.read(target)

    source = Image.open(io.BytesIO(image_bytes))
    source.load()  # force a decode failure here, inside our try/except
    return fit_square(source, size)


def _find_thumbnail_target(rels_xml: bytes) -> str | None:
    root = ElementTree.fromstring(rels_xml)
    for rel in root:
        if not rel.tag.endswith("}Relationship") and rel.tag != "Relationship":
            continue
        if rel.get("Type") == THREEMF_THUMBNAIL_RELATIONSHIP_TYPE:
            target = rel.get("Target")
            return target.lstrip("/") if target else None
    return None


