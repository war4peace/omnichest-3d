"""Packs moved to another library (execution/move_packs.py): what lands there,
what stays and why, what a move waits for, and what a stop in the middle of
any step leaves.

The two libraries of a test are folders of one disk, where a move is one
rename. The tests of the copy say that no mount holds both.
"""

from __future__ import annotations

import errno
import os
import threading
import warnings
from dataclasses import replace
from pathlib import Path

import pytest

from omnichest3d import copying, deletions, library_db, library_folders, library_permissions, share_address
from omnichest3d.execution import content_index, library_moves, move_packs, move_room
from omnichest3d.execution.content_index import index_library
from omnichest3d.execution.move_packs import Hold, Progress, run_move
from omnichest3d.execution.move_room import Storage, room
from omnichest3d.execution.reconcile import reconcile_library
from tests.unit.test_library_walks import _config as _two_libraries
from tests.unit.test_library_walks import _conn, _pack, _unmount

ONE, TWO = "stl_lib", "Models"

#: Names that real packs have.
NAMES = {
    "Bärtiger Zwerg/Körper.stl": b"solid k",
    "Ba\u0308rtiger Zwerg/Ko\u0308rper.stl": b"solid decomposed",  # as a Mac writes it
    "A line\rbreak.stl": b"solid cr",
    "龍 🐉.stl": b"solid dragon",
    "it's 100% \"done\".stl": b"solid quotes",
    "deep/er/and deeper/part.stl": b"solid part",
    "empty.stl": b"",
    ".DS_Store": b"mac",
    "._part.stl": b"mac fork",
}


class Tool:
    """Two libraries, the database that knows them, and a move."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.config = replace(_two_libraries(tmp_path, ONE, TWO), free_space_floor_gb=0.0)
        self.one, self.two = tmp_path / ONE, tmp_path / TWO

    def read(self):
        """Both libraries read, and everything in them hashed."""
        result = reconcile_library(self.config)
        index_library(self.config)
        self.conn = _conn(self.config)
        self.ids = {library.label: library.id for library in library_folders.folders(self.conn)}
        return result

    def pack(self, folder: Path):
        return library_db.find_pack_by_stl_out_path(self.conn, str(folder))

    def ask(self, *folders: Path, to: str = TWO, names: tuple[str | None, ...] = (), category=None) -> int:
        chosen = names or (None,) * len(folders)
        packs = [(self.pack(folder)["id"], name) for folder, name in zip(folders, chosen, strict=True)]
        return library_db.ask_pack_move(self.conn, packs, self.ids[to], category=category)

    def move(self, *folders: Path, **how) -> list[tuple[str, str]]:
        """Each pack's state and its note, once the move is over."""
        move_id = self.ask(*folders, **how)
        self.state = run_move(self.conn, self.config, move_id)
        self.move_id = move_id
        return self.outcome(move_id)

    def outcome(self, move_id: int) -> list[tuple[str, str]]:
        return [(pack.state, pack.note) for pack in library_db.packs_of_move(self.conn, move_id)]

    def nothing_left_over(self) -> None:
        """No hidden folder in a library, and no step in hand."""
        hidden = [p for library in (self.one, self.two) for p in library.rglob(library_moves.COPYING_PREFIX + "*")]
        assert hidden == [] and library_db.steps_in_hand(self.conn) == []

    def reads_as_it_is(self) -> None:
        """A reading of both libraries finds every pack in its place, and
        reads no file again."""
        found = reconcile_library(self.config)
        assert (found.adopted, found.missing_on_disk, found.resynced, found.moved) == ([], [], [], [])
        assert index_library(self.config).bytes_read == 0


@pytest.fixture
def tool(tmp_path):
    return Tool(tmp_path)


@pytest.fixture(params=["one disk", "two disks"])
def disks(request, monkeypatch):
    if request.param == "two disks":
        monkeypatch.setattr(share_address, "one_mount", lambda one, other: False)
    return request.param


@pytest.fixture
def two_disks(monkeypatch):
    monkeypatch.setattr(share_address, "one_mount", lambda one, other: False)


def _files(folder: Path) -> dict[bytes, bytes]:
    root = os.fsencode(folder)
    return {
        os.path.relpath(os.path.join(base, name), root): Path(os.fsdecode(os.path.join(base, name))).read_bytes()
        for base, _folders, names in os.walk(root)
        for name in names
        if not os.path.islink(os.path.join(base, name))
    }


# --- what lands there ---


