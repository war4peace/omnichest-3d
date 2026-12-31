"""The helper relay over HTTP (architecture.md, "The helper relay"): the
helper's wait and result calls (routes_helper_api.py), the browser's open
and status calls (routes_open.py), the "Open in ..." menu the library
pages draw from them, and what the Computers page shows of it.

One app per test. The browser is a TestClient with a login; each helper
is a second, cookie-less TestClient over the SAME app, since the relay
lives in that app's memory. `client=(address, port)` sets the address
each one appears to come from. Waits are shrunk to a fraction of a
second, and the one test that needs a wait to be woken mid-hold runs
both sides concurrently over httpx's ASGITransport.
"""

import asyncio
import logging
import re
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import activity, helper_dist, pairing, session_prefs
from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.relay import Relay

API = "/api/helper/v1"
HTMX = {"HX-Request": "true"}
HOME = "192.0.2.10"
SLICERS = [
    {
        "id": "prusaslicer",
        "name": "PrusaSlicer",
        "version": "2.9.6",
        "technologies": ["fdm"],
        "formats": ["stl", "3mf"],
    },
    {"id": "chitubox", "name": "CHITUBOX", "version": "1.9.5", "technologies": ["resin"], "formats": ["stl"]},
]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(relay_mod, "TICK_SECONDS", 0.05)


@pytest.fixture
def config(tmp_path):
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
def client(config):
    with TestClient(create_app(config), client=(HOME, 50000)) as c:
        yield c


@pytest.fixture
def conn(config, client):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


@pytest.fixture
def clock(client):
    """The app's relay on a clock the test moves by hand."""
    fake = Clock()
    client.app.state.relay = Relay(clock=fake)
    return fake


def _helper(client, address=HOME) -> TestClient:
    return TestClient(client.app, client=(address, 50000))


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _token(client) -> str:
    return _csrf(client.get("/computers").text)


def _login_as(client, conn, name="owner", role="admin") -> int:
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


def _pair(client, conn, user_id, name="DESKTOP-PC") -> tuple[int, str]:
    """A computer paired to `user_id`: its id and its key."""
    helper = _helper(client)
    started = helper.post(f"{API}/pairings", json={"computer_name": name}).json()
    assert library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), user_id)
    paid = helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]}).json()
    return paid["computer"]["id"], paid["api_key"]


def _state(config, **changes):
    body = {
        "helper": {
            "version": "0.1.0",
            "platform": "windows",
            "kinds": ["open", "identify", "open_folder", "open_models", "show_file"],
        },
        "slicers": SLICERS,
        "libraries": [{"root": str(config.stl_out_path)}],
    }
    body.update(changes)
    return body


def _wait(client, key, config, address=HOME, **changes):
    return _helper(client, address).post(
        f"{API}/wait", json=_state(config, **changes), headers={"Authorization": f"Bearer {key}"}
    )


def _result(client, key, request_id, **body):
    return _helper(client).post(
        f"{API}/requests/{request_id}/result",
        json={"ok": True, **body},
        headers={"Authorization": f"Bearer {key}"},
    )


def _seed_pack(config, files=("Base 2.stl",), folder="Anime/Some Pack") -> tuple[int, dict[str, int]]:
    conn = library_db.connect(config.config_path)
    dest = Path(config.stl_out_path) / folder
    dest.mkdir(parents=True)
    for name in files:
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        (dest / name).write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=f"unit-{folder}",
        display_name=dest.name,
        kind="single_archive",
        sources=[f"/stl_dl/{dest.name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    return pack_id, models


def _open(client, pack_id, model_id, slicer="prusaslicer", headers=HTMX, token=None):
    return client.post(
        f"/packs/{pack_id}/open/{model_id}",
        data={"slicer": slicer, "csrf_token": token or _token(client)},
        headers=headers,
    )


def _request_id(html: str) -> str:
    return re.search(r'hx-get="/open-requests/([^"]+)"', html).group(1)


def _status(client, request_id):
    return client.get(f"/open-requests/{request_id}", headers=HTMX)


@pytest.fixture
def ready(client, conn, config):
    """The admin logged in, one computer paired and waiting at the
    browser's address, and a pack with one STL in it."""
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    assert _wait(client, key, config).json()["requests"] == []
    pack_id, models = _seed_pack(config)
    return {
        "user_id": user_id,
        "computer_id": computer_id,
        "key": key,
        "pack_id": pack_id,
        "model_id": models["Base 2.stl"],
    }


# --- the wait ----------------------------------------------------------


def test_a_wait_needs_a_key(client, config):
    resp = _helper(client).post(f"{API}/wait", json=_state(config))
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "changes",
    [
        {"helper": None},
        {"slicers": [{**SLICERS[0], "id": "Prusa Slicer"}]},
        {"slicers": [{**SLICERS[0], "technologies": ["sla"]}]},
        {"slicers": [{**SLICERS[0], "technologies": []}]},
        {"slicers": [{**SLICERS[0], "formats": ["st l"]}]},
        {"slicers": [{**SLICERS[0], "formats": []}]},
        {"slicers": [SLICERS[0], SLICERS[0]]},
        {"slicers": [{**SLICERS[0], "id": f"s{n}"} for n in range(33)]},
    ],
)
def test_a_bad_state_is_refused(client, conn, config, changes):
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    assert _wait(client, key, config, **changes).status_code == 422


def test_an_empty_wait_answers_nothing_and_shows_the_helper_running(client, conn, config, tmp_path, monkeypatch):
    # A server that has built no helper offers none.
    monkeypatch.setattr(helper_dist, "HELPER_DIR", tmp_path / "unbuilt")
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    page = client.get("/computers").text
    assert "Not running" in page
    assert "never connected" in page

    resp = _wait(client, key, config, address="::ffff:192.0.2.10")
    assert resp.status_code == 200
    assert resp.json() == {
        "requests": [],
        "wait": 0,
        "libraries": [{"root": str(config.stl_out_path), "label": config.stl_out_path.name, "share": None}],
        # An admin's computer is told of the download folder;
        # test_webui_open_downloads.py has the rest.
        "downloads": {"root": str(config.stl_dl_path), "share": None},
        # No print folder is set here; test_webui_open_prints.py has one.
        "prints": [],
        "tested_slicers": ["bambustudio", "chitubox", "cura", "lychee", "orcaslicer", "prusaslicer"],
        "activity": activity.running_stamp(client.app.state),
        "helper": None,
    }

    page = client.get("/computers").text
    assert "Running" in page
    assert "at 192.0.2.10" in page
    assert "version 0.1.0" in page
    assert "PrusaSlicer 2.9.6" in page
    assert "CHITUBOX 1.9.5" in page
    assert f"/computers/{computer_id}/identify" in page
    assert "No folder set for this library" not in page
    assert "matched by this browser&#39;s address" in page


def test_what_a_helper_reports_is_cleaned(client, conn, config):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    slicer = {**SLICERS[0], "name": "  Prusa\u202eSlicer\u200b ", "version": "2.9.6\x00", "formats": [".STL", " 3MF "]}
    unknown = {"helper": {"version": "9", "platform": "windows", "kinds": ["open", "teleport"], "extra": 1}}
    assert _wait(client, key, config, slicers=[slicer], **unknown).status_code == 200
    state = client.app.state.relay.link(computer_id).state
    assert state.kinds == {"open"}
    assert state.slicers[0].name == "PrusaSlicer"
    assert state.slicers[0].version == "2.9.6"
    assert state.slicers[0].formats == {"stl", "3mf"}


def test_a_helper_without_a_folder_for_this_library_says_so(client, conn, config):
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    _wait(client, key, config, libraries=[{"root": "/somewhere/else"}])
    assert "No folder set for this library" in client.get("/computers").text


def test_a_wait_whose_visit_cannot_take_the_write_lock_still_answers(client, conn, config, caplog):
    """The live server's one `database is locked` was a wait whose
    once-a-minute visit sat out the 30 s busy timeout behind a
    disk-writeback stall and then answered 500, so the helper said it
    could not reach the server. Now the visit is skipped after half a
    second, and the next wait records it."""
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    stale = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with conn:
        conn.execute("UPDATE client_computers SET last_seen_at = ?", (stale,))
    holder = library_db.connect(config.config_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with caplog.at_level(logging.INFO, logger="omnichest3d.webui.deps"):
            resp = _wait(client, key, config)
        took = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()

    assert resp.status_code == 200
    assert took < 5, took  # half a second for the lock, not the 30 s busy timeout
    assert library_db.get_client_computer(conn, computer_id)["last_seen_at"] == stale
    assert "did not record the visit of computer 'DESKTOP-PC'" in caplog.text
    assert _wait(client, key, config).status_code == 200
    assert library_db.get_client_computer(conn, computer_id)["last_seen_at"] > stale


def test_a_stopping_server_sends_its_helpers_away(client, ready, config):
    client.app.state.stopping = lambda: True
    resp = _wait(client, ready["key"], config)
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


# --- opening, end to end -----------------------------------------------


def test_a_model_is_opened_end_to_end(client, config, ready):
    queued = _open(client, ready["pack_id"], ready["model_id"])
    assert queued.status_code == 200
    assert "Waiting for DESKTOP-PC&#39;s helper" in queued.text
    request_id = _request_id(queued.text)

    handed = _wait(client, ready["key"], config).json()["requests"]
    assert len(handed) == 1
    job = handed[0]
    assert job["id"] == request_id
    assert job["kind"] == "open"
    assert job["slicer"] == "prusaslicer"
    assert job["model"] == {
        "id": ready["model_id"],
        "pack_id": ready["pack_id"],
        "name": "Base 2.stl",
        "format": "stl",
        "technology": None,
        "size_bytes": len(b"solid stub"),
    }
    assert job["library_root"] == str(config.stl_out_path)
    assert job["path"] == ["Anime", "Some Pack", "Base 2.stl"]
    assert Path(job["library_root"], *job["path"]).is_file()
    assert job["requested_by"] == "owner"
    assert "Sent to DESKTOP-PC" in _status(client, request_id).text

    assert _result(client, ready["key"], request_id).status_code == 204
    done = _status(client, request_id)
    assert done.status_code == 200
    assert "Opened Base 2.stl in PrusaSlicer on DESKTOP-PC." in done.text
    assert "hx-get" not in done.text
    assert "open-status-ok" in done.text


def test_a_failure_comes_back_with_its_reason(client, config, ready):
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    _wait(client, ready["key"], config)
    detail = r"\\tower\software\Anime\Some Pack\Base 2.stl"
    assert _result(client, ready["key"], request_id, ok=False, error="not_found", detail=detail).status_code == 204
    page = _status(client, request_id).text
    assert "DESKTOP-PC could not open Base 2.stl: the file is not where its helper looked." in page
    assert "\\\\tower\\software\\Anime\\Some Pack\\Base 2.stl" in page
    assert "open-status-failed" in page


def test_an_unknown_failure_code_is_a_problem_all_the_same(client, config, ready):
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    _wait(client, ready["key"], config)
    assert _result(client, ready["key"], request_id, ok=False, error="gremlins").status_code == 204
    assert "its helper reported a problem" in _status(client, request_id).text


def test_a_result_is_taken_once_and_only_from_its_computer(client, conn, config, ready):
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    assert _result(client, ready["key"], request_id).status_code == 404, "not handed over yet"
    _wait(client, ready["key"], config)

    _, other_key = _pair(client, conn, ready["user_id"], name="Laptop")
    assert _result(client, other_key, request_id).status_code == 404
    assert _result(client, ready["key"], "no-such-request").status_code == 404
    assert _result(client, ready["key"], "x" * 65).status_code == 404
    assert _result(client, "omnichest_nonsense", request_id).status_code == 401

    assert _result(client, ready["key"], request_id).status_code == 204
    assert _result(client, ready["key"], request_id, ok=False).status_code == 409


def test_a_request_nobody_picks_up_expires(client, config, ready, clock):
    _wait(client, ready["key"], config)  # online on the new relay
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    clock.now += relay_mod.DELIVERY_TIMEOUT_SECONDS + 1
    page = _status(client, request_id).text
    assert "DESKTOP-PC&#39;s helper did not pick this up. Is it running?" in page
    assert "hx-get" not in page


def test_a_request_without_an_answer_is_unanswered(client, config, ready, clock):
    _wait(client, ready["key"], config)
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    _wait(client, ready["key"], config)
    clock.now += relay_mod.RESULT_TIMEOUT_SECONDS + 1
    assert "DESKTOP-PC&#39;s helper did not answer." in _status(client, request_id).text


def test_a_status_is_only_for_its_own_user(client, conn, config, ready):
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    _login_as(client, conn, "family", role="viewer")
    for asked in (request_id, "no-such-request"):
        resp = _status(client, asked)
        assert resp.status_code == 200
        assert "no longer known" in resp.text
        assert "hx-get" not in resp.text


def test_without_javascript_the_status_is_a_page_that_refreshes(client, ready):
    resp = _open(client, ready["pack_id"], ready["model_id"], headers={})
    assert "<h2>Open on your computer</h2>" in resp.text
    # Who is logged in is the menu button's tooltip.
    assert 'title="Logged in as owner"' in resp.text, "the page keeps the site's navigation"
    request_id = _request_id(resp.text)
    assert f'content="2; url=/open-requests/{request_id}?back=/packs/{ready["pack_id"]}"' in resp.text
    assert f'href="/packs/{ready["pack_id"]}">Back' in resp.text

    page = client.get(f"/open-requests/{request_id}?back=//evil.example/x").text
    assert "evil.example" not in page
    assert client.get("/open-requests/nope", follow_redirects=False).status_code == 200


def test_a_waiting_helper_is_woken_by_the_click(client, config, ready, monkeypatch):
    # Long enough that only the click can end the wait in time.
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    monkeypatch.setattr(relay_mod, "TICK_SECONDS", 10.0)
    token = _token(client)
    cookies = dict(client.cookies)
    app = client.app

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=(HOME, 50000))
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://test") as helper,
            httpx.AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as browser,
        ):

            async def click():
                await asyncio.sleep(0.2)
                return await browser.post(
                    f"/packs/{ready['pack_id']}/open/{ready['model_id']}",
                    data={"slicer": "chitubox", "csrf_token": token},
                    headers=HTMX,
                )

            started = time.monotonic()
            waited, clicked = await asyncio.gather(
                helper.post(f"{API}/wait", json=_state(config), headers={"Authorization": f"Bearer {ready['key']}"}),
                click(),
            )
            return waited, clicked, time.monotonic() - started

    waited, clicked, elapsed = asyncio.run(scenario())
    assert "Waiting for DESKTOP-PC" in clicked.text
    assert [r["slicer"] for r in waited.json()["requests"]] == ["chitubox"]
    assert elapsed < 5.0


