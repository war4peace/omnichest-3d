"""The pre-check page's side of comparing downloads with the library: the
choice an overlapping download waits for, the section for downloads
adding to a pack, and what the Run confirmation and the live log say
about deletions."""

import re
import time
import zipfile
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient

from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning import overlap_choices, pack_sets
from omnichest3d.report.models import NeedsAttentionReason, UnitOutcome
from omnichest3d.report.render import overlap_cell_id
from omnichest3d.webui.app import create_app

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])
BODY = b"solid body " * 300
LEG = b"solid leg " * 250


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


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _library(config):
    """One pack, adopted and indexed - an imported library."""
    folder = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon"
    folder.mkdir(parents=True)
    (folder / "body.stl").write_bytes(BODY)
    reconcile_library(config)
    content_index.index_library(config)


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _wait(client, timeout=10.0):
    deadline = time.time() + timeout
    jobs = client.app.state.pipeline_jobs
    while time.time() < deadline:
        if jobs.current is not None and jobs.current.status != "running":
            return jobs.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def _precheck(client):
    csrf = _csrf(client.get("/admin/import").text)
    client.post("/admin/import/precheck", data={"csrf_token": csrf}, follow_redirects=False)
    job = _wait(client)
    assert job.status == "succeeded", job.error
    return csrf, job.payload


def _choose(client, unit_id, choice, csrf, *, htmx=True):
    return client.post(
        f"/admin/import/units/{unit_id}/overlap",
        data={"csrf_token": csrf, "choice": choice},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


@pytest.fixture
def overlapping(client, config):
    _library(config)
    _zip(config.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG})
    csrf, report = _precheck(client)
    (up,) = report.unit_plans
    assert up.needs_attention_reasons == [NeedsAttentionReason.OVERLAPS_A_PACK]
    return csrf, up


def test_an_overlapping_row_offers_both_choices_and_nothing_is_chosen(client, overlapping):
    page = client.get("/admin/import").text

    assert "<th>Action</th>" in page
    assert f'id="{overlap_cell_id(overlapping[1].unit.unit_id)}"' in page
    assert "Add the new files to “Dragon”" in page
    assert "Import it as its own pack" in page
    assert '<option value="" selected>' in page


def _description(page: str) -> str:
    """The one Attention required row's Description cell."""
    (row,) = [r for r in re.findall(r"<tr>(.*?)</tr>", page, re.S) if "overlap-cell" in r]
    return re.search(r'<td class="report-desc">(.*?)</td>', row, re.S).group(1)


def test_an_overlapping_row_says_how_much_of_it_the_pack_holds_and_links_the_pack(client, config):
    """Asked: the library the pack is in, then how much of the download
    it holds and where, the pack a link to its page. Not the picture
    travelling with it, which any choice takes along, nor the names or
    the files of the same name with different bytes; any other note is
    still said, under it."""
    _library(config)
    _zip(config.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG, "readme.txt": b""})
    (config.stl_dl_path / "Dragon v2.jpg").write_bytes(b"\xff\xd8 a picture")
    _csrf_token, report = _precheck(client)
    (up,) = report.unit_plans
    pack_id = up.content_verdict.pack.pack_id

    assert _description(client.get("/admin/import").text) == (
        "This pack contains some files also found in the library “stl_out”. Pick the appropriate action."
        f'<br>1 of 3 pack files exists in <a href="/packs/{pack_id}" target="_blank" rel="noopener">'
        "_UNSORTED/Dragon</a>."
        "<br>1 empty file not compared."
    )
    # No note names the picture beside it.
    assert not any("Dragon v2.jpg" in note for note in up.notes)


def test_choosing_add_saves_it_and_moves_the_row(client, config, overlapping):
    csrf, up = overlapping

    cell = _choose(client, up.unit.unit_id, "add", csrf)

    assert cell.status_code == 200
    assert '<option value="add" selected>' in cell.text
    assert "The run adds 1 file to “Dragon” and deletes this download." in cell.text
    assert overlap_choices.load(config.config_path)[up.unit.unit_id].choice == "add"
    revised = client.app.state.pipeline_jobs.current.payload
    (plan,) = revised.unit_plans
    assert plan.outcome is UnitOutcome.PLANNED and plan.adds_to.name == "Dragon"
    assert revised.summary.adding_count == 1 and revised.summary.needs_attention_count == 0
    page = client.get("/admin/import").text
    assert "Adding to packs already in the library (1)" in page
    assert "<h4>Attention required" not in page


def test_choosing_nothing_takes_it_back(client, config, overlapping):
    csrf, up = overlapping
    _choose(client, up.unit.unit_id, "import", csrf)

    cell = _choose(client, up.unit.unit_id, "", csrf)

    assert '<option value="" selected>' in cell.text
    assert up.unit.unit_id not in overlap_choices.load(config.config_path)
    (plan,) = client.app.state.pipeline_jobs.current.payload.unit_plans
    assert plan.needs_attention_reasons == [NeedsAttentionReason.OVERLAPS_A_PACK]


