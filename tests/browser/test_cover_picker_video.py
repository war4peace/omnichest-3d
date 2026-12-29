"""A video offered in Choose cover, in a browser.

The unit tests pin the markup and the routes; this pins what only a
browser shows: the tile's frame really loads, the hover panel really
plays the video rather than a picture, and choosing it gives the pack's
card a cover that plays too.

A VP8 WebM, not the H.264 mp4 the unit tests write: the Chromium that
Playwright drives has no H.264 decoder, and the panel closes itself on a
video it cannot play.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _seed, _serve, login

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def _webm(path, frames: int = 30, size: int = 64):
    import av
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("libvpx", rate=30)
        stream.width = stream.height = size
        stream.pix_fmt = "yuv420p"
        for index in range(frames):
            pixels = np.zeros((size, size, 3), dtype=np.uint8)
            pixels[size // 4 : 3 * size // 4, size // 4 : 3 * size // 4] = (40 + index * 6, 160, 220)
            container.mux(stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")))
        container.mux(stream.encode())
    return path


@pytest.fixture
def video_server(tmp_path):
    config = _config(tmp_path)
    pack_id, _model_id = _seed(config, tmp_path)
    _webm(tmp_path / "stl_out" / "browser pack" / "Renders" / "turntable.webm")
    base, stop = _serve(config)
    yield base, pack_id
    stop()


def test_a_video_is_offered_with_its_frame_plays_on_hover_and_can_be_chosen(browser, video_server):
    base, pack_id = video_server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}/cover/choose")

    tile = page.locator(".cover-candidate", has=page.locator('input[value="Renders/turntable.webm"]'))
    frame = tile.locator("img")
    expect(frame).to_be_visible()
    page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=frame.element_handle())

    frame.hover()
    panel = page.locator(".hover-preview")
    expect(panel).to_be_visible(timeout=3000)
    video = panel.locator("video")
    expect(video).to_be_visible()
    expect(video).to_have_attribute("src", f"/packs/{pack_id}/cover/candidate/video?path=Renders/turntable.webm")
    page.wait_for_function("v => v.readyState >= 2", arg=video.element_handle(), timeout=5000)

    page.mouse.move(0, 0)
    tile.locator('button:has-text("Use this")').click()
    page.wait_for_url(f"{base}/packs/{pack_id}")

    page.goto(f"{base}/packs")
    card = page.locator(f'[data-preview-video^="/packs/{pack_id}/cover/video"]')
    expect(card).to_have_count(1)
    page.close()
