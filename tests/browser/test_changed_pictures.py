"""A picture that changes behind a page is shown changed: after another
cover is chosen, the pack's page must not go on showing the old one. The
browser keeps an image for a week without asking again, so a cover or a
model's render that changes has to change its address too."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from tests.browser.conftest import _config, _cube_stl_bytes, _serve, login
from omnichest3d import library_db
from omnichest3d.execution import covers
from omnichest3d.execution.reconcile import reconcile_library

sync_api = pytest.importorskip("playwright.sync_api")

RED, BLUE = (220, 30, 30), (30, 30, 220)


def _jpeg(path, colour, size=(600, 400)):
    Image.new("RGB", size, colour).save(path, format="JPEG")


def _png(colour) -> bytes:
    out = BytesIO()
    Image.new("RGB", (64, 64), colour).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def two_pictures(tmp_path):
    config = _config(tmp_path)
    folder = tmp_path / "stl_out" / "War" / "Golden Ark"
    folder.mkdir(parents=True)
    (folder / "golden ark.stl").write_bytes(_cube_stl_bytes())
    _jpeg(folder / "Golden Ark.jpg", RED)
    (folder / "PNG").mkdir()
    _jpeg(folder / "PNG" / "golden ark1.jpg", BLUE, size=(500, 500))
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(folder))["id"]
    covers.render_and_record(conn, pack_id, folder)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, _png(RED))
    conn.close()
    base, stop = _serve(config)
    yield base, config, folder, pack_id, model_id
    stop()


def _colour_of(page, selector) -> list[int]:
    """The middle pixel of an image on the page, as drawn."""
    page.wait_for_function(
        "(s) => { const i = document.querySelector(s); return i && i.complete && i.naturalWidth > 0; }",
        arg=selector,
    )
    return page.evaluate(
        """(s) => {
            const img = document.querySelector(s);
            const c = document.createElement('canvas');
            c.width = img.naturalWidth; c.height = img.naturalHeight;
            const g = c.getContext('2d');
            g.drawImage(img, 0, 0);
            return Array.from(g.getImageData(c.width >> 1, c.height >> 1, 1, 1).data.slice(0, 3));
        }""",
        selector,
    )


def _is(colour, rgb) -> bool:
    return all(abs(a - b) < 40 for a, b in zip(colour, rgb, strict=True))


def test_a_cover_chosen_again_is_shown_on_the_pack_page_and_its_card(browser, two_pictures):
    base, config, folder, pack_id, _ = two_pictures
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    assert _is(_colour_of(page, "#detail-preview img"), RED)
    page.goto(f"{base}/packs?q=Golden")
    assert _is(_colour_of(page, f'a.pack-card-link[href="/packs/{pack_id}"] img'), RED)

    conn = library_db.connect(config.config_path)
    chosen = folder / "PNG" / "golden ark1.jpg"
    library_db.set_pack_cover(conn, pack_id, "PNG/golden ark1.jpg", covers.COVER_SOURCE_ADMIN, covers.sha1_of(chosen))
    covers.render_and_record(conn, pack_id, folder)
    conn.close()

    page.goto(f"{base}/packs/{pack_id}")
    assert _is(_colour_of(page, "#detail-preview img"), BLUE)
    page.goto(f"{base}/packs?q=Golden")
    assert _is(_colour_of(page, f'a.pack-card-link[href="/packs/{pack_id}"] img'), BLUE)


def test_a_model_drawn_again_is_shown_drawn_again(browser, two_pictures):
    """An orientation saved, or a model file changed, draws its
    thumbnail again behind the same model."""
    base, config, _, pack_id, model_id = two_pictures
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    row = f"#model-{model_id} .thumb-cell img"
    assert _is(_colour_of(page, row), RED)

    conn = library_db.connect(config.config_path)
    library_db.replace_thumbnail(conn, model_id, _png(BLUE))
    conn.close()

    page.goto(f"{base}/packs/{pack_id}")
    assert _is(_colour_of(page, row), BLUE)
