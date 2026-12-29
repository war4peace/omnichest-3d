"""The search box says what the list was filtered by.

A chip or a letter writes its key into the address and swaps the list,
and the box beside it went on showing the text from before - so the next
thing typed searched without the chip. Resin, then "dragon", was every
dragon (466 on one library, where resin dragons are fewer). Only a
browser shows it: the server drew the right list each time."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

_PACKS = [
    ("Fantasy", "Dragon Bust", "resin"),
    ("Fantasy", "Dragon Egg", "fdm"),
    ("Fantasy", "Knight", "resin"),
]


@pytest.fixture
def library_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    for n, (category, name, technology) in enumerate(_PACKS):
        dest = Path(config.stl_out_path) / category / name
        dest.mkdir(parents=True)
        (dest / "part.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{n}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{n}.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        pack_id = library_db.record_accepted_unit(conn, f"run-{n}", record, scan_pack(dest))
        library_db.set_pack_print_technology(conn, pack_id, technology)
    conn.close()
    base, stop = _serve(config)
    yield base
    stop()


def _cards(page) -> list[str]:
    return sorted(page.locator(".pack-card .pack-name").all_inner_texts())


def _q(page) -> str:
    return parse_qs(urlparse(page.url).query).get("q", [""])[0]


def _box(page):
    return page.locator('.search-bar input[name="q"]')


def test_a_chip_and_a_letter_write_the_box_and_typing_keeps_them(browser, library_server):
    page = browser.new_page()
    login(page, library_server)
    page.goto(f"{library_server}/packs")

    page.click('.filter-chips a.chip:has-text("Resin")')
    expect(_box(page)).to_have_value("type:resin")
    expect(page.locator(".pack-card")).to_have_count(2)

    page.click('.alpha-strip a.alpha:text-is("D")')
    expect(_box(page)).to_have_value("type:resin starts:D")
    assert _cards(page) == ["Dragon Bust"]

    # What is typed next searches with them, not instead of them.
    _box(page).press("End")
    _box(page).press_sequentially(" dragon", delay=10)
    expect(page).to_have_url(re.compile(r"dragon$"))
    assert _q(page) == "type:resin starts:D dragon"
    assert _cards(page) == ["Dragon Bust"]
    expect(page.locator('.filter-chips a.chip.is-on:has-text("Resin")')).to_have_count(1)


def test_letters_typed_while_a_search_runs_are_kept(browser, library_server):
    """The box's own search is answered with the box as it was when it
    asked; anything typed since is newer, and the answer must not put the
    old text back."""
    page = browser.new_page()
    login(page, library_server)
    page.goto(f"{library_server}/packs")

    # Asked for "drag" at once (the box's `search` event has no delay),
    # then typed on before the answer can have come back.
    page.evaluate(
        """() => {
            const box = document.querySelector('.search-bar input[name="q"]');
            box.value = 'drag';
            box.dispatchEvent(new Event('search'));
            box.value = 'dragon egg';
        }"""
    )
    expect(page).to_have_url(f"{library_server}/packs?q=drag")
    expect(page.locator(".pack-card")).to_have_count(2)
    expect(_box(page)).to_have_value("dragon egg")


def test_back_after_a_chip_puts_the_earlier_search_back_in_the_box(browser, library_server):
    page = browser.new_page()
    login(page, library_server)
    page.goto(f"{library_server}/packs?q=dragon")
    page.click('.filter-chips a.chip:has-text("Resin")')
    expect(_box(page)).to_have_value("dragon type:resin")

    page.go_back()

    expect(page).to_have_url(f"{library_server}/packs?q=dragon")
    expect(_box(page)).to_have_value("dragon")
    assert _cards(page) == ["Dragon Bust", "Dragon Egg"]
    assert _q(page) == "dragon"
