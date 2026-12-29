"""Thumbnails held per library.

A library brought in to be cleaned up first has its thumbnails held: the
backfill passes over its models, owed previews included, until an admin
starts them. Its thumbnail stage, the Import page's panel, the pre-check,
the run's confirmation and the run's summary all say so, since a new pack
filed into it waits with the rest."""

from __future__ import annotations

import ast
import re
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import omnichest3d
from tests.unit.test_library_choice import MODELS, _download, _libraries
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn, _owed, _read_only, _writable_again
from tests.unit.test_thumbnailing import _write_cube_stl
from tests.unit.test_webui_import import _csrf, _login_as_admin, _wait
from omnichest3d import library_db, library_folders
from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution import thumbnailing
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.execution.thumbnailing import count_missing_thumbnails, generate_missing_thumbnails
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.render import render_dry_run_html
from omnichest3d.webui.app import create_app
from omnichest3d.webui import routes_admin_libraries
from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner
from omnichest3d.webui.job_payloads import ThumbnailPass
from omnichest3d.webui.routes_admin_jobs import _chain_thumbnail_backfill, restart_thumbnail_backfill

STL_LIB = 1


def _cubes(tmp_path):
    """stl_lib holds Cat/Elf and Models holds Cat/Dragon, each one real
    cube, adopted."""
    config = _config(tmp_path)
    for library, name in (("stl_lib", "Elf"), ("Models", "Dragon")):
        pack = tmp_path / library / "Cat" / name
        pack.mkdir(parents=True)
        _write_cube_stl(pack / "cube.stl")
    reconcile_library(config)
    return config


def _model(config, library: int) -> int:
    conn = _conn(config)
    try:
        return conn.execute(
            "SELECT m.id FROM models m JOIN packs p ON p.id = m.pack_id WHERE p.folder_id = ?", (library,)
        ).fetchone()[0]
    finally:
        conn.close()


def _hold(config, library: int, user_id=None) -> None:
    conn = _conn(config)
    try:
        library_folders.hold_thumbnails(conn, library_folders.folder(conn, library), user_id=user_id)
    finally:
        conn.close()


def _release(config, library: int) -> None:
    conn = _conn(config)
    try:
        library_folders.release_thumbnails(conn, library_folders.folder(conn, library))
    finally:
        conn.close()


def _has_thumbnail(config, model_id: int) -> bool:
    conn = _conn(config)
    try:
        return library_db.get_thumbnail_data(conn, model_id) is not None
    finally:
        conn.close()


# --- every reader of what is left to render asks the hold ---

#: SQL that finds models still to render: no thumbnail, or a preview owed.
_STILL_TO_RENDER = re.compile(r"t\.model_id IS NULL|preview_owed = 1")

#: Readers that may leave the hold out, and why. A held library's own
#: thumbnail stage says what it is owed, held or not.
PER_LIBRARY = {
    "count_previews_owed": "one library's owed previews, which its own stage shows",
    "thumbnail_debt": "one library's debt, which its own stage shows",
    "initialize_schema": "creates the partial index on preview_owed; reads nothing",
    "pack_models_to_draw": (
        "one pack's, for Read again and the pack page, which ask the hold themselves - to say the "
        "thumbnails wait, or not to ask a cell again"
    ),
}


