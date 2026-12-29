"""The action dock and a read-only library, in a real browser.

What only a browser can show: a tick on a pack in a library that cannot
be written greys the dock's four folder movers and says why - on the
buttons and in a line below them - and keeps doing so after that pack has
left the screen, because the reason travels with the selection. The
server's half is tests/unit/test_library_writers.py.
"""

from __future__ import annotations

import os

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_library_walks import _config, _pack
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

SENTENCE = (
    "“Models” is read-only (the share is mounted read-only), so nothing in it can be renamed, moved or deleted."
)
MOVERS = ("Change category…", "Rename…", "Merge…", "Delete…")


@pytest.fixture
def two_libraries(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "Alpha")
    _pack(tmp_path / "stl_lib", "Cat", "Beta")
    _pack(tmp_path / "Models", "Fantasy", "Dragon")
    reconcile_library(config)
    real = os.statvfs
    models = str(tmp_path / "Models")

    def statvfs(path):
        found = real(path)
        if str(path) == models:
            return os.statvfs_result((*found[:8], found.f_flag | os.ST_RDONLY, found.f_namemax))
        return found

    monkeypatch.setattr(library_folders.os, "statvfs", statvfs)
    conn = library_db.connect(config.config_path)
    ids = {row["display_name"]: row["id"] for row in library_db.list_packs(conn)}
    conn.close()
    base, stop = _serve(config)
    yield base, ids
    stop()


def _box(page, pack_id):
    return page.locator(f'input.pack-select[value="{pack_id}"]')


def _mover(page, label):
    return page.locator(".dock button", has_text=label)


def test_a_read_only_pack_in_the_selection_greys_the_movers_and_says_why(browser, two_libraries):
    base, ids = two_libraries
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs")

    _box(page, ids["Alpha"]).check()
    _box(page, ids["Beta"]).check()
    for label in MOVERS:
        expect(_mover(page, label)).to_be_enabled()
    expect(page.locator(".dock [data-selection-refusal]")).to_be_hidden()

    _box(page, ids["Dragon"]).check()
    for label in MOVERS:
        expect(_mover(page, label)).to_be_disabled()
        expect(_mover(page, label)).to_have_attribute("title", SENTENCE)
    expect(page.locator(".dock [data-selection-refusal]")).to_have_text(SENTENCE)
    # The others are not the library's to refuse.
    expect(page.locator(".dock button", has_text="Pick covers")).to_be_enabled()

    # Off screen, still ticked, still refused.
    page.goto(f'{base}/packs?q=in:"Cat"')
    expect(_box(page, ids["Dragon"])).to_have_count(0)
    expect(_mover(page, "Rename…")).to_be_disabled()

    page.goto(f"{base}/packs")
    _box(page, ids["Dragon"]).uncheck()
    for label in MOVERS:
        expect(_mover(page, label)).to_be_enabled()
    expect(page.locator(".dock [data-selection-refusal]")).to_be_hidden()
