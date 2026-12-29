"""`.blend` for the thumbnail backfill (execution/thumbnailing._RENDERERS
and _PICTURE_ONLY_RENDERERS): drawn by assimp, or given the picture
Blender saved in it when it is over the render limit - and judged by its
run of blocks either way (integrity.judge_blend), as the backfill judges
every STL, OBJ and 3MF it reads.

Judged after it is drawn, whatever assimp made of it: assimp reads some
of a file Blender would refuse and refuses many Blender reads, so its
word is no verdict. A worker assimp crashes returns nothing, the verdict
with it, and the check job reads that file, as it reads every file with
a failure and no verdict.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from omnichest3d.rendering.assimp_thumbnail import render_assimp_thumbnail
from omnichest3d.rendering.embedded_preview import render_blend_picture_only
from omnichest3d.rendering.integrity import judge_blend
from omnichest3d.rendering.result import RenderResult


def render_blend_thumbnail(model_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """Drawn by assimp, and judged."""
    return _judged(model_path, render_assimp_thumbnail(model_path, size, orientation))


def render_blend_picture(model_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """The picture Blender saved in it, for one over the render limit, and
    judged: walking the blocks costs a few hundred kilobytes of memory,
    whatever the model weighs."""
    return _judged(model_path, render_blend_picture_only(model_path, size, orientation))


def _judged(model_path: Path, result: RenderResult) -> RenderResult:
    verdict = judge_blend(model_path)
    return result if verdict is None else dataclasses.replace(result, verdict=verdict)
