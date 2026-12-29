"""What the tool cannot access is logged with the reason and never
repaired, and is unknown rather than absent (architecture.md, "Library
permissions").

The suite runs as root, which the kernel lets past mode bits on a local
filesystem, so a chmod alone cannot produce a refusal here. The `refuse`
fixture makes listing, opening or stat-ing chosen paths fail the way a
`0000` folder does over the real root-squashed NFS export - which is
where the behaviour was measured.
"""

import errno
import io
import logging
import os
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d import access_problems, library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import covers, thumbnailing
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.macos_metadata import strip_macos_metadata
from omnichest3d.rendering.result import SkipReason
from omnichest3d.webui import downloads
from omnichest3d.webui.app import create_app
from tests.unit.test_webui_downloads import _login, _seed_pack

ACCESS_LOGGER = "omnichest3d.access"


@pytest.fixture
def refuse(monkeypatch):
    """`refuse(path, ...)` makes listing and opening those paths fail
    with EACCES; `refuse(path, stat=True)` makes stat-ing them fail too."""
    listing: set[str] = set()
    stats: set[str] = set()
    real_scandir, real_open, real_stat, real_lstat = os.scandir, os.open, os.stat, os.lstat

    def denied(path):
        return PermissionError(errno.EACCES, "Permission denied", os.fspath(path))

    def scandir(path="."):
        if os.fspath(path) in listing:
            raise denied(path)
        return real_scandir(path)

    def fake_open(path, flags, mode=0o777, *, dir_fd=None):
        if os.fspath(path) in listing:
            raise denied(path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def fake_stat(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)) and os.fspath(path) in stats:
            raise denied(path)
        return real_stat(path, *args, **kwargs)

    def fake_lstat(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)) and os.fspath(path) in stats:
            raise denied(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "lstat", fake_lstat)

    def add(*paths, stat=False):
        for path in paths:
            listing.add(os.fspath(path))
            if stat:
                stats.add(os.fspath(path))

    return add


def _config(tmp_path) -> Config:
    (tmp_path / "config").mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _pack(cfg, name, files, category=UNSORTED_CATEGORY_NAME) -> Path:
    pack = cfg.stl_out_path / category / name
    for relative_path, data in files.items():
        (pack / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (pack / relative_path).write_bytes(data)
    return pack


def _models(cfg, pack_dir) -> dict[str, int]:
    conn = library_db.connect(cfg.config_path)
    try:
        pack = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))
        return {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack["id"])}
    finally:
        conn.close()


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == ACCESS_LOGGER]


# --- the words ---


def test_the_reason_names_the_error_the_type_the_mode_and_the_owner(tmp_path):
    folder = tmp_path / "Supports"
    folder.mkdir()
    folder.chmod(0o700)
    st = folder.stat()
    exc = PermissionError(errno.EACCES, "Permission denied", str(folder))

    reason = access_problems.describe(folder, exc)

    assert reason == f"permission denied (folder, mode 0700, owner {st.st_uid}:{st.st_gid})"


def test_a_broken_symlink_says_what_it_points_at(tmp_path):
    link = tmp_path / "model.stl"
    link.symlink_to(tmp_path / "gone.stl")
    exc = FileNotFoundError(errno.ENOENT, "No such file or directory", str(link))

    assert access_problems.describe(link, exc) == (
        f"no such file or directory (broken symlink to {tmp_path / 'gone.stl'})"
    )


def test_only_a_refusal_earns_the_new_permissions_advice(tmp_path):
    tally = access_problems.Tally()
    assert tally.summary("the library") is None

    tally.add(tmp_path / "a", OSError(errno.EIO, "Input/output error"), doing="read")
    assert tally.summary("the library") == (
        "1 item(s) in the library could not be accessed; each is in the log."
    )

    tally.add(tmp_path / "b", PermissionError(errno.EACCES, "Permission denied"), doing="list")
    summary = tally.summary("the library")
    assert summary.startswith("2 item(s) in the library could not be accessed")
    assert "Tools -> New Permissions" in summary


def test_only_absence_is_absence():
    assert access_problems.is_absent(FileNotFoundError(errno.ENOENT, "gone"))
    assert access_problems.is_absent(NotADirectoryError(errno.ENOTDIR, "not a dir"))
    assert not access_problems.is_absent(PermissionError(errno.EACCES, "no"))
    assert not access_problems.is_absent(OSError(errno.ESTALE, "stale"))


