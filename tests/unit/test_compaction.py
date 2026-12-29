import os
from pathlib import Path

from omnichest3d import copying
from omnichest3d.execution.compaction import compact_destination


def test_collapses_nested_single_child_chain(tmp_path):
    dest = tmp_path / "Ancient Cavern"
    dest.mkdir()
    inner1 = dest / "Ancient Cavern"
    inner1.mkdir()
    inner2 = inner1 / "Files"
    inner2.mkdir()
    (inner2 / "file1.stl").write_bytes(b"x")

    steps = compact_destination(dest)

    assert len(steps) == 2
    assert (dest / "file1.stl").is_file()
    assert not inner1.exists()


def test_genuine_branching_is_left_alone(tmp_path):
    dest = tmp_path / "pack"
    dest.mkdir()
    (dest / "subdir_a").mkdir()
    (dest / "subdir_b").mkdir()

    steps = compact_destination(dest)

    assert steps == []
    assert (dest / "subdir_a").exists()
    assert (dest / "subdir_b").exists()


def test_already_flat_is_a_noop(tmp_path):
    dest = tmp_path / "pack"
    dest.mkdir()
    (dest / "file.stl").write_bytes(b"x")

    steps = compact_destination(dest)

    assert steps == []
    assert (dest / "file.stl").is_file()


def test_single_subdir_with_sibling_file_is_not_collapsed(tmp_path):
    dest = tmp_path / "pack"
    dest.mkdir()
    (dest / "only_subdir").mkdir()
    (dest / "readme.txt").write_bytes(b"x")

    steps = compact_destination(dest)

    assert steps == []
    assert (dest / "only_subdir").exists()


def test_self_named_triple_nesting_does_not_collide(tmp_path):
    # Real bug found running against real downloads: a folder whose OWN
    # name matches one of ITS OWN children's names (NAME/NAME/NAME/files)
    # previously crashed with "Destination path ... already exists",
    # because the not-yet-removed source folder occupied the exact path
    # its own same-named child was being moved to. "Fan Art - Mikey from
    # TMNT Last Ronin Version - Statue" was the real archive that
    # surfaced this.
    dest = tmp_path / "NAME"
    dest.mkdir()
    level1 = dest / "NAME"
    level1.mkdir()
    level2 = level1 / "NAME"
    level2.mkdir()
    (level2 / "model.stl").write_bytes(b"x")

    steps = compact_destination(dest)

    assert len(steps) == 2
    assert (dest / "model.stl").is_file()
    assert not level1.exists()


def test_self_named_double_nesting_with_sibling_content(tmp_path):
    # A variant with real sibling content alongside the self-named child,
    # to confirm nothing gets silently dropped during the staging move.
    dest = tmp_path / "NAME"
    dest.mkdir()
    only_child = dest / "NAME"
    only_child.mkdir()
    (only_child / "NAME").mkdir()
    (only_child / "NAME" / "deep.stl").write_bytes(b"deep")
    (only_child / "readme.txt").write_bytes(b"hi")

    steps = compact_destination(dest)

    assert len(steps) == 1
    assert (dest / "readme.txt").read_bytes() == b"hi"
    assert (dest / "NAME" / "deep.stl").read_bytes() == b"deep"


def test_the_drain_goes_through_the_copy_helper(tmp_path, monkeypatch):
    # This looks like a same-directory move that can only be a rename,
    # but an Unraid user share spans physical disks and raises EXDEV for
    # exactly this - and on that fallback the move copies and then
    # DELETES the source, letting a delete failure propagate as a hard
    # error that fails the whole unit.
    dest = tmp_path / "Ancient Cavern"
    inner = dest / "Ancient Cavern"
    inner.mkdir(parents=True)
    (inner / "file1.stl").write_bytes(b"x")

    moved = []
    real_move = copying.move

    def spy_move(source, destination):
        moved.append(Path(source).name)
        return real_move(source, destination)

    monkeypatch.setattr("omnichest3d.execution.compaction.move", spy_move)

    compact_destination(dest)

    assert moved == ["file1.stl"]
    assert (dest / "file1.stl").read_bytes() == b"x"


def test_the_drain_survives_a_cross_device_rename(tmp_path, monkeypatch):
    # The EXDEV fallback above, exercised for real: copy-then-delete
    # rather than rename, all the way through omnichest3d.copying.
    dest = tmp_path / "Ancient Cavern"
    inner = dest / "Ancient Cavern"
    inner.mkdir(parents=True)
    (inner / "file1.stl").write_bytes(b"x")

    real_rename = os.rename
    calls = {"n": 0}

    def refuse_the_drains_rename(src, dst, *args, **kwargs):
        # The staging rename must still work - it is what makes the
        # self-named-wrapper case safe - so only the drain is refused.
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("simulated EXDEV: cross-device link")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", refuse_the_drains_rename)

    compact_destination(dest)

    assert calls["n"] > 1  # the drain really did hit the refused rename
    assert (dest / "file1.stl").read_bytes() == b"x"
    assert not inner.exists()
