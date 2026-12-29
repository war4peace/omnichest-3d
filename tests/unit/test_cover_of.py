"""A picture the scan could not place, put with the download it belongs to
from its own pre-check row - the "Cover of…" choice
(planning/cover_choices.py)."""

import re
import time
import zipfile
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.discovery.models import IntakeKind, unit_id_of, unit_id_of_name
from omnichest3d.discovery.scanner import scan_stl_dl
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import cover_choices, pack_categories, pack_sets
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.render import cover_of_cell_id, placed_pictures
from omnichest3d.webui.app import create_app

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


def _cube_stl() -> bytes:
    """A real binary STL, one triangle - enough for a run to accept."""
    return b"\0" * 80 + (1).to_bytes(4, "little") + b"\0" * 50


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _jpeg(path, colour=(200, 60, 60)):
    Image.new("RGB", (600, 400), colour).save(path, format="JPEG")
    return path


def _downloads(config):
    """A download with its own picture, and a second picture named so
    that no pass can place it."""
    _zip(config.stl_dl_path / "League October.zip", {"hero.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / "League October.jpg")
    _jpeg(config.stl_dl_path / "the painted one.jpg", colour=(40, 60, 200))
    _zip(config.stl_dl_path / "Wyvern.zip", {"wyvern.stl": _cube_stl()})
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(config).unit_plans}
    return ids


def _place(config, ids, picture="the painted one.jpg", target="League October"):
    cover_choices.set_for(
        config.config_path, unit_id=ids[picture], target_unit_id=ids[target], source_name=picture, target_name=target
    )


# --- the scan ---


def test_a_placed_picture_joins_its_download_as_a_sidecar(config):
    ids = _downloads(config)
    _place(config, ids)

    units = scan_stl_dl(config.stl_dl_path, placed=cover_choices.load(config.config_path))

    league = next(u for u in units if u.display_name == "League October")
    assert [(s.file.name, s.by_hand) for s in league.cover_images] == [
        ("League October.jpg", False),
        ("the painted one.jpg", True),
    ]
    # Its own orphan row is gone, and the download is the same download.
    assert [u for u in units if u.kind is IntakeKind.ORPHAN] == []
    assert league.unit_id == ids["League October"]


def test_a_choice_whose_download_is_gone_leaves_the_picture_where_it_was(config):
    ids = _downloads(config)
    _place(config, ids)
    (config.stl_dl_path / "League October.zip").unlink()

    units = scan_stl_dl(config.stl_dl_path, placed=cover_choices.load(config.config_path))

    assert "the painted one.jpg" in [u.display_name for u in units if u.kind is IntakeKind.ORPHAN]


def test_a_placed_picture_is_taken_by_no_inference(config):
    """`Wyvern_2.jpg` would be Wyvern's by the tag pass. Put with League
    by hand, it goes to League."""
    ids = _downloads(config)
    _jpeg(config.stl_dl_path / "Wyvern_2.jpg")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(config).unit_plans}
    picture = next(
        s.file for up in run_dry_run(config).unit_plans for s in up.unit.cover_images if s.file.name == "Wyvern_2.jpg"
    )
    ids["Wyvern_2.jpg"] = unit_id_of((picture,))
    _place(config, ids, picture="Wyvern_2.jpg")

    report = run_dry_run(config)

    covers = {up.unit.display_name: [s.file.name for s in up.unit.cover_images] for up in report.unit_plans}
    assert covers["Wyvern"] == []
    assert "Wyvern_2.jpg" in covers["League October"]


def test_a_picture_in_a_pack_set_stays_in_the_set(config):
    ids = _downloads(config)
    _place(config, ids)
    pack_sets.set_for(config.config_path, unit_id=ids["the painted one.jpg"], name="Wyvern", source_name="p")
    pack_sets.set_for(config.config_path, unit_id=ids["Wyvern"], name="Wyvern", source_name="Wyvern")

    report = run_dry_run(config)

    by_name = {up.unit.display_name: up for up in report.unit_plans}
    assert by_name["the painted one.jpg"].cover_for == "Wyvern"
    assert [s.file.name for s in by_name["League October"].unit.cover_images] == ["League October.jpg"]


def test_the_precheck_lists_a_picture_added_by_hand_in_its_own_section(config):
    """Not in a note on the pack's row: the section "Pictures added to a
    pack" says where it went."""
    ids = _downloads(config)
    _place(config, ids)

    report = run_dry_run(config)

    league = next(up for up in report.unit_plans if up.unit.display_name == "League October")
    assert not any("the painted one.jpg" in note for note in league.notes)
    assert [(name, up.unit.display_name, matched) for _, name, up, matched in placed_pictures(report)] == [
        ("the painted one.jpg", "League October", False)
    ]