def _calls(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == name


def _readers() -> dict[str, bool]:
    """Every function in the package whose SQL looks for models still to
    render: name -> whether it asks whether the library's thumbnails wait,
    through library_db.thumbnails_wait_sql - held, or awaiting the review
    of its first reading. Its docstring is not its SQL."""
    found = {}
    for path in Path(omnichest3d.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.FunctionDef):
                continue
            docstring = ast.get_docstring(node, clean=False)
            text = "\n".join(
                n.value
                for n in ast.walk(node)
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value != docstring
            )
            if _STILL_TO_RENDER.search(text):
                found[node.name] = any(_calls(n, "thumbnails_wait_sql") for n in ast.walk(node))
    return found


def test_the_one_definition_asks_the_hold_and_the_review():
    sql = library_db.thumbnails_wait_sql("f")

    assert "f.thumbnails_held_at IS NOT NULL" in sql
    assert "li.status = 'review'" in sql and "li.folder_id = f.id" in sql
    assert "f.set_aside_at IS NOT NULL" in sql


def test_every_reader_of_what_is_left_to_render_asks_the_hold():
    """The rule carried to every sibling (the library-folders plan's
    lesson): a sixth reader that forgets the hold would render a week of
    the held library's models."""
    found = _readers()

    assert {"list_models_missing_thumbnails", "list_models_owing_previews", "count_models_missing_thumbnails"} <= set(
        found
    )
    assert sorted(name for name, asks in found.items() if not asks and name not in PER_LIBRARY) == []
    assert sorted(set(PER_LIBRARY) - set(found)) == [], "no longer reads it: take it off PER_LIBRARY"


#: Readers that may leave a pack whose folder is gone in, and why.
GONE_LEFT_IN = {
    "initialize_schema": PER_LIBRARY["initialize_schema"],
    "pack_models_to_draw": "one pack's, for Read again, which refuses a pack whose folder is gone, and its page",
}


def _readers_of_gone() -> dict[str, bool]:
    """As _readers: name -> whether its SQL passes over a pack whose
    folder is gone, by `missing_since` or the one list of such packs,
    `_GONE_PACKS`."""
    found = {}
    for path in Path(omnichest3d.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.FunctionDef):
                continue
            docstring = ast.get_docstring(node, clean=False)
            text = "\n".join(
                n.value
                for n in ast.walk(node)
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value != docstring
            )
            if _STILL_TO_RENDER.search(text):
                found[node.name] = "missing_since" in text or any(
                    isinstance(n, ast.Name) and n.id == "_GONE_PACKS" for n in ast.walk(node)
                )
    return found


def test_every_reader_of_what_is_left_to_render_passes_over_a_gone_pack():
    """A pack whose folder is gone keeps its models, and each pass tried
    them and warned it could not read them."""
    found = _readers_of_gone()

    assert {"list_models_missing_thumbnails", "thumbnail_debt", "count_previews_owed"} <= set(found)
    assert sorted(name for name, asks in found.items() if not asks and name not in GONE_LEFT_IN) == []
    assert sorted(set(GONE_LEFT_IN) - set(found)) == [], "no longer reads it: take it off GONE_LEFT_IN"


def test_the_models_of_a_pack_whose_folder_is_gone_are_owed_nothing_until_it_comes_back(tmp_path, caplog):
    import shutil

    config = _cubes(tmp_path)
    elf, exts = _model(config, STL_LIB), tuple(thumbnailing._RENDERERS.keys())
    conn = _conn(config)
    try:
        elf_pack = conn.execute("SELECT pack_id FROM models WHERE id = ?", (elf,)).fetchone()[0]
        library_db.record_missing_packs(conn, (elf_pack,), ())
    finally:
        conn.close()
    shutil.rmtree(tmp_path / "stl_lib" / "Cat" / "Elf")

    generate_missing_thumbnails(config)

    assert _has_thumbnail(config, _model(config, MODELS))
    assert not _has_thumbnail(config, elf)
    assert "Elf" not in caplog.text
    conn = _conn(config)
    try:
        assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0
        assert library_db.thumbnail_debt(conn, exts, STL_LIB) == (0, 0)
        assert library_db.thumbnail_debt(conn, exts) == (0, 0)
        assert library_db.count_models_missing_thumbnails(conn, exts) == 0
        with conn:
            conn.execute("UPDATE models SET preview_owed = 1 WHERE id = ?", (elf,))
        assert library_db.count_previews_owed(conn, STL_LIB) == 0
        assert library_db.list_models_owing_previews(conn, exts, STL_LIB) == []

        library_db.record_missing_packs(conn, (), (elf_pack,))

        assert [row["id"] for row in library_db.list_models_missing_thumbnails(conn, exts, STL_LIB)] == [elf]
        assert library_db.thumbnail_debt(conn, exts, STL_LIB) == (1, 0)
        assert library_db.count_models_missing_thumbnails(conn, exts) == 1
        assert library_db.count_previews_owed(conn, STL_LIB) == 1
        assert [row["id"] for row in library_db.list_models_owing_previews(conn, exts, STL_LIB)] == [elf]
    finally:
        conn.close()


# --- the backfill ---


def test_the_backfill_passes_over_a_held_library_and_renders_the_others(tmp_path):
    config = _cubes(tmp_path)
    _hold(config, MODELS)

    generate_missing_thumbnails(config)

    assert _has_thumbnail(config, _model(config, STL_LIB))
    assert not _has_thumbnail(config, _model(config, MODELS))
    assert not (tmp_path / "Models" / "Cat" / "Dragon" / IMG_FOLDER_NAME).exists()

    _release(config, MODELS)
    generate_missing_thumbnails(config)

    assert _has_thumbnail(config, _model(config, MODELS))


def test_a_library_no_longer_configured_is_neither_drawn_nor_counted_until_it_comes_back(tmp_path):
    """A library taken out of the variable - or one a restored copy knew
    and this server does not - is set aside, and the backfill reads
    nothing of it and writes nothing into it, whoever starts it;
    configured again, it is drawn."""
    both = _cubes(tmp_path)
    stl_lib_only = _config(tmp_path, "stl_lib")

    generate_missing_thumbnails(stl_lib_only)

    conn = _conn(stl_lib_only)
    try:
        assert library_folders.folder(conn, MODELS).set_aside_at is not None
        assert [library.id for library in library_folders.to_render(conn)] == [STL_LIB]
    finally:
        conn.close()
    assert _has_thumbnail(both, _model(both, STL_LIB))
    assert not _has_thumbnail(both, _model(both, MODELS))
    assert not (tmp_path / "Models" / "Cat" / "Dragon" / IMG_FOLDER_NAME).exists()
    assert count_missing_thumbnails(stl_lib_only) == 0
    # Named on its own, as the WebUI's backfill names each library.
    generate_missing_thumbnails(stl_lib_only, folder_id=MODELS)
    assert not _has_thumbnail(both, _model(both, MODELS))

    generate_missing_thumbnails(both)

    assert _has_thumbnail(both, _model(both, MODELS))


def test_the_backfills_count_leaves_a_held_library_out_and_its_own_stage_does_not(tmp_path):
    config = _cubes(tmp_path)
    _hold(config, MODELS)

    conn = _conn(config)
    try:
        own = thumbnailing.thumbnail_debt(conn, MODELS)
    finally:
        conn.close()

    assert count_missing_thumbnails(config) == 1
    assert own.owed == 1


def test_an_owed_preview_in_a_held_library_waits_with_its_thumbnails(tmp_path, monkeypatch):
    config = _cubes(tmp_path)
    model_id = _model(config, MODELS)
    _read_only(monkeypatch, tmp_path / "Models")
    generate_missing_thumbnails(config)
    assert _owed(config, model_id) == 1
    _hold(config, MODELS)
    _writable_again(monkeypatch)

    generate_missing_thumbnails(config)

    assert _owed(config, model_id) == 1
    assert not (tmp_path / "Models" / "Cat" / "Dragon" / IMG_FOLDER_NAME).exists()


def test_finding_a_held_library_writable_starts_nothing(tmp_path, monkeypatch):
    config = _cubes(tmp_path)
    _read_only(monkeypatch, tmp_path / "Models")
    generate_missing_thumbnails(config)
    _hold(config, MODELS)

    with TestClient(create_app(config)) as client:
        _writable_again(monkeypatch)
        conn = _conn(config)
        try:
            library_folders.look_at_every_library(conn)
        finally:
            conn.close()
        time.sleep(0.3)
        started = client.app.state.thumbnail_backfill_jobs.current

    assert started is None


# --- the import's hand-off ---


def test_the_import_hands_nothing_off_for_a_held_library_and_says_so(tmp_path):
    config = _cubes(tmp_path)
    _hold(config, MODELS)
    started = []

    summary = import_mod.run_library_import(
        config,
        import_mod.ImportTracker(),
        start_thumbnails=lambda: started.append(True) or import_mod.THUMBNAILS_STARTED,
        folder_id=MODELS,
    )

    conn = _conn(config)
    try:
        latest = library_db.latest_import(conn, MODELS)
    finally:
        conn.close()
    stage = next(s for s in import_mod.stages_from_json(latest["stages"]) if s.key == "thumbnails")
    assert started == []
    assert stage.lines == ("Thumbnails are paused for this library: start them here when it is ready.",)
    assert summary.endswith("\nThumbnails are paused for this library. Start them on the Libraries page.")


# --- the Libraries page ---


@pytest.fixture
def client(tmp_path):
    config = _cubes(tmp_path)
    for library in (STL_LIB, MODELS):
        import_mod.run_library_import(
            config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=library
        )
    with TestClient(create_app(config)) as c:
        c.config = config
        _login_as_admin(c)
        yield c


def _says(section: str, state: str, waits: str | None = None) -> bool:
    """Whether the Thumbnails stage's line, the Prepare tab's, says
    `state`, and `waits` where its items would be."""
    stage = section[section.index("<strong>Thumbnails</strong>") :]
    stage = stage[: stage.index("</li>")]
    said = f'<span class="pipeline-state">{state}</span>' in stage
    return said and (waits is None or f'<span class="pipeline-items">{waits}</span>' in stage)


def _section(client, library: int) -> str:
    # The library's own tab (the Libraries page's tabs): the page draws
    # one library's panel at a time.
    page = " ".join(client.get(f"/admin/libraries?library={library}").text.split())
    return page[page.index(f'id="import-library-{library}"') :]


def test_pause_holds_the_library_and_its_stage_says_paused(client):
    csrf = _csrf(client.get("/admin/libraries").text)

    r = client.post(f"/admin/libraries/{MODELS}/thumbnails/hold", data={"csrf_token": csrf}, follow_redirects=False)

    assert r.status_code == 303 and r.headers["location"] == f"/admin/libraries?library={MODELS}"
    conn = _conn(client.config)
    try:
        held = library_folders.folder(conn, MODELS)
        users = library_db.list_users(conn)
    finally:
        conn.close()
    assert held.thumbnails_held_at is not None and held.thumbnails_held_by == users[0]["id"]
    models = _section(client, MODELS)
    assert "They were paused <time" in models
    assert _says(models, "Paused.", "1 model pending.")
    assert models.count(">Start thumbnails</button>") == 1
    # Not paused, and owed a model no backfill is rendering: its stage's
    # own Start thumbnails, which a second would only repeat (one name
    # for both, and one address).
    other = _section(client, STL_LIB)
    assert other.count(">Start thumbnails</button>") == 1
    assert f'action="/admin/libraries/{STL_LIB}/thumbnails/start"' in other
    assert f'action="/admin/libraries/{MODELS}/thumbnails/start"' in models
    assert "Pause thumbnails" not in other and "paused:" not in other
    assert "Thumbnails are paused for this library" not in other


def test_start_releases_the_hold_and_renders_them(client):
    _hold(client.config, MODELS)
    csrf = _csrf(client.get("/admin/libraries").text)

    r = client.post(f"/admin/libraries/{MODELS}/thumbnails/start", data={"csrf_token": csrf}, follow_redirects=False)
    job = _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    assert r.status_code == 303
    assert job.status == "succeeded"
    assert _has_thumbnail(client.config, _model(client.config, MODELS))
    conn = _conn(client.config)
    try:
        assert library_folders.folder(conn, MODELS).thumbnails_held_at is None
    finally:
        conn.close()


def test_a_restart_keeps_the_hold(client, tmp_path):
    _hold(client.config, MODELS)

    with TestClient(create_app(client.config)) as again:
        again.post(
            "/login",
            data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(again.get("/login").text)},
        )
        page = " ".join(again.get(f"/admin/libraries?library={MODELS}").text.split())

    assert "They were paused <time" in page


