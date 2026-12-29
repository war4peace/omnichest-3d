import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.execution.pack_scan import scan_pack
from pathlib import Path


def _unversioned(html: str) -> str:
    """The page with each picture's `?v=` taken off: these tests ask
    which picture a page names, not which drawing of it."""
    return re.sub(r"\?v=\d+", "", html)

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
def app(config):
    return create_app(config)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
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


def _make_pack(config, tmp_path, name, unit_id, print_technology=None, category="_UNSORTED"):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    # stl_out/<category>/<pack>, the shape the library actually has -
    # which is also what gives the pack a category to be filtered by.
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id=unit_id,
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    if print_technology:
        library_db.set_pack_print_technology(conn, pack_id, print_technology)
    conn.close()
    return pack_id


def test_full_page_has_html_shell(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")

    r = client.get("/packs")

    assert r.status_code == 200
    assert "<html" in r.text


def test_hx_request_returns_fragment_only(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")

    r = client.get("/packs", headers={"HX-Request": "true"})

    assert r.status_code == 200
    assert "<html" not in r.text
    assert "dragon bundle" in r.text


def test_search_by_name_narrows_results(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")
    _make_pack(config, tmp_path, "castle set", "unit-2")

    r = client.get("/packs", params={"q": "dragon"})

    assert "dragon bundle" in r.text
    assert "castle set" not in r.text


def test_search_by_type_narrows_results(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "resin pack", "unit-1", print_technology="resin")
    _make_pack(config, tmp_path, "fdm pack", "unit-2", print_technology="fdm")

    r = client.get("/packs", params={"q": "type:resin"})

    assert "resin pack" in r.text
    assert "fdm pack" not in r.text


def test_unrecognized_token_shown_and_does_not_break_search(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")

    r = client.get("/packs", params={"q": "dragon color:blue"})

    assert r.status_code == 200
    assert "dragon bundle" in r.text
    assert "color:blue" in r.text


def _card_ids(html: str) -> list[str]:
    return re.findall(r'<a class="pack-card-link" href="/packs/(\d+)"', html)


def test_pagination_page_two_returns_next_slice(client, config, tmp_path):
    _login(client)
    for i in range(30):
        _make_pack(config, tmp_path, f"pack {i:02d}", f"unit-{i}")

    page1 = client.get("/packs")
    page2 = client.get("/packs", params={"page": 2})

    assert len(_card_ids(page1.text)) == 24
    assert len(_card_ids(page2.text)) == 6
    # The guard that matters now that the pages are appended rather than
    # replaced: no pack may appear twice, and none may be skipped.
    assert set(_card_ids(page1.text)).isdisjoint(_card_ids(page2.text))
    assert len(set(_card_ids(page1.text) + _card_ids(page2.text))) == 30
    # The sentinel is the pager: present while there is more, gone at the end.
    assert 'class="scroll-more"' in page1.text
    assert 'class="scroll-more"' not in page2.text


def test_a_chunk_request_returns_cards_and_nothing_else(client, config, tmp_path):
    """The scroll sentinel swaps itself for the response, so the response
    has to be grid children only - a heading or a filter row in there
    would land inside the grid as a card."""
    _login(client)
    for i in range(30):
        _make_pack(config, tmp_path, f"pack {i:02d}", f"unit-{i}")

    r = client.get("/packs", params={"page": 2, "chunk": 1}, headers={"HX-Request": "true"})

    assert len(_card_ids(r.text)) == 6
    assert "<h2>Packs" not in r.text
    assert 'class="filter-row"' not in r.text
    assert 'class="pack-grid"' not in r.text


def test_scrolling_through_every_chunk_shows_each_pack_exactly_once(client, config, tmp_path):
    """Walks the sentinel the way the browser does, for each sort - the
    duplicate-and-skip failure only appears with a non-unique sort key,
    and sorting by category ties every pack in the library at once."""
    _login(client)
    for i in range(30):
        _make_pack(config, tmp_path, f"pack {i:02d}", f"unit-{i}", category="Fantasy")

    for sort in ("name", "added", "category", "models", "-category"):
        seen: list[str] = []
        url = f"/packs?sort={sort}"
        while url:
            r = client.get(url, headers={"HX-Request": "true"})
            seen.extend(_card_ids(r.text))
            match = re.search(r'hx-get="([^"]+)" hx-trigger="revealed"', r.text)
            url = match.group(1).replace("&amp;", "&") if match else None
        assert len(seen) == 30, sort
        assert len(set(seen)) == 30, sort


# --- the filter row ---


def test_the_alphabet_strip_greys_out_the_letters_with_nothing_under_them(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")

    r = client.get("/packs")

    assert '<a class="alpha"' in r.text or '<a class="alpha is-on"' in r.text
    assert '>D</a>' in r.text                          # has packs, clickable
    assert '<span class="alpha is-empty" title="no packs">Q</span>' in r.text
    # Greyed, not dropped: the strip must not change width as you filter.
    buckets = re.findall(r'<(?:a|span) class="alpha[ "]', r.text)
    assert len(buckets) == 28                          # A-Z, "#", and "All"


def test_a_letter_link_writes_the_search_box_rather_than_a_second_filter(client, config, tmp_path):
    """One description of what is filtered. The strip sets `starts:` in
    the query itself, so the box and the row can never disagree."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")

    r = client.get("/packs", params={"q": "starts:D"})

    assert "dragon" in r.text
    assert 'value="starts:D"' in r.text                 # the box shows it
    assert 'class="alpha is-on"' in r.text              # and the strip is lit


def test_a_letter_link_keeps_the_rest_of_the_query_and_names_no_sort(client, config, tmp_path):
    """No sort in it: the session holds the sort, and a link naming one
    chose it again whenever it was followed - from a page drawn before
    the reader changed the order."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")

    r = client.get("/packs", params={"q": "fav:no dragon", "sort": "name"})

    match = re.search(r'href="([^"]*starts%3AD[^"]*)"', r.text)
    assert match, "no link for the D bucket"
    assert "sort=" not in match.group(1)
    assert "fav%3Ano" in match.group(1)
    assert "dragon" in match.group(1)


def test_the_category_select_folds_into_the_query_and_redirects(client, config, tmp_path):
    """The one control that cannot be a link - 59 categories on a
    library of 1.2 million files. It posts its own parameter; the route
    folds it into `q` and redirects, so what lands in the URL is
    canonical."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1", category="Fantasy")

    r = client.get("/packs", params={"q": "dragon", "category": "Fantasy"}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/packs?q=dragon+in%3AFantasy"

    followed = client.get(r.headers["location"])
    assert "dragon" in followed.text
    assert '<option value="Fantasy" selected>' in followed.text.replace("\n", " ")


def test_choosing_all_categories_clears_the_filter(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1", category="Fantasy")

    r = client.get("/packs", params={"q": "in:Fantasy dragon", "category": ""}, follow_redirects=False)

    assert r.headers["location"] == "/packs?q=dragon"


def test_the_category_filter_matches_the_category_alone(client, config, tmp_path):
    """`in:` is the folder a pack sits in, and nothing else - `tag:` is
    the tags."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1", category="Fantasy")
    _make_pack(config, tmp_path, "gearbox", "unit-2", category="Mechanical")

    r = client.get("/packs", params={"q": "in:Fantasy"})

    assert "dragon" in r.text
    assert "gearbox" not in r.text


def test_clicking_the_active_sort_reverses_it(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "apple", "unit-1")
    _make_pack(config, tmp_path, "zebra", "unit-2")

    ascending = client.get("/packs", params={"sort": "name"})
    assert _card_ids(ascending.text) == _card_ids(client.get("/packs", params={"sort": "name"}).text)
    assert 'href="/packs?sort=-name"' in ascending.text

    descending = client.get("/packs", params={"sort": "-name"})
    assert _card_ids(descending.text) == list(reversed(_card_ids(ascending.text)))


def test_a_card_carries_the_full_size_image_for_the_hover_preview(client, config, tmp_path):
    """No new route: the large image is the cover's original file, or
    the 1024 px model render already written into _img_. It is an
    attribute rather than an <img> so that nothing fetches it until a
    pointer rests on the card."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, b"\x89PNG\r\n\x1a\n")
    conn.close()

    r = client.get("/packs")

    assert f'data-preview="/packs/{pack_id}/preview/{model_id}"' in _unversioned(r.text)
    assert f'src="/thumbnails/{model_id}"' in _unversioned(r.text)     # the small one is still the card's


def test_an_htmx_filter_click_returns_the_filter_row_with_the_results(client, config, tmp_path):
    """Reported: clicking a filter showed the filtered list and made the
    whole menu disappear.

    The controls swap #library, which holds the filter row AND the
    results, so the response has to be both. It was the results alone,
    which replaced the region with half of itself. Every test here asked
    for its filter as a plain GET, and a plain GET renders the whole
    page - so the gap was in what was asked, not in what was asserted."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")

    for params in ({"q": "starts:D"}, {"q": "fav:yes"}, {"q": "", "sort": "name"}, {"q": "dragon"}):
        r = client.get("/packs", params=params, headers={"HX-Request": "true"})
        assert 'class="filter-row"' in r.text, params      # the menu survives
        assert 'class="alpha-strip"' in r.text, params
        assert "<h2>Packs" in r.text, params               # and so do the results
        assert "<html" not in r.text, params               # still a fragment


def test_an_htmx_filter_click_redraws_the_counts_it_changed(client, config, tmp_path):
    """The filter row is inside the swapped region precisely so its
    counts stay true. A search that left them behind would describe a
    set that is no longer on screen."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1", category="Fantasy")
    _make_pack(config, tmp_path, "gearbox", "unit-2", category="Mechanical")

    r = client.get("/packs", params={"q": "dragon"}, headers={"HX-Request": "true"})

    assert "Fantasy (1)" in r.text
    assert "Mechanical" not in r.text          # narrowed away by the search
    assert '<span class="alpha is-empty" title="no packs">G</span>' in r.text


# --- the remembered sort ---


def _login_again(client, display_name="owner", password="testpass123"):
    """A fresh session for an account that already exists - a new token,
    which is what the preference is keyed by."""
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": _extract_csrf(r.text)},
        follow_redirects=False,
    )


def _logout(client):
    r = client.get("/packs")
    client.post("/logout", data={"csrf_token": _extract_csrf(r.text)}, follow_redirects=False)


def _two_packs(config, tmp_path):
    """Oldest first, so date order and name order disagree: by date the
    newest comes first, by name the aardvark does."""
    return str(_make_pack(config, tmp_path, "aardvark", "unit-1")), str(
        _make_pack(config, tmp_path, "zebra", "unit-2")
    )


def test_the_chosen_sort_survives_leaving_the_list_and_coming_back(client, config, tmp_path):
    """Reported: choose Name, open a pack, come back, and the list is in
    date order again.

    Every link the list draws carries `sort`. The links that lead BACK to
    it cannot - "Back to packs" is a plain /packs, written on a page that
    has no idea what the list was sorted by - which is why this is
    remembered for the session rather than threaded through them."""
    _login(client)
    old, new = _two_packs(config, tmp_path)

    assert _card_ids(client.get("/packs").text) == [new, old]      # date added, newest first
    client.get("/packs", params={"sort": "name"})
    client.get(f"/packs/{new}")

    assert _card_ids(client.get("/packs").text) == [old, new]


def test_the_filter_row_shows_the_remembered_sort_as_the_active_one(client, config, tmp_path):
    """The order and the lit chip come from the same resolved value, so
    the row cannot end up offering to reverse an order the list is not
    in."""
    _login(client)
    _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    flat = " ".join(client.get("/packs").text.split())

    assert '<a class="chip is-on" href="/packs?sort=-name"' in flat


def test_a_query_that_carries_no_sort_keeps_the_remembered_one(client, config, tmp_path):
    """The menu's "Favorites" is a hand-written /packs?q=fav%3Ayes,
    and the search box submits `q` on every keystroke. Neither knows what
    this session chose."""
    _login(client)
    old, new = _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    assert _card_ids(client.get("/packs", params={"q": "a"}).text) == [old, new]


def test_a_reversed_sort_is_remembered_reversed(client, config, tmp_path):
    _login(client)
    old, new = _two_packs(config, tmp_path)

    client.get("/packs", params={"sort": "-name"})

    assert _card_ids(client.get("/packs").text) == [new, old]


def test_a_sort_nobody_defined_is_not_what_gets_remembered(client, config, tmp_path):
    """A stale bookmark showing the default order is old behaviour and
    stays. What is new is that the default is what gets stored: keeping
    the previous choice would leave the memory holding one order while
    the page in front of the reader is in another."""
    _login(client)
    old, new = _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    assert _card_ids(client.get("/packs", params={"sort": "wingspan"}).text) == [new, old]
    assert _card_ids(client.get("/packs").text) == [new, old]


def test_a_fresh_login_starts_at_the_default_order(client, config, tmp_path):
    """The one reset left: a restart no longer is one. A login makes a
    new session row, and the sort is the row's."""
    _login(client)
    old, new = _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    _logout(client)
    _login_again(client)

    assert _card_ids(client.get("/packs").text) == [new, old]


def _stored_sort(config, token):
    conn = library_db.connect(config.config_path)
    try:
        row = conn.execute(
            "SELECT sort FROM sessions WHERE token_hash = ?", (library_db.session_key(token),)
        ).fetchone()
        return None if row is None else row["sort"]
    finally:
        conn.close()


def test_logging_out_drops_what_the_session_chose(client, config, tmp_path):
    """The sort is a column of the session row, so the logout that deletes
    the row takes it along - nothing to clean up behind it."""
    _login(client)
    _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})
    token = client.cookies["omnichest_session"]
    assert _stored_sort(config, token) == "name"

    _logout(client)

    conn = library_db.connect(config.config_path)
    left = conn.execute("SELECT COUNT(*) FROM sessions WHERE token_hash = ?", (library_db.session_key(token),))
    assert left.fetchone()[0] == 0
    conn.close()


