"""deletions.remove_tree: removing a folder with proof it is gone.

Tests run as root, so a chmod refuses nothing here - the refusals are
injected (the same approach as tests/unit/test_access_problems.py), and
the real thing was measured on the NFS scratch share.
"""

from __future__ import annotations

import errno
import logging
import os

import pytest

from omnichest3d import deletions


def _denied(path):
    return PermissionError(errno.EACCES, "Permission denied", os.fspath(path))


def _tree(root, files):
    for relative in files:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(b"x")
    return root


def _stuck(monkeypatch, name):
    """Every unlink of a file called `name` is refused - through the real
    rmtree, which unlinks by name beside a directory fd."""
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == name:
            raise _denied(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)


def test_a_tree_that_goes_is_gone(tmp_path):
    target = _tree(tmp_path / "pack", ["a.stl", "sub/b.stl"])

    removal = deletions.remove_tree(target)

    assert removal.gone
    assert removal.problems == []
    assert not target.exists()


def test_a_folder_already_gone_is_gone(tmp_path):
    assert deletions.remove_tree(tmp_path / "never-was").gone


def test_one_stuck_file_is_the_one_problem_named(tmp_path, monkeypatch, caplog):
    """Not the two folders it kept from being empty: those are its
    consequence, not problems of their own."""
    target = _tree(tmp_path / "pack", ["a.stl", "sub/stuck.stl"])
    _stuck(monkeypatch, "stuck.stl")

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        removal = deletions.remove_tree(target)

    assert not removal.gone
    assert removal.refused
    assert [where for where, _why in removal.problems] == ["sub/stuck.stl"]
    assert removal.problems[0][1].startswith("permission denied")
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*")) == ["sub", "sub/stuck.stl"]
    assert any("cannot delete" in r.getMessage() and "stuck.stl" in r.getMessage() for r in caplog.records)


def test_a_folder_left_non_empty_with_nothing_refused_is_named(tmp_path, monkeypatch):
    """A file that arrives while the folder is being removed: only the folder's
    own removal fails, and the folder is named. (What NFS keeps for a file still
    open, `.nfs` and 24 hex digits, goes by itself and is not this case:
    tests/unit/test_locked_leftovers.py.)"""
    target = _tree(tmp_path / "pack", ["a.stl"])
    real_rmdir = os.rmdir

    def rmdir(path, *args, **kwargs):
        (target / "arrived.txt").write_bytes(b"x")
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", rmdir)

    removal = deletions.remove_tree(target)

    assert not removal.gone
    assert [where for where, _why in removal.problems] == ["."]
    assert "not empty" in removal.problems[0][1]


def test_a_folder_that_cannot_be_looked_at_is_not_gone(tmp_path, monkeypatch):
    """Path.exists() said gone here, on Python 3.14: os.path.exists is
    False for ANY stat failure."""
    target = _tree(tmp_path / "pack", ["a.stl"])
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == os.fspath(target):
            raise _denied(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)

    removal = deletions.remove_tree(target)

    monkeypatch.undo()
    assert not removal.gone
    assert removal.refused
    assert removal.problems[0][0] == "."
    assert (target / "a.stl").exists()


def test_describe_names_the_first_problem_and_counts_the_rest():
    assert deletions.Removal().describe() == "it is still there"
    assert deletions.Removal(problems=[(".", "permission denied")]).describe() == "permission denied"
    assert (
        deletions.Removal(problems=[("a/b.stl", "permission denied"), ("c", "x"), ("d", "y")]).describe()
        == "a/b.stl: permission denied (and 2 more)"
    )


# --- deleting: the four rules around a deletion ---------------

PACK = "the pack “Cask N Play” (pack 1, /x)"


def _lines(caplog) -> list[tuple[str, str]]:
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "omnichest3d.deletions"]


