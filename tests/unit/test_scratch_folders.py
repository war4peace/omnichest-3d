"""The scratch folders the tool makes, and their removal."""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from omnichest3d import appdata, scratch_folders
from omnichest3d.config import Config


@pytest.fixture
def config_path(tmp_path) -> Path:
    path = tmp_path / "config"
    path.mkdir()
    return path


def _written(config_path: Path) -> list[str]:
    try:
        return [entry["path"] for entry in json.loads((config_path / scratch_folders.FILE_NAME).read_text())["folders"]]
    except FileNotFoundError:
        return []


def _as_another_account(monkeypatch) -> None:
    """A removal as any account but root, which no mode stops: unlinking a
    name, or removing a folder, needs write access to the folder it is in.
    The tests run as root, so the check is put in front of the two calls
    shutil.rmtree makes."""
    real_unlink, real_rmdir = os.unlink, os.rmdir

    def allowed(path, dir_fd) -> None:
        mode = os.fstat(dir_fd).st_mode if dir_fd is not None else os.lstat(Path(path).parent).st_mode
        if not mode & stat.S_IWUSR:
            raise PermissionError(13, "Permission denied", str(path))

    def unlink(path, *, dir_fd=None):
        allowed(path, dir_fd)
        return real_unlink(path, dir_fd=dir_fd)

    def rmdir(path, *, dir_fd=None):
        allowed(path, dir_fd)
        return real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "rmdir", rmdir)


def _unpacked(parent: Path) -> Path:
    """Process archives' scratch, mode 700 as mkdtemp makes it, with an
    archive unpacked whose folders it stored read-only."""
    folder = parent / ".omnichest-archives-ek16jbiu"
    house = folder / "archive-53m5lz0_" / "out" / "Desert-Bundle" / "desertSmallHouse"
    house.mkdir(parents=True)
    (house / "Standard Doors.stl").write_bytes(b"solid doors")
    folder.chmod(0o700)
    house.chmod(0o555)
    return folder


def test_a_tree_holding_a_read_only_folder_is_removed(tmp_path, monkeypatch):
    _as_another_account(monkeypatch)
    kept = _unpacked(tmp_path / "before")
    shutil.rmtree(kept, ignore_errors=True)
    assert (kept / "archive-53m5lz0_/out/Desert-Bundle/desertSmallHouse/Standard Doors.stl").exists()
    folder = _unpacked(tmp_path / "now")

    assert scratch_folders.remove_tree(folder)

    assert not folder.exists()


def test_what_stays_is_logged_and_said(tmp_path, monkeypatch, caplog):
    folder = _unpacked(tmp_path)
    real_rmtree = shutil.rmtree

    def refused(path, onexc=None):
        onexc(os.unlink, str(folder / "held.stl"), PermissionError(13, "Permission denied", str(folder / "held.stl")))

    monkeypatch.setattr(scratch_folders.shutil, "rmtree", refused)

    assert not scratch_folders.remove_tree(folder)

    assert f"cannot delete {folder / 'held.stl'}: permission denied" in caplog.text.lower()
    real_rmtree(folder)


def test_a_folder_is_written_down_while_it_is_used_and_struck_off_once_gone(tmp_path, config_path):
    folder = scratch_folders.make(config_path, tmp_path / "stl_tmp", ".omnichest-archives-")

    assert folder.is_dir() and folder.name.startswith(".omnichest-archives-")
    assert _written(config_path) == [str(folder)]
    assert str(folder) in scratch_folders.IN_USE

    assert scratch_folders.remove(config_path, folder)

    assert not folder.exists() and _written(config_path) == []
    assert str(folder) not in scratch_folders.IN_USE


def test_one_that_would_not_go_stays_written_down(tmp_path, config_path, monkeypatch):
    folder = scratch_folders.make(config_path, tmp_path / "stl_tmp", ".omnichest-archives-")
    monkeypatch.setattr(scratch_folders, "remove_tree", lambda _folder: False)

    assert not scratch_folders.remove(config_path, folder)

    assert _written(config_path) == [str(folder)]


def _left_by(config_path: Path, folder: Path, pid: int, started: int | None) -> None:
    folder.mkdir(parents=True)
    (folder / "out").mkdir()
    (folder / "out" / "model.stl").write_bytes(b"solid")
    written = json.loads((config_path / scratch_folders.FILE_NAME).read_text())["folders"] if _written(
        config_path
    ) else []
    written.append({"path": str(folder), "pid": pid, "started": started})
    (config_path / scratch_folders.FILE_NAME).write_text(json.dumps({"folders": written}))


def _a_process_gone() -> int:
    finished = subprocess.Popen(["true"])
    finished.wait()
    return finished.pid


