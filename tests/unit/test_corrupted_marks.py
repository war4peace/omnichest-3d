"""The Corrupted marks, shown: the pack page lists and marks its corrupted
files, the pack card and list row the pack; *Corrupted* beside *No models*
writes `corrupted:yes`; the Libraries page counts them. Everyone sees the
marks."""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_import_review import _import, _write_cube_stl
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.search_query import parse_search_query

STL_LIB = 1

#: path under the category -> the verdict written for it: a kind, None
#: for a file found sound, or "unjudged" for no row at all.
LAYOUT = {
    "Nature Tiles/A - Mountain Entrance.stl": "damaged",
    "Nature Tiles/B - Bridge.stl": "cut_short",
    "Nature Tiles/C - Tower.stl": None,
    "Sound Pack/x.stl": None,
    "Unjudged/y.stl": "unjudged",
    "Other/e.stl": "empty",
    "Other/f.stl": "unjudged",
}
DETAILS = {
    "damaged": "728,748 of its 838,940 triangles are sound",
    "cut_short": "holds 169,467 of the 300,442 triangles its header counts",
    "empty": "holds a header and no triangles",
}
CORRUPTED = {"Nature Tiles", "Other"}
ALL = {"Nature Tiles", "Sound Pack", "Unjudged", "Other"}


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    category = tmp_path / "stl_lib" / "Cat"
    for relative in LAYOUT:
        path = category / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_cube_stl(path)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    conn.row_factory = sqlite3.Row
    for relative, kind in LAYOUT.items():
        if kind == "unjudged":
            continue
        pack, name = relative.split("/", 1)
        model_id = conn.execute(
            "SELECT m.id FROM models m JOIN packs p ON p.id = m.pack_id "
            "WHERE p.display_name = ? AND m.relative_path = ?",
            (pack, name),
        ).fetchone()[0]
        library_db.record_check(conn, model_id, (kind, DETAILS.get(kind, "")))
    conn.commit()
    yield config, conn
    conn.close()


def _client(config, conn, role="admin"):
    user = library_db.add_user(conn, "owner", role)
    library_db.set_user_password_hash(conn, user, hash_password("testpass123"))
    conn.commit()
    client = TestClient(create_app(config))
    client.__enter__()
    page = client.get("/login").text
    csrf = page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    client.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": csrf})
    return client


@pytest.fixture
def admin(library):
    client = _client(*library)
    yield client
    client.__exit__(None, None, None)


@pytest.fixture
def viewer(library):
    client = _client(*library, role="viewer")
    yield client
    client.__exit__(None, None, None)


def _pack_id(conn, name):
    return conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]


def _found(conn, **filters) -> set[str]:
    rows, _ = library_db.search_packs(conn, **filters, limit=100)
    return {row["display_name"] for row in rows}


def _flat(text: str) -> str:
    return " ".join(text.split())


# --- the key ---


def test_the_box_reads_corrupted_as_yes_or_no():
    assert parse_search_query("corrupted:yes").corrupted is True
    assert parse_search_query("corrupted:no").corrupted is False
    assert parse_search_query("Corrupted:!yes").corrupted is False  # folded, as hasmodels: is
    assert parse_search_query("corrupted:maybe").unrecognized == ["corrupted:maybe"]
    assert parse_search_query("dragon").corrupted is None


def test_a_pack_is_corrupted_when_one_of_its_models_is(library):
    """A verdict naming a kind marks its pack; a file found sound, or not
    judged at all, marks nothing."""
    _config_, conn = library

    assert _found(conn, corrupted=True) == CORRUPTED
    assert _found(conn, corrupted=False) == ALL - CORRUPTED
    assert _found(conn) == ALL


def test_the_facets_count_under_it(library):
    _config_, conn = library

    facets = library_db.pack_facet_counts(conn, corrupted=True)

    assert facets.categories == [("Cat", 2)]
    assert sum(facets.letters.values()) == 2


def test_the_filter_reads_the_corrupted_rows_through_their_index(library):
    """From the corrupted rows towards their packs, never from a pack to
    its models (schema 59): each reader costs the corrupted rows, not the
    verdicts on every model."""
    _config_, conn = library
    where, params = library_db.search._filter_clauses(conn, corrupted=True)

    plan = " ".join(
        row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN SELECT p.id FROM packs p WHERE {where}", params)
    )

    assert "idx_model_checks_corrupted" in plan
    assert (
        conn.execute("SELECT sql FROM sqlite_master WHERE name = 'idx_model_checks_corrupted'")
        .fetchone()[0]
        .endswith("WHERE kind IS NOT NULL")
    )


