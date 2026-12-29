"""The Admin menu's names and order.

Import brings downloads into the libraries, Libraries manages them, and
Logs comes last. The addresses follow the names, and no text a user
reads says "pipeline".
"""

import html
import re

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_site_menu import _setup
from omnichest3d.config import Config
from omnichest3d.webui.app import create_app


@pytest.fixture
def client(tmp_path):
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )
    with TestClient(create_app(config)) as c:
        _setup(c)
        yield c


def _menu(page: str) -> list[tuple[str, str, bool]]:
    """The Admin menu's entries: (address, name, whether it marks the
    page shown)."""
    nav = re.search(r'<nav class="admin-nav".*?</nav>', page, re.S)
    assert nav, "the page has no Admin menu"
    return [
        (href, name.strip(), "is-here" in rest)
        for href, rest, name in re.findall(r'<a href="([^"]+)"([^>]*)>([^<]+)</a>', nav.group(0))
    ]


def test_the_menu_reads_its_names_in_order(client):
    """Printers is not an Admin page: its one page is in the site menu."""
    entries = [(href, name) for href, name, _ in _menu(client.get("/admin/import").text)]

    assert entries == [
        ("/admin/import", "Import"),
        ("/admin/libraries", "Libraries"),
        ("/admin/categories", "Categories"),
        ("/tags", "Tags"),
        ("/admin/users", "Users"),
        ("/admin/database", "Database"),
        ("/admin/settings", "Settings"),
        ("/admin/logs", "Logs"),
    ]


@pytest.mark.parametrize(
    ("address", "name"),
    [("/admin/import", "Import"), ("/admin/libraries", "Libraries"), ("/admin/libraries/add", "Libraries")],
)
def test_each_page_is_named_and_marked_in_the_menu(client, address, name):
    page = client.get(address).text

    assert [shown for _, shown, here in _menu(page) if here] == [name]
    if address != "/admin/libraries/add":
        assert f"<title>Admin - {name} - OmniChest 3D</title>" in page
        assert f"<h2>{name}</h2>" in page


def test_admin_in_the_site_menu_opens_import(client):
    """Importing downloaded packs is what the Admin pages are used for
    most."""
    page = client.get("/admin/libraries").text

    assert '<a href="/admin/import">Admin</a>' in page


def test_nothing_answers_at_the_old_pipeline_address(client):
    """No released version had the old address."""
    assert client.get("/admin/pipeline", follow_redirects=False).status_code == 404
    assert client.get("/admin/pipeline/run/confirm", follow_redirects=False).status_code == 404


def _read(page: str) -> str:
    """What a person reads on a page: its text, its tooltips and its
    pop-ups' titles, without its scripts, classes and addresses."""
    page = re.sub(r"<(script|style)\b.*?</\1>", "", page, flags=re.S)
    said = re.findall(r'(?:title|data-fetch-modal|aria-label)="([^"]*)"', page)
    text = re.sub(r"<[^>]+>", " ", page)
    return html.unescape(" ".join([text, *said]))


@pytest.mark.parametrize("address", ["/admin/import", "/admin/import/run/confirm", "/admin/libraries", "/prints"])
def test_no_page_says_the_old_name(client, address):
    """The word leaves every text a user reads; the code keeps it for
    its engine."""
    assert "pipeline" not in _read(client.get(address).text).lower()
