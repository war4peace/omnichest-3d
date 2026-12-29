"""Accounts: disabling one, deleting one, and changing your own
password.

**The rule these tests exist to hold is that the two verbs mean
different things.** A disabled account keeps everything it owns and
loses only the way in - its tags, its wishlist, its favourites and its
computers' names all survive, and both doors close at once: the browser
and the helper. A deleted account keeps only what it gave the library,
and gives it up unowned.

The guards are here for the same reason: there is no way back from an
install with no admin who can sign in, so neither verb may reach the
last one.
"""

import logging
import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import pairing
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

API = "/api/helper/v1"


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


@pytest.fixture
def helper(config, client):
    """A second client that never carries a cookie - the helper's view."""
    with TestClient(create_app(config)) as c:
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_admin(client, name="owner", password="testpass123"):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": name, "password": password,
              "confirm_password": password, "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _login(client, name, password):
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    return client.post("/login", data={"display_name": name, "password": password,
                                       "csrf_token": _csrf(r.text)}, follow_redirects=False)


def _add_viewer(config, name="kid", password="viewerpass123", role="viewer") -> int:
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, name, role=role)
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    conn.close()
    return user_id


def _post(client, url, data, page="/admin/users"):
    token = _csrf(client.get(page).text)
    return client.post(url, data={**data, "csrf_token": token}, follow_redirects=False)


def _row(config, user_id):
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()


def _seed_pack(config, tmp_path, name="Dragon", unit_id="u1"):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "_UNSORTED" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid x\nendsolid x\n")
    record = UnitRecord(
        unit_id=unit_id, display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id


def _tag_as(client, pack_id, name):
    token = _csrf(client.get(f"/packs/{pack_id}").text)
    return client.post(f"/packs/{pack_id}/tags", data={"name": name, "csrf_token": token},
                       follow_redirects=False)


# --- disabling ---------------------------------------------------------


def test_a_disabled_account_cannot_log_in_and_is_told_why(client, config):
    """The generic sentence is wrong here: a child staring at a password
    they know is right learns nothing from "invalid display name or
    password"."""
    _login_admin(client)
    user_id = _add_viewer(config)

    _post(client, f"/admin/users/{user_id}/status", {"status": "disabled"})

    resp = _login(client, "kid", "viewerpass123")
    assert resp.status_code == 400
    assert "This account has been disabled. Ask an admin to enable it." in resp.text
    assert "/logout" not in resp.text


def test_disabling_signs_out_the_browser_that_is_already_signed_in(client, config):
    """Otherwise "cannot log in" means "cannot log in again", and a
    30-day session is 30 days of access after the decision."""
    _login_admin(client)
    user_id = _add_viewer(config)
    _login(client, "kid", "viewerpass123")
    assert client.get("/packs", follow_redirects=False).status_code == 200
    kid_cookie = client.cookies.get("omnichest_session")

    _login(client, "owner", "testpass123")
    _post(client, f"/admin/users/{user_id}/status", {"status": "disabled"})

    client.cookies.set("omnichest_session", kid_cookie)
    assert client.get("/packs", follow_redirects=False).status_code == 303


def test_disabling_stops_the_helper_key_and_enabling_does_not_bring_it_back(client, helper, config):
    """Ruling 3 and ruling 5 together: both doors close, and only the
    browser's reopens. A key that was supposed to be dead does not come
    back with the account - the helper pairs again."""
    _login_admin(client)
    user_id = _add_viewer(config)
    conn = library_db.connect(config.config_path)
    started = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"}).json()
    library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), user_id, None)
    key = helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]}).json()["api_key"]
    conn.close()
    auth = {"Authorization": f"Bearer {key}"}
    assert helper.get(f"{API}/whoami", headers=auth).status_code == 200

    _post(client, f"/admin/users/{user_id}/status", {"status": "disabled"})
    assert helper.get(f"{API}/whoami", headers=auth).status_code == 401

    _post(client, f"/admin/users/{user_id}/status", {"status": "active"})
    assert helper.get(f"{API}/whoami", headers=auth).status_code == 401
    assert _login(client, "kid", "viewerpass123").status_code == 303