def test_the_chosen_sort_survives_a_restart(client, config, tmp_path):
    """"for the remainder of the session". It was held in memory until
    then, and every restart - an update, the WebUI's Restart button
    - put the list back in date order."""
    _login(client)
    old, new = _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    with TestClient(create_app(config)) as restarted:
        restarted.cookies.set("omnichest_session", client.cookies["omnichest_session"])
        assert _card_ids(restarted.get("/packs").text) == [old, new]


def test_a_sort_chip_chooses_and_leaves_no_sort_in_the_address(client, config, tmp_path):
    """So that going Back never chooses it again. Without JavaScript the
    chip is a link, answered with a redirect; with htmx it is the same URL
    put in place of the current one."""
    _login(client)
    old, new = _two_packs(config, tmp_path)

    plain = client.get("/packs", params={"q": "a", "sort": "name"}, follow_redirects=False)
    assert plain.status_code == 303
    assert plain.headers["location"] == "/packs?q=a"
    assert _stored_sort(config, client.cookies["omnichest_session"]) == "name"

    swapped = client.get("/packs", params={"q": "a", "sort": "-name"}, headers={"HX-Request": "true"})
    assert swapped.headers["hx-replace-url"] == "/packs?q=a"
    assert _card_ids(swapped.text) == [new, old]
    assert _stored_sort(config, client.cookies["omnichest_session"]) == "-name"


