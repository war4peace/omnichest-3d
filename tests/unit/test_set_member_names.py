"""Two downloads in one pack set that get one name, and a download held
because another one has its name.

`husk+Red+AMS.3mf` and `husk+Red+AMS_stls.zip`, put in one set, are both
`husk Red AMS` to the naming chain. The zip must not be marked a
duplicate with the set waiting on it. Every download here is a real file
the real tools read."""

from __future__ import annotations

import io
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import name_overrides, pack_sets
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, UnitOutcome
from omnichest3d.report.render import pack_set_hold_sentences
from omnichest3d.webui.app import create_app

from tests.unit.test_webui_admin_pipeline import _extract_csrf, _login_as_admin, _trigger, _wait_for_job

SET = "Husk Red"


@pytest.fixture
def cfg(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
        render_after_run=False,
    )
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
    finally:
        conn.close()
    return config


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _husk(cfg) -> None:
    """Two downloads: a 3MF, and a zip of its STLs."""
    three_mf = {"[Content_Types].xml": b"<Types/>", "3D/3dmodel.model": b"<model/>"}
    (cfg.stl_dl_path / "husk+Red+AMS.3mf").write_bytes(_zip_bytes(three_mf))
    stls = {"husk_body.stl": b"solid body\n" * 50, "husk_fist.stl": b"solid fist\n" * 50}
    (cfg.stl_dl_path / "husk+Red+AMS_stls.zip").write_bytes(_zip_bytes(stls))


def _in_the_set(cfg, *names: str, name: str = SET) -> None:
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for member in names:
        pack_sets.set_for(cfg.config_path, unit_id=ids[member], name=name, source_name=member)


def _plans(report) -> dict:
    return {up.unit.display_name: up for up in report.unit_plans}


# --- the pre-check and the run ------------------------------------------------------------


def test_two_archives_of_one_set_with_one_name_are_numbered_apart(cfg):
    stls = {"husk_body.stl": b"solid body\n" * 50}
    (cfg.stl_dl_path / "husk+Red+AMS.zip").write_bytes(_zip_bytes({"husk_fist.stl": b"solid fist\n" * 50}))
    (cfg.stl_dl_path / "husk+Red+AMS_stls.zip").write_bytes(_zip_bytes(stls))
    _in_the_set(cfg, "husk+Red+AMS", "husk+Red+AMS_stls")

    report = run_dry_run(cfg)

    plans = _plans(report)
    assert plans["husk+Red+AMS"].destination.stl_tmp_folder_name == "husk Red AMS"
    zipped = plans["husk+Red+AMS_stls"]
    assert zipped.outcome is UnitOutcome.PLANNED and zipped.needs_attention_reasons == []
    assert zipped.destination.stl_tmp_folder_name == "husk Red AMS (2)"
    assert (
        "The folder inside the pack set is called “husk Red AMS (2)”, because “husk+Red+AMS” is “husk Red AMS” too."
    ) in (
        zipped.notes
    )
    (set_plan,) = report.pack_sets
    assert set_plan.ready


def test_a_model_file_going_in_the_pack_itself_gives_the_name_to_the_archive(cfg):
    """The 3MF's folder is gone once the set is built, so the zip's is
    the one left to carry the name, and the 3MF's row says nothing of a
    folder it will not have."""
    _husk(cfg)
    _in_the_set(cfg, "husk+Red+AMS", "husk+Red+AMS_stls")

    report = run_dry_run(cfg)

    plans = _plans(report)
    zipped = plans["husk+Red+AMS_stls"]
    assert zipped.destination.stl_tmp_folder_name == "husk Red AMS"
    assert not any("inside its pack set" in note for note in zipped.notes)
    three_mf = plans["husk+Red+AMS"]
    assert three_mf.outcome is UnitOutcome.PLANNED and three_mf.needs_attention_reasons == []
    assert three_mf.destination.stl_tmp_folder_name == "husk Red AMS (2)"
    assert not any("inside its pack set" in note for note in three_mf.notes)
    (set_plan,) = report.pack_sets
    assert set_plan.ready and set_plan.root_unit_ids == [three_mf.unit.unit_id]


def test_the_run_makes_the_set_one_pack_holding_the_zip_s_folder_and_the_3mf(cfg):
    """The 3MF at the pack's root, beside the zip's folder, which keeps
    the name."""
    _husk(cfg)
    _in_the_set(cfg, "husk+Red+AMS", "husk+Red+AMS_stls")

    report = run_batch(cfg)

    (formed,) = report.pack_sets
    assert formed.formed
    pack = cfg.stl_out_path / UNSORTED_CATEGORY_NAME / SET
    files = sorted(p.relative_to(pack).as_posix() for p in pack.rglob("*") if p.is_file() and "_img_" not in p.parts)
    assert files == [
        "husk Red AMS/husk_body.stl",
        "husk Red AMS/husk_fist.stl",
        "husk+Red+AMS.3mf",
    ]
    assert list(cfg.stl_dl_path.iterdir()) == []


