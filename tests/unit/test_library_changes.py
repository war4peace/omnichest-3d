"""The reading of what the watching of a library noticed
(execution/library_changes.py), on real folders, given what the watching
would give it."""

import logging
import shutil
import threading
from pathlib import Path

import pytest
from PIL import Image

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import library_changes, moved_packs, new_folders, thumbnailing
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.library_changes import carried_first, read_changes
from omnichest3d.execution.reconcile import reconcile_library


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "lib", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "lib",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


class Library:
    """A library added, a person's tag on each pack, and a reading of what
    is noticed in it."""

    def __init__(self, config, monkeypatch):
        self.config = config
        self.path = config.stl_out_path
        for number, pack in enumerate(("Animals/Cat", "Animals/Dog", "Cars/Mini")):
            self.put(f"{pack}/body.stl", b"b" * (number + 1))
            self.put(f"{pack}/parts/wheel.stl", b"w" * (number + 10))
        monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
        self.conn = library_db.connect(config.database_path)
        library_db.initialize_schema(self.conn)
        library_folders.sync(self.conn, config)
        self.library = library_folders.folders(self.conn)[0]
        import_mod.run_library_import(
            config, import_mod.ImportTracker(), folder_id=self.library.id,
            start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED,
        )
        for pack in library_db.list_packs(self.conn):
            library_db.add_tag_to_packs(self.conn, [pack["id"]], f"was {pack['display_name']}", user_id=None)
        self.thumbnails = 0

    def put(self, path, data=b"x") -> Path:
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def move(self, old, new):
        (self.path / new).parent.mkdir(parents=True, exist_ok=True)
        (self.path / old).rename(self.path / new)

    def pack(self, path):
        return library_db.find_pack_by_stl_out_path(self.conn, str(self.path / path))

    def tags(self, path):
        return sorted(tag["name"] for tag in library_db.tags_for_pack(self.conn, self.pack(path)["id"], user_id=None))

    def models(self, path):
        return sorted(model["relative_path"] for model in library_db.list_models(self.conn, self.pack(path)["id"]))

    def wheel(self, path):
        models = library_db.list_models(self.conn, self.pack(path)["id"])
        return next(model for model in models if "wheel" in model["relative_path"])

    def read(self, *, moves=(), packs=(), gone=(), cancel=None):
        def full(path):
            return str(self.path / path)

        def started():
            self.thumbnails += 1

        there = {
            str(pack) for category in self.path.iterdir() if category.is_dir()
            for pack in category.iterdir() if pack.is_dir()
        }
        return read_changes(
            self.config,
            self.library,
            moves=[(full(old), full(new)) for old, new in moves],
            packs={full(path) for path in packs},
            gone={full(path) for path in gone},
            there=there,
            tracker=import_mod.ImportTracker(),
            start_thumbnails=started,
            cancel=cancel or threading.Event(),
        )

    def is_in_step(self):
        """A whole reading finds nothing that this one left."""
        result = reconcile_library(self.config, dry_run=True)
        return not (
            result.adopted or result.resynced or result.moved or result.folders_carried or result.folders_carried_in
            or result.failures or result.conflicts or result.missing_on_disk
        )


@pytest.fixture
def lib(config, monkeypatch):
    library = Library(config, monkeypatch)
    yield library
    library.conn.close()


@pytest.fixture
def said(caplog):
    caplog.set_level(logging.INFO)

    def lines():
        found = [
            one.getMessage().removeprefix("Monitoring: ") for one in caplog.records if "Monitoring" in one.getMessage()
        ]
        caplog.clear()
        return found

    return lines


# --- a pack that changed ---


