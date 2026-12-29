"""A library's watching for changes on the pages: the switch in its
Library settings, which saves itself, and the icon, whose words are
behind it."""

from __future__ import annotations

import re

import pytest

from tests.browser.conftest import _config, _seed, _serve, login
from omnichest3d import library_db, library_folders
from omnichest3d.execution import library_import
from omnichest3d.webui import library_looks

pytest.importorskip("playwright.sync_api")


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    monkeypatch.setattr(library_import, "_wants_review", lambda conn, folder_id: False)
    config = _config(tmp_path)
    _seed(config, tmp_path)
    conn = library_db.connect(config.database_path)
    library_folders.sync(conn, config)
    folder_id = library_folders.folders(conn)[0].id
    conn.close()
    library_import.run_library_import(
        config, library_import.ImportTracker(), folder_id=folder_id,
        start_thumbnails=lambda: library_import.THUMBNAILS_STARTED,
    )
    base, stop = _serve(config)
    yield base, config, folder_id
    stop()


def _colour(page, mark):
    return mark.evaluate("mark => getComputedStyle(mark.querySelector('svg')).stroke")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_switch_saves_itself_and_the_icon_says_how_it_stands(browser, served, tmp_path, scheme):
    base, config, folder_id = served
    page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=scheme)
    login(page, base)
    page.goto(f"{base}/admin/libraries?library={folder_id}")
    icon = page.locator(f"#library-{folder_id}-watching")
    # Polled while the look after the start goes on, and green after it.
    page.locator(f"#library-{folder_id}-watching.watch-on").wait_for(timeout=20_000)
    path = page.locator(".import-library-path").first.bounding_box()
    at = icon.bounding_box()
    assert 0 < path["x"] - (at["x"] + at["width"]) < 16 and abs(
        (at["y"] + at["height"] / 2) - (path["y"] + path["height"] / 2)
    ) < 3
    words = icon.get_by_role("tooltip")
    assert not words.is_visible()
    icon.hover()
    assert words.is_visible() and re.fullmatch(r"Monitored since .+\. No change yet\.", words.inner_text())
    page.screenshot(path=str(tmp_path / f"watching-library-{scheme}.png"))

    # In the pop-up over that tab, whose icon follows the switch.
    page.mouse.move(0, 0)
    page.get_by_role("link", name="Library settings…").click()
    line = page.locator(f"#library-{folder_id}-watch")
    line.wait_for()
    switch = line.get_by_label("Monitor for changes")
    green = _colour(page, line.locator(".watch-mark"))
    assert switch.is_checked()
    line.scroll_into_view_if_needed()
    page.screenshot(path=str(tmp_path / f"watching-settings-{scheme}.png"))
    switch.focus()
    page.keyboard.press("Space")
    line.locator(".watch-off").wait_for()
    assert not switch.is_checked() and line.locator(".watch-cut").count() == 1
    page.locator(f"#library-{folder_id}-watching.watch-off").wait_for()
    assert _colour(page, line.locator(".watch-mark")) != green
    # Drawn anew under the keyboard, which keeps its place.
    assert page.evaluate("document.activeElement.id") == switch.get_attribute("id")
    line.locator(".watch-mark").focus()
    assert line.get_by_role("tooltip").first.inner_text() == "Not monitored: switched off in Library settings."
    page.screenshot(path=str(tmp_path / f"watching-off-{scheme}.png"))
    conn = library_db.connect(config.database_path)
    assert not library_db.library_schedule(conn, folder_id).watched
    conn.close()

    switch.check()
    line.locator(".watch-on").wait_for(timeout=20_000)


def test_a_library_with_too_few_watched_folders_says_what_to_raise(browser, tmp_path, monkeypatch):
    import errno

    from omnichest3d import inotify

    really, placed = inotify.Inotify.add, []

    def add(self, folder, *, itself=False):
        # The library's own folder only: its category is refused. (What a
        # pack holds is watched by the process that reads ahead.)
        if len(placed) >= 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        placed.append(folder)
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    monkeypatch.setattr(inotify, "watches_allowed", lambda: 1)
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    monkeypatch.setattr(library_import, "_wants_review", lambda conn, folder_id: False)
    config = _config(tmp_path)
    _seed(config, tmp_path)
    conn = library_db.connect(config.database_path)
    library_folders.sync(conn, config)
    folder_id = library_folders.folders(conn)[0].id
    conn.close()
    library_import.run_library_import(
        config, library_import.ImportTracker(), folder_id=folder_id,
        start_thumbnails=lambda: library_import.THUMBNAILS_STARTED,
    )
    base, stop = _serve(config)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        login(page, base)
        page.goto(f"{base}/admin/libraries?library={folder_id}")
        page.locator(f"#library-{folder_id}-watching.watch-fault").wait_for(timeout=20_000)
        page.goto(f"{base}/admin/settings")
        assert page.locator("#setting-watch-warning").is_visible()
        page.goto(f"{base}/admin/libraries/{folder_id}/settings")
        line = page.locator(f"#library-{folder_id}-watch")
        advice = line.locator(".library-hours-advice")
        assert advice.inner_text() == (
            "Raise fs.inotify.max_user_watches on the server. The tool then tries again within a minute."
        )
        switch = line.get_by_label("Monitor for changes").bounding_box()
        below = advice.bounding_box()
        assert below["y"] > switch["y"] + switch["height"] and abs(below["x"] - switch["x"]) < 4
        line.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "watching-too-few.png"))
    finally:
        stop()
