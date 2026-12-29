# ruff: noqa: F811 - the fixtures of test_import_wizard.py are named again as arguments
"""The clean-up a library is given as it is added
(execution/cleaning.py). It deletes with nobody asked, so each step is
run on a made-up library whose every file is compared before and after,
and the list of changes is played over the files there were: it must give
the files there are."""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import struct
import threading
import time
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.test_add_library import _add_all, _one_press, _page, _text
from tests.unit.test_import_review import _import, _latest
from tests.unit.test_import_wizard import client, config  # noqa: F401 - fixtures
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_new_libraries import _choose, _library
from omnichest3d import change_list, library_db, library_folders, new_libraries, settings
from omnichest3d.execution import cleaning, duplicate_pairs, junk
from omnichest3d.library_db import import_changes
from omnichest3d.webui import cleanup

ALL = settings.CLEANUP_STEPS


def _stl(seed: int, triangles: int = 100) -> bytes:
    """A model that opens, its bytes its own."""
    body = b"".join(
        struct.pack("<12fH", 0, 0, 1, i, seed, 0, i + 1, seed, 0, i, seed + 1, 1, 0) for i in range(triangles)
    )
    return b"made by a test".ljust(80, b" ") + struct.pack("<I", triangles) + body


def _big(seed: int, triangles: int = 12_000) -> bytes:
    """600 KB: a folder held twice in a pack counts from 1 MB."""
    return b"made by a test".ljust(80, b" ") + struct.pack("<I", triangles) + _stl(seed, 1)[84:] * triangles


def _picture(colour: tuple[int, int, int], side: int = 24) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (side, side), colour).save(out, "JPEG")
    return out.getvalue()


def _write(root: Path, files: dict[str, bytes]) -> Path:
    for path, data in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return root


def _zip(path: Path, files: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


GOOD = {f"Vases/Good {n}/{part}.stl": _stl(1000 + 10 * n + i, 400) for n in range(20) for i, part in enumerate("ab")}


@pytest.fixture
def untidy(tmp_path):
    """Something for every step, among packs with nothing the matter."""
    root = _write(tmp_path / "Untidy", {
        **GOOD,
        "Vases/Good and big/vase.stl": _big(999, 120_000),
        # extensions
        "Toys/Lost/vase": _stl(1),
        "Toys/Lost/base.stl": _stl(2),
        "Toys/Dated/car.stl": _stl(3),
        # junk
        "Toys/Junky/boat.stl": _stl(4),
        "Toys/Junky/Thumbs.db": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(600),
        "Toys/Junky/desktop.ini": b"[.ShellClassInfo]\r\nIconIndex=0\r\n",
        "Toys/Pictures only/look.txt": b"no model here",
        # macos
        "Toys/Mac/plane.stl": _stl(5),
        "Toys/Mac/.DS_Store": b"\x00\x00\x00\x01Bud1" + bytes(100),
        "Toys/Mac/._plane.stl": b"\x00\x05\x16\x07\x00\x02\x00\x00" + bytes(100),
        # compaction
        "Toys/Deep/Deep/files/train.stl": _stl(6),
        # duplicates
        "Toys/Twice/files/one.stl": _big(7),
        "Toys/Twice/files/two.stl": _big(8),
        "Toys/Twice/files (copy)/one.stl": _big(7),
        "Toys/Twice/files (copy)/two.stl": _big(8),
        # pairs
        "Toys/Crane/crane.stl": _stl(9),
        "Toys/Crane/hook.stl": _stl(10),
        "Tools/The Crane/crane.stl": _stl(9),
        "Tools/The Crane/hook.stl": _stl(10),
        "Tools/The Crane/notes.txt": b"only here",
        # windows names
        "Toys/Odd/Cube?.stl": _stl(11),
    })
    (root / "Toys/Junky/nothing in it").mkdir()
    os.utime(root / "Toys/Dated/car.stl", (4_000_000_000, 4_000_000_000))
    _zip(root / "Toys/Zipped/new.zip", {"wheel.stl": _stl(12), "axle.stl": _stl(13)})
    _zip(root / "Toys/Zipped again/copy.zip", {"kept.stl": _stl(14)})
    _write(root, {"Toys/Zipped/car.stl": _stl(15), "Toys/Zipped again/kept.stl": _stl(14)})
    return root


def _add(config, root: Path, steps=ALL, **kwargs) -> int:
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(root), user_id=None)
    finally:
        conn.close()
    # Where an archive is opened, and no floor to keep under it.
    config.stl_tmp_path.mkdir(exist_ok=True)
    config = replace(config, free_space_floor_gb=0.0)
    _one_press(config, library.id, cleanup=steps, **kwargs)
    return library.id


