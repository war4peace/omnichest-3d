"""Pictures two models shared, given to the one they show.

In an old version a model's full-size preview was `_img_/<stem>.jpg`
whatever else its folder held, so `head.obj` beside `head.stl` had one
picture between them: the one drawn first wrote it, and the other kept it
(keep_existing). The other model's large picture, its hover and the cover
it would make were the first one's drawing, such as an upright head shown
lying on its back. One library held 18,045 such pictures, of 36,583
models, in 1,031 packs.

A model first drawn beside another of its stem has a picture of its own,
named by its whole name (`models.preview_by_name`, schema 72;
previews_folder). What was drawn before is sorted out here, by the
thumbnail backfill before it draws (thumbnailing._to_render): each
picture that two or more drawn models still share is compared with each
one's thumbnail - the same drawing at 256 px - and **the model it shows
keeps it**. **Every other is named by its whole name and owes its
preview** (`preview_owed`), which the same pass draws; its thumbnail
stays. Measured on all 18,045, read-only: every picture matched one of
its models, under 6 of 255 per pixel on average, and the next one scored
3 or more apart in 15,432; where closer the two drawings are the same, an
OBJ and the Blender file it came from, and either is right.

A picture that is not there, is a link, is the author's (the archive
brought it), or matches none of them is kept by none: each is drawn again
for its own. One that cannot be read now - the share refusing it - is
left for the next pass, and so is a library that is not there. No file is
deleted. A model found corrupted keeps no preview: it is given the
picture when the picture is its drawing, which remove_corrupted_previews
then takes away, and is never sent to be drawn again.

**A thumbnail shrunk from this very picture is not evidence**
(`from_picture`). A restore's shrink once gave two models of one stem the
thumbnail of `_img_/<stem>.jpg`, the drawing of one: the two match the
picture alike, to the last digit, and the first by path kept it, often
the wrong one. So a drawn thumbnail that matches keeps the picture before
any shrunk one, and when only shrunk ones match, alike, none keeps it.
Every shrunk one that matches and does not keep it has its thumbnail let
go as well, and is drawn again whole.
"""

from __future__ import annotations

import io
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from omnichest3d import access_problems, library_db, previews_folder
from omnichest3d.cancellation import is_cancelled
from omnichest3d.constants import THUMBNAIL_SIZE_PX
from omnichest3d.execution.model_previews import folder_refusal
from omnichest3d.rendering.encode import flattened

logger = logging.getLogger(__name__)

#: Above this - the mean difference per pixel and channel, of 255,
#: between the picture brought to 256 px and a thumbnail - the picture is
#: not that model's drawing. The 18,045 pictures matched under 6, and
#: another model's drawing of the same mesh scores tens.
MATCH = 10.0

#: Pictures read at once: each is an open and a read over the share, which
#: wait, and a decode. Eight at once read 18,045 in two minutes.
READERS = 8

#: Pictures judged, and their models' rows written, at a time.
_BATCH = 64

#: (done, total): how many shared pictures have been looked at.
SortingProgress = Callable[[int, int], None]


@dataclass(frozen=True)
class _Member:
    model_id: int
    relative_path: str
    owed: bool
    corrupted: bool


@dataclass(frozen=True)
class _Shared:
    library_root: Path
    pack_dir: Path
    stem: str  # the picture's path in the pack without its suffix, `<folder>/_img_/<stem>`
    originals: frozenset[str]
    members: tuple[_Member, ...]


@dataclass(frozen=True)
class Sorting:
    """What a sorting found: `pictures` shared pictures looked at, `kept`
    given to the model they show, `redrawn` models named by their whole
    name to be drawn again, `left` pictures left for the next pass."""

    pictures: int = 0
    kept: int = 0
    redrawn: int = 0
    left: int = 0


