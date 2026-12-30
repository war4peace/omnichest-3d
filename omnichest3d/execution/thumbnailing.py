"""Thumbnail generation for STL, 3MF, OBJ, FBX, Blender, SketchUp,
Cinema 4D, 3ds Max and Lychee models
(architecture.md, "The drawing pass"). Fully independent of a
run, which records packs/models rows and deletes the source, and never
touches thumbnails in any way.
generate_missing_thumbnails is a standalone, library-wide,
run-agnostic background operation: it queries the whole library for
any model with no thumbnails row yet and renders it,
regardless of which run (or how long ago) the containing pack was
accepted. Safe to run at any time, safe to interrupt and re-run (each
render commits to the DB immediately, so resuming just picks up whatever
is still missing) - this is the entire mechanism, there's no separate
pre-accept caching step to keep in sync with it.

A per-model failure (corrupt/unparseable STL, disk error) is logged and
skipped - it must never block the rest of a batch, same resilience
principle execution/runner.py already applies to extraction failures.

That principle does not cover one failure: a worker killed outright. An
oversized model does not fail as an exception - the OOM killer takes the
process with SIGKILL, and concurrent.futures then marks the whole pool
broken. The dead task's future.result() raises BrokenProcessPool, and
the very next pool.submit raises it again. Not caught in both places,
the job fails, every model still queued goes unrendered, and the next
backfill attempts the same model, kills the pool again, and never gets
past it. At target scale that matters more than it sounds: 635,230
renderable models at ~0.78 s each through four workers is about six
days, and one model could end it at any point.

Three things stand between that and the backfill, in the order they
apply: a model larger than this installation can hold is refused without
being opened (SkipReason.TOO_LARGE), any other starts only when the
models being drawn leave it the memory it needs, and a worker that dies
anyway is replaced - costing the model it was drawing, not the run. Each
model takes its turn, in the order people look for them.

A skip now carries a REASON, all the way from the renderer to the
database. This module is where that matters most, because it is the only
part of the pipeline running in the parent process - the renderers
execute inside `spawn` workers whose root logger has no handlers, so
nothing they log is ever seen (measured; see rendering/result.py).
Reasons therefore travel back as data, and the parent is what logs them,
counts them and records them.

**a model is rendered from where it is now**, not from where the pass's
list said it was. A pass at the target library is days long, and a pack
renamed, recategorized or merged meanwhile moves every model of it still
in the list; read by its old path, each failed, and the failure was
recorded for the rest of the pass. So each model's row is read again as
it is handed to a renderer (Locate), and a model whose file is not there
at all is left for the pass's next round once before a failure is
recorded - the move that lands between the two.
"""

from __future__ import annotations

import ctypes
import dataclasses
import functools
import logging
import multiprocessing
import os
import re
import signal
import sqlite3
import stat
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from omnichest3d import access_problems, daz_pictures, library_db, library_folders, library_permissions
from omnichest3d import previews_folder
from omnichest3d.execution import draw_estimate, drawing_turn
from omnichest3d.execution.drawing_pace import DrawingPace
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import TEXT_STL_WEIGHT, RENDER_PEAK_RSS_RATIO, Config, mesh_size_weight, render_cost_bytes
from omnichest3d.constants import PREVIEW_SIZE_PX, THUMBNAIL_SIZE_PX
from omnichest3d.priority import background_priority
from omnichest3d import settings
from omnichest3d.execution import model_previews, shared_previews
from omnichest3d.rendering import encode, project_colours
from omnichest3d.rendering.assimp_thumbnail import ASSIMP_EXTS, render_assimp_thumbnail
from omnichest3d.rendering.blend_thumbnail import render_blend_picture, render_blend_thumbnail
from omnichest3d.rendering.cad_mesh import CAD_EXTS, limits_within, render_cad_thumbnail
from omnichest3d.rendering.fbx_mesh import render_fbx_thumbnail
from omnichest3d.rendering.container_meshes import CONTAINER_EXTS, render_container_thumbnail
from omnichest3d.rendering.embedded_preview import render_embedded_preview
from omnichest3d.rendering.saved_pictures import READERS as SAVED_PICTURE_READERS
from omnichest3d.rendering.integrity import Verdict
from omnichest3d.rendering.mesh_render import plain_shading
from omnichest3d.rendering.obj_thumbnail import render_obj_thumbnail
from omnichest3d.rendering.result import SkipReason, describe_exception, describe_skip
from omnichest3d.rendering.stl_thumbnail import is_text_stl, render_stl_thumbnail
from omnichest3d.rendering.threemf_thumbnail import render_3mf_picture_only, render_3mf_thumbnail

logger = logging.getLogger(__name__)

#: The version of the drawing: how a model's file is read and drawn, and
#: what a model may cost to draw. A failure stands while its file is byte
#: for byte the one that failed and this number is the one that failed it
#: (library_db.failure_stands_sql). RAISE IT with any change that can
#: draw a model that failed - a reader, the renderer, a limit or a format
#: - and every failure is tried once more.
DRAWING_VERSION = 3
#: 1: schema 71's first. 2: the drawing's memory cut by a fifth and
#: estimated by what it measures, so a model that ran out of it may
#: draw, and one that cannot is refused. 3: an FBX is read by ufbx,
#: which reads FBX 6.1 and needs a third of assimp's memory or less.

_RENDERERS = {
    "stl": render_stl_thumbnail,
    "3mf": render_3mf_thumbnail,
    "obj": render_obj_thumbnail,
    "fbx": render_fbx_thumbnail,
    "blend": render_blend_thumbnail,
    "skp": render_embedded_preview,
    "c4d": render_embedded_preview,
    "max": render_embedded_preview,
    "lys": render_embedded_preview,
    # Lychee's other scene file, often its autosave: it starts as a .lys
    # does and carries the same picture.
    "lyt": render_embedded_preview,
    # Eleven more formats assimp reads, every real file tried first
    # (rendering/assimp_thumbnail.py). Blender has its own entry above,
    # for the corrupted check's judgement.
    **dict.fromkeys(sorted(ASSIMP_EXTS - {"blend"}), render_assimp_thumbnail),
    # Fourteen formats drawn from the picture their program keeps of the
    # model, every real file read first (rendering/saved_pictures.py).
    **dict.fromkeys(sorted(SAVED_PICTURE_READERS), render_embedded_preview),
    # Six formats whose mesh is unpacked from a container
    # (rendering/container_meshes.py).
    **dict.fromkeys(sorted(CONTAINER_EXTS), render_container_thumbnail),
    # STEP and IGES, whose surfaces are cut into triangles first
    # (rendering/cad_mesh.py).
    **dict.fromkeys(sorted(CAD_EXTS), render_cad_thumbnail),
}

#: The formats that draw, and so write a preview: a model of another,
#: `Dragon.scad` beside `Dragon.stl`, takes no picture's name
#: (library_db.name_first_preview).
RENDERABLE_EXTS = frozenset(_RENDERERS)

# The formats whose file can carry a picture of its own AND whose mesh
# can be too large for this machine: for a model over the render limit,
# the picture is taken instead of the model being refused
# (_refused_or_its_picture). A Bambu 3MF may be too large to render and
# still carry six plate pictures. A `.blend` carries the thumbnail
# Blender saves in the file: 129 of the 131 `.blend` files over one
# machine's limit had one. The four picture-only formats need no entry -
# their weight (config.RENDER_SIZE_WEIGHTS) already keeps them under any
# limit.
_PICTURE_ONLY_RENDERERS = {
    "3mf": render_3mf_picture_only,
    "blend": render_blend_picture,
}

# Reasons that say something about the FILE rather than about this tool:
# a PNG wearing a .stl suffix is not a defect, and there were 1,476 of
# those against 4 real failures - warning on them would bury the four. A
# .max saved without a thumbnail is the same kind of fact, and with the
# .lys and .c4d files in the same position that is thousands of rows in
# one library, which is why NO_PREVIEW is here too. Everything else IS
# warned about, with its path, because a failure must be visible.
_BENIGN_REASONS = frozenset(
    {SkipReason.NOT_A_MODEL, SkipReason.UNSUPPORTED_FORMAT, SkipReason.NO_PREVIEW}
)

# Reasons whose `detail` is drawn from a fixed vocabulary and is
# therefore safe to COUNT BY: file_kind.sniff's eleven signatures, the
# nine renderable extensions, and one sentence per unreadable-project
# case. Everything else phrases its detail from the situation - an
# exception's message, a size in gigabytes - and grouping on those would
# produce one row per model.
#
# It is the same set as _BENIGN_REASONS today and that is a coincidence
# of two different questions ("is this worth warning about?" and "is
# this detail a category or a sentence?") landing on the same answer.
# They are written out separately so that changing one does not silently
# change the other.
_NAMED_SUBJECT_REASONS = frozenset(
    {SkipReason.NOT_A_MODEL, SkipReason.UNSUPPORTED_FORMAT, SkipReason.NO_PREVIEW}
)

# The three questions the summary asks, in order. A sentence such as
# "339 models produced nothing: 328 not a model, 11 no embedded preview"
# names reasons and no subjects, and gives a reader nothing to tell a
# renamed PNG apart from a crashed renderer.
#
# Each is (reasons, its title for one file, for several, a short label
# for the one-line log, whether it is work). The titles are short and
# plain: "Could not generate thumbnails from 14 files:", "2 failed.
# Reasons below:".
_SKIP_BUCKETS: tuple[tuple[frozenset[SkipReason], str, str, str, bool], ...] = (
    (
        frozenset({SkipReason.NOT_A_MODEL}),
        "1 file is not a model, whatever its name says:",
        "{n} files are not models, whatever their names say:",
        "not models",
        False,
    ),
    (
        frozenset({SkipReason.UNSUPPORTED_FORMAT, SkipReason.NO_PREVIEW}),
        "Could not generate a thumbnail from 1 file:",
        "Could not generate thumbnails from {n} files:",
        "no picture to be had",
        False,
    ),
    (
        frozenset(SkipReason) - _BENIGN_REASONS,
        "1 failed. Reason below:",
        "{n} failed. Reasons below:",
        "FAILED",
        True,
    ),
)

#: How a NOT_A_MODEL detail is worded by every renderer: "<kind> with a
#: <.ext> extension" (rendering/file_kind.py's vocabulary).
_NOT_A_MODEL_DETAIL = re.compile(r"^(?P<kind>.+) with a (?P<ext>\.\w+) extension$")


def _files(n: int, ext: str = "") -> str:
    noun = "file" if n == 1 else "files"
    return f"{n} {ext} {noun}" if ext else f"{n} {noun}"


def _skip_line(reason: SkipReason, key: str, n: int, render_limit: int, render_percent: float = 0.0) -> str:
    """One line under a bucket title: how many, of what, and why - in
    one sentence a reader needs nothing else to understand (asked: "the
    tool does not say what 'too large' means and why files that are too
    large are skipped"). `key` is the file's extension for the two
    reasons counted by type, the detail for NOT_A_MODEL, and nothing for
    the rest."""
    s = n != 1
    if reason is SkipReason.NOT_A_MODEL:
        match = _NOT_A_MODEL_DETAIL.match(key)
        if match:
            return f"{_files(n, match['ext'])} holding {match['kind']} data"
        return f"{_files(n)}: {key or reason.label}"
    if reason is SkipReason.NO_PREVIEW:
        return f"{_files(n, key)} with no preview available"
    if reason is SkipReason.UNSUPPORTED_FORMAT:
        return f"{_files(n, key)} in a format this tool cannot render"
    if reason is SkipReason.TOO_LARGE:
        budget = int(render_limit * RENDER_PEAK_RSS_RATIO)
        share = f" ({render_percent:g}% of its memory)" if render_percent else ""
        limit = f"the {_gb(budget)}{share} " if render_limit else "the memory "
        return (
            f"{n} too large for this machine's memory: rendering {'them' if s else 'it'} would need more than "
            f"{limit}one render may use, so {'they were' if s else 'it was'} skipped rather than "
            "risk running out of memory - the share can be changed in Settings"
        )
    phrases = {
        SkipReason.RENDER_ERROR: "failed while rendering",
        SkipReason.UNREADABLE: "could not be read",
        SkipReason.NO_GEOMETRY: "hold no geometry to draw" if s else "holds no geometry to draw",
        SkipReason.DEGENERATE_GEOMETRY: (
            "hold geometry with no surface to draw" if s else "holds geometry with no surface to draw"
        ),
        SkipReason.EMPTY_RENDER: "rendered as an empty picture",
        SkipReason.NOT_AN_IMAGE: "are not the images their names say" if s else "is not the image its name says",
    }
    return f"{n} {phrases.get(reason, reason.label)}"