# --- the walk ---


def test_a_folder_the_walk_cannot_list_is_recorded_and_logged(tmp_path, refuse, caplog):
    # Measured on the real export: os.walk's default skipped a 0000
    # folder without a word, and the scan read as complete.
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"body.stl": b"a", "Supports/arm.stl": b"b"})
    refuse(pack / "Supports")

    with caplog.at_level(logging.WARNING, logger=ACCESS_LOGGER):
        scan = scan_pack(pack)

    assert [row[0] for row in scan.model_rows] == ["body.stl"]
    assert scan.unlistable_dirs == ("Supports",)
    assert not scan.complete
    assert scan.has_unknowns
    assert scan.is_unknown("Supports/arm.stl")
    assert not scan.is_unknown("body.stl")
    assert not scan.is_unknown("Supports.stl")
    assert any(m.startswith(f"cannot list {pack / 'Supports'}: permission denied") for m in _warnings(caplog))


def test_a_pack_the_walk_cannot_list_at_all_knows_nothing(tmp_path, refuse):
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"body.stl": b"a"})
    refuse(pack)

    scan = scan_pack(pack)

    assert scan.unlistable_dirs == (".",)
    assert scan.is_unknown("body.stl")


def test_a_pack_that_vanished_is_absent_not_unknown(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=ACCESS_LOGGER):
        scan = scan_pack(tmp_path / "never-existed")

    assert scan.unlistable_dirs == ()
    assert _warnings(caplog) == []


def test_a_file_the_walk_cannot_stat_is_unknown(tmp_path, refuse):
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"body.stl": b"a", "arm.stl": b"b"})
    refuse(pack / "arm.stl", stat=True)

    scan = scan_pack(pack)

    assert scan.unknown_files == ("arm.stl",)
    assert scan.is_unknown("arm.stl")


# --- reconcile ---


def test_reconcile_keeps_the_rows_under_a_folder_it_cannot_list(tmp_path, refuse, caplog):
    """The bug this closed. Before it, the model under the refused folder
    was read as deleted, and its row went - thumbnail, marks and printed
    status with it."""
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"body.stl": b"a", "Supports/arm.stl": b"b"})
    reconcile_library(cfg)
    before = _models(cfg, pack)
    conn = library_db.connect(cfg.config_path)
    hash_before = library_db.find_pack_by_stl_out_path(conn, str(pack))["dest_manifest_hash"]
    user = library_db.add_user(conn, "owner", role="admin")
    library_db.record_thumbnail(conn, before["Supports/arm.stl"], b"png-bytes")
    library_db.add_mark(conn, user, "favorite", model_id=before["Supports/arm.stl"])
    conn.close()

    refuse(pack / "Supports")
    with caplog.at_level(logging.WARNING, logger=ACCESS_LOGGER):
        result = reconcile_library(cfg)

    assert _models(cfg, pack) == before
    assert result.models_removed == 0
    conn = library_db.connect(cfg.config_path)
    try:
        assert library_db.get_thumbnail_data(conn, before["Supports/arm.stl"]) == b"png-bytes"
        # Not rewritten from a walk that saw half the pack: the hash of
        # the last complete view stands.
        row = library_db.find_pack_by_stl_out_path(conn, str(pack))
        assert hash_before is not None
        assert row["dest_manifest_hash"] == hash_before
    finally:
        conn.close()
    assert result.access.count == 1
    summary = result.access.summary("the library")
    assert "New Permissions" in summary
    assert summary in _warnings(caplog)


def test_a_file_that_really_went_is_still_removed(tmp_path, refuse):
    # The other half of the rule: unknown is kept, absent is not.
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"body.stl": b"a", "Supports/arm.stl": b"b"})
    reconcile_library(cfg)
    refuse(pack / "Supports")
    (pack / "body.stl").unlink()

    result = reconcile_library(cfg)

    assert set(_models(cfg, pack)) == {"Supports/arm.stl"}
    assert result.models_removed == 1
    conn = library_db.connect(cfg.config_path)
    try:
        # Changed, so rewritten - and NULL, not a hash of the half it saw.
        assert library_db.find_pack_by_stl_out_path(conn, str(pack))["dest_manifest_hash"] is None
    finally:
        conn.close()


