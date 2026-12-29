"""The packs on a library's statistics page: *Packs* with its Top 10,
*Categories* and *Pack details*, the bars they are drawn as, and the packs
each name and number opens. That a filter finds what it says is
test_pack_filters.py's."""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_statistics import MB, _pack, _post
from tests.unit.test_library_walks import _config
from omnichest3d import library_db, library_folders
from omnichest3d.library_db import statistics
from omnichest3d.library_db.statistics import Total
from omnichest3d.webui import library_statistics as page_of
from omnichest3d.webui.app import create_app
from omnichest3d.webui.charts import REST, Part, row_bars, shares

GB = 10**9


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _post(c, "/setup", display_name="owner", password="testpass123", confirm_password="testpass123")
        yield c


@pytest.fixture
def conn(client, config):
    conn = library_db.connect(config.database_path)
    yield conn
    conn.close()


def _statistics(conn, folder_id: int = 1):
    return page_of.library_statistics(conn, library_folders.folder(conn, folder_id))


def _bars(rows) -> list[tuple[str, str, float]]:
    return [(bar.row.name, bar.row.count, bar.length) for bar in rows]


def _asked(url: str) -> str:
    """What a link puts in the search box."""
    assert urlsplit(url).path == "/packs"
    return parse_qs(urlsplit(url).query)["q"][0]


# --- what is counted ---