def _gb(num_bytes: int) -> str:
    """Sizes in this module are only ever compared against memory, and
    everything they describe is at least a gigabyte, so one unit is
    enough - report/render.py's adaptive format_size would only make two
    numbers in the same sentence carry different units."""
    return f"{num_bytes / 1e9:.2f} GB"


@dataclass(frozen=True)
class ThumbnailRender:
    """rendering.RenderResult's picklable twin: encoded bytes instead of
    a PIL image, because this is what crosses back from a `spawn` worker.
    That is the only reason the second type exists - the
    reason/detail/note triple is carried through unchanged.

    `image` rather than `png`: the format is WebP, and a field named
    after one encoding is how a rename gets missed the next time it
    changes."""

    image: bytes | None = None
    reason: SkipReason | None = None
    detail: str = ""
    note: str = ""
    #: The full-size preview was left out because the model's library is
    #: read-only, and is owed (schema 41): the parent stores it with the
    #: thumbnail.
    preview_owed: bool = False
    #: It is owed because the pack's folder went between the reading of
    #: the model and the writing of its preview: the pack moved, and the
    #: next round writes it where the pack is.
    folder_went: bool = False
    #: The full-size preview was written, which settles a stale one
    #: (schema 50).
    preview_written: bool = False
    #: What the file was found to be (rendering/integrity.py), drawn or
    #: not, or None when it was not judged (schema 58).
    verdict: Verdict | None = None
    #: Whether this failure may stand: not one the machine decided rather
    #: than the file - a worker the kernel killed for memory, which
    #: another model drawn beside it, or another program, may have taken
    #: (_killed_worker).
    stands: bool = True
    #: The kernel killed the worker while it drew (_killed_worker): one of
    #: the machine's stops, counted with the server's own in the model's
    #: `interruptions` (library_db.record_thumbnail_failure). After one,
    #: the model is drawn alone (_fits_beside), so a second is its own
    #: doing, and stands.
    interrupted: bool = False
    #: How long the worker took to read and draw the model, in seconds, for a
    #: model drawn (schema 74): the parent stores it with the thumbnail, and a
    #: restore's estimate is worked out from it. None when nothing was drawn.
    draw_seconds: float | None = None
    #: What a `.3mf`'s file says of its print's colours, read as it is
    #: drawn (schema 91), or None for another format, or when the share
    #: would not let it be read.
    colours: project_colours.ProjectReading | None = None

    def describe(self) -> str:
        return describe_skip(self.reason, self.detail)


def _render_small_and_save_preview(
    config: Config,
    model_path: Path,
    orientation: str | None = None,
    keep_existing: bool = False,
    *,
    library_root: Path | None = None,
    read_only: bool = False,
    preview_size_px: int | None = None,
    picture_only: bool = False,
    by_name: bool = False,
) -> ThumbnailRender:
    """Renders once at PREVIEW_SIZE_PX, downsamples to THUMBNAIL_SIZE_PX
    in-memory, returns the small image's bytes. Also writes the full-size
    preview to <model_dir>/_img_/<stem>.jpg when config.save_full_size_
    previews is on - a real file, since other tools benefit from it
    existing on disk (unlike the small thumbnail, which is DB-only).
    `by_name` is the model's `preview_by_name` (schema 72):
    `_img_/<name>.<ext>.jpg` instead, for a model with another of its
    stem in its folder, so each has its own.

    `orientation` is the model's saved correction (omnichest3d.
    orientation), threaded to the renderer so both the BLOB and the
    _img_ come out turned. The backfill passes model["orientation"];
    a save re-render passes the just-stored code.

    The two are stored in DIFFERENT formats, and the difference is on
    purpose: WebP with its alpha for the BLOB nothing but this tool
    reads, JPEG flattened onto the WebUI's own neutral for the file other
    software has to open. rendering/encode.py holds the measurements.

    `keep_existing` leaves a preview that is already there alone, and
    still returns the small BLOB, so the model gets its thumbnail either
    way. The backfill passes True: an archive can carry its own `_img_`
    folder in, the import keeps it, and the backfill is chained after
    every run - so an author's `_img_/<stem>.jpg` would be replaced by
    this tool's render minutes after filing. A model with no thumbnail
    row that already has a preview on disk has either the author's (a
    fresh pack) or this tool's own from before `thumbnails.db` was
    deleted or reconcile adopted the pack, and keeping either is right.

    **A read-only library keeps the thumbnail and owes the preview**.
    `read_only` is the library as last found, and a share found read-only
    only at the write (EROFS) is the same: the render returns its
    thumbnail with `preview_owed`, and the backfill writes the preview
    once the library is writable. Any other refusal to write the preview
    costs the preview alone, with a note - never the thumbnail.
    """
    ext = model_path.suffix.lstrip(".").lower()
    # `picture_only`: the picture the file carries and never its mesh, for
    # a model over the render limit (_refused_or_its_picture).
    renderer = _PICTURE_ONLY_RENDERERS.get(ext) if picture_only else _RENDERERS.get(ext)
    if renderer is None:
        # Most MODEL_EXTS have no renderer, and the gap is deliberate: a
        # model is a model whatever opens it (constants.OTHER_MODEL_EXTS),
        # and some formats cannot be read at all.
        return ThumbnailRender(reason=SkipReason.UNSUPPORTED_FORMAT, detail=f"no renderer for .{ext}")
    if ext in CAD_EXTS:
        # The one reader that is stopped at a limit of memory while it reads:
        # nothing in the file's size says what it will take.
        limits = limits_within(int(config.model_limit() * RENDER_PEAK_RSS_RATIO), _CAD_SECONDS)
        renderer = functools.partial(renderer, limits=limits)

    # The size is the PARENT's answer when it sent one, the same way
    # keep_existing is: this runs in a spawn worker, which re-imports this
    # module and so reads PREVIEW_SIZE_PX fresh - only an argument carries
    # what the process that queued the work decided. Nothing in production
    # sends anything but PREVIEW_SIZE_PX; the test suite sends a smaller
    # one, because rendering at 1024 px in software was ~60% of its CPU
    # (tests/conftest.py).
    size = PREVIEW_SIZE_PX if preview_size_px is None else preview_size_px
    # Reading and drawing alone (schema 74): not the shrink, the encode
    # or the preview's write after it, which a restore that shrinks the
    # large pictures pays differently.
    began = time.monotonic()
    result = renderer(model_path, size, orientation)
    draw_seconds = time.monotonic() - began
    # A corrupted model's render is its sound part: no preview of it goes on
    # the share (execution/model_previews.py).
    corrupted = result.verdict is not None and result.verdict.corrupted
    render = _stored(
        config,
        model_path,
        result,
        keep_existing,
        library_root=library_root,
        read_only=read_only,
        corrupted=corrupted,
        by_name=by_name,
    )
    if render.image is not None:
        render = dataclasses.replace(render, draw_seconds=draw_seconds)
    return render if result.verdict is None else dataclasses.replace(render, verdict=result.verdict)


def _stored(
    config: Config,
    model_path: Path,
    result: Any,
    keep_existing: bool,
    *,
    library_root: Path | None,
    read_only: bool,
    corrupted: bool = False,
    by_name: bool = False,
) -> ThumbnailRender:
    """A render's thumbnail bytes, and its full-size preview written
    beside the model - see _render_small_and_save_preview. None for a
    model found corrupted, and none owed."""
    if not result.ok:
        return ThumbnailRender(reason=result.reason, detail=result.detail)

    small = result.image.resize((THUMBNAIL_SIZE_PX, THUMBNAIL_SIZE_PX), Image.LANCZOS)
    data = encode.thumbnail_bytes(small)

    if config.save_full_size_previews and not corrupted:
        previews = [Path(preview) for preview in previews_folder.previews_of(model_path, by_name)]
        img_dir = previews[0].parent
        refused = model_previews.folder_refusal(img_dir, library_root)
        if refused:
            # The model still gets its thumbnail: what is wrong is the
            # folder beside it, not the model. The note is how it reaches
            # the log, since this runs in a worker that does not log.
            return ThumbnailRender(image=data, note="; ".join(part for part in (result.note, refused) if part))
        if read_only:
            return ThumbnailRender(image=data, note=result.note, preview_owed=True)
        if not (keep_existing and _preview_exists(previews)):
            try:
                library_permissions.make_dirs(img_dir, parents=False)
                _write_preview(previews[0], encode.jpeg_bytes(encode.flattened(result.image)))
                return ThumbnailRender(image=data, note=result.note, preview_written=True)
            except FileNotFoundError:
                # The model's own folder has gone - its pack moved while it
                # rendered, or was deleted, and then its row went too, and
                # nothing is owed. Creating the parents would put the
                # folder back in the library, for reconcile to adopt as a
                # pack of one picture.
                note = f"full-size preview not written: {model_path.parent} is missing"
                return ThumbnailRender(
                    image=data,
                    note="; ".join(part for part in (result.note, note) if part),
                    preview_owed=True,
                    folder_went=True,
                )
            except OSError as exc:
                if access_problems.is_read_only(exc):
                    return ThumbnailRender(image=data, note=result.note, preview_owed=True)
                note = f"full-size preview not written: {access_problems.describe(img_dir, exc)}"
                return ThumbnailRender(image=data, note="; ".join(part for part in (result.note, note) if part))

    return ThumbnailRender(image=data, note=result.note)


def _preview_exists(previews: list[Path]) -> bool:
    """Whether this model already has a full-size preview worth keeping,
    under either suffix (`previews`, previews_folder.previews_of).
    `.png` counts: previews written by an old version are left where
    they are, and an author's picture can be either.

    A preview that is a SYMLINK is not one: it may be a hazard - a link
    an archive carried in, pointing at a file outside the library - and
    writing over it is exactly what must still happen, because
    `_write_preview` writes to a temporary name and `os.replace`
    destroys the link rather than following it.
    """
    for candidate in previews:
        if candidate.is_symlink():
            return False
        if candidate.is_file():
            return True
    return False


