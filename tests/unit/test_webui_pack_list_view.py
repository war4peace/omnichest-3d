"""The pack list drawn as a list: the account's choice of layout, how it
travels, and what a row says.

Every control here is exercised the way the page sends it - with the
HX-Request header for a swap - because a plain GET renders the whole
page and hides a broken path."""

import re

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_search import _login, _login_again, _make_pack
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.content_index import index_pack
from omnichest3d.report.render import format_size
from omnichest3d.webui.app import create_app

HX = {"HX-Request": "true"}


def _unversioned(html: str) -> str:
    """The page with each picture's `?v=` taken off: these tests ask
    which picture a page names, not which drawing of it."""
    return re.sub(r"\?v=\d+", "", html)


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
def app(config):
    return create_app(config)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _db(config):
    return library_db.connect(config.config_path)


def _stored_view(config, name="owner"):
    conn = _db(config)
    try:
        return conn.execute("SELECT pack_view FROM users WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _row_ids(html: str) -> list[str]:
    return re.findall(r'<tr id="pack-row-(\d+)"', html)


def _card_ids(html: str) -> list[str]:
    return re.findall(r'<a class="pack-card-link" href="/packs/(\d+)"', html)


def _row(html: str, pack_id) -> str:
    match = re.search(rf'<tr id="pack-row-{pack_id}"[^>]*>(.*?)</tr>', html, re.S)
    assert match, f"no row for pack {pack_id}"
    return match.group(1)


def _as_list(client):
    client.get("/packs", params={"view": "list"}, headers=HX)


# --- the choice, and where it is kept ---


def test_an_account_that_never_chose_sees_the_grid(client, config, tmp_path):
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")

    page = client.get("/packs").text

    assert _card_ids(page) == [str(pack_id)]
    assert "pack-table" not in page
    assert 'data-list-view="grid"' in page
    assert _stored_view(config) is None


def test_choosing_the_list_is_kept_on_the_account_and_leaves_the_address(client, config, tmp_path):
    """The chip names the view; the address that results does not, so
    Back never chooses it again - the sort's own rule."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")

    plain = client.get("/packs", params={"q": "drag", "view": "list"}, follow_redirects=False)
    assert plain.status_code == 303
    assert plain.headers["location"] == "/packs?q=drag"
    assert _stored_view(config) == "list"

    swapped = client.get("/packs", params={"q": "drag", "view": "grid"}, headers=HX)
    assert swapped.headers["hx-replace-url"] == "/packs?q=drag"
    assert _stored_view(config) == "grid"
    assert _card_ids(swapped.text) == [str(pack_id)]


def test_the_choice_follows_the_account_to_a_new_login(client, app, config, tmp_path):
    """Per ACCOUNT, where the sort is per session: a layout is a
    standing preference, and outlives a logout."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    _as_list(client)

    elsewhere = TestClient(app)
    _login_again(elsewhere)

    assert _row_ids(elsewhere.get("/packs").text) == [str(pack_id)]


def test_another_account_keeps_its_own_view(client, app, config, tmp_path):
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    conn = _db(config)
    try:
        from omnichest3d.webui.auth import hash_password

        viewer = library_db.add_user(conn, "viewer", role="viewer")
        library_db.set_user_password_hash(conn, viewer, hash_password("viewerpass123"))
    finally:
        conn.close()
    _as_list(client)

    other = TestClient(app)
    _login_again(other, "viewer", "viewerpass123")

    assert _card_ids(other.get("/packs").text) == [str(pack_id)]


def test_a_view_that_is_neither_changes_nothing(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")
    _as_list(client)

    client.get("/packs", params={"view": "tiles"}, headers=HX)

    assert _stored_view(config) == "list"


def test_nothing_on_the_list_but_the_view_chips_and_the_sentinel_names_a_view(client, config, tmp_path):
    """A stale link naming a view would choose it again whenever it was
    followed - from a page drawn before the reader switched, or from
    history."""
    _login(client)
    for n in range(60):  # enough for a sentinel in the list
        _make_pack(config, tmp_path, f"pack {n:02d}", f"unit-{n}")
    _as_list(client)

    page = client.get("/packs", params={"q": "pack"}).text

    naming = re.findall(r"<(a|input|div)\b([^>]*/packs\?[^>\"]*view=[^>]*)>", page)
    assert naming, "the chips at least name a view"
    for _tag, attributes in naming:
        assert 'class="chip' in attributes or "chunk=1" in attributes, attributes
    back = re.search(r'name="back" value="([^"]*)"', page).group(1)
    assert "view" not in back
    assert 'data-list-view="list"' in page


def test_in_the_list_only_the_chips_the_headers_and_the_sentinel_name_a_sort(client, config, tmp_path):
    """The headers are the sort chips drawn another way, so they may name
    a sort; nothing else in the list may."""
    _login(client)
    for n in range(60):
        _make_pack(config, tmp_path, f"pack {n:02d}", f"unit-{n}")
    _as_list(client)
    client.get("/packs", params={"sort": "name"}, headers=HX)

    page = client.get("/packs", params={"q": "pack"}).text
    head, body = page.split("</thead>", 1)

    naming = re.findall(r"<(a|input|div)\b([^>]*/packs\?[^>\"]*sort=[^>]*)>", body)
    assert naming, "the sentinel at least names the sort"
    for _tag, attributes in naming:
        assert "chunk=1" in attributes, attributes
    assert len(re.findall(r'<th class="sortable', head)) == 5


def test_a_chunk_is_drawn_as_its_page_was_and_chooses_nothing(client, config, tmp_path):
    """Another tab may have switched since the page was drawn; rows
    appended to a grid is the failure this prevents."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    _as_list(client)

    as_grid = client.get("/packs", params={"view": "grid", "chunk": 1}, headers=HX).text
    as_list = client.get("/packs", params={"view": "list", "chunk": 1}, headers=HX).text

    assert _card_ids(as_grid) == [str(pack_id)] and "<tr" not in as_grid
    assert _row_ids(as_list) == [str(pack_id)] and "pack-card" not in as_list
    assert _stored_view(config) == "list"


def test_a_filter_swap_in_the_list_returns_the_filter_row_and_the_list(client, config, tmp_path):
    _login(client)
    dragon = _make_pack(config, tmp_path, "dragon", "unit-1")
    _make_pack(config, tmp_path, "castle", "unit-2")
    _as_list(client)

    swapped = client.get("/packs", params={"q": "drag"}, headers=HX).text

    assert 'class="filter-row"' in swapped
    assert _row_ids(swapped) == [str(dragon)]


def test_the_list_pages_fifty_rows_at_a_time(client, config, tmp_path):
    """A row is a thumbnail's height: 24 of them are one screen, and the
    sentinel after them would fire as the page loads."""
    _login(client)
    for n in range(60):
        _make_pack(config, tmp_path, f"pack {n:02d}", f"unit-{n}")
    _as_list(client)

    first = client.get("/packs").text
    sentinel = re.search(r'hx-get="([^"]*chunk=1[^"]*)"', first).group(1).replace("&amp;", "&")
    rest = client.get(sentinel, headers=HX).text

    assert len(_row_ids(first)) == 50
    assert "view=list" in sentinel and "page=2" in sentinel
    assert '<tr class="scroll-more-row">' in first
    assert len(_row_ids(rest)) == 10
    assert set(_row_ids(first)).isdisjoint(_row_ids(rest))


# --- the place in the list ---


def _sentinel(html: str) -> tuple[str, str] | None:
    """The chunk URL the sentinel asks for, and when it asks."""
    match = re.search(r'class="scroll-more"[^>]*hx-get="([^"]*)" hx-trigger="([^"]*)"', html)
    return (match.group(1).replace("&amp;", "&"), match.group(2)) if match else None


@pytest.fixture
def nine_packs(client, config, tmp_path, monkeypatch):
    """Nine packs, two to a page and at most two pages to a chunk - the
    shape of 1,000 rows at 50 to a page, small enough to count."""
    from omnichest3d.webui import routes_library

    monkeypatch.setattr(routes_library, "PAGE_SIZE", 2)
    monkeypatch.setattr(routes_library, "MAX_CHUNK_PAGES", 2)
    _login(client)
    return [_make_pack(config, tmp_path, f"pack {n}", f"unit-{n}") for n in range(9)]


def test_a_chunk_of_several_pages_draws_them_and_its_sentinel_asks_from_after_them(client, nine_packs):
    first = client.get("/packs").text
    url, when = _sentinel(first)
    assert "page=2" in url and "pages=" not in url and when == "revealed"

    chunk = client.get(url + "&pages=2", headers=HX).text

    assert len(_card_ids(chunk)) == 4
    url, when = _sentinel(chunk)
    # The next page is the one after both, asked for when scrolled to.
    assert "page=4" in url and "pages=" not in url and when == "revealed"
    assert set(_card_ids(first)).isdisjoint(_card_ids(chunk))


def test_pages_past_the_most_one_chunk_draws_are_asked_for_at_once(client, nine_packs):
    """A place five pages down: two pages in the first answer, whose
    sentinel asks at once for the other three, two of which are drawn
    and the last of which holds the ninth pack - and nothing after it."""
    seen = _card_ids(client.get("/packs").text)
    url, _ = _sentinel(client.get("/packs").text)

    chunk = client.get(url + "&pages=5", headers=HX).text
    seen += _card_ids(chunk)
    url, when = _sentinel(chunk)
    assert len(_card_ids(chunk)) == 4
    assert "page=4" in url and "pages=3" in url and when == "load"

    chunk = client.get(url, headers=HX).text
    seen += _card_ids(chunk)
    assert len(_card_ids(chunk)) == 3
    assert _sentinel(chunk) is None
    assert sorted(seen) == sorted(str(pack_id) for pack_id in nine_packs)


def test_the_last_page_a_place_asks_for_is_asked_for_at_once_and_alone(client, nine_packs):
    url, _ = _sentinel(client.get("/packs").text)

    url, when = _sentinel(client.get(url + "&pages=3", headers=HX).text)

    assert "page=4" in url and "pages=" not in url and when == "load"


def test_a_whole_page_draws_one_page_whatever_pages_says(client, nine_packs):
    assert len(_card_ids(client.get("/packs", params={"pages": 3}).text)) == 2


def test_a_list_drawn_again_in_place_has_every_page_it_had(client, nine_packs):
    """With its filter row, two pages in one answer at most, and the rest
    asked for as the first two land, as a place put back is."""
    page = client.get("/packs", params={"pages": 3}, headers=HX).text
    assert 'class="filter-row"' in page and "Packs (9)" in page
    assert _card_ids(page) == [str(pack) for pack in sorted(nine_packs, reverse=True)[:4]]
    url, when = _sentinel(page)
    assert "page=3" in url and when == "load"
    assert len(_card_ids(client.get(url, headers=HX).text)) == 2


def test_a_chunk_asked_for_no_pages_draws_one(client, nine_packs):
    url, _ = _sentinel(client.get("/packs").text)

    assert len(_card_ids(client.get(url + "&pages=0", headers=HX).text)) == 2
    assert len(_card_ids(client.get(url + "&pages=-4", headers=HX).text)) == 2


def test_every_card_and_row_names_its_pack_and_the_list_its_page_size(client, config, tmp_path):
    """What packs.html counts the pages by, and finds a pack again by."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")

    grid = client.get("/packs").text
    _as_list(client)
    as_list = client.get("/packs").text

    assert f'<div class="pack-card" data-pack="{pack_id}">' in grid
    assert 'class="pack-grid" data-page-size="24"' in grid
    assert f'<tr id="pack-row-{pack_id}" data-pack="{pack_id}">' in as_list
    assert 'class="pack-table" data-page-size="50"' in as_list


def test_the_list_draws_its_way_back_to_the_top_hidden_until_scrolled(client, config, tmp_path):
    """packs.html shows it once the list is a window's height down; outside
    #library, so a swap does not carry it."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")

    page = client.get("/packs").text
    swapped = client.get("/packs", params={"q": "drag"}, headers=HX).text

    assert re.search(r'<button type="button" class="to-top" title="Back to the top of the list" hidden>', page)
    assert "to-top" not in swapped


def test_how_to_search_is_behind_a_mark_beside_the_box_not_under_it(client, config, tmp_path):
    """Pinned at the top of the window, three lines of help under the box
    would be three lines of every screen."""
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")

    page = client.get("/packs").text

    assert 'class="search-hint"' not in page
    assert '<form class="search-bar pack-search"' in page
    # The (?) every page's explanations are behind now.
    assert ('<button type="button" class="help-mark" aria-label="How to search" '
            'aria-describedby="search-help-text">?</button>') in page
    help_text = re.search(r'<span class="help-text" id="search-help-text" role="tooltip">(.*?)</span>',
                          page, re.S).group(1)
    assert "A word on its own searches everything" in help_text and "<code>tag:</code>" in help_text
    assert 'aria-describedby="search-help-text"' in re.search(r'<input type="search" name="q"[^>]*>', page).group(0)


# --- what a row says ---


def test_a_row_carries_every_column(client, config, tmp_path):
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1", print_technology="resin", category="Fantasy")
    pack_dir = tmp_path / "stl_out" / "Fantasy" / "dragon"
    (pack_dir / "instructions.pdf").write_bytes(b"x" * 2047)
    conn = _db(config)
    try:
        index_pack(conn, pack_id, pack_dir)
        owner = library_db.get_user_id_by_name(conn, "owner")
        library_db.add_mark(conn, owner, "favorite", pack_id=pack_id)
        library_db.add_mark(conn, owner, "wishlist", pack_id=pack_id)
        accepted = library_db.get_pack(conn, pack_id)["accepted_at"]
    finally:
        conn.close()
    _as_list(client)

    row = _row(client.get("/packs").text, pack_id)

    assert 'form="dock-form" name="ids"' in row and f'value="{pack_id}"' in row
    # Tick, star, wishlist, picture: the wishlist beside the star, as one
    # sign.
    markers = ('class="pack-select"', "mark-favorite", "mark-wishlist", "pack-row-thumb")
    order = [row.index(marker) for marker in markers]
    assert order == sorted(order)
    assert re.search(r'mark-wishlist mark-compact active"[^>]*>\s*✓\s*</button>', row)
    assert re.search(r'mark-favorite active"[^>]*>\s*✓\s*</button>', row)
    assert f'href="/packs/{pack_id}" title="dragon">dragon</a>' in row
    assert '<td class="num">1</td>' in row
    assert 'href="/packs?q=in%3A%22Fantasy%22"' in row
    assert format_size(2048) in row  # model.stl's byte and the PDF: every file counts
    assert "badge-resin" in row
    assert accepted[:10] in row


def test_a_row_s_thumbnail_carries_the_hover_preview_and_the_video_marker(client, config, tmp_path):
    """data-preview is the whole of the hover wiring (base.html), so the
    row's picture pops up exactly as a card's does."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "cool pack", "unit-1")
    conn = _db(config)
    try:
        library_db.set_pack_cover(conn, pack_id, "cool pack.jpg", "admin", "sha1", video_path="cool pack.mp4")
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xff-rendered")
    finally:
        conn.close()
    _as_list(client)

    row = _row(_unversioned(client.get("/packs").text), pack_id)

    assert f'data-preview="/packs/{pack_id}/cover/full"' in row
    assert f'data-preview-video="/packs/{pack_id}/cover/video"' in row
    assert f'<img src="/packs/{pack_id}/cover"' in row
    assert "pack-thumb-video" in row


def _csrf(client) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get("/packs").text).group(1)