def test_nothing_on_the_list_but_the_chips_and_the_sentinel_names_a_sort(client, config, tmp_path):
    """Every field and link drawn with the page kept the order it was
    loaded in, and any of them could put that order back: Enter in the
    search box did, and so did every dock action."""
    _login(client)
    for n in range(30):  # enough for a sentinel
        _make_pack(config, tmp_path, f"pack {n:02d}", f"unit-{n}")
    client.get("/packs", params={"sort": "name"})

    page = client.get("/packs", params={"q": "pack"}).text
    assert 'name="sort"' not in page
    naming = re.findall(r'<(a|input|div)\b([^>]*/packs\?[^>"]*sort=[^>]*)>', page)
    assert naming, "the chips at least name a sort"
    for _tag, attributes in naming:
        assert 'class="chip' in attributes or "chunk=1" in attributes, attributes
    back = re.search(r'name="back" value="([^"]*)"', page).group(1)
    assert "sort" not in back
    assert 'data-list-sort="name"' in page


def test_the_size_chip_orders_the_list_largest_first_with_unknown_sizes_last(client, config, tmp_path):
    """A chip in the grid as well, though no card shows a size - as Date
    added is."""
    from omnichest3d.execution.content_index import index_pack

    _login(client)
    small, large = _two_packs(config, tmp_path)
    unknown = str(_make_pack(config, tmp_path, "unindexed", "unit-3"))
    (tmp_path / "stl_out" / "_UNSORTED" / "zebra" / "extra.stl").write_bytes(b"x" * 500)
    conn = library_db.connect(config.config_path)
    try:
        for pack_id, name in ((small, "aardvark"), (large, "zebra")):
            index_pack(conn, int(pack_id), tmp_path / "stl_out" / "_UNSORTED" / name)
    finally:
        conn.close()

    page = client.get("/packs", params={"sort": "size"}, headers={"HX-Request": "true"})
    assert re.search(r"Size\s+↓", page.text), "the Size chip is lit"
    assert _card_ids(page.text) == [large, small, unknown]
    reversed_page = client.get("/packs", params={"sort": "-size"}, headers={"HX-Request": "true"})
    assert _card_ids(reversed_page.text) == [small, large, unknown]
    # The grid is for pictures: the order changes, the cards do not say
    # why.
    assert "501 B" not in page.text


