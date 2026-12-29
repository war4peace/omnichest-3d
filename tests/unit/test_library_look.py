"""A look through a library: a refresh that gives way
(execution/library_look.py, execution/giving_way.py)."""

import functools
import os
import shutil
import threading
from contextlib import contextmanager

import pytest
from PIL import Image

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution import content_index, library_look
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.giving_way import Way
from omnichest3d.execution.library_import import ImportTracker, intake_refusal, run_library_import, stages_from_json
from omnichest3d.execution.reconcile import reconcile_library


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _picture(path, colour):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), colour).save(path)
    return path


@pytest.fixture
def library(config, monkeypatch):
    """Six packs, added: each a model and a picture of its own."""
    monkeypatch.setattr(import_mod, "_wants_review", lambda conn, folder_id: False)
    for n in range(6):
        _write(config.stl_out_path / "Cat" / f"Pack {n}" / "body.stl", f"model {n}".encode())
        _picture(config.stl_out_path / "Cat" / f"Pack {n}" / "cover.png", (n * 30, 0, 0))
    run_library_import(config, ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_STARTED)
    conn = library_db.connect(config.database_path)
    try:
        return library_folders.folders(conn)[0]
    finally:
        conn.close()


@pytest.fixture
def conn(config, library):
    connection = library_db.connect(config.database_path)
    yield connection
    connection.close()


def _look(config, library, *, way=None, cancel=None, started=None):
    def start_thumbnails():
        (started if started is not None else []).append(True)
        return import_mod.THUMBNAILS_STARTED

    return library_look.look_through(
        config,
        library,
        ImportTracker(),
        start_thumbnails=start_thumbnails,
        cancel=cancel or threading.Event(),
        **({} if way is None else {"way": way}),
    )


def _rows(conn):
    """{folder name: (pack id, its models' names)}"""
    return {
        os.path.basename(row["stl_out_path"]): (
            row["id"], sorted(m["relative_path"] for m in library_db.list_models(conn, row["id"]))
        )
        for row in library_db.list_packs(conn)
    }


class LetIn(Way):
    """A look's way, with something done to the library before the turn
    numbered `at`, as an admin's press that the look lets go first."""

    def __init__(self, at, act):
        self._at, self._act = at, act
        self.turns = 0
        self._changes = 0
        self.wanted = threading.Event()

    def mark(self):
        return self._changes

    def changed_since(self, mark):
        return self._changes != mark

    @contextmanager
    def turn(self):
        self.turns += 1
        if self.turns == self._at:
            self._act()
            self._changes += 2
            self.wanted.clear()
        yield True


def _take_out(config, conn, *names):
    """A round's own packs, folder and row, so that the next look is no
    longer than the last."""
    for row in library_db.list_packs(conn):
        if row["display_name"] in names:
            library_db.delete_pack(conn, row["id"])
    for name in names:
        shutil.rmtree(config.stl_out_path / "Cat" / name, ignore_errors=True)


def _every_turn(act):
    """Each turn of a look as the moment `act` is let in, until a look is
    over before it: a look has a dozen kinds of turn, and the press can
    come at any. `act` is told which."""
    for at in range(1, 200):
        way = LetIn(at, functools.partial(act, at))
        yield at, way
        if way.turns < at:
            return
    raise AssertionError("a look of a few packs took 200 turns")


# --- what a look does ---


def test_a_look_reads_what_changed_and_counts_as_a_refresh(config, library, conn):
    _write(config.stl_out_path / "Cat" / "Pack 1" / "arm.stl", b"an arm")
    (config.stl_out_path / "Cat" / "Pack 2").rename(config.stl_out_path / "Cat" / "Second")
    _write(config.stl_out_path / "Cat" / "New" / "new.stl", b"a new one")
    before = _rows(conn)
    added = library_db.latest_import(conn, library.id)
    started = []

    looked = _look(config, library, started=started)

    assert looked.finished
    assert looked.line == "“stl_out”: 7 packs, 1 new, 1 read again and 1 moved."
    after = _rows(conn)
    assert after["Second"][0] == before["Pack 2"][0]
    assert after["Pack 1"] == (before["Pack 1"][0], ["arm.stl", "body.stl"])
    assert conn.execute("SELECT COUNT(*) FROM packs WHERE files_indexed_at IS NULL").fetchone()[0] == 0
    row = library_db.latest_import(conn, library.id)
    assert row["id"] > added["id"]
    assert (row["status"], row["started_by"], row["review_wanted"]) == ("finished", None, 0)
    assert row["started_at"] <= row["index_finished_at"] <= row["finished_at"]
    assert library_db.an_import_has_finished(conn, library.id, before=row["id"])  # *Refreshed*, not *Added*
    stages = stages_from_json(row["stages"])
    assert {s.key: s.status for s in stages} == {
        "discover": "done", "index": "done", "cleanup": "pending", "names": "pending", "covers": "done",
        "prints": "done", "checks": "pending", "corrupted": "done", "colours": "done", "thumbnails": "background",
    }
    assert import_mod.library_at_finish(stages) == (7, 14)
    assert started == [True]