def test_import_on_a_taken_name_leaves_it_needing_a_new_name(client, config):
    """Its own pack, under the overlapping pack's own name, is a clash."""
    _library(config)
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "leg.stl": LEG})
    csrf, report = _precheck(client)
    (up,) = report.unit_plans

    _choose(client, up.unit.unit_id, "import", csrf)

    (plan,) = client.app.state.pipeline_jobs.current.payload.unit_plans
    assert plan.needs_attention_reasons == [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT]


# --- imported: its own pack, so a category and tags ---


def _post_cell(client, unit_id, what, csrf, **fields):
    return client.post(
        f"/admin/import/units/{unit_id}/{what}",
        data={"csrf_token": csrf, **fields},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )


def test_choosing_import_brings_the_category_and_tags_boxes_into_the_row(client, config, overlapping):
    """The row stays in Attention required until the page is reloaded, and
    that table has no Category or Tags column - so the boxes come with the
    choice, saved where the Planned row's are."""
    from omnichest3d.planning import pack_categories, pack_tags

    csrf, up = overlapping
    unit_id = up.unit.unit_id

    cell = _choose(client, unit_id, "import", csrf)

    assert 'class="overlap-own-pack"' in cell.text
    assert f'id="category-cell-{unit_id}"' in cell.text and f'id="tags-cell-{unit_id}"' in cell.text
    assert f'action="/admin/import/units/{unit_id}/category"' in cell.text
    assert f'action="/admin/import/units/{unit_id}/tags"' in cell.text

    _post_cell(client, unit_id, "category", csrf, category="Fantasy")
    _post_cell(client, unit_id, "tags", csrf, name="Wyrm")

    assert pack_categories.load(config.config_path) == {unit_id: "Fantasy"}
    assert pack_tags.load(config.config_path) == {unit_id: ["Wyrm"]}
    (plan,) = client.app.state.pipeline_jobs.current.payload.unit_plans
    assert plan.destination.stl_out_path == config.stl_out_path / "Fantasy" / "Dragon v2"


def test_after_a_reload_the_imported_row_is_planned_with_its_choice_under_its_name(
    client, config, overlapping
):
    csrf, up = overlapping
    unit_id = up.unit.unit_id
    _choose(client, unit_id, "import", csrf)
    _post_cell(client, unit_id, "category", csrf, category="Fantasy")

    page = client.get("/admin/import").text
    planned = page.split("<h4>Packs (", 1)[1]

    assert "<h4>Attention required" not in page
    assert 'value="Fantasy"' in planned
    # The choice is still there to change, under the Pack name box, and
    # the row's Category and Tags are its columns - not a second pair.
    assert f'id="{overlap_cell_id(unit_id)}"' in planned
    assert '<option value="import" selected>' in planned
    assert 'name="placed" value="planned"' in planned
    assert 'class="overlap-own-pack"' not in page
    assert page.count(f'id="category-cell-{unit_id}"') == 1


def test_import_on_a_taken_name_brings_no_boxes(client, config):
    """Not a pack yet - its name is taken - so nothing to file or tag
    until it has a new one."""
    _library(config)
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "leg.stl": LEG})
    csrf, report = _precheck(client)
    (up,) = report.unit_plans

    cell = _choose(client, up.unit.unit_id, "import", csrf)

    assert "The run makes this download its own pack." in cell.text
    assert 'class="overlap-own-pack"' not in cell.text


def test_switching_a_planned_row_to_add_turns_its_boxes_into_notes_and_back(client, config, overlapping):
    from omnichest3d.planning import pack_categories

    csrf, up = overlapping
    unit_id = up.unit.unit_id
    _choose(client, unit_id, "import", csrf)

    added = _post_cell(client, unit_id, "overlap", csrf, choice="add", placed="planned")

    assert 'class="overlap-own-pack"' not in added.text
    assert f'id="category-cell-{unit_id}" hx-swap-oob="true"' in added.text
    assert f'id="tags-cell-{unit_id}" hx-swap-oob="true"' in added.text
    assert f'id="technology-cell-{unit_id}" hx-swap-oob="true"' in added.text
    # Category, Tech and Tags each say where its files go instead.
    assert added.text.count("into &ldquo;Dragon&rdquo;") == 3
    # Its files go into a pack: nothing of its own to file or tag.
    assert "Press Prepare again" in _post_cell(client, unit_id, "category", csrf, category="Fantasy").text
    assert pack_categories.load(config.config_path) == {}

    back = _post_cell(client, unit_id, "overlap", csrf, choice="import", placed="planned")

    assert f'action="/admin/import/units/{unit_id}/category"' in back.text
    assert f'action="/admin/import/units/{unit_id}/technology"' in back.text
    assert 'class="overlap-own-pack"' not in back.text


