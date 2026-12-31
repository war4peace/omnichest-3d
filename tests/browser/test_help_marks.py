"""Each page's explanations behind a (?), in a browser: shown while the
pointer rests on the mark or it has the focus, inside the window, and
reachable by the pointer, so a link in one can be followed. What each
one says, and where it sits, is tests/unit/test_webui_help_marks.py's.
"""

from __future__ import annotations

import re
import time

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d.webui.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

PAGES = ["/tags", "/prints", "/printers", "/computers", "/admin/import", "/admin/import/run"]
WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"


@pytest.fixture
def served(tmp_path, built_helpers):
    app = create_app(_config(tmp_path, free_space_floor_gb=0.0))
    base, stop = _serve(app.state.config, app)
    yield base
    stop()


def _every_mark_opens_inside_the_window(page, width) -> int:
    marks = page.locator(".help-mark:visible")
    for i in range(marks.count()):
        mark = marks.nth(i)
        text = page.locator("#" + mark.get_attribute("aria-describedby"))
        page.mouse.move(width - 5, 5)
        expect(text).to_be_hidden()
        mark.hover()
        expect(text).to_be_visible()
        box = text.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, mark.get_attribute("aria-label")
    return marks.count()


@pytest.mark.parametrize("width", [1280, 1920])
def test_every_mark_shows_its_text_inside_the_window(browser, served, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, served)

    counted = {}
    for path in PAGES:
        page.goto(served + path)
        counted[path] = _every_mark_opens_inside_the_window(page, width)

    # The title's on every page; the Computers page's size, Copy and Pair a
    # computer; on each of the Import page's tabs, the one beside its
    # button: Prepare's, and Run…'s, which the Actions heading had. Its
    # section headings went: Show the log's, the print archive scan's to
    # the Prints page's title, the thumbnails' with their panel, and
    # Reconcile's and Cover Backfill's with theirs.
    assert counted == {
        "/tags": 1,
        "/prints": 1,
        "/printers": 1,
        "/computers": 4,
        "/admin/import": 1,
        "/admin/import/run": 1,
    }


def test_a_windows_browser_s_marks_open_inside_the_window(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900}, user_agent=WINDOWS)
    login(page, served)
    page.goto(f"{served}/computers")

    assert _every_mark_opens_inside_the_window(page, 1280) == 4
    page.mouse.move(1275, 5)
    page.hover('.help-mark[aria-describedby="helper-check-windows"]')
    expect(page.locator("#helper-check-windows")).to_contain_text("Get-FileHash")