def _changes(config, folder_id: int) -> list[sqlite3.Row]:
    """In the order they were made."""
    conn = _conn(config)
    try:
        return sorted(library_db.library_changes(conn, folder_id), key=lambda change: change["id"])
    finally:
        conn.close()


def _played(before: dict[str, bytes], changes, after: dict[str, bytes]) -> dict[str, bytes]:
    """The files there were, with every listed change made to them."""
    files = dict(before)
    for change in changes:
        path, became = change["path"], change["became"]
        inside = {name: data for name, data in files.items() if name == path or name.startswith(f"{path}/")}
        if change["action"] in ("deleted", "unpacked"):
            for name in inside:
                del files[name]
            if became:  # what came out of an archive
                files.update({n: d for n, d in after.items() if n.startswith(f"{became}/") and n not in before})
        elif change["action"] in ("moved", "renamed"):
            for name, data in inside.items():
                files.pop(name)
                files[became + name.removeprefix(path)] = data
    return files


def _done(config, folder_id: int) -> dict:
    """The Clean-up stage as it was saved."""
    latest = _latest(config, folder_id)
    assert latest["status"] == "finished", latest["stopped_reason"]
    return next(stage for stage in json.loads(latest["stages"]) if stage["key"] == "cleanup")


def _in_step(config, folder_id: int) -> None:
    """The database holds the models the share does, and no other."""
    conn = _conn(config)
    try:
        for pack in conn.execute("SELECT id, stl_out_path FROM packs WHERE folder_id = ?", (folder_id,)).fetchall():
            root = Path(pack["stl_out_path"])
            rows = {r[0] for r in conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (pack["id"],))}
            assert rows == {p.relative_to(root).as_posix() for p in root.rglob("*.stl") if p.name[0] != "."}, root
    finally:
        conn.close()


# --- each step by itself ---

#: A step: what goes, and what comes in its place.
EXPECTED = {
    "archives": (
        {"Toys/Zipped/new.zip", "Toys/Zipped again/copy.zip"},
        {"Toys/Zipped/new/wheel.stl": _stl(12), "Toys/Zipped/new/axle.stl": _stl(13)},
    ),
    "extensions": ({"Toys/Lost/vase"}, {"Toys/Lost/vase.stl": _stl(1)}),
    "junk": ({"Toys/Junky/Thumbs.db", "Toys/Junky/desktop.ini"}, {}),
    "macos": ({"Toys/Mac/.DS_Store", "Toys/Mac/._plane.stl"}, {}),
    "compaction": ({"Toys/Deep/Deep/files/train.stl"}, {"Toys/Deep/train.stl": _stl(6)}),
    "duplicates": ({"Toys/Twice/files (copy)/one.stl", "Toys/Twice/files (copy)/two.stl"}, {}),
    "windows_names": ({"Toys/Odd/Cube?.stl"}, {"Toys/Odd/Cube_.stl": _stl(11)}),
}


@pytest.mark.parametrize("step", EXPECTED)
def test_a_step_changes_its_own_files_and_no_other(config, untidy, step):
    before = _files(untidy)
    gone, came = EXPECTED[step]

    library = _add(config, untidy, (step,))

    after = _files(untidy)
    assert {name: data for name, data in after.items() if name not in before} == came
    assert set(before) - set(after) == gone
    assert all(after[name] == before[name] for name in before.keys() & after.keys())
    changes = _changes(config, library)
    assert changes and {change["step"] for change in changes} == {step} and all(c["reason"] for c in changes)
    assert _played(before, changes, after) == after
    _in_step(config, library)


