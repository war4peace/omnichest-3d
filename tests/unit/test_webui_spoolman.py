"""Spoolman on Admin → Settings: its address, which wins over
OMNICHEST_SPOOLMAN_URL, what the address answers, and the setup's button,
which adds the tool's fields Spoolman lacks and nothing else."""

import dataclasses
import html
import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, settings, spoolman
from omnichest3d.config import Config, ConfigError
from tests.unit.test_config import FOLDERS
from omnichest3d.webui.app import create_app


@pytest.fixture(autouse=True)
def no_variable(monkeypatch):
    monkeypatch.delenv(settings.SPOOLMAN_URL.env, raising=False)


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
        render_after_run=False,
    )


@pytest.fixture
def conn(config):
    config.config_path.mkdir(parents=True, exist_ok=True)
    c = library_db.connect(config.config_path)
    library_db.initialize_schema(c)
    yield c
    c.close()


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _login_admin(c)
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
              "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _save_address(client, address: str):
    token = _csrf(client.get("/admin/settings").text)
    return client.post("/admin/settings/spoolman", data={"csrf_token": token, "value": address},
                       headers={"HX-Request": "true"})


def _state(client) -> str:
    return client.get("/admin/settings/spoolman/state", headers={"HX-Request": "true"}).text


def _setup(client):
    token = _csrf(client.get("/admin/settings").text)
    return client.post("/admin/settings/spoolman/setup", data={"csrf_token": token},
                       headers={"HX-Request": "true"})


