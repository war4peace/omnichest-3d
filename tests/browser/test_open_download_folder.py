"""Open download folder on the Import page's Prepare tab, in a real
browser: it stands beside Prepare, its answer comes under the two with
the page left as it was, and the job panel's last redraw, which draws
Prepare again, leaves it standing.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _precheck_config, _serve, login
from tests.browser.test_selection_open import _Helper

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

PREPARE = "#pipeline-actions button[type=submit]"
BUTTON = "button:has-text('Open download folder')"


@pytest.fixture
def prepare_tab(browser, tmp_path):
    config = _precheck_config(tmp_path)
    (config.stl_dl_path / "readme.odt").write_bytes(b"not a model")
    base, stop = _serve(config)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    helper = _Helper(
        base,
        config,
        helper={"version": "0.1.7", "platform": "windows", "kinds": ["open", "identify", "open_downloads"]},
        downloads={"root": str(config.stl_dl_path)},
    )
    page.goto(f"{base}/admin/import/prepare")
    yield page, helper
    helper.stop()
    page.close()
    stop()


def _beside_prepare(page) -> bool:
    prepare = page.locator(PREPARE).bounding_box()
    folder = page.locator(BUTTON).bounding_box()
    return folder["x"] > prepare["x"] + prepare["width"] and abs(folder["y"] - prepare["y"]) < 4


def test_the_button_opens_the_folder_and_outlives_a_prepare(prepare_tab):
    page, helper = prepare_tab
    assert _beside_prepare(page)
    page.click(PREPARE)
    expect(page.locator("#precheck-report")).to_contain_text("readme.odt", timeout=30_000)
    expect(page.locator(PREPARE)).to_be_enabled()
    expect(page.locator(BUTTON)).to_have_count(1)
    assert _beside_prepare(page)

    page.click(BUTTON)
    answer = page.locator("#downloads-status")
    expect(answer).to_contain_text("Opened the download folder in Explorer on WORKSHOP-PC.", timeout=15_000)
    assert [request["kind"] for request in helper.handled] == ["open_downloads"]
    expect(page.locator("#precheck-report")).to_contain_text("readme.odt")
