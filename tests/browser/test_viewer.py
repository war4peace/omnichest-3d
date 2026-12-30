"""The 3D viewer really draws."""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")


def test_webgl_is_available(browser):
    """If this fails, the launch flags in conftest are wrong and every
    drawing test below is meaningless - so it fails here, loudly, rather
    than skipping."""
    page = browser.new_page()
    page.set_content("<canvas id=c></canvas>")
    has_webgl = page.evaluate("() => !!document.getElementById('c').getContext('webgl2')")
    page.close()
    assert has_webgl, "no WebGL2 even with SwiftShader; the drawing tests cannot run"


def test_the_view_page_draws_the_cube(browser, live_server):
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)

    assert "12 triangles" in page.inner_text(".viewer-stats")
    # Read the centre pixel: the cube is framed on the centre, so its
    # alpha there is non-zero against the transparent background.
    pixel = page.evaluate(
        "() => document.getElementById('viewer-root').viewer.sample(0.5, 0.5)"
    )
    page.close()
    assert pixel[3] > 0, f"nothing drawn at the centre: {pixel}"


def test_the_pack_page_fetches_three_only_when_asked(browser, live_server):
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    requested = []
    page.on("request", lambda request: requested.append(request.url))
    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")
    assert not any("/static/three/" in url for url in requested), "three.js loaded before any click"

    # A model row's 3D: the only 3D on the pack page (its picture's
    # in-place View in 3D was retired).
    page.click("button.row-view")
    page.wait_for_selector('.modal .modal-body[data-viewer-state="ready"]', timeout=30000)
    assert sum("three.module.js" in url for url in requested) == 1


def test_parsing_happens_in_a_worker(browser, live_server):
    """The parse runs off the main thread. A dedicated worker must be
    created when the model loads."""
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    workers = []
    page.on("worker", lambda worker: workers.append(worker.url))
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)
    page.close()

    assert any("viewer-worker.js" in url for url in workers), f"no parser worker was created: {workers}"


def test_the_page_answers_while_a_model_parses(browser, big_live_server):
    """The point of the worker: a large model parses without freezing the
    page. A requestAnimationFrame loop must keep ticking between the parse
    starting and the model being ready - it could not, on the main thread,
    while a 100 MB model was read there."""
    base, pack_id, model_id = big_live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    # The frames painted are counted by the page itself, at the moment each
    # state is set. Waiting for "parsing" from here raced Playwright's
    # polling, which slows to every 500 ms: the frames come in the parse's
    # first 150 ms, and once the first byte came 0.13 s later (which judges
    # a file on its first view) every poll fell outside them.
    page.evaluate(
        "() => { window.__ticks = 0; window.__at = {};"
        " const f = () => { window.__ticks++; requestAnimationFrame(f); };"
        " requestAnimationFrame(f);"
        " const root = document.getElementById('viewer-root');"
        " new MutationObserver(() => { const s = root.dataset.viewerState;"
        "   if (!(s in window.__at)) window.__at[s] = window.__ticks; })"
        " .observe(root, {attributes: true, attributeFilter: ['data-viewer-state']}); }"
    )
    page.click("[data-viewer-start]")

    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=60000)
    at = page.evaluate("() => window.__at")
    shading = page.get_attribute(".viewer-stats", "data-shading")
    page.close()

    assert "parsing" in at, f"the model never parsed: {at}"
    before, after = at["parsing"], at["ready"]
    assert after > before, f"the page did not paint a frame while the model parsed ({before} -> {after})"
    assert shading == "flat"  # over the 2M-triangle cap, it stays flat


def test_a_row_opens_the_3d_preview_in_a_floating_modal(browser, live_server):
    """A model row's 3D button opens the preview over the list, not on a
    new page: a floating modal that draws the model and closes back to the
    list."""
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")
    assert page.locator(".modal").count() == 0  # nothing floating yet
    assert "/models/" not in page.url  # still on the pack page

    page.click("button.row-view")
    page.wait_for_selector('.modal .modal-body[data-viewer-state="ready"]', timeout=30000)
    assert "12 triangles" in page.inner_text(".modal .viewer-stats")
    pixel = page.evaluate("() => document.querySelector('.modal .modal-body').viewer.sample(0.5, 0.5)")
    assert pixel[3] > 0, f"nothing drawn in the modal: {pixel}"
    assert page.url.endswith(f"/packs/{pack_id}"), "opening the preview must not navigate away"

    page.click(".modal-close")
    assert page.locator(".modal").count() == 0  # closed back to the list
    page.close()


def test_a_thumbnail_opens_the_large_picture_in_a_modal(browser, live_server):
    """Clicking a model's thumbnail opens its large picture over the list,
    not on a page of its own - the same floating modal the 3D button uses."""
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")
    assert page.locator(".modal").count() == 0

    page.click(".thumb-cell a[data-image-modal]")
    page.wait_for_selector(".modal .modal-image", timeout=10000)
    assert page.url.endswith(f"/packs/{pack_id}"), "clicking the thumbnail must not navigate away"

    page.click(".modal-close")
    assert page.locator(".modal").count() == 0  # closed back to the list
    page.close()


