"""What an admin does to a printer, on the Printers page and the
printer's own (webui/routes_admin_printers.py; architecture.md, "The
Printers page")."""

import logging
import re
import threading
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from omnichest3d.execution.pack_scan import scan_pack
from pathlib import Path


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


def _login_as_admin(client, display_name="owner", password="testpass123"):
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


def _login_as_viewer(client, config, display_name="viewer", password="testpass123"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, display_name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    csrf = _extract_csrf(r.text)
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


HTMX = {"HX-Request": "true"}


def _a_printer(config, name="V-Core", printer_type="fdm", *, runs=0, moonraker=None, **details):
    conn = library_db.connect(config.config_path)
    printer_id = library_db.add_printer(conn, name, printer_type, **details)
    if moonraker:
        library_db.set_printer_moonraker(conn, printer_id, **moonraker)
    library_db.write_print_runs(
        conn,
        printer_id,
        [
            library_db.PrintRun(
                moonraker_job_id=f"{n:06X}",
                started_at=f"2024-02-{n:02d}T07:44:00+00:00",
                remote_path="Maria/vase.gcode",
                status="cancelled",
                ended_at=None,
                print_seconds=42.0,
                filament_mm=None,
                metadata_json=None,
            )
            for n in range(1, runs + 1)
        ],
    )
    conn.close()
    return printer_id


def _get(config, printer_id):
    conn = library_db.connect(config.config_path)
    try:
        return library_db.get_printer(conn, printer_id)
    finally:
        conn.close()


def _post(client, path, *, htmx=True, **data):
    csrf = _extract_csrf(client.get("/packs").text)
    return client.post(
        path, data={**data, "csrf_token": csrf}, headers=HTMX if htmx else {}, follow_redirects=False
    )


def _save(client, printer_id, field, *, htmx=True, **data):
    return _post(client, f"/printers/{printer_id}/{field}", htmx=htmx, **data)


@contextmanager
def _history_being_read(client, monkeypatch, *printer_ids):
    """Their histories being read for longer than a change waits."""
    from omnichest3d.webui import printer_history

    monkeypatch.setattr(printer_history, "WAIT_FOR_A_READING", 0.01)
    with client.app.state.printer_histories.held(printer_ids) as held:
        assert held
        yield


# --- Add printer… ------------------------------------------------------


def test_the_pop_up_asks_for_everything_and_needs_a_name_and_a_rack(client, config):
    """The Moonraker address too, and the rack starts as 1."""
    _login_as_admin(client)
    _a_printer(config, "Voron 1", area="Hall A", rack="2", brand="Voron", purpose="Production")

    popup = client.get("/printers/add", headers=HTMX).text

    assert "<html" not in popup and "data-modal-form" in popup
    boxes = re.findall(r'<(?:input|select)[^>]* name="(\w+)"', popup)
    assert boxes == [
        "csrf_token", "name", "printer_type", "area", "rack", "brand", "model", "purpose",
        "volume_x_mm", "volume_y_mm", "volume_z_mm", "moonraker_url", "moonraker_key",
    ]
    assert re.findall(r'name="(\w+)"[^>]* required', popup) == ["name", "rack"]
    assert 'name="rack" value="1"' in popup
    assert re.findall(r'<option value="(\w+)"[^>]*>(?:FDM|Resin)</option>', popup) == ["fdm", "resin"]
    # What the other printers already say is suggested.
    assert '<datalist id="printer-areas"><option value="Hall A"></option></datalist>' in popup
    assert "<h2>Add a printer</h2>" in client.get("/printers/add").text


def test_a_printer_is_added_with_everything_about_it(client, config):
    _login_as_admin(client)

    resp = _post(
        client, "/printers/add", name="  Voron   2.4 ", printer_type="fdm", area=" Hall  A ", rack="3",
        brand="Voron", model="2.4", purpose="Large parts", volume_x_mm="350", volume_y_mm="350.5", volume_z_mm="",
        moonraker_url="voron.home", moonraker_key="s3cret",
    )

    assert (resp.status_code, resp.headers["location"]) == (303, "/printers")
    printer = _get(config, 1)
    assert [printer[key] for key in ("name", "printer_type", "area", "rack", "brand", "model", "purpose")] == [
        "Voron 2.4", "fdm", "Hall A", "3", "Voron", "2.4", "Large parts",
    ]
    assert [printer[f"volume_{axis}_mm"] for axis in "xyz"] == [350.0, 350.5, None]
    assert (printer["moonraker_url"], printer["moonraker_key"]) == ("http://voron.home", "s3cret")
    assert printer["status"] == library_db.IN_USE
    page = client.get("/printers").text
    assert '<a href="/printers/1">Voron 2.4</a> is added.' in page and "s3cret" not in page


def test_a_name_is_enough(client, config):
    _login_as_admin(client)

    _post(client, "/printers/add", name="V-Core", printer_type="resin", rack="1")

    printer = _get(config, 1)
    assert (printer["rack"], printer["printer_type"]) == ("1", "resin")
    for key in ("area", "brand", "model", "purpose", "volume_x_mm", "moonraker_url", "moonraker_key"):
        assert printer[key] is None, key


def test_what_is_wrong_is_said_at_once_and_what_was_typed_stays(client, config):
    """But for the key, which is never written into a page."""
    _login_as_admin(client)
    _a_printer(config, "Bambu A1")
    typed = {
        "name": "", "printer_type": "plasma", "rack": " ", "brand": "Bambu Lab", "volume_x_mm": "nan",
        "moonraker_url": "ftp://x", "moonraker_key": "s3cret",
    }

    popup = _post(client, "/printers/add", **typed)
    taken = _post(client, "/printers/add", name="Bambu A1", printer_type="fdm", rack="1", volume_z_mm="-1")
    again = _post(client, "/printers/add", name="Bambu A1", printer_type="fdm", rack="1")
    page = _post(client, "/printers/add", htmx=False, **typed)

    # 200, or the pop-up's script would not draw it.
    assert popup.status_code == 200 and page.status_code == 400
    for said in (popup.text, page.text):
        for wrong in (
            "A printer needs a name.", "That is not one of the technologies.", "A printer is always in a rack.",
            "That is not a number.", "http:// or https://",
        ):
            assert wrong in said, wrong
        assert 'value="Bambu Lab"' in said and 'value="ftp://x"' in said
        assert "s3cret" not in said and "type the key again" in said
    assert "A size cannot be negative." in taken.text and "type the key again" not in taken.text
    assert "There is already a printer called Bambu A1." in again.text and 'value="Bambu A1"' in again.text
    assert _get(config, 2) is None


# --- Edit… -------------------------------------------------------------


def test_edit_has_a_box_for_everything_and_the_facts_give_way(client, config):
    """The boxes say what the facts say, and a saved box redraws only
    itself, so the facts beside them would go stale."""
    _login_as_admin(client)
    printer_id = _a_printer(config, area="Workshop", brand="RatRig")

    page = client.get(f"/printers/{printer_id}").text
    edit = client.get(f"/printers/{printer_id}?edit=1").text

    assert 'class="printer-facts"' in page and 'class="printer-field"' not in page
    assert 'class="printer-facts"' not in edit
    assert re.findall(r'class="printer-field" id="printer-([\w-]+)"', edit) == [
        "name", "type", "area", "rack", "brand", "model", "purpose", "volume-x", "volume-y", "volume-z",
        "moonraker-url", "moonraker-key", "monitoring",
    ]
    assert f'href="/printers/{printer_id}">Done</a>' in edit and "Retire…" not in edit


def test_every_box_of_edit_holds_what_is_kept(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(
        config, "V-Core", "resin", area="Workshop", rack="3", brand="RatRig", model="V-Core 3", purpose="Large parts",
        volume_x_mm=500, volume_y_mm=500.5, moonraker={"url": "http://127.0.0.1:9", "monitoring_enabled": False},
    )

    edit = client.get(f"/printers/{printer_id}?edit=1").text
    form = " ".join(edit[edit.index("<fieldset") : edit.index("</fieldset>")].split())

    boxes = re.findall(r'<input type="(?:text|number)"[^>]*? name="\w+"[^>]*? value="([^"]*)"', form)
    assert boxes == [
        "V-Core", "Workshop", "3", "RatRig", "V-Core 3", "Large parts", "500", "500.5", "", "http://127.0.0.1:9",
    ]
    assert re.findall(r'<option value="(\w+)" selected>', form) == ["resin", "off"]
    assert 'class="error"' not in form


def test_every_field_saves_itself(client, config):
    """An edit touches only its own field, or two admin tabs clobber
    each other's."""
    _login_as_admin(client)
    printer_id = _a_printer(config, "Old", "resin")

    for field, data in (
        ("name", {"name": " New "}), ("type", {"printer_type": "fdm"}),
        ("volume-x", {"mm": "180"}), ("volume-y", {"mm": "181.5"}), ("volume-z", {"mm": "182"}),
        ("area", {"text": " Hall   A "}), ("rack", {"text": "2"}), ("brand", {"text": "RatRig"}),
        ("model", {"text": "V-Minion"}), ("purpose", {"text": "Small parts"}), ("monitoring", {"monitoring": "off"}),
    ):
        resp = _save(client, printer_id, field, **data)
        assert resp.status_code == 200 and f'id="printer-{field}"' in resp.text, field
        assert resp.text.count('class="printer-field"') == 1 and 'class="error"' not in resp.text, field

    printer = _get(config, printer_id)
    assert (printer["volume_x_mm"], printer["volume_y_mm"], printer["volume_z_mm"]) == (180.0, 181.5, 182.0)
    assert [
        printer[key]
        for key in ("name", "printer_type", "area", "rack", "brand", "model", "purpose", "monitoring_enabled")
    ] == ["New", "fdm", "Hall A", "2", "RatRig", "V-Minion", "Small parts", 0]


def test_a_saved_field_leaves_every_other_field_alone(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, "Old", "resin", volume_x_mm=100.0, area="Shed", rack="4",
                            moonraker={"url": "http://printer.example", "api_key": "k"})
    before = dict(_get(config, printer_id))

    _save(client, printer_id, "name", name="Renamed")

    assert dict(_get(config, printer_id)) == before | {"name": "Renamed"}


def test_a_saved_name_goes_into_the_pages_title(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, "Old")
    _a_printer(config, "Taken")

    saved = _save(client, printer_id, "name", name="New").text
    refused = _save(client, printer_id, "name", name="Taken").text

    assert '<span id="printer-title" hx-swap-oob="true">New</span>' in saved
    # The typed name stays in the box, to be corrected rather than retyped.
    assert "There is already a printer called Taken." in refused and 'value="Taken"' in refused
    assert "printer-title" not in refused and _get(config, printer_id)["name"] == "New"


def test_what_a_field_cannot_be_is_refused(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, "Elegoo", "resin", volume_x_mm=100.0, rack="2")
    before = dict(_get(config, printer_id))

    for field, data, wrong in (
        ("name", {"name": "  "}, "A printer needs a name."),
        ("type", {"printer_type": "plasma"}, "That is not one of the technologies."),
        ("rack", {"text": " "}, "A printer is always in a rack."),
        ("volume-x", {"mm": "about 200"}, "That is not a number."),
        ("volume-x", {"mm": "inf"}, "That is not a number."),
        ("volume-x", {"mm": "-5"}, "A size cannot be negative."),
    ):
        resp = _save(client, printer_id, field, **data)
        assert resp.status_code == 200 and wrong in resp.text, (field, data)
    assert _save(client, printer_id, "monitoring", monitoring="maybe").status_code == 400
    assert dict(_get(config, printer_id)) == before

    assert _save(client, printer_id, "volume-x", mm="").status_code == 200
    assert _get(config, printer_id)["volume_x_mm"] is None


def test_without_javascript_a_save_redirects_and_a_refusal_shows_the_page(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config)

    saved = _save(client, printer_id, "moonraker-url", htmx=False, url="printer.home")
    refused = _save(client, printer_id, "moonraker-url", htmx=False, url="ftp://printer")

    assert (saved.status_code, saved.headers["location"]) == (303, f"/printers/{printer_id}?edit=1")
    assert refused.status_code == 400
    assert "http:// or https://" in refused.text and "Done</a>" in refused.text


def test_a_field_or_a_printer_that_is_not_there_is_404(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config)

    for field in ("status", "created_at", "volume-w", "moonraker_key"):
        assert _save(client, printer_id, field, text="x", mm="1").status_code == 404, field
    for field, data in (
        ("name", {"name": "Ghost"}), ("area", {"text": "x"}), ("volume-x", {"mm": "1"}), ("retire", {}),
        ("use-again", {}), ("delete", {}),
    ):
        assert _save(client, 999999, field, **data).status_code == 404, field


# --- the Moonraker fields ----------------------------------------------


def test_the_address_saves_itself_and_the_live_panel_asks_again(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, area="Workshop")

    resp = _save(client, printer_id, "moonraker-url", url="core_3_wired.home")
    refused = _save(client, printer_id, "moonraker-url", url="ftp://vcore3")

    assert resp.headers["HX-Trigger"] == "printer-changed"
    assert 'hx-trigger="printer-changed from:body"' in client.get(f"/printers/{printer_id}").text
    assert _get(config, printer_id)["moonraker_url"] == "http://core_3_wired.home"
    assert "http:// or https://" in refused.text and 'value="ftp://vcore3"' in refused.text
    assert "HX-Trigger" not in refused.headers
    assert "HX-Trigger" not in _save(client, printer_id, "brand", text="RatRig").headers


def test_an_address_that_answers_nothing_right_now_is_stored_anyway(client, config):
    """Inconvenient, not wrong - printers are off more than they are on.
    Saving does not try it; the page reports it."""
    _login_as_admin(client)
    printer_id = _a_printer(config)

    _save(client, printer_id, "moonraker-url", url="http://127.0.0.1:9")

    assert _get(config, printer_id)["moonraker_url"] == "http://127.0.0.1:9"


def test_the_api_key_is_never_written_into_a_page(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, moonraker={"url": "http://127.0.0.1:9"})

    cell = _save(client, printer_id, "moonraker-key", key="s3cret-key")
    pages = [client.get(f"/printers{path}").text for path in ("", f"/{printer_id}", f"/{printer_id}?edit=1")]

    assert _get(config, printer_id)["moonraker_key"] == "s3cret-key"
    assert all("s3cret-key" not in text for text in (cell.text, *pages))
    assert "a key is set" in pages[2] and ">Clear</button>" in pages[2]

    _save(client, printer_id, "moonraker-key", key="")

    assert _get(config, printer_id)["moonraker_key"] is None


def test_a_new_address_forgets_when_the_old_one_last_answered(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, moonraker={"url": "http://core_3_wired.home"})
    conn = library_db.connect(config.config_path)
    library_db.mark_printer_seen(conn, printer_id)
    conn.close()

    _save(client, printer_id, "moonraker-url", url="http://core_3_wired.home")
    assert _get(config, printer_id)["last_seen_at"] is not None

    _save(client, printer_id, "moonraker-url", url="http://192.0.2.74:7125")
    assert _get(config, printer_id)["last_seen_at"] is None


# --- Retire…, Use again, Delete… ---------------------------------------


def test_a_printer_is_retired_after_its_pop_up_and_used_again(client, config):
    _login_as_admin(client)
    printer_id = _a_printer(config, runs=2)

    popup = client.get(f"/printers/{printer_id}/retire", headers=HTMX).text
    assert "Its prints stay, until you delete them" in popup and "<html" not in popup
    assert _get(config, printer_id)["status"] == library_db.IN_USE
    resp = _post(client, f"/printers/{printer_id}/retire")

    assert (resp.status_code, resp.headers["location"]) == (303, f"/printers/{printer_id}")
    assert _get(config, printer_id)["status"] == library_db.RETIRED
    page = client.get(f"/printers/{printer_id}?edit=1").text
    assert "Use again…</a>" in page and "2 recorded prints" in page
    # Not edited while it is retired, and not deleted while it has prints.
    for word in ("Edit…", "Retire…", "Delete…", 'class="printer-field"'):
        assert word not in page, word

    again = client.get(f"/printers/{printer_id}/use-again", headers=HTMX).text
    assert "Use again</button>" in again and _get(config, printer_id)["status"] == library_db.RETIRED
    # No address, so no history to read again.
    assert "print history" not in again
    _post(client, f"/printers/{printer_id}/use-again")
    assert _get(config, printer_id)["status"] == library_db.IN_USE


def test_delete_says_which_models_it_takes_the_printer_off(client, config, tmp_path):
    """Nothing goes before the pop-up showed what goes with it."""
    _login_as_admin(client)
    printer_id = _a_printer(config, "Spare")
    conn = library_db.connect(config.config_path)
    dest = tmp_path / "stl_out" / "pack"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id="unit-1",
        display_name="pack",
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id)

    popup = " ".join(client.get(f"/printers/{printer_id}/delete", headers=HTMX).text.split())
    assert "One model is marked as printed on it. It stays marked, with no printer named:" in popup
    assert "<li>pack / model.stl</li>" in popup and _get(config, printer_id) is not None
    resp = _post(client, f"/printers/{printer_id}/delete")

    assert (resp.status_code, resp.headers["location"]) == (303, "/printers")
    model = library_db.get_model(conn, model_id)
    conn.close()
    assert (model["printer_id"], model["printed_status"]) == (None, "successful")
    assert _get(config, printer_id) is None
    assert "Spare is deleted." in client.get("/printers").text


def test_a_printer_with_prints_is_not_deleted_and_says_why(client, config):
    """Its page has no Delete…; a history read since the page was opened
    has the pop-up, or its press, say so."""
    _login_as_admin(client)
    printer_id = _a_printer(config, "V-MiniON", runs=1)

    answers = (
        client.get(f"/printers/{printer_id}/delete", headers=HTMX),
        _post(client, f"/printers/{printer_id}/delete"),
    )

    assert "Delete…" not in client.get(f"/printers/{printer_id}").text
    for answer in answers:
        assert answer.status_code == 200
        assert "V-MiniON has 1 recorded print, so it cannot be deleted. Once it is retired" in answer.text
        assert "<form" not in answer.text
    _post(client, f"/printers/{printer_id}/retire")
    said = client.get(f"/printers/{printer_id}/delete", headers=HTMX).text
    assert "cannot be deleted. Delete its prints first, or assign them to another printer." in said
    assert _get(config, printer_id) is not None


def test_only_a_printer_that_went_is_logged_as_deleted(client, config, caplog):
    """omnichest3d/deletions.py."""
    _login_as_admin(client)
    spare = _a_printer(config, "Spare")
    busy = _a_printer(config, "V-MiniON", runs=1)

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        _post(client, f"/printers/{spare}/delete")
        _post(client, f"/printers/{busy}/delete")

    assert [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"] == [
        f"owner deleted the printer “Spare” (printer {spare})"
    ]


# --- several at once ---------------------------------------------------


def _several(config):
    """Two in Hall A, one in Hall B, and a retired one."""
    ids = [
        _a_printer(config, "Voron 10", area="Hall A", brand="Voron", purpose="Parts"),
        _a_printer(config, "Voron 2", area="Hall A", brand="Voron"),
        _a_printer(config, "Mini", area="Hall B", rack="3"),
        _a_printer(config, "Sold", area="Hall A"),
    ]
    conn = library_db.connect(config.config_path)
    library_db.set_printer_status(conn, ids[3], library_db.RETIRED)
    conn.close()
    return ids


def test_changing_several_names_them_and_shows_what_they_say_now(client, config):
    """Some may be out of sight, so the pop-up names each; one retired
    or deleted since it was ticked is left out."""
    _login_as_admin(client)
    first, second, mini, sold = _several(config)

    popup = client.get(
        "/printers/change",
        params={"printer": [first, sold, 999], "also": f"{mini},{second},x,{'9' * 5000}", "back": "/printers?q=o"},
        headers=HTMX,
    ).text

    assert "<span hidden data-modal-title>Change 3 printers</span>" in popup
    assert re.findall(r"<li>([^<]+)</li>", popup) == ["Mini", "Voron 2", "Voron 10"]
    assert f'name="printers" value="{mini},{second},{first}"' in popup
    boxes = dict(re.findall(r'name="(\w+)" value="" placeholder="([^"]+)"', popup))
    assert boxes == {
        "area": "several", "rack": "several", "purpose": "several", "brand": "several", "model": "not given",
    }
    alike = client.get("/printers/change", params={"printer": [first, second]}, headers=HTMX).text
    assert 'placeholder="Hall A"' in alike and 'placeholder="Voron"' in alike and 'placeholder="1"' in alike
    assert "<h2>Change 1 printer</h2>" in client.get("/printers/change", params={"printer": first}).text


def test_several_are_changed_in_what_was_filled_in_and_nothing_else(client, config):
    _login_as_admin(client)
    first, second, mini, sold = _several(config)
    before = {n: dict(_get(config, n)) for n in (first, second, mini, sold)}

    resp = _post(
        client, "/printers/change", printers=f"{first},{second},{sold}", back="/printers?q=voron&sort=-size",
        area=" Hall  C ", purpose="Production", monitoring="off", rack="", brand="", model="",
    )

    assert (resp.status_code, resp.headers["location"]) == (303, "/printers?q=voron&sort=-size")
    changed = {"area": "Hall C", "purpose": "Production", "monitoring_enabled": 0}
    for n, also in ((first, changed), (second, changed), (mini, {}), (sold, {})):
        assert dict(_get(config, n)) == before[n] | also, n
    page = client.get(resp.headers["location"]).text
    # The page's script unticks them, now that they are done with.
    assert '<p class="job-busy" role="status" data-unticks>2 printers are changed.</p>' in page


def test_several_are_retired_after_their_pop_up(client, config):
    _login_as_admin(client)
    first, second, mini, _sold = _several(config)

    popup = client.get("/printers/retire", params={"printer": [first, second]}, headers=HTMX).text
    assert "Retire 2 printers</button>" in popup and "Their prints stay." in popup
    assert _get(config, first)["status"] == library_db.IN_USE
    resp = _post(client, "/printers/retire", printers=f"{first},{second}", back="https://elsewhere.example/")

    # Only the page itself is come back to.
    assert (resp.status_code, resp.headers["location"]) == (303, "/printers")
    assert [_get(config, n)["status"] for n in (first, second, mini)] == ["retired", "retired", "in_use"]
    assert "2 printers are retired." in client.get("/printers").text


def test_several_are_refused_with_nothing_ticked_nothing_filled_in_or_a_history_being_read(
    client, config, monkeypatch
):
    _login_as_admin(client)
    first, second, _mini, sold = _several(config)
    before = {n: dict(_get(config, n)) for n in (first, second)}
    both = f"{first},{second}"

    for path in ("/printers/change", "/printers/retire"):
        for answer in (client.get(path, headers=HTMX), _post(client, path, printers=str(sold), area="X")):
            assert answer.status_code == 200 and "No printer is selected." in answer.text, path
            assert "<form" not in answer.text
    empty = _post(client, "/printers/change", printers=both, area="  ", monitoring="")
    assert "Every box is empty, so nothing would change." in empty.text and "Voron 2" in empty.text
    with _history_being_read(client, monkeypatch, second):
        for path in ("/printers/change", "/printers/retire"):
            said = _post(client, path, printers=both, area="X").text
            assert "The print history of one of them is being read. Try again in a moment." in said, path
            # The form is there to press again, with what was typed.
            assert f'name="printers" value="{second},{first}"' in said or f'value="{first},{second}"' in said, path
            assert path == "/printers/retire" or 'name="area" value="X"' in said
    assert {n: dict(_get(config, n)) for n in (first, second)} == before


def test_while_its_history_is_read_a_printer_is_not_changed(client, config, monkeypatch):
    """What is being read is not changed under it."""
    _login_as_admin(client)
    printer_id = _a_printer(config, moonraker={"url": "http://127.0.0.1:9"})
    another, retired = _a_printer(config, "Mini"), _a_printer(config, "Sold")
    _post(client, f"/printers/{retired}/retire")
    before = dict(_get(config, printer_id))
    wait = "Its print history is being read. Try again in a moment."

    with _history_being_read(client, monkeypatch, printer_id):
        for field, data in (
            ("name", {"name": "New"}), ("area", {"text": "Shed"}), ("volume-x", {"mm": "1"}),
            ("moonraker-url", {"url": "x.home"}), ("moonraker-key", {"key": "k"}),
            ("monitoring", {"monitoring": "off"}), ("retire", {}), ("delete", {}),
        ):
            resp = _save(client, printer_id, field, **data)
            assert resp.status_code == 200 and wait in resp.text, field
            assert "<form" in resp.text, field  # to press again
        assert dict(_get(config, printer_id)) == before
        # Another printer is changed meanwhile, and a retired one, which is
        # not read, used again.
        _save(client, another, "area", text="Shed")
        _post(client, f"/printers/{retired}/use-again")
    assert (_get(config, another)["area"], _get(config, retired)["status"]) == ("Shed", library_db.IN_USE)


def test_a_change_made_while_the_history_is_read_waits_for_it(client, config):
    """Nobody started the reading, and it takes a second or two: the change
    is made once it is done, and nobody is told of it."""
    _login_as_admin(client)
    printer_id = _a_printer(config)
    reading, done = threading.Event(), threading.Event()

    def read():
        with client.app.state.printer_histories.held([printer_id]):
            reading.set()
            done.wait(0.3)
            seen.append(_get(config, printer_id)["area"])

    seen = []
    reader = threading.Thread(target=read)
    reader.start()
    reading.wait(5)
    resp = _save(client, printer_id, "area", text="Shed")
    reader.join()

    assert seen == [None] and "error" not in resp.text
    assert _get(config, printer_id)["area"] == "Shed"


def test_all_of_it_is_an_admins_alone(client, config):
    printer_id = _a_printer(config)
    _login_as_admin(client)
    _login_as_viewer(client, config)
    before = dict(_get(config, printer_id))

    for path in (
        "/printers/add", "/printers/change", "/printers/retire",
        f"/printers/{printer_id}/retire", f"/printers/{printer_id}/delete", f"/printers/{printer_id}/use-again",
        f"/printers/{printer_id}/prints/delete", f"/printers/{printer_id}/prints/assign",
    ):
        assert client.get(path).status_code == 403, path
    for path in ("add", "change", "retire", *(f"{printer_id}/{field}" for field in (
        "name", "type", "area", "volume-x", "moonraker-url", "moonraker-key", "monitoring", "retire", "use-again",
        "delete", "prints/delete", "prints/assign",
    ))):
        resp = _post(client, f"/printers/{path}", name="X", text="X", key="X", printers="1", area="X")
        assert resp.status_code == 403, path
    assert dict(_get(config, printer_id)) == before


def test_a_printer_used_again_has_its_history_read_again(client, config, monkeypatch):
    """It may have printed since, or lost its prints here."""
    _login_as_admin(client)
    printer_id = _a_printer(config)
    histories, told = client.app.state.printer_histories, []
    monkeypatch.setattr(histories, "again", told.append)

    _post(client, f"/printers/{printer_id}/retire")
    assert told == []
    _post(client, f"/printers/{printer_id}/use-again")

    assert told == [printer_id]


def test_the_import_button_s_routes_are_gone(client, config):
    """A history reads itself."""
    _login_as_admin(client)

    assert "Import print history" not in client.get("/printers").text
    assert _post(client, "/printers/import").status_code in (404, 405)
    assert client.get("/printers/import/status").status_code == 404


# --- a retired printer's prints -------------------


def _sold(config, name="V-Core", *, runs=4, **details):
    """A retired printer with prints: the second cancelled, the rest
    completed."""
    printer_id = _a_printer(config, name, runs=runs, **details)
    conn = library_db.connect(config.config_path)
    library_db.set_printer_status(conn, printer_id, library_db.RETIRED)
    conn.execute("UPDATE print_runs SET status = 'completed' WHERE moonraker_job_id <> '000002'")
    conn.commit()
    conn.close()
    return printer_id


def _run_ids(config, printer_id) -> list[int]:
    """Newest first, as the page lists them."""
    conn = library_db.connect(config.config_path)
    ids = [run["id"] for run in library_db.list_printer_runs(conn, library_db.PickedRuns(printer_id), 1000)]
    conn.close()
    return ids


def _said(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", "", html).split())


def test_only_a_retired_printers_prints_have_ticks_and_only_for_an_admin(client, config):
    _login_as_admin(client)
    sold, busy = _sold(config), _a_printer(config, "Busy", runs=1)
    page, other = client.get(f"/printers/{sold}").text, client.get(f"/printers/{busy}").text
    chosen = client.get(f"/printers/{sold}?outcome=cancelled").text

    ticks = re.findall(r'name="run" value="(\d+)" form="prints-ticked"', page)
    assert ticks == [str(n) for n in _run_ids(config, sold)]
    assert "Assign all 4 prints to another printer…</button>" in page and "Delete all 4 prints…</button>" in page
    assert "Delete 1 “canceled” print…</button>" in chosen
    assert 'name="run"' not in other
    assert "To delete these prints, or assign them to another printer, retire Busy first." in other
    _login_as_viewer(client, config)
    for printer_id in (sold, busy):
        viewers = client.get(f"/printers/{printer_id}").text
        assert 'name="run"' not in viewers and "retire Busy" not in viewers and "another printer" not in viewers


def test_the_ticked_prints_are_shown_and_then_deleted(client, config, caplog):
    """The records alone, after the pop-up said which."""
    _login_as_admin(client)
    sold = _sold(config)
    first, _, _, last = _run_ids(config, sold)

    popup = client.get(f"/printers/{sold}/prints/delete", params={"run": [first, last]}, headers=HTMX).text
    assert "<html" not in popup and "Delete 2 prints of V-Core?" in popup
    assert re.findall(r'<time datetime="2024-02-(\d\d)T', popup) == ["04", "01"]
    assert "The print files stay in their folders" in popup and "This cannot be undone." in popup
    assert len(_run_ids(config, sold)) == 4
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        resp = _post(client, f"/printers/{sold}/prints/delete", runs=f"{first},{last}", shown="2")

    assert (resp.status_code, resp.headers["location"]) == (303, f"/printers/{sold}")
    left = _run_ids(config, sold)
    assert len(left) == 2 and not {first, last} & set(left)
    assert [r.getMessage() for r in caplog.records if r.name == "omnichest3d.deletions"] == [
        f"owner deleted the records of 2 prints of the printer “V-Core” (printer {sold})"
    ]
    page = client.get(f"/printers/{sold}").text
    assert "2 prints are deleted." in page and "Delete…</a>" not in page


def test_with_none_ticked_it_is_all_that_is_listed_and_then_the_printer_can_go(client, config):
    """Its outcome narrows what the buttons are about; with no prints left
    the printer itself has its Delete…."""
    _login_as_admin(client)
    sold = _sold(config)

    popup = client.get(f"/printers/{sold}/prints/delete?outcome=cancelled", headers=HTMX).text
    assert "Delete 1 “canceled” print of V-Core?" in popup
    resp = _post(client, f"/printers/{sold}/prints/delete", runs="", outcome="cancelled", shown="1")
    assert resp.headers["location"] == f"/printers/{sold}?outcome=cancelled" and len(_run_ids(config, sold)) == 3
    assert "1 print is deleted." in client.get(resp.headers["location"]).text
    _post(client, f"/printers/{sold}/prints/delete", runs="", shown="3")

    page = client.get(f"/printers/{sold}").text
    assert "3 prints are deleted. V-Core has no prints left, so it can be deleted." in _said(page)
    assert "Delete…</a>" in page and "prints-ticked" not in page
    _post(client, f"/printers/{sold}/delete")
    assert _get(config, sold) is None


def test_nothing_goes_that_was_not_shown(client, config):
    """A print assigned to it, or the printer used again, after its pop-up
    was opened: the pop-up says what there is now."""
    _login_as_admin(client)
    sold, other = _sold(config), _a_printer(config, "Other", runs=1)
    ids = _run_ids(config, sold)

    for data in (
        {"runs": "", "shown": "3"}, {"runs": f"{ids[0]},999", "shown": "2"}, {"runs": "", "shown": ""},
        {"runs": "", "outcome": "cancelled", "shown": "4"}, {"runs": f"{ids[0]}", "shown": "x"},
    ):
        for what, more in (("delete", {}), ("assign", {"to": other})):
            resp = _post(client, f"/printers/{sold}/prints/{what}", **data, **more)
            assert resp.status_code == 200 and "These prints have changed meanwhile." in resp.text, (what, data)
    gone = _post(client, f"/printers/{sold}/prints/delete", runs=f"999,x,{'9' * 5000}", shown="3")
    assert "These prints are not here anymore." in gone.text and "<form" not in gone.text
    # Those of a printer in use are not touched: it would bring them back.
    conn = library_db.connect(config.config_path)
    theirs = _run_ids(config, other)
    library_db.set_printer_status(conn, sold, library_db.IN_USE)
    conn.close()
    for what, printer_id, n in (("delete", sold, 4), ("assign", sold, 4), ("delete", other, 1)):
        for answer in (
            client.get(f"/printers/{printer_id}/prints/{what}", headers=HTMX),
            _post(client, f"/printers/{printer_id}/prints/{what}", runs="", shown=str(n), to=str(other)),
        ):
            assert "is in use. Retire it first" in answer.text and "<form" not in answer.text
    assert (_run_ids(config, sold), _run_ids(config, other)) == (ids, theirs)


def test_prints_go_to_another_of_the_same_technology_the_same_model_first(client, config):
    _login_as_admin(client)
    sold = _sold(config, brand="Voron", model="2.4")
    second = _a_printer(config, "Voron 10", brand="voron", model="2.4")
    first = _a_printer(config, "Voron 9", brand="Voron", model="2.4", volume_x_mm=350, volume_y_mm=350, volume_z_mm=340)
    _a_printer(config, "Saturn", printer_type="resin")
    plain = _a_printer(config, "Ender")
    gone = _a_printer(config, "Another sold")
    _post(client, f"/printers/{gone}/retire")

    popup = client.get(f"/printers/{sold}/prints/assign", headers=HTMX).text

    assert re.findall(r'<optgroup label="([^"]+)"|<option value="(\d*)"[^>]*>([^<]*)<', popup) == [
        ("", "", "Choose a printer"),
        ("The same model", "", ""),
        ("", str(first), "Voron 9 · Voron 2.4 · 350 × 350 × 340 mm"),
        ("", str(second), "Voron 10 · voron 2.4"),
        ("Other FDM printers", "", ""),
        ("", str(plain), "Ender"),
        ("", str(gone), "Another sold · retired"),
    ]
    assert "Assign 4 prints of V-Core" in popup
    # One of another technology, itself, or none at all is not a choice.
    for to in ("", str(sold), "999", "4"):
        resp = _post(client, f"/printers/{sold}/prints/assign", runs="", shown="4", to=to)
        assert "Choose the printer they go to." in resp.text
    assert len(_run_ids(config, sold)) == 4
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE printers SET printer_type = 'resin' WHERE id <> ?", (sold,))
    conn.commit()
    conn.close()
    assert "There is no other FDM printer to assign them to." in client.get(
        f"/printers/{sold}/prints/assign", headers=HTMX
    ).text


def test_assigned_prints_are_on_the_other_printers_page_with_who_printed_them(client, config):
    _login_as_admin(client)
    sold, kept = _sold(config), _a_printer(config, "V-Core 4", moonraker={"url": "http://127.0.0.1:9"})
    newest = _run_ids(config, sold)[0]

    resp = _post(client, f"/printers/{sold}/prints/assign", runs=str(newest), shown="1", to=kept)

    assert (resp.status_code, resp.headers["location"]) == (303, f"/printers/{sold}")
    assert "1 print is assigned to V-Core 4." in _said(client.get(f"/printers/{sold}").text)
    assert _run_ids(config, kept) == [newest] and len(_run_ids(config, sold)) == 3
    assert "printed on V-Core</span>" in client.get(f"/printers/{kept}").text
    # A new name is taken along, and stays when the printer is deleted.
    _post(client, f"/printers/{sold}/use-again")
    _save(client, sold, "name", name="Old V-Core")
    assert "printed on Old V-Core</span>" in client.get(f"/printers/{kept}").text
    _post(client, f"/printers/{sold}/retire")
    _post(client, f"/printers/{sold}/prints/delete", runs="", shown="3")
    _post(client, f"/printers/{sold}/delete")
    assert _get(config, sold) is None
    assert "printed on Old V-Core</span>" in client.get(f"/printers/{kept}").text


def test_a_print_files_own_page_says_who_printed_it_too(client, config):
    _login_as_admin(client)
    sold, kept = _sold(config), _a_printer(config, "V-Core 4")
    conn = library_db.connect(config.config_path)
    job_id = library_db.upsert_print_job(
        conn, path="/archive/Maria/vase.gcode", size_bytes=1, modified_at="2026-09-07", metadata=PrintJobMetadata()
    )
    library_db.set_print_run_links(conn, [(n, job_id, library_db.UNIQUE_LINK) for n in _run_ids(config, sold)])
    conn.close()
    _post(client, f"/printers/{sold}/prints/assign", runs="", outcome="cancelled", shown="1", to=kept)

    page = _said(client.get(f"/prints/{job_id}").text)

    assert page.count("V-Core 4 printed on V-Core canceled") == 1 and page.count("V-Core completed") == 3


def test_prints_the_other_printer_has_already_stay_and_the_page_says_so(client, config):
    """One machine listed twice: its history is on both, and none is there
    twice."""
    _login_as_admin(client)
    sold, again = _sold(config), _a_printer(config, "The same one", runs=3)

    _post(client, f"/printers/{sold}/prints/assign", runs="", shown="4", to=again)
    page = _said(client.get(f"/printers/{sold}").text)
    assert "1 print is assigned to The same one. 3 stay here: The same one has them already." in page
    _post(client, f"/printers/{sold}/prints/assign", runs="", shown="3", to=again)

    assert "3 stay here" in client.get(f"/printers/{sold}").text
    assert (len(_run_ids(config, sold)), len(_run_ids(config, again))) == (3, 4)


def test_prints_wait_for_the_other_printers_history(client, config, monkeypatch):
    _login_as_admin(client)
    sold, kept = _sold(config), _a_printer(config, "Busy")

    with _history_being_read(client, monkeypatch, kept):
        resp = _post(client, f"/printers/{sold}/prints/assign", runs="", shown="4", to=kept)

    assert "The print history of Busy is being read. Try again in a moment." in resp.text
    assert f'<option value="{kept}" selected>' in resp.text and len(_run_ids(config, sold)) == 4


def test_use_again_says_what_comes_back(client, config):
    _login_as_admin(client)
    sold = _sold(config, moonraker={"url": "http://127.0.0.1:9"})
    kept = _a_printer(config, "Kept")
    back = "Prints you deleted come back, if the printer still has them."

    before = _said(client.get(f"/printers/{sold}/use-again", headers=HTMX).text)
    _post(client, f"/printers/{sold}/prints/assign", runs="", outcome="cancelled", shown="1", to=kept)
    one = _said(client.get(f"/printers/{sold}/use-again", headers=HTMX).text)
    _post(client, f"/printers/{sold}/prints/assign", runs="", shown="3", to=kept)
    all_of_them = _said(client.get(f"/printers/{sold}/use-again", headers=HTMX).text)

    assert back in before and "assigned" not in before
    assert "The one you assigned to another printer stays there." in one
    assert "The 4 you assigned to another printer stay there." in all_of_them
    assert _get(config, sold)["status"] == library_db.RETIRED
    assert "<h2>Use V-Core again?</h2>" in client.get(f"/printers/{sold}/use-again").text
