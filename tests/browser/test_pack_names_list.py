"""The Pack names card and the list its count opens in another tab: a
name typed there redraws the card, and one still being typed as the tab
closes is saved too."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve
from tests.unit.test_pack_names_step import MODELS, _names_client, _names_config, _to_names

sync_api = pytest.importorskip("playwright.sync_api")

WIZARD = f"/admin/libraries/add/{MODELS}"
NAMES = f"/admin/libraries/{MODELS}/names"
#: The pack the rules would rename to a name another pack has: it keeps
#: its own, so a name typed for it is one more pack to rename.
KEPT = 'input[aria-label="New name for Hollow Kettle (2)"]'


@pytest.fixture
def tabs(tmp_path, browser):
    """A browser logged in to a server whose Models is at its Pack names."""
    config = _names_config(tmp_path)
    for client in _names_client(config):
        _to_names(client)
    base, stop = _serve(config)
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.goto(f"{base}/login")
    page.fill('input[name="display_name"]', "owner")
    page.fill('input[name="password"]', "testpass123")
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")
    yield base, page
    context.close()
    stop()


def _open_the_list(base, page, card):
    page.goto(base + card)
    sync_api.expect(page.locator(".pack-names-outcome")).to_contain_text("2 packs will be renamed.")
    with page.expect_popup() as opened:
        page.click(".pack-names-outcome a")
    opened.value.wait_for_load_state("networkidle")
    return opened.value


def _says_three(page):
    sync_api.expect(page.locator(".pack-names-outcome")).to_contain_text("3 packs will be renamed.")
    sync_api.expect(page.get_by_role("button", name="Rename 3 packs")).to_be_visible()


@pytest.mark.parametrize("card", [WIZARD, NAMES], ids=["wizard", "own page"])
def test_a_name_saved_on_the_list_redraws_the_card_in_the_other_tab(tabs, card):
    base, page = tabs
    listed = _open_the_list(base, page, card)

    listed.fill(KEPT, "Hollow Kettle Second")
    listed.press(KEPT, "Tab")

    _says_three(page)
    assert page.get_by_role("button", name="Skip").count() == (1 if card == WIZARD else 0)


@pytest.mark.parametrize("card", [WIZARD, NAMES], ids=["wizard", "own page"])
def test_a_name_still_being_typed_is_saved_as_the_tab_closes(tabs, card):
    base, page = tabs
    listed = _open_the_list(base, page, card)

    listed.fill(KEPT, "Hollow Kettle Second")
    listed.close(run_before_unload=True)

    _says_three(page)
    page.goto(f"{base}{NAMES}/list")
    sync_api.expect(page.locator(KEPT)).to_have_value("Hollow Kettle Second")