def test_a_revoke_ends_a_wait_at_once(client, config, ready, monkeypatch):
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    monkeypatch.setattr(relay_mod, "TICK_SECONDS", 10.0)
    token = _token(client)
    cookies = dict(client.cookies)
    app = client.app

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=(HOME, 50000))
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://test") as helper,
            httpx.AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as browser,
        ):

            async def revoke():
                await asyncio.sleep(0.2)
                return await browser.post(f"/computers/{ready['computer_id']}/revoke", data={"csrf_token": token})

            started = time.monotonic()
            waited, _ = await asyncio.gather(
                helper.post(f"{API}/wait", json=_state(config), headers={"Authorization": f"Bearer {ready['key']}"}),
                revoke(),
            )
            return waited, time.monotonic() - started

    waited, elapsed = asyncio.run(scenario())
    assert waited.status_code == 401
    assert elapsed < 5.0


def test_a_computer_revoked_behind_the_relays_back_gets_nothing(client, conn, config, ready, monkeypatch):
    """No hook told the relay (a user deleted with SQL, say) while the
    helper was waiting: the key is checked again before anything is
    handed over, and the request is withdrawn rather than delivered.

    Queued on the relay directly, since the open route itself already
    refuses a computer the database no longer lists."""
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    monkeypatch.setattr(relay_mod, "TICK_SECONDS", 10.0)
    app = client.app

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=(HOME, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as helper:

            async def delete_then_queue():
                await asyncio.sleep(0.2)
                library_db.delete_client_computer(conn, ready["computer_id"])
                return app.state.relay.enqueue(
                    kind="identify",
                    user_id=ready["user_id"],
                    computer_id=ready["computer_id"],
                    payload={},
                    requested_by="owner",
                )

            return await asyncio.gather(
                helper.post(f"{API}/wait", json=_state(config), headers={"Authorization": f"Bearer {ready['key']}"}),
                delete_then_queue(),
            )

    waited, queued = asyncio.run(scenario())
    assert waited.status_code == 401
    assert "revoked or paired again" in _status(client, queued.id).text


def test_re_pairing_over_an_entry_ends_the_old_keys_wait(client, conn, config, ready):
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    helper = _helper(client)
    started = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"}).json()
    code = pairing.normalize_user_code(started["user_code"])
    library_db.approve_computer_pairing(conn, code, ready["user_id"], ready["computer_id"])
    helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]})
    assert client.app.state.relay.link(ready["computer_id"]) is None
    assert "revoked or paired again" in _status(client, request_id).text
    assert _wait(client, ready["key"], config).status_code == 401


# --- what an open is refused for ---------------------------------------


def test_a_model_the_user_cannot_see_is_not_found(client, conn, config, ready):
    other_pack, other_models = _seed_pack(config, files=("x.stl",), folder="Other/Pack")
    assert _open(client, ready["pack_id"], other_models["x.stl"]).status_code == 404
    assert _open(client, ready["pack_id"], 99999).status_code == 404

    library_db.set_pack_hidden(conn, [ready["pack_id"]], hidden=True)
    family = _login_as(client, conn, "family", role="viewer")
    _, key = _pair(client, conn, family, name="Kids PC")
    _wait(client, key, config)
    assert _open(client, ready["pack_id"], ready["model_id"]).status_code == 404


def _refusal(client, ready, **kwargs) -> str:
    resp = _open(client, ready["pack_id"], ready["model_id"], **kwargs)
    assert resp.status_code == 200
    assert "hx-get" not in resp.text
    assert "open-status-failed" in resp.text
    return resp.text


def test_a_missing_file_is_refused_before_any_computer_is_asked(client, config, ready):
    (Path(config.stl_out_path) / "Anime/Some Pack/Base 2.stl").unlink()
    page = _refusal(client, ready)
    assert "missing on the server" in page
    assert _wait(client, ready["key"], config).json()["requests"] == []


def test_a_file_outside_the_library_is_refused(client, conn, config, ready, tmp_path):
    target = Path(config.stl_out_path) / "Anime/Some Pack/Base 2.stl"
    outside = tmp_path / "secret.stl"
    outside.write_bytes(b"solid secret")
    target.unlink()
    target.symlink_to(outside)
    assert "not inside the library" in _refusal(client, ready)

    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "Base 2.stl").parent.mkdir(parents=True)
    (elsewhere / "Base 2.stl").write_bytes(b"solid")
    with conn:
        conn.execute("UPDATE packs SET stl_out_path = ? WHERE id = ?", (str(elsewhere), ready["pack_id"]))
    assert "not inside the library" in _refusal(client, ready)


def test_no_running_helper_is_refused(client, conn, config):
    user_id = _login_as(client, conn)
    _pair(client, conn, user_id)
    pack_id, models = _seed_pack(config)
    resp = _open(client, pack_id, models["Base 2.stl"])
    assert "None of your computers has the OmniChest 3D helper running." in resp.text
    assert 'href="/computers#this-browser"' in resp.text


def test_a_helper_at_another_address_is_offered_not_used(client, conn, config):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    _wait(client, key, config, address="192.0.2.99")
    pack_id, models = _seed_pack(config)
    page = _open(client, pack_id, models["Base 2.stl"]).text
    assert "None of your computers with the helper running is at this browser&#39;s address" in page
    assert "choose it on the Computers page" in page
    assert "choose it below" in client.get("/computers").text


def test_a_pinned_computer_that_is_not_running_is_said_so(client, conn, config, ready):
    laptop, _ = _pair(client, conn, ready["user_id"], name="Laptop")
    client.post("/computers/this-browser", data={"computer": str(laptop), "csrf_token": _token(client)})
    assert "Laptop&#39;s helper is not running." in _refusal(client, ready)
    assert (
        "Models open on Laptop, chosen for this browser. Its helper is not running right now."
        in client.get("/computers").text
    )


def test_a_revoked_computers_choice_passes_to_no_computer_paired_after(client, conn, config, ready):
    """This browser's choice is kept by the computer's id, and a revoke
    does not reach it. The next computer paired took the revoked one's
    id, and the Computers page said it was chosen for this browser, which
    nobody had done."""
    old, _ = _pair(client, conn, ready["user_id"], name="OLD-DESKTOP")
    token = _token(client)
    client.post("/computers/this-browser", data={"computer": str(old), "csrf_token": token})
    assert "Models open on OLD-DESKTOP, chosen for this browser." in client.get("/computers").text
    revoked = client.post(f"/computers/{old}/revoke", data={"csrf_token": token}, follow_redirects=False)
    assert revoked.status_code == 303

    new, _ = _pair(client, conn, ready["user_id"], name="NEW-LAPTOP")

    assert new > old
    page = client.get("/computers").text
    assert "NEW-LAPTOP" in page
    assert "chosen for this browser" not in page


@pytest.mark.parametrize("root", ["/somewhere/else", None])
def test_a_helper_without_a_folder_for_this_library_is_not_sent_the_model(client, config, ready, root):
    _wait(client, ready["key"], config, libraries=[{"root": root}])
    assert "DESKTOP-PC&#39;s helper has no folder set for this library." in _refusal(client, ready)


def test_a_slicer_the_helper_did_not_report_is_refused(client, ready):
    assert "DESKTOP-PC&#39;s helper did not report that slicer." in _refusal(client, ready, slicer="cura")
    assert "did not report that slicer" in _refusal(client, ready, slicer="")


def test_a_format_the_slicer_does_not_open_is_refused(client, config, ready):
    pack_id, models = _seed_pack(config, files=("part.obj",), folder="Mech/Parts")
    resp = _open(client, pack_id, models["part.obj"])
    assert "PrusaSlicer on DESKTOP-PC does not open .obj files." in resp.text


def test_a_helper_that_cannot_open_is_not_asked_to(client, config, ready):
    _wait(client, ready["key"], config, helper={"version": "0.0.1", "platform": "windows", "kinds": ["identify"]})
    assert "cannot do this yet" in _refusal(client, ready)


def test_a_full_queue_is_refused(client, ready, monkeypatch):
    monkeypatch.setattr(relay_mod, "MAX_QUEUED_PER_COMPUTER", 1)
    _open(client, ready["pack_id"], ready["model_id"])
    assert "DESKTOP-PC already has requests waiting" in _refusal(client, ready)


def test_an_admin_never_reaches_another_accounts_computer(client, conn, config):
    """Same address, the only helper running - and still not a target."""
    family = library_db.add_user(conn, "family", role="viewer")
    _, family_key = _pair(client, conn, family, name="Kids PC")
    _login_as(client, conn)
    _wait(client, family_key, config)
    pack_id, models = _seed_pack(config)
    resp = _open(client, pack_id, models["Base 2.stl"])
    assert "None of your computers has the OmniChest 3D helper running." in resp.text
    assert _wait(client, family_key, config).json()["requests"] == []

    page = client.get("/computers").text
    assert "Kids PC" in page
    assert "/identify" not in page
    kids_pc = library_db.list_client_computers(conn, family)[0]["id"]
    token = _token(client)
    assert client.post(f"/computers/{kids_pc}/identify", data={"csrf_token": token}).status_code == 404
    pin = client.post("/computers/this-browser", data={"computer": str(kids_pc), "csrf_token": token})
    assert pin.status_code == 400
    assert "Choose one of your own computers." in pin.text


# --- which computer ----------------------------------------------------