def _write_preview(preview: Path, data: bytes) -> None:
    """Write `data` as `preview` without ever writing THROUGH it.

    `write_bytes` follows a link, so a `_img_/<stem>.jpg` an archive
    carried in as one had the target's bytes replaced by a JPEG - the
    review overwrote a SQLite database that way. A temporary file beside
    it renamed over the top replaces the link itself, and a half-written
    JPEG is never left under the real name.

    A preview that was already there keeps its mode: the library modes
    are for what this tool creates, and a pre-existing library keeps its
    own (architecture.md, "Library permissions"). A link that was there
    was never a preview, so what replaces it gets the library mode.
    """
    try:
        previous = preview.lstat()
    except FileNotFoundError:
        previous = None
    fd, staging_name = tempfile.mkstemp(dir=preview.parent, prefix=f".{preview.name}.", suffix=".partial")
    staging = Path(staging_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if previous is not None and stat.S_ISREG(previous.st_mode):
            try:
                os.chmod(staging, stat.S_IMODE(previous.st_mode))
            except OSError as exc:
                logger.warning("could not keep the mode of %s: %s", preview, exc)
        else:
            library_permissions.apply(staging)
        os.replace(staging, preview)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def _render_task(
    config: Config,
    model_path: Path,
    orientation: str | None = None,
    *,
    library_root: Path | None = None,
    read_only: bool = False,
    preview_size_px: int | None = None,
    keep_existing: bool = True,
    plain: bool = False,
    by_name: bool = False,
) -> tuple[ThumbnailRender, float]:
    """The unit of work handed to a worker process, and the same call the
    serial path makes - so a model costs the same and is timed the same
    either way. Returns (ThumbnailRender, seconds spent rendering); the
    elapsed time is measured HERE rather than around the future, so a
    model's reported time is its render, not its wait in the queue.

    `orientation` is None for the backfill's own models (which read it
    from the row, see _render_task callers) and carries the saved code
    when an admin's save re-renders one model (rerender_model below).

    Everything it needs is picklable for `spawn`: Config is a frozen
    dataclass of paths, strings and numbers, and ThumbnailRender is bytes
    plus an enum member and two strings. Deliberately no sqlite3 anywhere
    near it - see generate_missing_thumbnails for why only the parent
    writes, and rendering/result.py for why it does not log either.
    """
    start = time.monotonic()
    # keep_existing: the backfill does not write over a preview that is
    # already on disk. It renders one only for a model that has no
    # thumbnail row, and such a model's existing preview is either the
    # author's or this tool's own from an earlier pass - and this tool's
    # own is what the BLOB is about to become anyway. Except when the
    # file changed since that pass: then the caller passes False
    # (_keep_existing). `plain`: the second try at a model that ran out
    # of time the ordinary way (mesh_render.plain_shading).
    with plain_shading(plain):
        render = _render_small_and_save_preview(
            config,
            model_path,
            orientation,
            keep_existing=keep_existing,
            library_root=library_root,
            read_only=read_only,
            preview_size_px=preview_size_px,
            by_name=by_name,
        )
    return _with_colours(render, model_path), time.monotonic() - start


def _record_colours(conn: sqlite3.Connection, model: Any, render: ThumbnailRender) -> None:
    """Keeps what the worker read of a `.3mf`'s colours (_with_colours),
    while the model is still the file it read."""
    if render.colours is not None:
        with conn:
            library_db.record_project_colours(conn, model["id"], model["size_bytes"], render.colours)


def _with_colours(render: ThumbnailRender, model_path: Path) -> ThumbnailRender:
    """A `.3mf`'s colours read beside its drawing, as its file is judged
    beside it: what Refresh library's Colours stage would otherwise read
    (execution/colour_reading.py). A share that refuses the file leaves
    them unread, for that stage."""
    if model_path.suffix.lower() != ".3mf":
        return render
    try:
        return dataclasses.replace(render, colours=project_colours.read_project_colours(model_path))
    except OSError:
        return render


def rerender_model_task(
    config: Config,
    model_path: Path,
    orientation: str | None,
    keep_existing: bool = False,
    *,
    library_root: Path | None = None,
    read_only: bool = False,
    preview_size_px: int | None = None,
    by_name: bool = False,
) -> ThumbnailRender:
    """One model re-rendered with a (usually just-saved) orientation, for the
    admin's orientation save.

    Runs in the kept spawn worker (webui/thumbnail_render.ThumbnailRenderer)
    so a huge model takes the worker, not the server. Writes the _img_
    preview worker-side, as the backfill does, and returns the small
    BLOB's bytes; the PARENT deletes the old thumbnail row and records
    this one (library_db.replace_thumbnail), because nothing with a
    sqlite3 handle belongs in the worker.

    `keep_existing` is the parent's answer to "is this model's preview one
    the ARCHIVE carried in": the parent holds the database and the worker
    must not, so the question is asked there and the answer travels as a
    bool. The BLOB is replaced either way, so the card turns; what is left
    alone is the author's file on disk.

    The worker is kept while the server runs, so it hands back what the
    render leaves unused, as the backfill's do (_hand_memory_back).
    """
    try:
        return _render_small_and_save_preview(
            config,
            model_path,
            orientation,
            keep_existing,
            library_root=library_root,
            read_only=read_only,
            preview_size_px=preview_size_px,
            by_name=by_name,
        )
    finally:
        _hand_memory_back()


def _model_path(model: Any) -> Path:
    return Path(model["stl_out_path"]) / model["relative_path"]


def _library_root(model: Any) -> Path | None:
    """The library the model's pack is in, which is what its preview
    folder is checked against; list_models_missing_thumbnails carries it."""
    return None if model["library_path"] is None else Path(model["library_path"])


def _read_only(model: Any) -> bool:
    """Whether the model's library was read-only when last found - asked
    again before each of the backfill's rounds (_to_render)."""
    return bool(model["library_read_only"])


def _keep_existing(model: Any) -> bool:
    """Whether the render leaves a preview already on disk alone: yes,
    unless the model's file changed since this tool drew it
    (`preview_stale`, schema 50) - then the old preview shows the old
    file, and is written over. Defensive about the column as
    _orientation_of is."""
    try:
        return not model["preview_stale"]
    except (KeyError, IndexError):
        return True


def _by_name(model: Any) -> bool:
    """Whether the model's preview is named by its whole file name
    (`preview_by_name`, schema 72). Defensive about the column as
    _orientation_of is."""
    try:
        return bool(model["preview_by_name"])
    except (KeyError, IndexError):
        return False


def _orientation_of(model: Any) -> str | None:
    """The model's saved orientation correction, or None. Defensive about
    the column being absent: only list_models_missing_thumbnails carries
    it, and a caller with a leaner row still renders unturned rather than
    raising."""
    try:
        return model["orientation"]
    except (KeyError, IndexError):
        return None


#: Where a model is now: its row as list_models_missing_thumbnails gives
#: it, read again the moment the model is handed to a renderer - or None
#: when the row is gone, its pack deleted or forgotten while it waited.
#: The pass's own reads the database (generate_missing_thumbnails);
#: _as_listed trusts the list.
Locate = Callable[[Any], Any | None]

#: Whether a Pause, a Stop or a Restart was pressed: asked by the render
#: loop itself while every worker draws, so the Pause's wait begins at
#: the press, not when the next model finishes.
Stopping = Callable[[], bool]


def _never() -> bool:
    return False


def _ignore(*_args: Any) -> None:
    return None


#: What a round yields for each model: the model as it was rendered, its
#: render - None for a model whose row was gone, with nothing to record -
#: the seconds it took, and what the render raised, if it did.
Rendered = tuple[Any, ThumbnailRender | None, float, BaseException | None]


def _as_listed(model: Any) -> Any:
    return model


#: The signals a process raises on itself when the code it runs breaks -
#: a fault in a library, not the machine - and what each is called.
_CRASH_SIGNALS = {
    signal.SIGSEGV: "segmentation fault",
    signal.SIGBUS: "bus error",
    signal.SIGABRT: "abort",
    signal.SIGILL: "illegal instruction",
    signal.SIGFPE: "arithmetic fault",
}


def how_it_died(exitcode: int | None) -> str:
    """What ended a render worker, from its exit code, as the rest of a
    sentence after "render worker".

    Not every dead worker ran out of memory: some die of a segmentation
    fault in libassimp reading a `.blend`, with memory to spare. SIGKILL
    is what the out-of-memory killer sends, and keeps the guess; one of
    the signals a process raises on itself is a crash of the code
    reading that file; any other is named. None when the exit code could
    not be had.
    """
    if exitcode is None:
        return "died (cause unknown)"
    if exitcode == -signal.SIGKILL:
        return "was killed (out of memory?)"
    if exitcode < 0:
        crash = _CRASH_SIGNALS.get(-exitcode)
        if crash is not None:
            return f"crashed ({crash})"
        try:
            name = signal.Signals(-exitcode).name
        except ValueError:
            name = f"signal {-exitcode}"
        return f"was ended by {name}"
    return f"exited with code {exitcode}"


def _killed_worker(exitcode: int | None = None) -> ThumbnailRender:
    """What a model that was in a worker when it died comes back as.

    Not describe_exception(BrokenProcessPool(...)): that phrases the
    symptom ("a process in the process pool was terminated abruptly")
    and this phrases the cause, from the worker's exit code
    (how_it_died), which is the only part an operator can act on.
    """
    killed = exitcode == -signal.SIGKILL
    return ThumbnailRender(
        reason=SkipReason.RENDER_ERROR,
        detail=f"render worker {how_it_died(exitcode)}",
        # Out of memory, or no telling: the machine's state, not the file's
        # bytes, so not a failure that stands by itself. A crash of the
        # code reading the file is the file's, and stands.
        stands=exitcode is not None and not killed,
        # A kill for memory is one stop of the machine's, the second of
        # which stands; with no exit code there is no telling.
        interrupted=killed,
    )


# How long one render may take before its worker is killed - a floor, and five
# seconds for every megabyte of the mesh it holds (config.mesh_size_weight; the
# memory weight would give an OBJ five times the time and a Blend ninety). Generous
# on purpose: a render cut off that needed only a little longer loses its thumbnail,
# one let run too long costs only time. Timed alone on a machine of 16 cores, real
# STLs drew at 14 to 37 MB/s (41 MB in 3 s, 959 MB in 26 s), all but one 218 MB STL
# whose points VTK is slow to weld: 1.2 MB/s, 176 s, against the 28 minutes this
# gives it. A render can get stuck for hours on a file of 55 MB; this stops it after
# 15 minutes.
RENDER_TIME_FLOOR_SECONDS = 600.0
RENDER_SECONDS_PER_MB = 5.0
#: How long the CAD kernel may read one STEP or IGES file: the least time a
#: render has, less what drawing the triangles takes.
_CAD_SECONDS = RENDER_TIME_FLOOR_SECONDS - 60
#: How often the parent looks at the clock while it waits for renders.
_WATCH_SECONDS = 5.0
#: How long a Pause, a Stop or a Restart waits for the models being drawn
#: before it stops them: some leeway, without a long wait for the admin.
PAUSE_WAIT_SECONDS = 10.0
#: How often the render loop asks whether a Pause was pressed while every
#: worker draws. The backfill asked only after it recorded a model, so a
#: Pause pressed with every worker busy waited for the first to finish, up
#: to its time limit, before the 10 seconds began.
_PAUSE_POLL_SECONDS = 0.5
#: How long a killed worker is given to be gone before its half-written
#: preview is looked for: a file it was still creating is then there.
_KILLED_EXIT_SECONDS = 2.0
#: How often a dead worker's exit code is asked for again while the pool's
#: own thread collects it.
_EXIT_POLL_SECONDS = 0.01


def _time_limit(model: Any, *, plain: bool = False) -> float:
    """Seconds one render of `model` may take, twice that drawn plain:
    plain shading takes out the edge walks that stick, so what is left
    grows with the triangles, and the largest meshes need nearly the whole
    limit even so - Models' 573 MB Herbal Lab rider drew plain in 98% of
    it.

    Per MB of the mesh the file holds, not of the memory it costs: on
    Models, the slowest of 829 large models drew in 15% of this, where the
    memory weight gave a 26 MB Blend 3.4 hours and held a 360 MB OBJ stuck
    in one edge walk 2 hours 40 minutes."""
    mesh_bytes = model["size_bytes"] * mesh_size_weight(model["ext"])
    limit = RENDER_TIME_FLOOR_SECONDS + mesh_bytes / 1e6 * RENDER_SECONDS_PER_MB
    return 2 * limit if plain else limit


def _minutes(seconds: float) -> str:
    whole = max(1, round(seconds / 60))
    return f"{whole} minute{'' if whole == 1 else 's'}"


def _too_slow(model: Any) -> ThumbnailRender:
    """A model that ran out of time twice, the second time with plain
    shading. RENDER_ERROR, the reason for a failure that is this tool's
    rather than the file's, and so tried again by a later backfill."""
    return ThumbnailRender(
        reason=SkipReason.RENDER_ERROR,
        detail=f"took longer than {_minutes(_time_limit(model, plain=True))} to draw, even with simpler shading",
    )


#: In a render worker: where it says which model it has begun, for the
#: parent's clock. Set by _init_render_worker.
_begun_queue: Any = None


def _init_render_worker(begun: Any) -> None:
    global _begun_queue
    _begun_queue = begun


def _announced_render_task(model_id: int, *args: Any, **kwargs: Any) -> tuple[ThumbnailRender, float]:
    """_render_task, after telling the parent this worker has begun
    `model_id`, which process it is and the memory it holds: a future
    cannot say which worker holds it, the clock has to start when the
    render does, not when it was queued behind another, and what the
    render takes is what the worker holds beyond that. What the render
    leaves unused goes back to the system after it (_hand_memory_back)."""
    if _begun_queue is not None:
        _begun_queue.put((model_id, os.getpid(), _resident_bytes(os.getpid())))
    try:
        return _render_task(*args, **kwargs)
    finally:
        _hand_memory_back()


@functools.cache
def _malloc_trim() -> Any:
    """The C library's malloc_trim, or None where it has none: it is
    glibc's own."""
    try:
        return ctypes.CDLL(None).malloc_trim
    except (OSError, AttributeError):
        return None


def _hand_memory_back() -> None:
    """Give the system the memory this worker has freed and still holds. The
    C library keeps what a render frees for the next one: a worker that had
    drawn larger models held 0.55 to 0.75 GB between models, 16 of them
    about 12 GB of the server's memory, which no other program could use and
    which the render limit counted as taken. Handed back it holds 0.09 GB,
    whatever it drew; 33 ms a model."""
    trim = _malloc_trim()
    if trim is not None:
        trim(0)


_PAGE_BYTES = os.sysconf("SC_PAGE_SIZE")


def _resident_bytes(pid: int) -> int:
    """The memory process `pid` holds, its resident set; 0 when it cannot
    be read, as for a process that has ended."""
    try:
        return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * _PAGE_BYTES
    except (OSError, ValueError, IndexError):
        return 0


def _is_our_worker(pid: int) -> bool:
    """Whether `pid` is still a child of this process - asked before a
    kill, so a worker that exited meanwhile and left its number to
    something else is never the one killed."""
    try:
        after_name = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(after_name[1]) == os.getpid()
    except (OSError, ValueError, IndexError):
        return False


class _WatchedWorkers:
    """The render workers, each a pool of its own, their renders held to
    a time limit.

    A render can hold its worker for hours: VTK walking every pair of
    triangles around an edge thousands of them share, inside one C++
    call that holds the GIL, so nothing in the worker can interrupt it.
    The parent can. Each worker says when it begins a model
    (_announced_render_task), and the parent kills the worker of a
    render over its _time_limit.

    One pool per worker, each handed one model at a time, because a kill
    breaks the pool it lands in, as an OOM kill does: in one pool of
    four, the other three renders started over, and a large one lost all
    it had drawn - 43 minutes of a 573 MB model's plain draw, for a small
    model's stop. Now a kill, or a worker that dies on its own, costs its
    own model, and only its pool is replaced. A pool spawns its worker at
    its first model, so one never used costs nothing."""

    def __init__(self, workers: int, ctx: Any) -> None:
        self.ctx = ctx
        self.begun_queue = ctx.SimpleQueue()
        self.pools = [self._new_pool() for _ in range(workers)]
        #: future -> the pool drawing it, by index
        self.drawing: dict[Any, int] = {}
        #: model id -> (worker pid, when the parent heard it began, the
        #: memory the worker held then)
        self.begun: dict[int, tuple[int, float, int]] = {}
        #: The models handed over to be drawn plain.
        self.plain: set[int] = set()
        #: The models whose worker this killed, until their pool is freed.
        self.killed: set[int] = set()
        #: The pools whose worker this killed, until they are replaced.
        self.broken: set[int] = set()

    def _new_pool(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=1,
            mp_context=self.ctx,
            initializer=_init_render_worker,
            initargs=(self.begun_queue,),
        )

    def _replace(self, index: int) -> None:
        self.pools[index].shutdown(wait=False, cancel_futures=True)
        self.pools[index] = self._new_pool()
        self.broken.discard(index)

    def has_room(self) -> bool:
        return len(self.drawing) < len(self.pools)

    def submit(self, config: Config, model: Any, plain: bool) -> Any:
        busy = set(self.drawing.values())
        index = next(i for i in range(len(self.pools)) if i not in busy)
        try:
            future = self._submit(index, config, model, plain)
        except BrokenProcessPool:
            # A worker can die while idle, and then a submit is the only
            # place that is ever learned, so this line is inside the try.
            self._replace(index)
            future = self._submit(index, config, model, plain)
        self.drawing[future] = index
        if plain:
            self.plain.add(model["id"])
        return future

    def _submit(self, index: int, config: Config, model: Any, plain: bool) -> Any:
        return self.pools[index].submit(
            _announced_render_task,
            model["id"],
            config,
            _model_path(model),
            _orientation_of(model),
            library_root=_library_root(model),
            read_only=_read_only(model),
            # Read HERE, in the process that decides; see
            # _render_small_and_save_preview.
            preview_size_px=PREVIEW_SIZE_PX,
            keep_existing=_keep_existing(model),
            plain=plain,
            by_name=_by_name(model),
        )

    def release(self, future: Any, model: Any, *, died: bool) -> tuple[bool, bool, int | None]:
        """`future` is done, so its pool is free: replaced first if its
        worker `died`. (whether this killed it, whether it was drawn
        plain, the dead worker's exit code - None when it did not die or
        the code could not be had)"""
        index = self.drawing.pop(future)
        self.begun.pop(model["id"], None)
        ours = model["id"] in self.killed
        self.killed.discard(model["id"])
        plain = model["id"] in self.plain
        self.plain.discard(model["id"])
        exitcode = None
        if died:
            exitcode = self._exitcode(index)
            self._replace(index)
        return ours, plain, exitcode

    def _exitcode(self, index: int) -> int | None:
        """The exit code of the pool's worker, which has died, or None when
        it is not had within _KILLED_EXIT_SECONDS. Read before the pool is
        replaced, which lets go of the process.

        Asked again until it is there. The pool's own thread joins the dead
        worker at the same moment: the future fails first, and the broken
        pool's workers are joined after. Only one join collects the code
        from the system, and the other then finds nothing to collect until
        the first has kept it on the process. Asked once, about one read in
        a hundred came back empty under load (960 kills across 16 processes
        at once), and the worker the out-of-memory killer ended was written
        down as "died (cause unknown)"."""
        processes = getattr(self.pools[index], "_processes", None) or {}
        deadline = time.monotonic() + _KILLED_EXIT_SECONDS
        for process in list(processes.values()):
            while True:
                process.join(timeout=max(0.0, deadline - time.monotonic()))
                exitcode = process.exitcode
                if exitcode is not None:
                    return exitcode
                if time.monotonic() >= deadline:
                    break
                time.sleep(_EXIT_POLL_SECONDS)
        return None

    def _hear(self) -> None:
        while not self.begun_queue.empty():
            model_id, pid, held = self.begun_queue.get()
            self.begun[model_id] = (pid, time.monotonic(), held)

    def grown_bytes(self, pending: dict[Any, Any]) -> int:
        """The memory the renders in `pending` have taken since they
        began: what each worker holds now beyond what it held as it began.
        It is out of the memory free now, and their end gives it back, so
        the render limit counts it in. A render not yet begun has taken
        nothing."""
        self._hear()
        grown = 0
        for future, model in pending.items():
            heard = self.begun.get(model["id"])
            if future.done() or heard is None or not _is_our_worker(heard[0]):
                continue
            grown += max(0, _resident_bytes(heard[0]) - heard[2])
        return grown

    def kill_overdue(self, pending: dict[Any, Any]) -> list[tuple[Any, bool]]:
        """Kill the worker of every render in `pending` over its time
        limit; each model whose worker was killed, and whether plain."""
        self._hear()
        now = time.monotonic()
        killed = []
        for future, model in pending.items():
            heard = self.begun.get(model["id"])
            if future.done() or heard is None or model["id"] in self.killed:
                continue
            plain = model["id"] in self.plain
            if now - heard[1] <= _time_limit(model, plain=plain):
                continue
            pid = heard[0]
            if _is_our_worker(pid):
                os.kill(pid, signal.SIGKILL)
                self.killed.add(model["id"])
                self.broken.add(self.drawing[future])
                killed.append((model, plain))
        return killed

    def kill_drawing(self, pending: dict[Any, Any]) -> list[Any]:
        """Kill the worker of every render in `pending` not yet done, the
        Pause's wait being over; the models whose worker was killed. Its
        pool's own process too, in case the worker has not yet said it
        began: a render left running here has no clock watching it."""
        self._hear()
        killed = []
        for future, model in pending.items():
            if future.done():
                continue
            index = self.drawing[future]
            pids = set(getattr(self.pools[index], "_processes", None) or ())
            heard = self.begun.get(model["id"])
            if heard is not None:
                pids.add(heard[0])
            for pid in pids:
                if _is_our_worker(pid):
                    os.kill(pid, signal.SIGKILL)
            self.broken.add(index)
            killed.append(model)
        return killed

    def shutdown(self) -> None:
        # wait=True but for a worker this killed: this can run inside a
        # long-lived uvicorn process, where leaking a worker per backfill
        # would accumulate. Nothing is drawing on a normal finish.
        for index, pool in enumerate(self.pools):
            pool.shutdown(wait=index not in self.broken, cancel_futures=True)


def _over_the_limit(config: Config, model: Any, limit: int | None = None) -> bool:
    """Whether `model` is too large for this installation to draw: its
    size by what its format costs to draw (_stl_equivalent_bytes) over
    the render limit, `limit` as just measured or else
    config.model_limit(). Such a model is refused in its turn, or given
    the picture its file carries, without its mesh being opened
    (_refused_or_its_picture). Told by the size the models table
    records, with no stat, and by a large STL's first bytes. 0 is no
    limit."""
    limit = config.model_limit() if limit is None else limit
    return bool(limit) and _stl_equivalent_bytes(model) > limit


def _stl_equivalent_bytes(model: Any) -> int:
    """The model's size in binary-STL bytes by what it costs to draw
    (config.render_cost_bytes). A text STL holds about a fifth of the
    triangles a binary one of its size does - 263 bytes a triangle
    against 50 - and costs that much less: Models' 1.83 GB text statue
    peaked at 2.21 GB, where a binary STL costs six times its size. Told
    by its first bytes, read only of an STL big enough for the
    difference to place it."""
    if model["ext"].lower().lstrip(".") == "stl" and model["size_bytes"] >= TEXT_STL_CHECKED_FROM_BYTES:
        try:
            path = str(_model_path(model))
        except (KeyError, IndexError):  # a row that does not say where it is
            path = None
        if path is not None and _is_text_stl(path, model["size_bytes"]):
            return int(model["size_bytes"] * TEXT_STL_WEIGHT)
    return render_cost_bytes(model["ext"], model["size_bytes"])


#: The size from which an STL is asked whether it is text: below it, the
#: estimate is small beside the render budget either way.
TEXT_STL_CHECKED_FROM_BYTES = 256_000_000


@functools.lru_cache(maxsize=4096)
def _is_text_stl(path: str, size_bytes: int) -> bool:
    """is_text_stl, once a pass for each file: asked when the pass sorts
    the models, and again as each is handed out. Keyed by the size too,
    so a file rewritten as the other kind is asked again."""
    return is_text_stl(Path(path))


def _fits_beside(config: Config, model: Any, drawing: Iterable[Any], limit: int | None = None) -> bool:
    """Whether `model` may be handed out while `drawing` are drawn: the
    memory their estimates hold and its own within what one render may
    use, the render limit as just measured (`limit`, or else
    config.model_limit()) in memory. The band of models drawn four at a
    time held up to a 1 GB STL each, which needs 6 GB, and four at once
    are more than this machine has; now a worker waits for the memory it
    needs, and small models are drawn four at a time as before.

    So a large model takes its turn: it starts once the models being
    drawn leave it the memory, and the models after it wait. It used to
    be held back to the end of the pass and drawn alone, from before this
    check existed. Always, with nothing drawn. With no limit, nothing
    else holds models apart, as nothing refuses one, and a worker the
    system stops for its memory costs only its model.

    A model the machine stopped while it was drawn before is drawn alone,
    whatever the limit: nothing beside it, so if the kernel kills its
    worker again for memory, the memory was its own, and that second stop
    stands (library_db.record_thumbnail_failure)."""
    drawing = list(drawing)
    if not drawing:
        return True
    if _stopped_before(model) or any(_stopped_before(other) for other in drawing):
        return False
    budget = config.model_limit() if limit is None else limit
    held = [_stl_equivalent_bytes(other) for other in drawing]
    return not budget or sum(held) + _stl_equivalent_bytes(model) <= budget


def _stopped_before(model: Any) -> bool:
    """Whether the machine stopped while `model` was drawn, in an earlier
    pass (library_db.model_to_render's `stopped_before`); no, for a row
    that does not say."""
    try:
        return bool(model["stopped_before"])
    except (KeyError, IndexError):
        return False


def _effective_workers(workers: int, models: Sequence[Any]) -> int:
    """How many render at once: the ceiling, unless there are fewer
    models - two models on a four-worker machine render two at a time,
    and one renders in a pool of one (_render_in_turn)."""
    return 1 if len(models) <= 1 else min(workers, len(models))


class ModelIds:
    """The models one backfill has attempted, one bit per model id.

    A bit rather than a set because of the library it is for: a set of
    one library's 711,226 renderable models holds 56.3 MB of int objects
    and hash slots (measured), for the whole of a pass that runs for
    days, and the ids are SQLite rowids - dense, so a bitmap of them is
    89 KB.
    """

    def __init__(self) -> None:
        self._bits = bytearray()

    def add(self, model_id: int) -> None:
        byte, bit = divmod(model_id, 8)
        if byte >= len(self._bits):
            # Doubling, so a pass that adds a million ids in order grows
            # the buffer a few dozen times rather than a million.
            self._bits.extend(bytes(max(byte + 1 - len(self._bits), len(self._bits))))
        self._bits[byte] |= 1 << bit

    def __contains__(self, model_id: int) -> bool:
        byte, bit = divmod(model_id, 8)
        return byte < len(self._bits) and bool(self._bits[byte] >> bit & 1)


def _refused_or_its_picture(
    config: Config, model: Any, limit: int | None = None
) -> tuple[ThumbnailRender, float, BaseException | None]:
    """A model too large for this installation to draw (_over_the_limit):
    given the picture its file carries where its format has one
    (_PICTURE_ONLY_RENDERERS), refused otherwise - without opening its
    mesh either way. Returns what a worker's render does, render, seconds
    and error, so the parent's one recording loop counts, logs and stores
    it exactly like every other result. Asked in its turn, by both paths
    that draw.

    The picture is lifted out HERE, in the parent, rather than in a
    worker: it is one small zip entry, bounded whatever the model weighs,
    and a worker would cost an interpreter to start for 0.03 s of work.

    A model with a saved orientation is refused all the same: a turn can
    only be applied to the mesh, and a flat picture cannot be rotated in
    three dimensions - which the refusal says, since it is the one reason
    here the admin chose."""
    budget = int((config.model_limit() if limit is None else limit) * RENDER_PEAK_RSS_RATIO)
    instead = ""
    if model["ext"].lower() in _PICTURE_ONLY_RENDERERS:
        if _orientation_of(model):
            instead = "; its saved orientation needs the model itself, not the picture it carries"
        else:
            start = time.monotonic()
            try:
                render = _render_small_and_save_preview(
                    config,
                    _model_path(model),
                    None,
                    keep_existing=_keep_existing(model),
                    library_root=_library_root(model),
                    read_only=_read_only(model),
                    picture_only=True,
                    by_name=_by_name(model),
                )
            except Exception as e:  # noqa: BLE001 - the recording loop reports it
                return ThumbnailRender(), 0.0, e
            if render.image is not None:
                return render, time.monotonic() - start, None
            instead = f"; and nothing to use instead - {render.detail}"
    # In MEMORY, the one unit a reader can hold the limit against ("the
    # tool does not say what 'too large' means"). It used to be the
    # model's size weighted into binary-STL bytes - "about 6.73 GB to
    # render at .3mf's 25x, over this installation's 6.10 GB render
    # limit" - a unit of this module's own, which read as memory and was
    # not.
    needs = int(_stl_equivalent_bytes(model) * RENDER_PEAK_RSS_RATIO)
    per_byte = needs / max(1, model["size_bytes"])  # a text STL's own, too
    factor = f"{per_byte:.1f}" if per_byte < 10 else f"{per_byte:.0f}"
    render = ThumbnailRender(
        reason=SkipReason.TOO_LARGE,
        detail=f"{_gb(model['size_bytes'])} model, needs about {_gb(needs)} of memory to render "
        f"(a .{model['ext'].lower()} needs about {factor}x its size), over the "
        f"{_gb(budget)} one render may use here ({config.render_memory_percent:g}% of this "
        f"machine's memory){instead}",
    )
    return render, 0.0, None


def _render_serially(
    config: Config,
    models: Sequence[Any],
    on_progress: ThumbnailProgress | None,
    *,
    total: int,
    first_index: int,
    locate: Locate = _as_listed,
    handed: Callable[[Any], None] = _ignore,
) -> Iterator[Rendered]:
    """The path of a hand-built Config of one worker, a test's: no pool,
    no subprocess, no pickling.

    Kept as a real branch rather than a pool of one because it is the
    path every unit test takes, where a monkeypatch reaches the renderer.
    Its renders have no time limit: nothing can stop a call inside the
    process that made it, which is why an installation never takes it
    (Config.render_in_workers).

    `total` and `first_index` are the WHOLE backfill's, not this round's:
    a pass that finds models added meanwhile draws them in a round of
    their own, and a progress panel counting from zero twice would be
    worse than no count at all.

    `locate` says where each model is as it is reached; the model it
    gives is the one rendered and yielded. One over the render limit is
    refused, or given its picture, in its turn.
    """
    index = first_index
    for listed in models:
        model = locate(listed)
        if model is None:
            yield listed, None, 0.0, None
            continue
        if on_progress is not None:
            on_progress.unit_started(index, total, model["relative_path"], model["size_bytes"])
        index += 1
        limit = config.model_limit()
        if _over_the_limit(config, model, limit):
            yield model, *_refused_or_its_picture(config, model, limit)
            continue
        handed(model)
        try:
            render, elapsed = _render_task(
                config,
                _model_path(model),
                _orientation_of(model),
                library_root=_library_root(model),
                read_only=_read_only(model),
                keep_existing=_keep_existing(model),
                by_name=_by_name(model),
            )
            yield model, render, elapsed, None
        except Exception as e:  # noqa: BLE001 - re-raised context is the caller's job
            yield model, ThumbnailRender(), 0.0, e


def _render_in_parallel(
    config: Config,
    models: Sequence[Any],
    on_progress: ThumbnailProgress | None,
    workers: int,
    *,
    total: int,
    first_index: int,
    locate: Locate = _as_listed,
    stopping: Stopping = _never,
    handed: Callable[[Any], None] = _ignore,
    tick: Callable[[], None] = _ignore,
) -> Iterator[Rendered]:
    """Renders in worker PROCESSES, because the cost is CPU inside the
    interpreter (rendering is 82-91% of a model's wall time, measured on
    the real library) and threads would just share one GIL.

    `spawn`, never `fork`: this can run on a daemon thread inside the
    uvicorn process (webui/pipeline_jobs.py), and forking a multithreaded
    process can inherit a lock held by a thread that does not exist in
    the child. Python has been deprecating that since 3.12.

    **Each worker holds one model at a time** (_WatchedWorkers), so a
    worker that dies, or that the clock stops, costs that model and
    nothing beside it, and a Pause waits only for the models being drawn.
    A worker given its next model only after the last is stored lost
    nothing measurable: 400 cubes on four workers took 146 s either way,
    and 146.5 s on the pool of four with a queue it replaced.

    **A dead worker is survived, not propagated**. An OOM kill does not
    arrive as an exception from the render - it takes the worker with
    SIGKILL, and concurrent.futures then fails its future with
    BrokenProcessPool and refuses every later submit. The model is
    recorded as the one failure it is, and its pool replaced: the
    difference between a six-day backfill that finishes and one that
    stops at hour three.

    **A render out of time is drawn once more plain**, with twice the
    time, and recorded only if that runs out too.

    **Each model is located as it is submitted**, not as the pass began:
    the pass can be days long.

    **Each model in its turn**. The next model waits for the memory it
    needs (_fits_beside), and the ones after it wait behind it: none is
    passed over. One over the render limit is refused, or given its
    picture, in the parent, in its turn. Letting up to 50 later models
    pass one that waited saved 1 to 2 minutes of a simulated 201, not
    worth an order people cannot follow.

    **A Pause is asked for here too** (`stopping`), every
    _PAUSE_POLL_SECONDS while the workers draw: once it is pressed, no
    worker is handed another model, and the pass ends at the next look
    that finds nothing finished, its `finally` waiting PAUSE_WAIT_SECONDS
    from there. The caller learned of a Pause only from a model it
    recorded, and with every worker busy that was when the first
    finished.

    **`handed` hears of each model as it is first handed to a worker**,
    and `tick` at each of those looks that finds nothing finished, so the
    time left is worked out again while a long model is drawn
    (execution/drawing_pace.py).
    """
    queued = iter(models)
    # Models whose worker the clock stopped, to be drawn plain. Each was
    # counted when it was first handed over, so it is drawn again without
    # being counted again.
    again: deque[Any] = deque()
    # The next model, taken and not yet handed over: (model, plain, first
    # time) - waiting for the memory the models being drawn hold.
    waiting: tuple[Any, bool, bool] | None = None
    started = first_index
    ctx = multiprocessing.get_context("spawn")
    pool = _WatchedWorkers(workers, ctx)
    pending: dict[Any, Any] = {}
    try:
        while True:
            while pool.has_room() and not stopping():
                if waiting is None:
                    if again:
                        waiting = (again.popleft(), True, False)
                    else:
                        listed = next(queued, None)
                        if listed is None:
                            break
                        located = locate(listed)
                        if located is None:
                            yield listed, None, 0.0, None
                            continue
                        waiting = (located, False, True)
                model, plain, first = waiting
                # Measured as the model is about to be handed out, and again
                # at each look while it waits: the memory free now, with
                # what the renders in hand have taken since they began.
                limit = config.model_limit(pool.grown_bytes(pending))
                if _over_the_limit(config, model, limit):
                    waiting = None
                    if first:
                        if on_progress is not None:
                            on_progress.unit_started(started, total, model["relative_path"], model["size_bytes"])
                        started += 1
                    yield model, *_refused_or_its_picture(config, model, limit)
                    continue
                if not _fits_beside(config, model, pending.values(), limit):
                    break  # until a model being drawn, or another program, lets go of memory
                waiting = None
                if first:
                    if on_progress is not None:
                        # Under parallelism this names ONE of the models now
                        # in flight, not the only one - see ThumbnailProgress.
                        on_progress.unit_started(
                            started, total, model["relative_path"], model["size_bytes"]
                        )
                    started += 1
                pending[pool.submit(config, model, plain)] = model
                if first:
                    handed(model)
            if not pending:
                return

            # A timeout, so the clock is looked at while one render runs
            # on and nothing finishes, and a Pause is seen within half a
            # second of its press.
            done, _not_done = wait(
                pending, timeout=min(_WATCH_SECONDS, _PAUSE_POLL_SECONDS), return_when=FIRST_COMPLETED
            )
            _say_killed(pool.kill_overdue(pending))
            if not done and stopping():
                return
            if not done:
                tick()
            for future in done:
                model = pending.pop(future)
                try:
                    render, elapsed = future.result()
                except BrokenProcessPool:
                    ours, plain, exitcode = pool.release(future, model, died=True)
                    _clear_half_written_preview(model, pending.values())
                    if not ours:
                        logger.warning(
                            "a render worker %s drawing model %s (%s); starting another and continuing",
                            how_it_died(exitcode),
                            model["id"],
                            model["relative_path"],
                        )
                        # Recorded as that failure rather than left to come
                        # back as a mystery, and attempted again on the next
                        # backfill: a recorded failure is evidence, not a
                        # verdict (library_db.record_thumbnail_failure).
                        yield model, _killed_worker(exitcode), 0.0, None
                    elif plain:
                        spent = _time_limit(model) + _time_limit(model, plain=True)
                        yield model, _too_slow(model), spent, None
                    else:
                        again.append(model)
                    continue
                except Exception as e:  # noqa: BLE001
                    pool.release(future, model, died=False)
                    yield model, ThumbnailRender(), 0.0, e
                    continue
                pool.release(future, model, died=False)
                yield model, render, elapsed, None
    finally:
        # A pass stopped by a Pause, a Stop or a Restart closes this
        # generator with the models being drawn still in their workers,
        # one a worker. Nothing can record what they draw now, so they
        # are drawn again in the next pass; they are waited for
        # PAUSE_WAIT_SECONDS at most, still under the clock, and then
        # stopped. The wait used to be each one's time limit: hours for
        # the largest.
        for future in pending:
            future.cancel()
        deadline = time.monotonic() + PAUSE_WAIT_SECONDS
        killed: list[Any] = []
        while True:
            drawing = [future for future in pending if not future.done()]
            if not drawing:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                for model in pool.kill_drawing(pending):
                    logger.info(
                        "model %s (%s) was still being drawn %g seconds after the pass was paused or stopped, "
                        "so its worker was stopped; it is drawn in the next pass",
                        model["id"],
                        model["relative_path"],
                        PAUSE_WAIT_SECONDS,
                    )
                    killed.append(model)
                break
            wait(drawing, timeout=min(_WATCH_SECONDS, left))
            overdue = pool.kill_overdue(pending)
            _say_killed(overdue)
            killed.extend(model for model, _plain in overdue)
        if killed:
            stopped = {model["id"] for model in killed}
            wait([future for future, model in pending.items() if model["id"] in stopped], timeout=_KILLED_EXIT_SECONDS)
            for model in killed:
                _clear_half_written_preview(model, ())
        pool.shutdown()


def _clear_half_written_preview(model: Any, drawing: Any) -> None:
    """Remove what was left of `model`'s preview by a worker that died mid-write,
    or whose pack moved then, the temporary file with it: _write_preview writes
    `_img_/.<stem>.jpg.<random>.partial` and renames it over `<stem>.jpg`, and a
    SIGKILL or a move between the two leaves the temporary file in the library.
    Exactly that pattern, only where a preview may be written at all
    (model_previews.folder_refusal), never in a read-only library - and not while
    another model being drawn (`drawing`) has the same preview, `Dragon.stl`
    beside `Dragon.obj`, whose file it may be."""
    library_root = _library_root(model)
    if library_root is None or _read_only(model):
        return
    model_path = _model_path(model)
    written = Path(previews_folder.previews_of(model_path, _by_name(model))[0])
    img_dir = written.parent
    if model_previews.folder_refusal(img_dir, library_root):
        return
    for other in drawing:
        theirs = Path(previews_folder.previews_of(_model_path(other), _by_name(other))[0])
        if other["id"] != model["id"] and theirs == written:
            return
    prefix = f".{written.name}."
    try:
        entries = list(os.scandir(img_dir))
    except OSError:
        return
    for entry in entries:
        if not (entry.name.startswith(prefix) and entry.name.endswith(".partial")):
            continue
        try:
            if entry.is_file(follow_symlinks=False):
                os.unlink(entry.path)
                logger.info("removed %s, left half-written", entry.path)
        except OSError as exc:
            logger.warning("could not remove %s, left half-written: %s", entry.path, exc)


def _say_killed(models: Sequence[tuple[Any, bool]]) -> None:
    """The parent's line for each render it ran out of time on; the workers
    do not log (rendering/result.py)."""
    for model, plain in models:
        logger.warning(
            "model %s (%s) took longer than %s to draw%s, so its worker was stopped; %s",
            model["id"],
            model["relative_path"],
            _minutes(_time_limit(model, plain=plain)),
            " with simpler shading" if plain else "",
            "recorded as failed" if plain else "drawing it again with simpler shading",
        )


@dataclass(frozen=True)
class SkipBucket:
    """One of the three answers "no thumbnail" can be, with its own
    counts under it. See ThumbnailBackfillResult.skip_buckets."""

    #: The whole title, count included: "Could not generate thumbnails
    #: from 14 files:".
    title: str
    count: int
    #: One sentence per kind of skip, count included, commonest first:
    #: "14 .lys files with no preview available".
    lines: tuple[str, ...]
    #: Whether this bucket is something to act on, as against something
    #: to know. Only the third one is.
    is_a_problem: bool = False
    #: A word or two for the one-line log summary.
    label: str = ""


@dataclass
class ThumbnailBackfillResult:
    processed_models: int = 0
    rendered_count: int = 0
    # SkipReason value -> how many models this run skipped for it. Sums
    # to processed_models - rendered_count.
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    # SkipReason value -> {detail phrase -> count}, and the reason it
    # exists beside the tally above rather than replacing it: a reason
    # says what went wrong, and an admin wants to know what the FILES
    # ARE. "328 not a model" reads as an error report; the same 328 are
    # "325 PNG images and 3 Photoshop documents wearing a .stl
    # extension", which is not an error report at all.
    #
    # Only the reasons in _NAMED_SUBJECT_REASONS are keyed by detail.
    # The rest key "" deliberately: their details carry exception text
    # and byte counts, so keying by them would make this dict as large
    # as the library and useless at the top of it.
    skipped_by_detail: dict[str, dict[str, int]] = field(default_factory=dict)
    # SkipReason value -> {extension -> count}, for every skip: the two
    # reasons whose line names the file type ("14 .lys files with no
    # preview available") are counted by it, whatever their detail says.
    skipped_by_ext: dict[str, dict[str, int]] = field(default_factory=dict)
    # The render limit as the pass ended (config.model_limit), which a
    # TOO_LARGE line names in the memory it stands for, and the share of
    # memory it was set as. 0 when there was none.
    render_limit: int = 0
    render_percent: float = 0.0
    # Models the server could not even open, each logged with its reason
    # (architecture.md, "Library permissions"). They are also counted in
    # the skips above, under the reason the renderer gave.
    access: access_problems.Tally = field(default_factory=access_problems.Tally)
    #: How many models the pass had to draw.
    total: int = 0
    #: Each library with models to draw that is not there or is set aside,
    #: in library_folders.read_refusal's sentence, and whether one went so
    #: while the pass drew.
    away: tuple[str, ...] = ()
    dropped: bool = False

    def stopped(self) -> str:
        """What the pass says of a library that went while it drew, or ""."""
        if not self.dropped:
            return ""
        models = "model" if self.total == 1 else "models"
        return (
            f"Stopped after {self.processed_models:,} of {self.total:,} {models}: {' '.join(self.away)} "
            "What it drew is kept. Start thumbnails draws the rest once the library is back."
        )

    @property
    def skipped_count(self) -> int:
        return sum(self.skipped_by_reason.values())

    def describe_skips(self) -> str:
        """"1,153 not a model, 4 unreadable" - ordered commonest first,
        for the CLI and the WebUI summary. Empty when nothing skipped."""
        labels = {reason.value: reason.label for reason in SkipReason}
        ordered = sorted(self.skipped_by_reason.items(), key=lambda kv: (-kv[1], kv[0]))
        return ", ".join(f"{count} {labels.get(value, value)}" for value, count in ordered)

    def skip_buckets(self) -> tuple[SkipBucket, ...]:
        """The skips split three ways, commonest bucket contents first,
        empty buckets dropped.

        The split is the whole point. A single "339 models produced
        nothing" line puts a PNG someone renamed to .stl in the same
        sentence as a mesh that crashed the renderer, and the reader has
        no way to tell that the first number is a fact about their files
        and the second is a defect. Three questions, three answers:
        *is it a model?*, *can we get a picture out of it?*, and *did
        something break?* - and only the last one is work.
        """
        buckets = []
        by_type = {SkipReason.NO_PREVIEW, SkipReason.UNSUPPORTED_FORMAT}
        for reasons, one, several, label, is_a_problem in _SKIP_BUCKETS:
            counted: list[tuple[int, str, str]] = []
            count = 0
            for reason in sorted(reasons, key=lambda r: r.value):
                found = self.skipped_by_reason.get(reason.value, 0)
                if not found:
                    continue
                count += found
                if reason in by_type and reason.value in self.skipped_by_ext:
                    keyed = self.skipped_by_ext[reason.value]
                elif reason is SkipReason.NOT_A_MODEL:
                    keyed = self.skipped_by_detail.get(reason.value, {})
                else:
                    keyed = {"": found}
                counted.extend(
                    (n, key, _skip_line(reason, key, n, self.render_limit, self.render_percent))
                    for key, n in keyed.items()
                )
            if count:
                buckets.append(
                    SkipBucket(
                        title=one if count == 1 else several.format(n=count),
                        count=count,
                        lines=tuple(line for _n, _key, line in sorted(counted, key=lambda c: (-c[0], c[2]))),
                        is_a_problem=is_a_problem,
                        label=label,
                    )
                )
        return tuple(buckets)


class ThumbnailProgress(Protocol):
    """Optional live-progress callback, same shape as
    planning.dryrun.DryRunProgress - the WebUI's own background job panel
    shows the same scan/discovered-count + per-item log for thumbnail
    backfill as pre-check/run/tidy-up. Each "unit" here is one model, not a
    pack - the naming stays consistent with every other progress protocol
    in this codebase rather than diverging for local semantics.

    `skipped_as` is a human phrase naming why a model produced nothing -
    "not a model (PNG image with a .stl extension)" - and is "" for a model
    that rendered. It is passed rather than looked up because the reason
    exists only in the result travelling back from the worker.

    `size_bytes` is the model's size as the models table records it, and it
    is on BOTH callbacks because the one that needed it was the STARTED
    one. Without the size, a panel that says "Processing Scale.stl..." for
    minutes looks like a render that hangs, and nothing on screen tells
    that from a very large file. The number is already in hand: the models
    table records it, and the list of models to draw carries it.

    It is the file's size and deliberately NOT _stl_equivalent_bytes,
    which weights it by what the format costs to render. That second
    number belongs to the TOO_LARGE decision, where the detail string
    already spells both out; a panel showing 2.4 GB beside a 1.2 GB file
    would be answering a question nobody watching a progress log is
    asking.

    With more than one worker there is no queue position to
    report: `index` is a monotonic counter (of dispatches for
    unit_started, of completions for unit_finished), and `current` names
    ONE of the models in flight rather than the only one. The progress
    bar reads completions, so it still rises monotonically to total.

    `scan_finished` carries the EFFECTIVE worker count, and alone among
    this codebase's progress protocols this one needs to. A per-model line
    may read "rendered in 00:15.975" while a new line appears every four
    seconds, so the reported time looks 4x too large. Both numbers are
    right and they measure different things - that model really did take 16
    s, and four were rendering at once, so one finished every 4 s. Without
    the worker count, the timer would look broken.

    Measured on the reported model (Dr Stronge `Base/Big/Logo_1.stl`,
    118.6 MB, ~2.49M triangles): 10.71 s rendered alone, 14-16 s each
    with four in flight, one completing every 4.25 s. Contention costs
    about 1.4x per model and buys about 2.5x throughput.
    """

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int, workers: int) -> None: ...
    # Optional, and called only when it exists: a backfill that reaches
    # the end of its list asks again, and `count` is how many models were
    # added to the library while it ran. `total` is the new whole, which
    # every later callback carries.
    def more_found(self, count: int, completed: int, total: int) -> None: ...
    # Optional too: how far giving each picture two models shared to the
    # one it shows has gone, before the scan.
    def sorting_shared(self, done: int, total: int) -> None: ...

    #: Another process is drawing, and the pass waits for it: who, as a
    #: sentence begins. Optional, as more_found is.
    def waiting_for(self, holder: str) -> None: ...
    # Optional too: the pass's time left by the size left of each type,
    # and the models drawn far past their size
    # (execution/drawing_pace.py). Handed over once, before the first
    # model; fed and read on the pass's own thread, as every callback here
    # is called.
    def paced_by(self, drawing: DrawingPace) -> None: ...
    # Optional too: called about twice a second while models are drawn
    # and none finishes, so the time left can be worked out again as time
    # passes, and a model far past its size named.
    def tick(self) -> None: ...
    def unit_started(self, index: int, total: int, name: str, size_bytes: int) -> None: ...
    def unit_finished(
        self,
        index: int,
        total: int,
        name: str,
        size_bytes: int,
        elapsed_seconds: float,
        rendered: bool,
        skipped_as: str,
    ) -> None: ...