def test_a_look_that_finds_nothing_draws_nothing_and_says_so(config, library, conn, monkeypatch):
    from omnichest3d.execution import thumbnailing

    monkeypatch.setattr(
        thumbnailing, "thumbnail_debt", lambda conn, folder_id: thumbnailing.ThumbnailDebt(owed=0, failed=0)
    )
    started = []

    looked = _look(config, library, started=started)

    assert looked.line == "“stl_out”: 6 packs, nothing had changed."
    assert started == []
    row = library_db.latest_import(conn, library.id)
    thumbnails = stages_from_json(row["stages"])[-1]
    assert (thumbnails.status, thumbnails.lines) == ("background", ("Every model had its thumbnail already.",))


def test_packs_gone_are_said_beside_what_changed(config, library, conn):
    shutil.rmtree(config.stl_out_path / "Cat" / "Pack 4")
    looked = _look(config, library)
    assert looked.line == (
        "“stl_out”: 5 packs, nothing had changed. The folder of 1 pack is missing from the share."
    )


def test_a_look_closes_neither_prepare_nor_run(config, library, conn, monkeypatch):
    said = []
    real = import_mod._index

    def index(*args):
        said.append((intake_refusal(conn, config), library_db.interrupted_import(conn)))
        return real(*args)

    monkeypatch.setattr(import_mod, "_index", index)
    _write(config.stl_out_path / "Cat" / "New" / "new.stl", b"a new one")

    assert _look(config, library).finished
    assert said == [(None, None)]


def test_a_look_stopped_keeps_what_it_read_and_records_nothing(config, library, conn, monkeypatch):
    before = library_db.latest_import(conn, library.id)["id"]
    _write(config.stl_out_path / "Cat" / "New" / "new.stl", b"a new one")
    cancel = threading.Event()
    real = import_mod._discover
    monkeypatch.setattr(import_mod, "_discover", lambda *a: (real(*a), cancel.set())[0])

    looked = _look(config, library, cancel=cancel)

    assert not looked.finished and looked.line == "“stl_out”: stopped before the end."
    assert library_db.latest_import(conn, library.id)["id"] == before
    assert "New" in _rows(conn)


def test_a_refresh_begun_meanwhile_is_not_hidden_by_the_looks_row(config, library, conn):
    """A look's row written after a refresh's would be the latest import:
    the tab would say *Refreshed* over a refresh paused half-way."""
    real = import_mod.hand_to_thumbnails

    def refresh_first(*args):
        library_db.start_import(conn, "[]", None, library.id)
        return real(*args)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(import_mod, "hand_to_thumbnails", refresh_first)
        looked = _look(config, library)

    assert not looked.finished
    assert library_db.latest_import(conn, library.id)["status"] == "running"


def test_which_libraries_are_looked_through(config, library, conn):
    assert library_look.why_not(conn, library) is None
    latest = library_db.latest_import(conn, library.id)["id"]
    for status, words in (
        ("paused", "has its refresh not finished yet"),
        ("failed", "has its refresh not finished yet"),
        ("running", "has its refresh not finished yet"),
    ):
        again = library_db.start_import(conn, "[]", None, library.id)
        library_db.save_import(conn, again, "[]", status=status)
        assert library_look.why_not(conn, library) == words
        conn.execute("DELETE FROM library_imports WHERE id = ?", (again,))
        conn.commit()
    conn.execute("UPDATE library_imports SET review_wanted = 1 WHERE id = ?", (latest,))
    conn.commit()
    assert library_look.why_not(conn, library) == "waits for an answer in Add a library"
    library_db.answer_import_names(conn, latest, None)
    library_db.answer_import_thumbnails(conn, latest, None)
    assert library_look.why_not(conn, library) is None
    conn.execute("UPDATE library_imports SET status = 'review' WHERE id = ?", (latest,))
    conn.commit()
    assert library_look.why_not(conn, library) == "has its first reading not finished yet"
    conn.execute("DELETE FROM library_imports")
    conn.commit()
    assert library_look.why_not(conn, library) == "has not been added yet"


