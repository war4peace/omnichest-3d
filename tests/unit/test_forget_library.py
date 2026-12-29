"""Forgetting a library.

Every row a library holds taken out of the database - packs, models, the
index of its files, marks, tags, covers, thumbnails, imports - and nothing
taken off its share: a library imported as it is, found wanting, may be
reworked by hand before it is imported again. The largest delete this tool
makes, so it goes a short transaction at a time, and the pop-up shows what
goes before anything does."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_thumbnailing import _write_cube_stl
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d.webui.job_payloads import Forgetting
from omnichest3d import library_db, library_folders
from omnichest3d.execution import forget_library as forget_mod
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution.forget_library import ForgetRefused, forget_library, forget_refusal, next_budget
from omnichest3d.execution.journal import JournalWriter
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.run_state import RunMeta, UnitRecord, write_current_run_pointer, write_run_meta
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import routes_admin_libraries
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

STL_LIB, MODELS = 1, 2


def _library(tmp_path) -> object:
    """stl_lib holds Cat/Elf; Models holds three packs in two categories,
    the first with three cubes. Both imported, so their files are
    indexed, and Models' rows carry everything a pack can: a thumbnail
    per model, a cover chosen by hand, a tag, marks of two accounts, and a
    print job linked to one of its models."""
    config = _config(tmp_path)
    for library, category, name, cubes in (
        ("stl_lib", "Cat", "Elf", 1),
        ("Models", "Cat", "Dragon", 3),
        ("Models", "Cat", "Wyvern", 1),
        ("Models", "Dog", "Hound", 1),
    ):
        pack = tmp_path / library / category / name
        pack.mkdir(parents=True)
        for n in range(cubes):
            _write_cube_stl(pack / f"cube{n}.stl")
    reconcile_library(config)
    for library in (STL_LIB, MODELS):
        import_mod.run_library_import(
            config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=library
        )
    conn = _conn(config)
    try:
        one = library_db.add_user(conn, "one")
        two = library_db.add_user(conn, "two")
        for (model_id,) in conn.execute("SELECT id FROM models").fetchall():
            library_db.record_thumbnail(conn, model_id, b"thumb")
        for pack in conn.execute("SELECT id, folder_id FROM packs").fetchall():
            library_db.set_pack_cover(conn, pack["id"], "cube0.stl", "admin", "sha1")
            library_db.record_pack_cover_thumbnail(conn, pack["id"], b"cover")
            library_db.add_tag_to_packs(conn, [pack["id"]], f"tag{pack['folder_id']}", user_id=one)
            library_db.add_mark(conn, one, "favorite", pack_id=pack["id"])
            model = conn.execute("SELECT id FROM models WHERE pack_id = ? LIMIT 1", (pack["id"],)).fetchone()[0]
            library_db.add_mark(conn, two, "wishlist", model_id=model)
            with conn:
                job = conn.execute(
                    "INSERT INTO print_jobs (path, size_bytes, modified_at, read_at) VALUES (?, 1, 'x', 'x')",
                    (f"/prints/{pack['id']}.gcode",),
                ).lastrowid
                conn.execute(
                    "INSERT INTO print_job_objects (print_job_id, name, model_id, pack_id, link_state) "
                    "VALUES (?, 'cube', ?, ?, 'unique')",
                    (job, model, pack["id"]),
                )
    finally:
        conn.close()
    return config


def _ids(conn, folder_id: int) -> tuple[list[int], list[int]]:
    packs = [r[0] for r in conn.execute("SELECT id FROM packs WHERE folder_id = ? ORDER BY id", (folder_id,))]
    models = [
        r[0]
        for r in conn.execute(
            "SELECT m.id FROM models m JOIN packs p ON p.id = m.pack_id WHERE p.folder_id = ? ORDER BY m.id",
            (folder_id,),
        )
    ]
    return packs, models


def _tables_with(conn, column: str) -> list[str]:
    """Every table, in the database and the attached images store, with a
    `column` - read from the schema, so a table added later is asked too."""
    found = []
    for schema in ("main", "images"):
        for (name,) in conn.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table'"):
            if name.startswith("sqlite_") or name.startswith("models_fts"):
                continue
            columns = {row[1] for row in conn.execute(f"PRAGMA {schema}.table_info({name})")}
            if column in columns:
                found.append(f"{schema}.{name}")
    return found


def _rows_of(conn, packs: list[int], models: list[int]) -> dict[str, list[tuple]]:
    """Every row that refers to these packs or models, table by table."""
    rows = {}
    for column, ids in (("pack_id", packs), ("model_id", models)):
        marks = ",".join("?" * len(ids)) or "NULL"
        for table in _tables_with(conn, column):
            rows[f"{table}.{column}"] = sorted(
                tuple(row) for row in conn.execute(f"SELECT * FROM {table} WHERE {column} IN ({marks})", ids)
            )
    return rows


def _share(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
    }


# --- what goes, and what stays ---


def test_forgetting_takes_every_row_of_the_library_and_leaves_the_other_alone(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        packs, models = _ids(conn, MODELS)
        kept_packs, kept_models = _ids(conn, STL_LIB)
        before_kept = _rows_of(conn, kept_packs, kept_models)
        before_gone = _rows_of(conn, packs, models)
        kept_imports = conn.execute("SELECT * FROM library_imports WHERE folder_id = ?", (STL_LIB,)).fetchall()
    finally:
        conn.close()
    assert sum(len(rows) for rows in before_gone.values()) > 20  # the fixture has something to forget

    result = forget_library(config, MODELS, user_id=None)

    conn = _conn(config)
    try:
        assert {table: rows for table, rows in _rows_of(conn, packs, models).items() if rows} == {}
        assert _rows_of(conn, kept_packs, kept_models) == before_kept
        assert conn.execute("SELECT COUNT(*) FROM packs WHERE folder_id = ?", (MODELS,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM library_imports WHERE folder_id = ?", (MODELS,)).fetchone()[0] == 0
        assert conn.execute("SELECT * FROM library_imports WHERE folder_id = ?", (STL_LIB,)).fetchall() == kept_imports
        assert library_db.count_orphaned_images(conn) == 0
        library = library_folders.folder(conn, MODELS)
        unlinked = conn.execute(
            "SELECT link_state, model_id, pack_id FROM print_job_objects o JOIN print_jobs j ON j.id = o.print_job_id "
            "WHERE j.path IN (" + ",".join("?" * len(packs)) + ")",
            [f"/prints/{pack}.gcode" for pack in packs],
        ).fetchall()
        tags = library_db.tag_names(conn)
    finally:
        conn.close()
    assert library is not None and library.forgotten_at is not None
    # A print job is a record of what was printed: it stays, unlinked,
    # and says so (print_job_objects_unlinked).
    assert [tuple(row) for row in unlinked] == [("unmatched", None, None)] * 3
    assert "tag2" in tags  # the vocabulary keeps its names
    assert (result.packs, result.models, result.left, result.imports) == (3, 5, 0, 1)
    assert result.files == 5 and result.steps >= 1
    assert "the longest" in result.summary() and "checkpoints" in result.summary()


def test_the_share_is_not_touched(tmp_path):
    config = _library(tmp_path)
    before = _share(tmp_path / "Models")

    forget_library(config, MODELS)

    assert _share(tmp_path / "Models") == before


def test_the_summary_counts_what_goes(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        summary = library_db.forget_summary(conn, MODELS)
        categories = [tuple(row) for row in library_db.largest_categories(conn, MODELS)]
    finally:
        conn.close()

    assert dict(summary) == {
        "pack_count": 3,
        "model_count": 5,
        "model_bytes": summary["model_bytes"],
        "file_count": 5,
        "thumbnail_count": 5,
        "chosen_cover_count": 3,
        "tag_link_count": 3,
        "tag_count": 1,
        "favorite_count": 3,
        "favorited_by": 1,
        "wishlist_count": 3,
        "wishlisted_by": 1,
        "print_jobs": 3,
        "category_count": 2,
        "import_count": 1,
    }
    assert summary["model_bytes"] > 0
    assert categories == [("Cat", 2, 4), ("Dog", 1, 1)]


def _plan(conn, sql: str, params=()) -> list[str]:
    return [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]


def test_the_summary_reads_indexes_alone(tmp_path):
    """On Models the pop-up's counts read every row of the models table, for
    their sizes, and a page of the thumbnails table for each model, among the
    pictures' bytes - from the disk once the cache had let them go, 1.99 s,
    and 7.41 s the same morning. Each count reads an index now."""
    conn = library_db.connect(tmp_path / "config")
    try:
        library_db.initialize_schema(conn)
        sql = f"SELECT {library_db.forget._what_goes(lambda p: f'{p}.folder_id = :folder')}"
        plan = _plan(conn, sql, {"folder": 1})
    finally:
        conn.close()

    by_pack = [step for step in plan if step.startswith("SEARCH m ") and "(pack_id=?)" in step]
    assert len(by_pack) == 3, plan
    assert all("COVERING INDEX idx_models_pack_ext_size" in step for step in by_pack), plan
    assert "SEARCH t USING COVERING INDEX idx_thumbnails_present (model_id=?)" in plan
    assert not [step for step in plan if step.startswith(("SCAN m", "SEARCH t USING INTEGER PRIMARY KEY"))], plan


def test_the_thumbnails_still_owed_read_the_models_index_alone(tmp_path):
    """The Libraries page's tab counts them on Models over the same table,
    for each model's kind: the index holds the kind."""
    conn = library_db.connect(tmp_path / "config")
    try:
        library_db.initialize_schema(conn)
        calls = []
        conn.set_trace_callback(calls.append)
        library_db.thumbnail_debt(conn, ("stl", "obj"), 1)
        conn.set_trace_callback(None)
        sql = next(call for call in calls if "thumbnail_failures" in call)
        plan = _plan(conn, sql)
    finally:
        conn.close()

    assert any(step.startswith("SEARCH m USING COVERING INDEX idx_models_pack_ext_size") for step in plan), plan
    assert not any(step.startswith("SCAN m") for step in plan), plan


