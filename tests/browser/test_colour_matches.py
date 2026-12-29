"""The colours pop-up in a browser: opened from the pack page's colour
column, its pick boxes, whose lines start with each filament's colour
square, chosen with the mouse and the keys, the triangle and its
reasons, the Material box, and the model's page, in both themes at 1280
px. What each holds is tests/unit/test_colour_matches.py's."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from tests.unit.test_filaments import _filament, _spool
from tests.unit.test_project_colours import _bambu
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

CATS = "Flexi Goblin Cats_4x_X2D.3mf"


@pytest.fixture
def served(tmp_path, fake_spoolman, monkeypatch):
    monkeypatch.delenv("OMNICHEST_SPOOLMAN_URL", raising=False)
    server = fake_spoolman()
    stock = [
        _filament(1, "Basic Black", colour="000000", material="PETG"),
        _filament(2, "Basic Red", colour="D6001C", material="PETG"),
        _filament(3, "Silk+ Candy Red", colour="C12E1F", material="PLA"),
        _filament(4, "Basic Orange", colour="FF6A13", material="PETG"),
        _filament(5, "Translucent Clear", colour="FFFFFF33", material="PETG"),
        _filament(6, "Jade White", colour="FFFFFF", material="PLA"),
    ]
    server.filaments = stock
    server.spools = [_spool(10 + n, record) for n, record in enumerate(stock)]
    config = _config(tmp_path, free_space_floor_gb=0.0, spoolman_url=server.url)
    pack = config.stl_out_path / "Animals" / "Flexi Goblin Cats"
    pack.mkdir(parents=True)
    _bambu(
        pack / CATS,
        ["#000000", "#D6001C", "#FFFFFF"],
        types=["PETG"] * 3,
        names=["Bambu PETG Basic @BBL X2D 0.4 nozzle"] * 3,
        objects={1: {"filament": 1, "parts": [{"paint": ("8",)}]}},
    )
    reconcile_library(config, folder_id=None)
    generate_missing_thumbnails(config)
    conn = library_db.connect(config.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
        model_id = conn.execute("SELECT id FROM models").fetchone()[0]
    finally:
        conn.close()
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


def _inside(box):
    return box["x"] >= 0 and box["y"] >= 0 and box["x"] + box["width"] <= 1280 and box["y"] + box["height"] <= 900


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_pop_up_and_its_pick_boxes(browser, served, theme):
    base, pack_id, model_id = served
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=theme)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")

    page.locator(f"#model-{model_id} .colours-mark").click()
    modal = page.locator(".modal")
    expect(modal.locator(".modal-title")).to_have_text(f"Colors of {CATS}")
    expect(modal.locator(".colour-matches-table tbody tr")).to_have_count(2)
    assert _inside(modal.locator(".modal-panel").bounding_box())
    # The select stays in the form, hidden; the box shows the pick.
    expect(modal.locator("select[data-colour-pick]").first).to_be_hidden()
    box = page.locator("#colour-matches-pick-2-box")
    expect(box).to_contain_text("Bambu Lab Basic Red")

    # Its list: a heading, then each line's colour square first.
    box.click()
    listed = page.locator("#colour-matches-pick-2-list")
    expect(listed).to_be_visible()
    assert _inside(listed.bounding_box())
    options = listed.locator('[role="option"]')
    assert options.count() == 7
    expect(options.nth(0)).to_have_text("No pick")
    for n in range(1, 7):
        assert "filament-swatch" in options.nth(n).locator("> :first-child").get_attribute("class")
    expect(options.nth(1).locator(".colour-pick-warn")).to_have_text("")
    expect(options.nth(2).locator(".colour-pick-warn")).to_have_text("⚠")
    assert listed.locator(".is-translucent").count() == 1

    # Escape closes the list, not the pop-up; the keys choose a line, and
    # the form drawn again keeps the box focused.
    page.keyboard.press("Escape")
    expect(listed).to_be_hidden()
    expect(modal).to_be_visible()
    box.focus()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    warning = modal.locator(".pick-warning")
    expect(warning).to_have_count(1)
    expect(page.locator("#colour-matches-pick-2-box")).to_be_focused()
    expect(page.locator("#colour-matches-pick-2-box")).to_contain_text("Silk+ Candy Red")
    warning.locator(".help-mark").hover()
    reasons = warning.locator(".help-text")
    expect(reasons).to_contain_text("PLA may not bond well with the PETG it is printed together with.")
    assert _inside(reasons.bounding_box())

    # Another material makes the picks again in it.
    modal.locator("#colour-matches-material-1").select_option(label="PLA, PLA+, Silk")
    expect(page.locator("#colour-matches-pick-2-box")).to_contain_text("Silk+ Candy Red")
    expect(modal.locator(".pick-warning")).to_have_count(0)
    expect(page.locator("#colour-matches-pick-1-box")).to_contain_text("No pick")

    # The mouse chooses too.
    page.locator("#colour-matches-pick-1-box").click()
    page.locator("#colour-matches-pick-1-list").get_by_text("Bambu Lab Basic Black").click()
    expect(page.locator("#colour-matches-pick-1-box")).to_contain_text("Basic Black")
    expect(modal.locator(".pick-warning")).to_have_count(1)

    page.keyboard.press("Escape")
    expect(modal).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280
    assert errors == []


def test_the_model_page_shows_the_same_and_its_boxes_draw_it_in_place(browser, served):
    base, pack_id, model_id = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")

    section = page.locator("#colours")
    expect(section.locator(".colour-pick-button")).to_have_count(2)
    page.locator("#colour-matches-pick-1-box").click()
    page.locator("#colour-matches-pick-1-list").get_by_text("No pick").click()
    expect(page.locator("#colour-matches-pick-1-box")).to_have_text("No pick")
    expect(section.locator(".colour-pick-spools")).to_have_count(1)
    assert page.url.endswith(f"/packs/{pack_id}/models/{model_id}/view")
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_colour_templates_in_the_pop_up(browser, served, theme):
    """Save as template, Printed with its date, Use, and Delete… asking in
    its row first, the pop-up drawn again in place each time."""
    base, pack_id, model_id = served
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=theme)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    page.locator(f"#model-{model_id} .colours-mark").click()
    modal = page.locator(".modal")
    rows = modal.locator(".colour-template-list > li")
    expect(rows).to_have_count(1)
    expect(rows.nth(0)).to_contain_text("As designed")

    # A pick not recommended, saved under a name, then one as recommended.
    page.locator("#colour-matches-pick-2-box").click()
    page.locator("#colour-matches-pick-2-list").get_by_text("Bambu Lab Basic Orange").click()
    expect(modal.locator(".colour-matches-pick .pick-warning")).to_have_count(1)
    modal.locator("#colour-template-name").fill("Ghost cat")
    modal.get_by_role("button", name="Save as template").click()
    expect(rows).to_have_count(2)
    expect(rows.nth(1)).to_contain_text("Ghost cat")
    rows.nth(1).locator(".help-mark").hover()
    reasons = rows.nth(1).locator(".help-text")
    expect(reasons).to_contain_text("Bambu Lab Basic Orange: Not close")
    assert _inside(reasons.bounding_box())
    page.mouse.move(5, 5)
    rows.nth(0).get_by_role("link", name="Use the file's own colors").click()
    expect(page.locator("#colour-matches-pick-2-box")).to_contain_text("Basic Red")
    modal.get_by_role("button", name="Save as template").click()
    expect(rows).to_have_count(3)
    expect(rows.nth(2)).to_contain_text("Basic Black + Basic Red")

    # Printed, ticked, keeps its date; Use brings the ghost cat back.
    rows.nth(2).get_by_label("Printed").check()
    expect(rows.nth(2).locator("time")).to_have_count(1)
    expect(rows.nth(2).get_by_label("Printed")).to_be_checked()
    rows.nth(1).get_by_role("link", name="Use Ghost cat").click()
    expect(page.locator("#colour-matches-pick-2-box")).to_contain_text("Basic Orange")

    # Delete… asks in the row; Keep it keeps it, Delete deletes it.
    rows.nth(1).get_by_role("link", name="Delete Ghost cat").click()
    expect(modal.locator(".colour-template-delete")).to_contain_text("Delete this template?")
    modal.get_by_role("link", name="Keep it").click()
    expect(modal.locator(".colour-template-delete")).to_have_count(0)
    rows.nth(1).get_by_role("link", name="Delete Ghost cat").click()
    modal.locator(".colour-template-delete").get_by_role("button", name="Delete").click()
    expect(rows).to_have_count(2)
    expect(modal).to_be_visible()
    assert _inside(modal.locator(".modal-panel").bounding_box())

    # The file is marked printed with its template.
    page.keyboard.press("Escape")
    page.reload()
    expect(page.locator(f"#model-{model_id} .printed-cell")).to_contain_text("successful")
    assert errors == []
