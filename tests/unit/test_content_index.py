"""The content index (execution/content_index.py): what every file in a
pack holds, read once and kept current.

Every hash here is computed independently in the test from the bytes it
wrote, so an assertion can only pass if the index read the real file.
"""

import hashlib
import logging
import os
import threading
import zlib
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import IMG_FOLDER_NAME, UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index
from omnichest3d.execution.content_index import index_library, index_pack
from omnichest3d.execution.pack_scan import PackScan, scan_pack
from omnichest3d.execution.run_state import UnitRecord
from tests.unit.test_priority import background, in_a_thread, niceness_of_the_main_thread, niceness_of_this_thread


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
    config.config_path.mkdir(parents=True, exist_ok=True)
    connection = library_db.connect(config.config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _pack(conn, config, name, files: dict[str, bytes]) -> tuple[int, Path]:
    dest = config.stl_out_path / UNSORTED_CATEGORY_NAME / name
    dest.mkdir(parents=True)
    for relative, data in files.items():
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest)), dest


def _rows(conn, pack_id) -> dict[str, library_db.IndexedFile]:
    return {f.relative_path: f for f in library_db.pack_files(conn, pack_id)}


def _indexed_at(conn, pack_id):
    return conn.execute("SELECT files_indexed_at FROM packs WHERE id = ?", (pack_id,)).fetchone()[0]


def _crc(data: bytes) -> int:
    return zlib.crc32(data)


def _sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _touch_later(path: Path, data: bytes) -> None:
    """Rewrite a file and move its mtime on - a same-second rewrite on a
    coarse filesystem would otherwise look unchanged, which is the case a
    real pass legitimately treats as unchanged."""
    before = path.stat().st_mtime_ns
    path.write_bytes(data)
    os.utime(path, ns=(before + 10**9, before + 10**9))


# --- what goes in ---


def test_every_file_is_recorded_with_its_real_crc32_and_sha256(conn, config):
    files = {
        "Dragon.stl": b"solid dragon" * 100,
        "parts/Wing.3mf": b"PK\x03\x04 3mf bytes",
        "Dragon.jpg": b"\xff\xd8\xff\xe0 a cover",
        "readme.txt": b"print at 0.1 mm",
    }
    pack_id, dest = _pack(conn, config, "Dragon", files)

    outcome = index_pack(conn, pack_id, dest)

    rows = _rows(conn, pack_id)
    assert set(rows) == set(files)
    for path, data in files.items():
        assert rows[path].size_bytes == len(data)
        assert rows[path].crc32 == _crc(data)
        assert rows[path].sha256 == _sha(data)
        assert rows[path].mtime_ns == (dest / path).stat().st_mtime_ns
    assert outcome.hashed == 4 and outcome.bytes_read == sum(map(len, files.values()))
    assert outcome.finished
    assert _indexed_at(conn, pack_id) is not None


def test_the_tools_own_previews_are_left_out_and_an_archives_are_kept(conn, config):
    """`_img_` holds both, and only intake knows which is which
    (pack_original_images). An author's image is content an archive can
    hold again; a render of ours is not."""
    pack_id, dest = _pack(
        conn,
        config,
        "Pack",
        {
            "model.stl": b"solid",
            f"{IMG_FOLDER_NAME}/model.jpg": b"our render",
            f"{IMG_FOLDER_NAME}/author.jpg": b"the author's photo",
            f"sub/{IMG_FOLDER_NAME}/deep.jpg": b"another render",
        },
    )
    library_db.record_pack_original_images(conn, pack_id, [f"{IMG_FOLDER_NAME}/author.jpg"])

    index_pack(conn, pack_id, dest)

    assert set(_rows(conn, pack_id)) == {"model.stl", f"{IMG_FOLDER_NAME}/author.jpg"}


def test_macos_metadata_and_symlinks_are_left_out(conn, config, tmp_path):
    outside = tmp_path / "elsewhere.stl"
    outside.write_bytes(b"not in the pack")
    pack_id, dest = _pack(
        conn,
        config,
        "Pack",
        {
            "model.stl": b"solid",
            "._model.stl": b"\x00\x05\x16\x07 resource fork",
            "__MACOSX/model.stl": b"shadow",
            ".DS_Store": b"finder",
        },
    )
    (dest / "link.stl").symlink_to(outside)

    index_pack(conn, pack_id, dest)

    assert set(_rows(conn, pack_id)) == {"model.stl"}


# --- kept current ---


