"""The Categories page (webui/categories.py): what each category holds in each
library, the switch, the order and the links; and `_UNSORTED`, offered nowhere
a pack is given a category. That the page redraws in place and keeps its
headings in view is tests/browser/test_categories.py's. Hiding is
test_webui_hiding.py's.
"""

import re
from html import unescape

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import content_index, merge
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app
from omnichest3d.webui.categories import categories_page

MB = 10**6


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "First", "Second", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "First",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _post(c, "/setup", display_name="owner", password="testpass123", confirm_password="testpass123")
        yield c


@pytest.fixture
def conn(client, config):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


@pytest.fixture
def two_libraries(config, conn, tmp_path):
    """Lamps in both, spelt two ways; Toys in the first alone; and a pack
    without a category in the second."""
    second = tmp_path / "Second"
    library_folders.add(conn, config, str(second), user_id=None)
    _pack(config.stl_out_path, "Lamps", "Desk", {"a.stl": 2 * MB, "b.stl": MB})
    _pack(config.stl_out_path, "Toys", "Robot", {"a.stl": 100})
    _pack(config.stl_out_path, "Toys", "Car", {"a.stl": 100, "b.jpg": 50})
    _pack(second, "lamps", "Lantern", {"a.stl": 5 * MB})
    _pack(second, "_UNSORTED", "Loose", {"a.stl": 9 * MB, "b.stl": MB, "c.stl": MB, "d.stl": MB})
    _read(config)


def _pack(root, category, name, files):
    folder = root / category / name
    folder.mkdir(parents=True)
    for file, size in files.items():
        (folder / file).write_bytes(b"\0" * size)
    return folder


def _read(config):
    reconcile_library(config)
    content_index.index_library(config)


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _post(client, url, **data):
    page = client.get("/setup" if url == "/setup" else "/admin/categories").text
    return client.post(url, data={"csrf_token": _csrf(page), **data}, follow_redirects=False)


def _rows(conn, show="packs", sort="name"):
    page = categories_page(conn, show=show, sort=sort)
    return {row.name: [number.text for number in row.numbers] for row in page.rows}


def _order(conn, show="packs", sort="name"):
    return list(_rows(conn, show, sort))


def _ids(conn):
    return {row["display_name"]: row["id"] for row in conn.execute("SELECT id, display_name FROM packs")}


# --- what is counted ---


def test_a_category_counts_in_each_library_and_in_all(conn, two_libraries):
    """One name across the libraries, however each spells it."""
    page = categories_page(conn, show="packs", sort="name")
    assert [heading.label for heading in page.headings] == ["Category", "“First”", "“Second”", "Total"]
    assert _rows(conn) == {"Lamps": ["1", "1", "2"], "Toys": ["2", "0", "2"], "_UNSORTED": ["0", "1", "1"]}
    assert [number.text for number in page.totals] == ["3", "2", "5"]
    assert page.categories == 2


def test_the_switch_counts_files_and_space(conn, two_libraries):
    assert _rows(conn, "files") == {"Lamps": ["2", "1", "3"], "Toys": ["3", "0", "3"], "_UNSORTED": ["0", "4", "4"]}
    assert _rows(conn, "space") == {
        "Lamps": ["3.00 MB", "5.00 MB", "8.00 MB"],
        "Toys": ["250 bytes", "0", "250 bytes"],
        "_UNSORTED": ["0", "12.0 MB", "12.0 MB"],
    }
    assert [number.text for number in categories_page(conn, show="space", sort="name").totals] == [
        "3.00 MB", "17.0 MB", "20.0 MB",
    ]


def test_a_pack_not_indexed_yet_counts_as_a_pack_and_the_page_says_so(client, conn, two_libraries):
    conn.execute("UPDATE packs SET size_bytes = NULL, files_indexed_at = NULL WHERE display_name = 'Desk'")
    conn.commit()
    assert _rows(conn)["Lamps"] == ["1", "1", "2"]
    assert _rows(conn, "files")["Lamps"] == ["0", "1", "1"]
    said = "1 pack is not indexed yet, so its files are not counted."
    assert said in re.sub(r"\s+", " ", client.get("/admin/categories?show=files").text)
    assert "not indexed yet" not in client.get("/admin/categories").text  # every pack is counted there


