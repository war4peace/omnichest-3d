"""The folders-one-level-too-deep page in a browser: its paths can hold
up to 300 characters inside a pack, and a table of them must wrap rather
than run off a 1280-pixel window - the narrowest width the pages are
made for."""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_folder_compaction import REPEAT, TWIN, _look, _picture, _stl
from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")

STL_LIB = 1


@pytest.fixture
def compaction_page(tmp_path):
    config = _config(tmp_path, "stl_lib")
    # A name with no space to break at, as one library's
    # `uploads_files_2503293_Dikarooo3D_Zelda_AlternativeNSFW` has.
    set_folder = tmp_path / "stl_lib/Fantasy/Opal Miniatures" / "_".join([TWIN] * 4)
    _picture(set_folder / "photo_2021-10-06_13-33-16.jpg", kind="JPEG")
    deep = set_folder / REPEAT / ("010 - Ancient Twin-Dragon (Gargantuan Plus) " * 3).strip()
    _stl(deep / "$Twin Badger - Arm Right.stl")
    _stl(set_folder / REPEAT / "011 - Base/$Base.stl")
    _picture(set_folder / "1.jpg", kind="JPEG")
    _picture(set_folder / REPEAT / "1.jpg", size=(9, 9), kind="JPEG")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    # The page draws from the last look, and offers Compact them only
    # once there is one.
    _look(config)
    base, stop = _serve(config)
    yield base
    stop()


def test_long_paths_wrap_inside_a_1280_pixel_window(browser, compaction_page):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, compaction_page)
    page.goto(f"{compaction_page}/admin/libraries/{STL_LIB}/cleanup?step=compaction")

    assert page.get_by_role("button", name="Compact them").is_visible()
    # Each finding is drawn open under the button: its table must fit.
    assert page.locator(".cleanup-list table.compaction-table").count() == 2
    assert page.locator("main details").count() == 0
    widths = page.evaluate("() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]")
    assert widths[0] <= widths[1], widths
    for table in page.locator("table.compaction-table").all():
        box = table.bounding_box()
        assert box is not None and box["x"] + box["width"] <= 1280, box
