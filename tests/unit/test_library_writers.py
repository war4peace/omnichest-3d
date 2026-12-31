"""Every writer in the pack's own library, and read-only libraries
browse-only: each writer contained by the library its pack is in and refused
up front, in one sentence, when that library cannot be written; the OSErrors
that used to escape as a 500, or end a run, given a sentence; the previews a
read-only library owes, written once it is writable; the movers' lock over
their own library; a tidy-up's journal paths; and the intake gate on the
default library."""

import dataclasses
import errno
import struct
import io
import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_runner import _cube_stl_bytes, _doom_shaper, _make_zip
from tests.unit.test_thumbnailing import _write_cube_stl
from tests.unit.test_webui_import import _csrf, _login_as_admin, _wait
from omnichest3d import access_problems, library_db, library_folders
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import content_index, covers, library_moves, merge, recategorize, renaming
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution import thumbnailing
from omnichest3d.execution.journal import JournalWriter
from omnichest3d.execution.library_import import intake_refusal
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.execution.cut_off_run import tidy
from omnichest3d.planning import dryrun, overlap_choices
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, RealUnitOutcome
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app
from tests.said import said_by
from tests.unit.test_cut_off_run import _cut_off

READ_ONLY = "“Models” is read-only (the share is mounted read-only), so nothing in it can be"

#: Kept before any test patches it: library_folders.os IS os, so a patch
#: there is a patch of os.statvfs itself.
_STATVFS = os.statvfs


def _read_only(monkeypatch, *libraries: Path) -> None:
    """What a share mounted read-only says to statvfs - the only thing
    library_folders.state asks. The folders stay writable underneath, so
    a writer that wrote anyway would be seen to. Each call names every
    library that is read-only from then on."""
    named = {str(library) for library in libraries}

    def statvfs(path):
        found = _STATVFS(path)
        if str(path) in named:
            return os.statvfs_result((*found[:8], found.f_flag | os.ST_RDONLY, found.f_namemax))
        return found

    monkeypatch.setattr(library_folders.os, "statvfs", statvfs)


def _writable_again(monkeypatch) -> None:
    monkeypatch.setattr(library_folders.os, "statvfs", _STATVFS)


def _for_runs(config):
    """The config a run can file into on any test machine: no free-space
    floor, and no backfill chained after it."""
    for share in (config.stl_dl_path, config.stl_tmp_path):
        share.mkdir(exist_ok=True)
    return dataclasses.replace(config, free_space_floor_gb=0.0, free_space_safety_margin=1.0, render_after_run=False)


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _id(config, name: str) -> int:
    conn = _conn(config)
    try:
        return conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _row(config, pack_id: int):
    conn = _conn(config)
    try:
        return library_db.get_pack(conn, pack_id)
    finally:
        conn.close()


