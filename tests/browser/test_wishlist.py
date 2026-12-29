"""The wishlist drawn as the pack list.

The wishlist is drawn as Favorites and Packs are, with the same
thumbnails and filtering controls. What fits where
- the + beside the star in a card's corner, the "Wished by" line under a
row's name inside the picture's height - is the browser's to work out,
so these are browser tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

WISHLIST = "/packs?q=wish%3Ayes"

#: Long enough to take both of a list row's lines at 1280 wide (the
#: test checks), as real names of 95 characters do.
_LONG = (
    "Ancient Dragon of the Northern Wastes with Rider, Base, Alternate Wings, "
    "Treasure Hoard and Diorama Scenery Collectors Bundle"
)


@pytest.fixture
def wish_server(tmp_path):
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    for n, name in enumerate([_LONG, *[f"pack {n:02d}" for n in range(11)]]):
        dest = Path(config.stl_out_path) / "Fantasy" / name
        dest.mkdir(parents=True)
        (dest / "model.stl").write_bytes(b"solid stub")
        record = UnitRecord(
            unit_id=f"unit-{n}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{n}.zip"],
            destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
        )
        library_db.record_accepted_unit(conn, f"run-{n}", record, scan_pack(dest))
    conn.close()
    base, stop = _serve(config)
    yield base, config
    stop()


def _wish(config, *names: str) -> None:
    """The first account's wishes - "owner", once login() has made it."""
    conn = library_db.connect(config.config_path)
    for name in names:
        (pack_id,) = conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()
        library_db.add_mark(conn, 1, "wishlist", pack_id=pack_id)
    conn.close()


def _box(locator) -> dict:
    return locator.bounding_box()