def test_an_unknown_or_set_aside_library_is_404(client):
    csrf = _csrf(client.get("/admin/libraries").text)

    assert client.post("/admin/libraries/99/thumbnails/hold", data={"csrf_token": csrf}).status_code == 404


# --- a backfill already rendering ---


def test_holding_while_the_backfill_renders_starts_its_pass_again(tmp_path):
    """A pass renders from the list it asked for when it started - a week,
    at a library of 1.2 million files - so the hold is taken by starting
    it again."""
    config = _cubes(tmp_path)
    jobs = PipelineJobRunner()
    jobs.start("thumbnail_backfill", lambda cancel: cancel.wait(10) and "stopped")
    first = jobs.current

    assert restart_thumbnail_backfill(config, jobs)
    deadline = time.time() + 30
    # A job's state is replaced as it changes; its cancel Event is its own.
    while time.time() < deadline and (jobs.current.cancel is first.cancel or jobs.current.status == "running"):
        time.sleep(0.05)

    assert first.cancel.is_set()
    assert jobs.current.cancel is not first.cancel and jobs.current.status == "succeeded"


def test_a_restart_for_one_library_leaves_another_librarys_pass_alone(tmp_path):
    """A pass is one library's: a forget in another does not start it
    again."""

    config = _cubes(tmp_path)
    jobs = PipelineJobRunner()
    jobs.start("thumbnail_backfill", lambda cancel: cancel.wait(10) and "stopped")
    jobs.attach_payload(ThumbnailPass(STL_LIB, "stl_lib"))

    assert restart_thumbnail_backfill(config, jobs, MODELS) is False
    assert not jobs.current.cancel.is_set()
    jobs.cancel()
    _wait(jobs)


