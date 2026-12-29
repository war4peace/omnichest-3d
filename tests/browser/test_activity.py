"""The progress control in the top bar: a percentage per task, its details on
hover, the admin's panel, and Stop from it without leaving the page."""

from __future__ import annotations

import shutil
import threading

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import database_copies, library_db, library_folders
from omnichest3d.webui.app import create_app
from omnichest3d.webui.pipeline_jobs import ProgressSnapshot

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def served(tmp_path):
    app = create_app(_config(tmp_path, free_space_floor_gb=0.0))
    base, stop = _serve(app.state.config, app)
    yield base, app
    stop()


def _scan_until_stopped(app) -> threading.Event:
    """A real job in the print archive's slot, a quarter done, that runs
    until it is stopped - or until the returned event lets it finish. The
    Reconcile slot these tests used went with its panel."""
    finish = threading.Event()

    def target(cancel):
        app.state.print_archive_jobs.update_progress(ProgressSnapshot(log_lines=(), total=400, completed=100))
        while not cancel.is_set() and not finish.is_set():
            cancel.wait(0.1)
        return "Stopped before the end." if cancel.is_set() else "Every pack matched."

    assert app.state.print_archive_jobs.start("print_archive_scan", target)
    return finish


def _scan_to_the_end(app) -> None:
    """A job started and finished, its finish a new moment (the slot's
    times are to the microsecond)."""
    _scan_until_stopped(app).set()
    for _ in range(100):
        if app.state.print_archive_jobs.current.status != "running":
            return
        threading.Event().wait(0.05)
    raise AssertionError("the job did not finish")


def test_a_task_shows_as_a_percentage_with_its_details_on_hover_and_goes_when_it_ends(browser, served):
    base, app = served
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    # A white tick at rest, where it said "0 running".
    assert page.inner_text("#activity").strip() == "✓"

    finish = _scan_until_stopped(app)
    page.goto(f"{base}/packs")
    gauge = page.locator(".activity-gauge")
    assert gauge.inner_text().splitlines()[0].strip() == "25%"
    assert not page.locator(".activity-tip").is_visible()
    gauge.hover()
    tip = page.locator(".activity-tip")
    assert tip.is_visible()
    assert "Reading the print archive" in tip.inner_text() and "100 of 400" in tip.inner_text()
    # Hung from the gauge's right edge: the bar's right is the window's.
    box = tip.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"]

    finish.set()
    page.wait_for_function("() => document.querySelector('#activity .activity-idle')", timeout=8000)
    page.close()


def test_the_panel_opens_stays_open_across_polls_and_stop_leaves_the_page_where_it_was(browser, served):
    base, app = served
    page = browser.new_page()
    login(page, base)
    _scan_until_stopped(app)
    page.goto(f"{base}/tags")

    page.click("button.activity-button")
    panel = page.locator("#activity-panel")
    page.wait_for_selector("#activity-panel .activity-row")
    assert "Reading the print archive" in panel.inner_text()
    assert page.get_attribute("button.activity-button", "aria-expanded") == "true"
    page.wait_for_timeout(3600)  # past a poll of the bar and of the panel
    assert panel.is_visible()
    assert page.get_attribute("button.activity-button", "aria-expanded") == "true"

    panel.locator("button.activity-action", has_text="Stop").click()
    page.wait_for_function(
        "() => document.querySelector('#activity-panel').textContent.includes('stopped')", timeout=8000
    )
    assert page.url == f"{base}/tags"
    assert "Stopped before the end." in panel.inner_text()

    page.click("main")
    assert not panel.is_visible()
    page.click("button.activity-button")
    assert panel.is_visible()
    page.keyboard.press("Escape")
    assert not panel.is_visible()
    page.close()


def _a_paused_import(app) -> None:
    """The first library's import, paused: the panel offers its Resume."""
    config = app.state.config
    config.stl_out_path.mkdir(parents=True, exist_ok=True)
    conn = library_db.connect(config.config_path)
    library_folders.sync(conn, config)
    library = library_folders.folders(conn)[0]
    conn.execute(
        "INSERT INTO library_imports (started_at, status, stages, folder_id) VALUES (?, 'paused', '[]', ?)",
        ("2026-11-01T10:00:00+00:00", library.id),
    )
    conn.commit()
    conn.close()