@pytest.mark.parametrize("width", [1280, 1920])
def test_the_star_and_the_plus_share_the_cards_corner(browser, wish_server, width):
    base, config = wish_server
    page = browser.new_page(viewport={"width": width, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")

    for card in page.locator(".pack-card").all():
        frame = _box(card)
        tick = _box(card.locator(".pack-select"))
        star = _box(card.locator(".mark-favorite"))
        plus = _box(card.locator(".mark-wishlist"))
        # One line, the star's size, inside the card and clear of the tick.
        assert abs(star["y"] - plus["y"]) <= 1 and abs(star["height"] - plus["height"]) <= 1
        assert abs(star["width"] - plus["width"]) <= 1
        assert star["x"] + star["width"] <= plus["x"]
        assert plus["x"] + plus["width"] <= frame["x"] + frame["width"]
        assert tick["x"] + tick["width"] + 8 <= star["x"]


#: Each glyph's own width, as the text inside the button draws it.
_GLYPH = """b => { const t = [...b.childNodes].find(n => n.nodeType === 3 && n.textContent.trim());
  const at = t.textContent.indexOf(t.textContent.trim()); const r = document.createRange();
  r.setStart(t, at); r.setEnd(t, at + 1); return r.getBoundingClientRect().width; }"""


def test_a_cards_star_and_plus_are_their_glyph_with_5_px_round_it(browser, wish_server):
    """The icons in the buttons keep their size, with 5 px around them.
    With a ✓ among them, the widest glyph a mark has; a list row's keep
    their size."""
    base, config = wish_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    _wish(config, "pack 03")
    page.goto(f"{base}/packs")
    row_font = 16.8  # 1.05rem, a list row's glyph, as it was on cards

    glyphs = set()
    for button in page.locator(".pack-card-marks button").all():
        style = button.evaluate(
            "b => { const s = getComputedStyle(b);"
            " return {fontSize: s.fontSize, paddingTop: s.paddingTop, paddingBottom: s.paddingBottom}; }"
        )
        box = _box(button)
        glyphs.add(button.inner_text().strip())
        assert float(style["fontSize"][:-2]) == pytest.approx(row_font)
        assert style["paddingTop"] == style["paddingBottom"] == "5px"
        assert box["height"] == pytest.approx(row_font + 10, abs=0.5)
        assert box["width"] == pytest.approx(row_font + 10, abs=0.5)
        # The glyph inside its em, so 5 px or more each side of it.
        assert button.evaluate(_GLYPH) <= row_font + 0.5
    assert glyphs == {"☆", "+", "✓"}

    page.goto(f"{base}/packs?view=list")
    row_star = _box(page.locator(".pack-star-cell .mark-favorite").first)
    assert row_star["width"] == pytest.approx(48, abs=0.5)


def test_the_star_and_the_plus_show_only_while_the_pointer_is_on_the_card(browser, wish_server):
    """The marks take up space on a small thumbnail, so they show only
    with the large picture. A pack wished or starred hides them too; a
    key bringing focus into the card shows them."""
    base, config = wish_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    _wish(config, "pack 03")
    page.goto(f"{base}/packs")
    page.mouse.move(1, 1)
    first = page.locator('.pack-card:has(.pack-name:text-is("pack 03"))')
    second = page.locator('.pack-card:has(.pack-name:text-is("pack 04"))')
    expect(first.locator(".mark-wishlist")).to_have_text("✓")

    for card in page.locator(".pack-card").all():
        expect(card.locator(".pack-card-marks")).to_have_css("opacity", "0")

    first.locator(".pack-thumb-frame").hover()
    expect(first.locator(".pack-card-marks")).to_have_css("opacity", "1")
    second.locator(".pack-name").hover()
    expect(first.locator(".pack-card-marks")).to_have_css("opacity", "0")
    expect(second.locator(".pack-card-marks")).to_have_css("opacity", "1")

    page.mouse.move(1, 1)
    expect(second.locator(".pack-card-marks")).to_have_css("opacity", "0")
    first.locator(".pack-select").focus()
    page.keyboard.press("Tab")
    expect(first.locator(".mark-favorite")).to_be_focused()
    expect(first.locator(".pack-card-marks")).to_have_css("opacity", "1")


def test_a_card_takes_a_pack_off_the_wishlist(browser, wish_server):
    base, config = wish_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    _wish(config, "pack 03", "pack 04")
    page.goto(f"{base}{WISHLIST}")
    expect(page.locator(".pack-card")).to_have_count(2)
    card = page.locator('.pack-card:has(.pack-name:text-is("pack 03"))')
    expect(card.locator(".pack-wished")).to_have_text("Wished by owner")
    button = card.locator(".mark-wishlist")
    expect(button).to_have_text("✓")
    where = _box(button)

    button.click()

    expect(card.locator(".mark-wishlist")).to_have_text("+")
    expect(card.locator(".mark-wishlist")).to_have_attribute("aria-pressed", "false")
    # Swapped in place: nothing beside it moved.
    assert _box(card.locator(".mark-wishlist")) == where
    page.reload()
    expect(page.locator(".pack-card")).to_have_count(1)
    expect(page.locator(".pack-name")).to_have_text("pack 04")


def test_the_wished_line_stays_inside_the_card(browser, wish_server):
    base, config = wish_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    _wish(config, _LONG)
    page.goto(f"{base}{WISHLIST}")

    card = _box(page.locator(".pack-card"))
    line = _box(page.locator(".pack-wished"))

    assert card["x"] <= line["x"] and line["x"] + line["width"] <= card["x"] + card["width"]
    assert line["y"] + line["height"] <= card["y"] + card["height"]


def test_a_row_keeps_the_pictures_height_with_its_wished_line(browser, wish_server):
    """A list row's height is its picture's, every cell clamped to it
    (architecture.md, the list view): a two-line name and the line under
    it fit inside."""
    base, config = wish_server
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    _wish(config, _LONG)
    page.goto(f"{base}/packs?view=list")
    row = page.locator('#library tr[data-pack]:has(.pack-row-name a:text-is("%s"))' % _LONG)
    name = row.locator(".pack-row-name")
    # The premise: the name really takes both of its lines.
    assert _box(name)["height"] > 1.5 * float(name.evaluate("el => getComputedStyle(el).lineHeight")[:-2])
    plain = _box(row)["height"]

    page.goto(f"{base}{WISHLIST}")
    expect(page.locator("#library tr[data-pack]")).to_have_count(1)
    expect(row.locator(".pack-wished")).to_have_text("Wished by owner")

    assert abs(_box(row)["height"] - plain) <= 1
    cell = _box(row.locator(".pack-name-cell"))
    line = _box(row.locator(".pack-wished"))
    assert line["y"] + line["height"] <= cell["y"] + cell["height"]