def test_with_nothing_running_there_is_nothing_to_start_again(tmp_path):
    assert restart_thumbnail_backfill(_cubes(tmp_path), PipelineJobRunner()) is False


# --- one library at a time ---


def _passes(monkeypatch, behave):
    """The backfill's passes, with generate_missing_thumbnails replaced:
    each call recorded by the library it renders, and answered by
    `behave(folder_id, cancel, nth)` - nth, that library's how-manieth."""
    from omnichest3d.webui import routes_admin_jobs

    calls: list[int | None] = []

    def fake(cfg, *, on_progress=None, cancel=None, folder_id=None, attempted=None):
        calls.append(folder_id)
        return behave(folder_id, cancel, calls.count(folder_id))

    monkeypatch.setattr(routes_admin_jobs, "generate_missing_thumbnails", fake)
    return calls


def _until(condition, timeout=10.0):
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "the condition never came about"
        time.sleep(0.01)


def test_start_on_a_tab_renders_its_library_and_no_other(client):
    """*Start thumbnails* on one library's tab must not resume the
    backfill over another library that an admin paused."""
    for library in (STL_LIB, MODELS):
        _hold(client.config, library)
    csrf = _csrf(client.get("/admin/libraries").text)

    client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": csrf})
    job = _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    assert job.status == "succeeded"
    assert _has_thumbnail(client.config, _model(client.config, STL_LIB))
    assert not _has_thumbnail(client.config, _model(client.config, MODELS))
    assert job.summary.splitlines()[:2] == [
        "Finished drawing thumbnails.",
        "stl_lib: rendered 1 thumbnail across 1 model.",
    ]
    assert _says(_section(client, MODELS), "Paused.", "1 model pending.")