def test_packs_are_grouped_by_size_and_one_on_a_limit_is_below_it(conn, config):
    for size in (0, GB // 10, GB // 10 + 1, GB, 10 * GB, 100 * GB, 100 * GB + 1):
        _pack(conn, config, f"Pack of {size}", {"x.stl": size})

    packs = statistics.pack_totals(conn, 1)

    assert [total.count for total in packs.by_size] == [2, 2, 1, 1, 1]
    assert packs.by_size[1].size == GB // 10 + 1 + GB
    assert packs.all.count == packs.sized == 7


def test_a_pack_not_indexed_is_counted_and_has_no_size(conn, config):
    _pack(conn, config, "Read", {"a.stl": 30 * MB})
    _pack(conn, config, "Waiting", {"b.stl": 10 * MB}, indexed=False)

    packs = statistics.pack_totals(conn, 1)
    stats = _statistics(conn)

    assert packs.all == Total(2, 30 * MB) and packs.sized == 1
    # The average is of what is known, and no group holds the other.
    assert stats.packs_line == "2 packs, 30.0 MB on average"
    assert [row.count for row in stats.pack_sizes.rows] == ["1", "0", "0", "0", "0"]
    assert [bar.row.name for bar in stats.largest_packs.by_count] == ["Read"]


def test_before_any_pack_is_indexed_the_packs_are_still_counted(client, conn, config):
    _pack(conn, config, "Waiting", {"b.stl": 10}, indexed=False)

    page = " ".join(client.get("/admin/libraries/1/statistics").text.split())

    assert "<span>1 pack</span>" in page
    assert "The packs’ sizes are known once they are indexed." in page
    assert "<span>1 category, Monsters: 0 bytes</span>" in page


def test_another_librarys_packs_are_not_counted(conn, config, tmp_path):
    other = library_db.add_library_folder(conn, str(tmp_path / "other"), "other", "page")
    _pack(conn, config, "Here", {"a.stl": 10})
    there = _pack(conn, config, "There", {"b.stl": 1000, "c.stl": 1}, folder_id=other, category="Toys")
    library_db.add_tag_to_packs(conn, [there], "canon", user_id=None)
    with conn:
        conn.execute("UPDATE packs SET print_technology = 'fdm' WHERE id = ?", (there,))

    packs = statistics.pack_totals(conn, 1)

    assert packs.by_category == {"Monsters": Total(1, 10)}
    assert packs.with_tags == packs.with_technology == Total()
    assert [pack.name for pack in statistics.largest_packs(conn, 1, 10)] == ["Here"]


def test_the_largest_packs_are_those_of_each_measure(conn, config):
    for n in range(4):
        _pack(conn, config, f"Many {n}", {f"{i}.jpg": 1 for i in range(10 - n)})
        _pack(conn, config, f"Heavy {n}", {"a.stl": 1000 - n})

    largest = statistics.largest_packs(conn, 1, 2)

    assert {(pack.name, pack.files, pack.size) for pack in largest} == {
        ("Many 0", 10, 10), ("Many 1", 9, 9), ("Heavy 0", 1, 1000), ("Heavy 1", 1, 999),
    }


# --- the sections ---


def test_the_15_largest_categories_then_the_others_then_unsorted(conn, config):
    for n in range(17):
        for i in range(17 - n):
            _pack(conn, config, f"{n}-{i}", {"a.stl": 10}, category=f"Category {n:02d}")
    # By space the last of them comes first.
    _pack(conn, config, "Huge", {"a.stl": 5000}, category="Category 16")
    _pack(conn, config, "Loose", {"a.stl": 10}, category="_UNSORTED")

    categories = _statistics(conn).categories

    by_count = [bar.row for bar in categories.by_count]
    largest = [f"Category {n:02d}" for n in range(15)]
    assert [row.name for row in by_count] == [*largest, "Others (2 categories)", "_UNSORTED"]
    assert [row.colour for row in by_count] == [1] * 15 + [REST, REST]
    # 2 packs in Category 15, and 2 in Category 16.
    assert by_count[-2].count == "4" and by_count[-2].url == ""
    by_space = [bar.row.name for bar in categories.by_space]
    assert by_space[:2] == ["Category 16", "Category 00"] and by_space[-2:] == ["Others (2 categories)", "_UNSORTED"]
    assert _statistics(conn).categories_line == "17 categories, the largest is Category 16: 5.01 KB"


def test_a_library_all_unsorted_has_no_categories_and_its_bar(conn, config):
    _pack(conn, config, "Loose", {"a.stl": 10}, category="_UNSORTED")

    stats = _statistics(conn)

    assert stats.categories_line == "No categories"
    assert _bars(stats.categories.by_count) == [("_UNSORTED", "1", 100)]
    assert stats.details_line == "0% of the packs have a category, 0% a print technology, 0% a tag"


def test_a_print_technology_set_on_a_model_is_its_packs(conn, config):
    ids = [_pack(conn, config, f"Pack {n}", {"a.stl": 10}) for n in range(3)]
    with conn:
        conn.execute("UPDATE packs SET print_technology = 'both' WHERE id = ?", (ids[0],))
        conn.execute("UPDATE models SET print_technology = 'resin' WHERE pack_id = ?", (ids[1],))

    assert statistics.pack_totals(conn, 1).with_technology == Total(2, 20)


def test_each_name_and_each_number_opens_as_many_packs_as_it_says(client, conn, config):
    """Names the search box has its own reading of, too."""
    with conn:
        conn.execute("UPDATE library_folders SET label = '!My \"big\" library' WHERE id = 1")
    other = library_db.add_library_folder(conn, str(config.stl_out_path / "x"), "other", "page")
    for category in ("!New", "Movies and TV", 'The "best"', "a:b", "_UNSORTED", "Toys", "toys"):
        ids = [_pack(conn, config, f"{category} {n}", {"a.stl": 10}, category=category) for n in range(2)]
        _pack(conn, config, f"{category} there", {"a.stl": 10}, folder_id=other, category=category)
    library_db.add_tag_to_packs(conn, ids, "canon", user_id=None)
    with conn:
        conn.execute("UPDATE packs SET print_technology = 'fdm' WHERE id = ?", (ids[0],))

    stats = _statistics(conn)

    opened = {bar.row.name: (bar.row.count, bar.row.url) for bar in stats.categories.by_count}
    # Two folders apart only in case are one category, as they are to in:.
    assert set(opened) == {"!New", "Movies and TV", 'The "best"', "a:b", "Toys", "_UNSORTED"}
    opened |= {row.name: (row.lacking, row.url) for row in stats.details.by_count}
    assert opened["Toys"][0] == "4" and opened["Tags"][0] == "12" and opened["Print technology"][0] == "13"
    assert _asked(opened["!New"][1]) == 'library:!!"My \\"big\\" library" in:!!New'
    for number, url in opened.values():
        page = client.get(url).text
        assert f"Packs ({number})" in " ".join(page.split()), url
        assert "not understood" not in page.lower()


def test_where_nothing_lacks_it_the_number_is_no_link(conn, config):
    _pack(conn, config, "Dragon", {"a.stl": 10})

    (category, *_), (by_space, *_) = _statistics(conn).details.by_count, _statistics(conn).details.by_space

    assert (category.share, category.length, category.lacking, category.url) == ("100%", 100, "0", "")
    assert (by_space.having, by_space.lacking, by_space.url) == ("10 bytes", "0 bytes", "")


@pytest.mark.parametrize("part, whole, said", [
    (0, 9, "0%"), (9, 9, "100%"), (3, 4, "75%"), (2, 3, "67%"), (1, 700, "0.1%"), (1, 9000, "under 0.1%"),
    (996, 1000, "99.6%"), (1, 100, "1%"),
])
def test_the_lines_share_is_whole_and_its_tenths_stay_where_they_say_something(part, whole, said):
    assert page_of._about(part, whole) == said


def test_the_page_draws_the_three_sections(client, conn, config):
    pack = _pack(conn, config, "Dragon & Co", {"a.stl": 30 * MB, "c.jpg": 2 * MB})
    _pack(conn, config, "Orc", {"a.stl": 8 * MB}, category="_UNSORTED")

    page = " ".join(client.get("/admin/libraries/1/statistics").text.split())

    assert "<span>2 packs, 20.0 MB on average</span>" in page
    assert "<h4>Top 10: largest packs</h4>" in page
    top = page.split("Top 10: largest packs")[1].split("</table>")[0]
    assert f'<td><a href="/packs/{pack}">Dragon &amp; Co</a></td>' in top
    assert re.findall(r'style="width: ([\d.]+)%"', top) == ["100.0", "50.0"]
    # Each share is of the library's files.
    assert re.findall(r'<td class="num of-count">([^<]+)</td>', top) == ["2", "66.7%", "1", "33.3%"]
    details = page.split('id="stats-details"')[1]
    link = re.search(r'<td class="num"><a href="([^"]+)">1</a></td>', details).group(1)
    assert _asked(html.unescape(link)) == "library:stl_lib in:_UNSORTED"
    assert page.count("Space of those without") == 1


# --- the bars ---


def test_row_bars_are_in_percent_of_the_longest_and_ties_go_by_name():
    parts = [Part("b", 2, 10), Part("a", 2, 40), Part("c", 1, 50)]

    chart = row_bars("Pack", "Files", parts, 2)

    # Without a name for the others they are left out, and the shares are
    # of them all.
    assert _bars(chart.by_count) == [("a", "2", 100), ("b", "2", 100)]
    assert [(bar.row.name, bar.length, bar.row.size_share) for bar in chart.by_space] == [
        ("c", 100, "50.0%"), ("a", 80, "40.0%"),
    ]
    assert [bar.row.count_share for bar in row_bars("Pack", "Files", parts, 1, whole=(8, 200)).by_count] == ["25.0%"]


def test_where_nothing_takes_space_no_bar_has_a_length():
    assert [bar.length for bar in row_bars("Pack", "Files", [Part("a", 1, 0)], 5).by_space] == [0]
    (row,) = shares("Packs", [Part("Tags", 1, 0, url="/x")], 2, 0).by_space
    assert (row.share, row.length, row.url) == ("0%", 0, "/x")


def test_a_bar_of_something_is_drawn_however_short():
    chart = row_bars("Pack", "Files", [Part("a", 1, 0), Part("b", 10**7, 0)], 5)
    assert [bar.length for bar in chart.by_count] == [100, 0.01]
    assert shares("Packs", [Part("Tags", 1, 0)], 10**7, 0).by_count[0].length == 0.01
