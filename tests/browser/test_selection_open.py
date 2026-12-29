"""Opening the ticked models from the pack page's bar, in a real browser
(architecture.md, "The helper relay").

The bar's Open… menu is the same kind of floating panel as a row's, and
the rules of a row's menu have to hold for it too: one menu at a time, gone on a choice, a
click elsewhere or Escape, and hanging where it can be read. What only a
browser can show is that the menu is fetched WITH the ticks that are not
on screen - htmx never fires a submit, so they have to be in the form
already.

A helper is paired through the real API and waits in a thread, reporting
real slicers by their names.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import httpx
import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import pairing, routes_library

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

API = "/api/helper/v1"

# Slicers as a helper reports them.
SLICERS = [
    {"id": "prusaslicer", "name": "PrusaSlicer", "version": "2.9.6", "technologies": ["fdm"],
     "formats": ["stl", "3mf", "obj", "step", "stp"]},
    {"id": "cura", "name": "UltiMaker Cura", "version": "5.13.0", "technologies": ["fdm"],
     "formats": ["stl", "3mf", "obj"]},
    {"id": "chitubox", "name": "CHITUBOX", "version": "1.9.5", "technologies": ["resin"], "formats": ["stl", "obj"]},
    {"id": "lychee", "name": "Lychee Slicer", "version": "7.6.6.0", "technologies": ["resin"],
     "formats": ["stl", "obj"]},
    {"id": "orcaslicer", "name": "OrcaSlicer", "version": "2.4.3.0", "technologies": ["fdm"],
     "formats": ["stl", "3mf", "obj", "step", "stp", "amf"]},
]

_KIT = [f"a/part {n:02}.stl" for n in range(1, 7)] + [f"b/part {n:02}.stl" for n in range(7, 12)] + ["b/plate.3mf"]


def _pack(config, name: str, files: list[str]) -> tuple[int, dict[str, int]]:
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / "Category" / name
    for rel in files:
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    return pack_id, models


class _Helper:
    """A helper paired to the account through the real API, waiting in a
    thread and answering every request with success. `state` is what it
    says of itself beside, or in place of, what is below."""

    def __init__(self, base: str, config, *, computer: str = "WORKSHOP-PC", account: str = "owner", **state):
        self.client = httpx.Client(base_url=base, timeout=60.0)
        started = self.client.post(f"{API}/pairings", json={"computer_name": computer}).json()
        conn = library_db.connect(config.config_path)
        owner = library_db.get_user_id_by_name(conn, account)
        assert library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), owner)
        conn.close()
        paid = self.client.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]}).json()
        self.auth = {"Authorization": f"Bearer {paid['api_key']}"}
        self.state = {
            "helper": {"version": "0.1.0", "platform": "windows",
                       "kinds": ["open", "identify", "open_folder", "open_models", "show_file"]},
            "slicers": SLICERS,
            "libraries": [{"root": str(config.stl_out_path)}],
            **state,
        }
        self.handled: list[dict] = []
        self.stopping = threading.Event()
        self.waiting = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self.waiting.wait(10), "the helper never started waiting"

    def _run(self) -> None:
        while not self.stopping.is_set():
            self.waiting.set()
            try:
                resp = self.client.post(f"{API}/wait", json=self.state, headers=self.auth)
            except httpx.HTTPError:
                time.sleep(0.2)
                continue
            if resp.status_code != 200:
                time.sleep(0.2)
                continue
            for request in resp.json()["requests"]:
                self.handled.append(request)
                self.client.post(f"{API}/requests/{request['id']}/result", json={"ok": True}, headers=self.auth)

    def stop(self) -> None:
        self.stopping.set()


@pytest.fixture
def paired(browser, tmp_path, monkeypatch):
    monkeypatch.setattr(routes_library, "MODEL_PAGE_SIZE", 3)
    config = _config(tmp_path)
    kit, models = _pack(config, "Kit", _KIT)
    base, stop = _serve(config)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    helper = _Helper(base, config)
    yield {"page": page, "base": base, "kit": kit, "models": models, "helper": helper}
    helper.stop()
    page.close()
    stop()


def _box(page, model_id):
    return page.locator(f'input.model-select[value="{model_id}"]')


def _bar_menu(page):
    return page.locator(".selection-bar .open-pop")


def _open_bar_menu(page):
    page.click(".selection-bar .selection-open")
    expect(_bar_menu(page)).to_be_visible()


def test_the_bars_menu_opens_every_tick_even_those_off_screen(paired):
    page, base, kit, models, helper = (paired[k] for k in ("page", "base", "kit", "models", "helper"))
    page.goto(f"{base}/packs/{kit}?folder=a")
    _box(page, models["a/part 02.stl"]).check()
    page.goto(f"{base}/packs/{kit}?folder=b")
    _box(page, models["b/part 09.stl"]).check()

    _open_bar_menu(page)
    menu = _bar_menu(page)
    expect(menu).to_contain_text("Open 2 models on WORKSHOP-PC")
    names = menu.locator(".open-choice").all_inner_texts()
    assert names == ["PrusaSlicer 2.9.6", "UltiMaker Cura 5.13.0", "CHITUBOX 1.9.5",
                     "Lychee Slicer 7.6.6.0", "OrcaSlicer 2.4.3.0"]
    expect(page.locator(".selection-bar .selection-open")).to_have_class("selection-open active")

    menu.locator('.open-choice:text-is("UltiMaker Cura 5.13.0")').click()
    expect(page.locator("#open-status")).to_contain_text("Opened 2 models in UltiMaker Cura on WORKSHOP-PC.")
    expect(_bar_menu(page)).to_have_count(0)
    job = helper.handled[-1]
    assert job["kind"] == "open_models" and job["slicer"] == "cura"
    assert [m["path"][-1] for m in job["models"]] == ["part 02.stl", "part 09.stl"]
    # Opening does not spend the selection.
    assert page.locator(".selection-bar [data-selection-count]").inner_text() == "2"


def test_a_3mf_among_the_ticks_leaves_the_slicers_that_read_it(paired):
    page, base, kit, models = (paired[k] for k in ("page", "base", "kit", "models"))
    page.goto(f"{base}/packs/{kit}?folder=b")
    _box(page, models["b/part 07.stl"]).check()
    _box(page, models["b/plate.3mf"]).check()
    _open_bar_menu(page)
    assert _bar_menu(page).locator(".open-choice").all_inner_texts() == [
        "PrusaSlicer 2.9.6", "UltiMaker Cura 5.13.0", "OrcaSlicer 2.4.3.0",
    ]


def test_one_menu_at_a_time_and_every_way_to_close_it(paired):
    page, base, kit, models = (paired[k] for k in ("page", "base", "kit", "models"))
    page.goto(f"{base}/packs/{kit}?folder=a")
    _box(page, models["a/part 01.stl"]).check()

    # The bar's menu, then a row's: the row's replaces it.
    _open_bar_menu(page)
    page.locator(f"#model-{models['a/part 03.stl']} a.row-open").click()
    expect(page.locator(f"#model-{models['a/part 03.stl']} .open-pop")).to_be_visible()
    expect(_bar_menu(page)).to_have_count(0)
    # And the other way round.
    _open_bar_menu(page)
    expect(page.locator(".model-list .open-pop")).to_have_count(0)
    assert page.locator(".open-pop").count() == 1

    page.keyboard.press("Escape")
    expect(_bar_menu(page)).to_have_count(0)
    expect(page.locator(".selection-bar .selection-open")).to_have_class("selection-open")

    # A second press on its own button closes it rather than asking again.
    _open_bar_menu(page)
    page.click(".selection-bar .selection-open")
    expect(_bar_menu(page)).to_have_count(0)

    # A tick is a click elsewhere: the menu was drawn for the old ticks.
    _open_bar_menu(page)
    _box(page, models["a/part 02.stl"]).check()
    expect(_bar_menu(page)).to_have_count(0)
    _open_bar_menu(page)
    expect(_bar_menu(page)).to_contain_text("Open 2 models on WORKSHOP-PC")


def test_the_menu_hangs_inside_the_page(paired):
    page, base, kit, models = (paired[k] for k in ("page", "base", "kit", "models"))
    for width in (1280, 400):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"{base}/packs/{kit}?folder=a")
        _box(page, models["a/part 01.stl"]).check()
        _open_bar_menu(page)
        box = _bar_menu(page).bounding_box()
        button = page.locator(".selection-bar .selection-open").bounding_box()
        assert box["x"] >= 0, (width, box)
        assert box["y"] >= button["y"] + button["height"], (width, box, button)
        if width > 720:
            # Under its own button, not somewhere else on the page.
            assert abs(box["x"] - button["x"]) < 2, (width, box, button)
        else:
            # On a phone, under the bar's left edge: all of it on the screen.
            bar = page.locator(".selection-bar").bounding_box()
            assert abs(box["x"] - bar["x"]) < 2 and box["x"] + box["width"] <= width, (width, box, bar)
        page.keyboard.press("Escape")
        page.click(".selection-bar [data-selection-clear]")


def test_open_stops_at_ten_and_says_why(paired):
    page, base, kit, models = (paired[k] for k in ("page", "base", "kit", "models"))
    page.goto(f"{base}/packs/{kit}")
    for _ in range(20):
        if page.locator("input.model-select").count() >= len(_KIT):
            break
        page.mouse.wheel(0, 2000)
        page.wait_for_timeout(150)
    stls = [path for path in _KIT if path.endswith(".stl")]
    for path in stls[:10]:
        _box(page, models[path]).check()
    open_button = page.locator(".selection-bar .selection-open")
    expect(open_button).to_be_enabled()
    note = page.locator('.selection-bar [data-selection-over="10"]')
    expect(note).to_be_hidden()

    _box(page, models[stls[10]]).check()
    expect(open_button).to_be_disabled()
    expect(note).to_be_visible()
    expect(note).to_have_text("Open takes up to 10 at a time.")
    # The ZIP still takes them.
    expect(page.locator('.selection-bar button:has-text("Download selected")')).to_be_enabled()


def test_its_folder_shows_the_file_and_closes_the_menu(paired):
    """A row's Its folder is a choice like a slicer: the menu shuts once
    it is made, and the answer lands in the page's one status area. For
    a corrupted model it is the only one."""
    page, base, kit, models, helper = (paired[k] for k in ("page", "base", "kit", "models", "helper"))
    part = models["a/part 02.stl"]
    page.goto(f"{base}/packs/{kit}?folder=a")
    page.locator(f"#model-{part} a.row-open").click()
    menu = page.locator(f"#model-{part} .open-pop")
    expect(menu).to_be_visible()
    choices = menu.locator("button.open-choice")
    expect(choices.last).to_have_text("Its folder")
    choices.last.click()
    expect(page.locator(".open-pop")).to_have_count(0)
    expect(page.locator("#open-status")).to_contain_text("Opened the folder of part 02.stl on WORKSHOP-PC.")
    assert [request["kind"] for request in helper.handled] == ["show_file"]
    assert helper.handled[0]["path"][-2:] == ["a", "part 02.stl"]



def test_open_folder_opens_the_folder_the_page_has_walked_into(paired):
    """Open folder sits above the list and a folder click swaps only the
    list, so the folder it opens has to ride in the list. Walked into by a
    click, as a reader does, not typed into the address: the swap is what
    has to carry it. Back at the top, the pack's own."""
    page, base, kit, helper = (paired[k] for k in ("page", "base", "kit", "helper"))
    page.goto(f"{base}/packs/{kit}")
    open_folder = page.locator(".pack-actions button", has_text="Open folder")
    page.locator(".folder-children a", has_text="b").click()
    expect(page.locator(".crumb-current")).to_have_text("b")
    open_folder.click()
    expect(page.locator("#folder-status")).to_contain_text("Opened b in Explorer on WORKSHOP-PC.")
    assert [request["kind"] for request in helper.handled] == ["open_folder"]
    assert helper.handled[0]["path"][-2:] == ["Kit", "b"]

    page.locator(".folder-crumbs a", has_text="All folders").click()
    expect(page.locator(".folder-children")).to_be_visible()
    open_folder.click()
    expect(page.locator("#folder-status")).to_contain_text("Opened Kit in Explorer on WORKSHOP-PC.")
    assert helper.handled[1]["path"][-1] == "Kit"