def test_libraries_render_one_after_another_in_the_order_they_were_started(tmp_path, monkeypatch):
    from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult
    from omnichest3d.webui import routes_admin_jobs

    config = _cubes(tmp_path)
    for library in (STL_LIB, MODELS):
        _hold(config, library)
    _release(config, MODELS)
    time.sleep(0.01)
    _release(config, STL_LIB)
    calls = _passes(monkeypatch, lambda folder, cancel, nth: ThumbnailBackfillResult(processed_models=int(nth == 1)))
    jobs = PipelineJobRunner()

    assert routes_admin_jobs.start_thumbnail_backfill(config, jobs) == "started"
    job = _wait(jobs)

    # Models, started first; then stl_lib; then Models once more, for what
    # a run may have filed into it while stl_lib rendered - found done.
    assert calls == [MODELS, STL_LIB, MODELS]
    assert [line for line in job.summary.splitlines() if ": rendered" in line] == [
        "Models: rendered 0 thumbnails across 1 model.",
        "stl_lib: rendered 0 thumbnails across 1 model.",
    ]


def test_one_library_is_rendered_in_one_pass(tmp_path, monkeypatch):
    """Found done, a library is asked again only once another pass has
    done work: alone, it is asked once."""
    from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult
    from omnichest3d.webui import routes_admin_jobs

    config = _cubes(tmp_path)
    _hold(config, STL_LIB)
    calls = _passes(monkeypatch, lambda folder, cancel, nth: ThumbnailBackfillResult(processed_models=1))
    jobs = PipelineJobRunner()

    routes_admin_jobs.start_thumbnail_backfill(config, jobs)
    _wait(jobs)

    assert calls == [MODELS]


