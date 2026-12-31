import ast
import errno
import hashlib
import importlib
import os
import shutil
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import pytest

import omnichest3d
from omnichest3d import copying
from omnichest3d.copying import copy_file, copy_tree, move


def _no_copy_file_range(monkeypatch):
    """Fails the test if the syscall is reached at all.

    Patching `os.copy_file_range` rather than checking the private flag
    is deliberate: it catches the flag being reverted AND a helper that
    reaches shutil.copyfile by some other route, with no dependence on
    strace or on a CPython internal."""

    def forbidden(*args, **kwargs):
        raise AssertionError("copy_file_range() was called")

    monkeypatch.setattr(os, "copy_file_range", forbidden)


def test_copy_file_reproduces_content_mode_and_mtime(tmp_path):
    src = tmp_path / "model.stl"
    src.write_bytes(b"solid\n" * 5000)
    src.chmod(0o640)
    os.utime(src, (1_600_000_000, 1_600_000_000))
    dst = tmp_path / "copy.stl"

    assert copy_file(src, dst) == dst
    assert dst.read_bytes() == src.read_bytes()
    assert dst.stat().st_mode == src.stat().st_mode
    assert dst.stat().st_mtime == src.stat().st_mtime


def test_copy_file_handles_an_empty_file(tmp_path):
    src = tmp_path / "empty.stl"
    src.write_bytes(b"")
    dst = tmp_path / "copy.stl"

    copy_file(src, dst)

    assert dst.read_bytes() == b""


def test_copy_file_refuses_to_copy_a_file_onto_itself(tmp_path):
    # Without this guard, opening dst for writing truncates src before a
    # single byte is read - the reason shutil.copy2 has the same check.
    src = tmp_path / "model.stl"
    src.write_bytes(b"real content")

    with pytest.raises(shutil.SameFileError):
        copy_file(src, src)

    assert src.read_bytes() == b"real content"


def test_copy_file_never_calls_copy_file_range(tmp_path, monkeypatch):
    _no_copy_file_range(monkeypatch)
    src = tmp_path / "model.stl"
    src.write_bytes(b"x" * 100_000)
    dst = tmp_path / "copy.stl"

    copy_file(src, dst)

    assert dst.read_bytes() == src.read_bytes()


def test_copy_tree_never_calls_copy_file_range(tmp_path, monkeypatch):
    src = tmp_path / "pack"
    (src / "nested" / "deeper").mkdir(parents=True)
    (src / "top.stl").write_bytes(b"a" * 1000)
    (src / "nested" / "mid.stl").write_bytes(b"b" * 1000)
    (src / "nested" / "deeper" / "leaf.stl").write_bytes(b"c" * 1000)
    dst = tmp_path / "out"

    _no_copy_file_range(monkeypatch)
    copy_tree(src, dst)

    assert (dst / "top.stl").read_bytes() == b"a" * 1000
    assert (dst / "nested" / "mid.stl").read_bytes() == b"b" * 1000
    assert (dst / "nested" / "deeper" / "leaf.stl").read_bytes() == b"c" * 1000


def test_copy_tree_copies_a_link_as_a_link_and_never_follows_it(tmp_path):
    """copytree's default follows links: a link to a file came out as a
    regular file holding its target's bytes, a link to a folder as the
    whole folder."""
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "users.db").write_bytes(b"SECRET")
    src = tmp_path / "pack"
    src.mkdir()
    (src / "model.stl").write_bytes(b"model")
    (src / "leak.stl").symlink_to(secret_dir / "users.db")
    (src / "extras").symlink_to(secret_dir)
    (src / "dangling.stl").symlink_to("nowhere.stl")
    dst = tmp_path / "out"

    copy_tree(src, dst)

    assert (dst / "model.stl").read_bytes() == b"model"
    for name in ("leak.stl", "extras", "dangling.stl"):
        assert (dst / name).is_symlink()
    assert os.readlink(dst / "leak.stl") == str(secret_dir / "users.db")
    assert not [p for p in dst.rglob("*") if not p.is_symlink() and p.is_file() and b"SECRET" in p.read_bytes()]


def test_move_across_a_device_boundary_never_calls_copy_file_range(tmp_path, monkeypatch):
    # An Unraid user share spans physical disks, so a rename within one
    # share can still raise EXDEV and fall back to copy-then-delete.
    src = tmp_path / "pack"
    src.mkdir()
    (src / "model.stl").write_bytes(b"d" * 1000)
    dst = tmp_path / "moved"

    def refuse_rename(*args, **kwargs):
        raise OSError("simulated EXDEV: cross-device link")

    monkeypatch.setattr(os, "rename", refuse_rename)
    _no_copy_file_range(monkeypatch)

    move(src, dst)

    assert (dst / "model.stl").read_bytes() == b"d" * 1000
    assert not src.exists()