def test_one_of_two_identical_packs_goes_and_gives_what_only_it_holds(config, untidy):
    before = _files(untidy)

    library = _add(config, untidy, ("pairs",))

    after = _files(untidy)
    left = {path.parent.as_posix() for path in map(Path, after) if path.name == "crane.stl"}
    assert len(left) == 1 and set(after.values()) == set(before.values())
    assert len(after) == len(before) - 2 and b"only here" in after.values()
    changes = _changes(config, library)
    assert [c["kind"] for c in changes if c["action"] == "deleted"] == ["pack"]
    assert _played(before, changes, after) == after
    _in_step(config, library)


def test_every_step_together_and_the_list_says_all_of_it(config, untidy):
    before = _files(untidy)
    assert (untidy / "Toys/Dated/car.stl").stat().st_mtime > time.time()

    library = _add(config, untidy, ALL, renames=True)

    after = _files(untidy)
    assert _played(before, _changes(config, library), after) == after
    assert set(before.values()) - set(after.values()) == {
        before[name]
        for name in (*EXPECTED["archives"][0], *EXPECTED["junk"][0], *EXPECTED["macos"][0])
    }
    assert set(GOOD) <= set(after) and "Toys/Pictures only/look.txt" in after
    assert (untidy / "Toys/Dated/car.stl").stat().st_mtime <= time.time()
    assert not (untidy / "Toys/Junky/nothing in it").exists()
    # Step after step, in the Clean-up page's order.
    steps = [change["step"] for change in _changes(config, library)]
    assert sorted(steps, key=[*ALL, "names"].index) == steps and set(ALL) <= set(steps)
    lines = _done(config, library)["lines"]
    assert [line.split(":")[0] for line in lines] == list(new_libraries.CLEANUP_TITLES.values())
    assert lines[0].startswith("Archives: 1 archive unpacked, 1 archive deleted, ")
    _in_step(config, library)


def test_nothing_is_cleaned_up_until_it_is_asked_for(config, untidy):
    before = _files(untidy)

    library = _add(config, untidy, ())

    assert _files(untidy) == before and _changes(config, library) == []
    assert _done(config, library)["lines"] == []


def test_a_second_adding_finds_only_what_a_later_step_left_to_an_earlier_one(config, untidy, tmp_path):
    """The second copy gone, *files* is a level of its own, which the step
    before the copies takes: it waits, and is on the tab."""
    _add(config, untidy, ALL)
    clean = _files(untidy)
    other = _config(tmp_path / "other")

    library = _add(other, untidy, ALL)

    assert [(c["step"], c["path"]) for c in _changes(other, library)] == [("compaction", "Toys/Twice/files")]
    assert sorted(_files(untidy).values()) == sorted(clean.values())


