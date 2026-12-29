"""The pack page's selection, in a real browser (architecture.md, "A selection").

What only a browser can show: the ticks are kept by the page's script
(base.html), and the list they sit in is swapped out from under them by
every search, folder click and scrolled-in chunk. So a tick has to come
back on each row that returns, and the ones no longer on screen have to
reach the server anyway - for a plain submit, and for a request htmx
makes, which never fires one.

A small page size, so a seven-model pack arrives in chunks the way a big
one does.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import routes_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

_KIT = ["a/one.stl", "a/two.stl", "a/three.stl", "b/four.stl", "b/five.stl", "b/six.stl", "b/seven.stl"]


def _pack(config, name: str, files: list[str]) -> tuple[int, dict[str, int]]:
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / name
    for rel in files:
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"content of {rel}".encode())
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    return pack_id, models


@pytest.fixture
def selection_server(tmp_path, monkeypatch):
    monkeypatch.setattr(routes_library, "MODEL_PAGE_SIZE", 3)
    config = _config(tmp_path)
    kit, models = _pack(config, "kit", _KIT)
    other, _ = _pack(config, "other", ["lone.stl"])
    base, stop = _serve(config)
    yield {"base": base, "kit": kit, "other": other, "models": models}
    stop()


def _box(page, model_id: int):
    return page.locator(f'input.model-select[value="{model_id}"]')


def _count(page) -> str:
    return page.locator(".selection-bar [data-selection-count]").inner_text()


def _all_rows_loaded(page, n: int) -> None:
    """Scrolls until every chunk has arrived: the sentinel only fires
    once it is on screen."""
    for _ in range(20):
        if page.locator("input.model-select").count() >= n:
            return
        page.mouse.wheel(0, 2000)
        page.wait_for_timeout(150)
    raise AssertionError("the list never finished loading")


def test_ticks_survive_searches_folders_chunks_and_leaving_the_pack(browser, selection_server):
    s = selection_server
    base, kit, models = s["base"], s["kit"], s["models"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{kit}")
    assert _count(page) == "0"
    assert page.locator(".selection-bar button[type=submit]", has_text="Download selected").is_disabled()

    _box(page, models["a/one.stl"]).check()
    assert _count(page) == "1"

    # A search swaps the list: a/one.stl goes, b/five.stl comes.
    # Typed, not filled: the box searches on keyup.
    page.locator('.model-search input[name="q"]').press_sequentially("five")
    page.wait_for_function("() => document.querySelectorAll('input.model-select').length === 1")
    _box(page, models["b/five.stl"]).check()
    assert _count(page) == "2"

    # A folder swaps it again, and the first tick is back on its row.
    page.goto(f"{base}/packs/{kit}")
    page.click('.folder-children a:text-is("a")')
    # The first chunk of the whole pack is three rows too, so wait for the
    # folder itself - and let the tick be re-applied, which happens once
    # htmx has settled the swap.
    expect(page.locator(".crumb-current")).to_have_text("a")
    expect(_box(page, models["a/one.stl"])).to_be_checked()
    assert _count(page) == "2"

    # Rows that arrive by scrolling come back ticked too.
    page.goto(f"{base}/packs/{kit}")
    _all_rows_loaded(page, len(_KIT))
    expect(_box(page, models["b/five.stl"])).to_be_checked()
    expect(_box(page, models["b/six.stl"])).not_to_be_checked()

    # Another pack's page has a selection of its own.
    page.goto(f"{base}/packs/{s['other']}")
    assert _count(page) == "0"
    page.goto(f"{base}/packs/{kit}")
    assert _count(page) == "2"


def test_the_zip_holds_the_ticks_that_are_not_on_screen(browser, selection_server):
    s = selection_server
    base, kit, models = s["base"], s["kit"], s["models"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{kit}?folder=a")
    _box(page, models["a/two.stl"]).check()
    page.goto(f"{base}/packs/{kit}?folder=b")
    _box(page, models["b/seven.stl"]).check()
    assert not _box(page, models["a/two.stl"]).count()  # not on this page

    with page.expect_download() as download:
        page.click('.selection-bar button:has-text("Download selected")')
    data = Path(download.value.path()).read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert zf.namelist() == ["kit/a/two.stl", "kit/b/seven.stl"]
    assert download.value.suggested_filename == "kit - 2 selected.zip"
    # Downloading does not spend the selection; Clear does.
    assert _count(page) == "2"
    page.click(".selection-bar [data-selection-clear]")
    assert _count(page) == "0"
    expect(_box(page, models["b/seven.stl"])).not_to_be_checked()


def test_a_spent_pack_list_selection_leaves_a_packs_ticks_alone(browser, selection_server):
    """A merge, the cover queue and the rename walk land on a pack page
    with ?selection=clear - which is about the dock, not this page."""
    s = selection_server
    base, kit, models = s["base"], s["kit"], s["models"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{kit}")
    _box(page, models["a/one.stl"]).check()
    page.evaluate("() => sessionStorage.setItem('omnichest.selection', JSON.stringify(['1']))")

    page.goto(f"{base}/packs/{kit}?selection=clear")

    expect(_box(page, models["a/one.stl"])).to_be_checked()
    assert page.evaluate("() => sessionStorage.getItem('omnichest.selection')") is None
    assert "selection=clear" not in page.url


def test_the_bar_stays_on_screen_and_a_tick_moves_nothing(browser, selection_server):
    s = selection_server
    base, kit, models = s["base"], s["kit"], s["models"]
    page = browser.new_page(viewport={"width": 1280, "height": 420})
    login(page, base)
    page.goto(f"{base}/packs/{kit}")
    _all_rows_loaded(page, len(_KIT))

    file_column = page.locator(".model-list th:text-is('File')")
    before = file_column.bounding_box()
    _box(page, models["a/one.stl"]).check()
    assert file_column.bounding_box() == before

    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(100)
    bar = page.locator(".selection-bar").bounding_box()
    assert abs(bar["y"]) < 1, bar
    # And it is opaque: the row under it is not what is drawn there.
    top = page.evaluate("() => document.elementFromPoint(640, 5).closest('.list-head') !== null")
    assert top


def test_the_pack_lists_dock_still_carries_packs_filtered_away(browser, selection_server):
    """The dock's hidden fields are kept in step now rather than added on
    submit, so this is the old behaviour through the new code."""
    s = selection_server
    base = s["base"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    page.locator(f'input.pack-select[value="{s["kit"]}"]').check()
    page.locator('.search-bar input[name="q"]').press_sequentially("other")
    page.wait_for_function("() => document.querySelectorAll('input.pack-select').length === 1")
    page.locator(f'input.pack-select[value="{s["other"]}"]').check()
    assert page.locator(".dock [data-selection-count]").inner_text() == "2"

    page.click('.dock button:has-text("Favorite")')
    page.wait_for_load_state("networkidle")
    page.goto(f"{base}/packs?q=fav%3Ayes")
    assert page.locator(".pack-card").count() == 2
