"""*Repeated files* on a library's statistics page: which files are
copies, where they are, the two Top 10s, and the section that is counted
once the page is drawn."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_statistics import MB, _pack, _post, _rows
from tests.unit.test_library_walks import _config
from omnichest3d import library_db, library_folders
from omnichest3d.library_db import statistics
from omnichest3d.library_db.statistics import Total
from omnichest3d.webui import library_statistics as page_of
from omnichest3d.webui.app import create_app

ADDRESS = "/admin/libraries/1/statistics"
SECTION = f"{ADDRESS}/repeated-files"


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


def _holding(conn, config, name: str, files: dict[str, tuple[str, int]], *, folder_id: int = 1) -> int:
    """A pack of the library with these files: {path: (what is in it, its
    size)}. Two files with the same in them are copies."""
    pack_id = _pack(conn, config, name, {}, folder_id=folder_id)
    library_db.write_pack_files(
        conn,
        pack_id,
        [
            library_db.IndexedFile(path, size, 1, 1, content.encode().ljust(32, b"."))
            for path, (content, size) in files.items()
        ],
    )
    library_db.mark_pack_indexed(conn, pack_id)
    return pack_id


def _counted(conn, most: int = 10):
    return statistics.repeated_files(conn, 1, most)


def _section(conn):
    return page_of.repeated_files(conn, library_folders.folder(conn, 1))


# --- what is a copy ---


def test_of_each_content_every_file_but_one_is_a_copy_whatever_its_name(conn, config):
    _holding(conn, config, "One", {"a.stl": ("dragon", 5), "deep/in/b.stl": ("dragon", 5), "c.stl": ("orc", 7)})
    _holding(conn, config, "Two", {"d.stl": ("dragon", 5), "e.stl": ("dragon", 5), "f.stl": ("elf", 7)})

    repeated = _counted(conn)

    # One dragon is the file. Of its three copies one is beside it, one is
    # in a pack that had none, and one is beside that.
    assert repeated.in_same_pack == Total(2, 10)
    assert repeated.in_another_pack == Total(1, 5)
    assert repeated.all == Total(3, 15)
    assert repeated.library_size == 34


def test_an_empty_file_and_a_file_of_another_library_are_no_copies(conn, config, tmp_path):
    other = library_db.add_library_folder(conn, str(tmp_path / "other"), "other", "page")
    _holding(conn, config, "One", {"a.stl": ("dragon", 5), "b.txt": ("", 0), "c.txt": ("", 0)})
    _holding(conn, config, "Two", {"a.stl": ("dragon", 5)}, folder_id=other)

    assert _counted(conn).all == Total()
    assert _section(conn).line == "No file is a copy of another"


def test_a_copy_is_of_the_kind_its_own_name_says(conn, config):
    _holding(conn, config, "One", {
        "a.STL": ("dragon", 5), "b.stl": ("dragon", 5), "b.txt": ("dragon", 5),
        "x/.png": ("picture", 3), "y/.png": ("picture", 3), "z.gcode": ("print", 2), "z2.gcode": ("print", 2),
    })

    assert _counted(conn).by_kind == {
        "models": Total(1, 5), "images": Total(1, 3), "print_files": Total(1, 2), "other_files": Total(1, 5),
    }


# --- the Top 10s ---


def test_the_packs_with_the_most_in_other_packs_give_their_part_of_the_pack(conn, config):
    _holding(conn, config, "Many", {"a": ("1", 1), "b": ("2", 1), "c": ("own", 8)})
    _holding(conn, config, "Large", {"a": ("3", 50), "own": ("own too", 50)})
    # What a pack repeats in itself alone is in no other pack; what it
    # shares counts as often as the pack holds it.
    _holding(conn, config, "Both", {"a": ("1", 1), "b": ("2", 1), "c": ("3", 50), "c2": ("3", 50)})
    _holding(conn, config, "Alone", {"a": ("alone", 9), "b": ("alone", 9)})

    packs = _section(conn).packs

    assert [(bar.row.name, bar.row.count, bar.row.count_share, bar.row.size_share) for bar in packs.by_count] == [
        ("Both", "4", "100%", "100%"), ("Many", "2", "66.7%", "20.0%"), ("Large", "1", "50.0%", "50.0%"),
    ]
    assert [bar.row.name for bar in packs.by_space] == ["Both", "Large", "Many"]
    assert [bar.length for bar in packs.by_count] == [100, 50, 25]
    assert packs.by_count[0].row.url == "/packs/3"


def test_the_files_are_the_first_packs_with_its_name_for_them(conn, config):
    _holding(conn, config, "First", {"z/README.txt": ("readme", 10), "big.stl": ("big", 4 * MB)})
    _holding(conn, config, "Second", {"A.txt": ("readme", 10), "B.txt": ("readme", 10), "big too.stl": ("big", 4 * MB)})
    _holding(conn, config, "Third", {"C.txt": ("readme", 10)})

    files = _section(conn).files

    readme, big = (bar.row for bar in files.by_count)
    assert (readme.name, readme.count, readme.average, readme.size) == ("README.txt", "3", "10 bytes", "30 bytes")
    assert (readme.place.name, readme.place.url, readme.place.more) == ("First", "/packs/1", "and 2 more packs")
    assert (big.name, big.count, big.place.more) == ("big.stl", "1", "and 1 more pack")
    assert [bar.row.name for bar in files.by_space] == ["big.stl", "README.txt"]


def test_each_list_is_cut_to_its_most_by_count_and_by_space(conn, config):
    files = {}
    for n in range(1, 5):  # the more copies, the smaller
        files |= {f"{n}-{copy}.stl": (str(n), 10 ** (5 - n)) for copy in range(n + 1)}
    for name in ("One", "Two", "Three"):
        _holding(conn, config, name, files)

    repeated = _counted(conn, most=1)

    assert [(file.name, file.copies.count) for file in repeated.files] == [("4-0.stl", 14), ("1-0.stl", 5)]
    assert [pack.name for pack in repeated.packs] == ["One"]


# --- the section ---


def test_the_sections_line_and_its_two_pies(conn, config):
    _holding(conn, config, "One", {"a.stl": ("dragon", MB), "b.stl": ("dragon", MB), "c.jpg": ("x", 2 * MB)})
    _holding(conn, config, "Two", {"c.jpg": ("x", 2 * MB), "own.stl": ("own", 4 * MB)})

    section = _section(conn)

    assert section.line == "2 files are copies of another file in the library, taking 3.00 MB (30.0%)"
    assert _rows(section.places) == [
        ("In the same pack as the file", "1", "50.0%", "1.00 MB", "33.3%"),
        ("In another pack", "1", "50.0%", "2.00 MB", "66.7%"),
    ]
    assert [(row.name, row.count) for row in section.kinds.rows] == [
        ("Models", "1"), ("Images", "1"), ("Print files", "0"), ("Other files", "0"),
    ]
    assert section.places.unit == section.kinds.unit == "Copies"


def test_the_page_says_counting_and_asks_for_the_section(client, conn, config):
    _holding(conn, config, "One", {"a.stl": ("dragon", 30), "b.stl": ("dragon", 30)})

    page = client.get(ADDRESS).text
    part = client.get(SECTION)

    waiting = re.search(r'<details [^>]*id="stats-repeated-files"[^>]*>.*?</details>', page, re.S).group(0)
    assert f'hx-get="{SECTION}" hx-trigger="load" hx-swap="outerHTML"' in waiting
    assert "<span>Counting…</span>" in waiting and "copies" not in waiting
    # What comes takes its place, closed as it was, and asks for nothing.
    assert part.status_code == 200 and "<html" not in part.text
    assert '<details class="stats-section" id="stats-repeated-files">' in part.text
    assert "<span>1 file is a copy of another file in the library, taking 30 bytes (50.0%)</span>" in part.text
    assert part.text.count("<h4") == 4  # no file is in two packs: that Top 10 is left out
    assert "Top 10: packs" not in part.text and "hx-get" not in part.text


def test_the_lists_have_heads_of_their_own(client, conn, config):
    for name in ("One", "Two"):
        _holding(conn, config, name, {f"{name}.stl": ("dragon", 30)})

    part = client.get(SECTION).text

    heads = [re.findall(r"<th[^>]*>(.*?)</th>", head) for head in re.findall(r"<thead>(.*?)</thead>", part, re.S)]
    # Each twice, by count and by space.
    assert heads.count(["Pack", "", "Files also in other packs", "Of its files", "Their space", "Of its space"]) == 2
    assert heads.count(["File", "In", "", "Copies", "Size of each", "Copies take"]) == 2
    assert re.search(r'<h4 class="by-count">Top 10: files with the most copies</h4>', part)
    assert re.search(r'<h4 class="by-space">Top 10: files whose copies take the most space</h4>', part)
    assert re.search(r'<td>One\.stl</td>\s*<td><a href="/packs/1">One</a> and 1 more pack</td>', part)


def test_a_library_with_no_copies_and_one_with_no_files_say_so(client, conn, config):
    empty = client.get(SECTION).text
    _holding(conn, config, "One", {"a.stl": ("dragon", 30)})
    single = client.get(SECTION).text

    assert "<span>No files</span>" in empty and "<span>No file is a copy of another</span>" in single
    for part in (empty, single):
        assert "The library holds no copies." in part and "<svg" not in part


def test_the_section_is_for_admins_as_the_page_is(client, conn):
    assert client.get("/admin/libraries/99/statistics/repeated-files").status_code == 404
    from omnichest3d.webui.auth import hash_password

    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    client.cookies.delete("omnichest_session")
    _post(client, "/login", display_name="kid", password="viewerpass123")

    assert client.get(SECTION).status_code == 403