def test_a_compact_wishlist_button_comes_back_compact(client, config, tmp_path):
    """The form says it was compact, so the button a click swaps in is the
    same "+" - and the pack page, which sends nothing, keeps its words."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")

    on = client.post(
        f"/marks/wishlist/pack/{pack_id}", data={"csrf_token": _csrf(client), "compact": "1"}, headers=HX
    ).text
    off = client.post(
        f"/marks/wishlist/pack/{pack_id}", data={"csrf_token": _csrf(client), "compact": "1"}, headers=HX
    ).text
    worded = client.post(f"/marks/wishlist/pack/{pack_id}", data={"csrf_token": _csrf(client)}, headers=HX).text

    assert re.search(r'mark-compact active"[^>]*>\s*✓\s*</button>', on) and 'name="compact"' in on
    assert re.search(r'mark-compact"[^>]*>\s*\+\s*</button>', off) and 'name="compact"' in off
    assert "✓ Wishlisted" in worded and "mark-compact" not in worded and 'name="compact"' not in worded


def test_a_pack_not_indexed_yet_says_so_rather_than_a_size(client, config, tmp_path):
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    _as_list(client)

    row = _row(client.get("/packs").text, pack_id)

    assert "Not indexed yet" in row
    assert " B<" not in row and "0 B" not in row


def _tag(config, pack_id, *names):
    conn = _db(config)
    try:
        owner = library_db.get_user_id_by_name(conn, "owner")
        for name in names:
            library_db.add_tag_to_packs(conn, [pack_id], name, user_id=owner)
    finally:
        conn.close()


def test_a_long_tag_list_draws_five_and_every_one_in_a_pop_up(client, config, tmp_path):
    """The first few (3-5), and the rest on hover. Five is what the
    server draws; the page hides any the row's two lines cannot hold and
    counts them into +N (packs.html)."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    _tag(config, pack_id, "alpha", "bravo", "charlie", "delta", "echo", "foxtrot")
    _as_list(client)

    row = _row(client.get("/packs").text, pack_id)
    shown, rest = row.split('<a class="row-tags-more"', 1)
    more, popup = rest.split('<div class="row-tags-popup"', 1)

    assert 'data-tag-count="6"' in shown
    assert re.findall(r">(\w+)</a>", shown.split('class="row-tags-shown"', 1)[1]) == [
        "alpha", "bravo", "charlie", "delta", "echo",
    ]
    assert ">+1</a>" in more and " hidden" not in more
    assert re.findall(r">(\w+)</a>", popup) == ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]
    assert 'href="/packs?q=tag%3A%22foxtrot%22"' in popup