def test_a_category_reconcile_cannot_list_is_skipped_and_the_pass_goes_on(tmp_path, refuse):
    cfg = _config(tmp_path)
    _pack(cfg, "Locked Pack", {"a.stl": b"a"}, category="Locked")
    fine = _pack(cfg, "Fine Pack", {"b.stl": b"b"}, category="Open")
    refuse(cfg.stl_out_path / "Locked")

    result = reconcile_library(cfg)

    assert result.adopted == ["Fine Pack"]
    assert set(_models(cfg, fine)) == {"b.stl"}
    expected = "Locked (category level: cannot be listed: permission denied"
    assert any(note.startswith(expected) for note in result.skipped)
    assert result.access.refused == 1


def test_a_pack_folder_reconcile_cannot_list_is_not_adopted(tmp_path, refuse):
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Locked Pack", {"a.stl": b"a"})
    refuse(pack)

    result = reconcile_library(cfg)

    assert result.adopted == []
    assert "Locked Pack (cannot be listed)" in result.skipped
    conn = library_db.connect(cfg.config_path)
    try:
        assert library_db.find_pack_by_stl_out_path(conn, str(pack)) is None
    finally:
        conn.close()


def test_a_recorded_pack_it_cannot_look_at_is_not_called_missing(tmp_path, refuse):
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"a.stl": b"a"})
    reconcile_library(cfg)
    refuse(pack, stat=True)

    result = reconcile_library(cfg)

    assert result.missing_on_disk == []
    assert result.access.count >= 1
    assert set(_models(cfg, pack)) == {"a.stl"}


def test_a_cover_is_left_alone_when_the_walk_missed_part_of_the_pack(tmp_path, refuse):
    # "No cover found" from a walk that could not see the pack would
    # have removed a real cover.
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"a.stl": b"a"})
    from PIL import Image

    Image.new("RGB", (60, 40), (200, 60, 60)).save(pack / "Pack.jpg", format="JPEG")
    reconcile_library(cfg)
    conn = library_db.connect(cfg.config_path)
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack))["id"]
    assert library_db.get_pack_cover(conn, pack_id) is not None
    conn.close()

    refuse(pack)
    reconcile_library(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        assert library_db.get_pack_cover(conn, pack_id)["relative_path"] == "Pack.jpg"
    finally:
        conn.close()


def test_the_macos_sweep_says_which_folder_it_could_not_sweep(tmp_path, refuse, caplog):
    root = tmp_path / "pack"
    (root / "Locked").mkdir(parents=True)
    refuse(root / "Locked")
    tally = access_problems.Tally()

    with caplog.at_level(logging.WARNING, logger=ACCESS_LOGGER):
        strip_macos_metadata(root, dry_run=True, tally=tally)

    assert tally.count == 1
    assert any(m.startswith(f"cannot list {root / 'Locked'}") for m in _warnings(caplog))


# --- where files are opened ---


def test_a_zip_skips_a_file_it_cannot_open_and_stays_valid(tmp_path, refuse, caplog):
    """It used to end the stream at that file, and the browser saved a
    truncated archive that would not open."""
    pack = tmp_path / "pack"
    pack.mkdir()
    for name in ("a.stl", "b.stl", "c.stl"):
        (pack / name).write_bytes(name.encode() * 100)
    refuse(pack / "b.stl")

    with caplog.at_level(logging.WARNING):
        data = b"".join(downloads.stream_zip(downloads.iter_pack_files(pack, "pack")))

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert zf.namelist() == ["pack/a.stl", "pack/c.stl"]
        assert zf.testzip() is None
    assert any(m.startswith(f"cannot read {pack / 'b.stl'}: permission denied") for m in _warnings(caplog))
    assert not any("Error while streaming zip" in r.getMessage() for r in caplog.records)


def test_the_zip_walker_logs_a_folder_it_cannot_list(tmp_path, refuse, caplog):
    pack = tmp_path / "pack"
    (pack / "Locked").mkdir(parents=True)
    (pack / "Locked" / "x.stl").write_bytes(b"x")
    (pack / "y.stl").write_bytes(b"y")
    refuse(pack / "Locked")

    with caplog.at_level(logging.WARNING, logger=ACCESS_LOGGER):
        files = downloads.iter_pack_files(pack, "pack")

    assert [arcname for _, arcname in files] == ["pack/y.stl"]
    assert any(m.startswith(f"cannot list {pack / 'Locked'}") for m in _warnings(caplog))


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(_config(tmp_path))) as c:
        yield c