def test_a_pack_moves_with_every_file_and_a_reading_finds_it_as_it_is(tool, disks):
    host = _pack(tool.one, "Fantasy", "Dragon")
    for path, content in NAMES.items():
        (host / path).parent.mkdir(parents=True, exist_ok=True)
        (host / path).write_bytes(content)
        os.utime(host / path, ns=(1, 1_600_000_000_123_456_789))
    (host / "_img_").mkdir()
    (host / "_img_" / "Dragon.jpg").write_bytes(b"the tool's own picture")
    (host / "nothing in it" / "nor here").mkdir(parents=True)
    os.symlink("Dragon.stl", host / "link.stl")
    tool.read()
    before, row = _files(host), tool.pack(host)
    models = [(m["id"], m["relative_path"]) for m in library_db.list_models(tool.conn, row["id"])]
    # A name that is not UTF-8, which no reading keeps a row for.
    with open(os.fsencode(host) + b"/Caf\xe9.stl", "wb") as fh:
        fh.write(b"solid cafe")
    before[b"Caf\xe9.stl"] = b"solid cafe"

    assert tool.move(host) == [(library_db.PACK_MOVED, "")] and tool.state == library_db.MOVE_FINISHED

    landed = tool.two / "Fantasy" / "Dragon"
    assert not host.exists() and _files(landed) == before
    assert os.readlink(landed / "link.stl") == "Dragon.stl" and (landed / "nothing in it" / "nor here").is_dir()
    assert (landed / "deep/er/and deeper/part.stl").stat().st_mtime_ns == 1_600_000_000_123_456_789
    assert landed.parent.stat().st_mode & 0o777 == 0o777
    moved = library_db.get_pack(tool.conn, row["id"])
    assert (moved["stl_out_path"], moved["category"], moved["folder_id"]) == (str(landed), "Fantasy", tool.ids[TWO])
    assert (moved["display_name"], moved["accepted_at"], moved["chosen_name"]) == ("Dragon", row["accepted_at"], None)
    assert [(m["id"], m["relative_path"]) for m in library_db.list_models(tool.conn, row["id"])] == models
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_a_copy_is_the_library_s_in_its_modes(tool, two_disks):
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"a"})
    (host / "parts").mkdir()
    (host / "a.stl").chmod(0o640)
    tool.read()

    tool.move(host)

    landed = tool.two / "Fantasy" / "Dragon"
    assert (landed / "a.stl").stat().st_mode & 0o777 == 0o666 and (landed / "parts").stat().st_mode & 0o777 == 0o777


def test_an_adopted_pack_takes_the_id_of_its_new_place(tool, disks):
    """Kept, the old place's would refuse a pack put there later."""
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    tool.move(host)

    _pack(tool.one, "Fantasy", "Dragon", {"another.stl": b"solid another"})
    assert reconcile_library(tool.config).adopted == ["Dragon"]


def test_a_move_takes_each_pack_to_its_category_or_all_to_one(tool, disks):
    dragon, orc = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Orcs", "Orc")
    tank = _pack(tool.one, "Tanks", "Tank")
    # The other library has the category in another letter case.
    _pack(tool.two, "fantasy", "Elf")
    tool.read()

    tool.move(dragon, orc)
    assert (tool.two / "fantasy" / "Dragon").is_dir() and (tool.two / "Orcs" / "Orc").is_dir()
    tool.move(tank, category="Vehicles")
    assert tool.pack(tool.two / "Vehicles" / "Tank")["category"] == "Vehicles"
    tool.reads_as_it_is()


def test_a_name_chosen_for_the_other_library_is_the_one_chosen_for_the_pack(tool, disks):
    host, _there = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.two, "Fantasy", "Dragon", {"b.stl": b"b"})
    tool.read()

    assert tool.move(host, names=("Dragon (stl_lib)",)) == [(library_db.PACK_MOVED, "")]

    row = tool.pack(tool.two / "Fantasy" / "Dragon (stl_lib)")
    assert (row["display_name"], row["chosen_name"]) == ("Dragon (stl_lib)",) * 2
    tool.reads_as_it_is()


def test_the_dates_of_a_disk_that_keeps_them_less_exactly_cost_no_reading(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon")
    os.utime(host / "Dragon.stl", ns=(1, 1_600_000_001_123_456_789))
    tool.read()
    real = copying.copy_hashed

    def to_whole_seconds(source, copy, **how):
        copied = real(source, copy, **how)
        os.utime(copy, (1, 1_600_000_001))
        return copied

    monkeypatch.setattr(copying, "copy_hashed", to_whole_seconds)
    tool.move(host)

    assert (tool.two / "Fantasy" / "Dragon" / "Dragon.stl").stat().st_mtime_ns == 1_600_000_001_000_000_000
    tool.reads_as_it_is()


def test_a_file_the_index_did_not_know_is_hashed_by_the_copy_alone(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"solid a", "b.stl": b"solid b"})
    tool.read()
    (host / "a.stl").write_bytes(b"solid a, but longer")
    (host / "b.stl").unlink()
    (host / "c.stl").write_bytes(b"solid c")
    monkeypatch.setattr(content_index, "hash_file", lambda *a, **k: pytest.fail("read a second time"))

    pack_id = tool.pack(host)["id"]
    assert tool.move(host) == [(library_db.PACK_MOVED, "")]

    models = {m["relative_path"]: m["size_bytes"] for m in library_db.list_models(tool.conn, pack_id)}
    assert models == {"a.stl": 19, "c.stl": 7}
    assert {f.relative_path for f in library_db.pack_files(tool.conn, pack_id)} == {"a.stl", "c.stl"}
    tool.reads_as_it_is()


