"""A page a browser opens and the server refuses is a page of the
tool's: a refresh of the page of a pack just deleted must not show
`{"detail":"No such pack"}` alone."""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def test_a_deleted_packs_page_is_a_page_of_the_tools_with_a_way_back(browser, live_server):
    base, pack_id, _model_id = live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)

    answer = page.goto(f"{base}/packs/{pack_id + 1000}")

    assert answer.status == 404
    expect(page).to_have_title("Page not found - OmniChest 3D")
    expect(page.locator("main h2")).to_have_text("Page not found")
    expect(page.locator("main")).to_contain_text("No such pack. It may have been deleted, or the address is wrong.")
    expect(page.locator(".site-menu-button")).to_be_visible()
    page.get_by_role("link", name="Back to the library").click()
    expect(page).to_have_url(f"{base}/packs")
    page.close()