def test_a_failed_sendfile_falls_back_without_leaving_a_long_file(tmp_path, monkeypatch):
    # sendfile can write a prefix and then fail. Appending the fallback's
    # bytes to that prefix would produce a file silently LONGER than its
    # source, which no later check in this codebase would catch.
    src = tmp_path / "model.stl"
    src.write_bytes(b"0123456789" * 100)
    dst = tmp_path / "copy.stl"

    real_sendfile = os.sendfile
    calls = {"n": 0}

    def flaky_sendfile(out_fd, in_fd, offset, count):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_sendfile(out_fd, in_fd, offset, 5)
        raise OSError("simulated sendfile failure")

    monkeypatch.setattr(os, "sendfile", flaky_sendfile)

    copy_file(src, dst)

    assert calls["n"] == 2
    assert dst.read_bytes() == src.read_bytes()


def test_the_fast_path_is_off_process_wide():
    """In a subprocess that imports only `omnichest3d`, deliberately.

    Asserting it in-process proves nothing: this test module imports
    omnichest3d.copying directly, which sets the flag on its own. What
    needs proving is that a plain `import omnichest3d` - the CLI, the
    WebUI, a spawned thumbnail worker - is enough."""
    result = subprocess.run(
        [sys.executable, "-c", "import omnichest3d, shutil; print(shutil._USE_CP_COPY_FILE_RANGE)"],
        cwd=Path(omnichest3d.__file__).parents[1],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "False"


_BANNED_SHUTIL_CALLS = {"copytree", "copy2", "copyfile", "copy", "move"}


def test_no_module_outside_copying_calls_a_shutil_copy():
    """The invariant that keeps this fixed: one new `shutil.copytree` in
    a future feature reintroduces the whole problem, silently.

    Parsed rather than grepped, deliberately - four modules discuss these
    calls at length in their docstrings, and must not trip this."""
    package_root = Path(omnichest3d.__file__).parent
    offenders = []
    for path in sorted(package_root.rglob("*.py")):
        if path.name == "copying.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "shutil"
                and func.attr in _BANNED_SHUTIL_CALLS
            ):
                offenders.append(
                    f"{path.relative_to(package_root)}:{node.lineno} shutil.{func.attr}"
                )

    assert offenders == [], (
        "these must go through omnichest3d.copying, or copy_file_range comes back: "
        + ", ".join(offenders)
    )


def test_copying_is_importable_without_the_private_cpython_flag(monkeypatch):
    # The flag is private, so a future interpreter may drop it. That must
    # not be an ImportError at startup - the explicit copy_function on
    # every helper is what actually carries the guarantee.
    monkeypatch.delattr(shutil, "_USE_CP_COPY_FILE_RANGE", raising=False)
    importlib.reload(copying)

    assert not hasattr(shutil, "_USE_CP_COPY_FILE_RANGE")


# --- a copy whose bytes are known ---


def test_a_hashed_copy_has_the_dates_and_tells_what_it_read(tmp_path, monkeypatch):
    monkeypatch.setattr(copying, "_CHUNK_BYTES", 5)
    source, data = tmp_path / "a.stl", b"solid something" * 3
    source.write_bytes(data)
    os.utime(source, ns=(1, 1_600_000_000_123_456_789))
    counted = []

    read = copying.copy_hashed(source, tmp_path / "b.stl", head_bytes=3, on_bytes=counted.append)

    assert (tmp_path / "b.stl").read_bytes() == data
    assert (tmp_path / "b.stl").stat().st_mtime_ns == 1_600_000_000_123_456_789
    assert read == copying.Copied(zlib.crc32(data), hashlib.sha256(data).digest(), len(data), data[:3])
    assert sum(counted) == len(data)


def test_a_hashed_copy_never_writes_over_a_file_and_stops_when_told(tmp_path):
    source, there, stop = tmp_path / "a", tmp_path / "b", threading.Event()
    source.write_bytes(b"a")
    there.write_bytes(b"another's")
    with pytest.raises(FileExistsError):
        copying.copy_hashed(source, there, head_bytes=1)
    assert there.read_bytes() == b"another's"
    stop.set()
    with pytest.raises(copying.CopyStopped):
        copying.copy_hashed(source, tmp_path / "c", head_bytes=1, cancel=stop)


def test_a_filesystem_that_cannot_be_asked_to_write_is_taken_at_its_word(tmp_path, monkeypatch):
    for path in (tmp_path, tmp_path / "a"):
        if path != tmp_path:
            path.write_bytes(b"a")
        copying.force_to_disk(path)

    def answers(number):
        def fsync(fd):
            raise OSError(number, os.strerror(number))

        return fsync

    monkeypatch.setattr(os, "fsync", answers(errno.EINVAL))
    copying.force_to_disk(tmp_path / "a")
    monkeypatch.setattr(os, "fsync", answers(errno.EIO))
    with pytest.raises(OSError):
        copying.force_to_disk(tmp_path / "a")