def test_a_mark_shows_its_text_on_the_keyboard_too(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/tags")
    page.mouse.move(1275, 5)

    page.focus(".help-mark")

    expect(page.locator("#tags-help")).to_be_visible()
    expect(page.locator("#tags-help")).to_contain_text("A tag belongs to the pack")


_TITLE_ROW = """() => {
  const title = document.querySelector('main h2');
  const baseline = document.createElement('span');
  baseline.style.cssText = 'display:inline-block;width:0;height:0;vertical-align:baseline';
  title.prepend(baseline);
  const letter = title.textContent.trim()[0];
  const ink = document.createElement('canvas').getContext('2d');
  ink.font = getComputedStyle(title).font;
  const caps = baseline.getBoundingClientRect().bottom - ink.measureText(letter).actualBoundingBoxAscent / 2;
  baseline.remove();
  const middle = (el) => { const r = el.getBoundingClientRect(); return r.top + r.height / 2; };
  const button = document.querySelector('.page-head .admin-actions .button');
  return {caps, mark: middle(title.querySelector('.help-mark')), button: button && middle(button)};
}"""


@pytest.mark.parametrize("path", ["/printers", "/admin/categories", "/tags", "/prints", "/filaments", "/computers"])
def test_a_title_s_mark_is_centred_on_its_capitals(browser, served, path):
    """The mark sat 4.5 px below the middle of the title's capitals, and
    below the Add printer… button beside them."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(served + path)

    row = page.evaluate(_TITLE_ROW)

    assert abs(row["mark"] - row["caps"]) <= 1.5, row
    if path == "/printers":
        assert abs(row["button"] - row["caps"]) <= 1.5, row


def test_the_thumbnail_stage_s_summary_link_can_be_followed(browser, tmp_path):
    """The (i) of a library's Thumbnails stage gives what the backfill did
    there, its No thumbnail count linked to which and why; the pointer
    reaches the link from the mark."""
    from tests.unit.test_webui_import import _TRIANGLE
    from omnichest3d.execution.reconcile import reconcile_library

    config = _config(tmp_path, free_space_floor_gb=0.0)
    pack = config.stl_out_path / "_UNSORTED" / "First"
    pack.mkdir(parents=True)
    (pack / "first.stl").write_bytes(_TRIANGLE)
    (pack / "broken.stl").write_bytes(b"this is not an STL at all")
    # Adopted first, as test_webui_import's _pack does: a first reading
    # that finds packs waits for its review, and draws no thumbnails.
    reconcile_library(config)
    app = create_app(config)
    served, stop = _serve(config, app)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        login(page, served)
        page.goto(f"{served}/admin/libraries")
        page.get_by_role("button", name="Add library").click()
        for jobs in (app.state.import_jobs, app.state.thumbnail_backfill_jobs):
            expect_done = time.time() + 30
            while (jobs.current is None or jobs.current.status == "running") and time.time() < expect_done:
                time.sleep(0.05)
            assert jobs.current is not None and jobs.current.status == "succeeded"
        page.goto(f"{served}/admin/libraries")
        mark = page.locator('.help-mark[aria-describedby="pipeline-summary-stage-thumbnails"]')
        text = page.locator("#pipeline-summary-stage-thumbnails")

        mark.hover()
        m, t = mark.bounding_box(), text.bounding_box()
        page.mouse.move(m["x"] + m["width"] / 2, m["y"] + m["height"] + 4)
        page.mouse.move(m["x"] + m["width"] / 2, t["y"] + 10)
        expect(text).to_be_visible()
        text.get_by_role("link", name="1").click()

        expect(page).to_have_url(re.compile(r"/admin/thumbnails/skipped\?since=.*&library=1$"))
        expect(page.locator("main")).to_contain_text("The tool started to draw the thumbnails of “stl_out”")
        expect(page.locator("main")).to_contain_text("1 model got no thumbnail.")
    finally:
        stop()


def test_a_run_button_not_run_yet_says_so_on_a_hover(browser, served):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served)
    page.goto(f"{served}/admin/import")

    for path, label, words in (
        ("/admin/import", "Prepare", "No import has been run yet this session."),
        ("/prints", "Scan for prints", "The print archive has not been scanned yet this session."),
    ):
        page.goto(served + path)
        button = page.get_by_role("button", name=label, exact=True)
        expect(button).to_have_attribute("title", words)
        # Said by the tooltip alone.
        expect(page.get_by_text(words)).to_have_count(0)


# --- the Import page's rows and tooltips ---


@pytest.fixture
def served_after_a_run(tmp_path):
    """A server whose last run finished: the pointer and meta it leaves."""
    from omnichest3d.execution.run_state import RunMeta, write_current_run_pointer, write_run_meta

    config = _config(tmp_path, free_space_floor_gb=0.0)
    app = create_app(config)
    run_id = "run-20261123T185747Z-55304adc"
    write_run_meta(
        config.config_path,
        RunMeta(run_id=run_id, status="completed", started_at="2026-11-23T18:57:47.123456+00:00",
                completed_at="2026-11-23T19:02:10.000000+00:00"),
    )
    write_current_run_pointer(config.config_path, run_id)
    base, stop = _serve(app.state.config, app)
    yield base
    stop()


def test_run_s_tooltip_is_the_last_run_s_start_in_the_reader_s_own_time(browser, served_after_a_run):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served_after_a_run)
    page.goto(f"{served_after_a_run}/admin/import/run")

    expected = page.evaluate("new Date('2026-11-23T18:57:47.123456+00:00').toLocaleString()")
    # A link, or with the library not yet indexed a span: the tooltip is the same.
    expect(page.locator(".admin-actions .button", has_text="Run")).to_have_attribute("title", f"Last run: {expected}")
    expect(page.get_by_text("run-20261123T185747Z-55304adc")).to_have_count(0)


@pytest.mark.parametrize("width", [1280, 1920])
def test_each_section_is_its_title_its_mark_and_its_buttons_on_one_row(browser, served, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, served)
    page.goto(f"{served}/admin/import")

    # The Import page's section rows all went, the last two, Reconcile
    # Library and Cover Backfill, with their panels.
    expect(page.locator(".section-head")).to_have_count(0)
    # The Prints page's title, its mark and the scan's button, an
    # admin's.
    page.goto(f"{served}/prints")
    row = page.locator(".page-head")
    title, mark = row.locator("h2").bounding_box(), row.locator("h2 .help-mark").bounding_box()
    button = row.locator("button[type=submit]").bounding_box()
    middle = title["y"] + title["height"] / 2
    for box in (mark, button):
        assert abs(box["y"] + box["height"] / 2 - middle) <= 4, "the Prints page's title row"
    assert mark["x"] + mark["width"] <= button["x"]
    # Each tab's button, its mark beside it on its right.
    for tab in ("prepare", "run"):
        page.goto(f"{served}/admin/import/{tab}")
        row = page.locator("#pipeline-actions")
        button = row.locator("button[type=submit], .button").first.bounding_box()
        mark = row.locator(".help-mark").bounding_box()
        assert abs(button["y"] + button["height"] / 2 - (mark["y"] + mark["height"] / 2)) <= 4, tab
        assert button["x"] + button["width"] <= mark["x"], tab


# --- every button one height ---


@pytest.fixture
def served_with_a_tag(tmp_path, built_helpers):
    from tests.browser.conftest import _seed
    from omnichest3d import library_db

    config = _config(tmp_path, free_space_floor_gb=0.0)
    pack_id, _ = _seed(config, tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.add_tag_to_packs(conn, [pack_id], "Dragon", user_id=None)
    conn.commit()
    conn.close()
    app = create_app(config)
    base, stop = _serve(app.state.config, app)
    yield base
    stop()


# The buttons that are glyphs, with sizes of their own, and the (?)
# marks, are not text buttons.
_TEXT_BUTTONS = "main button[type=submit]:not(.mark-toggle):visible, main .button:visible"


def test_every_button_is_one_height(browser, served_with_a_tag):
    """Run… was 33.4 px beside Prepare and Undo at 35.6."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served_with_a_tag)

    heights = {}
    paths = ["/admin/import", "/admin/import/run", "/tags", "/computers"]
    for path in [*paths, "/admin/libraries", "/admin/database", "/account"]:
        page.goto(served_with_a_tag + path)
        for button in page.locator(_TEXT_BUTTONS).all():
            heights[f"{path} {button.inner_text().strip()}"] = round(button.bounding_box()["height"], 1)

    assert "/admin/import/run Run…" in heights and "/tags Delete" in heights and "/computers Copy" in heights
    assert len(set(heights.values())) == 1, heights


def test_a_tag_s_buttons_are_on_one_line(browser, served_with_a_tag):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served_with_a_tag)
    page.goto(f"{served_with_a_tag}/tags")

    row = page.locator("table.report-table tbody tr").first
    tops = [row.get_by_role(role, name=name).bounding_box()["y"]
            for role, name in (("button", "Rename"), ("button", "Merge"), ("link", "Delete"))]
    assert max(tops) - min(tops) <= 0.5, tops


