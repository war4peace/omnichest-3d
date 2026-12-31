"""The action dock and the selection under it.

The selection itself lives in the browser - a Set in sessionStorage,
re-applied on every htmx settle - because it has to survive things the
server never sees: a filter click swaps the list out from under the
ticks, and the packs picked before the filter are no longer on the page.
What CAN be tested here is the contract between the two: the markup the
browser needs to find, and every route the dock's buttons submit to.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.admin_common import safe_back
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by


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


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_admin(client, name="owner"):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": name, "password": "testpass123",
              "confirm_password": "testpass123", "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _seed(config, tmp_path, name, unit_id, images=()):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "_UNSORTED" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    for image in images:
        (dest / image).write_bytes(_PNG)
    record = UnitRecord(
        unit_id=unit_id, display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id


# An 8x8 PNG, real enough for the cover renderer to decode.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000080000000808020000004b6d29"
    "dc0000001449444154789c633c6123c7800d3061151db41200e7fe013206f233"
    "a90000000049454e44ae426082"
)


# --- the dock and its selection contract ---


def test_the_dock_renders_outside_the_region_the_filters_swap(client, config, tmp_path):
    """The dock holds state only the browser has. If it sat inside
    #library it would be swapped away on the first filter click, taking
    the selection's only visible readout with it - which is exactly the
    bug the filter row had."""
    _login_admin(client)
    _seed(config, tmp_path, "dragon", "unit-1")

    body = client.get("/packs").text
    dock_at = body.index('class="dock"')
    library_at = body.index('id="library"')

    assert dock_at < library_at
    assert 'class="dock"' not in client.get("/packs", headers={"HX-Request": "true"}).text


def test_a_card_checkbox_belongs_to_the_dock_form_by_id(client, config, tmp_path):
    """Nesting forms is invalid HTML and every card already holds the
    favourite button's own. The `form` attribute is what lets a checkbox
    inside a card submit with the dock - and it is resolved as each
    element lands, so cards appended by scrolling join without any
    re-binding."""
    _login_admin(client)
    _seed(config, tmp_path, "dragon", "unit-1")

    body = client.get("/packs").text

    assert 'id="dock-form"' in body
    assert 'form="dock-form"' in body
    chunk = client.get("/packs", params={"chunk": 1}, headers={"HX-Request": "true"}).text
    assert 'form="dock-form"' in chunk        # appended cards too


def test_the_buttons_declare_what_they_need_and_where_they_go(client, config, tmp_path):
    _login_admin(client)
    _seed(config, tmp_path, "dragon", "unit-1")

    body = client.get("/packs").text

    assert 'data-selection-min="1"' in body    # favourite, covers
    assert 'data-selection-min="2"' in body    # merge
    assert 'data-selection-count' in body
    assert 'data-selection-clear' in body
    # The key the browser keeps the ticks under - the dock's, apart from
    # each pack page's selection.
    assert 'data-selection="omnichest.selection"' in body
    assert 'formaction="/packs/covers/queue"' in body
    assert 'formaction="/admin/packs/merge"' in body


# --- bulk favourite ---


def test_favouriting_a_selection_marks_every_pack_in_it(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    b = _seed(config, tmp_path, "castle", "unit-2")
    c = _seed(config, tmp_path, "gearbox", "unit-3")
    token = _csrf(client.get("/packs").text)

    r = client.post("/packs/bulk/favorite",
                    data={"ids": [a, b], "mark": "on", "csrf_token": token, "back": "/packs?q=&sort=added"},
                    follow_redirects=False)

    assert r.status_code == 303
    conn = library_db.connect(config.config_path)
    assert library_db.pack_marks_for_user(conn, a, 1)[0] is True
    assert library_db.pack_marks_for_user(conn, b, 1)[0] is True
    assert library_db.pack_marks_for_user(conn, c, 1)[0] is False
    conn.close()


def test_a_viewer_s_bulk_favourite_skips_a_hidden_pack(client, config, tmp_path):
    """The dock's three forms have one rule, so a viewer's mark on a
    hidden pack is refused as quietly as the name."""
    _login_admin(client)
    secret = _seed(config, tmp_path, "secret", "unit-1")
    plain = _seed(config, tmp_path, "castle", "unit-2")
    conn = library_db.connect(config.config_path)
    library_db.set_pack_hidden(conn, [secret], hidden=True)
    kid = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, kid, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(r.text)},
                follow_redirects=False)
    token = _csrf(client.get("/packs").text)

    r = client.post("/packs/bulk/favorite", data={"ids": [secret, plain], "mark": "on", "csrf_token": token},
                    follow_redirects=False)

    assert r.status_code == 303
    conn = library_db.connect(config.config_path)
    assert library_db.pack_marks_for_user(conn, plain, kid)[0] is True
    assert library_db.pack_marks_for_user(conn, secret, kid)[0] is False
    conn.close()


def test_unfavouriting_a_selection_is_the_same_button_the_other_way(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    token = _csrf(client.get("/packs").text)
    client.post("/packs/bulk/favorite", data={"ids": [a], "mark": "on", "csrf_token": token},
                follow_redirects=False)

    client.post("/packs/bulk/favorite", data={"ids": [a], "mark": "off", "csrf_token": token},
                follow_redirects=False)

    conn = library_db.connect(config.config_path)
    assert library_db.pack_marks_for_user(conn, a, 1)[0] is False
    conn.close()


def test_a_bulk_action_returns_to_the_list_it_came_from_and_says_the_selection_is_spent(
    client, config, tmp_path
):
    """The browser holds the selection, so only the browser can drop it -
    and only once the server confirms the action happened."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    token = _csrf(client.get("/packs").text)

    r = client.post("/packs/bulk/favorite",
                    data={"ids": [a], "mark": "on", "csrf_token": token,
                          "back": "/packs?q=starts%3AD&sort=name"},
                    follow_redirects=False)

    assert r.headers["location"] == "/packs?q=starts%3AD&sort=name&selection=clear"


