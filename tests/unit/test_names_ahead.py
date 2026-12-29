"""Pack names worked out ahead: the server works each library's renames
out before its page asks, while no job that changes packs runs, and the
page reads what was worked out."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_library_writers import _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames
from omnichest3d.webui import names_ahead
from omnichest3d.webui.app import create_app
from omnichest3d.webui.names_ahead import NamesAhead, slots_busy, work_out_ahead
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner


@pytest.fixture
def models(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Gambrel", "Isaac_Curtis")
    _pack(tmp_path / "Models", "Gambrel", "Hollow Kettle")
    reconcile_library(config)
    conn = _conn(config)
    try:
        pack = conn.execute("SELECT id, folder_id FROM packs WHERE display_name = 'Isaac_Curtis'").fetchone()
    finally:
        conn.close()
    return config, pack["folder_id"], pack["id"]


def _never(*args, **kwargs):
    raise AssertionError("worked out again")


def test_the_names_are_worked_out_ahead_and_the_page_reads_them(models, monkeypatch, tmp_path):
    config, library_id, pack_id = models
    conn = _conn(config)
    try:
        first = work_out_ahead(conn, config)
        # Nothing changed: nothing worked out again.
        again = work_out_ahead(conn, config)
        library = library_folders.folder(conn, library_id)
        with monkeypatch.context() as m:
            m.setattr(pack_renames, "rule_counts", _never)
            m.setattr(pack_renames, "work_out", _never)
            names = pack_renames.library_names(conn, library, load_with_override(config.config_path))
        # Renamed by hand on its page: worked out again at the next look.
        gambrel = tmp_path / "Models" / "Gambrel"
        (gambrel / "Isaac_Curtis").rename(gambrel / "Isaac Curtis")
        library_db.set_pack_name(conn, pack_id, "Isaac Curtis", str(gambrel / "Isaac Curtis"))
        changed = work_out_ahead(conn, config)
    finally:
        conn.close()

    assert library_id in first
    assert again == []
    assert [r.old_name for r in names.renames.renames] == ["Isaac_Curtis"]
    assert changed == [library_id]


def test_a_switch_changed_is_worked_out_again(models):
    config, library_id, _ = models
    conn = _conn(config)
    try:
        work_out_ahead(conn, config)
        pack_renames.switch_rule(conn, library_folders.folder(conn, library_id), NameRule.UNDERSCORES, False)
        changed = work_out_ahead(conn, config)
        names = pack_renames.library_names(
            conn, library_folders.folder(conn, library_id), load_with_override(config.config_path)
        )
    finally:
        conn.close()

    assert changed == [library_id]
    assert names.renames.renames == ()


def test_a_library_last_found_read_only_is_passed_over(models, monkeypatch):
    config, library_id, _ = models
    conn = _conn(config)
    try:
        with conn:
            conn.execute("UPDATE library_folders SET read_only = 1 WHERE id = ?", (library_id,))
        monkeypatch.setattr(pack_renames, "work_out_ahead", lambda conn, library, db: library.id == library_id)
        worked_out = work_out_ahead(conn, config)
    finally:
        conn.close()

    assert worked_out == []


def test_nothing_is_worked_out_while_a_job_that_changes_packs_runs(models, monkeypatch):
    config, library_id, _ = models
    import_jobs, pipeline_jobs = PipelineJobRunner(), PipelineJobRunner()
    release = threading.Event()
    assert import_jobs.start("library_import", lambda cancel: release.wait(5) and "done")
    try:
        busy = slots_busy(import_jobs, pipeline_jobs)
        monkeypatch.setattr(names_ahead, "work_out_ahead", _never)
        assert busy()
        assert NamesAhead(config, busy).look() == []
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while busy() and time.monotonic() < deadline:
        time.sleep(0.01)
    monkeypatch.undo()

    assert library_id in NamesAhead(config, busy).look()


def test_a_page_asking_while_they_are_worked_out_waits_for_them():
    kept = pack_renames._Kept()
    started, calls, results = threading.Event(), [], []

    def work():
        calls.append(1)
        started.set()
        time.sleep(0.2)
        return "names"

    first = threading.Thread(target=lambda: results.append(kept.get(7, "packs", work)))
    first.start()
    started.wait(5)
    results.append(kept.get(7, "packs", work))
    first.join()

    assert len(calls) == 1
    assert sorted(results, key=lambda r: r[1]) == [("names", False), ("names", True)]


def test_one_result_is_kept_for_each_library_however_many():
    kept = pack_renames._Kept()
    for library_id in range(1, 7):
        kept.get(library_id, ("packs", library_id), lambda library_id=library_id: library_id)

    assert [kept.get(i, ("packs", i), _never) for i in range(1, 7)] == [(i, False) for i in range(1, 7)]
    # A library's packs changed: its own result is replaced, not another's.
    assert kept.get(3, ("packs", "changed"), lambda: "new") == ("new", True)
    assert kept.get(4, ("packs", 4), _never) == (4, False)


def test_the_server_starts_it_and_stops_it(models):
    config, _, _ = models
    with TestClient(create_app(config)):
        running = [t for t in threading.enumerate() if t.name == "names-ahead"]
        assert running and running[0].is_alive()
    running[0].join(5)

    assert not running[0].is_alive()
