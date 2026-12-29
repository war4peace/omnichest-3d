"""Several categories made one (execution/merge_categories.py).

Each pack moves with its row, as in test_recategorize.py: a folder that
moves without it is read as a new pack, and loses what a person set on
the old one. That the page asks, warns and shows it is
test_webui_merge_categories.py's.
"""

import errno
import json
import os
import threading
from pathlib import Path

import pytest

from tests.unit.test_folder_moves import a_print_at, record_a_print
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import category_folders, library_moves, merge_categories
from omnichest3d.execution.category_folders import ChangeRefused, Unread
from omnichest3d.execution.merge_categories import into, look, merge, settle
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.planning import pack_categories


@pytest.fixture
def config(tmp_path) -> Config:
    for d in ("stl_dl", "stl_tmp", "First", "Second", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "First",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(config):
    connection = library_db.connect(config.database_path)
    library_db.initialize_schema(connection)
    library_folders.sync(connection, config)
    yield connection
    connection.close()


@pytest.fixture
def first(config) -> Path:
    return Path(config.stl_out_path)


@pytest.fixture
def second(config, conn, tmp_path) -> Path:
    library_folders.add(conn, config, str(tmp_path / "Second"), user_id=None)
    return tmp_path / "Second"


def _pack(root: Path, category: str, name: str, files=("a.stl",)) -> Path:
    folder = root / category / name
    folder.mkdir(parents=True)
    for file in files:
        (folder / file).write_bytes(b"solid x")
    return folder


def _where(conn) -> dict[int, str]:
    """Each pack's place, by its id: *First/Lamps/Sun*."""
    return {
        row["id"]: "/".join(row["stl_out_path"].split("/")[-3:])
        for row in conn.execute("SELECT id, stl_out_path FROM packs")
    }


def _ids(conn) -> dict[str, int]:
    return {place: pack_id for pack_id, place in _where(conn).items()}


def _plan(conn, config, names, typed):
    return into(conn, config, look(conn, config, names), typed)


def _merge(conn, config, names, typed, **kwargs):
    return merge(conn, config, _plan(conn, config, names, typed), **kwargs)


def _tags(conn, pack_id) -> list[str]:
    return [row["name"] for row in library_db.tags_for_pack(conn, pack_id, user_id=None)]


def _in_step(conn):
    """Every row's name, category and path say the same, and its folder is
    there."""
    for row in conn.execute("SELECT * FROM packs"):
        path = Path(row["stl_out_path"])
        assert path.is_dir(), path
        assert (row["category"], row["display_name"]) == (path.parent.name, path.name)


# --- what moves ---


def test_two_categories_of_two_libraries_become_one(conn, config, first, second):
    """*Lamps, Lanterns* is in one library and *Lamps* in the other, and
    each pack stays in its own."""
    _pack(first, "Lamps, Lanterns", "Sun")
    _pack(first, "Lamps, Lanterns", "Moon")
    _pack(first, "Toys", "Robot")
    _pack(second, "Lamps", "Star")
    reconcile_library(config)
    ids = _ids(conn)

    result = _merge(conn, config, ["Lamps", "Lamps, Lanterns"], "Illumination")

    assert result.lines() == ["Merged “Lamps” and “Lamps, Lanterns” into “Illumination”: 3 packs moved."]
    assert result.gone == ("Lamps", "Lamps, Lanterns")
    assert _where(conn) == {
        ids["First/Lamps, Lanterns/Sun"]: "First/Illumination/Sun",
        ids["First/Lamps, Lanterns/Moon"]: "First/Illumination/Moon",
        ids["Second/Lamps/Star"]: "Second/Illumination/Star",
        ids["First/Toys/Robot"]: "First/Toys/Robot",
    }
    _in_step(conn)
    assert sorted(os.listdir(first)) == ["Illumination", "Toys"]
    assert os.listdir(second) == ["Illumination"]
    # The same packs, so the next reading finds nothing new and nothing gone.
    before = _where(conn)
    reconcile_library(config)
    assert _where(conn) == before
    assert not (config.config_path / merge_categories.FILENAME).exists()


def test_into_one_of_those_ticked_its_own_packs_stay(conn, config, first):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)

    plan = _plan(conn, config, ["Lamps", "Lanterns"], "Lamps")

    assert (plan.target, plan.joins, plan.moving, plan.packs) == ("Lamps", 1, ("Lanterns",), 1)
    assert merge(conn, config, plan).lines() == ["Merged “Lanterns” into “Lamps”: 1 pack moved."]
    assert set(_where(conn).values()) == {"First/Lamps/Sun", "First/Lamps/Moon"}