def test_schema_65_counts_a_librarys_models_from_one_index(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    try:
        library_db.initialize_schema(conn)
        conn.execute("DROP INDEX idx_models_pack_ext_size")
        conn.execute("CREATE INDEX idx_models_pack_id ON models(pack_id)")
        conn.execute("PRAGMA user_version = 64")
        conn.commit()
        library_db.initialize_schema(conn)
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE tbl_name = 'models'")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 65
    assert "idx_models_pack_ext_size" in indexes
    assert "idx_models_pack_id" not in indexes


# --- short transactions ---


def test_a_step_stays_within_its_budget_and_a_big_pack_goes_in_parts(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        steps = []
        while (step := library_db.forget_next_packs(conn, MODELS, 2)) is not None:
            steps.append(step)
            assert library_db.count_orphaned_images(conn) == 0
    finally:
        conn.close()

    # Dragon holds three cubes and three index rows: six rows, two at a
    # time, models first, until what is left of it fits and it goes
    # whole; then Wyvern and Hound, two rows each.
    assert [(s.packs, s.models, s.files) for s in steps] == [
        (0, 2, 0), (0, 1, 1), (1, 0, 2), (1, 1, 1), (1, 1, 1),
    ]
    assert all(s.rows <= 2 for s in steps)


def test_light_packs_go_together(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        step = library_db.forget_next_packs(conn, MODELS, 1_000)
        nothing = library_db.forget_next_packs(conn, MODELS, 1_000)
    finally:
        conn.close()

    assert (step.packs, step.models, step.files) == (3, 5, 5)
    assert nothing is None


@pytest.mark.parametrize(
    ("budget", "rows", "times_target", "expected"),
    [
        (2_000, 2_000, 1.0, 2_000),  # on target
        (2_000, 2_000, 0.25, 4_000),  # four times too fast: at most doubled
        (2_000, 2_000, 4.0, 1_000),  # four times too slow: at most halved
        (2_000, 2_000, 1.5, 1_333),  # in between: the measured rate
        (2_000, 2_000, 0.0, 4_000),  # too quick to time
        (150, 150, 50.0, forget_mod.MIN_BUDGET),
        (40_000, 40_000, 0.05, forget_mod.MAX_BUDGET),
    ],
)
def test_the_next_step_is_sized_from_the_last_ones_time(budget, rows, times_target, expected):
    seconds = times_target * forget_mod.TARGET_STEP_SECONDS
    step = library_db.ForgetStep(packs=1, models=rows, files=0, seconds=seconds)

    assert next_budget(budget, step) == expected


# --- refused, with a sentence ---


def test_the_default_library_is_refused(tmp_path):
    config = _library(tmp_path)

    with pytest.raises(ForgetRefused, match="“stl_lib” is the default library: choose another one"):
        forget_library(config, STL_LIB)

    conn = _conn(config)
    try:
        assert library_db.pack_count_in_library_folder(conn, STL_LIB) == 1
        assert library_folders.folder(conn, STL_LIB).forgotten_at is None
    finally:
        conn.close()


def _undoable_run_into(config, pack_name: str) -> None:
    """A last run a restart cut off, which recorded the pack `pack_name` -
    its source not deleted, so the tidy-up would still take it back."""
    run_id = "run-1"
    conn = _conn(config)
    try:
        with conn:
            conn.execute("UPDATE packs SET run_id = ? WHERE display_name = ?", (run_id, pack_name))
        pack = conn.execute("SELECT * FROM packs WHERE display_name = ?", (pack_name,)).fetchone()
    finally:
        conn.close()
    with JournalWriter(config.config_path, run_id) as journal:
        journal.append(pack["unit_id"], pack_name, "move", None, Path(pack["stl_out_path"]))
    write_run_meta(
        config.config_path,
        RunMeta(
            run_id=run_id,
            status="in_progress",
            started_at="2026-12-09T09:12:00+00:00",
            units=[UnitRecord(pack["unit_id"], pack_name, "folder", [], pack["stl_out_path"], outcome="extracted")],
        ),
    )
    write_current_run_pointer(config.config_path, run_id)


def test_a_library_a_cut_off_run_half_made_a_pack_in_is_refused(tmp_path):
    config = _library(tmp_path)
    _undoable_run_into(config, "Hound")
    conn = _conn(config)
    try:
        refusal = forget_refusal(conn, config, library_folders.folder(conn, MODELS))
        other = forget_refusal(conn, config, library_folders.folder(conn, STL_LIB))
    finally:
        conn.close()

    assert refusal == (
        "A run a restart cut off half-made 1 pack in “Models”, which the tidy-up finds by its row: Hound. "
        "The Import page's Run tab says what is left: forget the library once it is tidied up."
    )
    assert other.startswith("“stl_lib” is the default library")
    with pytest.raises(ForgetRefused):
        forget_library(config, MODELS)


def test_a_tidied_run_refuses_nothing(tmp_path):
    config = _library(tmp_path)
    _undoable_run_into(config, "Hound")
    conn = _conn(config)
    try:
        from omnichest3d.execution.run_state import read_run_meta

        meta = read_run_meta(config.config_path, "run-1")
        meta.status = "completed"
        write_run_meta(config.config_path, meta)
        refusal = forget_refusal(conn, config, library_folders.folder(conn, MODELS))
    finally:
        conn.close()

    assert refusal is None


# --- cut off, and finished by a second press ---


def test_a_forget_cut_off_part_way_is_finished_by_a_second_one(tmp_path, monkeypatch):
    config = _library(tmp_path)
    monkeypatch.setattr(forget_mod, "FIRST_BUDGET", 2)
    monkeypatch.setattr(forget_mod, "MIN_BUDGET", 2)
    monkeypatch.setattr(forget_mod, "MAX_BUDGET", 2)
    cancel = threading.Event()

    def stop_after_the_first_step(result):
        if result.steps:
            cancel.set()

    first = forget_library(config, MODELS, cancel=cancel, on_progress=stop_after_the_first_step)
    conn = _conn(config)
    try:
        forgotten_at = library_folders.folder(conn, MODELS).forgotten_at
        gate = import_mod.intake_refusal(conn)
    finally:
        conn.close()
    second = forget_library(config, MODELS)

    assert first.steps == 1 and first.left == 3
    assert "stopped after 0 of 3 packs: 3 are still in the database" in first.summary()
    # No import is left for the startup to resume, and the gate is not
    # closed by the packs a forget left behind.
    assert first.imports == 1 and gate is None
    assert forgotten_at is not None
    assert second.left == 0 and second.imports == 0 and second.packs == 3
    conn = _conn(config)
    try:
        assert library_folders.folder(conn, MODELS).forgotten_at == forgotten_at
        assert library_db.count_orphaned_images(conn) == 0
    finally:
        conn.close()


# --- nothing walks it again but its own import ---


def test_reconcile_of_every_library_leaves_a_forgotten_one_alone(tmp_path):
    config = _library(tmp_path)
    forget_library(config, MODELS)

    result = reconcile_library(config)

    conn = _conn(config)
    try:
        assert library_db.pack_count_in_library_folder(conn, MODELS) == 0
        assert library_db.pack_count_in_library_folder(conn, STL_LIB) == 1
    finally:
        conn.close()
    assert result.unavailable == ["Models: forgotten. Add it again to bring it back"]
    assert result.missing_on_disk == []


def test_its_own_import_brings_it_back_and_clears_the_mark(tmp_path):
    config = _library(tmp_path)
    forget_library(config, MODELS)

    def run():
        import_mod.run_library_import(
            config, import_mod.ImportTracker(), start_thumbnails=lambda: import_mod.THUMBNAILS_PAUSED, folder_id=MODELS
        )

    run()

    conn = _conn(config)
    try:
        assert library_db.pack_count_in_library_folder(conn, MODELS) == 3
        assert library_folders.folder(conn, MODELS).forgotten_at is None
        # It holds no packs when it starts, so it is a first reading again,
        # and waits for the review.
        latest = library_db.latest_import(conn, MODELS)
        assert latest["status"] == "review"
        library_db.review_import(conn, latest["id"], None)
        run()
        assert library_db.latest_import(conn, MODELS)["status"] == "finished"
    finally:
        conn.close()


# --- the pages ---


@pytest.fixture
def client(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        one = library_db.get_user_id_by_name(conn, "one")
        library_db.set_user_role(conn, one, "admin")
        library_db.set_user_password_hash(conn, one, hash_password("testpass123"))
    finally:
        conn.close()
    with TestClient(create_app(config)) as c:
        c.config = config
        c.post(
            "/login",
            data={"display_name": "one", "password": "testpass123", "csrf_token": _csrf(c.get("/login").text)},
        )
        yield c


def _section(client, library: int) -> str:
    # The library's own tab (the Libraries page's tabs): the page draws
    # one library's panel at a time.
    page = " ".join(client.get(f"/admin/libraries?library={library}").text.split())
    return page[page.index(f'id="import-library-{library}"') :]


def _pop_up(client, library: int) -> str:
    r = client.get(f"/admin/libraries/{library}/forget", headers={"HX-Request": "true"})
    assert r.status_code == 200
    return " ".join(r.text.split())


def test_the_pop_up_shows_what_goes_before_anything_does(client):
    text = _pop_up(client, MODELS)

    assert "data-modal-title>Forget “Models”?<" in text
    # Its own words, as Cancel's pop-up has.
    assert (
        "<p> This action forgets the library: the tool keeps it listed, and adding it again brings it back. "
        "<strong>Nothing on the share is touched.</strong> </p>"
    ) in text
    assert (
        "Large libraries take time to be forgotten. Meanwhile, you can use the tool normally with other "
        "libraries.</p>"
    ) in text
    assert "Afterward" not in text  # a library from OMNICHEST_STL_OUT_PATH is not removed on the page
    for gone in ("stays where it is", "transaction", "forgetting it again"):
        assert gone not in text, gone
    for line in (
        "<dt>Packs</dt> <dd>3 in 2 categories</dd>",
        "<dt>Files indexed</dt> <dd>5</dd>",
        "<dd>3 favorites of 1 account, 3 wishlist entries of 1 account</dd>",
        "<dd>3 on its packs, 1 name (the names stay for other packs)</dd>",
        "<dd>3 chosen by hand</dd>",
        "<dt>Thumbnails</dt> <dd>5</dd>",
        "<dd>3 print jobs lose their link</dd>",
        "<dt>Added or refreshed</dt> <dd>1 time</dd>",
        '<td>Cat</td> <td class="num">2</td> <td class="num">4</td>',
    ):
        assert line in text, line
    assert '<button type="submit" class="danger">Forget “Models”</button>' in text
    conn = _conn(client.config)
    try:
        assert library_db.pack_count_in_library_folder(conn, MODELS) == 3  # nothing went
    finally:
        conn.close()


def test_the_pop_up_counts_each_time_the_library_was_added(client):
    """Each adding of the library on record goes with it, counted as
    "Added 1 time", "Added 2 times"."""
    conn = _conn(client.config)
    try:
        library_db.start_import(conn, "[]", None, MODELS)
    finally:
        conn.close()

    assert "<dt>Added or refreshed</dt> <dd>2 times</dd>" in _pop_up(client, MODELS)


def test_the_pop_up_counts_its_largest_categories_above_them(client, monkeypatch):
    """As many as the pre-check's samples, said before the table they
    describe."""
    monkeypatch.setattr(routes_admin_libraries.import_review, "SAMPLE_SIZE", 1)

    text = _pop_up(client, MODELS)

    line = '<p class="meta">The 1 largest of 2 categories.</p>'
    assert line in text and text.index(line) < text.index('<div class="delete-pack-list">')
    assert "<td>Cat</td>" in text and "<td>Dog</td>" not in text


def test_the_pop_up_says_why_the_default_library_is_refused(client):
    text = _pop_up(client, STL_LIB)

    assert "“stl_lib” is the default library: choose another one on the Settings page first." in text
    assert "Forget “stl_lib”</button>" not in text


def test_the_pop_up_names_what_holds_the_library(client):
    lock = client.app.state.library_lock
    assert lock.take(lib_lock.RENAME, MODELS) is None
    try:
        text = _pop_up(client, MODELS)
        csrf = _csrf(client.get("/admin/libraries").text)
        r = client.post(f"/admin/libraries/{MODELS}/forget", data={"csrf_token": csrf}, follow_redirects=False)
    finally:
        lock.release(lib_lock.RENAME, MODELS)

    assert lib_lock.busy_message(lib_lock.RENAME) in text
    assert "Forget “Models”</button>" not in text
    assert r.headers["location"] == f"/admin/libraries?library={MODELS}" and said_by(r) == {"busy": "library"}


def test_a_refused_forget_goes_back_to_the_page_that_says_why(client):
    csrf = _csrf(client.get("/admin/libraries").text)

    r = client.post(f"/admin/libraries/{STL_LIB}/forget", data={"csrf_token": csrf}, follow_redirects=False)

    assert r.status_code == 303 and r.headers["location"] == f"/admin/libraries/{STL_LIB}/forget"
    page = client.get(r.headers["location"])
    assert "<h2>Forget “stl_lib”?</h2>" in page.text and "is the default library" in page.text


def test_forget_runs_in_the_import_slot_and_its_result_is_drawn_under_the_library(client):
    assert "Forget this library…" in _section(client, MODELS)
    csrf = _csrf(client.get("/admin/libraries").text)

    r = client.post(f"/admin/libraries/{MODELS}/forget", data={"csrf_token": csrf}, follow_redirects=False)
    job = _wait(client.app.state.import_jobs)

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    assert job.status == "succeeded" and job.action == forget_mod.FORGET_ACTION
    models = _section(client, MODELS)
    # How it ended is the progress control's; the tab says the library is
    # forgotten.
    assert "<strong>Forget</strong>" not in models
    panel = " ".join(client.get("/activity/panel").text.split())
    assert "Forgot “Models”: 3 packs, 5 models and 5 indexed files are out of the database" in panel
    assert "Forgotten <time" in models and "nothing walks its share until it is added again" in models
    assert "This library has not been added yet." not in models
    # Added again, it is read from the start, either way Add a library
    # offers.
    assert "Add library…</a>" in models
    assert "Forget this library…" not in models  # nothing of it is left to forget
    other = _section(client, STL_LIB)
    assert "<strong>Forget</strong>" not in other and "Refresh library" in other


def test_while_a_library_is_forgotten_the_others_wait_for_the_slot(client):
    started, release = threading.Event(), threading.Event()

    def slow(cancel):
        started.set()
        release.wait(10)
        return "done"

    client.app.state.import_jobs.start(forget_mod.FORGET_ACTION, slow, payload=Forgetting(MODELS, "Models"))
    started.wait(5)
    try:
        other = _section(client, STL_LIB)
        models = _section(client, MODELS)
        panel = client.get("/activity/panel").text
    finally:
        release.set()
        _wait(client.app.state.import_jobs)

    assert "Waiting: “Models” is being forgotten" in other
    # Its Stop is the progress control's.
    assert "Forgetting…" in models and "Stop</button>" in panel
    assert "Hold thumbnails" not in models and "Start thumbnails" not in models
    assert "Forget this library…" not in other


def test_stop_on_a_forget_pauses_no_import(client):
    tracker = client.app.state.import_tracker
    tracker.import_id = 1  # the last import's, still on the tracker
    release = threading.Event()

    def slow(cancel):
        cancel.wait(10)
        return "stopped"

    client.app.state.import_jobs.start(forget_mod.FORGET_ACTION, slow, payload=Forgetting(MODELS, "Models"))
    csrf = _csrf(client.get("/admin/libraries").text)
    client.post("/admin/jobs/import/cancel", data={"csrf_token": csrf})
    job = _wait(client.app.state.import_jobs)
    release.set()

    assert job.status == "cancelled"
    assert tracker.pause_requested is False


def test_a_running_backfill_starts_again_without_the_forgotten_models(client, monkeypatch):
    restarted = []
    monkeypatch.setattr(
        routes_admin_libraries,
        "restart_thumbnail_backfill",
        lambda config, jobs, folder_id: restarted.append(folder_id),
    )
    csrf = _csrf(client.get("/admin/libraries").text)

    client.post(f"/admin/libraries/{MODELS}/forget", data={"csrf_token": csrf})
    _wait(client.app.state.import_jobs)

    # Its own library's pass only.
    assert restarted == [MODELS]


def test_a_held_library_needs_no_restart_of_the_backfill(client, monkeypatch):
    restarted = []
    monkeypatch.setattr(
        routes_admin_libraries,
        "restart_thumbnail_backfill",
        lambda config, jobs, folder_id: restarted.append(folder_id),
    )
    conn = _conn(client.config)
    try:
        library_folders.hold_thumbnails(conn, library_folders.folder(conn, MODELS), user_id=None)
    finally:
        conn.close()
    csrf = _csrf(client.get("/admin/libraries").text)

    client.post(f"/admin/libraries/{MODELS}/forget", data={"csrf_token": csrf})
    _wait(client.app.state.import_jobs)

    assert restarted == []


def test_a_library_added_on_the_page_can_be_removed_once_forgotten(client, tmp_path):
    third = tmp_path / "Third"
    (third / "Cat" / "Owl").mkdir(parents=True)
    _write_cube_stl(third / "Cat" / "Owl" / "cube.stl")
    conn = _conn(client.config)
    try:
        library = library_folders.add(conn, client.config, str(third), user_id=None)
    finally:
        conn.close()
    reconcile_library(client.config)
    popup = " ".join(_pop_up(client, library.id).split())
    assert (
        "use the tool normally with other libraries. Afterward, <strong>Remove</strong> in its Library "
        "settings takes it off the list."
    ) in popup
    forget_library(client.config, library.id)
    page = client.get(f"/admin/libraries/{library.id}/settings").text
    assert ">Remove</button>" in page and ">Set aside</button>" not in page

    gone = client.post(
        f"/admin/libraries/{library.id}/settings/remove", data={"csrf_token": _csrf(page)}, follow_redirects=False
    )
    assert (gone.status_code, gone.headers["location"]) == (303, "/admin/libraries")

    conn = _conn(client.config)
    try:
        assert library_folders.folder(conn, library.id) is None
    finally:
        conn.close()
    assert (third / "Cat" / "Owl" / "cube.stl").is_file()


def test_a_set_aside_library_is_forgotten_on_its_tab_and_then_removed(client):
    """Without Remove, a library from the variable, set aside and
    forgotten, would have a tab for good."""
    conn = _conn(client.config)
    try:
        library_db.set_library_folders_aside(conn, [MODELS])
    finally:
        conn.close()
    aside = _section(client, MODELS)
    assert "3 packs" in aside and "Forget this library…" in aside and ">Remove</button>" not in aside
    csrf = _csrf(client.get("/admin/libraries").text)
    refused = client.post(f"/admin/libraries/{MODELS}/settings/remove", data={"csrf_token": csrf})
    assert "“Models” holds packs: forget it first." in refused.text

    client.post(f"/admin/libraries/{MODELS}/forget", data={"csrf_token": csrf})
    _wait(client.app.state.import_jobs)

    models = _section(client, MODELS)
    assert "Forgot “Models”: 3 packs" in client.get("/activity/panel").text
    assert "It holds no packs." in models and "Forget this library…" not in models
    client.post(f"/admin/libraries/{MODELS}/settings/remove", data={"csrf_token": csrf})
    assert f"library={MODELS}" not in client.get("/admin/libraries").text

def test_a_database_at_schema_42_gains_the_forgotten_columns(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        conn.execute("DROP INDEX idx_library_folders_forgotten_by")
        conn.execute("ALTER TABLE library_folders DROP COLUMN forgotten_by")
        conn.execute("ALTER TABLE library_folders DROP COLUMN forgotten_at")
        conn.execute("PRAGMA user_version = 42")
        conn.commit()
        library_db.initialize_schema(conn)
        rows = conn.execute("SELECT forgotten_at, forgotten_by FROM library_folders").fetchall()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 43
    assert [tuple(row) for row in rows] == [(None, None), (None, None)]
