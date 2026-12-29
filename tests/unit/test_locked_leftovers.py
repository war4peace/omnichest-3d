"""Files a filesystem keeps for a handle still open after the file was
deleted. They cannot be deleted, and go by themselves. Unraid's user
shares are FUSE: delete a file a slicer still has open over SMB, and
libfuse renames it to `.fuse_hidden…`; delete that, and it is only hidden
again under a new name. NFS does the same with `.nfs…`, and refuses to
unlink one with EBUSY.

HeldOpen plays the first: os.unlink of a file it holds, or of a
`.fuse_hidden…`, renames it to a new `.fuse_hidden…` beside it instead.
"""

from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config as _library_config
from tests.unit.test_library_walks import _conn
from omnichest3d import deletions, locked_leftovers
from omnichest3d.discovery.scanner import scan_stl_dl
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution.journal import JournalWriter
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.locked_leftovers import is_locked_leftover


class HeldOpen:
    """Files something outside the tool has open."""

    def __init__(self, monkeypatch) -> None:
        self.names: set[str] = set()
        self._count = 0
        self.real_unlink = os.unlink

        def unlink(path, *, dir_fd=None):
            folder = os.readlink(f"/proc/self/fd/{dir_fd}") if dir_fd is not None else ""
            full = os.path.join(folder, os.fspath(path))
            name = os.path.basename(full)
            if name in self.names or is_locked_leftover(name):
                self._count += 1
                os.rename(full, os.path.join(os.path.dirname(full), f".fuse_hidden{self._count:016x}"))
                return
            self.real_unlink(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "unlink", unlink)

    def close(self, root: Path) -> None:
        """Every handle closed: what was kept for them goes."""
        for path in root.rglob(".fuse_hidden*"):
            self.real_unlink(path)


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    return root


@pytest.fixture
def held(monkeypatch):
    return HeldOpen(monkeypatch)


@pytest.mark.parametrize(
    "name,locked",
    [
        (".fuse_hidden0000000a00000001", True),
        (".nfs000000000123abcd00000001", True),
        (".fuse_hiddenfoo", False),
        ("fuse_hidden0000000a", False),
        (".nfs", False),
        (".nfsrc", False),
        ("model.stl", False),
    ],
)
def test_a_locked_leftover_is_known_by_its_name(name, locked):
    assert is_locked_leftover(name) is locked


# --- a delete that leaves only them is a delete done ---


def test_a_folder_whose_only_leftover_is_held_open_is_done(tmp_path, held):
    pack = _tree(tmp_path / "pack", {"a.stl": b"a", "sub/b.stl": b"b"})
    held.names.add("b.stl")

    removal = deletions.remove_tree(pack)

    assert removal.done and not removal.gone
    assert removal.problems == []
    assert [Path(p).name.startswith(".fuse_hidden") for p in removal.locked] == [True]
    assert not (pack / "a.stl").exists()


def test_a_held_file_from_before_is_not_chased(tmp_path, held):
    """A `.fuse_hidden…` already there when the delete began: unlinking it
    only renames it, so the delete leaves it and is done."""
    pack = _tree(tmp_path / "pack", {"a.stl": b"a", ".fuse_hidden00000000000000aa": b"old"})

    removal = deletions.remove_tree(pack)

    assert removal.done and len(removal.locked) == 1


def test_nfs_s_refusal_to_unlink_one_is_not_a_problem(tmp_path, monkeypatch):
    pack = _tree(tmp_path / "pack", {"a.stl": b"a", ".nfs000000000123abcd00000001": b"open"})
    real_unlink = os.unlink

    def unlink(path, *, dir_fd=None):
        if is_locked_leftover(os.path.basename(os.fspath(path))):
            raise OSError(errno.EBUSY, "Device or resource busy", os.fspath(path))
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)

    removal = deletions.remove_tree(pack)

    assert removal.done and removal.locked == [".nfs000000000123abcd00000001"]


def test_a_real_file_left_with_them_is_still_a_problem(tmp_path, held, monkeypatch):
    pack = _tree(tmp_path / "pack", {"a.stl": b"a", "b.stl": b"b"})
    held.names.add("a.stl")
    real_rmdir = os.rmdir

    def rmdir(path, *args, **kwargs):
        (pack / "arrived.txt").write_bytes(b"x")
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", rmdir)

    removal = deletions.remove_tree(pack)

    assert not removal.done


# --- the folder is removed once they have gone ---


def test_a_remembered_folder_goes_once_its_handles_close(tmp_path, held):
    config_path = tmp_path / "config"
    config_path.mkdir()
    pack = _tree(tmp_path / "pack", {"sub/a.stl": b"a"})
    held.names.add("a.stl")
    deletions.remove_tree(pack)
    locked_leftovers.remember(config_path, pack)

    assert locked_leftovers.sweep(config_path) == []
    assert pack.exists()

    held.close(pack)

    assert locked_leftovers.sweep(config_path) == [pack]
    assert not pack.exists()
    assert json.loads((config_path / locked_leftovers.FILE_NAME).read_text()) == {"folders": []}