# --- the run ---


def test_the_run_puts_it_in_the_pack_and_keeps_the_pack_s_own_category(config):
    """A passenger: the pack is named and filed by its own boxes, which a
    pack set would not have left it."""
    ids = _downloads(config)
    _place(config, ids)
    pack_categories.set_for(
        config.config_path, unit_id=ids["League October"], category="Miniatures", source_name="League October"
    )

    run_batch(config)

    pack = config.stl_out_path / "Miniatures" / "League October"
    pictures = sorted(p.name for p in pack.iterdir() if p.suffix == ".jpg")
    assert pictures == ["League October (2).jpg", "League October.jpg"]
    # The one that came with it is still the cover; the placed one is
    # another picture beside it.
    assert (pack / "League October.jpg").read_bytes() != (pack / "League October (2).jpg").read_bytes()
    assert not (config.stl_dl_path / "the painted one.jpg").exists()
    assert list(config.stl_out_path.rglob("_orphaned_*")) == []
    assert cover_choices.load(config.config_path) == {}
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    assert conn.execute("SELECT category FROM packs WHERE display_name = 'League October'").fetchone()[0] == (
        "Miniatures"
    )
    conn.close()


# --- a picture its name does not call one ---


#: Beside a download it could be named after: a JPEG saved without `.jpg`.
NAMELESS = "Wyvern.part1_6"


def test_a_picture_saved_without_its_extension_is_told_by_its_bytes(config):
    _jpeg(config.stl_dl_path / NAMELESS)

    (lone,) = scan_stl_dl(config.stl_dl_path)

    (source,) = lone.sources
    assert lone.kind is IntakeKind.ORPHAN
    assert (source.name, source.ext, source.named_by) == (NAMELESS, "jpg", "a JPEG picture")


# --- its name fitting one download ---


def test_named_after_one_download_it_is_put_with_it_as_a_match(config):
    """`NV Miniatures August 2026.part1_6` beside the archive's volumes,
    whose `.jpg` pictures were paired and it was not. Its name fits
    Wyvern, so the scan puts it there, marked as its match and not as a
    choice."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"wyvern.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / NAMELESS)

    units = scan_stl_dl(config.stl_dl_path)

    assert [u for u in units if u.kind is IntakeKind.ORPHAN] == []
    (wyvern,) = units
    (picture,) = wyvern.cover_images
    assert (picture.file.name, picture.file.ext, picture.suggested, picture.by_hand) == (NAMELESS, "jpg", True, False)


def test_a_multi_part_archive_s_picture_fits_by_its_volume_s_name(config):
    """The live shape: three volumes, `.part1.jpg` paired by name, and
    `.part1_6` with no extension fitting `.part1` plus a short tag."""
    for n in (1, 2, 3):
        (config.stl_dl_path / f"NV Miniatures.part{n}.rar").write_bytes(b"Rar!\x1a\x07\x01\x00" + bytes(64))
    _jpeg(config.stl_dl_path / "NV Miniatures.part1.jpg")
    _jpeg(config.stl_dl_path / "NV Miniatures.part1_6", colour=(10, 200, 10))

    units = scan_stl_dl(config.stl_dl_path)

    (archive,) = [u for u in units if u.display_name == "NV Miniatures"]
    assert [(s.file.name, s.suggested) for s in archive.cover_images] == [
        ("NV Miniatures.part1.jpg", False),
        ("NV Miniatures.part1_6", True),
    ]


def test_a_name_that_fits_two_downloads_is_left_for_the_admin(config):
    """Two candidates for an inference is no answer: it stays in
    Attention required, its box empty."""
    _zip(config.stl_dl_path / "Dragon.zip", {"a.stl": _cube_stl()})
    _zip(config.stl_dl_path / "Dragon_f85c8126fe @Print3DHouse.zip", {"b.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / "Dragon @Print3DHouse")

    units = scan_stl_dl(config.stl_dl_path)

    assert [u.display_name for u in units if u.kind is IntakeKind.ORPHAN] == ["Dragon @Print3DHouse"]
    assert all(u.cover_images == () for u in units)


def test_a_match_taken_back_stays_in_the_download_folder(config):
    """Taken back, the choice is to leave it, and the next scan does not
    put it with Wyvern again: a lone picture in Attention required, which
    the run leaves where it is."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"wyvern.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / NAMELESS)
    cover_choices.leave(config.config_path, unit_id=unit_id_of_name(NAMELESS), source_name=NAMELESS)

    report = run_dry_run(config)

    assert [up.unit.display_name for up in report.unit_plans if up.unit.kind is IntakeKind.ORPHAN] == [NAMELESS]
    assert placed_pictures(report) == []
    run_batch(config)
    assert (config.stl_dl_path / NAMELESS).exists()
    assert cover_choices.load(config.config_path) == {unit_id_of_name(NAMELESS): ""}


