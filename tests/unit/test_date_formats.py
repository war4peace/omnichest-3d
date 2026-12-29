"""A date format chosen per account: the browser's own, or 24.09.2026,
24/09/2026 or 2026-09-24, kept on the account (schema 66) and chosen in
the top bar's ◐ menu beside the theme. base.html's script writes every
`<time datetime>` by it; the browser test checks what it writes."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_themes import _drawn_theme, _ticked
from tests.unit.test_webui_search import _extract_csrf, _login
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import date_formats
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


def _stored(config, name="owner"):
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute("SELECT date_format FROM users WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _drawn(html: str) -> str | None:
    tag = re.search(r"<html\b[^>]*>", html).group(0)
    found = re.search(r'data-date-format="([^"]*)"', tag)
    return found.group(1) if found else None


def _choose(client, name, page="/packs", token=None):
    token = token if token is not None else _extract_csrf(client.get(page).text)
    return client.post("/account/date-format", data={"date_format": name, "csrf_token": token}, follow_redirects=False)


def _ticked_dates(html: str) -> list[str]:
    menu = re.search(r'<form[^>]*class="theme-menu".*?</form>', html, re.S).group(0)
    return re.findall(r'<button[^>]*name="date_format" value="([^"]+)"[^>]*aria-checked="true"', menu)


def test_schema_66_gives_every_account_the_browsers_format_until_it_chooses(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    user_id = library_db.add_user(conn, "owner", role="admin")
    conn.execute("ALTER TABLE users DROP COLUMN date_format")
    conn.execute("PRAGMA user_version = 65")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 66
    assert conn.execute("SELECT date_format FROM users WHERE id = ?", (user_id,)).fetchone()[0] is None
    library_db.set_date_format(conn, user_id, "dd.mm.yyyy")
    assert conn.execute("SELECT date_format FROM users WHERE id = ?", (user_id,)).fetchone()[0] == "dd.mm.yyyy"
    # No CHECK, as the theme has none: the list is the code's.
    conn.execute("UPDATE users SET date_format = 'mm.dd.yy' WHERE id = ?", (user_id,))
    library_db.create_session(conn, "t", user_id, "2999-01-01T00:00:00+00:00")
    assert library_db.get_session_with_user(conn, "t")["date_format"] == "mm.dd.yy"
    conn.close()


def test_the_formats_in_the_menus_order_and_a_name_taken_away_reads_as_the_browsers():
    assert [(f.name, f.label) for f in date_formats.FORMATS] == [
        ("browser", "This browser's"),
        ("dd.mm.yyyy", "24.09.2026"),
        ("dd/mm/yyyy", "24/09/2026"),
        ("yyyy-mm-dd", "2026-09-24"),
    ]
    assert date_formats.format_of(None) == "browser"
    assert date_formats.format_of({"date_format": None}) == "browser"
    assert date_formats.format_of({"date_format": "yyyy-mm-dd"}) == "yyyy-mm-dd"
    assert date_formats.format_of({"date_format": "mm.dd.yy"}) == "browser"
    assert date_formats.format_of({}) == "browser"


def test_a_choice_saves_at_once_and_every_page_after_is_written_in_it(client, config):
    _login(client)
    page = client.get("/packs").text
    assert _drawn(page) == "browser" and _ticked_dates(page) == ["browser"]

    assert _choose(client, "dd.mm.yyyy").status_code == 204
    assert _stored(config) == "dd.mm.yyyy"
    for path in ("/packs", "/account", "/admin/libraries"):
        page = client.get(path).text
        assert _drawn(page) == "dd.mm.yyyy", path
        assert _ticked_dates(page) == ["dd.mm.yyyy"], path
        # The theme is its own choice, untouched.
        assert _drawn_theme(page) == "system" and _ticked(page) == ["system"], path

    # The browser's is the default, kept as no choice at all.
    assert _choose(client, "browser").status_code == 204
    assert _stored(config) is None
    assert _drawn(client.get("/packs").text) == "browser"


def test_a_viewer_chooses_one_too(client, config):
    _login(client)
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.clear()
    login_page = client.get("/login").text
    client.post(
        "/login",
        data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _extract_csrf(login_page)},
        follow_redirects=False,
    )

    assert _choose(client, "yyyy-mm-dd").status_code == 204
    assert _stored(config, "kid") == "yyyy-mm-dd" and _stored(config, "owner") is None


def test_a_format_not_in_the_list_or_a_bad_token_is_refused_and_nothing_saved(client, config):
    _login(client)
    assert _choose(client, "mm/dd/yyyy").status_code == 400
    assert _choose(client, "").status_code == 400
    assert _choose(client, "dd.mm.yyyy", token="not-the-token").status_code == 403
    assert _stored(config) is None


def test_a_page_with_no_account_writes_dates_as_the_browser_does(client):
    page = client.get("/setup").text
    assert _drawn(page) == "browser" and 'name="date_format"' not in page


def test_the_dates_drawn_as_text_are_times_the_script_writes(client):
    """The Account page's *Account made* was drawn as ISO text, out of the
    script's reach; it is a `<time>` now, as the pack page's *accepted*."""
    _login(client)
    page = client.get("/account").text
    assert re.search(r'<th>Account made</th><td><time datetime="[^"]+" data-date>\d{4}-\d\d-\d\d</time>', page)