def _render_in_turn(
    config: Config,
    on_progress: ThumbnailProgress | None,
    models: Sequence[Any],
    *,
    workers: int,
    total: int,
    first_index: int = 0,
    locate: Locate = _as_listed,
    stopping: Stopping = _never,
    handed: Callable[[Any], None] = _ignore,
    tick: Callable[[], None] = _ignore,
) -> Iterator[Rendered]:
    """Every model of a round in its turn, as one stream - so the
    parent's recording loop stays a single loop and every model, drawn
    or refused, is counted, logged and stored the same way.

    In the order the list gives (library_db._DRAWING_ORDER), large models
    included. Drawn in turn, in database order, a simulated pass of a
    large library took as long as with the large models last, 208
    minutes, with each large model twice as long beside the others, as
    one measured.

    In the parent only for a hand-built Config, a test's: an
    installation's renders all go to workers, a round of one model or an
    installation of one worker to a pool of one, so every render is under
    the clock and an OOM kill costs that model, not the server.

    `first_index` is where this round's models start counting: past zero
    for the models added while an earlier round ran, so the panel's count
    goes on from where it was. `locate` says where each model is as it is
    reached. A round with nothing to draw starts no worker. `handed` and
    `tick` are for the time left.
    """
    if not models:
        return
    if config.thumbnail_workers <= 1 and not config.render_in_workers:
        yield from _render_serially(
            config, models, on_progress, total=total, first_index=first_index, locate=locate, handed=handed
        )
    else:
        yield from _render_in_parallel(
            config,
            models,
            on_progress,
            workers,
            total=total,
            first_index=first_index,
            locate=locate,
            stopping=stopping,
            handed=handed,
            tick=tick,
        )


