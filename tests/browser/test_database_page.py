"""Admin -> Database in a real browser: Back up now makes a copy, the list
asks for itself while it is made and shows the copy when it is done, and the
page fits at 1280 px and wider. The server's half is
tests/unit/test_webui_database.py.
"""

from __future__ import annotations

import re

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_database_location import _tetrahedron
from tests.unit.test_library_walks import _config, _pack
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path):
    config = _config(tmp_path, "stl_lib")
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon", {"dragon.stl": _tetrahedron()})
    reconcile_library(config)
    base, stop = _serve(config)
    yield base, config, tmp_path
    stop()


def test_back_up_now_and_the_copy_appears_in_the_list(browser, served):
    base, config, tmp_path = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    expect(page.locator("#database-copies")).to_contain_text("No backups yet.")

    # One row: the library alone is picked, and only its three buttons show.
    expect(page.get_by_label("Library only")).to_be_checked()
    expect(page.locator(".of-library")).to_be_visible()
    expect(page.locator(".of-pictures")).to_be_hidden()
    expect(page.get_by_role("button", name="External")).to_be_disabled()
    page.get_by_role("button", name="Internal").click()

    row = page.locator("table.database-copies tbody tr")
    expect(row).to_have_count(1, timeout=20000)
    # Folded until opened.
    expect(row.first).to_be_hidden()
    page.locator("#backup-list > summary").click()
    expect(row.first).to_contain_text("Library only")
    expect(row.first).to_contain_text("By hand")
    expect(row.first.get_by_role("link", name="Download")).to_have_attribute(
        "href", f"/admin/database/copies/{next(config.backup_path.iterdir()).name}/download"
    )
    # Restore... opens over the page, saying what it would change, with
    # both ways back for the thumbnails - one drawn since the copy, which
    # a restore drops; nothing is pressed.
    import time

    from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

    time.sleep(1.1)
    generate_missing_thumbnails(config)
    row.first.get_by_role("link", name="Restore…").click()
    dialog = page.locator(".modal")
    expect(page.locator(".modal-title")).to_have_text("Restore this backup?")
    expect(dialog).to_contain_text("Shrink their large pictures, less than a minute.")
    expect(dialog).to_contain_text("Draw them again,")
    expect(dialog.locator('input[name="thumbnails"][value="shrink"]')).to_be_checked()
    page.screenshot(path=str(tmp_path / "database-restore.png"), full_page=True)
    page.keyboard.press("Escape")
    for width in (1280, 1600):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(tmp_path / f"database-{width}.png"), full_page=True)
    page.close()


def test_import_uploads_a_copy_and_opens_what_restoring_it_would_change(browser, served):
    """The file goes up as the request's body, with its progress, and the
    page goes on to the upload's Restore confirmation, where Discard
    takes it away again."""
    base, config, tmp_path = served
    from omnichest3d import database_copies

    made = database_copies.make_copy(config, with_pictures=False, made_by="by-hand")
    saved = tmp_path / "kept on my computer.db"
    saved.write_bytes(made.library_file.read_bytes())
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")

    page.set_input_files("#database-import-file", str(saved))
    page.get_by_role("button", name="Import a backup…").click()

    expect(page).to_have_url(re.compile(r"/admin/database/uploads/[0-9-]+/restore$"), timeout=20000)
    expect(page.locator("main")).to_contain_text("kept on my computer.db: library only, imported.")
    page.screenshot(path=str(tmp_path / "database-import.png"), full_page=True)
    page.get_by_role("button", name="Discard the upload").click()
    expect(page).to_have_url(f"{base}/admin/database")
    assert not [p for p in config.backup_path.iterdir() if "upload" in p.name]
    page.close()


