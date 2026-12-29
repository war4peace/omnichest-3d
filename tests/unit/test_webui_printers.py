"""The Printers page, its cards, and a printer's own page
(webui/routes_printers.py, webui/printer_view.py; architecture.md, "The
Printers page").

Live state comes from the `fake_moonraker` fixture, a real HTTP server, so
what a page does to a printer is observable: which requests arrive, and how
often it is told to come back.
"""

import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, moonraker
from omnichest3d.config import Config
from omnichest3d.rendering.print_job_metadata import PrintedObject, PrintJobMetadata
from omnichest3d.webui import printer_glance as printer_glance_module
from omnichest3d.webui import routes_printers
from omnichest3d.webui.app import create_app
from omnichest3d.webui.printer_glance import PrinterGlance
from omnichest3d.webui.auth import hash_password

ARCHIVE = "/archive/Prints/FDM"
HTMX = {"HX-Request": "true"}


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
def client(config, monkeypatch):
    # A page waits a second for its printers and then shows the rest. On a busy
    # machine the stand-ins need longer, and these tests look at their answers.
    monkeypatch.setattr(routes_printers, "CARDS_WAIT", 20.0)
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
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


def _login_viewer(client, conn):
    _login_admin(client)
    viewer_id = library_db.add_user(conn, "family", role="viewer")
    library_db.set_user_password_hash(conn, viewer_id, hash_password("familypass123"))
    client.post("/logout", data={"csrf_token": _csrf(client.get("/printers").text)}, follow_redirects=False)
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post(
        "/login",
        data={"display_name": "family", "password": "familypass123", "csrf_token": _csrf(login.text)},
        follow_redirects=False,
    )


def _printer(conn, name, url=None, *, status=library_db.IN_USE, monitoring=True, **details):
    printer_id = library_db.add_printer(conn, name, "fdm", **details)
    if url:
        library_db.set_printer_moonraker(conn, printer_id, url=url, monitoring_enabled=monitoring)
    library_db.set_printer_status(conn, printer_id, status)
    return printer_id


def _archive_job(conn, relative_path, *objects, seconds=13595):
    return library_db.upsert_print_job(
        conn,
        path=f"{ARCHIVE}/{relative_path}",
        size_bytes=1,
        modified_at="2026-09-07T00:00:00+00:00",
        metadata=PrintJobMetadata(print_seconds=seconds, objects=tuple(PrintedObject(o, 1) for o in objects)),
    )


def _pack(conn, config, name):
    dest = config.stl_out_path / "_UNSORTED" / name
    dest.mkdir(parents=True, exist_ok=True)
    with conn:
        return conn.execute(
            """
            INSERT INTO packs (unit_id, display_name, kind, stl_out_path, source_names,
                               run_id, accepted_at, category)
            VALUES (?, ?, 'single_archive', ?, '[]', 'run-1', '2026-09-07T00:00:00+00:00', '_UNSORTED')
            """,
            (f"unit-{name}", name, str(dest)),
        ).lastrowid


def _printing(fake, filename, *, progress=0.62, layer=(40, 207), seconds=1830.0):
    fake.objects["print_stats"] = {
        "state": "printing",
        "filename": filename,
        "print_duration": seconds,
        "info": {"current_layer": layer[0], "total_layer": layer[1]},
    }
    fake.objects["virtual_sdcard"] = {"progress": progress}
    fake.objects["extruder"] = {"temperature": 214.6, "target": 215.0}
    fake.objects["heater_bed"] = {"temperature": 60.2, "target": 60.0}


def _next_poll(html: str) -> str | None:
    match = re.search(r'hx-trigger="every ([^"]+)"', html)
    return match.group(1) if match else None


def _runs(conn, printer_id, *paths, status="completed"):
    """One print a day of September, in the order given."""
    library_db.write_print_runs(
        conn,
        printer_id,
        [
            library_db.PrintRun(
                f"{n:06X}", f"2026-09-{n:02d}T10:00:00+00:00", path, status, None, 3600.0, None, None
            )
            for n, path in enumerate(paths, start=1)
        ],
    )


def _histories_read(client) -> None:
    """Waits until no print history is being read."""
    for _ in range(500):
        if not client.app.state.printer_histories._readers:
            return
        time.sleep(0.01)
    raise AssertionError("a history is still being read")


def _cards(client) -> str:
    return " ".join(client.get("/printers/cards", headers=HTMX).text.split())


def _card(html: str, name: str) -> str:
    """One printer's card."""
    [card] = [c for c in re.findall(r'<article class="printer-card.*?</article>', html) if f">{name}</a>" in c]
    return card


def _second_row(html: str, name: str) -> str:
    row = _card(html, name).split('<div class="printer-card-state">', 1)[1]
    return re.sub(r"<[^>]+>", " ", row).strip()


def _headings(html: str) -> list[str]:
    """The areas' headings, as they are read."""
    said = re.findall(r"<summary>(.*?)</summary>", " ".join(html.split()))
    return [" ".join(re.sub(r"<[^>]+>", "", one).split()) for one in said]


# --- the page and its cards ---------------------------------------------


