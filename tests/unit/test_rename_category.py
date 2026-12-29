"""A category given another name (execution/rename_category.py).

The folder and the rows of its packs change together, as in
test_recategorize.py: a folder that moves without its rows is read as new
packs, and loses what a person set on the old ones. That the page asks,
warns and shows it is test_webui_rename_category.py's.
"""

import json
import os
from pathlib import Path

import pytest

from tests.unit.test_folder_moves import a_print_at, record_a_print
from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import rename_category
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.category_folders import Unread
from omnichest3d.execution.rename_category import RenameRefused, look, new_name, rename, settle
from omnichest3d.planning import pack_categories, pack_sets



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


def _rows(conn) -> dict[str, tuple[str, str]]:
    return {
        row["display_name"]: (row["category"], row["stl_out_path"])
        for row in conn.execute("SELECT display_name, category, stl_out_path FROM packs")
    }


def _rename(conn, config, old, new, **kwargs):
    found = look(conn, config, old)
    return rename(conn, config, found, new_name(found, new), **kwargs)


def _refusal(conn, config, old, new) -> str:
    with pytest.raises(RenameRefused) as refused:
        new_name(look(conn, config, old), new)
    return str(refused.value)


# --- the folder and the rows, together ---


def test_every_library_that_has_it_takes_the_new_name(conn, config, first, second):
    _pack(first, "Military", "Tank")
    _pack(first, "Military", "Jeep")
    _pack(first, "Toys", "Robot")
    _pack(second, "Military", "Plane")
    reconcile_library(config)
    ids = {row["display_name"]: row["id"] for row in conn.execute("SELECT id, display_name FROM packs")}

    result = _rename(conn, config, "Military", "War")

    assert result.done == (("First", 2), ("Second", 1))
    assert result.stays == ()
    assert result.lines() == ["Renamed “Military” to “War”: 3 packs moved."]
    assert _rows(conn) == {
        "Tank": ("War", str(first / "War" / "Tank")),
        "Jeep": ("War", str(first / "War" / "Jeep")),
        "Plane": ("War", str(second / "War" / "Plane")),
        "Robot": ("Toys", str(first / "Toys" / "Robot")),
    }
    assert (first / "War" / "Tank" / "a.stl").is_file()
    assert not (first / "Military").exists()
    assert not (second / "Military").exists()
    # The same packs, so the next reading finds nothing new and nothing gone.
    reconcile_library(config)
    assert {row["display_name"]: row["id"] for row in conn.execute("SELECT id, display_name FROM packs")} == ids
    assert not (config.config_path / rename_category.FILENAME).exists()


def test_a_print_kept_in_a_pack_follows_it(conn, config, first):
    pack = _pack(first, "Military", "Tank")
    reconcile_library(config)
    pack_id, model_id = conn.execute("SELECT pack_id, id FROM models").fetchone()
    job = record_a_print(conn, pack / "a.gcode", model_id, pack_id)

    _rename(conn, config, "Military", "War")

    assert a_print_at(conn, job) == (str(first / "War" / "Tank" / "a.gcode"), model_id, pack_id)


def test_a_category_whose_name_begins_the_same_is_left_alone(conn, config, first):
    _pack(first, "War", "Tank")
    _pack(first, "War_hammer", "Ork")
    _pack(first, "Warm", "Scarf")
    reconcile_library(config)

    _rename(conn, config, "War", "Military")

    assert {category for category, _path in _rows(conn).values()} == {"Military", "War_hammer", "Warm"}
    assert (first / "War_hammer" / "Ork").is_dir()


def test_only_its_letter_case_can_change(conn, config, first):
    _pack(first, "military", "Tank")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "military", hidden=True)

    _rename(conn, config, "military", "Military")

    assert _rows(conn)["Tank"] == ("Military", str(first / "Military" / "Tank"))
    assert library_db.list_hidden_categories(conn) == ["Military"]


