"""The back button, on the pages whose URL htmx changes
(webui/htmx_history.py).

Before the fix each of these came back as the bare list htmx swaps into
the page - no header, no search box, no selection bar:
- going back more steps than htmx keeps snapshots for (ten);
- going back after leaving the page by any link, when the browser's HTTP
  cache held the list for that URL;
- any other miss, such as a page too big to snapshot, which is what
  emptying htmx's cache stands in for here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

_WORDS = ["arm", "leg", "head", "base", "sword", "shield", "cape", "helm", "boot", "belt", "bow", "axe"]


@pytest.fixture
def history_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Fantasy" / "Knight"
    dest.mkdir(parents=True)
    for word in _WORDS:
        (dest / f"{word}.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-knight", display_name="Knight", kind="single_archive", sources=["/stl_dl/knight.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id
    stop()


def _back_through_htmx(page) -> None:
    """Back, and wait for htmx to have put the page back. Without the wait
    the checks below would pass on the page from BEFORE the restore, which
    was whole - the failure only arrives when htmx swaps in the answer."""
    page.evaluate("""() => {
        window.__restored = false;
        document.addEventListener('htmx:historyRestore', () => { window.__restored = true; }, {once: true});
    }""")
    page.go_back()
    page.wait_for_function("() => window.__restored === true")


def _is_whole_page(page) -> None:
    expect(page.locator(".site-header")).to_have_count(1)
    expect(page.locator(".model-search input[name='q']")).to_have_count(1)
    expect(page.locator(".selection-bar")).to_have_count(1)


def _search(page, word) -> None:
    box = page.locator(".model-search input[name='q']")
    box.fill("")
    box.press_sequentially(word, delay=10)
    expect(page).to_have_url(f"{page.url.split('?')[0]}?q={word}")


def test_back_after_leaving_the_page_is_the_page(browser, history_server):
    base, pack_id = history_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    _search(page, "arm")
    page.click('a:text-is("« Back to packs")')
    page.wait_for_load_state()
    # A real navigation back: a new document, loaded before go_back returns.
    page.go_back()
    expect(page).to_have_url(f"{base}/packs/{pack_id}?q=arm")
    _is_whole_page(page)


def test_back_further_than_htmx_remembers_is_the_page(browser, history_server):
    base, pack_id = history_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    for word in _WORDS:
        _search(page, word)
    for word in reversed(_WORDS[:-1]):
        _back_through_htmx(page)
        expect(page).to_have_url(f"{base}/packs/{pack_id}?q={word}")
        _is_whole_page(page)
        expect(page.locator(".model-list .path-cell")).to_have_text([f"{word}.stl"])


def test_a_restore_with_nothing_kept_is_the_page(browser, history_server):
    base, pack_id = history_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    _search(page, "arm")
    page.evaluate("() => sessionStorage.removeItem('htmx-history-cache')")
    _back_through_htmx(page)
    expect(page).to_have_url(f"{base}/packs/{pack_id}")
    _is_whole_page(page)
    # And it works: a tick counts, a search swaps.
    page.locator("input.model-select").first.check()
    expect(page.locator(".selection-bar [data-selection-count]")).to_have_text("1")
    _search(page, "helm")
    expect(page.locator(".model-list .path-cell")).to_have_text(["helm.stl"])


def test_the_pack_list_comes_back_whole_too(browser, history_server):
    base, _ = history_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")
    page.locator(".search-bar input[name='q']").press_sequentially("Knight", delay=10)
    # By pattern: the search also carries `sort`, today twice (the box's own
    # hidden field and the filter row's) - not what this test is about.
    expect(page).to_have_url(re.compile(r"/packs\?q=Knight"))
    page.evaluate("() => sessionStorage.removeItem('htmx-history-cache')")
    _back_through_htmx(page)
    expect(page).to_have_url(f"{base}/packs")
    expect(page.locator(".site-header")).to_have_count(1)
    expect(page.locator(".dock")).to_have_count(1)
    expect(page.locator(".pack-card")).to_have_count(1)
