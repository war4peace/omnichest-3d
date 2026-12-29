"""A tree that arrives, put in a pack's shape (execution/arrivals.py): one
synthetic tree per order rule, at the seam both arrivals call - the run
(runner._prepare_the_tree) and Process archives (archives_action). Each
rule's test fails if its step moves."""

import io
import os
import stat
import struct
import zipfile
from pathlib import Path

import pytest

from omnichest3d.execution import arrivals, junk
from omnichest3d.execution.dispatch import ExecutionOp

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 56
#: A Mac's Finder data, as a Windows extractor leaves it: `._` become `_`.
FORK = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        " + b"\0" * 64
#: An AppleDouble fork, ~300 bytes, as a Finder-made archive carries one.
APPLEDOUBLE = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        " + b"\0" * 260
KINDS = frozenset(junk.DEFAULT_KINDS)


def _stl(seed: int) -> bytes:
    return b"\0" * 80 + struct.pack("<I", 4) + bytes((seed * 7 + i) % 251 for i in range(200))


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() or p.is_symlink()}


def _shape(tree: Path, kinds=KINDS, **kwargs) -> arrivals.Shaped:
    return arrivals.shape(tree, kinds, 60, name="Knight", **kwargs)


def test_the_steps_run_in_their_one_order(tmp_path, monkeypatch):
    tree = _tree(tmp_path / "tree", {"Pack/knight.stl": _stl(1), "Pack/Arm.zip": _zip({"arm.stl": _stl(2)})})
    order = []

    def recorded(name, real):
        def step(*args, **kwargs):
            order.append(name)
            return real(*args, **kwargs)

        return step

    for name in ("make_tree_writable", "drop_symlinks", "strip_macos_metadata", "extract_nested_archives"):
        monkeypatch.setattr(arrivals, name, recorded(name, getattr(arrivals, name)))
    monkeypatch.setattr(arrivals, "compact_destination", recorded("compact_destination", arrivals.compact_destination))
    monkeypatch.setattr(junk, "sweep_tree", recorded("sweep_tree", junk.sweep_tree))

    _shape(tree)

    assert order == [
        "make_tree_writable",
        "drop_symlinks",
        "strip_macos_metadata",
        "sweep_tree",
        "extract_nested_archives",
        "sweep_tree",
        "compact_destination",
    ]


def test_a_read_only_folder_is_writable_before_a_macs_files_are_stripped(tmp_path, monkeypatch):
    # Root, which the tests run as, unlinks out of a 0o555 folder anyway;
    # a server that is not root cannot, so the mode is asked when the
    # strip begins.
    tree = _tree(tmp_path / "tree", {"Color/model.stl": _stl(1), "Color/._model.stl": APPLEDOUBLE})
    (tree / "Color").chmod(0o555)
    modes = []
    real = arrivals.strip_macos_metadata

    def strip(root, *args, **kwargs):
        modes.append(stat.S_IMODE(os.lstat(root / "Color").st_mode))
        return real(root, *args, **kwargs)

    monkeypatch.setattr(arrivals, "strip_macos_metadata", strip)

    _shape(tree)

    assert modes == [0o777]
    assert _files(tree) == {"model.stl"}


def test_a_link_named_like_an_archive_is_dropped_before_anything_follows_it(tmp_path):
    outside = _tree(tmp_path / "outside", {"outside.zip": _zip({"outside.stl": _stl(9)}), "elsewhere.stl": _stl(8)})
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1)})
    (tree / "Inner.zip").symlink_to(outside / "outside.zip")
    (tree / "Parts").symlink_to(outside)
    steps: list[ExecutionOp] = []

    _shape(tree, on_step=steps.append)

    assert _files(tree) == {"model.stl"}
    assert _files(outside) == {"outside.zip", "elsewhere.stl"}
    assert steps[0] == ExecutionOp("cleanup", tree, None, "2 symbolic link(s) removed")


def test_a_macs_fork_named_like_an_archive_never_reaches_the_archives_inside(tmp_path):
    tree = _tree(
        tmp_path / "tree",
        {"Pack/knight.stl": _stl(1), "Pack/._Arm.zip": APPLEDOUBLE, "__MACOSX/Pack/._knight.stl": APPLEDOUBLE},
    )

    shaped = _shape(tree, kinds=frozenset())

    assert _files(tree) == {"knight.stl"}
    assert shaped.opened == 0


