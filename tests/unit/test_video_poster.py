"""A still frame out of a video, to stand in for it as a pack's cover.

Every fixture here is a real encoded H.264 file rather than a byte
string with an .mp4 name: the thing under test is a decoder, and a fake
would only ever prove that the error path works.
"""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from omnichest3d.rendering.video_poster import PosterUnavailable, render_poster


def _variance(image: Image.Image) -> float:
    return float(np.asarray(image.convert("L"), dtype=np.float32).var())


def test_a_poster_is_a_real_picture(tmp_path, make_video):
    poster = render_poster(make_video(tmp_path / "clip.mp4"))
    assert poster.size == (64, 64)
    assert poster.mode == "RGB"


def test_the_poster_reaches_past_a_dead_opening(tmp_path, make_video):
    """The bug this was written for. The seek aims a third of the way
    in, but a seek lands on a KEYFRAME - and x264 put the only keyframe
    at frame 0, so the twelve frames scored were the twelve black ones
    and the poster came out a black square. The renderer now decodes
    forward to where the seek was aiming.

    Asserted as "has content" rather than "is frame 41", because which
    frame wins is a heuristic and pinning it would make the test a
    restatement of the implementation.
    """
    poster = render_poster(make_video(tmp_path / "fade.mp4", frames=60, black_for=30))
    assert _variance(poster) > 100


def test_a_video_that_is_black_throughout_still_yields_a_poster(tmp_path, make_video):
    """No frame is better than any other, so there is nothing to choose
    - but a cover that is honestly blank beats no cover at all, and the
    caller cannot tell "unreadable" from "featureless" any other way."""
    poster = render_poster(make_video(tmp_path / "dark.mp4", frames=30, black_for=30))
    assert _variance(poster) == pytest.approx(0.0, abs=1.0)


def test_a_truncated_video_raises_rather_than_returning_something(tmp_path, make_video):
    """Typed, and deliberately not a None: a pack whose video will not
    decode gets NO cover, which is an ordinary state the WebUI already
    draws, and the caller has to tell that apart from "there was no
    video"."""
    path = make_video(tmp_path / "cut.mp4")
    path.write_bytes(path.read_bytes()[:120])
    with pytest.raises(PosterUnavailable):
        render_poster(path)


def test_a_file_that_is_not_a_video_raises(tmp_path):
    path = tmp_path / "not-really.mp4"
    path.write_bytes(b"this is a text file wearing a video's extension")
    with pytest.raises(PosterUnavailable):
        render_poster(path)


def test_a_missing_file_raises(tmp_path):
    with pytest.raises(PosterUnavailable):
        render_poster(tmp_path / "nothing-here.mp4")
