"""The pack list filtered by library: a Library dropdown to the left of
Category, and `library:` in the search box, which the dropdown writes as
Category's writes `in:`. A viewer has both too, but a library whose
categories an admin has all hidden is not shown to viewers; and a
dropdown with one library in it would offer nothing."""

import re

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_webui_import import _csrf
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_db import Term
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.search_query import parse_search_query

STL_LIB, MODELS = 1, 2


@pytest.fixture
def two(tmp_path):
    """stl_lib and Models, two packs each, Fantasy in both."""
    config = _config(tmp_path)
    for share in ("stl_dl", "stl_tmp"):
        (tmp_path / share).mkdir()
    _pack(tmp_path / "stl_lib", "Fantasy", "Dragon")
    _pack(tmp_path / "stl_lib", "Cat", "Alpha")
    _pack(tmp_path / "Models", "Fantasy", "Wyvern")
    _pack(tmp_path / "Models", "Dog", "Hound")
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        for name, role in (("owner", "admin"), ("guest", "viewer")):
            user = library_db.add_user(conn, name, role)
            library_db.set_user_password_hash(conn, user, hash_password("testpass123"))
        assert {row["display_name"]: row["folder_id"] for row in library_db.list_packs(conn)} == {
            "Dragon": STL_LIB,
            "Alpha": STL_LIB,
            "Wyvern": MODELS,
            "Hound": MODELS,
        }
    finally:
        conn.close()
    return config


def _client(config, name: str):
    client = TestClient(create_app(config))
    client.__enter__()
    client.post(
        "/login",
        data={"display_name": name, "password": "testpass123", "csrf_token": _csrf(client.get("/login").text)},
    )
    return client


@pytest.fixture
def admin(two):
    client = _client(two, "owner")
    yield client
    client.__exit__(None, None, None)


@pytest.fixture
def viewer(two):
    client = _client(two, "guest")
    yield client
    client.__exit__(None, None, None)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _names(html: str) -> set[str]:
    return {name for name in ("Dragon", "Alpha", "Wyvern", "Hound") if f">{name}<" in html}


def _options(html: str, select: str) -> list[str]:
    body = _flat(html).split(f'id="{select}"')[1].split("</select>")[0]
    return re.findall(r"<option [^>]*> ?([^<]*?) ?</option>", body)


# --- the key ---


def test_the_box_reads_library_as_a_key_of_its_own():
    assert parse_search_query("library:Models").libraries == [Term("Models")]
    assert parse_search_query("library:!stl_lib").libraries == [Term("stl_lib", negated=True)]
    assert parse_search_query('library:"My Prints" dragon').libraries == [Term("My Prints")]
    assert parse_search_query("LIBRARY:Models").libraries == [Term("Models")]
    assert parse_search_query("library:Models").unrecognized == []


def test_library_names_one_library_exactly_in_any_case(admin):
    assert _names(admin.get("/packs", params={"q": "library:Models"}).text) == {"Wyvern", "Hound"}
    assert _names(admin.get("/packs", params={"q": "library:STL_LIB"}).text) == {"Dragon", "Alpha"}
    # Exact, as `in:` is: a part of a name is what a bare term is for.
    assert _names(admin.get("/packs", params={"q": "library:Mod"}).text) == set()
    assert _names(admin.get("/packs", params={"q": "library:Nowhere"}).text) == set()


def test_a_negated_library_is_every_other_one(admin):
    assert _names(admin.get("/packs", params={"q": "library:!models"}).text) == {"Dragon", "Alpha"}


def test_library_goes_with_the_other_filters(admin):
    page = admin.get("/packs", params={"q": "library:Models in:Fantasy"}).text
    assert _names(page) == {"Wyvern"}


# --- the dropdown ---


def test_the_library_dropdown_sits_left_of_category_with_every_library(admin):
    page = _flat(admin.get("/packs").text)

    assert page.index('id="library-select"') < page.index('id="category-select"')
    assert '<label for="library-select">Library</label>' in page
    assert _options(page, "library-select") == ["All libraries", "Models (2)", "stl_lib (2)"]
    assert "<code>library:&lt;library&gt;</code>" in page  # the search box's hint


