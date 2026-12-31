"""What a move of packs to another library would do (execution/plan_move.py):
where each pack goes, the names that are taken and what is proposed for them,
which packs stay and why, and the room for them."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from omnichest3d import library_db, library_folders
from omnichest3d.execution import move_room, plan_move
from omnichest3d.execution.move_room import Storage
from tests.unit.test_library_walks import _pack
from tests.unit.test_move_packs import ONE, TWO, Tool

GB = 1024**3


@pytest.fixture
def tool(tmp_path):
    return Tool(tmp_path)


def _plan(tool: Tool, *folders: Path, to: str = TWO, **how) -> plan_move.Plan:
    library = library_folders.folder(tool.conn, tool.ids[to])
    return plan_move.plan_move(tool.conn, tool.config, [tool.pack(folder)["id"] for folder in folders], library, **how)


def _where(plan: plan_move.Plan) -> list[str]:
    return [f"{pack.category}/{pack.new_name}" for pack in plan.going]


def test_each_pack_keeps_its_category_or_all_get_one(tool):
    orc, dragon = _pack(tool.one, "Fantasy", "Orc"), _pack(tool.one, "Sculptures", "Dragon")
    _pack(tool.two, "sculptures", "Vase")
    tool.read()

    plan = _plan(tool, orc, dragon)
    # The other library's own spelling of a category it has.
    assert _where(plan) == ["sculptures/Dragon", "Fantasy/Orc"] and plan.new_categories == ("Fantasy",)
    assert plan.can_go and plan.stays == () and plan.clashes == ()
    assert plan.packs == [(tool.pack(dragon)["id"], None), (tool.pack(orc)["id"], None)]
    assert plan.size_bytes == sum(library_db.sizes_of_packs(tool.conn, [pack for pack, _ in plan.packs]).values()) > 0

    assert _where(_plan(tool, orc, dragon, category=" Mixed ")) == ["Mixed/Dragon", "Mixed/Orc"]
    for bad, why in {"_UNSORTED": "only for packs imported without", "a/b": "slash", "": "cannot be empty"}.items():
        with pytest.raises(plan_move.MoveRefused, match=why):
            _plan(tool, orc, category=bad)
    assert not (tool.two / "Fantasy").exists()


def test_a_taken_name_gets_a_proposal_that_can_be_typed_over_or_left_out(tool):
    dragon, orc = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Fantasy", "Orc")
    _pack(tool.two, "Fantasy", "DRAGON")
    tool.read()
    pack_id = tool.pack(dragon)["id"]

    plan = _plan(tool, dragon, orc)
    (clash,) = plan.clashes
    assert (clash.name, clash.typed, clash.refused) == ("Dragon", f"Dragon ({ONE})", None)
    assert _where(plan) == [f"Fantasy/Dragon ({ONE})", "Fantasy/Orc"]
    assert plan.packs[0] == (pack_id, f"Dragon ({ONE})") and plan.can_go

    assert _where(_plan(tool, dragon, names={pack_id: " Red Dragon "})) == ["Fantasy/Red Dragon"]
    assert _where(_plan(tool, dragon, orc, left_out=[pack_id])) == ["Fantasy/Orc"]
    refused = {
        "dragon": f"“{TWO}” already has a pack “dragon” in “Fantasy”.",
        "ORC": f"“{TWO}” already has a pack “ORC” in “Fantasy”.",  # of the selection
        "": "The pack name cannot be empty.",
        "a:b": "A pack name cannot contain “:”. A Windows computer could not open it.",
    }
    for typed, why in refused.items():
        plan = _plan(tool, dragon, orc, names={pack_id: typed})
        assert plan.clashes[0].refused == why and not plan.can_go
        # Left out, its name is nobody's business.
        assert _plan(tool, dragon, orc, names={pack_id: typed}, left_out=[pack_id]).can_go


def test_a_name_is_taken_by_a_folder_not_read_yet_and_by_a_move_in_the_line(tool):
    dragon, elf = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Fantasy", "Elf")
    other = _pack(tool.one, "Beasts", "Elf")
    (other / "Elf.stl").write_bytes(b"solid of its own")
    tool.read()
    (tool.two / "Fantasy" / "Dragon").mkdir(parents=True)
    tool.ask(other, category="fantasy")

    plan = _plan(tool, dragon, elf)
    assert [(clash.name, clash.same_files) for clash in plan.clashes] == [("Dragon", None), ("Elf", False)]
    assert plan.ahead == 1


def test_two_selected_packs_of_one_name_cannot_both_have_it(tool):
    one, two = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Beasts", "Dragon")
    tool.read()
    plan = _plan(tool, one, two, category="All")
    assert _where(plan) == ["All/Dragon", f"All/Dragon ({ONE})"]
    first, second = plan.going[0].key, plan.clashes[0].key
    assert {first, second} == {tool.pack(one)["id"], tool.pack(two)["id"]}


def test_the_plan_says_when_both_packs_hold_the_same_files(tool):
    same, other = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.one, "Fantasy", "Orc")
    for name in ("Dragon", "Orc"):
        _pack(tool.two, "Fantasy", name)
    (other / "Orc.stl").write_bytes(b"solid of its own")
    tool.read()
    found = {clash.name: clash.same_files for clash in _plan(tool, same, other).clashes}
    assert found == {"Dragon": True, "Orc": False}

    # Files that nobody has read are neither the same nor others.
    tool.conn.execute("DELETE FROM pack_files WHERE pack_id = ?", (tool.pack(other)["id"],))
    tool.conn.commit()
    (clash,) = _plan(tool, other).clashes
    assert clash.same_files is None


def test_a_proposal_is_a_name_a_folder_can_have():
    assert plan_move._proposal("Vase", "3D: a/b", ()) == "Vase (3D- a-b)"
    assert plan_move._proposal("Vase", "Models", {"vase (models)", "vase (models 2)"}) == "Vase (Models 3)"
    long = plan_move._proposal("龍" * 85, "Models", ())
    assert len(long.encode()) <= 255 and long.endswith("龍 (Models)")


def test_a_pack_stays_with_the_reason(tool, monkeypatch):
    unsorted, gone, kept, locked = (
        _pack(tool.one, category, name)
        for category, name in (("_UNSORTED", "A"), ("Fantasy", "B"), ("Fantasy", "C"), ("Fantasy", "D"))
    )
    there = _pack(tool.two, "Fantasy", "E")
    tool.read()
    os.rename(gone, tool.tmp_path / "elsewhere")
    tool.ask(kept)
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode, **how: Path(path) != locked and real(path, mode, **how))

    for category in (None, "Mixed"):
        plan = _plan(tool, unsorted, gone, kept, locked, there, category=category)
        said = {pack.name: pack.why for pack in plan.stays}
        assert said["B"] == "The folder of the pack is not on the disk."
        assert said["C"] == f"Another move takes the pack to “{TWO}” already."
        assert said["D"].startswith(f"The tool cannot delete files in the folder “D” of “{ONE}”: ")
        assert said["E"] == f"The pack is in “{TWO}” already."
        # The category chosen is what `A` had not.
        assert _where(plan) == ([] if category is None else ["Mixed/A"]) and plan.can_go is bool(category)
        assert category or said["A"].startswith("The pack has no category. Choose a category for the move,")


def test_a_library_that_cannot_give_or_take_packs_is_named(tool, monkeypatch):
    dragon = _pack(tool.one, "Fantasy", "Dragon")
    tool.read()
    usable, refusals = plan_move.destinations(tool.conn)
    assert [library.label for library in usable] == [TWO, ONE] and refusals == []
    assert plan_move.several_libraries(tool.conn)

    library_db.record_library_folder_state(tool.conn, tool.ids[TWO], read_only=True, unavailable=False)
    monkeypatch.setattr(library_folders, "is_read_only", lambda path: Path(path) == tool.two)
    usable, (said,) = plan_move.destinations(tool.conn)
    assert [library.label for library in usable] == [ONE]
    assert said.startswith(f"“{TWO}” is read-only") and said.endswith("so no pack can be moved to it.")
    with pytest.raises(plan_move.MoveRefused, match="read-only"):
        _plan(tool, dragon)

    monkeypatch.setattr(library_folders, "is_read_only", lambda path: Path(path) == tool.one)
    (stays,) = _plan(tool, dragon).stays
    assert "read-only" in stays.why and stays.why.endswith("so nothing in it can be moved to another library.")


def test_a_library_still_being_added_neither_gives_nor_takes(tool):
    dragon, vase = _pack(tool.one, "Fantasy", "Dragon"), _pack(tool.two, "Fantasy", "Vase")
    tool.read()
    library_db.start_import(tool.conn, "[]", None, tool.ids[TWO])
    said = f"“{TWO}” has not been added yet, so no pack can be moved to it."
    assert plan_move.destinations(tool.conn)[1] == [said]
    with pytest.raises(plan_move.MoveRefused, match="has not been added yet"):
        _plan(tool, dragon)
    (stays,) = _plan(tool, vase, to=ONE).stays
    assert stays.why == f"“{TWO}” has not been added yet, so nothing in it can be moved to another library."


def test_the_packs_must_fit_as_the_moves_ahead_leave_the_library(tool, monkeypatch):
    dragon, orc, elf = (_pack(tool.one, "Fantasy", name) for name in ("Dragon", "Orc", "Elf"))
    tool.read()
    sizes = library_db.sizes_of_packs(tool.conn, [tool.pack(pack)["id"] for pack in (dragon, orc, elf)])
    # Exactly what the three need.
    storages = {tool.one: Storage(100 * GB, 50 * GB), tool.two: Storage(200 * GB, sum(sizes.values()))}
    asked = {"measure": storages.get, "one_disk": lambda one, other: False}
    monkeypatch.setattr(move_room.room, "__kwdefaults__", asked)

    assert _plan(tool, dragon, orc).room.missing == 0
    tool.ask(elf)
    plan = _plan(tool, dragon, orc)
    left = sum(sizes.values()) - sizes[tool.pack(elf)["id"]]
    assert (plan.room.free, plan.room.needed, plan.can_go) == (left, left, True)
    tool.config = replace(tool.config, free_space_floor_gb=1.0)
    plan = _plan(tool, dragon, orc)
    assert plan.room.missing == GB and not plan.can_go and len(plan.going) == 2


def test_a_plan_says_how_far_it_is(tool):
    names = ("Orc", "Elf", "Dragon")
    packs = [_pack(tool.one, "Fantasy", name) for name in names] + [_pack(tool.one, "Beasts", "Boar")]
    _pack(tool.two, "Fantasy", "Orc")
    _pack(tool.two, "Beasts", "Boar")
    tool.read()
    steps: list[plan_move.Step] = []
    _plan(tool, *packs, report=steps.append)
    assert [step.words for step in steps] == [
        *(f"Checking packs: {done}/4" for done in range(5)),
        *(f"Checking categories in “{TWO}”: {done}/2" for done in range(3)),
        *(f"Comparing packs with the same name: {done}/2" for done in range(2)),
    ]
    assert [step.percent for step in steps[:5]] == [0, 25, 50, 75, 100]

    # One alone has no count to show. A category that the library has not
    # got is not looked at.
    steps.clear()
    _plan(tool, packs[1], report=steps.append)
    assert {(step.words, step.percent) for step in steps} == {
        ("Checking the pack…", None),
        (f"Checking the category “Fantasy” in “{TWO}”…", None),
    }
    steps.clear()
    _plan(tool, packs[1], category="Elves", report=steps.append)
    assert {step.words for step in steps} == {"Checking the pack…"}


def test_a_report_that_raises_ends_the_plan_there(tool, monkeypatch):
    packs = [_pack(tool.one, "Fantasy", f"Orc {number}") for number in range(60)]
    tool.read()
    asked = []
    monkeypatch.setattr(plan_move._Planner, "_on_disk", lambda self, pack: asked.append(pack.key) or time.sleep(0.01))

    class Enough(Exception):
        pass

    def report(step):
        if step.done == 3:
            raise Enough

    with pytest.raises(Enough):
        _plan(tool, *packs, report=report)
    assert 3 <= len(asked) < 60
