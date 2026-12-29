"""The pack page's Maximize cover.

Under the pack's picture sat View in 3D, Open full window and the first
model's file name - three things about a model, under a picture that is
usually the pack's cover. They went, and Maximize cover took their
place: the picture as large as the window holds, in a pop-up (base.html,
data-image-modal with data-image-maximize), opened from the button or
from the picture itself. A pack with no cover shows its first model's
picture there, and gets the same button. The browser half is
tests/browser/test_cover_maximize.py.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.webui.app import create_app
from tests.unit.test_webui_admin_packs import _config, _login_as_admin, _seed_pack

_PNG = b"\x89PNG\r\n\x1a\nfake"


def _unversioned(html: str) -> str:
    """The page with each picture's `?v=` taken off: these tests ask
    which picture a page names, not which drawing of it."""
    return re.sub(r"\?v=\d+", "", html)


#: A picture a page names that is drawn from the database - a model's
#: thumbnail or a pack's cover - by its address with what follows it. A
#: cover candidate's address is not one: its route validates by the
#: file's own mtime and size.
_DRAWN_PICTURE = re.compile(r'"(/(?:thumbnails/\d+|packs/\d+/cover(?:/full)?)(?:\?[^"]*)?)"')


def drawn_pictures(html: str) -> list[str]:
    """Every address on a page of a picture drawn from the database."""
    return _DRAWN_PICTURE.findall(html)


def draw_every_picture(conn, cover_pack_ids=(), at: str = "2026-10-25T10:11:12+00:00") -> None:
    """A thumbnail drawn `at` for every model, and a cover drawn now for
    each pack in `cover_pack_ids` from its first picture - what the
    renderer would have left."""
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO images.thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, ?)",
            [(row[0], _PNG, at) for row in conn.execute("SELECT id FROM models")],
        )
    for pack_id in cover_pack_ids:
        first = conn.execute(
            "SELECT relative_path FROM pack_files WHERE pack_id = ? AND lower(relative_path) LIKE '%.jpg' "
            "ORDER BY relative_path LIMIT 1",
            (pack_id,),
        ).fetchone()[0]
        library_db.set_pack_cover(conn, pack_id, first, "admin", "sha")
        library_db.record_pack_cover_thumbnail(conn, pack_id, _PNG)


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _preview(page: str) -> str:
    return page.split('id="detail-preview"', 1)[1].split('<div class="list-head">', 1)[0]


def _links(preview: str) -> list[str]:
    return re.findall(r"<a [^>]*data-image-modal[^>]*>", preview)


def test_a_pack_with_a_cover_maximizes_its_cover(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path, files=("23S3_daugther_autumn_b_ps.stl", "hero.png"))
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, _PNG)
    library_db.set_pack_cover(conn, pack_id, "hero.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, _PNG)
    conn.close()

    preview = _preview(_unversioned(client.get(f"/packs/{pack_id}").text))

    picture, button = _links(preview)
    full = f"/packs/{pack_id}/cover/full"
    for link in (picture, button):
        assert f'href="{full}"' in link
        assert f'data-image-modal="{full}"' in link
        assert "data-image-maximize" in link
        assert 'data-image-title="doomed pack"' in link
    assert f'data-image-fallback="/packs/{pack_id}/cover"' in button
    assert ">Maximize cover</a>" in preview
    # What used to sit here, about a model rather than the cover.
    assert "23S3_daugther_autumn_b_ps.stl" not in preview
    assert "View in 3D" not in preview
    assert "Open full window" not in preview


def test_a_pack_without_a_cover_maximizes_its_models_picture(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, _PNG)
    conn.close()

    preview = _preview(_unversioned(client.get(f"/packs/{pack_id}").text))

    picture, button = _links(preview)
    big = f"/packs/{pack_id}/preview/{model_id}"
    assert f'data-image-modal="{big}"' in picture and f'data-image-modal="{big}"' in button
    assert f'data-image-fallback="/thumbnails/{model_id}"' in button
    assert ">Maximize cover</a>" in preview


def test_a_pack_with_no_picture_has_nothing_to_maximize(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)

    preview = _preview(client.get(f"/packs/{pack_id}").text)

    assert "No preview" in preview
    assert "Maximize cover" not in preview
    assert not _links(preview)


def test_a_cover_chosen_again_is_a_new_address_on_the_page(client, config, tmp_path):
    """After another cover is chosen, a pack's page must not go on
    showing the old one, which a browser keeps for a week at an
    unchanged address. Each address carries the moment its picture was
    drawn."""
    _login_as_admin(client)
    pack_id, _ = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.set_pack_cover(conn, pack_id, "hero.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, _PNG)
    first = library_db.get_pack_cover_generated_at(conn, pack_id)
    conn.close()
    drawn = "".join(ch for ch in first if ch.isdigit())

    preview = _preview(client.get(f"/packs/{pack_id}").text)
    assert f'src="/packs/{pack_id}/cover/full?v={drawn}"' in preview
    assert f'data-image-fallback="/packs/{pack_id}/cover?v={drawn}"' in preview

    conn = library_db.connect(config.config_path)
    library_db.set_pack_cover(conn, pack_id, "other.png", "admin", "sha2")
    library_db.record_pack_cover_thumbnail(conn, pack_id, _PNG)
    conn.close()

    preview = _preview(client.get(f"/packs/{pack_id}").text)
    assert f"?v={drawn}" not in preview
    assert f"/packs/{pack_id}/cover/full?v=" in preview


def test_an_address_carries_the_digits_of_the_moment_and_nothing_without_one():
    from omnichest3d.webui.http_cache import versioned

    drawn = "2026-10-20T21:57:12.186872+00:00"
    assert versioned("/packs/3/cover", drawn) == "/packs/3/cover?v=202610202157121868720000"
    assert versioned("/thumbnails/7", None) == "/thumbnails/7"