def test_pausing_the_library_rendering_moves_the_backfill_to_the_next(client, monkeypatch):
    """Its tab's *Pause thumbnails* stops that library's pass after the
    model in hand; the backfill goes on to the next library started, and
    the one rendering is the only tab that says rendering."""
    from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult

    rendering = threading.Event()

    def behave(folder, cancel, nth):
        if folder == MODELS:
            rendering.set()
            _until(cancel.is_set)
        return ThumbnailBackfillResult(processed_models=1)

    calls = _passes(monkeypatch, behave)
    for library in (STL_LIB, MODELS):
        _hold(client.config, library)
    csrf = _csrf(client.get("/admin/libraries").text)
    client.post(f"/admin/libraries/{MODELS}/thumbnails/start", data={"csrf_token": csrf})
    rendering.wait(10)
    client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": csrf})
    models, stl_lib = _section(client, MODELS), _section(client, STL_LIB)

    client.post(f"/admin/libraries/{MODELS}/thumbnails/hold", data={"csrf_token": csrf})
    job = _wait(client.app.state.thumbnail_backfill_jobs)

    assert _says(models, "Processing…") and "Pause thumbnails" in models
    assert _says(stl_lib, "Waiting.", "1 model pending until the thumbnails of “Models” are done.")
    assert not _says(stl_lib, "Processing…")
    # Waiting its turn is going too.
    assert "Pause thumbnails" in stl_lib and "Start thumbnails" not in stl_lib
    assert calls == [MODELS, STL_LIB]
    assert job.status == "succeeded"
    assert job.summary.splitlines()[:4] == [
        "Finished drawing thumbnails.",
        "Models: paused after it rendered 0 thumbnails across 1 model.",
        _took(job.summary, 2),
        "stl_lib: rendered 0 thumbnails across 1 model.",
    ]
    assert _says(_section(client, MODELS), "Paused.", "1 model pending.")


def _thumbnails_log(section: str) -> str:
    """The lines the Thumbnails stage's click opens, "" without a log."""
    stage = section[section.index("<strong>Thumbnails</strong>") :]
    stage = stage[: stage.index("</li>")]
    found = re.search(r'<pre class="pipeline-log">(.*?)</pre>', stage, re.S)
    return found.group(1) if found else ""


def test_each_library_s_tab_shows_its_own_pass_s_log_once_the_backfill_has_ended(client):
    """A library's tab must not show, under its own summary, the
    backfill's last lines, which may be another library's. A tab shows
    its own pass's lines."""
    _release(client.config, MODELS)
    csrf = _csrf(client.get("/admin/libraries").text)

    client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": csrf})
    job = _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    assert job.status == "succeeded"
    # The library pressed first, then the other: Models' lines are not
    # the job's last.
    assert [line for line in job.summary.splitlines() if ": rendered" in line] == [
        "stl_lib: rendered 1 thumbnail across 1 model.",
        "Models: rendered 1 thumbnail across 1 model.",
    ]
    models, stl_lib = _thumbnails_log(_section(client, MODELS)), _thumbnails_log(_section(client, STL_LIB))
    assert "Scanning “Models” for models with no thumbnail..." in models and "stl_lib" not in models
    assert "Scanning “stl_lib” for models with no thumbnail..." in stl_lib and "“Models”" not in stl_lib
    assert "cube.stl" in models and "cube.stl" in stl_lib


def _took(summary: str, index: int) -> str:
    line = summary.splitlines()[index]
    assert line.startswith("Took ")
    return line


