"""A page a browser opens and the server refuses is a page of the tool's
(webui/error_pages.py).

A refresh of the page of a pack just deleted must not show
`{"detail":"No such pack"}` alone. A browser opening an address the
server refuses gets *Page not found* (or *Not allowed*) in the tool's
layout, with its menu and a way back; anything else that asks keeps the
short answer its caller reads.
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

#: What a browser sends when it opens an address.
PAGE = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


@pytest.fixture
def config(tmp_path):
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.fixture
def client(config):
    """The admin, signed in."""
    with TestClient(create_app(config)) as client:
        r = client.get("/setup")
        client.post(
            "/setup",
            data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
                  "csrf_token": _csrf(r.text)},
            follow_redirects=False,
        )
        yield client


def _heading(html: str) -> str:
    return re.search(r"<h2>(.*?)</h2>", html).group(1)


def _drawn_in_the_layout(html: str) -> None:
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert 'class="site-menu-button"' in html
    assert '<a href="/packs">Back to the library</a>' in html


def test_a_deleted_packs_page_says_it_is_not_found_in_the_tools_layout(client):
    r = client.get("/packs/3609", headers=PAGE)

    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert '"detail"' not in r.text
    assert _heading(r.text) == "Page not found"
    assert "<title>Page not found - OmniChest 3D</title>" in r.text
    assert "<p>No such pack. It may have been deleted, or the address is wrong.</p>" in r.text
    _drawn_in_the_layout(r.text)


@pytest.mark.parametrize(
    "address",
    [
        "/no/such/address",
        # A part that does not fit its route: no pack is called abc.
        "/packs/abc",
        # Past SQLite's largest number.
        f"/packs/{2**63}",
    ],
)
def test_an_address_that_names_nothing_says_so_in_a_sentence_of_its_own(client, address):
    r = client.get(address, headers=PAGE)

    assert r.status_code == 404
    assert _heading(r.text) == "Page not found"
    assert "<p>Nothing is at this address. It may have been deleted, or the address is wrong.</p>" in r.text
    _drawn_in_the_layout(r.text)


def test_an_address_only_a_form_posts_to_is_not_found_when_opened(client):
    r = client.get("/account/theme", headers=PAGE)

    assert r.status_code == 405
    assert _heading(r.text) == "Page not found"
    _drawn_in_the_layout(r.text)


def test_a_viewer_opening_an_admin_page_is_told_it_is_for_admins(client, config):
    conn = library_db.connect(config.database_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(r.text)},
                follow_redirects=False)

    r = client.get("/admin/libraries", headers=PAGE)

    assert r.status_code == 403
    assert _heading(r.text) == "Not allowed"
    assert "<p>Only admins can open this page.</p>" in r.text
    _drawn_in_the_layout(r.text)


def test_no_session_is_sent_to_log_in_and_back_whatever_the_address(client):
    client.cookies.delete("omnichest_session")

    r = client.get("/no/such/address", headers=PAGE, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Fno%2Fsuch%2Faddress"


@pytest.mark.parametrize(
    "headers",
    [
        # A fetch, an image, a script: anything not asking for HTML.
        {},
        {"Accept": "application/json"},
        {"Accept": "image/avif,image/webp,*/*"},
        # htmx's fragments and the pop-ups' fetches, which send HX-Request.
        {**PAGE, "HX-Request": "true"},
    ],
)
def test_anything_but_a_page_keeps_the_short_answer_its_caller_reads(client, headers):
    r = client.get("/packs/3609", headers=headers)

    assert r.status_code == 404
    assert r.json() == {"detail": "No such pack"}


def test_a_part_that_does_not_fit_keeps_its_list_for_anything_but_a_page(client):
    r = client.get("/packs/abc")

    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["path", "pack_id"]