def test_a_hidden_category_with_no_packs_and_unsorted_are_always_rows(conn):
    library_db.set_category_hidden(conn, "Gone", hidden=True)
    page = categories_page(conn, show="packs", sort="name")
    assert [(row.name, row.hidden) for row in page.rows] == [("Gone", True), ("_UNSORTED", False)]
    assert all(number.link is None for row in page.rows for number in row.numbers)


# --- the order ---


def test_the_headings_sort_and_unsorted_stays_last(conn, two_libraries):
    _name, *libraries, _total = categories_page(conn, show="packs", sort="name").headings
    first, second = (heading.link.split("sort=")[1] for heading in libraries)
    assert _order(conn) == ["Lamps", "Toys", "_UNSORTED"]
    assert _order(conn, sort="-name") == ["Toys", "Lamps", "_UNSORTED"]
    assert _order(conn, sort=first) == ["Toys", "Lamps", "_UNSORTED"]
    assert _order(conn, sort=second) == ["Lamps", "Toys", "_UNSORTED"]


def test_a_number_heading_sorts_by_what_the_switch_shows(conn, two_libraries):
    """Two packs each, so by name; by space the lamps are the larger."""
    assert _order(conn, "packs", "total") == ["Lamps", "Toys", "_UNSORTED"]
    assert _order(conn, "packs", "-total") == ["Lamps", "Toys", "_UNSORTED"]
    assert _order(conn, "space", "total") == ["Lamps", "Toys", "_UNSORTED"]
    assert _order(conn, "space", "-total") == ["Toys", "Lamps", "_UNSORTED"]


def test_a_heading_reverses_its_own_order_and_says_which_way_it_is(conn, two_libraries):
    by = {heading.label: heading for heading in categories_page(conn, show="space", sort="total").headings}
    assert (by["Total"].direction, by["Total"].link) == ("descending", "/admin/categories?show=space&sort=-total")
    assert (by["Category"].direction, by["Category"].link) == (None, "/admin/categories?show=space")
    by = {heading.label: heading for heading in categories_page(conn, show="packs", sort="name").headings}
    assert (by["Category"].direction, by["Category"].link) == ("ascending", "/admin/categories?sort=-name")


def test_an_address_that_names_a_library_gone_since_is_the_page_at_rest(client, conn, two_libraries):
    page = categories_page(conn, show="everything", sort="-99")
    assert (page.show, page.sort) == ("packs", "name")
    assert client.get("/admin/categories?show=everything&sort=-99").status_code == 200


# --- what it opens ---


def test_every_number_opens_the_packs_it_counts(client, config, conn, two_libraries, tmp_path):
    """The names that need care in a search among them: one with a comma
    and a quote, and one that starts with `!`, which a search reads as
    *not*."""
    for number, name in enumerate(("!New", 'Lamps, "Lanterns"')):
        _pack(config.stl_out_path, name, f"Extra {number}", {"a.stl": 10})
    _read(config)
    page = categories_page(conn, show="packs", sort="name")
    numbers = [number for row in page.rows for number in row.numbers] + page.totals
    assert sum(1 for number in numbers if number.link) > 10
    for number in numbers:
        if number.link is None:
            assert number.text == "0"
            continue
        shown = " ".join(client.get(number.link).text.split())
        assert f"Packs ({number.text})" in shown, number.link
        assert "not understood" not in shown.lower()


def test_a_category_opens_its_packs_in_every_library(client, two_libraries):
    html = client.get("/admin/categories").text
    link = unescape(re.search(r'<a href="([^"]+)">Lamps</a>', html).group(1))
    shown = client.get(link).text
    assert "Desk" in shown and "Lantern" in shown and "Robot" not in shown


# --- hiding, from this page ---


def test_hide_says_yes_and_comes_back_to_the_same_order(client, two_libraries):
    answer = _post(client, "/admin/categories/hidden", name="Toys", hidden="on", show="space", sort="-total")
    assert answer.headers["location"] == "/admin/categories?show=space&sort=-total"
    row = re.search(r"</td>\s*<td><a [^>]*>Toys</a>.*?</tr>", client.get("/admin/categories").text, re.S).group(0)
    assert ">Yes</span>" in row and ">Unhide</button>" in row and "badge-hidden" in row