def test_a_pack_that_changed_is_read_as_read_again_reads_it(lib, said):
    (lib.path / "Animals/Cat/body.stl").write_bytes(b"another body")
    (lib.path / "Animals/Cat/parts/wheel.stl").unlink()
    lib.put("Animals/Cat/tail.stl")
    lib.put("Animals/Cat/notes.txt")
    Image.new("RGB", (400, 300), (9, 90, 200)).save(lib.path / "Animals/Cat/Cat.jpg")

    done = lib.read(packs=["Animals/Cat"])

    assert done.finished and done.line == "“lib”: 1 pack changed."
    assert lib.models("Animals/Cat") == ["body.stl", "tail.stl"]
    pack = lib.pack("Animals/Cat")
    assert set(library_db.pack_file_stamps(lib.conn, pack["id"])) == {"body.stl", "tail.stl", "notes.txt", "Cat.jpg"}
    cover = library_db.get_pack_cover(lib.conn, pack["id"])
    assert cover["relative_path"] == "Cat.jpg" and cover["generated_at"] is not None
    assert lib.tags("Animals/Cat") == ["was Cat"]
    assert lib.thumbnails == 1 and lib.is_in_step()
    assert said() == ["in “lib”, “Animals/Cat” was read again: 3 files new, 1 file changed, 1 file missing"]


def test_a_pack_in_which_nothing_changed_says_nothing_and_draws_nothing(lib, said):
    done = lib.read(packs=["Animals/Cat", "Cars/Mini"])

    assert done.finished and not done.anything
    assert done.line == "“lib”: nothing had changed."
    assert said() == [] and lib.thumbnails == 0


def test_only_the_packs_noticed_are_read(lib):
    lib.put("Animals/Cat/tail.stl")
    lib.put("Animals/Dog/tail.stl")
    lib.put("Animals/Bird/wing.stl")

    lib.read(packs=["Animals/Cat"])

    assert "tail.stl" in lib.models("Animals/Cat") and "tail.stl" not in lib.models("Animals/Dog")
    assert lib.pack("Animals/Bird") is None


def test_models_of_a_folder_deleted_from_a_pack_go_at_once(lib):
    shutil.rmtree(lib.path / "Animals/Cat/parts")

    lib.read(packs=["Animals/Cat"])

    assert lib.models("Animals/Cat") == ["body.stl"]


def test_a_cover_chosen_by_hand_stays_and_is_drawn_again(lib):
    picture = lib.path / "Animals/Cat/mine.jpg"
    Image.new("RGB", (400, 300), (9, 90, 200)).save(picture)
    lib.read(packs=["Animals/Cat"])
    pack_id = lib.pack("Animals/Cat")["id"]
    from omnichest3d.execution import covers

    library_db.set_pack_cover(
        lib.conn, pack_id, "mine.jpg", covers.COVER_SOURCE_ADMIN, covers.sha1_of(picture), video_path=None
    )
    covers.render_and_record(lib.conn, pack_id, lib.path / "Animals/Cat")
    before = library_db.get_pack_cover_data(lib.conn, pack_id)
    Image.new("RGB", (400, 300), (200, 9, 9)).save(picture)
    Image.new("RGB", (400, 300), (9, 200, 9)).save(lib.path / "Animals/Cat/Cat.jpg")

    lib.read(packs=["Animals/Cat"])

    cover = library_db.get_pack_cover(lib.conn, pack_id)
    assert (cover["relative_path"], cover["source"]) == ("mine.jpg", covers.COVER_SOURCE_ADMIN)
    assert library_db.get_pack_cover_data(lib.conn, pack_id) not in (None, before)


def test_a_picture_several_packs_hold_does_not_become_a_packs_cover(lib):
    for pack in ("Animals/Cat", "Animals/Dog", "Cars/Mini"):
        Image.new("RGB", (400, 300), (1, 2, 3)).save(lib.path / pack / "vendor.png")
    lib.read(packs=["Animals/Cat", "Animals/Dog", "Cars/Mini"])
    covers = [library_db.get_pack_cover(lib.conn, pack["id"]) for pack in library_db.list_packs(lib.conn)]
    assert covers == [None, None, None]

    lib.put("Animals/Cat/tail.stl")
    lib.read(packs=["Animals/Cat"])

    assert library_db.get_pack_cover(lib.conn, lib.pack("Animals/Cat")["id"]) is None


# --- a new pack ---