def test_a_disabled_account_keeps_the_computer_entry_itself(client, helper, config):
    """Not deleted, revoked: the viewer comes back to a list that still
    says "DESKTOP-PC", which is the difference between the two."""
    _login_admin(client)
    user_id = _add_viewer(config)
    conn = library_db.connect(config.config_path)
    started = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"}).json()
    library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), user_id, None)
    helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]})
    conn.close()

    _post(client, f"/admin/users/{user_id}/status", {"status": "disabled"})

    conn = library_db.connect(config.config_path)
    rows = library_db.list_client_computers(conn, user_id)
    conn.close()
    assert [r["name"] for r in rows] == ["DESKTOP-PC"]
    assert rows[0]["revoked_at"] is not None


def test_a_disabled_account_keeps_its_tags_and_its_marks(client, config, tmp_path):
    """"Everything else remains" is the whole of the difference between
    disable and delete, so it is asserted rather than assumed."""
    pack_id = _seed_pack(config, tmp_path)
    _login_admin(client)
    user_id = _add_viewer(config)
    _login(client, "kid", "viewerpass123")
    _tag_as(client, pack_id, "Grimdark")
    _post(client, "/packs/bulk/favorite", {"ids": str(pack_id), "mark": "on", "back": "/packs"}, page="/packs")

    _login(client, "owner", "testpass123")
    _post(client, f"/admin/users/{user_id}/status", {"status": "disabled"})

    conn = library_db.connect(config.config_path)
    try:
        assert [t["name"] for t in library_db.tags_for_pack(conn, pack_id, user_id=user_id)] == ["Grimdark"]
        assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE user_id = ?", (user_id,)).fetchone()[0] == 1
    finally:
        conn.close()


# --- the two guards ----------------------------------------------------


@pytest.mark.parametrize("action,data", [
    ("status", {"status": "disabled"}),
    ("delete", {}),
])
def test_you_cannot_disable_or_delete_your_own_account(client, config, action, data):
    _login_admin(client)
    me = library_db.connect(config.config_path)
    my_id = library_db.get_user_id_by_name(me, "owner")
    me.close()

    resp = _post(client, f"/admin/users/{my_id}/{action}", data)

    assert resp.status_code == 400
    assert _row(config, my_id)["status"] == "active"


@pytest.mark.parametrize("action,data", [
    ("status", {"status": "disabled"}),
    ("delete", {}),
])
def test_the_last_admin_cannot_be_disabled_or_deleted(client, config, action, data):
    """Reachable only with two admins, which is why it needs its own
    guard: the "not yourself" rule alone lets two admins disable each
    other down to none."""
    _login_admin(client)
    other = _add_viewer(config, name="second", password="secondpass123", role="admin")
    _login(client, "second", "secondpass123")
    owner = library_db.connect(config.config_path)
    owner_id = library_db.get_user_id_by_name(owner, "owner")
    owner.close()
    _post(client, f"/admin/users/{owner_id}/status", {"status": "disabled"})
    assert _row(config, owner_id)["status"] == "disabled"

    _login(client, "second", "secondpass123")
    resp = _post(client, f"/admin/users/{other}/{action}", data)

    assert resp.status_code == 400
    assert _row(config, other) is not None
    assert _row(config, other)["status"] == "active"


def test_a_disabled_admin_does_not_count_towards_the_last_one(client, config):
    """The counterpart: with one active admin and one disabled one, the
    active one is still the last admin."""
    _login_admin(client)
    conn = library_db.connect(config.config_path)
    second = library_db.add_user(conn, "second", role="admin")
    library_db.set_user_status(conn, second, "disabled")
    assert library_db.count_admins(conn) == 1
    assert library_db.count_admins(conn, active_only=False) == 2
    conn.close()


