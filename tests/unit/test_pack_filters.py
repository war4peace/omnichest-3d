"""Filters on the pack list:

- **Preview**, a dropdown after Library and Category, and `preview:yes|no`
  in the box: whether the pack's card shows a picture. Some packs can
  never have one: they hold no picture, and no file that a picture can be
  drawn from.
- **No models**, a chip, and `hasmodels:yes|no`: a pack holding no model
  file at all (e.g. Models/Animals/PNG), which an admin can delete, or
  merge with the pack whose pictures it holds.

And two that a library's statistics open: `tagged:` and `type:none`.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_search import _config, _login
from omnichest3d import library_db
from omnichest3d.library_db import Term
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.search_query import parse_search_query

#: name -> (files in the pack, cover: None / "detected" / "rendered",
#: whether its first model has a thumbnail)
PACKS = {
    "Covered": ({"a.stl": b"x", "cover.jpg": b"j"}, "rendered", False),
    "Fallback": ({"a.stl": b"x", "cover.jpg": b"j"}, "detected", True),
    "Waiting": ({"a.stl": b"x", "cover.jpg": b"j"}, "detected", False),
    "Rendered": ({"a.stl": b"x", "b.stl": b"y"}, None, True),
    "Bare": ({"a.stl": b"x"}, None, False),
    "Pictures": ({"one.png": b"p", "two.png": b"q"}, None, False),
    "Poster": ({"poster.jpg": b"j"}, "rendered", False),
}
WITH_PREVIEW = {"Covered", "Fallback", "Rendered", "Poster"}
NO_MODELS = {"Pictures", "Poster"}


def _make(config, tmp_path, n: int, name: str, files: dict[str, bytes], cover, thumbnail) -> None:
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    try:
        dest = tmp_path / "stl_out" / "Animals" / name
        dest.mkdir(parents=True)
        for file_name, data in files.items():
            (dest / file_name).write_bytes(data)
        record = UnitRecord(
            unit_id=f"unit-{n}",
            display_name=name,
            kind="single_archive",
            sources=["/stl_dl/x.zip"],
            destination_path=str(dest),
            outcome="extracted",
            marketing_strings_db_version=1,
        )
        pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(dest)))
        image = next((f for f in files if not f.endswith(".stl")), None)
        if cover is not None:
            conn.execute(
                "INSERT OR REPLACE INTO pack_covers (pack_id, relative_path, source, source_sha1, generated_at) "
                "VALUES (?, ?, 'named', 'sha', ?)",
                (pack_id, image, "2026-10-09T00:00:00+00:00" if cover == "rendered" else None),
            )
            if cover == "rendered":
                # A rendered cover has its bytes beside it, made at the
                # moment its row says; without them, or made at another,
                # the next open marks it unrendered again.
                conn.execute(
                    "INSERT OR REPLACE INTO images.pack_cover_images (pack_id, thumbnail_data, generated_at) "
                    "VALUES (?, ?, ?)",
                    (pack_id, b"RIFF", "2026-10-09T00:00:00+00:00"),
                )
        else:
            conn.execute("DELETE FROM pack_covers WHERE pack_id = ?", (pack_id,))
        if thumbnail:
            model = conn.execute(
                "SELECT id FROM models WHERE pack_id = ? ORDER BY relative_path LIMIT 1", (pack_id,)
            ).fetchone()
            conn.execute(
                "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, ?)",
                (model["id"], b"RIFF", "2026-10-09T00:00:00+00:00"),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def config(tmp_path):
    config = _config(tmp_path)
    for n, (name, (files, cover, thumbnail)) in enumerate(PACKS.items()):
        _make(config, tmp_path, n, name, files, cover, thumbnail)
    return config


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _login(c)
        yield c


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _found(config, **filters) -> set[str]:
    conn = _conn(config)
    try:
        rows, _ = library_db.search_packs(conn, **filters, limit=100)
        return {row["display_name"] for row in rows}
    finally:
        conn.close()


def _names(html: str) -> set[str]:
    return {name for name in PACKS if f">{name}<" in html}


def _flat(text: str) -> str:
    return " ".join(text.split())


# --- the keys ---


def test_the_box_reads_preview_and_models_as_yes_or_no():
    assert parse_search_query("preview:yes").preview is True
    assert parse_search_query("preview:no").preview is False
    assert parse_search_query("preview:!yes").preview is False  # folded, as fav: is
    assert parse_search_query("hasmodels:no").has_models is False
    assert parse_search_query("hasmodels:!no").has_models is True
    assert parse_search_query("HasModels:yes").has_models is True
    # Named hasmodels:, since models: is one letter off model:, so
    # models: is no key at all.
    assert parse_search_query("models:no").unrecognized == ["models:no"]
    assert parse_search_query("preview:maybe").unrecognized == ["preview:maybe"]
    # `model:` is the file-name search, and stays one.
    assert parse_search_query("model:no").has_models is None
    assert [term.text for term in parse_search_query("model:no").model_terms] == ["no"]


# --- preview: ---


def test_preview_is_what_the_card_draws(config):
    """The filter and the card answer by the same rule: a rendered cover,
    or else a model with a thumbnail. A cover found but not rendered yet
    is no picture, and a thumbnail stands in for it."""
    conn = _conn(config)
    try:
        ids = {row["display_name"]: row["id"] for row in library_db.list_packs(conn)}
        stats = library_db.pack_list_stats(conn, list(ids.values()))
    finally:
        conn.close()
    drawn = {name for name, pack_id in ids.items() if stats[pack_id]["has_cover"] or stats[pack_id]["thumb_model_id"]}

    assert drawn == WITH_PREVIEW
    assert _found(config, preview=True) == WITH_PREVIEW
    assert _found(config, preview=False) == set(PACKS) - WITH_PREVIEW


def test_models_no_is_the_packs_without_a_model_file(config):
    assert _found(config, has_models=False) == NO_MODELS
    assert _found(config, has_models=True) == set(PACKS) - NO_MODELS
    # A pack of pictures with a cover has a preview and no models.
    assert _found(config, has_models=False, preview=False) == {"Pictures"}


def test_the_box_filters_the_page(client):
    assert _names(client.get("/packs", params={"q": "preview:no"}).text) == set(PACKS) - WITH_PREVIEW
    assert _names(client.get("/packs", params={"q": "hasmodels:no"}).text) == NO_MODELS
    assert "Packs (2)" in client.get("/packs", params={"q": "hasmodels:no"}).text


# --- the dropdown ---


def _preview_options(html: str) -> list[tuple[str, bool]]:
    body = _flat(html).split('id="preview-select"')[1].split("</select>")[0]
    found = re.findall(r"<option value=\"[^\"]*\"( selected)?>([^<]*)</option>", body)
    return [(label, bool(selected)) for selected, label in found]


def test_the_preview_dropdown_comes_after_category(client):
    page = _flat(client.get("/packs").text)

    assert page.index('id="category-select"') < page.index('id="preview-select"')
    assert '<label for="preview-select">Preview</label>' in page
    assert _preview_options(page) == [("With or without", True), ("With a preview", False), ("No preview", False)]
    assert "<code>preview:yes|no</code> <code>hasmodels:yes|no</code>" in page


def test_choosing_no_preview_writes_the_box_and_redirects(client):
    r = client.get("/packs", params={"q": "in:Animals", "preview": "no"}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/packs?q=in%3AAnimals+preview%3Ano"
    followed = client.get(r.headers["location"]).text
    assert _preview_options(followed)[2] == ("No preview", True)
    assert _names(followed) == set(PACKS) - WITH_PREVIEW


def test_with_or_without_clears_the_filter(client):
    r = client.get("/packs", params={"q": "preview:yes dragon", "preview": ""}, follow_redirects=False)

    assert r.headers["location"] == "/packs?q=dragon"


def test_a_typed_preview_selects_its_choice(client):
    assert _preview_options(client.get("/packs", params={"q": "preview:yes"}).text)[1] == ("With a preview", True)


# --- the chip ---


def test_the_no_models_chip_writes_hasmodels_no_and_takes_it_back(client):
    page = _flat(client.get("/packs", params={"q": "in:Animals"}).text)
    chip = re.search(r'<a class="chip" href="([^"]*)"[^>]*>No models</a>', page)
    assert chip and chip.group(1) == "/packs?q=in%3AAnimals+hasmodels%3Ano"

    on = _flat(client.get(chip.group(1).replace("&amp;", "&")).text)
    chip = re.search(r'<a class="chip is-on" href="([^"]*)"[^>]*>No models</a>', on)
    assert chip and chip.group(1) == "/packs?q=in%3AAnimals"
    assert _names(on) == NO_MODELS


# --- tagged: and type:none ---


def test_the_box_reads_tagged_as_yes_or_no_and_none_as_a_technology():
    assert parse_search_query("tagged:yes").tagged is True
    assert parse_search_query("Tagged:no").tagged is False
    assert parse_search_query("tagged:!yes").tagged is False
    assert parse_search_query("tagged:canon").unrecognized == ["tagged:canon"]
    # `tag:` is the tag's name, and stays one.
    assert [term.text for term in parse_search_query("tag:no").tag_terms] == ["no"]
    assert parse_search_query("type:None").technologies == [Term("none")]
    assert parse_search_query("type:!none").technologies == [Term("none", negated=True)]


def test_tagged_is_whether_the_pack_shows_this_reader_a_tag(config):
    conn = _conn(config)
    try:
        ids = {row["display_name"]: row["id"] for row in library_db.list_packs(conn)}
        owner = library_db.add_user(conn, "owner", role="admin")
        kid = library_db.add_user(conn, "kid", role="viewer")
        library_db.add_tag_to_packs(conn, [ids["Covered"], ids["Bare"]], "canon", user_id=owner)
        library_db.add_tag_to_packs(conn, [ids["Bare"]], "to print", user_id=owner)
        canon = conn.execute("SELECT id FROM tags WHERE name = 'canon'").fetchone()[0]
        library_db.hide_tag_for_user(conn, kid, [ids["Covered"], ids["Bare"]], canon)
    finally:
        conn.close()

    assert _found(config, tagged=True, user_id=owner) == {"Covered", "Bare"}
    assert _found(config, tagged=False, user_id=owner) == set(PACKS) - {"Covered", "Bare"}
    # With its only tag hidden a pack has none, as its page has it; one of
    # two leaves the other.
    assert _found(config, tagged=True, user_id=kid) == {"Bare"}
    assert "Covered" in _found(config, tagged=False, user_id=kid)
    assert _found(config, tagged=True) == {"Covered", "Bare"}


def test_type_none_is_the_packs_no_technology_is_set_on_nor_on_a_model_of(config):
    conn = _conn(config)
    try:
        conn.execute("UPDATE packs SET print_technology = 'resin' WHERE display_name = 'Covered'")
        conn.execute(
            "UPDATE models SET print_technology = 'fdm' WHERE relative_path = 'b.stl' "
            "AND pack_id = (SELECT id FROM packs WHERE display_name = 'Rendered')"
        )
        conn.commit()
    finally:
        conn.close()

    assert _found(config, technologies=[Term("none")]) == set(PACKS) - {"Covered", "Rendered"}
    # And the two make up the library, as every filter and its ! do.
    assert _found(config, technologies=[Term("none", negated=True)]) == {"Covered", "Rendered"}


def test_the_page_takes_both_and_its_help_names_them(client):
    page = _flat(client.get("/packs", params={"q": "tagged:no type:none"}).text)

    assert _names(page) == set(PACKS)
    assert "<code>type:resin|fdm|both|none</code>" in page and "<code>tagged:yes|no</code>" in page
    # No chip is lit: none of them is what was asked.
    assert "chip is-on" not in page.split('class="filter-chips"')[1].split('class="list-controls"')[0]


# --- a name that starts with ! ---


def test_choosing_a_category_that_starts_with_a_bang_finds_its_packs(config, client, tmp_path):
    """It was written `in:!New`, which is every pack outside it."""
    conn = _conn(config)
    try:
        conn.execute("UPDATE packs SET category = '!New' WHERE display_name = 'Bare'")
        conn.commit()
    finally:
        conn.close()

    r = client.get("/packs", params={"q": "", "category": "!New"}, follow_redirects=False)

    assert r.headers["location"] == "/packs?q=in%3A%21%21New"
    page = client.get(r.headers["location"]).text
    assert _names(page) == {"Bare"}
    assert re.search(r'<option value="!New"\s+selected>', page)
