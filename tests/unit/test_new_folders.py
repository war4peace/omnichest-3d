"""Folders on a share that are no pack yet, made packs with the rename or
the merge that took them along (execution/new_folders.py).

What a reading makes of a folder is test_reconcile.py's and
test_moved_packs.py's. Here: that only the folders ticked are read, that
each comes out as *Refresh library* leaves one, and what is left when it
cannot be.
"""

import threading
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.test_merge_categories import (  # noqa: F401 - fixtures
    _ids,
    _in_step,
    _merge,
    _pack,
    _plan,
    _tags,
    config,
    conn,
    first,
    second,
)
from omnichest3d import library_db
from omnichest3d.execution import content_index, merge_categories, new_folders, reconcile, rename_category
from omnichest3d.execution.reconcile import reconcile_library


@pytest.fixture
def lamps(conn, config, first) -> Path:  # noqa: F811
    """Two categories read, and a folder in one that has not been."""
    _pack(first, "Lamps", "Sun")
    _pack(first, "Lanterns", "Moon")
    reconcile_library(config)
    new = _pack(first, "Lanterns", "New", ("a.stl", "b.stl"))
    Image.new("RGB", (64, 64), "red").save(new / "New.png")
    return new


def _pack_row(conn, place):  # noqa: F811
    return library_db.get_pack(conn, _ids(conn)[place])


# --- what a ticked folder becomes ---


def test_a_ticked_folder_becomes_a_pack_as_a_refresh_makes_one(conn, config, first, lamps):  # noqa: F811
    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps}, tags={"Lanterns"})

    pack = _pack_row(conn, "First/Illumination/New")
    assert [row["relative_path"] for row in library_db.list_models(conn, pack["id"])] == ["a.stl", "b.stl"]
    assert pack["files_indexed_at"] is not None
    assert set(library_db.pack_file_stamps(conn, pack["id"])) >= {"a.stl", "b.stl"}
    cover = library_db.get_pack_cover(conn, pack["id"])
    assert cover["relative_path"] == "New.png" and cover["generated_at"] is not None
    assert _tags(conn, pack["id"]) == ["Lanterns"]
    assert pack["chosen_name"] is None
    assert result.lines() == [
        "Merged “Lamps” and “Lanterns” into “Illumination”: 2 packs moved.",
        "Added “New” to “First”.",
    ]
    _in_step(conn)


def test_one_unticked_moves_and_waits(conn, config, first, lamps):  # noqa: F811
    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination")
    assert (first / "Illumination" / "New" / "a.stl").is_file()
    assert "First/Illumination/New" not in _ids(conn)
    assert len(result.lines()) == 1


def test_nothing_else_is_read(conn, config, first, lamps):  # noqa: F811
    """A reading of the library is an admin's to press: another new folder,
    a pack changed by hand and one gone stay as the last one left them."""
    _pack(first, "Toys", "Train")
    _pack(first, "Toys", "Boat")
    reconcile_library(config)
    _pack(first, "Toys", "Plane")
    (first / "Toys" / "Train" / "b.stl").write_bytes(b"solid y")
    (first / "Toys" / "Boat" / "a.stl").unlink()
    (first / "Toys" / "Boat").rmdir()
    conn.execute("DELETE FROM packs WHERE display_name = 'New'")
    conn.commit()

    _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps})

    ids = _ids(conn)
    assert "First/Illumination/New" in ids and "First/Toys/Plane" not in ids
    assert len(library_db.list_models(conn, ids["First/Toys/Train"])) == 1
    assert library_db.get_pack(conn, ids["First/Toys/Boat"])["missing_since"] is None


def test_a_longer_name_is_the_one_chosen_for_it(conn, config, first, lamps):  # noqa: F811
    _pack(first, "Lamps", "New", ("other.stl",))
    reconcile_library(config)
    conn.execute("DELETE FROM packs WHERE stl_out_path = ?", (str(lamps),))
    conn.commit()

    _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps})

    assert _pack_row(conn, "First/Illumination/New (Lanterns)")["chosen_name"] == "New (Lanterns)"
    _in_step(conn)


def test_a_pack_moved_there_by_hand_keeps_what_it_had(conn, config, first):  # noqa: F811
    """As a refresh tells it: its model files are those of a pack whose
    folder is gone."""
    old = _pack(first, "Toys", "Train", ("wagon.stl", "engine.stl"))
    _pack(first, "Lamps", "Sun")
    reconcile_library(config)
    pack_id = _ids(conn)["First/Toys/Train"]
    library_db.add_tag_to_packs(conn, [pack_id], "Christmas", user_id=None)
    new = first / "Lamps" / "Express"
    old.rename(new)

    found = rename_category.look(conn, config, "Lamps")
    rename_category.rename(conn, config, found, "Light", add={new})

    assert _ids(conn)["First/Light/Express"] == pack_id
    assert _tags(conn, pack_id) == ["Christmas"]