def test_a_name_typed_for_one_of_them_keeps_it(cfg):
    _husk(cfg)
    _in_the_set(cfg, "husk+Red+AMS", "husk+Red+AMS_stls")
    zip_id = _plans(run_dry_run(cfg))["husk+Red+AMS_stls"].unit.unit_id
    name_overrides.set_name(cfg.config_path, unit_id=zip_id, name="husk Red AMS", source_name="husk+Red+AMS_stls")

    plans = _plans(run_dry_run(cfg))

    assert plans["husk+Red+AMS_stls"].destination.stl_tmp_folder_name == "husk Red AMS"
    assert plans["husk+Red+AMS"].destination.stl_tmp_folder_name == "husk Red AMS (2)"


def test_a_numbered_folder_already_on_disk_takes_the_next_number(cfg):
    _husk(cfg)
    _in_the_set(cfg, "husk+Red+AMS", "husk+Red+AMS_stls")
    (cfg.stl_out_path / UNSORTED_CATEGORY_NAME / "husk Red AMS (2)").mkdir(parents=True)

    plans = _plans(run_dry_run(cfg))

    assert plans["husk+Red+AMS_stls"].destination.stl_tmp_folder_name == "husk Red AMS"
    assert plans["husk+Red+AMS"].destination.stl_tmp_folder_name == "husk Red AMS (3)"


def test_two_downloads_in_no_set_with_one_name_still_need_another(cfg):
    _husk(cfg)

    plans = _plans(run_dry_run(cfg))

    assert plans["husk+Red+AMS_stls"].needs_attention_reasons == [NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH]
    assert (
        "“husk+Red+AMS” makes a pack called “husk Red AMS” too, and comes first, so this download needs another name."
    ) in plans["husk+Red+AMS_stls"].notes


def _a_set_member_and_a_stranger(cfg) -> None:
    """`husk Red AMS.zip`, in no set, comes first and keeps the name; the
    set's zip wants it too."""
    (cfg.stl_dl_path / "husk Red AMS.zip").write_bytes(_zip_bytes({"other.stl": b"solid other\n" * 50}))
    (cfg.stl_dl_path / "husk+Red+AMS_stls.zip").write_bytes(_zip_bytes({"body.stl": b"solid body\n" * 50}))
    (cfg.stl_dl_path / "Husk extras.zip").write_bytes(_zip_bytes({"fist.stl": b"solid fist\n" * 50}))
    _in_the_set(cfg, "husk+Red+AMS_stls", "Husk extras")


def test_a_set_held_by_a_name_says_the_archive_needs_another_not_that_it_waits(cfg):
    _a_set_member_and_a_stranger(cfg)

    report = run_dry_run(cfg)

    (set_plan,) = report.pack_sets
    assert not set_plan.ready
    zipped = _plans(report)["husk+Red+AMS_stls"]
    extras = _plans(report)["Husk extras"]
    assert pack_set_hold_sentences(set_plan, extras.unit.unit_id) == "husk+Red+AMS_stls needs another name."
    assert pack_set_hold_sentences(set_plan, zipped.unit.unit_id) == (
        "Give this download another name, and the set can go ahead."
    )


# --- the page ----------------------------------------------------------------------------


@pytest.fixture
def client(cfg):
    with TestClient(create_app(cfg)) as c:
        yield c


def _precheck(client) -> str:
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    assert _wait_for_job(client).status == "succeeded"
    return csrf


def _rename(client, unit_id: str, name: str, csrf: str):
    return client.post(
        f"/admin/import/units/{unit_id}/name",
        data={"csrf_token": csrf, "new_name": name},
        headers={"HX-Request": "true"},
    )


def _payload(client):
    return _plans(client.app.state.pipeline_jobs.current.payload)


def _attention_row(page: str, name: str) -> str:
    rows = [row for row in re.findall(r"<tr\b.*?</tr>", page, re.S) if f"</span> {name}</td>" in row]
    assert len(rows) == 1, rows
    return rows[0]


def test_the_pages_held_duplicate_has_a_pack_name_box(client, cfg):
    _husk(cfg)
    csrf = _precheck(client)
    zip_id = _payload(client)["husk+Red+AMS_stls"].unit.unit_id

    row = _attention_row(client.get("/admin/import").text, "husk+Red+AMS_stls")

    assert f'action="/admin/import/units/{zip_id}/name"' in row
    assert "Same name as another download" in row
    assert "Type another name." in row
    assert csrf


