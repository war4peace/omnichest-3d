"""*Merge…* on the Categories page in a browser: what is ticked is counted and
stays ticked while the table is drawn in another order, the pop-up warns as a name
that exists is typed, in *Rename…* too, a folder not in the library yet becomes a
pack where its box is ticked, and the page shows how far the merge is and what it
did. What the pop-up says is tests/unit/test_webui_merge_categories.py's.
"""

from __future__ import annotations

import threading

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution import content_index, merge_categories
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def server(config):
    packs = (
        ("Lamps", "Sun"), ("Lanterns", "Moon"), ("Lanterns", "Sun"), ("Light", "Star"), ("Light", "Sun"),
        ("Toys", "Robot"), ("_UNSORTED", "Loose"),
    )
    for category, pack in packs:
        folder = config.stl_out_path / category / pack
        folder.mkdir(parents=True)
        (folder / "a.stl").write_bytes(b"\0" * 1000)
    reconcile_library(config)
    content_index.index_library(config)
    base, stop = _serve(config)
    yield base
    stop()


@pytest.fixture
def page(browser, server):
    context = browser.new_context(viewport={"width": 1280, "height": 800}, base_url=server)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    login(page, server)
    page.goto("/admin/categories")
    yield page
    context.close()
    assert errors == []


def _tick(page, *names):
    for name in names:
        page.get_by_label(f"Select {name}", exact=True).check()


def _popup(page, *names):
    _tick(page, *names)
    page.get_by_role("button", name="Merge…").click()
    return page.get_by_role("dialog")


def _places(config) -> set[str]:
    conn = library_db.connect(config.database_path)
    try:
        return {"/".join(row[0].split("/")[-2:]) for row in conn.execute("SELECT stl_out_path FROM packs")}
    finally:
        conn.close()


def test_two_ticked_or_unsorted_alone_can_be_merged(page):
    merge, said = page.get_by_role("button", name="Merge…"), page.locator("#ticked-categories")
    untick = page.get_by_role("button", name="Deselect all")
    expect(merge).to_be_disabled()
    expect(said).to_have_text("Select two or more categories to merge them.")
    expect(untick).to_be_hidden()
    _tick(page, "Lamps")
    expect(said).to_have_text("1 category selected. Select one more to merge them.")
    expect(merge).to_be_disabled()
    _tick(page, "Lanterns")
    expect(said).to_have_text("2 categories selected, 3 packs.")
    expect(merge).to_be_enabled()

    # Another order and other numbers keep them, and count packs still.
    page.locator("label[for=show-space]").click()
    expect(page.locator("#show-space")).to_be_checked()
    page.get_by_role("link", name="Total").click()
    expect(page.get_by_role("link", name="Total ↓")).to_be_visible()
    expect(said).to_have_text("2 categories selected, 3 packs.")
    expect(page.get_by_label("Select Lanterns")).to_be_checked()
    expect(page.locator("tr.is-ticked")).to_have_count(2)
    expect(merge).to_be_enabled()

    untick.click()
    expect(page.locator(".cat-table input:checked")).to_have_count(0)
    expect(merge).to_be_disabled()
    _tick(page, "_UNSORTED")
    expect(said).to_have_text("1 category selected, 1 pack.")
    expect(merge).to_be_enabled()


def test_the_popup_answers_as_the_name_is_typed(page):
    popup = _popup(page, "Lamps", "Lanterns")
    box = popup.get_by_label("Into")
    expect(popup).to_contain_text("Merge 2 categories")
    expect(box).to_be_focused()
    # An empty box is the browser's to refuse.
    popup.get_by_role("button", name="Merge").click()
    expect(box).to_be_focused()
    popup.get_by_label("Lamps", exact=True).uncheck()
    box.press_sequentially("light", delay=30)
    expect(popup).to_contain_text("“Light” already exists. These 3 packs will join its 2 packs.")
    expect(popup).to_contain_text("2 packs get a longer name")
    expect(popup).to_contain_text("Sun → Sun (Lanterns)")
    expect(popup.get_by_role("button", name="Merge 3 packs")).to_be_enabled()
    # A box unticked stays so as the pop-up is drawn again.
    expect(popup.get_by_label("Lamps", exact=True)).not_to_be_checked()
    expect(popup.get_by_label("Lanterns", exact=True)).to_be_checked()
    popup.get_by_role("link", name="Cancel").click()
    expect(popup).to_have_count(0)
    expect(page.locator("#ticked-categories")).to_have_text("2 categories selected, 3 packs.")


