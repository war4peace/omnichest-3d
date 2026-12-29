"""Deleting a download the library already holds from the pre-check
page: the row says what the run will do, Delete now does it at once, and
the archive a pack was made from - which nothing can be proven of - gets
a "Delete in the run" box and a Delete now behind a pop-up.

Every library is real folders adopted and indexed the way an import does
it, and every download a real archive the real tools read."""

import errno
import logging
import os
import re
import shutil
import threading
import time
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.discovery.models import unit_id_of_name
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index, library_moves
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import (
    cover_choices,
    delete_choices,
    name_overrides,
    pack_categories,
    pack_libraries,
    pack_sets,
)
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.report.models import NeedsAttentionReason
from omnichest3d.report.render import deletion_cell_id, render_text
from omnichest3d.webui.app import create_app
from omnichest3d.webui.held_deletions import KEPT

from tests.unit.test_containment import forge_same_crc

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])
BODY = b"solid body " * 300
ARM = b"solid arm " * 200
DELETIONS = "omnichest3d.deletions"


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
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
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


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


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


def _delete_now(client, unit_id, csrf, **extra):
    return client.post(
        f"/admin/import/units/{unit_id}/delete-now",
        data={"csrf_token": csrf, **extra},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )


def _settled(client, unit_id):
    """The cell once Delete now has an answer."""
    assert client.app.state.download_deletions.wait()
    return client.get(f"/admin/import/units/{unit_id}/delete-now").text


def _logged(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == DELETIONS]


# --- a download every file of which is in a pack ---


@pytest.fixture
def contained(client, config):
    """The Ramiro case: a pack, and the same files downloaded again with
    their picture beside them."""
    folder = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon"
    folder.mkdir(parents=True)
    (folder / "body.stl").write_bytes(BODY)
    (folder / "Dragon.jpg").write_bytes(b"\xff\xd8 the cover")
    reconcile_library(config)
    content_index.index_library(config)
    _zip(config.stl_dl_path / "Dragon again.zip", {"body.stl": BODY})
    (config.stl_dl_path / "Dragon again.jpg").write_bytes(b"\xff\xd8 the cover")
    csrf, report = _precheck(client)
    (up,) = report.unit_plans
    assert up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    return csrf, up


def test_the_row_says_the_run_deletes_it_and_offers_delete_now(client, contained):
    page = client.get("/admin/import").text

    section = page[page.index("<h4>Already in library"):]
    assert "<th>Action</th>" in section
    assert f'id="{deletion_cell_id(contained[1].unit.unit_id)}"' in section
    assert (
        "The run deletes this download and the picture beside the archive once every file is confirmed by SHA-256."
        in section
    )
    assert ">Delete now</button>" in section
    assert "Delete now does the same at once." in section


def test_delete_now_proves_it_then_deletes_the_archive_and_its_picture(client, config, contained, caplog):
    csrf, up = contained
    name_overrides.set_name(config.config_path, unit_id=up.unit.unit_id, name="Dragon II", source_name="x")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        cell = _delete_now(client, up.unit.unit_id, csrf)
        assert cell.status_code == 200
        assert 'hx-trigger="every 2s"' in cell.text  # it asks again until there is an answer
        settled = _settled(client, up.unit.unit_id)

    assert "Deleted: all 2 files are in the pack “Dragon”, confirmed by SHA-256." in settled
    assert "every 2s" not in settled and "Delete now" not in settled
    assert not (config.stl_dl_path / "Dragon again.zip").exists()
    assert not (config.stl_dl_path / "Dragon again.jpg").exists()
    assert _logged(caplog) == [
        (
            "INFO",
            "owner is deleting the download “Dragon again”: Dragon again.zip, Dragon again.jpg from stl_dl - "
            "all 2 files are in the pack “Dragon”, confirmed by SHA-256",
        ),
        ("INFO", "owner deleted the download “Dragon again”: Dragon again.zip, Dragon again.jpg from stl_dl"),
    ]
    # What was typed for it is spent, as a run forgets it.
    assert name_overrides.load(config.config_path) == {}
    # The page, reloaded, still says what happened - and the pack is untouched.
    assert "Deleted: all 2 files are" in client.get("/admin/import").text
    assert (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "body.stl").read_bytes() == BODY


def test_delete_now_deletes_again_a_copy_the_share_showed_after_the_first(client, config, contained, monkeypatch):
    """An Unraid share that holds the download on two disks shows the
    second once the first is deleted."""
    from tests.unit.test_share_copies import SecondDisk

    csrf, up = contained
    disk = SecondDisk(monkeypatch)
    disk.hold(config.stl_dl_path / "Dragon again.zip")
    disk.hold(config.stl_dl_path / "Dragon again.jpg")

    _delete_now(client, up.unit.unit_id, csrf)
    settled = _settled(client, up.unit.unit_id)

    assert "Deleted: all 2 files are" in settled
    assert sorted(p.name for p in config.stl_dl_path.iterdir()) == []