def test_a_scrolled_in_chunk_keeps_its_order_and_chooses_nothing(client, config, tmp_path):
    _login(client)
    old, new = _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    chunk = client.get("/packs", params={"sort": "-name", "page": 1, "chunk": 1})

    assert _card_ids(chunk.text) == [new, old]
    assert _stored_sort(config, client.cookies["omnichest_session"]) == "name"


def test_two_sessions_of_the_same_account_sort_independently(client, app, config, tmp_path):
    """A session, not a user: the same person logged in from two machines
    gets two, and choosing Name on one does not re-sort the other."""
    _login(client)
    old, new = _two_packs(config, tmp_path)
    client.get("/packs", params={"sort": "name"})

    elsewhere = TestClient(app)
    _login_again(elsewhere)

    assert _card_ids(elsewhere.get("/packs").text) == [new, old]
    assert _card_ids(client.get("/packs").text) == [old, new]


@pytest.mark.parametrize(
    "hostile",
    [
        "dragon\x00egg",  # 500: unterminated string, from the NUL inside the MATCH
        " ".join(f"a{n:02d}" for n in range(1200)),  # 500: expression tree too large
        " ".join(f"xy{n}" for n in range(400)),  # 17 s of worker thread at target scale
    ],
    ids=["a nul", "twelve hundred terms", "four hundred short terms"],
)
def test_the_search_box_answers_what_a_browser_can_send(client, config, tmp_path, hostile):
    """No injection was ever possible - every value is bound and the FTS
    phrases are quoted - but the box bounded neither the number of terms
    nor their length, and did not strip NUL. All three of these came back
    as an HTTP 500 or as a held thread."""
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")

    r = client.get("/packs", params={"q": hostile})

    assert r.status_code == 200