def count_missing_thumbnails(config: Config) -> int:
    """How many models a backfill would attempt right now.

    Here rather than in the caller because the answer depends on which
    extensions this module can actually render, and a second copy of
    that set is how the number and the work would come to disagree.
    """
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        return library_db.count_models_missing_thumbnails(conn, tuple(_RENDERERS.keys()), drawing=DRAWING_VERSION)
    finally:
        conn.close()


@dataclass(frozen=True)
class ThumbnailDebt:
    """What the library still owes in thumbnails, for the import's
    thumbnail stage."""

    #: Renderable models with no thumbnail and no recorded failure:
    #: never attempted, or not since they last changed.
    owed: int
    #: Renderable models with no thumbnail because an attempt failed, for
    #: a reason recorded in thumbnail_failures. Attempted again by every
    #: backfill, but not owed: nothing new will come of it by itself.
    failed: int
    #: Models with their thumbnail that owe the full-size preview, left out
    #: while their library was read-only (schema 41). Counted for one
    #: library only; 0 for the whole collection.
    previews_owed: int = 0


def thumbnail_debt(conn, folder_id: int | None = None) -> ThumbnailDebt:
    """ThumbnailDebt for the library `conn` holds - all of it, or the one
    library `folder_id` names. Takes the caller's connection rather than
    opening one, because its caller is a page that already has one; here,
    like count_missing_thumbnails, because which extensions are
    renderable is this module's to say."""
    owed, failed = library_db.thumbnail_debt(conn, tuple(_RENDERERS.keys()), folder_id)
    previews = 0 if folder_id is None else library_db.count_previews_owed(conn, folder_id)
    return ThumbnailDebt(owed=owed, failed=failed, previews_owed=previews)