def test_a_card_is_the_state_the_name_and_then_how_far_along(client, conn, fake_moonraker):
    """A state's icon and the name, then the percentage and the time
    left, or the state in words."""
    _login_admin(client)
    core, minion, stopped = fake_moonraker(), fake_moonraker(), fake_moonraker()
    _printing(core, "Jobs/gilet.gcode", progress=0.43, seconds=3600.0)
    minion.objects["print_stats"] = {"state": "paused", "filename": "a.gcode", "print_duration": 60.0, "info": {}}
    minion.objects["virtual_sdcard"] = {"progress": 0.2}
    stopped.klippy_state = "shutdown"
    _printer(conn, "V-Core", core.url)
    _printer(conn, "V-Minion", minion.url)
    _printer(conn, "Ender", stopped.url)
    _printer(conn, "Idle One", fake_moonraker().url)
    _printer(conn, "Asleep", "http://127.0.0.1:9")
    _printer(conn, "Bambu Lab X2D")
    _printer(conn, "Garage", core.url, monitoring=False)

    html = _cards(client)

    for name, state, row in (
        ("V-Core", "printing", "43% 1h 20m"),
        ("V-Minion", "paused", "20% Paused"),
        ("Ender", "trouble", "Klipper shut down"),
        ("Idle One", "ready", "Ready"),
        ("Asleep", "off", "Off"),
        ("Bambu Lab X2D", "none", "No live status"),
        ("Garage", "none", "No live status"),
    ):
        assert f'class="printer-dot printer-dot-{state}"' in _card(html, name), name
        assert " ".join(_second_row(html, name).split()) == row


def test_the_page_waits_for_no_printer_and_its_cards_are_one_request(client, conn, monkeypatch):
    """A hundred cards are one request, not a hundred, and a printer that
    does not answer holds up neither the page nor the card beside it."""
    _login_admin(client)
    _printer(conn, "Slow", "http://192.0.2.10")
    _printer(conn, "Quick", "http://192.0.2.11")
    release = threading.Event()

    def read(printer):
        if printer["name"] == "Slow":
            release.wait(10)
        return printer_glance_module.Reading(unreachable=True)

    monkeypatch.setattr(printer_glance_module, "_read", read)
    monkeypatch.setattr(routes_printers, "CARDS_WAIT", 0.2)
    try:
        page = client.get("/printers").text
        cards = _cards(client)
    finally:
        release.set()

    assert "Asking…" in _second_row(" ".join(page.split()), "Slow")
    cards_poll = 'hx-get="/printers/cards?view=cards&amp;group=place&amp;time=left" hx-trigger="every 5s, load"'
    assert page.count("/printers/cards") == 1 and cards_poll in page
    assert _second_row(cards, "Quick") == "Off" and _second_row(cards, "Slow") == "Asking…"
    # The same attributes, so base.html puts in what changed and leaves a
    # box being used alone.
    assert cards_poll in cards


def test_a_printer_asked_again_keeps_its_last_state_meanwhile(conn, monkeypatch):
    """Otherwise a printer that is off would be "Asking…" once a minute."""
    now = [1000.0]
    glance = PrinterGlance(clock=lambda: now[0])
    _printer(conn, "V-Minion", "http://192.0.2.10")
    release = threading.Event()
    release.set()
    reading = printer_glance_module.Reading(unreachable=True)
    monkeypatch.setattr(printer_glance_module, "_read", lambda printer: release.wait(10) and reading)
    printers = library_db.list_printers(conn)
    assert glance.looks(printers, wait=5)[1].reading is reading

    release.clear()
    now[0] += 61
    assert glance.looks(printers, wait=0.05)[1].reading is reading
    now[0] += 60  # two minutes on it stands for nothing
    assert glance.looks(printers, wait=0.05) == {1: None}
    release.set()
    assert glance.looks(printers, wait=5)[1].reading is reading
    glance.close()


def test_a_printer_that_trips_the_reading_costs_only_its_own_card(client, conn, monkeypatch, caplog):
    """One answer holds every card."""
    _login_admin(client)
    _printer(conn, "Odd", "http://192.0.2.10")
    _printer(conn, "Plain", "http://192.0.2.11")

    def fetch(url, *, api_key=None):
        if url.endswith(".10"):
            raise RuntimeError("nobody foresaw this")
        return moonraker.PrinterStatus(klippy_state="ready", state="printing", filename="a.gcode", progress=0.5)

    def estimate(*_, **__):
        raise RuntimeError("nor this")

    monkeypatch.setattr(printer_glance_module.moonraker, "fetch_status", fetch)
    monkeypatch.setattr(printer_glance_module.moonraker, "fetch_file_estimate", estimate)

    html = _cards(client)

    assert _second_row(html, "Odd") == "Answered wrongly" and _second_row(html, "Plain").split() == ["50%", "Printing"]
    assert "reading the printer Odd failed" in caplog.text and "reading the print file of Plain failed" in caplog.text


def test_a_page_with_no_printer_to_ask_does_not_ask_again(client, conn):
    _login_admin(client)
    _printer(conn, "Bambu Lab X2D")

    assert "/printers/cards" not in _cards(client) and "every 5s" not in _cards(client)


def test_the_cards_are_under_their_areas_and_racks(client, conn, fake_moonraker):
    """A rack has a heading only where its area has more than one."""
    _login_admin(client)
    fake = fake_moonraker()
    _printing(fake, "a.gcode")
    for name, area, rack, url in (
        ("V10", "Hall A", "10", fake.url),
        ("V2", "Hall A", "2", fake.url),
        ("V1", "hall a", "2", None),
        ("Resin 1", "Cellar", "1", None),
        ("Loose", None, "1", None),
    ):
        _printer(conn, name, url, area=area, rack=rack)

    html = _cards(client)

    assert _headings(html) == ["Cellar 1", "hall a 3 · 2 printing", "No area 1"]
    racks = re.findall(r'class="printer-rack-name">([^<]+)<', html)
    assert racks == ["Rack 2 · 2", "Rack 10 · 1"]
    names = re.findall(r'class="printer-card-name"[^>]*>([^<]+)<', html)
    assert names == ["Resin 1", "V1", "V2", "V10", "Loose"]


