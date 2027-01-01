"""The pack page's Documents and Sliced files tabs in a real browser
(architecture.md, "Documents and sliced files"): a tab swaps the lists and
moves nothing else, each list keeps a selection of its own, and a document
opens where a reader expects it."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.execution import content_index
from tests.browser.conftest import _config, _serve, login
from tests.browser.test_model_selection import _pack

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

#: The least a browser takes for a PDF.
_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n"
)
_DOCUMENTS = {
    "a/Assembly.pdf": _PDF,
    "a/README.txt": ("Print the tower first. " * 40 + "\n").encode() * 60,
    "notes.md": b"# Paint\n\n| Part | Color |\n|---|---|\n| Roof | Red |\n\n![The roof](a/roof.gif)\n",
    # One pixel.
    "a/roof.gif": b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
    b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;",
}


@pytest.fixture
def castle(tmp_path):
    config = _config(tmp_path)
    pack_id, _models = _pack(config, "castle", ["a/tower.stl", "a/wall.stl", "b/gate.stl"])
    root = Path(config.stl_out_path) / "castle"
    for name, content in _DOCUMENTS.items():
        (root / name).write_bytes(content)
    conn = library_db.connect(config.config_path)
    content_index.index_pack(conn, pack_id, root)
    conn.close()
    base, stop = _serve(config)
    yield base, f"{base}/packs/{pack_id}"
    stop()


def _open(browser, castle):
    base, address = castle
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(address)
    return page


def _tab(page, name):
    return page.locator(".pack-tab", has_text=name)


def _select(page, name):
    return page.get_by_role("checkbox", name=f"Select {name}", exact=True)


def test_a_tab_swaps_the_lists_and_moves_nothing_else(browser, castle):
    page = _open(browser, castle)
    parts = ["h2", "#detail-preview", "#pack-filter", ".selection-bar", ".pack-tabs", ".folder-crumbs"]

    def places():
        page.mouse.move(0, 0)
        boxes = [page.locator(part).first.bounding_box() for part in parts]
        return [(round(box["x"]), round(box["y"])) for box in boxes]

    at_first = places()
    _tab(page, "Documents").click()
    expect(_tab(page, "Documents")).to_have_class("pack-tab is-selected")
    expect(_select(page, "a/Assembly.pdf")).to_be_visible()
    expect(_select(page, "a/tower.stl")).to_have_count(0)
    assert places() == at_first
    assert page.url.endswith("?tab=documents")

    # The address is the tab's, so it can be loaded again, and Back goes back.
    page.reload()
    expect(_select(page, "a/Assembly.pdf")).to_be_visible()
    _tab(page, "Models").click()
    expect(_select(page, "a/tower.stl")).to_be_visible()
    assert places() == at_first
    page.go_back()
    expect(_select(page, "a/Assembly.pdf")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def test_each_list_keeps_its_own_selection(browser, castle):
    page = _open(browser, castle)
    count = page.locator(".selection-bar [data-selection-count]")
    _select(page, "a/tower.stl").check()
    _select(page, "b/gate.stl").check()
    expect(count).to_have_text("2")

    _tab(page, "Documents").click()
    expect(count).to_have_text("0")
    _select(page, "notes.md").check()
    expect(count).to_have_text("1")
    # A folder swaps the list, and the document selected outside it still goes.
    page.locator(".folder-children a", has_text="a").click()
    expect(page.locator(".crumb-current")).to_have_text("a")
    _select(page, "a/README.txt").check()
    with page.expect_download() as download:
        page.get_by_role("button", name="Download selected").click()
    with zipfile.ZipFile(io.BytesIO(Path(download.value.path()).read_bytes())) as z:
        assert sorted(z.namelist()) == ["castle/a/README.txt", "castle/notes.md"]

    _tab(page, "Models").click()
    expect(count).to_have_text("2")
    expect(_select(page, "a/tower.stl")).to_be_checked()


def test_a_search_stays_in_the_tab_and_the_folder_shown(browser, castle):
    """Both were chosen by a swap, which leaves the search box as it is."""
    page = _open(browser, castle)
    _tab(page, "Documents").click()
    expect(_select(page, "notes.md")).to_be_visible()
    page.locator(".folder-children a", has_text="a").click()
    expect(page.locator(".crumb-current")).to_have_text("a")

    page.locator('.model-search input[name="q"]').press_sequentially("e")
    expect(page.locator("#pack-models .meta code")).to_have_text("e")

    expect(_tab(page, "Documents")).to_have_text("Documents (2 of 3)")
    expect(_tab(page, "Models")).to_have_text("Models (1 of 3)")
    expect(_select(page, "notes.md")).to_have_count(0)


def test_a_text_opens_over_the_list_and_a_pdf_in_a_new_tab(browser, castle):
    page = _open(browser, castle)
    _tab(page, "Documents").click()

    page.get_by_role("link", name="a/README.txt").click()
    text = page.locator(".modal-body pre.document-text")
    expect(text).to_contain_text("Print the tower first.")
    expect(page.locator(".modal-title")).to_have_text("a/README.txt")
    # Longer than the window: the text scrolls, and Download stays in view.
    assert text.evaluate("box => box.scrollHeight > box.clientHeight")
    expect(page.locator(".modal-body").get_by_role("link", name="Download")).to_be_in_viewport(ratio=1)
    page.keyboard.press("Escape")

    page.get_by_role("link", name="notes.md").click()
    expect(page.locator(".modal-body .document-text td").first).to_have_text("Roof")
    page.wait_for_function("document.querySelector('.document-text img').naturalWidth === 1")
    page.keyboard.press("Escape")
    expect(page.locator(".modal-body")).to_have_count(0)

    link = page.get_by_role("link", name="a/Assembly.pdf")
    assert link.get_attribute("href").endswith("/view/Assembly.pdf")
    with page.context.expect_page():
        link.click()
    expect(_select(page, "a/Assembly.pdf")).to_be_visible()


@pytest.fixture
def printed(tmp_path):
    config = _config(tmp_path)
    pack_id, _models = _pack(config, "rocket", ["parts/fin.stl", "parts/nose.stl"])
    root = Path(config.stl_out_path) / "rocket"
    for name in ("gcode/fin.gcode", "gcode/nose_0.2mm.bgcode", "resin/nose.cbddlp", "resin/fin.photons",
                 "gcode/old/fin.makerbot", "README.txt"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(name.encode() * 3000)
    conn = library_db.connect(config.config_path)
    content_index.index_pack(conn, pack_id, root)
    conn.close()
    base, stop = _serve(config)
    yield base, f"{base}/packs/{pack_id}"
    stop()


def test_the_sliced_files_are_a_third_tab_with_a_selection_of_its_own(browser, printed, tmp_path):
    page = _open(browser, printed)
    names = page.locator(".pack-tab")
    expect(names).to_have_text(["Models (2)", "Documents (1)", "Sliced files (5)"])
    tabs_at = page.locator(".pack-tabs").bounding_box()
    rows_at = page.locator(".model-list tbody tr").nth(1).bounding_box()["height"]
    _tab(page, "Sliced files").click()
    expect(_select(page, "gcode/fin.gcode")).to_be_visible()
    assert page.locator(".pack-tabs").bounding_box() == tabs_at
    assert page.url.endswith("?tab=sliced")
    # The name of a format stays inside its box, and a row is as high as a model's.
    boxes = page.locator(".file-kind")
    assert boxes.evaluate_all("all => all.every(box => box.scrollWidth <= box.clientWidth)")
    assert abs(page.locator(".model-list tbody tr").nth(1).bounding_box()["height"] - rows_at) <= 1

    _select(page, "resin/nose.cbddlp").check()
    page.locator(".folder-children a", has_text="gcode").click()
    expect(page.locator(".crumb-current")).to_have_text("gcode")
    _select(page, "gcode/fin.gcode").check()
    expect(page.locator(".selection-bar [data-selection-count]")).to_have_text("2")
    with page.expect_download() as download:
        page.get_by_role("button", name="Download selected").click()
    assert download.value.suggested_filename == "rocket - 2 sliced files.zip"
    with zipfile.ZipFile(io.BytesIO(Path(download.value.path()).read_bytes())) as z:
        assert sorted(z.namelist()) == ["rocket/gcode/fin.gcode", "rocket/resin/nose.cbddlp"]

    with page.expect_download() as download:
        page.locator("tr", has_text="nose_0.2mm.bgcode").get_by_role("link", name="Download").click()
    assert download.value.suggested_filename == "nose_0.2mm.bgcode"
    _tab(page, "Documents").click()
    expect(page.locator(".selection-bar [data-selection-count]")).to_have_text("0")
    page.close()
