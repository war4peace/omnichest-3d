"""An Unrecognized item on the Import page, in a browser: Delete… in its
Description, with a (?) beside it whose text stays inside the window, and
a pop-up showing the file's name and size whose button deletes it. What
each says is tests/unit/test_webui_held_deletions.py's.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _precheck_config, _serve, login

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

STRAY = "NV Miniatures August 2026.part1_7"


@pytest.fixture
def served(tmp_path):
    config = _precheck_config(tmp_path)
    (config.stl_dl_path / STRAY).write_bytes(b"nothing any format starts with " * 40)
    base, stop = _serve(config)
    yield base, config
    stop()


def _prepared(page, base):
    page.goto(f"{base}/admin/import")
    page.click('#pipeline-actions button:has-text("Prepare")')
    row = page.locator("tr", has_text=STRAY)
    expect(row).to_be_visible(timeout=15000)
    return row


@pytest.mark.parametrize("width", [1280, 1920])
def test_its_help_mark_opens_inside_the_window(browser, served, width):
    base, _config = served
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, base)
    row = _prepared(page, base)

    mark = row.locator(".help-mark")
    text = page.locator("#" + mark.get_attribute("aria-describedby"))
    expect(text).to_be_hidden()
    mark.hover()
    expect(text).to_be_visible()
    expect(text).to_contain_text(
        "The run ignores the file, which stays in the download folder until it's deleted or moved elsewhere."
    )
    box = text.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    page.close()


def test_delete_opens_its_pop_up_and_deletes_it(browser, served):
    base, config = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    row = _prepared(page, base)

    row.locator("a:has-text('Delete…')").click()
    expect(page.locator(".modal-title")).to_have_text(f"Delete “{STRAY}”?")
    summary = page.locator(".modal .delete-summary")
    expect(summary).to_contain_text(STRAY)
    expect(summary).to_contain_text("1.24 KB")
    page.locator('.modal button.danger:text-is("Delete")').click()

    # Said by the cell's own answer, or by the page drawn after it.
    expect(page.locator("tr", has_text=STRAY)).to_contain_text("Deleted", timeout=15000)
    assert not (config.stl_dl_path / STRAY).exists()
    page.close()
