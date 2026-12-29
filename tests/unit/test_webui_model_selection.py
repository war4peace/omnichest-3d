"""The pack page's selection (architecture.md, "A selection"): a tick on every
model row, the bar above the list that says what the ticks are for, and
the markup the browser's script (base.html) relies on.

What the ticks DO is tested with the routes they feed:
test_webui_downloads.py for the ZIP. That the browser keeps them across
searches, folders and scrolling is tests/browser/test_model_selection.py.
"""

import io
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import routes_library
from omnichest3d.webui.app import create_app

HTMX = {"HX-Request": "true"}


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
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/setup").text).group(1)
        c.post(
            "/setup",
            data={
                "display_name": "owner",
                "password": "testpass123",
                "confirm_password": "testpass123",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        yield c


def _seed_pack(config, name="variant pack", files=("variant-a/model.stl", "variant-b/model.stl")):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / name
    for rel in files:
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"content of {rel}".encode())
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    return pack_id, models


def _tick(html: str, model_id: int) -> bool:
    """Whether the page carries this model's box, joined to the bar's form."""
    return bool(
        re.search(
            r'<input class="model-select" type="checkbox" form="model-selection" name="ids"\s+'
            rf'value="{model_id}"',
            html,
        )
    )


def test_every_way_a_row_is_drawn_carries_its_tick(client, config, monkeypatch):
    """A row reaches the page five ways, and a row that came without its
    box could not be ticked - or, worse, would drop out of the selection's
    count of what is on screen."""
    monkeypatch.setattr(routes_library, "MODEL_PAGE_SIZE", 1)
    pack_id, models = _seed_pack(config)
    first, second = models["variant-a/model.stl"], models["variant-b/model.stl"]

    assert _tick(client.get(f"/packs/{pack_id}").text, first)
    assert _tick(client.get(f"/packs/{pack_id}", params={"page": 2, "chunk": 1}).text, second)
    assert _tick(client.get(f"/packs/{pack_id}", params={"q": "variant-b"}, headers=HTMX).text, second)
    assert _tick(client.get(f"/packs/{pack_id}/models/{first}/edit").text, first)
    assert _tick(client.get(f"/packs/{pack_id}/models/{first}/open-menu").text, first)


def test_the_bar_is_drawn_once_above_the_list_and_never_swapped(client, config, monkeypatch):
    """The bar holds nothing the server knows - the browser keeps the
    ticks - so a swap that carried a second copy would only reset it."""
    monkeypatch.setattr(routes_library, "MODEL_PAGE_SIZE", 1)
    pack_id, models = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text

    assert page.count('id="model-selection"') == 1
    assert page.index('id="model-selection"') < page.index('id="pack-models"')
    assert f'data-selection="omnichest.models.{pack_id}"' in page
    first = models["variant-a/model.stl"]
    for swap in (
        client.get(f"/packs/{pack_id}", params={"q": "variant"}, headers=HTMX),
        client.get(f"/packs/{pack_id}", params={"folder": "variant-a"}, headers=HTMX),
        client.get(f"/packs/{pack_id}", params={"page": 2, "chunk": 1}),
        client.get(f"/packs/{pack_id}/models/{first}/edit"),
    ):
        assert swap.status_code == 200
        # The models' bar only: the folder list's own selection is inside
        # the swap on purpose, drawn with the folders it ticks.
        assert 'data-selection="omnichest.models.' not in swap.text
        assert 'id="model-selection"' not in swap.text


def test_each_pack_keeps_its_own_selection(client, config):
    one, _ = _seed_pack(config, "one")
    two, _ = _seed_pack(config, "two")
    assert 'data-selection="omnichest.models.' + str(one) + '"' in client.get(f"/packs/{one}").text
    assert 'data-selection="omnichest.models.' + str(two) + '"' in client.get(f"/packs/{two}").text


def test_there_is_no_tick_all(client, config):
    """One tick per model."""
    pack_id, _ = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    head = page[page.index("<thead>") : page.index("</thead>")]
    assert "checkbox" not in head


def test_the_sentinel_still_spans_the_whole_row(client, config, monkeypatch):
    """The tick column made the table one wider; a sentinel spanning one
    column fewer would leave a gap at the end of the table."""
    monkeypatch.setattr(routes_library, "MODEL_PAGE_SIZE", 1)
    pack_id, _ = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    head = page[page.index("<thead>") : page.index("</thead>")]
    colspan = int(re.search(r'<tr class="scroll-more-row">\s*<td colspan="(\d+)"', page).group(1))
    assert colspan == len(re.findall(r"<th[\s>]", head)) == 8


def test_without_javascript_the_bar_says_what_its_buttons_act_on(client, config):
    pack_id, _ = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    assert '<span class="meta needs-no-script">The buttons act on the models selected on this page.</span>' in page


def test_the_bars_form_and_the_ticks_make_the_download_route_answer(client, config):
    """Built from the page's own markup, so a renamed field or a moved
    route fails here rather than in somebody's browser."""
    pack_id, models = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    form = re.search(r'<form id="model-selection"[^>]*>', page).group(0)
    assert 'method="get"' in form
    action = re.search(r'action="([^"]+)"', form).group(1)
    name = re.search(r'<input class="model-select" type="checkbox" form="model-selection" name="([^"]+)"', page)

    ticked = models["variant-b/model.stl"]
    r = client.get(action, params={name.group(1): [ticked]})

    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["variant pack/variant-b/model.stl"]


def test_the_download_button_waits_for_a_tick_and_stops_at_the_cap(client, config):
    pack_id, _ = _seed_pack(config)
    page = client.get(f"/packs/{pack_id}").text
    button = re.search(r'<button type="submit" class="button"[^>]*>Download selected \(\.zip\)</button>', page)
    assert button
    assert 'data-selection-min="1"' in button.group(0)
    assert 'data-selection-max="200"' in button.group(0)
    assert 'data-selection-over="200"' in page
