"""A marked favorite or wishlist button can still be read.

Reported: favoriting a pack turned its star button into a solid orange
rectangle. The submit button's orange background outranks
`.mark-toggle`'s own, and `.mark-toggle.active` drew the glyph in that
same orange - so every marked button, everywhere, lost its glyph. Only a
browser computes which rule wins.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login
from omnichest3d import library_db

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def _unreadable(page, selector) -> list[str]:
    """Each matching button whose glyph is drawn in its own background."""
    return page.evaluate(
        """(selector) => [...document.querySelectorAll(selector)].filter(b => {
            const s = getComputedStyle(b);
            return s.color === s.backgroundColor;
        }).map(b => b.className + ' ' + b.textContent.trim())""",
        selector,
    )


def test_a_marked_button_shows_its_glyph_everywhere(browser, live_server, tmp_path):
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)
    conn = library_db.connect(tmp_path / "config")
    owner = library_db.get_user_id_by_name(conn, "owner")
    for kind in ("favorite", "wishlist"):
        library_db.add_mark(conn, owner, kind, pack_id=pack_id)
        library_db.add_mark(conn, owner, kind, model_id=model_id)
    conn.close()

    page.goto(f"{base}/packs/{pack_id}")          # the pack's own buttons and its model row's
    expect(page.locator(".mark-toggle.active")).to_have_count(4)
    assert _unreadable(page, ".mark-toggle") == []

    page.goto(f"{base}/packs?view=grid")           # the card's star
    expect(page.locator(".pack-card .mark-favorite.active")).to_have_count(1)
    assert _unreadable(page, ".mark-toggle") == []

    page.goto(f"{base}/packs?view=list")           # the row's star and compact wishlist
    expect(page.locator(".pack-table .mark-toggle.active")).to_have_count(2)
    assert _unreadable(page, ".mark-toggle") == []


def test_favoriting_a_pack_leaves_a_check_to_see(browser, live_server):
    """The steps: a pack page, the star, a click."""
    base, pack_id, _model_id = live_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    star = page.locator(f'form[action="/marks/favorite/pack/{pack_id}"] button')
    expect(star).to_have_text("☆")
    width = star.bounding_box()["width"]

    star.click()

    # A set mark is a ✓, as the wishlist's is.
    expect(star).to_have_text("✓")
    expect(star).to_have_class("mark-toggle mark-favorite active")
    assert _unreadable(page, f'form[action="/marks/favorite/pack/{pack_id}"] button') == []
    # ☆ and ✓ are not the same width; the button is, so nothing beside it moves.
    assert abs(star.bounding_box()["width"] - width) < 0.5