def test_a_second_pass_over_an_unchanged_pack_reads_nothing(conn, config, monkeypatch):
    pack_id, dest = _pack(conn, config, "Pack", {"a.stl": b"a" * 50, "b.stl": b"b" * 70})
    index_pack(conn, pack_id, dest)
    reads = []
    real = content_index.hash_file

    def counting(path):
        reads.append(path)
        return real(path)

    monkeypatch.setattr(content_index, "hash_file", counting)
    again = index_pack(conn, pack_id, dest)

    assert reads == []
    assert (again.hashed, again.unchanged, again.bytes_read) == (0, 2, 0)


#: The date seven model files of one library's "Miniatures _ Creatures -
#: March 2020" carry: the year 6666, 1.5e20 in nanoseconds, past what
#: SQLite's 64-bit INTEGER holds.
YEAR_6666_NS = 148_204_965_966 * 10**9


def test_a_file_dated_past_what_sqlite_can_hold_is_indexed_and_then_left_alone(conn, config, monkeypatch):
    """The batch holding such a file raised OverflowError, and the whole
    pack stayed unindexed on every pass."""
    pack_id, dest = _pack(conn, config, "Pack", {"far.stl": b"f" * 40, "near.stl": b"n" * 30})
    os.utime(dest / "far.stl", ns=(YEAR_6666_NS, YEAR_6666_NS))

    first = index_pack(conn, pack_id, dest)
    reads = []
    real = content_index.hash_file
    monkeypatch.setattr(content_index, "hash_file", lambda path: reads.append(path) or real(path))
    again = index_pack(conn, pack_id, dest)

    assert first.finished and first.hashed == 2
    assert _rows(conn, pack_id)["far.stl"].sha256 == _sha(b"f" * 40)
    assert reads == [] and again.unchanged == 2


# --- "still as the index read it": one question, asked by every removal ---


def _indexed(conn, config, files: dict[str, bytes], *, dated: dict[str, int] | None = None):
    pack_id, dest = _pack(conn, config, "Pack", files)
    for relative, ns in (dated or {}).items():
        os.utime(dest / relative, ns=(ns, ns))
    assert index_pack(conn, pack_id, dest).finished
    return dest, _rows(conn, pack_id)


def test_a_file_untouched_since_it_was_indexed_is_as_indexed(conn, config):
    dest, rows = _indexed(conn, config, {"a.stl": b"a" * 10})
    row = rows["a.stl"]

    assert library_db.as_indexed(os.lstat(dest / "a.stl"), row.size_bytes, row.mtime_ns)


def test_a_file_of_another_size_or_time_is_not_as_indexed(conn, config):
    dest, rows = _indexed(conn, config, {"a.stl": b"a" * 10, "b.stl": b"b" * 10})

    (dest / "a.stl").write_bytes(b"a" * 11)
    os.utime(dest / "a.stl", ns=(rows["a.stl"].mtime_ns, rows["a.stl"].mtime_ns))
    _touch_later(dest / "b.stl", b"b" * 10)

    for name in ("a.stl", "b.stl"):
        assert not library_db.as_indexed(os.lstat(dest / name), rows[name].size_bytes, rows[name].mtime_ns), name


def test_a_file_dated_6666_is_as_indexed_against_its_stored_row(conn, config):
    """The row keeps the latest date SQLite's range holds (held, not
    wrapped): compared raw, the file would be changed for ever, and every
    removal would pass over it. Held at the end, it is still dated in the
    future to the Extensions and dates step."""
    dest, rows = _indexed(conn, config, {"far.stl": b"f" * 40}, dated={"far.stl": YEAR_6666_NS})
    row = rows["far.stl"]
    found = os.lstat(dest / "far.stl")

    assert row.mtime_ns == 2**63 - 1 != found.st_mtime_ns
    assert library_db.as_indexed(found, row.size_bytes, row.mtime_ns)
    assert library_db.stamp_of(found.st_size, found.st_mtime_ns) == (row.size_bytes, row.mtime_ns)


def test_a_symlink_or_a_folder_where_an_indexed_file_was_is_never_as_indexed(conn, config):
    """Same size and time are not enough: the index has no row for a
    symlink or a folder, so a removal never takes one in a file's place."""
    dest, rows = _indexed(conn, config, {"a.stl": b"a" * 10, "b.stl": b"b" * 10})
    a = rows["a.stl"]

    (dest / "a.stl").unlink()
    (dest / "a.stl").symlink_to("x" * a.size_bytes)  # an lstat of it is a.size_bytes long
    os.utime(dest / "a.stl", ns=(a.mtime_ns, a.mtime_ns), follow_symlinks=False)
    link = os.lstat(dest / "a.stl")
    (dest / "b.stl").unlink()
    (dest / "b.stl").mkdir()
    folder = os.lstat(dest / "b.stl")

    assert (link.st_size, link.st_mtime_ns) == (a.size_bytes, a.mtime_ns)
    assert not library_db.as_indexed(link, a.size_bytes, a.mtime_ns)
    assert not library_db.as_indexed(folder, folder.st_size, folder.st_mtime_ns)