def test_a_shared_address_needs_a_choice_and_the_choice_is_used(client, conn, config, ready):
    laptop, laptop_key = _pair(client, conn, ready["user_id"], name="Laptop")
    _wait(client, laptop_key, config)
    page = _refusal(client, ready)
    assert "Several computers with the helper running share this browser&#39;s address" in page

    token = _token(client)
    chosen = client.post("/computers/this-browser", data={"computer": str(laptop), "csrf_token": token}, headers=HTMX)
    assert chosen.status_code == 200
    assert "Models open on Laptop, chosen for this browser." in chosen.text
    assert f'<option value="{laptop}" selected>' in chosen.text

    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    assert _wait(client, ready["key"], config).json()["requests"] == []
    assert [r["id"] for r in _wait(client, laptop_key, config).json()["requests"]] == [request_id]


def test_choosing_no_computer_turns_opening_off_for_this_browser(client, ready):
    resp = client.post(
        "/computers/this-browser", data={"computer": "none", "csrf_token": _token(client)}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/computers#this-browser"
    assert "set to open models on no computer" in _refusal(client, ready)

    client.post("/computers/this-browser", data={"computer": "auto", "csrf_token": _token(client)})
    assert "Waiting for DESKTOP-PC" in _open(client, ready["pack_id"], ready["model_id"]).text


def test_a_bad_choice_is_refused_in_place(client, ready):
    resp = client.post("/computers/this-browser", data={"computer": "99", "csrf_token": _token(client)}, headers=HTMX)
    assert resp.status_code == 200
    assert "Choose one of your own computers." in resp.text
    assert '<option value="auto" selected>' in resp.text


def test_the_choice_ends_with_the_login(client, conn, ready):
    client.post("/computers/this-browser", data={"computer": "none", "csrf_token": _token(client)})
    prefs = client.app.state.session_prefs
    session = library_db.session_key(client.cookies.get("omnichest_session"))  # kept by the session's hash
    assert prefs.get(session, session_prefs.OPEN_TARGET, "unset") == "none"
    client.post("/logout", data={"csrf_token": _token(client)})
    assert prefs.get(session, session_prefs.OPEN_TARGET, "unset") == "unset"


# --- identify ----------------------------------------------------------


def test_identify_goes_to_the_helper_and_back(client, config, ready):
    resp = client.post(f"/computers/{ready['computer_id']}/identify", data={"csrf_token": _token(client)}, headers=HTMX)
    assert "Waiting for DESKTOP-PC" in resp.text
    request_id = _request_id(resp.text)
    handed = _wait(client, ready["key"], config).json()["requests"]
    assert handed == [
        {
            "id": request_id,
            "kind": "identify",
            "browser_address": HOME,
            "requested_by": "owner",
            "requested_at": handed[0]["requested_at"],
        }
    ]
    _result(client, ready["key"], request_id)
    assert "DESKTOP-PC answered: its helper can be reached from here." in _status(client, request_id).text


def test_identify_needs_a_running_helper(client, conn, ready):
    laptop, _ = _pair(client, conn, ready["user_id"], name="Laptop")
    page = client.get("/computers").text
    assert f"/computers/{laptop}/identify" not in page
    resp = client.post(f"/computers/{laptop}/identify", data={"csrf_token": _token(client)}, headers=HTMX)
    assert "Laptop&#39;s helper is not running." in resp.text


def test_no_page_shows_a_secret(client, config, ready):
    request_id = _request_id(_open(client, ready["pack_id"], ready["model_id"]).text)
    pages = [
        client.get("/computers").text,
        _status(client, request_id).text,
        _open(client, ready["pack_id"], ready["model_id"], headers={}).text,
    ]
    for page in pages:
        assert ready["key"] not in page
        assert ready["key"].removeprefix("omnichest_") not in page


# --- the buttons -------------------------------------------------------


def _menu(client, pack_id, model_id, **params):
    return client.get(f"/packs/{pack_id}/models/{model_id}/open-menu", params=params, headers=HTMX)


def _slicer_names(html: str) -> list[str]:
    return re.findall(r'name="slicer" value="([^"]+)"', html)


def _row_html(page: str, model_id: int) -> str:
    """One model's <tr> out of a whole page - the page also carries the
    menu's dismiss script, which mentions its class names."""
    start = page.index(f'<tr id="model-{model_id}"')
    return page[start : page.index("</tr>", start)]


def test_a_pack_page_says_nothing_about_opening_without_a_paired_computer(client, conn, config):
    _login_as(client, conn)
    pack_id, models = _seed_pack(config)
    model_id = models["Base 2.stl"]
    for page in (client.get(f"/packs/{pack_id}"), client.get(f"/packs/{pack_id}/models/{model_id}/view")):
        assert page.status_code == 200
        assert "row-open" not in page.text
        assert "open-menu" not in page.text
        # What was always there is still there.
        assert f"/packs/{pack_id}/download/{model_id}" in page.text


def test_a_paired_computer_puts_an_open_link_on_the_row(client, conn, config):
    """Paired is enough - the link is what leads to the sentence saying
    the helper is not running, so it cannot wait for one to be online."""
    user_id = _login_as(client, conn)
    _pair(client, conn, user_id)
    pack_id, models = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}")
    assert "row-open" in page.text
    assert f"/packs/{pack_id}/models/{models['Base 2.stl']}/open-menu" in page.text


def test_the_answer_is_pinned_with_the_selection_bar(client, conn, config):
    """One pinned block, not two: the helper's answer and the selection
    bar would pin at the same height and cover each other."""
    user_id = _login_as(client, conn)
    _pair(client, conn, user_id)
    pack_id, _ = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    head = page[page.index('<div class="list-head">') : page.index('<div id="pack-models">')]
    assert 'id="model-selection"' in head
    assert '<div id="open-status" class="open-status-area"></div>' in head


def test_the_menu_lists_the_slicers_that_open_this_file(client, config, ready):
    page = _menu(client, ready["pack_id"], ready["model_id"])
    assert page.status_code == 200
    assert "Open on DESKTOP-PC" in page.text
    assert _slicer_names(page.text) == ["prusaslicer", "chitubox"]
    assert "PrusaSlicer 2.9.6" in page.text
    assert "CHITUBOX 1.9.5" in page.text
    # The row is still a row, and Download has not moved.
    assert f'id="model-{ready["model_id"]}"' in page.text
    assert f"/packs/{ready['pack_id']}/download/{ready['model_id']}" in page.text


def test_the_menu_leaves_out_a_slicer_that_does_not_take_the_format(client, config, ready):
    """CHITUBOX reported stl only, so it is not offered for the 3mf -
    which is the same test open_model would refuse on."""
    pack_id, models = _seed_pack(config, files=("Plate.3mf",), folder="Anime/Other")
    page = _menu(client, pack_id, models["Plate.3mf"])
    assert _slicer_names(page.text) == ["prusaslicer"]


def test_a_format_no_slicer_takes_says_so(client, config, ready):
    pack_id, models = _seed_pack(config, files=("Boat.lys",), folder="Anime/Resin")
    page = _menu(client, pack_id, models["Boat.lys"])
    assert _slicer_names(page.text) == []
    assert "No slicer on DESKTOP-PC opens a .lys file." in page.text


@pytest.mark.parametrize("technology", ["resin", "fdm", "both", None])
def test_a_declared_technology_never_narrows_the_menu(client, conn, config, ready, technology):
    """A resin pack can be printed on an FDM machine by resizing it and
    adding supports, so the mark says what a model was drawn for, not
    what may be done with it."""
    library_db.set_model_print_technology(conn, ready["model_id"], technology)
    assert _slicer_names(_menu(client, ready["pack_id"], ready["model_id"]).text) == [
        "prusaslicer",
        "chitubox",
    ]


def test_a_packs_technology_does_not_narrow_it_either(client, conn, config, ready):
    library_db.set_pack_print_technology(conn, ready["pack_id"], "resin")
    assert _slicer_names(_menu(client, ready["pack_id"], ready["model_id"]).text) == [
        "prusaslicer",
        "chitubox",
    ]


def test_the_menu_says_so_when_the_helper_is_not_running(client, conn, config):
    user_id = _login_as(client, conn)
    _pair(client, conn, user_id)
    pack_id, models = _seed_pack(config)
    page = _menu(client, pack_id, models["Base 2.stl"])
    assert _slicer_names(page.text) == []
    assert "None of your computers has the OmniChest 3D helper running." in page.text
    assert "/computers#this-browser" in page.text


def test_the_menu_says_so_when_the_helper_has_another_library(client, config, ready):
    _wait(client, ready["key"], config, libraries=[{"root": "D:\\somewhere else"}])
    page = _menu(client, ready["pack_id"], ready["model_id"])
    assert _slicer_names(page.text) == []
    assert "DESKTOP-PC&#39;s helper has no folder set for this library." in page.text


def test_the_open_link_opens_the_menu_without_htmx(client, config, ready):
    """The no-JS half: the link is a real link to this pack page carrying
    `open=`, and it keeps the search it was clicked in."""
    page = client.get(f"/packs/{ready['pack_id']}", params={"open": ready["model_id"], "q": "base"})
    assert page.status_code == 200
    assert "Open on DESKTOP-PC" in page.text
    assert _slicer_names(page.text) == ["prusaslicer", "chitubox"]
    assert 'value="base"' in page.text


def test_the_menu_route_refuses_a_model_that_is_not_this_users_to_see(client, conn, config, ready):
    other_pack, other_models = _seed_pack(config, files=("Base 2.stl",), folder="Anime/Second")
    # A model of another pack, through this pack's URL.
    assert _menu(client, ready["pack_id"], other_models["Base 2.stl"]).status_code == 404
    assert _menu(client, other_pack, ready["model_id"]).status_code == 404
    assert _menu(client, ready["pack_id"], 9999).status_code == 404


def test_a_button_posts_exactly_what_the_open_route_accepts(client, config, ready):
    """The anti-drift test: the click is made out of the menu's own
    markup, so the button and the route cannot part company."""
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    action = re.search(r'<form class="inline-form" method="post" action="([^"]+)"', menu).group(1)
    posted = client.post(
        action,
        data={"slicer": _slicer_names(menu)[0], "csrf_token": _csrf(menu)},
        headers=HTMX,
    )
    assert posted.status_code == 200
    assert "Waiting for DESKTOP-PC&#39;s helper" in posted.text
    handed = _wait(client, ready["key"], config).json()["requests"]
    assert [job["slicer"] for job in handed] == ["prusaslicer"]
    assert handed[0]["id"] == _request_id(posted.text)


def test_a_choice_answers_in_the_pages_one_status_area(client, config, ready):
    """The menu shuts as soon as a choice is made, so the answer cannot
    live inside it."""
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert 'hx-target="#open-status"' in menu
    assert "open-slot" not in menu
    page = client.get(f"/packs/{ready['pack_id']}").text
    assert 'id="open-status"' in page
    # And it is outside the region a search swaps, or a filtered list
    # would take the answer with it.
    assert page.index('id="open-status"') < page.index('id="pack-models"')


def test_the_button_keeps_one_word_whether_the_menu_is_open_or_shut(client, config, ready):
    shut = _row_html(client.get(f"/packs/{ready['pack_id']}").text, ready["model_id"])
    open_ = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert "Close" not in open_
    for page in (shut, open_):
        assert "Open&hellip;" in page
    # Only the URL flips, which is what shuts it with no JavaScript.
    assert "close=1" in open_ and "close=1" not in shut


def test_the_open_menu_floats_and_leaves_the_row_alone(client, config, ready):
    """In the flow it grew the column by every slicer name and made each
    row its own height. So the cell's own contents must not change when
    the menu opens - only the word on the link - and the menu itself
    must be out of the flow."""
    shut = _row_html(client.get(f"/packs/{ready['pack_id']}").text, ready["model_id"])
    open_ = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert "open-pop" in open_ and "open-pop" not in shut
    # The panel hangs off the link's own wrapper, not the cell: relative
    # positioning on a <td> let it escape to the page edge.
    assert 'class="open-anchor"' in shut and 'class="open-anchor"' in open_
    for page in (shut, open_):
        assert f"/packs/{ready['pack_id']}/download/{ready['model_id']}" in page
        assert "row-open" in page
    assert "Open&hellip;" in shut and "Open&hellip;" in open_