def test_a_macs_finder_data_that_lost_its_dot_is_swept_before_the_archives_inside(tmp_path):
    tree = _tree(tmp_path / "tree", {"Knight/knight.stl": _stl(1), "Knight/_Arm.zip": FORK})

    shaped = _shape(tree)

    assert _files(tree) == {"knight.stl"}
    assert shaped.junk == 1


def test_where_the_library_keeps_a_macs_files_that_one_fails_the_arrival(tmp_path):
    tree = _tree(tmp_path / "tree", {"Knight/knight.stl": _stl(1), "Knight/_Arm.zip": FORK})
    steps: list[ExecutionOp] = []

    with pytest.raises(arrivals.InsideFails) as failed:
        _shape(tree, kinds=frozenset(KINDS - {junk.JunkKind.MAC}), on_step=steps.append)

    assert not failed.value.result.success
    assert [(op.op, op.source.name) for op in steps] == [("extract", "_Arm.zip")]


def test_the_junk_an_archive_inside_brings_is_swept_before_the_folders_move_up(tmp_path):
    inner = _zip({"Thumbs.db": OLE, "Pack/a.stl": _stl(1), "Pack/b.stl": _stl(2)})
    tree = _tree(tmp_path / "tree", {"Pack.zip": inner})

    shaped = _shape(tree)

    assert _files(tree) == {"a.stl", "b.stl"}
    assert (shaped.junk, shaped.opened, len(shaped.compaction)) == (1, 1, 2)


def test_a_thumbs_db_beside_the_one_folder_is_swept_before_it_moves_up(tmp_path):
    tree = _tree(tmp_path / "tree", {"Thumbs.db": OLE, "Wrapper/a.stl": _stl(1), "Wrapper/b.stl": _stl(2)})

    _shape(tree)

    assert _files(tree) == {"a.stl", "b.stl"}


def test_a_library_that_sweeps_no_junk_keeps_it(tmp_path):
    tree = _tree(tmp_path / "tree", {"Thumbs.db": OLE, "Wrapper/a.stl": _stl(1)})

    shaped = _shape(tree, kinds=frozenset())

    assert _files(tree) == {"Thumbs.db", "Wrapper/a.stl"}
    assert shaped.junk == 0


def test_each_step_is_handed_on_as_the_run_journals_it(tmp_path):
    tree = _tree(
        tmp_path / "tree",
        {
            "Big/knight.stl": _stl(1),
            "Big/._knight.stl": APPLEDOUBLE,
            "Big/Thumbs.db": OLE,
            "Big/Arms.zip": _zip({"arm.stl": _stl(2), "desktop.ini": b"[.ShellClassInfo]\r\n"}),
        },
    )
    (tree / "Big" / "link.stl").symlink_to("knight.stl")
    steps: list[ExecutionOp] = []

    _shape(tree, on_step=steps.append)

    def shown(path):
        return None if path is None else path.relative_to(tmp_path).as_posix()

    assert [(op.op, shown(op.source), shown(op.destination), op.detail) for op in steps] == [
        ("cleanup", "tree", None, "1 symbolic link(s) removed"),
        ("cleanup", "tree", None, "macOS metadata removed: 1 file, 0 directories, 284 bytes"),
        ("cleanup", "tree", None, "1 junk file removed (1 Windows)"),
        ("extract", "tree/Big/Arms.zip", "tree/Big/Arms", None),
        ("cleanup", "tree/Big/Arms.zip", None, "nested archive removed after extraction"),
        ("cleanup", "tree", None, "1 junk file removed (1 Windows)"),
        ("compact", "tree/Big", "tree", None),
    ]
    assert _files(tree) == {"knight.stl", "Arms/arm.stl"}


def test_an_archive_inside_that_does_not_open_fails_once_its_steps_were_handed_on(tmp_path):
    tree = _tree(tmp_path / "tree", {"knight.stl": _stl(1), "Arm.zip": _zip({"arm.stl": _stl(2)})[:-30]})
    steps: list[ExecutionOp] = []

    with pytest.raises(arrivals.InsideFails) as failed:
        _shape(tree, on_step=steps.append)

    assert failed.value.result.operations == steps
    assert str(failed.value) == failed.value.result.error_detail


# --- steps 10 and 11: the names (the run's; Process archives leaves them) --------------


def _jpeg(red: int = 200) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (red, 10, 10)).save(buf, "JPEG")
    return buf.getvalue()