def test_a_new_folder_becomes_a_pack_with_its_files_read_and_its_cover(lib, said):
    lib.put("Animals/Bird/wing.stl", b"wing")
    lib.put("Animals/Bird/readme.txt")
    Image.new("RGB", (400, 300), (9, 90, 200)).save(lib.path / "Animals/Bird/Bird.jpg")

    done = lib.read(packs=["Animals/Bird"])

    pack = lib.pack("Animals/Bird")
    assert pack["files_indexed_at"] is not None and pack["category"] == "Animals"
    assert library_db.get_pack_cover(lib.conn, pack["id"])["generated_at"] is not None
    assert done.line == "“lib”: 1 pack new." and lib.thumbnails == 1 and lib.is_in_step()
    assert said() == ["in “lib”, “Animals/Bird” is a new pack, with 3 files"]


def test_a_copy_of_a_pack_is_a_pack_of_its_own(lib):
    """The pack it was copied from is not read, and is there still."""
    cat = lib.pack("Animals/Cat")["id"]
    shutil.copytree(lib.path / "Animals/Cat", lib.path / "Animals/Cat copy")

    done = lib.read(packs=["Animals/Cat copy"])

    assert lib.pack("Animals/Cat")["id"] == cat != lib.pack("Animals/Cat copy")["id"]
    assert lib.tags("Animals/Cat") == ["was Cat"] and (done.new, done.moved) == (1, 0)


def test_a_new_pack_asks_the_share_nothing_of_the_others(lib, monkeypatch):
    """Of the packs not read, the watching knows that they are there."""
    asked = []
    really = moved_packs.MoveFinder._gone

    def gone(self, pack_id):
        asked.append(pack_id)
        return really(self, pack_id)

    monkeypatch.setattr(moved_packs.MoveFinder, "_gone", gone)
    shutil.copytree(lib.path / "Animals/Cat", lib.path / "Animals/Cat copy")

    lib.read(packs=["Animals/Cat copy"])

    assert asked == []


def test_the_print_files_of_what_changed_are_read(lib, monkeypatch):
    read = []
    monkeypatch.setattr(
        new_folders.print_archive, "read_print_files", lambda config, files, **kwargs: read.extend(files)
    )
    lib.put("Animals/Cat/plate.gcode", b"; generated by PrusaSlicer 2.9.6\nG28\n")
    lib.put("Animals/Dog/plate.gcode", b"; generated by PrusaSlicer 2.9.6\nG28\n")

    lib.read(packs=["Animals/Cat"])

    assert read == [lib.path / "Animals/Cat/plate.gcode"]


@pytest.mark.parametrize("name", ["Animals/.hidden", "Animals/_orphaned_2026", "Animals/__MACOSX"])
def test_a_folder_that_is_no_pack_is_left(lib, name):
    lib.put(f"{name}/x.stl")

    assert not lib.read(packs=[name]).anything
    assert lib.pack(name) is None


def test_a_folder_gone_again_before_it_was_read(lib):
    assert lib.read(packs=["Animals/Bird"]).finished


# --- a pack moved ---


def test_a_pack_renamed_is_followed_and_keeps_everything(lib, said):
    before = lib.pack("Animals/Cat")["id"]
    lib.move("Animals/Cat", "Cars/Lion")

    done = lib.read(moves=[("Animals/Cat", "Cars/Lion")])

    now = lib.pack("Cars/Lion")
    assert (now["id"], now["display_name"], now["category"]) == (before, "Lion", "Cars")
    assert lib.tags("Cars/Lion") == ["was Cat"] and lib.pack("Animals/Cat") is None
    assert done.line == "“lib”: 1 pack moved." and lib.thumbnails == 0 and lib.is_in_step()
    assert said() == ["in “lib”, “Animals/Cat” is now “Cars/Lion”"]