def _tree(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


def _two_libraries(tmp_path):
    """stl_lib with Cat/Alpha, Models with Cat/Dragon and Cat/Wyvern, all
    adopted."""
    config = _config(tmp_path)
    _pack(tmp_path / "stl_lib", "Cat", "Alpha")
    _pack(tmp_path / "Models", "Cat", "Dragon")
    _pack(tmp_path / "Models", "Cat", "Wyvern")
    reconcile_library(config)
    return config


# --- each writer in its own library ---


def test_a_pack_in_the_second_library_is_renamed_and_recategorized_within_it(tmp_path):
    config = _two_libraries(tmp_path)
    dragon = _id(config, "Dragon")
    conn = _conn(config)
    try:
        renaming.apply_rename(conn, config, renaming.plan_rename(conn, config, pack_id=dragon, new_name="Drake"))
        plan = recategorize.plan_recategorize(conn, config, pack_ids=[dragon], category="Fantasy")
        result = recategorize.apply_recategorize(conn, config, plan)
    finally:
        conn.close()

    assert result.moved == (dragon,)
    assert (tmp_path / "Models" / "Fantasy" / "Drake" / "Dragon.stl").is_file()
    # The category folder is made in the pack's own library, not the first.
    assert not (tmp_path / "stl_lib" / "Fantasy").exists()
    row = _row(config, dragon)
    assert row["stl_out_path"] == str(tmp_path / "Models" / "Fantasy" / "Drake") and row["folder_id"] == 2


def test_a_selection_across_libraries_is_recategorized_each_in_its_own(tmp_path):
    config = _two_libraries(tmp_path)
    conn = _conn(config)
    try:
        plan = recategorize.plan_recategorize(
            conn, config, pack_ids=[_id(config, "Alpha"), _id(config, "Dragon")], category="Fantasy"
        )
        recategorize.apply_recategorize(conn, config, plan)
    finally:
        conn.close()

    assert plan.new_in == ("stl_lib", "Models") and plan.library_count == 2
    assert (tmp_path / "stl_lib" / "Fantasy" / "Alpha").is_dir()
    assert (tmp_path / "Models" / "Fantasy" / "Dragon").is_dir()


def test_a_merge_lands_in_its_packs_library_under_that_librarys_id(tmp_path):
    config = _two_libraries(tmp_path)
    conn = _conn(config)
    try:
        plan = merge.plan_merge(
            conn, config, pack_ids=[_id(config, "Dragon"), _id(config, "Wyvern")], category="Cat", folder_name="Both"
        )
        result = merge.apply_merge(conn, config, plan, merged_by=None)
    finally:
        conn.close()

    assert result.destination == tmp_path / "Models" / "Cat" / "Both"
    row = _row(config, result.pack_id)
    assert row["folder_id"] == 2
    assert row["unit_id"] == merge._merged_unit_id("Cat/Both", 2)


def test_a_merge_across_libraries_is_refused_on_the_form(tmp_path):
    config = _two_libraries(tmp_path)
    ids = [_id(config, "Alpha"), _id(config, "Dragon")]
    conn = _conn(config)
    try:
        with pytest.raises(merge.MergeRefused, match="Move the packs to one library first"):
            merge.plan_merge(conn, config, pack_ids=ids, category="Cat", folder_name="Both")
    finally:
        conn.close()

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        page = client.get("/admin/packs/merge", params={"ids": ids}).text

    assert "Move the packs to one library first" in page
    assert 'action="/admin/packs/merge/preview"' not in page


def test_a_pack_in_the_second_library_is_deleted_from_it(tmp_path):
    config = _two_libraries(tmp_path)
    dragon = _id(config, "Dragon")

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        page = client.get(f"/packs/{dragon}")
        response = client.post(
            f"/packs/{dragon}/delete", data={"csrf_token": _csrf(page.text)}, follow_redirects=False
        )

    assert response.headers["location"] == "/packs"
    assert not (tmp_path / "Models" / "Cat" / "Dragon").exists()
    assert _row(config, dragon) is None


# --- a read-only library refuses every writer up front ---


def test_a_rename_in_a_read_only_library_is_refused_before_anything_moves(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    _read_only(monkeypatch, tmp_path / "Models")
    before = _tree(tmp_path / "Models")
    conn = _conn(config)
    try:
        with pytest.raises(renaming.RenameRefused) as refused:
            renaming.plan_rename(conn, config, pack_id=_id(config, "Dragon"), new_name="Drake")
    finally:
        conn.close()

    assert str(refused.value) == f"{READ_ONLY} renamed."
    assert _tree(tmp_path / "Models") == before


def test_a_recategorization_leaves_a_read_only_librarys_packs_and_moves_the_rest(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    _read_only(monkeypatch, tmp_path / "Models")
    before = _tree(tmp_path / "Models")
    conn = _conn(config)
    try:
        plan = recategorize.plan_recategorize(
            conn, config, pack_ids=[_id(config, "Alpha"), _id(config, "Dragon")], category="Fantasy"
        )
        recategorize.apply_recategorize(conn, config, plan)
    finally:
        conn.close()

    assert plan.refusals == (("Dragon", f"{READ_ONLY} moved to another category."),)
    assert [move.display_name for move in plan.moves] == ["Alpha"]
    assert _tree(tmp_path / "Models") == before
    assert (tmp_path / "stl_lib" / "Fantasy" / "Alpha").is_dir()


def test_a_merge_in_a_read_only_library_is_refused(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    _read_only(monkeypatch, tmp_path / "Models")
    before = _tree(tmp_path / "Models")
    conn = _conn(config)
    try:
        with pytest.raises(merge.MergeRefused, match=re.escape(f"{READ_ONLY} merged.")):
            merge.plan_merge(
                conn, config, pack_ids=[_id(config, "Dragon"), _id(config, "Wyvern")],
                category="Cat", folder_name="Both",
            )
    finally:
        conn.close()
    assert _tree(tmp_path / "Models") == before


def test_a_delete_in_a_read_only_library_is_refused_on_its_confirmation(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    dragon = _id(config, "Dragon")
    _read_only(monkeypatch, tmp_path / "Models")
    before = _tree(tmp_path / "Models")

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        confirm = client.get(f"/packs/{dragon}/delete/confirm").text
        page = client.get(f"/packs/{dragon}")
        response = client.post(
            f"/packs/{dragon}/delete", data={"csrf_token": _csrf(page.text)}, follow_redirects=False
        )

    assert f"{READ_ONLY} deleted." in confirm
    assert f'action="/packs/{dragon}/delete"' not in confirm
    assert "error" in said_by(response)
    assert _tree(tmp_path / "Models") == before
    assert _row(config, dragon) is not None


def test_the_docks_delete_keeps_a_read_only_librarys_packs_and_says_so(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    ids = [_id(config, "Alpha"), _id(config, "Dragon")]
    _read_only(monkeypatch, tmp_path / "Models")

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        confirm = client.get("/admin/packs/delete", params={"ids": ids}).text

    confirm = " ".join(confirm.split())
    assert f"{READ_ONLY} deleted. One selected pack is in it, and stays: Dragon." in confirm
    assert "Delete 1 pack</button>" in confirm
    # Both are sent: the delete refuses Dragon again, so the result names
    # it and the selection keeps it.
    assert f'name="ids" value="{ids[0]}"' in confirm and f'name="ids" value="{ids[1]}"' in confirm


def test_the_pack_page_and_the_dock_are_browse_only_for_a_read_only_library(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    dragon, alpha = _id(config, "Dragon"), _id(config, "Alpha")
    _read_only(monkeypatch, tmp_path / "Models")
    sentence = f"{READ_ONLY} renamed, moved or deleted."

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        pack_page = client.get(f"/packs/{dragon}").text
        writable_page = client.get(f"/packs/{alpha}").text
        listing = client.get("/packs").text

    assert sentence in pack_page
    assert f'href="/packs/{dragon}/rename"' not in pack_page
    assert f'href="/packs/{dragon}/delete/confirm"' not in pack_page
    assert f"/admin/packs/library?ids={dragon}" not in pack_page
    assert f"/admin/packs/library?ids={alpha}" in writable_page
    # Choosing a cover writes only the database, so it stays.
    assert f'href="/packs/{dragon}/cover/choose"' in pack_page
    assert f'href="/packs/{alpha}/rename"' in writable_page and sentence not in writable_page
    # Each tick carries its library's sentence, and the five folder movers
    # are the dock's buttons that a refusal greys (base.html).
    listing = " ".join(listing.split())
    assert f'value="{dragon}" aria-label="Select Dragon" data-write-refusal="{sentence}"' in listing
    assert 'aria-label="Select Alpha">' in listing
    assert listing.count("data-selection-writes formmethod") == 5


def test_a_share_that_comes_back_gets_its_buttons_back_at_the_next_page(tmp_path, monkeypatch):
    """A remembered refusal is asked again by the page, or a share that
    came back would keep its buttons hidden with nothing left to press."""
    config = _two_libraries(tmp_path)
    dragon = _id(config, "Dragon")
    _read_only(monkeypatch, tmp_path / "Models")
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        assert f'href="/packs/{dragon}/rename"' not in client.get(f"/packs/{dragon}").text
        _writable_again(monkeypatch)

        assert f'href="/packs/{dragon}/rename"' in client.get(f"/packs/{dragon}").text


def test_the_rename_form_says_why_instead_of_asking_for_a_name(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    dragon = _id(config, "Dragon")
    _read_only(monkeypatch, tmp_path / "Models")

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        form = client.get(f"/packs/{dragon}/rename").text

    assert f"{READ_ONLY} renamed." in form and 'name="new_name"' not in form


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


def _adding_to_dragon(tmp_path):
    """A download overlapping the pack Dragon in Models, with "add its new
    files to Dragon" chosen while Models could still be written."""
    config = _for_runs(_config(tmp_path))
    body, arm = b"solid body " * 250, b"solid arm " * 250
    pack = _pack(tmp_path / "Models", "Cat", "Dragon", {"body.stl": body, "arm.stl": arm})
    reconcile_library(config)
    content_index.index_library(config)
    _make_zip(config.stl_dl_path / "Dragon v2.zip", {"body.stl": body, "arm.stl": arm, "leg.stl": b"solid leg " * 250})
    up = next(up for up in run_dry_run(config).unit_plans if up.unit.display_name == "Dragon v2")
    overlap_choices.set_choice(
        config.config_path, unit_id=up.unit.unit_id, choice=overlap_choices.ADD,
        pack_id=_id(config, "Dragon"), pack_name="Dragon", source_name="Dragon v2",
    )
    return config, pack


def test_adding_to_a_pack_in_a_read_only_library_is_asked_again_in_the_pre_check(tmp_path, monkeypatch):
    # The run's own pre-check finds the library read-only and asks
    # again, rather than leaving it to the runner to refuse.
    config, pack = _adding_to_dragon(tmp_path)
    before = _tree(pack)
    _read_only(monkeypatch, tmp_path / "Models")

    (up,) = run_dry_run(config).unit_plans
    report = run_batch(config)

    assert up.adds_to is None
    assert up.needs_attention_reasons == [NeedsAttentionReason.OVERLAPS_A_PACK]
    assert "“Models” is read-only, so nothing can be added to “Dragon”." in up.notes
    (result,) = report.results
    assert result.outcome is RealUnitOutcome.SKIPPED
    assert _tree(pack) == before
    assert (config.stl_dl_path / "Dragon v2.zip").is_file()


def test_adding_to_a_pack_whose_library_went_read_only_after_the_pre_check_is_refused_before_extracting(
    tmp_path, monkeypatch
):
    # The runner's own refusal stays, for a share that stops being
    # writable between the pre-check and the add.
    config, pack = _adding_to_dragon(tmp_path)
    before = _tree(pack)
    _read_only(monkeypatch, tmp_path / "Models")
    monkeypatch.setattr(dryrun.library_choice, "add_refusal", lambda *args: "")

    report = run_batch(config)

    (result,) = report.results
    assert result.outcome is not RealUnitOutcome.EXTRACTED
    assert result.error_detail == f"{READ_ONLY} added to."
    assert _tree(pack) == before
    assert (config.stl_dl_path / "Dragon v2.zip").is_file()


# --- the OSErrors that escaped ---


def test_a_rename_the_share_refuses_is_a_sentence(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    conn = _conn(config)
    try:
        plan = renaming.plan_rename(conn, config, pack_id=_id(config, "Dragon"), new_name="Drake")

        def refused(source, destination, config_path):
            raise PermissionError(errno.EACCES, "Permission denied", str(source))

        monkeypatch.setattr(renaming.library_moves, "move", refused)
        with pytest.raises(renaming.RenameRefused, match="“Dragon” could not be renamed: permission denied"):
            renaming.apply_rename(conn, config, plan)
    finally:
        conn.close()


def test_a_category_folder_that_cannot_be_made_is_that_packs_failure(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(recategorize.library_permissions, "make_dirs", read_only)
    conn = _conn(config)
    try:
        plan = recategorize.plan_recategorize(conn, config, pack_ids=[_id(config, "Dragon")], category="Fantasy")
        result = recategorize.apply_recategorize(conn, config, plan)
    finally:
        conn.close()

    assert result.failed == (("Dragon", f"could not be moved: {access_problems.READ_ONLY}"),)
    assert (tmp_path / "Models" / "Cat" / "Dragon").is_dir()


def test_a_merge_whose_folder_cannot_be_made_is_refused_with_a_sentence(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(merge.library_permissions, "make_dirs", read_only)
    conn = _conn(config)
    try:
        plan = merge.plan_merge(
            conn, config, pack_ids=[_id(config, "Dragon"), _id(config, "Wyvern")], category="New", folder_name="Both"
        )
        with pytest.raises(merge.MergeRefused, match="could not create .*read-only"):
            merge.apply_merge(conn, config, plan, merged_by=None)
    finally:
        conn.close()
    assert (tmp_path / "Models" / "Cat" / "Dragon").is_dir() and (tmp_path / "Models" / "Cat" / "Wyvern").is_dir()


def test_a_pack_sets_cover_that_cannot_be_copied_does_not_end_the_run(tmp_path, monkeypatch):
    cfg = _for_runs(_config(tmp_path, "stl_out"))
    _doom_shaper(cfg)
    _make_zip(cfg.stl_dl_path / "Zebra.zip", {"Zebra.stl": _cube_stl_bytes()})
    real = library_moves.copying.copy_file

    def no_room_for_pictures(source, dest, *args, **kwargs):
        if Path(source).suffix == ".jpg":
            raise OSError(errno.ENOSPC, "No space left on device", str(dest))
        return real(source, dest, *args, **kwargs)

    monkeypatch.setattr(library_moves.copying, "copy_file", no_room_for_pictures)

    report = run_batch(cfg)

    (formed,) = report.pack_sets
    assert formed.formed is True
    assert "could not be added to the pack, and stays in the download folder: no space left on device" in formed.detail
    assert (cfg.stl_dl_path / "H3rb Creator - Doom Shaper TDAR.jpg").is_file()
    # The run went on past it.
    assert (cfg.stl_out_path / "_UNSORTED" / "Zebra" / "Zebra.stl").is_file()


def test_an_orientation_save_whose_render_fails_still_answers(tmp_path):
    config = _two_libraries(tmp_path)
    dragon = _id(config, "Dragon")
    conn = _conn(config)
    model = library_db.list_models(conn, dragon)[0]
    conn.close()

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        page = client.get(f"/packs/{dragon}")

        def broken(*args, **kwargs):
            raise OSError(errno.EIO, "Input/output error")

        client.app.state.thumbnail_renderer.render = broken
        response = client.post(
            f"/packs/{dragon}/models/{model['id']}/orientation",
            data={"orientation": "1,0,0,0,0,-1,0,1,0", "csrf_token": _csrf(page.text)},
        )

    assert response.status_code == 200
    conn = _conn(config)
    try:
        assert conn.execute("SELECT orientation FROM models WHERE id = ?", (model["id"],)).fetchone()[0]
    finally:
        conn.close()


def test_a_preview_the_share_refuses_costs_the_preview_alone(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _write_cube_stl(tmp_path / "stl_lib" / "cube.stl")

    def refused(preview, data):
        raise PermissionError(errno.EACCES, "Permission denied", str(preview))

    monkeypatch.setattr(thumbnailing, "_write_preview", refused)
    render = thumbnailing._render_small_and_save_preview(
        config, tmp_path / "stl_lib" / "cube.stl", library_root=tmp_path / "stl_lib"
    )

    assert render.image is not None and not render.preview_owed
    assert "full-size preview not written: permission denied" in render.note


def test_a_preview_a_read_only_share_refuses_at_the_write_is_owed(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _write_cube_stl(tmp_path / "stl_lib" / "cube.stl")

    def read_only(preview, data):
        raise OSError(errno.EROFS, "Read-only file system", str(preview))

    monkeypatch.setattr(thumbnailing, "_write_preview", read_only)
    render = thumbnailing._render_small_and_save_preview(
        config, tmp_path / "stl_lib" / "cube.stl", library_root=tmp_path / "stl_lib"
    )

    assert render.image is not None and render.preview_owed


def test_a_video_cover_in_a_library_that_refuses_its_poster_still_gets_its_picture(tmp_path, monkeypatch, make_video):
    config = _config(tmp_path)
    pack = tmp_path / "stl_lib" / "Cat" / "Clip"
    make_video(pack / "turntable.mp4")
    (pack / "Clip.stl").write_bytes(b"solid clip")
    reconcile_library(config)
    pack_id = _id(config, "Clip")
    conn = _conn(config)
    library_db.set_pack_cover(
        conn, pack_id, f"{IMG_FOLDER_NAME}/turntable.poster.jpg", covers.COVER_SOURCE_ADMIN, "x",
        video_path="turntable.mp4",
    )

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(covers.library_permissions, "make_dirs", read_only)
    try:
        assert covers.render_and_record(conn, pack_id, pack) is True
        assert library_db.get_pack_cover_generated_at(conn, pack_id) is not None
    finally:
        conn.close()
    assert not (pack / IMG_FOLDER_NAME).exists()


def test_access_problems_says_read_only_and_does_not_send_anyone_to_new_permissions(tmp_path):
    tally = access_problems.Tally()

    reason = tally.add(tmp_path / "x", OSError(errno.EROFS, "Read-only file system"), doing="write")

    assert reason == "read-only (the share is mounted read-only)"
    summary = tally.summary("the library")
    assert "1 of them because the share is mounted read-only." in summary
    assert access_problems.ADVICE not in summary


# --- previews owed ---


def _owed(config, model_id: int) -> int:
    conn = _conn(config)
    try:
        return conn.execute("SELECT preview_owed FROM models WHERE id = ?", (model_id,)).fetchone()[0]
    finally:
        conn.close()


def _cube_pack(tmp_path, config):
    pack = tmp_path / "Models" / "Cat" / "Cube"
    pack.mkdir(parents=True)
    _write_cube_stl(pack / "cube.stl")
    reconcile_library(config)
    conn = _conn(config)
    try:
        (model,) = library_db.list_models(conn, _id(config, "Cube"))
    finally:
        conn.close()
    return pack, model["id"]


def test_a_render_in_a_read_only_library_keeps_its_thumbnail_and_owes_its_preview(tmp_path, monkeypatch):
    config = _config(tmp_path)
    pack, model_id = _cube_pack(tmp_path, config)
    _read_only(monkeypatch, tmp_path / "Models")

    generate_missing_thumbnails(config)

    conn = _conn(config)
    try:
        assert library_db.get_thumbnail_data(conn, model_id) is not None
        assert thumbnailing.thumbnail_debt(conn, 2).previews_owed == 1
    finally:
        conn.close()
    assert _owed(config, model_id) == 1
    assert not (pack / IMG_FOLDER_NAME).exists()


def test_a_library_made_writable_is_given_its_previews_by_the_next_backfill(tmp_path, monkeypatch):
    config = _config(tmp_path)
    pack, model_id = _cube_pack(tmp_path, config)
    _read_only(monkeypatch, tmp_path / "Models")
    generate_missing_thumbnails(config)
    _writable_again(monkeypatch)

    generate_missing_thumbnails(config)

    assert (pack / IMG_FOLDER_NAME / "cube.jpg").is_file()
    assert _owed(config, model_id) == 0


def test_no_preview_is_owed_while_previews_are_off(tmp_path, monkeypatch):
    config = _config(tmp_path)
    pack, model_id = _cube_pack(tmp_path, config)
    _read_only(monkeypatch, tmp_path / "Models")

    generate_missing_thumbnails(dataclasses.replace(config, save_full_size_previews=False))

    assert _owed(config, model_id) == 0


def test_becoming_writable_starts_the_backfill_which_writes_the_previews(tmp_path, monkeypatch):
    config = _config(tmp_path)
    pack, model_id = _cube_pack(tmp_path, config)
    _read_only(monkeypatch, tmp_path / "Models")
    generate_missing_thumbnails(config)
    assert _owed(config, model_id) == 1

    with TestClient(create_app(config)) as client:
        # The startup look found it read-only still; now the share is
        # remounted writable, and the next thing to look notices.
        _writable_again(monkeypatch)
        conn = _conn(config)
        try:
            library_folders.look_at_every_library(conn)
        finally:
            conn.close()
        job = _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    assert job.status == "succeeded"
    assert (pack / IMG_FOLDER_NAME / "cube.jpg").is_file()
    assert _owed(config, model_id) == 0


def _slab_stl() -> bytes:
    """A box no turn leaves looking the same."""
    corners = [(0, 0, 0), (2, 0, 0), (2, 3, 0), (0, 3, 0), (0, 0, 20), (2, 0, 20), (2, 3, 20), (0, 3, 20)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4)]
    faces += [(1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    packed = (struct.pack("<12fH", 0, 0, 0, *corners[a], *corners[b], *corners[c], 0) for a, b, c in faces)
    return bytes(80) + struct.pack("<I", len(faces)) + b"".join(packed)


@pytest.mark.parametrize("authors", [False, True], ids=["the tool's picture", "the author's"])
def test_a_model_turned_in_a_read_only_library_has_its_picture_turned_once_it_is_writable(
    tmp_path, monkeypatch, authors
):
    """The pass kept the picture that was there and cleared the debt: the
    card showed the model turned and Explorer as it was, for good."""
    config = _config(tmp_path)
    pack, model_id = _cube_pack(tmp_path, config)
    (pack / "cube.stl").write_bytes(_slab_stl())
    generate_missing_thumbnails(config)
    picture = pack / IMG_FOLDER_NAME / "cube.jpg"
    before = picture.read_bytes()
    conn = _conn(config)
    pack_id = _id(config, "Cube")
    if authors:
        with conn:
            conn.execute("INSERT INTO pack_original_images VALUES (?, ?)", (pack_id, "_img_/cube.jpg"))
    _read_only(monkeypatch, tmp_path / "Models")

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        token = _csrf(client.get(f"/packs/{pack_id}").text)
        turned = client.post(
            f"/packs/{pack_id}/models/{model_id}/orientation",
            data={"orientation": "1,0,0,0,0,-1,0,1,0", "csrf_token": token},
        )
        assert turned.status_code == 200
        assert _owed(config, model_id) == 1 and picture.read_bytes() == before
    _writable_again(monkeypatch)
    generate_missing_thumbnails(config)

    assert _owed(config, model_id) == 0
    assert (picture.read_bytes() == before) is authors
    assert conn.execute("SELECT preview_stale FROM models").fetchone()[0] == 0
    conn.close()


def test_the_import_page_says_what_a_read_only_library_owes(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _cube_pack(tmp_path, config)
    _read_only(monkeypatch, tmp_path / "Models")
    import_mod.run_library_import(
        config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED, folder_id=2
    )
    generate_missing_thumbnails(config)

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        page = " ".join(client.get("/admin/libraries?library=2").text.split())

    models = page[page.index('id="import-library-2"') :]
    assert (
        "1 model has no large picture, because the library is read-only. "
        "The picture is made once the library is writable."
    ) in models
    stage = models[models.index('<ol class="import-stages">') : models.index("</ol>")]
    assert "Start thumbnails" not in stage


# --- the movers' lock over their own library ---


def test_a_rename_in_one_library_goes_ahead_while_another_is_imported(tmp_path):
    config = _two_libraries(tmp_path)
    alpha, dragon = _id(config, "Alpha"), _id(config, "Dragon")

    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        lock = client.app.state.library_lock
        assert lock.take(lib_lock.IMPORT, 2) is None
        token = _csrf(client.get(f"/packs/{alpha}/rename").text)

        allowed = client.post(f"/packs/{alpha}/rename", data={"csrf_token": token, "new_name": "Alef"},
                              follow_redirects=False)
        refused = client.post(f"/packs/{dragon}/rename", data={"csrf_token": token, "new_name": "Drake"},
                              follow_redirects=False)
        held = lock.holders()

    assert allowed.headers["location"] == f"/packs/{alpha}"
    assert (tmp_path / "stl_lib" / "Cat" / "Alef").is_dir()
    assert "being+walked+or+moved" in refused.headers["location"] or "error" in said_by(refused)
    assert (tmp_path / "Models" / "Cat" / "Dragon").is_dir()
    # The rename gave back only its own hold.
    assert held == [(lib_lock.IMPORT, 2)]


def test_a_mover_across_libraries_holds_the_whole_collection(tmp_path):
    config = _two_libraries(tmp_path)
    conn = _conn(config)
    try:
        assert library_folders.one_library_of(conn, [_id(config, "Dragon"), _id(config, "Wyvern")]) == 2
        assert library_folders.one_library_of(conn, [_id(config, "Alpha"), _id(config, "Dragon")]) is None
    finally:
        conn.close()


# --- the tidy-up of a run a restart cut off ---


def _an_undoable_run(tmp_path, monkeypatch):
    """A run cut off before either unit's source was deleted - the only
    run a tidy-up takes back (tests/unit/test_cut_off_run.py says why)."""
    cfg = _for_runs(_config(tmp_path, "stl_out"))
    _make_zip(cfg.stl_dl_path / "Zebra.zip", {"Zebra.stl": _cube_stl_bytes()})
    _make_zip(cfg.stl_dl_path / "Yak.zip", {"Yak.stl": _cube_stl_bytes()})

    def interrupted(journal, unit_id, display_name, raw_path, stl_dl_root):
        raise RuntimeError(f"simulated interrupt before deleting {display_name}'s source")

    monkeypatch.setattr(runner_mod, "_delete_source", interrupted)
    report = run_batch(cfg)
    _cut_off(cfg)
    assert (cfg.stl_out_path / "_UNSORTED" / "Zebra").is_dir()
    return cfg, report


def test_a_tidy_up_in_a_library_that_is_not_writable_leaves_the_unit_and_says_why(tmp_path, monkeypatch):
    """The cases a tidy-up would otherwise get wrong: a read-only share
    refuses the removal half-way, and an unmounted one reads as nothing
    to remove - and the unit's row would go with it."""
    cfg, _ = _an_undoable_run(tmp_path, monkeypatch)
    _read_only(monkeypatch, cfg.stl_out_path)

    result = tidy(cfg)

    assert result.taken_back == []
    assert {why for _, why in result.left} == {
        "“stl_out” is read-only (the share is mounted read-only), so nothing in it can be taken back."
    }
    assert (cfg.stl_out_path / "_UNSORTED" / "Zebra" / "Zebra.stl").is_file()


def test_a_tidy_up_never_removes_a_journaled_path_that_is_not_a_pack_folder(tmp_path, monkeypatch):
    cfg, report = _an_undoable_run(tmp_path, monkeypatch)
    # A journal is a file on disk, and one naming a category, or the
    # library itself, is refused rather than followed.
    with JournalWriter(cfg.config_path, report.run_id) as journal:
        journal.append("forged-1", "A category", "move", None, cfg.stl_out_path / "_UNSORTED")
        journal.append("forged-2", "Elsewhere", "move", None, tmp_path / "elsewhere")
    (tmp_path / "elsewhere").mkdir()

    result = tidy(cfg)

    unfinished = dict(result.left)
    assert "a pack folder sits 2 levels below its library's root, this is 1" in unfinished["A category"]
    assert "in neither stl_tmp nor a library" in unfinished["Elsewhere"]
    assert (cfg.stl_out_path / "_UNSORTED").is_dir() and (tmp_path / "elsewhere").is_dir()


# --- the intake gate and the default library ---


def test_the_intake_gate_closes_while_the_default_library_cannot_be_written(tmp_path, monkeypatch):
    config = _two_libraries(tmp_path)
    conn = _conn(config)
    try:
        content_index.index_library(config)
        assert intake_refusal(conn, config) is None
        _read_only(monkeypatch, tmp_path / "stl_lib")

        refusal = intake_refusal(conn, config)
        # Another library being read-only is no reason to close it.
        _read_only(monkeypatch, tmp_path / "Models")
        other = intake_refusal(conn, config)
    finally:
        conn.close()

    assert refusal == "“stl_lib” is read-only (the share is mounted read-only), so no new pack can be filed into it."
    assert other is None