@background_priority()
def generate_missing_thumbnails(
    config: Config,
    on_progress: ThumbnailProgress | None = None,
    *,
    cancel: threading.Event | None = None,
    folder_id: int | None = None,
    attempted: ModelIds | None = None,
    from_terminal: bool = False,
) -> ThumbnailBackfillResult:
    """Finds every model in the whole library with no thumbnail yet and
    renders it. Entirely decoupled from any specific run or accept -
    safe to call any time, with nothing missing this simply does nothing.

    **While no other process does** (execution/drawing_turn.py). With
    another one drawing, the terminal's pass raises DrawnElsewhere, and
    the server's waits for it, then draws what it left.

    Rendering is spread across config.thumbnail_workers processes, but
    ONLY THIS FUNCTION TOUCHES THE DATABASE: workers return PNG bytes and
    the parent records each one as it arrives. That is what keeps the
    interrupt/resume guarantee in the module docstring exactly as it was
    - a killed backfill has committed everything it finished, and
    re-running renders only what is still missing.

    `cancel` turns that guarantee into a button. It needs no new
    machinery precisely because of the paragraph above: stopping is just
    declining to render the next model, and the next backfill picks up
    exactly where this one left off - the same thing that already
    happened when the process was killed, minus the killing.

    **Models added while it runs are rendered by it too**: when its list
    runs out it asks again, for models still missing that this pass has
    not attempted, until the answer is none. That is what lets a finished
    run, or an import, hand its new models to a backfill that is already
    going and say truthfully that it will reach them.

    **A model is rendered from where it is now**: its row is read again
    as it is handed to a renderer, so a pack the pack page renames or
    reverts, or a recategorize or a merge moves, while the pass runs is
    rendered at its new folder. A model whose row has gone meanwhile is
    passed over, with nothing recorded. One whose file is not there at
    all - moved after it was handed over, between the folder and its row
    - is left for the next round once, and only a second absence in the
    same pass is recorded as its failure.

    **One library, or every one**: `folder_id` renders that library's
    models alone - the WebUI's backfill renders one library at a time, in
    the order their thumbnails were started - and None every library's,
    as the command line does. `attempted` carries what earlier passes of
    the same job attempted, so a model that failed in one is not asked
    for again in the next.

    **A library that goes while it draws is asked about**, as Check them
    does. A share that drops leaves its files absent or refused, so after
    such a model the pass asks for its library
    (library_folders.read_refusal), and one set aside is seen as each
    model is handed out. Of a library that went, nothing is recorded for
    the models in hand or the rest: its one pass ends there, and a pass
    of every library goes on with the others.
    """
    with drawing_turn.turn(
        config,
        drawing_turn.TERMINAL if from_terminal else drawing_turn.SERVER,
        wait=not from_terminal,
        cancel=cancel,
        on_wait=getattr(on_progress, "waiting_for", None),
    ) as ours:
        if not ours:
            return ThumbnailBackfillResult()  # stopped while it waited
        return _draw_missing_thumbnails(config, on_progress, cancel=cancel, folder_id=folder_id, attempted=attempted)


