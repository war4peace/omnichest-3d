"""A project's colors on the pack page and the model's page, in a
browser: the column between the thumbnail and the 3D view, its list under
the pointer inside the window, in both themes. What each row holds is
tests/unit/test_project_colours.py's."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login
from tests.unit.test_project_colours import _bambu
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path):
    config = _config(tmp_path, free_space_floor_gb=0.0)
    pack = config.stl_out_path / "Animals" / "Flexi Goblin Cats"
    pack.mkdir(parents=True)
    _bambu(
        pack / "Flexi Goblin Cats_4x_X2D.3mf",
        ["#000000", "#D6001C", "#FFFFFF"],
        types=["PETG"] * 3,
        names=["Bambu PETG Basic @BBL X2D 0.4 nozzle"] * 3,
        objects={1: {"filament": 1, "parts": [{"paint": ("8",)}]}},
    )
    _bambu(
        pack / "Ozzy Orbourne by tinker3d BAMBU.3mf",
        ["#F5547C", "#D1D3D5", "#FFFFFF", "#F7C695", "#000000", "#C12E1F", "#402E1E"],
        objects={n: {"filament": n, "parts": [{}]} for n in range(1, 8)},
    )
    _bambu(pack / "Owl_Earrings_X2D.3mf", ["#482960"])
    reconcile_library(config, folder_id=None)
    generate_missing_thumbnails(config)
    conn = library_db.connect(config.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
        ids = {row[1]: row[0] for row in conn.execute("SELECT id, relative_path FROM models")}
    finally:
        conn.close()
    base, stop = _serve(config)
    yield base, pack_id, ids
    stop()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_colour_column_and_its_list(browser, served, theme):
    base, pack_id, ids = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    page.evaluate(f"document.documentElement.dataset.theme = '{theme}'")

    # Every row has the heading's cells, the column right after the thumbnail.
    heads = page.locator("table.model-list thead th")
    assert heads.nth(2).get_attribute("class") == "colour-col"
    for row in page.locator("table.model-list tbody tr").all():
        assert row.locator("> td").count() == heads.count()

    cats = page.locator(f"#model-{ids['Flexi Goblin Cats_4x_X2D.3mf']}")
    assert cats.locator(".colours-mark .colour-swatch").count() == 2
    ozzy = page.locator(f"#model-{ids['Ozzy Orbourne by tinker3d BAMBU.3mf']}")
    assert ozzy.locator(".colours-mark .colour-wheel").count() == 1
    assert page.locator(f"#model-{ids['Owl_Earrings_X2D.3mf']} .colours-mark").count() == 0

    listed = page.locator(f"#colours-{ids['Ozzy Orbourne by tinker3d BAMBU.3mf']}")
    expect(listed).to_be_hidden()
    ozzy.locator(".colours-mark").hover()
    expect(listed).to_be_visible()
    expect(listed).to_contain_text("#402E1E")
    box = listed.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 1280
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280

    # The keyboard reaches it too; the click opens the pop-up
    # (tests/browser/test_colour_matches.py), and the model's page lists
    # them.
    page.mouse.move(1275, 5)
    cats.locator(".colours-mark").focus()
    expect(page.locator(f"#colours-{ids['Flexi Goblin Cats_4x_X2D.3mf']}")).to_contain_text("Bambu PETG Basic")
    page.goto(f"{base}/packs/{pack_id}/models/{ids['Flexi Goblin Cats_4x_X2D.3mf']}/view")
    expect(page.locator(".model-colours tbody tr")).to_have_count(2)
    expect(page.locator(".model-colours")).to_contain_text("#D6001C")