def test_the_date_wrap_is_reached_only_through_the_two_questions():
    """Nothing outside pack_files compares a date with a row by hand: how
    a date past 2262 is kept is private, and the facade offers the two
    functions instead."""
    assert not hasattr(library_db, "stored_mtime_ns")
    package = Path(content_index.__file__).resolve().parents[1]
    named = [
        str(path.relative_to(package))
        for path in package.rglob("*.py")
        if path.name != "pack_files.py" and "stored_mtime_ns" in path.read_text(encoding="utf-8")
    ]
    assert named == []


def test_a_changed_file_is_read_again_and_only_that_one(conn, config):
    pack_id, dest = _pack(conn, config, "Pack", {"a.stl": b"first", "b.stl": b"stays"})
    index_pack(conn, pack_id, dest)

    _touch_later(dest / "a.stl", b"second version, longer")
    outcome = index_pack(conn, pack_id, dest)

    assert (outcome.hashed, outcome.unchanged) == (1, 1)
    row = _rows(conn, pack_id)["a.stl"]
    assert row.sha256 == _sha(b"second version, longer")
    assert row.crc32 == _crc(b"second version, longer")


def test_a_vanished_file_loses_its_row(conn, config):
    pack_id, dest = _pack(conn, config, "Pack", {"a.stl": b"a", "b.stl": b"b"})
    index_pack(conn, pack_id, dest)

    (dest / "b.stl").unlink()
    outcome = index_pack(conn, pack_id, dest)

    assert outcome.removed == 1
    assert set(_rows(conn, pack_id)) == {"a.stl"}


def test_a_file_the_walk_could_not_look_at_keeps_its_row(conn, config):
    """Could not look is not gone (architecture.md, "Library
    permissions") - the rule reconcile's re-sync follows for models."""
    pack_id, dest = _pack(conn, config, "Pack", {"a.stl": b"a", "sub/b.stl": b"b"})
    index_pack(conn, pack_id, dest)
    seen = scan_pack(dest)
    blind = PackScan(
        entry_names=seen.entry_names,
        file_exts=seen.file_exts,
        model_rows=tuple(r for r in seen.model_rows if not r[0].startswith("sub/")),
        manifest_entries=tuple(e for e in seen.manifest_entries if not e[0].startswith("sub/")),
        unreadable_files=0,
        unlistable_dirs=("sub",),
        files=tuple(f for f in seen.files if not f.relative_path.startswith("sub/")),
    )

    outcome = index_pack(conn, pack_id, dest, scan=blind)

    assert outcome.removed == 0
    assert set(_rows(conn, pack_id)) == {"a.stl", "sub/b.stl"}


def test_a_pack_folder_that_cannot_be_listed_is_not_marked_indexed(conn, config):
    pack_id, dest = _pack(conn, config, "Pack", {"a.stl": b"a"})
    nothing_seen = PackScan(
        entry_names=(), file_exts=(), model_rows=(), manifest_entries=(), unreadable_files=0,
        unlistable_dirs=(".",),
    )

    outcome = index_pack(conn, pack_id, dest, scan=nothing_seen)

    assert not outcome.finished
    assert _indexed_at(conn, pack_id) is None


def test_a_file_that_changes_while_it_is_read_is_not_recorded(conn, config, monkeypatch):
    """Its hash would describe neither version. Left for the next pass,
    which records the version that stayed still."""
    pack_id, dest = _pack(conn, config, "Pack", {"growing.stl": b"part one", "still.stl": b"x"})
    real = content_index.hash_file

    def still_being_written(path):
        answer = real(path)
        if path.name == "growing.stl":
            _touch_later(path, b"part one, part two")
        return answer

    monkeypatch.setattr(content_index, "hash_file", still_being_written)
    outcome = index_pack(conn, pack_id, dest)

    assert outcome.changed_while_reading == 1
    assert set(_rows(conn, pack_id)) == {"still.stl"}

    monkeypatch.setattr(content_index, "hash_file", real)
    index_pack(conn, pack_id, dest)
    assert _rows(conn, pack_id)["growing.stl"].sha256 == _sha(b"part one, part two")