def test_the_card_stats_count_each_pack_s_corrupted_models(library):
    _config_, conn = library
    ids = {name: _pack_id(conn, name) for name in ALL}

    stats = library_db.pack_list_stats(conn, list(ids.values()))

    assert {name: stats[pack_id]["corrupted_count"] for name, pack_id in ids.items()} == {
        "Nature Tiles": 2,
        "Sound Pack": 0,
        "Unjudged": 0,
        "Other": 1,
    }


def test_a_pack_s_corrupted_models_in_path_order(library):
    _config_, conn = library

    total, rows = library_db.corrupted_models(conn, _pack_id(conn, "Nature Tiles"))

    assert total == 2
    assert [(row["relative_path"], row["kind"], row["detail"]) for row in rows] == [
        ("A - Mountain Entrance.stl", "damaged", DETAILS["damaged"]),
        ("B - Bridge.stl", "cut_short", DETAILS["cut_short"]),
    ]
    total, rows = library_db.corrupted_models(conn, _pack_id(conn, "Nature Tiles"), limit=1)
    assert (total, len(rows)) == (2, 1)
    assert library_db.corrupted_models(conn, _pack_id(conn, "Sound Pack")) == (0, [])


# --- the Packs view ---


def test_the_corrupted_chip_writes_corrupted_yes_and_takes_it_back(admin):
    page = _flat(admin.get("/packs", params={"q": "in:Cat"}).text)
    chip = re.search(r'<a class="chip" href="([^"]*)"[^>]*>Corrupted</a>', page)
    assert chip and chip.group(1) == "/packs?q=in%3ACat+corrupted%3Ayes"
    # Beside No models.
    assert page.index(">No models</a>") < page.index(">Corrupted</a>")

    on = _flat(admin.get(chip.group(1)).text)
    chip = re.search(r'<a class="chip is-on" href="([^"]*)"[^>]*>Corrupted</a>', on)
    assert chip and chip.group(1) == "/packs?q=in%3ACat"
    assert "Packs (2)" in on
    assert ">Nature Tiles<" in on and ">Other<" in on and ">Sound Pack<" not in on


def test_the_box_s_help_names_the_key(admin):
    assert "<code>hasmodels:yes|no</code> <code>corrupted:yes|no</code>" in _flat(admin.get("/packs").text)


def _badge(html: str, name: str) -> str | None:
    """The corrupted badge drawn for the pack called `name`, by its tooltip."""
    for block in html.split('class="pack-card"' if 'class="pack-card"' in html else "<tr"):
        if f">{name}<" in block:
            found = re.search(r'<span class="badge badge-corrupted" title="([^"]*)">corrupted</span>', block)
            return found.group(1) if found else None
    raise AssertionError(f"{name} is not on the page")


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_card_carries_the_badge_for_everyone(who, request):
    client = request.getfixturevalue(who)
    page = client.get("/packs").text

    assert _badge(page, "Nature Tiles") == "2 of its models are corrupted"
    assert _badge(page, "Other") == "1 of its models is corrupted"
    assert _badge(page, "Sound Pack") is None
    assert _badge(page, "Unjudged") is None


def test_a_list_row_carries_it_too(admin):
    admin.get("/packs", params={"view": "list"})
    page = admin.get("/packs").text

    assert 'class="pack-table"' in page
    assert _badge(page, "Nature Tiles") == "2 of its models are corrupted"
    assert _badge(page, "Sound Pack") is None


# --- the pack page ---


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_the_pack_page_lists_its_corrupted_files(who, request, library):
    client = request.getfixturevalue(who)
    _config_, conn = library
    page = _flat(client.get(f"/packs/{_pack_id(conn, 'Nature Tiles')}").text)

    block = page.split('<div class="corrupted-files">', 1)[1].split("</div>", 1)[0]
    assert "<h3>Corrupted</h3>" in block
    assert "2 of this pack&rsquo;s 3 models are corrupted." in block
    pack_id = _pack_id(conn, "Nature Tiles")
    damaged = conn.execute("SELECT id FROM models WHERE relative_path = 'A - Mountain Entrance.stl'").fetchone()[0]
    assert (
        f'<li class="corrupted-file"><a href="/packs/{pack_id}?folder=#model-{damaged}">A - Mountain Entrance.stl</a> '
        '<span class="corrupted-file-meta">Damaged: 728,748 of its 838,940 triangles are sound.</span></li>'
    ) in block
    assert (
        '">B - Bridge.stl</a> '
        '<span class="corrupted-file-meta">Cut short: holds 169,467 of the 300,442 triangles its header counts.'
        "</span></li>"
    ) in block
    assert "C - Tower.stl" not in block
    # Above the models, and the header's badge beside the others.
    assert page.index('<div class="corrupted-files">') < page.index('<div id="pack-models">')
    header = page.split('<h2 id="pack-name">', 1)[1].split("</p>", 1)[0]
    assert '<span class="badge badge-corrupted" title="2 of its models are corrupted">corrupted</span>' in header