# --- what an admin does meanwhile ---


def _renamed_by_the_tool(config, conn, old, new):
    """What *Rename pack* does: the folder, then its row."""
    here = config.stl_out_path / "Cat"
    pack = library_db.find_pack_by_stl_out_path(conn, str(here / old))
    (here / old).rename(here / new)
    library_db.set_pack_name(conn, pack["id"], new, str(here / new), original=library_db.ORIGINAL_KEPT)


def test_a_pack_renamed_at_any_turn_is_one_pack(config, library, conn):
    """Whenever it comes: the look neither takes the new name for a new
    pack, nor the old one for a pack gone, and reads what had changed in
    it before."""
    (config.stl_out_path / "Cat" / "Pack 3").rename(config.stl_out_path / "Cat" / "Named 1")
    reconcile_library(config)
    for at, way in _every_turn(lambda at: _renamed_by_the_tool(config, conn, f"Named {at}", f"Named {at + 1}")):
        _write(config.stl_out_path / "Cat" / f"Named {at}" / f"added {at}.stl", f"added {at}".encode())
        ids = sorted(pack_id for pack_id, _models in _rows(conn).values())
        assert _look(config, library, way=way).finished, at
        rows = _rows(conn)
        assert sorted(pack_id for pack_id, _models in rows.values()) == ids, at
        name = f"Named {at + 1}" if way.turns >= at else f"Named {at}"
        assert f"added {at}.stl" in rows[name][1], at
        assert library_db.gone_pack_count(conn, library.id) == 0, at
    assert at > 10


def test_a_pack_deleted_at_any_turn_stays_deleted(config, library, conn):
    def delete(at):
        pack = next(row for row in library_db.list_packs(conn) if row["display_name"].startswith("Doomed"))
        shutil.rmtree(pack["stl_out_path"])
        library_db.delete_pack(conn, pack["id"])

    for at, way in _every_turn(delete):
        doomed = _write(config.stl_out_path / "Cat" / f"Doomed {at}" / "a.stl", f"doomed {at}".encode()).parent
        _picture(doomed / "cover.png", (0, at % 250, 9))
        reconcile_library(config)
        _picture(doomed / "cover.png", (0, 9, at % 250))  # its cover would change
        assert _look(config, library, way=way).finished, at
        assert way.turns < at or f"Doomed {at}" not in _rows(conn), at


def test_a_gone_pack_forgotten_before_it_is_carried_leaves_its_folder_for_the_next_look(config, library, conn):
    here = config.stl_out_path / "Cat"

    def forget(at):
        library_db.delete_pack(conn, next(row["id"] for row in library_db.list_packs(conn)
                                          if row["display_name"] in (f"Old {at}", f"New {at}")))

    for at, way in _every_turn(forget):
        _write(here / f"Old {at}" / "a.stl", f"moving {at}".encode())
        reconcile_library(config)
        (here / f"Old {at}").rename(here / f"New {at}")

        looked = _look(config, library, way=way)
        assert looked.finished, at
        _look(config, library)

        rows = _rows(conn)
        assert f"New {at}" in rows and f"Old {at}" not in rows, at
        assert conn.execute("SELECT COUNT(*) FROM packs WHERE stl_out_path LIKE ?", (f"%New {at}",)).fetchone()[0] == 1
        _take_out(config, conn, f"Old {at}", f"New {at}")
    assert at > 10