def test_smooth_shading_is_named_in_the_stats(browser, live_server):
    """A model under the cap is creased to match its thumbnail. The line
    under the view says how many triangles the model has, and no more."""
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)
    stats, shading = page.inner_text(".viewer-stats"), page.get_attribute(".viewer-stats", "data-shading")
    page.close()

    assert shading == "smooth"
    assert stats == "12 triangles"


@pytest.mark.parametrize("live_server", [{"viewer_max_model_bytes": 100}], indirect=True)
def test_a_refused_model_keeps_its_picture_and_says_why(browser, live_server):
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    text = page.inner_text("body")
    page.close()
    assert "viewer limit" in text


def _alpha_grid(page, selector):
    """A 3x3 grid of "is this pixel drawn" flags, robust to which pixel a
    turn happens to change."""
    return page.evaluate(
        """(sel) => {
          const v = document.querySelector(sel).viewer;
          const flags = [];
          for (const u of [0.25, 0.5, 0.75]) {
            for (const w of [0.25, 0.5, 0.75]) flags.push(v.sample(u, w)[3] > 0 ? 1 : 0);
          }
          return flags.join('');
        }""",
        selector,
    )


def test_an_admin_turns_a_model_saves_it_and_the_row_remembers(browser, live_server):
    """An admin opens the modal, turns the model, and saves - the modal
    closes and the correction sticks, so reopening the pack page shows
    the row already carrying the saved orientation."""
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")
    page.click("button.row-view")
    page.wait_for_selector('.modal .modal-body[data-viewer-state="ready"]', timeout=30000)

    # The admin controls are there, and the model starts uncorrected.
    assert page.locator(".modal .viewer-controls").count() == 1
    assert page.evaluate("() => document.querySelector('.modal .modal-body').viewer.orientation") == ""

    # A turn changes the stored code; four turns fold back to none - the
    # integer mirror agreeing with orientation.py, in the browser.
    page.click(".modal .viewer-controls >> text=Turn X")
    turned = page.evaluate("() => document.querySelector('.modal .modal-body').viewer.orientation")
    assert turned and len(turned.split(",")) == 9

    page.click(".modal .viewer-controls >> text=Save")
    # onSaved swaps the row and closes the modal.
    page.wait_for_selector(".modal", state="detached", timeout=30000)

    # Reopen the pack page fresh: the row's button now carries the code.
    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")
    saved = page.get_attribute("button.row-view", "data-viewer-orientation")
    page.close()
    assert saved == turned, f"the saved orientation did not persist: {saved!r}"


def test_a_turn_changes_the_drawn_orientation(browser, bar_live_server):
    """Turning the tall bar changes what is actually drawn, not just the
    stored code - a pixel that was the model becomes background or the
    other way about."""
    base, pack_id, model_id = bar_live_server
    page = browser.new_page()
    login(page, base)

    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)

    before = _alpha_grid(page, "#viewer-root")
    page.click(".viewer-controls >> text=Turn X")
    # Give the re-oriented frame a moment to render.
    page.wait_for_timeout(200)
    after = _alpha_grid(page, "#viewer-root")
    page.close()
    assert before != after, f"the turn did not change the drawn model: {before} == {after}"


# --- closing the preview while its model downloads


@pytest.mark.parametrize("along", [(1.0, -1.35, 0.72), (0.0, -1.0, 0.0), (0.4, 0.3, -1.0)])
def test_the_model_is_whole_from_every_distance(browser, bar_live_server, along):
    """The camera's near limit cut the model open as the camera came closer,
    and its far limit hid the model as the camera went away."""
    base, pack_id, model_id = bar_live_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)

    # In radii of the model. The bar's surface is 0.23 of them from its
    # middle at its edges, and its ends are 0.97 away.
    seen = page.evaluate(
        """(along) => {
          const v = document.getElementById('viewer-root').viewer;
          v.controls.enableDamping = false;
          const seen = {};
          for (const radii of [1.05, 1.2, 1.6, 2, 3, 5, 10, 50]) {
            v.camera.position.set(...along).setLength(radii * v.object.geometry.boundingSphere.radius);
            v.controls.update();
            seen[radii] = v.sample(0.5, 0.5)[3];
          }
          return seen;
        }""",
        list(along),
    )
    page.close()
    assert all(alpha == 255 for alpha in seen.values()), seen


def test_zooming_with_the_wheel_leaves_the_model_whole(browser, bar_live_server):
    base, pack_id, model_id = bar_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)
    page.hover("#viewer-root canvas")
    away = """() => {
      const v = document.getElementById('viewer-root').viewer;
      return v.camera.position.length() / v.object.geometry.boundingSphere.radius;
    }"""
    middle = "() => document.getElementById('viewer-root').viewer.sample(0.5, 0.5)[3]"

    page.mouse.wheel(0, -100)
    for turn, end in ((-100, 0.5), (100, 8.0)):
        for _ in range(100):
            if page.evaluate(away) < end if turn < 0 else page.evaluate(away) > end:
                break
            page.mouse.wheel(0, turn)
            page.wait_for_timeout(20)
            assert page.evaluate(middle) == 255, page.evaluate(away)
        else:
            pytest.fail(f"the wheel did not take the camera to {end}")
    page.close()