def test_a_file_that_cannot_be_read_is_logged_and_the_rest_are_indexed(conn, config, monkeypatch, caplog):
    pack_id, dest = _pack(conn, config, "Pack", {"locked.stl": b"secret", "open.stl": b"fine"})
    real = content_index.hash_file

    def refusing(path):
        if path.name == "locked.stl":
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(content_index, "hash_file", refusing)
    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        outcome = index_pack(conn, pack_id, dest)

    assert outcome.unreadable == 1
    assert set(_rows(conn, pack_id)) == {"open.stl"}
    assert outcome.finished
    assert any("locked.stl" in r.getMessage() and "cannot read" in r.getMessage() for r in caplog.records)


# --- one file written after the pass ---


def test_a_file_added_after_the_pass_is_recorded_without_walking_the_pack(conn, config, monkeypatch):
    """The pack-set cover a run copies in once the pack is indexed. It is
    recorded on its own - with its real hashes - and the rest of the pack
    is neither walked nor read again."""
    pack_id, dest = _pack(conn, config, "Pack", {"model.stl": b"solid"})
    index_pack(conn, pack_id, dest)
    indexed_at = _indexed_at(conn, pack_id)
    (dest / "Pack (2).jpg").write_bytes(b"\xff\xd8 the chosen cover")
    monkeypatch.setattr(content_index, "scan_pack", lambda *a, **k: pytest.fail("walked the pack"))

    outcome = content_index.index_new_files(conn, pack_id, dest, ["Pack (2).jpg"])

    assert outcome.hashed == 1
    row = _rows(conn, pack_id)["Pack (2).jpg"]
    assert (row.size_bytes, row.crc32, row.sha256) == (
        len(b"\xff\xd8 the chosen cover"),
        _crc(b"\xff\xd8 the chosen cover"),
        _sha(b"\xff\xd8 the chosen cover"),
    )
    assert set(_rows(conn, pack_id)) == {"model.stl", "Pack (2).jpg"}
    # One file is not a pass: the pack's own mark is untouched.
    assert _indexed_at(conn, pack_id) == indexed_at


def test_a_file_added_after_the_pass_follows_the_passs_rules(conn, config, monkeypatch):
    """A render of the tool's own, a symlink, a vanished file and one
    that moved while it was read are left out, as index_pack leaves them."""
    pack_id, dest = _pack(conn, config, "Pack", {"model.stl": b"solid"})
    (dest / IMG_FOLDER_NAME).mkdir()
    (dest / IMG_FOLDER_NAME / "model.jpg").write_bytes(b"render")
    (dest / "link.stl").symlink_to(dest / "model.stl")
    (dest / "growing.jpg").write_bytes(b"part one")
    real = content_index.hash_file

    def still_being_written(path):
        answer = real(path)
        if path.name == "growing.jpg":
            _touch_later(path, b"part one, part two")
        return answer

    monkeypatch.setattr(content_index, "hash_file", still_being_written)
    outcome = content_index.index_new_files(
        conn, pack_id, dest, [f"{IMG_FOLDER_NAME}/model.jpg", "link.stl", "gone.jpg", "growing.jpg"]
    )

    assert outcome.hashed == 0 and outcome.changed_while_reading == 1 and outcome.unreadable == 0
    assert _rows(conn, pack_id) == {}


def test_a_stopped_pass_keeps_its_work_and_the_next_one_finishes_it(conn, config):
    files = {f"{n}.stl": bytes([n]) * 10 for n in range(5)}
    pack_id, dest = _pack(conn, config, "Pack", files)
    stop = threading.Event()

    first = index_pack(conn, pack_id, dest, cancel=stop, on_bytes=lambda _n: stop.set())

    assert not first.finished and first.hashed == 1
    assert _indexed_at(conn, pack_id) is None
    assert len(_rows(conn, pack_id)) == 1

    second = index_pack(conn, pack_id, dest)
    assert (second.hashed, second.unchanged) == (4, 1)
    assert second.finished and _indexed_at(conn, pack_id) is not None


def test_deleting_a_pack_deletes_its_rows(conn, config):
    pack_id, dest = _pack(conn, config, "Pack", {"a.stl": b"a"})
    index_pack(conn, pack_id, dest)

    with conn:
        conn.execute("DELETE FROM packs WHERE id = ?", (pack_id,))

    assert conn.execute("SELECT COUNT(*) FROM pack_files").fetchone()[0] == 0


# --- library-wide ---


