"""The client helper's JSON API (webui/routes_helper_api.py) and the key
check behind it (deps.require_computer) - architecture.md, "Client
computers and API keys".

The helper's side is played by a TestClient that never carries a cookie,
so nothing here can pass because a browser session happened to be there.
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import pairing, printer_glance
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.webui.printer_glance import PrinterGlance

PAST = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
API = "/api/helper/v1"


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
def helper(config):
    """The helper: no cookies, ever."""
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def conn(config, helper):
    # `helper` first, so its startup has created the schema.
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


def _start(helper, name="DESKTOP-PC"):
    resp = helper.post(f"{API}/pairings", json={"computer_name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _poll(helper, device_code):
    return helper.post(f"{API}/pairings/poll", json={"device_code": device_code})


def _approve(conn, started, user_id, replace=None):
    code = pairing.normalize_user_code(started["user_code"])
    assert library_db.approve_computer_pairing(conn, code, user_id, replace)


def _paired_key(helper, conn, user_id, name="DESKTOP-PC", replace=None):
    started = _start(helper, name)
    _approve(conn, started, user_id, replace)
    resp = _poll(helper, started["device_code"])
    assert resp.status_code == 200
    assert resp.json()["status"] == "paired"
    return resp.json()


def _whoami(helper, key):
    return helper.get(f"{API}/whoami", headers={"Authorization": f"Bearer {key}"})


# --- starting a pairing ------------------------------------------------


def test_starting_a_pairing_returns_codes_and_sets_no_cookie(helper):
    resp = helper.post(f"{API}/pairings", json={"computer_name": "DESKTOP-PC"})
    assert resp.status_code == 201
    body = resp.json()
    assert set(body) == {"device_code", "user_code", "verification_path", "expires_in", "interval"}
    assert re.fullmatch(r"[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}", body["user_code"])
    assert len(body["device_code"]) >= 40
    assert body["verification_path"] == "/computers"
    assert body["expires_in"] == 600
    assert body["interval"] == 2
    assert resp.headers["cache-control"] == "no-store"
    assert "set-cookie" not in resp.headers


def test_a_pairing_must_be_asked_for_in_json(helper):
    resp = helper.post(f"{API}/pairings", content='{"computer_name": "X"}', headers={"Content-Type": "text/plain"})
    assert resp.status_code == 422
    assert helper.post(f"{API}/pairings", data={"computer_name": "X"}).status_code == 422


@pytest.mark.parametrize("body", [{}, {"computer_name": ""}, {"computer_name": "x" * 300}])
def test_a_bad_name_is_refused(helper, body):
    assert helper.post(f"{API}/pairings", json=body).status_code == 422


def test_a_reported_name_is_cleaned_and_never_left_empty(helper, conn):
    _start(helper, "  evil\u202eexe \x00 PC ")
    _start(helper, "\u200b")
    names = {row[0] for row in conn.execute("SELECT computer_name FROM computer_pairings")}
    assert names == {"evilexe PC", "Unnamed computer"}


def test_too_many_waiting_pairings_are_refused(helper, monkeypatch):
    monkeypatch.setattr(pairing, "MAX_PENDING_PAIRINGS", 2)
    _start(helper)
    _start(helper)
    resp = helper.post(f"{API}/pairings", json={"computer_name": "third"})
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "60"
    assert "device_code" not in resp.json()


# --- polling -----------------------------------------------------------


def test_an_unknown_device_code_is_gone(helper):
    resp = _poll(helper, "not-a-real-code")
    assert resp.status_code == 404
    assert "Start again" in resp.json()["detail"]


def test_polling_is_pending_until_approved_then_pays_out_once(helper, conn):
    user_id = library_db.add_user(conn, "family", role="viewer")
    started = _start(helper)

    pending = _poll(helper, started["device_code"])
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending"
    assert pending.json()["interval"] == 2
    assert 0 < pending.json()["expires_in"] <= 600

    _approve(conn, started, user_id)
    paid = _poll(helper, started["device_code"])
    assert paid.status_code == 200
    assert paid.headers["cache-control"] == "no-store"
    body = paid.json()
    assert body["status"] == "paired"
    assert body["api_key"].startswith("omnichest_")
    assert body["computer"]["name"] == "DESKTOP-PC"
    assert body["user"] == {"id": user_id, "display_name": "family", "role": "viewer"}

    assert _poll(helper, started["device_code"]).status_code == 404


def test_an_expired_pairing_is_gone(helper, conn):
    user_id = library_db.add_user(conn, "family")
    started = _start(helper)
    _approve(conn, started, user_id)
    with conn:
        conn.execute("UPDATE computer_pairings SET expires_at = ?", (PAST,))
    assert _poll(helper, started["device_code"]).status_code == 404


def test_an_overwrite_moves_the_entry_to_the_new_key(helper, conn):
    viewer = library_db.add_user(conn, "family", role="viewer")
    admin = library_db.add_user(conn, "owner", role="admin")
    first = _paired_key(helper, conn, viewer)

    # The admin re-pairs the viewer's computer over its old entry.
    second = _paired_key(helper, conn, admin, replace=first["computer"]["id"])

    assert second["computer"] == first["computer"]
    assert second["user"]["display_name"] == "family"
    assert _whoami(helper, first["api_key"]).status_code == 401
    assert _whoami(helper, second["api_key"]).json()["user"]["display_name"] == "family"
    assert len(library_db.list_client_computers(conn)) == 1


# --- the key -----------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic d29zOmtleQ=="},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer omnichest_not-a-key"},
        {"Authorization": "Bearer " + "x" * 300},
    ],
)
def test_whoami_needs_a_valid_key(helper, headers):
    resp = helper.get(f"{API}/whoami", headers=headers)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert resp.json()["detail"]


def test_whoami_names_the_computer_its_account_and_the_libraries(config, helper, conn):
    user_id = library_db.add_user(conn, "family", role="viewer")
    paid = _paired_key(helper, conn, user_id)
    resp = helper.get(f"{API}/whoami", headers={"Authorization": f"bearer {paid['api_key']}"})
    assert resp.status_code == 200
    body = resp.json()
    assert {k: body[k] for k in ("computer", "user")} == {"computer": paid["computer"], "user": paid["user"]}
    assert body["server"]["libraries"] == [
        {"root": str(config.stl_out_path), "label": config.stl_out_path.name, "share": None}
    ]
    assert "library_root" not in body["server"]
    assert body["server"]["version"]


def test_a_role_change_reaches_the_key_at_once(helper, conn):
    user_id = library_db.add_user(conn, "family", role="viewer")
    key = _paired_key(helper, conn, user_id)["api_key"]
    library_db.set_user_role(conn, user_id, "admin")
    assert _whoami(helper, key).json()["user"]["role"] == "admin"


def test_a_revoked_or_orphaned_key_stops_working(helper, conn):
    revoked_user = library_db.add_user(conn, "revoked")
    deleted_user = library_db.add_user(conn, "deleted")
    revoked = _paired_key(helper, conn, revoked_user)
    deleted = _paired_key(helper, conn, deleted_user)

    library_db.delete_client_computer(conn, revoked["computer"]["id"])
    with conn:
        conn.execute("DELETE FROM users WHERE id = ?", (deleted_user,))

    assert _whoami(helper, revoked["api_key"]).status_code == 401
    assert _whoami(helper, deleted["api_key"]).status_code == 401


def test_a_key_is_not_a_login_and_a_login_is_not_a_key(config, helper, conn):
    user_id = library_db.add_user(conn, "family")
    key = _paired_key(helper, conn, user_id)["api_key"]
    auth = {"Authorization": f"Bearer {key}"}
    for page in ("/packs", "/computers", "/admin/import"):
        resp = helper.get(page, headers=auth, follow_redirects=False)
        assert resp.status_code == 303, page
        assert resp.headers["location"].startswith("/login"), page

    admin_id = library_db.add_user(conn, "owner", role="admin")
    library_db.set_user_password_hash(conn, admin_id, hash_password("testpass123"))
    with TestClient(create_app(config)) as browser:
        login = browser.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login.text).group(1)
        browser.post(
            "/login",
            data={"display_name": "owner", "password": "testpass123", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert browser.get("/packs", follow_redirects=False).status_code == 200
        assert browser.get(f"{API}/whoami").status_code == 401


def test_a_visit_is_recorded_then_throttled(helper, conn):
    user_id = library_db.add_user(conn, "family")
    paid = _paired_key(helper, conn, user_id)
    computer_id = paid["computer"]["id"]

    _whoami(helper, paid["api_key"])
    first = library_db.get_client_computer(conn, computer_id)
    assert first["last_seen_ip"] == "testclient"
    assert first["last_seen_at"]

    _whoami(helper, paid["api_key"])
    assert library_db.get_client_computer(conn, computer_id)["last_seen_at"] == first["last_seen_at"]

    with conn:
        conn.execute("UPDATE client_computers SET last_seen_at = ?", (PAST,))
    _whoami(helper, paid["api_key"])
    assert library_db.get_client_computer(conn, computer_id)["last_seen_at"] > PAST


def test_no_secret_is_stored(helper, conn):
    user_id = library_db.add_user(conn, "family")
    started = _start(helper)
    _approve(conn, started, user_id)
    key = _poll(helper, started["device_code"]).json()["api_key"]
    for table in ("client_computers", "computer_pairings", "sessions"):
        for row in conn.execute(f"SELECT * FROM {table}"):
            text = " ".join(str(v) for v in row)
            assert key not in text
            assert key.removeprefix("omnichest_") not in text
            assert started["device_code"] not in text


def test_expired_pairings_are_pruned_at_startup(config, helper, conn):
    _start(helper, "stale")
    with conn:
        conn.execute("UPDATE computer_pairings SET expires_at = ?", (PAST,))
    with TestClient(create_app(config)):
        pass
    assert conn.execute("SELECT COUNT(*) FROM computer_pairings").fetchone()[0] == 0


# --- printers at a glance (webui/printer_glance.py) ----------------------


def _printer(conn, name, url=None, *, status=library_db.IN_USE, monitoring=True):
    printer_id = library_db.add_printer(conn, name, "fdm")
    if url:
        library_db.set_printer_moonraker(conn, printer_id, url=url, monitoring_enabled=monitoring)
    library_db.set_printer_status(conn, printer_id, status)
    return printer_id


def _key_header(helper, conn):
    user_id = library_db.add_user(conn, "family", role="viewer")
    return {"Authorization": f"Bearer {_paired_key(helper, conn, user_id)['api_key']}"}


def _glance(helper, auth):
    resp = helper.get(f"{API}/printers", headers=auth)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
def clock(helper):
    """The glance's clock, moved by hand: `clock[0] += 61`."""
    now = [1000.0]
    helper.app.state.printer_glance = PrinterGlance(clock=lambda: now[0])
    return now