def test_the_menu_shuts_again(client, config, ready):
    closed = client.get(
        f"/packs/{ready['pack_id']}/models/{ready['model_id']}/open-menu",
        params={"close": 1},
        headers=HTMX,
    )
    assert closed.status_code == 200
    assert "open-pop" not in closed.text
    assert "Open&hellip;" in closed.text
    assert "close=1" not in closed.text
    # And with no JavaScript, by a plain link back to the pack page.
    page = client.get(f"/packs/{ready['pack_id']}").text
    assert "open-pop" not in _row_html(page, ready["model_id"])


def test_the_model_page_lists_the_slicers(client, config, ready):
    page = client.get(f"/packs/{ready['pack_id']}/models/{ready['model_id']}/view")
    assert page.status_code == 200
    assert "Open on DESKTOP-PC" in page.text
    assert _slicer_names(page.text) == ["prusaslicer", "chitubox"]
    assert f"/packs/{ready['pack_id']}/download/{ready['model_id']}" in page.text


# --- opening a pack's folder -------------------------------------------


def _open_folder(client, pack_id, headers=HTMX, token=None, folder=None):
    data = {"csrf_token": token or _token(client)}
    if folder is not None:
        data["folder"] = folder
    return client.post(f"/packs/{pack_id}/open-folder", data=data, headers=headers)


def test_a_pack_folder_is_opened_end_to_end(client, config, ready):
    queued = _open_folder(client, ready["pack_id"])
    assert queued.status_code == 200
    assert "Waiting for DESKTOP-PC&#39;s helper" in queued.text
    request_id = _request_id(queued.text)

    handed = _wait(client, ready["key"], config).json()["requests"]
    assert len(handed) == 1
    job = handed[0]
    assert job["id"] == request_id
    assert job["kind"] == "open_folder"
    assert job["pack"] == {"id": ready["pack_id"], "name": "Some Pack"}
    assert job["library_root"] == str(config.stl_out_path)
    # Category, then pack: the helper joins these onto its own folder for
    # the library, which is what makes the path right on every machine.
    assert job["path"] == ["Anime", "Some Pack"]
    assert Path(job["library_root"], *job["path"]).is_dir()
    assert "slicer" not in job and "model" not in job

    assert _result(client, ready["key"], request_id).status_code == 204
    done = _status(client, request_id)
    assert "Opened Some Pack in Explorer on DESKTOP-PC." in done.text
    assert "open-status-ok" in done.text
    assert "hx-get" not in done.text


def test_a_folder_failure_says_it_was_the_folder(client, config, ready):
    detail = r"\\tower\stl_lib\Anime\Some Pack"
    for error, reason in (
        ("not_found", "the folder is not where its helper looked"),
        ("share_closed", "its library&#39;s share is not open there, and its helper offers to open it"),
        ("launch_failed", "Explorer did not open it"),
    ):
        request_id = _request_id(_open_folder(client, ready["pack_id"]).text)
        _wait(client, ready["key"], config)
        _result(client, ready["key"], request_id, ok=False, error=error, detail=detail)
        failed = _status(client, request_id).text
        assert f"DESKTOP-PC could not open Some Pack: {reason}." in failed
        assert detail in failed
        assert "open-status-failed" in failed


def test_a_linux_computers_folder_is_opened_in_its_file_manager(client, config, ready):
    """A Linux helper's folder opens in whichever file manager the desktop
    has, not Explorer: named by the platform its helper reported when the
    request was made."""
    linux = {"version": "0.1.0", "platform": "linux", "kinds": ["open", "identify", "open_folder", "show_file"]}
    _wait(client, ready["key"], config, helper=linux)
    request_id = _request_id(_open_folder(client, ready["pack_id"]).text)
    _wait(client, ready["key"], config, helper=linux)
    _result(client, ready["key"], request_id)
    assert "Opened Some Pack in the file manager on DESKTOP-PC." in _status(client, request_id).text

    request_id = _request_id(_open_folder(client, ready["pack_id"]).text)
    _wait(client, ready["key"], config, helper=linux)
    _result(client, ready["key"], request_id, ok=False, error="launch_failed", detail="no file manager answered")
    assert "DESKTOP-PC could not open Some Pack: the file manager did not open it." in _status(client, request_id).text


def test_a_macs_folder_is_opened_in_finder(client, config, ready):
    """A Mac helper names its platform as Go does, "darwin", and its
    folder opens in Finder."""
    mac = {"version": "0.1.4", "platform": "darwin", "kinds": ["open", "identify", "open_folder", "show_file"]}
    _wait(client, ready["key"], config, helper=mac)
    request_id = _request_id(_open_folder(client, ready["pack_id"]).text)
    _wait(client, ready["key"], config, helper=mac)
    _result(client, ready["key"], request_id)
    assert "Opened Some Pack in Finder on DESKTOP-PC." in _status(client, request_id).text

    request_id = _request_id(_open_folder(client, ready["pack_id"]).text)
    _wait(client, ready["key"], config, helper=mac)
    _result(client, ready["key"], request_id, ok=False, error="launch_failed", detail="open said no")
    assert "DESKTOP-PC could not open Some Pack: Finder did not open it." in _status(client, request_id).text


def test_the_folder_the_page_shows_is_the_one_opened(client, conn, config):
    """Inside a folder of the pack, Open folder opens that folder and
    not the pack's top folder."""
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    _wait(client, key, config)
    pack_id, _ = _seed_pack(config, files=("Roof/Round Roof/Top.stl", "Base.stl"))

    request_id = _request_id(_open_folder(client, pack_id, folder="Roof/Round Roof").text)
    job = _wait(client, key, config).json()["requests"][0]
    assert job["kind"] == "open_folder"
    assert job["path"] == ["Anime", "Some Pack", "Roof", "Round Roof"]
    assert Path(job["library_root"], *job["path"]).is_dir()
    # What the helper's tray notice and the status line name.
    assert job["pack"] == {"id": pack_id, "name": "Round Roof"}
    assert _result(client, key, request_id).status_code == 204
    assert "Opened Round Roof in Explorer on DESKTOP-PC." in _status(client, request_id).text

    # No folder, or the top's empty one: the pack's own, as before.
    for top in (None, ""):
        _open_folder(client, pack_id, folder=top)
        job = _wait(client, key, config).json()["requests"][0]
        assert job["path"] == ["Anime", "Some Pack"]
        assert job["pack"]["name"] == "Some Pack"


def test_a_folder_out_of_the_pack_or_missing_is_never_sent(client, conn, config):
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    _wait(client, key, config)
    pack_id, _ = _seed_pack(config, files=("Roof/Top.stl",))
    _seed_pack(config, files=("Other.stl",), folder="Anime/Next Pack")
    pack_dir = Path(config.stl_out_path) / "Anime" / "Some Pack"
    (pack_dir / "Out").symlink_to(Path(config.stl_out_path) / "Anime" / "Next Pack")
    for wrong in ("../Next Pack", "..", "/etc", "Roof/../..", "Out"):
        resp = _open_folder(client, pack_id, folder=wrong)
        assert "This folder is not inside the pack on the server." in resp.text, wrong
    for missing in ("Walls", "Roof/Top.stl"):
        resp = _open_folder(client, pack_id, folder=missing)
        assert "This folder is missing on the server, so there is nothing to open." in resp.text, missing
    assert _wait(client, key, config).json()["requests"] == []


def test_the_pack_page_hands_open_folder_the_folder_it_shows(client, conn, config):
    """The button is above the list and a folder click swaps only the
    list, so the folder rides in the list, joined to the button's form."""
    user_id = _login_as(client, conn)
    _pair(client, conn, user_id)
    pack_id, _ = _seed_pack(config, files=("Roof/Round Roof/Top.stl", "Base.stl"))
    field = '<input type="hidden" name="folder" value="Roof/Round Roof" form="pack-open-folder">'

    top = client.get(f"/packs/{pack_id}").text
    assert '<form id="pack-open-folder"' in top
    assert 'form="pack-open-folder"' not in top
    assert field in client.get(f"/packs/{pack_id}", params={"folder": "Roof/Round Roof"}).text
    # The swap a folder click makes carries it too.
    swapped = client.get(f"/packs/{pack_id}", params={"folder": "Roof/Round Roof"}, headers=HTMX).text
    assert "pack-actions" not in swapped
    assert field in swapped
    assert 'form="pack-open-folder"' not in client.get(f"/packs/{pack_id}", params={"folder": ""}, headers=HTMX).text


def test_a_helper_from_before_open_folder_is_asked_to_update(client, config, ready):
    """An old helper declares open and identify only; the server must not
    queue what it cannot do."""
    before = {"version": "0.0.1", "platform": "windows", "kinds": ["open", "identify"]}
    _wait(client, ready["key"], config, helper=before)
    resp = _open_folder(client, ready["pack_id"])
    assert "DESKTOP-PC&#39;s helper cannot do this yet. Is it up to date?" in resp.text
    assert "open-status-failed" in resp.text
    assert _wait(client, ready["key"], config).json()["requests"] == []


def test_a_folder_missing_on_the_server_is_refused_before_any_computer_is_asked(client, config, ready):
    shutil.rmtree(Path(config.stl_out_path) / "Anime" / "Some Pack")
    resp = _open_folder(client, ready["pack_id"])
    assert "This pack&#39;s folder is missing on the server, so there is nothing to open." in resp.text
    assert _wait(client, ready["key"], config).json()["requests"] == []


def test_a_folder_that_is_not_a_pack_folder_is_never_sent(client, conn, config, ready):
    """The guard Delete Pack uses: a row pointing at a category - or at
    the library itself - must not become "show this folder"."""
    for wrong in (Path(config.stl_out_path) / "Anime", Path(config.stl_out_path), Path("/etc")):
        conn.execute("UPDATE packs SET stl_out_path = ? WHERE id = ?", (str(wrong), ready["pack_id"]))
        conn.commit()
        resp = _open_folder(client, ready["pack_id"])
        assert "This pack&#39;s folder is not inside the library on the server." in resp.text
    assert _wait(client, ready["key"], config).json()["requests"] == []


def test_a_pack_folder_the_user_cannot_see_is_not_found(client, conn, config, ready):
    assert _open_folder(client, 99999).status_code == 404
    library_db.set_pack_hidden(conn, [ready["pack_id"]], hidden=True)
    family = _login_as(client, conn, "family", role="viewer")
    _, key = _pair(client, conn, family, name="Kids PC")
    _wait(client, key, config)
    assert _open_folder(client, ready["pack_id"]).status_code == 404
    assert _wait(client, key, config).json()["requests"] == []


def test_open_folder_is_on_the_pack_page_once_a_computer_is_paired(client, conn, config):
    user_id = _login_as(client, conn)
    pack_id, _ = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    assert "/open-folder" not in page
    assert 'id="folder-status"' not in page
    # Retired with OMNICHEST_CLIENT_STL_OUT_PATH: the helper does this now.
    assert "Copy local path" not in page
    assert "data-copy-path" not in page
    assert f"/packs/{pack_id}/download" in page

    _pair(client, conn, user_id)
    page = client.get(f"/packs/{pack_id}").text
    assert f'action="/packs/{pack_id}/open-folder"' in page
    assert 'hx-target="#folder-status"' in page
    # Its answer sits under the buttons, not with the model list's.
    actions = page.index('<div class="pack-actions">')
    assert actions < page.index('id="folder-status"') < page.index('id="open-status"')

    # Paired, but no helper running: a sentence, not a missing button.
    resp = _open_folder(client, pack_id)
    assert "None of your computers has the OmniChest 3D helper running." in resp.text
    assert "open-status-failed" in resp.text


def test_open_folder_works_without_javascript(client, config, ready):
    resp = _open_folder(client, ready["pack_id"], headers={})
    assert resp.status_code == 200
    assert "Open on your computer" in resp.text
    assert "Waiting for DESKTOP-PC&#39;s helper" in resp.text
    assert f'href="/packs/{ready["pack_id"]}"' in resp.text


# --- opening the models ticked on a pack page ----------------------------

KIT = ("Base 2.stl", "Arm.stl", "Plate.3mf", "Boat.lys")


@pytest.fixture
def kit(ready, config):
    """A second pack, of four models in three formats, beside `ready`'s."""
    pack_id, models = _seed_pack(config, files=KIT, folder="Anime/Kit")
    return {**ready, "kit": pack_id, "models": models}


