"""The Import page's tables fit the window.

At 1280 pixels, Attention required and Packs were wider than the page, so
the Description and the sizes were outside it until the table was
scrolled sideways. The two libraries give Packs its widest form, with the
Library column.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_library_choice import _libraries, _zip

sync_api = pytest.importorskip("playwright.sync_api")

#: Each table's heading, how wide its box is, and how wide the table is.
_TABLES = """() => [...document.querySelectorAll('.report .table-scroll')].map(box => [
    [...box.querySelectorAll('th')].map(th => th.innerText.trim()).join(' '), box.clientWidth, box.scrollWidth])"""

_LONG = "An Extremely Long Dragon Name From A Release With Many Words Supported"


@pytest.fixture
def every_table(tmp_path):
    config = _libraries(tmp_path)
    for name in (_LONG, "Moss Golem", "Moss Golem Bust"):
        _zip(config.stl_dl_path / f"{name}.zip", name)
    (config.stl_dl_path / "IMG_2043.jpg").write_bytes(b"\xff\xd8\xff\xe0 no picture")
    (config.stl_dl_path / "invoice.eml").write_bytes(b"To whom")
    (config.stl_dl_path / "Castle.7z.002").write_bytes(b"part of a castle")
    base, stop = _serve(config)
    yield base
    stop()


@pytest.mark.parametrize("width", [1280, 1440, 1600, 1720, 1920])
def test_no_table_is_wider_than_its_box(browser, every_table, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, every_table)
    page.goto(f"{every_table}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".library-cell", timeout=60000)

    tables = page.evaluate(_TABLES)

    assert len(tables) >= 2, tables
    assert not [table for table in tables if table[2] > table[1]], tables
    # The box a name is typed in still shows a name of ordinary length.
    box = page.get_by_label("Pack name for Moss Golem.zip").bounding_box()
    assert box["width"] >= 150
    page.close()
