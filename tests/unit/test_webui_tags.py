"""Tags: who may write one, what "remove" means, and the searches that
have to agree with the chips.

**The rule these tests exist to hold is that a viewer never destroys
shared data.** A viewer adds tags, invents new names, and removes
nothing: their remove writes a suppression that only they can see, even
for a tag they added themselves. Only an admin really removes, and
deleting a tag from every pack is not on a pack page at all.

The search half matters as much as the chips: a tag a reader has hidden
must stop matching for that reader in `tag:` AND in a bare term, or
typing a word finds a pack by a tag they cannot see.
"""

import logging
import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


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


def _login_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123",
              "confirm_password": "testpass123", "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _login(client, name, password):
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": name, "password": password,
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)


def _become_viewer(client, config, name="kid"):
    conn = library_db.connect(config.config_path)
    if library_db.get_user_by_display_name(conn, name) is None:
        user_id = library_db.add_user(conn, name, role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    _login(client, name, "viewerpass123")


def _seed(config, tmp_path, name, unit_id, category="_UNSORTED"):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid x\nendsolid x\n")
    record = UnitRecord(
        unit_id=unit_id, display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id


def _add_tag(client, pack_id, name):
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    return client.post(f"/packs/{pack_id}/tags", data={"name": name, "csrf_token": token},
                       follow_redirects=False)


def _names(page) -> list[str]:
    """The pack names a results page actually lists.

    Not `"dragon" in page.text`: the query is echoed in the search box
    and in every dock link, so a search for `tag:dragon` contains the
    word whether or not it matched anything.
    """
    return re.findall(r'<div class="pack-name">([^<]*)</div>', page.text)


def _tags_of(config, pack_id, user_id):
    conn = library_db.connect(config.config_path)
    try:
        return [row["name"] for row in library_db.tags_for_pack(conn, pack_id, user_id=user_id)
                if not row["hidden"]]
    finally:
        conn.close()


def _user_id(config, name):
    conn = library_db.connect(config.config_path)
    try:
        return library_db.get_user_by_display_name(conn, name)["id"]
    finally:
        conn.close()


# --- a hidden pack is not named to a viewer by being ticked


def _hide(config, pack_id):
    conn = library_db.connect(config.config_path)
    library_db.set_pack_hidden(conn, [pack_id], hidden=True)
    conn.close()


def test_a_viewer_s_bulk_tag_form_neither_names_nor_tags_a_hidden_pack(client, config, tmp_path):
    """The dock's Tag... form loaded every ticked id with get_pack and
    rendered the names - the one route of the dock a viewer could list a
    hidden category's packs through, by number - and its apply wrote tag
    rows on them. The form now takes the Show route's own call, hands the
    hidden id back as stale, and the apply writes only to what the
    account may see."""
    _login_admin(client)
    secret = _seed(config, tmp_path, "Adult Secret Pack", "unit-1")
    plain = _seed(config, tmp_path, "castle", "unit-2")
    _hide(config, secret)
    _become_viewer(client, config)

    form = client.get(f"/tags/bulk?ids={secret}&ids={plain}")
    assert form.status_code == 200
    assert "Adult Secret Pack" not in form.text
    assert "castle" in form.text
    assert f'data-selection-stale="{secret}"' in form.text
    assert "1 of the packs you had selected is" in form.text
    assert f'name="ids" value="{secret}"' not in form.text

    r = client.post(
        "/tags/bulk",
        data={"ids": [secret, plain], "name": "probe", "action": "add", "csrf_token": _csrf(form.text)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    kid = _user_id(config, "kid")
    assert _tags_of(config, plain, kid) == ["probe"]
    assert _tags_of(config, secret, kid) == []


def test_an_admin_s_bulk_tag_form_still_names_a_hidden_pack(client, config, tmp_path):
    _login_admin(client)
    secret = _seed(config, tmp_path, "Adult Secret Pack", "unit-1")
    _hide(config, secret)
    form = client.get(f"/tags/bulk?ids={secret}")
    assert "Adult Secret Pack" in form.text
    assert 'data-selection-stale="' not in form.text


# --- who may write one -----------------------------------------------------


def test_a_viewer_may_tag_a_pack_and_invent_the_name(client, config, tmp_path):
    """The whole case for viewer tagging: the household's expert on a
    subject is often not the admin."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config)

    _add_tag(client, pack_id, "Canon")

    assert _tags_of(config, pack_id, _user_id(config, "kid")) == ["Canon"]


def test_a_tag_name_is_normalized_once_and_capped(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)

    _add_tag(client, pack_id, "  Star   Wars ")
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Star Wars"]

    # Following the redirect, because a refusal has to survive one: with
    # no JavaScript the POST answers 303 and the reason travels in the
    # query string the pack page renders.
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    r = client.post(f"/packs/{pack_id}/tags", data={"name": "x" * 65, "csrf_token": token},
                    follow_redirects=True)
    assert "at most 64" in r.text
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Star Wars"]


def test_the_same_name_in_another_case_is_the_same_tag(client, config, tmp_path):
    """`tags.name` is COLLATE NOCASE since schema 30, so a vocabulary
    cannot grow `Star Wars` and `star wars` side by side."""
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)

    _add_tag(client, first, "Star Wars")
    _add_tag(client, second, "star wars")

    conn = library_db.connect(config.config_path)
    assert [row["name"] for row in library_db.list_tags(conn)] == ["Star Wars"]
    conn.close()


# --- what "remove" means ---------------------------------------------------


def test_a_viewers_remove_hides_the_tag_from_that_viewer_alone(client, config, tmp_path):
    """Kid #1 tags a pack, kid #2 hides it: kid #2 stops seeing it and
    kid #1 still does. Nobody's work is destroyed."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config, "kid1")
    _add_tag(client, pack_id, "Canon")

    _become_viewer(client, config, "kid2")
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    client.post(f"/packs/{pack_id}/tags/{tag_id}/hide", data={"csrf_token": token},
                follow_redirects=False)

    assert _tags_of(config, pack_id, _user_id(config, "kid2")) == []
    assert _tags_of(config, pack_id, _user_id(config, "kid1")) == ["Canon"]


def test_hiding_holds_even_for_a_tag_the_viewer_added_themselves(client, config, tmp_path):
    """One rule instead of three: a viewer's remove is always personal,
    so the shared row stays and an admin is the only one who deletes."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config, "kid1")
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/tags/{tag_id}/hide", data={"csrf_token": token},
                follow_redirects=False)

    assert _tags_of(config, pack_id, _user_id(config, "kid1")) == []
    conn = library_db.connect(config.config_path)
    assert conn.execute("SELECT COUNT(*) FROM pack_tags").fetchone()[0] == 1
    conn.close()


def test_a_hidden_tag_comes_back_from_the_ghost_chip(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config)
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/tags/{tag_id}/hide", data={"csrf_token": token},
                follow_redirects=False)

    page = client.get(f"/packs/{pack_id}").text
    assert "tag-chip-ghost" in page  # the way back is visible

    client.post(f"/packs/{pack_id}/tags/{tag_id}/unhide", data={"csrf_token": _csrf(page)},
                follow_redirects=False)
    assert _tags_of(config, pack_id, _user_id(config, "kid")) == ["Canon"]


def test_only_an_admin_removes_a_tag_from_a_pack_for_everybody(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    _become_viewer(client, config)
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    refused = client.post(f"/packs/{pack_id}/tags/{tag_id}/remove", data={"csrf_token": token},
                          follow_redirects=False)
    assert refused.status_code in (302, 303, 403)
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Canon"]

    _login(client, "owner", "testpass123")
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/tags/{tag_id}/remove", data={"csrf_token": token},
                follow_redirects=False)
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == []


# --- the search agrees with the chips --------------------------------------


def test_a_bare_term_finds_a_pack_by_its_tag_and_says_so_on_the_card(client, config, tmp_path):
    """A bare term searches everything, and the card shows WHICH tag put
    it there - otherwise `Canon` returns packs with nothing on them that
    says the word."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")

    page = client.get("/packs", params={"q": "canon"})

    assert _names(page) == ["dragon"]
    assert 'class="pack-card-tag">Canon<' in page.text


def test_an_ordinary_name_search_puts_no_tag_on_a_card(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")

    assert "pack-card-tag" not in client.get("/packs", params={"q": "dragon"}).text


def test_each_key_narrows_the_search_to_one_field(client, config, tmp_path):
    """`in:` the category, `tag:` the tags, `model:` the file names,
    `name:` the pack's own title - the partition of what a bare term
    unions."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1", category="Fantasy")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")

    assert _names(client.get("/packs", params={"q": 'in:"Fantasy"'})) == ["dragon"]
    assert _names(client.get("/packs", params={"q": "tag:canon"})) == ["dragon"]
    assert _names(client.get("/packs", params={"q": "model:model"})) == ["dragon"]
    assert _names(client.get("/packs", params={"q": "name:dragon"})) == ["dragon"]
    # And each one refuses what belongs to another field.
    assert _names(client.get("/packs", params={"q": "tag:dragon"})) == []
    assert _names(client.get("/packs", params={"q": "name:canon"})) == []
    assert _names(client.get("/packs", params={"q": "name:model"})) == []
    assert _names(client.get("/packs", params={"q": 'in:"Canon"'})) == []


def test_a_hidden_tag_stops_matching_for_the_reader_who_hid_it(client, config, tmp_path):
    """The view and the search have to agree: typing a word must not
    find a pack by a tag its reader has hidden."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config, "kid1")
    _add_tag(client, pack_id, "Canon")

    _become_viewer(client, config, "kid2")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/tags/{tag_id}/hide", data={"csrf_token": token},
                follow_redirects=False)

    assert _names(client.get("/packs", params={"q": "canon"})) == []
    assert _names(client.get("/packs", params={"q": "tag:canon"})) == []

    _become_viewer(client, config, "kid1")
    assert _names(client.get("/packs", params={"q": "canon"})) == ["dragon"]


# --- the Tags page ---------------------------------------------------------


def test_the_tags_page_lists_the_vocabulary_for_every_account(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")

    _become_viewer(client, config)
    page = client.get("/tags").text

    assert "Canon" in page
    assert "Merge" not in page  # a viewer gets no vocabulary-wide controls
    assert "Delete" not in page


def test_every_page_the_admin_menu_links_to_shows_the_menu(client):
    """The menu linked to /tags, marking it as the page you are on, and
    /tags never drew the menu: an admin who clicked Tags lost the way back
    to every other admin page. Asked of every link, so the next page added
    to the menu cannot do the same."""
    _login_admin(client)
    nav = re.search(r'<nav class="admin-nav".*?</nav>', client.get("/admin/import").text, re.S).group(0)
    links = re.findall(r'<a href="([^"]+)"', nav)
    assert "/tags" in links

    for link in links:
        page = client.get(link)
        assert page.status_code == 200, link
        assert '<nav class="admin-nav"' in page.text, f"{link} does not show the admin menu"
        assert f'<a href="{link}" class="is-here">' in page.text, f"{link} is not marked as the current page"


def test_a_viewer_gets_the_tags_page_without_the_admin_menu(client, config):
    """/tags is every account's page, and the menu is links a viewer
    cannot open."""
    _login_admin(client)
    _become_viewer(client, config)

    page = client.get("/tags")

    assert page.status_code == 200
    assert 'class="admin-nav"' not in page.text


def test_a_viewer_renames_a_tag_they_minted_and_nobody_else_has_used(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config, "kid1")
    _add_tag(client, pack_id, "Wahrammer 40K")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    page = client.get("/tags")
    client.post(f"/tags/{tag_id}/rename",
                data={"name": "Warhammer 40K", "csrf_token": _csrf(page.text)},
                follow_redirects=False)

    assert _tags_of(config, pack_id, _user_id(config, "kid1")) == ["Warhammer 40K"]


def test_a_viewer_cannot_rename_a_tag_somebody_else_has_used(client, config, tmp_path):
    """The moment a second person uses the word it belongs to the
    household, and renaming it is an admin action."""
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _become_viewer(client, config, "kid1")
    _add_tag(client, first, "Canon")
    _become_viewer(client, config, "kid2")
    _add_tag(client, second, "Canon")

    _become_viewer(client, config, "kid1")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    page = client.get("/tags")
    assert "ask an admin" in page.text

    r = client.post(f"/tags/{tag_id}/rename", data={"name": "Rubbish", "csrf_token": _csrf(page.text)})
    assert "only an admin" in r.text
    assert _tags_of(config, first, _user_id(config, "kid1")) == ["Canon"]


def test_an_admin_renames_anything(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config, "kid1")
    _add_tag(client, pack_id, "Canon")

    _login(client, "owner", "testpass123")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    page = client.get("/tags")
    client.post(f"/tags/{tag_id}/rename", data={"name": "Canonical", "csrf_token": _csrf(page.text)},
                follow_redirects=False)

    assert _tags_of(config, pack_id, _user_id(config, "kid1")) == ["Canonical"]


def test_renaming_onto_a_name_that_exists_merges_into_it(client, config, tmp_path):
    """The one rename a vocabulary most needs, so it must not be an
    error: `tags` is UNIQUE on (kind, name)."""
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _add_tag(client, first, "Warhammer 40K")
    _add_tag(client, second, "Wahrammer 40K")
    conn = library_db.connect(config.config_path)
    typo = next(row["id"] for row in library_db.list_tags(conn) if row["name"].startswith("Wahr"))
    conn.close()

    page = client.get("/tags")
    client.post(f"/tags/{typo}/rename",
                data={"name": "Warhammer 40K", "csrf_token": _csrf(page.text)},
                follow_redirects=False)

    owner = _user_id(config, "owner")
    assert _tags_of(config, first, owner) == ["Warhammer 40K"]
    assert _tags_of(config, second, owner) == ["Warhammer 40K"]
    conn = library_db.connect(config.config_path)
    assert len(library_db.list_tags(conn)) == 1
    conn.close()


def test_a_case_only_rename_is_allowed(client, config, tmp_path):
    """COLLATE NOCASE means `canon` finds ITSELF as the existing row, so
    a naive collision check would refuse a legitimate edit - the same
    carve-out renaming a pack needed."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    page = client.get("/tags")
    client.post(f"/tags/{tag_id}/rename", data={"name": "Canon", "csrf_token": _csrf(page.text)},
                follow_redirects=False)

    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Canon"]


def test_deleting_a_tag_that_packs_carry_asks_first(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    page = client.get(f"/tags/{tag_id}/delete/confirm")
    assert "1 pack" in page.text
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Canon"]  # nothing yet

    client.post(f"/tags/{tag_id}/delete", data={"csrf_token": _csrf(page.text)},
                follow_redirects=False)
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == []


def test_the_vocabulary_controls_are_admin_only(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    _become_viewer(client, config)
    token = _csrf(client.get("/tags").text)
    for url, data in (
        (f"/tags/{tag_id}/merge", {"into": tag_id}),
        (f"/tags/{tag_id}/delete", {}),
    ):
        r = client.post(url, data={**data, "csrf_token": token}, follow_redirects=False)
        assert r.status_code in (302, 303, 403), url
    conn = library_db.connect(config.config_path)
    assert len(library_db.list_tags(conn)) == 1
    conn.close()


def test_the_tags_page_shows_a_viewer_what_they_have_hidden(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config)
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/tags/{tag_id}/hide", data={"csrf_token": token},
                follow_redirects=False)

    page = client.get("/tags")
    assert "Tags you have hidden" in page.text

    client.post(f"/tags/{tag_id}/restore", data={"csrf_token": _csrf(page.text)},
                follow_redirects=False)
    assert _tags_of(config, pack_id, _user_id(config, "kid")) == ["Canon"]


def test_an_admin_merges_one_tag_into_another_by_name(client, config, tmp_path):
    """By NAME, against the page's shared datalist: a <select> per row
    would render the whole vocabulary once per tag, which is how this
    WebUI once produced a 76 MB page."""
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _add_tag(client, first, "Minis")
    _add_tag(client, second, "Miniatures")
    conn = library_db.connect(config.config_path)
    loser = next(row["id"] for row in library_db.list_tags(conn) if row["name"] == "Minis")
    conn.close()

    page = client.get("/tags")
    assert page.text.count("<option value=") == 2  # one datalist, not one per row
    client.post(f"/tags/{loser}/merge", data={"into": "Miniatures", "csrf_token": _csrf(page.text)},
                follow_redirects=False)

    owner = _user_id(config, "owner")
    assert _tags_of(config, first, owner) == ["Miniatures"]
    assert _tags_of(config, second, owner) == ["Miniatures"]


def test_merging_into_a_name_that_does_not_exist_is_refused(client, config, tmp_path):
    """Not "create it and merge": a merge joins two names that exist, and
    a typo here would quietly invent a third."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Minis")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()

    page = client.get("/tags")
    r = client.post(f"/tags/{tag_id}/merge", data={"into": "Nothing", "csrf_token": _csrf(page.text)})

    assert "no tag called" in r.text
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Minis"]


# --- tagging a selection -----------------------------------------


def _select(client, pack_ids, name, action, back="/packs"):
    page = client.get("/tags/bulk", params={"ids": pack_ids})
    return client.post(
        "/tags/bulk",
        data={"ids": pack_ids, "name": name, "action": action, "back": back,
              "csrf_token": _csrf(page.text)},
        follow_redirects=False,
    )


def test_a_viewer_tags_a_whole_selection_in_one_action(client, config, tmp_path):
    """The action that makes tagging usable: escaping or applying a word
    across 300 packs is one click, not 300."""
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _become_viewer(client, config)

    _select(client, [first, second], "Canon", "add")

    kid = _user_id(config, "kid")
    assert _tags_of(config, first, kid) == ["Canon"]
    assert _tags_of(config, second, kid) == ["Canon"]


def test_a_viewers_bulk_remove_writes_suppressions_and_destroys_nothing(client, config, tmp_path):
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _add_tag(client, first, "Canon")
    _add_tag(client, second, "Canon")

    _become_viewer(client, config)
    _select(client, [first, second], "Canon", "remove")

    kid, owner = _user_id(config, "kid"), _user_id(config, "owner")
    assert _tags_of(config, first, kid) == []
    assert _tags_of(config, second, kid) == []
    assert _tags_of(config, first, owner) == ["Canon"]  # untouched for everyone else
    conn = library_db.connect(config.config_path)
    assert conn.execute("SELECT COUNT(*) FROM pack_tags").fetchone()[0] == 2
    conn.close()


def test_an_admins_bulk_remove_really_removes(client, config, tmp_path):
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _add_tag(client, first, "Canon")
    _add_tag(client, second, "Canon")

    _select(client, [first, second], "Canon", "remove")

    conn = library_db.connect(config.config_path)
    assert conn.execute("SELECT COUNT(*) FROM pack_tags").fetchone()[0] == 0
    # The tag itself survives an empty pack list: nothing prunes a
    # vocabulary, and only the Tags page deletes one.
    assert len(library_db.list_tags(conn)) == 1
    conn.close()


def test_tagging_a_selection_spends_it(client, config, tmp_path):
    """Every dock action's completion path spends the selection, and
    test_every_dock_action_is_one_whose_completion_spends_the_selection
    holds this one to it."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)

    r = _select(client, [pack_id], "Canon", "add", back="/packs?q=dragon")

    assert r.status_code == 303
    assert "selection=clear" in r.headers["location"]
    assert r.headers["location"].startswith("/packs?q=dragon")


def test_the_bulk_form_refuses_a_name_nothing_is_tagged_with(client, config, tmp_path):
    """Removing a tag that does not exist is a typo, not a no-op: saying
    so beats reporting that nothing changed."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)

    page = client.get("/tags/bulk", params={"ids": [pack_id]})
    r = client.post("/tags/bulk",
                    data={"ids": [pack_id], "name": "Nothing", "action": "remove",
                          "back": "/packs", "csrf_token": _csrf(page.text)})

    assert "nothing to remove" in r.text


def test_a_bulk_tag_needs_its_csrf_token(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)

    r = client.post("/tags/bulk", data={"ids": [pack_id], "name": "Canon", "action": "add",
                                        "back": "/packs", "csrf_token": "wrong"})

    assert r.status_code == 403
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == []


def test_an_id_that_no_longer_names_a_pack_is_dropped_not_fatal(client, config, tmp_path):
    """A selection lives in the browser and outlives the packs in it."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)

    page = client.get("/tags/bulk", params={"ids": [pack_id, 9999]})
    assert "no longer in the library" in page.text

    client.post("/tags/bulk",
                data={"ids": [pack_id, 9999], "name": "Canon", "action": "add",
                      "back": "/packs", "csrf_token": _csrf(page.text)},
                follow_redirects=False)
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Canon"]


def test_the_dock_offers_tagging_to_a_viewer_too(client, config, tmp_path):
    _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _become_viewer(client, config)

    dock = client.get("/packs").text

    assert 'formaction="/tags/bulk"' in dock
    assert 'formaction="/admin/packs/category"' not in dock  # still admin-only


def test_a_negated_tag_finds_the_packs_without_it(client, config, tmp_path):
    """`tag:!canon`, negated as every filter is."""
    tagged = _seed(config, tmp_path, "dragon", "unit-1")
    _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)
    _add_tag(client, tagged, "Canon")

    page = client.get("/packs", params={"q": "tag:!canon"})

    assert _names(page) == ["castle"]


def test_a_tag_you_have_hidden_does_not_keep_you_out_of_its_negation(client, config, tmp_path):
    """The suppression reaches negation as well, which is the only
    consistent answer: a tag a reader cannot see must not be the reason
    a pack is missing from a search that asks for packs without it."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")
    _become_viewer(client, config)
    assert _names(client.get("/packs", params={"q": "tag:!canon"})) == []

    conn = library_db.connect(config.config_path)
    tag_id = conn.execute("SELECT id FROM tags").fetchone()["id"]
    conn.close()
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/tags/{tag_id}/hide", data={"csrf_token": token},
                follow_redirects=False)

    assert _names(client.get("/packs", params={"q": "tag:!canon"})) == ["dragon"]


# --- several at once, a comma between them --------------------


def test_the_splitter_trims_drops_empties_and_counts_a_name_once():
    assert library_db.split_typed_tags("Alvaran, Genie, Statue") == ["Alvaran", "Genie", "Statue"]
    assert library_db.split_typed_tags(" Alvaran ,, genie,Genie ,") == ["Alvaran", "genie"]
    assert library_db.split_typed_tags("Star Wars") == ["Star Wars"]
    assert library_db.split_typed_tags("  ") == []


def test_a_name_that_exists_with_a_comma_in_it_is_never_split():
    """Three of one library's category folders carry commas; a tag named
    after one, picked from the box's list, is one tag."""
    known = ["Vases, Pots, Planters, Bowls, Boxes"]

    assert library_db.split_typed_tags("vases,  pots, planters, bowls, boxes", known) == [
        "vases,  pots, planters, bowls, boxes"
    ]
    assert library_db.split_typed_tags("Vases, Lamps", known) == ["Vases", "Lamps"]


def test_the_pack_page_adds_several_tags_at_once(client, config, tmp_path):
    """"Alvaran, Genie, Statue" is three tags, not one."""
    pack_id = _seed(config, tmp_path, "Alvaran and Genie", "unit-1")
    _login_admin(client)

    _add_tag(client, pack_id, "Alvaran, Genie, Statue")

    assert sorted(_tags_of(config, pack_id, _user_id(config, "owner"))) == ["Alvaran", "Genie", "Statue"]


def test_one_bad_name_among_several_keeps_the_rest_and_says_which(client, config, tmp_path):
    pack_id = _seed(config, tmp_path, "Alvaran and Genie", "unit-1")
    _login_admin(client)
    token = _csrf(client.get(f"/packs/{pack_id}").text)

    r = client.post(f"/packs/{pack_id}/tags", data={"name": f"Genie, {'x' * 65}", "csrf_token": token},
                    follow_redirects=True)

    assert "at most 64" in r.text
    assert _tags_of(config, pack_id, _user_id(config, "owner")) == ["Genie"]


def test_the_pack_page_box_keeps_its_id_so_the_cursor_stays_in_it(client, config, tmp_path):
    """htmx gives focus back to the element with the same id after the
    swap - Enter, type the next, Enter."""
    pack_id = _seed(config, tmp_path, "Alvaran and Genie", "unit-1")
    _login_admin(client)
    token = _csrf(client.get(f"/packs/{pack_id}").text)

    swapped = client.post(f"/packs/{pack_id}/tags", data={"name": "Genie", "csrf_token": token},
                          headers={"HX-Request": "true"})

    assert 'id="pack-tag-input"' in client.get(f"/packs/{pack_id}").text
    assert 'id="pack-tag-input"' in swapped.text


def test_a_selection_takes_several_tags_at_once_and_loses_them_the_same_way(client, config, tmp_path):
    first = _seed(config, tmp_path, "dragon", "unit-1")
    second = _seed(config, tmp_path, "castle", "unit-2")
    _login_admin(client)

    _select(client, [first, second], "Canon, Minis", "add")
    owner = _user_id(config, "owner")
    assert sorted(_tags_of(config, first, owner)) == ["Canon", "Minis"]
    assert sorted(_tags_of(config, second, owner)) == ["Canon", "Minis"]

    _select(client, [first, second], "Canon, Minis", "remove")
    assert _tags_of(config, first, owner) == [] and _tags_of(config, second, owner) == []


def test_a_bulk_remove_naming_one_missing_tag_removes_nothing(client, config, tmp_path):
    first = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _select(client, [first], "Canon", "add")

    r = _select(client, [first], "Canon, Nonesuch", "remove")

    assert "No tag called &#39;Nonesuch&#39; exists" in r.text
    assert _tags_of(config, first, _user_id(config, "owner")) == ["Canon"]


def test_deleting_a_tag_is_logged(client, config, tmp_path, caplog):
    """omnichest3d/deletions.py: who, which tag, and how many packs lost it."""
    pack_id = _seed(config, tmp_path, "dragon", "unit-1")
    _login_admin(client)
    _add_tag(client, pack_id, "Canon")
    conn = library_db.connect(config.config_path)
    tag_id = library_db.list_tags(conn)[0]["id"]
    conn.close()
    page = client.get(f"/tags/{tag_id}/delete/confirm")

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        client.post(f"/tags/{tag_id}/delete", data={"csrf_token": _csrf(page.text)}, follow_redirects=False)

    assert [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"] == [
        f"owner deleted the tag “Canon” (tag {tag_id}), which 1 pack(s) carried"
    ]
