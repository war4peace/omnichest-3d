"""Where the two database files live and where their copies go.

Unset, nothing moves: the database stays in the config folder and its
copies in `backups/` beside it, as on every installation so far. Set,
every connection opens the database folder, while the choice files, the
run files and the step reports stay in the config folder. A backup
folder the admin names may hold anything, so only the copies this tool
wrote are ever removed from it.
"""

from __future__ import annotations

import dataclasses
import logging
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest

from tests.unit.test_cut_off_run import _cut_off
from tests.unit.test_appdata import _database
from tests.unit.test_library_settings import _refusal
from omnichest3d import appdata, library_db
from omnichest3d.cli import main
from omnichest3d.config import Config
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution.runner import run_batch
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.execution.cut_off_run import tidy
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning.dryrun import run_dry_run

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path, **folders) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        render_after_run=False,
        **folders,
    )


_ENVIRON = {
    "OMNICHEST_STL_DL_PATH": "/scratch/dl",
    "OMNICHEST_STL_TMP_PATH": "/scratch/tmp",
    "OMNICHEST_STL_OUT_PATH": "/scratch/out",
    "OMNICHEST_CONFIG_PATH": "/scratch/config",
}


# --- the settings ------------------------------------------------------------


def test_unset_the_database_and_its_copies_stay_where_they_always_were():
    config = Config.from_env(_ENVIRON)

    assert config.database_path == config.config_path
    assert config.backup_path == config.config_path / "backups"
    assert config.backup_folder_is_ours


def test_both_folders_are_named_from_the_environment_and_empty_is_unset():
    named = Config.from_env({**_ENVIRON, "OMNICHEST_DATABASE_PATH": "/database", "OMNICHEST_BACKUP_PATH": "/backups"})
    beside = Config.from_env({**_ENVIRON, "OMNICHEST_DATABASE_PATH": "/database", "OMNICHEST_BACKUP_PATH": "  "})
    empty = Config.from_env({**_ENVIRON, "OMNICHEST_DATABASE_PATH": "", "OMNICHEST_BACKUP_PATH": ""})

    assert (named.database_path, named.backup_path) == (Path("/database"), Path("/backups"))
    assert not named.backup_folder_is_ours
    assert beside.backup_path == Path("/database/backups") and beside.backup_folder_is_ours
    assert (empty.database_path, empty.backup_path) == (Path("/scratch/config"), Path("/scratch/config/backups"))


def test_a_config_moved_to_another_folder_takes_an_unset_database_with_it(tmp_path):
    """A configuration moved onto a copy this way must never be left
    pointing at the live database."""
    moved = dataclasses.replace(Config.from_env(_ENVIRON), config_path=tmp_path)

    assert moved.database_path == tmp_path
    assert moved.backup_path == tmp_path / "backups"


# --- a database folder named without the move ---------


def _in_environment(tmp_path, monkeypatch) -> tuple[Path, Path]:
    """The environment `serve` starts from, OMNICHEST_DATABASE_PATH naming a
    folder of its own: (the config folder, the database folder)."""
    for name, sub in (
        ("OMNICHEST_STL_DL_PATH", "stl_dl"),
        ("OMNICHEST_STL_TMP_PATH", "stl_tmp"),
        ("OMNICHEST_STL_OUT_PATH", "stl_out"),
        ("OMNICHEST_CONFIG_PATH", "config"),
        ("OMNICHEST_DATABASE_PATH", "database"),
    ):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(name, str(tmp_path / sub))
    return tmp_path / "config", tmp_path / "database"


def _a_database_in(folder: Path) -> None:
    conn = library_db.connect(folder)
    library_db.initialize_schema(conn)
    conn.close()


@pytest.mark.parametrize(
    ("in_config", "in_named", "starts"),
    [(False, False, True), (True, False, False), (False, True, True), (True, True, True)],
    ids=["a-new-installation", "named-without-the-move", "moved", "moved-and-the-old-kept"],
)
def test_a_database_folder_named_without_the_move_stops_the_program(
    tmp_path, monkeypatch, capsys, in_config, in_named, starts
):
    """Every connect makes what it does not find: started anyway, the
    server served two empty files, the sign-in page of a tool that knew
    nothing, and said nothing."""
    config_folder, named = _in_environment(tmp_path, monkeypatch)
    if in_config:
        _a_database_in(config_folder)
    if in_named:
        _a_database_in(named)

    code = main(["status"])

    assert (code == 0) is starts
    if not starts:
        assert code == 2
        assert capsys.readouterr().err == (
            f"omnichest3d: OMNICHEST_DATABASE_PATH names {named}, which holds no database, and {config_folder} holds "
            "one. Move omnichest3d.db and thumbnails.db there with the server stopped, or unset "
            "OMNICHEST_DATABASE_PATH. Nothing was done.\n"
        )
        assert list(named.iterdir()) == []
    assert (named / "omnichest3d.db").exists() is starts