def test_a_category_renamed_carries_every_pack_in_one_line(lib, said):
    for name in ("Emu", "Fox", "Gnu"):
        lib.put(f"Animals/{name}/{name}.stl", name.encode())
    lib.read(packs=["Animals/Emu", "Animals/Fox", "Animals/Gnu"])
    said()
    names = sorted(path.name for path in (lib.path / "Animals").iterdir())
    lib.move("Animals", "Beasts")

    done = lib.read(moves=[(f"Animals/{name}", f"Beasts/{name}") for name in names])

    assert done.moved == 5 and lib.is_in_step()
    assert {pack["category"] for pack in library_db.list_packs(lib.conn)} == {"Beasts", "Cars"}
    assert said() == ["5 packs of “lib” moved from “Animals” to “Beasts”"]


def test_a_hidden_category_renamed_stays_hidden(lib):
    library_db.set_category_hidden(lib.conn, "Animals", hidden=True)
    lib.move("Animals", "Beasts")

    lib.read(moves=[("Animals/Cat", "Beasts/Cat"), ("Animals/Dog", "Beasts/Dog")])

    assert library_db.list_hidden_categories(lib.conn) == ["Beasts"]


def test_two_packs_that_changed_names_keep_what_is_theirs(lib):
    cat, dog = lib.pack("Animals/Cat")["id"], lib.pack("Animals/Dog")["id"]
    lib.move("Animals/Cat", "Animals/x")
    lib.move("Animals/Dog", "Animals/Cat")
    lib.move("Animals/x", "Animals/Dog")

    done = lib.read(moves=[("Animals/Cat", "Animals/Dog"), ("Animals/Dog", "Animals/Cat")])

    assert (lib.pack("Animals/Dog")["id"], lib.pack("Animals/Cat")["id"]) == (cat, dog)
    assert lib.tags("Animals/Dog") == ["was Cat"] and done.moved == 2 and lib.is_in_step()


def test_many_packs_that_changed_names_do_so_whole_in_one_turn(lib, monkeypatch):
    """A row is never left at the name it goes by on the way."""
    monkeypatch.setattr(library_changes, "MOVES_A_TURN", 1)
    stop = threading.Event()
    really = library_db.carry_pack

    def carry(conn, pack_id, path, **kwargs):
        stop.set()
        return really(conn, pack_id, path, **kwargs)

    monkeypatch.setattr(library_db, "carry_pack", carry)
    lib.move("Animals/Cat", "Animals/x")
    lib.move("Animals/Dog", "Animals/Cat")
    lib.move("Animals/x", "Animals/Dog")
    moves = [("Animals/Cat", "Animals/Dog"), ("Animals/Dog", "Animals/Cat")]

    assert not lib.read(moves=moves, cancel=stop).finished

    assert lib.tags("Animals/Dog") == ["was Cat"] and lib.tags("Animals/Cat") == ["was Dog"]


def test_packs_that_changed_names_and_one_moved_on_since(lib):
    """The place of the one is still the other's, whose folder has gone
    somewhere that is yet to be told of."""
    cat, dog = lib.pack("Animals/Cat")["id"], lib.pack("Animals/Dog")["id"]
    lib.move("Animals/Cat", "Animals/x")
    lib.move("Animals/Dog", "Cars/Dog")
    lib.move("Animals/x", "Animals/Dog")

    lib.read(moves=[("Animals/Cat", "Animals/Dog"), ("Animals/Dog", "Animals/Cat")])

    assert (lib.pack("Animals/Cat")["id"], lib.pack("Animals/Dog")["id"]) == (cat, dog)
    assert not any(pack["stl_out_path"].endswith(".moving") for pack in library_db.list_packs(lib.conn))


def test_a_pack_moved_to_where_one_was_deleted(lib):
    """The folder's place keeps its own row, as at a refresh."""
    dog = lib.pack("Animals/Dog")["id"]
    shutil.rmtree(lib.path / "Animals/Dog")
    lib.move("Animals/Cat", "Animals/Dog")

    done = lib.read(moves=[("Animals/Cat", "Animals/Dog")], gone=["Animals/Dog"])

    assert lib.pack("Animals/Dog")["id"] == dog and lib.pack("Animals/Dog")["missing_since"] is None
    assert lib.pack("Animals/Cat")["missing_since"] is not None
    assert (done.read, done.gone) == (1, 1)


