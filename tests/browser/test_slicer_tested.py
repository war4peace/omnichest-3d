"""The Computers page's Tested column in a browser: a tick saves itself when
clicked, with no button, and
- one tick a slicer for the whole server - every computer's line for that
slicer shows it at once, with no reload."""

from __future__ import annotations

import httpx
import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.webui import pairing
from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui.app import create_app

API = "/api/helper/v1"
QIDI = {"id": "qidistudio", "name": "QIDI Studio", "version": "2.0", "technologies": ["fdm"], "formats": ["stl"]}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(relay_mod, "ONLINE_GRACE_SECONDS", 600.0)
    config = _config(tmp_path)
    app = create_app(config)
    base, stop = _serve(config, app=app)
    yield base, config
    stop()


def _pair_and_wait(base, config, user_id, name):
    """A computer of `user_id`'s that has waited once, reporting QIDI
    Studio: its id."""
    with httpx.Client(base_url=base) as helper:
        started = helper.post(f"{API}/pairings", json={"computer_name": name}).json()
        conn = library_db.connect(config.config_path)
        assert library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), user_id)
        conn.close()
        paired = helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]}).json()
        state = {
            "helper": {"version": "0.1.0", "platform": "windows", "kinds": ["open", "identify"]},
            "slicers": [QIDI],
            "libraries": [{"root": str(config.stl_out_path)}],
        }
        assert helper.post(
            f"{API}/wait", json=state, headers={"Authorization": f"Bearer {paired['api_key']}"}
        ).status_code == 200
    return paired["computer"]["id"]


def test_a_tick_saves_itself_and_every_line_of_its_slicer_follows(browser, server):
    base, config = server
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    login(page, base)
    conn = library_db.connect(config.config_path)
    owner = library_db.get_user_id_by_name(conn, "owner")
    conn.close()
    desktop = _pair_and_wait(base, config, owner, "DESKTOP-PC")
    laptop = _pair_and_wait(base, config, owner, "LAPTOP")

    page.goto(f"{base}/computers")
    loaded = page.evaluate("() => performance.getEntriesByType('navigation').length")
    on_desktop = page.locator(f"#tested-{desktop}-qidistudio input[type=checkbox]")
    on_laptop = page.locator(f"#tested-{laptop}-qidistudio input[type=checkbox]")
    assert not on_desktop.is_checked() and not on_laptop.is_checked()
    # Each tick on the line of its slicer, beside it in the column before.
    name = page.locator(f"#tested-{desktop}-qidistudio").locator("xpath=ancestor::tr").locator(
        ".computer-slicers li", has_text="QIDI Studio"
    )
    assert abs(name.bounding_box()["y"] - on_desktop.locator("xpath=..").locator("xpath=..").bounding_box()["y"]) < 2

    on_desktop.check()

    page.wait_for_function(
        f"() => document.querySelector('#tested-{laptop}-qidistudio input[type=checkbox]').checked", timeout=10_000
    )
    conn = library_db.connect(config.config_path)
    assert "qidistudio" in library_db.tested_slicers(conn)
    conn.close()
    assert page.evaluate("() => performance.getEntriesByType('navigation').length") == loaded

    page.locator(f"#tested-{laptop}-qidistudio input[type=checkbox]").uncheck()

    page.wait_for_function(
        f"() => !document.querySelector('#tested-{desktop}-qidistudio input[type=checkbox]').checked", timeout=10_000
    )
    # The tick clicked keeps the keyboard's focus.
    assert page.evaluate("() => document.activeElement.closest('form').id") == f"tested-{laptop}-qidistudio"
    conn = library_db.connect(config.config_path)
    assert "qidistudio" not in library_db.tested_slicers(conn)
    conn.close()