def test_a_folder_with_a_restore_pending_is_the_database_s_though_a_stopped_swap_left_it_none(tmp_path):
    """A start stopped between moving the old file aside and putting the
    copy's in: refused, the next start could not finish the swap, and the
    refusal said to move files that were there."""
    from omnichest3d import database_restore

    named = tmp_path / "database"
    named.mkdir()
    config = _config(tmp_path, database_folder=named)
    _a_database_in(config.config_path)
    assert appdata.database_left_behind(config) is not None

    (named / database_restore.PENDING).write_text("{}", encoding="utf-8")

    assert appdata.database_left_behind(config) is None


def test_the_server_refuses_it_too_before_it_opens_the_database(tmp_path, caplog):
    """`serve` refuses it before the app is made; any other start of the
    app meets the same refusal in its lifespan, logged."""
    from fastapi.testclient import TestClient

    from omnichest3d.config import ConfigError
    from omnichest3d.webui.app import create_app

    named = tmp_path / "database"
    named.mkdir()
    config = _config(tmp_path, database_folder=named)
    _a_database_in(config.config_path)

    with caplog.at_level(logging.ERROR), pytest.raises(ConfigError, match="which holds no database"):
        with TestClient(create_app(config)):
            pass

    assert any("OMNICHEST_DATABASE_PATH names" in record.getMessage() for record in caplog.records)
    assert list(named.iterdir()) == []


# --- every part of the tool opens the database folder ------------------------


def test_a_run_its_tidy_up_and_the_thumbnails_use_the_database_folder(tmp_path, monkeypatch):
    config = _config(tmp_path, database_folder=tmp_path / "database")
    with zipfile.ZipFile(config.stl_dl_path / "Dragon.zip", "w") as zf:
        zf.writestr("Dragon/dragon.stl", _tetrahedron())

    report = run_dry_run(config)
    assert [up.unit.display_name for up in report.unit_plans] == ["Dragon"]

    # Cut off before the download is deleted: the one run a tidy-up takes
    # back (tests/unit/test_cut_off_run.py).
    def interrupted(journal, unit_id, display_name, raw_path, stl_dl_root):
        raise RuntimeError(f"simulated interrupt before deleting {display_name}'s source")

    monkeypatch.setattr(runner_mod, "_delete_source", interrupted)
    run_batch(config)
    generate_missing_thumbnails(config)

    assert sorted(p.name for p in config.database_path.iterdir() if p.suffix == ".db") == [
        "omnichest3d.db",
        "thumbnails.db",
    ]
    # The run's files stay with the rest of the app's state.
    assert not (config.config_path / "omnichest3d.db").exists()
    assert not (config.config_path / "thumbnails.db").exists()
    assert (config.config_path / "runs" / "current.json").exists()
    assert _count(config, "SELECT COUNT(*) FROM packs") == 1
    assert _count(config, "SELECT COUNT(*) FROM images.thumbnails") == 1

    _cut_off(config)
    result = tidy(config)

    assert result.taken_back == ["Dragon"]
    assert _count(config, "SELECT COUNT(*) FROM packs") == 0


def _count(config, sql: str) -> int:
    conn = library_db.connect(config.database_path)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _tetrahedron() -> bytes:
    import struct

    facets = [
        ((0, 0, 0), (1, 0, 0), (0, 1, 0)),
        ((0, 0, 0), (0, 1, 0), (0, 0, 1)),
        ((0, 0, 0), (0, 0, 1), (1, 0, 0)),
        ((1, 0, 0), (0, 0, 1), (0, 1, 0)),
    ]
    body = b"".join(struct.pack("<12fH", 0, 0, 0, *a, *b, *c, 0) for a, b, c in facets)
    return b"\0" * 80 + struct.pack("<I", len(facets)) + body