def _text(page: str) -> str:
    """The words a reader sees."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", page)).split())


# --- the address ---------------------------------------------------------


def test_the_variable_gives_the_starting_address_as_the_page_keeps_it():
    assert Config.from_env({**FOLDERS, "OMNICHEST_SPOOLMAN_URL": "192.0.2.10:7912/"}).spoolman_url == "http://192.0.2.10:7912"
    assert Config.from_env(FOLDERS).spoolman_url == ""


def test_a_variable_that_is_no_address_stops_the_program_with_the_reason():
    with pytest.raises(ConfigError, match="OMNICHEST_SPOOLMAN_URL.*starts with http:// or https://"):
        Config.from_env({**FOLDERS, "OMNICHEST_SPOOLMAN_URL": "ftp://192.0.2.10"})


def test_a_saved_empty_address_wins_over_the_variable(config, conn, monkeypatch):
    """An admin can turn Spoolman off on the page while the variable
    still names one."""
    monkeypatch.setenv(settings.SPOOLMAN_URL.env, "http://192.0.2.10:7912")
    started = dataclasses.replace(config, spoolman_url="http://192.0.2.10:7912")
    assert settings.current(settings.SPOOLMAN_URL, started, conn).source == settings.SOURCE_ENVIRONMENT

    settings.save(conn, settings.SPOOLMAN_URL, "", user_id=None)

    current = settings.current(settings.SPOOLMAN_URL, started, conn)
    assert (current.value, current.source, current.starting) == ("", settings.SOURCE_SAVED, "http://192.0.2.10:7912")
    assert settings.apply(started, conn).spoolman_url == ""


def test_with_no_address_the_page_asks_nothing(client):
    page = client.get("/admin/settings").text

    assert "<h3>Spoolman</h3>" in page
    assert 'id="setting-spoolman-value" name="value" value=""' in page
    assert 'inputmode="url"' in page
    assert "/admin/settings/spoolman/state" not in page and 'id="spoolman-answer"' not in page


def test_a_saved_address_answers_with_its_row_which_asks_spoolman(client, config):
    row = _save_address(client, "192.0.2.10:7912/")

    assert row.text.startswith('<div class="setting" id="setting-spoolman">')
    assert 'value="http://192.0.2.10:7912"' in row.text
    assert 'hx-get="/admin/settings/spoolman/state" hx-trigger="load"' in row.text
    conn = library_db.connect(config.config_path)
    assert library_db.get_setting(conn, "spoolman_url")["value"] == "http://192.0.2.10:7912"
    conn.close()


def test_an_address_that_is_not_one_is_refused_under_the_box(client, config):
    row = _save_address(client, "http://me:secret@192.0.2.10:7912")

    assert "no user name or password" in row.text
    conn = library_db.connect(config.config_path)
    assert library_db.get_setting(conn, "spoolman_url") is None
    conn.close()


# --- what it answers -------------------------------------------------------


def test_the_state_names_the_version_the_counts_and_the_fields_it_lacks(client, fake_spoolman):
    server = fake_spoolman()
    server.filaments = [{"id": 1}, {"id": 2}]
    server.spools = [{"id": 1}, {"id": 2, "archived": True}, {"id": 3}]
    server.fields["spool"] = [{"key": "omnichest_state", "name": "State", "field_type": "choice", "order": 0}]
    _save_address(client, server.url)

    state = _state(client)

    assert f'<a href="{server.url}/" target="_blank" rel="noopener noreferrer">Spoolman 0.27.1</a>' in state
    said = _text(state)
    assert "Spoolman 0.27.1: 2 filaments, 3 spools." in said
    assert ">✓</button>" in state and ">✕</button>" not in state
    # The fields it has are behind the (i); those it lacks are under the address.
    beside, under = state.split('<div id="spoolman-fields"')
    assert "Fields already added: State on spools." in _text(beside)
    assert "Fields not added yet:" in under and "Fields not added yet:" not in beside
    assert (
        "Fields not added yet: Color family, Maker's page and Dry first on filaments; "
        "Format, Dry first, Shop, Date bought and Emptied on spools." in said
    )
    assert 'hx-post="/admin/settings/spoolman/setup"' in state
    assert server.writes == []


def test_a_spoolman_with_every_field_offers_no_setup(client, fake_spoolman):
    server = fake_spoolman()
    spoolman.run_setup(server.url)
    _save_address(client, server.url)

    state = _state(client)

    assert "Fields already added: Color family, Maker's page and Dry first on filaments;" in _text(state)
    assert "Fields not added yet" not in state and "/admin/settings/spoolman/setup" not in state


def test_what_spoolman_holds_is_shown_as_text(client, fake_spoolman):
    server = fake_spoolman()
    server.version = "<script>alert(1)</script>"
    _save_address(client, server.url)

    state = _state(client)

    assert "<script>" not in state and "&lt;script&gt;" in state


@pytest.mark.parametrize(
    "status, said",
    [
        (401, "Spoolman asks for a login at this address. The tool cannot log in to Spoolman."),
        (404, "Something answers at this address, but it does not look like Spoolman."),
        (500, "Spoolman answered with an error (HTTP 500)."),
    ],
)
def test_an_answer_that_is_not_spoolmans_is_said(client, fake_spoolman, status, said):
    server = fake_spoolman()
    server.override["/api/v1/info"] = (status, b"{}")
    _save_address(client, server.url)

    assert said in _text(_state(client))


def test_a_spoolman_that_does_not_answer_is_said(client):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    _save_address(client, f"http://127.0.0.1:{port}")

    state = _state(client)
    # A cross with the reason behind it, and the (i) still beside it.
    assert ">✕</button>" in state and ">✓</button>" not in state
    assert "Spoolman does not answer at this address." in _text(state)
    assert "The address you use to open Spoolman in a browser." in _text(state)


# --- the setup -------------------------------------------------------------


def test_the_setup_adds_the_missing_fields_and_answers_with_the_state(client, fake_spoolman):
    server = fake_spoolman()
    server.fields["spool"] = [{"key": "omnichest_state", "name": "State", "field_type": "choice", "order": 0}]
    _save_address(client, server.url)

    answer = _setup(client)

    said = _text(answer.text)
    assert "Added Color family, Maker's page and Dry first on filaments; Format, Dry first" in said
    assert "Fields not added yet" not in said
    assert [path for method, path, _ in server.writes if method == "POST"] == [
        f"/api/v1/field/{field.entity}/{field.key}"
        for field in spoolman.SETUP_FIELDS
        if (field.entity, field.key) != ("spool", "omnichest_state")
    ]


def test_a_field_spoolman_refuses_is_named(client, fake_spoolman):
    server = fake_spoolman()
    server.refused = {"omnichest_shop"}
    _save_address(client, server.url)

    answer = _text(_setup(client).text)

    assert "Spoolman refused Shop on spools." in answer
    assert "Fields not added yet: Shop on spools." in answer


def test_the_setup_needs_the_forms_token(client, fake_spoolman):
    server = fake_spoolman()
    _save_address(client, server.url)

    answer = client.post("/admin/settings/spoolman/setup", headers={"HX-Request": "true"})

    assert answer.status_code == 403
    assert server.writes == []


def test_the_setup_with_no_address_writes_nothing(client):
    assert "No Spoolman address is set." in _text(_setup(client).text)