def test_a_name_typed_in_other_letters_is_the_category_there_is(conn, config, first, second):
    """Each library's folder keeps its own spelling, and the packs' category
    is their folder's."""
    _pack(first, "École", "Desk")
    _pack(first, "Toys", "Robot")
    _pack(second, "TOYS", "Car")
    _pack(second, "Games", "Dice")
    reconcile_library(config)

    assert _plan(conn, config, ["Toys"], "ÉCOLE").target == "École"
    result = _merge(conn, config, ["Games", "École"], "toys")

    assert result.target in ("Toys", "TOYS")
    assert set(_where(conn).values()) == {
        "First/Toys/Desk", "First/Toys/Robot", "Second/TOYS/Car", "Second/TOYS/Dice",
    }
    _in_step(conn)


def test_unsorted_is_emptied_and_stays(conn, config, first):
    _pack(first, "_UNSORTED", "Sun")
    _pack(first, "_UNSORTED", "Moon")
    (first / "_UNSORTED" / "_orphaned_2026_09_05").mkdir()
    reconcile_library(config)

    result = _merge(conn, config, ["_UNSORTED"], "Lamps", tags={"_UNSORTED"})

    assert result.lines() == ["Merged “_UNSORTED” into “Lamps”: 2 packs moved."]
    assert result.gone == ()
    assert os.listdir(first / "_UNSORTED") == ["_orphaned_2026_09_05"]
    assert _tags(conn, _ids(conn)["First/Lamps/Sun"]) == []


def test_its_empty_folder_stays_too(conn, config, first):
    _pack(first, "_UNSORTED", "Sun")
    reconcile_library(config)

    _merge(conn, config, ["_UNSORTED"], "Lamps")

    assert os.listdir(first / "_UNSORTED") == []


def test_a_folder_not_read_yet_goes_along(conn, config, first):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)
    _pack(first, "Lanterns", "New")

    plan = _plan(conn, config, ["Lamps", "Lanterns"], "Illumination")

    assert (plan.packs, plan.unread) == (2, [Unread(first / "Lanterns" / "New", "Lanterns", "First")])
    assert merge(conn, config, plan).packs == 2
    assert (first / "Illumination" / "New" / "a.stl").is_file()
    assert not (first / "Lanterns").exists()


def test_a_print_kept_in_a_pack_follows_it(conn, config, first):
    pack = _pack(first, "Lamps", "Sun")
    _pack(first, "Illumination", "Sun")
    reconcile_library(config)
    pack_id = _ids(conn)["First/Lamps/Sun"]
    model_id = conn.execute("SELECT id FROM models WHERE pack_id = ?", (pack_id,)).fetchone()[0]
    job = record_a_print(conn, pack / "a.gcode", model_id, pack_id)

    _merge(conn, config, ["Lamps"], "Illumination")

    moved = first / "Illumination" / "Sun (Lamps)" / "a.gcode"
    assert a_print_at(conn, job) == (str(moved), model_id, pack_id)


# --- what it cannot go into ---


def _refusal(conn, config, names, typed) -> str:
    with pytest.raises(ChangeRefused) as refused:
        _plan(conn, config, names, typed)
    return str(refused.value)


@pytest.mark.parametrize("typed, why", [
    ("_unsorted", "“_UNSORTED” is for packs without a category. Type another name."),
    ("  ", "the category name cannot be empty"),
    ("a/b", "the category name cannot contain a slash"),
    ("Notes", "“First” has “Notes”, which is not a folder. Type another name."),
])
def test_a_name_it_cannot_have_is_refused(conn, config, first, typed, why):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    (first / "Notes").write_text("x")
    reconcile_library(config)

    assert _refusal(conn, config, ["Lamps", "Lanterns"], typed) == why