def test_a_press_refused_in_the_panel_says_why_there_and_through_its_redraws(browser, served):
    """Resume on a paused import while a pre-check holds the pipeline
    slot: refused, and the panel says why, worded for the panel. The
    server says it once; the panel keeps it through its redraws every 3
    seconds, and drops it when it closes."""
    base, app = served
    _a_paused_import(app)
    finish = threading.Event()
    assert app.state.pipeline_jobs.start("precheck", lambda cancel: (finish.wait(60), "")[1])
    page = browser.new_page()
    try:
        login(page, base)
        page.goto(f"{base}/tags")
        page.click("button.activity-button")
        panel = page.locator("#activity-panel")
        resume = panel.locator("button.activity-action", has_text="Resume")
        resume.wait_for()

        resume.click()

        said = panel.locator(".activity-busy")
        said.wait_for(timeout=8000)
        sentence = "Preparing the downloads is already running. Wait for it to finish, or press Stop on its row below."
        assert said.inner_text() == sentence
        assert page.url == f"{base}/tags"
        page.wait_for_timeout(3600)  # past a redraw of the panel
        assert said.inner_text() == sentence
        assert panel.locator("button.activity-action", has_text="Stop").is_visible()

        page.keyboard.press("Escape")
        page.click("button.activity-button")
        page.wait_for_function("() => !document.querySelector('#activity-panel .activity-busy')", timeout=8000)
        page.wait_for_timeout(3600)
        assert said.count() == 0
    finally:
        finish.set()
        page.close()


def _frames_with_a_hidden_time(page, selector, url, swap, redraws=6):
    """Redraw `selector` from `url` `redraws` times, as its own poll does,
    sampling every animation frame meanwhile: how many times a frame
    found a <time> in it still hidden, how many frames there were, and how
    many <time>s it holds at the end."""
    return page.evaluate(
        """async ([selector, url, swap, redraws]) => {
          let hidden = 0, frames = 0, running = true;
          const frame = () => {
            frames++;
            document.querySelectorAll(selector + ' time[datetime]').forEach((el) => {
              if (getComputedStyle(el).visibility !== 'visible') { hidden++; }
            });
            if (running) { requestAnimationFrame(frame); }
          };
          requestAnimationFrame(frame);
          const pause = (ms) => new Promise((done) => setTimeout(done, ms));
          for (let i = 0; i < redraws; i++) {
            await htmx.ajax('GET', url, { target: selector, swap: swap });
            await pause(150);
          }
          running = false;
          return { hidden, frames, times: document.querySelectorAll(selector + ' time[datetime]').length };
        }""",
        [selector, url, swap, redraws],
    )


def test_the_panel_does_not_blink_when_it_is_drawn_again(browser, served):
    """The panel "flashes" or "blinks" every three seconds while open,
    even while what it shows is static. Each redraw brought its dates
    back hidden until htmx settled, ~20 ms later, and the browser painted
    them so: "Thumbnails in Models are paused since" alone, the line
    wrapping without its date."""
    base, app = served
    _scan_to_the_end(app)
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/tags")
    page.wait_for_function("() => document.querySelector('#activity .activity-idle')", timeout=8000)
    page.click("button.activity-button")
    page.wait_for_selector("#activity-panel time[datetime]")

    # Another finish before each redraw, so each brings a new date: an
    # answer the same as the last changes nothing in the panel.
    hidden = frames = 0
    for _ in range(4):
        _scan_to_the_end(app)
        seen = _frames_with_a_hidden_time(page, "#activity-panel", "/activity/panel", "innerHTML", redraws=1)
        hidden += seen["hidden"]
        frames += seen["frames"]

    assert seen["times"] >= 1, "no date to hide, so nothing to blink: the test would prove nothing"
    assert frames > 12
    assert hidden == 0
    page.close()