def _draw_missing_thumbnails(
    config: Config,
    on_progress: ThumbnailProgress | None,
    *,
    cancel: threading.Event | None,
    folder_id: int | None,
    attempted: ModelIds | None,
) -> ThumbnailBackfillResult:
    conn = library_db.connect(config.database_path)
    processed = 0
    total = 0
    dropped = False
    # Each library that is not there or is set aside, by its id, and the
    # sentence that says so.
    away: dict[int, str] = {}
    rendered_count = 0
    # The models handed out this pass and not yet recorded, each marked
    # as being drawn (library_db.mark_thumbnail_attempt).
    marked: set[int] = set()
    # When each of them was handed to a worker.
    handed_at: dict[int, float] = {}
    corrupted = 0
    skipped_by_reason: dict[str, int] = {}
    skipped_by_detail: dict[str, dict[str, int]] = {}
    skipped_by_ext: dict[str, dict[str, int]] = {}
    access = access_problems.Tally()
    try:
        library_db.initialize_schema(conn)
        # The render limit saved on the Settings page, read now rather
        # than when the server started - so a change there applies to the
        # next backfill, with no restart (omnichest3d/settings.py).
        config = settings.apply(config, conn)
        # Every pack given its library, which its previews are checked
        # against.
        library_folders.sync(conn, config)
        renderable = tuple(_RENDERERS.keys())
        # What an earlier pass of the same job tried is not tried again:
        # a model that failed there would otherwise be asked for in every
        # pass, for ever.
        attempted = ModelIds() if attempted is None else attempted
        missing = [
            model
            for model in _to_render(conn, config, renderable, folder_id, on_progress=on_progress, cancel=cancel)
            if model["id"] not in attempted
        ]
        # What the list above leaves out, for the pass to say.
        for library in library_folders.to_render(conn):
            if library.unavailable_since is None or folder_id not in (None, library.id):
                continue
            debt = thumbnail_debt(conn, library.id)
            if debt.owed or debt.failed:
                away[library.id] = library_folders.read_refusal(conn, library) or f"“{library.label}” was not there."

        if on_progress is not None:
            on_progress.scan_started()
        total = len(missing)
        # Every model in its turn, in the list's order: see
        # _render_in_turn.
        models = missing
        del missing
        # The time left by the size left of each type, for a panel that
        # asks for it: the library's stored rates are read once, for a
        # type the pass has not drawn yet.
        paced_by = getattr(on_progress, "paced_by", None)
        drawing = None if paced_by is None else DrawingPace(draw_estimate.rates(conn))
        if paced_by is not None:
            paced_by(drawing)
        tick = getattr(on_progress, "tick", None) or _ignore

        def counted(model: Any) -> bool:
            """Whether `model` is in the time left: drawn, so not over the
            render limit, which adds nothing."""
            return drawing is not None and not _over_the_limit(config, model)

        # Decided once, here, and then REPORTED rather than re-derived:
        # the panel has to be able to say how many are in flight, and a
        # second copy of this condition is how the two would disagree.
        workers = max(1, config.thumbnail_workers)
        if on_progress is not None:
            on_progress.scan_finished(total, _effective_workers(workers, models))

        # The list above is the library as it was when the pass began, and
        # a backfill at the target library runs for days - so a pack a run
        # files, or an import adopts, while it renders would otherwise
        # wait for somebody to press the button again, after both of those
        # were told this pass would reach it. So the pass asks again when
        # its list runs out, for models still missing that it has NOT
        # attempted, and goes on until that question finds nothing.
        #
        # "Attempted" is this job's own memory - this pass's, and the
        # earlier passes' over other libraries - never thumbnail_failures:
        # a recorded failure must not keep a model from a LATER pass
        # (library_db.record_thumbnail_failure says why), and a failure
        # stamped by the clock would loop on a clock stepped backwards.
        # Without it, a model that fails would be asked for again in every
        # round, for ever. The models whose file was not there, left for
        # the next round once. A second absence is recorded - a file
        # deleted on the share is not asked for in every round for ever.
        missed_once = ModelIds()
        missed = 0
        # The models drawn whose folder went before their preview was
        # written, which the next round writes. Once too.
        went_once = ModelIds()

        def went_away(model: Any) -> bool:
            """Whether the library of `model` is not there anymore, or was
            set aside: asked of the share, once."""
            nonlocal dropped
            library_id = model["library_id"]
            if library_id in away:
                return True
            library = library_folders.folder(conn, library_id) if library_id is not None else None
            refusal = library_folders.read_refusal(conn, library) if library is not None else None
            if refusal is None:
                return False
            logger.warning("the thumbnail backfill stopped drawing a library: %s", refusal)
            away[library_id] = refusal
            dropped = True
            return True

        def lost(model: Any, render: ThumbnailRender | None) -> bool:
            """Whether `model` got no picture because its library went."""
            if render is not None and render.image is not None:
                return False
            if model["library_id"] in away:
                return True
            return render is not None and _out_of_reach(model, render) and went_away(model)

        def locate(model: Any) -> Any | None:
            if model["library_id"] in away:
                return None
            located = library_db.model_to_render(conn, model["id"])
            if located is not None and located["library_set_aside"] and went_away(located):
                return None
            # Drawn since the list was made, from its page or by another
            # pass: nothing is left to draw.
            owes = config.save_full_size_previews and located is not None and located["preview_owed"]
            if located is not None and located["has_thumbnail"] and not owes:
                return None
            # Its preview named as it is first drawn: by its whole name
            # beside another model of its stem.
            if located is not None:
                located = library_db.name_first_preview(conn, located, renderable)
            # Marked as it is handed out, so a server that stops while it
            # is drawn leaves that said; once a pass, not again for its
            # plain draw or a later round.
            if located is not None and located["id"] not in marked:
                library_db.mark_thumbnail_attempt(conn, located["id"], drawing=DRAWING_VERSION)
                marked.add(located["id"])
            return located

        def handed(model: Any) -> None:
            handed_at[model["id"]] = time.monotonic()
            if drawing is not None:
                drawing.started(model)

        def rounds() -> Iterator[Rendered]:
            nonlocal total, models
            first_index = 0
            while True:
                over = sum(1 for model in models if _over_the_limit(config, model))
                if drawing is not None:
                    drawing.found(model for model in models if counted(model))
                if over:
                    logger.info(
                        "thumbnail backfill: %d model(s) over this installation's render limit - given "
                        "the picture the file carries where there is one, refused otherwise, each in its turn",
                        over,
                    )
                # `yield from`, so closing this generator - a cancel -
                # closes the round's too, and with it its process pool.
                yield from _render_in_turn(
                    config,
                    on_progress,
                    models,
                    workers=_effective_workers(workers, models),
                    total=total,
                    first_index=first_index,
                    locate=locate,
                    stopping=lambda: is_cancelled(cancel),
                    handed=handed,
                    tick=tick,
                )
                # Every model yielded has been recorded, and marked
                # attempted, by the time the loop below asks for the next
                # one, so the question sees this round's thumbnails and
                # failures.
                first_index = processed
                models = []
                if is_cancelled(cancel):
                    return
                more = [
                    model
                    for model in _to_render(conn, config, renderable, folder_id, on_progress=on_progress, cancel=cancel)
                    if model["id"] not in attempted
                ]
                if not more:
                    return
                # A library that came back meanwhile is in the list again.
                for library_id in {model["library_id"] for model in more}:
                    away.pop(library_id, None)
                # The models left for this round because their file was not there, or their
                # folder went, are in the total already; the rest were added to the library
                # meanwhile.
                added = sum(1 for model in more if model["id"] not in missed_once and model["id"] not in went_once)
                total += added
                if added:
                    logger.info(
                        "thumbnail backfill: %d model(s) were added while it ran; rendering them too",
                        added,
                    )
                    more_found = getattr(on_progress, "more_found", None)
                    if more_found is not None:
                        more_found(added, first_index, total)
                models = more
                del more

        rendering = rounds()

        def say_stopped() -> None:
            logger.info("thumbnail backfill stopped on request after %d of %d model(s)", processed, total)

        def stopped() -> bool:
            """Whether a Pause was pressed: asked after every model, the
            ones passed over too, so a long run of them still stops."""
            if not is_cancelled(cancel):
                return False
            # .close() rather than a bare break: see the call below.
            rendering.close()
            say_stopped()
            return True

        for model, render, elapsed, error in rendering:
            if lost(model, render):
                # Nothing is recorded of it: it was not looked at.
                if counted(model):
                    drawing.finished(model, drawn=False)
                if folder_id is not None:
                    # Nothing else is in the pass: as a Pause ends it.
                    rendering.close()
                    break
                if stopped():
                    break
                continue
            if render is None:
                # Its row went while it waited, or it was drawn meanwhile:
                # nothing to render, nothing to record, and no longer one
                # of the models to count.
                total -= 1
                if counted(model):
                    drawing.finished(model, drawn=False)
                if stopped():
                    break
                continue
            if error is None and _not_there_yet(model, render, missed_once):
                # Still counted in the total: the next round asks for it,
                # where its row says it is then.
                missed_once.add(model["id"])
                missed += 1
                if counted(model):
                    drawing.finished(model, drawn=False)  # the next round counts it again
                logger.debug(
                    "model %s (%s) was not at %s; asked for again in the next round",
                    model["id"], model["relative_path"], _model_path(model),
                )
                if stopped():
                    break
                continue
            if (
                error is None
                and render.folder_went
                and model["id"] not in went_once
                and library_db.model_to_render(conn, model["id"]) is not None
            ):
                # It has its thumbnail, and is done with once the next
                # round has written its preview: still in the total.
                went_once.add(model["id"])
                library_db.record_thumbnail(
                    conn,
                    model["id"],
                    render.image,
                    preview_owed=True,
                    check=render.verdict,
                    draw_seconds=render.draw_seconds,
                )
                marked.discard(model["id"])
                _record_colours(conn, model, render)
                logger.info("model %s (%s): %s; asked for again", model["id"], model["relative_path"], render.note)
                if counted(model):
                    drawing.finished(model, drawn=False)  # the next round counts it again
                if stopped():
                    break
                continue
            attempted.add(model["id"])
            marked.discard(model["id"])
            since = handed_at.pop(model["id"], 0.0)
            name = model["relative_path"]
            if error is not None:
                # logger.exception needs an active except block; this
                # runs after the generator already caught it, so the
                # traceback is passed explicitly. Same guarantee as
                # before: logged and skipped, never fatal to the batch -
                # and a worker-side failure arrives here identically,
                # because a process pool re-raises it through the future.
                logger.error(
                    "thumbnail generation failed for model %s (%s)",
                    model["id"],
                    name,
                    exc_info=error,
                )
                render = ThumbnailRender(
                    reason=SkipReason.RENDER_ERROR,
                    detail=describe_exception(error),
                    # Memory that ran short is the machine's, not the file's.
                    stands=not isinstance(error, MemoryError),
                )

            rendered = render.image is not None
            if rendered:
                library_db.record_thumbnail(
                    conn,
                    model["id"],
                    render.image,
                    preview_owed=render.preview_owed,
                    preview_written=render.preview_written,
                    check=render.verdict,
                    draw_seconds=render.draw_seconds,
                )
                rendered_count += 1
                if model["preview_owed"]:
                    # One its pack's move cut short came along with it.
                    _clear_half_written_preview(model, ())
                if render.note:
                    # Rare, and worth seeing once: a model that rendered
                    # only because something was dropped out of it.
                    logger.info("model %s (%s): %s", model["id"], name, render.note)
            else:
                reason = render.reason or SkipReason.RENDER_ERROR
                refused = _access_problem(model, reason, access)
                if refused is not None:
                    render = ThumbnailRender(reason=reason, detail=refused)
                # A share that refused the file is not the file's bytes:
                # that failure never stands. Memory that ran out is not by
                # itself either; a kill for it is counted with the
                # server's own stops, the second of which stands.
                interrupted = refused is None and render.interrupted
                if interrupted and drawing_turn.read_since(since):
                    # Nor is one while Check them read beside it, which may
                    # be what took the memory.
                    interrupted = False
                    render = replace(render, detail=f"{render.detail}, while Check them was reading beside it")
                library_db.record_thumbnail_failure(
                    conn,
                    model["id"],
                    reason.value,
                    render.detail,
                    check=render.verdict,
                    drawing=DRAWING_VERSION if refused is None and (render.stands or interrupted) else None,
                    interrupted=interrupted,
                )
                skipped_by_reason[reason.value] = skipped_by_reason.get(reason.value, 0) + 1
                # "" for a reason whose detail is a sentence rather than
                # a category - see _NAMED_SUBJECT_REASONS.
                subject = render.detail if reason in _NAMED_SUBJECT_REASONS else ""
                by_detail = skipped_by_detail.setdefault(reason.value, {})
                by_detail[subject] = by_detail.get(subject, 0) + 1
                by_ext = skipped_by_ext.setdefault(reason.value, {})
                ext = f".{model['ext'].lower()}"
                by_ext[ext] = by_ext.get(ext, 0) + 1
                if refused is None:  # already logged, with its reason
                    _log_skip(model["id"], name, reason, render.describe())
            _record_colours(conn, model, render)
            if render.verdict is not None and render.verdict.corrupted:
                corrupted += 1
                logger.info("model %s (%s): corrupted, %s", model["id"], name, render.verdict.describe())
            processed += 1
            if counted(model):
                drawing.finished(model, drawn=True)

            if on_progress is not None:
                on_progress.unit_finished(
                    processed - 1,
                    total,
                    name,
                    model["size_bytes"],
                    elapsed,
                    rendered,
                    "" if rendered else render.describe(),
                )

            # AFTER the model is recorded, not before it (cancellation.py
            # explains the two shapes). A render is ~0.8 s and can be 90,
            # and by this line it is finished and committed - checking at
            # the top of the loop would throw away the one item a cancel
            # is most likely to be sitting behind.
            #
            # .close() rather than a bare break: `rendering` is a local,
            # so a break alone leaves the generator - and the process pool
            # inside it - alive until this frame is destroyed, which is
            # after the connection below is already closed. Closing it
            # here runs its finally now, while there is still a job to
            # attribute the wait to.
            if stopped():
                break
        else:
            # The render loop saw the Pause first, with every worker
            # drawing, and ended the stream itself.
            if is_cancelled(cancel):
                say_stopped()
        # The previews this tool drew of models now found corrupted - by
        # this pass, by Check them, by the 3D view - go from the share.
        model_previews.remove_corrupted_previews(conn, folder_id, "the thumbnail backfill")
    finally:
        # Handed out and not recorded - a Pause, a Stop, a Restart, a
        # model not where the list said: drawn in the next pass as if
        # never begun. Only a server that stops with no say leaves its
        # mark.
        try:
            library_db.unmark_thumbnail_attempts(conn, marked)
        except sqlite3.Error:
            logger.exception("thumbnail backfill: could not clear the marks of %d model(s) not drawn", len(marked))
        conn.close()

    if missed:
        logger.info(
            "thumbnail backfill: %d model(s) were not where the list said when reached, moved meanwhile, "
            "and were asked for again",
            missed,
        )
    result = ThumbnailBackfillResult(
        processed_models=processed,
        rendered_count=rendered_count,
        skipped_by_reason=skipped_by_reason,
        skipped_by_detail=skipped_by_detail,
        skipped_by_ext=skipped_by_ext,
        render_limit=config.model_limit(),
        render_percent=config.render_memory_percent,
        access=access,
        total=total,
        away=tuple(away.values()),
        dropped=dropped and bool(away),
    )
    if result.dropped:
        logger.warning("thumbnail backfill: %s", result.stopped())
    access.log_summary("the thumbnail backfill")
    if corrupted:
        logger.info(
            "thumbnail backfill: %d of %d model(s) are corrupted - damaged, cut short, empty or holding no model",
            corrupted,
            processed,
        )
    if result.skipped_count:
        # The same three-way split the panel shows, on one line, so the
        # Logs page tells the same story the panel did after the panel
        # is gone. "skipped 339 of 375: 328 not a model" was the line
        # that got read as an error report.
        logger.info(
            "thumbnail backfill: %d of %d models produced no thumbnail (%s)",
            result.skipped_count,
            processed,
            "; ".join(
                f"{bucket.count} {bucket.label}"
                for bucket in result.skip_buckets()
            ),
        )
    return result