def test_the_folders_go_back_when_the_rows_refuse(conn, config, first, monkeypatch):
    tank = _pack(first, "Military", "Tank")
    reconcile_library(config)

    def refuse(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(library_db, "rename_category", refuse)
    result = _rename(conn, config, "Military", "War")

    assert result.done == ()
    assert result.lines() == [
        "“Military” was not renamed.",
        "“First” could not be recorded (database is locked), so its 1 pack stays in “Military”.",
    ]
    assert (tank / "a.stl").is_file()
    assert not (first / "War").exists()
    assert _rows(conn)["Tank"] == ("Military", str(tank))


def test_a_folder_the_share_refuses_to_rename_stays_and_the_rest_go(conn, config, first, second, monkeypatch):
    _pack(first, "Military", "Tank")
    _pack(second, "Military", "Plane")
    reconcile_library(config)
    really = os.rename

    def only_the_second(source, target):
        if str(source).startswith(str(first)):
            raise PermissionError(13, "Permission denied")
        really(source, target)

    monkeypatch.setattr(os, "rename", only_the_second)
    result = _rename(conn, config, "Military", "War")

    assert result.done == (("Second", 1),)
    (stays,) = result.stays
    assert stays.startswith("“First” could not be changed (permission denied")
    assert stays.endswith("so its 1 pack stays in “Military”.")
    assert _rows(conn) == {
        "Tank": ("Military", str(first / "Military" / "Tank")),
        "Plane": ("War", str(second / "War" / "Plane")),
    }


def test_stop_ends_it_between_two_libraries(conn, config, first, second):
    _pack(first, "Military", "Tank")
    _pack(second, "Military", "Plane")
    reconcile_library(config)

    class AfterTheFirst:
        asked = 0

        def is_set(self):
            self.asked += 1
            return self.asked > 1

    result = _rename(conn, config, "Military", "War", cancel=AfterTheFirst())

    assert result.done == (("First", 1),)
    assert result.stays == ("Stop was pressed before “Second”, so its 1 pack stays in “Military”.",)
    assert _rows(conn)["Plane"] == ("Military", str(second / "Military" / "Plane"))


# --- an Unraid share that holds the folder on two disks ---


def test_another_disks_part_shown_under_the_old_name_is_brought_along(conn, config, first, tmp_path, monkeypatch):
    """The first rename moves one disk's part, and the second's shows then."""
    _pack(first, "Military", "Tank")
    _pack(first, "Military", "Jeep")
    _pack(first, "Military", "Boat", ("a.stl", "b.stl"))
    reconcile_library(config)
    other_disk = tmp_path / "disk2"
    _pack(other_disk, "Military", "Plane")
    _pack(other_disk, "Military", "Boat", ("c.stl",))
    really = os.rename
    shown = []

    def one_disk_at_a_time(source, target):
        really(source, target)
        if Path(source) == first / "Military" and not shown:
            shown.append(True)
            really(other_disk / "Military", first / "Military")

    monkeypatch.setattr(os, "rename", one_disk_at_a_time)
    result = _rename(conn, config, "Military", "War")

    assert (first / "War" / "Plane" / "a.stl").is_file()
    assert {path for _category, path in _rows(conn).values()} == {
        str(first / "War" / name) for name in ("Tank", "Jeep", "Boat")
    }
    # What differs from its counterpart is kept, under the old name, and said.
    assert (first / "Military" / "Boat" / "c.stl").is_file()
    assert result.stays == (
        "“First” still has a folder “Military” with what could not be moved. The Logs page says why.",
    )


def test_a_pack_that_cannot_leave_the_old_folder_keeps_its_row(conn, config, first, tmp_path, monkeypatch):
    _pack(first, "Military", "Tank")
    _pack(first, "Military", "Jeep")
    reconcile_library(config)
    really = os.rename

    def jeep_is_stuck(source, target):
        if Path(source).name == "Jeep":
            raise PermissionError(13, "Permission denied")
        really(source, target)
        if Path(source) == first / "Military":
            (first / "Military").mkdir()
            really(first / "War" / "Jeep", first / "Military" / "Jeep")

    monkeypatch.setattr(os, "rename", jeep_is_stuck)
    result = _rename(conn, config, "Military", "War")

    assert result.done == (("First", 1),)
    assert _rows(conn) == {
        "Tank": ("War", str(first / "War" / "Tank")),
        "Jeep": ("Military", str(first / "Military" / "Jeep")),
    }


# --- hidden wins ---


def test_a_hidden_category_stays_hidden_under_its_new_name(conn, config, first):
    _pack(first, "Adult", "Statue")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Adult", hidden=True)

    assert look(conn, config, "Adult").hidden
    _rename(conn, config, "Adult", "Grown-up")

    assert library_db.list_hidden_categories(conn) == ["Grown-up"]


def test_both_names_are_hidden_while_a_library_keeps_the_old_one(conn, config, first, second):
    _pack(first, "Adult", "Statue")
    _pack(second, "Adult", "Bust")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Adult", hidden=True)
    (second / "Adult").rename(second.parent / "away")

    _rename(conn, config, "Adult", "Grown-up")

    assert library_db.list_hidden_categories(conn) == ["Adult", "Grown-up"]


def test_a_hidden_category_with_nothing_in_it_is_renamed(conn, config):
    library_db.set_category_hidden(conn, "Adult", hidden=True)

    result = _rename(conn, config, "Adult", "Grown-up")

    assert result.lines() == ["Renamed “Adult” to “Grown-up”."]
    assert library_db.list_hidden_categories(conn) == ["Grown-up"]


# --- what the pop-up says before a name is typed ---


def test_folders_not_read_yet_are_named_and_go_along(conn, config, first):
    _pack(first, "Household", "Lamp")
    reconcile_library(config)
    _pack(first, "Household", "Lamp Stand")
    (first / "Household" / ".hidden").mkdir()

    found = look(conn, config, "Household")
    assert found.packs == 1
    assert found.unread == (Unread(first / "Household" / "Lamp Stand", "Household", "First"),)

    rename(conn, config, found, "Home")
    assert (first / "Home" / "Lamp Stand" / "a.stl").is_file()
    assert set(_rows(conn)) == {"Lamp"}


def test_a_library_that_cannot_be_written_is_named_and_keeps_its_packs(conn, config, first, second, monkeypatch):
    _pack(first, "Military", "Tank")
    _pack(second, "Military", "Plane")
    reconcile_library(config)
    really = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: Path(path) != second and really(path, mode))

    found = look(conn, config, "Military")

    assert [part.label for part in found.parts] == ["First"]
    assert found.stays == ("“Second” cannot be written now, so its 1 pack stays in “Military”.",)
    assert found.can_go
    rename(conn, config, found, "War")
    assert _rows(conn)["Plane"] == ("Military", str(second / "Military" / "Plane"))