def test_with_no_area_anywhere_every_printer_is_in_one_place(client, conn):
    _login_admin(client)
    _printer(conn, "B")
    _printer(conn, "A")
    assert _headings(_cards(client)) == []

    _printer(conn, "C", rack="2")
    _printer(conn, "D", rack="Rack by the door")
    assert _headings(_cards(client)) == ["Rack 1 2", "Rack 2 1", "Rack by the door 1"]


def test_a_retired_printer_is_folded_away_at_the_bottom_for_everyone(client, conn):
    _printer(conn, "In use")
    _printer(conn, "Sold", status=library_db.RETIRED)
    _login_viewer(client, conn)

    html = _cards(client)

    assert _headings(html) == ["Retired printers 1"]
    folded = html[html.index('id="retired-printers"') :]
    assert "Sold" in folded and "In use" not in folded
    assert re.search(r'<details class="printer-group is-retired" id="retired-printers">', html)
    assert _second_row(html, "Sold") == "Retired"


def test_an_admin_has_the_buttons_and_a_viewer_does_not(client, conn):
    _login_admin(client)
    empty = client.get("/printers").text
    assert "No printers yet." in empty and "Add printer…" in empty
    printer_id = _printer(conn, "V-Core")
    admins = client.get("/printers").text, client.get(f"/printers/{printer_id}").text
    _login_viewer(client, conn)
    viewers = client.get("/printers").text, client.get(f"/printers/{printer_id}?edit=1").text

    assert 'href="/printers/add"' in admins[0]
    assert all(word in admins[1] for word in ("Edit…", "Retire…", "Delete…"))
    for page in viewers:
        for word in ("Add printer", "Edit…", "Retire…", "Delete…", "/retire", "Moonraker"):
            assert word not in page, word


def test_the_admin_page_of_printers_is_gone(client, conn):
    _login_admin(client)

    assert client.get("/admin/printers", follow_redirects=False).status_code == 404


# --- many printers: the search, the filters, the groups, the List -------


def _shop(conn, fake_moonraker):
    """Six printers in use and one retired; two print, one is off."""
    fast, slow = fake_moonraker(), fake_moonraker()
    _printing(fast, "Jobs/gilet.gcode", progress=0.9, seconds=3600.0)
    _printing(slow, "Vases/rose.gcode", progress=0.1, seconds=3600.0)
    voron = {"brand": "Voron", "model": "2.4", "volume_x_mm": 350}
    mini = {"brand": "Prusa", "model": "MINI+", "volume_x_mm": 180}
    for name, url, details in (
        ("Voron 2", fast.url, voron | {"area": "Hall A", "purpose": "Parts"}),
        ("Voron 10", slow.url, voron | {"area": "hall a", "purpose": "parts"}),
        ("Mini", "http://127.0.0.1:9", mini | {"area": "Hall B", "rack": "2"}),
        ("Big One", fake_moonraker().url, {"area": "Hall B", "brand": "RatRig", "model": "V-Core", "volume_z_mm": 500}),
        ("Plain", None, {}),
        ("Half", None, {"area": "Hall B", "brand": "Voron", "volume_x_mm": 200, "volume_y_mm": 299.5}),
        ("Sold", None, {"area": "Hall A", "brand": "Voron", "status": library_db.RETIRED}),
    ):
        _printer(conn, name, url, **details)


def _names(html: str) -> list[str]:
    """The printers in use the page shows, in its order."""
    in_use = html.split('id="retired-printers"')[0]
    return re.findall(r'(?:class="printer-card-name"|<td class="is-name"><a)[^>]*>([^<]+)<', in_use)


def _chips(html: str) -> list[str]:
    row = re.search(r'<div class="printer-states">(.*?)</div>', html, re.S).group(1)
    return [" ".join(re.sub(r"<[^>]+>", "", one).split()) for one in re.findall(r"<a .*?</a>", row, re.S)]


@pytest.mark.parametrize(
    "q,found",
    [
        ("voron", ["Half", "Voron 2", "Voron 10"]),  # the name or the brand
        ("name:voron", ["Voron 2", "Voron 10"]),
        ('area:"hall a"', ["Voron 2", "Voron 10"]),
        ("rack:2", ["Mini"]),
        ("purpose:PARTS voron", ["Voron 2", "Voron 10"]),
        ("purpose:none", ["Big One", "Half", "Mini", "Plain"]),
        ("model:2.4", ["Voron 2", "Voron 10"]),
        ('model:"Voron 2.4"', ["Voron 2", "Voron 10"]),
        ("model:none", ["Half", "Plain"]),
        ("brand:vor", []),
        ("brand:vor*", ["Half", "Voron 2", "Voron 10"]),
        ("!voron", ["Big One", "Mini", "Plain"]),
        ("brand:!voron", ["Big One", "Mini", "Plain"]),
        ("technology:fdm name:o", ["Big One", "Voron 2", "Voron 10"]),
        ('size:"200 to 299 mm"', ["Half"]),
        ("size:none", ["Plain"]),
        ("state:printing", ["Voron 2", "Voron 10"]),
        ('state:"no live status"', ["Half", "Plain"]),
        ("state:off", ["Mini"]),
        ("state:!printing area:hall*", ["Big One", "Half", "Mini"]),
        ("none", []),  # on its own it is a word like any other
        ("vinyl:yes voron name:2", ["Voron 2"]),
    ],
)
def test_the_box_finds_printers_by_what_is_known_of_them(client, conn, fake_moonraker, q, found):
    """The pack list's grammar, with the printers' own keys."""
    _login_admin(client)
    _shop(conn, fake_moonraker)

    html = client.get("/printers/cards", params={"q": q, "group": "nothing"}, headers=HTMX).text

    assert _names(html) == found
    assert ("No printer matches." in html or "No printer in use matches." in html) == (not found)
    assert ("Not understood, ignored: vinyl:yes" in html) == ("vinyl" in q)


