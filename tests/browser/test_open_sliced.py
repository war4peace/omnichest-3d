"""Open… for a sliced file, in a real browser (docs/architecture/helper.md, "What
the server sends"): the menu beside a file on the Sliced files tab and
on a print's page, its answer, and one menu at a time. And Open for a
document, which has no menu."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata
from tests.browser.conftest import _config, _serve, login
from tests.browser.test_model_selection import _pack
from tests.browser.test_selection_open import _Helper

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

_LONG = "gcode/RatRig V-Core-3-500 - 0.6mm Nozzle_Spiral vase tall, thick walls_4x_0.3mm_Silk_2h59m.gcode"
_SLICED = ("gcode/wheel.gcode", _LONG, "gcode/Rover_plate_1.gcode.3mf", "resin/seat.ctb")
_DOCUMENTS = ("Assembly.pdf", "docs/readme.txt")
_PROGRAMS = [
    {"id": "prusaslicer", "name": "PrusaSlicer", "version": "2.9.7", "technologies": ["fdm"], "formats": ["stl"]},
    {
        "id": "prusa-gcodeviewer",
        "name": "PrusaSlicer G-code Viewer",
        "version": "2.9.7",
        "technologies": ["fdm"],
        "formats": ["gcode", "bgcode"],
    },
]


_KINDS = ["open", "show_file", "show_print", "open_sliced", "open_document"]


@pytest.fixture
def rover(browser, tmp_path):
    prints = tmp_path / "Prints"
    prints.mkdir()
    config = dataclasses.replace(_config(tmp_path), print_archive_paths=(prints,))
    pack_id, _models = _pack(config, "Rover", ["Rover.stl"])
    root = Path(config.stl_out_path) / "Rover"
    for name in (*_SLICED, *_DOCUMENTS):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(b";gcode")
    (prints / "rose.gcode").write_bytes(b";gcode")
    conn = library_db.connect(config.config_path)
    content_index.index_pack(conn, pack_id, root)
    job_id = library_db.upsert_print_job(
        conn,
        path=str(prints / "rose.gcode"),
        size_bytes=6,
        modified_at="2026-09-07T10:00:00+00:00",
        metadata=PrintJobMetadata(),
    )
    conn.commit()
    conn.close()
    base, stop = _serve(config)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    helper = _Helper(
        base,
        config,
        helper={"version": "0.2.3", "platform": "linux", "kinds": _KINDS},
        slicers=_PROGRAMS,
        prints=[{"root": str(prints)}],
    )
    yield page, helper, f"{base}/packs/{pack_id}?tab=sliced", f"{base}/prints/{job_id}"
    helper.stop()
    page.close()
    stop()


def _row(page, name):
    return page.locator("#pack-models tbody tr").filter(has_text=name)


def test_a_sliced_file_opens_from_its_row(rover):
    page, helper, address, _print = rover
    page.goto(address)
    menu = page.locator(".open-pop")
    row = _row(page, "wheel.gcode")
    button = row.get_by_role("link", name="Open…")
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280

    button.click()
    expect(menu.get_by_role("button")).to_have_text(["PrusaSlicer G-code Viewer 2.9.7", "Its folder"])
    edge = menu.bounding_box()
    assert edge["x"] >= 0 and edge["x"] + edge["width"] <= 1280
    # The same button closes it, as do Escape and a click elsewhere.
    button.click()
    expect(menu).to_have_count(0)
    button.click()
    expect(menu).to_be_visible()
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    button.click()
    expect(menu).to_be_visible()

    # Another file's menu takes its place.
    _row(page, "Rover_plate_1").get_by_role("link", name="Open…").click()
    expect(menu).to_contain_text("No program on WORKSHOP-PC opens a .gcode.3mf file.")
    expect(menu).to_have_count(1)
    menu.get_by_role("button", name="Its folder").click()
    expect(page.locator("#open-status")).to_contain_text("Opened the folder of Rover_plate_1.gcode.3mf", timeout=15_000)
    expect(menu).to_have_count(0)

    button.click()
    menu.get_by_role("button", name="PrusaSlicer G-code Viewer").click()
    expect(page.locator("#open-status")).to_contain_text(
        "Opened wheel.gcode in PrusaSlicer G-code Viewer on WORKSHOP-PC.", timeout=15_000
    )
    assert [(one["kind"], one["path"][-1]) for one in helper.handled] == [
        ("show_file", "Rover_plate_1.gcode.3mf"),
        ("open_sliced", "wheel.gcode"),
    ]


def test_a_print_opens_from_its_page(rover):
    page, helper, _address, print_page = rover
    page.goto(print_page)
    page.get_by_role("link", name="Open…").click()
    menu = page.locator(".open-pop")
    # Open folder is a button of the page, so the menu has no Its folder.
    expect(menu.get_by_role("button")).to_have_text(["PrusaSlicer G-code Viewer 2.9.7"])
    edge = menu.bounding_box()
    assert edge["x"] >= 0 and edge["x"] + edge["width"] <= 1280
    menu.get_by_role("button").click()
    expect(page.locator("#print-opened")).to_contain_text("Opened rose.gcode in PrusaSlicer", timeout=15_000)
    assert [(one["kind"], one["path"]) for one in helper.handled] == [("open_sliced", ["rose.gcode"])]


def test_a_document_opens_with_one_click(rover):
    page, helper, address, _print = rover
    page.goto(address.replace("tab=sliced", "tab=documents"))
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280
    button = _row(page, "readme.txt").get_by_role("button", name="Open", exact=True)
    link = _row(page, "readme.txt").get_by_role("link", name="Download")
    one, other = button.bounding_box(), link.bounding_box()
    assert one["y"] < other["y"] + other["height"] and other["y"] < one["y"] + one["height"], "on one line"
    button.click()
    expect(page.locator("#open-status")).to_contain_text("Opened readme.txt on WORKSHOP-PC.", timeout=15_000)
    expect(page.locator(".open-pop")).to_have_count(0)
    # The name still shows the document in the browser.
    _row(page, "readme.txt").get_by_role("link", name="docs/readme.txt").click()
    expect(page.get_by_role("dialog")).to_contain_text(";gcode")
    assert [(one["kind"], one["path"]) for one in helper.handled] == [
        ("open_document", ["Rover", "docs", "readme.txt"])
    ]