def test_nothing_can_go_when_no_library_can_be_written(conn, config, first, monkeypatch):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    monkeypatch.setattr(os, "access", lambda _path, _mode: False)

    assert not look(conn, config, "Military").can_go


def test_a_library_set_aside_keeps_its_packs(conn, config, first, second):
    _pack(first, "Military", "Tank")
    _pack(second, "Military", "Plane")
    reconcile_library(config)
    library = next(one for one in library_folders.folders(conn) if one.path == second)
    with conn:
        conn.execute("UPDATE library_folders SET set_aside_at = '2026-12-12' WHERE id = ?", (library.id,))

    assert look(conn, config, "Military").stays == (
        "“Second” is set aside, so its 1 pack stays in “Military”.",
    )


def test_two_spellings_in_one_library_keep_their_names(conn, config, first):
    _pack(first, "Lamps", "Desk")
    _pack(first, "lamps", "Lantern")
    reconcile_library(config)

    found = look(conn, config, "Lamps")

    assert found.stays == ("“First” has it as 2 folders, “Lamps” and “lamps”, so they keep their names.",)
    assert not found.can_go


def test_two_spellings_in_two_libraries_take_the_one_name(conn, config, first, second):
    _pack(first, "Lamps", "Desk")
    _pack(second, "lamps", "Lantern")
    reconcile_library(config)

    _rename(conn, config, "Lamps", "lamps")

    assert {category for category, _path in _rows(conn).values()} == {"lamps"}
    assert (first / "lamps" / "Desk").is_dir()