def sort_out(
    conn: sqlite3.Connection,
    folder_id: int | None,
    *,
    on_progress: SortingProgress | None = None,
    cancel: threading.Event | None = None,
) -> Sorting:
    """Every picture two or more drawn models of one library - every
    library's for None - still share, given to the model it shows, and
    the rest named by their whole name and owing their preview."""
    shared = _shared(conn, folder_id)
    if not shared:
        return Sorting()
    total = len(shared)
    kept = redrawn = left = done = 0
    with ThreadPoolExecutor(READERS) as pool:
        for start in range(0, total, _BATCH):
            if is_cancelled(cancel):
                break
            batch = shared[start : start + _BATCH]
            thumbnails = [_thumbnails(conn, picture) for picture in batch]
            verdicts = list(pool.map(_owner, batch, thumbnails))
            with conn:
                for picture, verdict in zip(batch, verdicts, strict=True):
                    if isinstance(verdict, _Left):
                        left += 1
                        continue
                    owner, copies = verdict
                    kept += owner is not None
                    for member in picture.members:
                        if member.model_id == owner:
                            continue
                        if member.model_id in copies and not member.corrupted:
                            # Its thumbnail is a copy of another model's picture: drawn again whole.
                            conn.execute("DELETE FROM images.thumbnails WHERE model_id = ?", (member.model_id,))
                            conn.execute(
                                "UPDATE models SET preview_by_name = 1, preview_owed = 0 WHERE id = ?",
                                (member.model_id,),
                            )
                            redrawn += 1
                            continue
                        conn.execute(
                            "UPDATE models SET preview_by_name = 1, preview_owed = ? WHERE id = ?",
                            (int(member.owed or not member.corrupted), member.model_id),
                        )
                        redrawn += not member.corrupted
            done += len(batch)
            if on_progress is not None:
                on_progress(done, total)
    sorting = Sorting(pictures=done, kept=kept, redrawn=redrawn, left=left)
    logger.info(
        "shared pictures: %d looked at, %d given to the model they show, %d model(s) to draw again for "
        "their own, %d left for the next pass",
        sorting.pictures,
        sorting.kept,
        sorting.redrawn,
        sorting.left,
    )
    return sorting


class _Left:
    """A picture that could not be read now: nothing is decided."""


LEFT = _Left()


def _owner(
    picture: _Shared, thumbnails: dict[int, tuple[bytes, bool]]
) -> tuple[int | None, frozenset[int]] | _Left:
    """The model the picture shows, None when it shows none of them - not
    there, a link, the author's, or unlike every one - with the members
    whose thumbnails were shrunk from it and are not that model's; or
    LEFT when it could not be read now.

    A drawn thumbnail that matches is evidence, and the one that matches
    best keeps the picture, first by path when alike, as before; every
    shrunk one that matches is then a copy of it. With none drawn, the
    shrunk one that matches best keeps it, unless others match it alike:
    those were shrunk from this one file, which is the picture's the path
    cannot say, and none keeps it."""
    found = _picture_of(picture)
    if found is None:
        return None, frozenset()
    if not isinstance(found, Image.Image):
        return found
    scored: list[tuple[float, bool, int]] = []
    for member in picture.members:
        thumbnail = thumbnails.get(member.model_id)
        if thumbnail is None or member.owed:
            continue  # never wrote one: its picture cannot be this
        data, from_picture = thumbnail
        score = _difference(found, data)
        if score < MATCH:
            scored.append((score, from_picture, member.model_id))
    drawn = [(score, model_id) for score, from_picture, model_id in scored if not from_picture]
    shrunk = [(score, model_id) for score, from_picture, model_id in scored if from_picture]
    if drawn:
        return min(drawn, key=lambda each: each[0])[1], frozenset(model_id for _score, model_id in shrunk)
    if not shrunk:
        return None, frozenset()
    best = min(score for score, _model in shrunk)
    alike = [model_id for score, model_id in shrunk if score == best]
    if len(alike) > 1:
        return None, frozenset(alike)
    return alike[0], frozenset()


def _picture_of(picture: _Shared) -> Image.Image | _Left | None:
    for suffix in (".jpg", ".png"):
        relative = picture.stem + suffix
        if relative in picture.originals:
            return None  # the author's, never this tool's drawing of either
        path = picture.pack_dir / relative
        try:
            if os.lstat(path).st_mode & 0o170000 != 0o100000:
                return None  # a link or no file: the drawing writes over it
            if folder_refusal(path.parent, picture.library_root):
                return None  # in a folder that is a link, so another pack's
            with Image.open(path) as image:
                return flattened(image.convert("RGBA")).resize(
                    (THUMBNAIL_SIZE_PX, THUMBNAIL_SIZE_PX), Image.LANCZOS
                )
        except OSError as exc:
            if access_problems.is_absent(exc):
                continue
            # PIL says a file it cannot make out with an OSError of no
            # errno: that is no drawing of either, where the share
            # refusing it says nothing about it.
            return None if exc.errno is None else LEFT
        except Exception as exc:  # noqa: BLE001 - one picture must not stop the backfill
            # A picture too large (DecompressionBombError), a PNG text
            # chunk too long (ValueError): no drawing of either, which
            # ended every backfill of its library.
            logger.warning("could not read %s as a picture: %s: %s", path, type(exc).__name__, exc)
            return None
    return None