def test_a_short_tag_list_draws_its_pop_up_hidden_for_the_page_to_use(client, config, tmp_path):
    """Two tags fit the server's five, so +N starts hidden - but two long
    names may not fit the row's two lines, and then the page shows +N
    and the pop-up behind it. One tag has nothing to be split from."""
    _login(client)
    pair = _make_pack(config, tmp_path, "dragon", "unit-1")
    single = _make_pack(config, tmp_path, "castle", "unit-2")
    _tag(config, pair, "alpha", "bravo")
    _tag(config, single, "alpha")
    _as_list(client)

    page = client.get("/packs").text
    pair_row, single_row = _row(page, pair), _row(page, single)

    assert ">alpha</a>" in pair_row and ">bravo</a>" in pair_row
    assert re.search(r'<a class="row-tags-more"[^>]* hidden>\+0</a>', pair_row)
    assert "row-tags-popup" in pair_row
    assert "row-tags-more" not in single_row and "data-tag-count" not in single_row


def test_the_tag_a_search_matched_comes_first_and_is_marked(client, config, tmp_path):
    """It is why the pack is in the list, so it is never the one hidden
    behind +N."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    _tag(config, pack_id, "alpha", "bravo", "charlie", "delta", "zulu")
    _as_list(client)

    row = _row(client.get("/packs", params={"q": "zulu"}).text, pack_id)
    shown = row.split('<div class="row-tags-popup"', 1)[0]

    first = re.search(r'<a class="pack-card-tag([^"]*)"\s+href="[^"]*"[^>]*>(\w+)</a>', shown)
    assert (first.group(2), first.group(1)) == ("zulu", " is-matched")


def test_a_tag_this_reader_hid_is_not_in_the_row(client, config, tmp_path):
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    _tag(config, pack_id, "alpha", "noise")
    conn = _db(config)
    try:
        owner = library_db.get_user_id_by_name(conn, "owner")
        (tag_id,) = conn.execute("SELECT id FROM tags WHERE name = 'noise'").fetchone()
        library_db.hide_tag_for_user(conn, owner, [pack_id], tag_id)
    finally:
        conn.close()
    _as_list(client)

    row = _row(client.get("/packs").text, pack_id)

    assert ">alpha</a>" in row and "noise" not in row


def test_an_admin_sees_why_a_row_is_hidden(client, config, tmp_path):
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    conn = _db(config)
    try:
        library_db.set_pack_hidden(conn, [pack_id], hidden=True)
    finally:
        conn.close()
    _as_list(client)

    assert "badge-hidden" in _row(client.get("/packs").text, pack_id)


# --- the headers ---


def test_the_sorted_header_says_so_and_reverses_on_a_click(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")
    _as_list(client)
    client.get("/packs", params={"sort": "name"}, headers=HX)

    head = client.get("/packs").text.split("<thead>", 1)[1].split("</thead>", 1)[0]

    name = re.search(r'<th class="sortable is-on"[^>]*aria-sort="ascending"[^>]*>\s*<a href="([^"]*)"', head)
    assert name and name.group(1) == "/packs?sort=-name"
    assert 'href="/packs?sort=size"' in head
    assert "sort=tags" not in head and "sort=" + "type" not in head


def test_a_header_sorts_the_list_it_is_in(client, config, tmp_path):
    _login(client)
    small = _make_pack(config, tmp_path, "small", "unit-1")
    large = _make_pack(config, tmp_path, "large", "unit-2")
    (tmp_path / "stl_out" / "_UNSORTED" / "large" / "extra.stl").write_bytes(b"x" * 500)
    conn = _db(config)
    try:
        for pack_id, name in ((small, "small"), (large, "large")):
            index_pack(conn, pack_id, tmp_path / "stl_out" / "_UNSORTED" / name)
    finally:
        conn.close()
    _as_list(client)

    by_size = client.get("/packs", params={"sort": "size"}, headers=HX)

    assert _row_ids(by_size.text) == [str(large), str(small)]
    assert by_size.headers["hx-replace-url"] == "/packs"


def test_the_grid_is_untouched_by_the_list(client, config, tmp_path):
    """No size, no date, no row markup: the grid is for pictures."""
    _login(client)
    pack_id = _make_pack(config, tmp_path, "dragon", "unit-1")
    conn = _db(config)
    try:
        index_pack(conn, pack_id, tmp_path / "stl_out" / "_UNSORTED" / "dragon")
    finally:
        conn.close()

    page = client.get("/packs").text

    assert _card_ids(page) == [str(pack_id)]
    assert "pack-row-" not in page and "pack-size-cell" not in page and "1 B" not in page


def test_the_view_chips_say_which_is_on(client, config, tmp_path):
    _login(client)
    _make_pack(config, tmp_path, "dragon", "unit-1")
    _as_list(client)

    page = client.get("/packs").text

    chips = re.findall(r'<a class="chip( is-on)?" href="/packs\?view=(\w+)"', page)
    assert chips == [("", "grid"), (" is-on", "list")]