def test_the_states_are_filters_and_count_what_the_rest_of_the_search_finds(client, conn, fake_moonraker):
    _login_admin(client)
    _shop(conn, fake_moonraker)

    everything = client.get("/printers/cards", headers=HTMX).text
    printing = client.get("/printers", params={"q": "state:printing brand:voron"}).text
    none_here = client.get("/printers/cards", params={"q": "state:paused name:voron"}, headers=HTMX).text

    assert _chips(everything) == ["All 6", "Printing 2", "Ready 1", "Off 1", "No live status 2"]
    assert 'href="/printers?q=state%3A%22no+live+status%22"' in everything
    # A page asked for by state waits for the printers, as the poll does.
    assert _names(printing) == ["Voron 2", "Voron 10"]
    assert _chips(printing) == ["All 3", "Printing 2", "No live status 1"]
    assert re.search(r'class="chip is-on" href="/printers\?q=brand%3Avoron\+state%3Aprinting"', printing)
    assert 'href="/printers?q=brand%3Avoron">All 3<' in printing.replace("\n", "")
    # The one pressed stays, at none, or it could not be let go.
    assert _chips(none_here) == ["All 2", "Printing 2", "Paused 0"]


def test_a_filter_offers_what_there_is_and_writes_the_box(client, conn, fake_moonraker):
    _login_admin(client)
    _shop(conn, fake_moonraker)

    page = client.get("/printers").text

    offered = {
        key: re.findall(r'<option value="([^"]*)"[^>]*>([^<]+)</option>', select)
        for key, select in re.findall(r'<select id="printer-(\w+)-select"(.*?)</select>', page, re.S)
    }
    # Technology holds one value, so there is nothing to choose.
    assert list(offered) == ["area", "purpose", "brand", "model", "size"]
    assert offered["area"] == [
        ("", "All"), ("Hall A", "Hall A (2)"), ("Hall B", "Hall B (3)"), ("none", "Not given (1)"),
    ]
    assert offered["size"][1:] == [
        ("Under 200 mm", "Under 200 mm (1)"), ("200 to 299 mm", "200 to 299 mm (1)"),
        ("300 to 399 mm", "300 to 399 mm (2)"), ("400 mm and over", "400 mm and over (1)"), ("none", "Not given (1)"),
    ]
    assert ("Voron 2.4", "Voron 2.4 (2)") in offered["model"]
    chosen = client.get(
        "/printers", params={"q": "o state:!off", "sort": "-size", "area": "Hall B"}, follow_redirects=False
    )
    assert chosen.headers["location"] == "/printers?q=o+state%3A%21off+area%3A%22Hall+B%22&sort=-size"
    page = client.get(chosen.headers["location"]).text
    assert re.search(r'<option value="Hall B" selected>', page)
    cleared = client.get("/printers", params={"q": 'area:"Hall B"', "area": ""}, follow_redirects=False)
    assert cleared.headers["location"] == "/printers"
    typed = client.get("/printers", params={"q": "area:!x"}).text
    assert '<option value="" selected disabled>As typed</option>' in typed


def test_with_no_area_anywhere_the_rack_is_the_filter(client, conn):
    _login_admin(client)
    _printer(conn, "A")
    _printer(conn, "B", rack="2")

    page = client.get("/printers").text

    assert 'id="printer-rack-select"' in page and 'id="printer-area-select"' not in page


@pytest.mark.parametrize(
    "group,headings",
    [
        ("place", ["Hall A 2 · 2 printing", "Hall B 3", "No area 1"]),
        ("purpose", ["Parts 2 · 2 printing", "Not given 4"]),
        ("brand", ["Prusa 1", "RatRig 1", "Voron 3 · 2 printing", "Not given 1"]),
        ("model", ["Prusa MINI+ 1", "RatRig V-Core 1", "Voron 2.4 2 · 2 printing", "Not given 2"]),
        ("technology", ["FDM 6 · 2 printing"]),
        (
            "size",
            ["Under 200 mm 1", "200 to 299 mm 1", "300 to 399 mm 2 · 2 printing", "400 mm and over 1", "Not given 1"],
        ),
        ("state", ["Printing 2", "Ready 1", "Off 1", "No live status 2"]),
        ("nothing", []),
    ],
)
def test_the_printers_are_grouped_by_any_of_their_details(client, conn, fake_moonraker, group, headings):
    _login_admin(client)
    _shop(conn, fake_moonraker)

    html = client.get("/printers/cards", params={"group": group}, headers=HTMX).text

    assert _headings(html) == [*headings, "Retired printers 1"]
    # The List says the same, an area's racks each their own.
    listed = client.get("/printers/cards", params={"group": group, "view": "list"}, headers=HTMX).text
    rows = re.findall(r'<th colspan="\d+" scope="rowgroup">(.*?)</th>', " ".join(listed.split()))
    said = [" ".join(re.sub(r"<[^>]+>", "", row).split()) for row in rows]
    if group == "place":
        assert said == ["Hall A 2 · 2 printing", "Hall B, rack 1 2", "Hall B, rack 2 1", "No area 1"]
    else:
        assert said == headings


def test_the_search_narrows_the_retired_too_and_opens_them_when_only_they_match(client, conn, fake_moonraker):
    _login_admin(client)
    _shop(conn, fake_moonraker)

    sold = client.get("/printers/cards", params={"q": "sold"}, headers=HTMX).text
    mini = client.get("/printers/cards", params={"q": "mini"}, headers=HTMX).text
    retired = client.get("/printers/cards", params={"q": "state:retired"}, headers=HTMX).text

    assert "No printer in use matches." in sold and 'id="retired-printers" open>' in sold
    assert "retired-printers" not in mini
    assert _names(retired) == [] and "Sold" in retired