def _open_selected(client, pack_id, ids, slicer="prusaslicer", headers=HTMX, token=None):
    return client.post(
        f"/packs/{pack_id}/open-selected",
        data={"ids": ids, "slicer": slicer, "csrf_token": token or _token(client)},
        headers=headers,
    )


def _selection_menu(client, pack_id, ids, headers=HTMX):
    return client.get(f"/packs/{pack_id}/open-menu", params={"ids": ids}, headers=headers)


def _nothing_queued(client, kit, config):
    assert _wait(client, kit["key"], config).json()["requests"] == []


def test_ticked_models_open_as_one_request_end_to_end(client, config, kit):
    arm, base = kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]
    queued = _open_selected(client, kit["kit"], [base, arm])
    assert "Waiting for DESKTOP-PC&#39;s helper" in queued.text
    request_id = _request_id(queued.text)

    handed = _wait(client, kit["key"], config).json()["requests"]
    # ONE request, whatever the number of models: the helper makes one
    # launch of it, which is what keeps Cura from clearing its plate for
    # each file.
    assert len(handed) == 1
    job = handed[0]
    assert job["kind"] == "open_models"
    assert job["slicer"] == "prusaslicer"
    assert job["pack"] == {"id": kit["kit"], "name": "Kit"}
    assert job["library_root"] == str(config.stl_out_path)
    # In path order, not the order they were ticked.
    assert [m["name"] for m in job["models"]] == ["Arm.stl", "Base 2.stl"]
    assert job["models"][0] == {
        "id": arm,
        "pack_id": kit["kit"],
        "name": "Arm.stl",
        "format": "stl",
        # The pack's, since the model has none of its own: a .lys in it
        # made it a resin pack. Information for the helper, never a filter.
        "technology": "resin",
        "size_bytes": len(b"solid stub"),
        "path": ["Anime", "Kit", "Arm.stl"],
    }
    for model in job["models"]:
        assert Path(job["library_root"], *model["path"]).is_file()
    assert "model" not in job and "path" not in job

    assert _result(client, kit["key"], request_id).status_code == 204
    done = _status(client, request_id)
    assert "Opened 2 models in PrusaSlicer on DESKTOP-PC." in done.text
    assert "open-status-ok" in done.text


def test_one_ticked_model_is_named_in_the_answer(client, config, kit):
    request_id = _request_id(_open_selected(client, kit["kit"], [kit["models"]["Arm.stl"]]).text)
    _wait(client, kit["key"], config)
    _result(client, kit["key"], request_id)
    assert "Opened Arm.stl in PrusaSlicer on DESKTOP-PC." in _status(client, request_id).text


def test_a_selection_failure_says_it_was_one_of_the_files(client, config, kit):
    ids = [kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]]
    detail = r"\\tower\stl_lib\Anime\Kit\Arm.stl"
    for error, reason in (
        ("not_found", "one of the files is not where its helper looked"),
        ("share_closed", "its library&#39;s share is not open there, and its helper offers to open it"),
        ("unsupported_format", "that slicer does not open one of the files"),
        ("launch_failed", "the slicer did not start"),
    ):
        request_id = _request_id(_open_selected(client, kit["kit"], ids).text)
        _wait(client, kit["key"], config)
        _result(client, kit["key"], request_id, ok=False, error=error, detail=detail)
        failed = _status(client, request_id).text
        assert f"DESKTOP-PC could not open 2 models: {reason}." in failed
        assert "open-status-failed" in failed


def test_a_selection_is_refused_whole_before_anything_is_queued(client, config, kit, monkeypatch):
    models = kit["models"]
    arm, base, plate = models["Arm.stl"], models["Base 2.stl"], models["Plate.3mf"]

    assert "Select the models to open first." in _open_selected(client, kit["kit"], []).text
    # Another pack's model, or none at all, is not in this pack.
    stranger = [kit["model_id"], 99999]
    assert "None of the selected models is in this pack anymore." in _open_selected(client, kit["kit"], stranger).text
    # A slicer that cannot read one of them is no choice for the lot.
    refused = _open_selected(client, kit["kit"], [arm, plate], slicer="chitubox").text
    assert "CHITUBOX on DESKTOP-PC does not open .3mf files." in refused
    assert "DESKTOP-PC&#39;s helper did not report that slicer." in _open_selected(
        client, kit["kit"], [arm], slicer="cura"
    ).text

    (Path(config.stl_out_path) / "Anime" / "Kit" / "Arm.stl").unlink()
    missing = _open_selected(client, kit["kit"], [arm, base]).text
    assert "Arm.stl: This model&#39;s file is missing on the server, so there is nothing to open." in missing

    from omnichest3d.webui import model_selection

    monkeypatch.setattr(model_selection, "MAX_OPEN", 1)
    assert "Up to 1 models open at once, and 2 are selected." in _open_selected(client, kit["kit"], [base, plate]).text
    _nothing_queued(client, kit, config)


def test_the_cap_is_ten(client, config, kit):
    from omnichest3d.webui import model_selection

    assert model_selection.MAX_OPEN == 10  # the number the helper holds too


def test_a_helper_from_before_open_models_is_asked_to_update(client, config, kit):
    before = {"version": "0.0.1", "platform": "windows", "kinds": ["open", "identify", "open_folder"]}
    _wait(client, kit["key"], config, helper=before)
    ids = [kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]]

    menu = _selection_menu(client, kit["kit"], ids).text
    assert "DESKTOP-PC&#39;s helper cannot open several models at once yet. Is it up to date?" in menu
    assert "open-choice" not in menu

    resp = _open_selected(client, kit["kit"], ids)
    assert "DESKTOP-PC&#39;s helper cannot do this yet. Is it up to date?" in resp.text
    _nothing_queued(client, kit, config)


def test_a_selection_the_user_cannot_see_is_not_found(client, conn, config, kit):
    arm = kit["models"]["Arm.stl"]
    assert _open_selected(client, 99999, [arm]).status_code == 404
    assert _selection_menu(client, 99999, [arm]).status_code == 404
    library_db.set_pack_hidden(conn, [kit["kit"]], hidden=True)
    family = _login_as(client, conn, "family", role="viewer")
    _, key = _pair(client, conn, family, name="Kids PC")
    _wait(client, key, config)
    assert _open_selected(client, kit["kit"], [arm]).status_code == 404
    assert _selection_menu(client, kit["kit"], [arm]).status_code == 404
    assert _wait(client, key, config).json()["requests"] == []


def test_opening_a_selection_works_without_javascript(client, config, kit):
    ids = [kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]]
    menu = _selection_menu(client, kit["kit"], ids, headers={})
    assert "<h2>Open the selected models</h2>" in menu.text
    assert "<li>Arm.stl</li>" in menu.text
    assert "open-pop" not in menu.text
    assert _slicer_names(menu.text) == ["prusaslicer", "chitubox"]

    resp = _open_selected(client, kit["kit"], ids, headers={})
    assert "Open on your computer" in resp.text
    assert "Waiting for DESKTOP-PC&#39;s helper" in resp.text


def test_the_selection_menu_offers_what_opens_every_file(client, config, kit):
    m = kit["models"]
    menu = _selection_menu(client, kit["kit"], [m["Arm.stl"], m["Base 2.stl"]]).text
    assert "Open 2 models on DESKTOP-PC" in menu
    assert _slicer_names(menu) == ["prusaslicer", "chitubox"]
    assert 'hx-target="#open-status"' in menu
    assert "open-pop" in menu

    # CHITUBOX reported stl only, so a 3mf among them leaves only PrusaSlicer.
    assert _slicer_names(_selection_menu(client, kit["kit"], [m["Arm.stl"], m["Plate.3mf"]]).text) == ["prusaslicer"]

    one = _selection_menu(client, kit["kit"], [m["Arm.stl"]]).text
    assert "Open Arm.stl on DESKTOP-PC" in one

    mixed = _selection_menu(client, kit["kit"], [m["Arm.stl"], m["Boat.lys"]]).text
    assert "No slicer on DESKTOP-PC opens all of .lys and .stl." in mixed
    assert _slicer_names(mixed) == []
    lys = _selection_menu(client, kit["kit"], [m["Boat.lys"]]).text
    assert "No slicer on DESKTOP-PC opens a .lys file." in lys


@pytest.mark.parametrize("technology", ["resin", "fdm", "both", None])
def test_a_declared_technology_never_narrows_the_selection_menu(client, conn, config, kit, technology):
    library_db.set_pack_print_technology(conn, kit["kit"], technology)
    ids = [kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]]
    for model_id in ids:
        library_db.set_model_print_technology(conn, model_id, technology)
    assert _slicer_names(_selection_menu(client, kit["kit"], ids).text) == ["prusaslicer", "chitubox"]


def test_the_selection_menu_names_the_ticks_that_are_gone(client, config, kit):
    arm = kit["models"]["Arm.stl"]
    menu = _selection_menu(client, kit["kit"], [arm, 99999, kit["model_id"]]).text
    assert f'data-selection-stale="99999 {kit["model_id"]}"' in menu
    # Only what is in this pack goes to the server with a choice.
    form = menu[menu.index("<form") : menu.index("</form>")]
    assert re.findall(r'name="ids" value="(\d+)"', form) == [str(arm)]


def test_the_selection_menu_refuses_over_the_cap(client, config, kit, monkeypatch):
    from omnichest3d.webui import model_selection

    monkeypatch.setattr(model_selection, "MAX_OPEN", 1)
    ids = [kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]]
    menu = _selection_menu(client, kit["kit"], ids).text
    assert "Up to 1 models open at once, and 2 are selected. Deselect some, or download them as one ZIP." in menu
    assert "open-choice" not in menu


def test_the_selection_menu_posts_what_open_selected_accepts(client, config, kit):
    """Built from the menu's own markup, so a renamed field fails here."""
    m = kit["models"]
    menu = _selection_menu(client, kit["kit"], [m["Base 2.stl"], m["Arm.stl"]]).text
    form = menu[menu.index("<form") : menu.index("</form>")]
    action = re.search(r'hx-post="([^"]+)"', form).group(1)
    fields = re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form)
    data = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)

    resp = client.post(action, data=data, headers=HTMX)

    assert "Waiting for DESKTOP-PC&#39;s helper" in resp.text
    job = _wait(client, kit["key"], config).json()["requests"][0]
    assert job["kind"] == "open_models"
    assert [model["name"] for model in job["models"]] == ["Arm.stl", "Base 2.stl"]


def test_the_selection_menu_without_a_running_helper_says_so(client, conn, config):
    user_id = _login_as(client, conn)
    pack_id, models = _seed_pack(config, files=KIT, folder="Anime/Kit")
    ids = [models["Arm.stl"]]
    menu = _selection_menu(client, pack_id, ids).text
    assert "None of your computers has the OmniChest 3D helper." in menu
    assert 'href="/computers#this-browser"' in menu

    _pair(client, conn, user_id)
    menu = _selection_menu(client, pack_id, ids).text
    assert "None of your computers has the OmniChest 3D helper running." in menu
    assert 'href="/computers#this-browser"' in menu


def test_the_bars_open_is_there_once_a_computer_is_paired(client, conn, config):
    user_id = _login_as(client, conn)
    pack_id, _ = _seed_pack(config, files=KIT, folder="Anime/Kit")
    assert f"/packs/{pack_id}/open-menu" not in client.get(f"/packs/{pack_id}").text

    _pair(client, conn, user_id)
    page = client.get(f"/packs/{pack_id}").text
    bar = page[page.index('<div class="selection-bar"') : page.index('<div id="open-status"')]
    button = re.search(r'<button type="submit" class="selection-open"[^>]*>', bar).group(0)
    assert f'hx-get="/packs/{pack_id}/open-menu"' in button
    assert f'formaction="/packs/{pack_id}/open-menu"' in button
    assert 'hx-include="#model-selection"' in button
    assert 'form="model-selection"' in button
    assert 'data-selection-max="10"' in button
    assert 'hx-target="#selection-menu"' in button
    assert "Open takes up to 10 at a time." in bar


# --- a model's file in its folder, and corrupted models

DAMAGED = ("damaged", "746,094 of its 746,422 triangles are sound")
CORRUPTED = "This file is corrupted, so no slicer is offered."
BEFORE_SHOW_FILE = {
    "version": "0.0.1",
    "platform": "windows",
    "kinds": ["open", "identify", "open_folder", "open_models"],
}