def test_a_bulk_action_refuses_to_return_off_site(client, config, tmp_path):
    """`back` arrives on a form, so it is a string a reader can edit.
    "//evil.example" is a protocol-relative URL every browser reads as
    another host, which is how a redirect becomes an open one."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    token = _csrf(client.get("/packs").text)

    for hostile in ("//evil.example/", "https://evil.example/", "javascript:alert(1)"):
        r = client.post("/packs/bulk/favorite",
                        data={"ids": [a], "mark": "on", "csrf_token": token, "back": hostile},
                        follow_redirects=False)
        assert r.headers["location"] == "/packs?selection=clear", hostile


# What a browser reads as another host, though it starts with one "/": a
# backslash is read as "/", and a tab or a newline is dropped from a
# link (measured in Chromium).
_OFF_SITE = ("/\\evil.example", "/\\\\evil.example", "/\t/evil.example", "/\n/evil.example", "//evil.example",
             " //evil.example", "https://evil.example/", "javascript:alert(1)", "")


@pytest.mark.parametrize("hostile", _OFF_SITE)
def test_safe_back_refuses_a_backslash_host(hostile):
    assert safe_back(hostile) == "/packs"


@pytest.mark.parametrize(
    "back",
    [
        "/packs",
        "/packs/12",
        "/packs?q=starts%3AD&sort=name",
        "/packs?q=red+dragon&selection=clear",
        # The dock sends location.pathname + search, where a browser
        # leaves these as they were typed.
        "/packs?q=!dragon,tag:wip&view=list",
        "/admin/libraries/add/2",
    ],
)
def test_safe_back_keeps_every_address_the_pages_send(back):
    assert safe_back(back) == back


@pytest.mark.parametrize("page", ["/tags/bulk", "/packs/selection", "/admin/packs/delete"])
def test_a_page_never_links_back_off_site(client, config, tmp_path, page):
    """The three pages that draw `back` as their Back or Cancel link.
    A redirect to "/\\evil.example" is safe - the Location header carries
    "/%5Cevil.example" - but a link is not escaped that way."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")

    for hostile in ("/\\evil.example", "/\t/evil.example"):
        resp = client.get(page, params={"ids": [a], "back": hostile})
        assert resp.status_code == 200
        assert "evil.example" not in resp.text, (page, hostile)


