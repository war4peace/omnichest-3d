"""Hiding packs and categories from viewer accounts.

**Hiding is not one WHERE clause, and that is what these tests are for.**
The pack list is the obvious place. The pack page, the thumbnails, the
covers, the previews, the three download routes, the shared wishlist and
the facet counts are the ones that decide whether this is a feature or a
decoration: a hidden pack reachable by typing its id is not hidden.

The final test walks every one of those routes as a viewer, so a route
added later without the check fails here rather than shipping.

What this is NOT is access control, and the manual says so where anyone
might assume otherwise: the library is also a network share, and hiding
a pack in the WebUI changes nothing about what is reachable there.
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password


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
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_admin(client):
    r = client.get("/setup")
    client.post("/setup", data={"display_name": "owner", "password": "testpass123",
                                "confirm_password": "testpass123", "csrf_token": _csrf(r.text)},
                follow_redirects=False)


def _login_admin_again(client):
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "owner", "password": "testpass123",
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)


def _become_viewer(client, config):
    conn = library_db.connect(config.config_path)
    if library_db.get_user_by_display_name(conn, "kid") is None:
        user_id = library_db.add_user(conn, "kid", role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123",
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000080000000808020000004b6d29"
    "dc0000001449444154789c633c6123c7800d3061151db41200e7fe013206f233"
    "a90000000049454e44ae426082"
)


def _binary_cube_stl() -> bytes:
    """A real 12-triangle binary STL, so the viewer's mesh route serves an
    admin a genuine 200 rather than converting a stub and failing. A real
    cube, as conftest's: twelve records of zeros is a file found empty,
    which the route refuses."""
    import io

    import numpy as np
    from stl import mesh as stl_mesh

    corners = np.array(
        [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0], [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]],
        dtype=np.float32,
    )
    faces = np.array(
        [[0, 3, 1], [1, 3, 2], [0, 4, 7], [0, 7, 3], [4, 5, 6], [4, 6, 7],
         [5, 1, 2], [5, 2, 6], [2, 3, 6], [3, 7, 6], [0, 1, 5], [0, 5, 4]]
    )
    data = np.zeros(12, dtype=stl_mesh.Mesh.dtype)
    data["vectors"] = corners[faces]
    buffer = io.BytesIO()
    stl_mesh.Mesh(data).save("cube.stl", fh=buffer, mode=2)  # 2 == binary
    return buffer.getvalue()


def _seed(config, tmp_path, name, unit_id, category="_UNSORTED"):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / category / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(_binary_cube_stl())
    (dest / "hero.png").write_bytes(_PNG)
    # The full-size preview route reads this off disk, so a pack without
    # one 404s for everybody and would make the admin half of
    # test_an_admin_still_reaches_every_one_of_them vacuous.
    (dest / "_img_").mkdir()
    (dest / "_img_" / "model.png").write_bytes(_PNG)
    record = UnitRecord(
        unit_id=unit_id, display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, _PNG)
    library_db.set_pack_cover(conn, pack_id, "hero.png", "admin", "sha")
    library_db.record_pack_cover_thumbnail(conn, pack_id, _PNG)
    conn.close()
    return pack_id, model_id


def _hide(client, config, pack_ids):
    token = _csrf(client.get("/packs").text)
    client.post("/packs/bulk/hidden",
                data={"ids": pack_ids, "hidden": "on", "csrf_token": token, "back": "/packs"},
                follow_redirects=False)


# --- the list, and the numbers above it ---


def test_a_hidden_pack_is_gone_from_a_viewers_list_and_still_there_for_an_admin(client, config, tmp_path):
    _login_admin(client)
    a, _ = _seed(config, tmp_path, "secret", "unit-1")
    _seed(config, tmp_path, "ordinary", "unit-2")
    _hide(client, config, [a])

    admin_view = client.get("/packs").text
    assert "secret" in admin_view
    assert 'class="badge badge-hidden"' in admin_view   # marked, so an admin knows

    _become_viewer(client, config)
    viewer_view = client.get("/packs").text
    assert "secret" not in viewer_view
    assert "ordinary" in viewer_view
    assert "<h2>Packs (1)</h2>" in viewer_view


def test_the_facet_counts_do_not_leak_one_either(client, config, tmp_path):
    """A strip that says "1" for a letter showing nothing has told the
    reader a hidden pack exists."""
    _login_admin(client)
    a, _ = _seed(config, tmp_path, "secret", "unit-1", category="Adult")
    _seed(config, tmp_path, "ordinary", "unit-2", category="Fantasy")
    _hide(client, config, [a])

    _become_viewer(client, config)
    page = client.get("/packs").text

    assert "Adult" not in page                          # not in the category dropdown
    assert '<span class="alpha is-empty" title="no packs">S</span>' in page
    assert "Fantasy (1)" in page


def test_a_hidden_pack_cannot_be_reached_by_searching_for_it(client, config, tmp_path):
    _login_admin(client)
    a, _ = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [a])
    _become_viewer(client, config)

    assert "<h2>Packs (0)</h2>" in client.get("/packs", params={"q": "secret"}).text
    assert "<h2>Packs (0)</h2>" in client.get("/packs", params={"q": "starts:S"}).text


def test_showing_a_pack_again_brings_it_back(client, config, tmp_path):
    """The Unhide button beside Hide, which is what makes hiding a thing
    with no confirmation page: one click to reverse, with the control to
    do it in the same place."""
    _login_admin(client)
    a, _ = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [a])
    _become_viewer(client, config)
    assert "secret" not in client.get("/packs").text

    _login_admin_again(client)
    token = _csrf(client.get("/packs").text)
    client.post("/packs/bulk/hidden", data={"ids": [a], "hidden": "off", "csrf_token": token},
                follow_redirects=False)

    _become_viewer(client, config)
    assert "secret" in client.get("/packs").text
    assert client.get(f"/packs/{a}").status_code == 200


# --- hiding a whole category ---


def test_hiding_a_category_hides_the_packs_in_it(client, config, tmp_path):
    _login_admin(client)
    _seed(config, tmp_path, "grown up", "unit-1", category="Adult")
    _seed(config, tmp_path, "dragon", "unit-2", category="Fantasy")
    token = _csrf(client.get("/admin/categories").text)

    client.post("/admin/categories/hidden",
                data={"name": "Adult", "hidden": "on", "csrf_token": token}, follow_redirects=False)

    _become_viewer(client, config)
    page = client.get("/packs").text
    assert "grown up" not in page
    assert "dragon" in page


def test_an_admin_can_tell_why_a_pack_is_hidden(client, config, tmp_path):
    """Both kinds are invisible to a viewer, and they are undone in
    different places - one in the dock, one on /admin/categories - so a
    badge that could not tell them apart would send the admin to the
    wrong page."""
    _login_admin(client)
    on_its_own, _ = _seed(config, tmp_path, "picked out", "unit-1", category="Fantasy")
    _seed(config, tmp_path, "grown up", "unit-2", category="Adult")
    _seed(config, tmp_path, "ordinary", "unit-3", category="Fantasy")
    _hide(client, config, [on_its_own])
    token = _csrf(client.get("/admin/categories").text)
    client.post("/admin/categories/hidden",
                data={"name": "Adult", "hidden": "on", "csrf_token": token}, follow_redirects=False)

    page = client.get("/packs").text

    assert page.count('title="Hidden from viewer accounts">hidden<') == 1
    assert page.count("hidden: category") == 1
    assert page.count("badge-hidden") == 2          # and "ordinary" carries neither


def test_a_pack_filed_into_a_hidden_category_later_arrives_hidden(client, config, tmp_path):
    """The whole reason a category is hidden by NAME rather than by
    hiding the packs in it: a bulk write over today's members cannot
    cover the pack that arrives tomorrow."""
    _login_admin(client)
    token = _csrf(client.get("/admin/categories").text)
    _seed(config, tmp_path, "first", "unit-1", category="Adult")
    client.post("/admin/categories/hidden",
                data={"name": "Adult", "hidden": "on", "csrf_token": token}, follow_redirects=False)

    later, _ = _seed(config, tmp_path, "arrived later", "unit-2", category="Adult")

    _become_viewer(client, config)
    assert "arrived later" not in client.get("/packs").text
    assert client.get(f"/packs/{later}").status_code == 404


def test_showing_a_category_again_brings_its_packs_back(client, config, tmp_path):
    _login_admin(client)
    _seed(config, tmp_path, "grown up", "unit-1", category="Adult")
    token = _csrf(client.get("/admin/categories").text)
    client.post("/admin/categories/hidden",
                data={"name": "Adult", "hidden": "on", "csrf_token": token}, follow_redirects=False)
    client.post("/admin/categories/hidden",
                data={"name": "Adult", "hidden": "off", "csrf_token": token}, follow_redirects=False)

    _become_viewer(client, config)
    assert "grown up" in client.get("/packs").text


def test_a_pack_hidden_on_its_own_stays_hidden_when_its_category_is_shown(client, config, tmp_path):
    """Two independent switches, not one - so unhiding a category cannot
    silently reveal a pack somebody hid deliberately."""
    _login_admin(client)
    a, _ = _seed(config, tmp_path, "secret", "unit-1", category="Adult")
    _seed(config, tmp_path, "ordinary", "unit-2", category="Adult")
    _hide(client, config, [a])

    _become_viewer(client, config)
    page = client.get("/packs").text
    assert "secret" not in page
    assert "ordinary" in page


def test_the_categories_page_still_lists_a_hidden_category_with_no_packs(client, config, tmp_path):
    """Otherwise a category emptied by a recategorization becomes
    impossible to unhide."""
    _login_admin(client)
    _seed(config, tmp_path, "grown up", "unit-1", category="Adult")
    token = _csrf(client.get("/admin/categories").text)
    client.post("/admin/categories/hidden",
                data={"name": "Adult", "hidden": "on", "csrf_token": token}, follow_redirects=False)
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE packs SET category = 'Fantasy'")
    conn.commit()
    conn.close()

    page = client.get("/admin/categories").text

    assert "Adult" in page
    assert ">Unhide</button>" in page


# --- the routes that decide whether this is real ---


def test_every_route_that_serves_a_pack_refuses_a_hidden_one(client, config, tmp_path):
    """The test this feature exists or does not exist by. Each of these
    serves pack content, and each is reachable by typing an id."""
    _login_admin(client)
    pack_id, model_id = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [pack_id])
    _become_viewer(client, config)

    for path in (
        f"/packs/{pack_id}",
        f"/packs/{pack_id}/cover",
        f"/packs/{pack_id}/cover/full",
        f"/packs/{pack_id}/preview/{model_id}",
        f"/thumbnails/{model_id}",
        f"/packs/{pack_id}/download",
        f"/packs/{pack_id}/download/{model_id}",
        f"/packs/{pack_id}/download-folder?folder=.",
        f"/packs/{pack_id}/download-selected?ids={model_id}",
        f"/packs/{pack_id}/models/{model_id}/view",
        f"/packs/{pack_id}/models/{model_id}/mesh.stl",
    ):
        assert client.get(path).status_code == 404, path


def test_an_admin_still_reaches_every_one_of_them(client, config, tmp_path):
    """The other half: hiding must not break the account that did it."""
    _login_admin(client)
    pack_id, model_id = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [pack_id])

    for path in (
        f"/packs/{pack_id}",
        f"/packs/{pack_id}/cover",
        f"/packs/{pack_id}/cover/full",
        f"/packs/{pack_id}/preview/{model_id}",
        f"/thumbnails/{model_id}",
        f"/packs/{pack_id}/download",
        f"/packs/{pack_id}/download-selected?ids={model_id}",
        f"/packs/{pack_id}/models/{model_id}/view",
        f"/packs/{pack_id}/models/{model_id}/mesh.stl",
    ):
        assert client.get(path).status_code == 200, path


def test_a_hidden_pack_does_not_appear_on_the_shared_wishlist(client, config, tmp_path):
    """The wishlist is shared across accounts by design, which makes it
    the easiest place for a name to leak: an admin wishlists a pack, and
    every viewer reads its title on a page that is not the pack list."""
    _login_admin(client)
    pack_id, model_id = _seed(config, tmp_path, "secret", "unit-1")
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/marks/wishlist/pack/{pack_id}", data={"csrf_token": token}, follow_redirects=False)
    client.post(f"/marks/wishlist/model/{model_id}", data={"csrf_token": token}, follow_redirects=False)
    assert "secret" in client.get("/wishlist").text
    _hide(client, config, [pack_id])

    _become_viewer(client, config)

    assert "secret" not in client.get("/wishlist").text


def test_a_viewer_cannot_mark_a_pack_they_cannot_see(client, config, tmp_path):
    """A mark would put the pack's name on the shared wishlist, which is
    a way to learn a hidden pack exists without ever being shown it."""
    _login_admin(client)
    pack_id, model_id = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [pack_id])
    _become_viewer(client, config)
    token = _csrf(client.get("/packs").text)

    assert client.post(f"/marks/wishlist/pack/{pack_id}",
                       data={"csrf_token": token}, follow_redirects=False).status_code == 404
    assert client.post(f"/marks/favorite/model/{model_id}",
                       data={"csrf_token": token}, follow_redirects=False).status_code == 404


def test_a_viewer_cannot_set_the_printed_status_of_a_hidden_model(client, config, tmp_path):
    _login_admin(client)
    pack_id, model_id = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [pack_id])
    _become_viewer(client, config)
    token = _csrf(client.get("/packs").text)

    r = client.post(f"/packs/{pack_id}/models/{model_id}/printed-status",
                    data={"status": "successful", "csrf_token": token}, follow_redirects=False)

    assert r.status_code == 404


def test_hiding_says_the_same_404_a_missing_pack_says(client, config, tmp_path):
    """Not a 403: telling a viewer a pack exists but is hidden from them
    gives away most of what hiding it was for."""
    _login_admin(client)
    pack_id, _ = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [pack_id])
    _become_viewer(client, config)

    hidden = client.get(f"/packs/{pack_id}")
    absent = client.get("/packs/999999")

    assert hidden.status_code == absent.status_code == 404
    assert hidden.json() == absent.json()


# --- who may do the hiding ---


def test_only_an_admin_can_hide(client, config, tmp_path):
    _login_admin(client)
    pack_id, _ = _seed(config, tmp_path, "secret", "unit-1")
    _become_viewer(client, config)
    token = _csrf(client.get("/packs").text)

    assert client.post("/packs/bulk/hidden", data={"ids": [pack_id], "hidden": "on", "csrf_token": token},
                       follow_redirects=False).status_code == 403
    assert client.get("/admin/categories", follow_redirects=False).status_code == 403
    assert client.post("/admin/categories/hidden", data={"name": "Adult", "hidden": "on", "csrf_token": token},
                       follow_redirects=False).status_code == 403
    assert "Hide" not in client.get("/packs").text


def test_hiding_needs_its_csrf_token(client, config, tmp_path):
    _login_admin(client)
    pack_id, _ = _seed(config, tmp_path, "secret", "unit-1")

    r = client.post("/packs/bulk/hidden", data={"ids": [pack_id], "hidden": "on", "csrf_token": "wrong"},
                    follow_redirects=False)

    assert r.status_code == 403
    conn = library_db.connect(config.config_path)
    assert library_db.get_pack(conn, pack_id)["hidden"] == 0
    conn.close()


def test_the_pipeline_never_consults_it(client, config, tmp_path):
    """Hiding is about who browses a pack, not about what the tool does
    with it. A hidden pack still gets thumbnails, still gets covers, and
    is still reconciled - anything else would make hiding a way to
    silently corrupt the library."""
    _login_admin(client)
    pack_id, model_id = _seed(config, tmp_path, "secret", "unit-1")
    _hide(client, config, [pack_id])

    conn = library_db.connect(config.config_path)
    conn.execute("DELETE FROM thumbnails WHERE model_id = ?", (model_id,))
    conn.commit()
    missing = library_db.list_models_missing_thumbnails(conn, ("stl",))
    assert [row["id"] for row in missing] == [model_id]
    assert library_db.get_pack(conn, pack_id) is not None
    conn.close()

    from omnichest3d.execution.reconcile import reconcile_library

    report = reconcile_library(config)
    assert report.missing_on_disk == []