def test_the_run_files_and_tags_an_imported_download(client, config, overlapping):
    import sqlite3

    from omnichest3d.execution.runner import run_batch

    csrf, up = overlapping
    unit_id = up.unit.unit_id
    _choose(client, unit_id, "import", csrf)
    _post_cell(client, unit_id, "category", csrf, category="Fantasy")
    _post_cell(client, unit_id, "tags", csrf, name="Wyrm")

    run_batch(config)

    assert (config.stl_out_path / "Fantasy" / "Dragon v2" / "leg.stl").read_bytes() == LEG
    conn = sqlite3.connect(config.config_path / "omnichest3d.db")
    try:
        tags = conn.execute(
            "SELECT t.name FROM pack_tags pt JOIN tags t ON t.id = pt.tag_id JOIN packs p ON p.id = pt.pack_id "
            "WHERE p.display_name = 'Dragon v2'"
        ).fetchall()
    finally:
        conn.close()
    assert tags == [("Wyrm",)]


def test_add_is_refused_for_a_download_in_a_pack_set(client, config, overlapping):
    csrf, up = overlapping
    pack_sets.set_for(config.config_path, unit_id=up.unit.unit_id, name="Dragons", source_name="Dragon v2")
    csrf, report = _precheck(client)

    cell = _choose(client, up.unit.unit_id, "add", csrf)

    assert "which makes a new pack" in cell.text
    assert up.unit.unit_id not in overlap_choices.load(config.config_path)


@pytest.fixture
def overlapping_in_a_set(client, config):
    """The League Miniatures report's shape: an archive that overlaps a
    pack, and a picture of it the scan could not pair, put in one pack
    set by hand - held, because the archive waits for a choice."""
    from PIL import Image

    _library(config)
    _zip(config.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG})
    Image.new("RGB", (40, 30), (200, 30, 30)).save(config.stl_dl_path / "render.jpg")
    csrf, report = _precheck(client)
    ids = {up.unit.display_name: up.unit.unit_id for up in report.unit_plans}
    for name, unit_id in ids.items():
        pack_sets.set_for(config.config_path, unit_id=unit_id, name="Dragon v2", source_name=name)
    csrf, report = _precheck(client)
    (held,) = report.pack_sets
    assert not held.ready and "Shares files with a pack" in held.blocked_by[0].why
    return csrf, ids


def test_an_overlap_choice_is_what_its_pack_set_was_waiting_for(client, config, overlapping_in_a_set):
    """The choice used to reach its own row and not the set, which went
    on saying "held - the set is waiting for this file" on every reload
    until the next pre-check."""
    csrf, ids = overlapping_in_a_set

    resp = _choose(client, ids["Dragon v2"], "import", csrf)

    # The picture leaves Attention required for the set it is the cover
    # of, so the whole report comes back.
    assert resp.headers["HX-Retarget"] == "#precheck-report"
    assert "Ready: the run will build this pack" in resp.text
    assert "The set is waiting for this download" not in resp.text
    report = client.app.state.pipeline_jobs.current.payload
    assert all(up.outcome is UnitOutcome.PLANNED for up in report.unit_plans)
    page = client.get("/admin/import").text
    assert "Ready: the run will build this pack" in page
    assert "the set is waiting for this file" not in page


def test_a_cover_in_a_set_is_listed_as_the_cover_and_not_as_a_folder(client, overlapping_in_a_set):
    page = client.get("/admin/import").text

    assert "render.jpg &rarr; the pack&rsquo;s cover" in page
    assert "render.jpg &rarr; render.jpg/" not in page
    # And its row says what it is, not "Manual action required" - which
    # the reasons legend above still says of the reason in general.
    row = next(r for r in page.split("<tr>") if "render.jpg</td>" in r)
    assert "the cover of the pack set “Dragon v2”" in row
    assert "Manual action required" not in row


def test_a_choice_for_a_row_that_does_not_overlap_is_answered_in_the_cell(client, config):
    _zip(config.stl_dl_path / "Wyvern.zip", {"body.stl": BODY})
    csrf, report = _precheck(client)
    (up,) = report.unit_plans

    cell = _choose(client, up.unit.unit_id, "add", csrf)

    assert "Prepare's list is gone" in cell.text