# --- negation ------------------------------------------
#
# The request that produced it: "while trying to fit packs into
# categories, there is no way to search for packs containing SV3D which
# were NOT in the Star Wars category".


def _names(page) -> list[str]:
    """The pack names a results page actually lists.

    Not `"dragon" in page.text`: the query is echoed in the search box
    and in every dock link, so searching for `dragon` puts the word on
    the page whether or not it matched anything.
    """
    return sorted(re.findall(r'<div class="pack-name">([^<]*)</div>', page.text))


def test_a_negated_category_is_everything_else(client, config, tmp_path):
    """An example, end to end."""
    _login(client)
    _make_pack(config, tmp_path, "SV3D - Yola Bust", "unit-1", category="Star Wars")
    _make_pack(config, tmp_path, "SV3D - X-Wing", "unit-2", category="_UNSORTED")
    _make_pack(config, tmp_path, "castle set", "unit-3", category="_UNSORTED")

    page = client.get("/packs", params={"q": 'SV3D in:!"Star Wars"'})

    assert _names(page) == ["SV3D - X-Wing"]


def test_a_negated_category_keeps_a_pack_that_has_no_category(client, config, tmp_path):
    """`p.category` is nullable, and `NULL <> 'Star Wars'` is NULL - so
    without the IS NULL arm this pack falls out of the one set it
    certainly belongs in."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "filed nowhere", "unit-1", category="_UNSORTED")
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE packs SET category = NULL WHERE id = ?", (pack_id,))
    conn.commit()
    conn.close()

    page = client.get("/packs", params={"q": 'in:!"Star Wars"'})

    assert _names(page) == ["filed nowhere"]


def test_a_negated_bare_term_clears_every_field_at_once(client, config, tmp_path):
    """A bare term unions four fields, so its negation is NOT over the
    whole union - "no field of this pack says dragon". Negating one arm
    at a time would answer "some field does not", which every pack
    satisfies."""
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")
    _make_pack(config, tmp_path, "castle set", "unit-2", category="dragon keep")
    _make_pack(config, tmp_path, "knight set", "unit-3")

    page = client.get("/packs", params={"q": "!dragon"})

    assert _names(page) == ["knight set"]


def test_a_term_and_its_negation_cover_the_library_between_them(client, config, tmp_path):
    """The invariant behind the three-character floor applying in both
    directions: `count(X) + count(!X) == count(*)`.

    Measured on one library when it did not hold: taking the model arm
    only when a short term was negated put `v2` at 6 packs and `!v2` at
    309 of 335, and the twenty in between - the ones whose FILE names
    say v2 - were in neither answer. `model:` is how those are asked
    for, and it scans in both directions.
    """
    _login(client)
    first = _make_pack(config, tmp_path, "alpha set", "unit-1")
    _make_pack(config, tmp_path, "beta set", "unit-2")
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE models SET relative_path = 'parts/v2-bracket.stl' WHERE pack_id = ?", (first,))
    conn.commit()
    conn.close()

    # Under three characters a bare term does not look at file names -
    # in EITHER direction, so the two halves still add up.
    assert _names(client.get("/packs", params={"q": "v2"})) == []
    assert _names(client.get("/packs", params={"q": "!v2"})) == ["alpha set", "beta set"]
    # Asked explicitly, the file names are searched however short it is.
    assert _names(client.get("/packs", params={"q": "model:v2"})) == ["alpha set"]
    assert _names(client.get("/packs", params={"q": "model:!v2"})) == ["beta set"]


def test_a_negated_name_leaves_the_other_fields_alone(client, config, tmp_path):
    """`name:!dragon` is about the pack's title only - a pack filed
    under a category called dragon keeps its place."""
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")
    _make_pack(config, tmp_path, "castle set", "unit-2", category="dragon keep")

    page = client.get("/packs", params={"q": "name:!dragon"})

    assert _names(page) == ["castle set"]


def test_negation_and_a_positive_term_combine(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon bundle", "unit-1")
    _make_pack(config, tmp_path, "dragon egg", "unit-2")
    _make_pack(config, tmp_path, "castle set", "unit-3")

    page = client.get("/packs", params={"q": "dragon !egg"})

    assert _names(page) == ["dragon bundle"]


def test_the_category_dropdown_is_not_selected_by_a_negated_category(client, config, tmp_path):
    """A box reading `in:!"Star Wars"` has ruled that category out, not
    picked it; a dropdown showing it selected would be the filter row
    disagreeing with the box it writes."""
    _login(client)
    _make_pack(config, tmp_path, "SV3D - X-Wing", "unit-1", category="Star Wars")
    _make_pack(config, tmp_path, "castle set", "unit-2", category="_UNSORTED")

    page = client.get("/packs", params={"q": 'in:!"Star Wars"'})

    assert 'value="Star Wars" selected' not in page.text
    assert "selected" not in page.text.split('id="category-select"')[1].split("</select>")[0]


def test_not_resin_is_the_query_an_fdm_only_user_wants(client, config, tmp_path):
    """A user with only an FDM printer types `!resin` to leave the resin
    packs out; the packs with no technology set stay in the list.

    Which is why `type:fdm` is not the same query: it answers with the
    packs somebody has classified, and most of a real library is
    classified as nothing at all.
    """
    _login(client)
    _make_pack(config, tmp_path, "resin dragon", "unit-1", print_technology="resin")
    _make_pack(config, tmp_path, "fdm bracket", "unit-2", print_technology="fdm")
    _make_pack(config, tmp_path, "unclassified set", "unit-3")

    assert _names(client.get("/packs", params={"q": "type:fdm"})) == ["fdm bracket"]
    assert _names(client.get("/packs", params={"q": "type:!resin"})) == [
        "fdm bracket", "unclassified set",
    ]


def test_two_filters_of_one_key_both_hold(client, config, tmp_path):
    """The list heeded the last alone, so the packs that are *neither*
    could not be asked for."""
    _login(client)
    resin = _make_pack(config, tmp_path, "Alpha resin", "unit-1", print_technology="resin")
    _make_pack(config, tmp_path, "Beta fdm", "unit-2", print_technology="fdm")
    _make_pack(config, tmp_path, "gamma unclassified", "unit-3")
    conn = library_db.connect(config.config_path)
    library_db.set_model_printed_status(conn, library_db.list_models(conn, resin)[0]["id"], "failed")
    conn.close()

    for query, found in {
        "type:!resin type:!fdm": ["gamma unclassified"],
        "type:resin type:fdm": [],
        "starts:!A starts:!B": ["gamma unclassified"],
        "status:!failed status:!successful": ["Beta fdm", "gamma unclassified"],
    }.items():
        assert _names(client.get("/packs", params={"q": query})) == found, query


def test_a_pack_leaves_not_resin_because_of_one_resin_model(client, config, tmp_path):
    """`type:` is pack-level OR model-level, so its negation is NOT over
    both arms - a pack classified as nothing whose MODEL is resin is
    still a resin pack."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "mixed set", "unit-1")
    _make_pack(config, tmp_path, "plain set", "unit-2")
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.set_model_print_technology(conn, model_id, "resin")
    conn.close()

    assert _names(client.get("/packs", params={"q": "type:!resin"})) == ["plain set"]