def test_printers_need_a_key(helper):
    resp = helper.get(f"{API}/printers")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"


def test_each_monitored_printer_is_one_line_in_the_pages_order(helper, conn, fake_moonraker):
    auth = _key_header(helper, conn)
    printing, idle = fake_moonraker(), fake_moonraker()
    printing.objects["print_stats"] = {"state": "printing", "filename": "a.gcode", "print_duration": 60.0, "info": {}}
    printing.objects["virtual_sdcard"] = {"progress": 0.826}
    printing.objects["extruder"] = {"temperature": 214.6, "target": 215.0}
    printing.objects["heater_bed"] = {"temperature": 60.2, "target": 60.0}
    core = _printer(conn, "VCore 3 500", printing.url)
    minion = _printer(conn, "V-MiniON", idle.url)
    # The Printers page has no live panel for any of these, so neither
    # does the menu.
    _printer(conn, "Retired", fake_moonraker().url, status=library_db.RETIRED)
    _printer(conn, "Switched off", fake_moonraker().url, monitoring=False)
    _printer(conn, "No address")

    body = _glance(helper, auth)

    assert body == {
        "printers": [
            {
                "id": minion,
                "name": "V-MiniON",
                "online": True,
                "summary": "Idle · nozzle 26 °C · bed 26 °C",
                "web_url": f"{idle.url}/",
                "printing": False,
                "glance": None,
                "eta": None,
            },
            {
                "id": core,
                "name": "VCore 3 500",
                "online": True,
                "summary": "Printing 83% · nozzle 215/215 °C · bed 60/60 °C",
                "web_url": f"{printing.url}/",
                # No file header to read: the ETA counts from the
                # progress alone, 60 s for 82.6%.
                "printing": True,
                "glance": "VCore 3 500 · 83% · ETA {eta}",
                "eta": body["printers"][1]["eta"],
            },
        ],
        "poll": 10,
    }
    assert body["printers"][1]["eta"].endswith(":00Z")