def test_a_merge_shows_how_far_it_is_and_what_it_did(page, config, monkeypatch):
    began, go = threading.Event(), threading.Event()
    really = merge_categories.library_moves.move

    def waits(source, target, config_path):
        if source.parent.name == "Lamps":
            began.set()
            assert go.wait(30)
        really(source, target, config_path)

    monkeypatch.setattr(merge_categories.library_moves, "move", waits)
    popup = _popup(page, "Lamps", "Lanterns")
    popup.get_by_label("Into").fill("Illumination")
    popup.get_by_role("button", name="Merge 3 packs").click()
    assert began.wait(10)
    job = page.locator("#category-job")
    expect(job).to_contain_text("Merging “Lamps” and “Lanterns” into “Illumination”")
    expect(job).to_contain_text("Packs: 2/3")
    # What was ticked is being merged, and nothing else is ticked meanwhile.
    expect(page.get_by_label("Select Toys")).to_be_disabled()
    expect(page.get_by_label("Select Toys")).to_have_attribute("title", "Not while this runs: categories being merged.")
    expect(page.get_by_role("button", name="Merge…")).to_be_disabled()

    go.set()
    expect(job).to_contain_text(
        "Merged “Lamps” and “Lanterns” into “Illumination”: 3 packs moved, 1 of them with a longer name."
    )
    expect(page.get_by_label("Select Toys")).to_be_enabled()
    # Given back, and with nothing ticked still grey.
    expect(page.get_by_role("button", name="Merge…")).to_be_disabled()
    expect(page.get_by_role("link", name="Illumination", exact=True)).to_be_visible()
    assert {"Illumination/Moon", "Illumination/Sun", "Illumination/Sun (Lamps)"} <= _places(config)


def test_renaming_to_a_name_that_exists_warns_and_then_merges(page, config):
    page.get_by_role("link", name="Rename Lanterns").click()
    popup = page.get_by_role("dialog", name="Rename “Lanterns”")
    expect(popup.get_by_label("New name")).to_be_focused()
    # Enter before it has answered shows the warning, and moves nothing.
    page.keyboard.type("Light")
    with page.expect_response(lambda answer: answer.url.endswith("/admin/categories/rename")):
        page.keyboard.press("Enter")
    expect(popup).to_contain_text("“Light” already exists. These 2 packs will join its 2 packs.")
    assert "Lanterns/Moon" in _places(config)
    # A name nothing has is a rename again.
    popup.get_by_label("New name").fill("Moons")
    expect(popup.get_by_role("button", name="Rename", exact=True)).to_be_visible()
    expect(popup).not_to_contain_text("already exists")
    popup.get_by_label("New name").fill("Light")
    popup.get_by_role("button", name="Merge 2 packs").click()
    expect(page.locator("#category-job")).to_contain_text("Merged “Lanterns” into “Light”: 2 packs moved")
    assert {"Light/Moon", "Light/Sun (Lanterns)"} <= _places(config)


def test_a_folder_not_in_the_library_yet_is_added_where_it_is_ticked(page, config):
    for name in ("Lava", "Plasma"):
        folder = config.stl_out_path / "Lanterns" / name
        folder.mkdir()
        (folder / f"{name}.stl").write_bytes(b"\0" * 1000)
    popup = _popup(page, "Lamps", "Lanterns")
    popup.get_by_label("Into").fill("Light")
    expect(popup.get_by_label("Lava")).to_be_checked()
    popup.get_by_label("Plasma").uncheck()
    # Another name draws the boxes again, each as it was left.
    popup.get_by_label("Into").fill("Illumination")
    expect(popup).to_contain_text("3 packs move to “Illumination”")
    expect(popup.get_by_label("Lava")).to_be_checked()
    expect(popup.get_by_label("Plasma")).not_to_be_checked()

    popup.get_by_role("button", name="Merge 3 packs").click()
    expect(page.locator("#category-job")).to_contain_text("Added “Lava” to “stl_out”.")
    places = _places(config)
    assert "Illumination/Lava" in places and "Illumination/Plasma" not in places
    assert (config.stl_out_path / "Illumination" / "Plasma" / "Plasma.stl").is_file()