def test_hide_comes_back_to_this_page_whatever_it_is_sent(client, two_libraries):
    answer = _post(client, "/admin/categories/hidden", name="Toys", hidden="on", show="//evil.example", sort="x&y=1")
    assert answer.headers["location"] == "/admin/categories"


@pytest.mark.parametrize("by_htmx", [True, False])
def test_a_hide_refused_while_a_category_is_renamed_says_why_once(client, conn, two_libraries, by_htmx):
    """Htmx follows the redirect itself, so no page load took the
    sentence, and it was drawn outside what the press redraws."""
    lock = client.app.state.library_lock
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) is None
    answer = _post(client, "/admin/categories/hidden", name="Toys", hidden="on")
    follows = {"HX-Request": "true", "Sec-Fetch-Mode": "cors"} if by_htmx else {"Sec-Fetch-Mode": "navigate"}

    page = client.get(answer.headers["location"], headers=follows).text

    said = "The library is being walked or moved right now (a category being renamed)."
    assert page.count(said) == 1 and said in page[page.index('<div id="categories">') : page.index("</table>")]
    assert library_db.list_hidden_categories(conn) == []
    lock.release(lib_lock.CATEGORY_RENAME)
    assert said not in client.get("/admin/categories", headers=follows).text


# --- _UNSORTED grows only by importing ---


def _offered(html):
    return re.findall(r'<option value="([^"]*)"', html)


def test_change_category_does_not_offer_unsorted(client, config, conn, two_libraries):
    ids = _ids(conn)
    html = client.get(f"/admin/packs/category?ids={ids['Robot']}").text
    assert "_UNSORTED" not in _offered(html) and "Toys" in _offered(html)
    assert '<option value="Toys" selected>' in html
    # A pack without a category has none chosen for it.
    html = client.get(f"/admin/packs/category?ids={ids['Loose']}").text
    assert _offered(html)[0] == "" and "selected" not in html.split("<select")[1].split("</select>")[0]


@pytest.mark.parametrize("typed", ["_UNSORTED", "_unsorted"])
def test_change_category_refuses_unsorted_typed_by_hand(client, config, conn, two_libraries, typed):
    robot = _ids(conn)["Robot"]
    for step in ("/admin/packs/category/preview", "/admin/packs/category"):
        answer = _post(client, step, ids=[robot], category=typed)
        assert answer.status_code == 200
        assert "only for packs imported without a category" in answer.text
    assert (config.stl_out_path / "Toys" / "Robot" / "a.stl").is_file()


def test_move_to_category_does_not_offer_unsorted(client, config, conn, two_libraries, tmp_path):
    loose = _ids(conn)["Loose"]
    _pack(tmp_path / "Second" / "_UNSORTED" / "Loose", "Part", "Deep", {"a.stl": 10})
    _read(config)
    url = f"/packs/{loose}/move-folders"
    html = client.get(f"{url}?ids=Part").text
    assert "_UNSORTED" not in _offered(html) and _offered(html)[0] == ""
    assert 'name="new_category" value=""' in html
    answer = _post(client, f"{url}/preview", ids=["Part"], category="_UNSORTED")
    assert "only for packs imported without a category" in answer.text


def test_merge_packs_offers_unsorted_only_to_packs_all_in_it(client, config, conn, two_libraries):
    for name in ("Loose", "Looser"):
        _pack(config.stl_out_path, "_UNSORTED", f"{name} one", {f"{name}.stl": 10})
    _read(config)
    ids = _ids(conn)
    both = [ids["Loose one"], ids["Looser one"]]
    html = client.get("/admin/packs/merge", params={"ids": both}).text
    assert '<option value="_UNSORTED" selected>' in html
    assert merge.plan_hand_merge(conn, config, pack_ids=both, category="_UNSORTED", folder_name="One").sources

    mixed = [*both, ids["Robot"]]
    html = client.get("/admin/packs/merge", params={"ids": mixed}).text
    assert "_UNSORTED" not in _offered(html)
    assert '<option value="Toys" selected>' in html
    for step in ("/admin/packs/merge/preview", "/admin/packs/merge"):
        answer = _post(client, step, ids=mixed, category="_UNSORTED", folder_name="One")
        assert "only for packs imported without a category" in answer.text
    assert (config.stl_out_path / "Toys" / "Robot" / "a.stl").is_file()
