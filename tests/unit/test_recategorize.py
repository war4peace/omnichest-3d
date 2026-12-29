"""Changing a pack's main category, which moves its folder.

The guard that matters most here is not any single assertion - it is
that the MOVE and the ROW UPDATE happen together. reconcile finds a pack
by stl_out_path and by nothing else, so a folder that moves without its
row is not seen as a move at all: the old row lands in missing_on_disk
and the folder is re-adopted as a brand-new pack, losing its marks, its
printed statuses, its accepted_at and its thumbnails. Every test below
that checks a row after a move is checking that.
"""

import errno
import os
from pathlib import Path

import pytest

from tests.unit.test_folder_moves import a_print_at, record_a_print
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import library_moves, recategorize
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.run_state import UnitRecord


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(config):
    connection = library_db.connect(config.config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _seed(conn, config, name, *, category=UNSORTED_CATEGORY_NAME, models=("model.stl",)):
    dest = Path(config.stl_out_path) / category / name
    dest.mkdir(parents=True)
    for relative in models:
        (dest / relative).write_bytes(b"solid x")
    record = UnitRecord(
        unit_id=f"unit-{category}-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest)), dest


def _move(conn, config, pack_ids, category):
    plan = recategorize.plan_recategorize(conn, config, pack_ids=pack_ids, category=category)
    return plan, recategorize.apply_recategorize(conn, config, plan)


# --- the rule: the folder and the row move together ---


def test_the_folder_moves_and_the_row_moves_with_it(conn, config):
    pack_id, folder = _seed(conn, config, "Dragon")

    plan, result = _move(conn, config, [pack_id], "Fantasy")

    assert result.moved == (pack_id,)
    assert not folder.exists()
    landed = Path(config.stl_out_path) / "Fantasy" / "Dragon"
    assert (landed / "model.stl").is_file()
    # A category folder this call made gets the library's mode
    # (architecture.md, "Library permissions") - a Windows user files
    # things into it by hand.
    assert landed.parent.stat().st_mode & 0o777 == 0o777
    row = library_db.get_pack(conn, pack_id)
    assert row["category"] == "Fantasy"
    assert row["stl_out_path"] == str(landed)


def test_everything_the_pack_carries_comes_with_it(conn, config):
    """The whole reason the rule exists. Thumbnails cascade from models,
    which cascade from packs, so an implementation that deleted and
    re-adopted would pass every count above and throw these away."""
    pack_id, _ = _seed(conn, config, "Dragon")
    user = library_db.add_user(conn, "owner", role="admin")
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, b"png-bytes")
    library_db.add_mark(conn, user, "favorite", pack_id=pack_id)
    library_db.set_model_printed_status(conn, model_id, "successful")
    before = library_db.get_pack(conn, pack_id)["accepted_at"]

    _move(conn, config, [pack_id], "Fantasy")

    assert library_db.list_models(conn, pack_id)[0]["id"] == model_id
    assert library_db.get_thumbnail_data(conn, model_id) == b"png-bytes"
    assert library_db.pack_marks_for_user(conn, pack_id, user) == (True, False)
    assert library_db.get_model(conn, model_id)["printed_status"] == "successful"
    assert library_db.get_pack(conn, pack_id)["accepted_at"] == before


def test_a_print_recorded_in_the_pack_moves_with_it(conn, config):
    """As a rename's does."""
    pack_id, folder = _seed(conn, config, "Dragon")
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    job = record_a_print(conn, folder / "dragon.gcode", model_id, pack_id)

    _move(conn, config, [pack_id], "Fantasy")

    landed = Path(config.stl_out_path) / "Fantasy" / "Dragon" / "dragon.gcode"
    assert landed.is_file()
    assert a_print_at(conn, job) == (str(landed), model_id, pack_id)


def test_a_failed_row_update_puts_the_folder_straight_back(conn, config, monkeypatch):
    """A row pointing at a folder that is not there is a pack that has
    vanished from the library. The folder going back is what stops the
    pair coming apart in the direction that costs something."""
    pack_id, folder = _seed(conn, config, "Dragon")

    def refuse(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(library_db, "set_pack_category", refuse)
    plan, result = _move(conn, config, [pack_id], "Fantasy")

    assert result.moved == ()
    assert [name for name, _ in result.failed] == ["Dragon"]
    assert (folder / "model.stl").is_file()
    row = library_db.get_pack(conn, pack_id)
    assert row["stl_out_path"] == str(folder)
    assert not (Path(config.stl_out_path) / "Fantasy" / "Dragon").exists()


def test_a_category_this_call_created_and_could_not_fill_is_removed_again(conn, config, monkeypatch):
    pack_id, _ = _seed(conn, config, "Dragon")
    monkeypatch.setattr(library_moves, "move", lambda *a: (_ for _ in ()).throw(OSError("no")))

    _move(conn, config, [pack_id], "Fantasy")

    assert not (Path(config.stl_out_path) / "Fantasy").exists()


def test_a_category_that_already_existed_is_never_removed(conn, config, monkeypatch):
    pack_id, _ = _seed(conn, config, "Dragon")
    existing = Path(config.stl_out_path) / "Fantasy"
    existing.mkdir(parents=True)
    monkeypatch.setattr(library_moves, "move", lambda *a: (_ for _ in ()).throw(OSError("no")))

    _move(conn, config, [pack_id], "Fantasy")

    assert existing.is_dir()


# --- a batch is not one unit ---


def test_one_pack_failing_does_not_undo_the_others(conn, config, monkeypatch):
    """The deliberate difference from a merge, which rolls back
    wholesale because a half-merged pack is meaningless. Fifty
    recategorizations are fifty independent facts: undoing forty
    successful moves because the forty-first hit a permission error is
    the worse outcome."""
    a, _ = _seed(conn, config, "Alpha")
    b, _ = _seed(conn, config, "Beta")
    c, _ = _seed(conn, config, "Gamma")
    real = library_moves.move
    calls = {"n": 0}

    def flaky(source, target, config_path):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk went away")
        real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", flaky)
    plan, result = _move(conn, config, [a, b, c], "Fantasy")

    assert set(result.moved) == {a, c}
    assert [name for name, _ in result.failed] == ["Beta"]
    assert library_db.get_pack(conn, a)["category"] == "Fantasy"
    assert library_db.get_pack(conn, c)["category"] == "Fantasy"
    assert library_db.get_pack(conn, b)["category"] == UNSORTED_CATEGORY_NAME
    assert (Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME / "Beta" / "model.stl").is_file()
    assert not result.complete


def test_moving_many_packs_at_once(conn, config):
    ids = [_seed(conn, config, f"Pack {i}")[0] for i in range(5)]

    plan, result = _move(conn, config, ids, "Fantasy")

    assert len(result.moved) == 5
    assert result.complete
    assert {p.name for p in (Path(config.stl_out_path) / "Fantasy").iterdir()} == {f"Pack {i}" for i in range(5)}


# --- refusals, worked out before anything moves ---


@pytest.mark.parametrize("name", ["", "   ", "a/b", "..", ".hidden", "_img_", "_orphaned_20260101", "x" * 300])
def test_an_unusable_category_name_refuses_the_whole_request(conn, config, name):
    """A bad category applies to every pack in the request, so there is
    nothing partial to do - unlike a bad pack, which is collected."""
    pack_id, _ = _seed(conn, config, "Dragon")
    with pytest.raises(recategorize.RecategorizeRefused):
        recategorize.plan_recategorize(conn, config, pack_ids=[pack_id], category=name)


def test_a_reserved_name_is_refused_because_reconcile_would_skip_it(conn, config):
    pack_id, _ = _seed(conn, config, "Dragon")
    with pytest.raises(recategorize.RecategorizeRefused, match="reserves"):
        recategorize.plan_recategorize(conn, config, pack_ids=[pack_id], category="_img_")


def test_a_pack_that_is_gone_is_collected_not_raised(conn, config):
    """A selection is assembled by hand across filters and may easily
    hold a pack that has since been merged away."""
    pack_id, _ = _seed(conn, config, "Dragon")

    plan = recategorize.plan_recategorize(conn, config, pack_ids=[pack_id, 999999], category="Fantasy")

    assert [move.pack_id for move in plan.moves] == [pack_id]
    assert plan.refusals == (("pack 999999", "no longer in the library"),)


def test_a_pack_already_in_the_category_is_left_alone(conn, config):
    pack_id, folder = _seed(conn, config, "Dragon", category="Fantasy")

    plan, result = _move(conn, config, [pack_id], "Fantasy")

    assert plan.already_there == ("Dragon",)
    assert plan.moves == ()
    assert result.moved == ()
    assert (folder / "model.stl").is_file()


def test_a_name_already_taken_in_the_destination_is_refused(conn, config):
    """packs.stl_out_path is UNIQUE and two folders cannot share a name.
    Refusing is the honest answer; silently renaming would put a pack
    somewhere its owner did not ask for."""
    pack_id, folder = _seed(conn, config, "Dragon")
    (Path(config.stl_out_path) / "Fantasy" / "Dragon").mkdir(parents=True)

    plan, result = _move(conn, config, [pack_id], "Fantasy")

    assert plan.moves == ()
    assert "already in Fantasy" in plan.refusals[0][1]
    assert (folder / "model.stl").is_file()


def test_two_selected_packs_with_the_same_folder_name_collide_in_the_plan(conn, config):
    """Caught while planning, not at the second rename - by then the
    first one has already moved."""
    a, _ = _seed(conn, config, "Dragon", category="Fantasy")
    b, folder_b = _seed(conn, config, "Dragon", category="Games")

    plan = recategorize.plan_recategorize(conn, config, pack_ids=[a, b], category="Miniatures")

    assert [move.display_name for move in plan.moves] == ["Dragon"]
    assert len(plan.refusals) == 1
    assert "already takes the name" in plan.refusals[0][1]


def test_a_row_at_the_wrong_depth_is_refused(conn, config):
    """The depth guard is what stops this moving a whole CATEGORY -
    paths.pack_folder_within_library, the same check Delete Pack and the
    merge make."""
    pack_id, _ = _seed(conn, config, "Dragon")
    conn.execute(
        "UPDATE packs SET stl_out_path = ? WHERE id = ?",
        (str(Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME), pack_id),
    )
    conn.commit()

    plan = recategorize.plan_recategorize(conn, config, pack_ids=[pack_id], category="Fantasy")

    assert plan.moves == ()
    assert "levels below its library's root" in plan.refusals[0][1]


def test_a_pack_whose_folder_is_gone_is_refused(conn, config):
    import shutil

    pack_id, folder = _seed(conn, config, "Dragon")
    shutil.rmtree(folder)

    plan = recategorize.plan_recategorize(conn, config, pack_ids=[pack_id], category="Fantasy")

    assert plan.moves == ()
    assert plan.refusals[0][1] == "its folder is not on disk"


def test_a_new_category_is_announced_before_it_is_created(conn, config):
    pack_id, _ = _seed(conn, config, "Dragon")

    plan = recategorize.plan_recategorize(conn, config, pack_ids=[pack_id], category="Brand New")

    assert plan.category_is_new
    assert not (Path(config.stl_out_path) / "Brand New").exists()


# --- what the rest of the library sees afterwards ---


def test_the_moved_pack_is_findable_by_its_new_category(conn, config):
    pack_id, _ = _seed(conn, config, "Dragon")

    _move(conn, config, [pack_id], "Fantasy")

    assert library_db.search_packs(conn, categories=["Fantasy"])[1] == 1
    assert library_db.search_packs(conn, categories=[UNSORTED_CATEGORY_NAME])[1] == 0
    assert library_db.list_categories(conn) == ["Fantasy"]


def test_reconcile_sees_no_change_at_all_after_a_move(conn, config):
    """The point of the whole rule, stated as the outcome: reconcile is
    never the thing that discovers a move."""
    from omnichest3d.execution.reconcile import reconcile_library

    pack_id, _ = _seed(conn, config, "Dragon")
    (Path(config.stl_out_path) / "Fantasy").mkdir(parents=True)
    _move(conn, config, [pack_id], "Fantasy")
    conn.commit()

    report = reconcile_library(config)

    assert report.missing_on_disk == []
    assert report.adopted == []


# --- a move to another disk the server was stopped in ---


class _Cut(BaseException):
    """What a restart is to the move: nothing in it catches this."""


def _cut(*_args, **_kwargs):
    raise _Cut


@pytest.mark.parametrize("at", ["copying", "the copy whole", "named", "removing"])
def test_a_pack_cut_off_on_its_way_to_another_disk_stays_one_pack(conn, config, monkeypatch, at):
    """Change category… where the share keeps the pack on another disk. A
    hidden copy stayed for good, or the pack was there twice, the old one
    short of the models whose files had gone."""
    files = ("a.stl", "b.stl", "c.stl")
    pack_id, folder = _seed(conn, config, "Sun", category="Lamps", models=files)
    for name in files:
        (folder / name).write_bytes(f"solid {name}".encode())
    reconcile_library(config)
    library_db.add_tag_to_packs(conn, [pack_id], "Bright", user_id=None)
    models = {m["id"]: m["relative_path"] for m in library_db.list_models(conn, pack_id)}
    target = config.stl_out_path / "Fantasy" / "Sun"
    real_rename, real_copy = os.rename, library_moves.copying.copy_file

    def rename(source, to, *args, **kwargs):
        if Path(source) == folder:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        if at == "the copy whole" and Path(source).name.startswith(library_moves.COPYING_PREFIX):
            raise _Cut
        real_rename(source, to, *args, **kwargs)

    def copy_file(source, to):
        if at == "copying" and Path(source).name == "b.stl":
            Path(to).write_bytes(b"so")
            raise _Cut
        return real_copy(source, to)

    def remove(old, new, **_kwargs):
        if at == "removing":
            (old / "a.stl").unlink()
        raise _Cut

    with monkeypatch.context() as patched:
        patched.setattr(os, "rename", rename)
        patched.setattr(library_moves.copying, "copy_file", copy_file)
        patched.setattr(library_moves.deletions, "remove_left_behind", remove)
        # A killed server removes nothing after itself, nor forgets what
        # it wrote down.
        patched.setattr(library_moves, "_remove_copy", lambda hidden: None)
        patched.setattr(Path, "unlink", lambda self, **kwargs: None if self.suffix == ".json" else os.unlink(self))
        with pytest.raises(_Cut):
            _move(conn, config, [pack_id], "Fantasy")
    assert len(list((config.config_path / library_moves.IN_HAND).iterdir())) == 1

    assert len(library_moves.settle(conn, config.config_path)) == 1
    reconcile_library(config)

    here = folder if at in ("copying", "the copy whole") else target
    assert [Path(pack["stl_out_path"]) for pack in library_db.list_packs(conn)] == [here]
    assert {m["id"]: m["relative_path"] for m in library_db.list_models(conn, pack_id)} == models
    assert [tag["name"] for tag in library_db.tags_for_pack(conn, pack_id, user_id=None)] == ["Bright"]
    assert sorted(f.relative_to(config.stl_out_path).as_posix() for f in config.stl_out_path.rglob("*.stl")) == [
        (here / name).relative_to(config.stl_out_path).as_posix() for name in files
    ]
    # The category made for it goes again where the pack did not get there.
    assert (config.stl_out_path / "Fantasy").exists() == (here == target)
    assert list((config.config_path / library_moves.IN_HAND).iterdir()) == []
    assert library_moves.settle(conn, config.config_path) == []


# --- out of a hidden category ---


def test_a_pack_that_leaves_a_hidden_category_stays_hidden_and_the_page_says_so(conn, config):
    nude, _ = _seed(conn, config, "Nude", category="Adult")
    lace, _ = _seed(conn, config, "Lace", category="Adult")
    own, _ = _seed(conn, config, "Secret", category="Toys")
    open_one, _ = _seed(conn, config, "Robot", category="Toys")
    library_db.set_category_hidden(conn, "Adult", hidden=True)
    library_db.set_pack_hidden(conn, [own], hidden=True)

    def says(*pack_ids, category="Fantasy"):
        return recategorize.plan_recategorize(conn, config, pack_ids=pack_ids, category=category).hidden_says

    assert says(nude) == "“Adult” is hidden, so this pack stays hidden from viewers."
    assert says(nude, lace) == "“Adult” is hidden, so these packs stay hidden from viewers."
    assert says(nude, open_one, own) == "“Adult” is hidden, so 1 of these packs stays hidden from viewers."
    # Its own mark goes with a pack, as ever, and says nothing new.
    assert says(open_one, own) == ""

    _move(conn, config, [nude, own, open_one], "Fantasy")

    assert [library_db.get_pack(conn, i)["hidden"] for i in (nude, own, open_one, lace)] == [1, 1, 0, 0]
    assert library_db.list_hidden_categories(conn) == ["Adult"]


def test_between_two_hidden_categories_the_category_goes_on_hiding_it(conn, config):
    nude, _ = _seed(conn, config, "Nude", category="Adult")
    for name in ("Adult", "Private"):
        library_db.set_category_hidden(conn, name, hidden=True)

    plan, _result = _move(conn, config, [nude], "Private")

    assert plan.hidden_says == "" and library_db.get_pack(conn, nude)["hidden"] == 0
    library_db.set_category_hidden(conn, "Private", hidden=False)
    assert library_db.get_visible_pack(conn, nude, include_hidden=False) is not None
