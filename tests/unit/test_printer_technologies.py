"""The technologies a printer can have (architecture.md, "Settings" and
"The Printers page").

Admin → Settings lists FDM, Resin, SLS, Metal, Laser, CNC, Cutter and
Other, with FDM and Resin ticked at first; a printer's Technology box
offers the ones ticked; unticking one only stops offering it, so the
printers that have it keep it; and a model's technology stays FDM or
Resin."""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, settings
from omnichest3d.config import Config
from omnichest3d.webui import printer_view
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

HTMX = {"HX-Request": "true"}
EVERY = ["FDM", "Resin", "SLS", "Metal", "Laser", "CNC", "Cutter", "Other"]


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir()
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
def conn(config):
    c = library_db.connect(config.config_path)
    library_db.initialize_schema(c)
    yield c
    c.close()


@pytest.fixture
def client(config, conn):
    with TestClient(create_app(config)) as c:
        page = c.get("/setup")
        c.post(
            "/setup",
            data={
                "display_name": "owner",
                "password": "testpass123",
                "confirm_password": "testpass123",
                "csrf_token": _csrf(page.text),
            },
            follow_redirects=False,
        )
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _post(client, path, *, htmx=True, **data):
    data["csrf_token"] = _csrf(client.get("/packs").text)
    return client.post(path, data=data, headers=HTMX if htmx else {}, follow_redirects=False)


def _tick(client, *values, htmx=True):
    """The row's form as a browser posts it: a value for each box ticked."""
    data = [("csrf_token", _csrf(client.get("/packs").text))] + [("value", value) for value in values]
    return client.post(
        "/admin/settings/printer-technologies",
        content="&".join(f"{key}={value}" for key, value in data),
        headers={"Content-Type": "application/x-www-form-urlencoded"} | (HTMX if htmx else {}),
        follow_redirects=False,
    )


def _row(html: str) -> str:
    return html.split('<div class="setting" id="setting-printer-technologies">')[1].split('<div class="setting" ')[0]


#: A tick of the row: whether it is ticked, and its name.
_TICK = re.compile(r'<input type="checkbox" name="value" value="[a-z]+"( checked)?> (\w+)</label>')


def _ticked(html: str) -> list[str]:
    """The ticks of the row, by name, that are ticked."""
    return [name for checked, name in _TICK.findall(html) if checked]


def _offered(html: str) -> list[str]:
    box = re.search(r'<select name="printer_type">(.*?)</select>', html, re.S).group(1)
    return re.findall(r"<option [^>]*>([^<]+)</option>", box)


# --- the list ---------------------------------------------------------------


def test_fdm_and_resin_are_ticked_until_an_admin_ticks_more(conn):
    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == ("fdm", "resin")
    assert list(library_db.PRINTER_TYPE_NAMES.values()) == EVERY


@pytest.mark.parametrize(
    "typed,kept",
    [
        ("laser,fdm", ("fdm", "laser")),  # in the page's order, whatever order they came in
        (" CNC , other,cnc", ("cnc", "other")),
        ("sls", ("sls",)),
    ],
)
def test_the_ticks_are_kept_in_the_lists_order(conn, typed, kept):
    assert settings.save(conn, settings.PRINTER_TECHNOLOGIES, typed, user_id=None) == kept
    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == kept


@pytest.mark.parametrize(
    "typed,refusal",
    [
        ("", "Keep at least one checked: a printer needs a technology."),
        (" , ", "Keep at least one checked: a printer needs a technology."),
        ("fdm,plasma", "Choose from the technologies listed."),
    ],
)
def test_none_ticked_or_one_not_listed_is_refused(conn, typed, refusal):
    with pytest.raises(settings.SettingRefused, match=refusal):
        settings.save(conn, settings.PRINTER_TECHNOLOGIES, typed, user_id=None)
    assert library_db.get_setting(conn, settings.PRINTER_TECHNOLOGIES.key) is None


def test_a_hand_edited_list_that_says_nothing_known_is_the_default(conn):
    library_db.set_setting(conn, settings.PRINTER_TECHNOLOGIES.key, "plasma", user_id=None)

    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == ("fdm", "resin")


# --- Admin → Settings ---------------------------------------------------------


def test_the_settings_page_lists_every_technology_under_printers(client):
    html = client.get("/admin/settings").text

    assert "<h3>Printers</h3>" in html
    row = _row(html)
    assert "Printer technologies:" in row
    assert re.findall(r'value="[a-z]+"[^>]*> (\w+)</label>', row) == EVERY
    assert _ticked(row) == ["FDM", "Resin"]
    assert "setting-source" not in row
    assert row.count("Model files support only FDM and Resin.") == 1


def test_ticking_one_saves_the_row(client, conn):
    answer = _tick(client, "fdm", "resin", "laser")

    assert answer.status_code == 200
    assert _ticked(answer.text) == ["FDM", "Resin", "Laser"]
    assert "setting-source" not in answer.text
    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == ("fdm", "resin", "laser")
    assert _ticked(_row(client.get("/admin/settings").text)) == ["FDM", "Resin", "Laser"]