def test_a_remembered_folder_given_a_real_file_is_left_and_forgotten(tmp_path, held):
    config_path = tmp_path / "config"
    config_path.mkdir()
    pack = _tree(tmp_path / "pack", {"a.stl": b"a"})
    held.names.add("a.stl")
    deletions.remove_tree(pack)
    locked_leftovers.remember(config_path, pack)
    (pack / "new.stl").write_bytes(b"someone's new model")
    held.close(pack)

    assert locked_leftovers.sweep(config_path) == []
    assert (pack / "new.stl").exists()
    assert json.loads((config_path / locked_leftovers.FILE_NAME).read_text()) == {"folders": []}


# --- nothing walks them as content ---


def test_a_pack_s_scan_leaves_them_out(tmp_path):
    pack = _tree(tmp_path / "pack", {"a.stl": b"solid a", ".fuse_hidden0000000a00000001": b"held"})

    scan = scan_pack(pack)

    assert [f.relative_path for f in scan.files] == ["a.stl"]
    assert ".fuse_hidden0000000a00000001" not in scan.entry_names


def test_a_reading_does_not_take_a_folder_of_them_for_a_pack(tmp_path):
    config = _library_config(tmp_path, "stl_lib")
    _tree(tmp_path / "stl_lib/Cat/Deleted pack", {".fuse_hidden0000000a00000001": b"held"})
    _tree(tmp_path / "stl_lib/Cat/Real pack", {"a.stl": b"solid a"})

    result = reconcile_library(config, folder_id=None)

    conn = _conn(config)
    assert [row[0] for row in conn.execute("SELECT display_name FROM packs")] == ["Real pack"]
    assert any("holds only files still open elsewhere" in str(note) for note in result.skipped)


def test_a_reading_sweeps_first_so_the_emptied_folder_is_never_adopted(tmp_path):
    config = _library_config(tmp_path, "stl_lib")
    emptied = tmp_path / "stl_lib/Cat/Deleted pack"
    emptied.mkdir(parents=True)  # its held files have closed since the delete
    locked_leftovers.remember(config.config_path, emptied)

    reconcile_library(config, folder_id=None)

    assert not emptied.exists()
    assert _conn(config).execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 0


def test_discovery_does_not_take_them_for_downloads(tmp_path):
    import zipfile

    stl_dl = _tree(
        tmp_path / "stl_dl", {".fuse_hidden0000000a00000001": b"held", "gone folder/.nfs00000000000000ab": b"x"}
    )

    with zipfile.ZipFile(stl_dl / "Pack.zip", "w") as z:
        z.writestr("a.stl", b"solid a")

    units = scan_stl_dl(stl_dl)

    assert [u.display_name for u in units] == ["Pack"]


# --- each caller ---


def test_a_run_s_folder_source_left_with_them_is_deleted_and_remembered(tmp_path, held):
    stl_dl = tmp_path / "stl_dl"
    source = _tree(stl_dl / "Pack folder", {"a.stl": b"a", "b.stl": b"b"})
    held.names.add("b.stl")
    (tmp_path / "config").mkdir()
    journal = JournalWriter(tmp_path / "config", "run-1")

    runner_mod._delete_source(journal, "unit-1", "Pack folder", source, stl_dl)

    assert json.loads((tmp_path / "config" / locked_leftovers.FILE_NAME).read_text()) == {"folders": [str(source)]}


def test_delete_pack_deletes_the_pack_and_remembers_its_folder(tmp_path, held, monkeypatch, caplog):
    from tests.unit.test_webui_admin_packs import _config as _packs_config
    from tests.unit.test_webui_admin_packs import _login_as_admin, _seed_pack, _still_there, _try_delete
    from omnichest3d.webui.app import create_app

    config = _packs_config(tmp_path)
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        pack_id, dest = _seed_pack(config, tmp_path, files=("model.stl", "Supported/model.stl"))
        held.names.add("model.stl")

        with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
            resp = _try_delete(client, pack_id)

    assert "error" not in resp.headers["location"]
    assert not _still_there(config, pack_id)
    assert dest.exists() and not [p for p in dest.rglob("*") if p.is_file() and not p.name.startswith(".fuse")]
    assert json.loads((config.config_path / locked_leftovers.FILE_NAME).read_text()) == {"folders": [str(dest)]}
    assert any("still open elsewhere stay until they close" in r.getMessage() for r in caplog.records)
    held.close(dest)
    assert locked_leftovers.sweep(config.config_path) == [dest]