def test_each_corrupted_row_carries_the_badge_with_its_kind(admin, library):
    _config_, conn = library
    page = _flat(admin.get(f"/packs/{_pack_id(conn, 'Nature Tiles')}").text)
    rows = {re.search(r'<td class="path-cell">(.*?)</td>', row).group(1) for row in page.split('<tr id="model-')[1:]}

    assert rows == {
        '<span class="badge badge-corrupted" title="Damaged: 728,748 of its 838,940 triangles are sound.">'
        "corrupted</span> A - Mountain Entrance.stl",
        '<span class="badge badge-corrupted" title="Cut short: holds 169,467 of the 300,442 triangles its header '
        'counts.">corrupted</span> B - Bridge.stl',
        "C - Tower.stl",
    }


def test_a_pack_with_none_has_no_block(admin, library):
    _config_, conn = library
    for name in ("Sound Pack", "Unjudged"):
        page = admin.get(f"/packs/{_pack_id(conn, name)}").text
        assert "corrupted-files" not in page
        assert "badge-corrupted" not in page


def test_the_list_stops_at_a_hundred(admin, library, monkeypatch):
    _config_, conn = library
    from omnichest3d.webui import routes_library

    monkeypatch.setattr(routes_library, "CORRUPTED_LISTED", 1)
    page = _flat(admin.get(f"/packs/{_pack_id(conn, 'Nature Tiles')}").text)

    block = page.split('<div class="corrupted-files">', 1)[1].split("</div>", 1)[0]
    assert block.count('<li class="corrupted-file">') == 1
    assert '<li class="corrupted-file-more">and 1 more</li>' in block


def test_a_listed_file_links_to_its_row_in_its_folder(admin, library):
    _config_, conn = library
    pack_id = _pack_id(conn, "Nature Tiles")
    model_id = conn.execute("SELECT id FROM models WHERE relative_path = 'B - Bridge.stl'").fetchone()[0]
    conn.execute("UPDATE models SET relative_path = 'Add-ons/Mines/B - Bridge.stl' WHERE id = ?", (model_id,))
    conn.commit()

    page = admin.get(f"/packs/{pack_id}").text
    href = re.search(r'<a href="([^"]*)">Add-ons/Mines/B - Bridge.stl</a>', page).group(1).replace("&amp;", "&")

    assert href == f"/packs/{pack_id}?folder=Add-ons%2FMines#model-{model_id}"
    assert f'id="model-{model_id}"' in admin.get(href.split("#")[0]).text


def test_the_one_corrupted_model_reads_in_the_singular(admin, library):
    _config_, conn = library
    page = _flat(admin.get(f"/packs/{_pack_id(conn, 'Other')}").text)

    assert "1 of this pack&rsquo;s 2 models is corrupted." in page
    assert '<span class="corrupted-file-meta">Empty: holds a header and no triangles.</span>' in page


# --- the Libraries page ---


def test_the_import_page_counts_them_and_links_the_list(admin, library):
    _config_, conn = library
    page = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)

    line = re.search(r'3 files in 2 packs are corrupted: <a href="([^"]*)">show them</a>\.', page)
    assert line, "no corrupted line"
    # A row of its own under the checks, after Windows names.
    assert page.index(">Names Windows cannot open</th>") < page.index("import-checks-corrupted") < line.start()
    url = line.group(1).replace("&amp;", "&")
    assert parse_qs(urlsplit(url).query)["q"] == ["library:stl_lib corrupted:yes"]
    # The list it links to is the one it counted.
    listed = _flat(admin.get(url).text)
    assert "Packs (2)" in listed


def test_the_import_page_says_when_none_has_been_found(admin, library):
    """Found, and no more: the models not drawn yet are judged as they
    are, and those drawn before files were checked by Check them."""
    _config_, conn = library
    conn.execute("DELETE FROM model_checks WHERE kind IS NOT NULL")
    conn.commit()

    page = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)

    assert "are corrupted" not in page and "is corrupted" not in page
    assert "No corrupted files found." in page


def test_one_file_in_one_pack_reads_in_the_singular(admin, library):
    _config_, conn = library
    conn.execute(
        "DELETE FROM model_checks WHERE kind IS NOT NULL AND model_id IN "
        "(SELECT m.id FROM models m JOIN packs p ON p.id = m.pack_id WHERE p.display_name = 'Nature Tiles')"
    )
    conn.commit()

    page = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)

    assert "1 file in 1 pack is corrupted: <a href=" in page


def test_corrupted_counts_are_per_library(library):
    _config_, conn = library

    assert library_db.corrupted_counts(conn, STL_LIB) == (3, 2)
    assert library_db.corrupted_counts(conn, 2) == (0, 0)