def test_the_next_start_removes_what_a_stop_left_and_nothing_else(tmp_path, config_path, caplog):
    caplog.set_level(logging.INFO, logger="omnichest3d.scratch_folders")
    stl_tmp = tmp_path / "stl_tmp"
    left = stl_tmp / ".omnichest-archives-left"
    _left_by(config_path, left, _a_process_gone(), None)
    # The same process before a Restart, an exec that keeps its number and
    # start: written down, and not in use any more.
    before_a_restart = stl_tmp / ".omnichest-archives-look-restart"
    _left_by(config_path, before_a_restart, os.getpid(), scratch_folders.process_started(os.getpid()))
    in_use = scratch_folders.make(config_path, stl_tmp, ".dryrun-nested-")
    # Another install sharing stl_tmp: never written down here.
    theirs = stl_tmp / ".omnichest-archives-theirs"
    theirs.mkdir()
    # Gone already, by hand: only struck off.
    _left_by(config_path, stl_tmp / ".omnichest-archives-gone", _a_process_gone(), None)
    shutil.rmtree(stl_tmp / ".omnichest-archives-gone")

    removed = scratch_folders.sweep(config_path)

    assert sorted(removed) == sorted([left, before_a_restart])
    assert not left.exists() and not before_a_restart.exists()
    assert in_use.is_dir() and theirs.is_dir()
    assert _written(config_path) == [str(in_use)]
    assert f"removed the scratch folder {left}, which a stop of the tool left" in caplog.text
    scratch_folders.remove(config_path, in_use)


def test_a_live_process_of_the_tool_keeps_its_folder(tmp_path, config_path, monkeypatch):
    folder = tmp_path / "stl_tmp" / ".dryrun-nested-cli"
    _left_by(config_path, folder, 424242, 7)
    monkeypatch.setattr(scratch_folders, "an_omnichest3d_process", lambda pid, started: (pid, started) == (424242, 7))

    assert scratch_folders.sweep(config_path) == []

    assert folder.is_dir() and _written(config_path) == [str(folder)]


def test_the_server_s_start_sweeps_them(tmp_path, config_path):
    folder = tmp_path / "stl_tmp" / ".omnichest-archives-left"
    _left_by(config_path, folder, _a_process_gone(), None)
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=config_path,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )

    appdata.tidy_appdata(config)

    assert not folder.exists() and _written(config_path) == []


def test_a_damaged_record_starts_again(config_path, tmp_path):
    (config_path / scratch_folders.FILE_NAME).write_text("{not json")

    assert scratch_folders.sweep(config_path) == []
    folder = scratch_folders.make(config_path, tmp_path / "stl_tmp", ".omnichest-archives-")

    assert _written(config_path) == [str(folder)]
    scratch_folders.remove(config_path, folder)


# --- a run's own folder ---


def test_a_run_s_folder_is_cleared_of_what_it_recorded_then_removed(tmp_path, monkeypatch):
    """What the run recorded goes, then its folder. A recorded folder an
    archive stored read-only goes too."""
    _as_another_account(monkeypatch)
    folder = tmp_path / "omnichest-run-1"
    pack = _unpacked(folder)
    (folder / "_scratch").mkdir()
    (folder / "_scratch" / "Pack.zip").write_bytes(b"joined")

    assert scratch_folders.clear(folder, [pack, folder / "_scratch", folder / "never made"])
    assert not folder.exists()


def test_a_run_s_folder_holding_what_it_did_not_record_stays_and_is_named(tmp_path, caplog):
    """A pack left for review, or anything the run did not make, keeps
    the folder; the log says what is in it."""
    caplog.set_level(logging.INFO)
    folder = tmp_path / "omnichest-run-1"
    (folder / "made").mkdir(parents=True)
    (folder / "Left for review").mkdir()
    (folder / "Left for review" / "model.stl").write_bytes(b"x")

    assert not scratch_folders.clear(folder, [folder / "made"])
    assert not (folder / "made").exists()
    assert (folder / "Left for review" / "model.stl").exists()
    assert f"kept the run's folder {folder}, which still holds Left for review" in caplog.text


def test_a_run_s_folder_already_gone_is_cleared(tmp_path):
    assert scratch_folders.clear(tmp_path / "omnichest-run-1", [])


def test_a_run_s_folder_it_cannot_look_into_is_logged_and_left(tmp_path, monkeypatch, caplog):
    """Never raises: a clean-up never fails the work it follows."""
    folder = tmp_path / "omnichest-run-1"
    folder.mkdir()
    (folder / "theirs.bin").write_bytes(b"x")
    really = Path.iterdir

    def iterdir(self):
        if self == folder:
            raise PermissionError(13, "Permission denied", str(self))
        return really(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)

    assert not scratch_folders.clear(folder, [])
    assert (folder / "theirs.bin").exists()
    assert f"cannot look into {folder}: permission denied" in caplog.text