@pytest.mark.parametrize(
    "sort,names",
    [
        ("", ["Big One", "Half", "Mini", "Plain", "Voron 2", "Voron 10"]),
        ("-name", ["Voron 10", "Voron 2", "Plain", "Mini", "Half", "Big One"]),
        ("state", ["Voron 2", "Voron 10", "Big One", "Mini", "Half", "Plain"]),
        # A blank is last either way.
        ("done", ["Voron 10", "Voron 2", "Big One", "Half", "Mini", "Plain"]),
        ("-done", ["Voron 2", "Voron 10", "Big One", "Half", "Mini", "Plain"]),
        ("left", ["Voron 2", "Voron 10", "Big One", "Half", "Mini", "Plain"]),
        ("file", ["Voron 2", "Voron 10", "Big One", "Half", "Mini", "Plain"]),
        ("place", ["Voron 2", "Voron 10", "Big One", "Half", "Mini", "Plain"]),
        ("-size", ["Big One", "Voron 2", "Voron 10", "Half", "Mini", "Plain"]),
        ("purpose", ["Voron 2", "Voron 10", "Big One", "Half", "Mini", "Plain"]),
        ("colour", ["Big One", "Half", "Mini", "Plain", "Voron 2", "Voron 10"]),
    ],
)
def test_the_lists_headings_sort_it(client, conn, fake_moonraker, sort, names):
    _login_admin(client)
    _shop(conn, fake_moonraker)

    html = client.get("/printers/cards", params={"sort": sort, "view": "list", "group": "nothing"}, headers=HTMX).text

    assert _names(html) == names
    headings = re.findall(r'<a href="([^"]+)"\s+title="([^"]+)">([^<]+)</a>', html)
    assert [words.split()[0] for _, _, words in headings] == [
        "Printer", "State", "Done", "Remaining", "File", "Location", "Purpose", "Model", "Technology", "Size"
    ]
    if sort == "-size":
        assert ("/printers?sort=size", "Reverse this order", "Size ↓") in headings
        assert ("/printers?sort=left", "Sort by remaining", "Remaining") in headings


def test_the_list_leaves_out_what_the_heading_says_and_what_no_printer_has(client, conn):
    _login_admin(client)
    _printer(conn, "A", area="Hall A")
    _printer(conn, "B", area="Hall B")

    by_place = client.get("/printers/cards", params={"view": "list"}, headers=HTMX).text
    by_state = client.get("/printers/cards", params={"view": "list", "group": "state"}, headers=HTMX).text
    _printer(conn, "C", volume_x_mm=220)
    by_size = client.get("/printers/cards", params={"view": "list", "group": "size"}, headers=HTMX).text

    def columns(html):
        return re.findall(r'title="Sort by ([^"]+)"', html)

    assert columns(by_place) == ["state", "done", "remaining", "file", "technology"]
    # A heading says "Needs attention" and "200 to 299 mm"; the rows, what
    # is wrong and the size itself.
    assert columns(by_state) == ["state", "done", "remaining", "file", "location", "technology"]
    assert columns(by_size) == ["state", "done", "remaining", "file", "location", "technology", "size"]


def test_how_the_page_is_drawn_is_each_accounts_own(client, conn, fake_moonraker):
    """Cards, by location, with the time left, until the account says
    otherwise, and then wherever it signs in."""
    _login_admin(client)
    _shop(conn, fake_moonraker)
    client.get("/printers/cards")  # the printers have answered
    assert 'data-drawn="cards place left"' in client.get("/printers").text

    for choice in ({"view": "list"}, {"group": "brand"}, {"time": "eta"}):
        answer = client.get("/printers", params={"q": "voron", "sort": "size"} | choice, follow_redirects=False)
        assert (answer.status_code, answer.headers["location"]) == (303, "/printers?q=voron&sort=size"), choice
    for nonsense in ({"view": "tiles"}, {"group": "colour"}, {"time": "never"}):
        assert client.get("/printers", params=nonsense, follow_redirects=False).headers["location"] == "/printers"

    page = client.get("/printers").text
    assert 'data-drawn="list brand eta"' in page and '<table class="printer-list">' in page
    assert re.search(r'<td class="num-cell"><time datetime="[^"]+" data-eta>\d\d:\d\d UTC</time></td>', page)
    assert ">ETA</a>" in page and ">Remaining</a>" in page  # the heading, and the switch's other side
    # The poll asks for the page as this tab drew it, whatever another tab
    # chose since, and keeps nothing.
    poll = "/printers/cards?view=cards&group=place&time=left"
    assert 'data-drawn="cards place left"' in client.get(poll, headers=HTMX).text
    assert 'data-drawn="list brand eta"' in client.get("/printers").text
    _login_viewer(client, conn)
    assert 'data-drawn="cards place left"' in client.get("/printers").text


def test_only_an_admin_ticks_printers(client, conn):
    _login_admin(client)
    _printer(conn, "V-Core")
    admins = client.get("/printers/cards", params={"view": "list"}, headers=HTMX).text
    _login_viewer(client, conn)
    viewers = client.get("/printers/cards", params={"view": "list"}, headers=HTMX).text

    assert 'name="printer" value="1" form="printers-ticked"' in admins and "Change…" in admins
    assert "checkbox" not in viewers and "Change…" not in viewers and "Retire…" not in viewers


# --- a printer's (i) and its own page -----------------------------------