def test_an_upload_draws_the_prepare_tab_s_line_until_it_is_answered(browser, served):
    """How much has gone up, then *Checking…* while the server reads it,
    46 seconds for the live pictures, where the full bar stood still under
    *Uploading*. Refused, the line goes and the reason stays."""
    base, _config, tmp_path = served
    not_a_copy = tmp_path / "holiday.db"
    not_a_copy.write_bytes(b"not a database " * 200_000)  # 3 MB
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    line = page.locator("#database-import-line")
    expect(line).to_be_hidden()
    # Every state the line goes through, kept as it changes.
    page.evaluate(
        """() => {
          const line = document.getElementById('database-import-line');
          window.states = [];
          new MutationObserver(() => {
            const items = line.querySelector('.pipeline-items');
            window.states.push([line.hidden, line.querySelector('.pipeline-state').textContent,
              items.hidden ? '' : items.firstChild.data.trim(), line.querySelector('.items-bar-fill').style.width]);
          }).observe(line, {attributes: true, childList: true, characterData: true, subtree: true});
        }"""
    )
    slow = page.context.new_cdp_session(page)
    slow.send("Network.enable")
    slow.send(
        "Network.emulateNetworkConditions",
        {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": 2_000_000},
    )

    page.set_input_files("#database-import-file", str(not_a_copy))
    page.get_by_role("button", name="Import a backup…").click()

    said = page.locator("#database-import-said")
    expect(said).not_to_be_empty(timeout=20000)
    expect(line).to_be_hidden()
    states = page.evaluate("() => window.states")
    going = [one for one in states if not one[0]]
    assert ["Uploading holiday.db…", "Uploaded: 0 MB/3 MB", "0%"] in [one[1:] for one in going]
    part_way = [one for one in going if one[3] not in ("0%", "100%")]
    assert part_way and all(one[1] == "Uploading holiday.db…" for one in part_way)
    assert going[-1][1:3] == ["Checking holiday.db…", ""]
    assert "holiday.db" not in said.inner_text()
    page.close()


def test_export_saves_the_database_as_it_is_now(browser, served):
    """The database as it is now, sent straight to the browser, with
    nothing written on the server."""
    base, config, tmp_path = served
    page = browser.new_page(viewport={"width": 1280, "height": 900}, accept_downloads=True)
    login(page, base)
    page.goto(f"{base}/admin/database")
    export = page.get_by_role("link", name="Export")
    expect(export).to_have_attribute("title", re.compile(r"^About .+ \(\.db\)$"))

    with page.expect_download() as caught:
        export.click()
    download = caught.value
    saved = tmp_path / download.suggested_filename
    download.save_as(saved)

    assert re.fullmatch(r"omnichest3d-\d{8}-\d{6}\.db", download.suggested_filename)
    assert saved.read_bytes()[:16] == b"SQLite format 3\x00"
    assert not config.backup_path.exists() or not any(config.backup_path.iterdir())
    page.close()


def test_delete_opens_what_goes_and_takes_the_copy_away(browser, served):
    """A copy made before a restore stays until an admin deletes it from
    the page. Delete… opens over the page saying what goes, its time
    written as the list's, and the copy leaves the list once pressed."""
    base, config, tmp_path = served
    from omnichest3d import database_copies

    made = database_copies.make_copy(config, with_pictures=False, made_by="before-restore")
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    row = page.locator("table.database-copies tbody tr")
    expect(row).to_have_count(1)
    page.locator("#backup-list > summary").click()
    listed = row.first.locator("time").inner_text()

    row.first.get_by_role("link", name="Delete…").click()

    dialog = page.locator(".modal")
    expect(page.locator(".modal-title")).to_have_text("Delete this backup?")
    expect(dialog).to_contain_text(f"{made.name}: library only, made before a restore, {listed},")
    expect(dialog.locator("time")).to_be_visible()
    expect(dialog).to_contain_text("Without it, you cannot undo that restore.")
    expect(dialog).to_contain_text("This is the only backup of the database.")
    page.screenshot(path=str(tmp_path / "database-delete.png"), full_page=True)
    dialog.get_by_role("button", name="Delete this backup").click()

    # Back on the list, open.
    expect(page.get_by_text("No backups yet.")).to_be_visible()
    assert not made.path.exists()
    page.close()


def test_a_lower_number_of_copies_kept_takes_the_deleted_ones_off_the_list(browser, served):
    """The older copies went at once, and the list showed them until the
    page was opened again."""
    base, config, _tmp_path = served
    from omnichest3d import database_copies

    made = [database_copies.make_copy(config, with_pictures=False, made_by="daily") for _ in range(3)]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    row = page.locator("table.database-copies tbody tr")
    expect(row).to_have_count(3)
    page.locator("#backup-list > summary").click()

    page.get_by_label("Daily backups kept:", exact=True).fill("1")
    page.get_by_label("Daily backups kept:", exact=True).press("Enter")

    expect(row).to_have_count(1)
    expect(row).to_be_visible()  # still open
    expect(page.locator("#backup-list > summary")).to_contain_text("Backup list (1)")
    assert [copy.name for copy in database_copies.kept_copies(config)] == [made[-1].name]
    page.close()


def test_the_choice_picks_what_the_buttons_make_and_outlasts_a_redraw(browser, served):
    """Two radio buttons, then Internal, External and Export, all on one
    row. The choice stays when the list is drawn again, as it is after a
    lower number of copies kept."""
    base, config, _tmp_path = served
    from omnichest3d import database_copies

    for _ in range(2):
        database_copies.make_copy(config, with_pictures=False, made_by="daily")
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    pictures = page.get_by_label("Library and pictures")
    export = page.get_by_role("link", name="Export")
    internal = page.get_by_role("button", name="Internal")

    pictures.check()

    expect(export).to_have_attribute("title", re.compile(r"^About .+ \(\.zip\)$"))
    expect(export).to_have_attribute("href", "/admin/database/export?holds=pictures")
    middles = [
        box["y"] + box["height"] / 2
        for box in (one.bounding_box() for one in (page.locator("#back-up-now"), pictures, internal, export))
    ]
    assert max(middles) - min(middles) < 6, middles

    page.get_by_label("Daily backups kept:", exact=True).fill("1")
    page.get_by_label("Daily backups kept:", exact=True).press("Enter")
    expect(page.locator("#backup-list > summary")).to_contain_text("Backup list (1)")
    expect(pictures).to_be_checked()

    internal.click()
    expect(page.locator("#backup-list > summary")).to_contain_text("Backup list (2)", timeout=20000)
    page.locator("#backup-list > summary").click()
    expect(page.locator("table.database-copies tbody tr").first).to_contain_text("Library and pictures")
    page.close()


def test_locations_is_folded_between_backups_and_import(browser, served):
    """Open by itself while a folder is not working."""
    base, config, tmp_path = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/database")
    heads = [text.split("\n")[0].strip() for text in page.locator("main h3").all_inner_texts()]
    assert [head.removesuffix(" i") for head in heads] == ["Daily backup", "Backups", "Locations", "Import"]
    table = page.locator("table.database-where")
    expect(table).to_be_hidden()

    page.locator("#locations > summary").click(position={"x": 5, "y": 10})

    expect(table).to_be_visible()
    page.screenshot(path=str(tmp_path / "database-locations.png"), full_page=True)
    page.close()
