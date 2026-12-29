"""Pack folders read several at once, in a process of their own, and
handed back in order (execution/read_ahead.py)."""

import dataclasses
import errno
import logging
import os
import signal
import time
from pathlib import Path

import pytest

from omnichest3d import library_db, settings
from omnichest3d.config import Config
from omnichest3d.execution import junk, read_ahead
from omnichest3d.execution.read_ahead import WORTH_A_PROCESS, ReadAhead
from omnichest3d.execution.reconcile import reconcile_library


def _who(number, folder=None):
    """Where it was read, and a wait that has the later ones end first."""
    time.sleep(0.02 if number % 4 == 0 else 0)
    if folder is not None:
        (folder / str(number)).open("a").write("x")
    return number, os.getpid()


def _fails(number):
    if number == 3:
        raise PermissionError(errno.EACCES, "Permission denied", "/share/pack")
    if number == 5:
        raise LookupError("not an error of the share's")
    return number


MANY = WORTH_A_PROCESS + 8


def test_the_answers_come_in_order_from_another_process():
    with ReadAhead(_who, [(n,) for n in range(MANY)], 8) as ahead:
        answers = [ahead.answer(n) for n in range(MANY)]
        process = ahead._process
        assert process.is_alive()

    assert [number for number, _pid in answers] == list(range(MANY))
    assert {pid for _number, pid in answers} == {process.pid}
    assert not process.is_alive()


@pytest.mark.parametrize(("count", "at_once"), [(WORTH_A_PROCESS - 1, 16), (MANY, 1)])
def test_a_short_list_and_one_at_once_are_read_here(count, at_once):
    with ReadAhead(_who, [(n,) for n in range(count)], at_once) as ahead:
        assert [ahead.answer(n) for n in range(count)] == [(n, os.getpid()) for n in range(count)]


def test_an_error_is_raised_for_its_own_item_alone():
    with ReadAhead(_fails, [(n,) for n in range(MANY)], 4) as ahead:
        for n in range(MANY):
            if n == 3:
                with pytest.raises(PermissionError) as refused:
                    ahead.answer(n)
                assert (refused.value.errno, refused.value.filename) == (errno.EACCES, "/share/pack")
            elif n == 5:
                with pytest.raises(RuntimeError, match="LookupError: not an error of the share's"):
                    ahead.answer(n)
            else:
                assert ahead.answer(n) == n


def test_what_was_read_ahead_is_read_again_when_asked(tmp_path):
    with ReadAhead(_who, [(n, tmp_path) for n in range(MANY)], 4) as ahead:
        # Ten, and on until the next has been asked for: one that came in
        # early asks for nothing more when it is taken.
        taken = 0
        while taken < 10 or ahead._next == taken:
            ahead.answer(taken)
            taken += 1
        while not (tmp_path / str(taken)).exists():
            time.sleep(0.01)
        ahead.ask_again()
        assert [ahead.answer(n)[0] for n in range(taken, MANY)] == list(range(taken, MANY))

    assert (tmp_path / str(taken - 1)).read_text() == "x"  # taken before, and not read again
    assert (tmp_path / str(taken)).read_text() == "xx"


def test_the_rest_are_read_here_when_the_process_dies(caplog):
    with ReadAhead(_who, [(n,) for n in range(MANY)], 4) as ahead:
        first = ahead.answer(0)
        os.kill(ahead._process.pid, signal.SIGKILL)
        with caplog.at_level(logging.WARNING, logger=read_ahead.__name__):
            rest = [ahead.answer(n) for n in range(1, MANY)]

    assert first[1] != os.getpid()
    assert [number for number, _pid in rest] == list(range(1, MANY))
    assert rest[-1][1] == os.getpid()
    assert len([r for r in caplog.records if "has ended" in r.message]) == 1


# --- a library read so ---------------------------------------------------


def _config(home: Path) -> Config:
    (home / "config").mkdir(parents=True)
    return Config(
        stl_dl_path=home / "stl_dl",
        stl_tmp_path=home / "stl_tmp",
        stl_out_path=home / "stl_out",
        config_path=home / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(10**18, 10**18))


