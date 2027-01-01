"""Thumbnails shrunk from the large pictures already in the library.

A model is drawn at 1024 px: its thumbnail is that drawing at 256 px,
and its large picture, `_img_/<stem>.jpg` beside it, the same drawing as
a JPEG. So when a restore leaves models without thumbnails, the large
pictures already in the library are shrunk, and nothing is drawn again.
Reading one JPEG instead of a whole mesh is a small part of the time. On
18,045 pictures of a real library, the shrunk picture and the drawn
thumbnail matched within 6 of 255 per pixel.

**The one difference: a JPEG has no transparency.** The picture was
painted onto `PREVIEW_BACKGROUND`, the light theme's own grey, so in the
light theme the two look alike and in the dark theme a shrunk one shows
on a light-grey square. The admin is told so where the choice is made.
Each one is marked (`images.thumbnails.from_picture`), so drawing them
again later can be offered.

**Only a picture that is this model's drawing, now**: the tool's own
(not one the archive brought, `pack_original_images`), a regular file,
not marked stale (the file changed since it was drawn), not owed (never
written, its library read-only then), and no older than the model's
file. Any other model is left for the drawing pass that follows, as is
one whose picture the share refuses now.

**And never another model's**. Of two models of one stem in a folder,
the first drawn has its picture named by its whole name
(`_img_/Dragon.obj.jpg`) and the other keeps `_img_/Dragon.jpg`; which
is on the row, and a restored copy made before they were drawn says
neither. So a model whose row names its picture by the stem, beside
another of its stem whose row does too
(library_db.models_sharing_previews, the question the drawing asks of
one model, shares_its_preview, asked of a whole pack at once), takes
only the picture named by its whole name, and its row says so with the
thumbnail; without one it is left for the drawing pass, which names it
as a first drawing does. Taking `_img_/Dragon.jpg` gave both the STL's
drawing, and the sorting of shared pictures then gave it to the OBJ for
good.
"""

from __future__ import annotations

import logging
import os
import stat
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from omnichest3d import library_db, library_folders, previews_folder
from omnichest3d.config import Config
from omnichest3d.constants import THUMBNAIL_SIZE_PX
from omnichest3d.execution.model_previews import folder_refusal
from omnichest3d.execution.thumbnailing import DRAWING_VERSION, RENDERABLE_EXTS, _library_root
from omnichest3d.rendering import encode

logger = logging.getLogger(__name__)

#: Pictures read at once: the time is the share's, not the processor's.
READERS = 8


@dataclass
class ShrinkResult:
    considered: int = 0
    shrunk: int = 0
    #: Left for the drawing pass: no usable picture.
    left: int = 0


def usable_picture(
    model: Any, originals: set[str], library_root: Path | None, *, by_name: bool = False
) -> Path | None:
    """The model's large picture when it is this model's drawing, now:
    the one its row names, or with `by_name` the one named by its whole
    name whatever the row says (shrink_large_pictures). None of one in a
    folder the drawing would not write into (model_previews.folder_refusal)."""
    if model["preview_stale"] or model["preview_owed"]:
        return None
    pack = Path(model["stl_out_path"])
    model_file = pack / model["relative_path"]
    named = bool(by_name or model["preview_by_name"])
    for relative in previews_folder.previews_of(model["relative_path"], named):
        if relative in originals:
            return None  # the author's, never this tool's drawing
        path = pack / relative
        try:
            picture = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(picture.st_mode) or folder_refusal(path.parent, library_root):
            return None
        try:
            if picture.st_mtime < os.stat(model_file).st_mtime:
                return None  # drawn before the file last changed
        except OSError:
            return None
        return path
    return None