def test_resin_and_fdm_each_find_what_is_marked_both(client, config, tmp_path):
    """A merge of a Resin pack and an FDM pack marks the pack both, and it
    was then in neither list; a model is marked both on its pack's page."""
    _login(client)
    _make_pack(config, tmp_path, "Alpha resin", "unit-1", print_technology="resin")
    _make_pack(config, tmp_path, "Beta fdm", "unit-2", print_technology="fdm")
    _make_pack(config, tmp_path, "Gamma merged", "unit-3", print_technology="both")
    by_model = _make_pack(config, tmp_path, "delta model", "unit-4")
    _make_pack(config, tmp_path, "epsilon unclassified", "unit-5")
    conn = library_db.connect(config.config_path)
    library_db.set_model_print_technology(conn, library_db.list_models(conn, by_model)[0]["id"], "both")
    conn.close()

    for query, found in {
        "type:resin": ["Alpha resin", "delta model", "Gamma merged"],
        "type:fdm": ["Beta fdm", "delta model", "Gamma merged"],
        "type:both": ["delta model", "Gamma merged"],
        "type:none": ["epsilon unclassified"],
        "type:resin type:fdm": ["delta model", "Gamma merged"],
        # What `type:resin` does not find, as `!` is for every key.
        "type:!resin": ["Beta fdm", "epsilon unclassified"],
        "type:!both": ["Alpha resin", "Beta fdm", "epsilon unclassified"],
    }.items():
        assert set(_names(client.get("/packs", params={"q": query}))) == set(found), query