def test_one_category_is_not_merged_into_itself(conn, config, first):
    _pack(first, "Lamps", "Sun")
    reconcile_library(config)

    assert "is the only category selected" in _refusal(conn, config, ["Lamps"], "lamps")


def test_a_category_that_has_gone_is_refused(conn, config, first):
    _pack(first, "Lamps", "Sun")
    reconcile_library(config)

    with pytest.raises(ChangeRefused, match="no category “Lanterns” anymore"):
        look(conn, config, ["Lamps", "Lanterns"])


# --- names that meet ---


def test_a_pack_already_there_keeps_its_name(conn, config, first):
    _pack(first, "Heroes", "Harley Quill")
    for name in ("Harley Quill", "Joker", "Robin"):
        _pack(first, "Sorix3D", name)
    reconcile_library(config)
    ids = _ids(conn)

    plan = _plan(conn, config, ["Sorix3D"], "Heroes")

    assert [(move.pack.name, move.longer) for move in plan.longer] == [("Harley Quill", "Harley Quill (Sorix3D)")]
    result = merge(conn, config, plan)
    assert result.lines() == ["Merged “Sorix3D” into “Heroes”: 3 packs moved, 1 of them with a longer name."]
    assert _where(conn)[ids["First/Heroes/Harley Quill"]] == "First/Heroes/Harley Quill"
    assert _where(conn)[ids["First/Sorix3D/Harley Quill"]] == "First/Heroes/Harley Quill (Sorix3D)"
    _in_step(conn)
    # A person saw it and pressed the button, so the naming rules leave it.
    chosen = dict(conn.execute("SELECT display_name, chosen_name FROM packs").fetchall())
    assert chosen == {
        "Harley Quill": None, "Harley Quill (Sorix3D)": "Harley Quill (Sorix3D)", "Joker": None, "Robin": None,
    }


def test_in_a_new_category_the_larger_one_s_pack_keeps_its_name(conn, config, first):
    """Names are compared as Windows compares them."""
    _pack(first, "A few", "Harley Quill")
    _pack(first, "Many", "HARLEY quill")
    _pack(first, "Many", "Joker")
    reconcile_library(config)

    _merge(conn, config, ["A few", "Many"], "Heroes")

    assert set(_where(conn).values()) == {
        "First/Heroes/HARLEY quill", "First/Heroes/Harley Quill (A few)", "First/Heroes/Joker",
    }


def test_a_pack_s_name_wins_over_a_folder_not_read_yet(conn, config, first):
    _pack(first, "Few", "Sun")
    _pack(first, "Many", "Moon")
    _pack(first, "Many", "Star")
    reconcile_library(config)
    _pack(first, "Many", "Sun")

    _merge(conn, config, ["Few", "Many"], "Lamps")

    assert "First/Lamps/Sun" in _where(conn).values()
    assert (first / "Lamps" / "Sun (Many)").is_dir()


def test_packs_of_two_libraries_do_not_meet(conn, config, first, second):
    _pack(first, "Lamps", "Sun")
    _pack(second, "Lanterns", "Sun")
    reconcile_library(config)

    assert _plan(conn, config, ["Lamps", "Lanterns"], "Illumination").longer == []


def test_a_longer_name_that_is_taken_gets_a_number(conn, config, first):
    _pack(first, "Illumination", "Sun")
    _pack(first, "Illumination", "Sun (Lamps)")
    _pack(first, "Lamps", "Sun")
    reconcile_library(config)

    assert _plan(conn, config, ["Lamps"], "Illumination").longer[0].longer == "Sun (Lamps 2)"


def test_a_name_too_long_for_a_folder_is_cut(conn, config, first):
    name = "é" * 127
    _pack(first, "Illumination", name)
    _pack(first, "Lamps", name)
    reconcile_library(config)

    longer = _plan(conn, config, ["Lamps"], "Illumination").longer[0].longer

    assert longer.endswith("é (Lamps)") and len(longer.encode()) <= 255


def test_a_pack_from_unsorted_is_named_so(conn, config, first):
    _pack(first, "Lamps", "Sun")
    _pack(first, "_UNSORTED", "Sun")
    reconcile_library(config)

    assert _plan(conn, config, ["_UNSORTED"], "Lamps").longer[0].longer == "Sun (Unsorted)"