def _to_render(
    conn,
    config: Config,
    renderable: tuple[str, ...],
    folder_id: int | None = None,
    *,
    on_progress: ThumbnailProgress | None = None,
    cancel: threading.Event | None = None,
) -> list[Any]:
    """What a round of the backfill renders: every model with no
    thumbnail, and - while previews are on - every model owing its
    full-size preview in a library that is writable now (schema 41); of
    one library when `folder_id` names it. Each library is looked at
    first, so "writable now" and each model's `library_read_only` are
    this moment's answer, not the last pass's.

    While previews are on, a picture two drawn models still share is
    given to the one it shows first, and the others owe their own
    (execution/shared_previews.py), so this round draws them. Said to
    `on_progress` when it has `sorting_shared`."""
    library_folders.look_at_every_library(conn)
    if config.save_full_size_previews:
        said = getattr(on_progress, "sorting_shared", None)
        shared_previews.sort_out(conn, folder_id, on_progress=said, cancel=cancel)
    models = library_db.list_models_missing_thumbnails(conn, renderable, folder_id, drawing=DRAWING_VERSION)
    if config.save_full_size_previews:
        owed = library_db.list_models_owing_previews(conn, renderable, folder_id)
        if owed:
            logger.info("thumbnail backfill: %d model(s) owe their full-size preview, now writable", len(owed))
            # One model can be in both after thumbnails.db is deleted: it
            # is rendered once, and that render settles both. Joined in
            # the order each list has.
            models = sorted(
                {model["id"]: model for model in [*models, *owed]}.values(), key=library_db.drawing_order
            )
    return models


def _out_of_reach(model: Any, render: ThumbnailRender) -> bool:
    """Whether a model that produced nothing has a file that cannot be
    opened now: gone, or refused, as every file of a share that dropped
    is. One open, only for a model that already failed."""
    if (render.reason or SkipReason.RENDER_ERROR) not in (SkipReason.UNREADABLE, SkipReason.RENDER_ERROR):
        return False
    return access_problems.open_error(_model_path(model)) is not None


def _not_there_yet(model: Any, render: ThumbnailRender, missed_once: ModelIds) -> bool:
    """Whether a model that produced nothing did so because its file is not
    there at all - its pack moved after it was handed to the renderer, the
    folder first and the row after - and is to be asked for again in the
    next round. Once a pass: a model in `missed_once` is recorded like any
    other. One open, only for a model that already failed."""
    if render.image is not None or model["id"] in missed_once:
        return False
    if (render.reason or SkipReason.RENDER_ERROR) not in (SkipReason.UNREADABLE, SkipReason.RENDER_ERROR):
        return False
    exc = access_problems.open_error(_model_path(model))
    return exc is not None and access_problems.is_absent(exc)


def _access_problem(model: Any, reason: SkipReason, tally: access_problems.Tally) -> str | None:
    """For a model that produced nothing because it could not be read -
    or because the worker raised - whether the server can open the file
    at all. If not, the failure is logged once, with the reason in words
    (architecture.md, "Library permissions"), and that reason is returned
    to stand in for the renderer's exception text.

    One open, and one for each picture beside a `.duf`, which is what is
    read of it - only for a model that already failed: the pass itself
    never probes a file it is about to render anyway.
    """
    if reason not in (SkipReason.UNREADABLE, SkipReason.RENDER_ERROR):
        return None
    path = _model_path(model)
    for file in (path, *daz_pictures.beside(path)):
        exc = access_problems.open_error(file)
        if exc is not None:
            refused = tally.add(file, exc, doing="read")
            return refused if file == path else f"the picture beside it: {refused}"
    return None


def _log_skip(model_id: int, name: str, reason: SkipReason, described: str) -> None:
    """A skip is either a fact about the file or a defect to look at, and
    the two need different volumes - see _BENIGN_REASONS. Both go through
    the PARENT's logger, which is the only one with handlers attached."""
    level = logging.DEBUG if reason in _BENIGN_REASONS else logging.WARNING
    logger.log(level, "no thumbnail for model %s (%s): %s", model_id, name, described)