def test_the_i_shows_everything_and_the_last_five_prints(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    _printing(fake, "Jobs/gilet.gcode")
    printer_id = _printer(
        conn, "V-Core", fake.url, area="Workshop", brand="RatRig", model="V-Core 3", purpose="Large parts",
        volume_x_mm=500, volume_y_mm=500.5,
    )
    _runs(conn, printer_id, *(f"Vases/rose{n}.gcode" for n in range(1, 8)))

    about = " ".join(client.get(f"/printers/{printer_id}/about", headers=HTMX).text.split())

    facts = dict(re.findall(r"<dt>([^<]+)</dt><dd>([^<]+)</dd>", about))
    assert facts == {
        "Model": "RatRig V-Core 3",
        "Technology": "FDM",
        "Size": "500 × 500.5 × ? mm",
        "Location": "Workshop, rack 1",
        "Purpose": "Large parts",
    }
    assert re.findall(r'title="(rose\d)\.gcode"', about) == ["rose7", "rose6", "rose5", "rose4", "rose3"]
    assert "gilet.gcode" in about and "62%" in about and "remaining · ETA" in about
    # A card has no room for the file, and no page carries every (i).
    assert "gilet.gcode" not in _cards(client)
    back = client.get(f"/printers/{printer_id}/about", follow_redirects=False)
    assert back.headers["location"] == f"/printers/{printer_id}"


def test_only_an_admin_is_told_the_address_is_missing(client, conn):
    _login_admin(client)
    printer_id = _printer(conn, "Bambu Lab X2D", area="Workshop")
    paths = (f"/printers/{printer_id}", f"/printers/{printer_id}/about", f"/printers/{printer_id}/status")
    admins = [client.get(path, headers=HTMX).text for path in paths]
    _login_viewer(client, conn)
    viewers = [client.get(path, headers=HTMX).text for path in paths]

    assert all("No Moonraker address." in page for page in admins)
    for page in viewers:
        assert "Moonraker" not in page and "No live status." in page
    assert "<dd>Workshop, rack 1</dd>" in viewers[0]


def test_a_printers_page_has_all_its_prints_in_chunks(client, conn, config, monkeypatch):
    monkeypatch.setattr(routes_printers, "PRINTS_PAGE_SIZE", 3)
    _login_admin(client)
    printer_id = _printer(conn, "V-Core")
    job_id = library_db.upsert_print_job(
        conn,
        path=str(config.print_archive_roots[0] / "Household" / "Jobs" / "rose.gcode"),
        size_bytes=1,
        modified_at="2026-09-07T00:00:00+00:00",
        metadata=PrintJobMetadata(print_seconds=1),
    )
    _runs(conn, printer_id, *(f"Jobs/{n}.gcode" for n in range(1, 6)), "Jobs/rose.gcode")
    with conn:
        conn.execute("UPDATE print_runs SET print_job_id = ? WHERE moonraker_job_id = '000006'", (job_id,))
        conn.execute("UPDATE print_runs SET status = 'cancelled' WHERE moonraker_job_id IN ('000001', '000002')")

    page = client.get(f"/printers/{printer_id}").text
    files = r"(\w+)\.gcode"
    rows = page[page.index("<tbody>") :]

    assert "6 recorded prints: 4 completed · 2 canceled" in " ".join(page.split())
    assert list(dict.fromkeys(re.findall(files, rows))) == ["rose", "5", "4"]
    assert f'<a href="/prints/{job_id}">rose.gcode</a>' in rows and ">Household/Jobs</td>" in rows
    assert "(not in the print archive)" in rows
    assert f'hx-get="/printers/{printer_id}?page=2&amp;chunk=1"' in rows
    more = client.get(f"/printers/{printer_id}?page=2&chunk=1", headers=HTMX).text
    assert re.findall(files, more) == ["3", "2", "1"] and "<html" not in more and "hx-get" not in more
    cancelled = client.get(f"/printers/{printer_id}?outcome=cancelled").text
    assert re.findall(files, cancelled[cancelled.index("<tbody>") :]) == ["2", "1"]
    unknown = client.get(f"/printers/{printer_id}?outcome=nothing").text
    assert "6 recorded prints" in unknown and "5.gcode" in unknown


def test_a_printer_that_is_not_there_is_404(client, conn):
    _login_admin(client)

    for path in ("", "/status", "/about", "/retire", "/delete"):
        assert client.get(f"/printers/99{path}", headers=HTMX).status_code == 404, path


def test_viewers_can_see_the_page(client, conn):
    _login_viewer(client, conn)

    assert client.get("/printers").status_code == 200


# --- a live panel -------------------------------------------------------


def test_a_printing_printer_shows_its_file_its_pack_and_how_far_along(client, conn, config, fake_moonraker):
    """The panel's reason for existing: Mainsail and Home Assistant can say
    what file is printing, but not which pack in the library it is."""
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)
    pack_id = _pack(conn, config, "Vase Pack")
    job_id = _archive_job(conn, "Jobs/gilet.gcode", "gilet.stl", seconds=3269)
    (obj,) = library_db.list_print_job_objects(conn, job_id)
    library_db.set_print_job_object_link(conn, obj["id"], model_id=None, pack_id=pack_id, link_state="unique")
    _printing(fake, "Jobs/gilet.gcode")

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "<strong>Printing</strong>" in panel
    assert f'<a href="/prints/{job_id}">gilet.gcode</a>' in panel
    assert f'<a href="/packs/{pack_id}">Vase Pack</a>' in panel
    assert "62%" in panel and "layer 40 of 207" in panel and "30m 30s so far" in panel
    assert "remaining · ETA <time" in panel
    assert "nozzle 215 / 215 °C</span>" in panel and "bed 60 / 60 °C" in panel