def test_a_job_panel_does_not_blink_when_it_is_drawn_again(browser, served):
    """The same for a job's own element, redrawn from its own answer.
    base.html alone writes the dates of what a swap or a redraw draws, and
    this measures it. Admin -> Database's copies, while one is made: a
    job's line has no date."""
    base, app = served
    made = database_copies.make_copy(app.state.config, with_pictures=False, made_by="by-hand").path
    finish = threading.Event()

    def target(cancel):
        while not cancel.is_set() and not finish.is_set():
            cancel.wait(0.1)
        return "Made."

    assert app.state.database_jobs.start(database_copies.DATABASE_COPY_ACTION, target)
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/admin/database")
    page.locator("#backup-list > summary").click()
    page.wait_for_selector("#database-copies time[datetime]")

    # Another copy before each redraw, so each brings a new date.
    hidden = frames = 0
    for n in range(4):
        shutil.copy(made, made.with_name(f"omnichest3d-2026120{n + 1}-040000.db"))
        seen = _frames_with_a_hidden_time(page, "#database-copies", "/admin/database", "outerHTML", redraws=1)
        hidden += seen["hidden"]
        frames += seen["frames"]
        assert seen["times"] == n + 2

    finish.set()
    assert frames > 12
    assert hidden == 0
    page.close()


_SELECT = """(text) => {
  // Select `text` where it stands in the panel, as a person dragging over it would.
  const walker = document.createTreeWalker(document.getElementById('activity-panel'), NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const at = node.data.indexOf(text);
    if (at >= 0) {
      const range = document.createRange();
      range.setStart(node, at);
      range.setEnd(node, at + text.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      return selection.toString();
    }
  }
  return null;
}"""

_REDRAW = """async (times) => {
  // The panel drawn again `times` times, as its 3-second timer does.
  for (let i = 0; i < times; i++) {
    await htmx.ajax('GET', '/activity/panel', { target: '#activity-panel', swap: 'innerHTML' });
    await new Promise((done) => setTimeout(done, 100));
  }
  return window.getSelection().toString();
}"""


def test_text_selected_in_the_panel_stays_selected_when_it_is_drawn_again(browser, served):
    """"selecting the text in that pop-up throws the selection away
    within 3 seconds". Every redraw replaced all the panel held, the
    same text or not."""
    base, app = served
    finish = _scan_until_stopped(app)
    finish.set()
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/tags")
    page.wait_for_function("() => document.querySelector('#activity .activity-idle')", timeout=8000)
    page.click("button.activity-button")
    page.wait_for_selector("#activity-panel .activity-lines, #activity-panel .activity-row")

    assert page.evaluate(_SELECT, "Every pack matched.") == "Every pack matched."
    assert page.evaluate(_REDRAW, 4) == "Every pack matched."
    page.close()


def test_a_redraw_replaces_only_what_changed(browser, served):
    """A running task's count moves at every redraw; the panel shows the new
    one, and text selected in the task's name, which did not change, stays
    selected. Its Stop, never replaced, still stops it."""
    base, app = served
    _scan_until_stopped(app)
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/tags")
    page.click("button.activity-button")
    page.wait_for_selector("#activity-panel .activity-row")
    assert "Items: 100/400" in page.inner_text("#activity-panel")
    assert page.evaluate(_SELECT, "Reading the print") == "Reading the print"

    app.state.print_archive_jobs.update_progress(ProgressSnapshot(log_lines=(), total=400, completed=200))
    assert page.evaluate(_REDRAW, 2) == "Reading the print"
    panel = page.locator("#activity-panel")
    assert "Items: 200/400" in panel.inner_text()
    assert page.get_attribute("#activity-panel .items-bar-fill", "style") == "width: 50%"

    panel.locator("button.activity-action", has_text="Stop").click()
    page.wait_for_function(
        "() => document.querySelector('#activity-panel').textContent.includes('stopped')", timeout=8000
    )
    page.close()
