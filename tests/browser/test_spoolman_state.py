"""Whether Spoolman answers, beside its address on Admin → Settings: a
tick with its counts behind it, or a cross with the reason, and the (i)
beside either. What each says is tests/unit/test_webui_spoolman.py's."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_tick_the_cross_and_the_fields(browser, tmp_path, fake_spoolman, monkeypatch, theme):
    monkeypatch.delenv("OMNICHEST_SPOOLMAN_URL", raising=False)
    server = fake_spoolman()
    base, stop = _serve(_config(tmp_path, free_space_floor_gb=0.0, spoolman_url=server.url))
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=theme)
        login(page, base)
        page.goto(f"{base}/admin/settings")
        row = page.locator("#setting-spoolman")
        tick = row.get_by_role("button", name="Spoolman answers")
        about = row.get_by_role("button", name="About Spoolman's address")
        expect(tick).to_have_text("✓")
        said = row.locator("#spoolman-answer")
        expect(said).to_be_hidden()
        tick.hover()
        expect(said).to_contain_text("Spoolman 0.27.1")
        expect(said).to_be_visible()
        page.screenshot(path=str(tmp_path / f"tick-{theme}.png"))
        # Both marks are on the box's own line.
        box, mark, i = (x.bounding_box() for x in (row.get_by_role("textbox"), tick, about))
        assert box["y"] < mark["y"] < box["y"] + box["height"] and abs(mark["y"] - i["y"]) < 1

        row.get_by_role("button", name="Add the missing fields").click()
        expect(row.locator("#spoolman-fields")).to_contain_text("Added Color family")
        expect(row.get_by_role("button", name="Add the missing fields")).to_have_count(0)
        about.hover()
        expect(row.locator("#setting-spoolman-help")).to_contain_text("Fields already added: Color family")
        page.screenshot(path=str(tmp_path / f"about-{theme}.png"))

        server.stop()
        page.reload()
        cross = row.get_by_role("button", name="Spoolman is not available")
        expect(cross).to_have_text("✕")
        cross.hover()
        expect(said).to_have_text("Spoolman does not answer at this address.")
        page.screenshot(path=str(tmp_path / f"cross-{theme}.png"))

        # With no address there is nothing to ask, and the (i) stays.
        row.get_by_role("textbox").fill("")
        row.get_by_role("textbox").press("Enter")
        expect(cross).to_have_count(0)
        expect(about).to_be_visible()
    finally:
        stop()