@pytest.fixture
def served_with_a_match(tmp_path):
    """Prepare's two downloads, and a picture saved without its extension
    whose name fits Ostrand Tower: it is in Pictures added to a pack, the
    (i) right of its box saying where the run puts it."""
    from PIL import Image

    from tests.browser.conftest import _precheck_config

    config = _precheck_config(tmp_path)
    Image.new("RGB", (60, 40), (40, 60, 200)).save(config.stl_dl_path / "Ostrand Tower.part1_6", format="JPEG")
    base, stop = _serve(config)
    yield base
    stop()


def test_a_mark_in_a_table_s_last_row_grows_its_box_no_scroll_bar(browser, served_with_a_match):
    """The (i) of the picture's box, in the table's last row, gave the
    table's box a scroll bar while its text was shown. The bridge from
    the mark to its text reached past the box's bottom edge; it hangs
    from the text now, and still carries the pointer across the gap."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, served_with_a_match)
    page.goto(f"{served_with_a_match}/admin/import")
    page.click('button:has-text("Prepare")')
    section = page.locator("section.report-section", has=page.locator("h4", has_text="Pictures added to a pack"))
    section.wait_for(timeout=60000)
    mark = section.locator(".cover-of-info .help-mark").last
    text = page.locator("#" + mark.get_attribute("aria-describedby"))
    section.scroll_into_view_if_needed()
    page.mouse.move(1275, 5)

    mark.hover()
    expect(text).to_be_visible()
    overflow = section.evaluate(
        "s => { const b = s.querySelector('.table-scroll');"
        " return [b.scrollWidth - b.clientWidth, b.scrollHeight - b.clientHeight]; }"
    )

    assert overflow == [0, 0]
    box = text.bounding_box()
    page.mouse.move(box["x"] + 16, box["y"] + box["height"] / 2, steps=12)
    expect(text).to_be_visible()
    expect(text).to_contain_text("The run adds this file to")
    page.close()
