"""The top bar's menu.

A small menu button, and under it "Favorites, Wishlist, Tags, Prints,
Printers, Computers, Admin, Account, Logout, Restart"; the theme
selector to its right; "0 running" a white checkmark.
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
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


def _csrf(page: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert match
    return match.group(1)


def _setup(client, name="Ana"):
    csrf = _csrf(client.get("/setup").text)
    client.post(
        "/setup",
        data={"display_name": name, "password": "testpass123", "confirm_password": "testpass123", "csrf_token": csrf},
        follow_redirects=False,
    )


def _become_viewer(client, config, name="family"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    csrf = _csrf(client.get("/login").text)
    client.post(
        "/login",
        data={"display_name": name, "password": "testpass123", "csrf_token": csrf},
        follow_redirects=False,
    )


def _nav(page: str) -> str:
    return page[page.index('<div class="nav">') : page.index("</header>")]


def _entries(nav: str) -> list[tuple[str, str]]:
    """Each entry under the menu button: where it goes, and its words."""
    listing = nav[nav.index('<nav class="site-menu-list"') : nav.index("</nav>")]
    entry = r'<a(?: class="[^"]*")? href="([^"]+)">([^<]+)</a>|<form method="post" action="([^"]+)"'
    found = []
    for match in re.finditer(entry, listing):
        if match.group(3):
            found.append((match.group(3), "Logout"))
        else:
            found.append((match.group(1), match.group(2)))
    return found


def test_an_admins_menu_holds_every_page_in_order(client):
    _setup(client)

    nav = _nav(client.get("/packs").text)

    assert _entries(nav) == [
        ("/packs?q=fav%3Ayes", "Favorites"),
        ("/packs?q=wish%3Ayes", "Wishlist"),
        ("/tags", "Tags"),
        ("/prints", "Prints"),
        # An admin's with no Spoolman address set, whose page says where
        # it goes.
        ("/filaments", "Filaments"),
        ("/printers", "Printers"),
        ("/computers", "Computers"),
        ("/admin/import", "Admin"),
        ("/account", "Account"),
        ("/logout", "Logout"),
        ("/admin/restart/confirm", "Restart"),
    ]
    assert '<button type="submit">Logout</button>' in nav


def test_the_bar_is_the_tick_then_the_menu_then_the_theme_then_help(client):
    _setup(client)

    nav = _nav(client.get("/packs").text)

    tick = nav.index('<span class="activity-idle" title="Nothing is running">&#10003;</span>')
    menu = nav.index('<details class="site-menu">')
    theme = nav.index('<div class="theme-switch">')
    help_button = nav.index('<a class="site-help"')
    assert tick < menu < theme < help_button
    # Who is logged in is the button's tooltip, where it was a line.
    assert '<summary class="site-menu-button" aria-label="Menu" title="Logged in as Ana">&#9776;</summary>' in nav
    assert "Logged in as <a" not in nav and "0 running" not in nav
    # Every other link of the bar is in the menu: nothing between the menu and
    # the theme, nothing before the menu but the progress control.
    assert "<a " not in nav[:menu] and "<a " not in nav[theme:help_button]
    assert nav.count("<a ", help_button) == 1


def test_a_viewers_menu_has_no_admin_or_restart_and_no_tick(client, config):
    _setup(client)
    _become_viewer(client, config)

    nav = _nav(client.get("/packs").text)

    assert [words for _, words in _entries(nav)] == [
        "Favorites", "Wishlist", "Tags", "Prints", "Printers", "Computers", "Account", "Logout",
    ]
    assert 'title="Logged in as family"' in nav
    # A viewer's control says nothing while nothing runs, as before.
    assert "activity-idle" not in nav