def test_a_download_the_proof_fails_on_is_kept_and_says_which_file(client, config, contained, caplog):
    csrf, up = contained
    # The pre-check matched by CRC32; the bytes are not the pack's.
    _zip(config.stl_dl_path / "Dragon again.zip", {"body.stl": forge_same_crc(BODY)})

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _delete_now(client, up.unit.unit_id, csrf)
        settled = _settled(client, up.unit.unit_id)

    assert "Kept: body.stl is not in the pack byte for byte." in settled
    assert ">Delete now</button>" in settled  # can be pressed again
    assert (config.stl_dl_path / "Dragon again.zip").exists()
    [(level, message)] = _logged(caplog)
    assert level == "INFO" and message.startswith("owner kept the download “Dragon again”: not proven")


def test_nothing_is_deleted_while_the_library_is_busy(client, config, contained, caplog):
    csrf, up = contained
    client.app.state.library_lock.take("a run")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _delete_now(client, up.unit.unit_id, csrf)
        settled = _settled(client, up.unit.unit_id)

    assert "Not deleted: another task is working on the library (a run)." in settled
    assert (config.stl_dl_path / "Dragon again.zip").exists()
    assert _logged(caplog) == [
        ("WARNING", "owner could not delete the download “Dragon again”: the library was busy (a run)")
    ]


def test_delete_now_logs_before_it_removes(client, config, contained, monkeypatch, caplog):
    """What goes, and why, is in the deletions log before the first file
    goes - as a run journals each deletion first - so a kill between the
    two cannot leave a download gone with no line saying who removed it
    or why."""
    csrf, up = contained
    seen_at_unlink = {}
    real_unlink = os.unlink

    # deletions.remove_file.
    def unlink(path, *args, **kwargs):
        if Path(path).parent == config.stl_dl_path:
            seen_at_unlink.setdefault(Path(path).name, _logged(caplog))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _delete_now(client, up.unit.unit_id, csrf)
        _settled(client, up.unit.unit_id)

    deleting = (
        "INFO",
        "owner is deleting the download “Dragon again”: Dragon again.zip, Dragon again.jpg from stl_dl - "
        "all 2 files are in the pack “Dragon”, confirmed by SHA-256",
    )
    assert seen_at_unlink["Dragon again.zip"] == [deleting]
    assert _logged(caplog)[0] == deleting