def _library(home: Path, at_once: int) -> tuple[Config, object, dict]:
    """A library of fifty packs read once, changed by hand in every way a
    reading tells apart, and read again `at_once`."""
    cfg = _config(home)
    out = cfg.stl_out_path
    for n in range(50):
        for part in range(1 + n % 3):
            _write(out / f"Cat {n % 4}" / f"Pack {n:02d}" / f"part {part}.stl", f"{n} {part}".encode())
        if n % 5 == 0:
            _write(out / f"Cat {n % 4}" / f"Pack {n:02d}" / "cover.jpg", f"picture {n}".encode())
    _write(out / "Cat 1" / "Pack 01" / "Arms" / "left.stl", b"left arm")
    _write(out / "Cat 1" / "Pack 01" / "Arms" / "right.stl", b"right arm, longer")
    conn = library_db.connect(cfg.database_path)
    try:
        library_db.initialize_schema(conn)
        settings.save(conn, settings.PACKS_AT_ONCE, str(at_once), user_id=None)
    finally:
        conn.close()
    reconcile_library(cfg)

    (out / "Cat 2" / "Pack 02").rename(out / "Cat 3" / "Pack two")  # moved and renamed
    (out / "Cat 1" / "Pack 01" / "Arms").rename(out / "Cat 0" / "Arms")  # out of its pack
    _write(out / "Cat 3" / "Pack 03" / "new.stl", b"one more")
    (out / "Cat 0" / "Pack 08" / "part 0.stl").unlink()
    _write(out / "Cat 1" / "Pack 05" / "part 0.stl", b"another size altogether")
    for file in (out / "Cat 3" / "Pack 07").iterdir():
        file.unlink()
    (out / "Cat 3" / "Pack 07").rmdir()  # gone
    _write(out / "Cat 0" / "Newcomer" / "a.stl", b"new here")
    (out / "Cat 0" / "Pack 12" / "Nothing" / "in it").mkdir(parents=True)
    os.mkdir(os.fsencode(out / "Cat 0" / "Pack 16") + b"/Caf\xe9")  # a name in no UTF-8
    _write(out / "Cat 0" / "note.txt", b"in the wrong place")
    result = reconcile_library(cfg)

    conn = library_db.connect(cfg.database_path)
    try:
        rows = {
            table: [
                tuple(str(value).replace(str(home), "") for value in row)
                for row in conn.execute(f"SELECT {columns} FROM {table} ORDER BY {columns}")
            ]
            for table, columns in {
                # The id of a pack made of a folder moved out of another is
                # of the second it was made in (library_db.split_unit_id):
                # its kind alone is compared.
                "packs": "id, display_name, stl_out_path, "
                         "CASE WHEN unit_id LIKE 'split-%' THEN 'split' ELSE unit_id END, missing_since IS NOT NULL",
                "models": "id, pack_id, relative_path, ext, size_bytes",
                "pack_covers": "pack_id, relative_path, source, source_sha1",
            }.items()
        }
    finally:
        conn.close()
    return cfg, result, rows


def test_several_at_once_find_what_one_at_a_time_finds(tmp_path, monkeypatch, caplog):
    """The proof: the same library, changed by hand in every way a reading
    tells apart, read one at a time and 16 at once."""
    started = []
    monkeypatch.setattr(ReadAhead, "_start", lambda self, real=ReadAhead._start: (started.append(1), real(self)))
    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        _cfg, alone, rows_alone = _library(tmp_path / "alone", 1)
        assert started == []
        logged_alone = [r.getMessage().replace(str(tmp_path / "alone"), "") for r in caplog.records]
        caplog.clear()
        _cfg, together, rows_together = _library(tmp_path / "together", 16)
        assert started == [1, 1]
        logged_together = [r.getMessage().replace(str(tmp_path / "together"), "") for r in caplog.records]

    assert rows_together == rows_alone
    found = [
        {
            key: str(value).replace(str(home), "")
            for key, value in dataclasses.asdict(
                dataclasses.replace(result, access=None, run_id="")
            ).items()
        }
        for result, home in ((alone, tmp_path / "alone"), (together, tmp_path / "together"))
    ]
    assert found[0] == found[1]
    assert (len(alone.moved), len(alone.folders_carried), len(alone.adopted)) == (1, 1, 1)
    assert len(alone.missing_on_disk) == 1
    assert (alone.models_added, alone.models_resized, alone.models_removed) == (1, 1, 1)
    # What the other process could not name is in this one's log.
    assert logged_together == logged_alone and any("Caf\\xe9" in line for line in logged_alone)
    assert together.access.unnamed_count == alone.access.unnamed_count == 1


def test_the_junk_look_walks_several_at_once_and_finds_the_same(tmp_path, monkeypatch):
    found = []
    started: list[int] = []
    for at_once in (1, 16):
        cfg, _result, _rows = _library(tmp_path / str(at_once), at_once)
        conn = library_db.connect(cfg.database_path)
        try:
            folder_id = conn.execute("SELECT id FROM library_folders").fetchone()[0]
        finally:
            conn.close()
        monkeypatch.setattr(ReadAhead, "_start", lambda self, real=ReadAhead._start: (started.append(1), real(self)))
        looked = junk.look_for_junk(cfg, folder_id)
        monkeypatch.undo()
        assert (looked.finished, looked.walked, len(started)) == (True, 51, int(at_once > 1))
        record = look_files(cfg)
        found.append([(f.pack_id, f.path, f.kind, f.size_bytes) for f in record])
    assert found[0] == found[1]
    assert [path for _pack, path, _kind, _size in found[0]] == ["Nothing"]


def look_files(cfg: Config):
    from omnichest3d import library_folders

    conn = library_db.connect(cfg.database_path)
    try:
        library = library_folders.folders(conn)[0]
        return junk.load(cfg.config_path, library).files
    finally:
        conn.close()