def test_an_id_that_no_longer_names_a_pack_is_dropped_not_fatal(client, config, tmp_path):
    """A selection is held across filters and page loads, so it easily
    outlives one of the packs in it - a merge consumes four ids and makes
    a fifth. Failing the whole action would punish the reader for the one
    thing they could not have known."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    token = _csrf(client.get("/packs").text)

    r = client.post("/packs/bulk/favorite",
                    data={"ids": [a, 9999], "mark": "on", "csrf_token": token},
                    follow_redirects=False)

    assert r.status_code == 303
    conn = library_db.connect(config.config_path)
    assert library_db.pack_marks_for_user(conn, a, 1)[0] is True
    conn.close()


def test_a_bulk_mark_needs_its_csrf_token(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")

    r = client.post("/packs/bulk/favorite", data={"ids": [a], "mark": "on", "csrf_token": "wrong"},
                    follow_redirects=False)

    assert r.status_code == 403


# --- the cover queue ---


def test_the_cover_queue_walks_the_selection_one_pack_at_a_time(client, config, tmp_path):
    """One image cannot be the cover of several packs even in principle -
    pack_covers.relative_path is relative to the pack's OWN folder - so a
    selection can only ever mean "ask me about each of these"."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1", images=["hero.png"])
    b = _seed(config, tmp_path, "castle", "unit-2", images=["hero.png"])

    start = client.get("/packs/covers/queue", params={"ids": [a, b], "back": "/packs?q=&sort=added"},
                       follow_redirects=False)

    assert start.status_code == 303
    assert start.headers["location"].startswith(f"/packs/{a}/cover/choose?")
    first = client.get(start.headers["location"])
    assert "Pack 1 of 2" in first.text
    assert f'value="{b}"' in first.text          # the rest of the queue rides along

    token = _csrf(first.text)
    chosen = client.post(f"/packs/{a}/cover",
                         data={"relative_path": "hero.png", "csrf_token": token,
                               "queue": str(b), "qtotal": "2", "back": "/packs?q=&sort=added"},
                         follow_redirects=False)

    assert chosen.headers["location"].startswith(f"/packs/{b}/cover/choose?")
    assert "Pack 2 of 2" in client.get(chosen.headers["location"]).text


def test_the_last_pack_in_the_queue_returns_to_the_list(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1", images=["hero.png"])
    token = _csrf(client.get("/packs").text)

    r = client.post(f"/packs/{a}/cover",
                    data={"relative_path": "hero.png", "csrf_token": token,
                          "queue": "", "qtotal": "3", "back": "/packs?q=x&sort=name"},
                    follow_redirects=False)

    assert r.headers["location"] == "/packs?q=x&sort=name&selection=clear"


def test_skipping_a_pack_is_as_easy_as_choosing_one(client, config, tmp_path):
    """The packs worth queueing are the ones where none of the candidates
    is right. A queue that can only advance by picking something is one
    that gets abandoned half way."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1", images=["hero.png"])
    b = _seed(config, tmp_path, "castle", "unit-2", images=["hero.png"])

    page = client.get(f"/packs/{a}/cover/choose", params={"queue": str(b), "qtotal": 2, "back": "/packs"})

    skip = re.search(r'class="cover-queue-skip" href="([^"]+)"', page.text).group(1).replace("&amp;", "&")
    assert skip.startswith(f"/packs/{b}/cover/choose")
    assert "Pack 2 of 2" in client.get(skip).text


def test_finishing_the_queue_by_skipping_spends_the_selection_but_stopping_does_not(
    client, config, tmp_path
):
    """Reaching the end is reaching the end, however the last pack was
    dealt with. Stopping part-way is a different act: the walk was
    abandoned, and the ticks that started it are still worth something."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1", images=["hero.png"])
    page = client.get(f"/packs/{a}/cover/choose", params={"queue": "", "qtotal": 2, "back": "/packs?q=x"})

    skip = re.search(r'class="cover-queue-skip" href="([^"]+)"', page.text).group(1).replace("&amp;", "&")
    stop = re.search(r'class="cover-queue-stop" href="([^"]+)"', page.text).group(1).replace("&amp;", "&")

    assert skip == "/packs?q=x&selection=clear"
    assert stop == "/packs?q=x"