def test_unticking_the_last_one_is_refused_and_the_ticks_stay_as_saved(client, conn):
    _tick(client, "cnc")

    answer = _tick(client)

    assert "Keep at least one checked: a printer needs a technology." in answer.text
    assert _ticked(answer.text) == ["CNC"]
    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == ("cnc",)


def test_without_javascript_the_ticks_save_too(client, conn):
    answer = _tick(client, "resin", "sls", htmx=False)

    assert (answer.status_code, answer.headers["location"]) == (303, "/admin/settings")
    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == ("resin", "sls")


def test_the_row_says_which_printers_keep_a_technology_not_offered(client, conn):
    library_db.add_printer(conn, "Form 3", "resin")
    _tick(client, "fdm", "resin", "sls")
    for name in ("Fuse 1", "Fuse 2"):
        _post(client, "/printers/add", name=name, printer_type="sls", rack="1")
    # A retired printer keeps its technology too.
    library_db.retire_printers(conn, [library_db.list_printers(conn)[2]["id"]])

    answer = _tick(client, "fdm")

    assert "Resin is not offered, but 1 printer still has it." in answer.text
    assert "SLS is not offered, but 2 printers still have it." in answer.text
    assert {p["name"]: p["printer_type"] for p in library_db.list_printers(conn)} == {
        "Form 3": "resin", "Fuse 1": "sls", "Fuse 2": "sls",
    }
    assert "is not offered" not in _tick(client, "fdm", "resin", "sls").text


# --- a printer's Technology box ----------------------------------------------


def test_add_printer_offers_the_ones_ticked(client, conn):
    assert _offered(client.get("/printers/add", headers=HTMX).text) == ["FDM", "Resin"]

    _tick(client, "laser", "cutter")

    assert _offered(client.get("/printers/add", headers=HTMX).text) == ["Laser", "Cutter"]
    _post(client, "/printers/add", name="Glowforge", printer_type="laser", rack="1")
    assert library_db.list_printers(conn)[0]["printer_type"] == "laser"


def test_a_technology_not_ticked_is_refused_when_adding_one(client, conn):
    answer = _post(client, "/printers/add", name="Shapeoko", printer_type="cnc", rack="1")

    assert "That technology is not offered. Check it on Admin → Settings first." in answer.text
    assert library_db.list_printers(conn) == []


def test_a_printer_keeps_a_technology_no_longer_ticked(client, conn):
    printer_id = library_db.add_printer(conn, "Fuse 1", "fdm")
    _tick(client, "fdm", "sls")
    _post(client, f"/printers/{printer_id}/type", printer_type="sls")
    _tick(client, "fdm", "resin")

    page = client.get(f"/printers/{printer_id}?edit=1").text
    # Its own is offered, where the list puts it, and chosen.
    assert _offered(page) == ["FDM", "Resin", "SLS"]
    assert re.search(r'<option value="sls" selected>SLS</option>', page)
    assert "SLS" in client.get(f"/printers/{printer_id}").text

    # Saved again as it is, it stays; another not ticked is refused.
    assert "error" not in _post(client, f"/printers/{printer_id}/type", printer_type="sls").text
    refused = _post(client, f"/printers/{printer_id}/type", printer_type="metal")
    assert "That technology is not offered. Check it on Admin → Settings first." in refused.text
    assert _offered(refused.text) == ["FDM", "Resin", "SLS"]
    assert library_db.get_printer(conn, printer_id)["printer_type"] == "sls"

    # Changed to one ticked, its old one is no longer offered to it.
    after = _post(client, f"/printers/{printer_id}/type", printer_type="resin").text
    assert _offered(after) == ["FDM", "Resin"]


def test_the_printers_page_names_and_finds_every_technology(client, conn):
    _tick(client, *("fdm", "cnc", "other"))
    for name, kind in (("Shapeoko", "cnc"), ("Pen plotter", "other"), ("V-Core", "fdm")):
        _post(client, "/printers/add", name=name, printer_type=kind, rack="1")

    found = client.get("/printers/cards", params={"q": "technology:cnc", "group": "nothing"}, headers=HTMX).text
    listed = client.get("/printers/cards", params={"group": "technology", "view": "list"}, headers=HTMX).text

    assert "Shapeoko" in found and "V-Core" not in found and "Pen plotter" not in found
    for name in ("CNC", "FDM", "Other"):
        assert name in listed
    assert printer_view.technology(library_db.list_printers(conn)[0]) == "Other"


def test_a_viewer_cannot_change_the_list(client, config, conn):
    viewer = library_db.add_user(conn, "family", role="viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("familypass123"))
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post(
        "/login",
        data={"display_name": "family", "password": "familypass123", "csrf_token": _csrf(login.text)},
        follow_redirects=False,
    )

    assert _tick(client, "sls").status_code in (303, 403)
    assert settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES) == ("fdm", "resin")
