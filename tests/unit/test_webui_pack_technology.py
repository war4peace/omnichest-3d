"""The two WebUI controls of a print technology: the pre-check's Tech
cell, which saves itself, and the dock's Change technology..., which sets
one pack's print technology or many at once."""

import re
import time
import zipfile
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning import pack_sets, pack_technologies
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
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


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        r = c.get("/setup")
        c.post(
            "/setup",
            data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
                  "csrf_token": _csrf(r.text)},
            follow_redirects=False,
        )
        yield c


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _precheck(client):
    csrf = _csrf(client.get("/admin/import").text)
    client.post("/admin/import/precheck", data={"csrf_token": csrf}, follow_redirects=False)
    jobs = client.app.state.pipeline_jobs
    deadline = time.time() + 10
    while time.time() < deadline:
        if jobs.current is not None and jobs.current.status != "running":
            break
        time.sleep(0.02)
    assert jobs.current.status == "succeeded", jobs.current.error
    return csrf, jobs.current.payload


def _post(client, url, csrf, *, htmx=True, **fields):
    return client.post(
        url,
        data={"csrf_token": csrf, **fields},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def _ids(report):
    return {up.unit.display_name: up.unit.unit_id for up in report.unit_plans}


# --- the Tech cell -------------------------------------------------------------


def test_the_cell_saves_a_choice_and_comes_back_with_it(client, config):
    _zip(config.stl_dl_path / "Dragon.zip", {"Presupported/body.stl": b"solid"})
    csrf, report = _precheck(client)
    unit_id = _ids(report)["Dragon"]
    page = client.get("/admin/import").text
    assert "<th>Category</th><th>Tech</th><th>Tags</th>" in page
    assert '<option value="resin" selected>Resin</option>' in page

    r = _post(client, f"/admin/import/units/{unit_id}/technology", csrf, technology="none")

    assert r.status_code == 200
    assert f'id="technology-cell-{unit_id}"' in r.text
    assert '<option value="none" selected>None</option>' in r.text
    assert "is-chosen" in r.text
    assert pack_technologies.load(config.config_path) == {unit_id: "none"}
    # The report in the job slot says so too, which is what a reload and
    # a run pressed without another pre-check both read.
    (up,) = client.app.state.pipeline_jobs.current.payload.unit_plans
    assert up.technology is None
    assert '<option value="none" selected>None</option>' in client.get("/admin/import").text

    # Choosing what the files say takes the choice back.
    back = _post(client, f"/admin/import/units/{unit_id}/technology", csrf, technology="resin")
    assert "is-chosen" not in back.text
    assert pack_technologies.load(config.config_path) == {}


def test_without_javascript_the_cell_posts_and_returns_to_the_page(client, config):
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": b"solid"})
    csrf, report = _precheck(client)
    unit_id = _ids(report)["Dragon"]

    r = _post(client, f"/admin/import/units/{unit_id}/technology", csrf, htmx=False, technology="fdm")

    assert r.status_code == 303
    assert r.headers["location"] == "/admin/import"
    assert pack_technologies.load(config.config_path) == {unit_id: "fdm"}


def test_a_value_the_cell_does_not_offer_is_refused(client, config):
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": b"solid"})
    csrf, report = _precheck(client)

    r = _post(client, f"/admin/import/units/{_ids(report)['Dragon']}/technology", csrf, technology="both")

    assert r.status_code == 400
    assert pack_technologies.load(config.config_path) == {}


def test_a_unit_that_becomes_no_pack_has_nothing_to_choose(client, config):
    """An orphan, a unit no pre-check knows, and a member of a set that
    merges, whose pack's technology is chosen on the set's row."""
    (config.stl_dl_path / "notes.txt").write_bytes(b"hello")
    _zip(config.stl_dl_path / "Doom Shaper - PRE supported.zip", {"body.stl": b"solid"})
    _zip(config.stl_dl_path / "Doom Shaper - Unsupported.zip", {"body.stl": b"solid x"})
    csrf, report = _precheck(client)
    ids = _ids(report)
    for name in ("Doom Shaper - PRE supported", "Doom Shaper - Unsupported"):
        pack_sets.set_for(config.config_path, unit_id=ids[name], name="Doom Shaper", source_name=name)
    csrf, report = _precheck(client)

    orphan_id = next(unit_id for name, unit_id in ids.items() if name.startswith("notes"))
    orphan = _post(client, f"/admin/import/units/{orphan_id}/technology", csrf, technology="fdm")
    unknown = _post(client, "/admin/import/units/nothing/technology", csrf, technology="fdm")
    member = _post(
        client, f"/admin/import/units/{ids['Doom Shaper - Unsupported']}/technology", csrf, technology="fdm"
    )

    assert "Press Prepare again" in orphan.text
    assert "Press Prepare again" in unknown.text
    assert "with its pack set" in member.text
    assert pack_technologies.load(config.config_path) == {}


def test_the_set_s_cell_saves_against_the_set(client, config):
    _zip(config.stl_dl_path / "Doom Shaper - PRE supported.zip", {"body.stl": b"solid"})
    _zip(config.stl_dl_path / "Doom Shaper - Unsupported.zip", {"body.stl": b"solid x"})
    csrf, report = _precheck(client)
    for name, unit_id in _ids(report).items():
        pack_sets.set_for(config.config_path, unit_id=unit_id, name="Doom Shaper", source_name=name)
    csrf, report = _precheck(client)
    (plan,) = report.pack_sets
    assert plan.technology == "resin"

    r = _post(client, "/admin/import/pack-sets/technology", csrf, set_name="Doom Shaper", technology="fdm")

    assert r.status_code == 200
    assert '<option value="fdm" selected>FDM</option>' in r.text
    assert pack_sets.technologies(config.config_path) == {"Doom Shaper": "fdm"}
    (plan,) = client.app.state.pipeline_jobs.current.payload.pack_sets
    assert plan.technology == "fdm"
    gone = _post(client, "/admin/import/pack-sets/technology", csrf, set_name="Nobody", technology="fdm")
    assert "Press Prepare again" in gone.text


def test_without_the_csrf_token_nothing_is_saved(client, config):
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": b"solid"})
    _csrf_token, report = _precheck(client)

    r = _post(client, f"/admin/import/units/{_ids(report)['Dragon']}/technology", "wrong", technology="fdm")

    assert r.status_code in (400, 403)
    assert pack_technologies.load(config.config_path) == {}


# --- Change technology... -------------------------------------------------------------


def _seed(config, name, technology=None):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = config.stl_out_path / "_UNSORTED" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid x\nendsolid x\n")
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive", sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest), print_technology=technology)
    conn.close()
    return pack_id


def _technology_of(config, pack_id):
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute("SELECT print_technology FROM packs WHERE id = ?", (pack_id,)).fetchone()[0]
    finally:
        conn.close()


def _change(client, pack_ids, technology, back="/packs"):
    page = client.get("/admin/packs/technology", params={"ids": pack_ids})
    return client.post(
        "/admin/packs/technology",
        data={"ids": pack_ids, "technology": technology, "back": back, "csrf_token": _csrf(page.text)},
        follow_redirects=False,
    )


def test_the_dock_has_the_button_between_change_category_and_rename(client, config):
    _seed(config, "Dragon")

    dock = client.get("/packs").text

    category = dock.index('formaction="/admin/packs/category"')
    technology = dock.index('formaction="/admin/packs/technology"')
    rename = dock.index('formaction="/packs/rename/queue"')
    assert category < technology < rename
    button = re.search(r'<button[^>]*formaction="/admin/packs/technology"[^>]*>', dock).group(0)
    # The pack's row, not its folder: a library that cannot be written
    # does not grey it, as it greys Change category... and Rename...
    assert "data-selection-writes" not in button
    assert "Change technology&hellip;" in dock


def test_the_page_lists_the_packs_with_their_technology(client, config):
    dragon = _seed(config, "Dragon", "resin")
    wyvern = _seed(config, "Wyvern", "both")

    page = client.get("/admin/packs/technology", params={"ids": [dragon, wyvern]}).text

    assert "Change the technology of 2 packs" in page
    assert re.search(r"Dragon</a></td>\s*<td>_UNSORTED</td>\s*<td><span class=\"badge badge-resin\">resin", page)
    # Both shows as Both, and can be set to any of the three.
    assert '<span class="badge badge-resin">resin</span><span class="badge badge-fdm">fdm</span>' in page
    assert re.findall(r'name="technology" value="(\w+)"', page) == ["resin", "fdm", "none"]


def test_changing_a_selection_sets_every_pack_and_spends_it(client, config):
    """Every dock action's completion path spends the selection, and
    test_every_dock_action_is_one_whose_completion_spends_the_selection
    holds this one to it."""
    packs = [_seed(config, name, tech) for name, tech in (("Dragon", "resin"), ("Wyvern", None), ("Gorgon", "both"))]
    untouched = _seed(config, "Basilisk", "resin")

    r = _change(client, packs, "fdm", back="/packs?q=dragon")

    assert r.status_code == 303
    assert r.headers["location"].startswith("/packs?q=dragon")
    assert "selection=clear" in r.headers["location"]
    assert [_technology_of(config, pack_id) for pack_id in packs] == ["fdm", "fdm", "fdm"]
    assert _technology_of(config, untouched) == "resin"

    _change(client, packs[:2], "none")
    assert [_technology_of(config, pack_id) for pack_id in packs] == [None, None, "fdm"]
    _change(client, packs[1:], "resin")
    assert [_technology_of(config, pack_id) for pack_id in packs] == [None, "resin", "resin"]


def test_a_model_s_own_technology_is_left_alone(client, config):
    pack_id = _seed(config, "Dragon")
    conn = library_db.connect(config.config_path)
    (model_id,) = conn.execute("SELECT id FROM models WHERE pack_id = ?", (pack_id,)).fetchone()
    library_db.set_model_print_technology(conn, model_id, "resin")
    conn.close()

    _change(client, [pack_id], "fdm")

    conn = library_db.connect(config.config_path)
    assert conn.execute("SELECT print_technology FROM models WHERE id = ?", (model_id,)).fetchone()[0] == "resin"
    conn.close()


def test_a_pack_that_has_gone_is_handed_back_as_stale(client, config):
    dragon = _seed(config, "Dragon")

    page = client.get("/admin/packs/technology", params={"ids": [dragon, 999]}).text

    assert 'data-selection-stale="999"' in page
    assert "Change the technology of 1 pack" in page
    assert _change(client, [dragon, 999], "fdm").status_code == 303
    assert _technology_of(config, dragon) == "fdm"


def test_a_value_the_page_does_not_offer_is_refused(client, config):
    dragon = _seed(config, "Dragon", "resin")

    assert _change(client, [dragon], "both").status_code == 400
    assert _technology_of(config, dragon) == "resin"


def test_a_viewer_can_neither_open_it_nor_post_it(client, config):
    dragon = _seed(config, "Dragon", "resin")
    token = _csrf(client.get("/admin/packs/technology", params={"ids": [dragon]}).text)
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(login.text)})
    token = _csrf(client.get("/packs").text)

    assert 'formaction="/admin/packs/technology"' not in client.get("/packs").text
    assert client.get("/admin/packs/technology", params={"ids": [dragon]}, follow_redirects=False).status_code in (
        303,
        403,
    )
    r = client.post(
        "/admin/packs/technology",
        data={"ids": [dragon], "technology": "fdm", "back": "/packs", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code in (303, 403)
    assert _technology_of(config, dragon) == "resin"
