"""Whole categories moved to another library (execution/category_moves.py): what
each library has of them, the folders in them that are no packs yet, and the
category folders that the move empties. How one pack moves is
test_move_packs.py's, and what a plan says of it test_plan_move.py's.
"""

from __future__ import annotations

import os
import shutil
import threading
from contextlib import contextmanager
from dataclasses import replace

import pytest

from omnichest3d import library_db, library_folders, share_address
from omnichest3d.execution import category_folders, category_moves, move_room, new_folders, rename_category
from omnichest3d.execution.content_index import index_library
from omnichest3d.execution.move_packs import Hold, Progress, run_move
from omnichest3d.execution.move_room import Storage
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_db.pack_moves import not_in_line_sql
from omnichest3d.webui import move_popup
from tests.unit.test_library_walks import _config as _libraries
from tests.unit.test_library_walks import _pack
from tests.unit.test_move_packs import ONE, TWO, Tool, disks  # noqa: F401

THREE = "Archive"


class Whole(Tool):
    """Three libraries, and a move of whole categories, asked for as its
    pop-up does."""

    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.config = replace(_libraries(tmp_path, ONE, TWO, THREE), free_space_floor_gb=0.0)
        self.three = tmp_path / THREE

    def popup(self, *categories: str, to: str = TWO, **how) -> move_popup.Popup:
        return move_popup.asked(self.conn, self.config, (), whole=categories, to_id=self.ids[to], **how)

    def ask_whole(self, *categories: str, to: str = TWO, **how) -> int:
        popup = self.popup(*categories, to=to, **how)
        assert popup.ready, (popup.refused, popup.plan)
        return library_db.ask_pack_move(
            self.conn,
            popup.plan.packs,
            self.ids[to],
            category=popup.plan.category,
            to_read=popup.plan.to_read,
            emptied=popup.emptied,
        )

    def move_whole(self, *categories: str, **how) -> list[tuple[str, str, str]]:
        """Each pack's name, state and note, once the move is over."""
        self.move_id = self.ask_whole(*categories, **how)
        self.state = run_move(self.conn, self.config, self.move_id)
        return self.said()

    def said(self) -> list[tuple[str, str, str]]:
        return [(pack.name, pack.state, pack.note) for pack in library_db.packs_of_move(self.conn, self.move_id)]

    def folders(self) -> list[tuple[str, str]]:
        return [(one.category, one.state) for one in library_db.folders_of_move(self.conn, self.move_id)]


@pytest.fixture
def tool(tmp_path):
    return Whole(tmp_path)


def _origins(tool: Whole, *categories: str, to: str = TWO) -> dict[str, tuple[int, list[str]]]:
    found = category_moves.look(
        tool.conn, categories, library_folders.folder(tool.conn, tool.ids[to]), lambda step: None
    )
    return {one.label: (len(one.packs), [folder.path.name for folder in one.folders]) for one in found.origins}


# --- what there is of a category ---