def test_a_deletion_says_what_goes_before_anything_goes_and_what_went_after(tmp_path, monkeypatch, caplog):
    root = _tree(tmp_path / "pack", ["Roof/Left.stl", "Base.stl"])
    said_first: list[list[str]] = []
    real = deletions.remove_file

    def remove_file(target):
        said_first.append([m for _, m in _lines(caplog)])
        return real(target)

    monkeypatch.setattr(deletions, "remove_file", remove_file)
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, f"Roof/Left.stl from {PACK}", "an admin chose it") as going:
            removal = going.file("Roof/Left.stl")

    assert removal.gone and not (root / "Roof").exists() and (root / "Base.stl").exists()
    assert said_first == [[f"owner is deleting Roof/Left.stl from {PACK}: an admin chose it"]]
    assert _lines(caplog) == [
        ("INFO", f"owner is deleting Roof/Left.stl from {PACK}: an admin chose it"),
        ("INFO", f"owner deleted Roof/Left.stl from {PACK}"),
        ("INFO", f"owner deleted the folder Roof from {PACK}, left empty"),
    ]
    assert going.emptied == ["Roof"]


def test_the_callers_detail_ends_the_line_after(tmp_path, caplog):
    root = _tree(tmp_path / "pack", ["a.stl"])
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, "a.stl") as going:
            going.file("a.stl")
            going.said("1 model")

    assert _lines(caplog)[-1] == ("INFO", "owner deleted a.stl: 1 model")


def test_nothing_gone_is_a_warning_with_what_stopped_it_and_the_detail(tmp_path, monkeypatch, caplog):
    root = _tree(tmp_path / "pack", ["a.stl"])
    _stuck(monkeypatch, "a.stl")
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, "a.stl") as going:
            removal = going.file("a.stl")
            going.said("1 model left")

    assert not removal.done and (root / "a.stl").exists()
    level, message = _lines(caplog)[-1]
    assert level == "WARNING" and message.startswith("owner could not delete a.stl: ")
    assert "denied" in message.lower() and message.endswith("; 1 model left")


def test_some_gone_is_a_warning_saying_how_many_stayed_and_the_first_by_its_path(tmp_path, monkeypatch, caplog):
    root = _tree(tmp_path / "pack", ["a.stl", "Deep/b.stl", "c.stl"])
    _stuck(monkeypatch, "b.stl")
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, f"3 files from {PACK}") as going:
            for relative in ("a.stl", "Deep/b.stl", "c.stl"):
                going.file(relative)

    assert not (root / "a.stl").exists() and (root / "Deep/b.stl").exists() and not (root / "c.stl").exists()
    level, message = _lines(caplog)[-1]
    assert level == "WARNING"
    assert message.startswith(f"owner deleted 3 files from {PACK}, all but 1: Deep/b.stl: ")
    assert going.emptied == []  # Deep still holds b.stl


def test_the_sweep_takes_what_the_deletion_emptied_up_to_the_root_and_never_it(tmp_path, caplog):
    root = _tree(tmp_path / "pack", ["A/B/C/x.stl", "A/y.stl", "Kept/z.stl", "only.stl"])
    (root / "A/Empty").mkdir()  # empty before, not the deletion's: stays
    with deletions.deleting("owner", root, PACK, "four files") as going:
        for relative in ("A/B/C/x.stl", "A/y.stl", "only.stl"):
            going.file(relative)

    assert going.emptied == ["A/B/C", "A/B"]
    assert (root / "A/Empty").is_dir() and (root / "Kept/z.stl").exists() and root.is_dir()

    with deletions.deleting("owner", root, PACK, "the last") as going:
        going.file("Kept/z.stl")
    assert going.emptied == ["Kept"] and root.is_dir()


def test_the_root_itself_goes_and_nothing_above_it(tmp_path, caplog):
    category = tmp_path / "Anime"
    root = _tree(category / "Nomiro", ["a.stl", "Deep/b.stl"])
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, config_path=tmp_path / "config.json") as going:
            removal = going.tree()
            going.said("2 models")

    assert removal.gone and not root.exists() and category.is_dir()
    assert going.emptied == []
    assert _lines(caplog) == [
        ("INFO", f"owner is deleting {PACK}"),
        ("INFO", "owner is deleting Deep/b.stl from Nomiro"),
        ("INFO", "owner is deleting a.stl from Nomiro"),
        ("INFO", f"owner deleted {PACK}: 2 models"),
    ]


