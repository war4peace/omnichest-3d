"""A form, and an address, hold a whole library's packs (webui/forms.py):
Starlette's 1,000 fields refused a selection of 1,001 with a line of code,
and uvicorn's 64 KB an address of some 6,500."""

import http.client
import importlib
import pkgutil
import threading
import time
from urllib.parse import urlencode

import pytest
import uvicorn
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config
from tests.unit.test_webui_action_dock import _csrf, _login_admin, _seed_in
from omnichest3d import webui
from omnichest3d.webui import forms
from omnichest3d.webui.app import create_app

#: Live's packs.
A_LIBRARY = 11_723


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path, "stl_out")


@pytest.mark.parametrize("ticked", [1_001, A_LIBRARY])
def test_a_selection_of_any_size_is_answered(config, tmp_path, ticked):
    with TestClient(create_app(config)) as client:
        _login_admin(client)
        pack = _seed_in(config, tmp_path, "dragon", "unit-1", "_UNSORTED")
        fields = {
            "ids": list(range(pack, pack + ticked)),
            "category": "Fantasy",
            "csrf_token": _csrf(client.get("/packs").text),
            "back": "/packs",
        }

        answer = client.post("/admin/packs/category/preview", data=fields)

    assert answer.status_code == 200, answer.text[:200]
    assert "Move 1 pack into Fantasy" in answer.text


def test_every_router_reads_a_form_so():
    """One made with a plain APIRouter() would have Starlette's bound again."""
    routers = {
        name: importlib.import_module(f"{webui.__name__}.{name}").router
        for _finder, name, _package in pkgutil.iter_modules(webui.__path__)
        if name.startswith("routes_")
    }
    assert len(routers) > 20
    assert [name for name, router in routers.items() if router.route_class is not forms.FormRoute] == []


def test_the_server_reads_an_address_that_names_a_library_s_packs(config):
    server = uvicorn.Server(forms.server_config(create_app(config), port=0, host="127.0.0.1"))
    running = threading.Thread(target=server.run)
    running.start()
    try:
        until = time.monotonic() + 30
        while not server.started and time.monotonic() < until:
            time.sleep(0.02)
        host, port = server.servers[0].sockets[0].getsockname()
        browser = http.client.HTTPConnection(host, port, timeout=30)
        address = "/login?" + urlencode({"ids": range(10_000, 10_000 + A_LIBRARY)}, doseq=True)
        assert len(address) > 100_000
        browser.request("GET", address)
        answer = browser.getresponse()
        assert answer.status in (200, 303), answer.read()[:200]
        browser.close()
    finally:
        server.should_exit = True
        running.join(30)