@pytest.mark.parametrize("method,url,data", [
    ("post", "/admin/users/{id}/status", {"status": "disabled"}),
    ("post", "/admin/users/{id}/delete", {}),
    ("post", "/admin/users/{id}/name", {"display_name": "hijacked"}),
    ("get", "/admin/users/{id}/delete/confirm", None),
])
def test_a_viewer_reaches_none_of_the_lifecycle(client, config, method, url, data):
    _login_admin(client)
    owner = library_db.connect(config.config_path)
    owner_id = library_db.get_user_id_by_name(owner, "owner")
    owner.close()
    _add_viewer(config)
    _login(client, "kid", "viewerpass123")

    target = url.format(id=owner_id)
    if method == "get":
        resp = client.get(target, follow_redirects=False)
    else:
        token = _csrf(client.get("/packs").text)
        resp = client.post(target, data={**data, "csrf_token": token}, follow_redirects=False)

    assert resp.status_code == 403
    assert _row(config, owner_id)["display_name"] == "owner"


# --- deleting ----------------------------------------------------------


def test_the_confirmation_page_says_what_goes_and_what_stays(client, config, tmp_path):
    """The page exists for its second list: "delete this account" reads
    as though the tags would go with it, and they do not."""
    pack_id = _seed_pack(config, tmp_path)
    _login_admin(client)
    user_id = _add_viewer(config)
    _login(client, "kid", "viewerpass123")
    _tag_as(client, pack_id, "Grimdark")
    _post(client, "/packs/bulk/favorite", {"ids": str(pack_id), "mark": "on", "back": "/packs"}, page="/packs")

    _login(client, "owner", "testpass123")
    page = client.get(f"/admin/users/{user_id}/delete/confirm")

    assert page.status_code == 200
    assert "1 favorite" in page.text
    assert "1 tag" in page.text
    assert "These <strong>stay</strong>, with nobody owning them:" in page.text