def test_a_folder_taken_whole_names_each_file_before_the_first_goes(tmp_path, monkeypatch, caplog):
    """A folder deleted from a pack page was one line, "34 models", and
    nothing named the 34. Each file is a line, by its path inside the
    root, written before rmtree starts."""
    files = ["Videl/body.stl", "Videl/Parts/arm.stl", "Videl/_img_/body.jpg", "Goku.stl"]
    root = _tree(tmp_path / "Dragon Bell Z", files)
    seen: list[list[str]] = []
    real = deletions.shutil.rmtree

    def rmtree(path, **kwargs):
        seen.append([m for _, m in _lines(caplog)])
        return real(path, **kwargs)

    monkeypatch.setattr(deletions.shutil, "rmtree", rmtree)
    what = f"the folder Videl from {PACK}"
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, what, "2 models", config_path=tmp_path / "c.json") as going:
            going.tree("Videl")
            going.said("2 models")

    named = [
        f"owner is deleting {what}: 2 models",
        "owner is deleting Videl/Parts/arm.stl from Dragon Bell Z",
        "owner is deleting Videl/_img_/body.jpg from Dragon Bell Z",
        "owner is deleting Videl/body.stl from Dragon Bell Z",
    ]
    assert seen == [named]
    assert [m for _, m in _lines(caplog)] == [*named, f"owner deleted {what}: 2 models"]
    assert (root / "Goku.stl").exists() and not (root / "Videl").exists()


def test_a_folder_left_whole_names_no_file(tmp_path, caplog):
    """A folder holding a name that is not UTF-8 is left as it is: nothing
    goes, so nothing is named as going."""
    root = _tree(tmp_path / "pack", ["Walls/a.stl"])
    (root / "Walls").joinpath(os.fsdecode(b"caf\xe9.stl")).write_bytes(b"x")
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, "the folder Walls", config_path=tmp_path / "c.json") as going:
            removal = going.tree("Walls")

    assert not removal.done and (root / "Walls/a.stl").exists()
    assert not [m for _, m in _lines(caplog) if m.startswith("owner is deleting Walls/")]
    assert _lines(caplog)[0] == ("INFO", "owner is deleting the folder Walls")
    assert _lines(caplog)[-1][0] == "WARNING"


def test_a_folder_left_holding_files_still_open_is_remembered_and_said(tmp_path, monkeypatch, caplog):
    from omnichest3d import locked_leftovers

    root = _tree(tmp_path / "pack", ["Walls/a.stl"])
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(deletions, "remove_tree", lambda target, **_: deletions.Removal(locked=[".nfs0001"]))
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, f"the folder Walls from {PACK}", config_path=config_path) as going:
            removal = going.tree("Walls")
            going.said("1 model")

    assert removal.done
    assert locked_leftovers._load(config_path) == [str(root / "Walls")]
    assert _lines(caplog)[-1] == (
        "INFO",
        f"owner deleted the folder Walls from {PACK}: 1 model; 1 file(s) still open elsewhere stay until they close",
    )


def test_a_folders_deletion_needs_the_config_path_and_removes_nothing_without_it(tmp_path):
    root = _tree(tmp_path / "pack", ["Walls/a.stl"])
    with pytest.raises(ValueError):
        with deletions.deleting("owner", root, PACK) as going:
            going.tree("Walls")
    assert (root / "Walls/a.stl").exists()


def test_a_path_outside_the_root_is_refused(tmp_path):
    root = _tree(tmp_path / "pack", ["a.stl"])
    (tmp_path / "outside.stl").write_bytes(b"x")
    for relative in ("../outside.stl", str(tmp_path / "outside.stl")):
        with pytest.raises(ValueError):
            with deletions.deleting("owner", root, PACK) as going:
                going.file(relative)
    assert (tmp_path / "outside.stl").exists()


