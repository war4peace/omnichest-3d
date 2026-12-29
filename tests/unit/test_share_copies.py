"""A share that holds one path on more than one disk. An Unraid user
share shows one disk's copy at a time: delete or rename it, and the next
disk's copy shows. So a folder of a hundred files can have ten still
there after a delete, gone on a second one; and renaming `Body 1:6.stl`
can leave a second, identical `Body 1:6.stl` beside `Body 1-6.stl`.

SecondDisk plays the other disk: os.unlink and os.rename go through, and
then the copy it holds of that path shows - as a real share's does, in
the middle of rmtree, so the folder's own removal fails for not being
empty.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from omnichest3d import deletions
from omnichest3d.execution import cut_off_run, library_moves
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution.journal import JournalWriter


class SecondDisk:
    """The copies another disk of the share holds, by full path. Each
    shows once, after the path it shares is unlinked or renamed away."""

    def __init__(self, monkeypatch) -> None:
        self.copies: dict[str, list[tuple[bytes, int]]] = {}
        real_unlink, real_rename = os.unlink, os.rename

        def unlink(path, *, dir_fd=None):
            real_unlink(path, dir_fd=dir_fd)
            folder = os.readlink(f"/proc/self/fd/{dir_fd}") if dir_fd is not None else ""
            self._show(os.path.join(folder, os.fspath(path)))

        def rename(source, target, *args, **kwargs):
            real_rename(source, target, *args, **kwargs)
            self._show(os.fspath(source))

        monkeypatch.setattr(os, "unlink", unlink)
        monkeypatch.setattr(os, "rename", rename)

    def hold(self, path: Path, data: bytes | None = None, mtime_ns: int | None = None) -> None:
        """A copy of `path` on the other disk: the same file unless told."""
        st = os.lstat(path)
        self.copies.setdefault(os.fspath(path), []).append(
            (path.read_bytes() if data is None else data, st.st_mtime_ns if mtime_ns is None else mtime_ns)
        )

    def _show(self, gone: str) -> None:
        for held in sorted(self.copies):
            if (held == gone or held.startswith(gone + "/")) and self.copies[held]:
                data, mtime_ns = self.copies[held].pop(0)
                Path(held).parent.mkdir(parents=True, exist_ok=True)
                Path(held).write_bytes(data)
                os.utime(held, ns=(mtime_ns, mtime_ns))


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    return root


@pytest.fixture
def disk(monkeypatch):
    return SecondDisk(monkeypatch)


# --- a delete looks again, and deletes again ---


def test_a_folder_the_share_held_twice_is_gone_after_one_delete(tmp_path, disk, caplog):
    pack = _tree(tmp_path / "pack", {"a.stl": b"a" * 100, "sub/b.stl": b"b" * 200, "c.stl": b"c"})
    disk.hold(pack / "a.stl")
    disk.hold(pack / "sub/b.stl")

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        removal = deletions.remove_tree(pack)

    assert removal.gone, removal.problems
    assert sorted(removal.copies) == ["a.stl", "sub/b.stl"]
    assert not pack.exists()
    assert sum("another copy of" in r.getMessage() for r in caplog.records) == 2


def test_a_copy_on_each_of_three_disks_goes_one_after_another(tmp_path, disk):
    pack = _tree(tmp_path / "pack", {"a.stl": b"a" * 100})
    disk.hold(pack / "a.stl")
    disk.hold(pack / "a.stl")

    removal = deletions.remove_tree(pack)

    assert removal.gone and removal.copies == ["a.stl", "a.stl"]


def test_a_different_file_under_a_removed_name_stays_and_is_named(tmp_path, disk):
    """Not the same size and time as what went: a different file, which
    nobody asked to remove."""
    pack = _tree(tmp_path / "pack", {"a.stl": b"a" * 100, "b.stl": b"b"})
    disk.hold(pack / "a.stl", data=b"an older a", mtime_ns=1_000_000_000)

    removal = deletions.remove_tree(pack)

    assert not removal.gone and removal.only_different
    assert removal.different == ["a.stl"]
    assert removal.describe() == "a.stl: a different file of the same name is still there"
    assert (pack / "a.stl").read_bytes() == b"an older a"
    assert not (pack / "b.stl").exists()


def test_a_removal_that_removed_nothing_is_not_finished_by_looking_again(tmp_path, monkeypatch):
    """Looking again is for a folder that would not go for still holding
    something. A removal that did nothing has not been asked twice."""
    pack = _tree(tmp_path / "pack", {"a.stl": b"a"})
    monkeypatch.setattr(deletions.shutil, "rmtree", lambda *args, **kwargs: None)

    removal = deletions.remove_tree(pack)

    assert not removal.gone and removal.copies == []
    assert (pack / "a.stl").exists()


def test_a_file_the_share_held_twice_is_gone_after_one_delete(tmp_path, disk):
    archive = _tree(tmp_path, {"Pack.zip": b"zip" * 100}) / "Pack.zip"
    disk.hold(archive)

    removal = deletions.remove_file(archive)

    assert removal.gone and removal.copies == ["."]
    assert not archive.exists()


def test_a_different_file_under_a_removed_file_s_name_stays(tmp_path, disk):
    archive = _tree(tmp_path, {"Pack.zip": b"zip" * 100}) / "Pack.zip"
    disk.hold(archive, data=b"half a download", mtime_ns=2_000_000_000)

    removal = deletions.remove_file(archive)

    assert removal.only_different and removal.copies == []
    assert archive.read_bytes() == b"half a download"


# --- a rename sweeps what it left behind ---


def test_a_renamed_file_s_second_copy_is_deleted(tmp_path, disk):
    """`Body 1:6.stl`."""
    old = _tree(tmp_path, {"Body 1:6.stl": b"solid" * 100}) / "Body 1:6.stl"
    disk.hold(old)
    os.rename(old, tmp_path / "Body 1-6.stl")
    assert old.exists()

    left = deletions.remove_left_behind(old, tmp_path / "Body 1-6.stl")

    assert left.gone and left.copies == ["."]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Body 1-6.stl"]


def test_a_renamed_folder_s_leftovers_go_when_the_same_and_stay_when_not(tmp_path, disk):
    old = _tree(tmp_path / "Queen ", {"base.stl": b"b" * 50, "arm.stl": b"a" * 60})
    disk.hold(old / "base.stl")
    disk.hold(old / "arm.stl", data=b"another arm", mtime_ns=3_000_000_000)
    os.rename(old, tmp_path / "Queen")

    left = deletions.remove_left_behind(old, tmp_path / "Queen")

    assert left.copies == ["base.stl"] and left.different == ["arm.stl"]
    assert not left.gone and left.only_different
    assert (old / "arm.stl").read_bytes() == b"another arm"


# --- each caller ---


def test_moving_a_pack_folder_sweeps_a_second_copy_and_says_what_it_kept(tmp_path, disk, caplog):
    """Rename, Merge and a category change all move a pack's folder
    through library_moves.move."""
    old = _tree(tmp_path / "Cat/Pack", {"a.stl": b"a" * 10, "b.stl": b"b" * 10})
    disk.hold(old / "a.stl")
    disk.hold(old / "b.stl", data=b"not b", mtime_ns=4_000_000_000)

    with caplog.at_level(logging.WARNING):
        library_moves.move(old, tmp_path / "Cat/Renamed", tmp_path / "config")

    assert not (old / "a.stl").exists() and (old / "b.stl").exists()
    assert any("b.stl: a different file of the same name is still there" in r.getMessage() for r in caplog.records)


def test_a_run_deletes_again_a_source_the_share_showed_twice(tmp_path, disk):
    stl_dl = tmp_path / "stl_dl"
    archive = _tree(stl_dl, {"Pack.zip": b"zip" * 10}) / "Pack.zip"
    disk.hold(archive)
    (tmp_path / "config").mkdir()
    journal = JournalWriter(tmp_path / "config", "run-1")

    runner_mod._delete_source(journal, "unit-1", "Pack", archive, stl_dl)

    assert not archive.exists()


def test_a_run_keeps_a_different_file_under_a_source_s_name_and_is_not_failed_by_it(tmp_path, disk, caplog):
    stl_dl = tmp_path / "stl_dl"
    archive = _tree(stl_dl, {"Pack.zip": b"zip" * 10}) / "Pack.zip"
    disk.hold(archive, data=b"a new download", mtime_ns=5_000_000_000)
    (tmp_path / "config").mkdir()
    journal = JournalWriter(tmp_path / "config", "run-1")

    with caplog.at_level(logging.WARNING):
        runner_mod._delete_source(journal, "unit-1", "Pack", archive, stl_dl)

    assert archive.read_bytes() == b"a new download"
    assert any("the next pre-check will look at it" in r.getMessage() for r in caplog.records)


def test_a_tidy_up_deletes_again_a_file_the_share_showed_twice(tmp_path, disk):
    orphan = _tree(tmp_path, {"orphan.stl": b"o" * 10}) / "orphan.stl"
    disk.hold(orphan)

    assert cut_off_run._remove(orphan) is None
    assert not orphan.exists()