def _show(client, pack_id, model_id, headers=HTMX, token=None):
    return client.post(
        f"/packs/{pack_id}/show/{model_id}",
        data={"csrf_token": token or _token(client)},
        headers=headers,
    )


def _corrupt(config, *model_ids):
    conn = library_db.connect(config.config_path)
    with conn:
        for model_id in model_ids:
            library_db.record_check(conn, model_id, DAMAGED)
    conn.close()


def _its_folder(html: str) -> re.Match | None:
    return re.search(r'action="(/packs/\d+/show/\d+)"', html)


def test_its_folder_is_last_in_every_models_menu(client, config, ready):
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert _slicer_names(menu) == ["prusaslicer", "chitubox"]
    folder = _its_folder(menu)
    assert folder.group(1) == f"/packs/{ready['pack_id']}/show/{ready['model_id']}"
    assert menu.index("CHITUBOX") < folder.start()
    assert ">Its folder</button>" in menu
    assert 'title="Show this file in its folder on DESKTOP-PC"' in menu


def test_its_folder_is_offered_for_a_format_no_slicer_opens(client, config, ready):
    pack_id, models = _seed_pack(config, files=("Boat.lys",), folder="Anime/Boat")
    menu = _menu(client, pack_id, models["Boat.lys"]).text
    assert "No slicer on DESKTOP-PC opens a .lys file." in menu
    assert _slicer_names(menu) == []
    assert _its_folder(menu)


def test_a_models_file_is_shown_in_its_folder_end_to_end(client, config, ready):
    queued = _show(client, ready["pack_id"], ready["model_id"])
    assert queued.status_code == 200
    assert "Waiting for DESKTOP-PC&#39;s helper" in queued.text
    request_id = _request_id(queued.text)

    handed = _wait(client, ready["key"], config).json()["requests"]
    assert len(handed) == 1
    job = handed[0]
    assert job["id"] == request_id
    assert job["kind"] == "show_file"
    assert job["model"] == {
        "id": ready["model_id"],
        "pack_id": ready["pack_id"],
        "name": "Base 2.stl",
        "format": "stl",
        "technology": None,
        "size_bytes": len(b"solid stub"),
    }
    assert job["library_root"] == str(config.stl_out_path)
    # The path opening it would send: the helper joins it onto its own
    # folder for the library.
    assert job["path"] == ["Anime", "Some Pack", "Base 2.stl"]
    assert Path(job["library_root"], *job["path"]).is_file()
    assert "slicer" not in job and "pack" not in job

    assert _result(client, ready["key"], request_id).status_code == 204
    done = _status(client, request_id)
    assert "Opened the folder of Base 2.stl on DESKTOP-PC." in done.text
    assert "open-status-ok" in done.text


def test_its_folder_posts_exactly_what_the_show_route_accepts(client, config, ready):
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    posted = client.post(_its_folder(menu).group(1), data={"csrf_token": _csrf(menu)}, headers=HTMX)
    assert "Waiting for DESKTOP-PC&#39;s helper" in posted.text
    assert [job["kind"] for job in _wait(client, ready["key"], config).json()["requests"]] == ["show_file"]


def test_a_show_file_failure_says_it_was_the_folder(client, config, ready):
    detail = r"\\tower\stl_lib\Anime\Some Pack\Base 2.stl"
    for error, reason in (
        ("not_found", "the file is not where its helper looked"),
        ("launch_failed", "Explorer did not open it"),
    ):
        request_id = _request_id(_show(client, ready["pack_id"], ready["model_id"]).text)
        _wait(client, ready["key"], config)
        _result(client, ready["key"], request_id, ok=False, error=error, detail=detail)
        failed = _status(client, request_id).text
        assert f"DESKTOP-PC could not open the folder of Base 2.stl: {reason}." in failed
        assert detail in failed
        assert "open-status-failed" in failed


def test_a_helper_from_before_its_folder_is_asked_to_update(client, config, ready):
    """An old helper, 0.0.1+bc01b1b, declares the four kinds before
    show_file: it is never handed one."""
    _wait(client, ready["key"], config, helper=BEFORE_SHOW_FILE)
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert _slicer_names(menu) == ["prusaslicer", "chitubox"]
    assert not _its_folder(menu)
    assert "DESKTOP-PC&#39;s helper cannot show a file yet. Is it up to date?" in menu
    resp = _show(client, ready["pack_id"], ready["model_id"])
    assert "DESKTOP-PC&#39;s helper cannot show a file yet. Is it up to date?" in resp.text
    assert "open-status-failed" in resp.text
    assert _wait(client, ready["key"], config, helper=BEFORE_SHOW_FILE).json()["requests"] == []


def test_showing_a_file_missing_on_the_server_is_refused_before_any_computer_is_asked(client, config, ready):
    (Path(config.stl_out_path) / "Anime" / "Some Pack" / "Base 2.stl").unlink()
    resp = _show(client, ready["pack_id"], ready["model_id"])
    assert "This model&#39;s file is missing on the server, so there is nothing to open." in resp.text
    assert _wait(client, ready["key"], config).json()["requests"] == []


def test_the_show_route_refuses_a_model_that_is_not_this_users_to_see(client, config, ready):
    other_pack, other_models = _seed_pack(config, files=("Base 2.stl",), folder="Anime/Second")
    assert _show(client, ready["pack_id"], other_models["Base 2.stl"]).status_code == 404
    assert _show(client, other_pack, ready["model_id"]).status_code == 404
    assert _show(client, ready["pack_id"], 9999).status_code == 404


def test_its_folder_works_without_javascript(client, config, ready):
    resp = _show(client, ready["pack_id"], ready["model_id"], headers={})
    assert resp.status_code == 200
    assert "<html" in resp.text
    assert "Waiting for DESKTOP-PC&#39;s helper" in resp.text


def test_a_corrupted_models_menu_offers_its_folder_and_no_slicer(client, config, ready):
    _corrupt(config, ready["model_id"])
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert "Open on DESKTOP-PC" in menu
    assert CORRUPTED in menu
    assert _slicer_names(menu) == []
    assert "PrusaSlicer" not in menu
    assert _its_folder(menu)
    # The model page draws the same menu.
    page = client.get(f"/packs/{ready['pack_id']}/models/{ready['model_id']}/view").text
    assert CORRUPTED in page
    assert _slicer_names(page) == []
    assert _its_folder(page)


def test_a_sound_models_page_still_lists_the_slicers(client, config, ready):
    page = client.get(f"/packs/{ready['pack_id']}/models/{ready['model_id']}/view").text
    assert CORRUPTED not in page
    assert _slicer_names(page) == ["prusaslicer", "chitubox"]
    assert _its_folder(page)


def test_a_file_found_sound_is_not_corrupted(client, conn, config, ready):
    library_db.record_check(conn, ready["model_id"], (None, ""))
    conn.commit()
    menu = _menu(client, ready["pack_id"], ready["model_id"]).text
    assert _slicer_names(menu) == ["prusaslicer", "chitubox"]
    assert not library_db.is_corrupted(conn, ready["model_id"])


def test_a_corrupted_model_is_never_sent_to_a_slicer(client, config, ready):
    """A menu drawn before the file was checked, or a request typed by
    hand, gets the menu's own sentence."""
    _corrupt(config, ready["model_id"])
    resp = _open(client, ready["pack_id"], ready["model_id"])
    assert CORRUPTED in resp.text
    assert "open-status-failed" in resp.text
    assert _wait(client, ready["key"], config).json()["requests"] == []


def test_a_corrupted_model_is_still_shown_in_its_folder(client, config, ready):
    _corrupt(config, ready["model_id"])
    _show(client, ready["pack_id"], ready["model_id"])
    assert [job["kind"] for job in _wait(client, ready["key"], config).json()["requests"]] == ["show_file"]


def test_a_corrupted_models_menu_says_so_when_the_helper_is_not_running(client, conn, config):
    user_id = _login_as(client, conn)
    _pair(client, conn, user_id)
    pack_id, models = _seed_pack(config)
    _corrupt(config, models["Base 2.stl"])
    menu = _menu(client, pack_id, models["Base 2.stl"]).text
    assert CORRUPTED in menu
    assert "None of your computers has the OmniChest 3D helper running." in menu
    assert not _its_folder(menu)


def test_the_ticked_models_are_refused_while_one_is_corrupted(client, config, kit):
    arm, base = kit["models"]["Arm.stl"], kit["models"]["Base 2.stl"]
    _corrupt(config, arm)
    menu = _selection_menu(client, kit["kit"], [base, arm]).text
    assert "Arm.stl is corrupted. Deselect it to open the rest." in menu
    assert _slicer_names(menu) == []
    resp = _open_selected(client, kit["kit"], [base, arm])
    assert "Arm.stl is corrupted. Deselect it to open the rest." in resp.text
    _nothing_queued(client, kit, config)
    # Unchecked, the rest opens.
    assert _slicer_names(_selection_menu(client, kit["kit"], [base]).text) == ["prusaslicer", "chitubox"]


def test_the_ticked_models_name_every_corrupted_one(client, config, kit):
    arm, base, plate = (kit["models"][n] for n in ("Arm.stl", "Base 2.stl", "Plate.3mf"))
    _corrupt(config, arm, plate)
    for ids, sentence in (
        (
            [arm, base, plate],
            "2 of the selected models are corrupted: Arm.stl and Plate.3mf. Deselect them to open the rest.",
        ),
        ([arm, plate], "All 2 selected models are corrupted, so no slicer is offered."),
        ([arm], "Arm.stl is corrupted, so no slicer is offered."),
    ):
        assert sentence in _selection_menu(client, kit["kit"], ids).text
        assert sentence in _open_selected(client, kit["kit"], ids).text
    _nothing_queued(client, kit, config)


def test_the_corrupted_among_the_ticked_are_read_in_one_query(conn, config, kit):
    arm, base, plate = (kit["models"][n] for n in ("Arm.stl", "Base 2.stl", "Plate.3mf"))
    library_db.record_check(conn, arm, DAMAGED)
    library_db.record_check(conn, base, (None, ""))
    conn.commit()
    # Sound, unjudged and gone ids are not corrupted.
    assert library_db.corrupted_among(conn, [arm, base, plate, 9999]) == {arm}
    assert library_db.corrupted_among(conn, []) == set()


# --- the Tested ticks ---

QIDI = {"id": "qidistudio", "name": "QIDI Studio", "version": "2.0", "technologies": ["fdm"], "formats": ["stl"]}
MINE = {"id": "custom-mine", "name": "Mine", "version": "", "technologies": ["fdm"], "formats": ["stl"]}


def _tick(client, slicer, tested=True, headers=HTMX, platform=None):
    data = {"csrf_token": _token(client), "slicer": slicer, **({"tested": "1"} if tested else {})}
    if platform is not None:
        data["platform"] = platform
    return client.post("/computers/slicers/tested", data=data, headers=headers, follow_redirects=False)


def _ticked(html: str, computer_id: int, slicer: str) -> bool:
    form = re.search(rf'<form id="tested-{computer_id}-{slicer}".*?</form>', html, re.S).group(0)
    return " checked" in form


def test_the_six_proven_slicers_start_ticked_and_a_wait_says_which_are(client, conn, config):
    """PrusaSlicer, Cura, CHITUBOX, Lychee and OrcaSlicer, which the
    helper's own list called tested, and Bambu Studio."""
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    library_db.mark_slicer_tested(conn, "cura", False, user_id)
    library_db.mark_slicer_tested(conn, "qidistudio", True, user_id)

    answer = _wait(client, key, config).json()

    assert answer["tested_slicers"] == ["bambustudio", "chitubox", "lychee", "orcaslicer", "prusaslicer", "qidistudio"]


