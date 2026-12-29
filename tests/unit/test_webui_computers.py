"""The My computers page (webui/routes_computers.py) - architecture.md,
"Client computers and API keys".

A browser TestClient does the pairing; the helper's half goes straight to
the API with a second, cookie-less client, so each test shows both sides
of the same pairing.
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import auth, pairing, routes_computers
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by, visit

API = "/api/helper/v1"
HTMX = {"HX-Request": "true"}
PAST = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()


def _config(tmp_path) -> Config:
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir(exist_ok=True)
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


@pytest.fixture
def helper(config, client):
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def conn(config, client):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_admin(client):
    page = client.get("/setup")
    client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": _csrf(page.text),
        },
        follow_redirects=False,
    )


def _login_as(client, conn, name, role="viewer"):
    user_id = library_db.get_user_id_by_name(conn, name)
    if user_id is None:
        user_id = library_db.add_user(conn, name, role=role)
        library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post(
        "/login",
        data={"display_name": name, "password": "testpass123", "csrf_token": _csrf(login.text)},
        follow_redirects=False,
    )
    return user_id


def _token(client) -> str:
    return _csrf(client.get("/computers").text)


def _start(helper, name="DESKTOP-PC"):
    resp = helper.post(f"{API}/pairings", json={"computer_name": name})
    assert resp.status_code == 201
    return resp.json()


def _poll(helper, started):
    return helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]})


def _enter(client, code, token=None):
    return client.post("/computers/pair", data={"user_code": code, "csrf_token": token or _token(client)})


def _confirm(client, code, replace=None, token=None):
    data = {"user_code": code, "csrf_token": token or _token(client)}
    if replace is not None:
        data["replace_computer_id"] = str(replace)
    return client.post("/computers/pair/confirm", data=data, follow_redirects=False)


def _pair(client, helper, name="DESKTOP-PC", replace=None):
    """Pair through the page, collect through the API. Returns the poll."""
    started = _start(helper, name)
    assert _enter(client, started["user_code"]).status_code == 200
    assert _confirm(client, started["user_code"], replace).status_code == 303
    paid = _poll(helper, started).json()
    assert paid["status"] == "paired"
    return paid


def _whoami(helper, key):
    return helper.get(f"{API}/whoami", headers={"Authorization": f"Bearer {key}"})


# --- the page ----------------------------------------------------------


def test_the_page_needs_a_login(client):
    resp = client.get("/computers", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=%2Fcomputers"


def test_every_account_gets_the_page_and_the_nav_link(client, conn):
    _login_admin(client)
    page = client.get("/computers")
    assert page.status_code == 200
    assert '<a href="/computers">Computers</a>' in page.text
    assert "No computers paired yet." in page.text

    _login_as(client, conn, "family")
    page = client.get("/computers")
    assert page.status_code == 200
    assert "No computers paired yet." in page.text
    assert "Other accounts" not in page.text
    assert '<a href="/computers">Computers</a>' in client.get("/packs").text


def test_the_shared_floor_is_the_login_floor(no_login_floor):
    """Pins the real value, so the suite's patch (tests/conftest.py, which
    sets no floor at all) cannot quietly become the only thing under
    test."""
    assert no_login_floor == 3.0
    assert routes_computers.FAILED_LOGIN_FLOOR_SECONDS == auth.FAILED_LOGIN_FLOOR_SECONDS


def test_the_notice_comes_from_a_flag_not_from_the_url(client):
    _login_admin(client)
    assert "Approved." in visit(client, "/computers", paired="1").text
    assert "Revoked." in visit(client, "/computers", revoked="1").text
    page = visit(client, "/computers", paired="%3Cscript%3Ealert(1)%3C/script%3E")
    assert page.status_code == 200
    assert "<script>alert(1)" not in page.text
    assert 'role="status"' not in page.text


# --- entering and confirming a code ------------------------------------


def test_a_code_leads_to_the_confirmation_and_approves_nothing(client, helper):
    _login_admin(client)
    started = _start(helper)
    typed = started["user_code"].lower().replace("-", " ")

    page = _enter(client, typed)

    assert page.status_code == 200
    assert "Pair this computer?" in page.text
    assert "DESKTOP-PC" in page.text
    assert "testclient" in page.text
    assert started["user_code"] in page.text
    assert "Overwrite this entry" not in page.text
    assert _poll(helper, started).json()["status"] == "pending"


def test_confirming_pairs_the_computer_with_this_account(client, helper):
    _login_admin(client)
    started = _start(helper)
    _enter(client, started["user_code"])

    resp = _confirm(client, started["user_code"])

    assert resp.status_code == 303
    assert resp.headers["location"] == "/computers" and said_by(resp) == {"paired": "1"}
    paid = _poll(helper, started).json()
    assert paid["user"]["display_name"] == "owner"
    page = client.get("/computers").text
    assert "DESKTOP-PC" in page
    assert paid["api_key"] not in page
    assert started["device_code"] not in page


def test_an_approved_pairing_waits_on_the_page_until_collected(client, helper):
    _login_admin(client)
    started = _start(helper, "Waiting PC")
    _enter(client, started["user_code"])
    _confirm(client, started["user_code"])
    assert "Waiting to collect their key" in client.get("/computers").text
    _poll(helper, started)
    assert "Waiting to collect their key" not in client.get("/computers").text


@pytest.mark.parametrize("typed", ["BBBB-BBBB", "nonsense", "", "AEIO-U123", "B" * 200])
def test_a_wrong_code_gets_one_message(client, typed):
    _login_admin(client)
    resp = _enter(client, typed)
    assert resp.status_code == 400
    assert routes_computers.BAD_CODE in resp.text
    assert "Pair this computer?" not in resp.text


def test_a_wrong_code_waits_out_the_floor(client, monkeypatch):
    monkeypatch.setattr(routes_computers, "FAILED_LOGIN_FLOOR_SECONDS", 0.3)
    _login_admin(client)
    token = _token(client)
    for attempt in (lambda: _enter(client, "BBBB-BBBB", token), lambda: _confirm(client, "BBBB-BBBB", token=token)):
        started = time.monotonic()
        assert attempt().status_code == 400
        assert time.monotonic() - started >= 0.3


def test_a_right_code_is_not_delayed(client, helper, monkeypatch):
    monkeypatch.setattr(routes_computers, "FAILED_LOGIN_FLOOR_SECONDS", 2.0)
    _login_admin(client)
    code = _start(helper)["user_code"]
    token = _token(client)
    started = time.monotonic()
    assert _enter(client, code, token).status_code == 200
    assert _confirm(client, code, token=token).status_code == 303
    assert time.monotonic() - started < 2.0


def test_a_code_cannot_be_confirmed_twice_or_by_two_accounts(client, helper, conn):
    _login_admin(client)
    started = _start(helper)
    assert _confirm(client, started["user_code"]).status_code == 303
    assert _confirm(client, started["user_code"]).status_code == 400
    _login_as(client, conn, "family")
    assert _enter(client, started["user_code"]).status_code == 400
    assert _confirm(client, started["user_code"]).status_code == 400
    assert _poll(helper, started).json()["user"]["display_name"] == "owner"


def test_an_expired_code_is_refused(client, helper, conn):
    _login_admin(client)
    started = _start(helper)
    with conn:
        conn.execute("UPDATE computer_pairings SET expires_at = ?", (PAST,))
    assert _enter(client, started["user_code"]).status_code == 400
    assert _confirm(client, started["user_code"]).status_code == 400


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/computers/pair", {"user_code": "BBBB-BBBB"}),
        ("/computers/pair/confirm", {"user_code": "BBBB-BBBB"}),
        ("/computers/1/name", {"name": "x"}),
        ("/computers/1/revoke", {}),
        ("/computers/1/identify", {}),
        ("/computers/this-browser", {"computer": "auto"}),
        ("/packs/1/open/1", {"slicer": "prusaslicer"}),
        ("/packs/1/open-folder", {}),
        ("/packs/1/show/1", {}),
        ("/packs/1/open-selected", {"ids": "1", "slicer": "prusaslicer"}),
    ],
)
def test_every_form_needs_its_csrf_token(client, path, data):
    _login_admin(client)
    client.get("/computers")
    assert client.post(path, data={**data, "csrf_token": "wrong"}, follow_redirects=False).status_code == 403


# --- re-pairing and overwriting ----------------------------------------


def test_a_same_named_computer_is_offered_for_overwrite(client, helper):
    _login_admin(client)
    first = _pair(client, helper)
    started = _start(helper)

    page = _enter(client, started["user_code"])

    assert "This looks like a computer that is already paired" in page.text
    assert f'name="replace_computer_id" value="{first["computer"]["id"]}"' in page.text

    assert _confirm(client, started["user_code"], replace=first["computer"]["id"]).status_code == 303
    second = _poll(helper, started).json()
    assert second["computer"] == first["computer"]
    assert _whoami(helper, first["api_key"]).status_code == 401
    assert _whoami(helper, second["api_key"]).status_code == 200


def test_pairing_as_new_beside_a_same_named_entry_adds_a_number(client, helper, conn):
    _login_admin(client)
    _pair(client, helper)
    second = _pair(client, helper)
    assert second["computer"]["name"] == "DESKTOP-PC (2)"
    assert [c["name"] for c in library_db.list_client_computers(conn)] == ["DESKTOP-PC", "DESKTOP-PC (2)"]


def test_a_viewer_is_only_offered_their_own_entries(client, helper, conn):
    _login_admin(client)
    admins = _pair(client, helper)
    _login_as(client, conn, "family")
    started = _start(helper)

    page = _enter(client, started["user_code"])

    assert "already paired" not in page.text
    # And posting the admin's entry anyway is refused, changing nothing.
    assert _confirm(client, started["user_code"], replace=admins["computer"]["id"]).status_code == 400
    assert _poll(helper, started).json()["status"] == "pending"
    assert _whoami(helper, admins["api_key"]).status_code == 200


def test_an_admin_may_overwrite_another_accounts_entry(client, helper, conn):
    _login_as(client, conn, "family")
    family = _pair(client, helper)
    _login_as(client, conn, "boss", role="admin")
    started = _start(helper)

    page = _enter(client, started["user_code"])
    assert "family" in page.text
    assert "Overwrite this entry" in page.text

    assert _confirm(client, started["user_code"], replace=family["computer"]["id"]).status_code == 303
    paid = _poll(helper, started).json()
    assert paid["user"]["display_name"] == "family"
    assert _whoami(helper, family["api_key"]).status_code == 401


def test_only_a_same_named_entry_may_be_overwritten(client, helper):
    _login_admin(client)
    laptop = _pair(client, helper, "LAPTOP")
    started = _start(helper, "DESKTOP-PC")
    assert _confirm(client, started["user_code"], replace=laptop["computer"]["id"]).status_code == 400
    assert _confirm(client, started["user_code"], replace="not-a-number").status_code == 400
    assert _whoami(helper, laptop["api_key"]).status_code == 200


# --- the lists, renaming and revoking ----------------------------------


def test_an_admin_also_sees_every_other_accounts_computers(client, helper, conn):
    _login_as(client, conn, "family")
    _pair(client, helper, "Family PC")
    page = client.get("/computers").text
    assert "Family PC" in page
    assert "Other accounts" not in page

    _login_as(client, conn, "boss", role="admin")
    page = client.get("/computers").text
    assert "Other accounts' computers" in page
    assert "Family PC" in page
    assert "<td>family</td>" in page


def test_renaming_with_htmx_answers_with_the_cell_only(client, helper):
    _login_admin(client)
    paid = _pair(client, helper)
    cid = paid["computer"]["id"]
    token = _token(client)

    resp = client.post(f"/computers/{cid}/name", data={"name": "Living room", "csrf_token": token}, headers=HTMX)

    assert resp.status_code == 200
    assert "<html" not in resp.text
    assert f'id="computer-{cid}-name"' in resp.text
    assert 'value="Living room"' in resp.text
    assert _whoami(helper, paid["api_key"]).json()["computer"]["name"] == "Living room"


def test_renaming_without_htmx_redirects(client, helper):
    _login_admin(client)
    cid = _pair(client, helper)["computer"]["id"]
    resp = client.post(
        f"/computers/{cid}/name", data={"name": "Office", "csrf_token": _token(client)}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/computers"


def test_a_refused_name_keeps_the_typed_text(client, helper):
    _login_admin(client)
    cid = _pair(client, helper)["computer"]["id"]
    token = _token(client)

    empty = client.post(f"/computers/{cid}/name", data={"name": "  \u200b ", "csrf_token": token}, headers=HTMX)
    assert empty.status_code == 200
    assert "A name is required." in empty.text

    without_js = client.post(f"/computers/{cid}/name", data={"name": "", "csrf_token": token}, follow_redirects=False)
    assert without_js.status_code == 400
    assert "A name is required." in without_js.text


def test_a_taken_name_is_refused(client, helper, conn):
    _login_admin(client)
    _pair(client, helper, "Desk")
    cid = _pair(client, helper, "Laptop")["computer"]["id"]
    resp = client.post(f"/computers/{cid}/name", data={"name": "DESK", "csrf_token": _token(client)}, headers=HTMX)
    assert "You already have a computer named DESK." in resp.text
    assert 'value="DESK"' in resp.text
    assert library_db.get_client_computer(conn, cid)["name"] == "Laptop"


def test_a_name_is_cleaned_before_it_is_saved(client, helper, conn):
    _login_admin(client)
    cid = _pair(client, helper)["computer"]["id"]
    client.post(
        f"/computers/{cid}/name", data={"name": "  Kitchen\u202e  PC ", "csrf_token": _token(client)}, headers=HTMX
    )
    assert library_db.get_client_computer(conn, cid)["name"] == "Kitchen PC"


def test_a_viewer_cannot_touch_someone_elses_computer(client, helper, conn):
    _login_admin(client)
    paid = _pair(client, helper)
    cid = paid["computer"]["id"]
    _login_as(client, conn, "family")
    token = _token(client)

    rename = client.post(f"/computers/{cid}/name", data={"name": "mine", "csrf_token": token}, follow_redirects=False)
    revoke = client.post(f"/computers/{cid}/revoke", data={"csrf_token": token}, follow_redirects=False)

    assert rename.status_code == 404
    assert revoke.status_code == 404
    assert library_db.get_client_computer(conn, cid)["name"] == "DESKTOP-PC"
    assert _whoami(helper, paid["api_key"]).status_code == 200


def test_an_admin_can_rename_and_revoke_anyones_computer(client, helper, conn):
    _login_as(client, conn, "family")
    paid = _pair(client, helper)
    cid = paid["computer"]["id"]
    _login_as(client, conn, "boss", role="admin")
    token = _token(client)

    renamed = client.post(f"/computers/{cid}/name", data={"name": "Kids PC", "csrf_token": token}, headers=HTMX)
    assert 'value="Kids PC"' in renamed.text
    revoked = client.post(f"/computers/{cid}/revoke", data={"csrf_token": token}, follow_redirects=False)
    assert revoked.status_code == 303
    assert _whoami(helper, paid["api_key"]).status_code == 401


def test_revoking_stops_the_key_and_says_so(client, helper):
    _login_admin(client)
    paid = _pair(client, helper)
    cid = paid["computer"]["id"]

    resp = client.post(f"/computers/{cid}/revoke", data={"csrf_token": _token(client)}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/computers" and said_by(resp) == {"revoked": "1"}
    assert _whoami(helper, paid["api_key"]).status_code == 401
    page = visit(client, "/computers", revoked="1").text
    assert "Revoked." in page
    assert "DESKTOP-PC" not in page
    assert client.post(f"/computers/{cid}/revoke", data={"csrf_token": _token(client)}).status_code == 404


def test_the_pairing_code_is_never_needed_in_a_url(client, helper):
    """Secrets travel in POST bodies only, since server.log records every
    request line. The only GET the flow uses carries no code."""
    _login_admin(client)
    started = _start(helper)
    page = client.get("/computers").text
    assert started["user_code"] not in page
    assert 'action="/computers/pair"' in page
    assert 'method="post"' in page


def test_the_pairing_module_constants_are_the_documented_ones():
    assert pairing.PAIRING_LIFETIME == timedelta(minutes=10)
    assert pairing.POLL_INTERVAL_SECONDS == 2
    assert pairing.MAX_PENDING_PAIRINGS == 20
    assert pairing.LAST_SEEN_THROTTLE == timedelta(seconds=60)


def test_revoking_a_computer_is_in_the_deletions_log(client, helper, caplog):
    _login_admin(client)
    paid = _pair(client, helper)
    cid = paid["computer"]["id"]

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        client.post(f"/computers/{cid}/revoke", data={"csrf_token": _token(client)}, follow_redirects=False)

    assert [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"] == [
        f"owner revoked the computer “DESKTOP-PC” of owner (computer {cid})"
    ]