def test_a_pack_moved_again_since_is_left_to_its_next_notice(lib):
    lib.move("Animals/Cat", "Animals/Lynx")

    done = lib.read(moves=[("Animals/Cat", "Animals/Lion")])

    assert lib.pack("Animals/Cat") is not None and done.moved == 0
    assert done.unfollowed == [(str(lib.path / "Animals/Cat"), str(lib.path / "Animals/Lion"))]


def test_a_pack_moved_that_the_tool_did_not_know_is_told_back(lib):
    lib.put("Animals/Bird/wing.stl")

    done = lib.read(moves=[("Animals/New folder", "Animals/Bird")])

    assert done.unknown == [str(lib.path / "Animals/Bird")] and lib.pack("Animals/Bird") is None


def test_a_pack_copied_and_deleted_is_matched_by_its_files(lib, said):
    """What a move between two shares is: no move to Linux."""
    before = lib.pack("Animals/Cat")["id"]
    shutil.copytree(lib.path / "Animals/Cat", lib.path / "Cars/Cat")
    shutil.rmtree(lib.path / "Animals/Cat")

    done = lib.read(packs=["Cars/Cat"], gone=["Animals/Cat"])

    assert lib.pack("Cars/Cat")["id"] == before and lib.tags("Cars/Cat") == ["was Cat"]
    assert (done.moved, done.new, done.gone) == (1, 0, 0) and lib.is_in_step()
    assert said() == ["in “lib”, moved with its models: Animals/Cat -> Cars/Cat"]


def test_a_folder_moved_to_another_pack_keeps_its_models(lib, said):
    model = lib.wheel("Animals/Cat")
    lib.move("Animals/Cat/parts", "Cars/Mini/spare")

    lib.read(packs=["Animals/Cat", "Cars/Mini"])

    now = {m["relative_path"]: m["id"] for m in library_db.list_models(lib.conn, lib.pack("Cars/Mini")["id"])}
    assert now["spare/wheel.stl"] == model["id"] and lib.models("Animals/Cat") == ["body.stl"]
    assert lib.is_in_step()
    assert "in “lib”, moved with its models: Animals/Cat/parts -> Cars/Mini/spare" in said()


def test_a_folder_moved_out_of_a_pack_is_a_pack_with_its_models(lib):
    model = lib.wheel("Animals/Cat")
    lib.move("Animals/Cat/parts", "Animals/Paws")

    lib.read(packs=["Animals/Cat", "Animals/Paws"])

    assert [m["id"] for m in library_db.list_models(lib.conn, lib.pack("Animals/Paws")["id"])] == [model["id"]]
    assert lib.tags("Animals/Paws") == ["was Cat"] and lib.is_in_step()


# --- a pack gone, and back ---


def test_a_pack_gone_is_marked_and_comes_back_with_its_folder(lib, said):
    away = lib.path.parent / "Cat"
    (lib.path / "Animals/Cat").rename(away)
    done = lib.read(gone=["Animals/Cat"])
    assert lib.pack("Animals/Cat")["missing_since"] is not None
    assert done.line == "“lib”: 1 pack missing from the share."
    assert said() == ["in “lib”, the folder of “Animals/Cat” is missing from the share"]

    away.rename(lib.path / "Animals/Cat")
    done = lib.read(packs=["Animals/Cat"])

    assert lib.pack("Animals/Cat")["missing_since"] is None and lib.tags("Animals/Cat") == ["was Cat"]
    assert done.line == "“lib”: 1 pack back on the share."
    assert said() == ["in “lib”, the folder of “Animals/Cat” is back"]


def test_a_folder_there_again_is_not_marked(lib):
    assert not lib.read(gone=["Animals/Cat"]).anything
    assert lib.pack("Animals/Cat")["missing_since"] is None


def test_a_library_that_is_not_there_marks_nothing(lib):
    shutil.rmtree(lib.path)
    lib.path.mkdir()

    with pytest.raises(library_folders.LibraryUnavailable):
        lib.read(gone=["Animals/Cat"], packs=["Animals/Dog"])

    assert all(pack["missing_since"] is None for pack in library_db.list_packs(lib.conn))