def test_a_pack_with_nothing_to_choose_still_offers_a_way_on(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")          # no images at all
    b = _seed(config, tmp_path, "castle", "unit-2", images=["hero.png"])

    page = client.get(f"/packs/{a}/cover/choose", params={"queue": str(b), "qtotal": 2, "back": "/packs"})

    assert "This pack contains no images" in page.text
    # What to press, by its name, in place of "Run the thumbnail
    # backfill".
    assert "press <strong>Start thumbnails</strong> on the" in page.text
    assert f"/packs/{b}/cover/choose" in page.text


def test_a_cover_that_cannot_be_used_keeps_the_queue_on_that_pack(client, config, tmp_path):
    """The image was refused, so the pack still needs one. Advancing
    would be the queue quietly dropping the case the reader is there
    to fix."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1", images=["hero.png"])
    b = _seed(config, tmp_path, "castle", "unit-2", images=["hero.png"])
    (tmp_path / "stl_out" / "_UNSORTED" / "dragon" / "broken.png").write_bytes(b"not a png")
    token = _csrf(client.get("/packs").text)

    r = client.post(f"/packs/{a}/cover",
                    data={"relative_path": "broken.png", "csrf_token": token,
                          "queue": str(b), "qtotal": "2", "back": "/packs"},
                    follow_redirects=False)

    assert r.headers["location"].startswith(f"/packs/{a}/cover/choose")
    assert "error" in said_by(r)
    assert "could not be used as a cover" in client.get(r.headers["location"]).text


def test_the_picker_reached_from_one_pack_behaves_exactly_as_before(client, config, tmp_path):
    """A queue of one and no queue at all are different things, and the
    difference decides where the reader is sent afterwards."""
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1", images=["hero.png"])
    page = client.get(f"/packs/{a}/cover/choose")

    assert "Pack 1 of" not in page.text
    assert f'href="/packs/{a}"' in page.text

    r = client.post(f"/packs/{a}/cover",
                    data={"relative_path": "hero.png", "csrf_token": _csrf(page.text)},
                    follow_redirects=False)
    assert r.headers["location"] == f"/packs/{a}"


def test_a_queue_of_packs_that_have_all_vanished_just_goes_back(client, config, tmp_path):
    _login_admin(client)
    _seed(config, tmp_path, "dragon", "unit-1")

    r = client.get("/packs/covers/queue", params={"ids": [9998, 9999], "back": "/packs?q=x"},
                   follow_redirects=False)

    assert r.headers["location"] == "/packs?q=x"


def test_the_cover_queue_is_admin_only(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "viewer", "password": "viewerpass123",
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)

    assert client.get("/packs/covers/queue", params={"ids": [a]}, follow_redirects=False).status_code == 403


# --- changing the category ---


def _seed_in(config, tmp_path, name, unit_id, category):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id=unit_id, display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id


def test_the_dock_offers_changing_the_category_to_an_admin_only(client, config, tmp_path):
    _login_admin(client)
    _seed(config, tmp_path, "dragon", "unit-1")

    assert 'formaction="/admin/packs/category"' in client.get("/packs").text

    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "viewer", "password": "viewerpass123",
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)

    assert "/admin/packs/category" not in client.get("/packs").text
    assert client.get("/admin/packs/category", params={"ids": [1]},
                      follow_redirects=False).status_code == 403


def test_the_form_offers_the_categories_that_exist(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "Fantasy")
    b = _seed_in(config, tmp_path, "gearbox", "unit-2", "Mechanical")

    r = client.get("/admin/packs/category", params={"ids": [a, b]})

    assert '<option value="Fantasy"' in r.text
    assert '<option value="Mechanical"' in r.text
    assert "dragon" in r.text and "gearbox" in r.text


def test_the_preview_says_what_moves_where_before_anything_does(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")
    token = _csrf(client.get("/packs").text)

    r = client.post("/admin/packs/category/preview",
                    data={"ids": [a], "category": "_UNSORTED", "new_category": "Fantasy",
                          "csrf_token": token, "back": "/packs"})

    assert "Move 1 pack into Fantasy" in r.text
    assert "is a new category" in r.text
    assert (tmp_path / "stl_out" / "_UNSORTED" / "dragon").is_dir()   # nothing moved yet


def test_the_preview_says_a_pack_leaving_a_hidden_category_stays_hidden(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "Adult")
    token = _csrf(client.get("/packs").text)

    def preview():
        return client.post("/admin/packs/category/preview",
                           data={"ids": [a], "category": "Adult", "new_category": "Fantasy",
                                 "csrf_token": token, "back": "/packs"}).text

    assert "stays hidden" not in preview()
    conn = library_db.connect(config.config_path)
    library_db.set_category_hidden(conn, "Adult", hidden=True)
    conn.close()
    assert "<p>“Adult” is hidden, so this pack stays hidden from viewers.</p>" in preview()


def test_applying_moves_the_packs_and_lands_on_the_category_just_filled(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")
    b = _seed_in(config, tmp_path, "wyvern", "unit-2", "_UNSORTED")
    token = _csrf(client.get("/packs").text)

    r = client.post("/admin/packs/category",
                    data={"ids": [a, b], "category": "Fantasy", "csrf_token": token, "back": "/packs"},
                    follow_redirects=False)

    assert r.status_code == 303
    # No `sort`: the list uses whatever this session last chose
    # (webui/session_prefs.py). Naming one here would overwrite it.
    assert r.headers["location"] == "/packs?q=in%3A%22Fantasy%22&selection=clear"
    assert (tmp_path / "stl_out" / "Fantasy" / "dragon" / "model.stl").is_file()
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, a)["category"] == "Fantasy"
    assert library_db.search_packs(conn, categories=["Fantasy"])[1] == 2
    conn.close()

    # and the link it sends you to really does show them
    assert "dragon" in client.get(r.headers["location"]).text


def test_a_partial_failure_reports_it_and_keeps_the_selection(client, config, tmp_path, monkeypatch):
    """Rare and alarming, so it gets a page rather than a count in a
    redirect - and the selection is not spent, so the packs that failed
    can be tried again without re-ticking them."""
    from omnichest3d.execution import library_moves

    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")
    b = _seed_in(config, tmp_path, "wyvern", "unit-2", "_UNSORTED")
    token = _csrf(client.get("/packs").text)
    real = library_moves.move
    calls = {"n": 0}

    def flaky(source, target, config_path):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk went away")
        real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", flaky)
    r = client.post("/admin/packs/category",
                    data={"ids": [a, b], "category": "Fantasy", "csrf_token": token, "back": "/packs"},
                    follow_redirects=False)

    # The selection survives because there is no redirect: it is spent
    # only by the `selection=clear` a successful action redirects with,
    # and this answers with a page instead.
    assert r.status_code == 200
    assert "1 pack moved into Fantasy" in r.text
    assert "did not move" in r.text
    assert "wyvern" in r.text
    assert (tmp_path / "stl_out" / "Fantasy" / "dragon" / "model.stl").is_file()
    assert (tmp_path / "stl_out" / "_UNSORTED" / "wyvern" / "model.stl").is_file()


def test_an_unusable_category_comes_back_to_the_form_with_the_reason(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")
    token = _csrf(client.get("/packs").text)

    r = client.post("/admin/packs/category/preview",
                    data={"ids": [a], "category": "_UNSORTED", "new_category": "_img_",
                          "csrf_token": token, "back": "/packs"})

    assert "reserves" in r.text
    assert "Change the category" in r.text          # the form, not a stack trace


def test_the_apply_step_re_validates_rather_than_trusting_the_preview(client, config, tmp_path):
    """The preview is a page a browser can sit on for an hour, so apply
    re-plans from scratch - and a refusal there has to come back as the
    form with a reason, not as a 500."""
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")
    token = _csrf(client.get("/packs").text)

    r = client.post("/admin/packs/category",
                    data={"ids": [a], "category": "_img_", "csrf_token": token, "back": "/packs"})

    assert r.status_code == 200
    assert "reserves" in r.text
    assert (tmp_path / "stl_out" / "_UNSORTED" / "dragon").is_dir()


def test_changing_a_category_needs_its_csrf_token(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")

    r = client.post("/admin/packs/category",
                    data={"ids": [a], "category": "Fantasy", "csrf_token": "wrong"},
                    follow_redirects=False)

    assert r.status_code == 403
    assert (tmp_path / "stl_out" / "_UNSORTED" / "dragon").is_dir()


def test_the_category_form_also_says_when_the_selection_has_gone_stale(client, config, tmp_path):
    _login_admin(client)
    a = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")

    r = client.get("/admin/packs/category", params={"ids": [a, 999999]})

    assert "1 of the pack you selected is no longer in the library" in " ".join(r.text.split())


def test_every_dock_action_is_one_whose_completion_spends_the_selection():
    """A registry, not a rendering check.

    The bug this exists to prevent was reported: merge completed without
    spending the selection, so the dock went on saying "2 selected" for
    two packs that had just stopped existing, and the next click offered
    to merge nothing. The mechanism was there - selection_consumed - and
    merge was simply not wired to it, because it predated the dock.

    Adding a button here should fail this test, and the fix is to give
    its completion path selection_consumed(...) and add it below with the
    test that proves it.
    """
    dock = Path("omnichest3d/webui/templates/partials/action_dock.html").read_text()
    buttons = set(re.findall(r'formaction="([^"]+)"', dock))

    spends_the_selection_when_it_completes = {
        # test_a_bulk_action_returns_to_the_list_it_came_from_and_says_the_selection_is_spent
        "/packs/covers/queue",
        # test_the_last_pack_in_the_queue_returns_to_the_list
        "/admin/packs/category",
        # test_applying_moves_the_packs_and_lands_on_the_category_just_filled
        "/admin/packs/library",
        # test_the_pop_up_says_what_goes_where_and_the_press_moves_it, in
        # tests/unit/test_webui_pack_moves.py
        "/admin/packs/technology",
        # test_changing_a_selection_sets_every_pack_and_spends_it, in
        # tests/unit/test_webui_pack_technology.py
        "/admin/packs/merge",
        # test_applying_it_merges_and_lands_on_the_new_pack, in
        # tests/unit/test_webui_admin_merge.py
        "/packs/rename/queue",
        # test_the_last_rename_in_the_walk_returns_to_the_list
        "/packs/bulk/hidden",
        # test_hiding_a_selection_spends_it, below
        "/tags/bulk",
        # test_tagging_a_selection_spends_it, in tests/unit/test_webui_tags.py
        "/admin/packs/delete",
        # test_deleting_a_selection_removes_every_pack_and_spends_it, in
        # tests/unit/test_webui_admin_bulk_delete.py - and, when some will
        # not go, test_one_pack_that_will_not_go_does_not_stop_the_rest:
        # the ones that went leave the selection there
    }
    # Views, not actions: they change nothing, so there is nothing for
    # them to spend the selection on.
    shows_the_selection_and_acts_on_nothing = {
        # the dock's Show - tests/unit/test_webui_selection_view.py
        "/packs/selection",
    }
    assert buttons == spends_the_selection_when_it_completes | shows_the_selection_and_acts_on_nothing, (
        "a dock button was added or removed - give its completion path "
        "selection_consumed(...) and list it here with the test that proves it"
    )
    # The form's own action is the fourth: bulk favourite, which posts
    # to it rather than overriding with formaction.
    assert 'action="/packs/bulk/favorite"' in dock


# --- renaming ---


def test_the_dock_offers_renaming_to_an_admin_only(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")

    assert 'formaction="/packs/rename/queue"' in client.get("/packs").text

    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "viewer", "password": "viewerpass123",
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)

    assert "/packs/rename/queue" not in client.get("/packs").text
    assert client.get(f"/packs/{a}/rename", follow_redirects=False).status_code == 403


def test_renaming_one_pack_from_its_own_page(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "before", "unit-1")
    page = client.get(f"/packs/{a}/rename")

    assert 'value="before"' in page.text
    assert "Pack 1 of" not in page.text          # no walk chrome outside a walk

    r = client.post(f"/packs/{a}/rename",
                    data={"new_name": "after", "csrf_token": _csrf(page.text)}, follow_redirects=False)

    assert r.headers["location"] == f"/packs/{a}"
    assert (tmp_path / "stl_out" / "_UNSORTED" / "after" / "model.stl").is_file()
    assert "<title>after - " in client.get(f"/packs/{a}").text


def test_the_pack_page_offers_the_rename(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "before", "unit-1")

    assert f'href="/packs/{a}/rename"' in client.get(f"/packs/{a}").text


def test_a_rename_walk_visits_each_selected_pack_in_turn(client, config, tmp_path):
    """A rename needs a name typed per pack, so a selection cannot be one
    edit applied to all of them - it is the cover picker's walk again,
    which is why that was built as a shape rather than a picker feature."""
    _login_admin(client)
    a = _seed(config, tmp_path, "alpha", "unit-1")
    b = _seed(config, tmp_path, "beta", "unit-2")

    start = client.get("/packs/rename/queue", params={"ids": [a, b], "back": "/packs?q=&sort=added"},
                       follow_redirects=False)

    assert start.headers["location"].startswith(f"/packs/{a}/rename?")
    first = client.get(start.headers["location"])
    assert "Pack 1 of 2" in first.text
    # The form is what carries the walk through the POST - the redirect
    # afterwards depends on fields this page has to render.
    assert f'<input type="hidden" name="queue" value="{b}">' in first.text
    assert '<input type="hidden" name="qtotal" value="2">' in first.text

    r = client.post(f"/packs/{a}/rename",
                    data={"new_name": "Alpha renamed", "csrf_token": _csrf(first.text),
                          "queue": str(b), "qtotal": "2", "back": "/packs?q=&sort=added"},
                    follow_redirects=False)

    assert r.headers["location"].startswith(f"/packs/{b}/rename?")
    assert "Pack 2 of 2" in client.get(r.headers["location"]).text
    assert (tmp_path / "stl_out" / "_UNSORTED" / "Alpha renamed").is_dir()


def test_the_last_rename_in_the_walk_returns_to_the_list(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "alpha", "unit-1")
    token = _csrf(client.get("/packs").text)

    r = client.post(f"/packs/{a}/rename",
                    data={"new_name": "Alpha renamed", "csrf_token": token,
                          "queue": "", "qtotal": "2", "back": "/packs?q=x&sort=name"},
                    follow_redirects=False)

    assert r.headers["location"] == "/packs?q=x&sort=name&selection=clear"


def test_a_walk_of_one_does_not_say_pack_1_of_1(client, config, tmp_path):
    """It is a page plainly about one pack; a counter there is noise."""
    _login_admin(client)
    a = _seed(config, tmp_path, "alpha", "unit-1")

    page = client.get(f"/packs/{a}/rename", params={"queue": "", "qtotal": 1, "back": "/packs"})

    assert "Pack 1 of 1" not in page.text
    assert 'class="cover-queue-skip"' in page.text     # but Skip and Stop are still there


def test_a_refused_name_keeps_the_walk_on_that_pack(client, config, tmp_path):
    """The name asked for is not the name it now has, so advancing would
    carry the reader past the one case they need to deal with."""
    _login_admin(client)
    a = _seed(config, tmp_path, "alpha", "unit-1")
    b = _seed(config, tmp_path, "beta", "unit-2")
    token = _csrf(client.get("/packs").text)

    r = client.post(f"/packs/{a}/rename",
                    data={"new_name": "beta", "csrf_token": token,
                          "queue": str(b), "qtotal": "2", "back": "/packs"},
                    follow_redirects=False)

    assert r.headers["location"].startswith(f"/packs/{a}/rename")
    assert "already exists" in client.get(r.headers["location"]).text
    assert (tmp_path / "stl_out" / "_UNSORTED" / "alpha").is_dir()


def test_a_refused_name_outside_a_walk_goes_back_to_the_pack(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "alpha", "unit-1")
    _seed(config, tmp_path, "beta", "unit-2")
    token = _csrf(client.get("/packs").text)

    r = client.post(f"/packs/{a}/rename", data={"new_name": "beta", "csrf_token": token},
                    follow_redirects=False)

    assert r.headers["location"] == f"/packs/{a}" and "error" in said_by(r)


def test_a_rename_walk_over_packs_that_have_all_gone_just_goes_back(client, config, tmp_path):
    _login_admin(client)
    _seed(config, tmp_path, "alpha", "unit-1")

    r = client.get("/packs/rename/queue", params={"ids": [9998, 9999], "back": "/packs?q=x"},
                   follow_redirects=False)

    assert r.headers["location"] == "/packs?q=x"


def test_renaming_needs_its_csrf_token(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "before", "unit-1")

    r = client.post(f"/packs/{a}/rename", data={"new_name": "after", "csrf_token": "wrong"},
                    follow_redirects=False)

    assert r.status_code == 403
    assert (tmp_path / "stl_out" / "_UNSORTED" / "before").is_dir()


def test_hiding_a_selection_spends_it(client, config, tmp_path):
    _login_admin(client)
    a = _seed(config, tmp_path, "dragon", "unit-1")
    token = _csrf(client.get("/packs").text)

    r = client.post("/packs/bulk/hidden",
                    data={"ids": [a], "hidden": "on", "csrf_token": token, "back": "/packs?q=x&sort=name"},
                    follow_redirects=False)

    assert r.headers["location"] == "/packs?q=x&sort=name&selection=clear"
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, a)["hidden"] == 1
    conn.close()
