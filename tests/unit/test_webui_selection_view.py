"""The action dock's Show: which packs the selection holds, and where
each one is.

A selection is built across categories and survives every filter, so
the dock's count was all it said about the packs in it. Show lists them
in a pop-up over the list - by category, each linked to its page and to
its category's list, each with a x that takes it out of the selection.
The browser half is tests/browser/test_selection_view.py.
"""

from __future__ import annotations

import html
import re
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.webui.app import create_app
from tests.unit.test_webui_admin_packs import _config, _login_as_admin, _login_as_viewer, _seed_pack


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _text(page_html: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())


def _show(client, ids, **headers):
    return client.get("/packs/selection", params={"ids": ids, "back": "/packs?q=dragon"}, headers=headers)


def _dock(page: str) -> str:
    return page.split('class="dock"', 1)[1].split("</aside>", 1)[0]


# --- the dock ---


def test_show_sits_between_the_count_and_clear_for_every_account(client, config, tmp_path):
    _login_as_admin(client)
    _seed_pack(config, tmp_path)

    for who in ("admin", "viewer"):
        if who == "viewer":
            _login_as_viewer(client, config)
        head = _dock(client.get("/packs").text).split('class="dock-head"', 1)[1].split("</div>", 1)[0]
        count, show, clear = (head.index(marker) for marker in ("data-selection-count", "Show</button>", "Clear"))
        assert count < show < clear, who
        assert 'formaction="/packs/selection"' in head
        assert 'data-fetch-modal="Selected packs"' in head
        assert 'data-selection-min="1"' in head


def test_the_admin_pair_that_hides_packs_is_hide_and_unhide(client, config, tmp_path):
    """Renamed from Hide / Show so the panel never has two buttons of one
    name."""
    _login_as_admin(client)
    _seed_pack(config, tmp_path)

    dock = _dock(client.get("/packs").text)

    assert re.search(r'value="off"[^>]*formaction="/packs/bulk/hidden">Unhide</button>', dock, re.S)
    assert len(re.findall(r">Show</button>", dock)) == 1


# --- the list ---


def test_the_route_is_not_taken_for_a_pack_page(client, config, tmp_path):
    """/packs/{pack_id} matches any second segment; declared after it,
    this would be a 422 for "selection" not being a number."""
    _login_as_admin(client)

    assert client.get("/packs/selection").status_code == 200


def test_the_list_is_by_category_with_a_link_to_each_pack_and_category(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path, name="Warden Dragon", category="Fantasy", files=("a.stl", "b.stl"))
    b, _ = _seed_pack(config, tmp_path, name="bearing holder", files=("c.stl",))
    c, _ = _seed_pack(config, tmp_path, name="Castle Wall", category="Fantasy", files=("d.stl",))
    d, _ = _seed_pack(config, tmp_path, name="Couch Clamp", category="Household", files=("e.stl",))

    page = _show(client, [a, b, c, d]).text
    text = _text(page)

    assert "4 selected, by category." in text
    # "_" sorts before a letter, as it does in the category list.
    assert re.search(
        rf"bearing holder {UNSORTED_CATEGORY_NAME} 1 × Castle Wall Fantasy 1 × "
        rf"Warden Dragon Fantasy 2 × Couch Clamp Household 1 ×",
        text,
    )
    assert f'<a href="/packs/{a}">Warden Dragon</a>' in page
    assert f'<a href="/packs?q={quote("in:Fantasy", safe="")}">Fantasy</a>' in page
    assert sorted(int(i) for i in re.findall(r'data-selection-remove="(\d+)"', page)) == sorted([a, b, c, d])
    assert 'data-selection="omnichest.selection"' in page
    assert 'href="/packs?q=dragon" data-modal-dismiss>Close</a>' in page
    assert "data-selection-stale=" not in page


def test_ids_that_name_no_pack_are_handed_back_as_stale(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path)

    page = _show(client, [a, 999999, 999998]).text

    assert 'data-selection-stale="999998 999999"' in page
    assert "2 of the packs you had selected are no longer in the library" in _text(page)
    assert "1 selected, by category." in _text(page)


def test_a_viewer_is_not_shown_a_hidden_pack_by_having_ticked_it(client, config, tmp_path):
    _login_as_admin(client)
    shown, _ = _seed_pack(config, tmp_path, name="for everyone")
    hidden, _ = _seed_pack(config, tmp_path, name="grown up")
    conn = library_db.connect(config.config_path)
    library_db.set_pack_hidden(conn, [hidden], hidden=True)
    conn.close()

    assert "grown up" in _show(client, [shown, hidden]).text  # an admin sees it

    _login_as_viewer(client, config)
    page = _show(client, [shown, hidden]).text

    assert "grown up" not in page
    assert "for everyone" in page
    assert f'data-selection-stale="{hidden}"' in page


def test_the_pop_up_is_answered_with_the_fragment_alone(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path)

    fragment = _show(client, [a], **{"HX-Request": "true"}).text

    assert "<html" not in fragment.lower()
    assert fragment.lstrip().startswith("<div class=\"selection-view\" data-selection=\"omnichest.selection\">")
    assert "data-modal-dismiss" in fragment


def test_nothing_selected_says_so(client, config, tmp_path):
    _login_as_admin(client)

    page = _show(client, []).text

    assert re.search(r"<p data-selection-empty>Nothing is selected.</p>", page)
    assert not re.search(r'data-selection-remove="', page)


def test_the_return_address_stays_on_the_site(client, config, tmp_path):
    _login_as_admin(client)

    page = client.get("/packs/selection", params={"back": "//evil.example"}).text

    assert 'href="/packs" data-modal-dismiss>Close</a>' in page


def test_signed_out_is_sent_to_log_in(client, config, tmp_path):
    response = client.get("/packs/selection", follow_redirects=False)

    assert response.status_code in (302, 303, 307)
    assert "/login" in response.headers["location"]
