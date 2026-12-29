"""Renaming a library's packs, and each pack's original name.

Rename N packs: a job in the import's slot that renames each pack the
switched-on rules rename, through the one-pack rename's own checks, the
name it had recorded in the same row write (`packs.original_name`, schema
48). The pack page shows that name to an admin with Revert beside it.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tests.unit.test_import_review import _latest, _login, _packs
from tests.unit.test_import_wizard import _post, _states, _step
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_pack_names_step import MODELS, STL_LIB, _flat, _names_client, _names_config, _to_names
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d import library_db, library_folders
from omnichest3d.execution import rename_packs as rename_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.routes_open import _folder_segments
from tests.said import said_by


@pytest.fixture
def config(tmp_path):
    return _names_config(tmp_path)


@pytest.fixture
def client(config):
    yield from _names_client(config)


def _rename(client, folder_id: int = MODELS, back: str | None = None):
    back = f"/admin/libraries/add/{folder_id}" if back is None else back
    r = _post(client, f"/admin/libraries/{folder_id}/names/rename", back=back)
    _wait(client.app.state.import_jobs, timeout=30)
    return r


def _pack(config, name: str):
    conn = _conn(config)
    try:
        return conn.execute("SELECT * FROM packs WHERE display_name = ?", (name,)).fetchone()
    finally:
        conn.close()


def _models_root(config):
    return config.stl_out_path.parent / "Models"


# --- the renaming ---


def test_rename_renames_the_packs_and_keeps_each_ones_name(client):
    _to_names(client)
    root = _models_root(client.config)

    r = _rename(client)

    assert r.headers["location"] == f"/admin/libraries/add/{MODELS}"
    isaac, snowballs = _pack(client.config, "Isaac Curtis"), _pack(client.config, "Christmas Snowballs")
    assert (isaac["original_name"], snowballs["original_name"]) == ("Isaac_Curtis", "CHRISTMAS SNOWBALLS")
    assert (root / "Gambrel" / "Isaac Curtis").is_dir() and not (root / "Gambrel" / "Isaac_Curtis").exists()
    assert (root / "Fantasy" / "Christmas Snowballs").is_dir()
    # The copy kept its name, another pack holding the new one.
    assert _pack(client.config, "Hollow Kettle (2)")["original_name"] is None
    assert (root / "Gambrel" / "Hollow Kettle (2)").is_dir()
    # The creator-tag rule was on: the list that named it is stamped.
    assert isaac["marketing_strings_db_version"] is not None


def test_once_every_pack_is_tried_the_step_is_answered(client):
    _to_names(client)

    _rename(client)
    page = client.get(f"/admin/libraries/add/{MODELS}").text

    assert _latest(client.config, MODELS)["names_answered_at"] is not None
    assert _states(page)[4] == "done" and _states(page)[5] == "open"
    assert "wizard-step-word" not in _step(page, 4) and "Renamed 2 packs." in _step(page, 4)
    undone = "This operation can be undone, per-pack, from the pack's page."
    assert f"<strong>Renamed 2 packs.</strong> {undone}" in _step(page, 4)


def test_renamed_then_read_again_nothing_is_missing_and_nothing_adopted(client):
    """The condition the shelved idea set: the rename and the row are one
    operation, so a reading finds every pack where its row says."""
    _to_names(client)
    _rename(client)

    result = reconcile_library(client.config, folder_id=MODELS)

    assert (result.adopted, result.missing_on_disk, result.moved, result.renamed) == ([], [], [], [])


def test_every_rows_name_and_path_match_its_folder(client, config):
    _packs(config.other_library_paths[0], {"Fantasy": ["Sea-grub-destroyer"]})
    _to_names(client)
    _rename(client)
    conn = _conn(client.config)
    try:
        rows = conn.execute("SELECT * FROM packs WHERE folder_id = ?", (MODELS,)).fetchall()
    finally:
        conn.close()

    for row in rows:
        folder = Path(row["stl_out_path"])
        assert folder.is_dir() and folder.name == row["display_name"], row["display_name"]
    assert sorted(row["display_name"] for row in rows) == [
        "Botanicum Miniatures - Agony and Temptation",
        "Christmas Snowballs",
        "Hollow Kettle",
        "Hollow Kettle (2)",
        "Isaac Curtis",
        "Sea grub destroyer",
    ]


def test_the_helper_is_told_the_new_folder(client):
    _to_names(client)
    _rename(client)
    conn = _conn(client.config)
    try:
        pack = conn.execute("SELECT * FROM packs WHERE display_name = 'Isaac Curtis'").fetchone()
        segments, problem = _folder_segments(library_folders.folder(conn, MODELS), pack)
    finally:
        conn.close()

    assert (segments, problem) == (["Gambrel", "Isaac Curtis"], None)


# --- what it cannot rename, and stopping ---


def _library(tmp_path, layout):
    """A library of `layout` read by reconcile alone: no import, so no
    wizard step to answer."""
    config = _config(tmp_path)
    _packs(tmp_path / "Models", layout)
    reconcile_library(config, folder_id=None)
    return config


def _models(config):
    conn = _conn(config)
    try:
        return conn.execute("SELECT id FROM library_folders WHERE label = 'Models'").fetchone()[0]
    finally:
        conn.close()


def test_a_pack_renamed_by_hand_meanwhile_or_gone_is_listed_and_the_rest_renamed(tmp_path):
    config = _library(tmp_path, {"Gambrel": ["Isaac_Curtis", "Sumerian+Temple", "Spider_Base"]})
    models = _models(config)
    gambrel = tmp_path / "Models" / "Gambrel"

    def meanwhile(result):
        if result.done == 0 and not (gambrel / "Isaac C").exists():
            (gambrel / "Isaac_Curtis").rename(gambrel / "Isaac C")
            conn = _conn(config)
            try:
                pack = conn.execute("SELECT id FROM packs WHERE display_name = 'Isaac_Curtis'").fetchone()["id"]
                library_db.set_pack_name(conn, pack, "Isaac C", str(gambrel / "Isaac C"))
            finally:
                conn.close()
            (gambrel / "Spider_Base" / "cube0.stl").unlink()
            (gambrel / "Spider_Base").rmdir()

    result = rename_mod.rename_packs(config, models, on_progress=meanwhile)

    assert (result.total, result.renamed, result.stopped) == (3, 1, False)
    assert {name: why for _, name, why in result.failed} == {
        "Isaac_Curtis": "it was renamed meanwhile, to “Isaac C”",
        "Spider_Base": "“Spider_Base” is not on disk: nothing to rename",
    }
    assert (gambrel / "Sumerian Temple").is_dir()
    assert "Isaac_Curtis: it was renamed meanwhile" in result.summary()


def test_a_stop_leaves_every_pack_whole_and_the_step_open(tmp_path):
    config = _library(tmp_path, {"Gambrel": ["Isaac_Curtis", "Sumerian+Temple", "Spider_Base"]})
    models = _models(config)
    cancel = threading.Event()

    def stop_after_one(result):
        if result.done == 1:
            cancel.set()

    result = rename_mod.rename_packs(config, models, cancel=cancel, on_progress=stop_after_one)

    assert (result.renamed, result.stopped) == (1, True)
    assert result.summary().startswith("Renaming the packs of “Models” stopped after 1 of 3.")
    conn = _conn(config)
    try:
        rows = conn.execute("SELECT display_name, original_name, stl_out_path FROM packs").fetchall()
    finally:
        conn.close()
    renamed = [row for row in rows if row["original_name"] is not None]
    untouched = [row for row in rows if row["original_name"] is None]
    assert len(renamed) == 1 and len(untouched) == 2
    for row in rows:
        assert Path(row["stl_out_path"]).is_dir() and Path(row["stl_out_path"]).name == row["display_name"]

    again = rename_mod.rename_packs(config, models)

    assert (again.total, again.renamed) == (2, 2)


def test_a_second_renaming_keeps_the_first_original(tmp_path):
    """After the creator-tag list grows, say: the name the pack had before
    the tool first touched it is the one Revert puts back."""
    config = _library(tmp_path, {"Fantasy": ["CHRISTMAS_SNOWBALLS"]})
    models = _models(config)
    conn = _conn(config)
    try:
        library = library_folders.folder(conn, models)
        pack_renames.switch_rule(conn, library, NameRule.SHOUTED, False)
    finally:
        conn.close()

    rename_mod.rename_packs(config, models)
    conn = _conn(config)
    try:
        pack_renames.switch_rule(conn, library_folders.folder(conn, models), NameRule.SHOUTED, True)
    finally:
        conn.close()
    rename_mod.rename_packs(config, models)

    pack = _pack(config, "Christmas Snowballs")
    assert pack["original_name"] == "CHRISTMAS_SNOWBALLS"


def test_it_runs_while_thumbnails_render_and_holds_nothing(tmp_path):
    """Refused while they rendered, and holding them while it ran, until
    the backfill learnt to read each model where its row says it is now."""
    config = _library(tmp_path, {"Gambrel": ["Isaac_Curtis"]})
    models = _models(config)
    seen = []

    def look(result):
        conn = _conn(config)
        try:
            seen.append(library_folders.folder(conn, models).thumbnails_held_at)
        finally:
            conn.close()

    conn = _conn(config)
    try:
        refusal = rename_mod.rename_refusal(conn, library_folders.folder(conn, models))
    finally:
        conn.close()
    result = rename_mod.rename_packs(config, models, on_progress=look)

    assert refusal is None
    assert result.renamed == 1 and _pack(config, "Isaac Curtis") is not None
    assert seen and set(seen) == {None}


def test_the_page_offers_rename_while_thumbnails_render(client):
    _to_names(client)
    conn = _conn(client.config)
    try:
        library_folders.release_thumbnails(conn, library_folders.folder(conn, MODELS))
    finally:
        conn.close()
    release = threading.Event()
    client.app.state.thumbnail_backfill_jobs.start("thumbnail_backfill", lambda cancel: release.wait(10) and "")
    try:
        card = _flat(client.get(f"/admin/libraries/{MODELS}/names").text)
        renamed = _rename(client, back=f"/admin/libraries/{MODELS}/names")
    finally:
        release.set()
        _wait(client.app.state.thumbnail_backfill_jobs, timeout=10)

    assert "are rendering" not in card
    assert "<button" in card and ">Rename 2 packs</button>" in card and "disabled>Rename 2 packs" not in card
    assert renamed.headers["location"] == f"/admin/libraries/{MODELS}/names"
    assert _pack(client.config, "Isaac Curtis") is not None


# --- the pack page: Original name, and Revert ---


def test_the_pack_page_shows_the_original_name_and_revert_puts_it_back(client):
    _to_names(client)
    _rename(client)
    pack_id = _pack(client.config, "Isaac Curtis")["id"]
    root = _models_root(client.config)

    page = _flat(client.get(f"/packs/{pack_id}").text)
    assert "Original name: <code>Isaac_Curtis</code>" in page and ">Revert</button>" in page

    token = _csrf(client.get(f"/packs/{pack_id}").text)
    r = client.post(f"/packs/{pack_id}/revert-name", data={"csrf_token": token}, follow_redirects=False)

    assert r.headers["location"] == f"/packs/{pack_id}"
    pack = _pack(client.config, "Isaac_Curtis")
    assert pack["id"] == pack_id and pack["original_name"] is None
    assert (root / "Gambrel" / "Isaac_Curtis").is_dir() and not (root / "Gambrel" / "Isaac Curtis").exists()
    assert "Original name" not in client.get(f"/packs/{pack_id}").text


def test_a_name_taken_since_is_refused_and_the_original_kept(client):
    _to_names(client)
    _rename(client)
    pack_id = _pack(client.config, "Isaac Curtis")["id"]
    (_models_root(client.config) / "Gambrel" / "Isaac_Curtis").mkdir()

    token = _csrf(client.get(f"/packs/{pack_id}").text)
    r = client.post(f"/packs/{pack_id}/revert-name", data={"csrf_token": token}, follow_redirects=False)

    assert "already exists in Gambrel" in said_by(r).get("error", "")
    assert _pack(client.config, "Isaac Curtis")["original_name"] == "Isaac_Curtis"


def test_a_rename_by_hand_keeps_the_original(client):
    _to_names(client)
    _rename(client)
    pack_id = _pack(client.config, "Isaac Curtis")["id"]

    token = _csrf(client.get(f"/packs/{pack_id}/rename").text)
    client.post(f"/packs/{pack_id}/rename", data={"csrf_token": token, "new_name": "Isaac C"})

    assert _pack(client.config, "Isaac C")["original_name"] == "Isaac_Curtis"
    assert "Original name: <code>Isaac_Curtis</code>" in _flat(client.get(f"/packs/{pack_id}").text)


def test_viewers_never_see_an_original_name(client):
    _to_names(client)
    _rename(client)
    _post(client, f"/admin/libraries/{MODELS}/thumbnails/hold", back=f"/admin/libraries/add/{MODELS}")
    pack_id = _pack(client.config, "Isaac Curtis")["id"]
    client.post("/logout", data={"csrf_token": _csrf(client.get("/packs").text)})
    _login(client, "guest")

    page = client.get(f"/packs/{pack_id}")

    assert page.status_code == 200 and "Isaac Curtis" in page.text
    assert "Original name" not in page.text and "Isaac_Curtis" not in page.text


# --- the Libraries page, and any library's own page ---


def test_any_imported_librarys_packs_are_renamed_from_its_own_page(client):
    _packs(client.config.stl_out_path, {"Cat": ["Grey_Cat"]})
    reconcile_library(client.config, folder_id=STL_LIB)
    page = f"/admin/libraries/{STL_LIB}/names"
    assert ">Rename 1 pack</button>" in client.get(page).text

    r = _rename(client, STL_LIB, back=page)

    assert r.headers["location"] == page
    assert _pack(client.config, "Grey Cat")["original_name"] == "Grey_Cat"
    assert "<strong>Renamed 1 pack.</strong>" in _flat(client.get(page).text)
    # The Libraries page draws no job panel: the progress control has how it
    # ended.
    assert "Renaming its packs…" not in _flat(client.get(f"/admin/libraries?library={STL_LIB}").text)
    assert "Renamed 1 pack in “stl_lib”." in _flat(client.get("/activity/panel").text)


def test_a_renaming_refused_on_its_own_page_says_why(client, monkeypatch):
    """The page worked out the reason and never drew it, so a press with no
    room, or while another job ran, looked like nothing."""
    from tests.unit.test_appdata import _disk
    from omnichest3d import appdata

    page = f"/admin/libraries/{MODELS}/names"
    with monkeypatch.context() as patched:
        patched.setattr(appdata, "DATA_FLOOR_MIN_BYTES", 2 * 10**9)
        _disk(patched, 1.2)
        no_room = _post(client, f"{page}/rename", back=page)
        said_no_room = client.get(page).text

    ends = threading.Event()
    assert client.app.state.import_jobs.start(
        "library_forgetting", lambda cancel: ends.wait(10) and "done", payload=ForLibrary(STL_LIB, "stl_lib")
    )
    try:
        taken = _post(client, f"{page}/rename", back=page)
        said_taken = client.get(page).text
    finally:
        ends.set()
        _wait(client.app.state.import_jobs, timeout=30)

    for refused in (no_room, taken):
        assert refused.status_code == 303 and refused.headers["location"] == page
    assert (
        '<p class="job-busy" role="status">Only 1.2 GB is free where the database lives, and a job needs '
        "2.0 GB there to start: free some space there first.</p>"
    ) in said_no_room
    assert '<p class="job-busy" role="status">' in said_taken
    # Said once, and gone when the page is loaded again.
    assert "job-busy" not in client.get(page).text


# --- the schema ---


def test_a_database_at_schema_47_gains_the_original_name(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        conn.execute("DROP INDEX IF EXISTS idx_packs_original_name")
        conn.execute("ALTER TABLE packs DROP COLUMN original_name")
        conn.execute("PRAGMA user_version = 47")
        conn.commit()
        library_db.initialize_schema(conn)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(packs)")]
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(packs)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 48
    assert columns[-1] == "original_name" and "idx_packs_original_name" in indexes