def test_a_file_the_archive_does_not_hold_is_named_but_not_linked(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)
    _printing(fake, "TEST PRINTS/Benchy.gcode")

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "Benchy.gcode" in panel and "(not in the print archive)" in panel
    assert "/prints/" not in panel


def test_a_viewer_is_never_shown_a_hidden_pack_on_the_bed(client, conn, config, fake_moonraker):
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)
    pack_id = _pack(conn, config, "Secret Pack")
    job_id = _archive_job(conn, "Jobs/x.gcode", "x.stl")
    (obj,) = library_db.list_print_job_objects(conn, job_id)
    library_db.set_print_job_object_link(conn, obj["id"], model_id=None, pack_id=pack_id, link_state="unique")
    library_db.set_pack_hidden(conn, [pack_id], hidden=True)
    _printing(fake, "Jobs/x.gcode")
    _login_viewer(client, conn)

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "Secret Pack" not in panel and f"/packs/{pack_id}" not in panel
    assert f'href="/prints/{job_id}"' in panel


def test_with_klipper_not_ready_the_print_is_not_described(client, conn, fake_moonraker):
    """print_stats says `standby` then, which reads like a healthy idle
    printer - the one lie the panel has to refuse."""
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)
    fake.klippy_state = "shutdown"

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "<strong>Klipper shut down</strong>" in panel
    assert "Ready" not in panel


def test_an_answering_printer_is_asked_again_in_five_seconds(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert _next_poll(panel) == "5s"
    assert "<strong>Ready</strong>" in panel


def test_a_printer_that_is_off_is_asked_again_in_a_minute_not_five_seconds(client, conn):
    """Otherwise a switched-off printer costs a 3 s timeout every five
    seconds for as long as the page is open."""
    _login_admin(client)
    printer_id = _printer(conn, "V-Minion", "http://127.0.0.1:9")

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "<strong>Off</strong>" in panel
    assert _next_poll(panel) == "60s"


def test_a_printer_that_answers_wrongly_backs_off_too(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    fake.override["/server/info"] = (401, b"{}")
    printer_id = _printer(conn, "V-Core", fake.url)

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "<strong>Needs an API key</strong>" in panel and "HTTP 401" in panel
    assert _next_poll(panel) == "60s"


def test_a_printer_that_is_not_monitored_is_not_asked_and_stops_polling(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "Garage", fake.url, monitoring=False)

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "Live status is off." in panel
    assert "hx-get" not in panel
    assert fake.requests == []


def test_nothing_a_poll_reads_is_stored(client, conn, fake_moonraker):
    """Not even last_seen_at: that is the history's, and a poll writing it
    would be a database write per printer every five seconds."""
    _login_admin(client)
    client.app.state.printer_glance = PrinterGlance()  # with no history to read
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)

    client.get(f"/printers/{printer_id}/status", headers=HTMX)

    assert library_db.get_printer(conn, printer_id)["last_seen_at"] is None
    assert library_db.count_print_runs(conn) == 0


def test_a_retired_printer_is_not_asked(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "Sold", fake.url, status=library_db.RETIRED)

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text
    client.get("/printers")
    _cards(client)

    assert "Retired. It is not contacted." in panel and "hx-get" not in panel
    assert fake.requests == []


def test_without_javascript_a_panel_is_a_page_of_its_own(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)

    page = client.get(f"/printers/{printer_id}/status").text

    assert '<h2><a href="/printers">Printers</a> / <a href="/printers/1">V-Core</a></h2>' in page
    assert "<strong>Ready</strong>" in page
    assert 'href="/printers/1/status">Ask again</a>' in page


def test_the_page_only_ever_asks_allow_listed_questions(client, conn, fake_moonraker):
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)
    _printing(fake, "Jobs/x.gcode")

    client.get(f"/printers/{printer_id}/status", headers=HTMX)
    _histories_read(client)

    # The third for the time left: the slicer's own estimate of the file.
    # The last two read the print history, beside the others.
    assert sorted(fake.paths_requested) == [
        ("GET", "/printer/objects/query"),
        ("GET", "/server/files/metadata"),
        ("GET", "/server/history/list"),
        ("GET", "/server/info"),
        ("GET", "/server/info"),
    ]


def test_the_page_needs_a_login(client):
    assert client.get("/printers", follow_redirects=False).status_code == 303


# --- its prints, read by themselves --------------


def _looks_at(client, printer_id, page: str):
    """The panel's next poll, as its page `page` has it."""
    asked = re.search(rf'hx-get="(/printers/{printer_id}/status\?prints=\w+)"', page)
    return client.get(asked.group(1), headers=HTMX)


def test_a_printers_prints_appear_on_its_page_by_themselves(client, conn, fake_moonraker):
    """Its history is read when the printer is seen, and the page it is
    open on draws the prints once there are others."""
    _login_admin(client)
    _archive_job(conn, "Jobs/gilet.gcode")
    fake = fake_moonraker()
    fake.jobs = [
        {"job_id": "000001", "filename": "Jobs/gilet.gcode", "status": "completed", "start_time": 1.78e9},
        {"job_id": "000002", "filename": "cube.gcode", "status": "cancelled", "start_time": 1.781e9},
    ]
    printer_id = _printer(conn, "V-Core", fake.url)
    page = client.get(f"/printers/{printer_id}").text
    assert "No recorded prints." in page and fake.requests == []

    _looks_at(client, printer_id, page)
    _histories_read(client)
    answer = _looks_at(client, printer_id, page)
    prints = client.get(f"/printers/{printer_id}/prints", headers=HTMX).text

    assert answer.headers["HX-Trigger"] == "printer-prints"
    assert "2 recorded prints: 1 canceled · 1 completed" in prints and "<html" not in prints
    assert re.search(r'<a href="/prints/\d+">gilet.gcode</a>', prints) and "(not in the print archive)" in prints
    # The panel now names the prints the page has, so it is told once.
    assert "HX-Trigger" not in _looks_at(client, printer_id, answer.text).headers
    assert client.get(f"/printers/{printer_id}/prints", follow_redirects=False).status_code == 303