def test_the_grid_lies_at_the_model_s_bottom(browser, bar_live_server):
    """Also where the file does not put the model around its own origin, and
    after a turn."""
    base, pack_id, model_id = bar_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)
    gap = """() => {
      const v = document.getElementById('viewer-root').viewer;
      v.object.geometry.computeBoundingBox();
      return (v.object.geometry.boundingBox.min.z - v.grid.position.z) / v.object.geometry.boundingSphere.radius;
    }"""
    gaps = [page.evaluate(gap)]
    for turn in ("Turn X", "Turn X", "Turn Y"):
        page.click(f"#viewer-root .viewer-controls >> text={turn}")
        gaps.append(page.evaluate(gap))
    page.close()
    assert all(0 < each < 0.01 for each in gaps), gaps


def _watch_mesh_downloads(page):
    """{request id: {"bytes": arrived, "end": None | "failed: ..."}} for
    every mesh request the page makes from now on, kept up to date. The
    network is held to 20 MB/s, so a download lasts long enough to close
    the preview part-way."""
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")
    cdp.send(
        "Network.emulateNetworkConditions",
        {"offline": False, "latency": 0, "downloadThroughput": 20_000_000, "uploadThroughput": 20_000_000},
    )
    seen = {}

    def sent(event):
        if "/mesh.stl" in event["request"]["url"]:
            seen[event["requestId"]] = {"bytes": 0, "end": None}

    def data(event):
        if event["requestId"] in seen:
            seen[event["requestId"]]["bytes"] += event["dataLength"]

    def failed(event):
        if event["requestId"] in seen:
            seen[event["requestId"]]["end"] = "failed: " + event.get("errorText", "")

    cdp.on("Network.requestWillBeSent", sent)
    cdp.on("Network.dataReceived", data)
    cdp.on("Network.loadingFailed", failed)
    return seen


def _open_and_close_part_way(page, base, pack_id, model_id):
    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")
    seen = _watch_mesh_downloads(page)
    page.click(f'button[data-viewer-modal$="/models/{model_id}/mesh.stl"]')
    page.wait_for_function(
        "() => parseFloat(document.querySelector('.modal .progress-bar-fill')?.style.width || '0') >= 10"
    )
    page.keyboard.press("Escape")
    page.wait_for_selector(".modal", state="detached")
    [download] = seen.values()
    return download


def test_closing_the_preview_cancels_a_download_over_50_mb(browser, sized_live_server):
    """A 60 MB model closed part-way: the download stops at the close. It
    used to run to its end into a closed preview, and a model too large
    for the browser to keep was then fetched again in full at the next
    open - or twice at once, when reopened while it still ran."""
    base, pack_id, models = sized_live_server
    page = browser.new_page()
    login(page, base)

    download = _open_and_close_part_way(page, base, pack_id, models["large"])
    page.wait_for_timeout(1500)
    arrived = download["bytes"]
    page.wait_for_timeout(1500)

    assert download["end"] == "failed: net::ERR_ABORTED"
    assert download["bytes"] == arrived  # nothing more came after the close
    assert arrived < 50_000_000
    page.close()


def test_closing_the_preview_lets_a_smaller_download_finish(browser, sized_live_server):
    """A 20 MB model closed part-way: the download runs to its end, so the
    browser's cache has the model and the next open needs no network."""
    base, pack_id, models = sized_live_server
    page = browser.new_page()
    login(page, base)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    download = _open_and_close_part_way(page, base, pack_id, models["small"])
    deadline = 15_000
    while download["bytes"] < 20_000_000 and deadline > 0:
        page.wait_for_timeout(250)
        deadline -= 250

    assert download["end"] is None
    assert download["bytes"] >= 20_000_000
    assert errors == []  # nothing drawn on, or posted to, what the close took down
    page.close()


def test_opening_the_preview_twenty_times_leaves_no_webgl_context_behind(browser, live_server):
    """Every open makes a WebGL context. They used to be left to the
    garbage collector, and Chromium keeps about 16: twenty opens and
    closes made it say "Too many active WebGL contexts" three times."""
    base, pack_id, _ = live_server
    page = browser.new_page()
    login(page, base)
    console = []
    page.on("console", lambda message: console.append(message.text))
    page.goto(f"{base}/packs/{pack_id}")
    page.wait_for_load_state("networkidle")

    for _ in range(20):
        page.click("button.row-view")
        page.wait_for_selector('.modal .modal-body[data-viewer-state="ready"]', timeout=30000)
        page.keyboard.press("Escape")
        page.wait_for_selector(".modal", state="detached")
    page.wait_for_timeout(500)

    assert [line for line in console if "WebGL contexts" in line] == []
    page.close()
