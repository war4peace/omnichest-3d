"""Dates in the future set back on the way in: a run gives a file or
folder a download brought in dated ahead the newest date of its pack, as
the Extensions and dates step would, so none reaches the library. Every
download is a real zip the real 7z extracts, which restores the dates the
zip holds, as it did for stl_lib's *Novel Dawn*, 76 files dated 2044."""

from __future__ import annotations

import errno
import logging
import os
import time
import zipfile
from pathlib import Path

import pytest

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index, future_dates
from omnichest3d.execution.journal import read_journal
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import overlap_choices
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import RealUnitOutcome

from tests.unit.test_runner import _doom_shaper

AHEAD = (2044, 3, 1, 12, 0, 0)
PAST = (2023, 12, 1, 9, 30, 0)
AHEAD_NS = 2_340_000_000 * 10**9  # 2044


@pytest.fixture
def cfg(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
        render_after_run=False,
    )
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
    finally:
        conn.close()
    return config


def _stl(word: str) -> bytes:
    return f"solid {word}\n".encode() * 40


def _download(cfg, name: str, entries: dict[str, tuple[tuple[int, ...], bytes | None]]) -> Path:
    """A zip in stl_dl, each entry with its date; None for a folder's."""
    path = cfg.stl_dl_path / name
    with zipfile.ZipFile(path, "w") as zf:
        for entry, (date_time, data) in entries.items():
            info = zipfile.ZipInfo(entry, date_time=date_time)
            if data is None:
                info.external_attr = (0o40775 << 16) | 0x10
                data = b""
            zf.writestr(info, data)
    return path


def _pack_dir(cfg, name: str) -> Path:
    return cfg.stl_out_path / UNSORTED_CATEGORY_NAME / name


def _mtime(path: Path) -> int:
    return os.lstat(path).st_mtime_ns


def _indexed(cfg, name: str) -> dict[str, int]:
    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]
        return {f.relative_path: f.mtime_ns for f in library_db.pack_files(conn, pack_id)}
    finally:
        conn.close()


def _still_listed(cfg) -> int:
    conn = library_db.connect(cfg.config_path)
    try:
        return len(future_dates.listed(conn, library_folders.folder_at(conn, cfg.stl_out_path)).found)
    finally:
        conn.close()


def _dates_journaled(cfg, report) -> list[str]:
    return [
        e["detail"]
        for e in read_journal(cfg.config_path, report.run_id)
        if e["op"] == "cleanup" and "dated in the future" in (e["detail"] or "")
    ]


def _result(report, name):
    return next(r for r in report.results if r.unit.display_name == name)


# --- a new pack -------------------------------------------------------------------------


def test_a_new_pack_arrives_with_its_files_and_folders_dated_ahead_set_to_its_newest(cfg):
    _download(
        cfg,
        "Knight.zip",
        {
            "Knight/knight.stl": (PAST, _stl("knight")),
            "Knight/parts/": (AHEAD, None),
            "Knight/parts/arm.stl": (AHEAD, _stl("arm")),
            "Knight/parts/leg.stl": (AHEAD, _stl("leg")),
        },
    )

    report = run_batch(cfg)

    pack = _pack_dir(cfg, "Knight")
    assert _result(report, "Knight").outcome is RealUnitOutcome.EXTRACTED
    newest = _mtime(pack / "knight.stl")
    assert newest < time.time_ns()
    assert _mtime(pack / "parts/arm.stl") == _mtime(pack / "parts/leg.stl") == newest
    assert _mtime(pack / "parts") == newest
    # The index read them with the date they have, so the step lists none.
    assert _indexed(cfg, "Knight") == {"knight.stl": newest, "parts/arm.stl": newest, "parts/leg.stl": newest}
    assert _still_listed(cfg) == 0
    assert _dates_journaled(cfg, report) == [
        f"2 files and 1 folder dated in the future set to {future_dates.said(newest)}"
    ]


def test_a_pack_every_file_of_which_is_ahead_gets_the_moment_it_comes_in(cfg):
    _download(cfg, "Undead.zip", {"Undead/a.stl": (AHEAD, _stl("a")), "Undead/b.stl": (AHEAD, _stl("b"))})
    start = time.time_ns()

    run_batch(cfg)

    pack = _pack_dir(cfg, "Undead")
    given = _mtime(pack / "a.stl")
    assert start <= given <= time.time_ns()
    assert _mtime(pack / "b.stl") == given
    assert _still_listed(cfg) == 0


def test_a_picture_beside_the_archive_dated_ahead_is_set_back_with_the_pack(cfg):
    _download(cfg, "Knight.zip", {"Knight/knight.stl": (PAST, _stl("knight"))})
    picture = cfg.stl_dl_path / "Knight.jpg"
    picture.write_bytes(b"\xff\xd8\xff\xe0" + b"\0" * 60)
    os.utime(picture, ns=(AHEAD_NS, AHEAD_NS))

    run_batch(cfg)

    pack = _pack_dir(cfg, "Knight")
    assert _mtime(pack / "Knight.jpg") == _mtime(pack / "knight.stl")


def test_a_pack_with_nothing_ahead_is_left_as_it_came(cfg):
    _download(cfg, "Knight.zip", {"Knight/knight.stl": (PAST, _stl("knight"))})

    report = run_batch(cfg)

    assert _dates_journaled(cfg, report) == []