def test_what_each_library_has_of_the_categories(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    _pack(tool.one, "Beasts", "Boar")
    _pack(tool.three, "fantasy", "Orc")
    _pack(tool.two, "Fantasy", "Elf")
    _pack(tool.three, "Vases", "Tall")
    tool.read()
    new = _pack(tool.three, "Beasts", "New Bear")  # in a category that library has no pack of
    (tool.one / "Fantasy" / "loose.stl").write_bytes(b"no pack")
    (tool.one / "Fantasy" / ".hidden").mkdir()

    assert _origins(tool, "FANTASY", "Beasts") == {THREE: (1, ["New Bear"]), ONE: (2, [])}
    # The library that the packs go to gives none.
    assert _origins(tool, "Fantasy", to=ONE) == {THREE: (1, []), TWO: (1, [])}
    assert _origins(tool, "Vases", to=THREE) == {}

    # What a move in the line takes already is no library's any more.
    tool.ask_whole("Beasts")
    assert _origins(tool, "Beasts") == {}
    steps = []
    category_moves.look(tool.conn, ["Beasts"], library_folders.folder(tool.conn, tool.ids[TWO]), steps.append)
    assert [step.words for step in steps] == [f"Checking category folders: {done}/2" for done in range(3)]
    assert new.is_dir()


def test_a_library_that_can_give_no_pack_now_says_why(tool, monkeypatch):
    _pack(tool.one, "Fantasy", "Dragon")
    _pack(tool.three, "Fantasy", "Orc")
    tool.read()
    _pack(tool.three, "Fantasy", "New")
    real = library_folders.refusal

    def refusal(conn, library, *args, **how):
        if library.label != THREE:
            return real(conn, library, *args, **how)
        return real(conn, replace(library, set_aside_at="2026-12-31T00:00:00+00:00"), *args, **how)

    monkeypatch.setattr(library_folders, "refusal", refusal)
    popup = tool.popup("Fantasy")
    assert [one.label for one in popup.origins] == [ONE]
    assert [pack.name for pack in popup.plan.going] == ["Dragon"]
    (stays,) = popup.plan.stays
    assert stays.name == "Orc" and THREE in stays.why


# --- the move ---


def test_a_category_moves_whole_with_the_folders_nobody_read_yet(tool, disks):  # noqa: F811
    _pack(tool.one, "Fantasy", "Dragon")
    _pack(tool.one, "Fantasy", "Orc")
    _pack(tool.one, "Beasts", "Boar")
    tool.read()
    _pack(tool.one, "Fantasy", "New", {"a.stl": b"new"})

    popup = tool.popup("Fantasy")
    assert popup.new_folders == 1 and popup.plan.size_bytes > 0
    assert popup.emptied_says == f"The folder of “Fantasy” will be removed from “{ONE}” when the folder is empty."
    assert tool.move_whole("Fantasy") == [("Dragon", "moved", ""), ("Orc", "moved", ""), ("New", "moved", "")]

    assert sorted(p.name for p in (tool.two / "Fantasy").iterdir()) == ["Dragon", "New", "Orc"]
    # The emptied folder goes, and the one of a category that did not move stays.
    assert [p.name for p in tool.one.iterdir()] == ["Beasts"] and tool.folders() == [("Fantasy", "removed")]
    new = tool.pack(tool.two / "Fantasy" / "New")
    assert new["folder_id"] == tool.ids[TWO] and new["files_indexed_at"] is not None
    tool.nothing_left_over()
    tool.reads_as_it_is()


def test_a_category_folder_that_holds_more_than_packs_stays(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    _pack(tool.three, "Fantasy", "Orc")
    tool.read()
    (tool.one / "Fantasy" / "loose.stl").write_bytes(b"no pack")
    popup = tool.popup("Fantasy")
    assert popup.emptied_says == (
        f"The folders of “Fantasy” will be removed from “{THREE}” and “{ONE}” when the folders are empty."
    )
    tool.move_whole("Fantasy")
    assert tool.folders() == [("Fantasy", "stays"), ("Fantasy", "removed")]
    assert (tool.one / "Fantasy" / "loose.stl").is_file() and not (tool.three / "Fantasy").exists()


def test_a_pack_that_stays_keeps_its_category_folder(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    orc = _pack(tool.one, "Fantasy", "Orc")
    tool.read()
    tool.move_id = tool.ask_whole("Fantasy")
    shutil.rmtree(orc)
    kept = _pack(tool.one, "Fantasy", "Came later")
    run_move(tool.conn, tool.config, tool.move_id)
    assert [state for _name, state, _note in tool.said()] == ["moved", "stays"]
    assert kept.is_dir() and tool.folders() == [("Fantasy", "stays")]


def test_packs_without_a_category_move_into_the_one_chosen_and_their_folder_stays(tool):
    _pack(tool.one, "_UNSORTED", "Loose")
    tool.read()
    _pack(tool.one, "_UNSORTED", "New")
    popup = tool.popup("_UNSORTED")
    assert not popup.ready and popup.needs_category and popup.plan is None and popup.emptied == []

    popup = tool.popup("_UNSORTED", category="Fantasy")
    assert popup.ready and popup.emptied_says == ""
    assert [state for _name, state, _note in tool.move_whole("_UNSORTED", category="Fantasy")] == ["moved"] * 2
    assert sorted(p.name for p in (tool.two / "Fantasy").iterdir()) == ["Loose", "New"]
    assert (tool.one / "_UNSORTED").is_dir() and tool.folders() == []


def test_the_libraries_whose_box_is_unchecked_keep_their_packs(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    _pack(tool.three, "Fantasy", "Orc")
    tool.read()
    popup = tool.popup("Fantasy", left_alone={tool.ids[THREE]})
    assert [pack.name for pack in popup.plan.going] == ["Dragon"] and len(popup.origins) == 2
    assert popup.emptied == [(tool.ids[ONE], "Fantasy")]
    none = tool.popup("Fantasy", left_alone=set(tool.ids.values()))
    assert none.plan.going == () and none.plan.stays == () and not none.ready
    # Of one library alone there is no box, so none of it can be unchecked.
    alone = tool.popup("Fantasy", to=ONE, left_alone=set(tool.ids.values()))
    assert [pack.name for pack in alone.plan.going] == ["Orc"]


def test_a_folder_nobody_read_yet_can_have_its_name_taken(tool):
    _pack(tool.two, "Fantasy", "Dragon")
    _pack(tool.one, "Fantasy", "Orc")
    tool.read()
    _pack(tool.one, "Fantasy", "Dragon")
    (clash,) = tool.popup("Fantasy").plan.clashes
    assert isinstance(clash.key, str) and (clash.typed, clash.same_files) == (f"Dragon ({ONE})", None)
    assert [pack.name for pack in tool.popup("Fantasy", left_out={clash.key}).plan.going] == ["Orc"]
    tool.move_whole("Fantasy", names={clash.key: "Red Dragon"})
    assert sorted(p.name for p in (tool.two / "Fantasy").iterdir()) == ["Dragon", "Orc", "Red Dragon"]


def test_the_room_counts_the_folders_nobody_read_yet(tool, monkeypatch):
    monkeypatch.setattr(share_address, "one_mount", lambda one, other: False)
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _pack(tool.one, "Fantasy", "New", {"a.stl": b"x" * 5000})
    monkeypatch.setitem(
        move_room.room.__kwdefaults__, "measure", lambda path: Storage(10**6 + len(str(path)), 68_000, 0)
    )
    monkeypatch.setitem(move_room.room.__kwdefaults__, "one_disk", lambda one, other: False)
    assert tool.popup("Fantasy").plan.room.missing > 0
    move_id = library_db.ask_pack_move(
        tool.conn, [], tool.ids[TWO], to_read=tool.popup("Fantasy").plan.to_read, emptied=[]
    )
    assert library_db.sizes_to_move(tool.conn, move_id) == [(tool.ids[ONE], 5000)]


# --- the folders read first ---


def test_a_folder_that_became_a_pack_meanwhile_moves_as_that_pack(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _pack(tool.one, "Fantasy", "New")
    tool.move_id = tool.ask_whole("Fantasy")
    reconcile_library(tool.config)
    pack_id = tool.pack(tool.one / "Fantasy" / "New")["id"]
    progress = Progress(tool.move_id)
    run_move(tool.conn, tool.config, tool.move_id, progress=progress)
    assert tool.pack(tool.two / "Fantasy" / "New")["id"] == pack_id and progress.added == []


def test_a_folder_that_is_gone_or_cannot_be_read_stays_with_the_reason(tool, monkeypatch):
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    gone, _kept = _pack(tool.one, "Fantasy", "Gone"), _pack(tool.one, "Fantasy", "Kept")
    tool.move_id = tool.ask_whole("Fantasy")
    shutil.rmtree(gone)
    monkeypatch.setattr(new_folders, "_read", lambda *args: None)
    run_move(tool.conn, tool.config, tool.move_id)
    assert tool.said() == [
        ("Dragon", "moved", ""),
        ("Gone", "stays", "The folder of the pack is not on the disk."),
        ("Kept", "stays", "The folder could not be read. The Logs page says why."),
    ]
    assert tool.folders() == [("Fantasy", "stays")]


def test_a_stop_while_folders_are_read_loses_nothing(tool, monkeypatch):
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _pack(tool.one, "Fantasy", "New A")
    _pack(tool.one, "Fantasy", "New B")
    tool.move_id = tool.ask_whole("Fantasy")
    stop = threading.Event()
    real = new_folders.reconcile.read_pack_again

    def read(*args, **how):
        stop.set()
        return real(*args, **how)

    monkeypatch.setattr(new_folders.reconcile, "read_pack_again", read)
    assert run_move(tool.conn, tool.config, tool.move_id, stop=stop) == library_db.MOVE_RUNNING
    assert not (tool.two / "Fantasy").exists()
    # Packs already, and in no list, as the others of the move.
    assert library_db.folders_to_read(tool.conn, tool.move_id) == []
    assert not_in_line_sql(tool.conn)

    assert run_move(tool.conn, tool.config, tool.move_id) == library_db.MOVE_FINISHED
    assert {state for _name, state, _note in tool.said()} == {"moved"}
    assert not (tool.one / "Fantasy").exists()
    # What the stop left unread of their files, the next reading reads.
    index_library(tool.config)
    tool.reads_as_it_is()


def test_the_library_is_held_while_its_folders_are_read(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _pack(tool.one, "Fantasy", "New")
    held = []

    class Told(Hold):
        @contextmanager
        def reading(self, folder_id, stop):
            held.append(folder_id)
            yield len(held) > 1

        @contextmanager
        def libraries(self, folder_ids, stop):
            assert tool.pack(tool.one / "Fantasy" / "New") or (tool.two / "Fantasy" / "New").exists()
            yield True

    tool.move_id = tool.ask_whole("Fantasy")
    run_move(tool.conn, tool.config, tool.move_id, hold=Told())
    # Refused once, it is asked for again before anything moves.
    assert held == [tool.ids[ONE]] * 2 and tool.folders() == [("Fantasy", "removed")]


# --- a category renamed while the move waits ---


def test_a_move_that_waits_follows_its_category_to_its_new_name(tool):
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    _pack(tool.one, "Fantasy", "New")
    tool.move_id = tool.ask_whole("Fantasy")
    found = rename_category.look(tool.conn, tool.config, "Fantasy")
    rename_category.rename(tool.conn, tool.config, found, "Legends")
    assert not (tool.one / "Fantasy").exists()

    run_move(tool.conn, tool.config, tool.move_id)
    assert {state for _name, state, _note in tool.said()} == {"moved"}
    assert sorted(p.name for p in (tool.two / "Legends").iterdir()) == ["Dragon", "New"]
    assert not (tool.one / "Legends").exists() and tool.folders() == [("Legends", "removed")]


# --- the pieces ---


def test_a_folder_has_a_word_that_a_form_can_carry(tmp_path):
    key = category_moves.UnreadFolder(1, tmp_path / os.fsdecode(b"a\rb \xff")).key
    assert key.startswith("folder-") and key.isascii() and not key.isdecimal()


def test_an_emptied_folder_waits_for_its_library(tool, monkeypatch):
    """A share that is not there answers that nothing is there, which is no
    reason to say that the folder is removed."""
    _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    asked = []
    real = library_folders.state

    def state(conn, library, *args, **how):
        found = real(conn, library, *args, **how)
        if library.label == ONE and (tool.two / "Fantasy" / "Dragon").exists():
            asked.append(library.label)
            if len(asked) == 1:
                return replace(found, unavailable=True)
        return found

    monkeypatch.setattr(library_folders, "state", state)
    monkeypatch.setattr("omnichest3d.execution.move_packs.ASK_AGAIN_EVERY", 0.01)
    tool.move_whole("Fantasy")
    assert len(asked) >= 2 and tool.folders() == [("Fantasy", "removed")]
    assert category_folders.remove_emptied(tool.one / "Fantasy")