def test_the_library_pass_indexes_only_what_no_pass_has_finished(conn, config):
    done_id, done = _pack(conn, config, "Done", {"a.stl": b"a"})
    index_pack(conn, done_id, done)
    todo_id, _ = _pack(conn, config, "Todo", {"b.stl": b"bb"})
    _touch_later(done / "a.stl", b"changed, but this pass will not look")

    result = index_library(config)

    assert result.packs_indexed == 1
    assert set(_rows(conn, todo_id)) == {"b.stl"}
    assert _rows(conn, done_id)["a.stl"].sha256 == _sha(b"a")

    every = index_library(config, every_pack=True)
    assert every.packs_indexed == 2 and every.files_hashed == 1 and every.files_unchanged == 1
    assert _rows(conn, done_id)["a.stl"].sha256 == _sha(b"changed, but this pass will not look")



class _PausedIn:
    """Presses Pause while the pack `name` is being read, and keeps the
    packs the pass says it finished."""

    def __init__(self, cancel, name):
        self.finished, self._cancel, self._name, self._reading = [], cancel, name, None

    def scan_finished(self, total_packs): ...

    def pack_started(self, index, total, name):
        self._reading = name

    def bytes_read(self, count):
        if self._reading == self._name:
            self._cancel.set()

    def pack_finished(self, index, total, name, result):
        self.finished.append(name)


def test_a_pack_a_pause_cuts_off_is_not_reported_finished(conn, config):
    """Paused part-way through a pack, the import's stage must not read
    278 / 11,772 where 277 packs are indexed, with the pack cut off
    reported finished. The count comes right on Resume, which settles it
    from the database - but a paused import's page is what says how far
    it got."""
    _pack(conn, config, "First", {"a.stl": b"a"})
    second_id, _ = _pack(conn, config, "Second", {"b.stl": b"b", "c.stl": b"c"})
    stop = threading.Event()
    progress = _PausedIn(stop, "Second")

    result = index_library(config, progress, cancel=stop)

    assert progress.finished == ["First"]
    assert result.packs_indexed == 1 and result.stopped
    assert _indexed_at(conn, second_id) is None


class _NicenessWhileReading:
    def __init__(self):
        self.seen = set()

    def scan_finished(self, total_packs): ...

    def pack_started(self, index, total, name): ...

    def bytes_read(self, count):
        self.seen.add((niceness_of_this_thread(), niceness_of_the_main_thread()))

    def pack_finished(self, index, total, name, result): ...


def test_the_library_pass_reads_in_the_background_and_a_run_s_one_pack_does_not(conn, config):
    """The whole library's pass is background work and lowers the thread it
    runs in - only that one. A run indexing the one pack it just filed has a
    person waiting on it, and stays where it is."""
    _pack(conn, config, "Library", {"a.stl": b"a" * 100})
    library = _NicenessWhileReading()

    in_a_thread(lambda: index_library(config, library))
    filed_id, filed = _pack(conn, config, "Filed", {"b.stl": b"b" * 100})
    run = set()
    index_pack(conn, filed_id, filed, on_bytes=lambda count: run.add(niceness_of_this_thread()))

    assert library.seen == {(background(), niceness_of_the_main_thread())}
    assert run == {niceness_of_the_main_thread()}

def test_the_library_pass_skips_a_pack_that_is_not_on_disk(conn, config):
    pack_id, dest = _pack(conn, config, "Gone", {"a.stl": b"a"})
    (dest / "a.stl").unlink()
    dest.rmdir()

    result = index_library(config)

    assert result.packs_indexed == 0
    assert result.skipped and "Gone" in result.skipped[0]
    assert _indexed_at(conn, pack_id) is None


def test_the_library_pass_reports_coverage(conn, config):
    first, a = _pack(conn, config, "A", {"a.stl": b"12345"})
    _pack(conn, config, "B", {"b.stl": b"123"})
    index_pack(conn, first, a)

    coverage = library_db.content_index_coverage(conn)

    assert (coverage.packs, coverage.indexed_packs, coverage.files, coverage.bytes) == (2, 1, 1, 5)


def test_a_database_at_schema_31_gains_the_index_empty(config):
    """The migration adds the table and the column and reads nothing:
    every existing pack arrives unindexed, which is the truth."""
    config.config_path.mkdir(parents=True, exist_ok=True)
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        conn.execute("DROP TABLE pack_files")
        conn.execute("ALTER TABLE packs DROP COLUMN files_indexed_at")
        conn.execute("PRAGMA user_version = 31")
        conn.commit()

        library_db.initialize_schema(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 32
        assert conn.execute("SELECT COUNT(*) FROM pack_files").fetchone()[0] == 0
        columns = {row[1] for row in conn.execute("PRAGMA table_info(packs)")}
        assert "files_indexed_at" in columns
    finally:
        conn.close()