def test_pausing_the_last_library_rendering_ends_the_backfill(client, monkeypatch):
    from omnichest3d.execution.thumbnailing import ThumbnailBackfillResult

    rendering = threading.Event()

    def behave(folder, cancel, nth):
        rendering.set()
        _until(cancel.is_set)
        return ThumbnailBackfillResult()

    calls = _passes(monkeypatch, behave)
    _hold(client.config, STL_LIB)
    csrf = _csrf(client.get("/admin/libraries").text)
    client.post(f"/admin/libraries/{MODELS}/thumbnails/start", data={"csrf_token": csrf})
    rendering.wait(10)

    client.post(f"/admin/libraries/{MODELS}/thumbnails/hold", data={"csrf_token": csrf})
    job = _wait(client.app.state.thumbnail_backfill_jobs)

    assert calls == [MODELS]
    assert job.summary.splitlines() == [
        "Finished drawing thumbnails.",
        "Models: paused after it rendered 0 thumbnails across 0 models.",
    ]


# --- the tab offers what is going on ---

#: The Libraries page's status, polled.
_POLLED = 'hx-trigger="every 3s"'


def test_start_over_a_library_owed_nothing_offers_start_again_once_its_pass_ends(client):
    """Reported: *Start thumbnails* on stl_lib, owed nothing, ran a pass
    of 3 s that drew nothing, and its tab went on offering *Pause
    thumbnails* - "I see no progress"."""
    _hold(client.config, MODELS)
    csrf = _csrf(client.get("/admin/libraries").text)
    client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": csrf})
    _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)
    assert _has_thumbnail(client.config, _model(client.config, STL_LIB))

    client.post(f"/admin/libraries/{STL_LIB}/thumbnails/start", data={"csrf_token": csrf})
    job = _wait(client.app.state.thumbnail_backfill_jobs, timeout=60)

    assert job.status == "succeeded"
    page = client.get(f"/admin/libraries?library={STL_LIB}").text
    stl_lib = _section(client, STL_LIB)
    assert _says(stl_lib, "Done.")
    assert "Start thumbnails" in stl_lib and "Pause thumbnails" not in stl_lib
    assert "Thumbnails are paused for this library" not in stl_lib
    assert _POLLED not in page


def _imported(tmp_path):
    config = _cubes(tmp_path)
    for library in (STL_LIB, MODELS):
        import_mod.run_library_import(
            config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=library
        )
    return config


def _view(config, library: int, job) -> dict:
    """The library's part of the Libraries page with `job` in the backfill's
    slot."""
    conn = _conn(config)
    try:
        return routes_admin_libraries._library_context(
            conn, library_folders.folder(conn, library), None, import_mod.ImportTracker(), job
        )
    finally:
        conn.close()


def _backfill(rendering: int | None = None) -> JobState:
    """A backfill running: rendering that library, or none - between two
    passes, or before it has picked its first."""
    payload = None if rendering is None else ThumbnailPass(rendering, {STL_LIB: "stl_lib", MODELS: "Models"}[rendering])
    return JobState(action="thumbnail_backfill", status="running", started_at="", payload=payload)


def test_pause_is_offered_while_the_backfill_renders_the_library_or_will_reach_it(tmp_path):
    config = _imported(tmp_path)

    # Rendered now; waiting its turn; or with the backfill between two
    # passes - drawn after a press, before it has picked a library.
    for job in (_backfill(MODELS), _backfill(STL_LIB), _backfill()):
        view = _view(config, MODELS, job)
        assert view["thumbnails_going"] and view["thumbnails_reached"]
    # Owed, with no backfill running: Start, and nothing to poll for.
    idle = _view(config, MODELS, None)
    assert not idle["thumbnails_going"] and not idle["thumbnails_reached"]


def test_a_library_owed_nothing_offers_start_while_another_renders(tmp_path):
    config = _imported(tmp_path)
    generate_missing_thumbnails(config, folder_id=MODELS)

    view = _view(config, MODELS, _backfill(STL_LIB))

    assert not view["thumbnails_going"]
    assert view["views"]["thumbnails"].word == "done"
    # Polled as before: the backfill asks it again once another pass did
    # work, for what a run filed into it meanwhile.
    assert view["thumbnails_reached"]


def test_a_paused_library_offers_start_whatever_the_backfill_does(tmp_path):
    config = _imported(tmp_path)
    _hold(config, MODELS)

    for job in (None, _backfill(), _backfill(STL_LIB), _backfill(MODELS)):
        view = _view(config, MODELS, job)
        assert not view["thumbnails_going"] and not view["thumbnails_reached"]