# --- what changes meanwhile ---


class While:
    """`what` done once, after the first file was copied."""

    def __init__(self, monkeypatch, what) -> None:
        self.copied: list[str] = []
        real = copying.copy_hashed

        def copy(source, target, **how):
            done = real(source, target, **how)
            self.copied.append(source.name)
            if len(self.copied) == 1:
                what()
            return done

        monkeypatch.setattr(copying, "copy_hashed", copy)


def test_what_changes_in_the_pack_during_the_copy_is_copied_again(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"solid a", "b.stl": b"solid b", "gone.stl": b"solid g"})
    tool.read()

    def change():
        (host / "a.stl").write_bytes(b"solid a, changed")
        (host / "gone.stl").unlink()
        (host / "new").mkdir()
        (host / "new" / "n.stl").write_bytes(b"solid n")

    copying_it = While(monkeypatch, change)
    assert tool.move(host) == [(library_db.PACK_MOVED, "")]

    landed = _files(tool.two / "Fantasy" / "Dragon")
    assert landed == {b"a.stl": b"solid a, changed", b"b.stl": b"solid b", b"new/n.stl": b"solid n"}
    assert copying_it.copied.count("b.stl") == 1
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_a_pack_that_never_rests_stays(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    real, written = copying.copy_hashed, []

    def copy(source, target, **how):
        done = real(source, target, **how)
        written.append(1)
        (host / "log.txt").write_text("x" * len(written))
        return done

    monkeypatch.setattr(copying, "copy_hashed", copy)
    assert tool.move(host) == [(library_db.PACK_STAYS, move_packs.KEEPS_CHANGING)]
    assert host.is_dir() and not (tool.two / "Fantasy").exists()
    tool.nothing_left_over()


def test_a_waiting_pack_is_anyone_s(tool, disks):
    """What was done to it counts at its turn."""
    first, renamed, deleted, sorted_ = (_pack(tool.one, "Fantasy", name) for name in ("A", "B", "C", "D"))
    tool.read()
    move_id = tool.ask(first, renamed, deleted, sorted_)

    renamed_id, sorted_id = tool.pack(renamed)["id"], tool.pack(sorted_)["id"]
    renamed.rename(tool.one / "Fantasy" / "Better name")
    library_db.set_pack_name(tool.conn, renamed_id, "Better name", str(tool.one / "Fantasy" / "Better name"))
    library_db.delete_pack(tool.conn, tool.pack(deleted)["id"])
    (tool.one / "Tanks").mkdir()
    sorted_.rename(tool.one / "Tanks" / "D")
    library_db.set_pack_category(tool.conn, sorted_id, "Tanks", str(tool.one / "Tanks" / "D"))

    assert run_move(tool.conn, tool.config, move_id) == library_db.MOVE_FINISHED

    assert tool.outcome(move_id) == [
        (library_db.PACK_MOVED, ""),
        (library_db.PACK_MOVED, ""),
        (library_db.PACK_STAYS, "The pack was deleted."),
        (library_db.PACK_MOVED, ""),
    ]
    assert (tool.two / "Fantasy" / "Better name").is_dir() and (tool.two / "Tanks" / "D").is_dir()


def test_a_pack_renamed_while_it_is_copied_moves_under_its_new_name(tool, two_disks, monkeypatch):
    """By a renaming of the whole library, which holds the library and no
    pack."""
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    pack_id, new = tool.pack(host)["id"], tool.one / "Fantasy" / "Wyvern"

    def rename():
        host.rename(new)
        library_db.set_pack_name(tool.conn, pack_id, "Wyvern", str(new))

    While(monkeypatch, rename)
    assert tool.move(host) == [(library_db.PACK_MOVED, "")]
    assert library_db.get_pack(tool.conn, pack_id)["stl_out_path"] == str(tool.two / "Fantasy" / "Wyvern")
    tool.nothing_left_over()


# --- what stays, and why ---


def test_a_damaged_file_leaves_the_pack_where_it_is(tool, two_disks):
    host = _pack(tool.one, "Fantasy", "Dragon", {"body.stl": b"solid body", "head.stl": b"solid head"})
    tool.read()
    seen = (host / "body.stl").stat()
    (host / "body.stl").write_bytes(b"solid b0dy")
    os.utime(host / "body.stl", ns=(seen.st_atime_ns, seen.st_mtime_ns))

    [(state, note)] = tool.move(host)

    assert state == library_db.PACK_STAYS and note.startswith("“body.stl” is damaged")
    assert tool.pack(host) is not None and not (tool.two / "Fantasy").exists()
    assert _files(host) == {b"body.stl": b"solid b0dy", b"head.stl": b"solid head"}
    tool.nothing_left_over()


def test_a_pack_stays_for_a_name_taken_no_category_or_being_there_already(tool, disks):
    taken, unsorted = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "_UNSORTED", "Loose")
    # Taken on a Windows computer, which tells no letter case apart.
    _pack(tool.two, "Fantasy", "DRAGON", {"b.stl": b"solid b"})
    there, moves = _pack(tool.two, "Fantasy", "Elf"), _pack(tool.one, "Fantasy", "Orc")
    tool.read()

    assert tool.move(taken, unsorted, there, moves) == [
        (library_db.PACK_STAYS, "“Models” already has a pack “Dragon” in “Fantasy”."),
        (library_db.PACK_STAYS, move_packs.NO_CATEGORY),
        (library_db.PACK_STAYS, "The pack is in “Models” already."),
        (library_db.PACK_MOVED, ""),
    ]
    assert taken.is_dir() and unsorted.is_dir() and there.is_dir()
    tool.reads_as_it_is()