def test_a_cover_chosen_by_hand_at_any_turn_is_kept(config, library, conn):
    pack_dir = config.stl_out_path / "Cat" / "Pack 5"
    pack_id = _rows(conn)["Pack 5"][0]
    for at, way in _every_turn(
        lambda at: library_db.set_pack_cover(conn, pack_id, "mine.png", "admin", f"sha {at}")
    ):
        _picture(pack_dir / "mine.png", (1, 2, 3))
        _picture(pack_dir / "cover.png", (5, 5, at % 250))
        library_db.clear_pack_cover(conn, pack_id)
        assert _look(config, library, way=way).finished
        cover = library_db.get_pack_cover(conn, pack_id)
        assert way.turns < at or (cover["source"], cover["relative_path"]) == ("admin", "mine.png"), at


def test_the_picture_drawn_is_the_covers_own_whenever_it_is_chosen(config, library, conn):
    """Drawn for the cover as it is at the cover's turn: another chosen
    since the list was made would show the old one's picture."""
    import io

    pack_dir = config.stl_out_path / "Cat" / "Pack 5"
    pack_id = _rows(conn)["Pack 5"][0]
    _picture(pack_dir / "mine.png", (0, 200, 0))
    for at, way in _every_turn(
        lambda at: library_db.set_pack_cover(conn, pack_id, "mine.png", "admin", f"sha {at}")
    ):
        library_db.clear_pack_cover(conn, pack_id)
        _picture(pack_dir / "cover.png", (200, 0, at % 250))
        assert _look(config, library, way=way).finished
        drawn = library_db.get_pack_cover_data(conn, pack_id)
        if drawn is not None:
            red, green, _blue = Image.open(io.BytesIO(drawn)).convert("RGB").getpixel((2, 2))
            chosen = library_db.get_pack_cover(conn, pack_id)["relative_path"]
            assert ("mine.png" if green > red else "cover.png") == chosen, at
        _look(config, library)
        assert library_db.get_pack_cover_data(conn, pack_id) is not None, at
    assert at > 10


def test_a_picture_put_in_after_its_pack_was_read_is_not_undone(config, library, conn):
    """Read again, pressed while the look goes on, gave the pack a cover:
    the look chose none for it before, and would have taken it out."""
    from omnichest3d.execution.reconcile import read_pack_again
    from omnichest3d.naming.marketing_strings import load_with_override

    here = config.stl_out_path / "Cat"
    marketing = load_with_override(config.config_path)

    def read_again(at):
        _picture(here / f"Bare {at}" / "new.png", (7, 7, at % 250))
        read_pack_again(conn, _rows(conn)[f"Bare {at}"][0], marketing, prefer_video=True)

    for at, way in _every_turn(read_again):
        _write(here / f"Bare {at}" / "a.stl", f"bare {at}".encode())
        reconcile_library(config)
        bare = _rows(conn)[f"Bare {at}"][0]
        content_index.index_pack(conn, bare, here / f"Bare {at}")
        assert _look(config, library, way=way).finished
        cover = library_db.get_pack_cover(conn, bare)
        assert way.turns < at or (cover is not None and cover["relative_path"] == "new.png"), at
        _take_out(config, conn, f"Bare {at}")
    assert at > 10


def test_a_folder_moved_out_of_a_pack_is_carried_or_left_whenever_the_press_comes(config, library, conn):
    """The folder's pack renamed by the tool while the look holds the
    folder aside: its models are carried with their ids, then or at the
    next look, and never twice."""
    here = config.stl_out_path / "Cat"
    for at, way in _every_turn(lambda at: _renamed_by_the_tool(config, conn, f"Host {at}", f"Host {at} too")):
        host = f"Host {at}"
        _write(here / host / "body.stl", f"host body {at}".encode())
        _write(here / host / "Arms" / "left.stl", f"left arm of {at}".encode())
        reconcile_library(config)
        arm = conn.execute(
            "SELECT id FROM models WHERE relative_path = 'Arms/left.stl' AND pack_id = ?", (_rows(conn)[host][0],)
        ).fetchone()[0]
        (here / host / "Arms").rename(here / f"Arms {at}")

        assert _look(config, library, way=way).finished, at
        _look(config, library)

        rows = conn.execute(
            "SELECT m.id, m.relative_path, p.display_name FROM models m JOIN packs p ON p.id = m.pack_id "
            "WHERE m.size_bytes = ? AND m.relative_path LIKE '%left.stl'", (len(f"left arm of {at}"),)
        ).fetchall()
        mine = [tuple(row) for row in rows if row["display_name"] == f"Arms {at}"]
        assert mine == [(arm, "left.stl", f"Arms {at}")], at
        _take_out(config, conn, f"Host {at}", f"Host {at} too", f"Arms {at}")
    assert at > 10


