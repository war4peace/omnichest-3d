"""One still frame out of a video, to stand in for it as a pack's cover
(architecture.md, "Pack covers").

A pack whose only picture arrived as a video needs an image: the card
grid, the `pack_covers.thumbnail_data` blob and `/packs/{id}/cover/full`
all want something Pillow can open, and re-decoding the video on every
request to get one would be absurd. So a poster is rendered ONCE, into
the pack, and everything downstream carries on knowing only about
images.

WHICH FRAME, AND WHY NOT THE FIRST ONE. The real sidecars are 8-15
second turntables, and a good few of the wider population open on a fade
from black or on a title card - so frame zero is the one frame most
likely to be useless. Instead: seek to a third of the way in and score a
short run of frames by the variance of their luma, keeping the best.
Variance is the cheap form of "is there anything in this picture" - a
black leader, a white card and a solid-colour background all score near
zero, while any real subject against any real background scores far
above them. On a turntable every frame scores alike, so the choice is
stable rather than arbitrary; on a clip with a dead opening it is the
difference between a cover and a black square.

PyAV rather than the ffmpeg CLI: it is a manylinux wheel carrying
FFmpeg's own libraries, so it pins in requirements.lock like everything
else and adds no system package. The CLI would have been 114 apt
packages on this machine, none of which any lock file records.
"""

from __future__ import annotations

import logging
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

# Where to look, and how hard. A third of the way in clears an opening
# title on every real sidecar measured; 12 frames is well under a second
# of a 24-30 fps clip, which is enough to step past a cross-fade without
# turning a cover render into a decode of the whole file.
SEEK_FRACTION = Fraction(1, 3)
FRAMES_TO_SCORE = 12


class PosterUnavailable(Exception):
    """No frame could be decoded. Deliberately a typed error rather than
    a None: a pack with an unreadable video should end up with NO cover,
    which is an ordinary state the WebUI already draws, and the caller
    has to be able to tell that apart from "there was no video"."""


def _score(frame: av.VideoFrame) -> float:
    """How much is going on in this picture. Luma only - a frame's
    colour says nothing about whether it is blank, and converting to
    greyscale is one plane instead of three."""
    return float(np.asarray(frame.to_ndarray(format="gray"), dtype=np.float32).var())


def render_poster(path: Path) -> Image.Image:
    """The best of a short run of frames, as an RGB image.

    Raises PosterUnavailable if nothing decodes - a truncated download, a
    format this build of FFmpeg has no decoder for, or a file that is not
    a video at all.
    """
    try:
        with av.open(str(path)) as container:
            if not container.streams.video:
                raise PosterUnavailable(f"no video stream in {path.name}")
            stream = container.streams.video[0]
            # Only ever the frames this function scores. Without it PyAV
            # decodes on one thread and a 4K source costs whole seconds
            # for a picture nobody is waiting on.
            stream.thread_type = "AUTO"

            # A SEEK LANDS ON A KEYFRAME, NOT ON THE FRAME ASKED FOR,
            # and that is the whole reason for the skip loop below rather
            # than scoring whatever the seek returns. Caught by a
            # generated fixture whose first second is black: x264 put one
            # keyframe at the start, so seeking a third of the way in
            # rewound to frame 0 and the twelve frames scored were the
            # twelve black ones. The poster was a black square, and the
            # heuristic meant to prevent exactly that had reported
            # success.
            #
            # Seeking itself is best-effort. A stream with no duration
            # (some .mpg captures) or no seekable index simply starts at
            # the beginning, which is worse but never wrong.
            target = 0
            if stream.duration and stream.time_base:
                target = int(stream.duration * SEEK_FRACTION)
                try:
                    container.seek(target, stream=stream)
                except (av.FFmpegError, OSError):
                    logger.debug("poster: seek failed for %s, decoding from the start", path.name)

            best: av.VideoFrame | None = None
            best_score = -1.0
            scored = 0
            for frame in container.decode(stream):
                # Decode forward to where the seek was aiming. Cheap:
                # these are the frames between one keyframe and a third
                # of the way in, and only the last few are ever scored.
                if frame.pts is not None and frame.pts < target:
                    continue
                score = _score(frame)
                if score > best_score:
                    best, best_score = frame, score
                scored += 1
                if scored >= FRAMES_TO_SCORE:
                    break
    except PosterUnavailable:
        raise
    except (av.FFmpegError, OSError, ValueError) as exc:
        raise PosterUnavailable(f"{path.name}: {exc}") from exc

    if best is None:
        raise PosterUnavailable(f"no frame decoded from {path.name}")
    return best.to_image().convert("RGB")