def test_the_live_log_says_what_the_run_deleted(client, config):
    _library(config)
    _zip(config.stl_dl_path / "Dragon again.zip", {"body.stl": BODY})
    csrf, _report = _precheck(client)  # Run… waits for it

    client.post(
        "/admin/import/run",
        data={"csrf_token": csrf, "downloads_finished": "yes"},
        follow_redirects=False,
    )
    job = _wait(client)

    assert job.status == "succeeded", job.error
    assert any(
        line == "Deleted Dragon again - every file of it is already in the pack “Dragon”"
        for line in job.progress.log_lines
    )
    assert not (config.stl_dl_path / "Dragon again.zip").exists()


def test_the_already_in_library_section_says_a_run_deletes_them(client, config):
    _library(config)
    _zip(config.stl_dl_path / "Dragon again.zip", {"body.stl": BODY})
    _precheck(client)

    page = client.get("/admin/import").text

    assert "deletes the download only when all of them are the same" in page


# --- a genuine clash, renamed in the row ---


def _name(client, unit_id, name, csrf, *, htmx=True, reset=False):
    data = {"csrf_token": csrf, "new_name": name}
    if reset:
        data["reset"] = "1"
    return client.post(
        f"/admin/import/units/{unit_id}/name",
        data=data,
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


@pytest.fixture
def clash(client, config):
    """The Hornboy case: a pack of the name that holds none of it."""
    folder = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Hornboy"
    folder.mkdir(parents=True)
    (folder / "Hornboy.3mf").write_bytes(b"a 3mf " * 400)
    reconcile_library(config)
    content_index.index_library(config)
    _zip(config.stl_dl_path / "Hornboy@vox_pro_3D.zip", {"Cigarette.stl": BODY})
    csrf, report = _precheck(client)
    (up,) = report.unit_plans
    assert up.needs_attention_reasons == [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT]
    return csrf, up


def test_a_clash_row_carries_the_pack_name_cell_filled_with_its_name(client, clash):
    page = client.get("/admin/import").text

    attention = page[page.index("<h4>Attention required"):]
    assert "<th>Action</th>" in attention
    assert f'id="name-input-{clash[1].unit.unit_id}"' in attention
    assert 'value="Hornboy"' in attention


def test_a_clash_renamed_to_a_free_name_is_planned_under_it(client, config, clash):
    csrf, up = clash

    cell = _name(client, up.unit.unit_id, "Hornboy vse_pro", csrf)

    assert "No pack has this name, so the run makes it a pack under it." in cell.text
    report = client.app.state.pipeline_jobs.current.payload
    (plan,) = report.unit_plans
    assert plan.outcome is UnitOutcome.PLANNED
    assert plan.destination.stl_tmp_folder_name == "Hornboy vse_pro" and plan.destination.hand_set
    assert not any("the name is taken" in note for note in plan.notes)
    assert report.summary.planned_count == 1 and report.summary.needs_attention_count == 0


def test_a_name_another_pack_has_too_is_refused_and_not_stored(client, config, clash):
    from omnichest3d.planning import name_overrides

    csrf, up = clash
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Hornboy 2").mkdir()

    cell = _name(client, up.unit.unit_id, "Hornboy 2", csrf)

    assert "“Hornboy 2” is a pack in _UNSORTED too. Choose a name no pack has" in cell.text
    assert 'value="Hornboy 2"' in cell.text  # kept in the box to be corrected
    assert name_overrides.load(config.config_path) == {}
    (plan,) = client.app.state.pipeline_jobs.current.payload.unit_plans
    assert plan.needs_attention_reasons == [NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT]


def test_typing_the_taken_name_again_is_refused_too(client, clash):
    csrf, up = clash

    cell = _name(client, up.unit.unit_id, "Hornboy", csrf)

    assert "Choose a name no pack has" in cell.text


def test_without_javascript_the_refusal_comes_back_in_the_row(client, config, clash):
    csrf, up = clash
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Hornboy 2").mkdir()

    response = _name(client, up.unit.unit_id, "Hornboy 2", csrf, htmx=False)
    page = client.get(response.headers["location"]).text

    attention = page[page.index("<h4>Attention required"):]
    assert "Choose a name no pack has" in attention


def test_the_run_makes_the_renamed_clash_a_pack_and_leaves_the_other_alone(client, config, clash):
    from omnichest3d.execution.runner import run_batch

    csrf, up = clash
    _name(client, up.unit.unit_id, "Hornboy vse_pro", csrf)

    run_batch(config)

    renamed = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Hornboy vse_pro"
    assert (renamed / "Cigarette.stl").read_bytes() == BODY
    assert sorted(p.name for p in (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Hornboy").iterdir()) == [
        "Hornboy.3mf"
    ]


def test_no_other_attention_row_takes_a_name(client, config, overlapping):
    """An overlap is fixed by a choice, not a name (exactly the clash,
    and nothing else)."""
    csrf, up = overlapping

    cell = _name(client, up.unit.unit_id, "Anything", csrf)

    assert "Prepare's list is gone" in cell.text