def test_the_printers_menu_is_told_every_printer_in_use_with_its_state(helper, conn, fake_moonraker):
    """Six states, each with its printers. One opens its own web page, one
    with no address its page here, and one that is off nothing."""
    auth = _key_header(helper, conn)
    printing, down = fake_moonraker(), fake_moonraker()
    printing.objects["print_stats"] = {"state": "printing", "filename": "a.gcode", "print_duration": 60.0, "info": {}}
    down.klippy_state = "shutdown"
    core = _printer(conn, "Core 10", printing.url)
    _printer(conn, "Core 9", "http://127.0.0.1:9")
    _printer(conn, "Broken", down.url)
    quiet = _printer(conn, "Quiet", fake_moonraker().url, monitoring=False)
    plain = _printer(conn, "Plain")
    _printer(conn, "Sold", fake_moonraker().url, status=library_db.RETIRED)

    body = helper.get(f"{API}/printers?states=1", headers=auth).json()

    assert [state["name"] for state in body["states"]] == [
        "Printing", "Paused", "Needs attention", "Ready", "Off", "No live status",
    ]
    names = {state["key"]: state["name"] for state in body["states"]}
    told = [(p["name"], names[p["state"]], p["summary"], p["web_url"], p["page"]) for p in body["printers"]]
    quiet_url = conn.execute("SELECT moonraker_url FROM printers WHERE id = ?", (quiet,)).fetchone()[0]
    assert told == [
        ("Broken", "Needs attention", "Klipper is shut down", f"{down.url}/", None),
        ("Core 9", "Off", "Offline", None, None),
        ("Core 10", "Printing", told[2][2], f"{printing.url}/", None),
        ("Plain", "No live status", "", None, f"/printers/{plain}"),
        ("Quiet", "No live status", "", f"{quiet_url}/", None),
    ]
    assert told[2][2].startswith("Printing") and body["poll"] == 10
    # What the tooltip reads is as an older helper gets it.
    [old] = [p for p in _glance(helper, auth)["printers"] if p["id"] == core]
    [new] = [p for p in body["printers"] if p["id"] == core]
    assert "state" not in old and {key: new[key] for key in old} == old


