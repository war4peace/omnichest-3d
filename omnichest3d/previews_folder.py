"""The `_img_` folder: where this tool puts the pictures it draws in a
pack, and the one place where they go is written.

A model's full-size preview is `_img_/<stem>.jpg` in the folder that
holds the model, or the `.png` of a preview written by an old version,
which is left where it is. A model with another of its stem in its
folder, `Dragon.stl` beside `Dragon.lys`, has `_img_/<its whole
name>.jpg`, `Dragon.lys.jpg`, so each shows its own drawing; which a
model has is on its row (`models.preview_by_name`), decided when it is
first drawn, so a file put beside it later never moves its picture. A
video cover's poster frame is `_img_/<the video's path without its
suffix>.poster.jpg` at the pack's root. An archive can carry an `_img_`
in too, and what it brought is the author's: `is_tool_picture` tells the
two apart by the pack's `pack_original_images`.

Text in, text out: a path relative to the pack gives paths relative to
it, an absolute one absolute paths, and nothing is looked at on disk.
It imports `constants` alone, so the database layer asks it as the
engine and the WebUI do. Which of a model's previews are this tool's and
nobody else's, and their removal, is execution/model_previews.py's; a
walk that passes the folder over compares a name with IMG_FOLDER_NAME.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from pathlib import PurePosixPath

from omnichest3d.constants import IMG_FOLDER_NAME, PREVIEW_SUFFIXES


def preview_stem(model: str | os.PathLike[str], by_name: bool | int = False) -> str:
    """`<its folder>/_img_/<its stem>`: where a model's full-size preview
    is, without its suffix, the stem as Path.stem takes it - or its whole
    name when the preview is named `by_name` (`models.preview_by_name`).
    The cover picker names a render by it, since which suffix the file
    has is not recorded."""
    path = PurePosixPath(model)
    return (path.parent / IMG_FOLDER_NAME / (path.name if by_name else path.stem)).as_posix()


def previews_of(model: str | os.PathLike[str], by_name: bool | int = False) -> tuple[str, ...]:
    """Every path a model's full-size preview may have, newest first
    (PREVIEW_SUFFIXES): the first is the one this tool writes; the rest a
    reader tries too. `by_name` is the model's `preview_by_name`: a
    preview named by the whole file name has only ever been written as a
    JPEG."""
    stem = preview_stem(model, by_name)
    return (stem + PREVIEW_SUFFIXES[0],) if by_name else tuple(stem + suffix for suffix in PREVIEW_SUFFIXES)


def stem_of(model: str) -> tuple[str, str]:
    """`model`'s folder and stem, a path relative to its pack: two models
    with the same would have one `_img_/<stem>.jpg` (shares_a_stem)."""
    path = PurePosixPath(model)
    return path.parent.as_posix(), path.stem


def shares_a_stem(model: str, others: Collection[str]) -> bool:
    """Whether another of `others` - paths relative to the same pack - is
    in `model`'s folder with its stem, as `Dragon.lys` is beside
    `Dragon.stl`: the two would have one `_img_/<stem>.jpg`, so a model
    first drawn beside such a file has its preview named by its whole
    name."""
    mine = stem_of(model)
    return any(other != model and stem_of(other) == mine for other in others)


def poster_of(video: str) -> str:
    """Where a video cover's poster frame is, relative to the pack root.

    Inside `_img_` deliberately. That folder is already excluded from
    every automatic image rule as OUR OWN output, so a poster can never
    be mistaken for the vendor's photograph - dropping it in the pack
    root instead would make "the pack root holds exactly one image"
    (rule 2) true *because of us*, which is the trap `_img_` was carved
    out to avoid in the first place.

    `.poster.jpg` rather than plain `.jpg`, so it cannot collide with a
    model preview `_img_/<stem>.jpg` for a model that happens to share
    the video's stem.
    """
    return f"{IMG_FOLDER_NAME}/{video.rsplit('.', 1)[0]}.poster.jpg"


def is_tool_picture(relative_path: str, original_images: Collection[str]) -> bool:
    """Whether a file of a pack is one of this tool's pictures: inside a
    previews folder, and not one the pack's archive carried in
    (`original_images`, library_db.pack_original_images). The cover
    rules, the content index and a download pass these over; an
    author's picture in `_img_` is content, which nothing can draw
    again."""
    return IMG_FOLDER_NAME in relative_path.split("/")[:-1] and relative_path not in original_images