def test_prints_drawn_again_keep_the_outcome_and_as_many_as_were_shown(client, conn, monkeypatch):
    monkeypatch.setattr(routes_printers, "PRINTS_PAGE_SIZE", 3)
    _login_admin(client)
    printer_id = _printer(conn, "V-Core")
    _runs(conn, printer_id, *(f"{n}.gcode" for n in range(8)))

    def drawn(**params):
        html = client.get(f"/printers/{printer_id}/prints", params=params, headers=HTMX).text
        more = re.search(r'hx-get="([^"]+)"', html)
        return len(re.findall(r'<td class="date-cell">', html)), more and more.group(1).replace("&amp;", "&")

    assert drawn() == drawn(shown=-5) == drawn(shown=3) == (3, f"/printers/{printer_id}?page=2&chunk=1")
    assert drawn(shown=4) == (6, f"/printers/{printer_id}?page=3&chunk=1")
    assert drawn(shown=10**30) == (8, None)
    assert drawn(shown=3, outcome="completed") == (
        3, f"/printers/{printer_id}?outcome=completed&page=2&chunk=1"
    )


def test_an_admin_is_told_why_a_history_cannot_be_read(client, conn, fake_moonraker):
    """On the printer's page, and to admins."""
    _login_admin(client)
    fake = fake_moonraker()
    fake.components = ["file_manager"]
    printer_id = _printer(conn, "V-Core", fake.url)
    page = client.get(f"/printers/{printer_id}").text
    _looks_at(client, printer_id, page)
    _histories_read(client)

    assert _looks_at(client, printer_id, page).headers["HX-Trigger"] == "printer-prints"
    assert (
        '<p class="error">Its print history could not be read: its Moonraker does not have the history '
        "component enabled. Asked again every ten minutes.</p>"
    ) in client.get(f"/printers/{printer_id}").text
    library_db.set_printer_monitoring(conn, printer_id, False)
    off = '<p class="meta">Live status is off, so its new prints are not read.</p>'
    assert off in client.get(f"/printers/{printer_id}").text
    _login_viewer(client, conn)
    for on in (True, False):
        library_db.set_printer_monitoring(conn, printer_id, on)
        viewers = client.get(f"/printers/{printer_id}").text
        assert "could not be read" not in viewers and "new prints" not in viewers


# --- one reading, shared ----------------------


@pytest.fixture
def glance_clock(client):
    """The shared readings' clock, moved by hand: `glance_clock[0] += 6`."""
    now = [1000.0]
    client.app.state.printer_glance = PrinterGlance(clock=lambda: now[0])
    return now


def test_two_tabs_inside_five_seconds_ask_the_printer_once(client, conn, fake_moonraker, glance_clock):
    """The page polled Moonraker directly, so N open tabs were N polls
    of a Pi Zero that is also running the print - beside a second
    implementation, for the helpers, that had shared readings all along."""
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)

    first = client.get(f"/printers/{printer_id}/status", headers=HTMX).text
    second = client.get(f"/printers/{printer_id}/status", headers=HTMX).text

    assert "<strong>Ready</strong>" in first
    assert "<strong>Ready</strong>" in second
    assert fake.paths_requested == [("GET", "/server/info"), ("GET", "/printer/objects/query")]

    # Past the sharing window, it is asked again - a panel is live, not
    # a snapshot.
    glance_clock[0] += 6
    client.get(f"/printers/{printer_id}/status", headers=HTMX)
    assert fake.paths_requested.count(("GET", "/server/info")) == 2


def test_a_printer_that_is_off_is_not_asked_again_for_a_minute(client, conn, glance_clock):
    """The back-off used to live only in the rendered `hx-trigger`, so a
    second tab - or a helper - paid the 3 s timeout again immediately.
    Now the reading itself is backed off."""
    _login_admin(client)
    printer_id = _printer(conn, "V-Minion", "http://127.0.0.1:9")
    glance = client.app.state.printer_glance

    panel = client.get(f"/printers/{printer_id}/status", headers=HTMX).text
    assert "<strong>Off</strong>" in panel
    assert _next_poll(panel) == "60s"

    asked = []
    original = printer_glance_module._read
    printer_glance_module._read = lambda printer: asked.append(printer) or original(printer)
    try:
        client.get(f"/printers/{printer_id}/status", headers=HTMX)
        assert asked == [], "a printer that is off was asked again inside the back-off"
        glance_clock[0] += 61
        client.get(f"/printers/{printer_id}/status", headers=HTMX)
        assert len(asked) == 1, "and is asked again once the back-off is over"
    finally:
        printer_glance_module._read = original
    assert glance is client.app.state.printer_glance


def test_the_page_and_the_tray_menu_share_one_reading(client, conn, fake_moonraker, glance_clock):
    """The point of the item: two consumers, one poll. The tray menu's
    line is the same reading the panel was drawn from."""
    _login_admin(client)
    fake = fake_moonraker()
    printer_id = _printer(conn, "V-Core", fake.url)

    client.get(f"/printers/{printer_id}/status", headers=HTMX)
    lines = client.app.state.printer_glance.summaries(library_db.list_printers(conn))

    assert [line["summary"] for line in lines] == ["Idle · nozzle 26 °C · bed 26 °C"]
    assert fake.paths_requested == [("GET", "/server/info"), ("GET", "/printer/objects/query")]
