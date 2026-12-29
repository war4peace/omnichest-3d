"""The print technology of a pack, in a real browser: the pre-check's Tech
column and the dock's Change technology....

What only a browser can show: the Tech select saves itself on change and
comes back as the server drew it, the page drawn again shows what was
saved, and the narrow column fits beside the others without pushing the
page sideways - with realistic names, a batch long enough to compare rows,
and two libraries as well as one. The server's half is
tests/unit/test_pack_technology.py and tests/unit/test_webui_pack_technology.py.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_library_choice import _libraries
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_library_writers import _for_runs
from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: Download names as they come: long, with vendors, versions and the
#: words that say how they print.
NAMES = [
    "H3rb Creator - Doom Shaper TDAR - PRE supported",
    "Botanicum Miniatures - Wyrm of the Ashen Peaks (Presupported)",
    "Lore of the Print - Gondorian Knight Bust 1-10 Scale",
    "Gambrel - Predator Elder Greyback Statue 2025-11",
    "Artisan Grove - Nightfall Elves - Shadow Rangers Unit Set",
    "Tidal Forge - Dwarven Ironbreakers November Release",
    "Tobler Factory - Halloween Pumpkin King Bundle",
    "Lute Studios - Corrupted Paladin Warband",
    "EB3D - Ancient Gate of the Fallen Kings Terrain",
    "Marmots Factory - Goblin Shaman with Spirit Totem",
    "Printed Orchestra - Velociraptor Skeleton Kit",
    "Cask n Play - Necromancer Lich Lord (Supported)",
    "Heathside Miniatures - Steppe Raiders Cavalry",
    "Figure It Out Studio - Batman Ankara Knight Bust",
    "DM Stash - Sunken Temple Encounter Pack",
    "Bake the Bullet - Eldritch Horror Tentacle Base",
    "Clay Cyclone - Wasteland Raider Gang v2",
    "Moonstone Minis - Sylvan Dryad Queen",
    "Archbuilder Games - Beholder Tyrant Variant",
    "Green Grimoire - Owlbear Mother and Cubs",
    "Stadium Forge - Scavenger Mech Walkers",
    "One Page Ruins - Elven Jesters Army",
]


def _realistic(config, names=NAMES) -> None:
    for name in names:
        with zipfile.ZipFile(config.stl_dl_path / f"{name}.zip", "w") as zf:
            zf.writestr(f"{name}/body.stl", b"solid " + name.encode() * 20)


@pytest.fixture
def one_library(tmp_path):
    config = _for_runs(_config(tmp_path, "stl_lib"))
    _pack(tmp_path / "stl_lib", "Fantasy", "Elder Dragon")
    reconcile_library(config)
    content_index.index_library(config)
    _realistic(config)
    base, stop = _serve(config)
    yield base, tmp_path
    stop()


@pytest.fixture
def two_libraries(tmp_path):
    config = _libraries(tmp_path)
    _realistic(config, NAMES[:8])
    base, stop = _serve(config)
    yield base, tmp_path
    stop()


def _precheck(page, base):
    login(page, base)
    page.goto(f"{base}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".technology-cell select", timeout=60000)


def _shot(page, tmp_path: Path, name: str) -> None:
    """A full-page picture in the test's own folder, for a person to look
    at after a run with --basetemp."""
    page.screenshot(path=str(tmp_path / f"{name}.png"), full_page=True)


def test_the_tech_select_saves_itself_and_the_page_says_so_again(browser, one_library):
    base, tmp_path = one_library
    page = browser.new_page(viewport={"width": 1600, "height": 1000})
    _precheck(page, base)
    headings = page.locator("table.report-table-planned").first.locator("th").all_text_contents()
    assert headings.index("Category") + 1 == headings.index("Tech") == headings.index("Tags") - 1

    supported = page.get_by_label(f"Print technology for {NAMES[1]}.zip")
    plain = page.get_by_label(f"Print technology for {NAMES[2]}.zip")
    expect(supported).to_have_value("resin")
    expect(supported).to_have_attribute(
        "title", "Resin because of its files: a resin slicer’s project, or “supported” in a file or folder name"
    )
    expect(plain).to_have_value("none")

    plain.select_option("fdm")
    expect(page.locator("select.is-chosen", has=page.locator('option[value="fdm"]')).first).to_have_value("fdm")
    supported.select_option("none")
    expect(page.get_by_label(f"Print technology for {NAMES[1]}.zip")).to_have_value("none")

    page.reload()
    expect(page.get_by_label(f"Print technology for {NAMES[2]}.zip")).to_have_value("fdm")
    expect(page.get_by_label(f"Print technology for {NAMES[1]}.zip")).to_have_value("none")
    # The column is narrow, and the page never scrolls sideways: the
    # table does, inside its own box.
    width = page.locator("table.report-table-planned col.col-tech").first.evaluate(
        "c => c.getBoundingClientRect().width"
    )
    assert 80 <= width <= 120
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, tmp_path, "tech-one-library-1600")
    page.set_viewport_size({"width": 1280, "height": 1000})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, tmp_path, "tech-one-library-1280")
    page.close()


def test_with_two_libraries_tech_sits_between_library_and_tags(browser, two_libraries):
    base, tmp_path = two_libraries
    page = browser.new_page(viewport={"width": 1600, "height": 1000})
    _precheck(page, base)
    headings = page.locator("table.report-table-planned").first.locator("th").all_text_contents()
    assert headings.index("Library") + 1 == headings.index("Tech") == headings.index("Tags") - 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, tmp_path, "tech-two-libraries-1600")
    page.close()


@pytest.fixture
def packs(tmp_path):
    config = _config(tmp_path, "stl_lib")
    for name in NAMES[:6]:
        _pack(tmp_path / "stl_lib", "Fantasy", name)
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    ids = {row["display_name"]: row["id"] for row in library_db.list_packs(conn)}
    conn.close()
    base, stop = _serve(config)
    yield base, ids, config, tmp_path
    stop()


def test_change_technology_sets_the_ticked_packs(browser, packs):
    base, ids, config, tmp_path = packs
    page = browser.new_page(viewport={"width": 1600, "height": 1000})
    login(page, base)
    page.goto(f"{base}/packs")
    ticked = [ids[NAMES[2]], ids[NAMES[3]]]
    for pack_id in ticked:
        page.locator(f'input.pack-select[value="{pack_id}"]').check()
    _shot(page, tmp_path, "dock-with-change-technology")

    page.locator(".dock button", has_text="Change technology…").click()
    expect(page.locator("h2")).to_have_text("Change the technology of 2 packs")
    _shot(page, tmp_path, "change-technology-page")
    page.locator('button[name="technology"][value="fdm"]').click()
    page.wait_for_load_state("networkidle")

    expect(page.locator(".dock [data-selection-count]")).to_have_text("0")
    conn = library_db.connect(config.config_path)
    found = {
        row[0]: row[1] for row in conn.execute("SELECT id, print_technology FROM packs WHERE id IN (?, ?)", ticked)
    }
    conn.close()
    assert found == dict.fromkeys(ticked, "fdm")
    page.close()
