"""A frame out of the video beside an archive, kept in memory for the
pre-check's Cover column.

WHY THIS IS NOT LIKE THE IMAGE BESIDE IT. A cover image is downsampled
per request and that is the end of it. A video has to be DECODED to
produce a frame at all - rendering/video_poster.py seeks a third of the
way in and scores twelve frames - and the same clip is asked for twice:
once at 256 px for the row, and again at 1024 px when the pointer rests
on it. Measured against the real sidecars sitting in `stl_dl`: **33 ms**
for a 0.2 MB clip and **72 ms** for a 0.8 MB one, where opening and
shrinking a real cover JPEG is 7-8 ms. Not the second-per-clip this was
expected to cost - these downloads are small - but it is per request, it
grows with the clip, and a page of them decoding twice each is worth not
doing.

WHY NOT ON DISK, the way an accepted pack's poster is written into the
pack (execution/covers.py's `_ensure_poster`). Nothing has been
accepted: the clip is still in `stl_dl` beside its archive, and the
pre-check does not write a single byte into the download folder. There
is nowhere to put a poster that would not be litter in someone's
downloads.

So: one decode per video, both sizes from it, held in this process. A
pre-check that is replaced, or a server that restarts, drops the lot -
which is right, because the report those ids belong to went with it.

WHAT IS CACHED IS BYTES, NOT A PIL IMAGE. A decoded 1080p frame is ~6 MB
of RGB; the JPEG of it is ~150 kB, and the row's copy ~12 kB. Eighty
entries is forty videos at both sizes, around 6 MB in total - a bound
worth having, since a batch can be hundreds of units and nothing else
here would ever let go.

A FAILURE IS CACHED TOO. A clip that will not decode would otherwise be
decoded again on every page load, for as long as it sits in `stl_dl`
being a broken file. It is remembered as "no poster" against the same
key, so it costs one attempt.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from pathlib import Path

from PIL import Image

from omnichest3d.rendering import encode
from omnichest3d.rendering.video_poster import PosterUnavailable, render_poster

logger = logging.getLogger(__name__)

#: Both sizes of forty videos. See the module docstring for the
#: arithmetic; the point of the bound is that a long pre-check cannot
#: grow this without limit.
MAX_ENTRIES = 80

#: (path, mtime_ns, size_bytes, size_px) -> the JPEG, or None for a clip
#: that would not decode. The file's own mtime and size are in the key
#: for the same reason they are in the ETag: a re-downloaded clip under
#: the same name is a different clip.
_cache: OrderedDict[tuple[str, int, int, int], bytes | None] = OrderedDict()
_lock = threading.Lock()


def _remember(key: tuple[str, int, int, int], value: bytes | None) -> None:
    _cache[key] = value
    _cache.move_to_end(key)
    while len(_cache) > MAX_ENTRIES:
        _cache.popitem(last=False)


def poster_jpeg(path: Path, mtime_ns: int, size_bytes: int, size_px: int, other_px: int) -> bytes | None:
    """The poster for `path` at `size_px`, or None if it will not decode.

    `other_px` is the size that is not being asked for: one decode
    produces both, because the row asks for the small one and the hover
    panel asks for the large one seconds later, and decoding the same
    eight seconds of video twice to answer them is the whole thing this
    module exists to avoid.

    The decode happens OUTSIDE the lock. Two requests for two different
    videos must not queue behind each other, and the worst a race can do
    is decode one clip twice and store the same answer twice.
    """
    key = (str(path), mtime_ns, size_bytes, size_px)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]

    try:
        poster = render_poster(path)
    except (PosterUnavailable, OSError) as exc:
        # A fact about the file, not an error of ours - the same rule
        # execution/covers.py follows for a pack's own video.
        logger.info("no poster from %s: %s", path.name, exc)
        with _lock:
            for px in (size_px, other_px):
                _remember((str(path), mtime_ns, size_bytes, px), None)
        return None

    rendered: dict[int, bytes] = {}
    for px in {size_px, other_px}:
        frame = poster.copy()
        frame.thumbnail((px, px), Image.LANCZOS)
        rendered[px] = encode.jpeg_bytes(frame)
    with _lock:
        for px, data in rendered.items():
            _remember((str(path), mtime_ns, size_bytes, px), data)
    return rendered[size_px]


def clear() -> None:
    """For tests, and for anything that wants the next request to decode
    again."""
    with _lock:
        _cache.clear()