def test_a_name_recorded_there_is_taken_though_its_folder_is_gone(conn, config, first):
    gone = _pack(first, "Illumination", "Sun")
    _pack(first, "Illumination", "Moon")
    _pack(first, "Lamps", "Sun")
    reconcile_library(config)
    (gone / "a.stl").unlink()
    gone.rmdir()

    result = _merge(conn, config, ["Lamps"], "Illumination")

    assert result.packs == 1
    assert "First/Illumination/Sun (Lamps)" in _where(conn).values()


# --- the old names, kept as tags ---


def test_each_category_s_name_is_kept_as_a_tag_where_it_was_ticked(conn, config, first):
    with conn:
        user = conn.execute(
            "INSERT INTO users (display_name, role, created_at, password_hash) VALUES ('ann', 'admin', '', '')"
        ).lastrowid
    _pack(first, "Lamps, Lanterns", "Sun")
    _pack(first, "Gambrel", "Ghost Raven")
    reconcile_library(config)
    ids = _ids(conn)

    _merge(conn, config, ["Gambrel", "Lamps, Lanterns"], "All", tags={"Lamps, Lanterns"}, user_id=user)

    assert _tags(conn, ids["First/Lamps, Lanterns/Sun"]) == ["Lamps, Lanterns"]
    assert _tags(conn, ids["First/Gambrel/Ghost Raven"]) == []


def test_a_name_longer_than_a_tag_can_be_has_none(conn, config, first):
    name = "L" * 65
    _pack(first, name, "Sun")
    _pack(first, "Lamps", "Moon")
    reconcile_library(config)

    plan = _plan(conn, config, [name, "Lamps"], "All")

    assert {source.name: source.tag for source in plan.sources} == {name: None, "Lamps": "Lamps"}
    assert merge(conn, config, plan, tags={name, "Lamps"}).packs == 2


# --- hidden wins ---


def test_hidden_if_any_of_them_was(conn, config, first):
    _pack(first, "Adult", "Sun")
    _pack(first, "Lamps", "Moon")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Adult", hidden=True)

    _merge(conn, config, ["Adult", "Lamps"], "Illumination")

    assert library_db.list_hidden_categories(conn) == ["Illumination"]


def test_a_hidden_name_with_no_packs_counts(conn, config, first):
    _pack(first, "Lamps", "Moon")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Empty", hidden=True)

    result = _merge(conn, config, ["Empty", "Lamps"], "Illumination")

    assert result.gone == ("Empty", "Lamps")
    assert library_db.list_hidden_categories(conn) == ["Illumination"]


def test_unsorted_keeps_its_own_hidden_mark(conn, config, first):
    _pack(first, "_UNSORTED", "Sun")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "_UNSORTED", hidden=True)

    _merge(conn, config, ["_UNSORTED"], "Lamps")

    assert library_db.list_hidden_categories(conn) == ["_UNSORTED", "Lamps"]


# --- the Import page's choices ---


def _choose(config, unit_id, category):
    pack_categories.set_for(config.config_path, unit_id=unit_id, category=category, source_name=f"{unit_id}.zip")


def test_a_waiting_choice_of_a_category_now_gone_is_cleared(conn, config, first):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)
    _choose(config, "Download", "Lamps")

    plan = _plan(conn, config, ["Lamps", "Lanterns"], "Illumination")
    result = merge(conn, config, plan)

    assert plan.waiting == result.cleared == ("Download.zip",)
    assert pack_categories.load(config.config_path) == {}


# --- what cannot be written stays ---


def test_a_library_that_cannot_be_written_keeps_its_packs(conn, config, first, second, monkeypatch):
    _pack(first, "Lamps", "Sun")
    _pack(second, "Lamps", "Star")
    _pack(second, "Lanterns", "Moon")
    reconcile_library(config)
    _choose(config, "Download", "Lamps")
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: not str(path).startswith(str(second)) and real(path, mode))

    plan = _plan(conn, config, ["Lamps", "Lanterns"], "Illumination")
    result = merge(conn, config, plan)

    assert plan.stays == ("“Second” cannot be written now, so its 2 packs stay in “Lamps” and “Lanterns”.",)
    assert (plan.packs, plan.waiting) == (1, ())
    assert result.lines() == [
        "Merged “Lamps” and “Lanterns” into “Illumination”: 1 pack moved.", plan.stays[0],
    ]
    assert result.gone == () and pack_categories.load(config.config_path) == {"Download": "Lamps"}