def test_many_finds_in_one_pack_are_each_listed(config, tmp_path):
    """The list is written by a connection of its own between the steps'
    own writes: neither may wait for the other."""
    picture = _picture((200, 30, 30))
    root = _write(tmp_path / "Many", {
        **GOOD,
        "Vases/Good and big/vase.stl": _big(999, 200_000),
        **{f"Toys/Lost/vase{n}": _stl(n) for n in range(4)},
        **{f"Toys/Lost/photo{n}.png": _picture((n * 40, 9, 9)) for n in range(3)},
        "Toys/Lost/same.stl": _stl(50),
        "Toys/Lost/same": _stl(50),
        **{f"Toys/Dated/car{n}.stl": _stl(60 + n) for n in range(4)},
        **{f"Toys/Junky/{folder}/{name}": b"[.ShellClassInfo]\r\nIconIndex=0\r\n" + folder.encode()
           for folder in "abc" for name in ("desktop.ini",)},
        "Toys/Junky/boat.stl": _stl(70),
        **{f"Toys/Mac/{folder}/.DS_Store": b"\x00\x00\x00\x01Bud1" + bytes(100) for folder in "abc"},
        **{f"Toys/Mac/{folder}/plane.stl": _stl(80 + n) for n, folder in enumerate("abc")},
        "Toys/Only a Mac/.DS_Store": b"\x00\x00\x00\x01Bud1" + bytes(100),
        "Toys/Deep/Deep/files/train.stl": _stl(90),
        "Toys/Deep/Deep/files/photo.jpg": picture,
        "Toys/Deep/Deep/photo.jpg": picture,
        "Toys/Deep/Deep/files/other.jpg": _picture((1, 2, 3)),
        "Toys/Deep/Deep/other.jpg": _picture((90, 200, 3), side=48),
        **{f"Toys/Twice/{folder}/{name}.stl": _big(n, 11_000)
           for folder in ("files", "files (copy)", "files (2)") for n, name in enumerate(("one", "two"))},
        **{f"Toys/{pack}/{part}.stl": _stl(100 + 10 * n + i)
           for n, packs in enumerate((("Crane", "The Crane"), ("Truck", "Trucks"), ("Digger", "Diggers")))
           for pack in packs for i, part in enumerate("ab")},
        "Toys/Crane/notes.txt": b"one",
        "Toys/The Crane/other notes.txt": b"two",
        "Toys/Odd?/Cube?/Cube?.stl": _stl(140),
        "Toys/Odd?/Cube?/Ball:.stl": _stl(141),
        "Toys/Odd?/fine.stl": _stl(142),
    })
    for n in range(4):
        os.utime(root / f"Toys/Dated/car{n}.stl", (4_000_000_000, 4_000_000_000))
    for n in range(3):
        _zip(root / f"Toys/Zipped/new{n}.zip", {f"wheel{n}.stl": _stl(150 + n), "readme.txt": b"x%d" % n})
        _zip(root / f"Toys/Zipped/copy{n}.zip", {"held.stl": _stl(160), f"photo{n}.jpg": _picture((3, 60 * n, 3))})
    _write(root, {"Toys/Zipped/held.stl": _stl(160)})
    before = _files(root)

    library = _add(config, root, ALL, renames=True)

    after, changes = _files(root), _changes(config, library)
    assert _played(before, changes, after) == after
    made = {(c["step"], c["action"], c["kind"]) for c in changes}
    assert made >= {
        ("archives", "unpacked", "archive"), ("archives", "deleted", "archive"), ("extensions", "renamed", "file"),
        ("extensions", "deleted", "file"), ("extensions", "dated", "file"), ("junk", "deleted", "file"),
        ("junk", "deleted", "folder"), ("macos", "deleted", "file"),
        ("compaction", "moved", "folder"), ("compaction", "deleted", "file"), ("compaction", "renamed", "file"),
        ("duplicates", "deleted", "folder"), ("pairs", "deleted", "pack"), ("pairs", "moved", "file"),
        ("windows_names", "renamed", "file"), ("windows_names", "renamed", "folder"),
        ("windows_names", "renamed", "pack"),
    }
    # No model is lost, and none of what only one pack held.
    models = {data for name, data in before.items() if data.startswith(b"made by")}
    assert models <= set(after.values()) and {b"one", b"two"} <= set(after.values())
    _in_step(config, library)


# --- a selection made from several packs ---

