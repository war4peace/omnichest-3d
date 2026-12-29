"""The wishlist is the pack list filtered to it.

The wishlist is drawn as Favorites and Packs are, with the same
thumbnails and filtering controls.
"""

import html
import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.execution.pack_scan import scan_pack
from pathlib import Path


def _config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login(client, display_name="owner", password="testpass123"):
    r = client.get("/setup")
    csrf = _extract_csrf(r.text)
    client.post(
        "/setup",
        data={
            "display_name": display_name,
            "password": password,
            "confirm_password": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def _seed_pack(config, tmp_path, name):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()
    return pack_id, model_id


WISHLIST = "/packs?q=wish%3Ayes"


def _become(client, name):
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post(
        "/login",
        data={"display_name": name, "password": "testpass123", "csrf_token": _extract_csrf(r.text)},
        follow_redirects=False,
    )


def _user(config, name, role="viewer"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, name, role=role)
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    return user_id


def _mark(config, user_id, **target):
    conn = library_db.connect(config.config_path)
    library_db.add_mark(conn, user_id, "wishlist", **target)
    conn.close()


def _card(page: str, pack_id: int) -> str:
    """One card's markup, up to the next card."""
    start = page.index(f'<div class="pack-card" data-pack="{pack_id}">')
    end = page.find('<div class="pack-card"', start + 1)
    return page[start : end if end != -1 else len(page)]


def _wished(markup: str) -> list[tuple[str, str]]:
    return [
        (html.unescape(text), html.unescape(title))
        for title, text in re.findall(r'<div class="pack-wished" title="([^"]*)">([^<]*)</div>', markup)
    ]


def test_the_old_address_opens_the_pack_list_filtered_to_the_wishlist(client):
    _login(client)

    r = client.get("/wishlist", follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == WISHLIST


def test_the_header_link_and_the_chip_open_the_filtered_list(client):
    _login(client)

    page = client.get("/packs").text

    assert f'<a href="{WISHLIST}">Wishlist</a>' in page
    chip = re.search(r'<a class="chip"\s+href="([^"]+)"[^>]*>Wishlist</a>', page)
    assert chip and chip.group(1) == WISHLIST
    # On, it lights, and takes the filter off again.
    page = client.get(WISHLIST).text
    chip = re.search(r'<a class="chip is-on"\s+href="([^"]+)"[^>]*>Wishlist</a>', page)
    assert chip and chip.group(1) == "/packs"


def test_the_wishlist_is_the_pack_list_with_thumbnails_and_filters(client, config, tmp_path):
    _login(client, display_name="alice")
    wished, _ = _seed_pack(config, tmp_path, "pack one")
    _seed_pack(config, tmp_path, "pack two")
    _mark(config, 1, pack_id=wished)

    page = client.get(WISHLIST).text

    assert '<input type="search" name="q" value="wish:yes"' in page
    assert 'id="category-select"' in page and 'class="alpha-strip"' in page
    assert f'data-pack="{wished}"' in page and "pack two" not in page
    assert "pack-thumb" in _card(page, wished)


def test_a_card_says_who_wished_the_pack_and_which_models(client, config, tmp_path):
    """Shared: the household reads who wants what, as the page that was
    the wishlist said it."""
    _login(client, display_name="alice")
    pack_id, _ = _seed_pack(config, tmp_path, "pack one")
    other_id, model_id = _seed_pack(config, tmp_path, "pack two")
    bob = _user(config, "bob")
    _mark(config, 1, pack_id=pack_id)
    _mark(config, bob, pack_id=pack_id)
    _mark(config, 1, model_id=model_id)

    page = client.get(WISHLIST).text

    assert _wished(_card(page, pack_id)) == [("Wished by alice, bob", "Wished by alice, bob")]
    assert _wished(_card(page, other_id)) == [("1 model wished by alice", "1 model wished by alice:\nmodel.stl")]


def test_a_list_row_says_it_too(client, config, tmp_path):
    _login(client, display_name="alice")
    pack_id, _ = _seed_pack(config, tmp_path, "pack one")
    _mark(config, 1, pack_id=pack_id)

    page = client.get(WISHLIST + "&view=list", headers={"HX-Request": "true"}).text

    row = page[page.index(f'<tr id="pack-row-{pack_id}"') :]
    assert _wished(row[: row.index("</tr>")]) == [("Wished by alice", "Wished by alice")]


def test_the_line_is_the_wishlists_alone(client, config, tmp_path):
    """Packs is left as it was: the line comes with the filter."""
    _login(client, display_name="alice")
    pack_id, _ = _seed_pack(config, tmp_path, "pack one")
    _mark(config, 1, pack_id=pack_id)

    for address in ("/packs", "/packs?q=pack", "/packs?q=wish%3Ano"):
        assert 'class="pack-wished"' not in client.get(address).text, address


def test_the_models_tooltip_names_ten_and_counts_the_rest(client, config, tmp_path):
    _login(client, display_name="alice")
    dest = tmp_path / "stl_out" / "big pack"
    dest.mkdir(parents=True)
    for n in range(12):
        (dest / f"part {n:02}.stl").write_bytes(b"x")
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    record = UnitRecord(
        unit_id="unit-big",
        display_name="big pack",
        kind="single_archive",
        sources=["/stl_dl/big.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    for model in library_db.list_models(conn, pack_id):
        library_db.add_mark(conn, 1, "wishlist", model_id=model["id"])
    conn.close()

    ((text, title),) = _wished(_card(client.get(WISHLIST).text, pack_id))

    assert text == "12 models wished by alice"
    assert title.split("\n") == [
        "12 models wished by alice:",
        *[f"part {n:02}.stl" for n in range(10)],
        "and 2 more",
    ]


def test_every_card_carries_the_wishlist_beside_the_star(client, config, tmp_path):
    """A pack comes off the wishlist from its card, as from a list row:
    the same compact button, the reader's own wish."""
    _login(client, display_name="alice")
    wished, _ = _seed_pack(config, tmp_path, "pack one")
    plain, _ = _seed_pack(config, tmp_path, "pack two")
    _mark(config, 1, pack_id=wished)

    page = client.get("/packs").text

    for pack_id, on in ((wished, True), (plain, False)):
        marks = re.search(r'<div class="pack-card-marks">(.*?)</div>', _card(page, pack_id), re.S).group(1)
        assert f'action="/marks/favorite/pack/{pack_id}"' in marks
        assert f'action="/marks/wishlist/pack/{pack_id}"' in marks
        assert 'name="compact" value="1"' in marks
        assert ("mark-compact active" in marks) is on


def test_the_wishlist_is_everyones(client, config, tmp_path):
    """A viewer sees what the admin wished, with who, and the button on
    the card is the viewer's own: not on until they wish it too."""
    _login(client, display_name="alice")
    pack_id, _ = _seed_pack(config, tmp_path, "pack one")
    _mark(config, 1, pack_id=pack_id)
    _user(config, "bob")
    _become(client, "bob")

    card = _card(client.get(WISHLIST).text, pack_id)

    assert _wished(card) == [("Wished by alice", "Wished by alice")]
    assert "mark-compact active" not in card