def test_a_refused_first_file_still_leaves_the_first_line(client, config, contained, monkeypatch, caplog):
    csrf, up = contained
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if Path(path).name == "Dragon again.zip":
            raise PermissionError(13, "Permission denied", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _delete_now(client, up.unit.unit_id, csrf)
        settled = _settled(client, up.unit.unit_id)

    # access_problems' words, as Delete Pack's (deletions.remove_file).
    assert "Not deleted. Dragon again.zip could not be: permission denied (file, mode" in settled
    assert (config.stl_dl_path / "Dragon again.zip").exists()
    [(_, deleting), (level, refused)] = _logged(caplog)
    assert deleting.startswith("owner is deleting the download “Dragon again”: Dragon again.zip, Dragon again.jpg")
    assert level == "WARNING"
    assert refused.startswith(
        "owner could not delete the download “Dragon again”: Dragon again.zip: permission denied ("
    )


def test_a_second_press_while_it_works_queues_nothing_more(client, config, contained, monkeypatch):
    from omnichest3d.execution import containment

    csrf, up = contained
    started, release = threading.Event(), threading.Event()
    real = containment.prove_contained
    calls = []

    def held_proof(*args, **kwargs):
        calls.append(1)
        started.set()
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(containment, "prove_contained", held_proof)
    _delete_now(client, up.unit.unit_id, csrf)
    assert started.wait(10)

    again = _delete_now(client, up.unit.unit_id, csrf)

    assert "Checking every file by SHA-256…" in again.text
    release.set()
    assert "Deleted: " in _settled(client, up.unit.unit_id)
    assert calls == [1]


def test_without_javascript_delete_now_returns_to_the_page(client, contained):
    csrf, up = contained

    response = client.post(
        f"/admin/import/units/{up.unit.unit_id}/delete-now", data={"csrf_token": csrf}, follow_redirects=False
    )

    assert response.status_code == 303 and response.headers["location"] == "/admin/import"
    _settled(client, up.unit.unit_id)
    assert "Deleted: " in client.get("/admin/import").text


def test_a_delete_now_for_a_row_that_is_not_already_held_is_answered_in_the_cell(client, config):
    _zip(config.stl_dl_path / "Wyvern.zip", {"body.stl": BODY})
    csrf, report = _precheck(client)
    (up,) = report.unit_plans

    cell = _delete_now(client, up.unit.unit_id, csrf)

    assert "Prepare's list is gone" in cell.text
    assert (config.stl_dl_path / "Wyvern.zip").exists()


# --- the archive a pack was made from, which nothing can be proven of ---


@pytest.fixture
def same_archive(client, config):
    """A run makes the pack from Dragon.zip; a user then deletes a file
    from the pack, and the very same archive arrives again - byte for byte
    what the pack was made from, and no longer all in it."""
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "arm.stl": ARM})
    download = (config.stl_dl_path / "Dragon.zip").read_bytes()
    run_batch(config)
    (config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon" / "arm.stl").unlink()
    reconcile_library(config)
    (config.stl_dl_path / "Dragon.zip").write_bytes(download)
    csrf, report = _precheck(client)
    (up,) = report.unit_plans
    assert up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    assert up.same_archive is not None and up.same_archive.name == "Dragon"
    return csrf, up


def _approve(client, unit_id, csrf, *, tick=True, htmx=True):
    data = {"csrf_token": csrf, "approved": ["", "yes"] if tick else [""]}
    return client.post(
        f"/admin/import/units/{unit_id}/delete-approval",
        data=data,
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def test_the_row_offers_the_box_unticked_and_says_the_run_keeps_it(client, same_archive):
    page = client.get("/admin/import").text

    section = page[page.index("<h4>Already in library"):]
    assert f'id="delete-approval-{same_archive[1].unit.unit_id}">' in section  # not checked
    assert "The run keeps this download, because “Dragon” does not have every file of it." in section
    assert "The run keeps such an archive, unless you check Delete in the run." in section
    assert "data-fetch-modal=\"Delete “Dragon”?\">Delete now…</a>" in section


def test_ticking_it_is_stored_against_the_pack(client, config, same_archive):
    csrf, up = same_archive

    cell = _approve(client, up.unit.unit_id, csrf)

    assert f'value="yes" checked id="delete-approval-{up.unit.unit_id}"' in cell.text
    assert "The run deletes this download, as you approved." in cell.text
    pack_id = up.same_archive.pack_id
    assert delete_choices.load(config.config_path) == {up.unit.unit_id: pack_id}
    (plan,) = client.app.state.pipeline_jobs.current.payload.unit_plans
    assert plan.delete_approved


def test_unticking_takes_it_back(client, config, same_archive):
    csrf, up = same_archive
    _approve(client, up.unit.unit_id, csrf)

    cell = _approve(client, up.unit.unit_id, csrf, tick=False)

    assert "The run keeps this download" in cell.text
    assert delete_choices.load(config.config_path) == {}


def test_a_fresh_pre_check_keeps_the_tick(client, config, same_archive):
    csrf, up = same_archive
    _approve(client, up.unit.unit_id, csrf)

    _csrf_token, report = _precheck(client)

    (plan,) = report.unit_plans
    assert plan.delete_approved
    assert "deleted by a run, as you approved" in render_text(report)


def test_the_run_deletes_it_once_ticked_and_forgets_the_tick(client, config, same_archive):
    csrf, up = same_archive
    _approve(client, up.unit.unit_id, csrf)

    report = run_batch(config)

    (result,) = report.results
    assert result.source_deleted and not (config.stl_dl_path / "Dragon.zip").exists()
    assert result.note == "Deleted, as you approved: the pack “Dragon” was made from this archive."
    assert delete_choices.load(config.config_path) == {}


def test_the_run_keeps_it_unticked(config, same_archive):
    report = run_batch(config)

    (result,) = report.results
    assert not result.source_deleted and (config.stl_dl_path / "Dragon.zip").exists()


# --- the pictures beside it ---


@pytest.fixture
def with_pictures(client, config, same_archive):
    """The same archive with two pictures beside it: one the pack holds
    under another name, and one put with it by "Cover of…" that no pack
    holds."""
    pack_dir = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon"
    (pack_dir / "render.jpg").write_bytes(b"\xff\xd8 the vendor's render")
    reconcile_library(config)
    (config.stl_dl_path / "Dragon.jpg").write_bytes(b"\xff\xd8 the vendor's render")
    (config.stl_dl_path / "painted.jpg").write_bytes(b"\xff\xd8 mine, painted")
    cover_choices.set_for(
        config.config_path, unit_id=unit_id_of_name("painted.jpg"), target_unit_id=unit_id_of_name("Dragon.zip"),
        source_name="painted.jpg", target_name="Dragon",
    )
    csrf, report = _precheck(client)
    (up,) = report.unit_plans
    assert {s.file.name for s in up.unit.cover_images} == {"Dragon.jpg", "painted.jpg"}
    return csrf, up, pack_dir


def _pictures(pack_dir) -> dict[str, bytes]:
    return {f.name: f.read_bytes() for f in pack_dir.iterdir() if f.suffix == ".jpg"}


BOTH = {"render.jpg": b"\xff\xd8 the vendor's render", "Dragon.jpg": b"\xff\xd8 mine, painted"}


def test_an_approved_archive_s_pictures_are_in_the_pack_before_the_run_deletes_them(client, config, with_pictures):
    csrf, up, pack_dir = with_pictures

    cell = _approve(client, up.unit.unit_id, csrf)
    assert (
        "The run deletes this download, as you approved, once the 2 pictures and videos beside the archive "
        "are in the pack." in cell.text
    )
    (result,) = run_batch(config).results

    assert result.source_deleted and list(config.stl_dl_path.iterdir()) == []
    assert _pictures(pack_dir) == BOTH
    assert result.note == (
        "Deleted, as you approved: the pack “Dragon” was made from this archive. 1 of the 2 pictures and videos "
        "beside the archive was added to the pack, which already had the rest."
    )
    conn = library_db.connect(config.database_path)
    try:
        held = {row[0] for row in conn.execute("SELECT relative_path FROM pack_files")}
    finally:
        conn.close()
    assert set(BOTH) <= held


def test_delete_now_puts_the_pictures_in_the_pack_first_too(client, config, with_pictures, caplog):
    csrf, up, pack_dir = with_pictures
    fragment = client.get(
        f"/admin/import/units/{up.unit.unit_id}/delete-now/confirm", headers={"HX-Request": "true"}
    ).text
    assert (
        "<p>The 2 pictures and videos beside the archive go into the pack first, unless the pack already has "
        "those files.</p>"
    ) in fragment

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _delete_now(client, up.unit.unit_id, csrf, confirmed="yes")
        settled = _settled(client, up.unit.unit_id)

    assert (
        "1 of the 2 pictures and videos beside the archive was added to the pack, which already had the rest."
    ) in settled
    assert list(config.stl_dl_path.iterdir()) == []
    assert _pictures(pack_dir) == BOTH
    adding = _logged(caplog)[0][1]
    assert adding == f"owner is adding the download “Dragon”: painted.jpg to the pack, as {pack_dir / 'Dragon.jpg'}"


@pytest.mark.parametrize("by", ["the run", "Delete now"])
def test_a_picture_the_pack_cannot_take_keeps_the_whole_download(client, config, with_pictures, monkeypatch, by):
    csrf, up, pack_dir = with_pictures
    _approve(client, up.unit.unit_id, csrf)
    before = {f.name: f.read_bytes() for f in config.stl_dl_path.iterdir()}

    def full(source, final):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(library_moves.copying, "copy_file", full)
    if by == "the run":
        (result,) = run_batch(config).results
        assert not result.source_deleted
        assert result.note.startswith("You approved the deletion, but the download was kept: ")
        assert "No space left on device" in result.note
    else:
        _delete_now(client, up.unit.unit_id, csrf, confirmed="yes")
        settled = _settled(client, up.unit.unit_id)
        assert "Kept: " in settled and "No space left on device" in settled

    assert {f.name: f.read_bytes() for f in config.stl_dl_path.iterdir()} == before
    assert _pictures(pack_dir) == {"render.jpg": BOTH["render.jpg"]}


def test_one_picture_the_pack_holds_already_is_only_deleted(client, config, with_pictures):
    csrf, up, pack_dir = with_pictures
    (config.stl_dl_path / "painted.jpg").unlink()
    _csrf_token, report = _precheck(client)
    _approve(client, up.unit.unit_id, csrf)

    (result,) = run_batch(config).results

    assert result.note.endswith(" The pack already had the picture beside the archive.")
    assert list(config.stl_dl_path.iterdir()) == []
    assert _pictures(pack_dir) == {"render.jpg": BOTH["render.jpg"]}


def test_a_tick_given_against_another_pack_is_not_applied(client, config, same_archive):
    csrf, up = same_archive
    delete_choices.approve(
        config.config_path, unit_id=up.unit.unit_id, pack_id=up.same_archive.pack_id + 999,
        pack_name="Other", source_name="Dragon",
    )

    _csrf_token, report = _precheck(client)

    (plan,) = report.unit_plans
    assert not plan.delete_approved


def test_the_pop_up_says_nothing_was_proven_and_its_form_confirms(client, config, same_archive, caplog):
    csrf, up = same_archive

    fragment = client.get(
        f"/admin/import/units/{up.unit.unit_id}/delete-now/confirm", headers={"HX-Request": "true"}
    ).text

    assert "<html" not in fragment
    assert "Deleting the download cannot be undone." in fragment
    assert "<dd>Dragon.zip</dd>" in fragment
    assert '<input type="hidden" name="confirmed" value="yes">' in fragment
    page = client.get(f"/admin/import/units/{up.unit.unit_id}/delete-now/confirm").text
    assert "<h2>Delete “Dragon”?</h2>" in page

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        response = client.post(
            f"/admin/import/units/{up.unit.unit_id}/delete-now",
            data={"csrf_token": _csrf(fragment), "confirmed": "yes"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        settled = _settled(client, up.unit.unit_id)

    assert "Deleted: you confirmed that the pack “Dragon” was made from this archive" in settled
    assert not (config.stl_dl_path / "Dragon.zip").exists()
    [(level, deleting), (_, deleted)] = _logged(caplog)
    assert level == "INFO" and "the files were not compared one by one" in deleting
    assert deleted == "owner deleted the download “Dragon”: Dragon.zip from stl_dl"


def test_delete_now_without_the_confirmation_is_refused(client, config, same_archive):
    csrf, up = same_archive

    response = _delete_now(client, up.unit.unit_id, csrf)

    assert response.status_code == 400
    assert (config.stl_dl_path / "Dragon.zip").exists()


def test_a_download_changed_since_the_pre_check_is_kept(client, config, same_archive):
    csrf, up = same_archive
    _zip(config.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "arm.stl": ARM, "leg.stl": b"new"})

    _delete_now(client, up.unit.unit_id, csrf, confirmed="yes")
    settled = _settled(client, up.unit.unit_id)

    assert "is no longer the archive “Dragon” was made from. Press Prepare again." in settled
    assert (config.stl_dl_path / "Dragon.zip").exists()


def test_the_states_are_those_of_the_pre_check_they_were_asked_from(client, config, contained):
    csrf, up = contained
    _zip(config.stl_dl_path / "Dragon again.zip", {"body.stl": forge_same_crc(BODY)})
    _delete_now(client, up.unit.unit_id, csrf)
    _settled(client, up.unit.unit_id)
    assert client.app.state.download_deletions.state_of(
        up.unit.unit_id, client.app.state.pipeline_jobs.current.payload.generated_at
    ).status == KEPT

    _precheck(client)

    assert "Kept: " not in client.get("/admin/import").text


# --- a lone picture that belongs to no download ---


PHOTO = "photo_2026-10-02_21-26-31.jpg"


def _photo(path, colour=(40, 60, 200)):
    from PIL import Image

    Image.new("RGB", (900, 600), colour).save(path, format="JPEG")
    return path


@pytest.fixture
def stray_photo(client, config):
    """A photo in stl_dl named after no download, which belongs to no
    pack - beside a download it could be put with, so the row offers
    "Cover of…" as well."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"body.stl": BODY})
    _photo(config.stl_dl_path / PHOTO)
    csrf, report = _precheck(client)
    (up,) = [up for up in report.unit_plans if up.unit.display_name == PHOTO]
    assert up.needs_attention_reasons == [NeedsAttentionReason.UNRECOGNIZED_FORMAT]
    return csrf, up


def _attention(page):
    start = page.index("<h4>Attention required")
    return page[start:page.index("</table>", start)]


def _confirm_delete(client, unit_id):
    """What the pop-up's form sends: a plain post, then the page again."""
    fragment = client.get(f"/admin/import/units/{unit_id}/delete-now/confirm", headers={"HX-Request": "true"}).text
    return client.post(
        f"/admin/import/units/{unit_id}/delete-now",
        data={"csrf_token": _csrf(fragment), "confirmed": "yes"},
        follow_redirects=False,
    )


def test_a_lone_picture_s_row_shows_it_and_offers_delete(client, stray_photo):
    _csrf_token, up = stray_photo
    unit_id = up.unit.unit_id

    section = _attention(client.get("/admin/import").text)

    # Its picture sits between Item and Reason(s), enlarged on a dwell.
    assert "<tr><th>Item</th><th>Picture</th><th>Issue</th>" in section
    assert f'<span data-preview="/admin/import/units/{unit_id}/cover?size=full"' in section
    assert f'<img src="/admin/import/units/{unit_id}/cover?size=thumb"' in section
    # Under the "Cover of…" box, a Delete… behind a pop-up.
    assert f'id="cover-of-cell-{unit_id}"' in section
    assert f'id="{deletion_cell_id(unit_id)}"' in section
    assert f'data-fetch-modal="Delete “{PHOTO}”?">Delete…</a>' in section
    assert "Without a choice, the picture stays in the download folder." in section


def test_the_lone_picture_is_its_rows_picture(client, config, stray_photo):
    _csrf_token, up = stray_photo

    row = client.get(f"/admin/import/units/{up.unit.unit_id}/cover")
    panel = client.get(f"/admin/import/units/{up.unit.unit_id}/cover", params={"size": "full"})

    assert row.status_code == panel.status_code == 200
    assert row.headers["content-type"] == "image/jpeg"
    assert row.headers["etag"] != panel.headers["etag"]
    assert (config.stl_dl_path / PHOTO).exists()


def test_a_lone_clip_wearing_a_picture_s_name_is_shown_by_a_frame_of_it(client, config, make_video):
    """An orphan carries no sidecar list to say what it is, so its kind is
    read by the scanner's own rule: an MP4 named `.jpg` is a clip."""
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    make_video(config.stl_dl_path / "turntable.mp4", size=320)
    (config.stl_dl_path / "turntable.mp4").rename(config.stl_dl_path / "turntable.jpg")
    _csrf_token, report = _precheck(client)
    (up,) = report.unit_plans

    resp = client.get(f"/admin/import/units/{up.unit.unit_id}/cover")

    assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"
    assert len(resp.content) > 100


def test_the_pop_up_shows_the_picture_and_its_form_deletes_only_that(client, config, stray_photo, caplog):
    from omnichest3d.planning import cover_choices

    csrf, up = stray_photo
    unit_id = up.unit.unit_id
    wyvern = next(p for p in client.app.state.pipeline_jobs.current.payload.unit_plans if p is not up)
    cover_choices.set_for(
        config.config_path, unit_id=unit_id, target_unit_id=wyvern.unit.unit_id, source_name=PHOTO,
        target_name="Wyvern",
    )

    fragment = client.get(f"/admin/import/units/{unit_id}/delete-now/confirm", headers={"HX-Request": "true"}).text

    assert "<html" not in fragment
    assert "This file belongs to no download in this list." in fragment
    assert f'<img src="/admin/import/units/{unit_id}/cover?size=full" alt="{PHOTO}">' in fragment
    assert f"<dd>{PHOTO}</dd>" in fragment
    assert "The pack" not in fragment
    assert '<input type="hidden" name="confirmed" value="yes">' in fragment
    assert f"<h2>Delete “{PHOTO}”?</h2>" in client.get(f"/admin/import/units/{unit_id}/delete-now/confirm").text

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        response = _confirm_delete(client, unit_id)
        assert response.status_code == 303 and response.headers["location"] == "/admin/import"
        settled = _settled(client, unit_id)

    assert "Deleted: you confirmed that no download needs this file." in settled
    assert not (config.stl_dl_path / PHOTO).exists()
    assert (config.stl_dl_path / "Wyvern.zip").exists()
    assert _logged(caplog) == [
        (
            "INFO",
            f"owner is deleting the download “{PHOTO}”: {PHOTO} from stl_dl - "
            "you confirmed that no download needs this file",
        ),
        ("INFO", f"owner deleted the download “{PHOTO}”: {PHOTO} from stl_dl"),
    ]
    # Where it was to go is spent, as a run forgets it.
    assert cover_choices.load(config.config_path) == {}


def test_once_deleted_the_row_offers_nothing_more_and_asks_for_no_picture(client, stray_photo):
    _csrf_token, up = stray_photo
    unit_id = up.unit.unit_id
    _confirm_delete(client, unit_id)

    # The answer that says so empties the "Cover of…" box above it...
    answer = _settled(client, unit_id)
    assert f'<div id="cover-of-cell-{unit_id}" hx-swap-oob="true"></div>' in answer

    # ...and the page drawn from now on leaves it out, with no picture to fetch.
    section = _attention(client.get("/admin/import").text)
    assert f'id="cover-of-cell-{unit_id}"' not in section
    assert f"/admin/import/units/{unit_id}/cover" not in section
    assert 'title="Deleted from the download folder"' in section
    assert ">Delete…</a>" not in section
    assert "Deleted from the download folder." in section
    assert "the run leaves it in the download folder" not in section


def test_a_lone_picture_is_not_deleted_without_the_confirmation(client, config, stray_photo):
    csrf, up = stray_photo

    response = _delete_now(client, up.unit.unit_id, csrf)

    assert response.status_code == 400
    assert (config.stl_dl_path / PHOTO).exists()


def test_a_picture_that_changed_since_the_pre_check_is_kept(client, config, stray_photo, caplog):
    _csrf_token, up = stray_photo
    # Still arriving, or replaced under the same name: not the file looked at.
    with open(config.stl_dl_path / PHOTO, "ab") as more:
        more.write(b"\0" * 100)

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        _confirm_delete(client, up.unit.unit_id)
        settled = _settled(client, up.unit.unit_id)

    assert "Kept: the file changed after Prepare, and may still be arriving." in settled
    assert ">Delete…</a>" in settled  # can be pressed again
    assert (config.stl_dl_path / PHOTO).exists()
    [(level, message)] = _logged(caplog)
    assert level == "INFO" and message.startswith(f"owner kept the download “{PHOTO}”: it changed after the pre-check")


def test_a_picture_already_gone_says_so_rather_than_deleted(client, config, stray_photo):
    _csrf_token, up = stray_photo
    (config.stl_dl_path / PHOTO).unlink()

    _confirm_delete(client, up.unit.unit_id)
    settled = _settled(client, up.unit.unit_id)

    assert f"Not deleted. {PHOTO} could not be read: No such file or directory." in settled
    assert "Deleted:" not in settled


def test_a_lone_picture_gets_no_delete_it_in_the_run_box(client, config, stray_photo):
    csrf, up = stray_photo

    cell = _approve(client, up.unit.unit_id, csrf)

    assert "Prepare's list is gone" in cell.text
    assert delete_choices.load(config.config_path) == {}


def test_a_picture_in_a_pack_set_offers_no_delete_now(client, config):
    from omnichest3d.planning import pack_sets

    _zip(config.stl_dl_path / "Wyvern.zip", {"body.stl": BODY})
    _photo(config.stl_dl_path / PHOTO)
    _csrf_token, report = _precheck(client)
    ids = {up.unit.display_name: up.unit.unit_id for up in report.unit_plans}
    for name, unit_id in ids.items():
        pack_sets.set_for(config.config_path, unit_id=unit_id, name="Wyvern set", source_name=name)
    csrf, report = _precheck(client)
    (up,) = [up for up in report.unit_plans if up.unit.display_name == PHOTO]
    assert up.pack_set == "Wyvern set"

    page = client.get("/admin/import").text

    assert ">Delete…</a>" not in page
    assert "Prepare's list is gone" in _delete_now(client, up.unit.unit_id, csrf, confirmed="yes").text
    assert (config.stl_dl_path / PHOTO).exists()


def test_a_picture_saved_without_its_extension_gets_what_a_lone_picture_has(client, config):
    """The live `NV Miniatures August 2026.part1_6`, a JPEG saved without
    `.jpg`, was an Unrecognized item. Told by its bytes, it has the picture,
    the "Cover of…" box and Delete…, and its row says why."""
    nameless = "NV Miniatures August 2026.part1_6"
    _zip(config.stl_dl_path / "Wyvern.zip", {"body.stl": BODY})
    _photo(config.stl_dl_path / nameless)
    _csrf_token, report = _precheck(client)
    (up,) = [up for up in report.unit_plans if up.unit.display_name == nameless]
    unit_id = up.unit.unit_id

    section = _attention(client.get("/admin/import").text)

    assert f'<img src="/admin/import/units/{unit_id}/cover?size=thumb"' in section
    assert f'id="cover-of-cell-{unit_id}"' in section
    assert f'data-fetch-modal="Delete “{nameless}”?">Delete…</a>' in section
    assert f"The content of “{nameless}” says what the file is: a JPEG picture." in section
    assert client.get(f"/admin/import/units/{unit_id}/cover").headers["content-type"] == "image/jpeg"


# --- an Unrecognized item ---


STRAY = "NV Miniatures August 2026.part1_7"


@pytest.fixture
def unrecognized(client, config):
    """A file the tool can't use: not a model, an archive, a picture or a
    clip, by its name or by its bytes."""
    _zip(config.stl_dl_path / "Wyvern.zip", {"body.stl": BODY})
    (config.stl_dl_path / STRAY).write_bytes(b"nothing any format starts with " * 40)
    csrf, report = _precheck(client)
    (up,) = [up for up in report.unit_plans if up.unit.display_name == STRAY]
    assert up.needs_attention_reasons == [NeedsAttentionReason.UNRECOGNIZED_FORMAT]
    return csrf, up


def _row_of(section, name):
    start = section.index(name)
    return section[section.rindex("<tr", 0, start):section.index("</tr>", start)]


def test_an_unrecognized_item_s_description_holds_delete_and_a_help_mark(client, unrecognized):
    _csrf_token, up = unrecognized
    unit_id = up.unit.unit_id

    row = _row_of(_attention(client.get("/admin/import").text), STRAY)

    description = row[row.index('<td class="report-desc">'):]
    assert f'id="{deletion_cell_id(unit_id)}"' in description
    assert f'data-fetch-modal="Delete “{STRAY}”?">Delete…</a>' in description
    assert f'aria-describedby="unrecognized-help-{unit_id}"' in description
    # The sentence is the (?)'s, not said beside it as well.
    assert description.count("The run ignores the file, which stays in the download folder until ") == 1
    # A run leaves it there, so the (?) says nothing of a move.
    assert "_orphaned_" not in description
    # No picture to put with a pack, so no "Cover of…" box.
    assert "cover-of-cell" not in row


def test_the_pop_up_shows_its_name_and_size_and_its_form_deletes_it(client, config, unrecognized, caplog):
    _csrf_token, up = unrecognized
    unit_id = up.unit.unit_id

    fragment = client.get(f"/admin/import/units/{unit_id}/delete-now/confirm", headers={"HX-Request": "true"}).text
    with caplog.at_level(logging.INFO, logger=DELETIONS):
        response = _confirm_delete(client, unit_id)
        settled = _settled(client, unit_id)

    assert "Deleting the file from the download folder cannot be undone." in fragment
    assert f"<dd>{STRAY}</dd>" in fragment and "<dd>1.24 KB</dd>" in fragment
    assert "<img" not in fragment
    assert response.status_code == 303
    assert "Deleted: you confirmed that the tool can" in settled
    assert not (config.stl_dl_path / STRAY).exists()
    assert (config.stl_dl_path / "Wyvern.zip").exists()
    said = [message for _level, message in _logged(caplog)]
    assert said[-1] == f"owner deleted the download “{STRAY}”: {STRAY} from stl_dl"
    # The page drawn from now on says it went.
    row = _row_of(_attention(client.get("/admin/import").text), STRAY)
    assert "Deleted from the download folder." in row
    assert ">Delete…</a>" not in row


def test_an_unrecognized_item_is_not_deleted_without_the_confirmation(client, config, unrecognized):
    csrf, up = unrecognized

    response = _delete_now(client, up.unit.unit_id, csrf)

    assert response.status_code == 400
    assert (config.stl_dl_path / STRAY).exists()


def test_the_stored_copy_says_what_to_do_without_a_button(config, unrecognized):
    """A copy that cannot be edited has no button: the sentence is said."""
    _csrf_token, up = unrecognized
    from omnichest3d.planning.dryrun import run_dry_run
    from omnichest3d.report.render import render_dry_run_html

    row = _row_of(_attention(render_dry_run_html(run_dry_run(config))), STRAY)

    assert "use this file. Deal with it yourself in the download folder.<" in row
    assert "Delete…" not in row


# --- a set the scan joined ---

RAR_FIXTURES = Path(__file__).parent / "rar_volume_fixtures"
VOLUMES = ("Alpha.rar", "Beta.rar", "Gamma.rar")


@pytest.fixture
def joined_set(client, config):
    """The tithe set filed by a run; then its three volumes downloaded
    again under names with nothing in common, the pack set "Twin Suns"
    typed on each row, and a name, a category and a library typed on the
    first volume's row too, before the join."""
    parts = sorted(RAR_FIXTURES.glob("tithe.part*.rar"))
    for part in parts:
        shutil.copy2(part, config.stl_dl_path / part.name)
    run_batch(config)
    assert not any(config.stl_dl_path.iterdir())
    for part, name in zip(parts, VOLUMES, strict=True):
        shutil.copy2(part, config.stl_dl_path / name)
        pack_sets.set_for(config.config_path, unit_id=unit_id_of_name(name), name="Twin Suns", source_name=name)
    first = unit_id_of_name(VOLUMES[0])
    name_overrides.set_name(config.config_path, unit_id=first, name="Fusiliers", source_name=VOLUMES[0])
    pack_categories.set_for(config.config_path, unit_id=first, category="Infantry", source_name=VOLUMES[0])
    pack_libraries.set_for(config.config_path, unit_id=first, library=1, source_name=VOLUMES[0])
    csrf, report = _precheck(client)
    (up,) = report.unit_plans
    assert len(up.unit.sources) == 3
    assert up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    return csrf, up


def test_delete_now_forgets_the_volumes_of_a_joined_set(client, config, joined_set):
    """What was typed on each volume's own row is spent with the joined
    archive, as a run forgets it: a later file saved under a volume's name
    is not put in a set nobody typed for it."""
    csrf, up = joined_set

    _delete_now(client, up.unit.unit_id, csrf)
    settled = _settled(client, up.unit.unit_id)

    assert "Deleted: " in settled
    assert not any(config.stl_dl_path.iterdir())
    assert pack_sets.load(config.config_path) == {}
    assert name_overrides.load(config.config_path) == {}
    assert pack_categories.load(config.config_path) == {}
    assert pack_libraries.load(config.config_path) == {}

    shutil.copy2(RAR_FIXTURES / "whole.rar", config.stl_dl_path / VOLUMES[0])
    _csrf_again, report = _precheck(client)
    (later,) = report.unit_plans
    assert later.pack_set == ""
    assert NeedsAttentionReason.PACK_SET_INCOMPLETE not in later.needs_attention_reasons
