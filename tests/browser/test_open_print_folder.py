"""Open folder on a print, in a real browser: on a printer's page each
print whose file is in the print archive has the button, its answer comes
under that print's own name, and the table still fits a 1280 px window; the
print's own page has the button too, and Download beside it.
"""

from __future__ import annotations

import dataclasses

import pytest

from tests.browser.conftest import _config, _serve, login
from tests.browser.test_selection_open import _Helper
from omnichest3d import library_db
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

LONG = "RatRig V-Core-3-500 - 0.6mm Nozzle_Spiral vase tall, thick walls_4x_0.3mm_Silk_2h59m.gcode"
NAMES = ("rose.gcode", LONG, "cube.gcode")


@pytest.fixture
def prints(browser, tmp_path):
    folder = tmp_path / "Prints"
    folder.mkdir()
    config = dataclasses.replace(_config(tmp_path), print_archive_paths=(folder,))
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    printer_id = library_db.add_printer(conn, "V-Core", "fdm")
    library_db.write_print_runs(
        conn,
        printer_id,
        [
            library_db.PrintRun(
                f"{n:06X}", f"2026-09-0{n + 1}T10:00:00+00:00", f"Vases/{name}", "completed", None, 60.0, None, None
            )
            for n, name in enumerate(NAMES)
        ],
    )
    # The cube was printed and its file never kept.
    for name in NAMES[:2]:
        (folder / name).write_bytes(b";gcode")
        job_id = library_db.upsert_print_job(
            conn, path=str(folder / name), size_bytes=6, modified_at="2026-09-07T10:00:00+00:00",
            metadata=PrintJobMetadata(),
        )
        run = conn.execute("SELECT id FROM print_runs WHERE remote_path = ?", (f"Vases/{name}",)).fetchone()
        library_db.set_print_run_links(conn, [(run["id"], job_id, library_db.UNIQUE_LINK)])
    conn.commit()
    conn.close()
    base, stop = _serve(config)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    helper = _Helper(
        base,
        config,
        helper={"version": "0.1.7", "platform": "linux", "kinds": ["open", "identify", "show_print"]},
        prints=[{"root": str(folder)}],
    )
    page.goto(f"{base}/printers/{printer_id}")
    yield page, helper
    helper.stop()
    page.close()
    stop()


def test_each_kept_print_opens_its_folder_and_answers_in_its_row(prints):
    page, helper = prints
    rows = page.locator("#printer-prints tbody tr")
    button = page.get_by_role("button", name="Open folder")
    expect(rows).to_have_count(3)
    expect(button).to_have_count(2)
    expect(rows.filter(has_text="cube.gcode").get_by_role("button")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280

    row = rows.filter(has_text="rose.gcode")
    row.get_by_role("button", name="Open folder").click()
    expect(row).to_contain_text("Opened the folder of rose.gcode on WORKSHOP-PC.", timeout=15_000)
    expect(page.locator(".open-status")).to_have_count(1)
    assert [(one["kind"], one["path"]) for one in helper.handled] == [("show_print", ["rose.gcode"])]
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280

    page.get_by_role("link", name=LONG).click()
    page.get_by_role("button", name="Open folder").click()
    opened = page.locator("#print-opened")
    expect(opened).to_contain_text(f"Opened the folder of {LONG} on WORKSHOP-PC.", timeout=15_000)

    # Beside Open folder, for a computer without a helper too.
    with page.expect_download() as saved:
        page.get_by_role("link", name="Download").click()
    assert saved.value.suggested_filename == LONG
    assert saved.value.path().read_bytes() == b";gcode"


def test_a_print_is_downloaded_from_the_list(prints):
    page, _helper = prints
    page.goto(page.url.split("/printers/")[0] + "/prints")
    row = page.locator(".print-jobs tbody tr").filter(has_text=LONG)
    icon = row.get_by_role("link", name=f"Download {LONG}")
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280
    # Beside the picture, and in the middle of its height.
    picture, drawn = row.locator(".thumb-cell").bounding_box(), icon.locator("svg").bounding_box()
    assert drawn["x"] >= picture["x"] + picture["width"]
    assert abs(drawn["y"] + drawn["height"] / 2 - picture["y"] - picture["height"] / 2) <= 1

    with page.expect_download() as saved:
        icon.click()

    assert saved.value.suggested_filename == LONG
    assert saved.value.path().read_bytes() == b";gcode"
    assert page.url.endswith("/prints"), "the list stays"