def test_a_category_that_has_gone_is_refused(conn, config):
    with pytest.raises(RenameRefused, match="There is no category “Military” anymore."):
        look(conn, config, "Military")


# --- the names it cannot have ---


@pytest.mark.parametrize(
    "typed, said",
    [
        ("", "cannot be empty"),
        ("a/b", "cannot contain a slash"),
        (".war", "cannot start with a dot"),
        ("_unsorted", "“_UNSORTED” is for packs without a category. Type another name."),
        ("TOYS", "“Toys” is already a category."),
        ("adult", "“Adult” is already a category."),
        ("ÉCOLE", "“École” is already a category."),
        ("École", "“École” is already a category."),
        ("new folder", "“Second” already has a folder “New Folder”. Type another name."),
    ],
)
def test_a_name_it_cannot_have_is_refused(conn, config, first, second, typed, said):
    _pack(first, "Military", "Tank")
    _pack(first, "Toys", "Robot")
    _pack(first, "École", "Desk")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Adult", hidden=True)
    (second / "New Folder" / "inside").mkdir(parents=True)

    assert said in _refusal(conn, config, "Military", typed)


def test_the_name_it_has_changes_nothing(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)

    assert new_name(look(conn, config, "Military"), " Military ") is None


def test_an_empty_folder_of_that_name_gives_way(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    (first / "War").mkdir()

    _rename(conn, config, "Military", "War")

    assert (first / "War" / "Tank" / "a.stl").is_file()


def test_unsorted_keeps_its_name(conn, config):
    with pytest.raises(RenameRefused, match="keeps its name"):
        look(conn, config, "_UNSORTED")


# --- what waits on the Import page ---


def _choose(config, unit_id, category):
    pack_categories.set_for(config.config_path, unit_id=unit_id, category=category, source_name=f"{unit_id}.zip")


def test_a_choice_naming_it_is_cleared_and_says_so(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    _choose(config, "one", "Military")
    _choose(config, "two", "Toys")
    pack_sets.set_for(config.config_path, unit_id="a", name="Army", source_name="a.zip")
    pack_sets.set_category(config.config_path, name="Army", category="military")

    assert look(conn, config, "Military").waiting == ("one.zip", "Army")
    result = _rename(conn, config, "Military", "War")

    assert result.cleared == ("one.zip", "Army")
    assert pack_categories.load(config.config_path) == {"two": "Toys"}
    assert pack_categories.notes(config.config_path) == {"one": "“Military” is now “War”. Choose a category."}
    assert pack_sets.categories(config.config_path) == {}
    assert pack_sets.category_notes(config.config_path) == {"Army": "“military” is now “War”. Choose a category."}


def test_choosing_a_category_takes_the_note_away(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    _choose(config, "one", "Military")
    _choose(config, "two", "Military")
    pack_sets.set_for(config.config_path, unit_id="a", name="Army", source_name="a.zip")
    pack_sets.set_category(config.config_path, name="Army", category="Military")
    _rename(conn, config, "Military", "War")

    _choose(config, "one", "War")
    _choose(config, "two", "_UNSORTED")
    pack_sets.set_category(config.config_path, name="Army", category="")

    assert pack_categories.load(config.config_path) == {"one": "War"}
    assert pack_categories.notes(config.config_path) == {}
    assert pack_sets.category_notes(config.config_path) == {}


def test_a_note_follows_a_second_rename_and_the_choice_is_back_with_the_old_name(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    _choose(config, "one", "Military")
    _rename(conn, config, "Military", "War")

    _rename(conn, config, "War", "Battle")
    assert pack_categories.notes(config.config_path) == {"one": "“Military” is now “Battle”. Choose a category."}

    _rename(conn, config, "Battle", "Military")
    assert pack_categories.notes(config.config_path) == {}
    assert pack_categories.load(config.config_path) == {"one": "Military"}


def test_a_choice_stays_while_a_library_keeps_the_name(conn, config, first, second, monkeypatch):
    _pack(first, "Military", "Tank")
    _pack(second, "Military", "Plane")
    reconcile_library(config)
    _choose(config, "one", "Military")
    really = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: Path(path) != second and really(path, mode))

    assert look(conn, config, "Military").waiting == ()
    assert _rename(conn, config, "Military", "War").cleared == ()
    assert pack_categories.load(config.config_path) == {"one": "Military"}


def test_a_choice_takes_the_new_spelling(conn, config, first):
    _pack(first, "military", "Tank")
    reconcile_library(config)
    _choose(config, "one", "military")

    _rename(conn, config, "military", "Military")

    assert pack_categories.load(config.config_path) == {"one": "Military"}


# --- a rename a restart cut off ---


def _written_down(config, *entries):
    (config.config_path / rename_category.FILENAME).write_text(json.dumps({"begun": list(entries)}))


def _entry(conn, root, old, new):
    library = next(one for one in library_folders.folders(conn) if one.path == root)
    return {"old": old, "new": new, "folder_id": library.id, "from": str(root / old), "to": str(root / new)}


def test_a_server_cut_off_before_the_rows_finishes_them_at_its_next_start(conn, config, first, second):
    _pack(first, "Military", "Tank")
    _pack(second, "Military", "Plane")
    reconcile_library(config)
    library_db.set_category_hidden(conn, "Military", hidden=True)
    _choose(config, "one", "Military")
    _written_down(config, _entry(conn, first, "Military", "War"), _entry(conn, second, "Military", "War"))
    (first / "Military").rename(first / "War")

    (finished,) = settle(conn, config)

    assert "Military to “War”, 1 pack(s)" in finished
    # The second library was not reached, and is not renamed now.
    assert _rows(conn) == {
        "Tank": ("War", str(first / "War" / "Tank")),
        "Plane": ("Military", str(second / "Military" / "Plane")),
    }
    assert library_db.list_hidden_categories(conn) == ["Military", "War"]
    assert pack_categories.load(config.config_path) == {"one": "Military"}
    assert not (config.config_path / rename_category.FILENAME).exists()


def test_the_choices_are_cleared_when_the_server_stopped_before_them(conn, config, first):
    _pack(first, "War", "Tank")
    reconcile_library(config)
    _choose(config, "one", "Military")
    _written_down(config, _entry(conn, first, "Military", "War"))

    assert settle(conn, config) == []
    assert pack_categories.notes(config.config_path) == {"one": "“Military” is now “War”. Choose a category."}


def test_a_rename_not_begun_is_not_begun_by_the_next_start(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    (first / "War").mkdir()
    _written_down(config, _entry(conn, first, "Military", "War"))

    assert settle(conn, config) == []
    assert _rows(conn)["Tank"] == ("Military", str(first / "Military" / "Tank"))
    assert not (config.config_path / rename_category.FILENAME).exists()


def test_a_share_that_is_not_there_is_asked_again_at_the_next_start(conn, config, first):
    _pack(first, "Military", "Tank")
    reconcile_library(config)
    _written_down(config, _entry(conn, first, "Military", "War"))
    (first / "Military").rename(first.parent / "away")

    assert settle(conn, config) == []
    (first.parent / "away").rename(first / "War")
    assert len(settle(conn, config)) == 1
    assert _rows(conn)["Tank"] == ("War", str(first / "War" / "Tank"))


def test_a_damaged_record_of_a_rename_stops_nothing(conn, config):
    (config.config_path / rename_category.FILENAME).write_text("{not json")

    assert settle(conn, config) == []