#: Each a pack with two models, big enough for its folder to be a copy.
FLOWERS = {
    f"Flowers/{name}/{part}.stl": _big(100 + 10 * n + i)
    for n, name in enumerate(("Rose", "Tulip", "Daisy", "Lily", "Iris"))
    for i, part in enumerate(("head", "stem"))
}
SHAPES = {
    "loose": "Picks/My flowers/{pack} {file}",
    "a folder for each pack": "Picks/My flowers/{pack}/{file}",
    "a folder for each pack, in one": "Picks/My flowers/flowers/{pack}/{file}",
}


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES)
def test_a_selection_made_from_several_packs_stays_as_it_is(config, tmp_path, shape):
    root = _write(tmp_path / "Flowers", {**GOOD, **FLOWERS})
    for path, data in FLOWERS.items():
        _, pack, file = path.split("/")
        _write(root, {shape.format(pack=pack, file=file): data})
    before = _files(root)

    library = _add(config, root, tuple(step for step in ALL if step != "compaction"))

    assert _files(root) == before and _changes(config, library) == []
    conn = _conn(config)
    try:
        folder = library_folders.folder(conn, library)
        listing = duplicate_pairs.listing(conn, folder, duplicate_pairs.load(config.config_path, folder))
        assert not listing.removing
    finally:
        conn.close()


# --- the quarter rule ---


def test_a_step_that_would_delete_more_than_a_quarter_deletes_nothing(config, tmp_path):
    """Four packs of ten are copies; the other steps go on."""
    models = {f"A/Pack {n}/{part}.stl": _stl(10 * n + i) for n in range(6) for i, part in enumerate("ab")}
    root = _write(tmp_path / "Copies", models)
    for path, data in list(models.items())[:8]:
        _write(root, {path.replace("A/Pack", "B/Other"): data})
    _write(root, {"A/Pack 0/desktop.ini": b"[.ShellClassInfo]\r\nIconIndex=0\r\n"})
    before = _files(root)

    library = _add(config, root, ("junk", "pairs"))

    assert set(before) - set(_files(root)) == {"A/Pack 0/desktop.ini"}
    stage = _done(config, library)
    assert stage["counts"] == [["refused.pairs", 40]]
    assert stage["lines"][1] == (
        "Identical packs: nothing was deleted, because 40% of the library would have been deleted."
    )


def test_the_result_names_only_the_steps_that_did_something(config, tmp_path):
    """The task list named each of the eight steps, "nothing was changed"
    after most."""
    models = {f"A/Pack {n}/{part}.stl": _stl(10 * n + i) for n in range(6) for i, part in enumerate("ab")}
    root = _write(tmp_path / "Copies", models)
    for path, data in list(models.items())[:8]:
        _write(root, {path.replace("A/Pack", "B/Other"): data})
    _write(root, {"A/Pack 0/desktop.ini": b"[.ShellClassInfo]\r\nIconIndex=0\r\n"})
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(root), user_id=None)
    finally:
        conn.close()
    config.stl_tmp_path.mkdir(exist_ok=True)

    result = _one_press(replace(config, free_space_floor_gb=0.0), library.id, cleanup=ALL)

    assert result.splitlines() == [
        "Library added: 10 packs with 20 models.",
        "Changed: Junk (1 file deleted, 32 B).",
        "Identical packs: nothing was deleted, because 40% of the library would have been deleted.",
        "Thumbnails are paused, and will be drawn once they are resumed.",
    ]


def test_the_quarter_is_of_the_size_too(config, tmp_path):
    files = {f"A/Pack {n}/{part}.stl": _stl(10 * n + i) for n in range(10) for i, part in enumerate("ab")}
    big = {name: _big(900 + i) for i, name in enumerate(("one.stl", "two.stl"))}
    for folder in ("files", "files (copy)"):
        files.update({f"A/Big/{folder}/{name}": data for name, data in big.items()})
    root = _write(tmp_path / "Big", files)

    library = _add(config, root, ("duplicates",))

    assert _files(root) == files
    ((key, percent),) = _done(config, library)["counts"]
    assert key == "refused.duplicates" and 25 < percent < 50


def test_what_a_cut_off_leg_deleted_counts_against_the_quarter(config, tmp_path):
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(_write(tmp_path / "L", GOOD)), user_id=None)
        _one_press(config, library.id)
        import_id = _latest(config, library.id)["id"]
        some = cleaning.Proposal(to_do=True, packs=4)
        assert cleaning._share(conn, library.id, import_id, "pairs", some) == 4 / 20
        for n in range(4):
            import_changes.note(
                conn, library_db.Change(import_id, "pairs", "deleted", f"Vases/Was {n}", None, "", "pack", 5), None
            )
        assert cleaning._share(conn, library.id, import_id, "pairs", some) == 8 / 24
        # Another step's share is its own.
        assert cleaning._share(conn, library.id, import_id, "junk", some) == 4 / 24
    finally:
        conn.close()