def test_a_file_being_read_is_let_go_of_and_read_at_the_next_turn(config, library, conn, monkeypatch):
    """A pack's new file can be gigabytes: the press does not wait for
    it."""
    monkeypatch.setattr(content_index, "READ_CHUNK_BYTES", 4)
    _write(config.stl_out_path / "Cat" / "Pack 0" / "big.stl", b"0123456789abcdef")
    _write(config.stl_out_path / "Cat" / "New" / "new.stl", b"0123456789abcdef0")
    chunks = []

    class Wanted(Way):
        """Wanted as soon as a turn has read a chunk, three times."""

        def __init__(self):
            self.wanted = threading.Event()
            self.let_go = 0

        @contextmanager
        def turn(self):
            self.wanted.clear()
            yield True

    way = Wanted()
    real = content_index.hash_file

    def hashing(path, *, wanted=None):
        if path.name in ("big.stl", "new.stl") and way.let_go < 3:
            way.let_go += 1
            way.wanted.set()
        chunks.append(path.name)
        return real(path, wanted=wanted)

    monkeypatch.setattr(content_index, "hash_file", hashing)

    assert _look(config, library, way=way).finished
    assert way.let_go == 3 and chunks.count("big.stl") + chunks.count("new.stl") == 5
    rows = _rows(conn)
    for name, file, size in (("Pack 0", "big.stl", 16), ("New", "new.stl", 17)):
        held = {f.relative_path: f.size_bytes for f in library_db.pack_files(conn, rows[name][0])}
        assert held[file] == size
        assert library_db.get_pack(conn, rows[name][0])["files_indexed_at"] is not None


def test_a_share_that_drops_out_while_it_is_read_leaves_its_packs_as_they_were(config, library, conn, monkeypatch):
    from omnichest3d.execution import reconcile

    before = _rows(conn)
    real = reconcile.see_pack

    def unmounted(pack_dir, root):
        if config.stl_out_path.exists() and pack_dir.name == "Pack 2":
            for category in list(config.stl_out_path.iterdir()):
                shutil.move(str(category), str(config.stl_tmp_path / category.name))
        return real(pack_dir, root)

    monkeypatch.setattr(reconcile, "see_pack", unmounted)
    with pytest.raises(library_folders.LibraryUnavailable, match="went while it was being read"):
        _look(config, library)

    assert _rows(conn) == before
    assert library_db.gone_pack_count(conn, library.id) == 0


def test_a_file_deleted_after_its_pack_was_read_is_not_brought_back(config, library, conn, monkeypatch):
    """Deleted from the pack's page between the reading of the folder and
    its turn: the rows are what the folder holds now. Read by the other
    process, which has read every pack of so few before the first turn."""
    from omnichest3d.execution import read_ahead
    from omnichest3d.execution.reconcile import read_pack_again
    from omnichest3d.naming.marketing_strings import load_with_override

    monkeypatch.setattr(read_ahead, "WORTH_A_PROCESS", 2)
    marketing = load_with_override(config.config_path)
    pack_dir = config.stl_out_path / "Cat" / "Pack 2"
    pack_id = _rows(conn)["Pack 2"][0]

    def delete(at):
        (pack_dir / f"extra {at}.stl").unlink()
        read_pack_again(conn, pack_id, marketing, prefer_video=True)

    for at, way in _every_turn(delete):
        extra = _write(pack_dir / f"extra {at}.stl", f"extra {at}".encode())
        assert _look(config, library, way=way).finished
        assert _rows(conn)["Pack 2"][1] == sorted(p.name for p in pack_dir.glob("*.stl")), at
        extra.unlink(missing_ok=True)
        read_pack_again(conn, pack_id, marketing, prefer_video=True)
    assert at > 10