def test_a_file_its_bytes_do_not_call_a_picture_stays_unrecognized(config):
    (config.stl_dl_path / "notes.part1_6").write_bytes(b"some words, and nothing a picture starts with")

    (unit,) = scan_stl_dl(config.stl_dl_path)

    (source,) = unit.sources
    assert (unit.kind, source.ext, source.named_by) == (IntakeKind.ORPHAN, "part1_6", "")


def test_the_precheck_says_why_it_is_a_picture(config):
    _jpeg(config.stl_dl_path / NAMELESS)

    (up,) = run_dry_run(config).unit_plans

    assert f"The content of “{NAMELESS}” says what the file is: a JPEG picture." in up.notes


def test_put_with_a_download_it_goes_in_with_its_extension(config):
    """The library knows a picture by its extension. Put with Wyvern by
    the scan's match, its name fitting."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"wyvern.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / NAMELESS)

    run_batch(config)

    pack = config.stl_out_path / "_UNSORTED" / "Wyvern"
    assert (pack / "Wyvern.jpg").read_bytes()[:3] == b"\xff\xd8\xff"
    assert list(config.stl_out_path.rglob("*.part1_6")) == []
    assert not (config.stl_dl_path / NAMELESS).exists()


# --- the page ---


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


def _precheck(client):
    csrf = _csrf(client.get("/admin/import").text)
    client.post("/admin/import/precheck", data={"csrf_token": csrf}, follow_redirects=False)
    jobs = client.app.state.pipeline_jobs
    deadline = time.time() + 10
    while jobs.current is None or jobs.current.status == "running":
        assert time.time() < deadline, "the pre-check did not finish"
        time.sleep(0.02)
    assert jobs.current.status == "succeeded", jobs.current.error
    return csrf, jobs.current.payload


def _choose(client, unit_id, target, csrf):
    return client.post(
        f"/admin/import/units/{unit_id}/cover-of",
        data={"csrf_token": csrf, "target": target},
        headers={"HX-Request": "true"},
    )


def test_an_unplaced_picture_offers_every_download(client, config):
    ids = _downloads(config)
    _precheck(client)

    page = client.get("/admin/import").text

    assert f'id="{cover_of_cell_id(ids["the painted one.jpg"])}"' in page
    assert "Choose a pack…" in page
    assert f'<option value="{ids["League October"]}">League October</option>' in page
    assert f'<option value="{ids["Wyvern"]}">Wyvern</option>' in page
    row = next(r for r in page.split("<tr>") if "the painted one.jpg</td>" in r)
    assert "Choose a pack, and the run adds the picture to that pack." in row
    assert "Without a choice, the picture stays in the download folder." in row
    assert "Manual action required" not in row


def test_choosing_saves_it_and_the_next_precheck_puts_it_with_the_download(client, config):
    ids = _downloads(config)
    csrf, _ = _precheck(client)

    cell = _choose(client, ids["the painted one.jpg"], ids["League October"], csrf)

    assert cell.status_code == 200
    assert f'<option value="{ids["League October"]}" selected>' in cell.text
    assert "The run adds this file to “League October”" in cell.text
    assert cover_choices.load(config.config_path) == {ids["the painted one.jpg"]: ids["League October"]}
    # A reload shows the choice before any new scan.
    assert "The run adds this file to “League October”" in client.get("/admin/import").text

    _precheck(client)
    page = client.get("/admin/import").text

    assert "Pictures added to a pack (1)" in page
    assert "<h4>Attention required" not in page


def test_choosing_nothing_takes_it_back(client, config):
    ids = _downloads(config)
    _place(config, ids)
    csrf, _ = _precheck(client)

    cell = _choose(client, ids["the painted one.jpg"], "", csrf)

    assert '<option value="" selected>' in cell.text
    assert "The run leaves this file in the download folder." in cell.text
    # Recorded as left, not forgotten.
    assert cover_choices.load(config.config_path) == {ids["the painted one.jpg"]: ""}


def test_a_picture_in_a_pack_set_is_refused_in_the_cell(client, config):
    ids = _downloads(config)
    pack_sets.set_for(config.config_path, unit_id=ids["the painted one.jpg"], name="League", source_name="p")
    csrf, _ = _precheck(client)

    cell = _choose(client, ids["the painted one.jpg"], ids["League October"], csrf)

    assert "Take it out of the set first" in cell.text
    assert cover_choices.load(config.config_path) == {}


def test_a_download_the_precheck_does_not_list_is_refused(client, config):
    ids = _downloads(config)
    csrf, _ = _precheck(client)

    resp = _choose(client, ids["the painted one.jpg"], "0" * 40, csrf)

    assert resp.status_code == 400
    assert cover_choices.load(config.config_path) == {}


def test_a_picture_the_precheck_does_not_list_is_answered_in_the_cell(client, config):
    _downloads(config)
    csrf, _ = _precheck(client)

    resp = _choose(client, "f" * 40, "", csrf)

    assert "Prepare's list is gone" in resp.text


def test_the_choice_needs_the_csrf_token(client, config):
    ids = _downloads(config)
    _precheck(client)

    resp = client.post(
        f"/admin/import/units/{ids['the painted one.jpg']}/cover-of", data={"target": ids["Wyvern"]}
    )

    assert resp.status_code == 403
    assert cover_choices.load(config.config_path) == {}


def test_a_match_shows_with_its_download_chosen_in_its_box(client, config):
    """The admin sees the match and can move it or take it back. Its row
    leaves Attention required for "Pictures added to a pack", which says
    Prepare matched it, its box set to Wyvern; taken back, the next
    Prepare lists it under Attention required again."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"wyvern.stl": _cube_stl()})
    _zip(config.stl_dl_path / "League October.zip", {"hero.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / NAMELESS)
    csrf, report = _precheck(client)
    wyvern = next(up.unit.unit_id for up in report.unit_plans if up.unit.display_name == "Wyvern")
    picture = unit_id_of_name(NAMELESS)

    page = client.get("/admin/import").text

    assert "<h4>Pictures added to a pack (1)</h4>" in page
    assert "<h4>Attention required" not in page
    row = next(r for r in page.split("<tr>") if f"{NAMELESS}<br>" in r)
    assert '<span class="meta">Matched by its name.</span>' in row
    assert f'<option value="{wyvern}" selected>Wyvern</option>' in row
    # Said by the (i) right of the box, on hover, and no longer as a line
    # under it.
    assert (
        f'</select><span class="help cover-of-info"><button type="button" class="help-mark" '
        f'aria-label="What the run does with this file" aria-describedby="cover-of-info-{picture}">i</button>'
        f'<span class="help-text" id="cover-of-info-{picture}" role="tooltip">'
        "The run adds this file to “Wyvern”.</span></span>"
    ) in row
    assert "name-cell-warning" not in row

    cell = _choose(client, picture, "", csrf)

    assert 'role="tooltip">The run leaves this file in the download folder.</span>' in cell.text
    _precheck(client)
    page = client.get("/admin/import").text
    assert "Pictures added to a pack" not in page
    assert "<h4>Attention required (1)</h4>" in page
    assert "No download has the name of this picture." in page


def test_a_match_taken_back_after_prepare_is_on_its_list_for_the_run(client, config):
    """The run files only what Prepare listed: a match shown under
    "Pictures added to a pack" and taken back is a lone picture to the
    run's scan, and was on the list, so the run does not call it new."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"wyvern.stl": _cube_stl()})
    _jpeg(config.stl_dl_path / NAMELESS)
    csrf, _report = _precheck(client)
    _choose(client, unit_id_of_name(NAMELESS), "", csrf)

    client.post("/admin/import/run", data={"csrf_token": csrf, "downloads_finished": "yes"}, follow_redirects=False)
    jobs = client.app.state.pipeline_jobs
    deadline = time.time() + 30
    while jobs.current.action != "run" or jobs.current.status == "running":
        assert time.time() < deadline, "the run did not finish"
        time.sleep(0.02)

    assert jobs.current.status == "succeeded", jobs.current.error
    assert jobs.current.payload.not_listed == []
    assert (config.stl_dl_path / NAMELESS).exists()
    assert not (config.stl_dl_path / "Wyvern.zip").exists()


def test_with_nothing_to_say_the_box_has_no_info_mark(client, config):
    """A picture no choice was made for: the run leaves it as the row's
    sentence says, and the box has no (i)."""
    ids = _downloads(config)
    _precheck(client)

    page = client.get("/admin/import").text

    row = next(r for r in page.split("<tr>") if "the painted one.jpg</td>" in r)
    assert f'id="{cover_of_cell_id(ids["the painted one.jpg"])}"' in row
    assert "cover-of-info" not in row
