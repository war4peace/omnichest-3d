"""The bell in the top bar.

While a computer runs an older helper than this server offers, a bell
sits left of the warning triangle, on every page, the Computers page
included, and lists each computer on hover with a link to the Computers page;
an admin's lists every account's. It rides on the top bar's poll, so it
comes and goes without a reload.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _config, _serve, login, refresh_the_top_bar
from omnichest3d import library_db
from omnichest3d.webui import helper_dist
from omnichest3d.webui.app import create_app
from omnichest3d.webui.tool_warnings import ToolWarning

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

OFFERED_AT = "2026-11-24T08:00:00Z"


@pytest.fixture
def served(tmp_path, monkeypatch):
    """A server that offers Windows helper 0.1.6+aaaaaaa."""
    offered = tmp_path / "offered" / "windows"
    offered.mkdir(parents=True)
    (offered / helper_dist.PROGRAM_NAMES["windows"]).write_bytes(b"MZ" + b"\x00" * 64)
    (offered / helper_dist.INFO_NAME).write_text(
        f'{{"version": "0.1.6+aaaaaaa", "sha256": "{"ab" * 32}", "size": 66, "built_at": "{OFFERED_AT}"}}'
    )
    monkeypatch.setattr(helper_dist, "HELPER_DIR", tmp_path / "offered")
    app = create_app(_config(tmp_path, free_space_floor_gb=0.0))
    base, stop = _serve(app.state.config, app)
    yield base, app
    stop()


def _computer(app, owner: str, name: str, version: str) -> int:
    """A computer of the account `owner`, added as a viewer when there is
    none, whose last wait said it runs Windows helper `version`."""
    conn = library_db.connect(app.state.config.database_path)
    try:
        user_id = library_db.get_user_id_by_name(conn, owner) or library_db.add_user(conn, owner, role="viewer")
        with conn:
            computer_id = conn.execute(
                "INSERT INTO client_computers (user_id, name, key_hash, created_at, paired_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, name, f"key-{name}", OFFERED_AT, OFFERED_AT),
            ).lastrowid
        library_db.set_client_computer_helper(conn, computer_id, version=version, platform="windows", built_at="")
        return computer_id
    finally:
        conn.close()


def _set_helper(app, computer_id: int, version: str) -> None:
    conn = library_db.connect(app.state.config.database_path)
    try:
        library_db.set_client_computer_helper(
            conn, computer_id, version=version, platform="windows", built_at=OFFERED_AT
        )
    finally:
        conn.close()


@pytest.mark.parametrize("path", ["/packs", "/computers"])
def test_the_bell_sits_left_of_the_triangle_and_lists_every_account_s_computers_on_hover(browser, served, path):
    base, app = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    _computer(app, "owner", "WORKSHOP-PC", "0.1.5+cfa23ba")
    _computer(app, "viewer", "LAPTOP", "0.1.5+cfa23ba")
    app.state.tool_warnings.put(ToolWarning(key="spoolman", words="Spoolman has not answered since", page="/x"))
    page.goto(f"{base}{path}")

    bell = page.locator(".helper-bell-button")
    triangle = page.locator(".tool-warnings-button")
    expect(bell).to_be_visible()
    bell_box, triangle_box = bell.bounding_box(), triangle.bounding_box()
    assert bell_box["x"] + bell_box["width"] < triangle_box["x"]
    assert bell_box["y"] == pytest.approx(triangle_box["y"], abs=0.5)
    assert bell_box["height"] == pytest.approx(triangle_box["height"], abs=0.5)

    listing = page.locator(".helper-bell-list")
    expect(listing).to_be_hidden()
    bell.hover()
    expect(listing).to_be_visible()
    assert [line.strip() for line in listing.locator(".helper-bell-line").all_inner_texts()] == [
        "WORKSHOP-PC runs an older helper (0.1.5+cfa23ba). The update is 0.1.6+aaaaaaa.",
        "LAPTOP (viewer) runs an older helper (0.1.5+cfa23ba). The update is 0.1.6+aaaaaaa.",
        "The Computers page has the update.",
    ]
    # Inside the window, and the pointer can cross to its link.
    box = listing.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 1280
    listing.get_by_role("link", name="Computers").hover()
    expect(listing).to_be_visible()


def test_the_bell_comes_and_goes_without_a_reload(browser, served):
    base, app = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/packs")
    expect(page.locator(".helper-bell")).to_have_count(0)

    computer_id = _computer(app, "owner", "WORKSHOP-PC", "0.1.5+cfa23ba")
    refresh_the_top_bar(page, 1)
    expect(page.locator(".helper-bell-button")).to_be_visible()

    _set_helper(app, computer_id, "0.1.6+aaaaaaa")
    refresh_the_top_bar(page, 1)
    expect(page.locator(".helper-bell")).to_have_count(0)
