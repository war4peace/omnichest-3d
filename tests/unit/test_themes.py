"""Themes: every colour in the stylesheet a named value, a dark set of them,
and each account's choice of Light, Dark or Same as this computer, switched
from the top bar and kept on the account (schema 63).

The stylesheet tests read `style.css` itself: a colour written out
anywhere but a theme's block is a colour the dark theme cannot reach,
and a value used without being defined (`var(--border)`, three times on
the Prints pages until this slice) draws nothing in any theme."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_search import _extract_csrf, _login
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui import themes
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

WEBUI = Path(__file__).resolve().parents[2] / "omnichest3d" / "webui"
STYLESHEET = WEBUI / "static" / "style.css"
TEMPLATES = WEBUI / "templates"

DARK_FOLLOWED = '@media (prefers-color-scheme: dark)'
DARK_FOLLOWED_SELECTOR = ':root[data-theme="system"]'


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
        return conn.execute("SELECT theme FROM users WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _drawn_theme(html: str) -> str | None:
    match = re.search(r"<html\b[^>]*>", html)
    assert match, "no <html> tag"
    theme = re.search(r'data-theme="([^"]*)"', match.group(0))
    return theme.group(1) if theme else None


def _choose(client, theme, page="/packs", token=None):
    token = token if token is not None else _extract_csrf(client.get(page).text)
    return client.post("/account/theme", data={"theme": theme, "csrf_token": token}, follow_redirects=False)


def _menu(html: str) -> str:
    match = re.search(r'<form[^>]*class="theme-menu".*?</form>', html, re.S)
    assert match, "no theme menu on the page"
    return match.group(0)


def _ticked(html: str) -> list[str]:
    """The menu's choices marked as the one in use."""
    return re.findall(r'<button[^>]*name="theme" value="([^"]+)"[^>]*aria-checked="true"', _menu(html))


# --- the account's choice ----------------------------------------------