def test_not_none_is_everything_in_this_pack_has_been_printed(client, config, tmp_path):
    _login(client)
    printed = _make_pack(config, tmp_path, "all printed", "unit-1")
    _make_pack(config, tmp_path, "never printed", "unit-2")
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, printed)[0]["id"]
    library_db.set_model_printed_status(conn, model_id, "successful")
    conn.close()

    assert _names(client.get("/packs", params={"q": "status:!none"})) == ["all printed"]
    assert _names(client.get("/packs", params={"q": "status:none"})) == ["never printed"]


@pytest.mark.parametrize("positive,negated", [
    ("type:resin", "type:!resin"),
    ("type:fdm", "type:!fdm"),
    ("status:none", "status:!none"),
    ("status:successful", "status:!successful"),
    ("starts:A", "starts:!A"),
    ("fav:yes", "fav:no"),
])
def test_every_filter_and_its_negation_cover_the_library(client, config, tmp_path, positive, negated):
    """`count(X) + count(!X) == count(*)`, the invariant negation is
    built around - now across the enumerated keys as well, where the
    nullable `print_technology` columns are what would otherwise drop
    the unclassified packs out of both halves."""
    _login(client)
    _make_pack(config, tmp_path, "Alpha resin", "unit-1", print_technology="resin")
    _make_pack(config, tmp_path, "Beta fdm", "unit-2", print_technology="fdm")
    _make_pack(config, tmp_path, "gamma unclassified", "unit-3")

    both = _names(client.get("/packs", params={"q": positive})) + _names(
        client.get("/packs", params={"q": negated})
    )

    assert sorted(both) == ["Alpha resin", "Beta fdm", "gamma unclassified"]


def test_a_negated_technology_leaves_the_chip_dark(client, config, tmp_path):
    """A box that has ruled resin out has not picked it, so clicking the
    chip writes the plain `type:resin` rather than clearing the box."""
    _login(client)
    _make_pack(config, tmp_path, "fdm bracket", "unit-1", print_technology="fdm")

    page = client.get("/packs", params={"q": "type:!resin"})

    chips = page.text.split('class="filter-chips"')[1].split("</div>")[0]
    assert "is-on" not in chips
    assert "type%3Aresin" in chips or "type:resin" in chips