def _model_id(tmp_path, pack_id) -> int:
    conn = library_db.connect(tmp_path / "config")
    try:
        return library_db.list_models(conn, pack_id)[0]["id"]
    finally:
        conn.close()


def test_a_file_the_server_may_not_read_is_a_403_naming_why(client, tmp_path, refuse, caplog):
    # What Apache and nginx answer. It was a traceback part-way through
    # a FileResponse, and the stat-failing variant a 404 "missing".
    _login(client)
    pack_id = _seed_pack(_config(tmp_path), tmp_path, "cool pack", {"model.stl": b"solid stub"})
    model_id = _model_id(tmp_path, pack_id)
    refuse(tmp_path / "stl_out" / "cool pack" / "model.stl")

    with caplog.at_level(logging.WARNING, logger=ACCESS_LOGGER):
        download = client.get(f"/packs/{pack_id}/download/{model_id}")
        mesh = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert download.status_code == 403
    assert "The server cannot read this file: permission denied" in download.text
    assert mesh.status_code == 403
    assert len(_warnings(caplog)) == 2


def test_a_file_that_is_gone_is_still_a_404(client, tmp_path):
    _login(client)
    pack_id = _seed_pack(_config(tmp_path), tmp_path, "cool pack", {"model.stl": b"solid stub"})
    model_id = _model_id(tmp_path, pack_id)
    (tmp_path / "stl_out" / "cool pack" / "model.stl").unlink()

    assert client.get(f"/packs/{pack_id}/download/{model_id}").status_code == 404


def test_another_io_error_is_a_500_naming_why(client, tmp_path, monkeypatch):
    _login(client)
    pack_id = _seed_pack(_config(tmp_path), tmp_path, "cool pack", {"model.stl": b"solid stub"})
    model_id = _model_id(tmp_path, pack_id)
    monkeypatch.setattr(access_problems, "open_error", lambda path: OSError(errno.EIO, "Input/output error"))

    r = client.get(f"/packs/{pack_id}/download/{model_id}")

    assert r.status_code == 500
    assert "input/output error" in r.text


def test_the_thumbnail_backfill_records_why_it_could_not_open_a_model(tmp_path, refuse, monkeypatch, caplog):
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"cube.stl": b"solid"})
    reconcile_library(cfg)
    model_path = pack / "cube.stl"
    refuse(model_path)
    # The renderer's own open is a C-level one the fixture cannot reach,
    # so its answer is given directly: what a refused open produces.
    monkeypatch.setattr(
        thumbnailing,
        "_render_task",
        lambda config, path, orientation=None, **_: (
            thumbnailing.ThumbnailRender(
                reason=SkipReason.UNREADABLE, detail="PermissionError: [Errno 13] Permission denied"
            ),
            0.0,
        ),
    )

    with caplog.at_level(logging.DEBUG):
        result = thumbnailing.generate_missing_thumbnails(cfg)

    assert result.access.count == 1
    assert "New Permissions" in result.access.summary("the thumbnail backfill")
    conn = library_db.connect(cfg.config_path)
    try:
        failure = conn.execute("SELECT reason, detail FROM thumbnail_failures").fetchone()
    finally:
        conn.close()
    assert failure["reason"] == "unreadable"
    assert failure["detail"].startswith("permission denied (file, mode")
    # Logged once, by the access logger - not a second time as a skip.
    assert sum(str(model_path) in r.getMessage() for r in caplog.records) == 1


def test_the_cover_backfill_records_why_it_could_not_open_a_cover(tmp_path, refuse, monkeypatch, caplog):
    cfg = _config(tmp_path)
    pack = _pack(cfg, "Pack", {"a.stl": b"a"})
    from PIL import Image

    Image.new("RGB", (60, 40), (200, 60, 60)).save(pack / "Pack.jpg", format="JPEG")
    monkeypatch.setattr(covers, "render_cover_thumbnail", lambda path: covers.CoverRender(
        reason=SkipReason.UNREADABLE, detail="[Errno 13] Permission denied"
    ))
    reconcile_library(cfg)
    refuse(pack / "Pack.jpg")

    with caplog.at_level(logging.WARNING):
        result = covers.generate_missing_pack_covers(cfg)

    assert result.access.count == 1
    assert result.skipped_by_reason == {"unreadable": 1}
    assert any(m.startswith(f"cannot read {pack / 'Pack.jpg'}: permission denied") for m in _warnings(caplog))
    assert not any(r.getMessage().startswith("no cover rendered") for r in caplog.records)