def test_a_library_s_packs_in_the_category_merged_into_are_no_warning(conn, config, first, second, monkeypatch):
    _pack(first, "Lamps", "Sun")
    _pack(second, "Illumination", "Star")
    reconcile_library(config)
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: not str(path).startswith(str(second)) and real(path, mode))

    assert _plan(conn, config, ["Lamps"], "Illumination").stays == ()


def test_one_pack_that_cannot_be_changed_or_is_not_there_stays(conn, config, first, monkeypatch):
    locked = _pack(first, "Lamps", "Locked")
    gone = _pack(first, "Lamps", "Gone")
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)
    (gone / "a.stl").unlink()
    gone.rmdir()
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: Path(path) != locked and real(path, mode))

    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination")

    assert result.lines() == [
        "Merged “Lamps” and “Lanterns” into “Illumination”: 2 packs moved.",
        "“Gone” stays in “Lamps”: its folder is not there.",
        "“Locked” stays in “Lamps”: its folder cannot be changed now.",
    ]
    assert result.gone == ("Lanterns",)
    assert (first / "Lamps" / "Locked").is_dir()


def test_the_folder_merged_into_cannot_be_changed(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Illumination", "Star")
    reconcile_library(config)
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: Path(path) != first / "Illumination" and real(path, mode))

    plan = _plan(conn, config, ["Lamps"], "Illumination")

    assert plan.stays == ("“Illumination” in “First” cannot be changed now, so its 1 pack stays in “Lamps”.",)
    assert not plan.can_go


def test_files_that_are_no_pack_keep_the_old_folder(conn, config, first):
    _pack(first, "Lamps", "Sun")
    (first / "Lamps" / "notes.txt").write_text("x")
    reconcile_library(config)
    _pack(first, "Illumination", "Star")
    reconcile_library(config)

    result = _merge(conn, config, ["Lamps"], "Illumination")

    assert result.lines()[1:] == ["“First” still has a folder “Lamps”, with what is no pack in it."]
    assert (first / "Lamps" / "notes.txt").is_file()


# --- one that fails, and Stop ---


def test_a_row_that_refuses_puts_its_folder_back_and_the_rest_go_on(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Moon")
    _pack(first, "Lamps", "Sun")
    _pack(first, "Illumination", "Star")
    reconcile_library(config)
    before = _ids(conn)
    real = library_db.pack_joins_category

    def refuse(conn, pack_id, **kwargs):
        if pack_id == before["First/Lamps/Moon"]:
            raise RuntimeError("no")
        real(conn, pack_id, **kwargs)

    monkeypatch.setattr(library_db, "pack_joins_category", refuse)

    result = _merge(conn, config, ["Lamps"], "Illumination")

    assert result.lines()[1:] == ["“Moon” could not be recorded (no), so it stays in “Lamps”."]
    assert set(_where(conn).values()) == {
        "First/Lamps/Moon", "First/Illumination/Sun", "First/Illumination/Star",
    }
    _in_step(conn)
    assert not (config.config_path / merge_categories.FILENAME).exists()


def test_a_category_made_for_packs_that_all_failed_is_removed(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)

    def refuse(source, target, config_path):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(library_moves, "move", refuse)

    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination")

    assert result.lines()[0] == "No pack moved to “Illumination”."
    assert len(result.lines()) == 3
    assert not (first / "Illumination").exists()


def test_stop_waits_for_the_pack_in_hand(conn, config, first, monkeypatch):
    for name in ("A", "B", "C"):
        _pack(first, "Lamps", name)
    _pack(first, "Lanterns", "D")
    reconcile_library(config)
    cancel, seen = threading.Event(), []
    real = library_moves.move

    def move(source, target, config_path):
        if source.name == "B":
            cancel.set()
        real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", move)

    result = _merge(
        conn, config, ["Lamps", "Lanterns"], "Illumination", cancel=cancel, on_progress=lambda *at: seen.append(at)
    )

    assert result.lines() == [
        "Stopped. 2 of 4 packs moved to “Illumination”. The rest are where they were."
    ]
    assert set(_where(conn).values()) == {
        "First/Illumination/A", "First/Illumination/B", "First/Lamps/C", "First/Lanterns/D",
    }
    _in_step(conn)
    assert seen == [(0, 4), (1, 4), (2, 4), (2, 4)]


# --- another disk of the share, and a server cut off ---


def _across_disks(monkeypatch, *packs):
    """A rename of any of `packs` fails as one between two disks does."""
    real = os.rename

    def rename(source, target, *args, **kwargs):
        if Path(source).name in packs:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename)