def test_deleting_takes_the_marks_and_leaves_the_vocabulary(client, config, tmp_path):
    """The schema decided this long before there was a button: marks
    cascade, `created_by` is SET NULL. The test states it so a later
    change to either is noticed here."""
    pack_id = _seed_pack(config, tmp_path)
    _login_admin(client)
    user_id = _add_viewer(config)
    _login(client, "kid", "viewerpass123")
    _tag_as(client, pack_id, "Grimdark")
    _post(client, "/packs/bulk/favorite", {"ids": str(pack_id), "mark": "on", "back": "/packs"}, page="/packs")

    _login(client, "owner", "testpass123")
    resp = _post(client, f"/admin/users/{user_id}/delete", {})

    assert resp.status_code == 303
    assert _row(config, user_id) is None
    conn = library_db.connect(config.config_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM user_marks WHERE user_id = ?", (user_id,)).fetchone()[0] == 0
        tag = conn.execute("SELECT * FROM tags").fetchone()
        assert tag["name"] == "Grimdark" and tag["created_by"] is None
        assert conn.execute("SELECT COUNT(*) FROM pack_tags WHERE pack_id = ?", (pack_id,)).fetchone()[0] == 1
    finally:
        conn.close()


def test_the_name_of_a_deleted_account_can_be_used_again(client, config):
    _login_admin(client)
    user_id = _add_viewer(config)

    _post(client, f"/admin/users/{user_id}/delete", {})
    resp = _post(client, "/admin/users", {
        "display_name": "kid", "password": "anotherpass1",
        "confirm_password": "anotherpass1", "role": "viewer",
    })

    assert resp.status_code == 303


# --- renaming ----------------------------------------------------------


def test_renaming_an_account_renames_the_login(client, config):
    _login_admin(client)
    user_id = _add_viewer(config)

    _post(client, f"/admin/users/{user_id}/name", {"display_name": "elder"})

    assert _login(client, "kid", "viewerpass123").status_code == 400
    assert _login(client, "elder", "viewerpass123").status_code == 303


def test_renaming_onto_a_taken_name_is_refused(client, config):
    """UNIQUE COLLATE NOCASE, so the collision is a case-insensitive one
    - the same rule that decides what you may type at the login box."""
    _login_admin(client)
    user_id = _add_viewer(config)

    resp = _post(client, f"/admin/users/{user_id}/name", {"display_name": "OWNER"})

    assert resp.status_code == 400
    assert "already exists" in resp.text
    assert _row(config, user_id)["display_name"] == "kid"


# --- your own password -------------------------------------------------


def test_a_viewer_changes_their_own_password_with_the_old_one(client, config):
    _login_admin(client)
    _add_viewer(config)
    _login(client, "kid", "viewerpass123")

    resp = _post(client, "/account/password", {
        "current_password": "viewerpass123",
        "new_password": "brandnewpass1",
        "confirm_password": "brandnewpass1",
    }, page="/account")

    assert resp.status_code == 303
    assert _login(client, "kid", "viewerpass123").status_code == 400
    assert _login(client, "kid", "brandnewpass1").status_code == 303


@pytest.mark.parametrize("data,expected", [
    ({"current_password": "wrongpass123", "new_password": "brandnewpass1",
      "confirm_password": "brandnewpass1"}, "not your current password"),
    ({"current_password": "viewerpass123", "new_password": "brandnewpass1",
      "confirm_password": "different12345"}, "do not match"),
    ({"current_password": "viewerpass123", "new_password": "short", "confirm_password": "short"},
     "at least"),
])
def test_a_refused_password_change_leaves_the_old_one_working(client, config, data, expected):
    _login_admin(client)
    _add_viewer(config)
    _login(client, "kid", "viewerpass123")

    resp = _post(client, "/account/password", data, page="/account")

    assert resp.status_code == 400
    assert expected in resp.text
    assert _login(client, "kid", "viewerpass123").status_code == 303


def test_changing_your_password_signs_out_your_other_browsers_and_not_this_one(client, config):
    """The reason to change a password in the first place. The session
    doing the changing survives, or the person is signed out of the page
    they just used."""
    _login_admin(client)
    _add_viewer(config)
    _login(client, "kid", "viewerpass123")
    elsewhere = client.cookies.get("omnichest_session")
    _login(client, "kid", "viewerpass123")
    here = client.cookies.get("omnichest_session")
    assert elsewhere != here

    _post(client, "/account/password", {
        "current_password": "viewerpass123",
        "new_password": "brandnewpass1",
        "confirm_password": "brandnewpass1",
    }, page="/account")

    assert client.get("/account", follow_redirects=False).status_code == 200
    client.cookies.set("omnichest_session", elsewhere)
    assert client.get("/account", follow_redirects=False).status_code == 303


def test_an_admin_reset_signs_that_account_out(client, config):
    """A reset is a reset, not a second key."""
    _login_admin(client)
    user_id = _add_viewer(config)
    _login(client, "kid", "viewerpass123")
    kid_cookie = client.cookies.get("omnichest_session")

    _login(client, "owner", "testpass123")
    _post(client, f"/admin/users/{user_id}/password", {
        "new_password": "resetpass1234", "confirm_password": "resetpass1234",
    })

    client.cookies.set("omnichest_session", kid_cookie)
    assert client.get("/packs", follow_redirects=False).status_code == 303


def test_the_account_page_offers_no_way_to_rename_or_delete_yourself(client, config):
    """Both are on purpose, not oversights - so the page says so rather
    than simply lacking the controls."""
    _login_admin(client)
    _add_viewer(config)
    _login(client, "kid", "viewerpass123")

    page = client.get("/account")

    assert page.status_code == 200
    assert "/account/password" in page.text
    assert "/admin/users" not in page.text
    assert "Only an admin can rename, disable or delete" in page.text


# --- adopting what a deleted account left behind -----------------------


def test_adopting_an_unowned_tag_lets_a_viewer_look_after_it_again(client, config, tmp_path):
    """Ownership of the NAME is not what grants a rename: a viewer may
    rename only while every attachment is theirs too, and an unowned
    attachment counts as somebody else's. So adoption has to move both."""
    pack_id = _seed_pack(config, tmp_path)
    _login_admin(client)
    gone = _add_viewer(config, name="gone")
    heir = _add_viewer(config, name="heir")
    _login(client, "gone", "viewerpass123")
    _tag_as(client, pack_id, "Grimdark")
    _login(client, "owner", "testpass123")
    _post(client, f"/admin/users/{gone}/delete", {})
    conn = library_db.connect(config.config_path)
    tag_id = conn.execute("SELECT id FROM tags").fetchone()["id"]
    assert not library_db.viewer_may_rename(conn, tag_id, heir)
    conn.close()

    resp = _post(client, f"/tags/{tag_id}/adopt", {"owner": heir}, page="/tags")

    assert resp.status_code == 303
    conn = library_db.connect(config.config_path)
    try:
        assert library_db.viewer_may_rename(conn, tag_id, heir)
    finally:
        conn.close()


def test_adopting_leaves_a_live_accounts_own_attachments_alone(client, config, tmp_path):
    """A genuinely shared tag stays shared: only the unowned rows move."""
    first = _seed_pack(config, tmp_path, name="Dragon", unit_id="u1")
    second = _seed_pack(config, tmp_path, name="Knight", unit_id="u2")
    _login_admin(client)
    gone = _add_viewer(config, name="gone")
    other = _add_viewer(config, name="other")
    heir = _add_viewer(config, name="heir")
    _login(client, "gone", "viewerpass123")
    _tag_as(client, first, "Grimdark")
    _login(client, "other", "viewerpass123")
    _tag_as(client, second, "Grimdark")
    _login(client, "owner", "testpass123")
    _post(client, f"/admin/users/{gone}/delete", {})
    conn = library_db.connect(config.config_path)
    tag_id = conn.execute("SELECT id FROM tags").fetchone()["id"]
    conn.close()

    _post(client, f"/tags/{tag_id}/adopt", {"owner": heir}, page="/tags")

    conn = library_db.connect(config.config_path)
    try:
        owners = dict(conn.execute("SELECT pack_id, created_by FROM pack_tags"))
        assert owners == {first: heir, second: other}
        assert not library_db.viewer_may_rename(conn, tag_id, heir)
    finally:
        conn.close()


def test_a_tag_that_still_has_an_owner_cannot_be_adopted(client, config, tmp_path):
    """Adoption, not seizure. A refusal rather than a silent no-op: a
    tag nobody ever attached also moves zero rows, and those are not the
    same answer."""
    pack_id = _seed_pack(config, tmp_path)
    _login_admin(client)
    mine = _add_viewer(config, name="mine")
    heir = _add_viewer(config, name="heir")
    _login(client, "mine", "viewerpass123")
    _tag_as(client, pack_id, "Grimdark")
    _login(client, "owner", "testpass123")
    conn = library_db.connect(config.config_path)
    tag_id = conn.execute("SELECT id FROM tags").fetchone()["id"]
    conn.close()

    resp = _post(client, f"/tags/{tag_id}/adopt", {"owner": heir}, page="/tags")

    assert resp.status_code == 200
    assert "already has an owner" in resp.text
    conn = library_db.connect(config.config_path)
    try:
        assert conn.execute("SELECT created_by FROM tags WHERE id = ?", (tag_id,)).fetchone()[0] == mine
    finally:
        conn.close()


def test_a_viewer_cannot_adopt_anything(client, config, tmp_path):
    """A viewer who could claim any unowned tag could grant themselves
    rename rights over vocabulary somebody else built."""
    pack_id = _seed_pack(config, tmp_path)
    _login_admin(client)
    gone = _add_viewer(config, name="gone")
    heir = _add_viewer(config, name="heir")
    _login(client, "gone", "viewerpass123")
    _tag_as(client, pack_id, "Grimdark")
    _login(client, "owner", "testpass123")
    _post(client, f"/admin/users/{gone}/delete", {})
    conn = library_db.connect(config.config_path)
    tag_id = conn.execute("SELECT id FROM tags").fetchone()["id"]
    conn.close()
    _login(client, "heir", "viewerpass123")

    token = _csrf(client.get("/tags").text)
    resp = client.post(f"/tags/{tag_id}/adopt", data={"owner": heir, "csrf_token": token},
                       follow_redirects=False)

    assert resp.status_code == 403
    conn = library_db.connect(config.config_path)
    try:
        assert conn.execute("SELECT created_by FROM tags WHERE id = ?", (tag_id,)).fetchone()[0] is None
    finally:
        conn.close()


def test_pairing_again_is_what_revives_a_revoked_computer(client, helper, config):
    """The entry kept its name through the disable; re-pairing into it
    clears the revocation, and only that does."""
    _login_admin(client)
    user_id = _add_viewer(config)
    conn = library_db.connect(config.config_path)
    first = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"}).json()
    library_db.approve_computer_pairing(conn, pairing.normalize_user_code(first["user_code"]), user_id, None)
    helper.post(f"{API}/pairings/poll", json={"device_code": first["device_code"]})
    computer_id = library_db.list_client_computers(conn, user_id)[0]["id"]
    conn.close()
    _post(client, f"/admin/users/{user_id}/status", {"status": "disabled"})
    _post(client, f"/admin/users/{user_id}/status", {"status": "active"})

    conn = library_db.connect(config.config_path)
    again = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"}).json()
    library_db.approve_computer_pairing(conn, pairing.normalize_user_code(again["user_code"]), user_id, computer_id)
    key = helper.post(f"{API}/pairings/poll", json={"device_code": again["device_code"]}).json()["api_key"]
    rows = library_db.list_client_computers(conn, user_id)
    conn.close()

    assert helper.get(f"{API}/whoami", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert len(rows) == 1 and rows[0]["revoked_at"] is None


def test_the_last_admin_guard_holds_in_the_data_layer_too(client, config):
    """The route's check is a sentence; this one is the guarantee.

    It is a read that authorises a write, so it is taken under the write
    lock rather than before it - two admins disabling each other at the
    same instant must not both pass.
    """
    _login_admin(client)
    conn = library_db.connect(config.config_path)
    owner_id = library_db.get_user_id_by_name(conn, "owner")

    with pytest.raises(library_db.LastAdminRefused):
        library_db.set_user_status(conn, owner_id, "disabled")
    with pytest.raises(library_db.LastAdminRefused):
        library_db.delete_user(conn, owner_id)

    assert conn.execute("SELECT status FROM users WHERE id = ?", (owner_id,)).fetchone()[0] == "active"
    conn.close()


def test_an_admin_reading_their_own_page_is_pointed_at_the_users_page(client, config):
    """The same page, a different true sentence: an admin CAN do all of
    it, including renaming this account - what they cannot do is disable
    or delete their own."""
    _login_admin(client)

    page = client.get("/account")

    assert "/admin/users" in page.text
    assert "Accounts are renamed, disabled and deleted on" in page.text
    assert "You cannot disable or delete your own account." in " ".join(page.text.split())


def test_deleting_an_account_is_logged(client, config, caplog):
    """omnichest3d/deletions.py: who, which account, and what went with it."""
    _login_admin(client)
    user_id = _add_viewer(config)

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        _post(client, f"/admin/users/{user_id}/delete", {})

    assert [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"] == [
        f"owner deleted the viewer account “kid” (user {user_id}), with its sessions, marks and computers"
    ]