def test_renaming_the_held_duplicate_plans_it_at_once(client, cfg):
    _husk(cfg)
    csrf = _precheck(client)
    zip_id = _payload(client)["husk+Red+AMS_stls"].unit.unit_id

    cell = _rename(client, zip_id, "husk Red AMS STL", csrf)

    assert "No pack has this name, so the run makes it a pack under it." in cell.text
    plan = _payload(client)["husk+Red+AMS_stls"]
    assert plan.outcome is UnitOutcome.PLANNED and plan.needs_attention_reasons == []
    assert plan.destination.stl_tmp_folder_name == "husk Red AMS STL"
    assert not any("needs another name" in note for note in plan.notes)


def test_the_held_duplicate_cannot_take_another_downloads_name(client, cfg):
    _husk(cfg)
    (cfg.stl_dl_path / "Husk Fist.zip").write_bytes(_zip_bytes({"fist.stl": b"solid fist\n" * 50}))
    csrf = _precheck(client)
    zip_id = _payload(client)["husk+Red+AMS_stls"].unit.unit_id

    cell = _rename(client, zip_id, "Husk Fist", csrf)

    assert "“Husk Fist” in this list is going to “Husk Fist” too. Choose a name no other download has" in (
        cell.text
    )
    assert name_overrides.load(cfg.config_path) == {}


def test_renaming_the_download_that_has_the_name_frees_the_other(client, cfg):
    """The 3MF is renamed, and the zip's row must follow."""
    _husk(cfg)
    csrf = _precheck(client)
    plans = _payload(client)
    three_mf, zipped = plans["husk+Red+AMS"].unit.unit_id, plans["husk+Red+AMS_stls"].unit.unit_id

    cell = _rename(client, three_mf, "husk Red AMS 3MF", csrf)

    assert "husk+Red+AMS_stls can be “husk Red AMS” now." in cell.text
    # The freed row's own box says so, in place.
    assert f'id="name-cell-{zipped}" hx-swap-oob="true"' in cell.text
    assert "No other download is going to this name now, so the run makes it a pack under it." in cell.text
    plan = _payload(client)["husk+Red+AMS_stls"]
    assert plan.outcome is UnitOutcome.PLANNED and plan.needs_attention_reasons == []


def test_a_set_freed_by_a_name_goes_ahead_and_says_so_at_once(client, cfg):
    _a_set_member_and_a_stranger(cfg)
    csrf = _precheck(client)
    zip_id = _payload(client)["husk+Red+AMS_stls"].unit.unit_id

    cell = _rename(client, zip_id, "husk Red AMS STL", csrf)

    # Both downloads leave Attention required at once: the whole report
    # comes back, with the set ready.
    assert cell.headers["HX-Retarget"] == "#precheck-report"
    assert "Ready: the run will build this pack" in cell.text
    assert "needs another name" not in cell.text
    report = client.app.state.pipeline_jobs.current.payload
    (set_plan,) = report.pack_sets
    assert set_plan.ready
    plans = _plans(report)
    assert plans["Husk extras"].outcome is UnitOutcome.PLANNED
    assert plans["husk+Red+AMS_stls"].outcome is UnitOutcome.PLANNED
    # And the page drawn again shows them planned, the set ready.
    page = client.get("/admin/import").text
    assert "needs another name" not in page


def test_typing_a_set_siblings_name_says_the_run_numbers_it(client, cfg):
    _husk(cfg)
    _in_the_set(cfg, "husk+Red+AMS", "husk+Red+AMS_stls")
    csrf = _precheck(client)
    # The 3MF is the one numbered: its files go in the pack itself.
    three_mf = _payload(client)["husk+Red+AMS"]
    assert three_mf.destination.stl_tmp_folder_name == "husk Red AMS (2)"

    cell = _rename(client, three_mf.unit.unit_id, "husk Red AMS", csrf)

    # Its automatic name, so nothing is stored; and not a reason to skip
    # it either: the run numbers one of the two apart, as before.
    assert "“husk+Red+AMS_stls” in this pack set has this name too, so the run gives one of them a number" in (
        cell.text
    )
    assert "skip" not in cell.text
    assert name_overrides.load(cfg.config_path) == {}
    plans = _plans(run_dry_run(cfg))
    assert plans["husk+Red+AMS_stls"].destination.stl_tmp_folder_name == "husk Red AMS"
    assert plans["husk+Red+AMS"].destination.stl_tmp_folder_name == "husk Red AMS (2)"