def test_an_error_in_the_block_still_says_what_went_and_sweeps(tmp_path, caplog):
    root = _tree(tmp_path / "pack", ["Roof/a.stl"])
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with pytest.raises(RuntimeError, match="the rows"):
            with deletions.deleting("owner", root, PACK, "a.stl") as going:
                going.file("Roof/a.stl")
                raise RuntimeError("the rows")

    assert not (root / "Roof").exists()
    assert ("INFO", "owner deleted a.stl") in _lines(caplog)


def test_a_removal_made_elsewhere_is_counted_as_handed_over(tmp_path, caplog):
    root = tmp_path / "pack"
    root.mkdir()
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, f"files a Mac leaves behind from {PACK}") as going:
            going.made(2, [("Deep/._a.stl", "permission denied")])

    assert _lines(caplog)[-1] == (
        "WARNING",
        f"owner deleted files a Mac leaves behind from {PACK}, all but 1: Deep/._a.stl: permission denied",
    )


def test_an_empty_folder_goes_with_the_empty_folders_in_it(tmp_path):
    (tmp_path / "Empty/Inner/Deeper").mkdir(parents=True)

    removal = deletions.remove_empty_folder(tmp_path / "Empty")

    assert removal.gone and not (tmp_path / "Empty").exists()


def test_an_empty_folder_holding_something_now_stays_whole(tmp_path):
    (tmp_path / "Empty/Inner").mkdir(parents=True)
    (tmp_path / "Empty/Other").mkdir()
    (tmp_path / "Empty/Inner/new.stl").write_bytes(b"x")

    removal = deletions.remove_empty_folder(tmp_path / "Empty")

    assert not removal.done and removal.describe() == "it holds something now"
    assert (tmp_path / "Empty/Inner/new.stl").exists()


def test_an_empty_folder_that_is_a_file_now_or_gone(tmp_path):
    (tmp_path / "file").write_bytes(b"x")

    assert deletions.remove_empty_folder(tmp_path / "file").describe() == "it is not a folder now"
    assert deletions.remove_empty_folder(tmp_path / "gone").gone


def test_a_file_the_line_does_not_name_is_named_with_what_stopped_it(tmp_path, monkeypatch, caplog):
    root = _tree(tmp_path / "pack", ["Roof/a.stl"])
    _stuck(monkeypatch, "a.stl")
    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        with deletions.deleting("owner", root, PACK, f"1 file from {PACK}", "Roof/a.stl") as going:
            going.file("Roof/a.stl")
        with deletions.deleting("owner", root, PACK, f"Roof/a.stl from {PACK}") as going:
            going.file("Roof/a.stl")

    batch, single = [m for level, m in _lines(caplog) if level == "WARNING"]
    assert batch.startswith(f"owner could not delete 1 file from {PACK}: Roof/a.stl: ")
    assert single.startswith(f"owner could not delete Roof/a.stl from {PACK}: ") and "Roof/a.stl: " not in single


def test_of_a_folder_copied_away_only_the_files_as_they_were_copied_go(tmp_path):
    old = tmp_path / "Dragon"
    (old / "parts").mkdir(parents=True)
    for name in ("a.stl", "changed.stl", "parts/b.stl"):
        (old / name).write_bytes(b"solid")
    copied = {
        path.relative_to(old).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in old.rglob("*.stl")
    }
    (old / "changed.stl").write_bytes(b"solid, changed since")
    (old / "late.txt").write_bytes(b"put in since")

    left = deletions.remove_copied(old, copied)

    assert not left.done and sorted(left.different) == ["changed.stl", "late.txt"]
    assert sorted(path.name for path in old.rglob("*")) == ["changed.stl", "late.txt"]

    for path in ("changed.stl", "late.txt"):
        found = (old / path).stat()
        copied[path] = (found.st_size, found.st_mtime_ns)
    assert deletions.remove_copied(old, copied).gone and not old.exists()
    assert deletions.remove_copied(old, copied).gone