def test_a_pack_without_a_category_moves_to_the_category_chosen(tool, disks):
    """A clean-up of `_UNSORTED`: the pack gains its category on the way."""
    loose = _pack(tool.one, "_UNSORTED", "Loose")
    tool.read()
    pack_id = tool.pack(loose)["id"]

    assert tool.move(loose, category="Star Dust") == [(library_db.PACK_MOVED, "")]

    row = library_db.get_pack(tool.conn, pack_id)
    landed = tool.two / "Star Dust" / "Loose"
    assert (row["stl_out_path"], row["category"], row["folder_id"]) == (str(landed), "Star Dust", tool.ids[TWO])
    assert not loose.exists() and not (tool.two / "_UNSORTED").exists()
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_a_pack_whose_files_the_tool_may_not_delete_is_not_copied(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon", {"parts/a.stl": b"a", "b.stl": b"b"} and {"b.stl": b"b"})
    (host / "parts").mkdir()
    tool.read()
    monkeypatch.setattr(os, "access", lambda path, mode, **k: Path(path).name != "parts")
    monkeypatch.setattr(copying, "copy_hashed", lambda *a, **k: pytest.fail("copied"))

    [(state, note)] = tool.move(host)

    assert state == library_db.PACK_STAYS
    assert note.startswith("The tool cannot delete files in the folder “Dragon/parts” of “stl_lib”: permission denied")
    tool.nothing_left_over()


def _refusing(monkeypatch, name: str, when, error=errno.EACCES):
    """os.`name` refused for each path that `when` picks."""
    real = getattr(os, name)

    def refused(path, *rest, **how):
        if when(Path(os.fsdecode(path)), *rest):
            raise OSError(error, os.strerror(error), os.fsdecode(path))
        return real(path, *rest, **how)

    monkeypatch.setattr(os, name, refused)


def test_a_folder_that_cannot_be_renamed_away_puts_everything_back(tool, disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _refusing(monkeypatch, "rename", lambda path, *_: path == host)

    [(state, note)] = tool.move(host)

    assert state == library_db.PACK_STAYS
    assert note.startswith("The folder of the pack in “stl_lib” cannot be changed: permission denied")
    assert host.is_dir() and not (tool.two / "Fantasy").exists() and tool.pack(host) is not None
    tool.nothing_left_over()


def test_a_row_that_cannot_be_written_puts_everything_back(tool, disks, monkeypatch):
    host, orc = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Fantasy", "Orc")
    tool.read()
    real, failed = library_db.pack_has_moved, []

    def fails_once(*args, **how):
        if not failed:
            failed.append(1)
            raise RuntimeError("the row could not be written")
        return real(*args, **how)

    monkeypatch.setattr(library_db, "pack_has_moved", fails_once)
    outcome = tool.move(host, orc)

    assert outcome == [
        (library_db.PACK_STAYS, "The move of the pack failed: the row could not be written."),
        (library_db.PACK_MOVED, ""),
    ]
    assert _files(host) == {b"Dragon.stl": b"solid Dragon"} and tool.pack(host) is not None
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_a_file_of_the_old_folder_that_cannot_be_deleted_is_named(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"a", "b.stl": b"b"})
    tool.read()
    _refusing(monkeypatch, "unlink", lambda path, *_: path.name == "b.stl" and path.is_relative_to(tool.one))

    [(state, note)] = tool.move(host)

    assert state == library_db.PACK_MOVED and note.startswith("Some files of the old folder could not be deleted")
    [left] = tool.one.glob("Fantasy/" + library_moves.COPYING_PREFIX + "*")
    assert str(left) in note and _files(left) == {b"b.stl": b"b"}
    assert library_db.steps_in_hand(tool.conn) == []
    tool.reads_as_it_is()


def test_a_file_written_into_the_old_folder_after_the_copy_is_never_deleted(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"a", "b.stl": b"b"})
    tool.read()
    real = deletions.remove_copied

    def written(old, copied):
        if old.exists():
            (old / "late.stl").write_bytes(b"saved a moment too late")
            (old / "b.stl").write_bytes(b"b, saved again")
        return real(old, copied)

    monkeypatch.setattr(deletions, "remove_copied", written)
    [(state, note)] = tool.move(host)

    [left] = tool.one.glob("Fantasy/" + library_moves.COPYING_PREFIX + "*")
    assert _files(left) == {b"late.stl": b"saved a moment too late", b"b.stl": b"b, saved again"}
    assert state == library_db.PACK_MOVED and str(left) in note