# --- packs with no model, a read-only share, a failure ---


@pytest.mark.parametrize(("choice", "stays"), [("review", True), ("keep", True), ("delete", False)])
def test_a_pack_with_no_model_goes_only_when_that_is_chosen(client, untidy, choice, stays):
    _choose(client, "new-library-cleanup", "junk")
    _choose(client, "new-library-modelless", choice)
    _add_all(client, untidy)

    assert (untidy / "Toys/Pictures only/look.txt").exists() is stays
    config = client.app.state.config
    library = _library(config, untidy)
    assert library.modelless_packs == choice and _done(config, library.id)["lines"]


def test_a_read_only_share_is_passed_over(client, untidy, monkeypatch):
    before = _files(untidy)
    _choose(client, "new-library-cleanup", "all")
    real = library_folders.folder

    def read_only(conn, folder_id):
        found = real(conn, folder_id)
        return found and replace(found, read_only=True)

    monkeypatch.setattr(library_folders, "folder", read_only)
    _add_all(client, untidy)

    config = client.app.state.config
    library = _library(config, untidy)
    assert _files(untidy) == before and _changes(config, library.id) == []
    assert _done(config, library.id)["lines"] == ["Nothing was cleaned up: the share is read-only."]


def test_a_step_that_fails_stops_the_adding(config, untidy, monkeypatch):
    def fails(*args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(cleaning.junk, "remove_junk", fails)
    with pytest.raises(OSError):
        _add(config, untidy, ALL)

    conn = _conn(config)
    try:
        latest = conn.execute("SELECT * FROM library_imports ORDER BY id DESC LIMIT 1").fetchone()
        assert latest["status"] == "failed" and latest["ready_at"] is None
    finally:
        conn.close()
    assert (untidy / "Toys/Mac/.DS_Store").exists()  # a later step's


# --- cut off by a restart ---


def test_a_restart_goes_on_with_the_steps_it_was_begun_with(config, untidy, monkeypatch):
    before = _files(untidy)
    cancel = threading.Event()
    real = junk.remove_junk

    def then_cut_off(*args, **kwargs):
        done = real(*args, **kwargs)
        cancel.set()
        return done

    with monkeypatch.context() as patched:
        patched.setattr(cleaning.junk, "remove_junk", then_cut_off)
        library = _add(config, untidy, ALL, cancel=cancel)
    assert _latest(config, library)["status"] == "running" and (untidy / "Toys/Mac/.DS_Store").exists()

    _import(config, library)

    after = _files(untidy)
    assert not (untidy / "Toys/Mac/.DS_Store").exists()
    changes = _changes(config, library)
    assert _played(before, changes, after) == after
    assert len({(c["path"], c["action"]) for c in changes}) == len(changes)
    # Resumed, a step says all it did, before the restart too.
    assert "2 files deleted" in _done(config, library)["lines"][2]


def test_a_change_cut_off_is_settled_by_what_the_share_holds(config, tmp_path):
    root = _write(tmp_path / "L", {"A/Pack/kept.stl": b"x", "A/Pack/new name.stl": b"x"})
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(root), user_id=None)
        import_id = library_db.start_import(conn, "[]", None, library.id, unattended=True)

        def begun(action, path, became=None):
            change = library_db.Change(import_id, "junk", action, path, became, "why", "file")
            import_changes.note(conn, change, None, settled=False)

        begun("deleted", "A/Pack/kept.stl")
        begun("deleted", "A/Pack/gone.stl")
        begun("renamed", "A/Pack/old name.stl", "A/Pack/new name.stl")
        begun("renamed", "A/Pack/kept.stl", "A/Pack/other.stl")
        begun("renamed", "A/Pack/lost.stl", "A/Pack/lost too.stl")
        conn.commit()
        assert library_db.library_changes(conn, library.id) == []

        change_list.look_again(conn, import_id, root)

        assert [c["path"] for c in library_db.library_changes(conn, library.id)] == [
            "A/Pack/gone.stl", "A/Pack/old name.stl",
        ]
        assert library_db.unsettled_changes(conn, import_id) == []
    finally:
        conn.close()