def test_schema_63_gives_every_account_the_computers_theme_until_it_chooses(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    user_id = library_db.add_user(conn, "owner", role="admin")
    conn.execute("ALTER TABLE users DROP COLUMN theme")
    conn.execute("PRAGMA user_version = 62")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 63
    assert conn.execute("SELECT theme FROM users WHERE id = ?", (user_id,)).fetchone()[0] is None
    library_db.set_theme(conn, user_id, "dark")
    assert conn.execute("SELECT theme FROM users WHERE id = ?", (user_id,)).fetchone()[0] == "dark"
    library_db.set_theme(conn, user_id, None)
    assert conn.execute("SELECT theme FROM users WHERE id = ?", (user_id,)).fetchone()[0] is None
    # No CHECK: the themes are a list in the code, so one added later
    # needs no migration.
    conn.execute("UPDATE users SET theme = 'sepia' WHERE id = ?", (user_id,))
    conn.close()


def test_the_session_carries_the_accounts_theme(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    user_id = library_db.add_user(conn, "owner", role="admin")
    library_db.create_session(conn, "t", user_id, "2999-01-01T00:00:00+00:00")
    assert library_db.get_session_with_user(conn, "t")["theme"] is None
    library_db.set_theme(conn, user_id, "dark")
    assert library_db.get_session_with_user(conn, "t")["theme"] == "dark"
    conn.close()


def test_a_theme_no_longer_in_the_list_reads_as_the_computers():
    assert themes.theme_of(None) == "system"
    assert themes.theme_of({"theme": None}) == "system"
    assert themes.theme_of({"theme": "dark"}) == "dark"
    assert themes.theme_of({"theme": "light"}) == "light"
    assert themes.theme_of({"theme": "sepia"}) == "system"


def test_the_three_themes_in_the_menus_order():
    assert [(t.name, t.label) for t in themes.THEMES] == [
        ("light", "Light"),
        ("dark", "Dark"),
        ("system", "Same as this computer"),
    ]


# --- the switch ----------------------------------------------------------


def test_an_account_draws_the_computers_theme_until_it_chooses_one(client, config):
    _login(client)
    page = client.get("/packs").text
    assert _drawn_theme(page) == "system"
    assert _ticked(page) == ["system"]


def test_a_choice_saves_at_once_and_every_page_after_is_drawn_in_it(client, config):
    _login(client)
    response = _choose(client, "dark")
    assert response.status_code == 204
    assert _stored(config) == "dark"
    for path in ("/packs", "/account", "/admin/libraries"):
        page = client.get(path).text
        assert _drawn_theme(page) == "dark", path
        assert _ticked(page) == ["dark"], path

    assert _choose(client, "light").status_code == 204
    assert _stored(config) == "light"
    assert _drawn_theme(client.get("/packs").text) == "light"

    # Same as this computer is the default, kept as no choice at all.
    assert _choose(client, "system").status_code == 204
    assert _stored(config) is None
    assert _drawn_theme(client.get("/packs").text) == "system"


def test_a_viewer_chooses_a_theme_too(client, config):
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

    assert _choose(client, "dark").status_code == 204
    assert _stored(config, "kid") == "dark"
    assert _stored(config, "owner") is None
    assert _drawn_theme(client.get("/packs").text) == "dark"


def test_a_theme_not_in_the_list_or_a_bad_token_is_refused_and_nothing_saved(client, config):
    _login(client)
    assert _choose(client, "sepia").status_code == 400
    assert _choose(client, "").status_code == 400
    assert _choose(client, "dark", token="not-the-token").status_code == 403
    assert _stored(config) is None


def test_a_page_with_no_account_follows_the_computer_and_has_no_switch(client):
    page = client.get("/setup").text
    assert _drawn_theme(page) == "system"
    assert 'class="theme-menu"' not in page
    _login(client)
    client.cookies.clear()
    page = client.get("/login").text
    assert _drawn_theme(page) == "system"
    assert 'class="theme-menu"' not in page


def test_a_stored_theme_since_taken_away_draws_the_computers(client, config):
    _login(client)
    conn = library_db.connect(config.config_path)
    conn.execute("UPDATE users SET theme = 'sepia' WHERE display_name = 'owner'")
    conn.commit()
    conn.close()
    page = client.get("/packs").text
    assert _drawn_theme(page) == "system"
    assert _ticked(page) == ["system"]


# --- the stylesheet --------------------------------------------------------


def _css() -> str:
    return re.sub(r"/\*.*?\*/", "", STYLESHEET.read_text(), flags=re.S)


def _blocks(css: str) -> list[tuple[str, str, str]]:
    """Every rule as (the @-rule around it or "", its selector, its body),
    selectors with their whitespace folded."""
    found = []

    def walk(text: str, context: str) -> None:
        i = 0
        while i < len(text):
            open_at = text.find("{", i)
            if open_at < 0:
                return
            prelude = " ".join(text[i:open_at].split())
            depth, j = 1, open_at + 1
            while depth:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 1
            body = text[open_at + 1 : j - 1]
            if prelude.startswith("@"):
                walk(body, prelude)
            else:
                found.append((context, prelude, body))
            i = j

    walk(css, "")
    return found


def _declarations(body: str) -> dict[str, str]:
    out = {}
    for part in body.split(";"):
        if ":" in part:
            name, _, value = part.partition(":")
            out[name.strip()] = " ".join(value.split())
    return out


def _theme_blocks() -> dict[str, dict[str, str]]:
    """The light set, the dark set as chosen and the dark set as followed
    from the computer, each as {value's name: value}."""
    blocks = {}
    for context, selector, body in _blocks(_css()):
        declarations = _declarations(body)
        if context == "" and selector == ":root" and "color-scheme" in declarations:
            blocks["light"] = declarations
        elif context == "" and selector.startswith(":root[data-theme="):
            blocks[re.match(r':root\[data-theme="([^"]+)"\]$', selector).group(1)] = declarations
        elif context == DARK_FOLLOWED and selector == DARK_FOLLOWED_SELECTOR:
            blocks["system"] = declarations
    return blocks


_COLOUR = re.compile(
    r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(|"
    r"\b(?:white|black|red|green|blue|gr[ae]y|orange|yellow|silver|purple|pink|brown|navy|teal|maroon)\b"
)


def test_no_colour_is_written_out_of_a_themes_block():
    blocks = _theme_blocks()
    assert set(blocks) >= {"light", "dark", "system"}, f"theme blocks found: {sorted(blocks)}"
    written_out = []
    for context, selector, body in _blocks(_css()):
        is_theme = (context == "" and (selector.startswith(":root[data-theme=") or (
            selector == ":root" and "color-scheme" in body))) or (
            context == DARK_FOLLOWED and selector == DARK_FOLLOWED_SELECTOR)
        if is_theme:
            continue
        for name, value in _declarations(body).items():
            if _COLOUR.search(value):
                written_out.append(f"{selector} {{ {name}: {value} }}")
    assert not written_out, "colors outside a theme:\n" + "\n".join(written_out)


def test_every_value_used_without_a_fallback_is_defined_in_every_theme():
    css = _css()
    used = set(re.findall(r"var\((--[a-z0-9-]+)\)", css))
    defined_anywhere = {name for _, _, body in _blocks(css) for name in _declarations(body) if name.startswith("--")}
    assert not used - defined_anywhere, f"used and never defined: {sorted(used - defined_anywhere)}"
    assert _theme_blocks(), "no theme blocks"
    defined_elsewhere = {
        name
        for context, selector, body in _blocks(css)
        if not selector.startswith(":root")
        for name in _declarations(body)
        if name.startswith("--")
    }
    plain_root = {
        name
        for context, selector, body in _blocks(css)
        if context == "" and selector == ":root" and "color-scheme" not in body
        for name in _declarations(body)
    }
    for theme, declarations in _theme_blocks().items():
        missing = used - set(declarations) - defined_elsewhere - plain_root
        assert not missing, f"the {theme} theme does not define {sorted(missing)}"


def test_every_theme_names_the_same_values():
    blocks = _theme_blocks()
    light = set(blocks["light"])
    for theme, declarations in blocks.items():
        assert set(declarations) == light, (
            f"{theme}: missing {sorted(light - set(declarations))}, extra {sorted(set(declarations) - light)}"
        )
    assert blocks["light"]["color-scheme"] == "light"
    assert blocks["dark"]["color-scheme"] == "dark"


def test_the_dark_theme_is_the_same_chosen_or_followed_from_the_computer():
    blocks = _theme_blocks()
    assert blocks["system"] == blocks["dark"]


def test_every_theme_in_the_list_has_its_block_and_every_block_its_entry():
    blocks = _theme_blocks()
    named = {t.name for t in themes.THEMES}
    assert named == set(blocks), f"in the list: {sorted(named)}; in the stylesheet: {sorted(blocks)}"


def test_no_template_writes_a_colour_of_its_own():
    """A template's own colour would not change with the theme. The
    filament swatch is a print's own colour - data, not a literal."""
    found = []
    for path in TEMPLATES.rglob("*.html"):
        text = re.sub(r"\{#.*?#\}", "", path.read_text(), flags=re.S)
        if "<style" in text:
            found.append(f"{path.name}: a <style> block")
        for style in re.findall(r'style="([^"]*)"', text):
            if _COLOUR.search(re.sub(r"\{\{.*?\}\}", "", style)):
                found.append(f"{path.name}: {style}")
    assert not found, found


def test_the_3d_views_grid_is_not_a_colour_copied_by_hand():
    script = (WEBUI / "static" / "viewer.js").read_text()
    assert "0xd8d3c8" not in script
    assert "'--line'" in script


def test_the_column_is_not_checked_by_the_schema(tmp_path):
    """A theme added later needs no migration."""
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'users'").fetchone()[0]
    conn.close()
    assert re.search(r"\btheme TEXT\b", sql)
    assert "theme IN" not in sql
