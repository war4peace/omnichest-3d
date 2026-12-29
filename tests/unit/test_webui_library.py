import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME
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
def client(config):
    with TestClient(create_app(config)) as c:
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


def _seed_pack_with_thumbnail(config, tmp_path):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "cool pack"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-1",
        display_name="cool pack",
        kind="single_archive",
        sources=["/stl_dl/cool.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]

    library_db.record_thumbnail(conn, model_id, b"\x89PNG\r\n\x1a\nfake-png-bytes")
    conn.close()
    return pack_id, model_id


def test_packs_page_shows_pack_and_thumbnail_img(client, config, tmp_path):
    _login(client)
    _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get("/packs")

    assert r.status_code == 200
    assert "cool pack" in r.text
    assert re.search(r'<img src="/thumbnails/\d+"', _unversioned(r.text))
    assert "/marks/favorite/pack/" in r.text


def test_packs_page_empty_when_no_packs(client):
    _login(client)

    r = client.get("/packs")

    assert r.status_code == 200
    assert "No packs match" in r.text


def test_thumbnail_served_with_session(client, config, tmp_path):
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/thumbnails/{model_id}")

    assert r.status_code == 200
    assert r.content.startswith(b"\x89PNG")


def test_thumbnail_requires_session(client, config, tmp_path):
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    client.cookies.delete("omnichest_session")

    r = client.get(f"/thumbnails/{model_id}", follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == f"/login?next=%2Fthumbnails%2F{model_id}"


def test_thumbnail_404_for_unknown_model(client):
    _login(client)

    r = client.get("/thumbnails/999999")

    assert r.status_code == 404


def test_pack_detail_shows_metadata_and_models(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")

    assert r.status_code == 200
    assert "cool pack" in r.text
    assert "model.stl" in r.text
    assert f"/packs/{pack_id}/preview/{model_id}" in r.text
    assert f"/marks/favorite/pack/{pack_id}" in r.text
    assert f"/marks/wishlist/pack/{pack_id}" in r.text
    assert f"/marks/favorite/model/{model_id}" in r.text
    assert f"/marks/wishlist/model/{model_id}" in r.text


def test_a_model_row_carries_the_full_size_image_for_the_hover_preview(client, config, tmp_path):
    """The cards in the list have the hover preview, and so does the pack
    page.

    It needs no script of its own - base.html's handler is delegated over
    the whole document, so any element carrying data-preview joins in.
    The URL is deliberately the same one the row already links to: the
    hover shows exactly what clicking would open, at 40 px vs 1024."""
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")

    assert f'data-preview="/packs/{pack_id}/preview/{model_id}"' in _unversioned(r.text)


def test_a_model_with_no_thumbnail_offers_no_hover_preview(client, config, tmp_path):
    """A .lys is never rendered (execution/thumbnailing.py has no
    renderer for it), so there is no large image to float and the row
    shows a placeholder instead. Offering a panel that opens onto a 404
    is worse than offering nothing."""
    _login(client)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "mixed pack"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid stub")
    (dest / "sliced.lys").write_bytes(b"not a mesh")
    record = UnitRecord(
        unit_id="unit-mixed",
        display_name="mixed pack",
        kind="single_archive",
        sources=["/stl_dl/mixed.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {Path(m["relative_path"]).suffix: m["id"] for m in library_db.list_models(conn, pack_id)}
    library_db.record_thumbnail(conn, models[".stl"], b"\x89PNG\r\n\x1a\nfake-png-bytes")
    conn.close()

    r = client.get(f"/packs/{pack_id}")

    assert "sliced.lys" in r.text                                  # the row is there
    assert r.text.count("data-preview=") == 1                      # for the .stl alone
    assert f'data-preview="/packs/{pack_id}/preview/{models[".stl"]}"' in _unversioned(r.text)


# --- searching inside a pack ---


def _seed_infantry_pack(config, tmp_path):
    """Shaped after the pack the request named: "NZ Cold Bay Infantry
    1.0", whose poses are folders - Prone, Stooped, Upright - so the
    answer to "upright M60" is split across a folder and a file name."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "NZ Cold Bay Infantry 1.0"
    for relative in (
        "Prone/Gunner M60.stl",
        "Stooped/Rifleman.stl",
        "Upright/M60 Gunner.stl",
        "Upright/Rifleman.stl",
    ):
        path = dest / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-infantry",
        display_name="NZ Cold Bay Infantry 1.0",
        kind="single_archive",
        sources=["/stl_dl/infantry.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id


def _model_paths(html: str) -> list[str]:
    return re.findall(r'<td class="path-cell">([^<]+)</td>', html)


def test_searching_a_pack_narrows_its_model_list(client, config, tmp_path):
    """A pack page can filter its own files: a pack can hold thousands."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"q": "upright"})

    assert _model_paths(r.text) == ["Upright/M60 Gunner.stl", "Upright/Rifleman.stl"]


def test_two_terms_are_anded_across_the_folder_and_the_file_name(client, config, tmp_path):
    """The request's own example. `upright m60` is one term from the
    folder and one from the file name, which only works because the
    match is against the whole relative path."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"q": "upright m60"})

    assert _model_paths(r.text) == ["Upright/M60 Gunner.stl"]


def test_a_quoted_phrase_is_one_term(client, config, tmp_path):
    """Same tokenizer as the library's box, so a phrase behaves the same
    in both. Unquoted, the two words are ANDed and `Prone/Gunner M60`
    matches too; quoted, only the file that reads that way does."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    loose = client.get(f"/packs/{pack_id}", params={"q": "m60 gunner"})
    phrase = client.get(f"/packs/{pack_id}", params={"q": '"m60 gunner"'})

    assert _model_paths(loose.text) == ["Prone/Gunner M60.stl", "Upright/M60 Gunner.stl"]
    assert _model_paths(phrase.text) == ["Upright/M60 Gunner.stl"]


def test_the_pack_search_is_case_insensitive_and_takes_wildcards(client, config, tmp_path):
    """Both inherited rather than invented: LIKE folds ASCII case, and
    the terms go through the same glob_to_like the library box uses - so
    `*` widens here exactly as it does there."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    assert len(_model_paths(client.get(f"/packs/{pack_id}", params={"q": "UPRIGHT"}).text)) == 2
    assert _model_paths(client.get(f"/packs/{pack_id}", params={"q": "m*gunner"}).text) == [
        "Upright/M60 Gunner.stl"
    ]


def test_a_percent_in_a_file_name_is_matched_literally(client, config, tmp_path):
    """glob_to_like escapes %, _ and \\ before translating the globs, and
    the query says ESCAPE - without either, a file really named `100%`
    would make every search containing one match everything."""
    _login(client)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "scaled"
    dest.mkdir(parents=True)
    (dest / "100% scale.stl").write_bytes(b"solid stub")
    (dest / "100 scale.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-scaled",
        display_name="scaled",
        kind="single_archive",
        sources=["/stl_dl/scaled.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()

    r = client.get(f"/packs/{pack_id}", params={"q": "100%"})

    assert "100% scale.stl" in r.text
    assert ">100 scale.stl<" not in r.text


def test_the_count_says_how_many_of_how_many(client, config, tmp_path):
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    assert "<h3>Models (4)</h3>" in client.get(f"/packs/{pack_id}").text
    assert "<h3>Models (2 of 4)</h3>" in client.get(f"/packs/{pack_id}", params={"q": "upright"}).text


def test_the_total_and_the_folder_list_describe_the_pack_not_the_filter(client, config, tmp_path):
    """They come from their own query for exactly this reason. Reading
    them off the rendered rows was right until the rows could be
    filtered - then searching one pose would empty the Folders block and
    leave a count that only counted itself."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"q": "upright"})

    assert "of 4" in r.text
    for folder in ("Prone", "Stooped", "Upright"):
        assert f"download-folder?folder={folder}" in r.text
        assert f"folder={folder}" in r.text  # and each one scopes the rows to itself


def test_nothing_matching_says_so_and_leaves_the_query_in_the_box(client, config, tmp_path):
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"q": "bazooka"})

    assert "No models in this pack match" in r.text
    assert 'value="bazooka"' in r.text
    assert "<h3>Models (0 of 4)</h3>" in r.text


def test_an_hx_search_returns_the_count_with_the_rows(client, config, tmp_path):
    """The swap target has to hold everything whose state changes. The
    count is computed under the filter, so returning the table alone
    would leave a number describing a set that is no longer on screen.
    The box itself stays outside - swapping it would fight the cursor
    typing in it."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"q": "upright"}, headers={"HX-Request": "true"})

    assert "<html" not in r.text
    assert "<h3>Models (2 of 4)</h3>" in r.text
    assert _model_paths(r.text) == ["Upright/M60 Gunner.stl", "Upright/Rifleman.stl"]
    # The box itself is outside the swap; the hidden q the printed-status
    # form carries is not the box.
    assert 'type="search"' not in r.text


def test_saving_a_printed_status_comes_back_to_the_same_search(client, config, tmp_path):
    """With JavaScript off a save is a full-page POST, so the search has
    to travel with it. Without that, marking one of six matching files
    printed inside a 2,049-model pack lands you back in all 2,049."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}", params={"q": "upright m60"})
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)

    r = client.post(
        f"/packs/{pack_id}/models/{model_id}/printed-status",
        data={"status": "successful", "q": "upright m60",
              "csrf_token": _extract_csrf(page.text)},
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert r.headers["location"] == f"/packs/{pack_id}?q=upright+m60"
    assert "successful" in client.get(r.headers["location"]).text


def test_saving_a_printed_status_with_no_search_goes_to_the_plain_pack_page(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")

    r = client.post(
        f"/packs/{pack_id}/models/{model_id}/printed-status",
        data={"status": "failed", "csrf_token": _extract_csrf(page.text)},
        follow_redirects=False,
    )

    assert r.headers["location"] == f"/packs/{pack_id}"


def test_pack_detail_404_for_unknown_pack(client):
    _login(client)

    r = client.get("/packs/999999")

    assert r.status_code == 404


def test_full_size_preview_served_when_present(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    img_dir = tmp_path / "stl_out" / "cool pack" / "_img_"
    img_dir.mkdir(parents=True)
    (img_dir / "model.png").write_bytes(b"\x89PNG\r\n\x1a\nfull-size-bytes")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 200
    assert r.content == b"\x89PNG\r\n\x1a\nfull-size-bytes"


def test_full_size_preview_404_when_file_missing(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 404


def test_full_size_preview_404_for_mismatched_pack_and_model(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/packs/999999/preview/{model_id}")
    assert r.status_code == 404

    r2 = client.get(f"/packs/{pack_id}/preview/999999")
    assert r2.status_code == 404


def _seed_pack(config, tmp_path, name, unit_id, model_names, thumbnail_for=()):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    for model_name in model_names:
        (dest / model_name).write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=unit_id,
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    by_path = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    for model_name in thumbnail_for:
        library_db.record_thumbnail(conn, by_path[model_name], b"\x89PNG\r\n\x1a\nfake")
    conn.close()
    return pack_id


def test_packs_page_reports_each_packs_own_counts(client, config, tmp_path):
    # Two packs of different sizes on one page: the counts come from a
    # single aggregate now, so a bug that mixed up which row belongs to
    # which pack would show here and nowhere else.
    _login(client)
    _seed_pack(config, tmp_path, "big pack", "unit-1", ["a.stl", "b.stl", "c.stl"], ["a.stl"])
    _seed_pack(config, tmp_path, "small pack", "unit-2", ["only.stl"])

    r = client.get("/packs")

    assert r.status_code == 200
    assert "3 models" in r.text
    assert "1 model\n" in r.text and "model(s)" not in r.text
    # The thumbnail count is not something a card needs.
    assert "thumbnailed" not in r.text


def test_the_pack_list_never_enumerates_a_packs_models(client, config, tmp_path, monkeypatch):
    """The invariant, asserted directly.

    Rendering the list used to call `list_models` once per pack - a
    `SELECT *` over every model of every pack on the page, purely to
    count them - so its cost grew with the CONTENTS of the packs rather
    than with the page size. Making that call fail is a sharper guard
    than pinning a query count, which would break on any unrelated
    query change.
    """
    _login(client)
    _seed_pack(config, tmp_path, "cool pack", "unit-1", ["a.stl", "b.stl"], ["a.stl"])

    def refuse(*args, **kwargs):
        raise AssertionError("the pack list enumerated a pack's models")

    monkeypatch.setattr("omnichest3d.webui.routes_library.library_db.list_models", refuse)

    r = client.get("/packs")

    assert r.status_code == 200
    assert "2 models" in r.text


# --- fav:no / wish:no through the route ---
#
# library_db has its own tests for what the four filter states MEAN. What
# these two cover is the place the bug actually lived: list_packs used to
# flatten parse_search_query's tri-state into a binary, so False and None
# arrived at search_packs indistinguishable. That flattening is invisible
# from below.


def test_fav_no_excludes_a_pack_the_searcher_favorited(client, config, tmp_path):
    _login(client)
    faved_id = _seed_pack(config, tmp_path, "faved pack", "unit-1", ["a.stl"])
    _seed_pack(config, tmp_path, "plain pack", "unit-2", ["b.stl"])
    csrf = _extract_csrf(client.get("/packs").text)
    client.post(f"/marks/favorite/pack/{faved_id}", data={"csrf_token": csrf}, follow_redirects=False)

    yes = client.get("/packs", params={"q": "fav:yes"})
    no = client.get("/packs", params={"q": "fav:no"})

    assert "faved pack" in yes.text and "plain pack" not in yes.text
    assert "plain pack" in no.text and "faved pack" not in no.text


def test_wish_no_excludes_a_wishlisted_pack(client, config, tmp_path):
    _login(client)
    wished_id = _seed_pack(config, tmp_path, "wished pack", "unit-1", ["a.stl"])
    _seed_pack(config, tmp_path, "plain pack", "unit-2", ["b.stl"])
    csrf = _extract_csrf(client.get("/packs").text)
    client.post(f"/marks/wishlist/pack/{wished_id}", data={"csrf_token": csrf}, follow_redirects=False)

    no = client.get("/packs", params={"q": "wish:no"})

    assert "plain pack" in no.text
    assert "wished pack" not in no.text


# Caching. Both endpoints are keyed on a MODEL, which is the whole
# reason a freshness window is safe on them: a model's thumbnail is
# written INSERT OR IGNORE and never mutates on the normal path.
# Deliberately NOT `immutable` - a whole-library re-render is a real
# operation and does not change the URL, so the validator has to stay
# meaningful.


def _thumbnail_etag(config, model_id):
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute(
            "SELECT generated_at FROM thumbnails WHERE model_id = ?", (model_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def test_a_thumbnail_is_served_with_a_cache_lifetime_and_a_validator(client, config, tmp_path):
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/thumbnails/{model_id}")

    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, max-age=604800"
    assert r.headers["etag"] == f'"{_thumbnail_etag(config, model_id)}"'


def test_a_client_that_already_has_the_thumbnail_is_told_so(client, config, tmp_path):
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    etag = client.get(f"/thumbnails/{model_id}").headers["etag"]

    r = client.get(f"/thumbnails/{model_id}", headers={"If-None-Match": etag})

    assert r.status_code == 304
    assert r.content == b""
    # A 304 has to repeat the caching headers, or the browser's copy
    # expires again in seven days' time instead of being renewed.
    assert r.headers["cache-control"] == "private, max-age=604800"
    assert r.headers["etag"] == etag


def test_a_revalidated_thumbnail_never_reads_the_blob(client, config, tmp_path, monkeypatch):
    """The half that makes this a saving rather than a header. Every
    pack-list page is 24 of these, each one a BLOB out of SQLite."""
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    etag = client.get(f"/thumbnails/{model_id}").headers["etag"]

    def boom(*args, **kwargs):
        raise AssertionError("a 304 read the thumbnail BLOB")

    monkeypatch.setattr(library_db, "get_thumbnail_data", boom)

    assert client.get(f"/thumbnails/{model_id}", headers={"If-None-Match": etag}).status_code == 304


def test_a_stale_validator_gets_the_bytes(client, config, tmp_path):
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/thumbnails/{model_id}", headers={"If-None-Match": '"2020-01-01T00:00:00+00:00"'})

    assert r.status_code == 200
    assert r.content.startswith(b"\x89PNG")


def test_a_re_rendered_thumbnail_invalidates_the_validator_the_client_holds(client, config, tmp_path):
    """The test that would have caught `immutable`. A re-render replaces
    the bytes behind an unchanged URL (it really happened), so the ETag
    is the only thing that can tell the client."""
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    old_etag = client.get(f"/thumbnails/{model_id}").headers["etag"]

    conn = library_db.connect(config.config_path)
    with conn:
        conn.execute(
            "UPDATE images.thumbnails SET thumbnail_data = ?, generated_at = ? WHERE model_id = ?",
            (b"\x89PNG\r\n\x1a\nre-rendered", "2026-09-01T00:00:00+00:00", model_id),
        )
    conn.close()

    r = client.get(f"/thumbnails/{model_id}", headers={"If-None-Match": old_etag})

    assert r.status_code == 200
    assert r.content == b"\x89PNG\r\n\x1a\nre-rendered"
    assert r.headers["etag"] != old_etag


def test_a_missing_thumbnail_is_not_cached(client, config, tmp_path):
    """A model with no thumbnail yet is an ordinary sight on the pack
    detail page - execution/thumbnailing.py cannot render step/stp/obj
    at all, and a backfill fills the rest in later. A 404 held for a week
    would hide that backfill's whole result."""
    _login(client)

    r = client.get("/thumbnails/999999")

    assert r.status_code == 404
    assert "cache-control" not in r.headers


def test_if_none_match_is_parsed_rather_than_string_compared(client, config, tmp_path):
    """Browsers send a list, and may weaken a validator with `W/`."""
    _login(client)
    _, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    etag = client.get(f"/thumbnails/{model_id}").headers["etag"]

    listed = client.get(f"/thumbnails/{model_id}", headers={"If-None-Match": f'"other", {etag}'})
    weakened = client.get(f"/thumbnails/{model_id}", headers={"If-None-Match": f"W/{etag}"})

    assert listed.status_code == 304
    assert weakened.status_code == 304


def _seed_preview(config, tmp_path):
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    img_dir = tmp_path / "stl_out" / "cool pack" / "_img_"
    img_dir.mkdir(parents=True)
    (img_dir / "model.png").write_bytes(b"\x89PNG\r\n\x1a\nfull-size-bytes")
    return pack_id, model_id


def test_a_full_size_preview_is_served_with_a_cache_lifetime_and_a_validator(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_preview(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, max-age=604800"
    assert r.headers["etag"]  # Starlette's own, from the file stat


def test_a_client_that_already_has_the_preview_is_told_so(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_preview(config, tmp_path)
    etag = client.get(f"/packs/{pack_id}/preview/{model_id}").headers["etag"]

    r = client.get(f"/packs/{pack_id}/preview/{model_id}", headers={"If-None-Match": etag})

    assert r.status_code == 304
    assert r.content == b""
    assert r.headers["cache-control"] == "private, max-age=604800"


def test_a_missing_preview_is_not_cached(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 404
    assert "cache-control" not in r.headers


# --- pack covers (architecture.md, "Pack covers") ---


def _seed_pack_with_cover(config, tmp_path, *, rendered=True):
    """A pack that holds its own image, recorded the way reconcile
    records it and rendered the way the cover backfill renders it."""
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    pack_dir = tmp_path / "stl_out" / "cool pack"
    (pack_dir / "cool pack.jpg").write_bytes(b"\xff\xd8\xff-original-jpeg-bytes")
    conn = library_db.connect(config.config_path)
    library_db.set_pack_cover(conn, pack_id, "cool pack.jpg", "named", "sha1-of-the-file")
    if rendered:
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xff-rendered-cover")
    conn.close()
    return pack_id, model_id


def test_the_pack_card_prefers_the_packs_own_image(client, config, tmp_path):
    """The whole point of a cover: borrowing a model's thumbnail was
    always a placeholder."""
    _login(client)
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)

    r = client.get("/packs")

    assert f'<img src="/packs/{pack_id}/cover"' in _unversioned(r.text)
    assert "/thumbnails/" not in r.text


def test_the_pack_card_falls_back_to_a_model_until_the_cover_is_rendered(client, config, tmp_path):
    """A detected-but-unrendered cover must not produce a broken image -
    detection is reconcile's job and rendering is a separate pass, so
    the gap between them is a normal state, not an error."""
    _login(client)
    _seed_pack_with_cover(config, tmp_path, rendered=False)

    r = client.get("/packs")

    assert re.search(r'<img src="/thumbnails/\d+"', _unversioned(r.text))


def test_cover_is_served_and_revalidates(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover")

    assert r.status_code == 200
    assert r.content.startswith(b"\xff\xd8\xff")
    assert r.headers["content-type"] == "image/jpeg"
    # Mutable, so a validator and a window - never `immutable`. A cover
    # can be re-detected or replaced behind this exact URL.
    assert "immutable" not in r.headers["cache-control"]
    assert r.headers["etag"]

    again = client.get(f"/packs/{pack_id}/cover", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""


def test_a_pack_with_no_cover_404s_without_caching_the_404(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack_with_thumbnail(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover")

    assert r.status_code == 404
    assert "cache-control" not in r.headers


def test_the_full_size_cover_is_the_original_file(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover/full")

    assert r.status_code == 200
    assert r.content == b"\xff\xd8\xff-original-jpeg-bytes"
    assert "immutable" not in r.headers["cache-control"]


def test_the_full_size_cover_refuses_a_path_outside_the_pack(client, config, tmp_path):
    """relative_path comes out of the database, so it is joined under
    ensure_within before anything opens it."""
    _login(client)
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(b"not yours")
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE pack_covers SET relative_path = ? WHERE pack_id = ?", ("../../secret.jpg", pack_id))
    conn.commit()
    conn.close()

    r = client.get(f"/packs/{pack_id}/cover/full")

    assert r.status_code == 404


def test_the_pack_detail_page_shows_the_cover(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")

    assert f"/packs/{pack_id}/cover/full" in r.text


def test_a_cover_needs_a_session(client, config, tmp_path):
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover", follow_redirects=False)

    assert r.status_code == 303


# --- a cover that came from a video (architecture.md, "Pack covers") ---


def _seed_pack_with_video_cover(config, tmp_path, *, video_name="cool pack.mp4"):
    """A pack whose cover row names a poster and the video behind it,
    the way a run records one."""
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    pack_dir = tmp_path / "stl_out" / "cool pack"
    (pack_dir / video_name).write_bytes(b"\x00\x00\x00 ftypisom-not-really-a-video")
    (pack_dir / "_img_").mkdir(exist_ok=True)
    (pack_dir / "_img_" / "cool pack.poster.jpg").write_bytes(b"\xff\xd8\xff-the-poster")
    conn = library_db.connect(config.config_path)
    library_db.set_pack_cover(
        conn, pack_id, "_img_/cool pack.poster.jpg", "video", "sha1-of-the-video", video_path=video_name
    )
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"\xff\xd8\xff-rendered-cover")
    conn.close()
    return pack_id, model_id


def test_a_video_cover_offers_the_card_a_video_as_well_as_an_image(client, config, tmp_path):
    """Both attributes: the hover panel reads data-preview-video when it
    is there and data-preview otherwise, and the card's own <img> is
    still the rendered poster either way."""
    _login(client)
    pack_id, _ = _seed_pack_with_video_cover(config, tmp_path)

    r = client.get("/packs")

    page = _unversioned(r.text)
    assert f'data-preview="/packs/{pack_id}/cover/full"' in page
    assert f'data-preview-video="/packs/{pack_id}/cover/video"' in page
    assert f'<img src="/packs/{pack_id}/cover"' in page


def test_a_format_no_browser_plays_gets_a_poster_and_no_video(client, config, tmp_path):
    """An .avi still becomes a cover - ffmpeg decodes a poster from it -
    but never a <video>. There is no control to grey out: the panel
    shows the still exactly as it would for an image cover."""
    _login(client)
    _seed_pack_with_video_cover(config, tmp_path, video_name="cool pack.avi")

    r = client.get("/packs")

    # The attribute form, not the bare string: base.html's inline panel
    # script names it too, and matching that would pass no matter what
    # the card rendered.
    assert 'data-preview-video="' not in r.text
    assert 'data-preview="' in r.text


def test_the_hidden_attribute_actually_hides(client):
    """The hover panel shows its image OR its video by setting `.hidden`
    on the other one, and for two days it showed both.

    Reported: hover an image pack, then a video pack, and the first
    pack's cover sat stacked on top of the second pack's clip; hover a
    third and the panel showed the third's cover over a still of the
    second. Nothing was wrong with the script - `[hidden]` is a
    UA-stylesheet `display: none`, and `.hover-preview img { display:
    block }` is an author rule, so the author rule won and every `.hidden
    = true` in that function was a no-op.

    Asserted against the stylesheet rather than the rendered page,
    because that is where the bug was and a TestClient cannot cascade
    CSS. `!important` is the whole assertion: without it the rule sits at
    the same specificity as the component rules it has to outrank, and
    the guarantee goes back to depending on source order.
    """
    css = (
        Path(__file__).resolve().parents[2] / "omnichest3d" / "webui" / "static" / "style.css"
    ).read_text()

    assert re.search(r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important", css)


def test_an_image_cover_never_offers_a_video(client, config, tmp_path):
    _login(client)
    _seed_pack_with_cover(config, tmp_path)

    r = client.get("/packs")

    assert 'data-preview-video="' not in r.text


def test_the_cover_video_is_served_and_revalidates(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack_with_video_cover(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover/video")

    assert r.status_code == 200
    assert r.content == b"\x00\x00\x00 ftypisom-not-really-a-video"
    # Range support is what lets the panel start playing before the
    # whole file has arrived, and FileResponse advertises it.
    assert r.headers["accept-ranges"] == "bytes"
    assert "immutable" not in r.headers["cache-control"]

    again = client.get(f"/packs/{pack_id}/cover/video", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


def test_an_image_cover_has_no_video_to_serve(client, config, tmp_path):
    _login(client)
    pack_id, _ = _seed_pack_with_cover(config, tmp_path)

    assert client.get(f"/packs/{pack_id}/cover/video").status_code == 404


def test_the_cover_video_refuses_a_path_outside_the_pack(client, config, tmp_path):
    """Same rule as /cover/full: video_path comes out of the database
    and is joined onto another path out of the database, so it goes
    through ensure_within before anything opens it."""
    _login(client)
    pack_id, _ = _seed_pack_with_video_cover(config, tmp_path)
    (tmp_path / "secret.mp4").write_bytes(b"not yours")
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE pack_covers SET video_path = ? WHERE pack_id = ?", ("../../secret.mp4", pack_id))
    conn.commit()
    conn.close()

    assert client.get(f"/packs/{pack_id}/cover/video").status_code == 404


def test_a_cover_video_needs_a_session(client, config, tmp_path):
    pack_id, _ = _seed_pack_with_video_cover(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover/video", follow_redirects=False)

    assert r.status_code in (302, 303, 307)


def test_the_hover_panel_plays_muted_and_offers_no_controls(client, config, tmp_path):
    """Both are decided, and both are load-bearing rather than
    stylistic.

    No controls: the real sidecars run 8-15 seconds and loop, so a scrub
    bar is furniture over a clip that ends before you reach it.

    Muted follows FROM that and cannot be dropped: no browser autoplays
    audio without a user gesture, and with no controls there is no
    gesture to make - an unmuted <video> would simply refuse to start.
    """
    _login(client)
    _seed_pack_with_video_cover(config, tmp_path)

    r = client.get("/packs")

    assert "panelVideo.muted = true" in r.text
    # The element is built in script, so the only way it could ever get
    # a scrub bar is this assignment. Matching the bare word "controls"
    # would match the comment that explains why there is none.
    assert "panelVideo.controls" not in r.text


# --- The pack page arrives a chunk at a time ---


def _seed_big_pack(config, tmp_path, *, per_folder=90, folders=("Alpha", "Beta", "Gamma")):
    """A pack shaped like the real ones the item is about: models in
    folders, and more of them than one chunk holds."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "big pack"
    for folder in folders:
        (dest / folder).mkdir(parents=True, exist_ok=True)
        for i in range(per_folder):
            (dest / folder / f"m{i:03}.stl").write_bytes(b"solid stub")
    (dest / "loose.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-big",
        display_name="big pack",
        kind="single_archive",
        sources=["/stl_dl/big.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(
        conn, "run-1", record, scan_pack(Path(record.destination_path))
    )
    conn.close()
    return pack_id


def _walk_chunks(client, url):
    """Every path the reader would see by scrolling to the end, in the
    order they arrive - which is what has to hold no duplicate and no
    gap."""
    seen = []
    while url:
        r = client.get(url, headers={"HX-Request": "true"})
        assert r.status_code == 200
        seen += _model_paths(r.text)
        match = re.search(r'hx-get="([^"]*chunk=1[^"]*)"', r.text)
        url = match.group(1).replace("&amp;", "&") if match else None
    return seen


def test_a_big_pack_arrives_one_chunk_at_a_time(client, config, tmp_path):
    """The largest pack in the reference library holds 39,937 models and
    rendered whole came to 76 MB - a browser tab that stops responding
    rather than a page that is slow."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")

    assert len(_model_paths(r.text)) == 200
    assert "<h3>Models (271)</h3>" in r.text  # the count still describes the whole pack
    assert 'hx-trigger="revealed"' in r.text  # and the sentinel offers the rest


def test_scrolling_reaches_the_end_without_a_duplicate_or_a_gap(client, config, tmp_path):
    """The paged order has to be total, or chunks silently repeat and
    drop rows across their boundaries - the same rule the pack list's
    id tiebreak exists for."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    seen = _walk_chunks(client, f"/packs/{pack_id}")

    assert len(seen) == 271
    assert len(set(seen)) == 271
    assert seen == sorted(seen)


def test_a_chunk_is_rows_and_a_sentinel_and_nothing_else(client, config, tmp_path):
    """It is swapped into a <tbody>, so anything else in it would land
    inside the table."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"page": 2, "chunk": 1})

    assert "<html" not in r.text
    assert "<table" not in r.text
    assert "<h3>" not in r.text
    assert r.text.lstrip().startswith("<tr")


def test_the_sentinel_is_also_the_no_js_pager(client, config, tmp_path):
    """One element, both behaviours - the same progressive-enhancement
    rule the pack grid's sentinel follows."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")
    href = re.search(r'class="scroll-more" href="([^"]+)"', r.text).group(1).replace("&amp;", "&")

    assert "chunk" not in href
    page_two = client.get(href)
    assert "<html" in page_two.text  # a whole page, not a fragment
    assert _model_paths(page_two.text) == _model_paths(
        client.get(f"/packs/{pack_id}", params={"page": 2, "chunk": 1}).text
    )


def test_a_search_is_carried_into_the_next_chunk(client, config, tmp_path):
    """A sentinel that forgot the filter would append the unfiltered
    remainder underneath the filtered rows."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    seen = _walk_chunks(client, f"/packs/{pack_id}?q=Beta")

    assert len(seen) == 90
    assert all(path.startswith("Beta/") for path in seen)


# --- Folders are navigation ---


def test_the_folder_block_shows_one_level_at_a_time_with_counts(client, config, tmp_path):
    """3,679 folders in the biggest real pack, so a flat list of every
    folder is a second wall in front of the first one."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")

    for folder in ("Alpha", "Beta", "Gamma"):
        assert f'>{folder}</a>' in r.text
        assert f"folder={folder}" in r.text
    assert '<span class="folder-count">90</span>' in r.text


def test_a_folder_scopes_the_rows_to_its_whole_subtree(client, config, tmp_path):
    """Clicking a folder shows what is under it, not the handful of
    files that happen to sit directly in it - which is what makes it
    navigation rather than a filter."""
    _login(client)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "nested"
    for relative in ("Chaos/a.stl", "Chaos/Deep/b.stl", "Chaos/Deep/Deeper/c.stl", "Tau/d.stl"):
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id="unit-nested", display_name="nested", kind="single_archive",
        sources=["/stl_dl/n.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(
        conn, "run-1", record, scan_pack(Path(record.destination_path))
    )
    conn.close()

    r = client.get(f"/packs/{pack_id}", params={"folder": "Chaos"})

    assert _model_paths(r.text) == ["Chaos/Deep/Deeper/c.stl", "Chaos/Deep/b.stl", "Chaos/a.stl"]
    assert "<h3>Models (3 of 4)</h3>" in r.text
    # And its own child is offered, with everything beneath it counted.
    assert 'folder=Chaos%2FDeep' in r.text
    assert '<span class="folder-count">2</span>' in r.text


def test_the_crumbs_lead_back_out_of_a_folder(client, config, tmp_path):
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"folder": "Alpha"})

    assert "All folders" in r.text
    assert '<span class="crumb-current">Alpha</span>' in r.text
    # The way back is the plain pack URL, not a second "everything" view.
    assert f'href="/packs/{pack_id}"' in r.text


def test_a_folder_can_still_be_downloaded_whole(client, config, tmp_path):
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}", params={"folder": "Alpha"})

    assert f"/packs/{pack_id}/download-folder?folder=Alpha" in r.text


# --- A row carries its controls only while edited ---


def test_a_resting_row_has_no_controls_in_it(client, config, tmp_path):
    """~80,000 <select> tags on the biggest real pack, two per row. This
    is the assertion that they are gone."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}")

    assert "<select" not in r.text
    assert r.text.count('class="row-edit"') == 200


def test_opening_one_row_renders_its_controls(client, config, tmp_path):
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/edit", headers={"HX-Request": "true"})

    assert r.text.lstrip().startswith("<tr")
    assert r.text.count("<select") == 3  # technology, status, printer
    assert 'name="print_technology"' in r.text


def test_the_edit_link_is_a_real_link_with_javascript_off(client, config, tmp_path):
    """It carries `edit=` to the pack page, which renders that one row
    open - so the controls are reachable without htmx."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)

    r = client.get(f"/packs/{pack_id}", params={"edit": model_id})

    assert "<html" in r.text
    assert r.text.count("<select") == 3  # exactly one row's worth
    assert f'<tr id="model-{model_id}" class="is-editing"' in r.text


def test_each_control_answers_with_itself(client, config, tmp_path):
    """The standing rule: saving one field must never re-render the ones
    beside it, so each control is its own swap unit - a wrapper with an
    id of its own, which is what `hx-target` names."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)
    row = client.get(f"/packs/{pack_id}/models/{model_id}/edit", headers={"HX-Request": "true"})

    assert row.text.count('hx-target="closest .model-field"') == 3
    for action in ("print-technology", "printed-status", "printer"):
        assert f'id="model-{model_id}-{action}"' in row.text
    assert f'id="printed-cell-{model_id}"' in row.text
    assert f'id="tech-cell-{model_id}"' in row.text
    # No Save button with JavaScript on - the control posts on change.
    assert 'hx-trigger="change"' in row.text
    assert row.text.count("<noscript>") == 3


@pytest.mark.parametrize(
    "action, data",
    [
        ("print-technology", {"print_technology": "fdm"}),
        ("printed-status", {"status": "successful"}),
        ("printer", {"printer_id": ""}),
    ],
)
def test_a_save_answers_with_one_control_not_the_whole_row(
    client, config, tmp_path, action, data
):
    """The form targets the control's own wrapper, and the POST must not
    answer with the entire <tr>: htmx would swap a row's worth of cells
    in where one control was, and every change to the technology picker
    would grow another copy of every column beside it.

    The answer carries no <tr> and no <td> at all - it is one control,
    the same element the row drew, so the next change saves exactly like
    the first one did.
    """
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)

    saved = client.post(
        f"/packs/{pack_id}/models/{model_id}/{action}",
        data={**data, "csrf_token": _extract_csrf(page.text)},
        headers={"HX-Request": "true"},
    )

    assert saved.status_code == 200
    assert "<tr" not in saved.text
    assert "<td" not in saved.text
    assert saved.text.count("<select") == 1
    # The same wrapper, targeting itself, so change number two is change
    # number one all over again.
    assert f'id="model-{model_id}-{action}"' in saved.text
    assert saved.text.count('hx-target="closest .model-field"') == 1


def test_a_second_change_answers_the_same_way_as_the_first(client, config, tmp_path):
    """The multiplying columns took one change to appear and grew with
    every one after it, so the regression is only really pinned by
    saving twice and comparing."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)
    csrf = _extract_csrf(page.text)
    url = f"/packs/{pack_id}/models/{model_id}/print-technology"

    first = client.post(
        url, data={"print_technology": "fdm", "csrf_token": csrf}, headers={"HX-Request": "true"}
    )
    second = client.post(
        url, data={"print_technology": "resin", "csrf_token": csrf}, headers={"HX-Request": "true"}
    )

    assert first.text.count("<select") == second.text.count("<select") == 1
    # Re-read, not echoed back: the answer shows what was stored.
    assert '<option value="fdm" selected>fdm</option>' in first.text
    assert '<option value="resin" selected>resin</option>' in second.text


def test_setting_a_models_print_technology_from_its_row(client, config, tmp_path):
    """Deferred until the pack page was reworked, and this is that rework
    (architecture.md, "Print technology, printed status, marks")."""
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)

    r = client.post(
        f"/packs/{pack_id}/models/{model_id}/print-technology",
        data={"print_technology": "resin", "csrf_token": _extract_csrf(page.text)},
        follow_redirects=False,
    )

    assert r.status_code == 303
    conn = library_db.connect(config.config_path)
    assert library_db.get_model(conn, int(model_id))["print_technology"] == "resin"
    conn.close()
    assert "badge-resin" in client.get(f"/packs/{pack_id}").text


def test_an_unset_print_technology_is_a_real_answer(client, config, tmp_path):
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = int(re.search(r'id="model-(\d+)"', page.text).group(1))
    conn = library_db.connect(config.config_path)
    library_db.set_model_print_technology(conn, model_id, "resin")
    conn.close()

    client.post(
        f"/packs/{pack_id}/models/{model_id}/print-technology",
        data={"print_technology": "", "csrf_token": _extract_csrf(page.text)},
        follow_redirects=False,
    )

    conn = library_db.connect(config.config_path)
    assert library_db.get_model(conn, model_id)["print_technology"] is None
    conn.close()


def test_a_nonsense_print_technology_is_refused(client, config, tmp_path):
    _login(client)
    pack_id = _seed_infantry_pack(config, tmp_path)
    page = client.get(f"/packs/{pack_id}")
    model_id = re.search(r'id="model-(\d+)"', page.text).group(1)

    r = client.post(
        f"/packs/{pack_id}/models/{model_id}/print-technology",
        data={"print_technology": "sintered", "csrf_token": _extract_csrf(page.text)},
    )

    assert r.status_code == 400


def test_a_search_made_inside_a_folder_stays_in_that_folder(client, config, tmp_path):
    """Both halves: the box carries the folder, and the result is still
    scoped to it."""
    _login(client)
    pack_id = _seed_big_pack(config, tmp_path)

    page = client.get(f"/packs/{pack_id}", params={"folder": "Beta"})
    assert '<input type="hidden" name="folder" value="Beta">' in page.text

    r = client.get(f"/packs/{pack_id}", params={"folder": "Beta", "q": "m01"})
    assert all(path.startswith("Beta/") for path in _model_paths(r.text))
    assert "of 271" in r.text  # still measured against the whole pack


# --- What the routes say the bytes are ---


def test_a_thumbnail_is_served_as_what_it_actually_is(client, config, tmp_path):
    """Sniffed, not asserted: the conversion of already-stored PNGs runs
    in resumable chunks, so a half-converted table is a real state and a
    hard-coded content type would mislabel half of it."""
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    conn = library_db.connect(config.config_path)
    conn.execute(
        "UPDATE images.thumbnails SET thumbnail_data = ? WHERE model_id = ?",
        (b"RIFF\x00\x00\x00\x00WEBPfake", model_id),
    )
    conn.commit()
    conn.close()

    assert client.get(f"/thumbnails/{model_id}").headers["content-type"] == "image/webp"
    assert pack_id


def test_a_thumbnail_still_stored_as_png_is_served_as_png(client, config, tmp_path):
    _login(client)
    _pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)

    # _seed_pack_with_thumbnail stores PNG bytes, as a pre-conversion row
    # would still hold.
    assert client.get(f"/thumbnails/{model_id}").headers["content-type"] == "image/png"


def test_a_jpeg_preview_is_found_and_labelled(client, config, tmp_path):
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    img_dir = tmp_path / "stl_out" / "cool pack" / IMG_FOLDER_NAME
    img_dir.mkdir(parents=True)
    (img_dir / "model.jpg").write_bytes(b"\xff\xd8\xfffake-jpeg")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"


def test_a_preview_written_before_the_format_changed_is_still_served(client, config, tmp_path):
    """The PNGs already on the share stay exactly where they are - 5 GB
    on one library is not worth a conversion pass - so the reader tries
    both suffixes."""
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    img_dir = tmp_path / "stl_out" / "cool pack" / IMG_FOLDER_NAME
    img_dir.mkdir(parents=True)
    (img_dir / "model.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"


def test_the_jpeg_wins_when_a_model_has_both(client, config, tmp_path):
    """A model re-rendered after the change has a .jpg beside its old
    .png, and the newer one is what the page should show."""
    _login(client)
    pack_id, model_id = _seed_pack_with_thumbnail(config, tmp_path)
    img_dir = tmp_path / "stl_out" / "cool pack" / IMG_FOLDER_NAME
    img_dir.mkdir(parents=True)
    (img_dir / "model.png").write_bytes(b"\x89PNG\r\n\x1a\nold")
    (img_dir / "model.jpg").write_bytes(b"\xff\xd8\xffnew")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == b"\xff\xd8\xffnew"


# --- the pack's category, on its own page --------------


def _make_pack(config, tmp_path, name, unit_id, category="_UNSORTED"):
    """stl_out/<category>/<pack>, the shape the library actually has -
    which is what gives the pack a category at all."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=unit_id, display_name=name, kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest),
        outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(dest)))
    conn.close()
    return pack_id


def _become_viewer(client, config, name="kid"):
    from omnichest3d.webui.auth import hash_password

    conn = library_db.connect(config.config_path)
    if library_db.get_user_by_display_name(conn, name) is None:
        user_id = library_db.add_user(conn, name, role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    csrf = _extract_csrf(client.get("/login").text)
    client.post("/login", data={"display_name": name, "password": "viewerpass123",
                                "csrf_token": csrf}, follow_redirects=False)



def test_the_pack_page_says_which_category_it_is_in(client, config, tmp_path):
    """The page "has zero references to its category, and no way to
    change its category directly from its pack page"."""
    pack_id = _make_pack(config, tmp_path, "SV3D - Yola Bust", "unit-1", category="Star Wars")
    _login(client)

    page = client.get(f"/packs/{pack_id}")

    assert "Star Wars" in page.text
    assert "in%3A%22Star%20Wars%22" in page.text or "in%3A%22Star+Wars%22" in page.text


def test_back_to_packs_is_the_whole_library_until_the_browser_knows_better(client, config, tmp_path):
    """"Back to packs" returns to the category the user was just in.
    Which list that was only the browser knows, so the page draws the
    whole library - right with JavaScript off - and marks the link for
    base.html to point at the list this tab last showed
    (tests/browser/test_back_to_list.py)."""
    pack_id = _make_pack(config, tmp_path, "Tealights Dispenser", "unit-1", category="Household")
    _login(client)

    flat = " ".join(client.get(f"/packs/{pack_id}").text.split())

    assert '<a href="/packs" data-back-to-list>&laquo; Back to packs</a>' in flat
    assert "a[data-back-to-list]" in flat


def test_the_pack_page_offers_the_change_only_to_an_admin(client, config, tmp_path):
    """A recategorization moves a folder, so it is admin-only wherever
    it is reached from - and it enters the same flow the action panel
    uses, with a selection of one."""
    pack_id = _make_pack(config, tmp_path, "SV3D - Yola Bust", "unit-1", category="Star Wars")
    _login(client)

    admin_page = client.get(f"/packs/{pack_id}")
    assert f"/admin/packs/category?ids={pack_id}" in admin_page.text

    _become_viewer(client, config)
    viewer_page = client.get(f"/packs/{pack_id}")
    assert "Star Wars" in viewer_page.text
    assert "/admin/packs/category" not in viewer_page.text


def test_the_change_link_lands_on_the_form_with_this_pack_and_a_way_back(client, config, tmp_path):
    pack_id = _make_pack(config, tmp_path, "SV3D - Yola Bust", "unit-1", category="Star Wars")
    _login(client)

    form = client.get(f"/admin/packs/category?ids={pack_id}&back=/packs/{pack_id}")

    assert form.status_code == 200
    assert "SV3D - Yola Bust" in form.text
    assert f"/packs/{pack_id}" in form.text


def test_a_pack_with_no_category_says_so_rather_than_showing_nothing(client, config, tmp_path):
    """`packs.category` is nullable - the backfill leaves it NULL for a
    row it cannot derive one for."""
    pack_id = _make_pack(config, tmp_path, "filed nowhere", "unit-1")
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE packs SET category = NULL WHERE id = ?", (pack_id,))
    conn.commit()
    conn.close()
    _login(client)

    page = client.get(f"/packs/{pack_id}")

    assert "not in a category folder" in page.text