def test_a_library_that_goes_while_it_is_read_marks_nothing(lib, monkeypatch):
    really = library_changes._say_what_was_read

    def read(*args):
        shutil.rmtree(lib.path)
        lib.path.mkdir()
        return really(*args)

    monkeypatch.setattr(library_changes, "_say_what_was_read", read)

    with pytest.raises(library_folders.LibraryUnavailable):
        lib.read(gone=["Animals/Cat"])

    assert all(pack["missing_since"] is None for pack in library_db.list_packs(lib.conn))


def test_a_move_in_a_library_that_is_not_there_is_not_lost(lib):
    """Not read is not read and done: the look after finds it."""
    shutil.rmtree(lib.path)
    lib.path.mkdir()

    with pytest.raises(library_folders.LibraryUnavailable):
        lib.read(moves=[("Animals/Cat", "Animals/Lion")])


# --- stopped, and failing ---


def test_stopped_before_its_end_it_starts_no_thumbnails(lib, monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(library_changes, "_mark_gone", lambda *args: stop.set())
    lib.put("Animals/Cat/tail.stl")

    done = lib.read(packs=["Animals/Cat"], cancel=stop)

    assert (done.read, done.finished, lib.thumbnails) == (1, False, 0)


def test_thumbnails_are_started_only_for_models_that_owe_one(lib, monkeypatch):
    owed = thumbnailing.ThumbnailDebt(owed=0, failed=3, previews_owed=0)
    monkeypatch.setattr(thumbnailing, "thumbnail_debt", lambda conn, folder_id: owed)
    lib.put("Animals/Cat/notes.txt")

    assert lib.read(packs=["Animals/Cat"]).read == 1

    assert lib.thumbnails == 0


def test_stopped_it_has_not_finished(lib):
    stop = threading.Event()
    stop.set()
    lib.put("Animals/Cat/tail.stl")

    done = lib.read(packs=["Animals/Cat"], moves=[("Cars/Mini", "Cars/Van")], gone=["Animals/Dog"], cancel=stop)

    assert not done.finished and not done.anything and "tail.stl" not in lib.models("Animals/Cat")


def test_one_pack_that_fails_is_said_and_the_others_are_read(lib, said, monkeypatch):
    from omnichest3d.execution import reconcile

    really = reconcile._resync

    def fails(conn, pack_dir, *args, **kwargs):
        if pack_dir.name == "Cat":
            raise RuntimeError("no luck")
        return really(conn, pack_dir, *args, **kwargs)

    monkeypatch.setattr(reconcile, "_resync", fails)
    lib.put("Animals/Cat/tail.stl")
    lib.put("Animals/Dog/tail.stl")

    done = lib.read(packs=["Animals/Cat", "Animals/Dog"])

    assert "tail.stl" in lib.models("Animals/Dog") and done.failed == 1
    assert "in “lib”, Cat: no luck" in said()


# --- the order moves are carried in ---


@pytest.mark.parametrize(
    ("moves", "expected"),
    [
        ([("a", "b")], [("a", "b")]),
        ([("a", "b"), ("b", "c")], [("b", "c"), ("a", "b")]),
        ([("a", "b"), ("b", "a")], [("a", "b.moving"), ("b", "a"), ("b.moving", "b")]),
        (
            [("a", "b"), ("b", "c"), ("c", "a")],
            [("a", "b.moving"), ("c", "a"), ("b", "c"), ("b.moving", "b")],
        ),
    ],
)
def test_no_pack_comes_to_a_place_not_yet_left(moves, expected):
    assert carried_first(moves) == expected


def test_the_line_says_each_count():
    done = library_changes.ChangesRead("lib", read=1200, new=1, moved=2, gone=1, back=1, failed=1)
    assert done.line == (
        "“lib”: 1 pack new, 1,200 changed, 2 moved, 1 missing from the share, 1 back on the share and "
        "1 that could not be read: the log says why."
    )