def test_my_computers_has_a_tested_tick_beside_each_slicer(client, conn, config):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    _wait(client, key, config, slicers=[*SLICERS, QIDI, MINE])

    page = client.get("/computers").text

    assert re.search(r"<th>Slicers</th>\s*<th title=\"[^\"]+\">Tested</th>", page)
    assert _ticked(page, computer_id, "prusaslicer") and _ticked(page, computer_id, "chitubox")
    assert not _ticked(page, computer_id, "qidistudio")
    assert 'aria-label="QIDI Studio tested"' in page
    # A slicer added by hand in the tray has no tick: no tray calls it untested.
    assert f'id="tested-{computer_id}-custom-mine"' in page and "added by hand" in page
    assert f'<form id="tested-{computer_id}-custom-mine"' not in page


def test_a_tick_is_the_slicers_on_every_computer_and_reaches_the_helpers(client, conn, config):
    """One tick a slicer, for the whole server. The answer redraws the
    tick on every line that lists it, and the next wait says so."""
    user_id = _login_as(client, conn)
    desktop, desktop_key = _pair(client, conn, user_id, "DESKTOP-PC")
    laptop, laptop_key = _pair(client, conn, user_id, "LAPTOP")
    _wait(client, desktop_key, config, slicers=[*SLICERS, QIDI])
    _wait(client, laptop_key, config, slicers=[QIDI])

    answer = _tick(client, "qidistudio")

    assert answer.status_code == 200
    for computer_id in (desktop, laptop):
        assert re.search(rf'<form id="tested-{computer_id}-qidistudio"[^>]*hx-swap-oob="true"', answer.text)
        assert _ticked(answer.text, computer_id, "qidistudio")
    assert "qidistudio" in library_db.tested_slicers(conn)
    assert "qidistudio" in _wait(client, laptop_key, config, slicers=[QIDI]).json()["tested_slicers"]

    # Clicked on the desktop's line: the answer leaves that tick alone,
    # which keeps the keyboard's focus on it, and redraws the laptop's.
    untick = _tick(client, "qidistudio", tested=False, headers={**HTMX, "HX-Trigger": f"tested-{desktop}-qidistudio"})

    assert f'id="tested-{desktop}-qidistudio"' not in untick.text
    assert not _ticked(untick.text, laptop, "qidistudio")
    assert "qidistudio" not in library_db.tested_slicers(conn)


def test_a_viewer_may_tick_a_slicer_of_their_own_computer(client, conn, config):
    user_id = _login_as(client, conn, name="viewer", role="viewer")
    _, key = _pair(client, conn, user_id)
    _wait(client, key, config, slicers=[QIDI])

    assert _tick(client, "qidistudio").status_code == 200
    assert "qidistudio" in library_db.tested_slicers(conn)


@pytest.mark.parametrize("slicer", ["bambustudio", "custom-mine", "", "../x"])
def test_only_a_slicer_a_computer_shown_reports_can_be_ticked(client, conn, config, slicer):
    """Not one no computer on the page reports - nor one added by hand,
    which has no tick."""
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    _wait(client, key, config, slicers=[QIDI, MINE])
    before = library_db.tested_slicers(conn)

    assert _tick(client, slicer).status_code == 404
    assert library_db.tested_slicers(conn) == before


def test_without_javascript_the_tick_comes_back_to_the_page(client, conn, config):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    _wait(client, key, config, slicers=[QIDI])

    response = _tick(client, "qidistudio", headers={})

    assert response.status_code == 303 and response.headers["location"] == "/computers"
    assert _ticked(client.get("/computers").text, computer_id, "qidistudio")


def test_the_first_ticks_are_made_once(tmp_path):
    """On the way to schema 73; a tick taken off afterwards stays off,
    though the schema is checked at every start."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    assert library_db.tested_slicers(conn) == frozenset(
        {"prusaslicer", "cura", "chitubox", "lychee", "orcaslicer", "bambustudio"}
    )
    library_db.mark_slicer_tested(conn, "chitubox", False, None)

    library_db.initialize_schema(conn)

    assert "chitubox" not in library_db.tested_slicers(conn)
    conn.close()



LINUX_HELPER = {
    "version": "0.1.3",
    "platform": "linux",
    "kinds": ["open", "identify", "open_folder", "open_models", "show_file"],
}


def test_a_linux_computer_has_tested_ticks_of_its_own(client, conn, config):
    """One tick a slicer AND platform. Linux's start empty, a tick on a
    Linux computer's line is every Linux computer's and no Windows one's,
    and each helper's wait hears its own platform's."""
    user_id = _login_as(client, conn)
    desktop, desktop_key = _pair(client, conn, user_id, "DESKTOP-PC")
    ubuntu, ubuntu_key = _pair(client, conn, user_id, "UBUNTU")
    laptop, laptop_key = _pair(client, conn, user_id, "LAPTOP")
    _wait(client, desktop_key, config)
    _wait(client, laptop_key, config, helper=LINUX_HELPER)
    assert _wait(client, ubuntu_key, config, helper=LINUX_HELPER).json()["tested_slicers"] == []

    page = client.get("/computers").text
    assert _ticked(page, desktop, "prusaslicer") and not _ticked(page, ubuntu, "prusaslicer")
    assert re.search(rf'<form id="tested-{ubuntu}-prusaslicer".*?name="platform" value="linux"', page, re.S)

    answer = _tick(client, "prusaslicer", platform="linux")

    assert answer.status_code == 200
    assert _ticked(answer.text, ubuntu, "prusaslicer") and _ticked(answer.text, laptop, "prusaslicer")
    assert f'id="tested-{desktop}-prusaslicer"' not in answer.text
    assert library_db.tested_slicers(conn, "linux") == frozenset({"prusaslicer"})
    assert "prusaslicer" in library_db.tested_slicers(conn, "windows")
    assert _wait(client, ubuntu_key, config, helper=LINUX_HELPER).json()["tested_slicers"] == ["prusaslicer"]

    # Taken off on Linux, it stays on Windows.
    _tick(client, "prusaslicer", tested=False, platform="linux")
    assert "prusaslicer" not in library_db.tested_slicers(conn, "linux")
    assert "prusaslicer" in _wait(client, desktop_key, config).json()["tested_slicers"]


def test_a_platform_no_computer_shown_runs_a_slicer_on_cannot_tick_it(client, conn, config):
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    _wait(client, key, config, slicers=[QIDI])

    assert _tick(client, "qidistudio", platform="linux").status_code == 404
    assert library_db.tested_slicers(conn, "linux") == frozenset()


def test_the_ticks_from_before_become_windows_ones(tmp_path):
    """Schema 76: the key gains the platform, by building the table again
    with the ticks it held, each a Windows one."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    library_db.mark_slicer_tested(conn, "qidistudio", True, None)
    with conn:
        conn.execute("ALTER TABLE tested_slicers RENAME TO tested_slicers_new")
        conn.execute(
            "CREATE TABLE tested_slicers (slicer_id TEXT PRIMARY KEY, marked_at TEXT NOT NULL, "
            "marked_by INTEGER REFERENCES users(id) ON DELETE SET NULL)"
        )
        conn.execute("INSERT INTO tested_slicers SELECT slicer_id, marked_at, marked_by FROM tested_slicers_new")
        conn.execute("DROP TABLE tested_slicers_new")
        conn.execute("PRAGMA user_version = 75")
    before = {row[0] for row in conn.execute("SELECT slicer_id FROM tested_slicers")}

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 76
    assert library_db.tested_slicers(conn, "windows") == frozenset(before)
    assert "qidistudio" in before and library_db.tested_slicers(conn, "linux") == frozenset()
    library_db.mark_slicer_tested(conn, "qidistudio", True, None, "linux")
    assert library_db.tested_slicers(conn, "linux") == frozenset({"qidistudio"})
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'idx_tested_slicers_marked_by'").fetchone()
    conn.close()