def test_choosing_a_library_writes_the_box_and_redirects(admin):
    r = admin.get("/packs", params={"q": "dragon", "library": "Models"}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/packs?q=dragon+library%3AModels"
    followed = _flat(admin.get(r.headers["location"]).text)
    assert '<option value="Models" selected>' in followed


def test_a_library_with_a_space_is_written_quoted(admin, two):
    conn = library_db.connect(two.config_path)
    try:
        conn.execute("UPDATE library_folders SET label = 'My Prints' WHERE id = ?", (MODELS,))
        conn.commit()
    finally:
        conn.close()

    r = admin.get("/packs", params={"q": "", "library": "My Prints"}, follow_redirects=False)

    assert r.headers["location"] == "/packs?q=library%3A%22My+Prints%22"
    assert _names(admin.get(r.headers["location"]).text) == {"Wyvern", "Hound"}


def test_all_libraries_clears_the_filter(admin):
    r = admin.get("/packs", params={"q": "library:Models dragon", "library": ""}, follow_redirects=False)

    assert r.headers["location"] == "/packs?q=dragon"


def test_choosing_a_library_keeps_a_ruled_out_category(admin):
    """Its own form, apart from Category's: one form for both would send
    the category dropdown's "All categories" too, and that would take
    `in:!Cat` out of the box."""
    r = admin.get("/packs", params={"q": "in:!Cat", "library": "stl_lib"}, follow_redirects=False)

    # Written back as it was typed.
    assert r.headers["location"] == "/packs?q=in%3A%21Cat+library%3Astl_lib"


def test_each_dropdown_counts_under_the_other(admin):
    """Each facet leaves out its own filter and keeps the rest, as the
    A-Z strip and Category always have."""
    in_fantasy = admin.get("/packs", params={"q": "in:Fantasy"}).text
    assert _options(in_fantasy, "library-select") == ["All libraries", "Models (1)", "stl_lib (1)"]

    in_models = admin.get("/packs", params={"q": "library:Models"}).text
    assert _options(in_models, "category-select") == ["All categories", "Dog (1)", "Fantasy (1)"]
    # Its own count ignores itself, so the other library is still offered.
    assert _options(in_models, "library-select") == ["All libraries", "Models (2)", "stl_lib (2)"]


def test_a_library_the_other_filters_empty_is_offered_with_a_0(admin):
    page = admin.get("/packs", params={"q": "in:Dog"}).text

    assert _options(page, "library-select") == ["All libraries", "Models (1)", "stl_lib (0)"]


def test_a_ruled_out_library_selects_nothing_in_the_dropdown(admin):
    page = _flat(admin.get("/packs", params={"q": "library:!Models"}).text)

    assert "selected" not in page.split('id="library-select"')[1].split("</select>")[0]


def test_the_letters_count_within_the_library(admin):
    page = _flat(admin.get("/packs", params={"q": "library:Models"}).text)

    assert 'title="1 pack">H</a>' in page and 'title="1 pack">W</a>' in page
    assert '<span class="alpha is-empty" title="no packs">D</span>' in page


# --- who sees it ---


def _hide(config, *categories: str) -> None:
    conn = library_db.connect(config.config_path)
    try:
        for name in categories:
            library_db.set_category_hidden(conn, name, hidden=True)
    finally:
        conn.close()


def test_a_viewer_filters_by_library_too(viewer):
    page = _flat(viewer.get("/packs", params={"q": "library:Models"}).text)

    assert _options(page, "library-select") == ["All libraries", "Models (2)", "stl_lib (2)"]
    assert "<code>library:&lt;library&gt;</code>" in page
    assert "Not understood" not in page
    assert _names(page) == {"Wyvern", "Hound"}


def test_a_viewer_counts_only_the_packs_they_may_see(two, viewer, admin):
    _hide(two, "Dog")

    assert _options(viewer.get("/packs").text, "library-select") == ["All libraries", "Models (1)", "stl_lib (2)"]
    assert _options(admin.get("/packs").text, "library-select") == ["All libraries", "Models (2)", "stl_lib (2)"]


def test_a_library_whose_every_category_is_hidden_is_invisible_to_a_viewer(two, viewer, admin):
    """Fantasy and Dog are all of Models; hiding Fantasy hides stl_lib's
    Dragon too, but its Alpha still shows. A viewer then sees one library,
    so no dropdown at all - and `library:Models` finds what any name a
    viewer cannot see finds, nothing."""
    _hide(two, "Fantasy", "Dog")

    page = _flat(viewer.get("/packs").text)
    assert 'id="library-select"' not in page and "library:&lt;library&gt;" not in page
    assert _names(viewer.get("/packs", params={"q": "library:Models"}).text) == set()
    # The admin still has both, the hidden packs counted.
    assert _options(admin.get("/packs").text, "library-select") == ["All libraries", "Models (2)", "stl_lib (2)"]


@pytest.fixture
def three(tmp_path):
    """stl_lib, Models and Extra, a pack each, and a viewer."""
    config = _config(tmp_path, "stl_lib", "Models", "Extra")
    for share in ("stl_dl", "stl_tmp"):
        (tmp_path / share).mkdir()
    _pack(tmp_path / "stl_lib", "Cat", "Alpha")
    _pack(tmp_path / "Models", "Dog", "Hound")
    _pack(tmp_path / "Extra", "Secret", "Vault")
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        user = library_db.add_user(conn, "guest", "viewer")
        library_db.set_user_password_hash(conn, user, hash_password("testpass123"))
    finally:
        conn.close()
    return config


def test_of_three_libraries_a_viewer_is_offered_the_two_they_can_see(three):
    _hide(three, "Secret")
    viewer = _client(three, "guest")
    try:
        page = viewer.get("/packs").text
    finally:
        viewer.__exit__(None, None, None)

    assert _options(page, "library-select") == ["All libraries", "Models (1)", "stl_lib (1)"]
    assert "Extra" not in _flat(page).split('id="library-select"')[1].split("</select>")[0]


def test_one_library_has_no_dropdown(two, admin):
    conn = library_db.connect(two.config_path)
    try:
        conn.execute("UPDATE library_folders SET forgotten_at = '2026-10-09T00:00:00+00:00' WHERE id = ?", (MODELS,))
        conn.commit()
    finally:
        conn.close()

    page = admin.get("/packs").text

    assert 'id="library-select"' not in page and 'id="category-select"' in page