# --- the list ---


def test_a_change_is_on_the_list_only_when_it_is_made(config, tmp_path):
    root = _write(tmp_path / "L", {"A/Pack/x.stl": b"x"})
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(root), user_id=None)
        import_id = library_db.start_import(conn, "[]", None, library.id, unattended=True)
        conn.commit()
        with change_list.recording(config.database_path, import_id, root) as recorder:
            recorder.step = "junk"
            with change_list.making("deleted", "file", root / "A/Pack/x.stl", why="w") as change:
                change.done(7)
            with change_list.making("deleted", "file", root / "A/Pack/not done.stl"):
                pass
            with change_list.making("deleted", "file", tmp_path / "outside.stl") as change:
                change.done()
            elsewhere = threading.Thread(
                target=lambda: change_list.begin("deleted", "file", root / "A/Pack/another job's.stl").done()
            )
            elsewhere.start()
            elsewhere.join()
        with change_list.making("deleted", "file", root / "A/Pack/after.stl") as change:
            change.done()

        (only,) = library_db.library_changes(conn, library.id)
        assert (only["path"], only["size_bytes"], only["reason"]) == ("A/Pack/x.stl", 7, "w")
    finally:
        conn.close()


def test_the_words_of_a_tally():
    def tally(action, kind, count, size=0):
        return library_db.Tally("junk", action, kind, count, size)

    assert cleaning.changes_said([]) == ""
    assert cleaning.changes_said([tally("deleted", "archive", 9, 48_000_000), tally("unpacked", "archive", 14, 5)]) == (
        "14 archives unpacked, 9 archives deleted, 48.0 MB"
    )
    assert cleaning.changes_said([tally("dated", "file", 1), tally("renamed", "file", 1200)]) == (
        "1,200 files renamed, 1 file given a correct date"
    )


# --- Settings, Add a library, and the library's tab ---


def test_the_steps_are_the_clean_up_pages(config):
    assert tuple(step.key for step in cleanup.STEPS) == settings.CLEANUP_STEPS == tuple(new_libraries.CLEANUP_TITLES)
    for step in cleanup.STEPS:
        if step.key != "pairs":
            assert new_libraries.CLEANUP_TITLES[step.key] == step.title
    assert set(settings.MODELLESS_CHOICES) == {each.value for each in junk.Modelless}
    conn = _conn(config)
    try:
        chosen = new_libraries.choices(conn)
        assert chosen.cleanup == () and chosen.modelless == junk.DEFAULT_MODELLESS
    finally:
        conn.close()


def test_the_steps_are_chosen_in_settings(client):
    page = client.get("/admin/settings").text
    section = page[page.index('id="setting-new-library-cleanup"') :].split("</section>")[0]
    assert section.count('id="cleanup-step-') == 2 * len(ALL) and " checked>" not in section
    assert "Select all" in section and "Deleted files cannot be restored." in section
    assert re.search(r'id="new-library-modelless-value"[^>]* disabled', section)

    some = _choose(client, "new-library-cleanup", "junk", "macos")
    assert some.count(" checked>") == 2 and "Select all" in some
    assert not re.search(r'id="new-library-modelless-value"[^>]* disabled', some)
    every = _choose(client, "new-library-cleanup", "junk", "macos", "all")
    assert every.count(" checked>") == len(ALL) and "Clear all" in every
    assert '<option value="delete" selected>' in _choose(client, "new-library-modelless", "delete")
    assert '<option value="delete" selected>' in _choose(client, "new-library-modelless", "nonsense")
    assert _choose(client, "new-library-cleanup", *ALL, "none").count(" checked>") == 0


