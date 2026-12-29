"""The WebUI half of merging several packs into one.

Three routes on purpose - select, preview, apply - because a merge is a
one-way operation on the permanent library and the preview is the only
place that can name the real destination and the real subfolders. The
tests that matter most here are the two refusal shapes: a bad name must
come back as the form with a message, not a 500, and a viewer must not
reach any of it.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


@pytest.fixture
def config(tmp_path) -> Config:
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


def _flat(html: str) -> str:
    """Collapse whitespace, so an assertion about a sentence is not also
    an assertion about where the template happens to wrap it."""
    return " ".join(html.split())


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login_as_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": _extract_csrf(r.text),
        },
        follow_redirects=False,
    )


def _login_as_viewer(client, config):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post(
        "/login",
        data={"display_name": "viewer", "password": "testpass123", "csrf_token": _extract_csrf(r.text)},
        follow_redirects=False,
    )


def _seed(config, name, category=UNSORTED_CATEGORY_NAME):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid x")
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id, dest


def test_the_dock_offers_merging_to_an_admin(client, config):
    _login_as_admin(client)
    _seed(config, "Warden Thing (One Piece)")
    r = client.get("/packs")
    assert 'formaction="/admin/packs/merge"' in r.text
    assert 'class="pack-select"' in r.text


def test_a_viewer_gets_the_dock_but_not_the_merge_button(client, config):
    """The checkboxes are not admin-only: favoriting a selection is a
    viewer-level action like every other mark. Merging packs is not, and
    the button has to go with the permission rather than with the ticks."""
    _login_as_admin(client)
    _seed(config, "Warden Thing (One Piece)")
    _login_as_viewer(client, config)
    r = client.get("/packs")
    assert 'class="pack-select"' in r.text
    assert 'class="dock"' in r.text
    assert "/admin/packs/merge" not in r.text
    assert "/packs/covers/queue" not in r.text


def test_the_form_suggests_the_shared_name_and_the_common_category(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "Warden Michael Jameson Sculpture (One Piece)")
    b, _ = _seed(config, "Michael Jameson Sculpture Medium Cuts (Saturn Size)")
    r = client.get(f"/admin/packs/merge?ids={a}&ids={b}")
    assert r.status_code == 200
    assert 'value="Michael Jameson Sculpture"' in r.text
    assert UNSORTED_CATEGORY_NAME in r.text


def test_the_form_links_back_to_the_list_the_packs_were_ticked_on(client, config):
    """As on a pack page, both links to the list are drawn as the whole
    library and marked for base.html to point at the list this tab last
    showed (tests/browser/test_back_to_list.py)."""
    _login_as_admin(client)
    a, _ = _seed(config, "one")
    b, _ = _seed(config, "two")

    full = _flat(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)
    short = _flat(client.get(f"/admin/packs/merge?ids={a}").text)

    assert '<a href="/packs" data-back-to-list>&laquo; Back to packs</a>' in full
    assert '<a href="/packs" data-back-to-list>packs page</a>' in short
    # The header's title is the one plain /packs left: the whole library.
    assert full.count('href="/packs">') == short.count('href="/packs">') == 1


def test_the_form_is_admin_only(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "one")
    b, _ = _seed(config, "two")
    _login_as_viewer(client, config)
    assert client.get(f"/admin/packs/merge?ids={a}&ids={b}").status_code == 403
    assert client.post("/admin/packs/merge/preview", data={"csrf_token": "x"}).status_code == 403
    assert client.post("/admin/packs/merge", data={"csrf_token": "x"}).status_code == 403


def test_the_preview_names_the_destination_and_every_subfolder(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)

    r = client.post(
        "/admin/packs/merge/preview",
        data={
            "csrf_token": csrf,
            "ids": [a, b],
            "folder_name": "Whole Thing",
            "category": UNSORTED_CATEGORY_NAME,
        },
    )

    assert r.status_code == 200
    assert str(Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME / "Whole Thing") in r.text
    assert "One Piece/" in r.text and "Images/" in r.text
    assert "cannot be undone" in r.text


def test_a_refused_name_comes_back_as_the_form_with_the_reason(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)

    r = client.post(
        "/admin/packs/merge/preview",
        data={"csrf_token": csrf, "ids": [a, b], "folder_name": "_img_", "category": UNSORTED_CATEGORY_NAME},
    )

    assert r.status_code == 200
    assert "reserves" in r.text
    # Still the form, with the selection intact, so the admin can fix it.
    assert f'name="ids" value="{a}"' in r.text


def test_a_typed_category_beats_the_dropdown(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)

    r = client.post(
        "/admin/packs/merge/preview",
        data={
            "csrf_token": csrf,
            "ids": [a, b],
            "folder_name": "Whole Thing",
            "category": UNSORTED_CATEGORY_NAME,
            "new_category": "Sculptures",
        },
    )

    assert str(Path(config.stl_out_path) / "Sculptures" / "Whole Thing") in r.text


def test_applying_it_merges_and_lands_on_the_new_pack(client, config):
    _login_as_admin(client)
    a, folder_a = _seed(config, "One Piece")
    b, folder_b = _seed(config, "Images")
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)

    r = client.post(
        "/admin/packs/merge",
        data={
            "csrf_token": csrf,
            "ids": [a, b],
            "folder_name": "Whole Thing",
            "category": UNSORTED_CATEGORY_NAME,
        },
        follow_redirects=False,
    )

    assert r.status_code == 303
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, a) is None
    assert library_db.get_pack(conn, b) is None
    # The redirect also spends the selection, because the packs it named
    # have just stopped existing.
    assert r.headers["location"].endswith("?selection=clear")
    merged_id = int(r.headers["location"].rsplit("/", 1)[1].split("?")[0])
    merged = library_db.get_pack(conn, merged_id)
    conn.close()
    assert merged["display_name"] == "Whole Thing"
    assert not folder_a.exists() and not folder_b.exists()
    assert (Path(merged["stl_out_path"]) / "One Piece" / "model.stl").is_file()


def test_the_tags_it_carries_across_are_the_merging_admin_s(client, config):
    """Whoever tagged the packs, the merged pack's tags were attached by
    the admin who merged them."""
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")
    conn = library_db.connect(config.config_path)
    admin_id = conn.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()[0]
    viewer_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_tag_to_packs(conn, [a, b], "Pirates", user_id=viewer_id)
    conn.close()
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)

    r = client.post(
        "/admin/packs/merge",
        data={"csrf_token": csrf, "ids": [a, b], "folder_name": "Whole Thing", "category": UNSORTED_CATEGORY_NAME},
        follow_redirects=False,
    )

    merged_id = int(r.headers["location"].rsplit("/", 1)[1].split("?")[0])
    conn = library_db.connect(config.config_path)
    try:
        authors = [row[0] for row in conn.execute("SELECT created_by FROM pack_tags WHERE pack_id = ?", (merged_id,))]
        assert authors == [admin_id]
    finally:
        conn.close()


def test_applying_it_needs_the_csrf_token(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")

    r = client.post(
        "/admin/packs/merge",
        data={"csrf_token": "wrong", "ids": [a, b], "folder_name": "Whole Thing", "category": UNSORTED_CATEGORY_NAME},
    )

    assert r.status_code == 403
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, a) is not None
    conn.close()


def test_the_form_says_when_the_selection_names_packs_that_have_gone(client, config):
    """Reported: after a merge the dock still said "2 selected", and
    clicking Merge offered to merge 0 packs. The count is fixed by the
    redirect above; this is the other half - a selection held in the
    browser can outlive its packs for other reasons too (a delete), and
    a page that just says zero leaves the reader to work out why."""
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")

    r = client.get(f"/admin/packs/merge?ids={a}&ids=999998&ids=999999")

    assert "2 of the packs you selected are no longer in the library" in _flat(r.text)
    assert "Press <strong>Clear</strong> in the action" in _flat(r.text)


def test_the_form_says_nothing_of_the_sort_when_every_pack_is_there(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")

    r = client.get(f"/admin/packs/merge?ids={a}&ids={b}")

    assert "no longer in the library" not in r.text


# --- the library lock ---


def test_a_merge_is_refused_while_the_library_is_being_walked(client, config):
    """A merge moves folders and deletes the ones it emptied, so it must
    not run under a reconcile walk. Refused as the form with a message,
    the same shape as every other merge refusal - not a 500, and not a
    page the operator has to navigate back from."""
    _login_as_admin(client)
    a, folder_a = _seed(config, "One Piece")
    b, folder_b = _seed(config, "Images")
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)
    client.app.state.library_lock.take("reconcile")

    r = client.post(
        "/admin/packs/merge",
        data={"csrf_token": csrf, "ids": [a, b], "folder_name": "Whole Thing",
              "category": UNSORTED_CATEGORY_NAME},
        follow_redirects=False,
    )

    assert r.status_code == 200
    assert "reconcile" in _flat(r.text)
    assert "nothing was changed" in _flat(r.text).lower()
    # Nothing moved, and both rows are still there.
    assert folder_a.is_dir() and folder_b.is_dir()
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, a) is not None
    assert library_db.get_pack(conn, b) is not None
    conn.close()


def test_a_merge_holds_the_library_and_gives_it_back(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    b, _ = _seed(config, "Images")
    csrf = _extract_csrf(client.get(f"/admin/packs/merge?ids={a}&ids={b}").text)

    r = client.post(
        "/admin/packs/merge",
        data={"csrf_token": csrf, "ids": [a, b], "folder_name": "Whole Thing",
              "category": UNSORTED_CATEGORY_NAME},
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert client.app.state.library_lock.holder is None


def test_a_category_change_is_refused_while_the_library_is_being_walked(client, config):
    _login_as_admin(client)
    a, folder_a = _seed(config, "One Piece")
    csrf = _extract_csrf(client.get(f"/admin/packs/category?ids={a}").text)
    client.app.state.library_lock.take("a run")

    r = client.post(
        "/admin/packs/category",
        data={"csrf_token": csrf, "ids": [a], "category": "Terrain"},
        follow_redirects=False,
    )

    assert r.status_code == 200
    assert "a run" in _flat(r.text)
    assert folder_a.is_dir()
    assert not (Path(config.stl_out_path) / "Terrain").exists()


def test_a_category_windows_could_not_open_is_refused_and_no_folder_is_made(client, config):
    """A pack's category changed to markup makes no folder of that name
    under the library: the page says why, and nothing moves."""
    _login_as_admin(client)
    a, folder_a = _seed(config, "One Piece")
    csrf = _extract_csrf(client.get(f"/admin/packs/category?ids={a}").text)

    r = client.post(
        "/admin/packs/category",
        data={"csrf_token": csrf, "ids": [a], "category": "Warhammer 40k: Orks"},
        follow_redirects=False,
    )

    assert r.status_code == 200
    assert "A Windows computer could not open it" in _flat(r.text)
    assert folder_a.is_dir()
    assert sorted(p.name for p in Path(config.stl_out_path).iterdir()) == [folder_a.parent.name]


def test_a_category_change_holds_the_library_and_gives_it_back(client, config):
    _login_as_admin(client)
    a, _ = _seed(config, "One Piece")
    csrf = _extract_csrf(client.get(f"/admin/packs/category?ids={a}").text)

    r = client.post(
        "/admin/packs/category",
        data={"csrf_token": csrf, "ids": [a], "category": "Terrain"},
        follow_redirects=False,
    )

    assert r.status_code == 303
    assert (Path(config.stl_out_path) / "Terrain" / "One Piece").is_dir()
    assert client.app.state.library_lock.holder is None
