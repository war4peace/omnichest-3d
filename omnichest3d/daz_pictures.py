"""Which files beside a `.duf` are its picture.

The one model format whose picture is a file of its own, so two sides
ask: the drawing, which takes the largest (rendering/saved_pictures.py),
and the content index, which sees one change and has its model drawn
again (execution/content_index.py). Here rather than in the first, which
loads numpy.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

EXT = ".duf"

#: What DAZ names a `.duf`'s pictures, after the file's stem.
PICTURE_SUFFIXES = (".tip.png", ".duf.png", ".png")


def picture_suffix(name: str, duf_name: str) -> str | None:
    """Which of `duf_name`'s pictures the file `name` beside it is, None
    when it is none. Matched without case: `Boots Pose.duf` comes with
    `Boots pose.png`."""
    stem = duf_name[: -len(EXT)].lower()
    lowered = name.lower()
    return next((suffix for suffix in PICTURE_SUFFIXES if lowered == stem + suffix), None)


def beside(path: Path) -> list[Path]:
    """The pictures beside the model file `path`: none of anything but a
    `.duf`, nor where the folder cannot be listed."""
    if path.suffix.lower() != EXT:
        return []
    try:
        names = os.listdir(path.parent)
    except OSError:
        return []
    return [path.parent / name for name in sorted(names) if picture_suffix(name, path.name) is not None]


def shown_by(pictures: Iterable[str], models: Iterable[str]) -> list[str]:
    """The `.duf` files of `models` one of `pictures` is the picture of,
    all of them paths in one pack."""
    changed = {p.lower() for p in pictures}
    return [
        model
        for model in models
        if model.lower().endswith(EXT)
        and any(model[: -len(EXT)].lower() + suffix in changed for suffix in PICTURE_SUFFIXES)
    ]