def test_a_gone_pack_back_before_it_is_carried_keeps_its_row(config, library, conn):
    """The folder it was taken to have moved to is then a copy of it."""
    here = config.stl_out_path / "Cat"

    def put_back(at):
        nonlocal carried
        carried = library_db.get_pack(conn, pack_id)["stl_out_path"] != str(here / f"Old {at}")
        shutil.copytree(here / f"New {at}", here / f"Old {at}")

    for at, way in _every_turn(put_back):
        carried = True
        _write(here / f"Old {at}" / "a.stl", f"moving {at}".encode())
        reconcile_library(config)
        pack_id = _rows(conn)[f"Old {at}"][0]
        (here / f"Old {at}").rename(here / f"New {at}")

        assert _look(config, library, way=way).finished, at
        assert library_db.get_pack(conn, pack_id)["display_name"] == (f"New {at}" if carried else f"Old {at}"), at
        _look(config, library)
        rows = _rows(conn)
        assert f"New {at}" in rows and (way.turns < at or f"Old {at}" in rows), at
        _take_out(config, conn, f"Old {at}", f"New {at}")
    assert at > 10


def test_a_folder_back_in_its_pack_before_it_is_carried_stays_in_it(config, library, conn):
    here = config.stl_out_path / "Cat"

    def arm_is_in():
        return conn.execute(
            "SELECT p.display_name FROM models m JOIN packs p ON p.id = m.pack_id WHERE m.id = ?", (arm,)
        ).fetchone()[0]

    def put_back(at):
        nonlocal carried
        carried = arm_is_in() != f"Host {at}"
        shutil.copytree(here / f"Arms {at}", here / f"Host {at}" / "Arms")

    for at, way in _every_turn(put_back):
        carried = True
        _write(here / f"Host {at}" / "body.stl", f"host body {at}".encode())
        _write(here / f"Host {at}" / "Arms" / "left.stl", f"left arm of {at}".encode())
        reconcile_library(config)
        arm = conn.execute(
            "SELECT id FROM models WHERE relative_path = 'Arms/left.stl' AND pack_id = ?",
            (_rows(conn)[f"Host {at}"][0],),
        ).fetchone()[0]
        (here / f"Host {at}" / "Arms").rename(here / f"Arms {at}")

        assert _look(config, library, way=way).finished, at
        assert arm_is_in() == (f"Arms {at}" if carried else f"Host {at}"), at
        _take_out(config, conn, f"Host {at}", f"Arms {at}")
    assert at > 10


def test_a_pack_back_on_the_share_at_any_turn_is_not_called_gone(config, library, conn):
    """Unless it came back after it was called so, which the next look
    sees."""
    folder = config.stl_out_path / "Cat" / "Pack 1"
    aside = config.stl_tmp_path / "Pack 1"
    called_so = []

    def put_back(at):
        called_so.append(library_db.gone_pack_count(conn, library.id))
        aside.rename(folder)

    for at, way in _every_turn(put_back):
        folder.rename(aside)
        assert _look(config, library, way=way).finished, at
        assert library_db.gone_pack_count(conn, library.id) == (called_so[-1] if way.turns >= at else 1), at
        if way.turns >= at:
            _look(config, library)
            assert library_db.gone_pack_count(conn, library.id) == 0, at
    assert called_so.count(0) > 5 and 1 in called_so


def test_a_folder_back_before_its_rows_are_dropped_keeps_them(config, library, conn):
    """Rows under a folder gone from its pack are held until every pack
    has been read, for the pack it may have moved into. A folder back by
    then is the pack's, with what was said of its models."""
    here = config.stl_out_path / "Cat"
    aside = config.stl_tmp_path / "Arms"
    held_still = []

    def arm_there():
        return conn.execute("SELECT COUNT(*) FROM models WHERE id = ?", (arm,)).fetchone()[0]

    def put_back(at):
        held_still.append(arm_there())
        aside.rename(here / f"Host {at}" / "Arms")

    for at, way in _every_turn(put_back):
        _write(here / f"Host {at}" / "body.stl", f"host body {at}".encode())
        _write(here / f"Host {at}" / "Arms" / "left.stl", f"left arm of {at}".encode())
        reconcile_library(config)
        arm = conn.execute(
            "SELECT id FROM models WHERE relative_path = 'Arms/left.stl' AND pack_id = ?",
            (_rows(conn)[f"Host {at}"][0],),
        ).fetchone()[0]
        (here / f"Host {at}" / "Arms").rename(aside)

        assert _look(config, library, way=way).finished, at
        assert arm_there() == (held_still[-1] if way.turns >= at else 0), at
        shutil.rmtree(aside, ignore_errors=True)
        _take_out(config, conn, f"Host {at}")
    assert held_still.count(1) > 5 and 0 in held_still