def test_a_library_may_not_overlap_the_database_or_its_copies(tmp_path):
    config = _config(tmp_path, database_folder=tmp_path / "database", backup_folder=tmp_path / "copies")
    for folder in ("database", "copies"):
        (tmp_path / folder).mkdir()
    reconcile_library(config)
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    try:
        database = _refusal(conn, config, tmp_path / "database")
        copies = _refusal(conn, config, tmp_path / "copies")
    finally:
        conn.close()

    assert database.endswith("is inside the folder the database lives in.")
    assert copies.endswith("is inside the folder the database's backups go into.")


# --- a backup folder the admin named -----------------------------------------


def test_in_a_named_backup_folder_only_the_tool_s_own_copies_are_removed(tmp_path, caplog):
    """The folder may be a share holding another program's databases, or
    the admin's own copies under names of their choosing: a copy is one
    named `omnichest3d-...` AND stamped by backup_to, and only those are
    counted and pruned."""
    copies = tmp_path / "copies"
    config = _config(tmp_path, backup_folder=copies)
    for days in range(5):
        _database(copies / f"omnichest3d-2026111{days}-040000.db", mtime_days=days, stamped_days=days)
    _database(copies / "omnichest3d-by-hand.db", mtime_days=30, made_by=None)  # the name, no stamp
    _database(copies / "plex-library.db", mtime_days=40, stamped_days=40)  # a stamp-like table, not the name
    _database(copies / "other-app/data.db", mtime_days=40)
    (copies / "readme.txt").write_text("the share's own notes")

    with caplog.at_level(logging.INFO, logger="omnichest3d.appdata"):
        pruned = appdata.prune_copies(config)

    assert [copy.path.name for copy in pruned.removed] == [
        "omnichest3d-20261113-040000.db",
        "omnichest3d-20261114-040000.db",
    ]
    assert sorted(p.name for p in copies.iterdir()) == [
        "omnichest3d-20261110-040000.db",
        "omnichest3d-20261111-040000.db",
        "omnichest3d-20261112-040000.db",
        "omnichest3d-by-hand.db",
        "other-app",
        "plex-library.db",
        "readme.txt",
    ]
    # Somebody else's files are not this tool's to list in its log.
    assert not any("not database backups" in record.getMessage() for record in caplog.records)


def test_the_default_backups_folder_keeps_its_own_rule(tmp_path):
    """`backups/` beside the database holds only copies, the hand-made
    ones among them, so there any database file counts."""
    config = _config(tmp_path)
    for days in range(4):
        _database(config.backup_path / f"pre-change-{days}.db", mtime_days=days)

    pruned = appdata.prune_copies(config)

    assert [copy.path.name for copy in pruned.removed] == ["pre-change-3.db"]


def test_db_backup_into_a_named_backup_folder_stays_beside_the_daily_copies(tmp_path, monkeypatch, capsys):
    for name, sub in (
        ("OMNICHEST_STL_DL_PATH", "stl_dl"),
        ("OMNICHEST_STL_TMP_PATH", "stl_tmp"),
        ("OMNICHEST_STL_OUT_PATH", "stl_out"),
        ("OMNICHEST_CONFIG_PATH", "config"),
        ("OMNICHEST_DATABASE_PATH", "database"),
        ("OMNICHEST_BACKUP_PATH", "copies"),
    ):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(name, str(tmp_path / sub))
    copies = tmp_path / "copies"
    for days in range(1, 4):
        _database(copies / f"omnichest3d-old-{days}.db", mtime_days=days, stamped_days=days)
    _database(copies / "someone-else.db", mtime_days=9)
    main(["status"])

    assert main(["db", "backup", str(copies / "omnichest3d-today.db")]) == 0

    assert (tmp_path / "database" / "omnichest3d.db").exists()
    assert not (tmp_path / "config" / "omnichest3d.db").exists()
    # Made by hand, it is not counted: the three daily copies are the
    # number kept, and all stay.
    assert sorted(p.name for p in copies.iterdir()) == [
        "omnichest3d-old-1.db",
        "omnichest3d-old-2.db",
        "omnichest3d-old-3.db",
        "omnichest3d-today.db",
        "someone-else.db",
    ]
    assert "removed the older backup" not in capsys.readouterr().out