def test_before_the_import_hands_them_off_pause_is_offered_while_not_paused(tmp_path):
    """So an import's end does not start them: the hold is pressed
    before."""
    config = _cubes(tmp_path)  # adopted, never imported

    assert _view(config, MODELS, None)["thumbnails_going"]
    _hold(config, MODELS)
    assert not _view(config, MODELS, None)["thumbnails_going"]


# --- said wherever a pack is filed into it ---


def test_the_library_cell_says_a_held_library_holds_its_thumbnails(tmp_path):
    config = _libraries(tmp_path)
    decided = _download(config, "Wyrm", category="Fantasy")
    offered = _download(config, "Basilisk", category="Robots", library=MODELS)
    other = _download(config, "Manticore")
    _hold(config, MODELS)

    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="t")

    line = "The thumbnails of Models are paused: this pack waits for them."
    assert line in re.search(rf'id="library-cell-{decided}".*?</div>', html, re.S).group(0)
    assert line in re.search(rf'id="library-cell-{offered}".*?</div>\s*</div>', html, re.S).group(0)
    assert "are paused" not in re.search(rf'id="library-cell-{other}".*?</div>\s*</div>', html, re.S).group(0)


def test_with_no_library_column_the_report_says_it_above_the_tables(tmp_path, monkeypatch):
    config = _libraries(tmp_path)
    _download(config, "Wyrm")
    _read_only(monkeypatch, tmp_path / "Models")
    _hold(config, STL_LIB)

    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="t")

    assert "library-cell" not in html
    assert "The thumbnails of stl_lib are paused: the packs filed there wait for them" in html


def test_the_runs_summary_names_the_held_library_it_filed_into(tmp_path):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category="Fantasy")
    _hold(config, MODELS)
    report = run_batch(config)
    jobs = PipelineJobRunner()

    note = _chain_thumbnail_backfill(config, report.summary.extracted_count, jobs, report.run_id)
    if jobs.current is not None:
        _wait(jobs, timeout=60)

    assert "The new packs filed into Models wait for their thumbnails: its thumbnails are paused." in note


# --- the schema ---


def test_a_database_at_schema_41_gains_the_hold_columns_unheld(tmp_path):
    config = _cubes(tmp_path)
    conn = _conn(config)
    try:
        conn.execute("DROP INDEX idx_library_folders_thumbnails_held_by")
        conn.execute("ALTER TABLE library_folders DROP COLUMN thumbnails_held_by")
        conn.execute("ALTER TABLE library_folders DROP COLUMN thumbnails_held_at")
        conn.execute("PRAGMA user_version = 41")
        conn.commit()
        library_db.initialize_schema(conn)
        rows = conn.execute("SELECT thumbnails_held_at, thumbnails_held_by FROM library_folders").fetchall()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 42
    assert [tuple(row) for row in rows] == [(None, None), (None, None)]


def test_hold_keeps_the_first_moment_and_admin(tmp_path):
    config = _cubes(tmp_path)
    _hold(config, MODELS, user_id=None)
    conn = _conn(config)
    try:
        first = library_folders.folder(conn, MODELS).thumbnails_held_at
        time.sleep(0.01)
        library_folders.hold_thumbnails(conn, library_folders.folder(conn, MODELS), user_id=None)
        again = library_folders.folder(conn, MODELS).thumbnails_held_at
        held = [library.label for library in library_folders.held_for_thumbnails(conn)]
    finally:
        conn.close()

    assert first == again
    assert held == ["Models"]


def test_the_import_page_has_no_thumbnail_panel_and_its_routes_are_gone(client):
    """Start every library's thumbnails goes, and with it the Import
    page's panel; each library's tab has its own Start and Pause, and
    What is running still stops every library's."""
    page = client.get("/admin/import").text

    assert "Thumbnail Backfill" not in page
    assert "Start every library's thumbnails" not in page
    assert "/admin/thumbnails/backfill" not in page
    assert client.get("/admin/thumbnails/backfill/status").status_code == 404
    token = _csrf(page)
    assert client.post("/admin/thumbnails/backfill", data={"csrf_token": token}).status_code in (404, 405)