def test_a_copy_that_cannot_be_deleted_is_kept_in_mind_until_it_can(tool, two_disks, monkeypatch):
    """Whatever became of the pack."""
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"solid a", "b.stl": b"solid b"})
    tool.read()
    seen = (host / "b.stl").stat()
    (host / "b.stl").write_bytes(b"solid B")
    os.utime(host / "b.stl", ns=(seen.st_atime_ns, seen.st_mtime_ns))
    real = deletions.remove_tree
    refused = deletions.Removal(problems=[(".", "permission denied")])
    monkeypatch.setattr(deletions, "remove_tree", lambda path, **how: refused)

    assert tool.move(host)[0][0] == library_db.PACK_STAYS
    [step] = library_db.steps_in_hand(tool.conn)
    assert Path(step.copy_path).is_dir()
    # Asked for again, the pack gets a second copy, and the first is not
    # forgotten.
    assert tool.move(host)[0][0] == library_db.PACK_STAYS
    assert len({one.copy_path for one in library_db.steps_in_hand(tool.conn)}) == 2

    monkeypatch.setattr(deletions, "remove_tree", real)
    move_packs.settle(tool.conn, tool.config)
    assert not (tool.two / "Fantasy").exists() and _files(host) == {b"a.stl": b"solid a", b"b.stl": b"solid B"}
    tool.nothing_left_over()


# --- space ---

GB = 1000**3


def _room(sizes, ahead=(), *, storages, one_disk=lambda one, other: False, floor=0.0, tmp_path=Path("/nowhere")):
    config = replace(_two_libraries_config, free_space_floor_gb=floor)
    libraries = {number: Path(f"/library/{number}") for number in storages}
    by_path = {Path(f"/library/{number}"): one for number, one in storages.items()}
    return room(config, libraries, 2, sizes, ahead, measure=by_path.__getitem__, one_disk=one_disk)


@pytest.fixture(autouse=True)
def _a_config(tmp_path_factory):
    global _two_libraries_config
    _two_libraries_config = _two_libraries(tmp_path_factory.mktemp("config"))


def test_every_pack_of_a_move_must_fit_with_the_reserve_beside():
    storages = {1: Storage(100 * GB, 50 * GB), 2: Storage(40 * GB, 20 * GB)}
    sizes = [(1, 8 * GB), (1, 9 * GB)]
    assert _room(sizes, storages=storages).missing == 0
    short = _room(sizes, storages=storages, floor=5.0)
    assert short.needed == 17 * GB and short.missing == 17 * GB + 5 * 1024**3 - 20 * GB


def test_on_one_disk_nothing_is_needed_and_on_one_storage_only_the_largest_pack():
    full = {1: Storage(100 * GB, 10 * GB), 2: Storage(100 * GB, 10 * GB)}
    sizes = [(1, 8 * GB), (1, 9 * GB), (1, 7 * GB)]
    assert _room(sizes, storages=full, one_disk=lambda one, other: True, floor=50.0).missing == 0
    assert _room(sizes, storages=full).needed == 9 * GB
    # Written to between the two questions, and two disks with numbers of
    # their own.
    apart = {1: Storage(100 * GB, 10 * GB, 7), 2: Storage(100 * GB, 10 * GB, 8)}
    assert _room(sizes, storages=full | {1: Storage(100 * GB, 10 * GB - 1024)}).needed == 9 * GB
    assert _room(sizes, storages=apart).needed == 24 * GB


def test_the_moves_ahead_take_space_and_free_it():
    storages = {1: Storage(100 * GB, 50 * GB), 2: Storage(80 * GB, 20 * GB), 3: Storage(60 * GB, 30 * GB)}
    sizes = [(1, 15 * GB)]
    assert _room(sizes, storages=storages).missing == 0
    assert _room(sizes, [(2, [(3, 10 * GB)])], storages=storages).missing == 5 * GB
    assert _room(sizes, [(2, [(3, 10 * GB)]), (3, [(2, 6 * GB)])], storages=storages).missing == 0


def test_a_library_that_is_not_there_is_no_other_library_s_storage(tmp_path):
    def measure(path):
        if path.name == "1":
            raise OSError(errno.ENOENT, "no such file")
        return Storage(100 * GB, 10 * GB)

    libraries = {1: Path("/library/1"), 2: Path("/library/2")}
    needs = room(
        _two_libraries_config, libraries, 2, [(1, 4 * GB), (1, 4 * GB)], measure=measure, one_disk=lambda a, b: False
    )
    assert needs.needed == 8 * GB