def test_the_page_says_before_the_start_what_will_be_cleaned_up(client, untidy):
    assert "off, nothing is changed. The tool lists what could be cleaned up." in _text(_page(client, untidy))
    _choose(client, "new-library-cleanup", "junk", "pairs")
    assert "Clean-up: Junk, Identical packs." in _text(_page(client, untidy))


def test_the_tab_says_what_was_changed_and_what_waits(client, untidy):
    _choose(client, "new-library-cleanup", "junk", "macos")
    _add_all(client, untidy)
    config = client.app.state.config
    library = _library(config, untidy)
    address = f"/admin/libraries?library={library.id}"

    page = client.get(address).text
    text = _text(page)
    changed = text[text.index("What was changed") : text.index("What waits for you")]
    assert "Junk 2 files deleted, 1 folder deleted" in changed.replace("1 folder deleted, 2 files deleted",
                                                                       "2 files deleted, 1 folder deleted")
    assert "Mac leftovers 2 files deleted" in changed and "Show every change" in changed
    waits = text[text.index("What waits for you") :]
    assert "Packs with no model 1 pack Review…" in waits and "Identical packs 1 pair Review…" in waits
    assert f"/admin/libraries/{library.id}/cleanup?step=junk" in page

    listed = _text(client.get(f"/admin/libraries/{library.id}/changes").text)
    assert "Mac leftovers File deleted Toys/Mac/.DS_Store Mac leftover." in listed
    lines = client.get(f"/admin/libraries/{library.id}/changes.txt").text.splitlines()
    assert len(lines) == 1 + len(_changes(config, library.id))
    assert any("\tJunk\tdeleted\tfile\t608\tToys/Junky/Thumbs.db\t\t" in line for line in lines)

    client.post(
        f"/admin/libraries/{library.id}/ready/dismiss",
        data={"csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page)[1]},
    )
    text = _text(client.get(address).text)
    assert "What waits for you" not in text and "Changed while the library was added: Junk (" in text


def test_a_step_the_quarter_rule_stopped_waits_on_the_tab(client, tmp_path):
    files = {f"A/Pack {n}/{part}.stl": _stl(10 * n + i) for n in range(2) for i, part in enumerate("ab")}
    files |= {path.replace("A/Pack", "B/Other"): data for path, data in files.items()}
    root = _write(tmp_path / "Half", files)
    _choose(client, "new-library-cleanup", "pairs")
    _add_all(client, root)

    text = _text(client.get(f"/admin/libraries?library={_library(client.app.state.config, root).id}").text)

    assert _files(root) == files and "What was changed" not in text
    assert "Identical packs would have deleted 50% of the library, so nothing was deleted Review…" in text


def test_the_names_of_the_list_are_every_step(config):
    assert set(cleaning.STEP_TITLES) == {*ALL, library_db.NAMES}


def test_a_database_at_schema_97_gains_the_columns(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        import_id = library_db.start_import(conn, "[]", None, 1, unattended=True, rename_packs=True)
        conn.execute("ALTER TABLE library_imports DROP COLUMN cleanup_steps")
        for column in ("kind", "size_bytes", "settled"):
            conn.execute(f"ALTER TABLE import_changes DROP COLUMN {column}")
        conn.execute(
            "INSERT INTO import_changes (import_id, changed_at, step, action, path, became, reason) "
            "VALUES (?, 'then', 'names', 'renamed', 'A/b_c', 'A/b c', 'Underscores')",
            (import_id,),
        )
        conn.execute("PRAGMA user_version = 97")
        conn.commit()

        library_db.initialize_schema(conn)

        assert conn.execute("SELECT cleanup_steps FROM library_imports").fetchone()[0] == ""
        assert library_db.library_change_tallies(conn, 1) == [library_db.Tally("names", "renamed", "pack", 1, 0)]
    finally:
        conn.close()