def test_a_printer_still_being_asked_has_no_live_status_yet(helper, conn, monkeypatch):
    auth = _key_header(helper, conn)
    printer_id = _printer(conn, "Slow", "http://127.0.0.1:9")
    monkeypatch.setattr(PrinterGlance, "looks", lambda self, printers, *, wait: {printer_id: None})

    [line] = helper.get(f"{API}/printers?states=1", headers=auth).json()["printers"]

    assert (line["state"], line["summary"], line["page"]) == ("none", "Asking…", f"/printers/{printer_id}")


def test_with_no_live_printer_the_helper_still_asks_rarely(helper, conn):
    auth = _key_header(helper, conn)
    _printer(conn, "Plain")

    body = helper.get(f"{API}/printers?states=1", headers=auth).json()

    assert (len(body["printers"]), body["poll"]) == (1, 300)


def test_a_printer_that_is_off_says_so(helper, conn):
    auth = _key_header(helper, conn)
    _printer(conn, "V-MiniON", "http://127.0.0.1:9")

    [line] = _glance(helper, auth)["printers"]

    assert line["online"] is False
    assert line["summary"] == "Offline"


def test_with_klipper_not_ready_the_print_is_not_described(helper, conn, fake_moonraker):
    """print_stats says `standby` then, which would read as a healthy
    idle printer."""
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    fake.klippy_state = "shutdown"
    _printer(conn, "VCore 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]

    assert line["online"] is True
    assert line["summary"] == "Klipper is shut down"
    assert ("GET", "/printer/objects/query") not in fake.paths_requested


@pytest.mark.parametrize(
    ("stored", "front_page"),
    [
        ("http://core_3_wired.home", "http://core_3_wired.home/"),
        ("http://192.0.2.76:7125", "http://192.0.2.76:7125/"),
        ("https://printer.lan/", "https://printer.lan/"),
        # A path is never kept: GET /printer/emergency_stop stops the
        # printer, and a click must not be able to become that.
        ("http://core_3_wired.home/printer/emergency_stop", "http://core_3_wired.home/"),
        ("http://core_3_wired.home/moonraker", "http://core_3_wired.home/"),
        # Nor a user name and password, which would travel to the helper.
        ("http://pi:secret@printer.home:80", "http://printer.home:80/"),
        ("http://[fd00::76]:7125", "http://[fd00::76]:7125/"),
        ("ftp://printer.home", None),
        ("http://printer.home:99999", None),
        ("http://", None),
    ],
)
def test_a_line_offers_only_the_printers_front_page(stored, front_page):
    assert printer_glance.web_address(stored) == front_page


def test_a_printer_without_a_heated_bed_shows_only_its_nozzle(helper, conn, fake_moonraker):
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    del fake.objects["heater_bed"]
    _printer(conn, "Mini", fake.url)

    [line] = _glance(helper, auth)["printers"]

    assert line["summary"] == "Idle · nozzle 26 °C"


def test_a_reading_is_shared_for_five_seconds(helper, conn, fake_moonraker, clock):
    """Any number of helpers cost one poll per printer in that time."""
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _printer(conn, "VCore 3 500", fake.url)

    _glance(helper, auth)
    clock[0] += 4
    _glance(helper, auth)
    assert fake.paths_requested.count(("GET", "/server/info")) == 1

    clock[0] += 2
    _glance(helper, auth)
    assert fake.paths_requested.count(("GET", "/server/info")) == 2


def test_a_printer_that_answers_wrongly_is_left_alone_for_a_minute(helper, conn, fake_moonraker, clock):
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    fake.override["/server/info"] = (401, b"{}")
    _printer(conn, "VCore 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]
    assert line["online"] is True
    assert line["summary"] == "Answered, but not usefully"

    clock[0] += 59
    _glance(helper, auth)
    assert len(fake.requests) == 1

    clock[0] += 2
    _glance(helper, auth)
    assert len(fake.requests) == 2


def test_a_changed_address_is_never_answered_from_the_old_reading(helper, conn, fake_moonraker, clock):
    auth = _key_header(helper, conn)
    printer_id = _printer(conn, "VCore 3 500", "http://127.0.0.1:9")
    assert _glance(helper, auth)["printers"][0]["summary"] == "Offline"

    library_db.set_printer_moonraker_url(conn, printer_id, fake_moonraker().url)

    assert _glance(helper, auth)["printers"][0]["summary"].startswith("Idle")


def test_printers_are_asked_together(helper, conn, fake_moonraker):
    """So one that is slow, or off, costs its time beside the others
    rather than before them."""
    auth = _key_header(helper, conn)
    for name in ("A", "B", "C"):
        fake = fake_moonraker()
        fake.delay = 0.5
        _printer(conn, name, fake.url)

    started = time.monotonic()
    assert len(_glance(helper, auth)["printers"]) == 3
    # Two requests a printer, so 1 s each; one after another would be 3 s.
    assert time.monotonic() - started < 2.5


def test_the_glance_only_ever_asks_allow_listed_questions(helper, conn, fake_moonraker):
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _printer(conn, "VCore 3 500", fake.url)
    # Alone: its print history is read beside it (test_webui_printers.py).
    helper.app.state.printer_glance = PrinterGlance()

    _glance(helper, auth)

    assert fake.paths_requested == [("GET", "/server/info"), ("GET", "/printer/objects/query")]


def test_with_no_printer_to_report_the_helper_asks_rarely(helper, conn, fake_moonraker):
    auth = _key_header(helper, conn)
    _printer(conn, "Switched off", fake_moonraker().url, monitoring=False)

    assert _glance(helper, auth) == {"printers": [], "poll": 300}


# --- a print's ETA in the tray -----

V_CORE_FILE = "Hardware/RatRig V-Core-3-500 - 0.6mm Nozzle_AMS-HT Top Side Mount_1x_0.3mm_PETG_1h55m.gcode"


def _v_core_printing(fake):
    """A printer as it read, 43% into a part."""
    fake.objects["print_stats"] = {
        "state": "printing", "filename": V_CORE_FILE, "print_duration": 2872.0, "filament_used": 15774.57, "info": {},
    }
    fake.objects["virtual_sdcard"] = {"progress": 0.4295}
    fake.objects["display_status"] = {"message": None, "progress": 0.42}
    fake.files[V_CORE_FILE] = {"estimated_time": 6893, "filament_total": 36563.41, "slicer": "PrusaSlicer"}


@pytest.fixture
def at_five(helper):
    """The glance at 17:00 UTC, its sharing clock moved by hand:
    `at_five[0] += 6`."""
    now = [1000.0]
    helper.app.state.printer_glance = PrinterGlance(
        clock=lambda: now[0], wall=lambda: datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
    )
    return now


def test_a_print_s_eta_is_reckoned_as_home_assistant_s_moonraker_integration_reckons_it(
    helper, conn, fake_moonraker, at_five
):
    """The fraction done is the average of the slicer's progress (42%)
    and the filament used against the file's total (43.1%), 42.57%; 2,872
    s printed over that is 6,746 s, so 3,874 s are left, and 17:00 and
    3,874 s is 18:04:34, which rounds to 18:05."""
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _v_core_printing(fake)
    _printer(conn, "V-Core 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]

    assert line["printing"] is True
    assert line["glance"] == "V-Core 3 500 · 43% · ETA {eta}"
    assert line["eta"] == "2026-11-18T18:05:00Z"
    # The menu's own line is as it was.
    assert line["summary"].startswith("Printing 43%")


def test_a_files_estimate_is_asked_once_a_print(helper, conn, fake_moonraker, at_five):
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _v_core_printing(fake)
    _printer(conn, "V-Core 3 500", fake.url)

    _glance(helper, auth)
    at_five[0] += 6
    _glance(helper, auth)
    asked = [path for _, path in fake.paths_requested]
    assert asked.count("/printer/objects/query") == 2
    assert asked.count("/server/files/metadata") == 1

    fake.objects["print_stats"]["filename"] = "next.gcode"
    at_five[0] += 6
    _glance(helper, auth)
    assert [path for _, path in fake.paths_requested].count("/server/files/metadata") == 2


def test_a_file_moonraker_has_no_header_for_counts_from_its_progress_and_is_not_asked_again(
    helper, conn, fake_moonraker, at_five
):
    """The integration's fallback: neither estimate, so the progress alone
    - 42%, so 3,966 s left, 18:06:06, which rounds to 18:06."""
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _v_core_printing(fake)
    fake.files.clear()
    _printer(conn, "V-Core 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]
    at_five[0] += 6
    _glance(helper, auth)

    assert line["eta"] == "2026-11-18T18:06:00Z"
    assert [path for _, path in fake.paths_requested].count("/server/files/metadata") == 1


def test_a_paused_print_is_listed_with_no_eta(helper, conn, fake_moonraker, at_five):
    """It keeps the blue dot, and nothing can be reckoned while it
    waits."""
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _v_core_printing(fake)
    fake.objects["print_stats"]["state"] = "paused"
    _printer(conn, "V-Core 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]

    assert (line["printing"], line["glance"], line["eta"]) == (True, "V-Core 3 500 · paused at 43%", None)


def test_a_print_just_started_is_listed_before_it_has_an_eta(helper, conn, fake_moonraker, at_five):
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _v_core_printing(fake)
    fake.objects["print_stats"].update(print_duration=0.0, filament_used=0.0)
    fake.objects["virtual_sdcard"] = {"progress": 0.0}
    fake.objects["display_status"] = {"message": None, "progress": 0.0}
    _printer(conn, "V-Core 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]

    assert (line["printing"], line["glance"], line["eta"]) == (True, "V-Core 3 500 · 0%", None)


@pytest.mark.parametrize("state", ["standby", "complete", "cancelled", "error"])
def test_a_printer_with_no_print_under_way_has_no_tooltip_line(helper, conn, fake_moonraker, at_five, state):
    auth = _key_header(helper, conn)
    fake = fake_moonraker()
    _v_core_printing(fake)
    fake.objects["print_stats"]["state"] = state
    _printer(conn, "V-Core 3 500", fake.url)

    [line] = _glance(helper, auth)["printers"]

    assert (line["printing"], line["glance"], line["eta"]) == (False, None, None)
    assert "/server/files/metadata" not in [path for _, path in fake.paths_requested]


def test_a_computer_revoking_itself_is_in_the_deletions_log(helper, conn, caplog):
    """What uninstalling the helper does (DELETE /api/helper/v1/computer)."""
    user_id = library_db.add_user(conn, "family")
    paid = _paired_key(helper, conn, user_id)

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        resp = helper.delete("/api/helper/v1/computer", headers={"Authorization": f"Bearer {paid['api_key']}"})

    assert resp.status_code == 204
    assert _whoami(helper, paid["api_key"]).status_code == 401
    assert [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"] == [
        f"the computer “DESKTOP-PC” of family (computer {paid['computer']['id']}) revoked itself"
    ]
