"""Coming back to a pack list puts the reader back where they were in
it.

"Back to packs" returns to the place in the list, not to its top. The
link is a link to the list's address, so the server draws its first
page, at the top. Only a browser keeps a place, scrolls, and follows the
link, so every one of these is a browser test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: Six grid pages of 24 and three list pages of 50.
_PACKS = 130


@pytest.fixture
def place_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    for n in range(_PACKS):
        name = f"pack {n:03d}"
        dest = Path(config.stl_out_path) / "Fantasy" / name
        dest.mkdir(parents=True)
        (dest / "model.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{n}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{n}.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        library_db.record_accepted_unit(conn, f"run-{n}", record, scan_pack(dest))
    conn.close()
    base, stop = _serve(config)
    yield base
    stop()


def _packs(page):
    return page.locator("#library [data-pack]")


def _scroll_until(page, count: int) -> None:
    """Scrolls to the end until `count` packs are on the page."""
    for _ in range(20):
        if _packs(page).count() >= count:
            return
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(250)
    raise AssertionError(f"only {_packs(page).count()} packs after scrolling")


def _put_at(page, nth: int, top: int) -> tuple[str, int]:
    """Scrolls the `nth` pack to `top` px from the top of the window; its
    id and where it stands."""
    pack = _packs(page).nth(nth)
    page.evaluate(
        "([el, top]) => window.scrollBy(0, el.getBoundingClientRect().top - top)",
        [pack.element_handle(), top],
    )
    page.wait_for_timeout(100)
    return pack.get_attribute("data-pack"), round(pack.bounding_box()["y"])


def _top_of(page, pack_id: str) -> int:
    return round(page.locator(f'#library [data-pack="{pack_id}"]').bounding_box()["y"])


def _chunks_asked(page) -> list[str]:
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url) if "chunk=1" in request.url else None)
    return asked


def _settled(page) -> None:
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(150)


def test_back_to_packs_returns_to_the_place_in_the_grid(browser, place_server):
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    _scroll_until(page, 24 * 4)
    pack_id, top = _put_at(page, 80, 300)
    drawn = _packs(page).count()

    page.click(f'#library [data-pack="{pack_id}"] .pack-card-link')
    page.wait_for_load_state()
    asked = _chunks_asked(page)
    page.click('a:text-is("« Back to packs")')
    _settled(page)

    assert _packs(page).count() == drawn
    assert abs(_top_of(page, pack_id) - top) <= 2
    # Every page the reader had scrolled through, in one answer.
    assert len(asked) == 1 and f"pages={drawn // 24 - 1}" in asked[0]


def test_back_to_packs_returns_to_the_place_in_the_list(browser, place_server):
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    _scroll_until(page, 100)
    pack_id, top = _put_at(page, 70, 420)

    page.click(f'#library [data-pack="{pack_id}"] .pack-name-cell a')
    page.wait_for_load_state()
    page.click('a:text-is("« Back to packs")')
    _settled(page)

    assert _packs(page).count() >= 100
    assert abs(_top_of(page, pack_id) - top) <= 2


def test_back_and_a_reload_return_to_the_place(browser, place_server):
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    _scroll_until(page, 24 * 3)
    pack_id, top = _put_at(page, 60, 250)

    page.click(f'#library [data-pack="{pack_id}"] .pack-card-link')
    page.wait_for_load_state()
    page.go_back()
    _settled(page)
    assert abs(_top_of(page, pack_id) - top) <= 2

    page.reload()
    _settled(page)
    assert abs(_top_of(page, pack_id) - top) <= 2


def test_the_header_title_opens_the_list_at_the_top(browser, place_server):
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    _scroll_until(page, 24 * 3)
    pack_id, _ = _put_at(page, 60, 250)
    page.click(f'#library [data-pack="{pack_id}"] .pack-card-link')
    page.wait_for_load_state()

    page.click(".site-header h1 a")
    _settled(page)

    assert page.evaluate("window.scrollY") == 0
    assert _packs(page).count() == 24


def test_a_pack_gone_from_the_list_hands_the_place_to_the_next_in_sight(browser, place_server):
    """The pack at the top of the window may be the one the reader went
    on to delete: the next one in sight is put where it stood."""
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs?view=list")
    _scroll_until(page, 100)
    _put_at(page, 60, 300)
    second = _packs(page).nth(61)
    second_id, second_top = second.get_attribute("data-pack"), round(second.bounding_box()["y"])
    page.click(f'#library [data-pack="{second_id}"] .pack-name-cell a')
    page.wait_for_load_state()
    # As if the first pack in sight had been deleted.
    page.evaluate(
        """() => {
          const place = JSON.parse(sessionStorage.getItem('omnichest.place'));
          place.anchors[0].pack = '999999';
          sessionStorage.setItem('omnichest.place', JSON.stringify(place));
        }"""
    )

    page.click('a:text-is("« Back to packs")')
    _settled(page)

    assert abs(_top_of(page, second_id) - second_top) <= 2


def test_another_list_opens_at_the_top(browser, place_server):
    """The place belongs to the list it was kept for: the pack page's tag
    or category link opens another list, at its top."""
    base = place_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    _scroll_until(page, 24 * 3)
    pack_id, _ = _put_at(page, 60, 250)
    page.click(f'#library [data-pack="{pack_id}"] .pack-card-link')
    page.wait_for_load_state()

    page.goto(f"{base}/packs?q=pack")
    _settled(page)

    assert page.evaluate("window.scrollY") == 0


def test_a_window_the_first_page_does_not_fill_asks_for_the_pages_once(browser, place_server):
    """On a wide screen the first 24 cards end above the bottom of the
    window, and the sentinel after them asks for page 2 as the page
    loads. Coming back, it is told the missing pages before htmx wires
    it, so page 2 is not asked for twice and drawn twice."""
    base = place_server
    page = browser.new_page(viewport={"width": 2560, "height": 1400})
    login(page, base)
    page.goto(f"{base}/packs")
    _settled(page)
    # The case itself: the sentinel asked as the page loaded.
    assert _packs(page).count() > 24
    _scroll_until(page, 24 * 5)
    pack_id, top = _put_at(page, 100, 400)
    drawn = _packs(page).count()
    page.click(f'#library [data-pack="{pack_id}"] .pack-card-link')
    page.wait_for_load_state()
    asked = _chunks_asked(page)

    page.click('a:text-is("« Back to packs")')
    _settled(page)

    ids = [pack.get_attribute("data-pack") for pack in _packs(page).all()]
    assert len(ids) == len(set(ids)) >= drawn
    assert abs(_top_of(page, pack_id) - top) <= 2
    assert sum("pages=" in url for url in asked) == 1