def test_a_move_pauses_when_the_packs_left_do_not_fit_and_goes_on_when_they_do(tool, two_disks, monkeypatch):
    packs = [_pack(tool.one, "Fantasy", name, {"a.stl": b"x" * 1000}) for name in ("A", "B", "C")]
    tool.read()
    size = library_db.PREVIEW_BYTES + 1000
    free = {"now": 3 * size}
    monkeypatch.setattr(
        move_room, "measured", lambda path: Storage(1, 10**9) if path == tool.one else Storage(2, free["now"])
    )
    monkeypatch.setattr(room, "__kwdefaults__", {**room.__kwdefaults__, "measure": move_room.measured})
    move_id = tool.ask(*packs)

    def fills_up():
        free["now"] = size + 500

    assert run_move(tool.conn, tool.config, move_id, changed=fills_up) == library_db.MOVE_PAUSED
    move = library_db.pack_move(tool.conn, move_id)
    assert move.paused_for == (
        "Not enough free space in “Models” for the packs that are left: 64.5 KB more is needed."
    ) or "KB more is needed." in move.paused_for
    assert [state for state, _ in tool.outcome(move_id)] == ["moved", "waiting", "waiting"]

    free["now"] = 2 * size
    # Paused, nothing starts it but Resume.
    assert run_move(tool.conn, tool.config, move_id) == library_db.MOVE_PAUSED
    assert library_db.resume_pack_move(tool.conn, move_id)
    assert run_move(tool.conn, tool.config, move_id) == library_db.MOVE_FINISHED
    tool.reads_as_it_is()


def test_a_disk_that_fills_up_in_the_middle_of_a_copy_pauses_the_move(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"a", "b.stl": b"b"})
    tool.read()

    def full():
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(tool.two))

    While(monkeypatch, full)
    assert tool.move(host) == [(library_db.PACK_WAITS, "")]

    assert tool.state == library_db.MOVE_PAUSED
    assert library_db.pack_move(tool.conn, tool.move_id).paused_for == "“Models” has no space left for “Dragon”."
    assert host.is_dir() and not (tool.two / "Fantasy").exists()
    tool.nothing_left_over()


# --- a Stop, a share that goes, two volumes of one disk ---


def test_a_stop_in_the_middle_of_a_file_leaves_nothing_there(tool, two_disks, monkeypatch):
    monkeypatch.setattr(copying, "_CHUNK_BYTES", 4)
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"x" * 100})
    tool.read()
    stop, progress = threading.Event(), Progress(1)
    move_id = tool.ask(host)

    class StopsAtTheThirdChunk(Progress):
        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            if name == "copied_bytes" and value == 12:
                stop.set()

    progress = StopsAtTheThirdChunk(move_id)
    assert run_move(tool.conn, tool.config, move_id, stop=stop, progress=progress) == library_db.MOVE_RUNNING

    assert progress.copied_bytes == 12 and tool.outcome(move_id) == [(library_db.PACK_WAITS, "")]
    assert host.is_dir() and not (tool.two / "Fantasy").exists()
    tool.nothing_left_over()
    assert run_move(tool.conn, tool.config, move_id) == library_db.MOVE_FINISHED


@pytest.mark.parametrize("which", [ONE, TWO])
def test_a_library_that_goes_during_the_copy_is_waited_for(tool, two_disks, monkeypatch, which):
    monkeypatch.setattr(move_packs, "ASK_AGAIN_EVERY", 0.02)
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"solid a", "b.stl": b"solid b"})
    _pack(tool.one, "Fantasy", "Orc")
    _pack(tool.two, "Fantasy", "Elf")
    tool.read()
    library = tool.tmp_path / which
    waited: list[str] = []

    class Comes(Progress):
        """Told that the library is not there, it is mounted again."""

        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            if name == "waits_for" and value is not None and not waited:
                waited.append(value)
                library.rmdir()
                library.with_name(library.name + "-elsewhere").rename(library)

    While(monkeypatch, lambda: _unmount(library))
    move_id = tool.ask(host)
    assert run_move(tool.conn, tool.config, move_id, progress=Comes(move_id)) == library_db.MOVE_FINISHED

    assert waited == [f"“{which}” to be available"] and tool.outcome(move_id) == [(library_db.PACK_MOVED, "")]
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_an_old_folder_out_of_reach_is_deleted_once_its_library_is_back(tool, two_disks, monkeypatch):
    host, orc = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Fantasy", "Orc")
    _pack(tool.two, "Fantasy", "Elf")
    tool.read()
    real = deletions.remove_copied

    def goes(old, copied):
        if not (tool.one.with_name(ONE + "-elsewhere")).exists():
            _unmount(tool.one)
        return real(old, copied)

    monkeypatch.setattr(deletions, "remove_copied", goes)
    move_id = tool.ask(host)
    run_move(tool.conn, tool.config, move_id)
    [step] = library_db.steps_in_hand(tool.conn)
    assert step.step == library_db.STEP_DELETE and tool.outcome(move_id)[0][0] == library_db.PACK_MOVED

    monkeypatch.setattr(deletions, "remove_copied", real)
    assert move_packs.settle(tool.conn, tool.config) == []
    tool.one.rmdir()
    tool.one.with_name(ONE + "-elsewhere").rename(tool.one)
    assert len(move_packs.settle(tool.conn, tool.config)) == 1
    assert orc.is_dir() and [p.name for p in (tool.one / "Fantasy").iterdir()] == ["Orc"]
    tool.nothing_left_over()