def _arrive(tree: Path, steps: list[ExecutionOp]) -> list[str]:
    """As the run takes a tree: shaped, named, its pictures read."""
    _shape(tree, on_step=steps.append)
    arrivals.name_files(tree, on_step=steps.append)
    return arrivals.pictures_carried_in(tree)


def test_a_file_without_an_extension_is_named_and_a_zip_so_named_stays_closed(tmp_path):
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1), "Bonus": _zip({"x.stl": _stl(2)}), "Plain": _stl(3)})
    steps: list[ExecutionOp] = []

    _arrive(tree, steps)

    assert _files(tree) == {"model.stl", "Bonus.zip", "Plain.stl"}
    assert zipfile.is_zipfile(tree / "Bonus.zip")
    assert [(op.op, op.source.name, op.destination.name, op.detail) for op in steps] == [
        ("relabel", "Bonus", "Bonus.zip", "no extension: a zip archive"),
        ("relabel", "Plain", "Plain.stl", "no extension: an STL model"),
    ]


def test_a_file_without_an_extension_beside_its_twin_goes(tmp_path):
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1), "model": _stl(1)})
    steps: list[ExecutionOp] = []

    _arrive(tree, steps)

    assert _files(tree) == {"model.stl"}
    assert [(op.op, op.source.name, op.detail) for op in steps] == [
        ("cleanup", "model", "no extension, the same file as model.stl beside it")
    ]


def test_a_mislabelled_file_is_renamed_and_a_zip_so_named_stays_closed(tmp_path):
    tree = _tree(
        tmp_path / "tree", {"model.stl": _stl(1), "Extra.url": _zip({"y.stl": _stl(2)}), "photo.stl": _jpeg()}
    )
    steps: list[ExecutionOp] = []

    _arrive(tree, steps)

    assert _files(tree) == {"model.stl", "Extra.zip", "photo.jpg"}
    assert zipfile.is_zipfile(tree / "Extra.zip")
    assert [(op.op, op.source.name, op.destination.name, op.detail) for op in steps] == [
        ("relabel", "Extra.url", "Extra.zip", "ZIP archive"),
        ("relabel", "photo.stl", "photo.jpg", "JPEG image"),
    ]


def test_a_mislabelled_copy_of_the_file_beside_it_goes(tmp_path):
    picture = _jpeg()
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1), "photo.stl": picture, "photo.jpg": picture})
    steps: list[ExecutionOp] = []

    _arrive(tree, steps)

    assert _files(tree) == {"model.stl", "photo.jpg"}
    assert [(op.op, op.source.name, op.detail) for op in steps] == [
        ("cleanup", "photo.stl", "a JPEG image, the same file as photo.jpg beside it")
    ]


def test_a_mislabelled_file_the_tool_cannot_fix_is_left_and_said(tmp_path, caplog):
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1), "broken.stl": b"\xff\xd8\xff\xe0" + b"\0" * 60})
    steps: list[ExecutionOp] = []

    with caplog.at_level("INFO", logger="omnichest3d.execution.arrivals"):
        _arrive(tree, steps)

    assert _files(tree) == {"model.stl", "broken.stl"}
    assert steps == []
    assert any(r.getMessage().startswith("left alone: ") for r in caplog.records)


# --- step 12: the author's pictures ---------------------------------------------------


def test_the_authors_pictures_are_read_where_they_end_up(tmp_path):
    tree = _tree(
        tmp_path / "tree",
        {
            "Wrapper/model.stl": _stl(1),
            "Wrapper/_img_/cover.jpg": _jpeg(200),
            "Wrapper/Inner.zip": _zip({"c.stl": _stl(2), "_img_/inner.jpg": _jpeg(150)}),
        },
    )

    pictures = _arrive(tree, [])

    assert pictures == ["_img_/cover.jpg", "Inner/_img_/inner.jpg"]


def test_a_link_in_an_img_folder_is_never_read_as_the_authors(tmp_path):
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1), "_img_/cover.jpg": _jpeg()})
    (tree / "_img_" / "elsewhere.jpg").symlink_to(tmp_path / "outside.jpg")
    (tmp_path / "outside.jpg").write_bytes(_jpeg(100))

    assert arrivals.pictures_carried_in(tree) == ["_img_/cover.jpg"]


def test_a_tree_without_an_img_folder_has_no_authors_pictures(tmp_path):
    tree = _tree(tmp_path / "tree", {"model.stl": _stl(1), "image/cover.jpg": _jpeg()})

    assert arrivals.pictures_carried_in(tree) == []