def test_a_date_that_cannot_be_set_never_fails_the_download(cfg, monkeypatch, caplog):
    _download(cfg, "Knight.zip", {"Knight/knight.stl": (PAST, _stl("knight")), "Knight/arm.stl": (AHEAD, _stl("arm"))})

    def refused(path, set_to_ns):
        raise OSError(errno.EIO, "Input/output error", str(path))

    monkeypatch.setattr(future_dates, "set_date", refused)
    caplog.set_level(logging.WARNING, logger="omnichest3d.execution.future_dates")

    report = run_batch(cfg)

    assert _result(report, "Knight").outcome is RealUnitOutcome.EXTRACTED
    assert _mtime(_pack_dir(cfg, "Knight") / "arm.stl") > future_dates.cutoff_ns()
    assert "could not set back the date of" in caplog.text
    # Left for the step, which lists it.
    assert _still_listed(cfg) == 1


# --- files added to a pack there before -------------------------------------------------


def _pack(cfg, files: dict[str, bytes], name: str, dated_ns: int) -> Path:
    folder = _pack_dir(cfg, name)
    for relative_path, data in files.items():
        (folder / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative_path).write_bytes(data)
        os.utime(folder / relative_path, ns=(dated_ns, dated_ns))
    reconcile_library(cfg)
    content_index.index_library(cfg)
    return folder


def _add(cfg, unit_name: str, pack: str) -> None:
    report = run_dry_run(cfg)
    up = next(up for up in report.unit_plans if up.unit.display_name == unit_name)
    conn = library_db.connect(cfg.config_path)
    try:
        pack_id = conn.execute("SELECT id FROM packs WHERE display_name = ?", (pack,)).fetchone()[0]
    finally:
        conn.close()
    overlap_choices.set_choice(
        cfg.config_path, unit_id=up.unit.unit_id, choice=overlap_choices.ADD, pack_id=pack_id,
        pack_name=pack, source_name=unit_name,
    )


def test_a_file_added_to_a_pack_takes_the_packs_newest_date(cfg):
    dated = 1_701_423_000 * 10**9  # 2023-12-01
    pack = _pack(cfg, {"body.stl": _stl("body"), "arm.stl": _stl("arm")}, "Dragon", dated)
    _download(
        cfg,
        "Dragon v2.zip",
        {
            "body.stl": (PAST, _stl("body")),
            "arm.stl": (PAST, _stl("arm")),
            "leg.stl": (AHEAD, _stl("leg")),
        },
    )
    _add(cfg, "Dragon v2", "Dragon")

    report = run_batch(cfg)

    assert _result(report, "Dragon v2").added_to == "Dragon"
    assert _mtime(pack / "leg.stl") == dated
    assert _indexed(cfg, "Dragon")["leg.stl"] == dated
    assert _still_listed(cfg) == 0
    assert _dates_journaled(cfg, report) == [f"1 file dated in the future set to {future_dates.said(dated)}"]


def test_a_pack_sets_loose_cover_dated_ahead_takes_the_packs_newest_date(cfg):
    config = cfg
    _doom_shaper(config)
    cover = config.stl_dl_path / "H3rb Creator - Doom Shaper TDAR.jpg"
    os.utime(cover, ns=(AHEAD_NS, AHEAD_NS))

    report = run_batch(config)

    (formed,) = report.pack_sets
    assert "is the cover" in formed.detail
    indexed = _indexed(config, "H3rb Creator - Doom Shaper")
    given = indexed.pop("H3rb Creator - Doom Shaper.jpg")
    pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / "H3rb Creator - Doom Shaper"
    assert _mtime(pack / "H3rb Creator - Doom Shaper.jpg") == given == max(indexed.values())


# --- the rule ----------------------------------------------------------------------------


def test_a_file_joining_a_pack_whose_every_file_is_ahead_gets_the_day_it_came_in(tmp_path):
    conn = library_db.connect(tmp_path)
    try:
        library_db.initialize_schema(conn)
        joined = tmp_path / "leg.stl"
        joined.write_bytes(b"leg")
        os.utime(joined, ns=(AHEAD_NS, AHEAD_NS))

        done = future_dates.set_back_joining(conn, 1, [joined], accepted_at="2024-05-06T07:08:09+00:00")
    finally:
        conn.close()

    came_in = future_dates.accepted_ns("2024-05-06T07:08:09+00:00")
    assert _mtime(joined) == came_in
    assert (done.files, done.folders, done.today, done.set_to_ns) == (1, 0, 0, came_in)


def test_the_journal_says_today_where_the_share_refused_the_date_chosen(tmp_path, monkeypatch):
    tree = tmp_path / "Knight"
    tree.mkdir()
    (tree / "arm.stl").write_bytes(b"arm")
    os.utime(tree / "arm.stl", ns=(AHEAD_NS, AHEAD_NS))
    real_utime = os.utime

    def owned_by_another(path, times=None, *, ns=None, follow_symlinks=True):
        if ns is not None:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_utime(path, times)

    monkeypatch.setattr(future_dates.os, "utime", owned_by_another)

    done = future_dates.set_back_in_tree(tree)

    assert done.today == 1
    assert done.describe().endswith(
        ", 1 of them to today's date: the share lets only their owner choose another"
    )