def test_a_library_that_cannot_take_packs_pauses_the_move_and_says_why(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    real = library_folders.look

    def read_only(path, held):
        found = real(path, held)
        return replace(found, read_only=True) if path == tool.two else found

    monkeypatch.setattr(library_folders, "look", read_only)
    assert tool.move(host) == [(library_db.PACK_WAITS, "")] and tool.state == library_db.MOVE_PAUSED
    why = library_db.pack_move(tool.conn, tool.move_id).paused_for
    assert why.startswith("“Models” is read-only") and why.endswith("so no pack can be moved to it.")


def test_one_mount_that_refuses_the_rename_is_copied_across(tool, monkeypatch):
    """Two volumes of one disk, which Linux shows as one."""
    monkeypatch.setattr(share_address, "one_mount", lambda one, other: True)
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _refusing(monkeypatch, "rename", lambda path, to: Path(to).parts[: len(tool.two.parts)] == tool.two.parts
              and path == host, errno.EXDEV)

    assert tool.move(host) == [(library_db.PACK_MOVED, "")]
    assert (tool.two / "Fantasy" / "Dragon" / "Dragon.stl").read_bytes() == b"solid Dragon"
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_the_libraries_are_held_for_the_exchange_alone_and_the_pack_all_along(tool, two_disks, monkeypatch):
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    held: list[str] = []
    real_copy, real_rename = copying.copy_hashed, os.rename

    class Told(Hold):
        def __init__(self):
            self.now: set[str] = set()

        def _hold(self, what, value):
            from contextlib import contextmanager

            @contextmanager
            def holding():
                self.now.add(what)
                yield value
                self.now.discard(what)

            return holding()

        def pack(self, pack_id):
            return self._hold(f"pack {pack_id}", None)

        def libraries(self, folder_ids, stop):
            return self._hold(f"libraries {sorted(folder_ids)}", True)

    told = Told()
    pack = f"pack {tool.pack(host)['id']}"
    both = f"libraries {sorted(tool.ids.values())}"

    def copy(*args, **how):
        held.append("copy " + str(sorted(told.now)))
        return real_copy(*args, **how)

    def rename(*args):
        held.append("rename " + str(sorted(told.now)))
        return real_rename(*args)

    monkeypatch.setattr(copying, "copy_hashed", copy)
    monkeypatch.setattr(os, "rename", rename)
    run_move(tool.conn, tool.config, tool.ask(host), hold=told)

    assert set(held) == {f"copy {[pack]}", f"rename {sorted([pack, both])}"} and told.now == set()


# --- the server killed in any step ---

#: Everything that changes a disk or the journal: the child is killed before
#: one of them, a later one each time.
_ACTS = (
    (os, "rename"),
    (os, "mkdir"),
    (os, "unlink"),
    (os, "rmdir"),
    (os, "fsync"),
    (copying, "copy_hashed"),
    (library_permissions, "apply_tree"),
    (library_db, "begin_step"),
    (library_db, "pack_has_moved"),
    (library_db, "restamp_pack_files"),
    (library_db, "settle_move_pack"),
    (library_db, "end_pack_move"),
)
KILLED, FINISHED = 9, 0


def _killed_before(act: int, tool: Tool, move_id: int, one_disk: bool) -> int:
    """The move run in a process of its own, ended without a word before
    its `act`th act."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        child = os.fork()
    if child:
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    try:
        count = 0
        lock = threading.Lock()

        def counted(real):
            def call(*args, **how):
                nonlocal count
                with lock:
                    count += 1
                    if count == act:
                        os._exit(KILLED)
                return real(*args, **how)

            return call

        for module, name in _ACTS:
            setattr(module, name, counted(getattr(module, name)))
        share_address.one_mount = lambda one, other: one_disk
        conn = library_db.connect(tool.config.database_path)
        run_move(conn, tool.config, move_id)
        os._exit(FINISHED)
    except BaseException:  # noqa: BLE001 - never back into pytest
        os._exit(1)


@pytest.mark.parametrize("one_disk", [True, False], ids=["one disk", "two disks"])
@pytest.mark.parametrize("part", range(6))
def test_a_server_killed_in_any_step_loses_nothing_and_goes_on(tmp_path, monkeypatch, one_disk, part):
    """Every sixth act from `part` on, until a move is not cut off."""
    files = {"a.stl": b"solid a", "in/b.stl": b"solid b"}
    monkeypatch.setattr(share_address, "one_mount", lambda one, other: one_disk)
    for act in range(part + 1, 200, 6):
        (tmp_path / str(act)).mkdir()
        tool = Tool(tmp_path / str(act))
        host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": files["a.stl"]})
        (host / "in").mkdir()
        (host / "in" / "b.stl").write_bytes(files["in/b.stl"])
        tool.read()
        pack_id, move_id = tool.pack(host)["id"], tool.ask(host)
        landed = tool.two / "Fantasy" / "Dragon"
        want = {os.fsencode(path): content for path, content in files.items()}

        ended = _killed_before(act, tool, move_id, one_disk)
        assert ended in (KILLED, FINISHED)
        # A whole pack is somewhere at any moment, whatever its name.
        places = [host, landed, *tool.one.glob("Fantasy/.omni*"), *tool.two.glob("Fantasy/.omni*")]
        assert any(place.is_dir() and _files(place) == want for place in places)

        move_packs.settle(tool.conn, tool.config)
        # The row and the folder are together after a start, and nothing
        # is hidden.
        row = Path(library_db.get_pack(tool.conn, pack_id)["stl_out_path"])
        assert row in (host, landed) and _files(row) == want and host.is_dir() != landed.is_dir()
        tool.nothing_left_over()

        assert run_move(tool.conn, tool.config, move_id) == library_db.MOVE_FINISHED
        assert tool.outcome(move_id) == [(library_db.PACK_MOVED, "")]
        assert _files(landed) == want and not host.exists()
        tool.nothing_left_over()
        tool.reads_as_it_is()
        tool.conn.close()
        if ended == FINISHED:
            assert act > (4 if one_disk else 20)
            return
    pytest.fail("the move never ended by itself")


def test_a_pack_that_got_the_name_since_is_never_taken_for_the_copy(tool, two_disks):
    """The journal of an older backup of the database, read beside a library
    that went on."""
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    move_id = tool.ask(host)
    [pack] = library_db.packs_of_move(tool.conn, move_id)
    other = _pack(tool.two, "Fantasy", "Dragon", {"other.stl": b"solid other"})
    library_db.begin_step(
        tool.conn, pack.id, library_db.STEP_EXCHANGE,
        from_path=str(host), copy_path=str(other.with_name(library_moves.COPYING_PREFIX + "a")), to_path=str(other),
        old_path=str(host.with_name(library_moves.COPYING_PREFIX + "a")), copied=move_packs.listing(host).stamps,
    )

    move_packs.settle(tool.conn, tool.config)

    assert _files(other) == {b"other.stl": b"solid other"} and _files(host) == {b"Dragon.stl": b"solid Dragon"}
    assert library_db.steps_in_hand(tool.conn) == [] and tool.outcome(move_id) == [(library_db.PACK_WAITS, "")]


def test_a_copy_that_lost_a_file_never_costs_the_pack(tool, two_disks):
    """A power cut that took what the disk had promised to keep."""
    host = _pack(tool.one, "Fantasy", "Dragon", {"a.stl": b"solid a", "b.stl": b"solid b"})
    tool.read()
    move_id = tool.ask(host)
    [pack] = library_db.packs_of_move(tool.conn, move_id)
    landed, token = tool.two / "Fantasy" / "Dragon", library_moves.COPYING_PREFIX + "a"
    copied = move_packs.listing(host).stamps
    old = host.rename(host.with_name(token))
    landed.mkdir(parents=True)
    (landed / "a.stl").write_bytes(b"solid a")
    library_db.begin_step(
        tool.conn, pack.id, library_db.STEP_EXCHANGE, from_path=str(host),
        copy_path=str(landed.with_name(token)), to_path=str(landed), old_path=str(old), copied=copied,
    )

    move_packs.settle(tool.conn, tool.config)

    assert _files(host) == {b"a.stl": b"solid a", b"b.stl": b"solid b"} and not landed.exists()
    tool.nothing_left_over()


# --- the rows ---


def test_the_last_moves_keep_their_pages_and_older_ones_go(tool, monkeypatch):
    from omnichest3d.library_db import pack_moves

    monkeypatch.setattr(pack_moves, "KEPT_MOVES", 2)
    host = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    waiting = tool.ask(host)
    ended = [tool.ask(host) for _ in range(4)]
    for move_id in ended:
        assert library_db.end_pack_move(tool.conn, move_id, library_db.MOVE_STOPPED)

    kept = [row[0] for row in tool.conn.execute("SELECT id FROM pack_moves ORDER BY id")]
    assert kept == [waiting, *ended[-2:]]
    assert [move.id for move in library_db.pack_moves_in_line(tool.conn)] == [waiting]
    assert not library_db.end_pack_move(tool.conn, ended[-1], library_db.MOVE_FINISHED)
    assert not library_db.pause_pack_move(tool.conn, ended[-1])
    with pytest.raises(ValueError):
        library_db.end_pack_move(tool.conn, waiting, library_db.MOVE_PAUSED)


def test_a_database_of_the_version_before_gains_the_two_tables(tool):
    tool.read()
    tool.conn.executescript("DROP TABLE pack_move_packs; DROP TABLE pack_moves; PRAGMA user_version = 103;")
    library_db.initialize_schema(tool.conn)
    assert tool.conn.execute("SELECT COUNT(*) FROM pack_moves").fetchone()[0] == 0
    assert tool.conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 104
