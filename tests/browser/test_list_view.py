"""The pack list drawn as a list, in a real browser.

What only a browser does: Back and Forward past a switch of view, the
selection kept in sessionStorage across it, the hover panel opened by a
pointer resting on a row's picture, the sentinel firing as it scrolls
into view, and a CSS pop-up opening on hover.
"""

from __future__ import annotations

import re
import io
import time
from pathlib import Path

import pytest
from PIL import Image

from tests.browser.conftest import _config, _serve, login, refresh_the_top_bar
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: More than one list chunk (50), so scrolling has something to fetch.
_PACKS = 60
_TAGS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (400, 300), (40, 120, 200)).save(buffer, format="JPEG")
    return buffer.getvalue()


@pytest.fixture
def list_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    ids = []
    for n in range(_PACKS):
        name = f"pack {n:02d}"
        dest = Path(config.stl_out_path) / "Fantasy" / name
        dest.mkdir(parents=True)
        (dest / "model.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{n}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{n}.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        ids.append(library_db.record_accepted_unit(conn, f"run-{n}", record, scan_pack(dest)))
        time.sleep(0.002)  # distinct accepted_at, so the newest is first
    newest = ids[-1]
    # The newest pack - the first row - gets a real cover, so its hover
    # panel has a real picture to open, and more tags than a row shows.
    cover = Path(config.stl_out_path) / "Fantasy" / f"pack {_PACKS - 1:02d}" / "cover.jpg"
    cover.write_bytes(_jpeg())
    library_db.set_pack_cover(conn, newest, "cover.jpg", "admin", "sha1-of-the-cover")
    library_db.record_pack_cover_thumbnail(conn, newest, _jpeg())
    for tag in _TAGS:
        library_db.add_tag_to_packs(conn, [newest], tag, user_id=None)
    conn.close()
    base, stop = _serve(config)
    yield base, ids
    stop()


def _choose(page, label) -> None:
    page.click(f'.view-chips a.chip:text-is("{label}")')
    expect(page.locator(".view-chips a.chip.is-on")).to_have_text(label)


def _is_list(page) -> None:
    expect(page.locator("table.pack-table")).to_have_count(1)
    expect(page.locator(".pack-card")).to_have_count(0)


def test_the_view_chip_adds_no_step_and_back_shows_the_chosen_view(browser, list_server):
    """A grid left for a pack and come back to by Back, after the account
    switched to the list, is drawn again as a list - the sort's own rule,
    carried to the view."""
    base, _ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")                                   # drawn as the grid
    expect(page.locator(".pack-card").first).to_be_visible()
    page.locator(".pack-card .pack-card-link").first.click()
    page.wait_for_load_state()
    page.click('a:text-is("« Back to packs")')                   # a second list page
    page.wait_for_load_state()
    _choose(page, "List")
    expect(page).to_have_url(f"{base}/packs")                    # replaced, and no view in it
    _is_list(page)
    page.locator(".pack-row-name a").first.click()
    page.wait_for_load_state()

    page.go_back()   # the second list page
    page.wait_for_load_state()
    _is_list(page)
    page.go_back()   # the pack
    page.wait_for_load_state()
    page.go_back()   # the first list page, drawn as the grid
    page.wait_for_load_state()
    page.wait_for_timeout(300)
    _is_list(page)


def test_ticks_survive_switching_the_view(browser, list_server):
    base, ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    boxes = page.locator("input.pack-select")
    boxes.nth(0).check()
    boxes.nth(1).check()
    expect(page.locator(".dock-count")).to_have_text("2")

    _choose(page, "List")
    _is_list(page)

    expect(page.locator(f'#pack-row-{ids[-1]} input.pack-select')).to_be_checked()
    expect(page.locator(f'#pack-row-{ids[-2]} input.pack-select')).to_be_checked()
    expect(page.locator(".dock-count")).to_have_text("2")


def test_a_row_s_picture_opens_the_large_one_on_hover(browser, list_server):
    base, ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    _is_list(page)

    page.hover(f"#pack-row-{ids[-1]} .pack-row-thumb")
    panel = page.locator(".hover-preview")
    expect(panel).to_be_visible(timeout=3000)
    # With the moment the cover was drawn.
    expect(panel.locator("img")).to_have_attribute("src", re.compile(rf"^/packs/{ids[-1]}/cover/full\?v=\d+$"))
    # Beside the thumbnail, not over it: the panel is anchored to its right.
    thumb = page.locator(f"#pack-row-{ids[-1]} .pack-row-thumb").bounding_box()
    assert panel.bounding_box()["x"] >= thumb["x"] + thumb["width"]


def test_the_picture_stays_open_while_the_top_bar_refreshes(browser, list_server):
    """The top bar asks for itself every 3 seconds while a job runs, and
    every swap anywhere used to close the picture and cancel a dwell, so
    a resting pointer saw it for a moment at most. A swap of the list
    that holds the thumbnail still closes it."""
    base, ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    _is_list(page)
    panel = page.locator(".hover-preview")

    page.hover(f"#pack-row-{ids[-1]} .pack-row-thumb")
    refresh_the_top_bar(page, 1)  # inside the 1 s dwell
    expect(panel).to_be_visible(timeout=3000)
    refresh_the_top_bar(page, 2)
    assert panel.is_visible()

    hidden = page.evaluate(
        """async () => {
          await htmx.ajax('GET', location.pathname + location.search,
                          {target: '#library', select: '#library', swap: 'outerHTML'});
          return document.querySelector('.hover-preview').hidden;
        }"""
    )
    assert hidden
    page.close()


def test_scrolling_the_list_appends_rows_to_the_table(browser, list_server):
    base, _ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    rows = page.locator("table.pack-table tbody tr[id^='pack-row-']")
    expect(rows).to_have_count(50)

    page.locator(".scroll-more-row").scroll_into_view_if_needed()

    expect(rows).to_have_count(_PACKS)
    expect(page.locator(".pack-card")).to_have_count(0)
    expect(page.locator(".scroll-more-row")).to_have_count(0)


def _row_heights(page) -> set[int]:
    return set(page.evaluate(
        "() => [...document.querySelectorAll('tr[id^=pack-row-]')]"
        ".map(r => Math.round(r.getBoundingClientRect().height))"
    ))


def test_every_tag_opens_in_a_pop_up_on_hover(browser, list_server):
    """The first few tags, and all of them on hover. Below the chips, and
    none of it until the pointer rests."""
    base, ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    row = page.locator(f"#pack-row-{ids[-1]}")
    popup = row.locator(".row-tags-popup")
    visible = row.locator(".row-tags-shown > a.pack-card-tag:visible")
    expect(row.locator(".row-tags-more")).to_be_visible()
    # +N is exactly what cannot be seen, however many fit.
    more = int(row.locator(".row-tags-more").inner_text().lstrip("+"))
    assert 3 <= visible.count() <= 5 and visible.count() + more == len(_TAGS)
    expect(popup).to_be_hidden()

    row.locator(".row-tags-more").hover()

    expect(popup).to_be_visible()
    expect(popup.locator("a")).to_have_text(_TAGS)
    chips = row.locator(".row-tags").bounding_box()
    assert popup.bounding_box()["y"] >= chips["y"] + chips["height"] - 1

    popup.locator('a:text-is("foxtrot")').click()
    page.wait_for_load_state()
    expect(page.locator('.search-bar input[name="q"]')).to_have_value('tag:"foxtrot"')
    expect(page.locator(f"#pack-row-{ids[-1]}")).to_have_count(1)


def test_long_tag_names_keep_the_row_the_thumbnail_s_height(browser, list_server, tmp_path):
    """Found on one library's real names at 1280 px: four chips such as
    "Masters Of The Unicorns" stacked one per line and made a 114 px row
    of a 65 px list. The chips are clamped to two lines, and +N counts
    the ones that did not fit - at any window width."""
    base, ids = list_server
    names = ["Masters Of The Unicorns", "Lord of the Ridge", "Star Wars", "Steampunk", "Dinosaur"]
    conn = library_db.connect(tmp_path / "config")
    for name in names:
        library_db.add_tag_to_packs(conn, [ids[-2]], name, user_id=None)
    conn.close()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    row = page.locator(f"#pack-row-{ids[-2]}")

    for width in (1280, 1920, 1100):
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(300)  # the resize is debounced
        assert len(_row_heights(page)) == 1, (width, _row_heights(page))
        shown = row.locator(".row-tags-shown > a.pack-card-tag:visible").count()
        more = row.locator(".row-tags-more")
        hidden = int(more.inner_text().lstrip("+")) if more.is_visible() else 0
        assert shown >= 1 and shown + hidden == len(names), (width, shown, hidden)


def test_every_column_reads_left(browser, list_server):
    """The numbers and their headings too."""
    base, ids = list_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    _is_list(page)

    aligned = page.evaluate("""() => [...document.querySelectorAll(
        'table.pack-table th, table.pack-table th a, table.pack-table tbody tr[id^=pack-row-] td')]
        .map(el => getComputedStyle(el).textAlign)""")

    assert set(aligned) <= {"left", "start"}, set(aligned)


def test_three_ordinary_tags_share_one_line(browser, list_server, tmp_path):
    """Three short tags must not stand two on one line and one on the
    next. Three tag names that need more than that box, which the test
    checks rather than assumes - chip widths follow the monospace font,
    and a user's Windows fonts are not this machine's."""
    base, ids = list_server
    conn = library_db.connect(tmp_path / "config")
    for name in ("Alvaran", "Steampunk", "Dinosaur"):
        library_db.add_tag_to_packs(conn, [ids[-3]], name, user_id=None)
    conn.close()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    row = page.locator(f"#pack-row-{ids[-3]}")

    chips = row.locator(".row-tags-shown > a.pack-card-tag:visible")
    expect(chips).to_have_count(3)
    expect(row.locator(".row-tags-more")).to_be_hidden()
    boxes = [chips.nth(i).bounding_box() for i in range(3)]
    assert sum(b["width"] for b in boxes) > 160, "these three would fit a 10rem box: not the reported case"
    assert len({round(b["y"]) for b in boxes}) == 1, boxes