def _difference(picture: Image.Image, thumbnail: bytes) -> float:
    with Image.open(io.BytesIO(thumbnail)) as image:
        small = flattened(image.convert("RGBA"))
    if small.size != picture.size:
        small = small.resize(picture.size, Image.LANCZOS)
    return sum(ImageStat.Stat(ImageChops.difference(picture, small)).mean) / 3


def _thumbnails(conn: sqlite3.Connection, picture: _Shared) -> dict[int, tuple[bytes, bool]]:
    """Each member's thumbnail, and whether it was shrunk from a picture."""
    ids = [member.model_id for member in picture.members]
    marks = ",".join("?" * len(ids))
    return {
        row[0]: (row[1], bool(row[2]))
        for row in conn.execute(
            f"SELECT model_id, thumbnail_data, from_picture FROM images.thumbnails WHERE model_id IN ({marks})", ids
        )
    }


#: The models of a library, or of every library for None, that share a
#: picture. Whether a model is drawn is asked of idx_thumbnails_present,
#: never of `thumbnails` itself, whose pages hold the pictures' bytes:
#: probed by rowid for every model, two libraries' 687,087 read about
#: 1.9 GB of `thumbnails.db`, 28 s from a cold cache, to return no row,
#: before every round of every backfill pass. The index answers it in
#: 0.3 GB, as it does for list_models_missing_thumbnails.
_SHARED_SQL = """
    WITH drawn AS MATERIALIZED (
        SELECT m.id, m.pack_id, m.relative_path, m.preview_owed,
               substr(m.relative_path, 1, length(m.relative_path) - length(m.ext) - 1) AS stem
        FROM models m
        JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id
        JOIN packs p ON p.id = m.pack_id
        JOIN library_folders f ON f.id = p.folder_id
        WHERE m.preview_by_name = 0 AND m.ext <> '' AND p.missing_since IS NULL
          AND f.unavailable_since IS NULL AND f.set_aside_at IS NULL
          AND (? IS NULL OR p.folder_id = ?)
    )
    SELECT d.id, d.pack_id, d.relative_path, d.preview_owed, d.stem, p.stl_out_path,
           f.path AS library_path,
           EXISTS (SELECT 1 FROM model_checks c WHERE c.model_id = d.id AND c.kind IS NOT NULL) AS corrupted
    FROM drawn d
    JOIN (SELECT pack_id, stem FROM drawn GROUP BY pack_id, stem HAVING COUNT(*) >= 2) g
      ON g.pack_id = d.pack_id AND g.stem = d.stem
    JOIN packs p ON p.id = d.pack_id
    JOIN library_folders f ON f.id = p.folder_id
    ORDER BY d.pack_id, d.stem, d.relative_path
"""


def _shared(conn: sqlite3.Connection, folder_id: int | None) -> list[_Shared]:
    """The pictures two or more drawn models still share: models of one
    pack, one folder and one stem, each with its thumbnail and its
    preview named by its stem. `ext` is always the name's suffix, so the
    stem is the path less it. In a library that is there and not set
    aside, as last looked at."""
    rows = conn.execute(_SHARED_SQL, (folder_id, folder_id)).fetchall()
    shared: list[_Shared] = []
    originals: dict[int, frozenset[str]] = {}
    group: list[sqlite3.Row] = []
    for row in [*rows, None]:
        if group and (row is None or (row["pack_id"], row["stem"]) != (group[0]["pack_id"], group[0]["stem"])):
            first = group[0]
            if first["pack_id"] not in originals:
                originals[first["pack_id"]] = frozenset(library_db.pack_original_images(conn, first["pack_id"]))
            shared.append(
                _Shared(
                    library_root=Path(first["library_path"]),
                    pack_dir=Path(first["stl_out_path"]),
                    stem=previews_folder.preview_stem(first["relative_path"]),
                    originals=originals[first["pack_id"]],
                    members=tuple(
                        _Member(m["id"], m["relative_path"], bool(m["preview_owed"]), bool(m["corrupted"]))
                        for m in group
                    ),
                )
            )
            group = []
        if row is not None:
            group.append(row)
    return shared

