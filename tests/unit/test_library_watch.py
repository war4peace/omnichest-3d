"""The watching of a library's folders (execution/library_watch.py), on
real folders and Linux's own notices."""

import errno
import os
import random
import shutil
import threading
import time
from pathlib import Path

import pytest

from omnichest3d import inotify
from omnichest3d.execution import library_watch
from omnichest3d.execution.library_watch import Watcher
from omnichest3d.execution.reconcile import walk_pack_dirs


class Clock:
    """The computer's clock, put forward when the test says so."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self):
        return time.monotonic() + self.ahead


@pytest.fixture
def library(tmp_path) -> Path:
    for pack in ("Animals/Cat", "Animals/Dog", "Cars/Mini"):
        (tmp_path / "lib" / pack / "parts" / "small").mkdir(parents=True)
        (tmp_path / "lib" / pack / "body.stl").write_bytes(b"body")
    return tmp_path / "lib"


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def watcher(clock):
    watcher = Watcher(clock=clock)
    watcher.start()
    yield watcher
    watcher.stop()


def look(watcher, path, library_id=1, *, whole=True, between=lambda: None):
    """What a look does with the watches: the folders that hold packs,
    then each pack."""
    placing = watcher.placing(library_id, path)
    packs, _ = walk_pack_dirs(path, before_listing=placing.listing)
    seen = [(pack, placing.see(pack, path.resolve())) for pack in packs]
    between()
    for pack, what in seen:
        placing.seen(pack, what)
    placing.finished(whole)
    return placing


class Said:
    def __init__(self, taken, path):
        def inside(full):
            return str(Path(full).relative_to(path))

        self.changes = sorted(inside(change.path) for change in taken.changes)
        self.moves = sorted((inside(move.old), inside(move.new)) for move in taken.moves)
        self.gone = sorted(inside(one) for one in taken.gone)
        self.taken = taken

    def __eq__(self, other):
        return (self.changes, self.moves, self.gone) == other

    def __repr__(self):
        return repr((self.changes, self.moves, self.gone))


NOTHING = ([], [], [])


@pytest.fixture
def said(watcher, library, clock):
    """What is to be read once everything is quiet."""

    def ask(after=61.0, library_id=1, path=library):
        assert watcher.caught_up()
        clock.ahead += after
        return Said(watcher.take(library_id), path)

    return ask


# --- what is watched ---


def test_every_folder_is_watched_and_nothing_has_changed(watcher, library, said):
    look(watcher, library)

    assert watcher.is_whole(1)
    assert watcher.folders(1) == sum(1 for _ in os.walk(library))
    assert watcher.pack_folders(1) == {str(library / p) for p in ("Animals/Cat", "Animals/Dog", "Cars/Mini")}
    assert said() == NOTHING


def test_a_library_is_watched_only_once_a_look_has_seen_all_of_it(watcher, library, said):
    look(watcher, library, whole=False)

    assert not watcher.is_whole(1)
    assert watcher.folders(1) == 0
    (library / "Animals/Cat/new.stl").write_bytes(b"new")
    assert said() == NOTHING


def test_nothing_is_told_before_the_look_is_over(watcher, library, said):
    """What changed while it read waits for its end: the rest of the
    library is not known yet."""

    placing = watcher.placing(1, library)
    packs, _ = walk_pack_dirs(library, before_listing=placing.listing)
    for pack in packs:
        placing.seen(pack, placing.see(pack, library.resolve()))
    (library / "Animals/Cat/new.stl").write_bytes(b"new")
    assert said() == NOTHING

    placing.finished(True)

    assert said(after=0.0) == (["Animals/Cat"], [], [])


def test_a_look_cut_short_leaves_a_watched_library_watched(watcher, library, said):
    look(watcher, library)
    look(watcher, library, whole=False)

    assert watcher.is_whole(1)
    (library / "Animals/Cat/new.stl").write_bytes(b"new")
    assert said() == (["Animals/Cat"], [], [])


def test_a_library_left_tells_nothing_and_gives_its_watches_back(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/new.stl").write_bytes(b"new")
    assert watcher.caught_up()
    watcher.leave(1)

    (library / "Animals/Dog/new.stl").write_bytes(b"new")
    assert said() == NOTHING
    assert not watcher._folders and not watcher._changed


def test_the_tools_own_pictures_are_neither_watched_nor_a_change(watcher, library, said):
    (library / "Animals/Cat/_img_").mkdir()
    look(watcher, library)

    (library / "Animals/Cat/_img_/body.jpg").write_bytes(b"jpg")
    (library / "Animals/Dog/_img_").mkdir()
    (library / "Animals/Dog/_img_/body.jpg").write_bytes(b"jpg")
    (library / "Cars/Mini/parts/_img_").mkdir()

    assert said() == NOTHING


@pytest.mark.parametrize("name", [".DS_Store", "._body.stl", ".nfs0123456789abcdef", ".fuse_hidden0000000100000001"])
def test_what_a_mac_or_an_open_file_leaves_is_no_change(watcher, library, said, name):
    look(watcher, library)

    (library / "Animals/Cat" / name).write_bytes(b"x")

    assert said() == NOTHING


def test_folders_that_are_no_pack_are_not_watched(watcher, library, said):
    look(watcher, library)

    for name in (".Trash-1000", "Animals/.hidden", "Animals/_orphaned_2026-12-20", "__MACOSX"):
        (library / name).mkdir()
        (library / name / "x.stl").write_bytes(b"x")
    (library / "loose.stl").write_bytes(b"x")
    (library / "Animals/loose.stl").write_bytes(b"x")

    assert said() == NOTHING


# --- a pack that changes ---


@pytest.mark.parametrize(
    "change",
    [
        lambda pack: (pack / "new.stl").write_bytes(b"new"),
        lambda pack: (pack / "parts/small/deep.stl").write_bytes(b"new"),
        lambda pack: (pack / "body.stl").write_bytes(b"longer than it was"),
        lambda pack: (pack / "body.stl").unlink(),
        lambda pack: (pack / "body.stl").rename(pack / "parts/body.stl"),
        lambda pack: (pack / "parts").rename(pack / "pieces"),
        lambda pack: shutil.rmtree(pack / "parts"),
        lambda pack: (pack / "more").mkdir(),
    ],
    ids=[
        "added", "added deep", "written", "deleted", "moved inside",
        "folder renamed", "folder deleted", "folder made",
    ],
)
def test_a_change_in_a_pack_is_told_once_it_is_quiet(watcher, library, said, change):
    look(watcher, library)
    change(library / "Animals/Cat")

    assert said(after=59) == NOTHING
    assert said(after=2) == (["Animals/Cat"], [], [])
    assert said() == NOTHING


def test_a_pack_still_changing_waits(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/a.stl").write_bytes(b"a")
    assert said(after=40) == NOTHING
    (library / "Animals/Cat/b.stl").write_bytes(b"b")
    assert said(after=40) == NOTHING
    assert said(after=21) == (["Animals/Cat"], [], [])


def test_a_folder_made_later_is_watched_with_all_it_holds(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/a/b/c").mkdir(parents=True)
    assert said() == (["Animals/Cat"], [], [])

    (library / "Animals/Cat/a/b/c/deep.stl").write_bytes(b"deep")
    assert said() == (["Animals/Cat"], [], [])


def test_a_folder_renamed_goes_on_being_watched_under_its_new_name(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/parts").rename(library / "Animals/Cat/pieces")
    assert said() == (["Animals/Cat"], [], [])

    (library / "Animals/Cat/pieces/small/new.stl").write_bytes(b"new")
    assert said() == (["Animals/Cat"], [], [])


@pytest.mark.parametrize("name", [b"a\rb", b"caf\xe9"], ids=["carriage return", "not UTF-8"])
def test_names_are_bytes(watcher, library, said, name):
    look(watcher, library)
    path = os.fsencode(library / "Animals/Cat") + b"/" + name + b".stl"
    with open(path, "wb") as file:
        file.write(b"x")

    assert said() == (["Animals/Cat"], [], [])


def test_a_pack_folder_with_a_carriage_return_in_its_name(watcher, library, said):
    (library / "Animals/Odd\rname").mkdir()
    look(watcher, library)
    (library / "Animals/Odd\rname/a.stl").write_bytes(b"a")

    assert said() == (["Animals/Odd\rname"], [], [])


# --- a pack that comes, goes or moves ---


def test_a_new_folder_in_a_category(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Bird/wings").mkdir(parents=True)
    (library / "Animals/Bird/wings/left.stl").write_bytes(b"left")

    assert said() == (["Animals/Bird"], [], [])
    (library / "Animals/Bird/wings/right.stl").write_bytes(b"right")
    assert said() == (["Animals/Bird"], [], [])


def test_a_new_category_with_packs_in_it(watcher, library, tmp_path, said):
    look(watcher, library)
    (tmp_path / "Ships/Boat").mkdir(parents=True)
    (tmp_path / "Ships/Raft").mkdir()
    (tmp_path / "Ships").rename(library / "Ships")

    assert said() == (["Ships/Boat", "Ships/Raft"], [], [])


def test_a_category_renamed_while_it_is_being_listed(watcher, library, said, monkeypatch):
    """What it holds is not there any more under the name it was found by."""
    look(watcher, library)
    really = inotify.Inotify.add

    def add(self, folder, *, itself=False):
        if folder.endswith("Ships/Boat"):
            (library / "Ships").rename(library / "Vessels")
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    (library / "Ships/Boat").mkdir(parents=True)

    assert said() == (["Vessels/Boat"], [], [])


def test_a_folder_made_under_a_hidden_name_first_as_samba_does(watcher, library, said):
    look(watcher, library)
    (library / "Animals/.::TMPNAME:D:1:Bird").mkdir()
    (library / "Animals/.::TMPNAME:D:1:Bird").rename(library / "Animals/Bird")
    (library / "Animals/Bird/a.stl").write_bytes(b"a")

    assert said() == (["Animals/Bird"], [], [])


def test_a_pack_renamed_is_followed_at_once_and_is_no_change(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Animals/Lion")

    assert said(after=1) == NOTHING
    assert said(after=1.5) == ([], [("Animals/Cat", "Animals/Lion")], [])
    assert said() == NOTHING
    (library / "Animals/Lion/parts/small/a.stl").write_bytes(b"a")
    assert said() == (["Animals/Lion"], [], [])


def test_a_pack_moved_to_another_category(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Cars/Cat")

    assert said() == ([], [("Animals/Cat", "Cars/Cat")], [])


def test_a_category_renamed_carries_every_pack(watcher, library, said):
    look(watcher, library)
    (library / "Animals").rename(library / "Beasts")

    assert said() == ([], [("Animals/Cat", "Beasts/Cat"), ("Animals/Dog", "Beasts/Dog")], [])
    (library / "Beasts/Dog/parts/a.stl").write_bytes(b"a")
    assert said() == (["Beasts/Dog"], [], [])


def test_a_pack_moved_twice_is_one_move_from_where_the_tool_knows_it(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Animals/x")
    (library / "Animals/x").rename(library / "Cars/Lion")

    assert said() == ([], [("Animals/Cat", "Cars/Lion")], [])


def test_a_pack_moved_and_moved_back_is_nothing(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Animals/x")
    (library / "Animals/x").rename(library / "Animals/Cat")

    assert said() == NOTHING


def test_two_packs_that_change_names(watcher, library, said):
    look(watcher, library)
    animals = library / "Animals"
    (animals / "Cat").rename(animals / "x")
    (animals / "Dog").rename(animals / "Cat")
    (animals / "x").rename(animals / "Dog")

    assert said() == ([], [("Animals/Cat", "Animals/Dog"), ("Animals/Dog", "Animals/Cat")], [])


def test_a_pack_deleted_is_gone(watcher, library, said):
    look(watcher, library)
    shutil.rmtree(library / "Animals/Cat")

    assert said(after=59) == NOTHING
    assert said(after=2) == ([], [], ["Animals/Cat"])


def test_a_pack_moved_out_of_the_libraries_is_gone_and_watched_no_more(watcher, library, tmp_path, said):
    look(watcher, library)
    watched = len(watcher._folders)
    (library / "Animals/Cat").rename(tmp_path / "Cat")

    assert said() == ([], [], ["Animals/Cat"])
    assert len(watcher._folders) == watched - 3
    (tmp_path / "Cat/a.stl").write_bytes(b"a")
    assert said() == NOTHING


def test_a_pack_renamed_to_a_hidden_name_is_gone(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Animals/.Cat")

    assert said() == ([], [], ["Animals/Cat"])


def test_a_pack_renamed_and_then_deleted_is_gone_from_where_the_tool_knows_it(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Animals/Lion")
    shutil.rmtree(library / "Animals/Lion")

    # And where it was last, which a reading may have given a row; the
    # reading marks only a place that has one.
    assert said() == ([], [], ["Animals/Cat", "Animals/Lion"])


def test_a_category_deleted_takes_its_packs(watcher, library, said):
    look(watcher, library)
    shutil.rmtree(library / "Animals")

    assert said() == ([], [], ["Animals/Cat", "Animals/Dog"])


def test_a_pack_moved_to_another_library(watcher, library, tmp_path, said):
    other = tmp_path / "other"
    (other / "Cars/Van").mkdir(parents=True)
    look(watcher, library)
    look(watcher, other, 2)
    (library / "Cars/Mini").rename(other / "Cars/Mini")

    assert said() == NOTHING
    move = said(library_id=2, path=tmp_path)
    assert move == ([], [("lib/Cars/Mini", "other/Cars/Mini")], [])


# --- a folder that changes what it is ---


def test_a_folder_moved_to_another_pack_has_both_read_together(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/parts").rename(library / "Cars/Mini/spare")
    assert said(after=40) == NOTHING
    (library / "Cars/Mini/more.stl").write_bytes(b"more")

    # One alone is quiet, and waits for the other.
    assert said(after=40) == NOTHING
    assert said(after=21) == (["Animals/Cat", "Cars/Mini"], [], [])
    # And no longer, once read.
    (library / "Animals/Cat/a.stl").write_bytes(b"a")
    assert said(after=40) == NOTHING
    (library / "Cars/Mini/b.stl").write_bytes(b"b")
    assert said(after=40) == (["Animals/Cat"], [], [])


def test_a_pack_moved_over_a_folder_read_since_and_on_again_is_gone_from_both(
    watcher, library, tmp_path, said
):
    """The place it came to may have been read as the pack it was, before
    its move was followed: both places may have a row."""
    other = tmp_path / "other"
    (other / "Birds" / "Emu").mkdir(parents=True)
    look(watcher, library)
    look(watcher, other, library_id=2)
    (library / "Animals" / "Owl").mkdir()
    assert said() == (["Animals/Owl"], [], [])
    (other / "Birds" / "Emu").rename(library / "Animals" / "Owl")
    assert watcher.caught_up()

    (library / "Animals" / "Owl").rename(library / "Animals" / "Cat" / "parts" / "owl")

    assert said() == (["Animals/Cat"], [], ["Animals/Owl"])
    assert said(library_id=2, path=other).gone == ["Birds/Emu"]


def test_a_folder_moved_out_of_a_pack_is_a_pack(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/parts").rename(library / "Animals/Paws")

    assert said() == (["Animals/Cat", "Animals/Paws"], [], [])


def test_a_pack_moved_into_another_pack(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Cars/Mini/Cat")

    assert said() == (["Cars/Mini"], [], ["Animals/Cat"])


def test_a_category_moved_into_another_is_a_pack(watcher, library, said):
    look(watcher, library)
    (library / "Animals").rename(library / "Cars/Animals")

    assert said() == (["Cars/Animals"], [], ["Animals/Cat", "Animals/Dog"])


def test_a_pack_made_a_category(watcher, library, said):
    (library / "Animals/Cat/.git").mkdir()
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Cats")

    assert said() == (["Cats/parts"], [], ["Animals/Cat"])
    assert watcher.pack_folders(1) == {str(library / p) for p in ("Animals/Dog", "Cars/Mini", "Cats/parts")}


# --- while a look reads the library ---


def test_what_changes_in_a_pack_after_it_was_read_is_told(watcher, library, clock, said):
    def meanwhile():
        (library / "Animals/Cat/late.stl").write_bytes(b"late")
        (library / "Animals/Cat/parts/small/deep.stl").write_bytes(b"late")
        # Of watches nobody has told of yet.
        assert watcher.caught_up()

    look(watcher, library, between=meanwhile)

    assert said() == (["Animals/Cat"], [], [])


@pytest.mark.parametrize("first", [True, False])
def test_what_changed_in_a_pack_before_it_was_read_is_not(watcher, library, clock, said, first):
    """Told of by its watch before the reading began, in a first look and
    in one of a library watched already."""
    if not first:
        look(watcher, library)

    def before():
        clock.ahead = -1000.0
        (library / "Animals/Cat/early.stl").write_bytes(b"early")
        (library / "Animals/Cat/parts/small/early.stl").write_bytes(b"early")
        assert watcher.caught_up()
        clock.ahead = 0.0

    look(watcher, library, between=before)

    assert said() == NOTHING
    (library / "Animals/Cat/late.stl").write_bytes(b"late")
    assert said() == (["Animals/Cat"], [], [])


def test_a_change_the_next_look_has_read_is_not_told_again(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/new.stl").write_bytes(b"new")
    assert watcher.caught_up()

    look(watcher, library)

    assert said() == NOTHING


def test_a_pack_made_moved_and_deleted_while_the_look_reads(watcher, library, clock, said):
    def meanwhile():
        (library / "Animals/Bird").mkdir()
        (library / "Animals/Cat").rename(library / "Animals/Lion")
        shutil.rmtree(library / "Animals/Dog")
        assert watcher.caught_up()

    look(watcher, library, between=meanwhile)
    assert watcher.pack_folders(1) == {str(library / p) for p in ("Animals/Bird", "Animals/Lion", "Cars/Mini")}

    told = said()
    assert {"Animals/Bird", "Animals/Lion"} <= set(told.changes)
    (library / "Animals/Lion/parts/small/a.stl").write_bytes(b"a")
    assert said() == (["Animals/Lion"], [], [])


def test_a_category_that_leaves_while_the_look_reads_and_arrives_after(watcher, library, said):
    """Into a pack, whose own watches are told of last; and out of it again,
    a category once more."""
    look(watcher, library, between=lambda: (library / "Cars").rename(library / "Animals/Cat/Cars"))
    assert watcher.caught_up()
    (library / "Animals/Cat/Cars").rename(library / "Ships")

    assert said() == (["Animals/Cat", "Ships/Mini"], [], ["Cars/Mini"])
    assert watcher.folders(1) == sum(1 for _ in os.walk(library))


@pytest.mark.parametrize("first", ["the watch was placed", "the notice was waited for", "nothing"])
def test_a_folder_moved_to_where_the_look_has_not_come_yet(watcher, library, tmp_path, clock, said, monkeypatch, first):
    """Its watch is the one it had where it was: the notice that it left
    there comes alone, and gives that watch back."""
    if first == "the notice was waited for":
        monkeypatch.setattr(library_watch, "_PAIRED_WITHIN", 0.05)
    other = tmp_path / "other"
    (other / "Birds" / "Emu").mkdir(parents=True)
    look(watcher, library)
    placing = watcher.placing(2, other)
    (library / "Animals" / "Cat").rename(other / "Birds" / "Cat")
    if first == "nothing":
        assert watcher.caught_up()
    packs, _ = walk_pack_dirs(other, before_listing=placing.listing)
    seen = [(pack, placing.see(pack, other.resolve())) for pack in packs]
    if first == "the notice was waited for":
        until = time.monotonic() + 5
        while watcher.folders(1) > 9 or watcher._left:
            assert time.monotonic() < until
            time.sleep(0.01)
    for pack, what in seen:
        placing.seen(pack, what)
    placing.finished(True)
    assert said(library_id=2, path=other).moves == []
    assert watcher.folders(2) == 6 and watcher.folders(1) == 9

    (other / "Birds" / "Cat" / "parts" / "small" / "new.stl").write_bytes(b"new")

    assert said(library_id=2, path=other) == (["Birds/Cat"], [], [])


def test_a_second_look_keeps_what_was_noticed_and_not_read(watcher, library, clock, said):
    look(watcher, library)
    (library / "Animals/Cat").rename(library / "Animals/Lion")
    assert watcher.caught_up()
    look(watcher, library)

    assert said() == ([], [("Animals/Cat", "Animals/Lion")], [])


def test_what_is_told_from_inside_a_folder_between_the_two_ends_of_its_move(watcher, library, said, monkeypatch):
    look(watcher, library)
    really, told = watcher._handle, []
    monkeypatch.setattr(watcher, "_handle", lambda notice, at: told.append((notice, at)))
    (library / "Animals/Cat").rename(library / "Cars/Cat")
    (library / "Cars/Cat/parts/small/new.stl").write_bytes(b"new")
    assert watcher.caught_up()
    ends = [one for one in told if one[0].cookie]
    inside = [one for one in told if not one[0].cookie]
    assert len(ends) == 2 and inside
    monkeypatch.setattr(watcher, "_handle", really)

    for one in (ends[0], *inside, ends[1]):
        really(*one)

    assert said() == (["Cars/Cat"], [("Animals/Cat", "Cars/Cat")], [])


def test_a_watch_given_back_as_it_is_placed_is_placed_again(watcher, library, said, monkeypatch):
    """A folder a look had read ahead, listed here while the look gives back
    what it read: one folder has one watch, whoever placed it."""
    look(watcher, library)
    really, given_back = inotify.Inotify.add, []

    def add(self, folder, *, itself=False):
        wd = really(self, folder, itself=itself)
        if folder.endswith("Emu") and not given_back:
            given_back.append(wd)
            with watcher._lock:
                watcher._unwatch(wd)
        return wd

    monkeypatch.setattr(inotify.Inotify, "add", add)
    (library / "Animals/Emu").mkdir()
    assert said() == (["Animals/Emu"], [], []) and given_back

    (library / "Animals/Emu/new.stl").write_bytes(b"new")

    assert said() == (["Animals/Emu"], [], [])


def test_a_folder_whose_watch_is_given_back_each_time_is_taken_as_gone(watcher, library, said, monkeypatch):
    look(watcher, library)
    really = inotify.Inotify.add

    def add(self, folder, *, itself=False):
        wd = really(self, folder, itself=itself)
        if folder.endswith("Emu"):
            with watcher._lock:
                watcher._unwatch(wd)
        return wd

    monkeypatch.setattr(inotify.Inotify, "add", add)
    (library / "Animals/Emu").mkdir()
    assert watcher.caught_up()

    assert str(library / "Animals/Emu") not in watcher.pack_folders(1)


def test_a_pack_to_be_read_is_told_as_if_it_had_changed(watcher, library, said):
    look(watcher, library)
    (library / "Cars/Mini").rename(library / "Cars/Van")
    moved = said(after=3.0).taken.moves
    assert [move.new for move in moved] == [str(library / "Cars/Van")]

    watcher.to_be_read(move.folder for move in moved)

    assert said() == (["Cars/Van"], [], [])


# --- what was taken and not read ---


def test_what_is_given_back_is_told_again(watcher, library, said):
    look(watcher, library)
    (library / "Animals/Cat/a.stl").write_bytes(b"a")
    (library / "Cars/Mini").rename(library / "Cars/Van")
    shutil.rmtree(library / "Animals/Dog")
    first = said()
    assert first == (["Animals/Cat"], [("Cars/Mini", "Cars/Van")], ["Animals/Dog"])

    watcher.give_back(first.taken)

    assert said() == (["Animals/Cat"], [("Cars/Mini", "Cars/Van")], ["Animals/Dog"])


def test_a_move_given_back_after_another_is_from_the_first_place(watcher, library, said):
    look(watcher, library)
    (library / "Cars/Mini").rename(library / "Cars/Van")
    first = said()
    (library / "Cars/Van").rename(library / "Cars/Bus")
    assert watcher.caught_up()
    watcher.give_back(first.taken)

    assert said() == ([], [("Cars/Mini", "Cars/Bus")], [])


def test_a_move_given_back_after_its_category_went_into_a_pack(watcher, library, said):
    """A move read too late: its pack is in a pack now."""
    look(watcher, library)
    (library / "Cars/Mini").rename(library / "Cars/Van")
    first = said(after=3.0)
    (library / "Cars").rename(library / "Animals/Cat/Cars")
    assert watcher.caught_up()
    watcher.give_back(first.taken)

    assert said() == (["Animals/Cat"], [], ["Cars/Mini", "Cars/Van"])


def test_a_move_given_back_after_the_pack_went_is_a_pack_gone(watcher, library, said):
    look(watcher, library)
    (library / "Cars/Mini").rename(library / "Cars/Van")
    first = said()
    shutil.rmtree(library / "Cars/Van")
    assert watcher.caught_up()
    watcher.give_back(first.taken)

    assert "Cars/Mini" in said().gone


def test_a_change_given_back_after_the_pack_went_is_not_kept(watcher, library, said):
    look(watcher, library)
    (library / "Cars/Mini/new.stl").write_bytes(b"new")
    first = said()
    shutil.rmtree(library / "Cars/Mini")
    assert watcher.caught_up()
    watcher.give_back(first.taken)

    assert said() == ([], [], ["Cars/Mini"]) and not watcher._changed


# --- when it cannot go on ---


def test_too_few_watches_allowed_is_not_watched_at_all(watcher, library, said, monkeypatch):
    placed = []
    really = inotify.Inotify.add

    def add(self, folder, *, itself=False):
        if len(placed) >= 5:
            raise OSError(errno.ENOSPC, "No space left on device")
        placed.append(folder)
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    look(watcher, library)

    assert not watcher.is_whole(1)
    assert watcher.too_few(1) == sum(1 for _ in os.walk(library))
    assert watcher.folders(1) == 0 and not watcher._folders


def test_too_few_for_a_folder_made_later(watcher, library, said, monkeypatch):
    look(watcher, library)

    def add(self, folder, *, itself=False):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(inotify.Inotify, "add", add)
    (library / "Animals/Bird").mkdir()
    assert watcher.caught_up()

    assert not watcher.is_whole(1)
    assert watcher.too_few(1) == sum(1 for _ in os.walk(library)) == 13


def test_a_folder_that_cannot_be_looked_at_is_counted(watcher, library, said, monkeypatch):
    really = inotify.Inotify.add

    def add(self, folder, *, itself=False):
        if folder.endswith("Cat/parts"):
            raise OSError(errno.EACCES, "Permission denied")
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    look(watcher, library)
    assert watcher.is_whole(1) and watcher.blind(1) == 1

    monkeypatch.setattr(inotify.Inotify, "add", really)
    look(watcher, library)
    assert watcher.blind(1) == 0


def test_a_folder_that_cannot_be_looked_at_is_a_change_when_it_goes(watcher, library, said, monkeypatch):
    really = inotify.Inotify.add

    def add(self, folder, *, itself=False):
        if folder.endswith("Cat/parts"):
            raise OSError(errno.EACCES, "Permission denied")
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    look(watcher, library)
    shutil.rmtree(library / "Animals/Cat/parts")

    assert said() == (["Animals/Cat"], [], [])


def test_changes_lost_keep_the_watches_until_the_library_is_quiet(watcher, library, clock, said):
    look(watcher, library)
    (library / "Animals/Cat/a.stl").write_bytes(b"a")
    assert watcher.caught_up()
    watcher._handle(inotify.Notice(-1, inotify.OVERFLOW, 0, ""), clock())

    assert watcher.is_lost(1) and not watcher.is_whole(1) and not watcher._changed
    assert said(after=30.0) == NOTHING and watcher.folders(1) == 12
    (library / "Animals/Dog/b.stl").write_bytes(b"b")
    assert watcher.caught_up()
    clock.ahead += 40.0
    assert not watcher.is_quiet(1) and said(after=0.0) == NOTHING
    clock.ahead += 21.0
    assert watcher.is_quiet(1)

    look(watcher, library)

    assert watcher.is_whole(1) and not watcher.is_lost(1) and watcher.folders(1) == 12
    (library / "Animals/Dog/c.stl").write_bytes(b"c")
    assert said() == (["Animals/Dog"], [], [])


def test_changes_lost_while_a_look_reads_leave_the_library_unwatched(watcher, library, clock):
    look(watcher, library, between=lambda: watcher._handle(inotify.Notice(-1, inotify.OVERFLOW, 0, ""), clock()))

    assert watcher.is_lost(1) and not watcher.is_whole(1)


def test_a_folder_gone_while_changes_were_lost_is_not_kept(watcher, library, clock):
    """The next look begins the tree anew: a notice of it may be lost."""
    look(watcher, library)
    watcher._handle(inotify.Notice(-1, inotify.OVERFLOW, 0, ""), clock())
    with watcher._lock:
        cat = watcher._libraries[1].root.inside["Animals"].inside["Cat"]
        watcher._folders.pop(cat.wd)
        cat.wd = None
    shutil.rmtree(library / "Animals/Cat")
    assert watcher.caught_up()

    look(watcher, library)

    assert watcher.pack_folders(1) == {str(library / "Animals/Dog"), str(library / "Cars/Mini")}


def test_notices_that_cannot_be_read_end_the_watching_and_it_opens_again(library, clock, monkeypatch):
    watcher = Watcher(clock=clock)
    watcher.start()
    try:
        look(watcher, library)
        failing = [True]
        really = inotify.Inotify.read

        def read(self):
            if failing:
                failing.clear()
                raise OSError(errno.EBADF, "Bad file descriptor")
            return really(self)

        monkeypatch.setattr(inotify.Inotify, "read", read)
        (library / "Animals/Cat/a.stl").write_bytes(b"a")
        deadline = time.monotonic() + 5
        while watcher.listening:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not watcher.is_whole(1) and watcher.folders(1) == 0

        watcher.start()
        look(watcher, library)
        (library / "Animals/Dog/a.stl").write_bytes(b"a")
        assert watcher.caught_up()
        clock.ahead += 61.0
        assert [change.path for change in watcher.take(1).changes] == [str(library / "Animals/Dog")]
        assert sum(thread.is_alive() for thread in watcher._threads) == 2
    finally:
        watcher.stop()


def test_the_librarys_own_folder_taken_away(watcher, library, said):
    look(watcher, library)
    library.rename(library.parent / "elsewhere")
    assert watcher.caught_up()

    assert not watcher.is_whole(1)
    (library.parent / "elsewhere/Animals/Cat/a.stl").write_bytes(b"a")
    assert said() == NOTHING


def test_a_notice_that_fails_ends_that_librarys_watching(watcher, library, said, monkeypatch):
    look(watcher, library)

    def fails(*_args):
        raise RuntimeError("a fault of the tool's own")

    monkeypatch.setattr(watcher, "_changed_in", fails)
    (library / "Animals/Cat/a.stl").write_bytes(b"a")
    assert watcher.caught_up()

    assert not watcher.is_whole(1)


def test_a_folder_whose_watch_did_not_follow_is_watched_again(watcher, library, said, monkeypatch):
    look(watcher, library)
    really = inotify.Inotify.add
    asked = threading.Event()

    def add(self, folder, *, itself=False):
        if folder.endswith("Animals/Lion") and not asked.is_set():
            asked.set()
            self.remove(next(wd for wd, one in watcher._folders.items() if one.name == "Lion"))
        return really(self, folder, itself=itself)

    monkeypatch.setattr(inotify.Inotify, "add", add)
    (library / "Animals/Cat").rename(library / "Animals/Lion")

    assert said() == (["Animals/Lion"], [("Animals/Cat", "Animals/Lion")], [])
    (library / "Animals/Lion/parts/small/a.stl").write_bytes(b"a")
    assert said() == (["Animals/Lion"], [], [])


# --- the instance itself ---


def _place(notices, folder, numbers):
    numbers.send(notices.add(folder))


def test_a_watcher_given_a_high_file_number_watches_and_gives_back_what_it_opened(library, clock):
    """A server with many files open has numbers past 1023, which select()
    does not take."""
    def open_ones():
        return set(os.listdir("/proc/self/fd"))

    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard < 1200:
        pytest.skip("this process may not open so many files")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1200), hard))
    before = open_ones()
    held = []
    while not held or held[-1] < 1030:
        held.append(os.open("/dev/null", os.O_RDONLY))
    try:
        watcher = Watcher(clock=clock)
        watcher.start()
        assert watcher._notices.fileno() > 1023
        look(watcher, library)
        (library / "Animals/Cat/new.stl").write_bytes(b"new")
        assert watcher.caught_up()
        clock.ahead += 61.0
        assert [change.path for change in watcher.take(1).changes] == [str(library / "Animals/Cat")]
        watcher.stop()
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert open_ones() == before


def test_another_process_places_a_watch_told_of_here(library):
    import multiprocessing
    import select

    notices = inotify.Inotify()
    try:
        context = multiprocessing.get_context("spawn")
        here, there = context.Pipe(duplex=False)
        process = context.Process(target=_place, args=(notices, str(library / "Animals/Cat"), there))
        process.start()
        wd = here.recv()
        process.join()

        (library / "Animals/Cat/a.stl").write_bytes(b"a")
        select.select([notices], [], [], 5)
        told = notices.read()
        assert {(one.wd, one.name) for one in told} == {(wd, "a.stl")}
        assert notices.add(str(library / "Animals/Cat")) == wd
    finally:
        notices.close()


def test_a_link_is_not_watched(library):
    (library / "link").symlink_to(library / "Animals")
    notices = inotify.Inotify()
    try:
        with pytest.raises(OSError) as refused:
            notices.add(str(library / "link"))
        assert refused.value.errno in (errno.ENOTDIR, errno.ELOOP)
        assert notices.read() == []
    finally:
        notices.close()


def test_how_many_watches_the_server_allows(monkeypatch, tmp_path):
    assert inotify.watches_allowed() > 0
    monkeypatch.setattr(inotify, "_WATCHES_ALLOWED", tmp_path / "not there")
    assert inotify.watches_allowed() is None


def test_the_rules_of_what_is_taken():
    assert library_watch._is_taken(3, ".git")
    assert not library_watch._is_taken(2, ".git")
    assert library_watch._is_taken(3, "_orphaned_x") and not library_watch._is_taken(2, "_orphaned_x")
    assert not library_watch._is_taken(3, "caf\udce9")


# --- everything at once ---


def _held(library: Path) -> dict[str, dict[str, bytes]]:
    """What each pack folder of the library holds, its folders too."""
    held = {}
    for pack in walk_pack_dirs(library)[0]:
        inside = {}
        for folder, folders, files in os.walk(pack):
            folders[:] = [name for name in folders if name != "_img_"]
            here = Path(folder)
            inside.update({str((here / name).relative_to(pack)) + "/": b"" for name in folders})
            inside.update({str((here / name).relative_to(pack)): (here / name).read_bytes() for name in files})
        held[str(pack)] = inside
    return held


def _told(watcher, known: dict, taken) -> None:
    """What a reading does with what it is given, on `known`."""
    moves = {move.old: move.new for move in taken.moves}
    moved = {new: known.pop(old) for old, new in moves.items() if old in known}
    known.update(moved)
    for path in taken.gone:
        if not os.path.isdir(path):
            known.pop(path, None)
    reading = watcher.reading(taken.library_id)
    for change in taken.changes:
        pack = Path(change.path)
        if pack.is_dir():
            reading.seen(pack, reading.see(pack, pack.parent.parent))
            known[change.path] = _held(pack.parent.parent)[change.path]
    reading.finished(False)


def _something(rng: random.Random, library: Path, names: list[str]) -> None:
    """One thing a person, or a program, does to the library."""
    folders = [Path(folder) for folder, _, _ in os.walk(library) if "_img_" not in folder][1:]
    inside = [folder for folder in folders if len(folder.relative_to(library).parts) > 1]
    files = [folder / name for folder in inside for name in os.listdir(folder) if (folder / name).is_file()]
    what = rng.choice(["write", "write", "write", "make", "make", "move", "move", "move", "delete", "unlink", "shift"])
    if what == "write" and inside:
        (rng.choice(inside) / f"{rng.choice(names)}.stl").write_bytes(rng.randbytes(rng.randint(0, 30)))
    elif what == "make":
        (rng.choice([library, *folders]) / rng.choice(names) / rng.choice(names)).mkdir(parents=True, exist_ok=True)
    elif what == "move" and folders:
        moving, to = rng.choice(folders), rng.choice([library, *folders]) / rng.choice([*names, ".hidden"])
        if not to.exists() and moving not in to.parents and not to.is_relative_to(moving):
            moving.rename(to)
    elif what == "delete" and folders and rng.random() < 0.4:
        shutil.rmtree(rng.choice(folders))
    elif what == "unlink" and files:
        rng.choice(files).unlink()
    elif what == "shift" and files:
        moving = rng.choice(files)
        to = rng.choice(inside) / f"{rng.choice(names)}.stl"
        if not to.is_dir():
            moving.rename(to)


@pytest.mark.parametrize("seed", range(int(os.environ.get("WATCH_SEEDS", "12"))))
def test_whatever_is_done_to_a_library_the_tool_is_told_of_all_of_it(tmp_path, seed):
    rng = random.Random(seed)
    names = [f"n{number}" for number in range(7)]
    library = Path(os.environ.get("WATCH_AT", tmp_path)) / f"lib{seed}"
    library.mkdir()
    for _ in range(60):
        _something(rng, library, names)
    clock = Clock()
    watcher = Watcher(clock=clock)
    watcher.start()
    try:
        known: dict = {}

        def meanwhile():
            # Read by the look, before and while other things happen.
            known.update(_held(library))
            for _ in range(rng.randint(0, 15)):
                _something(rng, library, names)

        look(watcher, library, between=meanwhile)
        for _ in range(8):
            for _ in range(rng.randint(1, 25)):
                _something(rng, library, names)
            assert watcher.caught_up()
            clock.ahead += rng.choice([3.0, 30.0, 61.0])
            taken = watcher.take(1)
            if rng.random() < 0.2:
                watcher.give_back(taken)
            else:
                _told(watcher, known, taken)
        assert watcher.caught_up()
        clock.ahead += 61.0
        _told(watcher, known, watcher.take(1))

        assert watcher.is_whole(1)
        held = _held(library)
        wrong = {Path(path).name for path in known.keys() | held.keys() if known.get(path) != held.get(path)}
        assert not wrong, f"known {sorted(known)}, held {sorted(held)}"
        assert watcher.pack_folders(1) == set(known)
        watched = {folder.path for folder in watcher._folders.values()}
        there = {
            folder for folder, _, _ in os.walk(library)
            if not any(part.startswith(".") for part in Path(folder).relative_to(library).parts[:2])
        }
        assert watched == there
        assert not watcher.take(1) and not watcher._together
    finally:
        watcher.stop()
        shutil.rmtree(library, ignore_errors=True)