def shrunk(path: Path) -> bytes | None:
    """The picture as a thumbnail: 256 px, WebP. None when it cannot be
    read as a picture: whatever Pillow raises, since it says a picture
    too large (DecompressionBombError) or a PNG text chunk too long
    (ValueError) otherwise than with an OSError, and either ended the
    whole shrink."""
    try:
        with Image.open(path) as image:
            small = encode.flattened(image.convert("RGBA")).resize(
                (THUMBNAIL_SIZE_PX, THUMBNAIL_SIZE_PX), Image.LANCZOS
            )
        return encode.thumbnail_bytes(small)
    except OSError:
        return None
    except Exception as exc:  # noqa: BLE001 - one picture must not stop the shrink
        logger.warning("could not read %s as a picture: %s: %s", path, type(exc).__name__, exc)
        return None


def _missing(conn, folder_id: int | None) -> Sequence[Any]:
    """What the drawing pass would draw, read as it reads it - the hold
    asked, failures that stand passed over."""
    return library_db.list_models_missing_thumbnails(conn, tuple(RENDERABLE_EXTS), folder_id, drawing=DRAWING_VERSION)


def shrink_large_pictures(
    config: Config,
    *,
    folder_id: int | None = None,
    cancel: threading.Event | None = None,
    on_each: Callable[[int, int], None] | None = None,
) -> ShrinkResult:
    """A thumbnail for every model without one whose large picture will
    do, in one library or all; the rest left for the drawing pass.
    `on_each(done, total)` follows it."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        models = _missing(conn, folder_id)
        originals: dict[int, set[str]] = {}
        # Asked of the rows as they are before any is written, so which of
        # a pair is read first changes nothing.
        by_name: set[int] = set()
        for pack_id in {model["pack_id"] for model in models}:
            originals[pack_id] = set(library_db.pack_original_images(conn, pack_id))
            by_name |= library_db.models_sharing_previews(conn, pack_id, RENDERABLE_EXTS)
    finally:
        conn.close()
    result = ShrinkResult(considered=len(models))

    def read(model) -> tuple[Any, bytes | None]:
        if cancel is not None and cancel.is_set():
            return model, None
        path = usable_picture(
            model, originals.get(model["pack_id"], set()), _library_root(model), by_name=model["id"] in by_name
        )
        return model, (shrunk(path) if path is not None else None)

    conn = library_db.connect(config.database_path)
    try:
        with ThreadPoolExecutor(max_workers=READERS, thread_name_prefix="shrink") as pool:
            for done, (model, data) in enumerate(pool.map(read, models), start=1):
                if data is not None and library_db.record_thumbnail(
                    conn, model["id"], data, from_picture=True, preview_by_name=model["id"] in by_name
                ):
                    result.shrunk += 1
                else:
                    result.left += 1
                if on_each is not None:
                    on_each(done, len(models))
    finally:
        conn.close()
    if result.shrunk:
        logger.info(
            "shrank %d large picture(s) into thumbnails; %d model(s) left to draw", result.shrunk, result.left
        )
    return result


def measured_seconds(
    models: Sequence[Any],
    originals: dict[int, set[str]],
    libraries: list[library_folders.LibraryFolder],
    sample: int = 20,
) -> float | None:
    """How long shrinking `models` takes, from shrinking up to `sample`
    of them now - without writing anything - divided over the readers.
    None when none of those has a usable picture here, as on a new
    machine that cannot reach the libraries yet: looking for them takes no
    time, and that said *less than a minute*. They are a copy's, which may be from before its packs named their
    library: it is told by the path, of `libraries`."""
    import time

    picked = list(models)[:: max(1, len(models) // sample)][:sample]
    if not picked:
        return 0.0
    began, usable = time.monotonic(), 0
    for model in picked:
        library = library_folders.containing(libraries, model["stl_out_path"])
        path = usable_picture(
            model, originals.get(model["pack_id"], set()), library.path if library is not None else None
        )
        if path is not None:
            shrunk(path)
            usable += 1
    if not usable:
        return None
    each = (time.monotonic() - began) / len(picked)
    return each * len(models) / READERS
