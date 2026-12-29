"""library_permissions: the modes everything in stl_out is left with
(architecture.md, "Library permissions")."""

import logging
import os
import stat

import pytest

from omnichest3d import library_permissions
from omnichest3d.execution.dispatch import make_tree_writable


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_apply_tree_gives_every_entry_the_library_mode(tmp_path):
    # The modes a real stl_lib held before the fix: umask-022 defaults
    # plus what archives stored - 0o600 files were unreadable from
    # Windows, and 0o755 folders refused a new folder.
    root = tmp_path / "pack"
    nested = root / "Color" / "deep"
    nested.mkdir(parents=True)
    (root / "a.stl").write_bytes(b"a")
    (nested / "b.stl").write_bytes(b"b")
    (root / "c.stl").write_bytes(b"c")
    (root / "a.stl").chmod(0o600)
    (nested / "b.stl").chmod(0o766)
    (root / "c.stl").chmod(0o644)
    nested.chmod(0o555)
    (root / "Color").chmod(0o755)

    assert library_permissions.apply_tree(root) == 0

    for folder in (root, root / "Color", nested):
        assert _mode(folder) == 0o777
    for file in (root / "a.stl", nested / "b.stl", root / "c.stl"):
        assert _mode(file) == 0o666


def test_a_symlink_and_what_it_points_at_are_left_alone(tmp_path):
    # unzip -o writes an archive's links verbatim, so a link in a pack
    # can point at any file on the host. A chmod through it would make
    # that file world-writable.
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "shadow"
    secret.write_bytes(b"x")
    secret.chmod(0o600)
    outside.chmod(0o700)
    root = tmp_path / "pack"
    root.mkdir()
    (root / "model.stl").symlink_to(secret)
    (root / "folder").symlink_to(outside, target_is_directory=True)
    (root / "dangling.stl").symlink_to(tmp_path / "missing")

    assert library_permissions.apply_tree(root) == 0
    assert library_permissions.apply(root / "model.stl") is True

    assert _mode(secret) == 0o600
    assert _mode(outside) == 0o700
    assert (root / "model.stl").is_symlink()


def test_make_tree_writable_no_longer_follows_symlinks(tmp_path):
    outside = tmp_path / "readonly.txt"
    outside.write_bytes(b"x")
    outside.chmod(0o400)
    root = tmp_path / "extracted"
    root.mkdir()
    (root / "link.stl").symlink_to(outside)

    make_tree_writable(root)

    assert _mode(outside) == 0o400


def test_apply_tree_on_a_single_file(tmp_path):
    file = tmp_path / "one.stl"
    file.write_bytes(b"x")
    file.chmod(0o640)

    assert library_permissions.apply_tree(file) == 0
    assert _mode(file) == 0o666


def test_make_dirs_sets_only_the_folders_it_created(tmp_path):
    existing = tmp_path / "stl_out"
    existing.mkdir()
    existing.chmod(0o750)
    target = existing / "Category" / "_img_"

    library_permissions.make_dirs(target)
    library_permissions.make_dirs(target)  # already there: a no-op

    assert target.is_dir()
    assert _mode(existing / "Category") == 0o777
    assert _mode(target) == 0o777
    assert _mode(existing) == 0o750


def test_make_dirs_without_parents_creates_one_folder_or_nothing(tmp_path):
    """For a folder that belongs INSIDE something that must already be
    there - a preview beside a model whose pack may have just been
    deleted."""
    pack = tmp_path / "pack"
    pack.mkdir()

    library_permissions.make_dirs(pack / "_img_", parents=False)
    with pytest.raises(FileNotFoundError):
        library_permissions.make_dirs(tmp_path / "gone" / "_img_", parents=False)

    assert _mode(pack / "_img_") == 0o777
    assert not (tmp_path / "gone").exists()


def test_a_failed_chmod_is_counted_and_logged_not_raised(tmp_path, monkeypatch, caplog):
    root = tmp_path / "pack"
    root.mkdir()
    (root / "a.stl").write_bytes(b"a")
    (root / "b.stl").write_bytes(b"b")

    def refuse(path, mode, *, follow_symlinks=True):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(library_permissions.os, "chmod", refuse)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.library_permissions"):
        assert library_permissions.apply_tree(root) == 3
        assert library_permissions.apply(root / "a.stl") is False

    assert "3 entries" in caplog.text


def test_a_platform_without_no_follow_chmod_still_gets_the_modes(tmp_path, monkeypatch):
    # Linux raises NotImplementedError for follow_symlinks=False on a
    # link; a platform with no no-follow chmod raises it for everything.
    # The second must still get its modes, and a link must still be
    # skipped.
    real_chmod = os.chmod

    def no_nofollow(path, mode, *, follow_symlinks=True):
        if not follow_symlinks:
            raise NotImplementedError("chmod: follow_symlinks unavailable on this platform")
        real_chmod(path, mode)

    monkeypatch.setattr(library_permissions.os, "chmod", no_nofollow)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"x")
    outside.chmod(0o600)
    root = tmp_path / "pack"
    root.mkdir()
    (root / "a.stl").write_bytes(b"a")
    (root / "a.stl").chmod(0o600)
    (root / "link.stl").symlink_to(outside)

    library_permissions._chmod(root / "link.stl", 0o666)
    assert library_permissions.apply_tree(root) == 0

    assert _mode(root / "a.stl") == 0o666
    assert _mode(outside) == 0o600