def test_a_pack_on_another_disk_is_copied_and_then_removed(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Sun", files=("a.stl", "b.stl"))
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)
    _across_disks(monkeypatch, "Sun")

    assert _merge(conn, config, ["Lamps", "Lanterns"], "Illumination").packs == 2

    assert sorted(os.listdir(first / "Illumination")) == ["Moon", "Sun"]
    assert sorted(os.listdir(first / "Illumination" / "Sun")) == ["a.stl", "b.stl"]
    assert os.listdir(first) == ["Illumination"]
    _in_step(conn)


def test_a_copy_that_fails_leaves_the_pack_where_it_was(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Sun", files=("a.stl", "b.stl"))
    _pack(first, "Illumination", "Star")
    reconcile_library(config)
    _across_disks(monkeypatch, "Sun")
    real = library_moves.copying.copy_tree

    def half(source, target):
        real(source, target)
        (Path(target) / "b.stl").unlink()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(library_moves.copying, "copy_tree", half)

    result = _merge(conn, config, ["Lamps"], "Illumination")

    assert "stays in “Lamps”" in result.lines()[1]
    assert sorted(os.listdir(first / "Lamps" / "Sun")) == ["a.stl", "b.stl"]
    assert os.listdir(first / "Illumination") == ["Star"]
    _in_step(conn)


class _Cut(BaseException):
    """The server, killed here."""


def test_cut_off_between_the_folder_and_the_row_the_row_follows_at_the_start(conn, config, first, monkeypatch):
    _pack(first, "Illumination", "Sun")
    _pack(first, "Lamps", "Moon")
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Dawn")
    reconcile_library(config)
    ids = _ids(conn)
    library_db.set_category_hidden(conn, "Lamps", hidden=True)
    real = library_db.pack_joins_category

    def cut(conn, pack_id, **kwargs):
        if pack_id == ids["First/Lamps/Sun"]:
            raise _Cut
        real(conn, pack_id, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(library_db, "pack_joins_category", cut)
        with pytest.raises(_Cut):
            _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", tags={"Lamps"})
    in_hand = json.loads((config.config_path / merge_categories.FILENAME).read_text())["begun"]
    assert [entry["longer"] for entry in in_hand] == ["Sun (Lamps)"]

    finished = settle(conn, config)

    assert len(finished) == 1
    assert _where(conn) == {
        ids["First/Illumination/Sun"]: "First/Illumination/Sun",
        ids["First/Lamps/Moon"]: "First/Illumination/Moon",
        ids["First/Lamps/Sun"]: "First/Illumination/Sun (Lamps)",
        # Nothing goes on by itself.
        ids["First/Lanterns/Dawn"]: "First/Lanterns/Dawn",
    }
    _in_step(conn)
    assert _tags(conn, ids["First/Lamps/Sun"]) == ["Lamps"]
    assert library_db.list_hidden_categories(conn) == ["Illumination"]
    assert not (first / "Lamps").exists()
    assert not (config.config_path / merge_categories.FILENAME).exists()
    assert settle(conn, config) == []


@pytest.mark.parametrize("at", ["remove_emptied", "clear_choices"])
def test_cut_off_after_the_last_pack_the_rest_is_done_at_the_start(conn, config, first, second, monkeypatch, at):
    """The old categories' empty folders stayed, the hidden mark with no
    pack under it, and the choice that a later run would have filed into
    a new folder of the old name."""
    _pack(first, "Lamps", "Sun")
    _pack(second, "Lamps", "Star")
    _pack(first, "Lanterns", "Dawn")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Lamps", hidden=True)
    _choose(config, "Download", "Lamps")

    with monkeypatch.context() as patched:
        patched.setattr(category_folders, at, lambda *_args: (_ for _ in ()).throw(_Cut))
        with pytest.raises(_Cut):
            _merge(conn, config, ["Lamps", "Lanterns"], "Illumination")
    assert set(_where(conn).values()) == {
        "First/Illumination/Sun", "Second/Illumination/Star", "First/Illumination/Dawn",
    }

    assert settle(conn, config) == ["the merge of Lamps, Lanterns into Illumination"]

    assert os.listdir(first) == ["Illumination"] and os.listdir(second) == ["Illumination"]
    assert library_db.list_hidden_categories(conn) == ["Illumination"]
    assert pack_categories.load(config.config_path) == {}
    _in_step(conn)
    assert not (config.config_path / merge_categories.FILENAME).exists()
    assert settle(conn, config) == []


def test_cut_off_while_copying_the_pack_is_whole_in_its_old_place(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Sun", files=("a.stl", "b.stl"))
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)
    before = _where(conn)
    with monkeypatch.context() as patched:
        _across_disks(patched, "Sun")

        def half(source, target):
            Path(target).mkdir()
            (Path(target) / "a.stl").write_bytes(b"so")
            raise _Cut

        patched.setattr(library_moves.copying, "copy_tree", half)
        # A killed server removes nothing after itself.
        patched.setattr(library_moves, "_remove_copy", lambda hidden: None)
        with pytest.raises(_Cut):
            _merge(conn, config, ["Lamps", "Lanterns"], "Illumination")
    assert os.listdir(first / "Illumination")[0].startswith(library_moves.COPYING_PREFIX)

    # The next start: the files of the copy, then the pack in hand
    # (webui/resume.settle_moves).
    assert len(library_moves.settle(conn, config.config_path)) == 1
    assert settle(conn, config) == []

    assert _where(conn) == before
    _in_step(conn)
    assert sorted(os.listdir(first)) == ["Lamps", "Lanterns"]
    assert sorted(os.listdir(first / "Lamps" / "Sun")) == ["a.stl", "b.stl"]


def test_cut_off_while_the_copied_pack_is_removed_the_rest_of_it_goes(conn, config, first, monkeypatch):
    _pack(first, "Lamps", "Sun", files=("a.stl", "b.stl"))
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)

    def cut(old, new, **_kwargs):
        (old / "a.stl").unlink()
        raise _Cut

    with monkeypatch.context() as patched:
        _across_disks(patched, "Sun")
        patched.setattr(library_moves.deletions, "remove_left_behind", cut)
        with pytest.raises(_Cut):
            _merge(conn, config, ["Lamps", "Lanterns"], "Illumination")

    assert len(settle(conn, config)) == 1

    assert set(_where(conn).values()) == {"First/Illumination/Sun", "First/Lanterns/Moon"}
    assert sorted(os.listdir(first / "Illumination" / "Sun")) == ["a.stl", "b.stl"]
    assert not (first / "Lamps").exists()


def test_a_library_that_is_not_there_is_settled_at_a_later_start(conn, config, first, tmp_path, monkeypatch):
    _pack(first, "Lamps", "Sun")
    _pack(first, "Illumination", "Star")
    reconcile_library(config)

    def cut(*_args, **_kwargs):
        raise _Cut

    with monkeypatch.context() as patched:
        patched.setattr(library_db, "pack_joins_category", cut)
        with pytest.raises(_Cut):
            _merge(conn, config, ["Lamps"], "Illumination")
    first.rename(tmp_path / "away")

    assert settle(conn, config) == []
    (tmp_path / "away").rename(first)
    assert len(settle(conn, config)) == 1

    _in_step(conn)


def test_a_file_that_is_not_its_own_is_ignored(conn, config):
    path = config.config_path / merge_categories.FILENAME
    for text in ("not json", '{"begun": [3, {"pack": 1}]}', '{"begun": 3}', "[]"):
        path.write_text(text)
        assert settle(conn, config) == []
