"""Whether a model may be opened in the 3D viewer, and what to say about
it.

Pure: no FastAPI, no database, no filesystem. The pack page asks this
once per model row, 200 rows a chunk, so it must cost a function call
and nothing more.

A size, the limit tested FIRST with `>`, then the warning band with `>=`,
and 0 turning either off. The limit comes first because a configuration
can put it below the warning, and a model over it must then be refused
rather than warned about.

What is protected differs, though. The thumbnail limits are about this
machine's memory; these are about the reader's browser tab, which holds
the mesh as the route sends it. For a binary STL that is the file, byte
for byte, so the size needs no weight at all. Formats the server has to
convert get weights of their own (config.VIEWER_SIZE_WEIGHTS), measured
for the viewer - config.RENDER_SIZE_WEIGHTS is deliberately not used
here, because it measures what a format costs VTK to render, and at a
Blender file's 23.3 it would refuse files a browser draws without
trouble. The
viewer weight is the worst ratio of converted binary-STL bytes to source
bytes seen over a real-file sample, so it estimates the mesh the tab is
about to hold.

A `.3mf` that estimate puts over the limit is judged by its unpacked size
instead, which only the file itself says. A pack's page does not open
files, so it refuses one only when it cannot fit however well it was
packed; the model's own page and the mesh route read the size
(mesh_export.unpacked_bytes) and refuse by it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from omnichest3d.config import VIEWER_UNPACKED_WEIGHTS, Config, viewer_size_weight
from omnichest3d.rendering.result import format_gb

#: What the mesh route can serve. The keys of mesh_export._LOADERS and,
#: less one step, execution/thumbnailing._RENDERERS minus its embedded-
#: preview formats (test_viewer_formats_match_the_mesh_renderers holds
#: the three together).
#: Spelt out rather than built from assimp_thumbnail.ASSIMP_EXTS, which
#: would import numpy and VTK into a module that must stay a function call.
MESH_ROUTE_EXTS = frozenset({
    "stl", "3mf", "obj", "fbx", "blend",
    # 
    "x", "3ds", "lwo", "cob", "dae", "ply", "glb", "smd", "pmx", "vrm", "x3d",
    # 
    "ags", "3dxml", "amf", "thing",
    # 
    "chitubox",
    # 
    "factory",
    # rendering/cad_mesh.py
    "step", "stp", "igs", "iges",
})

OK = "ok"
LARGE = "large"
TOO_LARGE = "too_large"
UNSUPPORTED = "unsupported"
#: Found corrupted: its row shows a denied icon in place of 3D, its page
#: the icon and this sentence, and the mesh route refuses it in the same
#: words. Its thumbnail and 3D view were its sound part, which made a
#: model marked corrupted look sound.
CORRUPTED = "corrupted"
CORRUPTED_MESSAGE = "This file is corrupted, so it has no 3D view."


#: A class name a reader's text begins with, or names inside it, as
#: rendering.result.describe_exception joins them, `ValueError: ` or
#: `AssimpError: `: one word in two humps or more with a small letter in
#: it, and a colon. A reader's own prefix, all capitals (`GLTF: `,
#: `SMD: `) or all small (`ufbx: `), is left: it says which reader spoke.
_CLASS_WORD = r"\b(?=[A-Za-z0-9]*[a-z])[A-Z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*"
_CLASS_NAME = re.compile(rf"{_CLASS_WORD}:\s*")
#: A reason that is a class name and nothing else, `MemoryError`: one
#: with no text of its own.
_CLASS_ALONE = re.compile(rf"\s*{_CLASS_WORD}\s*")
#: An absolute path left in a reader's text once the file's own is
#: replaced: a temporary file's, say. Up to a space or a quote, so a path
#: with a space in it keeps its last words: the folders before are gone.
_ABSOLUTE_PATH = re.compile(r"(?<![\w.])/(?:[^\s\"'/]+/)+([^\s\"'/]+)")


def unreadable_message(ext: str, text: str, paths: tuple[str, ...]) -> str:
    """What the 3D view says of a file its reader could not read: "This
    .glb file could not be read.", and the reader's reason, with no
    class name and each of `paths`, the file's own on the server, said
    as its name. The view showed the reason as the exception gave it,
    `ValueError: AssimpError: ...`, and for five formats the readers
    name the file by its whole path, the library's folders on the
    server, to any account. The whole text goes to the log."""
    reason = text
    for path in sorted(paths, key=len, reverse=True):
        reason = reason.replace(path, path.rsplit("/", 1)[-1])
    reason = _ABSOLUTE_PATH.sub(r"\1", reason)
    reason = " ".join(_CLASS_NAME.sub("", reason).split())
    said = f"This .{ext} file could not be read."
    if not reason or _CLASS_ALONE.fullmatch(reason):
        return said
    if len(reason) > 200:
        reason = reason[:197] + "..."
    first = reason.split(" ", 1)[0]
    if first.isalpha() and first.islower():  # "the file ...", never a name or "ufbx:"
        reason = reason[0].upper() + reason[1:]
    return f"{said} {reason}" if reason[-1] in ".!?" else f"{said} {reason}."


@dataclass(frozen=True)
class ViewerState:
    status: str
    message: str = ""

    @property
    def viewable(self) -> bool:
        return self.status in (OK, LARGE)


def judged_unpacked(model: Any, config: Config) -> bool:
    """Whether the limit goes by this model's unpacked size, which
    viewer_state is then to be given."""
    ext, limit = str(model["ext"]).lower(), config.viewer_max_model_bytes
    return bool(limit) and ext in VIEWER_UNPACKED_WEIGHTS and model["size_bytes"] * viewer_size_weight(ext) > limit


def viewer_state(
    model: Any, config: Config, *, corrupted: bool = False, unpacked: int | None = None
) -> ViewerState:
    """`model` is anything subscriptable by column name: a models row, or
    a plain dict in a test. `corrupted` is its badge's verdict, which
    the caller has read: a `model_checks` row with a kind. It comes
    before the limits, since no size makes a corrupted file viewable.
    `unpacked` is its geometry's unpacked size, for a model judged_unpacked;
    None where it was not read, and the file's own size is then the least
    it can be."""
    ext = str(model["ext"]).lower()
    if ext not in MESH_ROUTE_EXTS:
        return ViewerState(UNSUPPORTED, f"No 3D view for .{ext} files")
    if corrupted:
        return ViewerState(CORRUPTED, CORRUPTED_MESSAGE)
    size = int(model["size_bytes"])
    weight = viewer_size_weight(ext)
    # The estimated mesh the tab will hold, not the source: a compact
    # format converts to far more bytes than it stores (a 3MF, ~18x).
    # STL alone weighs 1.0, so its estimate is the file itself.
    estimate = int(size * weight)
    if judged_unpacked(model, config):
        mesh = int((size if unpacked is None else unpacked) * VIEWER_UNPACKED_WEIGHTS[ext])
        if mesh > config.viewer_max_model_bytes:
            about = "at least" if unpacked is None else "about"
            return ViewerState(
                TOO_LARGE,
                f"{format_gb(size)} model, {about} {format_gb(mesh)} of mesh once unpacked, over this "
                f"installation's {format_gb(config.viewer_max_model_bytes)} viewer limit",
            )
    elif config.viewer_max_model_bytes and estimate > config.viewer_max_model_bytes:
        return ViewerState(TOO_LARGE, _too_large_message(ext, size, estimate, weight, config))
    if config.viewer_large_model_bytes and estimate >= config.viewer_large_model_bytes:
        return ViewerState(LARGE, f"{format_gb(size)} model. The larger a model, the longer it takes to load.")
    return ViewerState(OK)


def _too_large_message(ext: str, size: int, estimate: int, weight: float, config: Config) -> str:
    limit = format_gb(config.viewer_max_model_bytes)
    if weight == 1.0:
        return f"{format_gb(size)} model, over this installation's {limit} viewer limit"
    # A converted format names the multiple, so an operator can see why a
    # small file is refused: the mesh, not the download, is what is big.
    return (
        f"{format_gb(size)} model, about {format_gb(estimate)} of mesh at "
        f".{ext}'s {weight:g}x, over this installation's {limit} viewer limit"
    )