def test_a_rename_adds_those_of_every_library(conn, config, first, second):  # noqa: F811
    _pack(first, "Lamps", "Sun")
    _pack(second, "Lamps", "Star")
    reconcile_library(config)
    new = [_pack(first, "Lamps", "One", ("1.stl",)), _pack(second, "Lamps", "Two", ("2.stl",))]
    told = []

    found = rename_category.look(conn, config, "Lamps")
    result = rename_category.rename(
        conn, config, found, "Light", add=set(new), on_progress=lambda done, total: told.append((done, total))
    )

    assert set(_ids(conn)) == {"First/Light/Sun", "First/Light/One", "Second/Light/Star", "Second/Light/Two"}
    assert result.lines() == [
        "Renamed “Lamps” to “Light”: 2 packs moved.",
        "Added “One” to “First”.",
        "Added “Two” to “Second”.",
    ]
    assert told[-1] == (4, 4) and (2, 4) in told


def test_its_print_files_are_read(conn, config, first, lamps, monkeypatch):  # noqa: F811
    read = []
    (lamps / "plate.gcode").write_text("; generated by PrusaSlicer 2.9.6\nG28\n")
    monkeypatch.setattr(
        new_folders.print_archive, "read_print_files", lambda _config, files, **_more: read.extend(files)
    )
    _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps})
    assert read == [first / "Illumination" / "New" / "plate.gcode"]


# --- what is left when it cannot be ---


def test_stop_before_it_moves_leaves_it_where_it_was(conn, config, first, lamps):  # noqa: F811
    stop = threading.Event()

    def after_the_last_move(done, total):
        if done == 2:
            stop.set()

    result = _merge(
        conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps}, cancel=stop, on_progress=after_the_last_move
    )

    assert lamps.is_dir() and "First/Illumination/New" not in _ids(conn)
    assert result.lines() == ["Stopped. 2 of 2 packs moved to “Illumination”. “New” is where it was."]


def test_stop_before_it_is_read_says_so(conn, config, first, lamps):  # noqa: F811
    stop = threading.Event()
    stop.set()
    one = new_folders.NewFolder(1, lamps)
    assert new_folders.add(conn, config, [one], cancel=stop).lines() == [
        "“New” is not in the library yet. Refresh library on the Libraries page adds it."
    ]
    assert new_folders.add(conn, config, [one, replace(one, path=lamps.with_name("Newer"))], cancel=stop).lines() == [
        "“New” and “Newer” are not in the library yet. Refresh library on the Libraries page adds them."
    ]


def test_stop_while_it_is_read_keeps_it_and_a_refresh_reads_the_rest(
    conn, config, first, lamps, monkeypatch  # noqa: F811
):
    stop = threading.Event()
    really = content_index._read_as_seen

    def then_stop(*args):
        stop.set()
        return really(*args)

    monkeypatch.setattr(content_index, "_read_as_seen", then_stop)
    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps}, cancel=stop)

    pack = _pack_row(conn, "First/Illumination/New")
    assert pack["files_indexed_at"] is None
    assert result.lines()[1:] == [
        "Added “New” to “First”.",
        "Not all of “New” was read. Refresh library on the Libraries page reads the rest.",
    ]

    content_index.index_library(config)
    reconcile_library(config)
    assert library_db.get_pack(conn, pack["id"])["files_indexed_at"] is not None
    assert library_db.get_pack_cover(conn, pack["id"])["relative_path"] == "New.png"


@pytest.mark.parametrize("what", ["reconcile_library", "read_pack_again"])
def test_a_reading_that_fails_leaves_the_merge_done(conn, config, first, lamps, monkeypatch, what):  # noqa: F811
    def fails(*_args, **_kwargs):
        raise OSError("the share went away")

    monkeypatch.setattr(reconcile, what, fails)
    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps})

    assert result.packs == 2
    assert {"First/Illumination/Sun", "First/Illumination/Moon"} <= set(_ids(conn))
    assert result.lines()[-1] == (
        "“New” could not be added. The Logs page says why."
        if what == "reconcile_library"
        else "Not all of “New” was read. Refresh library on the Libraries page reads the rest."
    )


def test_a_folder_with_only_what_a_mac_leaves_is_no_pack(conn, config, first, lamps):  # noqa: F811
    for path in lamps.iterdir():
        path.unlink()
    (lamps / ".DS_Store").write_bytes(b"x")
    result = _merge(conn, config, ["Lamps", "Lanterns"], "Illumination", add={lamps})
    assert "First/Illumination/New" not in _ids(conn)
    assert result.lines()[-1] == "“New” could not be added. The Logs page says why."


def test_a_folder_that_could_not_move_is_not_added(conn, config, first, lamps, monkeypatch):  # noqa: F811
    really = merge_categories.library_moves.move

    def not_the_new_one(source, target, config_path):
        if source.name == "New":
            raise OSError(13, "Permission denied")
        return really(source, target, config_path)

    plan = _plan(conn, config, ["Lamps", "Lanterns"], "Illumination")
    monkeypatch.setattr(merge_categories.library_moves, "move", not_the_new_one)
    result = merge_categories.merge(conn, config, plan, add={lamps})

    assert result.added == new_folders.Added()
    assert any(line.startswith("“New” could not be moved") for line in result.lines())