def test_a_macs_ticks_are_allowed_and_the_others_kept(tmp_path):
    """Schema 80: the platform's CHECK allows a Mac, by building the table
    again, each tick keeping its platform."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    library_db.mark_slicer_tested(conn, "qidistudio", True, None, "linux")
    with conn:
        conn.execute("ALTER TABLE tested_slicers RENAME TO tested_slicers_new")
        conn.execute(
            "CREATE TABLE tested_slicers (slicer_id TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'windows' "
            "CHECK (platform IN ('windows', 'linux')), marked_at TEXT NOT NULL, "
            "marked_by INTEGER REFERENCES users(id) ON DELETE SET NULL, PRIMARY KEY (slicer_id, platform))"
        )
        conn.execute("INSERT INTO tested_slicers SELECT * FROM tested_slicers_new")
        conn.execute("DROP TABLE tested_slicers_new")
        conn.execute("PRAGMA user_version = 79")
    windows = library_db.tested_slicers(conn, "windows")
    with pytest.raises(sqlite3.IntegrityError):
        library_db.mark_slicer_tested(conn, "prusaslicer", True, None, "darwin")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 80
    assert library_db.tested_slicers(conn, "windows") == windows and windows
    assert library_db.tested_slicers(conn, "linux") == frozenset({"qidistudio"})
    assert library_db.tested_slicers(conn, "darwin") == frozenset()
    library_db.mark_slicer_tested(conn, "prusaslicer", True, None, "darwin")
    assert library_db.tested_slicers(conn, "darwin") == frozenset({"prusaslicer"})
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'idx_tested_slicers_marked_by'").fetchone()
    conn.close()


# --- a task starting answers the wait --------------
#
# While nothing runs the helper asks what is running every 30 seconds; the
# wait it always holds open answers instead within a second of a task
# starting or ending, and its tray asks at once.


def _running(action="print_archive_scan", started_at="2026-11-18T14:00:00+00:00"):
    from omnichest3d.webui.pipeline_jobs import JobState

    return JobState(action=action, status="running", started_at=started_at)


def _held(app, key, config, stamp, change=None, after=0.2):
    """A wait held over the ASGI transport, with `change` made to the app
    `after` seconds in; the answer and how long it took."""

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=(HOME, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as helper:

            async def later():
                await asyncio.sleep(after)
                if change is not None:
                    change()

            body = _state(config) if stamp is None else _state(config, activity=stamp)
            started = time.monotonic()
            waited, _ = await asyncio.gather(
                helper.post(f"{API}/wait", json=body, headers={"Authorization": f"Bearer {key}"}), later()
            )
            return waited, time.monotonic() - started

    return asyncio.run(scenario())


def test_the_running_stamp_changes_when_a_task_starts_or_ends_not_as_it_goes(client):
    state = client.app.state
    idle = activity.running_stamp(state)
    state.print_archive_jobs.current = _running()
    started = activity.running_stamp(state)
    assert started != idle and len(started) == 16
    # Its count moving changes nothing.
    from dataclasses import replace

    from omnichest3d.webui.pipeline_jobs import ProgressSnapshot

    state.print_archive_jobs.current = replace(
        state.print_archive_jobs.current, progress=ProgressSnapshot(log_lines=(), total=10, completed=4)
    )
    assert activity.running_stamp(state) == started
    # The same job in another slot is another stamp; the next run of the
    # same job is another too.
    state.print_archive_jobs.current = None
    state.database_jobs.current = _running()
    assert activity.running_stamp(state) not in (idle, started)
    state.database_jobs.current = None
    state.print_archive_jobs.current = _running(started_at="2026-11-18T15:00:00+00:00")
    assert activity.running_stamp(state) not in (idle, started)
    # Ended: as idle as before.
    state.print_archive_jobs.current = replace(state.print_archive_jobs.current, status="succeeded")
    assert activity.running_stamp(state) == idle


def test_a_held_wait_answers_when_a_task_starts(client, conn, config, monkeypatch):
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    _, key = _pair(client, conn, _login_as(client, conn))
    app = client.app
    idle = activity.running_stamp(app.state)

    def start():
        app.state.print_archive_jobs.current = _running()

    waited, elapsed = _held(app, key, config, idle, change=start)

    assert waited.status_code == 200 and waited.json()["requests"] == []
    assert waited.json()["activity"] == activity.running_stamp(app.state) != idle
    assert 0.2 <= elapsed < 5.0


def test_a_held_wait_answers_when_a_warning_comes(client, conn, config, monkeypatch):
    """The tray shows a warning the moment the top bar does, not at its
    next ask."""
    from omnichest3d.webui.tool_warnings import ToolWarning

    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    _, key = _pair(client, conn, _login_as(client, conn))
    app = client.app
    idle = activity.running_stamp(app.state)

    def warn():
        app.state.tool_warnings.put(ToolWarning("spoolman", "Spoolman has not answered since", "/filaments"))

    waited, elapsed = _held(app, key, config, idle, change=warn)

    assert waited.status_code == 200 and waited.json()["requests"] == []
    assert waited.json()["activity"] == activity.running_stamp(app.state) != idle
    assert 0.2 <= elapsed < 5.0


def test_a_wait_sent_with_a_stamp_already_old_answers_at_once(client, conn, config, monkeypatch):
    """A task that started between two waits is not left for the next."""
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    _, key = _pair(client, conn, _login_as(client, conn))
    app = client.app
    app.state.print_archive_jobs.current = _running()

    waited, elapsed = _held(app, key, config, "0123456789abcdef")

    assert waited.json()["activity"] == activity.running_stamp(app.state)
    assert elapsed < 2.0


def test_a_wait_with_the_stamp_as_it_is_holds_to_its_end(client, conn, config):
    _, key = _pair(client, conn, _login_as(client, conn))
    app = client.app
    app.state.print_archive_jobs.current = _running()
    stamp = activity.running_stamp(app.state)

    waited, elapsed = _held(app, key, config, stamp)

    assert waited.json()["activity"] == stamp
    assert elapsed >= relay_mod.WAIT_SECONDS


def test_a_helper_from_before_is_answered_when_a_task_ends_not_while_it_goes_on(client, conn, config, monkeypatch):
    """It sends no stamp: compared with what was running when its wait
    began, a task that goes on never answers it early - it would ask again
    at once, all the while."""
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    _, key = _pair(client, conn, _login_as(client, conn))
    app = client.app
    app.state.print_archive_jobs.current = _running()
    from dataclasses import replace

    def end():
        app.state.print_archive_jobs.current = replace(app.state.print_archive_jobs.current, status="succeeded")

    waited, elapsed = _held(app, key, config, None, change=end, after=0.5)

    assert 0.5 <= elapsed < 5.0
    assert waited.json()["requests"] == []


def test_a_wait_whose_lists_are_null_is_answered_as_if_they_were_empty(client, conn, config):
    """Go writes a slice it never filled as null, and the helper's first
    wait goes out before its slicers are scanned - that wait must not be
    refused with a 422. A computer with no slicer switched on, or no
    library folder chosen, would be refused at every wait."""
    _, key = _pair(client, conn, _login_as(client, conn))
    body = {
        "helper": {"version": "0.0.1+aded58c", "platform": "windows", "kinds": None},
        "slicers": None,
        "libraries": None,
    }
    resp = _helper(client).post(f"{API}/wait", json=body, headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["requests"] == []
    # Still refused: a list that is not a list.
    body["slicers"] = "prusaslicer"
    assert _helper(client).post(f"{API}/wait", json=body, headers={"Authorization": f"Bearer {key}"}).status_code == 422


# --- the helper's version kept, and an older one told ---

OFFERED_AT = "2026-11-24T08:00:00Z"
OLD_WINDOWS = {"version": "0.1.1+f593021", "platform": "windows", "kinds": ["open"]}
NEW_WINDOWS = {"version": "0.1.1+aaaaaaa", "platform": "windows", "kinds": ["open"], "built_at": OFFERED_AT}
OLD_LINUX = {"version": "0.1.3+0000000", "platform": "linux", "kinds": ["open"]}
BELL = 'class="helper-bell"'


@pytest.fixture
def offered(tmp_path, monkeypatch):
    """This server offers Windows 0.1.1+aaaaaaa and Linux 0.1.3+bbbbbbb."""
    directory = tmp_path / "offered"
    for platform, version, magic in (("windows", "0.1.1+aaaaaaa", b"MZ"), ("linux", "0.1.3+bbbbbbb", b"\x7fELF")):
        folder = directory / platform
        folder.mkdir(parents=True)
        (folder / helper_dist.PROGRAM_NAMES[platform]).write_bytes(magic + b"\x00" * 64)
        (folder / helper_dist.INFO_NAME).write_text(
            f'{{"version": "{version}", "sha256": "{"ab" * 32}", "size": 66, "built_at": "{OFFERED_AT}"}}'
        )
    monkeypatch.setattr(helper_dist, "HELPER_DIR", directory)
    return directory


def _bell(page: str) -> list[str]:
    """The bell's lines in a page or the bar's poll, as plain text; none
    while it is not there."""
    return [
        re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", line)).strip()
        for line in re.findall(r'<span class="helper-bell-line">(.*?)</span>', page, re.S)
    ]


def _helper_row(conn, computer_id):
    row = library_db.get_client_computer(conn, computer_id)
    return row["helper_version"], row["helper_platform"], row["helper_built_at"]


def test_a_wait_keeps_the_helper_on_the_computer_s_row_and_logs_each_change(client, conn, config, offered, caplog):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    assert _helper_row(conn, computer_id) == (None, None, None)

    with caplog.at_level(logging.INFO, logger="omnichest3d.webui.routes_helper_api"):
        answer = _wait(client, key, config, helper=OLD_WINDOWS).json()
        _wait(client, key, config, helper=OLD_WINDOWS)
    assert _helper_row(conn, computer_id) == ("0.1.1+f593021", "windows", "")
    assert caplog.text.count("runs helper") == 1
    first = "computer 'DESKTOP-PC' (id 1) of owner runs helper 0.1.1+f593021 (windows), the first recorded"
    assert first in caplog.text
    # Every answer says what this server offers the helper's platform.
    assert answer["helper"] == {"version": "0.1.1+aaaaaaa", "built_at": OFFERED_AT, "size": 66, "sha256": "ab" * 32}

    with caplog.at_level(logging.INFO, logger="omnichest3d.webui.routes_helper_api"):
        _wait(client, key, config, helper=NEW_WINDOWS)
    assert _helper_row(conn, computer_id) == ("0.1.1+aaaaaaa", "windows", OFFERED_AT)
    assert "runs helper 0.1.1+aaaaaaa (windows), was 0.1.1+f593021" in caplog.text

    # A Linux helper is answered with Linux's, and one naming no platform
    # is a Windows one.
    assert _wait(client, key, config, helper=OLD_LINUX).json()["helper"]["version"] == "0.1.3+bbbbbbb"
    assert _helper_row(conn, computer_id)[1] == "linux"
    _wait(client, key, config, helper={"version": "0.1.0", "kinds": ["open"]})
    assert _helper_row(conn, computer_id)[:2] == ("0.1.0", "windows")


def test_a_held_write_lock_leaves_the_helper_for_the_next_wait(client, conn, config, offered, caplog):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    holder = library_db.connect(config.config_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with caplog.at_level(logging.INFO, logger="omnichest3d.webui.routes_helper_api"):
            resp = _wait(client, key, config, helper=OLD_WINDOWS)
    finally:
        holder.rollback()
        holder.close()

    assert resp.status_code == 200
    assert _helper_row(conn, computer_id) == (None, None, None)
    assert "did not record the helper of computer 'DESKTOP-PC' (id 1): the database was busy" in caplog.text
    _wait(client, key, config, helper=OLD_WINDOWS)
    assert _helper_row(conn, computer_id)[0] == "0.1.1+f593021"


def test_an_older_helper_rings_the_bell_on_every_page_of_its_account(client, conn, config, offered):
    """A bell in the top bar, on every page, the Computers page included,
    which also marks the computer's line; and in the bar's poll, so it
    comes and goes without a reload."""
    user_id = _login_as(client, conn, "maker", role="viewer")
    desktop, desktop_key = _pair(client, conn, user_id)
    assert BELL not in client.get("/activity").text
    _wait(client, desktop_key, config, helper=OLD_WINDOWS)

    lines = [
        "DESKTOP-PC runs an older helper (0.1.1+f593021). The update is 0.1.1+aaaaaaa.",
        "The Computers page has the update.",
    ]
    assert _bell(client.get("/account").text) == lines
    assert _bell(client.get("/activity").text) == lines
    computers = client.get("/computers").text
    assert _bell(computers) == lines
    assert "update available (0.1.1+aaaaaaa)" in computers
    assert 'The <a href="/computers">Computers</a> page has the update.' in client.get("/account").text
    # The line it replaced is gone from every page.
    assert "helper-update" not in client.get("/account").text

    laptop, laptop_key = _pair(client, conn, user_id, "LAPTOP")
    _wait(client, laptop_key, config, helper=OLD_LINUX)
    assert _bell(client.get("/activity").text) == [
        "DESKTOP-PC runs an older helper (0.1.1+f593021). The update is 0.1.1+aaaaaaa.",
        "LAPTOP runs an older helper (0.1.3+0000000). The update is 0.1.3+bbbbbbb.",
        "The Computers page has the update.",
    ]

    # Brought up to date, and a key that stopped working, each leave it.
    _wait(client, desktop_key, config, helper=NEW_WINDOWS)
    with conn:
        conn.execute("UPDATE client_computers SET revoked_at = ? WHERE id = ?", ("2026-11-24T09:00:00+00:00", laptop))
    assert BELL not in client.get("/activity").text
    assert BELL not in client.get("/account").text
    assert "update available" not in client.get("/computers").text


def test_another_account_s_older_helper_rings_only_an_admin_s_bell(client, conn, config, offered):
    """One's own computers, and an admin's every account's, each another
    account's named with its owner."""
    viewer = _login_as(client, conn, "viewer", role="viewer")
    _, key = _pair(client, conn, viewer, "VIEWER-PC")
    _wait(client, key, config, helper=OLD_WINDOWS)
    assert _bell(client.get("/account").text)[0].startswith("VIEWER-PC runs an older helper")

    _login_as(client, conn, "maker", role="viewer")
    assert BELL not in client.get("/account").text

    owner = _login_as(client, conn)
    _, owner_key = _pair(client, conn, owner)
    _wait(client, owner_key, config, helper=OLD_LINUX)
    assert _bell(client.get("/activity").text) == [
        "DESKTOP-PC runs an older helper (0.1.3+0000000). The update is 0.1.3+bbbbbbb.",
        "VIEWER-PC (viewer) runs an older helper (0.1.1+f593021). The update is 0.1.1+aaaaaaa.",
        "The Computers page has the update.",
    ]
    # The Import page's own line went with the bell.
    page = client.get("/admin/import").text
    assert "an older helper than this server offers" not in page
    assert len(_bell(page)) == 3


def test_a_newer_or_the_same_helper_is_not_told(client, conn, config, offered):
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    for helper in (
        NEW_WINDOWS,
        {**NEW_WINDOWS, "version": "0.1.2+ccccccc"},
        # The same number, built later: a build ahead of the one offered.
        {**NEW_WINDOWS, "version": "0.1.1+ddddddd", "built_at": "2026-11-25T08:00:00Z"},
    ):
        _wait(client, key, config, helper=helper)
        assert BELL not in client.get("/account").text, helper
        assert "update available" not in client.get("/computers").text, helper


def test_a_server_with_no_helper_built_tells_nothing(client, conn, config, tmp_path, monkeypatch):
    monkeypatch.setattr(helper_dist, "HELPER_DIR", tmp_path / "unbuilt")
    user_id = _login_as(client, conn)
    _, key = _pair(client, conn, user_id)
    assert _wait(client, key, config, helper=OLD_WINDOWS).json()["helper"] is None
    assert BELL not in client.get("/account").text


def test_a_computer_whose_helper_stopped_says_what_it_ran(client, conn, config, offered):
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id, "UBUNTU")
    _wait(client, key, config, helper=OLD_LINUX)
    client.app.state.relay.forget(computer_id)

    page = client.get("/computers").text
    row = page[page.index('value="UBUNTU"') :]
    row = row[: row.index("</tr>")]
    assert "Not running" in row
    assert "version 0.1.3+0000000, Linux" in row
    assert "update available (0.1.3+bbbbbbb)" in row


def test_schema_77_gives_every_computer_room_for_its_helper(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    with conn:
        for column in ("helper_version", "helper_platform", "helper_built_at"):
            conn.execute(f"ALTER TABLE client_computers DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 76")

    library_db.initialize_schema(conn)

    columns = {row[1] for row in conn.execute("PRAGMA table_info(client_computers)")}
    assert {"helper_version", "helper_platform", "helper_built_at"} <= columns
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    conn.close()
