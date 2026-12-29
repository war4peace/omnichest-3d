"""A library that goes while its thumbnails are drawn: its share drops
and leaves the mount point empty, or it is set aside. The pass stops
there, records nothing of the models it did not reach, says so, and a
later pass draws them. Until then every one of them was recorded as a
file that could not be read."""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_thumbnailing import _write_cube_stl
from tests.unit.test_webui_import import _csrf, _login_as_admin, _wait
from omnichest3d import cli, library_db
from omnichest3d.execution import library_import
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.webui.app import create_app

STL_LIB, MODELS = 1, 2


@pytest.fixture
def two(tmp_path):
    """stl_lib with six cubes in six packs, and Models with two."""
    config = _config(tmp_path)
    for library, packs in (("stl_lib", 6), ("Models", 2)):
        for number in range(packs):
            pack = tmp_path / library / "Cat" / f"{library} {number}"
            pack.mkdir(parents=True)
            _write_cube_stl(pack / "cube.stl")
    reconcile_library(config)
    return config


def _drawn(config) -> dict[int, int]:
    """How many models of each library have a thumbnail."""
    conn = _conn(config)
    try:
        return dict(
            conn.execute(
                "SELECT p.folder_id, COUNT(t.model_id) FROM models m JOIN packs p ON p.id = m.pack_id "
                "LEFT JOIN images.thumbnails t ON t.model_id = m.id GROUP BY p.folder_id"
            ).fetchall()
        )
    finally:
        conn.close()


def _failures(config) -> int:
    conn = _conn(config)
    try:
        return conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0]
    finally:
        conn.close()


def _unmount(tmp_path) -> None:
    """As a share that dropped: its folder gone, its mount point left."""
    (tmp_path / "stl_lib").rename(tmp_path / "away")
    (tmp_path / "stl_lib").mkdir()


def _mount(tmp_path) -> None:
    (tmp_path / "stl_lib").rmdir()
    (tmp_path / "away").rename(tmp_path / "stl_lib")


def _thumbnails_stage(client) -> str:
    page = client.get(f"/admin/libraries?library={STL_LIB}").text
    stage = page[page.index("<strong>Thumbnails</strong>") :]
    return stage[: stage.index("</li>")]


def _after(monkeypatch, drawn: int, do) -> None:
    """`do` once the pass has recorded its `drawn`th thumbnail."""
    real, seen = library_db.record_thumbnail, []

    def record(conn, *args, **kwargs):
        real(conn, *args, **kwargs)
        seen.append(1)
        if len(seen) == drawn:
            do(conn)

    monkeypatch.setattr(library_db, "record_thumbnail", record)


@pytest.mark.parametrize("workers", [1, 2])
def test_a_share_that_drops_ends_the_pass_and_leaves_the_rest_to_a_later_one(two, tmp_path, monkeypatch, workers):
    config = replace(two, thumbnail_workers=workers, render_in_workers=workers > 1)
    with monkeypatch.context() as patched:
        _after(patched, 2, lambda _conn: _unmount(tmp_path))
        result = generate_missing_thumbnails(config, folder_id=STL_LIB)

    # What the workers had drawn before the drop is kept.
    drawn = _drawn(two)[STL_LIB]
    assert 2 <= drawn <= 2 + workers
    assert (result.processed_models, result.rendered_count, result.skipped_count) == (drawn, drawn, 0)
    assert _failures(two) == 0
    said = result.stopped()
    assert said.startswith(f"Stopped after {drawn} of 6 models: “stl_lib” is not there (")
    assert said.endswith("What it drew is kept. Start thumbnails draws the rest once the library is back.")

    _mount(tmp_path)
    again = generate_missing_thumbnails(config, folder_id=STL_LIB)

    assert (again.rendered_count, again.stopped(), again.away) == (6 - drawn, "", ())
    assert _drawn(two)[STL_LIB] == 6 and _failures(two) == 0


def test_a_library_set_aside_while_it_is_drawn_is_drawn_no_further(two, monkeypatch):
    _after(monkeypatch, 2, lambda conn: library_db.set_library_folders_aside(conn, [STL_LIB]))

    result = generate_missing_thumbnails(two, folder_id=STL_LIB)

    assert _drawn(two)[STL_LIB] == 2 and _failures(two) == 0
    assert result.stopped().startswith("Stopped after 2 of 6 models: “stl_lib” is set aside, ")


def test_a_pass_of_every_library_goes_on_with_the_others(two, tmp_path, monkeypatch, capsys):
    """The command line's, which then says what it left and fails."""
    _after(monkeypatch, 2, lambda _conn: _unmount(tmp_path))
    monkeypatch.setattr(cli.Config, "from_env", lambda: two)

    code = cli.main(["thumbnails"])

    assert code == 1
    assert _drawn(two) == {STL_LIB: 2, MODELS: 2} and _failures(two) == 0
    said = capsys.readouterr().out
    assert said.startswith("Thumbnail backfill stopped. Rendered 4 thumbnail(s) across 4 model(s).")
    assert "“stl_lib” is not there (" in said and "Run it again once the library is back." in said


def test_a_library_that_is_not_there_when_the_pass_begins_is_passed_over_and_said(two, tmp_path):
    _unmount(tmp_path)

    result = generate_missing_thumbnails(two, folder_id=STL_LIB)

    assert (result.processed_models, result.dropped, result.stopped()) == (0, False, "")
    (said,) = result.away
    assert said.startswith("“stl_lib” is not there (")
    assert _failures(two) == 0


def test_the_job_draws_the_other_libraries_and_then_fails_with_what_it_left(two, tmp_path, monkeypatch):
    """As Check them fails: a failed job is what the helpers' menus tell
    of."""
    config = replace(two, thumbnail_workers=1, render_in_workers=False)
    for library in (STL_LIB, MODELS):
        library_import.run_library_import(
            config,
            library_import.ImportTracker(),
            start_thumbnails=lambda: library_import.THUMBNAILS_PAUSED,
            folder_id=library,
        )
    with TestClient(create_app(config)) as client:
        _login_as_admin(client)
        with monkeypatch.context() as patched:
            _after(patched, 2, lambda _conn: _unmount(tmp_path))
            token = _csrf(client.get("/admin/libraries").text)
            client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": token})
            _wait(client.app.state.thumbnail_backfill_jobs)
        job = client.app.state.thumbnail_backfill_jobs.current

        assert job.status == "failed"
        assert job.error.startswith("Stopped drawing thumbnails.\nstl_lib: Stopped after 2 of 6 models: “stl_lib” is")
        assert "\nModels: rendered 2 thumbnails across 2 models." in job.error
        # Said once, though the job asked for it again after Models.
        assert job.error.count("stl_lib: ") == 1
        assert _drawn(two) == {STL_LIB: 2, MODELS: 2} and _failures(two) == 0
        stage = _thumbnails_stage(client)
        assert '<pre class="job-output job-error">Stopped after 2 of 6 models: “stl_lib” is not there (' in stage
        assert "4 models pending." in stage

        _mount(tmp_path)
        token = _csrf(client.get("/admin/libraries").text)
        client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": token})
        _wait(client.app.state.thumbnail_backfill_jobs)

        assert client.app.state.thumbnail_backfill_jobs.current.status == "succeeded"
        assert "job-error" not in _thumbnails_stage(client)
        assert _drawn(two)[STL_LIB] == 6
